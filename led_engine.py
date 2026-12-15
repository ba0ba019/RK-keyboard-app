"""
Engine điều khiển & phân xử LED tập trung (Single-Writer) cho RK98 RGB Studio.
Đảm bảo zero-conflict giữa các chế độ RGB và cập nhật mượt trên luồng nền riêng.
"""

from __future__ import annotations

import collections
import colorsys
import copy
from datetime import datetime
import math
import threading
import time
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple
import winsound

from config_store import (
    CONFIG_PATH,
    export_profiles,
    import_profiles,
    load_config,
    save_config,
)
from rk98_hid import (
    ALL_MODES,
    COLOR_PRESETS,
    DEFAULT_FEATURE_LEN,
    EXTRA_MODES,
    KEYCODE_CATALOG,
    LEGACY_V1_TO_V2_SLOTS,
    PERKEY_FORMATS,
    PRIMARY_MODES,
    PROTOCOL_PROFILES,
    REPORT_ID_LED,
    RK98_LAYOUT,
    RK_MODIFIER_BITS,
    SLEEP_OPTIONS,
    HidDeviceInfo,
    RK98Controller,
    build_packet,
    decode_keymap_label,
    enumerate_hid_devices,
    list_rk_catalog_summary,
    load_rk_catalog,
    resolve_keyboard_layout,
)
from win_services import (
    SMART_MENU_ITEMS,
    AmbilightSampler,
    AudioPeakMeter,
    GpuMetricsReader,
    GpuSnapshot,
    SystemMetricsReader,
    WpmTracker,
    create_desktop_shortcut,
    get_foreground_app,
    get_idle_seconds,
    get_lock_key_states,
    is_windows_startup_enabled,
    set_windows_startup,
)


SPEED_LABELS: Dict[int, str] = {
    1: "Rất chậm",
    2: "Chậm",
    3: "Trung bình",
    4: "Nhanh",
    5: "Rất nhanh",
}

SMART_LABELS: Dict[str, str] = {
    "off": "Điều khiển thường",
    "audio": "Sóng nhạc hình Sin",
    "ambilight": "Screen Ambilight",
    "gpu": "LED theo GPU Usage",
    "sysmon": "Giám sát CPU / RAM",
    "pomodoro": "Đồng hồ Pomodoro",
    "wpm": "Tốc độ gõ WPM",
}


def rgb_to_hex(r: int, g: int, b: int) -> str:
    return f"#{max(0, min(255, int(r))):02X}{max(0, min(255, int(g))):02X}{max(0, min(255, int(b))):02X}"


def hex_to_rgb(hx: str) -> Optional[Tuple[int, int, int]]:
    s = str(hx or "").strip().lstrip("#")
    if len(s) != 6:
        return None
    try:
        return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)
    except ValueError:
        return None


def parse_hhmm(text: str) -> Optional[int]:
    try:
        parts = str(text).strip().split(":")
        if len(parts) != 2:
            return None
        hh, mm = int(parts[0]), int(parts[1])
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            return hh * 60 + mm
        return None
    except ValueError:
        return None


class LedEngine:
    """
    Bộ điều khiển trung tâm (Single-Writer) cho RK98 RGB Studio.

    Thứ tự ưu tiên phân xử LED (cao -> thấp):
      1. `off`: Tắt đèn chủ động (`power_on == False` hoặc `brightness == 0`)
      2. `smart`: Chế độ thông minh (`audio` / `ambilight` / `gpu` / `sysmon` / `pomodoro` / `wpm`)
      3. `perkey`: Ma trận 98 phím tùy chỉnh (`mode_code == 0x0E`)
      4. `app_sync`: Tự chuyển profile theo ứng dụng đang mở (khi bật & khớp rule)
      5. `schedule`: Lịch Ngày / Đêm (chỉ chạy khi App-Sync không giữ app khớp)
      6. `profile`: Chế độ Profile thủ công + lớp phủ giảm sáng khi rảnh (`idle_dim`)
    """

    def __init__(
        self,
        config_path: str = CONFIG_PATH,
        controller: Optional[RK98Controller] = None,
        on_tray_refresh: Optional[Callable[[], None]] = None,
        on_hotkey_toggle: Optional[Callable[[bool], None]] = None,
        script_path: Optional[str] = None,
    ) -> None:
        self._config_path = config_path
        self.cfg: Dict[str, Any] = load_config(config_path)
        self.controller: RK98Controller = controller if controller is not None else RK98Controller()
        self._on_tray_refresh = on_tray_refresh
        self._on_hotkey_toggle = on_hotkey_toggle
        self._script_path = script_path or ""

        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._wake_event = threading.Event()
        self._stop_event = threading.Event()
        self._worker_thread: Optional[threading.Thread] = None

        self._version: int = 1
        self._telemetry_version: int = 1
        self._log_seq: int = 0
        self._logs: Deque[Dict[str, Any]] = collections.deque(maxlen=200)

        # Kết nối HID
        self.devices: List[HidDeviceInfo] = []
        self.scan_all: bool = False

        # Nạp Profile & Settings từ config
        profiles = self.cfg.get("profiles", {})
        active_name = str(self.cfg.get("active_profile", "Làm việc"))
        if active_name not in profiles and profiles:
            active_name = next(iter(profiles))
            self.cfg["active_profile"] = active_name

        prof_data = profiles.get(active_name, {})
        settings = self.cfg.get("settings", {})
        smart_prefs = self.cfg.get("smart_prefs", {})
        app_sync_cfg = self.cfg.get("app_sync", {})
        sched_cfg = self.cfg.get("schedule", {})
        idle_cfg = self.cfg.get("idle_dim", {})

        self.active_profile: str = active_name
        self.mode_code: int = int(prof_data.get("mode", 0x11))
        self.speed: int = max(1, min(5, int(prof_data.get("speed", 3))))
        self.brightness: int = max(0, min(5, int(prof_data.get("brightness", 5))))
        self.last_nonzero_brightness: int = max(1, self.brightness or 5)
        self.power_on: bool = self.brightness > 0
        self.r: int = max(0, min(255, int(prof_data.get("r", 0))))
        self.g: int = max(0, min(255, int(prof_data.get("g", 212))))
        self.b: int = max(0, min(255, int(prof_data.get("b", 255))))
        self.rainbow: bool = bool(prof_data.get("rainbow", False))
        self.sleep_code: int = int(prof_data.get("sleep_code", 0x01))

        self.auto_send: bool = bool(settings.get("auto_send", True))
        self.keyboard_model: str = str(settings.get("keyboard_model", "auto"))
        self.profile_key: str = str(settings.get("profile_key", "rangoli_std"))
        self.sub_cmd: int = int(settings.get("sub_cmd", 0x01))
        self.perkey_format: str = str(settings.get("perkey_format", "hybrid_0x0E_0x06"))
        if self.perkey_format not in PERKEY_FORMATS:
            self.perkey_format = "hybrid_0x0E_0x06"
        self.perkey_brightness: int = max(1, min(5, int(settings.get("perkey_brightness", 5))))
        self.perkey_live_sync: bool = bool(settings.get("perkey_live_sync", False))
        self.layout_version: int = int(settings.get("layout_version", 1))
        self.minimize_to_tray: bool = bool(settings.get("minimize_to_tray", True))
        self.auto_connect: bool = bool(settings.get("auto_connect", True))
        self.hotkeys_enabled: bool = bool(settings.get("hotkeys_enabled", True))
        self.windows_startup: bool = is_windows_startup_enabled()

        # Trạng thái phân xử
        self.smart_mode: str = "off"
        self._paused_smart_before_off: Optional[str] = None
        self._is_idle_dimmed: bool = False
        self._pre_idle_brightness: int = max(1, self.brightness or 5)
        self._app_sync_matched_rule: bool = False
        self._last_app_sync_profile: Optional[str] = None
        self._pre_app_sync_profile: Optional[str] = None
        self._last_schedule_slot: Optional[str] = None
        self._active_schedule_slot: str = "day"
        self._fg_exe: str = ""
        self._fg_title: str = ""
        self._last_external_exe: str = ""
        self._idle_seconds: float = 0.0

        # Smart preferences
        self.audio_sens: float = float(smart_prefs.get("audio_sens", 2.0))
        self.audio_smooth: float = max(0.35, min(0.96, float(smart_prefs.get("audio_smooth", 0.84))))
        self.audio_tempo: float = max(0.25, min(1.80, float(smart_prefs.get("audio_tempo", 0.50))))
        self.audio_style: str = str(smart_prefs.get("audio_style", "custom"))
        self.audio_silence_off: bool = bool(smart_prefs.get("audio_silence_off", False))
        self._audio_last_ts: float = 0.0

        self.ambi_fps: int = max(2, min(8, int(smart_prefs.get("ambi_fps", 5))))
        self.ambi_sat: float = max(1.0, min(2.0, float(smart_prefs.get("ambi_sat", 1.35))))
        self.ambi_crop: bool = bool(smart_prefs.get("ambi_crop", True))
        self.ambi_floor: int = max(0, min(40, int(smart_prefs.get("ambi_floor", 10))))

        self.sysmon_metric: str = str(smart_prefs.get("sysmon_metric", "cpu"))
        self.gpu_metric: str = str(smart_prefs.get("gpu_metric", "load"))
        self.gpu_style: str = str(smart_prefs.get("gpu_style", "gradient"))
        if self.gpu_style not in ("gradient", "rainbow_speed"):
            self.gpu_style = "gradient"
        self.gpu_warn: int = max(20, min(85, int(smart_prefs.get("gpu_warn", 55))))
        self.gpu_hot: int = max(50, min(95, int(smart_prefs.get("gpu_hot", 82))))
        self.gpu_pulse_hot: bool = bool(smart_prefs.get("gpu_pulse_hot", True))
        self.gpu_color_low: str = str(smart_prefs.get("gpu_color_low", "#22C55E"))
        self.gpu_color_mid: str = str(smart_prefs.get("gpu_color_mid", "#F59E0B"))
        self.gpu_color_hot: str = str(smart_prefs.get("gpu_color_hot", "#EF4444"))

        self.pomo_work: int = max(1, min(90, int(smart_prefs.get("pomo_work", 25))))
        self.pomo_break: int = max(1, min(30, int(smart_prefs.get("pomo_break", 5))))
        self.pomo_beep: bool = bool(smart_prefs.get("pomo_beep", True))

        # Per-Key Map (slot -> (r, g, b)) + chuyển đổi tự động từ layout cũ v1 -> v2 (RK98-100K)
        self.per_key_colors: Dict[int, Tuple[int, int, int]] = {}
        raw_pk = self.cfg.get("per_key_colors", {})
        if isinstance(raw_pk, dict):
            migrated_flag = False
            for k_str, hx in raw_pk.items():
                try:
                    slot = int(k_str)
                    rgb = hex_to_rgb(str(hx))
                    if rgb is None:
                        continue
                    if self.layout_version < 2:
                        slot = LEGACY_V1_TO_V2_SLOTS.get(slot, slot)
                        migrated_flag = True
                    if 0 <= slot < 126:
                        self.per_key_colors[slot] = rgb
                except (TypeError, ValueError):
                    pass
            if self.layout_version < 2:
                self.layout_version = 2
                if migrated_flag or raw_pk:
                    self._persist_locked()
            if self.layout_version < 3:
                if self.perkey_format == "rangoli_custom":
                    self.perkey_format = "hybrid_0x0E_0x06"
                self.layout_version = 3
                self._persist_locked()

        # Services (chỉ khởi tạo AudioPeakMeter trên luồng worker!)
        self._audio_meter: Optional[AudioPeakMeter] = None
        self._ambi_sampler = AmbilightSampler()
        self._gpu_reader = GpuMetricsReader()
        self._sys_reader = SystemMetricsReader()
        self._wpm_tracker = WpmTracker()

        # Telemetry & runtime smoothers
        self._live_rgb: Tuple[int, int, int] = (self.r, self.g, self.b)
        self._audio_raw: float = 0.0
        self._audio_env: float = 0.0
        self._audio_peak_hold: float = 0.0
        self._audio_agc_ref: float = 0.25
        self._audio_phase: float = 0.0
        self._audio_hue_phase: float = 0.0
        self._audio_luma: float = 0.0
        self._audio_silent: bool = True

        self._ambi_rgb: Tuple[int, int, int] = (self.r, self.g, self.b)
        self._ambi_trail: Deque[Tuple[int, int, int]] = collections.deque(maxlen=24)

        self._gpu_snap = GpuSnapshot(False, "Đang kiểm tra GPU...", 0.0, 0.0, 0, 0, None, "N/A")
        self._gpu_history: Deque[float] = collections.deque([0.0] * 36, maxlen=36)
        self._gpu_hot_latched: bool = False

        self._cpu_pct: float = 0.0
        self._ram_pct: float = 0.0
        self._cpu_history: Deque[float] = collections.deque([0.0] * 36, maxlen=36)
        self._ram_history: Deque[float] = collections.deque([0.0] * 36, maxlen=36)

        self._wpm_val: int = 0
        self._wpm_smooth: float = 0.0
        self._wpm_history: Deque[int] = collections.deque([0] * 36, maxlen=36)
        self._lock_keys: Dict[str, bool] = get_lock_key_states()
        self._flash_until: float = 0.0

        self._pomo_running: bool = False
        self._pomo_phase: str = "work"
        self._pomo_prev_phase: str = "work"
        self._pomo_sessions: int = 0
        self._pomo_remaining_sec: int = self.pomo_work * 60
        self._pomo_alert_ticks: int = 0

        # Smart packet throttling (single writer)
        self._last_smart_sent_ts: float = 0.0
        self._last_smart_pkt: Optional[Tuple[int, int, int, bool, int, int, int]] = None

        # Khởi tạo hợp lệ các key automation nếu thiếu
        app_sync_cfg.setdefault("enabled", False)
        app_sync_cfg.setdefault("restore_on_unmatch", True)
        app_sync_cfg.setdefault("rules", [])
        sched_cfg.setdefault("enabled", False)
        sched_cfg.setdefault("day_time", "07:00")
        sched_cfg.setdefault("day_profile", self.active_profile)
        sched_cfg.setdefault("night_time", "22:00")
        sched_cfg.setdefault("night_profile", self.active_profile)
        idle_cfg.setdefault("enabled", False)
        idle_cfg.setdefault("minutes", 5)
        idle_cfg.setdefault("idle_brightness", 1)

        self._append_log("INFO", "Đã khởi động RK RGB Studio Engine (Multi-Keyboard & Single-Writer).")

    # ========================================================================
    # LIFECYCLE & STATE STREAMING
    # ========================================================================

    def start(self) -> None:
        if self._worker_thread is not None and self._worker_thread.is_alive():
            return
        self._stop_event.clear()
        self._worker_thread = threading.Thread(target=self._worker_loop, name="RK98EngineThread", daemon=True)
        self._worker_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        self._ambi_sampler.stop()
        if self._worker_thread is not None and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=2.5)
        self._worker_thread = None
        self._gpu_reader.close()
        self.controller.disconnect()
        save_config(self.cfg, self._config_path)

    def wait_for_update(self, last_seen_version: int, timeout: float = 1.0) -> Tuple[bool, int]:
        with self._cond:
            if self._version == last_seen_version:
                self._cond.wait(timeout=timeout)
            return self._version != last_seen_version, self._version

    def _bump_version(self, notify_tray: bool = False) -> None:
        with self._cond:
            self._version += 1
            self._cond.notify_all()
        if notify_tray and self._on_tray_refresh is not None:
            try:
                self._on_tray_refresh()
            except Exception:
                pass

    def _bump_telemetry(self) -> None:
        with self._cond:
            self._telemetry_version += 1
            self._version += 1
            self._cond.notify_all()

    def get_tray_state(self) -> Tuple[List[str], str, bool, str, int]:
        with self._lock:
            return (
                list(self.cfg.get("profiles", {}).keys()),
                self.active_profile,
                self.controller.is_connected,
                self.smart_mode,
                self.brightness if self.power_on else 0,
            )

    def _active_model_locked(self) -> Dict[str, Any]:
        dev = self.controller.device
        return resolve_keyboard_layout(
            vid=dev.vid if dev else None,
            pid=dev.pid if dev else None,
            override_model=self.keyboard_model,
        )

    def get_active_keyboard_layout(self) -> Dict[str, Any]:
        with self._lock:
            return self._active_model_locked()

    def get_tray_tooltip(self) -> str:
        with self._lock:
            dev = self.controller.device
            kb_name = dev.product if dev else self._active_model_locked().get("name", "RK")
            conn_txt = "Đã kết nối" if self.controller.is_connected else "Chưa kết nối"
            if not self.power_on or self.brightness == 0:
                mode_txt = "LED Tắt"
            elif self.smart_mode != "off":
                mode_txt = SMART_LABELS.get(self.smart_mode, self.smart_mode)
            elif self.mode_code == 0x0E:
                mode_txt = "Per-Key 0x0E"
            else:
                mode_txt = self.active_profile
            eff_b = self._effective_brightness()
            return f"RK RGB Studio · {kb_name} ({conn_txt}) | {mode_txt} | Sáng {eff_b}/5"

    def compute_owner(self) -> str:
        if not self.power_on or self.brightness <= 0:
            return "off"
        if self.smart_mode != "off":
            return "smart"
        if self._is_idle_dimmed:
            return "idle"
        if self.mode_code == 0x0E:
            return "perkey"
        if self.cfg["app_sync"].get("enabled") and self._app_sync_matched_rule:
            return "app_sync"
        if self.cfg["schedule"].get("enabled"):
            return "schedule"
        return "profile"

    def _effective_brightness(self) -> int:
        if not self.power_on or self.brightness <= 0:
            return 0
        if self._is_idle_dimmed and self.smart_mode == "off":
            return max(0, min(2, int(self.cfg["idle_dim"].get("idle_brightness", 1))))
        return self.brightness

    def _build_current_packet(self, brightness_override: Optional[int] = None) -> bytes:
        feat_len = self.controller.device.feature_len if self.controller.device else DEFAULT_FEATURE_LEN
        bright = self._effective_brightness() if brightness_override is None else max(0, min(5, int(brightness_override)))
        return build_packet(
            mode=self.mode_code,
            speed=self.speed,
            brightness=bright,
            r=self.r,
            g=self.g,
            b=self.b,
            rainbow=self.rainbow,
            sleep_code=self.sleep_code,
            sub_cmd=self.sub_cmd,
            profile=self.profile_key,
            length=feat_len,
        )

    def get_snapshot(self, include_meta: bool = False) -> Dict[str, Any]:
        with self._lock:
            dev = self.controller.device
            dev_dict = None
            if dev is not None:
                dev_dict = {
                    "vid": f"{dev.vid:04X}",
                    "pid": f"{dev.pid:04X}",
                    "product": dev.product,
                    "usage_page": f"{dev.usage_page:04X}",
                    "usage": f"{dev.usage:04X}",
                    "feature_len": dev.feature_len,
                    "path": dev.path,
                    "label": dev.display_label(),
                }

            devs_list = [
                {
                    "index": idx,
                    "vid": f"{d.vid:04X}",
                    "pid": f"{d.pid:04X}",
                    "product": d.product,
                    "usage_page": f"{d.usage_page:04X}",
                    "usage": f"{d.usage:04X}",
                    "feature_len": d.feature_len,
                    "is_unsafe_keyboard": d.is_unsafe_keyboard,
                    "path": d.path,
                    "label": d.display_label(),
                }
                for idx, d in enumerate(self.devices)
            ]

            pkt = self._build_current_packet()
            raw_hex = " ".join(f"{x:02X}" for x in pkt)
            owner = self.compute_owner()
            eff_bright = self._effective_brightness()
            pomo_total = (self.pomo_work if self._pomo_phase != "break" else self.pomo_break) * 60

            active_kb = self._active_model_locked()
            km_store = self.cfg.get("keymaps", {})
            raw_km = km_store.get(active_kb["id"], {}) if isinstance(km_store, dict) else {}
            if not isinstance(raw_km, dict):
                raw_km = {}

            data: Dict[str, Any] = {
                "version": self._version,
                "telemetry_version": self._telemetry_version,
                "connected": self.controller.is_connected,
                "device": dev_dict,
                "devices": devs_list,
                "keyboard": {
                    "id": active_kb["id"],
                    "pid": active_kb["pid"],
                    "name": active_kb["name"],
                    "form": active_kb["form"],
                    "key_count": active_kb["key_count"],
                    "keymap": active_kb["keymap"],
                    "light": active_kb["light"],
                    "rgb": active_kb["rgb"],
                    "auto_matched": active_kb["auto_matched"],
                    "w": active_kb["w"],
                    "h": active_kb["h"],
                },
                "scan_all": self.scan_all,
                "power_on": self.power_on,
                "led_owner": owner,
                "idle_dimmed": self._is_idle_dimmed,
                "effective_brightness": eff_bright,
                "active_profile": self.active_profile,
                "profiles": copy.deepcopy(self.cfg.get("profiles", {})),
                "mode_code": self.mode_code,
                "speed": self.speed,
                "brightness": self.brightness,
                "last_nonzero_brightness": self.last_nonzero_brightness,
                "r": self.r,
                "g": self.g,
                "b": self.b,
                "hex": rgb_to_hex(self.r, self.g, self.b),
                "rainbow": self.rainbow,
                "sleep_code": self.sleep_code,
                "raw_hex": raw_hex,
                "settings": {
                    "auto_send": self.auto_send,
                    "keyboard_model": self.keyboard_model,
                    "profile_key": self.profile_key,
                    "sub_cmd": self.sub_cmd,
                    "perkey_format": self.perkey_format,
                    "perkey_brightness": self.perkey_brightness,
                    "perkey_live_sync": self.perkey_live_sync,
                    "minimize_to_tray": self.minimize_to_tray,
                    "auto_connect": self.auto_connect,
                    "hotkeys_enabled": self.hotkeys_enabled,
                    "windows_startup": self.windows_startup,
                },
                "lock_keys": dict(self._lock_keys),
                "automation": {
                    "app_sync": {
                        "enabled": bool(self.cfg["app_sync"].get("enabled", False)),
                        "restore_on_unmatch": bool(self.cfg["app_sync"].get("restore_on_unmatch", True)),
                        "matched_rule": self._app_sync_matched_rule,
                        "matched_profile": self._last_app_sync_profile,
                        "rules": copy.deepcopy(self.cfg["app_sync"].get("rules", [])),
                        "fg_exe": self._fg_exe,
                        "fg_title": self._fg_title,
                        "last_external_exe": self._last_external_exe,
                    },
                    "schedule": {
                        "enabled": bool(self.cfg["schedule"].get("enabled", False)),
                        "day_time": str(self.cfg["schedule"].get("day_time", "07:00")),
                        "day_profile": str(self.cfg["schedule"].get("day_profile", self.active_profile)),
                        "night_time": str(self.cfg["schedule"].get("night_time", "22:00")),
                        "night_profile": str(self.cfg["schedule"].get("night_profile", self.active_profile)),
                        "active_slot": self._active_schedule_slot,
                    },
                    "idle_dim": {
                        "enabled": bool(self.cfg["idle_dim"].get("enabled", False)),
                        "minutes": int(self.cfg["idle_dim"].get("minutes", 5)),
                        "idle_brightness": int(self.cfg["idle_dim"].get("idle_brightness", 1)),
                        "idle_sec": int(self._idle_seconds),
                    },
                },
                "smart": {
                    "mode": self.smart_mode,
                    "label": SMART_LABELS.get(self.smart_mode, self.smart_mode),
                    "paused_before_off": self._paused_smart_before_off,
                    "prefs": {
                        "audio_sens": self.audio_sens,
                        "audio_smooth": self.audio_smooth,
                        "audio_tempo": self.audio_tempo,
                        "audio_style": self.audio_style,
                        "audio_silence_off": self.audio_silence_off,
                        "ambi_fps": self.ambi_fps,
                        "ambi_sat": self.ambi_sat,
                        "ambi_crop": self.ambi_crop,
                        "ambi_floor": self.ambi_floor,
                        "sysmon_metric": self.sysmon_metric,
                        "gpu_metric": self.gpu_metric,
                        "gpu_style": self.gpu_style,
                        "gpu_warn": self.gpu_warn,
                        "gpu_hot": self.gpu_hot,
                        "gpu_pulse_hot": self.gpu_pulse_hot,
                        "gpu_color_low": self.gpu_color_low,
                        "gpu_color_mid": self.gpu_color_mid,
                        "gpu_color_hot": self.gpu_color_hot,
                        "pomo_work": self.pomo_work,
                        "pomo_break": self.pomo_break,
                        "pomo_beep": self.pomo_beep,
                    },
                    "telemetry": {
                        "live_rgb": list(self._live_rgb),
                        "live_hex": rgb_to_hex(*self._live_rgb),
                        "audio": {
                            "raw": round(self._audio_raw, 4),
                            "env": round(self._audio_env, 4),
                            "peak_hold": round(self._audio_peak_hold, 4),
                            "luma": round(self._audio_luma, 4),
                            "phase": round(self._audio_phase, 4),
                            "silent": self._audio_silent,
                        },
                        "ambilight": {
                            "rgb": list(self._ambi_rgb),
                            "hex": rgb_to_hex(*self._ambi_rgb),
                            "trail": [rgb_to_hex(*c) for c in self._ambi_trail],
                        },
                        "gpu": {
                            "available": self._gpu_snap.available,
                            "name": self._gpu_snap.name,
                            "gpu_pct": round(self._gpu_snap.gpu_pct, 1),
                            "vram_pct": round(self._gpu_snap.vram_pct, 1),
                            "vram_used_mb": self._gpu_snap.vram_used_mb,
                            "vram_total_mb": self._gpu_snap.vram_total_mb,
                            "temp_c": self._gpu_snap.temp_c,
                            "power_w": self._gpu_snap.power_w,
                            "fan_pct": self._gpu_snap.fan_pct,
                            "clock_mhz": self._gpu_snap.clock_mhz,
                            "backend": self._gpu_snap.backend,
                            "hot_alert": self._gpu_hot_latched,
                            "history": [round(x, 1) for x in self._gpu_history],
                        },
                        "sysmon": {
                            "cpu_pct": round(self._cpu_pct, 1),
                            "ram_pct": round(self._ram_pct, 1),
                            "cpu_history": [round(x, 1) for x in self._cpu_history],
                            "ram_history": [round(x, 1) for x in self._ram_history],
                        },
                        "wpm": {
                            "wpm": self._wpm_val,
                            "smooth_wpm": round(self._wpm_smooth, 1),
                            "peak_wpm": self._wpm_tracker.peak_wpm,
                            "total_keys": self._wpm_tracker.total_keys,
                            "history": list(self._wpm_history),
                        },
                        "pomodoro": {
                            "running": self._pomo_running,
                            "phase": self._pomo_phase,
                            "remaining_sec": self._pomo_remaining_sec,
                            "total_sec": max(1, pomo_total),
                            "sessions": self._pomo_sessions,
                            "alert_ticks": self._pomo_alert_ticks,
                        },
                    },
                },
                "per_key": {
                    "slots": {str(slot): rgb_to_hex(*rgb) for slot, rgb in self.per_key_colors.items()},
                    "count": len(self.per_key_colors),
                    "active": (owner == "perkey"),
                    "brightness": self.perkey_brightness,
                    "format": self.perkey_format,
                    "live_keepalive": bool(PERKEY_FORMATS.get(self.perkey_format, {}).get("uses_live_keepalive", False)),
                },
                "keymap": {
                    "model_id": active_kb["id"],
                    "enabled": bool(active_kb.get("keymap", True)),
                    "overrides": copy.deepcopy(raw_km),
                    "count": len(raw_km),
                },
                "logs": list(self._logs),
            }

            if include_meta:
                data["meta"] = {
                    "primary_modes": PRIMARY_MODES,
                    "extra_modes": EXTRA_MODES,
                    "all_modes": ALL_MODES,
                    "color_presets": COLOR_PRESETS,
                    "sleep_options": [{"code": c, "label": lbl} for c, lbl in SLEEP_OPTIONS],
                    "protocol_profiles": {
                        k: {"label": str(v.get("label", k)), "desc": str(v.get("desc", ""))}
                        for k, v in PROTOCOL_PROFILES.items()
                    },
                    "perkey_formats": {
                        k: {
                            "label": str(v.get("label", k)),
                            "desc": str(v.get("desc", "")),
                            "uses_live_keepalive": bool(v.get("uses_live_keepalive", False)),
                        }
                        for k, v in PERKEY_FORMATS.items()
                    },
                    "smart_labels": SMART_LABELS,
                    "smart_menu_items": [{"id": k, "label": lbl} for k, lbl in SMART_MENU_ITEMS],
                    "speed_labels": SPEED_LABELS,
                    "active_layout": active_kb,
                    "keyboard_catalog": list_rk_catalog_summary(),
                    "keycodes": KEYCODE_CATALOG,
                    "modifier_bits": RK_MODIFIER_BITS,
                    "rk98_layout": [
                        [
                            {
                                "label": lbl,
                                "w": w_u,
                                "slot": slot,
                                "groups": list(groups),
                                "row_span": row_span,
                            }
                            for lbl, w_u, slot, groups, row_span in row
                        ]
                        for row in RK98_LAYOUT
                    ],
                }
            return data

    # ========================================================================
    # LOGGING & CONFIG PERSISTENCE
    # ========================================================================

    def _append_log(self, tag: str, msg: str, data: Optional[bytes] = None) -> None:
        with self._lock:
            self._log_seq += 1
            entry = {
                "id": self._log_seq,
                "ts": datetime.now().strftime("%H:%M:%S"),
                "tag": tag,
                "msg": msg,
                "hex": " ".join(f"{b:02X}" for b in data) if data else "",
            }
            self._logs.append(entry)

    def clear_logs(self) -> None:
        with self._lock:
            self._logs.clear()
        self._bump_version()

    def _persist_locked(self) -> None:
        self.cfg["active_profile"] = self.active_profile
        self.cfg["settings"] = {
            "auto_send": self.auto_send,
            "keyboard_model": self.keyboard_model,
            "profile_key": self.profile_key,
            "sub_cmd": self.sub_cmd,
            "perkey_format": self.perkey_format,
            "perkey_brightness": self.perkey_brightness,
            "perkey_live_sync": self.perkey_live_sync,
            "layout_version": self.layout_version,
            "minimize_to_tray": self.minimize_to_tray,
            "auto_connect": self.auto_connect,
            "hotkeys_enabled": self.hotkeys_enabled,
        }
        self.cfg["smart_prefs"] = {
            "audio_sens": self.audio_sens,
            "audio_smooth": self.audio_smooth,
            "audio_tempo": self.audio_tempo,
            "audio_style": self.audio_style,
            "audio_silence_off": self.audio_silence_off,
            "ambi_fps": self.ambi_fps,
            "ambi_sat": self.ambi_sat,
            "ambi_crop": self.ambi_crop,
            "ambi_floor": self.ambi_floor,
            "sysmon_metric": self.sysmon_metric,
            "gpu_metric": self.gpu_metric,
            "gpu_style": self.gpu_style,
            "gpu_warn": self.gpu_warn,
            "gpu_hot": self.gpu_hot,
            "gpu_pulse_hot": self.gpu_pulse_hot,
            "gpu_color_low": self.gpu_color_low,
            "gpu_color_mid": self.gpu_color_mid,
            "gpu_color_hot": self.gpu_color_hot,
            "pomo_work": self.pomo_work,
            "pomo_break": self.pomo_break,
            "pomo_beep": self.pomo_beep,
        }
        self.cfg["per_key_colors"] = {str(s): rgb_to_hex(*rgb) for s, rgb in self.per_key_colors.items()}
        save_config(self.cfg, self._config_path)

    # ========================================================================
    # DEVICE CONNECTION ACTIONS
    # ========================================================================

    def refresh_devices(
        self,
        include_all: Optional[bool] = None,
        auto_connect: bool = False,
        quiet: bool = False,
    ) -> Tuple[bool, str]:
        with self._lock:
            if include_all is not None:
                self.scan_all = bool(include_all)
            scan_all = self.scan_all

        found = enumerate_hid_devices(include_all=scan_all)
        with self._lock:
            self.devices = found
            safe_list = [d for d in found if not d.is_unsafe_keyboard]

        if not found:
            msg = "Không tìm thấy bàn phím Royal Kludge (VID 258A/320F)."
            if not quiet:
                self._append_log("WARN", msg)
            self._bump_version(notify_tray=True)
            return False, msg

        if not quiet:
            self._append_log("INFO", f"Tìm thấy {len(found)} HID interface ({len(safe_list)} cổng an toàn).")

        if auto_connect and safe_list:
            return self.connect_device(found.index(safe_list[0]))

        self._bump_version(notify_tray=True)
        return True, f"Đã quét {len(found)} HID interface."

    def connect_best_safe(self) -> Tuple[bool, str]:
        return self.refresh_devices(auto_connect=True, quiet=False)

    def connect_device(self, index: Optional[int] = None, path: Optional[str] = None) -> Tuple[bool, str]:
        with self._lock:
            devs = list(self.devices)

        if not devs:
            devs = enumerate_hid_devices(include_all=self.scan_all)
            with self._lock:
                self.devices = devs

        target: Optional[HidDeviceInfo] = None
        if path:
            target = next((d for d in devs if d.path == path), None)
        elif index is not None and 0 <= index < len(devs):
            target = devs[index]
        else:
            safe = [d for d in devs if not d.is_unsafe_keyboard]
            target = safe[0] if safe else (devs[0] if devs else None)

        if target is None:
            msg = "Không tìm thấy interface HID phù hợp để kết nối."
            self._append_log("ERR", msg)
            self._bump_version(notify_tray=True)
            return False, msg

        ok, msg = self.controller.connect(target)
        self._append_log("RX" if ok else "ERR", msg)
        if ok:
            with self._lock:
                smart_now = self.smart_mode
            if smart_now == "off":
                self._transmit_current_manual(force=True)
            else:
                with self._lock:
                    self._last_smart_pkt = None
                self._wake_event.set()
        self._bump_version(notify_tray=True)
        return ok, msg

    def disconnect_device(self) -> Tuple[bool, str]:
        self.controller.disconnect()
        msg = "Đã ngắt kết nối bàn phím RK98."
        self._append_log("INFO", msg)
        self._bump_version(notify_tray=True)
        return True, msg

    # ========================================================================
    # HARDWARE TRANSMIT HELPERS
    # ========================================================================

    def _transmit_current_manual(
        self,
        force: bool = True,
        brightness_override: Optional[int] = None,
        perkey_init: bool = True,
        log_tx: bool = True,
    ) -> Tuple[bool, str]:
        with self._lock:
            eff_mode = self.mode_code
            eff_b = self._effective_brightness() if brightness_override is None else max(0, min(5, int(brightness_override)))
            pk_copy = dict(self.per_key_colors)
            sleep_c = self.sleep_code
            prof_k = self.profile_key
            sub_c = self.sub_cmd
            pk_fmt = self.perkey_format
            pkt = self._build_current_packet(brightness_override=eff_b)
            is_conn = self.controller.is_connected

        if not is_conn:
            return False, "Chưa kết nối bàn phím RK98."

        if eff_mode == 0x0E and eff_b > 0:
            ok, msg = self.controller.send_per_key_colors(
                pk_copy,
                brightness=eff_b,
                sleep_code=sleep_c,
                profile=prof_k,
                sub_cmd=sub_c,
                perkey_format=pk_fmt,
                include_mode_init=perkey_init,
            )
            if log_tx or not ok:
                self._append_log("TX" if ok else "ERR", msg)
        else:
            ok, msg = self.controller.send_feature_report(pkt, force=force)
            if log_tx or not ok:
                self._append_log("TX" if ok else "ERR", msg, pkt)

        if not ok and not self.controller.is_connected:
            self._append_log("WARN", "Mất kết nối HID, chờ cắm lại hoặc tự động kết nối.")
        return ok, msg

    def _send_smart_override(
        self,
        mode: int,
        speed: int,
        bright: int,
        r: int,
        g: int,
        b: int,
        rainbow: bool = False,
        min_interval: float = 0.05,
        delta_thresh: int = 3,
        force: bool = False,
    ) -> None:
        if not self.controller.is_connected:
            return

        now = time.monotonic()
        with self._lock:
            last_pkt = self._last_smart_pkt
            last_ts = self._last_smart_sent_ts
            sleep_c = self.sleep_code
            sub_c = self.sub_cmd
            prof_k = self.profile_key

        if not force:
            if (now - last_ts) < min_interval:
                return
            if last_pkt is not None:
                lmode, lspd, lb, lrb, lr, lg, lblue = last_pkt
                if (
                    lmode == mode
                    and lspd == speed
                    and lb == bright
                    and lrb == rainbow
                    and abs(lr - r) < delta_thresh
                    and abs(lg - g) < delta_thresh
                    and abs(lblue - b) < delta_thresh
                ):
                    return

        dev = self.controller.device
        feat_len = dev.feature_len if dev is not None else DEFAULT_FEATURE_LEN
        pkt = build_packet(
            mode=mode,
            speed=speed,
            brightness=bright,
            r=r,
            g=g,
            b=b,
            rainbow=rainbow,
            sleep_code=sleep_c,
            sub_cmd=sub_c,
            profile=prof_k,
            length=feat_len,
        )
        ok, msg = self.controller.send_feature_report(pkt, force=force, dedupe_window=0.0 if min_interval < 0.1 else 0.15)
        with self._lock:
            if ok:
                self._last_smart_sent_ts = now
                self._last_smart_pkt = (mode, speed, bright, rainbow, r, g, b)
                self._live_rgb = (r, g, b)
            elif not self.controller.is_connected:
                self._append_log("WARN", msg)
                self._bump_version(notify_tray=True)

    # ========================================================================
    # MANUAL LED, COLOR & POWER ACTIONS
    # ========================================================================

    def set_power(self, on: Optional[bool] = None) -> Tuple[bool, str]:
        with self._lock:
            target = (not self.power_on) if on is None else bool(on)
            self._is_idle_dimmed = False
            if not target:
                if self.smart_mode != "off":
                    self._paused_smart_before_off = self.smart_mode
                    self.smart_mode = "off"
                    self._ambi_sampler.stop()
                if self.brightness > 0:
                    self.last_nonzero_brightness = self.brightness
                self.brightness = 0
                self.power_on = False
                ok, msg = self._transmit_current_manual(force=True, brightness_override=0)
                self._bump_version(notify_tray=True)
                return ok, "Đã tắt đèn LED RK98." if ok else msg

            # Bật LED lại
            self.power_on = True
            restored = max(1, self.last_nonzero_brightness or 5)
            self.brightness = restored
            paused = self._paused_smart_before_off
            self._paused_smart_before_off = None

        if paused:
            return self.set_smart_mode(paused)

        ok, msg = self._transmit_current_manual(force=True)
        self._bump_version(notify_tray=True)
        return ok, f"Đã bật LED mức {restored}/5." if ok else msg

    def toggle_led_power(self) -> Tuple[bool, str]:
        with self._lock:
            currently_on = self.power_on and (self.brightness > 0 or self.smart_mode != "off")
        return self.set_power(not currently_on)

    def set_brightness_direct(self, level: int) -> Tuple[bool, str]:
        lvl = max(0, min(5, int(level)))
        if lvl == 0:
            return self.set_power(False)

        with self._lock:
            self._is_idle_dimmed = False
            self.power_on = True
            self.brightness = lvl
            self.last_nonzero_brightness = lvl
            if self.mode_code == 0x0E:
                self.perkey_brightness = lvl
                self._persist_locked()
            need_pk_init = self.mode_code == 0x0E and self.perkey_format in ("rangoli_custom", "legacy_18")
            smart_now = self.smart_mode

        if smart_now == "off":
            ok, msg = self._transmit_current_manual(force=True, perkey_init=need_pk_init)
        else:
            self._wake_event.set()
            ok, msg = True, f"Độ sáng Smart Mode: {lvl}/5"
        self._bump_version(notify_tray=True)
        return ok, f"Độ sáng: {lvl}/5 ({lvl * 20}%)" if ok else msg

    def update_lighting(
        self,
        *,
        mode_code: Optional[int] = None,
        speed: Optional[int] = None,
        brightness: Optional[int] = None,
        r: Optional[int] = None,
        g: Optional[int] = None,
        b: Optional[int] = None,
        hex_color: Optional[str] = None,
        rainbow: Optional[bool] = None,
        sleep_code: Optional[int] = None,
        explicit_mode_click: bool = False,
        from_slider: bool = False,
    ) -> Tuple[bool, str]:
        if hex_color is not None:
            parsed = hex_to_rgb(hex_color)
            if parsed is not None:
                r, g, b = parsed

        with self._lock:
            self._is_idle_dimmed = False
            mode_changed = mode_code is not None and int(mode_code) != self.mode_code

            if mode_code is not None:
                self.mode_code = int(mode_code) & 0xFF
            if speed is not None:
                self.speed = max(1, min(5, int(speed)))
            if brightness is not None:
                bval = max(0, min(5, int(brightness)))
                self.brightness = bval
                if bval > 0:
                    self.last_nonzero_brightness = bval
                    self.power_on = True
                    if self.mode_code == 0x0E:
                        self.perkey_brightness = bval
                else:
                    self.power_on = False
            elif explicit_mode_click and (not self.power_on or self.brightness == 0):
                self.brightness = max(1, self.last_nonzero_brightness or 5)
                self.power_on = True

            if r is not None:
                self.r = max(0, min(255, int(r)))
            if g is not None:
                self.g = max(0, min(255, int(g)))
            if b is not None:
                self.b = max(0, min(255, int(b)))
            if rainbow is not None:
                self.rainbow = bool(rainbow)
            if sleep_code is not None:
                self.sleep_code = int(sleep_code) & 0xFF

            # Chọn Mode thủ công dừng Smart Mode đang chạy để nhường quyền
            if explicit_mode_click or mode_changed:
                if self.smart_mode != "off":
                    self.smart_mode = "off"
                    self._ambi_sampler.stop()
                self._paused_smart_before_off = None

            smart_now = self.smart_mode
            should_transmit = (not from_slider) or self.auto_send
            pk_needs_init = mode_changed or self.perkey_format in ("rangoli_custom", "legacy_18")
            if smart_now == "off":
                self._live_rgb = (self.r, self.g, self.b)

        ok, msg = True, "Đã cập nhật thông số RGB."
        if smart_now == "off" and should_transmit and self.controller.is_connected:
            ok, msg = self._transmit_current_manual(
                force=(explicit_mode_click or not from_slider),
                perkey_init=pk_needs_init,
            )

        self._bump_version(notify_tray=bool(explicit_mode_click or brightness is not None))
        return ok, msg

    def apply_now(self) -> Tuple[bool, str]:
        with self._lock:
            if self.smart_mode != "off":
                self.smart_mode = "off"
                self._ambi_sampler.stop()
            self._paused_smart_before_off = None
            if not self.power_on and self.brightness == 0:
                self.brightness = max(1, self.last_nonzero_brightness or 5)
                self.power_on = True
            self._live_rgb = (self.r, self.g, self.b)

        ok, msg = self._transmit_current_manual(force=True)
        self._bump_version(notify_tray=True)
        return ok, msg

    # ========================================================================
    # PROFILES MANAGEMENT
    # ========================================================================

    def _current_profile_dict(self) -> Dict[str, Any]:
        return {
            "mode": self.mode_code,
            "speed": self.speed,
            "brightness": self.brightness if self.brightness > 0 else self.last_nonzero_brightness,
            "r": self.r,
            "g": self.g,
            "b": self.b,
            "rainbow": bool(self.rainbow),
            "sleep_code": self.sleep_code,
        }

    def select_profile(self, name: str, reason: str = "") -> Tuple[bool, str]:
        with self._lock:
            pdata = self.cfg.get("profiles", {}).get(name)
            if not isinstance(pdata, dict):
                return False, f"Không tìm thấy Profile '{name}'."

            if self.smart_mode != "off":
                self.smart_mode = "off"
                self._ambi_sampler.stop()
            self._paused_smart_before_off = None
            self._is_idle_dimmed = False

            self.active_profile = name
            self.cfg["active_profile"] = name
            self.mode_code = int(pdata.get("mode", 0x11))
            self.speed = max(1, min(5, int(pdata.get("speed", 3))))
            bval = max(0, min(5, int(pdata.get("brightness", 5))))
            self.brightness = bval
            if bval > 0:
                self.last_nonzero_brightness = bval
                self.power_on = True
            else:
                self.power_on = False

            self.r = max(0, min(255, int(pdata.get("r", 0))))
            self.g = max(0, min(255, int(pdata.get("g", 212))))
            self.b = max(0, min(255, int(pdata.get("b", 255))))
            self.rainbow = bool(pdata.get("rainbow", False))
            self.sleep_code = int(pdata.get("sleep_code", 0x01))
            self._live_rgb = (self.r, self.g, self.b)
            self._persist_locked()

        if reason:
            self._append_log("INFO", f"{reason}: chuyển sang Profile '{name}'.")

        ok, msg = True, f"Đã kích hoạt Profile '{name}'."
        if self.controller.is_connected:
            tx_ok, tx_msg = self._transmit_current_manual(force=True)
            if not tx_ok:
                ok, msg = tx_ok, tx_msg
        self._bump_version(notify_tray=True)
        return ok, msg

    def select_profile_by_index(self, idx: int) -> Tuple[bool, str]:
        with self._lock:
            names = list(self.cfg.get("profiles", {}).keys())
        if 0 <= idx < len(names):
            return self.select_profile(names[idx], reason="Phím tắt")
        return False, "Không có Profile ở vị trí này."

    def save_active_profile(self, name: Optional[str] = None) -> Tuple[bool, str]:
        with self._lock:
            target = (name or self.active_profile).strip()
            if not target:
                return False, "Tên Profile không hợp lệ."
            self.cfg["profiles"][target] = self._current_profile_dict()
            self.active_profile = target
            self._persist_locked()
        self._append_log("INFO", f"Đã lưu cấu hình hiện tại vào Profile '{target}'.")
        self._bump_version(notify_tray=True)
        return True, f"Đã lưu Profile '{target}'."

    def create_profile(self, name: str) -> Tuple[bool, str]:
        clean = str(name or "").strip()
        if not clean:
            return False, "Vui lòng nhập tên Profile."
        with self._lock:
            self.cfg["profiles"][clean] = self._current_profile_dict()
            self.active_profile = clean
            self._persist_locked()
        self._append_log("INFO", f"Đã tạo Profile mới '{clean}'.")
        self._bump_version(notify_tray=True)
        return True, f"Đã tạo Profile '{clean}'."

    def rename_profile(self, old_name: str, new_name: str) -> Tuple[bool, str]:
        old_clean = str(old_name or "").strip()
        new_clean = str(new_name or "").strip()
        if not old_clean or not new_clean:
            return False, "Tên Profile không hợp lệ."
        if old_clean == new_clean:
            return True, "Tên Profile giữ nguyên."

        with self._lock:
            profs = self.cfg.get("profiles", {})
            if old_clean not in profs:
                return False, f"Không tìm thấy Profile '{old_clean}'."
            if new_clean in profs:
                return False, f"Profile '{new_clean}' đã tồn tại."

            rebuilt: Dict[str, Any] = {}
            for k, v in profs.items():
                rebuilt[new_clean if k == old_clean else k] = v
            self.cfg["profiles"] = rebuilt
            if self.active_profile == old_clean:
                self.active_profile = new_clean

            for rule in self.cfg["app_sync"].get("rules", []):
                if rule.get("profile") == old_clean:
                    rule["profile"] = new_clean
            for skey in ("day_profile", "night_profile"):
                if self.cfg["schedule"].get(skey) == old_clean:
                    self.cfg["schedule"][skey] = new_clean

            self._persist_locked()

        self._append_log("INFO", f"Đã đổi tên Profile '{old_clean}' -> '{new_clean}'.")
        self._bump_version(notify_tray=True)
        return True, f"Đã đổi tên '{old_clean}' -> '{new_clean}'."

    def delete_profile(self, name: str) -> Tuple[bool, str]:
        clean = str(name or "").strip()
        with self._lock:
            profs = self.cfg.get("profiles", {})
            if len(profs) <= 1:
                return False, "Phải giữ lại ít nhất 1 Profile."
            if clean not in profs:
                return False, f"Không tìm thấy Profile '{clean}'."
            del profs[clean]
            if self.active_profile == clean:
                self.active_profile = next(iter(profs))
            fallback_name = next(iter(profs))
            for skey in ("day_profile", "night_profile"):
                if self.cfg["schedule"].get(skey) == clean:
                    self.cfg["schedule"][skey] = fallback_name
            self.cfg["app_sync"]["rules"] = [
                r for r in self.cfg["app_sync"].get("rules", []) if r.get("profile") != clean
            ]
            self._persist_locked()
        self._append_log("INFO", f"Đã xóa Profile '{clean}'.")
        self._bump_version(notify_tray=True)
        return True, f"Đã xóa Profile '{clean}'."

    def export_profiles_payload(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "version": 1,
                "active_profile": self.active_profile,
                "profiles": copy.deepcopy(self.cfg.get("profiles", {})),
                "per_key_colors": copy.deepcopy(self.cfg.get("per_key_colors", {})),
            }

    def import_profiles_payload(self, payload: Dict[str, Any]) -> Tuple[bool, str]:
        if not isinstance(payload, dict) or not isinstance(payload.get("profiles"), dict):
            return False, "File JSON không đúng định dạng Profile RK98."
        count = 0
        with self._lock:
            for name, pdata in payload["profiles"].items():
                if isinstance(name, str) and isinstance(pdata, dict):
                    self.cfg["profiles"][name] = copy.deepcopy(pdata)
                    count += 1
            if isinstance(payload.get("per_key_colors"), dict):
                self.cfg["per_key_colors"].update(payload["per_key_colors"])
                for k_str, hx in payload["per_key_colors"].items():
                    try:
                        rgb = hex_to_rgb(str(hx))
                        if rgb is not None:
                            self.per_key_colors[int(k_str)] = rgb
                    except (TypeError, ValueError):
                        pass
            if count == 0:
                return False, "Không tìm thấy Profile hợp lệ trong dữ liệu."
            self._persist_locked()
        self._append_log("INFO", f"Đã nhập {count} Profile từ JSON.")
        self._bump_version(notify_tray=True)
        return True, f"Đã nhập {count} Profile thành công."

    def export_profiles_to_file(self, filepath: str) -> Tuple[bool, str]:
        with self._lock:
            self._persist_locked()
            return export_profiles(self.cfg, filepath)

    def import_profiles_from_file(self, filepath: str) -> Tuple[bool, str]:
        with self._lock:
            ok, msg = import_profiles(self.cfg, filepath)
            if ok:
                for k_str, hx in self.cfg.get("per_key_colors", {}).items():
                    try:
                        rgb = hex_to_rgb(str(hx))
                        if rgb is not None:
                            self.per_key_colors[int(k_str)] = rgb
                    except (TypeError, ValueError):
                        pass
        self._bump_version(notify_tray=True)
        return ok, msg

    # ========================================================================
    # SMART MODES & TELEMETRY CONTROLS
    # ========================================================================

    def set_smart_mode(self, mode_key: str) -> Tuple[bool, str]:
        if mode_key not in SMART_LABELS:
            return False, f"Chế độ thông minh không hợp lệ: {mode_key}"

        with self._lock:
            prev = self.smart_mode
            self._ambi_sampler.stop()
            self._is_idle_dimmed = False
            self._last_smart_pkt = None
            self._paused_smart_before_off = None

            if mode_key == "off":
                self.smart_mode = "off"
                should_restore = prev != "off" and self.controller.is_connected
                if not self.power_on or self.brightness == 0:
                    should_restore = False
            else:
                if not self.power_on or self.brightness == 0:
                    self.brightness = max(1, self.last_nonzero_brightness or 5)
                    self.power_on = True
                self.smart_mode = mode_key
                should_restore = False

                if mode_key == "audio":
                    self._audio_env = 0.0
                    self._audio_raw = 0.0
                    self._audio_peak_hold = 0.0
                    self._audio_agc_ref = 0.25
                    self._audio_phase = 0.0
                    self._audio_luma = 0.22
                    self._audio_last_ts = time.monotonic()
                elif mode_key == "ambilight":
                    self._ambi_sampler.start(self.ambi_fps, self.ambi_sat, self.ambi_crop)
                elif mode_key == "gpu":
                    self._gpu_hot_latched = False

        if should_restore:
            self._transmit_current_manual(force=True)
        elif mode_key != "off":
            self._append_log("INFO", f"Bật hiệu ứng thông minh: {SMART_LABELS[mode_key]} (Đã khóa xung đột Profile/App-Sync).")
            self._wake_event.set()

        self._bump_version(notify_tray=True)
        return True, f"Chế độ: {SMART_LABELS[mode_key]}"

    def update_smart_prefs(self, prefs: Dict[str, Any]) -> Tuple[bool, str]:
        with self._lock:
            if "audio_sens" in prefs:
                self.audio_sens = max(0.5, min(4.5, float(prefs["audio_sens"])))
            if "audio_smooth" in prefs:
                self.audio_smooth = max(0.35, min(0.96, float(prefs["audio_smooth"])))
            if "audio_tempo" in prefs:
                self.audio_tempo = max(0.25, min(1.80, float(prefs["audio_tempo"])))
            if "audio_style" in prefs and prefs["audio_style"] in ("custom", "rainbow", "drift", "wave_perkey"):
                self.audio_style = str(prefs["audio_style"])
                self._last_smart_pkt = None
            if "audio_silence_off" in prefs:
                self.audio_silence_off = bool(prefs["audio_silence_off"])
            if "ambi_fps" in prefs:
                self.ambi_fps = max(2, min(8, int(prefs["ambi_fps"])))
            if "ambi_sat" in prefs:
                self.ambi_sat = max(1.0, min(2.0, float(prefs["ambi_sat"])))
            if "ambi_crop" in prefs:
                self.ambi_crop = bool(prefs["ambi_crop"])
            if "ambi_floor" in prefs:
                self.ambi_floor = max(0, min(40, int(prefs["ambi_floor"])))
            if "sysmon_metric" in prefs and prefs["sysmon_metric"] in ("cpu", "ram"):
                self.sysmon_metric = str(prefs["sysmon_metric"])
            if "gpu_metric" in prefs and prefs["gpu_metric"] in ("load", "temp", "vram"):
                self.gpu_metric = str(prefs["gpu_metric"])
                self._gpu_hot_latched = False
            if "gpu_style" in prefs and prefs["gpu_style"] in ("gradient", "rainbow_speed"):
                self.gpu_style = str(prefs["gpu_style"])
            if "gpu_warn" in prefs:
                self.gpu_warn = max(20, min(85, int(prefs["gpu_warn"])))
            if "gpu_hot" in prefs:
                self.gpu_hot = max(50, min(95, int(prefs["gpu_hot"])))
                if self.gpu_warn >= self.gpu_hot:
                    self.gpu_warn = max(20, self.gpu_hot - 10)
            if "gpu_pulse_hot" in prefs:
                self.gpu_pulse_hot = bool(prefs["gpu_pulse_hot"])
            for ck, attr in (("gpu_color_low", "gpu_color_low"), ("gpu_color_mid", "gpu_color_mid"), ("gpu_color_hot", "gpu_color_hot")):
                if ck in prefs and hex_to_rgb(str(prefs[ck])) is not None:
                    setattr(self, attr, str(prefs[ck]).strip().upper())
            if "pomo_work" in prefs:
                self.pomo_work = max(1, min(90, int(prefs["pomo_work"])))
                if not self._pomo_running and self._pomo_phase == "work":
                    self._pomo_remaining_sec = self.pomo_work * 60
            if "pomo_break" in prefs:
                self.pomo_break = max(1, min(30, int(prefs["pomo_break"])))
                if not self._pomo_running and self._pomo_phase == "break":
                    self._pomo_remaining_sec = self.pomo_break * 60
            if "pomo_beep" in prefs:
                self.pomo_beep = bool(prefs["pomo_beep"])

            if self.smart_mode == "ambilight":
                self._ambi_sampler.update_params(self.ambi_fps, self.ambi_sat, self.ambi_crop)
            self._persist_locked()

        self._wake_event.set()
        self._bump_version()
        return True, "Đã cập nhật cấu hình Smart Mode."

    def pomodoro_action(self, action: str) -> Tuple[bool, str]:
        need_activate_pomo = False
        with self._lock:
            if action == "start":
                if self._pomo_remaining_sec <= 0:
                    self._pomo_phase = "work"
                    self._pomo_prev_phase = "work"
                    self._pomo_remaining_sec = self.pomo_work * 60
                self._pomo_running = True
                need_activate_pomo = (self.smart_mode != "pomodoro")
            elif action == "pause":
                self._pomo_running = False
            elif action == "reset":
                self._pomo_running = False
                self._pomo_phase = "work"
                self._pomo_prev_phase = "work"
                self._pomo_remaining_sec = self.pomo_work * 60
            else:
                return False, f"Hành động Pomodoro không hợp lệ: {action}"

        if need_activate_pomo:
            self.set_smart_mode("pomodoro")
        else:
            self._bump_version()
        return True, f"Pomodoro: {action}"

    def reset_wpm_stats(self) -> Tuple[bool, str]:
        with self._lock:
            self._wpm_tracker.reset_stats()
            self._wpm_val = 0
            self._wpm_smooth = 0.0
            self._wpm_history = collections.deque([0] * 36, maxlen=36)
        self._bump_version()
        return True, "Đã đặt lại thống kê WPM."

    # ========================================================================
    # PER-KEY MATRIX (MODE 0x0E)
    # ========================================================================

    def set_per_key_map(
        self,
        slots: Dict[str, str],
        send_now: bool = False,
        brightness: Optional[int] = None,
        perkey_format: Optional[str] = None,
    ) -> Tuple[bool, str]:
        parsed: Dict[int, Tuple[int, int, int]] = {}
        for k_str, hx in slots.items():
            try:
                slot = int(k_str)
            except (TypeError, ValueError):
                continue
            rgb = hex_to_rgb(str(hx))
            if rgb is not None and 0 <= slot <= 125:
                parsed[slot] = rgb

        with self._lock:
            self.per_key_colors = parsed
            if brightness is not None:
                bval = max(1, min(5, int(brightness)))
                self.perkey_brightness = bval
                if self.mode_code == 0x0E:
                    self.brightness = bval
                    self.last_nonzero_brightness = bval
                    self.power_on = True
            fmt_changed = False
            if perkey_format is not None and perkey_format in PERKEY_FORMATS and perkey_format != self.perkey_format:
                self.perkey_format = perkey_format
                fmt_changed = True

            if send_now:
                self._persist_locked()
            else:
                live_auto = self.perkey_live_sync and self.smart_mode == "off" and self.controller.is_connected
                need_init = False
                if live_auto:
                    if self.mode_code != 0x0E or fmt_changed or not self.power_on or self.brightness == 0:
                        self.mode_code = 0x0E
                        self._is_idle_dimmed = False
                        self.power_on = True
                        self.brightness = self.perkey_brightness
                        self.last_nonzero_brightness = self.perkey_brightness
                        need_init = True
                self._persist_locked()

        if send_now:
            return self.send_per_key_to_keyboard()
        if live_auto:
            ok, msg = self._transmit_current_manual(force=True, perkey_init=need_init)
            self._bump_version(notify_tray=True)
            return ok, msg
        self._bump_version()
        return True, f"Đã lưu sơ đồ {len(parsed)} phím."

    def send_per_key_to_keyboard(
        self,
        brightness: Optional[int] = None,
        perkey_format: Optional[str] = None,
    ) -> Tuple[bool, str]:
        with self._lock:
            if brightness is not None:
                self.perkey_brightness = max(1, min(5, int(brightness)))
            if perkey_format is not None and perkey_format in PERKEY_FORMATS:
                self.perkey_format = perkey_format
            if self.smart_mode != "off":
                self.smart_mode = "off"
                self._ambi_sampler.stop()
            self._paused_smart_before_off = None
            self._is_idle_dimmed = False
            self.mode_code = 0x0E
            self.brightness = self.perkey_brightness
            self.last_nonzero_brightness = self.perkey_brightness
            self.power_on = True
            self._persist_locked()
            is_conn = self.controller.is_connected

        if not is_conn:
            self._bump_version(notify_tray=True)
            return False, "Đã lưu sơ đồ phím, nhưng chưa kết nối bàn phím RK98."

        ok, msg = self._transmit_current_manual(force=True, perkey_init=True)
        self._bump_version(notify_tray=True)
        return ok, msg

    # ========================================================================
    # MULTI-KEYBOARD MODEL & KEYMAP REMAPPING (0x0A, 0x09)
    # ========================================================================

    def set_keyboard_model(self, model_id: str) -> Tuple[bool, str]:
        req = str(model_id or "auto").strip().lower()
        models = load_rk_catalog().get("models", {})
        if req != "auto" and req not in models:
            return False, f"Không tìm thấy mẫu bàn phím '{model_id}'."
        with self._lock:
            self.keyboard_model = req
            self._persist_locked()
            kb = self._active_model_locked()
        self._append_log("INFO", f"Đã chuyển bố cục bàn phím: {kb['name']} ({kb['key_count']} phím).")
        self._bump_version(notify_tray=True)
        return True, f"Đã chọn mẫu {kb['name']} ({kb['form']} · {kb['key_count']} phím)."

    def _parsed_keymap_overrides_locked(self, active_kb: Dict[str, Any]) -> Dict[int, int]:
        km_store = self.cfg.get("keymaps", {})
        raw = km_store.get(active_kb["id"], {}) if isinstance(km_store, dict) else {}
        if not isinstance(raw, dict):
            return {}
        fn_slots = {int(k["slot"]) for k in active_kb.get("keys", []) if k.get("is_fn")}
        out: Dict[int, int] = {}
        for k_str, entry in raw.items():
            try:
                slot = int(k_str)
            except (TypeError, ValueError):
                continue
            if slot in fn_slots:
                continue
            code_val = entry.get("code") if isinstance(entry, dict) else entry
            try:
                out[slot] = int(code_val) & 0xFFFFFFFF
            except (TypeError, ValueError):
                continue
        return out

    def set_keymap_map(self, overrides: Dict[str, Any], send_now: bool = False) -> Tuple[bool, str]:
        with self._lock:
            active_kb = self._active_model_locked()
            by_slot = {int(k["slot"]): k for k in active_kb.get("keys", [])}
            clean: Dict[str, Dict[str, Any]] = {}
            skipped_fn = False
            for k_str, entry in overrides.items():
                try:
                    slot = int(k_str)
                except (TypeError, ValueError):
                    continue
                kinfo = by_slot.get(slot)
                if kinfo is None:
                    continue
                if kinfo.get("is_fn"):
                    skipped_fn = True
                    continue
                code_raw = entry.get("code") if isinstance(entry, dict) else entry
                try:
                    code_int = int(code_raw) & 0xFFFFFFFF
                except (TypeError, ValueError):
                    continue
                if code_int == int(kinfo.get("default_code", 0)):
                    continue
                lbl = str(entry.get("label", "")).strip() if isinstance(entry, dict) else ""
                clean[str(slot)] = {
                    "code": code_int,
                    "label": lbl or decode_keymap_label(code_int),
                }
            if not isinstance(self.cfg.get("keymaps"), dict):
                self.cfg["keymaps"] = {}
            self.cfg["keymaps"][active_kb["id"]] = clean
            self._persist_locked()

        if send_now:
            return self.send_keymap_to_keyboard()
        self._bump_version()
        note = " (giữ nguyên phím Fn để tránh khóa tổ hợp)" if skipped_fn else ""
        return True, f"Đã lưu Keymap ({len(clean)} phím tùy chỉnh){note}."

    def send_keymap_to_keyboard(self) -> Tuple[bool, str]:
        with self._lock:
            active_kb = self._active_model_locked()
            if not active_kb.get("keymap", True):
                return False, f"Mẫu {active_kb['name']} chưa hỗ trợ Keymap."
            overrides = self._parsed_keymap_overrides_locked(active_kb)
            is_conn = self.controller.is_connected

        if not is_conn:
            return False, "Đã lưu bảng Keymap, nhưng chưa kết nối bàn phím RK."

        ok, msg = self.controller.send_keymap(active_kb["keys"], overrides)
        self._append_log("TX" if ok else "ERR", msg)
        self._bump_version()
        return ok, msg

    def reset_keymap(self, send_now: bool = True) -> Tuple[bool, str]:
        with self._lock:
            active_kb = self._active_model_locked()
            if not isinstance(self.cfg.get("keymaps"), dict):
                self.cfg["keymaps"] = {}
            self.cfg["keymaps"][active_kb["id"]] = {}
            self._persist_locked()
            is_conn = self.controller.is_connected

        if send_now and is_conn:
            ok, msg = self.controller.send_keymap(active_kb["keys"], {})
            self._append_log("TX" if ok else "ERR", msg)
            self._bump_version()
            return ok, msg

        self._bump_version()
        return True, f"Đã đặt lại Keymap {active_kb['name']} về mặc định."

    # ========================================================================
    # AUTOMATION & SETTINGS & RAW HID
    # ========================================================================

    def update_automation(self, payload: Dict[str, Any]) -> Tuple[bool, str]:
        with self._lock:
            if "app_sync" in payload and isinstance(payload["app_sync"], dict):
                a = payload["app_sync"]
                if "enabled" in a:
                    self.cfg["app_sync"]["enabled"] = bool(a["enabled"])
                if "restore_on_unmatch" in a:
                    self.cfg["app_sync"]["restore_on_unmatch"] = bool(a["restore_on_unmatch"])
                if "rules" in a and isinstance(a["rules"], list):
                    clean_rules = []
                    for r in a["rules"]:
                        if isinstance(r, dict) and str(r.get("match", "")).strip() and r.get("profile") in self.cfg["profiles"]:
                            clean_rules.append({"match": str(r["match"]).strip(), "profile": str(r["profile"])})
                    self.cfg["app_sync"]["rules"] = clean_rules
                self._last_app_sync_profile = None
                self._app_sync_matched_rule = False

            if "schedule" in payload and isinstance(payload["schedule"], dict):
                s = payload["schedule"]
                if "enabled" in s:
                    self.cfg["schedule"]["enabled"] = bool(s["enabled"])
                if "day_time" in s and parse_hhmm(str(s["day_time"])) is not None:
                    self.cfg["schedule"]["day_time"] = str(s["day_time"]).strip()
                if "night_time" in s and parse_hhmm(str(s["night_time"])) is not None:
                    self.cfg["schedule"]["night_time"] = str(s["night_time"]).strip()
                if "day_profile" in s and s["day_profile"] in self.cfg["profiles"]:
                    self.cfg["schedule"]["day_profile"] = s["day_profile"]
                if "night_profile" in s and s["night_profile"] in self.cfg["profiles"]:
                    self.cfg["schedule"]["night_profile"] = s["night_profile"]
                self._last_schedule_slot = None

            if "idle_dim" in payload and isinstance(payload["idle_dim"], dict):
                i = payload["idle_dim"]
                if "enabled" in i:
                    self.cfg["idle_dim"]["enabled"] = bool(i["enabled"])
                if "minutes" in i:
                    self.cfg["idle_dim"]["minutes"] = max(1, min(60, int(i["minutes"])))
                if "idle_brightness" in i:
                    self.cfg["idle_dim"]["idle_brightness"] = max(0, min(2, int(i["idle_brightness"])))
                self._is_idle_dimmed = False

            self._persist_locked()

        self._wake_event.set()
        self._bump_version()
        return True, "Đã lưu cấu hình tự động hóa."

    def update_settings(self, payload: Dict[str, Any]) -> Tuple[bool, str]:
        retransmit = False
        startup_msg: Optional[str] = None
        hotkey_changed: Optional[bool] = None

        with self._lock:
            if "auto_send" in payload:
                self.auto_send = bool(payload["auto_send"])
            if "profile_key" in payload and payload["profile_key"] in PROTOCOL_PROFILES:
                self.profile_key = str(payload["profile_key"])
                retransmit = (self.smart_mode == "off")
            if "sub_cmd" in payload:
                val = payload["sub_cmd"]
                self.sub_cmd = int(val, 16) if isinstance(val, str) else int(val)
                retransmit = (self.smart_mode == "off")
            if "perkey_format" in payload and payload["perkey_format"] in PERKEY_FORMATS:
                self.perkey_format = str(payload["perkey_format"])
                retransmit = (self.smart_mode == "off" and self.mode_code == 0x0E)
            if "perkey_brightness" in payload:
                bval = max(1, min(5, int(payload["perkey_brightness"])))
                self.perkey_brightness = bval
                if self.mode_code == 0x0E and self.smart_mode == "off":
                    self.brightness = bval
                    self.last_nonzero_brightness = bval
                    self.power_on = True
                    retransmit = True
            if "keyboard_model" in payload:
                req = str(payload["keyboard_model"] or "auto").strip().lower()
                if req == "auto" or req in load_rk_catalog().get("models", {}):
                    self.keyboard_model = req
            if "perkey_live_sync" in payload:
                self.perkey_live_sync = bool(payload["perkey_live_sync"])
            if "minimize_to_tray" in payload:
                self.minimize_to_tray = bool(payload["minimize_to_tray"])
            if "auto_connect" in payload:
                self.auto_connect = bool(payload["auto_connect"])
            if "hotkeys_enabled" in payload:
                self.hotkeys_enabled = bool(payload["hotkeys_enabled"])
                hotkey_changed = self.hotkeys_enabled
            self._persist_locked()

        if "windows_startup" in payload and self._script_path:
            desired = bool(payload["windows_startup"])
            ok_st, msg_st = set_windows_startup(desired, self._script_path)
            with self._lock:
                self.windows_startup = is_windows_startup_enabled()
            startup_msg = msg_st
            self._append_log("INFO" if ok_st else "ERR", msg_st)

        if hotkey_changed is not None and self._on_hotkey_toggle is not None:
            try:
                self._on_hotkey_toggle(hotkey_changed)
            except Exception:
                pass

        if retransmit and self.controller.is_connected:
            self._transmit_current_manual(force=True)

        self._bump_version(notify_tray=True)
        return True, startup_msg or "Đã lưu cài đặt hệ thống."

    def read_feature_report(self) -> Tuple[bool, str, str]:
        ok, data, msg = self.controller.get_feature_report(REPORT_ID_LED)
        hex_s = " ".join(f"{b:02X}" for b in data) if ok else ""
        self._append_log("RX" if ok else "WARN", msg, data if ok else None)
        self._bump_version()
        return ok, msg, hex_s

    def send_raw_hex(self, hex_str: str) -> Tuple[bool, str]:
        cleaned = str(hex_str or "").replace("0x", " ").replace("0X", " ")
        for sep in (",", ":", ";", "\t", "\n", "\r"):
            cleaned = cleaned.replace(sep, " ")
        tokens = [t for t in cleaned.strip().split() if t]
        parsed: List[int] = []
        try:
            for tok in tokens:
                if len(tok) > 2 and len(tok) % 2 == 0:
                    for i in range(0, len(tok), 2):
                        parsed.append(int(tok[i : i + 2], 16))
                else:
                    parsed.append(int(tok, 16))
        except ValueError as exc:
            err = f"Chuỗi Hex không hợp lệ: {exc}"
            self._append_log("ERR", err)
            self._bump_version()
            return False, err

        if not parsed:
            return False, "Chưa nhập byte nào để gửi."

        dev = self.controller.device
        feat_len = dev.feature_len if dev is not None else DEFAULT_FEATURE_LEN
        buf = bytearray(feat_len)
        buf[: min(len(parsed), feat_len)] = bytes(parsed[:feat_len])
        ok, msg = self.controller.send_feature_report(bytes(buf), force=True)
        self._append_log("TX" if ok else "ERR", f"[RAW] {msg}", bytes(buf))
        self._bump_version()
        return ok, msg

    # ========================================================================
    # BACKGROUND WORKER LOOP (AUDIO / AMBILIGHT / GPU / SYSMON / WPM / AUTO)
    # ========================================================================

    def _compute_schedule_profile_locked(self) -> Tuple[str, Optional[str]]:
        day_m = parse_hhmm(str(self.cfg["schedule"].get("day_time", "07:00")))
        night_m = parse_hhmm(str(self.cfg["schedule"].get("night_time", "22:00")))
        if day_m is None or night_m is None:
            return "day", None
        now = datetime.now()
        cur_m = now.hour * 60 + now.minute
        if day_m < night_m:
            slot = "day" if (day_m <= cur_m < night_m) else "night"
        else:
            slot = "night" if (night_m <= cur_m < day_m) else "day"
        if not self.cfg["schedule"].get("enabled"):
            return slot, None
        target = str(self.cfg["schedule"].get("day_profile" if slot == "day" else "night_profile", ""))
        return slot, (target if target in self.cfg["profiles"] else None)

    def _automation_step(self) -> None:
        now = time.monotonic()

        # 0) Auto reconnect mỗi 3 giây nếu mất kết nối
        with self._lock:
            want_reconn = self.auto_connect and not self.controller.is_connected
        if want_reconn:
            if (now - getattr(self, "_last_reconn_try", 0.0)) >= 3.0:
                self._last_reconn_try = now
                self.refresh_devices(auto_connect=True, quiet=True)

        # 1) Lấy cửa sổ foreground + thời gian idle (bên ngoài lock)
        exe, title = get_foreground_app()
        idle_sec = get_idle_seconds()

        is_own_window = (
            exe.lower() in ("python.exe", "pythonw.exe")
            or "rk rgb studio" in title.lower()
            or "rk98 rgb studio" in title.lower()
        )

        switch_profile_to: Optional[Tuple[str, str]] = None
        idle_action: Optional[str] = None
        pomo_beep_flag = False
        pomo_changed = False

        with self._lock:
            self._fg_exe = exe
            self._fg_title = title
            self._idle_seconds = idle_sec
            if exe and not is_own_window:
                self._last_external_exe = exe

            auto_allowed = (self.smart_mode == "off" and self.power_on and self.brightness > 0)

            # 2) App-Sync (Priority 3 - chỉ kiểm tra khi không phải chính cửa sổ RK98 Studio)
            if self.cfg["app_sync"].get("enabled") and auto_allowed:
                if not is_own_window:
                    haystack = f"{exe} {title}".lower()
                    matched_prof: Optional[str] = None
                    for rule in self.cfg["app_sync"].get("rules", []):
                        pat = str(rule.get("match", "")).strip().lower()
                        if pat and pat in haystack:
                            matched_prof = str(rule.get("profile", ""))
                            break

                    if matched_prof and matched_prof in self.cfg["profiles"]:
                        self._app_sync_matched_rule = True
                        if matched_prof != self._last_app_sync_profile:
                            if self._last_app_sync_profile is None:
                                self._pre_app_sync_profile = self.active_profile
                            self._last_app_sync_profile = matched_prof
                            if matched_prof != self.active_profile:
                                switch_profile_to = (matched_prof, f"App-Sync ({exe})")
                    else:
                        was_matched = self._app_sync_matched_rule
                        self._app_sync_matched_rule = False
                        if was_matched and self._last_app_sync_profile is not None:
                            self._last_app_sync_profile = None
                            if self.cfg["app_sync"].get("restore_on_unmatch", True):
                                _slot, sched_target = self._compute_schedule_profile_locked()
                                restore_target = sched_target or self._pre_app_sync_profile
                                if restore_target and restore_target in self.cfg["profiles"] and restore_target != self.active_profile:
                                    switch_profile_to = (restore_target, "App-Sync (Khôi phục)")
                            self._pre_app_sync_profile = None
            else:
                self._app_sync_matched_rule = False

            # 3) Schedule (Priority 4 - không đè khi App-Sync đang giữ app khớp)
            slot, sched_target = self._compute_schedule_profile_locked()
            self._active_schedule_slot = slot
            if switch_profile_to is None and self.cfg["schedule"].get("enabled") and auto_allowed and not self._app_sync_matched_rule:
                if slot != self._last_schedule_slot:
                    self._last_schedule_slot = slot
                    if sched_target and sched_target != self.active_profile:
                        switch_profile_to = (sched_target, "Lịch Ngày/Đêm")

            # 4) Idle Dimming (chỉ phủ brightness khi Smart Mode tắt)
            if self.cfg["idle_dim"].get("enabled") and self.controller.is_connected and auto_allowed and switch_profile_to is None:
                thresh_sec = max(1, int(self.cfg["idle_dim"].get("minutes", 5))) * 60
                idle_b = max(0, min(2, int(self.cfg["idle_dim"].get("idle_brightness", 1))))
                if not self._is_idle_dimmed and idle_sec >= thresh_sec and self.brightness > idle_b:
                    self._is_idle_dimmed = True
                    idle_action = "dim"
                elif self._is_idle_dimmed and idle_sec < 3.0:
                    self._is_idle_dimmed = False
                    idle_action = "restore"
            elif self._is_idle_dimmed and not self.cfg["idle_dim"].get("enabled"):
                self._is_idle_dimmed = False
                idle_action = "restore"

            # 5) Pomodoro 1s countdown
            if self._pomo_running:
                pomo_changed = True
                if self._pomo_phase in ("work", "break"):
                    if self._pomo_remaining_sec > 0:
                        self._pomo_remaining_sec -= 1
                    if self._pomo_remaining_sec <= 0:
                        self._pomo_prev_phase = self._pomo_phase
                        self._pomo_phase = "alert"
                        self._pomo_alert_ticks = 8
                        if self._pomo_prev_phase == "work":
                            self._pomo_sessions += 1
                        pomo_beep_flag = self.pomo_beep
                elif self._pomo_phase == "alert":
                    self._pomo_alert_ticks -= 1
                    if self._pomo_alert_ticks <= 0:
                        next_phase = "break" if self._pomo_prev_phase == "work" else "work"
                        self._pomo_phase = next_phase
                        mins = self.pomo_break if next_phase == "break" else self.pomo_work
                        self._pomo_remaining_sec = max(1, mins) * 60

        if switch_profile_to is not None:
            self.select_profile(switch_profile_to[0], reason=switch_profile_to[1])
        elif idle_action == "dim":
            self._transmit_current_manual(force=True)
            self._append_log("INFO", f"Idle Dimming: giảm độ sáng sau {int(idle_sec)}s không thao tác.")
            self._bump_version(notify_tray=True)
        elif idle_action == "restore":
            self._transmit_current_manual(force=True)
            self._append_log("INFO", "Idle Dimming: khôi phục độ sáng khi có thao tác.")
            self._bump_version(notify_tray=True)

        if pomo_beep_flag:
            try:
                winsound.MessageBeep(winsound.MB_ICONASTERISK)
            except Exception:
                pass

        if pomo_changed:
            self._bump_telemetry()

    def _step_audio_sine_wave(self) -> None:
        if self._audio_meter is None:
            self._audio_meter = AudioPeakMeter()

        now = time.monotonic()
        raw_peak = self._audio_meter.get_peak()
        with self._lock:
            sens = self.audio_sens
            smooth = self.audio_smooth
            tempo = self.audio_tempo
            style = self.audio_style
            silence_off = self.audio_silence_off
            bright_cfg = max(1, self.brightness or 5)
            base_r, base_g, base_b = self.r, self.g, self.b
            active_kb = self._active_model_locked() if style == "wave_perkey" else None

        dt = 0.065 if self._audio_last_ts <= 0.0 else max(0.02, min(0.16, now - self._audio_last_ts))
        self._audio_last_ts = now

        # AGC chậm và êm giúp âm lượng thay đổi không gây giật sáng đột ngột
        self._audio_agc_ref = max(0.065, self._audio_agc_ref * 0.9985, raw_peak)
        scaled = (raw_peak * sens * 0.38) / max(0.065, self._audio_agc_ref * 0.88)
        target = min(1.0, max(0.0, scaled))
        if raw_peak < 0.008:
            target = 0.0

        # Asymmetric low-pass smoothing: nâng êm theo nhịp, nhả dài dịu mắt
        a_up = max(0.055, (1.02 - smooth) * 0.42 + 0.045)
        a_down = max(0.020, (1.02 - smooth) * 0.14 + 0.016)
        alpha = a_up if target > self._audio_env else a_down
        self._audio_env += (target - self._audio_env) * alpha
        self._audio_peak_hold = max(self._audio_env, self._audio_peak_hold * 0.968)

        silent = self._audio_env < 0.022
        # Tiến pha hình Sin chậm và đều theo nhịp tempo (mặc định ~0.50x = ~4.5-6s / chu kỳ)
        self._audio_phase += dt * (1.10 + 1.35 * self._audio_env) * tempo
        wave_norm = 0.5 + 0.5 * math.sin(self._audio_phase)

        if silent and silence_off:
            target_luma = 0.0
            hw_bright = 0
        else:
            hw_bright = bright_cfg
            if silent:
                target_luma = 0.16 + 0.08 * wave_norm
            else:
                # Giữ ánh nền ấm + biên độ sin nổi lên nhịp nhàng, không chớp tắt gắt
                base_floor = 0.25 + 0.43 * self._audio_env
                wave_swing = (0.14 + 0.22 * self._audio_env) * (wave_norm ** 1.2)
                target_luma = min(1.0, base_floor + wave_swing)

        # Low-pass tầng 2 cho độ sáng ra phần cứng để chuyển từng nấc 1..3 RGB siêu mượt
        self._audio_luma += (target_luma - self._audio_luma) * (0.35 if (silent and silence_off) else 0.18)
        luma = 0.0 if (silent and silence_off and self._audio_luma < 0.015) else self._audio_luma

        if luma <= 0.0:
            rgb = (0, 0, 0)
        elif style == "rainbow":
            hue = (self._audio_phase * 0.038) % 1.0
            rf, gf, bf = colorsys.hsv_to_rgb(hue, 0.92, 1.0)
            rgb = (
                max(0, min(255, int(round(rf * 255 * luma)))),
                max(0, min(255, int(round(gf * 255 * luma)))),
                max(0, min(255, int(round(bf * 255 * luma)))),
            )
        elif style == "drift":
            self._audio_hue_phase = (self._audio_hue_phase + dt * (0.025 + 0.055 * self._audio_env) * tempo) % 1.0
            rf, gf, bf = colorsys.hsv_to_rgb(self._audio_hue_phase, 0.90, 1.0)
            rgb = (
                max(0, min(255, int(round(rf * 255 * luma)))),
                max(0, min(255, int(round(gf * 255 * luma)))),
                max(0, min(255, int(round(bf * 255 * luma)))),
            )
        else:
            rgb = (
                max(0, min(255, int(round(base_r * luma)))),
                max(0, min(255, int(round(base_g * luma)))),
                max(0, min(255, int(round(base_b * luma)))),
            )

        with self._lock:
            self._audio_raw = raw_peak
            self._audio_silent = silent
            self._live_rgb = rgb

        if style == "wave_perkey" and active_kb is not None and active_kb.get("rgb", True) and self.controller.is_connected:
            # Sóng hình Sin trôi ngang từng cột phím qua Live RAM 0x06
            w_board = max(100, int(active_kb.get("w", 850)))
            pk_frame: Dict[int, Tuple[int, int, int]] = {}
            amp_env = 0.22 + 0.78 * self._audio_env
            for k in active_kb.get("keys", []):
                u = (int(k["x"]) + int(k["w"]) * 0.5) / w_board
                col_wave = 0.5 + 0.5 * math.sin(u * math.pi * 2.0 * 1.35 - self._audio_phase)
                k_luma = 0.0 if (luma <= 0.0) else min(1.0, (0.18 + 0.82 * col_wave) * amp_env * (0.45 + 0.55 * luma))
                if base_r + base_g + base_b < 20:
                    kr, kg, kb_c = 0, 212, 255
                else:
                    kr, kg, kb_c = base_r, base_g, base_b
                pk_frame[int(k["slot"])] = (
                    max(0, min(255, int(round(kr * k_luma)))),
                    max(0, min(255, int(round(kg * k_luma)))),
                    max(0, min(255, int(round(kb_c * k_luma)))),
                )
            self.controller.send_per_key_colors(
                pk_frame,
                brightness=bright_cfg,
                perkey_format="live_0x06",
                include_mode_init=False,
            )
        else:
            # Gửi Static 0x11 điều biến RGB ở ~15Hz giúp dải sóng Sin mượt mà, không nháy gắt
            self._send_smart_override(
                mode=0x11,
                speed=5,
                bright=hw_bright,
                r=rgb[0],
                g=rgb[1],
                b=rgb[2],
                rainbow=False,
                min_interval=0.06,
                delta_thresh=2,
            )
        self._bump_telemetry()

    def create_shortcut_on_desktop(self) -> Tuple[bool, str]:
        if not self._script_path:
            return False, "Không xác định được đường dẫn app.py."
        ico = self._config_path.replace("config.json", "rk98_tray.ico")
        ok, msg = create_desktop_shortcut(self._script_path, ico)
        self._append_log("INFO" if ok else "ERR", msg)
        self._bump_version()
        return ok, msg

    def trigger_flash_alert(self, hex_color: str = "#FF2D2D", flashes: int = 3) -> Tuple[bool, str]:
        """Nháy LED cảnh báo nhanh N lần rồi tự khôi phục trạng thái trước đó."""
        rgb = hex_to_rgb(hex_color) or (255, 45, 45)
        cnt = max(1, min(6, int(flashes)))
        if not self.controller.is_connected:
            return False, "Chưa kết nối bàn phím RK98."

        with self._lock:
            self._flash_until = time.monotonic() + cnt * 0.42 + 0.2

        def _flash_job() -> None:
            feat_len = self.controller.device.feature_len if self.controller.device else DEFAULT_FEATURE_LEN
            try:
                for _ in range(cnt):
                    if self._stop_event.is_set():
                        return
                    pkt_on = build_packet(0x11, 5, 5, *rgb, sleep_code=self.sleep_code, sub_cmd=self.sub_cmd, profile=self.profile_key, length=feat_len)
                    self.controller.send_feature_report(pkt_on, force=True, dedupe_window=0.0)
                    time.sleep(0.18)
                    pkt_off = build_packet(0x11, 5, 0, *rgb, sleep_code=self.sleep_code, sub_cmd=self.sub_cmd, profile=self.profile_key, length=feat_len)
                    self.controller.send_feature_report(pkt_off, force=True, dedupe_window=0.0)
                    time.sleep(0.18)
            finally:
                with self._lock:
                    self._flash_until = 0.0
                    self._last_smart_pkt = None
                    sm_now = self.smart_mode
                    pwr = self.power_on
                if sm_now == "off":
                    if pwr:
                        self._transmit_current_manual(force=True)
                else:
                    self._wake_event.set()
                self._bump_version()

        threading.Thread(target=_flash_job, name="RK98FlashAlert", daemon=True).start()
        self._append_log("INFO", f"Đang nháy LED thông báo {cnt} lần ({rgb_to_hex(*rgb)}).")
        self._bump_version()
        return True, f"Đã nháy thông báo {rgb_to_hex(*rgb)} ({cnt} lần)."

    def _step_ambilight(self) -> None:
        r, g, b = self._ambi_sampler.get_latest_rgb()
        with self._lock:
            floor_pct = self.ambi_floor
            bright = max(1, self.brightness or 5)
            min_int = max(0.08, 0.75 / self.ambi_fps)

        if floor_pct > 0:
            floor_v = int(round(floor_pct * 2.55))
            peak_ch = max(r, g, b)
            if peak_ch == 0:
                r, g, b = floor_v, floor_v, floor_v
            elif peak_ch < floor_v:
                scale = floor_v / peak_ch
                r = min(255, int(round(r * scale)))
                g = min(255, int(round(g * scale)))
                b = min(255, int(round(b * scale)))

        with self._lock:
            self._ambi_rgb = (r, g, b)
            self._ambi_trail.append((r, g, b))
            self._live_rgb = (r, g, b)

        self._send_smart_override(0x11, 5, bright, r, g, b, min_interval=min_int, delta_thresh=5)
        self._bump_telemetry()

    def _step_gpu(self) -> None:
        snap = self._gpu_reader.sample()
        with self._lock:
            metric = self.gpu_metric
            style = self.gpu_style
            warn_thresh = float(self.gpu_warn)
            hot_thresh = float(self.gpu_hot)
            pulse_hot = self.gpu_pulse_hot
            bright = max(1, self.brightness or 5)
            prev_latched = self._gpu_hot_latched
            c_low = hex_to_rgb(self.gpu_color_low) or (34, 197, 94)
            c_mid = hex_to_rgb(self.gpu_color_mid) or (245, 158, 11)
            c_hot = hex_to_rgb(self.gpu_color_hot) or (239, 68, 68)

        if metric == "temp":
            raw_val = float(snap.temp_c if snap.temp_c is not None else 40)
            ratio = max(0.0, min(1.0, (raw_val - 35.0) / 50.0))
            spark_val = max(0.0, min(100.0, raw_val))
            enter_t, exit_t = hot_thresh, hot_thresh - 5.0
            warn_val = min(hot_thresh - 5.0, max(35.0, warn_thresh))
            metric_val = raw_val
        elif metric == "vram":
            ratio = max(0.0, min(1.0, snap.vram_pct / 100.0))
            spark_val = snap.vram_pct
            enter_t, exit_t = hot_thresh, hot_thresh - 6.0
            warn_val = min(hot_thresh - 5.0, warn_thresh)
            metric_val = snap.vram_pct
        else:
            ratio = max(0.0, min(1.0, snap.gpu_pct / 100.0))
            spark_val = snap.gpu_pct
            enter_t, exit_t = hot_thresh, hot_thresh - 6.0
            warn_val = min(hot_thresh - 5.0, warn_thresh)
            metric_val = snap.gpu_pct

        # Hysteresis tránh giật đổi qua lại giữa 0x11 và 0x12 quanh ngưỡng nóng
        if not prev_latched and metric_val >= enter_t:
            hot_latched = True
        elif prev_latched and metric_val <= exit_t:
            hot_latched = False
        else:
            hot_latched = prev_latched

        # Nội suy 3 điểm màu tùy chỉnh: Thấp -> Cảnh báo (gpu_warn) -> Nóng (gpu_hot)
        base_floor = 35.0 if metric == "temp" else 0.0
        if metric_val <= warn_val:
            seg_t = max(0.0, min(1.0, (metric_val - base_floor) / max(1.0, warn_val - base_floor)))
            gr = int(round(c_low[0] + (c_mid[0] - c_low[0]) * seg_t))
            gg = int(round(c_low[1] + (c_mid[1] - c_low[1]) * seg_t))
            gb = int(round(c_low[2] + (c_mid[2] - c_low[2]) * seg_t))
        else:
            seg_t = max(0.0, min(1.0, (metric_val - warn_val) / max(1.0, hot_thresh - warn_val)))
            gr = int(round(c_mid[0] + (c_hot[0] - c_mid[0]) * seg_t))
            gg = int(round(c_mid[1] + (c_hot[1] - c_mid[1]) * seg_t))
            gb = int(round(c_mid[2] + (c_hot[2] - c_mid[2]) * seg_t))

        with self._lock:
            self._gpu_snap = snap
            self._gpu_hot_latched = hot_latched
            self._gpu_history.append(spark_val)
            self._live_rgb = (gr, gg, gb)

        if style == "rainbow_speed":
            dyn_spd = max(1, min(5, int(round(1 + ratio * 4))))
            self._send_smart_override(0x01, dyn_spd, bright, gr, gg, gb, rainbow=True, min_interval=0.45, delta_thresh=1)
        else:
            hw_mode = 0x12 if (hot_latched and pulse_hot) else 0x11
            hw_speed = 4 if hw_mode == 0x12 else 3
            self._send_smart_override(hw_mode, hw_speed, bright, gr, gg, gb, min_interval=0.35, delta_thresh=5)
        self._bump_telemetry()

    def _step_sysmon(self) -> None:
        cpu, ram = self._sys_reader.sample()
        with self._lock:
            metric = self.sysmon_metric
            bright = max(1, self.brightness or 5)
            self._cpu_pct = cpu
            self._ram_pct = ram
            self._cpu_history.append(cpu)
            self._ram_history.append(ram)

        val = cpu if metric == "cpu" else ram
        ratio = max(0.0, min(1.0, val / 100.0))
        hue = max(0.0, min(0.36, 0.36 * (1.0 - ratio)))
        rf, gf, bf = colorsys.hsv_to_rgb(hue, 0.95, 1.0)
        sr, sg, sb = int(round(rf * 255)), int(round(gf * 255)), int(round(bf * 255))

        with self._lock:
            self._live_rgb = (sr, sg, sb)

        self._send_smart_override(0x11, 3, bright, sr, sg, sb, min_interval=0.45, delta_thresh=6)
        self._bump_telemetry()

    def _step_pomodoro(self) -> None:
        with self._lock:
            phase = self._pomo_phase
            alert_ticks = self._pomo_alert_ticks
            bright = max(1, self.brightness or 4)

        if phase == "alert":
            rgb = (239, 68, 68) if (alert_ticks % 2 == 0) else (250, 204, 21)
            self._send_smart_override(0x11, 5, 5, *rgb, min_interval=0.35, delta_thresh=1, force=True)
        elif phase == "break":
            rgb = (56, 189, 248)
            self._send_smart_override(0x11, 2, bright, *rgb, min_interval=0.45, delta_thresh=4)
        else:
            rgb = (34, 197, 94)
            self._send_smart_override(0x11, 2, bright, *rgb, min_interval=0.45, delta_thresh=4)

        with self._lock:
            self._live_rgb = rgb
        self._bump_telemetry()

    def _step_wpm_led(self) -> None:
        with self._lock:
            wpm = self._wpm_val
            self._wpm_smooth += (float(wpm) - self._wpm_smooth) * 0.45
            self._wpm_history.append(wpm)
            bright = max(1, self.brightness or 5)

        ratio = max(0.0, min(1.0, self._wpm_smooth / 100.0))
        # Ocean blue (0.58) -> Emerald (0.34) -> Amber -> Red (0.0)
        hue = max(0.0, 0.58 - ratio * 0.58)
        rf, gf, bf = colorsys.hsv_to_rgb(hue, 1.0, 1.0)
        wr, wg, wb = int(round(rf * 255)), int(round(gf * 255)), int(round(bf * 255))

        with self._lock:
            self._live_rgb = (wr, wg, wb)

        self._send_smart_override(0x11, 5, bright, wr, wg, wb, min_interval=0.14, delta_thresh=5)
        self._bump_telemetry()

    def _worker_loop(self) -> None:
        last_auto_ts = 0.0
        last_smart_ts = 0.0
        last_wpm_poll_ts = 0.0
        last_bg_telemetry_ts = 0.0

        try:
            while not self._stop_event.is_set():
                now = time.monotonic()
                with self._lock:
                    sm = self.smart_mode

                # 1) Automation + Pomodoro 1Hz tick
                if (now - last_auto_ts) >= 1.0:
                    last_auto_ts = now
                    try:
                        self._automation_step()
                    except Exception as exc:
                        self._append_log("ERR", f"Lỗi automation tick: {exc}")

                # 2) WPM 25ms fast key sampler when WPM active
                if sm == "wpm" and (now - last_wpm_poll_ts) >= 0.025:
                    last_wpm_poll_ts = now
                    wpm = self._wpm_tracker.sample_wpm()
                    with self._lock:
                        self._wpm_val = wpm

                # 3) Smart Mode active tick
                if sm != "audio" and self._audio_meter is not None:
                    self._audio_meter.close()
                    self._audio_meter = None

                if sm != "off" and now >= self._flash_until:
                    if sm == "audio":
                        period = 0.062 if self.audio_style != "wave_perkey" else 0.085
                    elif sm == "ambilight":
                        with self._lock:
                            period = max(0.125, 1.0 / self.ambi_fps)
                    elif sm == "wpm":
                        period = 0.16
                    elif sm == "gpu":
                        period = 0.50
                    elif sm == "pomodoro":
                        period = 0.45
                    elif sm == "sysmon":
                        period = 0.75
                    else:
                        period = 0.50

                    if (now - last_smart_ts) >= period:
                        last_smart_ts = now
                        try:
                            if sm == "audio":
                                self._step_audio_sine_wave()
                            elif sm == "ambilight":
                                self._step_ambilight()
                            elif sm == "gpu":
                                self._step_gpu()
                            elif sm == "sysmon":
                                self._step_sysmon()
                            elif sm == "pomodoro":
                                self._step_pomodoro()
                            elif sm == "wpm":
                                self._step_wpm_led()
                        except Exception as exc:
                            self._append_log("ERR", f"Lỗi Smart Mode ({sm}): {exc}")

                # 3.5) Per-Key Live Keepalive (giữ RAM buffer 0x06 không bị firmware hoàn tác)
                pk_keepalive = False
                with self._lock:
                    if (
                        sm == "off"
                        and now >= self._flash_until
                        and self.controller.is_connected
                        and self.power_on
                        and self._effective_brightness() > 0
                        and self.mode_code == 0x0E
                        and PERKEY_FORMATS.get(self.perkey_format, {}).get("uses_live_keepalive", False)
                    ):
                        pk_keepalive = True
                if pk_keepalive:
                    last_pk_ts = getattr(self, "_last_perkey_keepalive_ts", 0.0)
                    if (now - last_pk_ts) >= 0.30:
                        self._last_perkey_keepalive_ts = now
                        try:
                            self._transmit_current_manual(force=True, perkey_init=False, log_tx=False)
                        except Exception:
                            pass

                # Cập nhật nền telemetry (GPU, CPU/RAM, Caps/Num Locks) mỗi 1.2s để Header & Dashboard luôn sống
                if (now - last_bg_telemetry_ts) >= 1.2:
                    last_bg_telemetry_ts = now
                    try:
                        locks = get_lock_key_states()
                        with self._lock:
                            self._lock_keys = locks
                        if sm not in ("gpu", "sysmon"):
                            snap = self._gpu_reader.sample()
                            cpu, ram = self._sys_reader.sample()
                            with self._lock:
                                self._gpu_snap = snap
                                self._cpu_pct = cpu
                                self._ram_pct = ram
                                if sm != "gpu":
                                    spark_v = float(snap.temp_c or 0) if self.gpu_metric == "temp" else (snap.vram_pct if self.gpu_metric == "vram" else snap.gpu_pct)
                                    self._gpu_history.append(spark_v)
                                if sm != "sysmon":
                                    self._cpu_history.append(cpu)
                                    self._ram_history.append(ram)
                            self._bump_telemetry()
                    except Exception:
                        pass

                # Chờ nhịp phù hợp (ngủ sâu hơn khi ở chế độ thường để gần 0% CPU)
                if sm == "audio":
                    wait_sec = 0.015
                elif sm == "wpm":
                    wait_sec = 0.020
                elif sm != "off":
                    wait_sec = 0.06
                elif pk_keepalive:
                    wait_sec = 0.18
                else:
                    wait_sec = 0.25

                if self._wake_event.wait(timeout=wait_sec):
                    self._wake_event.clear()
        finally:
            if self._audio_meter is not None:
                self._audio_meter.close()
                self._audio_meter = None
