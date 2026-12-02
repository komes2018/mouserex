import ast
import os
import re
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from ui import tray_battery as tb


REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_locale_translations() -> dict[str, dict[str, str]]:
    """Extract _TRANSLATIONS dict from ui/locale_manager.py without importing PySide6."""
    path = os.path.join(REPO_ROOT, "ui", "locale_manager.py")
    with open(path, encoding="utf-8") as fh:
        tree = ast.parse(fh.read(), filename=path)
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "_TRANSLATIONS":
                    return ast.literal_eval(node.value)
    raise AssertionError("_TRANSLATIONS not found in ui/locale_manager.py")


def _check_qml_brackets_balanced(qml_source: str) -> None:
    """Verify {}, (), [] are balanced outside JS/QML strings and comments."""
    pairs = {"{": "}", "(": ")", "[": "]"}
    closing = {v: k for k, v in pairs.items()}
    stack = []
    i = 0
    n = len(qml_source)
    in_line_comment = False
    in_block_comment = False
    quote = None

    while i < n:
        ch = qml_source[i]
        nxt = qml_source[i + 1] if i + 1 < n else ""

        if in_line_comment:
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue
        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
                continue
            i += 1
            continue
        if quote is not None:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue

        if ch == "/" and nxt == "/":
            in_line_comment = True
            i += 2
            continue
        if ch == "/" and nxt == "*":
            in_block_comment = True
            i += 2
            continue
        if ch in ('"', "'"):
            quote = ch
            i += 1
            continue

        if ch in pairs:
            stack.append(ch)
        elif ch in closing:
            if not stack or stack[-1] != closing[ch]:
                raise AssertionError(f"Unmatched {ch!r} at index {i}")
            stack.pop()
        i += 1

    if stack:
        raise AssertionError(f"Unclosed QML delimiters: {stack}")


class TrayBatterySettingsAndColorsTests(unittest.TestCase):
    def test_normalizers_and_hex_color_parsing(self):
        self.assertEqual(tb.normalize_tray_style("RING"), "ring")
        self.assertEqual(tb.normalize_tray_style("unknown"), "number")
        self.assertEqual(tb.normalize_color_mode("STATUS"), "status")
        self.assertEqual(tb.normalize_color_mode(123), "system")

        self.assertEqual(tb.normalize_hex_color("#0af"), "#00AAFF")
        self.assertEqual(tb.normalize_hex_color("00d26a"), "#00D26A")
        self.assertEqual(tb.normalize_hex_color("#11223344"), "#11223344")
        self.assertEqual(tb.normalize_hex_color("not-a-color"), "")
        self.assertEqual(tb.parse_hex_rgba("#00d26a"), (0, 210, 106, 255))
        self.assertEqual(tb.parse_hex_rgba("#00d26a80"), (0, 210, 106, 128))
        self.assertIsNone(tb.parse_hex_rgba(""))

        self.assertEqual(tb.clamp_low_threshold(1), 5)
        self.assertEqual(tb.clamp_low_threshold(99), 50)
        self.assertEqual(tb.clamp_low_threshold("20"), 20)
        self.assertEqual(tb.clamp_low_threshold(True), 15)

    def test_from_settings_sanitizes_values(self):
        s = tb.TrayBatterySettings.from_settings(
            {
                "tray_battery_enabled": False,
                "tray_battery_style": "invalid",
                "tray_battery_color_mode": "CUSTOM",
                "tray_battery_font": "  Segoe UI  ",
                "tray_battery_custom_color": "#4cd083",
                "tray_battery_low_threshold": 2,
                "tray_battery_low_notify": False,
                "tray_battery_show_charging": False,
            }
        )
        self.assertFalse(s.enabled)
        self.assertEqual(s.style, "number")
        self.assertEqual(s.color_mode, "custom")
        self.assertEqual(s.font_name, "Segoe UI")
        self.assertEqual(s.custom_color, "#4CD083")
        self.assertEqual(s.low_threshold, 5)
        self.assertFalse(s.low_notify)
        self.assertFalse(s.show_charging)

    def test_resolve_tray_colors_across_themes_and_modes(self):
        base = tb.TrayBatterySettings()

        dark_colors = tb.resolve_tray_colors(80, False, True, "dark", base)
        self.assertEqual(dark_colors["primary"], tb.DARK_FG)
        self.assertFalse(dark_colors["is_low"])
        self.assertTrue(dark_colors["is_monochrome"])

        light_colors = tb.resolve_tray_colors(80, False, True, "light", base)
        self.assertEqual(light_colors["primary"], tb.LIGHT_FG)
        self.assertTrue(light_colors["is_monochrome"])

        low_colors = tb.resolve_tray_colors(15, False, True, "dark", base)
        self.assertEqual(low_colors["primary"], tb.LOW_RED)
        self.assertTrue(low_colors["is_low"])
        self.assertFalse(low_colors["is_monochrome"])

        charging_colors = tb.resolve_tray_colors(10, True, True, "dark", base)
        self.assertFalse(charging_colors["is_low"])
        self.assertEqual(charging_colors["charging_accent"], tb.CHARGING_ACCENT)
        self.assertFalse(charging_colors["is_monochrome"])

        status_settings = tb.TrayBatterySettings(color_mode="status")
        self.assertEqual(
            tb.resolve_tray_colors(75, False, True, "dark", status_settings)["primary"],
            tb.STATUS_GREEN,
        )
        self.assertEqual(
            tb.resolve_tray_colors(75, False, False, "dark", status_settings)["primary"],
            tb.LOW_RED,
        )

        custom_settings = tb.TrayBatterySettings(
            style="number",
            color_mode="custom",
            custom_color="#123456",
        )
        custom_conn = tb.resolve_tray_colors(75, False, True, "dark", custom_settings)
        self.assertEqual(custom_conn["primary"], (0x12, 0x34, 0x56, 255))
        self.assertFalse(custom_conn["is_monochrome"])
        custom_disc = tb.resolve_tray_colors(75, False, False, "dark", custom_settings)
        self.assertEqual(custom_disc["primary"], (0x12, 0x34, 0x56, 128))

        ring_settings = tb.TrayBatterySettings(style="ring", color_mode="system")
        ring_colors = tb.resolve_tray_colors(85, False, True, "light", ring_settings)
        self.assertEqual(ring_colors["primary"], tb.RING_GREEN)
        self.assertEqual(ring_colors["track"], tb.RING_BG_LIGHT)
        self.assertFalse(ring_colors["is_monochrome"])


class LowBatteryTrackerTests(unittest.TestCase):
    def test_hysteresis_and_reset_behavior(self):
        tracker = tb.LowBatteryTracker(hysteresis_delta=10)

        self.assertFalse(tracker.evaluate(50, False, 15, True, "mx3s"))
        # Enters <= 15 -> fires once
        self.assertTrue(tracker.evaluate(15, False, 15, True, "mx3s"))
        # Repeated / lower values stay silent
        self.assertFalse(tracker.evaluate(15, False, 15, True, "mx3s"))
        self.assertFalse(tracker.evaluate(10, False, 15, True, "mx3s"))
        # Deadband (15, 25] keeps muted state
        self.assertFalse(tracker.evaluate(25, False, 15, True, "mx3s"))
        self.assertFalse(tracker.evaluate(14, False, 15, True, "mx3s"))
        # Above 25 clears notified state so dipping again fires once
        self.assertFalse(tracker.evaluate(26, False, 15, True, "mx3s"))
        self.assertTrue(tracker.evaluate(14, False, 15, True, "mx3s"))
        # Charging resets
        self.assertFalse(tracker.evaluate(14, True, 15, True, "mx3s"))
        self.assertTrue(tracker.evaluate(14, False, 15, True, "mx3s"))
        # Device change resets
        self.assertTrue(tracker.evaluate(12, False, 15, True, "mx4"))
        # Disabled suppresses without locking out future enabled check
        self.assertFalse(tracker.evaluate(10, False, 15, False, "mx_new"))
        self.assertTrue(tracker.evaluate(10, False, 15, True, "mx_new"))


class TooltipCustomIconAndThemeTests(unittest.TestCase):
    def test_format_tray_tooltip(self):
        self.assertEqual(
            tb.format_tray_tooltip("MX Master 3S", True, 85, False),
            "Mouser — MX Master 3S: 85%",
        )
        self.assertEqual(
            tb.format_tray_tooltip("MX Master 3S", True, 85, True, charging_label="Charging"),
            "Mouser — MX Master 3S: 85% (Charging)",
        )
        self.assertEqual(
            tb.format_tray_tooltip("MX Master 3S", True, -1, False),
            "Mouser — MX Master 3S",
        )
        self.assertEqual(
            tb.format_tray_tooltip("MX Master 3S", False, 85, False, disconnected_label="Disconnected"),
            "Mouser — MX Master 3S (Disconnected)",
        )
        self.assertEqual(
            tb.format_tray_tooltip("", False, -1, False, disconnected_label="Disconnected"),
            "Mouser (Disconnected)",
        )

    def test_resolve_custom_icon_path_priority(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "dark"), exist_ok=True)
            os.makedirs(os.path.join(tmp, "light"), exist_ok=True)
            flat = os.path.join(tmp, "50.png")
            themed_sub = os.path.join(tmp, "dark", "50.png")
            themed_suffix = os.path.join(tmp, "50_dark.png")
            only_sub = os.path.join(tmp, "light", "30.png")
            only_suffix = os.path.join(tmp, "20_dark.png")

            for p in (flat, themed_sub, themed_suffix, only_sub, only_suffix):
                with open(p, "wb") as fh:
                    fh.write(b"PNG")

            self.assertEqual(tb.resolve_custom_icon_path(50, "dark", tmp, tmp), flat)
            self.assertEqual(tb.resolve_custom_icon_path(30, "light", tmp, tmp), only_sub)
            self.assertEqual(tb.resolve_custom_icon_path(20, "dark", tmp, tmp), only_suffix)
            self.assertIsNone(tb.resolve_custom_icon_path(99, "dark", tmp, tmp))
            self.assertIsNone(tb.resolve_custom_icon_path(-1, "dark", tmp, tmp))

    def test_get_windows_taskbar_theme(self):
        class _FakeKey:
            def __init__(self, val):
                self.val = val

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        def make_winreg(val=None, error=None):
            def open_key(_root, _subkey):
                if error is not None:
                    raise error
                return _FakeKey(val)

            return SimpleNamespace(
                HKEY_CURRENT_USER=object(),
                OpenKey=open_key,
                QueryValueEx=lambda key, _name: (key.val, 4),
            )

        with patch.object(tb.sys, "platform", "win32"):
            with patch.dict(sys.modules, {"winreg": make_winreg(val=0)}):
                self.assertEqual(tb.get_windows_taskbar_theme(), "dark")
            with patch.dict(sys.modules, {"winreg": make_winreg(val=1)}):
                self.assertEqual(tb.get_windows_taskbar_theme(), "light")
            with patch.dict(sys.modules, {"winreg": make_winreg(error=OSError("missing"))}):
                self.assertEqual(tb.get_windows_taskbar_theme(), "dark")


class TrayBatteryLocaleAndQmlTests(unittest.TestCase):
    def test_all_scroll_page_and_tray_battery_locale_keys_exist_in_all_locales(self):
        translations = _load_locale_translations()
        self.assertEqual(set(translations.keys()), {"en", "zh_CN", "zh_TW"})

        scroll_qml_path = os.path.join(REPO_ROOT, "ui", "qml", "ScrollPage.qml")
        with open(scroll_qml_path, encoding="utf-8") as fh:
            qml_text = fh.read()
        _check_qml_brackets_balanced(qml_text)

        qml_no_comments = re.sub(r"//.*", "", qml_text)
        qml_keys = set(re.findall(r'\bs\["([^"]+)"\]', qml_no_comments))
        tray_required = {
            "tray.no_mouse",
            "tray.battery_unknown",
            "tray.charging",
            "tray.disconnected",
            "tray.refresh_battery",
            "tray.battery_menu",
            "tray.battery_enabled",
            "tray.style_number",
            "tray.style_ring",
            "tray.style_battery_horizontal",
            "tray.style_battery_vertical",
            "tray.style_custom",
            "tray.color_system",
            "tray.color_status",
            "tray.color_custom",
            "tray.low_battery_notify",
            "tray.low_battery_notice",
        }
        scroll_battery_required = {
            "scroll.tray_battery",
            "scroll.tray_battery_desc",
            "scroll.tray_battery_enabled",
            "scroll.tray_battery_style",
            "scroll.tray_battery_color_mode",
            "scroll.tray_battery_font",
            "scroll.tray_battery_font_placeholder",
            "scroll.tray_battery_custom_color",
            "scroll.tray_battery_custom_color_placeholder",
            "scroll.tray_battery_custom_dir_hint",
            "scroll.tray_battery_show_charging",
            "scroll.tray_battery_low_notify",
            "scroll.tray_battery_low_threshold",
        }
        required = qml_keys | tray_required | scroll_battery_required

        for locale, strings in translations.items():
            with self.subTest(locale=locale):
                missing = sorted(required - set(strings.keys()))
                self.assertFalse(missing, f"{locale} missing keys: {missing}")
                for key in required:
                    self.assertTrue(
                        str(strings[key]).strip(),
                        f"{locale} key {key!r} is empty",
                    )


@unittest.skipIf(not tb._QT_AVAILABLE, "PySide6 not installed in test environment")
class TrayBatteryQtRenderingTests(unittest.TestCase):
    def test_render_all_styles_and_levels(self):
        script = (
            "from PySide6.QtGui import QGuiApplication\n"
            "from ui import tray_battery as tb\n"
            "app = QGuiApplication.instance() or QGuiApplication([])\n"
            "renderer = tb.TrayBatteryIconRenderer()\n"
            "for style in tb.TRAY_BATTERY_STYLES:\n"
            "    for level in (0, 15, 85, 100):\n"
            "        for charging in (False, True):\n"
            "            settings = tb.TrayBatterySettings(style=style)\n"
            "            pm = tb.render_tray_battery_pixmap(level, charging, True, 'dark', settings, size=32)\n"
            "            assert not pm.isNull(), f'null pixmap for {style} {level} {charging}'\n"
            "            assert pm.width() == 32 and pm.height() == 32\n"
            "            icon = renderer.get_icon(level, charging, True, 'dark', settings)\n"
            "            assert not icon.isNull(), f'null icon for {style} {level} {charging}'\n"
        )
        env = {**os.environ, "QT_QPA_PLATFORM": "offscreen"}
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Offscreen Qt rendering subprocess failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )


if __name__ == "__main__":
    unittest.main()
