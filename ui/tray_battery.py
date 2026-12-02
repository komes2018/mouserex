"""
System tray / taskbar battery icon renderer, Windows taskbar theme watcher,
and low-battery hysteresis tracker for Mouser's active Logitech mouse.
"""

from __future__ import annotations

from collections import OrderedDict
import ctypes
from dataclasses import dataclass
import os
import sys
import threading
from typing import Callable

from core.config import (
    CONFIG_DIR,
    TRAY_BATTERY_COLOR_MODE_DEFAULT,
    TRAY_BATTERY_COLOR_MODES,
    TRAY_BATTERY_LOW_THRESHOLD_DEFAULT,
    TRAY_BATTERY_LOW_THRESHOLD_MAX,
    TRAY_BATTERY_LOW_THRESHOLD_MIN,
    TRAY_BATTERY_STYLE_DEFAULT,
    TRAY_BATTERY_STYLES,
    coerce_tray_battery_color_mode,
    coerce_tray_battery_low_threshold,
    coerce_tray_battery_style,
)

try:
    from PySide6.QtCore import QPointF, QRectF, Qt
    from PySide6.QtGui import QColor, QFont, QFontMetricsF, QIcon, QPainter, QPainterPath, QPen, QPixmap

    _QT_AVAILABLE = True
except ModuleNotFoundError:  # pragma: no cover - headless / non-Qt test env
    QPointF = None
    QRectF = None
    Qt = None
    QColor = None
    QFont = None
    QFontMetricsF = None
    QIcon = None
    QPainter = None
    QPainterPath = None
    QPen = None
    QPixmap = None
    _QT_AVAILABLE = False


DEFAULT_LOW_BATTERY_THRESHOLD = TRAY_BATTERY_LOW_THRESHOLD_DEFAULT
LOW_BATTERY_HYSTERESIS_DELTA = 10
TRAY_ICON_SIZES = (16, 24, 32, 48, 64)
_MAX_ICON_CACHE_ENTRIES = 64

# BlueGauge-inspired RGBA palette
DARK_FG = (255, 255, 255, 255)
LIGHT_FG = (31, 31, 31, 255)
LOW_RED = (254, 102, 102, 255)
LOW_RED_MUTED = (254, 102, 102, 192)
STATUS_GREEN = (79, 196, 120, 255)
RING_GREEN = (76, 208, 131, 255)
RING_GREEN_MUTED = (76, 208, 131, 160)
CHARGING_ACCENT = (0, 212, 170, 255)
RING_BG_DARK = (218, 218, 218, 255)
RING_BG_DARK_OFF = (218, 218, 218, 160)
RING_BG_LIGHT = (145, 145, 145, 255)
RING_BG_LIGHT_OFF = (196, 196, 196, 255)

_PERSONALIZE_SUBKEY = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
_SYSTEM_USES_LIGHT_THEME = "SystemUsesLightTheme"


def normalize_tray_style(value: object) -> str:
    """Return a valid tray battery style string."""
    return coerce_tray_battery_style(value)


def normalize_color_mode(value: object) -> str:
    """Return a valid tray battery color mode string."""
    return coerce_tray_battery_color_mode(value)


def clamp_low_threshold(value: object) -> int:
    """Clamp low-battery threshold to [5, 50]."""
    return coerce_tray_battery_low_threshold(value)


def normalize_hex_color(value: object) -> str:
    """Normalize #RGB, #RRGGBB, or #RRGGBBAA hex colors; return '' if invalid."""
    if not isinstance(value, str):
        return ""
    raw = value.strip()
    if not raw:
        return ""
    if raw.startswith("#"):
        raw = raw[1:]
    if len(raw) == 3:
        raw = "".join(ch * 2 for ch in raw)
    if len(raw) not in (6, 8):
        return ""
    try:
        int(raw, 16)
    except ValueError:
        return ""
    return f"#{raw.upper()}"


def parse_hex_rgba(value: object) -> tuple[int, int, int, int] | None:
    """Parse a hex color string into an (r, g, b, a) tuple or None."""
    normalized = normalize_hex_color(value)
    if not normalized:
        return None
    hex_digits = normalized[1:]
    r = int(hex_digits[0:2], 16)
    g = int(hex_digits[2:4], 16)
    b = int(hex_digits[4:6], 16)
    a = int(hex_digits[6:8], 16) if len(hex_digits) == 8 else 255
    return (r, g, b, a)


def _with_alpha(rgba: tuple[int, int, int, int], alpha: int) -> tuple[int, int, int, int]:
    return (rgba[0], rgba[1], rgba[2], max(0, min(255, alpha)))


@dataclass(frozen=True)
class TrayBatterySettings:
    """Normalized configuration snapshot for tray battery rendering and alerts."""

    enabled: bool = True
    style: str = TRAY_BATTERY_STYLE_DEFAULT
    color_mode: str = TRAY_BATTERY_COLOR_MODE_DEFAULT
    font_name: str = "Arial"
    custom_color: str = ""
    ring_bg_color: str = ""
    low_threshold: int = DEFAULT_LOW_BATTERY_THRESHOLD
    low_notify: bool = True
    show_charging: bool = True
    custom_dir: str = ""

    @classmethod
    def from_settings(cls, settings: dict | None) -> "TrayBatterySettings":
        src = settings if isinstance(settings, dict) else {}
        font_raw = src.get("tray_battery_font", "Arial")
        font_name = font_raw.strip() if isinstance(font_raw, str) and font_raw.strip() else "Arial"
        custom_dir_raw = src.get("tray_battery_custom_dir", "")
        custom_dir = custom_dir_raw.strip() if isinstance(custom_dir_raw, str) else ""
        return cls(
            enabled=bool(src.get("tray_battery_enabled", True)),
            style=normalize_tray_style(src.get("tray_battery_style")),
            color_mode=normalize_color_mode(src.get("tray_battery_color_mode")),
            font_name=font_name,
            custom_color=normalize_hex_color(src.get("tray_battery_custom_color", "")),
            ring_bg_color=normalize_hex_color(src.get("tray_battery_ring_bg_color", "")),
            low_threshold=clamp_low_threshold(src.get("tray_battery_low_threshold", DEFAULT_LOW_BATTERY_THRESHOLD)),
            low_notify=bool(src.get("tray_battery_low_notify", True)),
            show_charging=bool(src.get("tray_battery_show_charging", True)),
            custom_dir=custom_dir,
        )

    @staticmethod
    def default_custom_icons_dir(config_dir: str = CONFIG_DIR) -> str:
        return os.path.join(config_dir, "tray_icons")


def resolve_tray_colors(
    level: int,
    charging: bool,
    connected: bool,
    taskbar_theme: str,
    settings: TrayBatterySettings,
) -> dict:
    """Resolve RGBA colors and template-monochrome eligibility for a tray icon."""
    theme = "light" if str(taskbar_theme).lower() == "light" else "dark"
    base_fg = LIGHT_FG if theme == "light" else DARK_FG
    is_low = (0 <= int(level) <= settings.low_threshold) and not charging
    style = settings.style
    color_mode = settings.color_mode

    custom_ring_bg = parse_hex_rgba(settings.ring_bg_color)
    if custom_ring_bg is not None:
        track = custom_ring_bg if connected else _with_alpha(custom_ring_bg, 160)
    elif theme == "light":
        track = RING_BG_LIGHT if connected else RING_BG_LIGHT_OFF
    else:
        track = RING_BG_DARK if connected else RING_BG_DARK_OFF

    custom_rgba = parse_hex_rgba(settings.custom_color)
    if color_mode == "status":
        if not connected:
            primary = LOW_RED if style == "number" else LOW_RED_MUTED
        elif is_low:
            primary = LOW_RED
        else:
            primary = RING_GREEN if style == "ring" else STATUS_GREEN
    elif color_mode == "custom" and custom_rgba is not None:
        if is_low and style != "number":
            primary = LOW_RED if connected else LOW_RED_MUTED
        else:
            primary = custom_rgba if connected else _with_alpha(custom_rgba, 128)
    else:
        if is_low:
            primary = LOW_RED if connected else LOW_RED_MUTED
        elif style == "ring":
            primary = RING_GREEN if connected else RING_GREEN_MUTED
        else:
            primary = base_fg if connected else _with_alpha(base_fg, 128)

    if color_mode == "custom" and custom_rgba is not None:
        charging_accent = custom_rgba
    else:
        charging_accent = CHARGING_ACCENT

    # macOS template images ignore embedded colors and adopt system menu-bar vibrancy;
    # keep template mode enabled only when rendering a neutral connected system-theme glyph.
    is_monochrome = (
        color_mode == "system"
        and style in ("number", "battery_horizontal", "battery_vertical")
        and connected
        and not is_low
        and not (charging and settings.show_charging)
    )

    return {
        "primary": primary,
        "track": track,
        "charging_accent": charging_accent,
        "is_low": is_low,
        "is_monochrome": is_monochrome,
    }


class LowBatteryTracker:
    """Hysteresis low-battery notifier matching BlueGauge's +10% recovery band."""

    def __init__(self, hysteresis_delta: int = LOW_BATTERY_HYSTERESIS_DELTA) -> None:
        self._hysteresis_delta = max(1, int(hysteresis_delta))
        self._last_device_key: str | None = None
        self._notified = False

    def reset(self) -> None:
        self._last_device_key = None
        self._notified = False

    def evaluate(
        self,
        level: int,
        charging: bool,
        threshold: int,
        enabled: bool,
        device_key: str = "",
    ) -> bool:
        """Return True once when a low-battery toast should be emitted."""
        normalized_key = device_key or ""
        if self._last_device_key != normalized_key:
            self._last_device_key = normalized_key
            self._notified = False

        if charging or level < 0 or level > 100:
            self._notified = False
            return False

        clamped_threshold = clamp_low_threshold(threshold)
        if level > clamped_threshold + self._hysteresis_delta:
            self._notified = False
            return False

        if not enabled:
            return False

        if level <= clamped_threshold:
            if not self._notified:
                self._notified = True
                return True
            return False

        # In (threshold, threshold + hysteresis_delta] deadband: keep existing state.
        return False


def format_tray_tooltip(
    device_name: str,
    connected: bool,
    level: int,
    charging: bool,
    charging_label: str = "Charging",
    disconnected_label: str = "Disconnected",
) -> str:
    """Build a concise hover tooltip for the system tray icon."""
    name = (device_name or "").strip()
    if not connected:
        if name:
            return f"Mouser — {name} ({disconnected_label})"
        return f"Mouser ({disconnected_label})"

    label = name or "Logitech Mouse"
    if 0 <= int(level) <= 100:
        suffix = f" ({charging_label})" if charging else ""
        return f"Mouser — {label}: {int(level)}%{suffix}"
    return f"Mouser — {label}"


def resolve_custom_icon_path(
    level: int,
    taskbar_theme: str,
    custom_dir: str = "",
    default_config_dir: str = CONFIG_DIR,
) -> str | None:
    """Resolve a user-supplied custom battery PNG for ``level`` (0..100)."""
    if not (0 <= int(level) <= 100):
        return None
    base_dir = (custom_dir or "").strip() or TrayBatterySettings.default_custom_icons_dir(
        default_config_dir
    )
    if not base_dir or not os.path.isdir(base_dir):
        return None

    theme = "light" if str(taskbar_theme).lower() == "light" else "dark"
    lvl = int(level)
    candidates = (
        os.path.join(base_dir, f"{lvl}.png"),
        os.path.join(base_dir, theme, f"{lvl}.png"),
        os.path.join(base_dir, f"{lvl}_{theme}.png"),
    )
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


def get_windows_taskbar_theme() -> str:
    """Return 'light' or 'dark' from HKCU SystemUsesLightTheme on Windows."""
    if sys.platform != "win32":
        return "dark"
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _PERSONALIZE_SUBKEY) as key:
            value, _reg_type = winreg.QueryValueEx(key, _SYSTEM_USES_LIGHT_THEME)
            return "light" if int(value) != 0 else "dark"
    except Exception:
        return "dark"


def _win32_theme_apis():
    """Return typed Win32 kernel32/advapi32 DLL wrappers for 64-bit safety."""
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    kernel32.CreateEventW.argtypes = [
        ctypes.c_void_p,
        wintypes.BOOL,
        wintypes.BOOL,
        wintypes.LPCWSTR,
    ]
    kernel32.CreateEventW.restype = wintypes.HANDLE

    kernel32.SetEvent.argtypes = [wintypes.HANDLE]
    kernel32.SetEvent.restype = wintypes.BOOL

    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    kernel32.WaitForMultipleObjects.argtypes = [
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
        wintypes.BOOL,
        wintypes.DWORD,
    ]
    kernel32.WaitForMultipleObjects.restype = wintypes.DWORD

    advapi32.RegOpenKeyExW.argtypes = [
        wintypes.HKEY,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HKEY),
    ]
    advapi32.RegOpenKeyExW.restype = ctypes.c_long

    advapi32.RegNotifyChangeKeyValue.argtypes = [
        wintypes.HKEY,
        wintypes.BOOL,
        wintypes.DWORD,
        wintypes.HANDLE,
        wintypes.BOOL,
    ]
    advapi32.RegNotifyChangeKeyValue.restype = ctypes.c_long

    advapi32.RegCloseKey.argtypes = [wintypes.HKEY]
    advapi32.RegCloseKey.restype = ctypes.c_long

    return kernel32, advapi32, wintypes


class WindowsTaskbarThemeWatcher:
    """Watch Windows HKCU Personalize\\SystemUsesLightTheme for live taskbar changes."""

    def __init__(self, on_theme_changed: Callable[[str], None] | None = None) -> None:
        self._on_theme_changed = on_theme_changed
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._shutdown_handle = None
        self._current_theme = get_windows_taskbar_theme()

    @property
    def current_theme(self) -> str:
        return self._current_theme

    def start(self) -> None:
        if sys.platform != "win32" or self._thread is not None:
            return
        self._stop_event.clear()
        kernel32, _advapi32, _wintypes = _win32_theme_apis()
        self._shutdown_handle = kernel32.CreateEventW(None, True, False, None)
        if not self._shutdown_handle:
            self._shutdown_handle = None
            return
        self._thread = threading.Thread(
            target=self._watch_loop,
            daemon=True,
            name="TaskbarThemeWatcher",
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if sys.platform == "win32" and self._shutdown_handle:
            try:
                kernel32, _advapi32, _wintypes = _win32_theme_apis()
                kernel32.SetEvent(self._shutdown_handle)
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        if sys.platform == "win32" and self._shutdown_handle:
            try:
                kernel32, _advapi32, _wintypes = _win32_theme_apis()
                kernel32.CloseHandle(self._shutdown_handle)
            except Exception:
                pass
            self._shutdown_handle = None

    def _watch_loop(self) -> None:  # pragma: no cover - Windows-only Win32 loop
        kernel32, advapi32, wintypes = _win32_theme_apis()

        HKEY_CURRENT_USER = wintypes.HKEY(0x80000001)
        KEY_NOTIFY = 0x0010
        REG_NOTIFY_CHANGE_LAST_SET = 0x00000004
        WAIT_OBJECT_0 = 0x00000000
        INFINITE = 0xFFFFFFFF

        hkey = wintypes.HKEY()
        rc = advapi32.RegOpenKeyExW(
            HKEY_CURRENT_USER,
            _PERSONALIZE_SUBKEY,
            0,
            KEY_NOTIFY,
            ctypes.byref(hkey),
        )
        if rc != 0:
            return

        try:
            while not self._stop_event.is_set():
                watch_handle = kernel32.CreateEventW(None, True, False, None)
                if not watch_handle:
                    break
                try:
                    status = advapi32.RegNotifyChangeKeyValue(
                        hkey,
                        False,
                        REG_NOTIFY_CHANGE_LAST_SET,
                        watch_handle,
                        True,
                    )
                    if status != 0:
                        break

                    handles = (wintypes.HANDLE * 2)(watch_handle, self._shutdown_handle)
                    wait_res = kernel32.WaitForMultipleObjects(
                        2,
                        ctypes.cast(handles, ctypes.POINTER(wintypes.HANDLE)),
                        False,
                        INFINITE,
                    )
                finally:
                    kernel32.CloseHandle(watch_handle)

                if wait_res != WAIT_OBJECT_0:
                    break

                new_theme = get_windows_taskbar_theme()
                if new_theme != self._current_theme:
                    self._current_theme = new_theme
                    if self._on_theme_changed is not None:
                        try:
                            self._on_theme_changed(new_theme)
                        except Exception:
                            pass
        finally:
            try:
                advapi32.RegCloseKey(hkey)
            except Exception:
                pass


# ── Qt6 Rendering ─────────────────────────────────────────────────────────────


def _rgba_to_qcolor(rgba: tuple[int, int, int, int]) -> "QColor":
    return QColor(rgba[0], rgba[1], rgba[2], rgba[3])


def _draw_lightning_bolt(
    painter: "QPainter",
    cx: float,
    cy: float,
    height: float,
    fill_color: "QColor",
    outline_color: "QColor | None" = None,
) -> None:
    """Draw a crisp miniature charging lightning bolt centered at (cx, cy)."""
    w = height * 0.56
    h = height
    pts = (
        QPointF(cx + w * 0.12, cy - h * 0.50),
        QPointF(cx - w * 0.42, cy + h * 0.05),
        QPointF(cx + w * 0.02, cy + h * 0.05),
        QPointF(cx - w * 0.14, cy + h * 0.50),
        QPointF(cx + w * 0.44, cy - h * 0.06),
        QPointF(cx - w * 0.02, cy - h * 0.06),
    )
    path = QPainterPath()
    path.moveTo(pts[0])
    for pt in pts[1:]:
        path.lineTo(pt)
    path.closeSubpath()

    if outline_color is not None:
        pen = QPen(outline_color, max(1.0, height * 0.14))
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
    else:
        painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(fill_color)
    painter.drawPath(path)


def _draw_number_icon(
    painter: "QPainter",
    size: int,
    level: int,
    charging: bool,
    settings: TrayBatterySettings,
    colors: dict,
) -> None:
    text = str(max(0, min(100, int(level))))
    show_bar = charging and settings.show_charging
    bar_h = max(2.0, size * 0.12) if show_bar else 0.0
    avail_h = size - (bar_h + max(1.5, size * 0.06) if show_bar else 0.0)
    pad_x = max(1.0, size * 0.04)
    max_w = max(4.0, size - 2.0 * pad_x)
    max_h = max(4.0, avail_h - max(1.0, size * 0.08))

    font = QFont(settings.font_name or "Arial")
    font.setBold(True)
    font.setHintingPreference(QFont.HintingPreference.PreferNoHinting)
    if len(text) >= 3:
        font.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 90.0)

    start_px = max(6, round(avail_h * (0.64 if len(text) >= 3 else 0.80)))
    chosen_tb = None
    for px in range(start_px, 5, -1):
        font.setPixelSize(px)
        tb = QFontMetricsF(font).tightBoundingRect(text)
        chosen_tb = tb
        if tb.width() <= max_w and tb.height() <= max_h:
            break

    if chosen_tb is None:
        chosen_tb = QFontMetricsF(font).tightBoundingRect(text)

    x = (size - chosen_tb.width()) / 2.0 - chosen_tb.x()
    y = (avail_h - chosen_tb.height()) / 2.0 - chosen_tb.y()

    painter.setFont(font)
    painter.setPen(_rgba_to_qcolor(colors["primary"]))
    painter.drawText(QPointF(x, y), text)

    if show_bar:
        bar_pad_x = max(1.5, size * 0.10)
        bar_w = max(2.0, size - 2.0 * bar_pad_x)
        bar_y = size - bar_h - max(1.0, size * 0.04)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(_rgba_to_qcolor(colors["charging_accent"]))
        painter.drawRoundedRect(
            QRectF(bar_pad_x, bar_y, bar_w, bar_h),
            bar_h / 2.0,
            bar_h / 2.0,
        )


def _draw_ring_icon(
    painter: "QPainter",
    size: int,
    level: int,
    charging: bool,
    settings: TrayBatterySettings,
    colors: dict,
) -> None:
    lvl = max(0, min(100, int(level)))
    stroke_w = max(2.0, size * 0.16)
    margin = max(1.25, size * 0.08) + stroke_w / 2.0
    arc_size = max(2.0, size - 2.0 * margin)
    rect = QRectF(margin, margin, arc_size, arc_size)

    battery_deg = lvl * 3.6
    if lvl == 0 or lvl == 100:
        gap_deg = 0.0
    elif lvl > 90:
        gap_deg = 0.0
    elif battery_deg <= 36.0:
        gap_deg = min(30.0, battery_deg * 0.4)
    else:
        gap_deg = 30.0
    shorten_deg = gap_deg / 2.0

    bg_color = _rgba_to_qcolor(colors["track"])
    fg_color = _rgba_to_qcolor(colors["primary"])

    if lvl == 0:
        pen = QPen(bg_color, stroke_w, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.drawArc(rect, 90 * 16, -360 * 16)
    elif lvl == 100:
        pen = QPen(fg_color, stroke_w, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.drawArc(rect, 90 * 16, -360 * 16)
    else:
        hl_span = max(2.0, battery_deg - 2.0 * shorten_deg)
        bg_span = max(0.0, 360.0 - battery_deg - 2.0 * shorten_deg)

        if bg_span > 1.0:
            bg_start = 90.0 - (battery_deg + shorten_deg)
            bg_pen = QPen(bg_color, stroke_w, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
            painter.setPen(bg_pen)
            painter.drawArc(rect, round(bg_start * 16), round(-bg_span * 16))

        hl_start = 90.0 - shorten_deg
        hl_pen = QPen(fg_color, stroke_w, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        painter.setPen(hl_pen)
        painter.drawArc(rect, round(hl_start * 16), round(-hl_span * 16))

    if charging and settings.show_charging:
        _draw_lightning_bolt(
            painter,
            size / 2.0,
            size / 2.0,
            size * 0.44,
            _rgba_to_qcolor(colors["charging_accent"]),
        )


def _draw_battery_vector_icon(
    painter: "QPainter",
    size: int,
    level: int,
    charging: bool,
    horizontal: bool,
    settings: TrayBatterySettings,
    colors: dict,
    taskbar_theme: str,
) -> None:
    lvl = max(0, min(100, int(level)))
    fg = _rgba_to_qcolor(colors["primary"])
    border_w = max(1.2, size * 0.085)

    if horizontal:
        nub_w = max(1.5, size * 0.09)
        nub_h = max(3.0, size * 0.28)
        body_x = max(1.0, size * 0.06) + border_w / 2.0
        body_w = max(6.0, size - body_x - nub_w - max(1.5, size * 0.08) - border_w / 2.0)
        body_h = max(6.0, size * 0.54)
        body_y = (size - body_h) / 2.0
        body_rect = QRectF(body_x, body_y, body_w, body_h)

        nub_x = body_rect.right() + border_w * 0.5 + max(0.5, size * 0.02)
        nub_y = (size - nub_h) / 2.0
        nub_rect = QRectF(nub_x, nub_y, nub_w, nub_h)
    else:
        nub_w = max(3.0, size * 0.28)
        nub_h = max(1.5, size * 0.09)
        body_y = max(1.0, size * 0.06) + nub_h + max(0.5, size * 0.02) + border_w / 2.0
        body_h = max(6.0, size - body_y - max(1.0, size * 0.06) - border_w / 2.0)
        body_w = max(6.0, size * 0.54)
        body_x = (size - body_w) / 2.0
        body_rect = QRectF(body_x, body_y, body_w, body_h)

        nub_x = (size - nub_w) / 2.0
        nub_y = body_rect.top() - border_w * 0.5 - nub_h - max(0.5, size * 0.02)
        nub_rect = QRectF(nub_x, nub_y, nub_w, nub_h)

    radius = max(1.5, size * 0.10)
    painter.setPen(QPen(fg, border_w, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawRoundedRect(body_rect, radius, radius)

    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(fg)
    painter.drawRoundedRect(nub_rect, max(0.8, radius * 0.4), max(0.8, radius * 0.4))

    if lvl > 0:
        inset = border_w * 0.85 + max(0.8, size * 0.04)
        inner_rect = body_rect.adjusted(inset, inset, -inset, -inset)
        if inner_rect.width() > 0.5 and inner_rect.height() > 0.5:
            frac = lvl / 100.0
            if horizontal:
                fill_w = max(1.0, inner_rect.width() * frac)
                fill_rect = QRectF(inner_rect.left(), inner_rect.top(), fill_w, inner_rect.height())
            else:
                fill_h = max(1.0, inner_rect.height() * frac)
                fill_rect = QRectF(
                    inner_rect.left(),
                    inner_rect.bottom() - fill_h,
                    inner_rect.width(),
                    fill_h,
                )
            painter.setBrush(fg)
            painter.drawRoundedRect(fill_rect, max(0.8, radius * 0.35), max(0.8, radius * 0.35))

    if charging and settings.show_charging:
        outline = QColor(18, 18, 18, 220) if taskbar_theme != "light" else QColor(245, 245, 245, 220)
        _draw_lightning_bolt(
            painter,
            body_rect.center().x(),
            body_rect.center().y(),
            (body_rect.height() if horizontal else body_rect.width()) * 0.85,
            _rgba_to_qcolor(colors["charging_accent"]),
            outline_color=outline,
        )


def render_tray_battery_pixmap(
    level: int,
    charging: bool,
    connected: bool,
    taskbar_theme: str,
    settings: TrayBatterySettings,
    size: int = 32,
    default_config_dir: str = CONFIG_DIR,
) -> "QPixmap":
    """Render a square ``size x size`` QPixmap representing mouse battery state."""
    if not _QT_AVAILABLE:  # pragma: no cover - requires PySide6
        raise RuntimeError("PySide6 is required to render tray battery pixmaps")

    px_size = max(16, int(size))
    if settings.style == "custom":
        custom_path = resolve_custom_icon_path(
            level, taskbar_theme, settings.custom_dir, default_config_dir
        )
        if custom_path:
            loaded = QPixmap(custom_path)
            if not loaded.isNull():
                canvas = QPixmap(px_size, px_size)
                canvas.fill(Qt.GlobalColor.transparent)
                scaled = loaded.scaled(
                    px_size,
                    px_size,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
                painter = QPainter(canvas)
                painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
                dx = (px_size - scaled.width()) // 2
                dy = (px_size - scaled.height()) // 2
                painter.drawPixmap(dx, dy, scaled)
                painter.end()
                return canvas

    colors = resolve_tray_colors(level, charging, connected, taskbar_theme, settings)
    pixmap = QPixmap(px_size, px_size)
    pixmap.fill(Qt.GlobalColor.transparent)

    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

    try:
        if settings.style == "ring":
            _draw_ring_icon(painter, px_size, level, charging, settings, colors)
        elif settings.style == "battery_horizontal":
            _draw_battery_vector_icon(
                painter, px_size, level, charging, True, settings, colors, taskbar_theme
            )
        elif settings.style == "battery_vertical":
            _draw_battery_vector_icon(
                painter, px_size, level, charging, False, settings, colors, taskbar_theme
            )
        else:
            _draw_number_icon(painter, px_size, level, charging, settings, colors)
    finally:
        painter.end()

    return pixmap


class TrayBatteryIconRenderer:
    """Cached multi-size QIcon / macOS NSStatusItem pixmap builder."""

    def __init__(
        self,
        default_config_dir: str = CONFIG_DIR,
        max_cache_entries: int = _MAX_ICON_CACHE_ENTRIES,
    ) -> None:
        self._default_config_dir = default_config_dir
        self._max_cache_entries = max(4, int(max_cache_entries))
        self._cache: OrderedDict[tuple, "QIcon"] = OrderedDict()

    def clear_cache(self) -> None:
        self._cache.clear()

    def _custom_mtime_key(
        self,
        level: int,
        taskbar_theme: str,
        settings: TrayBatterySettings,
    ) -> float | None:
        if settings.style != "custom":
            return None
        path = resolve_custom_icon_path(
            level, taskbar_theme, settings.custom_dir, self._default_config_dir
        )
        if not path:
            return None
        try:
            return os.path.getmtime(path)
        except OSError:
            return None

    def get_icon(
        self,
        level: int,
        charging: bool,
        connected: bool,
        taskbar_theme: str,
        settings: TrayBatterySettings,
    ) -> "QIcon":
        if not _QT_AVAILABLE:  # pragma: no cover - requires PySide6
            raise RuntimeError("PySide6 is required to build tray battery QIcons")

        lvl = max(0, min(100, int(level)))
        theme = "light" if str(taskbar_theme).lower() == "light" else "dark"
        cache_key = (
            settings.style,
            lvl,
            bool(charging),
            bool(connected),
            theme,
            settings.color_mode,
            settings.font_name,
            settings.custom_color,
            settings.ring_bg_color,
            settings.low_threshold,
            bool(settings.show_charging),
            settings.custom_dir,
            self._custom_mtime_key(lvl, theme, settings),
        )
        cached = self._cache.get(cache_key)
        if cached is not None:
            self._cache.move_to_end(cache_key)
            return cached

        icon = QIcon()
        for px_size in TRAY_ICON_SIZES:
            pm = render_tray_battery_pixmap(
                lvl,
                bool(charging),
                bool(connected),
                theme,
                settings,
                size=px_size,
                default_config_dir=self._default_config_dir,
            )
            icon.addPixmap(pm)

        self._cache[cache_key] = icon
        while len(self._cache) > self._max_cache_entries:
            self._cache.popitem(last=False)
        return icon

    def render_macos_pixmap(
        self,
        level: int,
        charging: bool,
        connected: bool,
        settings: TrayBatterySettings,
    ) -> tuple["QPixmap", bool]:
        """Return a 44px (@2x for 22pt menu-bar) QPixmap and AppKit template flag."""
        if not _QT_AVAILABLE:  # pragma: no cover - requires PySide6
            raise RuntimeError("PySide6 is required to render macOS status pixmaps")

        lvl = max(0, min(100, int(level)))
        colors = resolve_tray_colors(lvl, bool(charging), bool(connected), "dark", settings)
        pixmap = render_tray_battery_pixmap(
            lvl,
            bool(charging),
            bool(connected),
            "dark",
            settings,
            size=44,
            default_config_dir=self._default_config_dir,
        )
        pixmap.setDevicePixelRatio(2.0)
        return pixmap, bool(colors["is_monochrome"])
