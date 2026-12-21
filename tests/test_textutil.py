"""Unit tests for display-width-aware truncation, wrapping, and formatting."""

import unittest

from agy_sessions.textutil import (
    clean_user_prompt,
    clip_to_width,
    display_width,
    format_compact_count,
    format_duration,
    format_relative_time,
    format_size,
    format_tokens,
    pad_to_width,
    smart_snippet_truncate,
    smart_truncate,
    wrap_text,
)


class TestTextUtil(unittest.TestCase):
    def test_smart_truncate_word_boundary(self):
        s = "Fix the Stripe webhook idempotency issue when retrying failed invoices"
        out = smart_truncate(s, 36)
        self.assertLessEqual(display_width(out), 36)
        self.assertTrue(out.endswith("…"))
        # Should cut cleanly at a word boundary, not mid-word
        self.assertFalse(out.endswith("idemp…"))
        self.assertIn("webhook", out)

    def test_smart_truncate_strips_dangling_punct_and_ansi(self):
        s = "\033[31mHello,\033[0m   world:  \n\tthis is a very long sentence"
        out = smart_truncate(s, 16)
        self.assertNotIn("\033", out)
        self.assertNotIn("\n", out)
        self.assertLessEqual(display_width(out), 16)
        self.assertFalse(out.endswith(":…"))

    def test_wide_unicode_width_safety(self):
        s = "日本語のテスト会話タイトルが長すぎる場合の切り捨て処理"
        out = smart_truncate(s, 14)
        self.assertLessEqual(display_width(out), 14)
        self.assertTrue(out.endswith("…"))

        clipped = clip_to_width("🚀✨🎉 very long emoji title", 8)
        self.assertLessEqual(display_width(clipped), 8)
        self.assertEqual(clip_to_width("   abc   ", 8), "   abc  ")
        self.assertEqual(clip_to_width("     ", 5), "     ")

    def test_pad_to_width(self):
        p = pad_to_width("abc", 6, align="right")
        self.assertEqual(p, "   abc")
        self.assertEqual(display_width(p), 6)

    def test_wrap_text_with_max_lines_and_overflow_count(self):
        long_prompt = " ".join(["sentence"] * 60)
        lines, hidden = wrap_text(long_prompt, width=30, max_lines=3)
        self.assertEqual(len(lines), 3)
        self.assertGreater(hidden, 100)
        for ln in lines:
            self.assertLessEqual(display_width(ln), 30)
        self.assertTrue(lines[-1].endswith("…"))

    def test_wrap_text_long_unbroken_url(self):
        url = "https://example.com/" + ("a" * 80)
        lines, hidden = wrap_text(url, width=25)
        self.assertEqual(hidden, 0)
        self.assertGreaterEqual(len(lines), 4)
        for ln in lines:
            self.assertLessEqual(display_width(ln), 25)

    def test_clean_user_prompt(self):
        raw = (
            "<USER_REQUEST>\nFix bug\nwith newlines\n</USER_REQUEST>\n"
            "<ADDITIONAL_METADATA>ignored</ADDITIONAL_METADATA>"
        )
        self.assertEqual(clean_user_prompt(raw, single_line=True), "Fix bug with newlines")
        self.assertEqual(clean_user_prompt(raw, single_line=False), "Fix bug\nwith newlines")

    def test_formatters(self):
        now = 1_766_300_000.0
        self.assertEqual(format_relative_time(now - 20, now=now), "now")
        self.assertEqual(format_relative_time(now - 300, now=now), "5m")
        self.assertEqual(format_relative_time(now - 7200, now=now), "2h")
        self.assertEqual(format_duration(125), "2m 5s")
        self.assertEqual(format_size(1536), "1.5 KB")
        self.assertEqual(format_tokens(142500), "142k")
        self.assertEqual(format_tokens(1250000), "1.25M")
        self.assertEqual(format_compact_count(0), "-")
        self.assertEqual(format_compact_count(9999), "9999")
        self.assertEqual(format_compact_count(22782), "22.8k")

    def test_smart_snippet_truncate_centers_on_match(self):
        long_line = ("This is a long prefix sentence with lots of unrelated historical context " * 3) + "featuring the blue-and-white striped flag design in the final clause."
        out = smart_snippet_truncate(long_line, ["stripe"], 55)
        self.assertLessEqual(display_width(out), 55)
        self.assertIn("striped", out)
        self.assertTrue(out.startswith("…"))


if __name__ == "__main__":
    unittest.main()
