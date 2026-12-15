"""
Quản lý lưu trữ cấu hình và Profile RGB cho RK98 RGB Studio (lưu dạng JSON cục bộ).
"""

from __future__ import annotations

import copy
import json
import os
from typing import Any, Dict, Tuple


APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(APP_DIR, "config.json")


def default_config() -> Dict[str, Any]:
    return {
        "active_profile": "Làm việc",
        "profiles": {
            "Làm việc": {
                "mode": 0x11,
                "speed": 3,
                "brightness": 3,
                "r": 255,
                "g": 236,
                "b": 210,
                "rainbow": False,
                "sleep_code": 0x01,
            },
            "Chơi game": {
                "mode": 0x14,
                "speed": 4,
                "brightness": 5,
                "r": 255,
                "g": 45,
                "b": 45,
                "rainbow": False,
                "sleep_code": 0x05,
            },
            "Sóng cầu vồng": {
                "mode": 0x01,
                "speed": 3,
                "brightness": 5,
                "r": 0,
                "g": 212,
                "b": 255,
                "rainbow": True,
                "sleep_code": 0x02,
            },
            "Ban đêm dịu mắt": {
                "mode": 0x11,
                "speed": 2,
                "brightness": 1,
                "r": 255,
                "g": 122,
                "b": 0,
                "rainbow": False,
                "sleep_code": 0x01,
            },
        },
        "settings": {
            "minimize_to_tray": True,
            "auto_connect": True,
            "auto_send": True,
            "hotkeys_enabled": True,
            "keyboard_model": "auto",
            "profile_key": "rangoli_std",
            "sub_cmd": 0x01,
            "perkey_format": "hybrid_0x0E_0x06",
            "perkey_brightness": 5,
            "perkey_live_sync": False,
            "layout_version": 3,
        },
        "app_sync": {
            "enabled": False,
            "restore_on_unmatch": True,
            "rules": [
                {"match": "Code.exe", "profile": "Làm việc"},
                {"match": "steam", "profile": "Chơi game"},
            ],
        },
        "schedule": {
            "enabled": False,
            "day_time": "07:00",
            "day_profile": "Làm việc",
            "night_time": "22:00",
            "night_profile": "Ban đêm dịu mắt",
        },
        "idle_dim": {
            "enabled": False,
            "minutes": 5,
            "idle_brightness": 1,
        },
        "smart_prefs": {
            "audio_sens": 2.0,
            "audio_smooth": 0.84,
            "audio_tempo": 0.50,
            "audio_style": "custom",
            "audio_silence_off": False,
            "ambi_fps": 5,
            "ambi_sat": 1.35,
            "ambi_crop": True,
            "ambi_floor": 10,
            "sysmon_metric": "cpu",
            "sysmon_warn": 50,
            "sysmon_hot": 80,
            "gpu_metric": "load",
            "gpu_style": "gradient",
            "gpu_warn": 55,
            "gpu_hot": 82,
            "gpu_pulse_hot": True,
            "gpu_color_low": "#22C55E",
            "gpu_color_mid": "#F59E0B",
            "gpu_color_hot": "#EF4444",
            "pomo_work": 25,
            "pomo_break": 5,
            "pomo_beep": True,
        },
        "per_key_colors": {},
        "keymaps": {},
    }


def _deep_merge(base: Dict[str, Any], loaded: Dict[str, Any]) -> Dict[str, Any]:
    merged = copy.deepcopy(base)
    for k, v in loaded.items():
        if k in merged and isinstance(merged[k], dict) and isinstance(v, dict):
            # Giữ nguyên dict profiles / per_key_colors / keymaps theo dữ liệu đã lưu nếu không rỗng
            if k in ("profiles", "per_key_colors", "keymaps"):
                merged[k] = copy.deepcopy(v) if v else merged[k]
            else:
                merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = copy.deepcopy(v)
    return merged


def load_config(path: str = CONFIG_PATH) -> Dict[str, Any]:
    defaults = default_config()
    if not os.path.exists(path):
        return defaults
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            return defaults
        cfg = _deep_merge(defaults, raw)
        if not cfg.get("profiles"):
            cfg["profiles"] = defaults["profiles"]
        if cfg.get("active_profile") not in cfg["profiles"]:
            cfg["active_profile"] = next(iter(cfg["profiles"]))
        return cfg
    except Exception:
        return defaults


def save_config(cfg: Dict[str, Any], path: str = CONFIG_PATH) -> bool:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        return True
    except Exception:
        return False


def export_profiles(cfg: Dict[str, Any], filepath: str) -> Tuple[bool, str]:
    try:
        payload = {
            "version": 1,
            "active_profile": cfg.get("active_profile"),
            "profiles": cfg.get("profiles", {}),
            "per_key_colors": cfg.get("per_key_colors", {}),
            "keymaps": cfg.get("keymaps", {}),
        }
        with open(filepath, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        return True, f"Đã xuất {len(payload['profiles'])} profile ra {filepath}"
    except Exception as exc:
        return False, f"Không thể xuất file: {exc}"


def import_profiles(cfg: Dict[str, Any], filepath: str) -> Tuple[bool, str]:
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or not isinstance(data.get("profiles"), dict):
            return False, "File JSON không đúng định dạng profile RK98."

        count = 0
        for name, pdata in data["profiles"].items():
            if isinstance(name, str) and isinstance(pdata, dict):
                cfg["profiles"][name] = copy.deepcopy(pdata)
                count += 1

        if isinstance(data.get("per_key_colors"), dict):
            cfg["per_key_colors"].update(data["per_key_colors"])
        if isinstance(data.get("keymaps"), dict):
            cfg["keymaps"].update(data["keymaps"])

        if count == 0:
            return False, "Không tìm thấy profile hợp lệ trong file."

        save_config(cfg)
        return True, f"Đã nhập {count} profile từ {filepath}"
    except Exception as exc:
        return False, f"Không thể đọc file: {exc}"
