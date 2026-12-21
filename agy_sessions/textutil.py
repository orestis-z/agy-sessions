"""Display-width-aware truncation, wrapping, sanitization, and formatting helpers."""

from __future__ import annotations

import os
import re
import time
import unicodedata
from datetime import datetime
from typing import Iterable, Optional

try:
    from wcwidth import wcwidth as _wcwidth  # type: ignore
except Exception:
    _wcwidth = None

_ANSI_RE = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
_CTRL_SINGLE_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
_CTRL_MULTI_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_WS_RE = re.compile(r"\s+")
_XML_BLOCK_RE = re.compile(
    r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|system-reminder)>.*?</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|system-reminder)>",
    re.DOTALL,
)


def char_width(ch: str) -> int:
    if not ch:
        return 0
    if _wcwidth is not None:
        w = _wcwidth(ch)
        return w if w > 0 else 0
    if ord(ch) < 32 or ord(ch) == 127:
        return 0
    cat = unicodedata.category(ch)
    if cat in ("Mn", "Me", "Cf"):
        return 0
    if unicodedata.east_asian_width(ch) in ("F", "W"):
        return 2
    return 1


def display_width(text: str) -> int:
    if not text:
        return 0
    return sum(char_width(ch) for ch in text)


def strip_ansi(text: str) -> str:
    if not text:
        return ""
    return _ANSI_RE.sub("", text)


def sanitize_single_line(text: str) -> str:
    if not text:
        return ""
    s = strip_ansi(text)
    s = _CTRL_SINGLE_RE.sub(" ", s)
    s = _WS_RE.sub(" ", s).strip()
    return s


def sanitize_multiline(text: str) -> str:
    if not text:
        return ""
    s = strip_ansi(text)
    s = s.replace("\r\n", "\n").replace("\r", "\n").replace("\t", "    ")
    s = _CTRL_MULTI_RE.sub("", s)
    return s


def clean_user_prompt(raw: str, single_line: bool = False) -> str:
    """Extract clean user request text from raw USER_INPUT content."""
    if not raw:
        return ""
    text = raw
    if "<USER_REQUEST>" in text:
        text = text.split("<USER_REQUEST>")[-1]
        if "</USER_REQUEST>" in text:
            text = text.split("</USER_REQUEST>")[0]
    else:
        text = _XML_BLOCK_RE.sub("", text)
    text = text.strip()
    if single_line:
        return sanitize_single_line(text)
    return sanitize_multiline(text)


def smart_truncate(text: str, max_width: int, ellipsis: str = "…") -> str:
    """Truncate text cleanly at word boundaries to fit within max_width terminal columns."""
    if max_width <= 0:
        return ""
    s = sanitize_single_line(text)
    if display_width(s) <= max_width:
        return s

    ell_w = display_width(ellipsis)
    if max_width <= ell_w:
        return ellipsis[:max_width]

    budget = max_width - ell_w
    acc: list[str] = []
    cur_w = 0
    for ch in s:
        cw = char_width(ch)
        if cur_w + cw > budget:
            break
        acc.append(ch)
        cur_w += cw

    cut = "".join(acc)

    # Prefer cutting at a word boundary if it preserves most of the available width.
    if len(cut) < len(s) and not s[len(cut)].isspace():
        last_space = cut.rfind(" ")
        if last_space > 0 and display_width(cut[:last_space]) >= int(budget * 0.55):
            cut = cut[:last_space]

    cut = cut.rstrip(" ,;:-–—([{")
    if not cut:
        cut = "".join(acc).rstrip()
    return f"{cut}{ellipsis}"


def clip_to_width(text: str, max_width: int) -> str:
    """Hard-clip text to exact max_width columns while preserving intentional spaces/padding."""
    if max_width <= 0 or not text:
        return ""
    s = strip_ansi(text).replace("\t", "    ")
    s = _CTRL_SINGLE_RE.sub(" ", s)
    acc: list[str] = []
    cur_w = 0
    for ch in s:
        cw = char_width(ch)
        if cur_w + cw > max_width:
            break
        acc.append(ch)
        cur_w += cw
    return "".join(acc)


def pad_to_width(text: str, width: int, align: str = "left", ellipsis: str = "…") -> str:
    """Truncate and space-pad a string to exact terminal column width."""
    if width <= 0:
        return ""
    trunc = smart_truncate(text, width, ellipsis=ellipsis)
    w = display_width(trunc)
    pad = max(0, width - w)
    if align == "right":
        return (" " * pad) + trunc
    if align == "center":
        left = pad // 2
        return (" " * left) + trunc + (" " * (pad - left))
    return trunc + (" " * pad)


def _wrap_paragraph(paragraph: str, width: int) -> list[str]:
    if width <= 1:
        return [clip_to_width(paragraph, max(1, width))]
    if not paragraph:
        return [""]

    stripped = paragraph.lstrip(" ")
    indent_len = min(len(paragraph) - len(stripped), max(0, width // 3))
    indent = " " * indent_len
    eff_width = max(4, width - indent_len)

    if display_width(paragraph) <= width:
        return [paragraph]

    words = stripped.split(" ")
    lines: list[str] = []
    current = ""
    current_w = 0

    for word in words:
        w_width = display_width(word)
        if not current:
            if w_width <= eff_width:
                current = word
                current_w = w_width
            else:
                chunk: list[str] = []
                cw_sum = 0
                for ch in word:
                    chw = char_width(ch)
                    if cw_sum + chw > eff_width and chunk:
                        lines.append(indent + "".join(chunk))
                        chunk = [ch]
                        cw_sum = chw
                    else:
                        chunk.append(ch)
                        cw_sum += chw
                current = "".join(chunk)
                current_w = cw_sum
        else:
            if current_w + 1 + w_width <= eff_width:
                current = f"{current} {word}"
                current_w += 1 + w_width
            else:
                lines.append(indent + current)
                if w_width <= eff_width:
                    current = word
                    current_w = w_width
                else:
                    chunk = []
                    cw_sum = 0
                    for ch in word:
                        chw = char_width(ch)
                        if cw_sum + chw > eff_width and chunk:
                            lines.append(indent + "".join(chunk))
                            chunk = [ch]
                            cw_sum = chw
                        else:
                            chunk.append(ch)
                            cw_sum += chw
                    current = "".join(chunk)
                    current_w = cw_sum

    if current or not lines:
        lines.append(indent + current)
    return lines


def wrap_text(
    text: str, width: int, max_lines: Optional[int] = None
) -> tuple[list[str], int]:
    """Wrap multiline text to terminal column width, optionally capping lines.

    Returns (lines, hidden_char_count).
    """
    clean = sanitize_multiline(text)
    if width <= 1:
        width = 1
    all_lines: list[str] = []
    for para in clean.split("\n"):
        all_lines.extend(_wrap_paragraph(para, width))

    if max_lines is None or len(all_lines) <= max_lines:
        return all_lines, 0

    shown = all_lines[:max_lines]
    hidden_text = " ".join(line.strip() for line in all_lines[max_lines:] if line.strip())
    hidden_chars = len(hidden_text)
    if shown:
        shown[-1] = smart_truncate(shown[-1] + " …", width, ellipsis="…")
    return shown, hidden_chars


def format_relative_time(ts: Optional[float], now: Optional[float] = None) -> str:
    """Compact human-readable relative time (fits cleanly in ~7 columns)."""
    if ts is None or ts <= 0:
        return "N/A"
    if now is None:
        now = time.time()
    diff = now - ts
    if diff < 0:
        diff = 0
    if diff < 60:
        return "now"
    if diff < 3600:
        return f"{int(diff // 60)}m"
    if diff < 86400:
        return f"{int(diff // 3600)}h"

    dt = datetime.fromtimestamp(ts)
    dt_now = datetime.fromtimestamp(now)
    day_diff = (dt_now.date() - dt.date()).days
    if day_diff == 1:
        return "Yest"
    if 1 < day_diff < 7:
        return f"{day_diff}d"
    if dt.year == dt_now.year:
        return dt.strftime("%b %d")
    return dt.strftime("%Y-%m")


def format_duration(seconds: Optional[float]) -> str:
    if seconds is None or seconds < 0:
        return "N/A"
    if seconds < 60:
        return f"{int(seconds)}s"
    minutes = seconds / 60.0
    if minutes < 60:
        return f"{int(minutes)}m {int(seconds % 60)}s"
    hours = minutes / 60.0
    if hours < 24:
        return f"{int(hours)}h {int(minutes % 60)}m"
    days = hours / 24.0
    return f"{int(days)}d {int(hours % 24)}h"


def format_size(bytes_val: int) -> str:
    if bytes_val < 1024:
        return f"{bytes_val} B"
    kb = bytes_val / 1024.0
    if kb < 1024:
        return f"{kb:.1f} KB"
    mb = kb / 1024.0
    if mb < 1024:
        return f"{mb:.1f} MB"
    gb = mb / 1024.0
    return f"{gb:.2f} GB"


def format_tokens(count: int) -> str:
    if count <= 0:
        return "0"
    if count < 1000:
        return str(count)
    if count < 1_000_000:
        val = count / 1000.0
        return f"{val:.1f}k" if val < 100 else f"{int(round(val))}k"
    return f"{count / 1_000_000:.2f}M"


def format_compact_count(count: int) -> str:
    """Format step counts cleanly into <= 5 chars (e.g. 42, 1440, 22.8k, 120k)."""
    if count <= 0:
        return "-"
    if count < 10000:
        return str(count)
    return format_tokens(count)


def smart_snippet_truncate(
    text: str,
    words: Optional[Iterable[str]],
    max_width: int,
    ellipsis: str = "…",
) -> str:
    """Truncate a grep snippet centered around the first matching word so matches stay visible."""
    if max_width <= 0:
        return ""
    s = sanitize_single_line(text)
    if display_width(s) <= max_width:
        return s
    word_list = [w for w in (words or []) if w]
    if not word_list:
        return smart_truncate(s, max_width, ellipsis=ellipsis)

    escaped = sorted((re.escape(w) for w in word_list), key=len, reverse=True)
    m = re.search(rf"\b({'|'.join(escaped)})", s, re.IGNORECASE)
    if not m:
        return smart_truncate(s, max_width, ellipsis=ellipsis)

    # If the match already fits cleanly near the start, keep the start of the sentence.
    if display_width(s[: m.end()]) <= max_width - 2:
        return smart_truncate(s, max_width, ellipsis=ellipsis)

    # Otherwise center a window around the match.
    match_center = (m.start() + m.end()) // 2
    half_chars = max(8, max_width // 2 - 2)
    start_idx = max(0, match_center - half_chars)
    # Snap start forward to a clean word boundary if we're mid-word
    if start_idx > 0 and not s[start_idx - 1].isspace():
        sp = s.find(" ", start_idx)
        if sp != -1 and sp < m.start():
            start_idx = sp + 1

    prefix = ellipsis if start_idx > 0 else ""
    body_budget = max(4, max_width - display_width(prefix))
    return prefix + smart_truncate(s[start_idx:], body_budget, ellipsis=ellipsis)


def shorten_path(path: str, home: Optional[str] = None) -> str:
    if not path:
        return ""
    if home is None:
        home = os.path.expanduser("~")
    if home and (path == home or path.startswith(home + os.sep)):
        return "~" + path[len(home):]
    return path


def workspace_badge(path: str) -> str:
    """Short folder label for multi-workspace list views."""
    if not path or path == "Unknown Workspace":
        return "unknown"
    return os.path.basename(path.rstrip("/")) or path


def highlight_ansi(
    text: str,
    words: Optional[Iterable[str]],
    highlight_color: str,
    context_color: str,
    reset_color: str,
) -> str:
    if not words or not text or not highlight_color:
        return text
    word_list = [w for w in words if w]
    if not word_list:
        return text
    try:
        escaped = sorted((re.escape(w) for w in word_list), key=len, reverse=True)
        pattern = re.compile(rf"\b({'|'.join(escaped)})", re.IGNORECASE)
        replacement = f"{highlight_color}\\1{reset_color}{context_color}"
        return pattern.sub(replacement, text)
    except Exception:
        return text
