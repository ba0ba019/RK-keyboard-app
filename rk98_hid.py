"""
Module giao tiếp USB HID trực tiếp trên Windows cho bàn phím cơ Royal Kludge RK98.
Sử dụng ctypes gọi trực tiếp setupapi.dll, hid.dll, kernel32.dll (không cần cài thư viện ngoài).
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
from functools import lru_cache
import json
import os
import threading
import time
from ctypes import wintypes
from typing import Any, Dict, List, Optional, Tuple


# ============================================================================
# CẤU HÌNH GIAO THỨC ROYAL KLUDGE (RANGOLI / MULTI-KEYBOARD RK)
# ============================================================================

APP_DIR: str = os.path.dirname(os.path.abspath(__file__))
CATALOG_PATH: str = os.path.join(APP_DIR, "rk_keyboards.json")
RK_VENDORS: Tuple[int, ...] = (0x258A, 0x320F)
HID_COL_OVERRIDES: Dict[Tuple[int, int], str] = {
    (0x258A, 0x0057): "&col06",
}
REPORT_ID_LED: int = 0x0A
DEFAULT_FEATURE_LEN: int = 65

# 8 chế độ đèn phổ biến hiển thị thành lưới nút lớn trên giao diện chính
PRIMARY_MODES: List[Dict[str, object]] = [
    {"id": "static",    "code": 0x11, "name": "Đơn sắc (Static)",           "sub": "Sáng cố định 1 màu"},
    {"id": "breathing", "code": 0x12, "name": "Nhịp thở (Breathing)",       "sub": "Sáng tắt nhịp nhàng"},
    {"id": "stream",    "code": 0x01, "name": "Sóng cầu vồng (Neon Stream)","sub": "Dòng chảy RGB liên tục"},
    {"id": "reactive",  "code": 0x14, "name": "Nhấn sáng / Tắt dần (Shadow)", "sub": "Phát sáng / tắt dần tại phím bấm"},
    {"id": "ripple",    "code": 0x02, "name": "Lan tỏa (Ripples Shining)",  "sub": "Sóng tỏa ra từ phím bấm"},
    {"id": "flash",     "code": 0x15, "name": "Tia sáng (Flash Away)",      "sub": "Tia chớp chạy ngang hàng phím"},
    {"id": "twinkle",   "code": 0x06, "name": "Sao lấp lánh (Twinkle)",     "sub": "Ánh sao nhấp nháy ngẫu nhiên"},
    {"id": "cycle",     "code": 0x13, "name": "Chu kỳ màu (Neon Cycle)",    "sub": "Đổi màu đồng bộ toàn phím"},
]

# Các chế độ hiệu ứng mở rộng chính thức của Royal Kludge
EXTRA_MODES: List[Dict[str, object]] = [
    {"id": "windmill",   "code": 0x03, "name": "Cối xay gió (Rotating Windmill)"},
    {"id": "sine",       "code": 0x04, "name": "Sóng Sin (Sine Wave)"},
    {"id": "roulette",   "code": 0x05, "name": "Vòng quay cầu vồng (Rainbow Roulette)"},
    {"id": "layer",      "code": 0x07, "name": "Tầng sáng (Layer Upon Layer)"},
    {"id": "rich",       "code": 0x08, "name": "Phú quý (Rich & Honored)"},
    {"id": "marquee",    "code": 0x09, "name": "Viền chạy (Marquee)"},
    {"id": "storm",      "code": 0x0A, "name": "Bão xoáy (Rotating Storm)"},
    {"id": "serpentine", "code": 0x0B, "name": "Rắn zíc-zắc (Serpentine)"},
    {"id": "snake",      "code": 0x0C, "name": "Rắn cổ điển (Retro Snake)"},
    {"id": "diagonal",   "code": 0x0D, "name": "Chuyển chéo (Diagonal)"},
    {"id": "custom",     "code": 0x0E, "name": "Tùy chỉnh từng phím (Custom)"},
    {"id": "ambilight",  "code": 0x0F, "name": "Ambilight"},
    {"id": "streamer",   "code": 0x10, "name": "Streamer"},
]

ALL_MODES: List[Dict[str, object]] = PRIMARY_MODES + EXTRA_MODES

COLOR_PRESETS: List[Tuple[str, str]] = [
    ("Đỏ",         "#FF2D2D"),
    ("Cam",        "#FF7A00"),
    ("Vàng",       "#FFD60A"),
    ("Xanh lá",    "#22C55E"),
    ("Cyan",       "#06B6D4"),
    ("Xanh dương", "#3B82F6"),
    ("Tím",        "#A855F7"),
    ("Trắng",      "#FFFFFF"),
]

SLEEP_OPTIONS: List[Tuple[int, str]] = [
    (0x01, "5 phút"),
    (0x02, "10 phút"),
    (0x03, "20 phút"),
    (0x04, "30 phút"),
    (0x05, "Không tắt"),
]

PROTOCOL_PROFILES: Dict[str, Dict[str, object]] = {
    "rangoli_std": {
        "label": "Rangoli Chuẩn 65B (Mode=5, Speed=7, Bright=8, RGB=9..11)",
        "mode": 5, "speed": 7, "brightness": 8, "r": 9, "g": 10, "b": 11,
        "rainbow": 12, "sleep": 13,
    },
    "rangoli_swap": {
        "label": "Rangoli Đổi Speed/Bright (Mode=5, Bright=7, Speed=8, RGB=9..11)",
        "mode": 5, "speed": 8, "brightness": 7, "r": 9, "g": 10, "b": 11,
        "rainbow": 12, "sleep": 13,
    },
    "rk_compact": {
        "label": "RK Rút gọn (Mode=5, Speed=6, Bright=7, RGB=8..10)",
        "mode": 5, "speed": 6, "brightness": 7, "r": 8, "g": 9, "b": 10,
        "rainbow": None, "sleep": None,
    },
}

# ============================================================================
# BẢNG MÃ PHÍM & BỘ TẢI DANH MỤC 100+ BÀN PHÍM ROYAL KLUDGE
# ============================================================================

RK_MODIFIER_BITS: List[Dict[str, Any]] = [
    {"bit": 0x010000, "id": "Key_Left_Control", "label": "Ctrl trái", "short": "LCtrl"},
    {"bit": 0x020000, "id": "Key_Left_Shift", "label": "Shift trái", "short": "LShift"},
    {"bit": 0x040000, "id": "Key_Left_Alt", "label": "Alt trái", "short": "LAlt"},
    {"bit": 0x080000, "id": "Key_Left_Super", "label": "Win trái", "short": "LWin"},
    {"bit": 0x100000, "id": "Key_Right_Control", "label": "Ctrl phải", "short": "RCtrl"},
    {"bit": 0x200000, "id": "Key_Right_Shift", "label": "Shift phải", "short": "RShift"},
    {"bit": 0x400000, "id": "Key_Right_Alt", "label": "Alt phải", "short": "RAlt"},
    {"bit": 0x800000, "id": "Key_Right_Super", "label": "Win phải", "short": "RWin"},
]

# Mã KeyCode 32-bit chuẩn Rangoli / SinoWealth (HID Usage << 8, Modifier bitmask << 16, Consumer 0x0100xxxx)
RK_KEYCODES: Dict[str, Tuple[int, str, str]] = {
    "Key_Disabled": (0x00000000, "Tắt phím", "special"),
    "Key_Escape": (0x2900, "Esc", "nav"),
    "Key_F1": (0x3A00, "F1", "nav"), "Key_F2": (0x3B00, "F2", "nav"),
    "Key_F3": (0x3C00, "F3", "nav"), "Key_F4": (0x3D00, "F4", "nav"),
    "Key_F5": (0x3E00, "F5", "nav"), "Key_F6": (0x3F00, "F6", "nav"),
    "Key_F7": (0x4000, "F7", "nav"), "Key_F8": (0x4100, "F8", "nav"),
    "Key_F9": (0x4200, "F9", "nav"), "Key_F10": (0x4300, "F10", "nav"),
    "Key_F11": (0x4400, "F11", "nav"), "Key_F12": (0x4500, "F12", "nav"),
    "Key_Print_Screen": (0x4600, "PrtSc", "nav"),
    "Key_Scroll_Lock": (0x4700, "ScrLk", "nav"),
    "Key_Pause": (0x4800, "Pause", "nav"),
    "Key_Insert": (0x4900, "Ins", "nav"),
    "Key_Home": (0x4A00, "Home", "nav"),
    "Key_Page_Up": (0x4B00, "PgUp", "nav"),
    "Key_Delete": (0x4C00, "Del", "nav"),
    "Key_End": (0x4D00, "End", "nav"),
    "Key_Page_Down": (0x4E00, "PgDn", "nav"),
    "Key_Right": (0x4F00, "→", "nav"),
    "Key_Left": (0x5000, "←", "nav"),
    "Key_Down": (0x5100, "↓", "nav"),
    "Key_Up": (0x5200, "↑", "nav"),
    "Key_1": (0x1E00, "1", "alpha"), "Key_2": (0x1F00, "2", "alpha"),
    "Key_3": (0x2000, "3", "alpha"), "Key_4": (0x2100, "4", "alpha"),
    "Key_5": (0x2200, "5", "alpha"), "Key_6": (0x2300, "6", "alpha"),
    "Key_7": (0x2400, "7", "alpha"), "Key_8": (0x2500, "8", "alpha"),
    "Key_9": (0x2600, "9", "alpha"), "Key_0": (0x2700, "0", "alpha"),
    "Key_A": (0x0400, "A", "alpha"), "Key_B": (0x0500, "B", "alpha"),
    "Key_C": (0x0600, "C", "alpha"), "Key_D": (0x0700, "D", "alpha"),
    "Key_E": (0x0800, "E", "alpha"), "Key_F": (0x0900, "F", "alpha"),
    "Key_G": (0x0A00, "G", "alpha"), "Key_H": (0x0B00, "H", "alpha"),
    "Key_I": (0x0C00, "I", "alpha"), "Key_J": (0x0D00, "J", "alpha"),
    "Key_K": (0x0E00, "K", "alpha"), "Key_L": (0x0F00, "L", "alpha"),
    "Key_M": (0x1000, "M", "alpha"), "Key_N": (0x1100, "N", "alpha"),
    "Key_O": (0x1200, "O", "alpha"), "Key_P": (0x1300, "P", "alpha"),
    "Key_Q": (0x1400, "Q", "alpha"), "Key_R": (0x1500, "R", "alpha"),
    "Key_S": (0x1600, "S", "alpha"), "Key_T": (0x1700, "T", "alpha"),
    "Key_U": (0x1800, "U", "alpha"), "Key_V": (0x1900, "V", "alpha"),
    "Key_W": (0x1A00, "W", "alpha"), "Key_X": (0x1B00, "X", "alpha"),
    "Key_Y": (0x1C00, "Y", "alpha"), "Key_Z": (0x1D00, "Z", "alpha"),
    "Key_Hyphen": (0x2D00, "-", "alpha"),
    "Key_Equals": (0x2E00, "=", "alpha"),
    "Key_Left_Bracket": (0x2F00, "[", "alpha"),
    "Key_Right_Bracket": (0x3000, "]", "alpha"),
    "Key_Back_Slash": (0x3100, "\\", "alpha"),
    "Key_Semi_Colon": (0x3300, ";", "alpha"),
    "Key_Quote": (0x3400, "'", "alpha"),
    "Key_Back_Quote": (0x3500, "`", "alpha"),
    "Key_Comma": (0x3600, ",", "alpha"),
    "Key_Dot": (0x3700, ".", "alpha"),
    "Key_Slash": (0x3800, "/", "alpha"),
    "Key_Left_Shift_Split": (0x6400, "<>", "alpha"),
    "Key_Enter": (0x2800, "Enter", "modifiers"),
    "Key_Backspace": (0x2A00, "Back", "modifiers"),
    "Key_Tab": (0x2B00, "Tab", "modifiers"),
    "Key_Space": (0x2C00, "Space", "modifiers"),
    "Key_Caps_Lock": (0x3900, "Caps", "modifiers"),
    "Key_Menu": (0x6500, "Menu", "modifiers"),
    "Key_Left_Control": (0x010000, "Ctrl", "modifiers"),
    "Key_Left_Shift": (0x020000, "Shift", "modifiers"),
    "Key_Left_Alt": (0x040000, "Alt", "modifiers"),
    "Key_Left_Super": (0x080000, "Win", "modifiers"),
    "Key_Right_Control": (0x100000, "RCtrl", "modifiers"),
    "Key_Right_Shift": (0x200000, "RShift", "modifiers"),
    "Key_Right_Alt": (0x400000, "RAlt", "modifiers"),
    "Key_Right_Super": (0x800000, "RWin", "modifiers"),
    "Key_Fn": (0xB000, "Fn", "special"),
    "Key_Num_Lock": (0x5300, "Num", "numpad"),
    "Key_Num_Divide": (0x5400, "Num /", "numpad"),
    "Key_Num_Multiply": (0x5500, "Num *", "numpad"),
    "Key_Num_Substract": (0x5600, "Num -", "numpad"),
    "Key_Num_Add": (0x5700, "Num +", "numpad"),
    "Key_Num_Enter": (0x5800, "Num Ent", "numpad"),
    "Key_Num_1": (0x5900, "Num 1", "numpad"), "Key_Num_2": (0x5A00, "Num 2", "numpad"),
    "Key_Num_3": (0x5B00, "Num 3", "numpad"), "Key_Num_4": (0x5C00, "Num 4", "numpad"),
    "Key_Num_5": (0x5D00, "Num 5", "numpad"), "Key_Num_6": (0x5E00, "Num 6", "numpad"),
    "Key_Num_7": (0x5F00, "Num 7", "numpad"), "Key_Num_8": (0x6000, "Num 8", "numpad"),
    "Key_Num_9": (0x6100, "Num 9", "numpad"), "Key_Num_0": (0x6200, "Num 0", "numpad"),
    "Key_Num_Decimal_Point": (0x6300, "Num .", "numpad"),
    "Multimedia_Play_Pause": (0x010000CD, "Play/Pause", "media"),
    "Multimedia_Stop": (0x010000B7, "Stop", "media"),
    "Multimedia_Previous": (0x010000B6, "Bài trước", "media"),
    "Multimedia_Next": (0x010000B5, "Bài sau", "media"),
    "Multimedia_Volume_Up": (0x010000E9, "Tăng âm", "media"),
    "Multimedia_Volume_Down": (0x010000EA, "Giảm âm", "media"),
    "Multimedia_Mute": (0x010000E2, "Tắt tiếng", "media"),
    "Key_Volume_Up": (0x010000E9, "Tăng âm", "media"),
    "Key_Volume_Down": (0x010000EA, "Giảm âm", "media"),
    "Key_Mute": (0x010000E2, "Tắt tiếng", "media"),
    "Key_Calculator": (0x01000192, "Máy tính", "shortcut"),
    "Shortcut_Explorer": (0x01000194, "Mở Explorer", "shortcut"),
    "Shortcut_Cut": (0x011B00, "Cắt (Ctrl+X)", "shortcut"),
    "Shortcut_Copy": (0x010600, "Sao chép (Ctrl+C)", "shortcut"),
    "Shortcut_Paste": (0x011900, "Dán (Ctrl+V)", "shortcut"),
    "Shortcut_Save": (0x011600, "Lưu (Ctrl+S)", "shortcut"),
    "Shortcut_Show_Desktop": (0x080700, "Về Desktop", "shortcut"),
    "Shortcut_Lock": (0x080F00, "Khóa Windows", "shortcut"),
    "Shortcut_Switch_Window": (0x042B00, "Đổi cửa sổ", "shortcut"),
    "Shortcut_Close_Window": (0x043D00, "Đóng (Alt+F4)", "shortcut"),
}

KEYCODE_CATALOG: List[Dict[str, Any]] = [
    {"id": kc, "code": val, "label": lbl, "cat": cat}
    for kc, (val, lbl, cat) in RK_KEYCODES.items()
    if kc not in ("Key_Fn", "Key_Volume_Up", "Key_Volume_Down", "Key_Mute")
]

_CODE_TO_LABEL: Dict[int, str] = {}
for _kc, (_val, _lbl, _cat) in RK_KEYCODES.items():
    if _val not in _CODE_TO_LABEL:
        _CODE_TO_LABEL[_val] = _lbl


def decode_keymap_label(code_val: int) -> str:
    if code_val == 0:
        return "Tắt"
    if code_val in _CODE_TO_LABEL:
        return _CODE_TO_LABEL[code_val]
    mods = [m["short"] for m in RK_MODIFIER_BITS if code_val & m["bit"]]
    base = code_val & 0xFFFF
    base_lbl = _CODE_TO_LABEL.get(base, f"0x{base:04X}")
    return "+".join([*mods, base_lbl]) if mods else f"0x{code_val:08X}"


@lru_cache(maxsize=1)
def load_rk_catalog() -> Dict[str, Any]:
    try:
        if os.path.exists(CATALOG_PATH):
            with open(CATALOG_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("models"), dict):
                return data
    except Exception:
        pass
    return {"version": 1, "default_model": "00c1", "models": {}}


def _infer_key_groups(key_code: str) -> List[str]:
    groups: List[str] = []
    if key_code == "Key_Escape" or (key_code.startswith("Key_F") and key_code[5:].isdigit()):
        groups.append("f_row")
    if key_code in ("Key_W", "Key_A", "Key_S", "Key_D"):
        groups.append("wasd")
    if key_code in ("Key_Up", "Key_Down", "Key_Left", "Key_Right"):
        groups.append("arrows")
    if key_code.startswith("Key_Num_"):
        groups.append("numpad")
    if key_code in (
        "Key_Tab", "Key_Caps_Lock", "Key_Left_Shift", "Key_Right_Shift",
        "Key_Left_Control", "Key_Right_Control", "Key_Left_Super", "Key_Right_Super",
        "Key_Left_Alt", "Key_Right_Alt", "Key_Fn", "Key_Enter", "Key_Backspace", "Key_Menu",
    ):
        groups.append("modifiers")
    if key_code in (
        "Key_Insert", "Key_Delete", "Key_Home", "Key_End", "Key_Page_Up", "Key_Page_Down",
        "Key_Print_Screen", "Key_Scroll_Lock", "Key_Pause",
    ):
        groups.append("nav")
    return groups


def resolve_keyboard_layout(
    vid: Optional[int] = None,
    pid: Optional[int] = None,
    override_model: str = "auto",
) -> Dict[str, Any]:
    """Trả về layout và metadata chuẩn hóa cho mẫu bàn phím RK đang kết nối hoặc người dùng chọn."""
    cat = load_rk_catalog()
    models = cat.get("models", {})

    chosen_id = "00c1"
    ov = str(override_model or "auto").strip().lower()
    if ov != "auto" and ov in models:
        chosen_id = ov
    elif pid is not None and (vid is None or vid in RK_VENDORS):
        pid_key = f"{int(pid):04x}"
        if pid_key in models:
            chosen_id = pid_key
    elif cat.get("default_model") in models:
        chosen_id = str(cat["default_model"])

    raw = models.get(chosen_id)
    if isinstance(raw, dict) and raw.get("keys"):
        raw_keys = raw["keys"]
        ys = sorted(int(k[3]) for k in raw_keys)
        row_anchors: List[int] = []
        for y in ys:
            if not row_anchors or abs(y - row_anchors[-1]) > 18:
                row_anchors.append(y)

        keys_out: List[Dict[str, Any]] = []
        for bi, kc, kx, ky, kw, kh in raw_keys:
            row_idx = min(range(len(row_anchors)), key=lambda i: abs(row_anchors[i] - int(ky)))
            default_code, label, _ = RK_KEYCODES.get(kc, (0, kc.replace("Key_", ""), "alpha"))
            keys_out.append({
                "slot": int(bi),
                "key_code": kc,
                "label": label,
                "default_code": default_code,
                "x": int(kx),
                "y": int(ky),
                "w": int(kw),
                "h": int(kh),
                "row": row_idx,
                "groups": _infer_key_groups(kc),
                "is_fn": kc == "Key_Fn",
            })

        return {
            "id": chosen_id,
            "pid": raw.get("pid", chosen_id.upper()),
            "vid": raw.get("vid", "258A"),
            "name": raw.get("name", f"RK {chosen_id.upper()}"),
            "form": raw.get("form", "Custom"),
            "key_count": len(keys_out),
            "keymap": bool(raw.get("keymap", True)),
            "light": bool(raw.get("light", True)),
            "rgb": bool(raw.get("rgb", True)),
            "w": int(raw.get("w", 850)),
            "h": int(raw.get("h", 290)),
            "auto_matched": (ov == "auto" and pid is not None and f"{int(pid):04x}" == chosen_id),
            "keys": keys_out,
        }

    # Fallback về RK98_LAYOUT tích hợp nếu rk_keyboards.json không tồn tại
    # ponytail: keeps single fallback path without duplicating 100-key JSON
    keys_fb: List[Dict[str, Any]] = []
    unit_px = 40
    row_gap = 42
    max_x = 19.5 * unit_px
    for r_idx, row in enumerate(RK98_LAYOUT):
        cur_x = 0.0
        for lbl, w_u, slot, groups, row_span in row:
            if slot >= 0:
                keys_fb.append({
                    "slot": slot,
                    "key_code": f"Key_{lbl}",
                    "label": lbl,
                    "default_code": 0,
                    "x": int(round(cur_x * unit_px)),
                    "y": r_idx * row_gap,
                    "w": int(round(w_u * unit_px)) - 4,
                    "h": int(row_span * row_gap) - 4,
                    "row": r_idx,
                    "groups": list(groups),
                    "is_fn": lbl == "Fn",
                })
            cur_x += w_u
    return {
        "id": "00c1",
        "pid": "00C1",
        "vid": "258A",
        "name": "RK98-100KRGB N",
        "form": "96%",
        "key_count": len(keys_fb),
        "keymap": True,
        "light": True,
        "rgb": True,
        "w": int(max_x),
        "h": len(RK98_LAYOUT) * row_gap,
        "auto_matched": True,
        "keys": keys_fb,
    }


def list_rk_catalog_summary() -> List[Dict[str, Any]]:
    cat = load_rk_catalog()
    items = []
    for k, m in cat.get("models", {}).items():
        items.append({
            "id": k,
            "pid": m.get("pid", k.upper()),
            "name": m.get("name", k.upper()),
            "form": m.get("form", "Other"),
            "key_count": int(m.get("key_count", len(m.get("keys", [])))),
            "rgb": bool(m.get("rgb", True)),
            "keymap": bool(m.get("keymap", True)),
        })
    items.sort(key=lambda x: (x["form"], x["name"], x["pid"]))
    return items


# Bố cục 100 phím chuẩn dự phòng cho Royal Kludge RK98-100KRGB (VID 0x258A / PID 0x00C1)
# Tổng chiều rộng mỗi hàng = 19.5u (78 quarter-units).
# Mỗi phần tử: (nhãn_phím, độ_rộng_u, bIndex_c1, nhóm_phím, row_span)
RK98_LAYOUT: List[List[Tuple[str, float, int, Tuple[str, ...], int]]] = [
    # Hàng 0: Hàng F + PrtSc / Del + cụm 4 phím điều hướng trên Numpad = 19.5u
    [
        ("Esc", 1.0, 0, ("f_row",), 1),
        ("F1", 1.0, 6, ("f_row",), 1), ("F2", 1.0, 12, ("f_row",), 1),
        ("F3", 1.0, 18, ("f_row",), 1), ("F4", 1.0, 24, ("f_row",), 1),
        ("F5", 1.0, 30, ("f_row",), 1), ("F6", 1.0, 36, ("f_row",), 1),
        ("F7", 1.0, 42, ("f_row",), 1), ("F8", 1.0, 48, ("f_row",), 1),
        ("F9", 1.0, 54, ("f_row",), 1), ("F10", 1.0, 60, ("f_row",), 1),
        ("F11", 1.0, 66, ("f_row",), 1), ("F12", 1.0, 72, ("f_row",), 1),
        ("Prt", 1.0, 78, ("nav",), 1), ("Del", 1.0, 84, ("nav",), 1),
        ("", 0.5, -1, (), 1),
        ("Hom", 1.0, 90, ("nav", "numpad"), 1), ("Ins", 1.0, 96, ("nav", "numpad"), 1),
        ("PgU", 1.0, 102, ("nav", "numpad"), 1), ("PgD", 1.0, 108, ("nav", "numpad"), 1),
    ],
    # Hàng 1: Hàng số + Backspace + hàng trên Numpad = 19.5u
    [
        ("`", 1.0, 1, (), 1), ("1", 1.0, 7, (), 1), ("2", 1.0, 13, (), 1),
        ("3", 1.0, 19, (), 1), ("4", 1.0, 25, (), 1), ("5", 1.0, 31, (), 1),
        ("6", 1.0, 37, (), 1), ("7", 1.0, 43, (), 1), ("8", 1.0, 49, (), 1),
        ("9", 1.0, 55, (), 1), ("0", 1.0, 61, (), 1), ("-", 1.0, 67, (), 1),
        ("=", 1.0, 73, (), 1), ("Back", 2.0, 79, ("modifiers",), 1),
        ("", 0.5, -1, (), 1),
        ("Num", 1.0, 91, ("numpad",), 1), ("/", 1.0, 97, ("numpad",), 1),
        ("*", 1.0, 103, ("numpad",), 1), ("-", 1.0, 109, ("numpad",), 1),
    ],
    # Hàng 2: Hàng QWERTY + Numpad 7/8/9/+ (2 tầng) = 19.5u
    [
        ("Tab", 1.5, 2, ("modifiers",), 1),
        ("Q", 1.0, 8, (), 1), ("W", 1.0, 14, ("wasd",), 1), ("E", 1.0, 20, (), 1),
        ("R", 1.0, 26, (), 1), ("T", 1.0, 32, (), 1), ("Y", 1.0, 38, (), 1),
        ("U", 1.0, 44, (), 1), ("I", 1.0, 50, (), 1), ("O", 1.0, 56, (), 1),
        ("P", 1.0, 62, (), 1), ("[", 1.0, 68, (), 1), ("]", 1.0, 74, (), 1),
        ("\\", 1.5, 80, (), 1),
        ("", 0.5, -1, (), 1),
        ("7", 1.0, 92, ("numpad",), 1), ("8", 1.0, 98, ("numpad",), 1),
        ("9", 1.0, 104, ("numpad",), 1), ("+", 1.0, 110, ("numpad",), 2),
    ],
    # Hàng 3: Hàng ASDF + Numpad 4/5/6 = 19.5u
    [
        ("Caps", 1.75, 3, ("modifiers",), 1),
        ("A", 1.0, 9, ("wasd",), 1), ("S", 1.0, 15, ("wasd",), 1), ("D", 1.0, 21, ("wasd",), 1),
        ("F", 1.0, 27, (), 1), ("G", 1.0, 33, (), 1), ("H", 1.0, 39, (), 1),
        ("J", 1.0, 45, (), 1), ("K", 1.0, 51, (), 1), ("L", 1.0, 57, (), 1),
        (";", 1.0, 63, (), 1), ("'", 1.0, 69, (), 1),
        ("Enter", 2.25, 81, ("modifiers",), 1),
        ("", 0.5, -1, (), 1),
        ("4", 1.0, 93, ("numpad",), 1), ("5", 1.0, 99, ("numpad",), 1),
        ("6", 1.0, 105, ("numpad",), 1), ("", 1.0, -1, (), 1),
    ],
    # Hàng 4: Hàng ZXCV + Mũi tên Lên + Numpad 1/2/3/Ent (2 tầng) = 19.5u
    [
        ("Shift", 2.25, 4, ("modifiers",), 1),
        ("Z", 1.0, 10, (), 1), ("X", 1.0, 16, (), 1), ("C", 1.0, 22, (), 1),
        ("V", 1.0, 28, (), 1), ("B", 1.0, 34, (), 1), ("N", 1.0, 40, (), 1),
        ("M", 1.0, 46, (), 1), (",", 1.0, 52, (), 1), (".", 1.0, 58, (), 1),
        ("/", 1.0, 64, (), 1), ("Shift", 1.5, 82, ("modifiers",), 1),
        ("", 0.5, -1, (), 1),
        ("↑", 1.0, 88, ("arrows",), 1),
        ("", 0.25, -1, (), 1),
        ("1", 1.0, 94, ("numpad",), 1), ("2", 1.0, 100, ("numpad",), 1),
        ("3", 1.0, 106, ("numpad",), 1), ("Ent", 1.0, 112, ("numpad",), 2),
    ],
    # Hàng 5: Hàng đáy Ctrl/Win/Alt/Space/Alt/Fn/Ctrl + Mũi tên + 0/. = 19.5u
    [
        ("Ctrl", 1.25, 5, ("modifiers",), 1), ("Win", 1.25, 11, ("modifiers",), 1),
        ("Alt", 1.25, 17, ("modifiers",), 1), ("Space", 6.25, 35, (), 1),
        ("Alt", 1.0, 59, ("modifiers",), 1), ("Fn", 1.0, 65, ("modifiers",), 1),
        ("Ctrl", 1.0, 77, ("modifiers",), 1),
        ("", 0.25, -1, (), 1),
        ("←", 1.0, 83, ("arrows",), 1), ("↓", 1.0, 89, ("arrows",), 1),
        ("→", 1.0, 95, ("arrows",), 1),
        ("", 0.25, -1, (), 1),
        ("0", 1.0, 101, ("numpad",), 1), (".", 1.0, 107, ("numpad",), 1),
        ("", 1.0, -1, (), 1),
    ],
]

# Ánh xạ chuyển đổi từ matrix index cũ (row-major v1) sang bIndex thật của RK98-100K (v2)
LEGACY_V1_TO_V2_SLOTS: Dict[int, int] = {
    0: 0, 1: 6, 2: 12, 3: 18, 4: 24, 5: 30, 6: 36, 7: 42, 8: 48, 9: 54,
    10: 60, 11: 66, 12: 72, 13: 84, 15: 90, 16: 96, 17: 102, 18: 108,
    21: 1, 22: 7, 23: 13, 24: 19, 25: 25, 26: 31, 27: 37, 28: 43, 29: 49,
    30: 55, 31: 61, 32: 67, 33: 73, 34: 79, 36: 91, 37: 97, 38: 103, 39: 109,
    42: 2, 43: 8, 44: 14, 45: 20, 46: 26, 47: 32, 48: 38, 49: 44, 50: 50,
    51: 56, 52: 62, 53: 68, 54: 74, 55: 80, 57: 92, 58: 98, 59: 104, 60: 110,
    63: 3, 64: 9, 65: 15, 66: 21, 67: 27, 68: 33, 69: 39, 70: 45, 71: 51,
    72: 57, 73: 63, 74: 69, 75: 81, 78: 93, 79: 99, 80: 105,
    84: 4, 85: 10, 86: 16, 87: 22, 88: 28, 89: 34, 90: 40, 91: 46, 92: 52,
    93: 58, 94: 64, 95: 82, 96: 88, 99: 94, 100: 100, 101: 106, 102: 112,
    105: 5, 106: 11, 107: 17, 109: 35, 112: 59, 113: 65, 115: 83, 116: 89,
    117: 95, 120: 101, 122: 107,
}


# ============================================================================
# WIN32 CTYPES BINDINGS (HỖ TRỢ ĐẦY ĐỦ WINDOWS 64-BIT & 32-BIT)
# ============================================================================

DIGCF_PRESENT = 0x00000002
DIGCF_DEVICEINTERFACE = 0x00000010

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
OPEN_EXISTING = 3
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

HIDP_STATUS_SUCCESS = 0x00110000


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("InterfaceClassGuid", GUID),
        ("Flags", wintypes.DWORD),
        ("Reserved", ctypes.c_size_t),
    ]


class HIDD_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("Size", wintypes.ULONG),
        ("VendorID", wintypes.USHORT),
        ("ProductID", wintypes.USHORT),
        ("VersionNumber", wintypes.USHORT),
    ]


class HIDP_CAPS(ctypes.Structure):
    _fields_ = [
        ("Usage", wintypes.USHORT),
        ("UsagePage", wintypes.USHORT),
        ("InputReportByteLength", wintypes.USHORT),
        ("OutputReportByteLength", wintypes.USHORT),
        ("FeatureReportByteLength", wintypes.USHORT),
        ("Reserved", wintypes.USHORT * 17),
        ("NumberLinkCollectionNodes", wintypes.USHORT),
        ("NumberInputButtonCaps", wintypes.USHORT),
        ("NumberInputValueCaps", wintypes.USHORT),
        ("NumberInputDataIndices", wintypes.USHORT),
        ("NumberOutputButtonCaps", wintypes.USHORT),
        ("NumberOutputValueCaps", wintypes.USHORT),
        ("NumberOutputDataIndices", wintypes.USHORT),
        ("NumberFeatureButtonCaps", wintypes.USHORT),
        ("NumberFeatureValueCaps", wintypes.USHORT),
        ("NumberFeatureDataIndices", wintypes.USHORT),
    ]


_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_setupapi = ctypes.WinDLL("setupapi", use_last_error=True)
_hid = ctypes.WinDLL("hid", use_last_error=True)

_kernel32.CreateFileW.argtypes = [
    wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
    wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
]
_kernel32.CreateFileW.restype = ctypes.c_void_p

_kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
_kernel32.CloseHandle.restype = wintypes.BOOL

_hid.HidD_GetHidGuid.argtypes = [ctypes.POINTER(GUID)]
_hid.HidD_GetHidGuid.restype = None

_hid.HidD_GetAttributes.argtypes = [ctypes.c_void_p, ctypes.POINTER(HIDD_ATTRIBUTES)]
_hid.HidD_GetAttributes.restype = wintypes.BOOLEAN

_hid.HidD_GetProductString.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.ULONG]
_hid.HidD_GetProductString.restype = wintypes.BOOLEAN

_hid.HidD_GetPreparsedData.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
_hid.HidD_GetPreparsedData.restype = wintypes.BOOLEAN

_hid.HidD_FreePreparsedData.argtypes = [ctypes.c_void_p]
_hid.HidD_FreePreparsedData.restype = wintypes.BOOLEAN

_hid.HidP_GetCaps.argtypes = [ctypes.c_void_p, ctypes.POINTER(HIDP_CAPS)]
_hid.HidP_GetCaps.restype = ctypes.c_long

_hid.HidD_SetFeature.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.ULONG]
_hid.HidD_SetFeature.restype = wintypes.BOOLEAN

_hid.HidD_GetFeature.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.ULONG]
_hid.HidD_GetFeature.restype = wintypes.BOOLEAN

_setupapi.SetupDiGetClassDevsW.argtypes = [
    ctypes.POINTER(GUID), wintypes.LPCWSTR, ctypes.c_void_p, wintypes.DWORD
]
_setupapi.SetupDiGetClassDevsW.restype = ctypes.c_void_p

_setupapi.SetupDiEnumDeviceInterfaces.argtypes = [
    ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(GUID),
    wintypes.DWORD, ctypes.POINTER(SP_DEVICE_INTERFACE_DATA),
]
_setupapi.SetupDiEnumDeviceInterfaces.restype = wintypes.BOOL

_setupapi.SetupDiGetDeviceInterfaceDetailW.argtypes = [
    ctypes.c_void_p, ctypes.POINTER(SP_DEVICE_INTERFACE_DATA),
    ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
]
_setupapi.SetupDiGetDeviceInterfaceDetailW.restype = wintypes.BOOL

_setupapi.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]
_setupapi.SetupDiDestroyDeviceInfoList.restype = wintypes.BOOL


def _clamp(val: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, int(val)))


def _win32_error_text(err_code: int) -> str:
    msg = ctypes.FormatError(err_code).strip()
    return f"Win32 Error {err_code}: {msg}" if msg else f"Win32 Error {err_code}"


@dataclass
class HidDeviceInfo:
    """Thông tin chi tiết một HID interface trên Windows."""
    path: str
    vid: int
    pid: int
    product: str
    usage_page: int
    usage: int
    feature_len: int
    output_len: int
    input_len: int
    score: int
    is_unsafe_keyboard: bool

    def display_label(self) -> str:
        name = self.product or "HID Device"
        tag = " [CHẶN-GÕ PHÍM]" if self.is_unsafe_keyboard else ""
        return (
            f"{name} ({self.vid:04X}:{self.pid:04X}) | "
            f"UP={self.usage_page:04X} U={self.usage:04X} | "
            f"Feat={self.feature_len}B Out={self.output_len}B{tag}"
        )


def _score_interface(
    vid: int,
    pid: int,
    usage_page: int,
    usage: int,
    feature_len: int,
    output_len: int,
    device_path: str = "",
) -> Tuple[int, bool]:
    """
    Chấm điểm interface HID để tự động chọn đúng cổng nhận lệnh LED/Keymap của Royal Kludge.
    Tuyệt đối đánh dấu is_unsafe_keyboard = True đối với cổng gõ phím chuẩn (0x0001/0x0006)
    hoặc chuột (0x0001/0x0002) nếu không có Feature Report >= 64B.
    """
    is_std_hid_input = (usage_page == 0x0001 and usage in (0x0006, 0x0002))
    is_unsafe = is_std_hid_input and feature_len < 64
    if is_unsafe:
        return -500, True

    score = 0
    if vid in RK_VENDORS:
        score += 100
    if feature_len in (64, 65):
        score += 250
    elif feature_len > 0:
        score += 40
    if usage_page == 0x0001 and usage == 0x0080:
        score += 160
    elif usage_page >= 0xFF00:
        score += 140
    preferred_col = HID_COL_OVERRIDES.get((vid, pid), "&col05")
    if preferred_col in device_path.lower():
        score += 65
    if output_len in (64, 65):
        score += 50
    return score, False


def _query_device_metadata(device_path: str) -> Optional[HidDeviceInfo]:
    """
    Mở handle chỉ để đọc thông số (dwDesiredAccess = 0, share R/W) nên KHÔNG chiếm quyền
    và KHÔNG làm ảnh hưởng khả năng gõ phím của thiết bị.
    """
    handle = _kernel32.CreateFileW(
        device_path,
        0,
        FILE_SHARE_READ | FILE_SHARE_WRITE,
        None,
        OPEN_EXISTING,
        0,
        None,
    )
    if not handle or handle == INVALID_HANDLE_VALUE:
        return None

    try:
        attrs = HIDD_ATTRIBUTES()
        attrs.Size = ctypes.sizeof(HIDD_ATTRIBUTES)
        if not _hid.HidD_GetAttributes(handle, ctypes.byref(attrs)):
            return None

        # Đọc tên sản phẩm (UTF-16LE) và lọc ký tự nhiễu
        prod_buf = ctypes.create_unicode_buffer(128)
        product = ""
        if _hid.HidD_GetProductString(handle, prod_buf, ctypes.sizeof(prod_buf)):
            raw_prod = "".join(ch for ch in prod_buf.value if 32 <= ord(ch) <= 126 or ord(ch) >= 160).strip()
            product = raw_prod

        cat_models = load_rk_catalog().get("models", {})
        cat_match = cat_models.get(f"{attrs.ProductID:04x}") if attrs.VendorID in RK_VENDORS else None
        if cat_match and cat_match.get("name"):
            if (
                not product
                or product.lower() in ("bluetooth keyboard", "usb keyboard", "gaming keyboard")
                or ("blu" in product.lower() and len(set(product.lower())) < 6)
            ):
                product = str(cat_match["name"])
        elif attrs.VendorID == 0x258A and attrs.ProductID == 0x00C1 and not product:
            product = "Royal Kludge RK98 RGB"

        usage_page = 0
        usage = 0
        feature_len = 0
        output_len = 0
        input_len = 0

        preparsed = ctypes.c_void_p()
        if _hid.HidD_GetPreparsedData(handle, ctypes.byref(preparsed)):
            try:
                caps = HIDP_CAPS()
                if _hid.HidP_GetCaps(preparsed, ctypes.byref(caps)) == HIDP_STATUS_SUCCESS:
                    usage_page = caps.UsagePage
                    usage = caps.Usage
                    feature_len = caps.FeatureReportByteLength
                    output_len = caps.OutputReportByteLength
                    input_len = caps.InputReportByteLength
            finally:
                _hid.HidD_FreePreparsedData(preparsed)

        score, is_unsafe = _score_interface(
            attrs.VendorID, attrs.ProductID, usage_page, usage, feature_len, output_len, device_path
        )
        return HidDeviceInfo(
            path=device_path,
            vid=attrs.VendorID,
            pid=attrs.ProductID,
            product=product or f"HID {attrs.VendorID:04X}:{attrs.ProductID:04X}",
            usage_page=usage_page,
            usage=usage,
            feature_len=feature_len,
            output_len=output_len,
            input_len=input_len,
            score=score,
            is_unsafe_keyboard=is_unsafe,
        )
    finally:
        _kernel32.CloseHandle(handle)


def enumerate_hid_devices(include_all: bool = False) -> List[HidDeviceInfo]:
    """
    Quét toàn bộ HID interface đang cắm trên Windows.
    - include_all = False: chỉ trả về các VID của Royal Kludge (0x258A, 0x320F).
    - include_all = True: trả về tất cả thiết bị HID để người dùng tự chọn nếu bản mạch lạ.
    """
    hid_guid = GUID()
    _hid.HidD_GetHidGuid(ctypes.byref(hid_guid))

    dev_info = _setupapi.SetupDiGetClassDevsW(
        ctypes.byref(hid_guid), None, None, DIGCF_PRESENT | DIGCF_DEVICEINTERFACE
    )
    if not dev_info or dev_info == INVALID_HANDLE_VALUE:
        return []

    devices: List[HidDeviceInfo] = []
    cb_detail_header = 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6

    try:
        idx = 0
        while True:
            iface_data = SP_DEVICE_INTERFACE_DATA()
            iface_data.cbSize = ctypes.sizeof(SP_DEVICE_INTERFACE_DATA)
            if not _setupapi.SetupDiEnumDeviceInterfaces(
                dev_info, None, ctypes.byref(hid_guid), idx, ctypes.byref(iface_data)
            ):
                break
            idx += 1

            req_size = wintypes.DWORD(0)
            _setupapi.SetupDiGetDeviceInterfaceDetailW(
                dev_info, ctypes.byref(iface_data), None, 0, ctypes.byref(req_size), None
            )
            if req_size.value <= cb_detail_header:
                continue

            raw_buf = ctypes.create_string_buffer(req_size.value)
            # Ghi cbSize vào 4 byte đầu của SP_DEVICE_INTERFACE_DETAIL_DATA_W (8 trên 64-bit, 6 trên 32-bit)
            ctypes.memmove(raw_buf, ctypes.byref(wintypes.DWORD(cb_detail_header)), 4)

            if not _setupapi.SetupDiGetDeviceInterfaceDetailW(
                dev_info, ctypes.byref(iface_data), raw_buf, req_size.value, None, None
            ):
                continue

            path_ptr = ctypes.c_void_p(ctypes.addressof(raw_buf) + 4)
            device_path = ctypes.wstring_at(path_ptr)
            meta = _query_device_metadata(device_path)
            if meta is None:
                continue

            if not include_all and meta.vid not in RK_VENDORS:
                continue

            devices.append(meta)
    finally:
        _setupapi.SetupDiDestroyDeviceInfoList(dev_info)

    devices.sort(key=lambda d: (d.score, d.feature_len), reverse=True)
    return devices


def build_packet(
    mode: int,
    speed: int,
    brightness: int,
    r: int,
    g: int,
    b: int,
    rainbow: bool = False,
    sleep_code: int = 0x01,
    sub_cmd: int = 0x01,
    profile: str = "rangoli_std",
    length: int = DEFAULT_FEATURE_LEN,
) -> bytes:
    """
    Đóng gói mảng byte (mặc định 65 bytes) gửi qua HidD_SetFeature theo chuẩn Rangoli / Royal Kludge:
    - Byte 0: 0x0A (Report ID cấu hình LED)
    - Byte 1: sub_cmd (0x01 hoặc 0x07)
    - Byte 2: 0x01, Byte 3: 0x02, Byte 4: 0x29
    - Byte 5: mode (0x01..0x15)
    - Byte 6..13: ánh xạ theo profile (mặc định Rangoli: 6=0x00, 7=speed, 8=brightness, 9..11=RGB, 12=rainbow, 13=sleep)
    """
    pkt_len = max(14, int(length) if length > 0 else DEFAULT_FEATURE_LEN)
    buf = bytearray(pkt_len)
    prof = PROTOCOL_PROFILES.get(profile, PROTOCOL_PROFILES["rangoli_std"])

    buf[0] = REPORT_ID_LED
    buf[1] = sub_cmd & 0xFF
    buf[2] = 0x01
    buf[3] = 0x02
    buf[4] = 0x29

    buf[int(prof["mode"])] = mode & 0xFF
    buf[int(prof["speed"])] = _clamp(speed, 1, 5)
    buf[int(prof["brightness"])] = _clamp(brightness, 0, 5)
    buf[int(prof["r"])] = _clamp(r, 0, 255)
    buf[int(prof["g"])] = _clamp(g, 0, 255)
    buf[int(prof["b"])] = _clamp(b, 0, 255)

    if prof["rainbow"] is not None:
        buf[int(prof["rainbow"])] = 0x01 if rainbow else 0x00
    if prof["sleep"] is not None:
        buf[int(prof["sleep"])] = sleep_code & 0xFF

    return bytes(buf)


PERKEY_FORMATS: Dict[str, Dict[str, Any]] = {
    "hybrid_0x0E_0x06": {
        "label": "Hybrid 0x0E + Live 0x06 (Khuyên dùng RK98)",
        "desc": "Khởi tạo Custom 0x0E + truyền Live RAM 0x06 có keepalive ổn định cho 258A:00C1.",
        "uses_live_keepalive": True,
    },
    "live_0x06": {
        "label": "Live RAM 0x06 (FeralKey Verified)",
        "desc": "Ghi trực tiếp buffer 0x06 (offset 1 + bIndex*3) không qua EEPROM, có keepalive.",
        "uses_live_keepalive": True,
    },
    "rangoli_custom": {
        "label": "Rangoli Static (0x0E + 0x03)",
        "desc": "Gói tĩnh 0x03 0x7E 0x01 truyền thống theo chuẩn Rangoli 258A.",
        "uses_live_keepalive": False,
    },
    "legacy_18": {
        "label": "Legacy 18-Key Chunk",
        "desc": "Dự phòng cho firmware đời cũ (18 phím / gói).",
        "uses_live_keepalive": False,
    },
}


def build_per_key_packets(
    key_colors: Dict[int, Tuple[int, int, int]],
    length: int = DEFAULT_FEATURE_LEN,
    perkey_format: str = "hybrid_0x0E_0x06",
    brightness: int = 5,
) -> List[bytes]:
    """
    Đóng gói 126 vị trí LED (bIndex 0..125) thành 7 gói Feature Report 65 bytes (Report ID 0x0A).
    - 'live_0x06' (FeralKey/SignalRGB RKCodec.liveColors, verified trên RK98 USB 258A:00C1):
      + Tạo payload 433 bytes với offset = 1 + bIndex * 3 (RGB đã scale theo brightness 0..5)
      + Gói 0: [0x0A, 0x07, 0x01, 0x06, payload[0..60]]
      + Gói 1..6: [0x0A, 0x07, 2..7, payload[cursor..cursor+61]]
    - 'rangoli_custom' (Chuẩn 258A tĩnh 0x03 0x7E 0x01):
      + Tạo mảng liên tục ledFullBuffer[7 * 65] với lbi = bIndex * 3
      + Gói 0: [0x0A, 0x07, 0x01, 0x03, 0x7E, 0x01, ledFullBuffer[0..58]]
      + Gói 1..6: [0x0A, 0x07, 2..7, ledFullBuffer[cursor..cursor+61]]
    - 'legacy_18' (Tùy chọn dự phòng cho firmware đời khác):
      + Mỗi gói: [0x0A, 0x07, 0x03, 1..7, R0,G0,B0..R17,G17,B17]
    """
    pkt_len = max(65, int(length) if length > 0 else DEFAULT_FEATURE_LEN)
    packets: List[bytes] = []

    if perkey_format == "legacy_18":
        total_slots = 126
        slots_per_chunk = 18
        for chunk_idx in range(7):
            buf = bytearray(pkt_len)
            buf[0] = REPORT_ID_LED
            buf[1] = 0x07
            buf[2] = 0x03
            buf[3] = chunk_idx + 1
            base_slot = chunk_idx * slots_per_chunk
            for i in range(slots_per_chunk):
                slot = base_slot + i
                if slot >= total_slots:
                    break
                r, g, b = key_colors.get(slot, (0, 0, 0))
                offset = 4 + i * 3
                buf[offset] = _clamp(r, 0, 255)
                buf[offset + 1] = _clamp(g, 0, 255)
                buf[offset + 2] = _clamp(b, 0, 255)
            packets.append(bytes(buf))
        return packets

    if perkey_format in ("live_0x06", "hybrid_0x0E_0x06"):
        b_scale = _clamp(brightness, 0, 5) / 5.0
        total_payload = (pkt_len - 4) + 6 * (pkt_len - 3)
        payload = bytearray(total_payload)
        for slot, (r, g, b) in key_colors.items():
            if 0 <= slot < 126:
                offset = 1 + slot * 3
                if offset + 2 < total_payload:
                    payload[offset] = _clamp(round(r * b_scale), 0, 255)
                    payload[offset + 1] = _clamp(round(g * b_scale), 0, 255)
                    payload[offset + 2] = _clamp(round(b * b_scale), 0, 255)

        cursor = 0
        for chunk_idx in range(7):
            buf = bytearray(pkt_len)
            buf[0] = REPORT_ID_LED
            buf[1] = 0x07
            buf[2] = chunk_idx + 1
            if chunk_idx == 0:
                buf[3] = 0x06
                start_off = 4
            else:
                start_off = 3
            span = pkt_len - start_off
            buf[start_off:pkt_len] = payload[cursor : cursor + span]
            cursor += span
            packets.append(bytes(buf))
        return packets

    # Mặc định fallback: Rangoli Custom chuẩn tĩnh (0x03 0x7E 0x01)
    led_full = bytearray(7 * pkt_len)
    for slot, (r, g, b) in key_colors.items():
        if 0 <= slot < 126:
            lbi = slot * 3
            led_full[lbi] = _clamp(r, 0, 255)
            led_full[lbi + 1] = _clamp(g, 0, 255)
            led_full[lbi + 2] = _clamp(b, 0, 255)

    cursor = 0
    for chunk_idx in range(7):
        buf = bytearray(pkt_len)
        buf[0] = REPORT_ID_LED
        buf[1] = 0x07
        buf[2] = chunk_idx + 1

        if chunk_idx == 0:
            buf[3] = 0x03
            buf[4] = 0x7E
            buf[5] = 0x01
            start_off = 6
        else:
            start_off = 3

        span = pkt_len - start_off
        buf[start_off:pkt_len] = led_full[cursor : cursor + span]
        cursor += span
        packets.append(bytes(buf))

    return packets


def build_keymap_packets(
    layout_keys: List[Dict[str, Any]],
    overrides: Dict[int, int],
    length: int = DEFAULT_FEATURE_LEN,
) -> List[bytes]:
    """
    Đóng gói 9 gói Feature Report 65B (cmd 0x09) ánh xạ tính năng từng phím theo chuẩn Rangoli / Royal Kludge:
    - Buffer 9 * 65 bytes chứa mã 32-bit big-endian tại offset = bIndex * 4 (tối đa bIndex 138).
    - Gói 0: [0x0A, 0x09, 0x01, 0x01, 0xF8, full[0..59]]
    - Gói 1..8: [0x0A, 0x09, 2..9, full[cursor..cursor+61]]
    """
    pkt_len = max(65, int(length) if length > 0 else DEFAULT_FEATURE_LEN)
    max_slots = ((pkt_len - 5) + 8 * (pkt_len - 3)) // 4
    full = bytearray(9 * pkt_len)

    for k in layout_keys:
        slot = int(k.get("slot", -1))
        if not (0 <= slot < max_slots):
            continue
        is_fn = bool(k.get("is_fn")) or k.get("key_code") == "Key_Fn"
        default_code = int(k.get("default_code", 0))
        code = default_code if is_fn else int(overrides.get(slot, default_code))
        off = slot * 4
        full[off] = (code >> 24) & 0xFF
        full[off + 1] = (code >> 16) & 0xFF
        full[off + 2] = (code >> 8) & 0xFF
        full[off + 3] = code & 0xFF

    packets: List[bytes] = []
    cursor = 0
    for chunk_idx in range(9):
        buf = bytearray(pkt_len)
        buf[0] = REPORT_ID_LED
        buf[1] = 0x09
        buf[2] = chunk_idx + 1
        if chunk_idx == 0:
            buf[3] = 0x01
            buf[4] = 0xF8
            start_off = 5
        else:
            start_off = 3
        span = pkt_len - start_off
        buf[start_off:pkt_len] = full[cursor : cursor + span]
        cursor += span
        packets.append(bytes(buf))
    return packets


# Mã lỗi Win32 báo hiệu thiết bị USB đã bị rút cáp hoặc mất kết nối sau Sleep/Wake
DISCONNECT_WIN32_ERRORS = {6, 22, 31, 1167}


class RK98Controller:
    """Quản lý kết nối và truyền Feature Report tới bàn phím Royal Kludge RK98."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._handle: Optional[int] = None
        self.device: Optional[HidDeviceInfo] = None
        self.last_error_code: int = 0
        self._last_sent_payload: Optional[bytes] = None
        self._last_sent_ts: float = 0.0

    @property
    def is_connected(self) -> bool:
        with self._lock:
            return self._handle is not None and self.device is not None

    def connect(self, device_info: HidDeviceInfo) -> Tuple[bool, str]:
        if device_info.is_unsafe_keyboard:
            return False, "Đã chặn mở interface gõ phím chuẩn (0x0001/0x0006) để tránh làm treo bàn phím."

        with self._lock:
            self.disconnect()

            # Mở handle với quyền R/W và cho phép chia sẻ R/W
            handle = _kernel32.CreateFileW(
                device_info.path,
                GENERIC_READ | GENERIC_WRITE,
                FILE_SHARE_READ | FILE_SHARE_WRITE,
                None,
                OPEN_EXISTING,
                0,
                None,
            )
            # Fallback mở với access=0 nếu Windows chỉ cho phép IOCTL Feature Report không độc quyền
            if not handle or handle == INVALID_HANDLE_VALUE:
                handle = _kernel32.CreateFileW(
                    device_info.path,
                    0,
                    FILE_SHARE_READ | FILE_SHARE_WRITE,
                    None,
                    OPEN_EXISTING,
                    0,
                    None,
                )

            if not handle or handle == INVALID_HANDLE_VALUE:
                err = ctypes.get_last_error()
                self.last_error_code = err
                return False, f"Không thể mở cổng HID ({_win32_error_text(err)}). Hãy thoát hoàn toàn phần mềm Royal Kludge."

            self._handle = handle
            self.device = device_info
            self.last_error_code = 0
            self._last_sent_payload = None
            self._last_sent_ts = 0.0
            return True, f"Đã kết nối {device_info.display_label()}"

    def disconnect(self) -> None:
        with self._lock:
            if self._handle is not None:
                _kernel32.CloseHandle(self._handle)
                self._handle = None
            self.device = None
            self._last_sent_payload = None
            self._last_sent_ts = 0.0

    def send_feature_report(
        self,
        data: bytes,
        force: bool = False,
        dedupe_window: float = 0.20,
    ) -> Tuple[bool, str]:
        with self._lock:
            if self._handle is None or self.device is None:
                return False, "Chưa kết nối bàn phím RK98."

            target_len = self.device.feature_len if self.device.feature_len > 0 else DEFAULT_FEATURE_LEN
            payload = bytearray(target_len)
            copy_len = min(len(data), target_len)
            payload[:copy_len] = data[:copy_len]
            payload_bytes = bytes(payload)

            now = time.monotonic()
            if (
                not force
                and dedupe_window > 0
                and self._last_sent_payload == payload_bytes
                and (now - self._last_sent_ts) < dedupe_window
            ):
                return True, f"Bỏ qua gói trùng lặp (Mode=0x{payload[5]:02X})"

            c_buf = (ctypes.c_ubyte * target_len).from_buffer(payload)
            ok = _hid.HidD_SetFeature(self._handle, c_buf, target_len)
            if not ok:
                err = ctypes.get_last_error()
                self.last_error_code = err
                if err in DISCONNECT_WIN32_ERRORS:
                    self.disconnect()
                    return False, f"Mất kết nối USB tới RK98 ({_win32_error_text(err)})"
                return False, f"HidD_SetFeature thất bại ({_win32_error_text(err)})"

            self.last_error_code = 0
            self._last_sent_payload = payload_bytes
            self._last_sent_ts = now
            return True, f"Đã gửi {target_len} bytes (Mode=0x{payload[5]:02X})"

    def get_feature_report(self, report_id: int = REPORT_ID_LED) -> Tuple[bool, bytes, str]:
        with self._lock:
            if self._handle is None or self.device is None:
                return False, b"", "Chưa kết nối bàn phím RK98."

            target_len = self.device.feature_len if self.device.feature_len > 0 else DEFAULT_FEATURE_LEN
            payload = bytearray(target_len)
            payload[0] = report_id & 0xFF

            c_buf = (ctypes.c_ubyte * target_len).from_buffer(payload)
            ok = _hid.HidD_GetFeature(self._handle, c_buf, target_len)
            if not ok:
                err = ctypes.get_last_error()
                return False, b"", f"HidD_GetFeature thất bại ({_win32_error_text(err)})"

            return True, bytes(payload), f"Đã đọc {target_len} bytes từ Report ID 0x{report_id:02X}"

    def _send_perkey_chunks(self, chunks: List[bytes], delay_sec: float, label: str) -> Tuple[bool, str]:
        total = len(chunks)
        for idx, pkt in enumerate(chunks, start=1):
            ok_chunk, msg_chunk = self.send_feature_report(pkt, force=True, dedupe_window=0.0)
            if not ok_chunk:
                return False, f"Lỗi khi gửi gói {label} #{idx}/{total}: {msg_chunk}"
            if delay_sec > 0 and idx < total:
                time.sleep(delay_sec)
        return True, ""

    def send_per_key_colors(
        self,
        key_colors: Dict[int, Tuple[int, int, int]],
        brightness: int = 5,
        sleep_code: int = 0x01,
        profile: str = "rangoli_std",
        sub_cmd: int = 0x01,
        perkey_format: str = "hybrid_0x0E_0x06",
        include_mode_init: bool = True,
    ) -> Tuple[bool, str]:
        """Truyền ma trận Per-Key xuống RK98 theo định dạng đã chọn (hỗ trợ Hybrid 0x0E+0x06 & Live RAM 0x06)."""
        fmt = perkey_format if perkey_format in PERKEY_FORMATS else "hybrid_0x0E_0x06"
        with self._lock:
            if self._handle is None or self.device is None:
                return False, "Chưa kết nối bàn phím RK98."

            feat_len = self.device.feature_len if self.device.feature_len > 0 else DEFAULT_FEATURE_LEN

            if include_mode_init and fmt in ("hybrid_0x0E_0x06", "rangoli_custom", "legacy_18"):
                mode_pkt = build_packet(
                    mode=0x0E,
                    speed=3,
                    brightness=max(1, min(5, int(brightness))),
                    r=255,
                    g=255,
                    b=255,
                    rainbow=False,
                    sleep_code=sleep_code,
                    sub_cmd=0x01 if fmt in ("hybrid_0x0E_0x06", "rangoli_custom") else sub_cmd,
                    profile=profile,
                    length=feat_len,
                )
                ok, msg = self.send_feature_report(mode_pkt, force=True, dedupe_window=0.0)
                if not ok:
                    return False, f"Không thể bật chế độ Custom (0x0E): {msg}"
                time.sleep(0.008)

            if fmt == "hybrid_0x0E_0x06":
                if include_mode_init:
                    static_chunks = build_per_key_packets(
                        key_colors, length=feat_len, perkey_format="rangoli_custom", brightness=brightness
                    )
                    ok_st, msg_st = self._send_perkey_chunks(static_chunks, 0.002, "Static 0x03")
                    if not ok_st:
                        return False, msg_st
                    time.sleep(0.006)
                live_chunks = build_per_key_packets(
                    key_colors, length=feat_len, perkey_format="live_0x06", brightness=brightness
                )
                ok_lv, msg_lv = self._send_perkey_chunks(live_chunks, 0.0015, "Live 0x06")
                if not ok_lv:
                    return False, msg_lv
                return True, f"Đã gửi {len(key_colors)} phím (Hybrid 0x0E + Live 0x06 · sáng {brightness}/5)."

            if fmt == "live_0x06":
                live_chunks = build_per_key_packets(
                    key_colors, length=feat_len, perkey_format="live_0x06", brightness=brightness
                )
                ok_lv, msg_lv = self._send_perkey_chunks(live_chunks, 0.0015, "Live 0x06")
                if not ok_lv:
                    return False, msg_lv
                return True, f"Đã gửi {len(key_colors)} phím (Live RAM 0x06 · sáng {brightness}/5)."

            chunks = build_per_key_packets(
                key_colors, length=feat_len, perkey_format=fmt, brightness=brightness
            )
            ok_ch, msg_ch = self._send_perkey_chunks(chunks, 0.004, f"Per-Key {fmt}")
            if not ok_ch:
                return False, msg_ch
            return True, f"Đã gửi {len(key_colors)} phím (Custom 0x0E · {fmt} · sáng {brightness}/5)."

    def send_keymap(
        self,
        layout_keys: List[Dict[str, Any]],
        overrides: Dict[int, int],
    ) -> Tuple[bool, str]:
        """Gửi toàn bộ bảng Keymap (9 gói Feature Report 0x0A, 0x09) xuống bàn phím RK."""
        with self._lock:
            if self._handle is None or self.device is None:
                return False, "Chưa kết nối bàn phím Royal Kludge."

            feat_len = self.device.feature_len if self.device.feature_len > 0 else DEFAULT_FEATURE_LEN
            chunks = build_keymap_packets(layout_keys, overrides, length=feat_len)
            ok, msg = self._send_perkey_chunks(chunks, 0.004, "Keymap 0x09")
            if not ok:
                return False, msg
            changed_cnt = len(overrides)
            if changed_cnt == 0:
                return True, f"Đã khôi phục Keymap mặc định ({len(layout_keys)} phím) qua giao thức 0x09."
            return True, f"Đã nạp Keymap ({changed_cnt} phím tùy chỉnh / {len(layout_keys)} phím) qua giao thức 0x09."
