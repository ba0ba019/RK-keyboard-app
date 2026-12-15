"""
RK98 RGB Studio — Liquid Glass Desktop Application & Background Engine Host.
- Chạy Engine phân xử LED đơn luồng ghi (LedEngine) + HTTP/SSE Server cục bộ (127.0.0.1)
- Khởi chạy cửa sổ Desktop App độc lập (Microsoft Edge / Chrome App Mode) với giao diện Liquid Glass
- Tích hợp Native Windows System Tray, Global Hotkeys (Ctrl+Alt+1..4 / 0) và Single-Instance Guard
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from typing import Any, Dict, Optional

from config_store import APP_DIR
from led_engine import LedEngine
from win_services import SingleInstanceGuard, WindowsTrayAndHotkeys


UI_DIR = os.path.join(APP_DIR, "ui")
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 17980

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
_user32.EnumWindows.argtypes = [_WNDENUMPROC, wintypes.LPARAM]
_user32.EnumWindows.restype = wintypes.BOOL
_user32.IsWindowVisible.argtypes = [wintypes.HWND]
_user32.IsWindowVisible.restype = wintypes.BOOL
_user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
_user32.GetWindowTextW.restype = ctypes.c_int
_user32.IsIconic.argtypes = [wintypes.HWND]
_user32.IsIconic.restype = wintypes.BOOL
_user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.ShowWindow.restype = wintypes.BOOL
_user32.SetForegroundWindow.argtypes = [wintypes.HWND]
_user32.SetForegroundWindow.restype = wintypes.BOOL


def find_and_focus_ui_window(title_substr: str = "rk rgb studio") -> bool:
    """Tìm cửa sổ Desktop App RK RGB Studio đang mở và đưa lên tiền cảnh."""
    matched: Optional[int] = None

    def _cb(hwnd: int, _lp: int) -> bool:
        nonlocal matched
        if not _user32.IsWindowVisible(hwnd):
            return True
        buf = ctypes.create_unicode_buffer(256)
        _user32.GetWindowTextW(hwnd, buf, 256)
        low = buf.value.lower()
        if title_substr.lower() in low or "rk98 rgb studio" in low:
            matched = hwnd
            return False
        return True

    _user32.EnumWindows(_WNDENUMPROC(_cb), 0)
    if matched:
        if _user32.IsIconic(matched):
            _user32.ShowWindow(matched, 9)  # SW_RESTORE
        _user32.SetForegroundWindow(matched)
        return True
    return False


def find_app_browser_binary() -> Optional[str]:
    """Ưu tiên Microsoft Edge hoặc Google Chrome cho chế độ cửa sổ Desktop (--app)."""
    local_app = os.environ.get("LOCALAPPDATA", "")
    prog86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
    prog64 = os.environ.get("PROGRAMFILES", r"C:\Program Files")

    candidates = [
        os.path.join(prog86, r"Microsoft\Edge\Application\msedge.exe"),
        os.path.join(prog64, r"Microsoft\Edge\Application\msedge.exe"),
        os.path.join(local_app, r"Microsoft\Edge\Application\msedge.exe"),
        os.path.join(prog64, r"Google\Chrome\Application\chrome.exe"),
        os.path.join(prog86, r"Google\Chrome\Application\chrome.exe"),
        os.path.join(local_app, r"Google\Chrome\Application\chrome.exe"),
    ]
    for path in candidates:
        if path and os.path.exists(path):
            return path
    return None


class RK98ThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address,
        RequestHandlerClass,
        engine: LedEngine,
        ui_dir: str,
        shutdown_event: threading.Event,
    ) -> None:
        self.engine = engine
        self.ui_dir = ui_dir
        self.shutdown_event = shutdown_event
        self.client_lock = threading.Lock()
        self.active_sse_clients = 0
        self.had_sse_client = False
        self.last_client_disconnect_ts = 0.0
        super().__init__(server_address, RequestHandlerClass)

    def register_sse_client(self) -> None:
        with self.client_lock:
            self.active_sse_clients += 1
            self.had_sse_client = True

    def unregister_sse_client(self) -> None:
        with self.client_lock:
            self.active_sse_clients = max(0, self.active_sse_clients - 1)
            if self.active_sse_clients == 0:
                self.last_client_disconnect_ts = time.monotonic()


class RK98RequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        # Giữ console sạch, không spam log từng static request
        return

    def _send_json(self, payload: Dict[str, Any], status: int = HTTPStatus.OK) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError):
            pass

    def _read_json_body(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0 or length > 2_000_000:
            return {}
        raw = self.rfile.read(length)
        if not raw:
            return {}
        try:
            parsed = json.loads(raw.decode("utf-8"))
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}

    def _serve_static(self, rel_path: str) -> None:
        clean = rel_path.lstrip("/") or "index.html"
        if clean == "":
            clean = "index.html"
        norm = os.path.normpath(clean)
        if norm.startswith("..") or os.path.isabs(norm):
            self.send_error(HTTPStatus.FORBIDDEN)
            return

        full_path = os.path.join(self.server.ui_dir, norm)  # type: ignore[attr-defined]
        if not os.path.isfile(full_path):
            self.send_error(HTTPStatus.NOT_FOUND)
            return

        ctype, _ = mimetypes.guess_type(full_path)
        if not ctype:
            ctype = "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype = f"{ctype}; charset=utf-8"

        try:
            with open(full_path, "rb") as f:
                data = f.read()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError):
            pass

    def _serve_sse(self) -> None:
        srv: RK98ThreadingHTTPServer = self.server  # type: ignore[assignment]
        engine = srv.engine
        try:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError):
            return

        srv.register_sse_client()
        last_ver = -1
        last_hb = time.monotonic()
        try:
            while not srv.shutdown_event.is_set():
                snap = engine.get_snapshot(include_meta=False)
                cur_ver = int(snap.get("version", 0))
                if cur_ver != last_ver:
                    last_ver = cur_ver
                    msg = f"data: {json.dumps(snap, ensure_ascii=False)}\n\n".encode("utf-8")
                    self.wfile.write(msg)
                    self.wfile.flush()
                    last_hb = time.monotonic()

                changed, new_ver = engine.wait_for_update(last_ver, timeout=0.6)
                if not changed and (time.monotonic() - last_hb) >= 12.0:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    last_hb = time.monotonic()
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError):
            pass
        finally:
            srv.unregister_sse_client()

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        engine: LedEngine = self.server.engine  # type: ignore[attr-defined]

        if path == "/api/bootstrap":
            self._send_json(engine.get_snapshot(include_meta=True))
        elif path == "/api/state":
            self._send_json(engine.get_snapshot(include_meta=False))
        elif path == "/api/keyboard/layout":
            self._send_json({"ok": True, "keyboard": engine.get_active_keyboard_layout()})
        elif path == "/api/profiles/export":
            self._send_json(engine.export_profiles_payload())
        elif path == "/api/events":
            self._serve_sse()
        elif path in ("/", "/index.html", "/style.css", "/app.js"):
            self._serve_static("index.html" if path == "/" else path)
        else:
            self._serve_static(path)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        body = self._read_json_body()
        engine: LedEngine = self.server.engine  # type: ignore[attr-defined]

        ok = False
        msg = "Endpoint không tồn tại."
        extra: Dict[str, Any] = {}

        if path == "/api/device/scan":
            ok, msg = engine.refresh_devices(
                include_all=body.get("include_all"),
                auto_connect=bool(body.get("auto_connect", False)),
                quiet=False,
            )
        elif path == "/api/device/connect":
            idx = body.get("index")
            ok, msg = engine.connect_device(
                index=int(idx) if idx is not None else None,
                path=body.get("path"),
            )
        elif path == "/api/device/disconnect":
            ok, msg = engine.disconnect_device()
        elif path == "/api/power":
            if "on" in body:
                ok, msg = engine.set_power(bool(body["on"]))
            else:
                ok, msg = engine.toggle_led_power()
        elif path == "/api/lighting":
            ok, msg = engine.update_lighting(
                mode_code=body.get("mode_code"),
                speed=body.get("speed"),
                brightness=body.get("brightness"),
                r=body.get("r"),
                g=body.get("g"),
                b=body.get("b"),
                hex_color=body.get("hex_color"),
                rainbow=body.get("rainbow"),
                sleep_code=body.get("sleep_code"),
                explicit_mode_click=bool(body.get("explicit_mode_click", False)),
                from_slider=bool(body.get("from_slider", False)),
            )
        elif path == "/api/lighting/apply":
            ok, msg = engine.apply_now()
        elif path == "/api/profiles/select":
            ok, msg = engine.select_profile(str(body.get("name", "")), reason="Giao diện")
        elif path == "/api/profiles/save":
            ok, msg = engine.save_active_profile(body.get("name"))
        elif path == "/api/profiles/create":
            ok, msg = engine.create_profile(str(body.get("name", "")))
        elif path == "/api/profiles/rename":
            ok, msg = engine.rename_profile(str(body.get("old_name", "")), str(body.get("new_name", "")))
        elif path == "/api/profiles/delete":
            ok, msg = engine.delete_profile(str(body.get("name", "")))
        elif path == "/api/profiles/import":
            ok, msg = engine.import_profiles_payload(body)
        elif path == "/api/smart/mode":
            ok, msg = engine.set_smart_mode(str(body.get("mode", "off")))
        elif path == "/api/smart/prefs":
            ok, msg = engine.update_smart_prefs(body)
        elif path == "/api/smart/pomodoro":
            ok, msg = engine.pomodoro_action(str(body.get("action", "start")))
        elif path == "/api/smart/wpm/reset":
            ok, msg = engine.reset_wpm_stats()
        elif path == "/api/perkey/map":
            slots = body.get("slots", {})
            raw_b = body.get("brightness")
            b_val = int(raw_b) if raw_b is not None else None
            fmt_val = str(body["perkey_format"]) if body.get("perkey_format") else None
            ok, msg = engine.set_per_key_map(
                slots if isinstance(slots, dict) else {},
                send_now=bool(body.get("send_now", False)),
                brightness=b_val,
                perkey_format=fmt_val,
            )
        elif path == "/api/perkey/send":
            raw_b = body.get("brightness")
            b_val = int(raw_b) if raw_b is not None else None
            fmt_val = str(body["perkey_format"]) if body.get("perkey_format") else None
            if isinstance(body.get("slots"), dict):
                ok, msg = engine.set_per_key_map(
                    body["slots"],
                    send_now=True,
                    brightness=b_val,
                    perkey_format=fmt_val,
                )
            else:
                ok, msg = engine.send_per_key_to_keyboard(brightness=b_val, perkey_format=fmt_val)
        elif path == "/api/keyboard/select":
            ok, msg = engine.set_keyboard_model(str(body.get("model_id", "auto")))
            extra["active_layout"] = engine.get_active_keyboard_layout()
        elif path == "/api/keymap/map":
            ov = body.get("overrides", {})
            ok, msg = engine.set_keymap_map(
                ov if isinstance(ov, dict) else {},
                send_now=bool(body.get("send_now", False)),
            )
        elif path == "/api/keymap/send":
            if isinstance(body.get("overrides"), dict):
                ok, msg = engine.set_keymap_map(body["overrides"], send_now=True)
            else:
                ok, msg = engine.send_keymap_to_keyboard()
        elif path == "/api/keymap/reset":
            ok, msg = engine.reset_keymap(send_now=bool(body.get("send_now", True)))
        elif path == "/api/automation":
            ok, msg = engine.update_automation(body)
        elif path == "/api/settings":
            ok, msg = engine.update_settings(body)
        elif path == "/api/raw/get":
            ok, msg, hex_s = engine.read_feature_report()
            extra["hex"] = hex_s
        elif path == "/api/raw/send":
            ok, msg = engine.send_raw_hex(str(body.get("hex", "")))
        elif path == "/api/notify":
            ok, msg = engine.trigger_flash_alert(
                hex_color=str(body.get("color", "#FF2D2D")),
                flashes=int(body.get("flashes", 3)),
            )
        elif path == "/api/system/shortcut":
            ok, msg = engine.create_shortcut_on_desktop()
        elif path == "/api/logs/clear":
            engine.clear_logs()
            ok, msg = True, "Đã xóa nhật ký HID."
        else:
            self._send_json({"ok": False, "msg": msg}, status=HTTPStatus.NOT_FOUND)
            return

        resp: Dict[str, Any] = {
            "ok": ok,
            "msg": msg,
            "state": engine.get_snapshot(include_meta=False),
        }
        resp.update(extra)
        self._send_json(resp)


class RK98DesktopApplication:
    """Điều phối Máy chủ cục bộ, Tray Icon, Global Hotkeys và Cửa sổ Liquid Glass."""

    def __init__(self, start_minimized: bool = False) -> None:
        self.start_minimized = start_minimized
        self.shutdown_event = threading.Event()
        self.server: Optional[RK98ThreadingHTTPServer] = None
        self.port: int = DEFAULT_PORT
        self._ui_lock = threading.Lock()
        self._browser_proc: Optional[subprocess.Popen] = None

        self.engine = LedEngine(
            on_tray_refresh=self._refresh_tray_tooltip,
            on_hotkey_toggle=self._set_hotkeys_enabled,
            script_path=os.path.abspath(__file__),
        )

        self.tray = WindowsTrayAndHotkeys(
            ico_path=os.path.join(APP_DIR, "rk98_tray.ico"),
            get_menu_state=self.engine.get_tray_state,
            on_open=self.open_ui_window,
            on_select_profile=lambda n: self.engine.select_profile(n, reason="System Tray"),
            on_select_smart_mode=lambda m: self.engine.set_smart_mode(m),
            on_set_brightness=lambda lvl: self.engine.set_brightness_direct(lvl),
            on_toggle_led=lambda: self.engine.toggle_led_power(),
            on_reconnect=lambda: self.engine.connect_best_safe(),
            on_exit=self.request_exit,
            on_hotkey_profile=lambda idx: self.engine.select_profile_by_index(idx),
            hotkeys_enabled=self.engine.hotkeys_enabled,
        )

    def _refresh_tray_tooltip(self) -> None:
        self.tray.update_tooltip(self.engine.get_tray_tooltip())

    def _set_hotkeys_enabled(self, enabled: bool) -> None:
        self.tray.set_hotkeys_enabled(enabled)

    def _start_http_server(self) -> int:
        for candidate_port in (DEFAULT_PORT, DEFAULT_PORT + 1, 0):
            try:
                srv = RK98ThreadingHTTPServer(
                    (DEFAULT_HOST, candidate_port),
                    RK98RequestHandler,
                    engine=self.engine,
                    ui_dir=UI_DIR,
                    shutdown_event=self.shutdown_event,
                )
                self.server = srv
                self.port = int(srv.server_address[1])
                t = threading.Thread(target=srv.serve_forever, name="RK98HttpServer", daemon=True)
                t.start()
                return self.port
            except OSError:
                continue
        raise RuntimeError("Không thể khởi tạo máy chủ HTTP cục bộ cho RK98 RGB Studio.")

    def open_ui_window(self) -> None:
        with self._ui_lock:
            if find_and_focus_ui_window():
                return

            url = f"http://{DEFAULT_HOST}:{self.port}/"
            browser_exe = find_app_browser_binary()
            if browser_exe:
                profile_dir = os.path.join(APP_DIR, ".edge_profile")
                os.makedirs(profile_dir, exist_ok=True)
                cmd = [
                    browser_exe,
                    f"--app={url}",
                    f"--user-data-dir={profile_dir}",
                    "--window-size=1320,860",
                    "--no-first-run",
                    "--no-default-browser-check",
                ]
                try:
                    self._browser_proc = subprocess.Popen(cmd, cwd=APP_DIR)
                    return
                except Exception:
                    pass

            webbrowser.open(url)

    def request_exit(self) -> None:
        self.shutdown_event.set()

    def run(self) -> None:
        self._start_http_server()
        self.engine.start()
        self.tray.start()
        self._refresh_tray_tooltip()

        # Tự động tìm & kết nối RK98 lúc khởi động
        if self.engine.auto_connect:
            self.engine.refresh_devices(auto_connect=True, quiet=False)
        else:
            self.engine.refresh_devices(auto_connect=False, quiet=False)

        if not self.start_minimized:
            self.open_ui_window()

        # Vòng chờ chính: tự thoát khi minimize_to_tray=False và người dùng đã đóng cửa sổ App
        try:
            while not self.shutdown_event.is_set():
                self.shutdown_event.wait(timeout=0.6)
                srv = self.server
                if srv is not None and not self.engine.minimize_to_tray:
                    with srv.client_lock:
                        should_auto_quit = (
                            srv.had_sse_client
                            and srv.active_sse_clients == 0
                            and (time.monotonic() - srv.last_client_disconnect_ts) >= 2.0
                        )
                    if should_auto_quit:
                        self.shutdown_event.set()
                        break
        except KeyboardInterrupt:
            self.shutdown_event.set()
        finally:
            self.shutdown()

    def shutdown(self) -> None:
        self.shutdown_event.set()
        if self.server is not None:
            try:
                self.server.shutdown()
                self.server.server_close()
            except Exception:
                pass
            self.server = None
        self.tray.stop()
        self.engine.stop()


if __name__ == "__main__":
    guard = SingleInstanceGuard()
    if not guard.acquire():
        guard.notify_existing(window_title="RK RGB Studio")
        sys.exit(0)

    try:
        start_min = "--minimized" in sys.argv
        desktop_app = RK98DesktopApplication(start_minimized=start_min)
        desktop_app.run()
    finally:
        guard.release()
