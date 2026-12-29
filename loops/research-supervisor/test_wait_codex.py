"""Synthetic screen checks; no terminal commands or real waits."""
import contextlib
import importlib.util
import io
from pathlib import Path
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location(
    "watcher", Path(__file__).with_name("wait-codex.py")
)
watcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watcher)


class ScreenTests(unittest.TestCase):
    def observe(self, screens: list[list[str]]) -> tuple[int, str, int]:
        output = io.StringIO()
        with patch.object(watcher.time, "time", return_value=100), \
                patch.object(watcher.time, "sleep"), \
                patch.object(watcher, "latest_reply", return_value=None), \
                patch.object(watcher, "codex_pane", return_value=(29, None)), \
                patch.object(watcher, "screen_tail", side_effect=screens) as screen, \
                contextlib.redirect_stdout(output):
            result = watcher.watch("synthetic-session", Path("unused"))
        return result, output.getvalue(), screen.call_count

    def assert_busy(self, line: str) -> None:
        idle = ["Ask Codex to do anything"]
        result, output, polls = self.observe([idle] * 5 + [[line, *idle]] + [idle] * 6)
        self.assertEqual(result, 0)
        self.assertIn("idle without a reply record", output)
        self.assertEqual(polls, 12)

    def assert_attention(self, line: str) -> None:
        idle = ["Ask Codex to do anything"]
        result, output, polls = self.observe([[line, *idle]] + [idle] * 6)
        self.assertEqual(result, 3)
        self.assertIn("needs attention", output)
        self.assertEqual(polls, 1)

    def test_compaction_is_busy(self) -> None:
        self.assert_busy("Compacting context (... esc to interrupt)")

    def test_background_terminal_is_busy(self) -> None:
        self.assert_busy("Waiting for background terminal (... esc to interrupt)")

    def test_interrupt_marker_is_case_insensitive(self) -> None:
        self.assert_busy("Processing (Esc to interrupt)")

    def test_working_remains_busy(self) -> None:
        self.assert_busy("Working")

    def test_goal_remains_busy(self) -> None:
        self.assert_busy("Pursuing goal")

    def test_informational_menu_does_not_require_attention(self) -> None:
        screen = ["› 1. Continue", "No action is required", "Ask Codex to do anything"]
        result, output, polls = self.observe([screen] * 6)
        self.assertEqual(result, 0)
        self.assertIn("idle without a reply record", output)
        self.assertEqual(polls, 6)

    def test_other_menu_requires_attention(self) -> None:
        self.assert_attention("› 1. Confirm operation")

    def test_usage_limit_overrides_informational_menu(self) -> None:
        self.assert_attention("› 1. Continue\nNo action is required\nusage limit")

    def test_rate_limit_overrides_informational_menu(self) -> None:
        self.assert_attention("› 1. Continue\nNo action is required\nrate limit")

    def test_confirmation_overrides_informational_menu(self) -> None:
        self.assert_attention("› 1. Continue\nNo action is required\npress enter to confirm")


if __name__ == "__main__":
    unittest.main()
