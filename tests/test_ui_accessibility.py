from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from filetransfer.ui import theme
from filetransfer.ui.feedback import recent_log_lines
from filetransfer.ui.keyboard import next_focus


def contrast(first, second):
    def lightness(color):
        rgb = [int(color[index:index + 2], 16) / 255 for index in (1, 3, 5)]
        linear = [value / 12.92 if value <= .04045 else ((value + .055) / 1.055) ** 2.4
                  for value in rgb]
        return sum(value * weight for value, weight in zip(linear, (.2126, .7152, .0722)))

    dark, light = sorted((lightness(first), lightness(second)))
    return (light + .05) / (dark + .05)


class AccessibilityTests(TestCase):
    def test_text_and_control_contrast(self):
        for foreground in (theme.text, theme.text_sub, theme.text_mute, theme.red_text, theme.red_soft,
                           theme.ok, theme.warn):
            for background in (theme.surface, theme.surface_inset, theme.surface_pick):
                with self.subTest(foreground=foreground, background=background):
                    self.assertGreaterEqual(contrast(foreground, background), 4.5)
        for office, (_, accent, tint) in theme.offices.items():
            self.assertGreaterEqual(contrast(accent, theme.bg), 4.5, office)
            for foreground in (theme.text, theme.text_sub, theme.text_mute, theme.red_text, theme.red_soft,
                               theme.ok, theme.warn, theme.folder, accent):
                with self.subTest(office=office, foreground=foreground):
                    self.assertGreaterEqual(contrast(foreground, tint), 4.5)
        for background in (theme.brand_red, theme.primary_hover, theme.primary_pressed):
            self.assertGreaterEqual(contrast(theme.text, background), 4.5)
        for border in (theme.ctl_border, theme.focus, theme.folder, theme.checkbox_border):
            self.assertGreaterEqual(contrast(border, theme.surface), 3)
        self.assertGreaterEqual(contrast(theme.ctl_border, theme.surface_pick), 3)

    def test_focus_skips_disabled_and_hidden_controls_in_each_direction(self):
        def widget(visible=True, disabled=False):
            control = Mock()
            control.winfo_viewable.return_value = visible
            control.instate.return_value = disabled
            return control

        first, disabled, hidden, last = widget(), widget(disabled=True), widget(visible=False), widget()
        ordered = [first, disabled, hidden, last]
        self.assertIs(next_focus(ordered, first), last)
        self.assertIs(next_focus(ordered, last, reverse=True), first)
        self.assertIs(next_focus(ordered, last), first)
        self.assertIsNone(next_focus([disabled, hidden], None))

    def test_log_history_reads_only_last_200_lines(self):
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as sandbox:
            log = Path(sandbox) / "transfer.log"
            rows = [f"{index:03} 테스트 항목" for index in range(320)]
            log.write_text("\n".join(rows), encoding="utf-8")
            self.assertEqual(recent_log_lines(log), rows[-200:])
