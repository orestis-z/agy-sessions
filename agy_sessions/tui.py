"""Full-screen curses TUI: scrollable session browser, transcript viewer, and artifact inspector."""

from __future__ import annotations

import curses
import os
import re
import subprocess
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from .profiles import format_resume_command
from .store import (
    Session,
    TranscriptCache,
    deep_grep_sessions,
    enrich_session,
    filter_sessions_by_scope,
    filter_sessions_instant,
    normalize_path,
    sort_sessions,
)
from .textutil import (
    clip_to_width,
    display_width,
    format_compact_count,
    format_relative_time,
    format_size,
    format_tokens,
    pad_to_width,
    shorten_path,
    smart_snippet_truncate,
    smart_truncate,
    workspace_badge,
    wrap_text,
)
from .transcript import format_tool_args_compact, parse_transcript_file

# Color pair IDs
PAIR_NORMAL = 1
PAIR_ACCENT = 2
PAIR_GREEN = 3
PAIR_YELLOW = 4
PAIR_BLUE = 5
PAIR_MAGENTA = 6
PAIR_RED = 7
PAIR_SELECTED = 8
PAIR_SEARCH_HL = 9
PAIR_BADGE = 10

SCOPES = ("exact", "recursive", "all")
SCOPE_LABELS = {
    "exact": "Exact folder",
    "recursive": "Folder + subfolders",
    "all": "All workspaces",
}

SORT_MODES = ("recent", "steps", "duration", "size", "title")
SORT_LABELS = {
    "recent": "Recent",
    "steps": "Steps",
    "duration": "Duration",
    "size": "Size",
    "title": "Title",
}


def copy_to_clipboard(text: str) -> bool:
    """Copy text to system clipboard (macOS pbcopy, Linux wl-copy/xclip/xsel)."""
    cmds = [
        ["pbcopy"],
        ["wl-copy"],
        ["xclip", "-selection", "clipboard"],
        ["xsel", "--clipboard", "--input"],
    ]
    for cmd in cmds:
        try:
            res = subprocess.run(
                cmd,
                input=text.encode("utf-8"),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2.0,
                check=False,
            )
            if res.returncode == 0:
                return True
        except Exception:
            continue
    return False


@dataclass
class RenderedLine:
    text: str
    style: str = "normal"
    is_user_turn_start: bool = False
    search_match: bool = False


class TranscriptDocument:
    """Pre-wrapped scrollable transcript lines with turn bookmarks and search."""

    COMPACT_TOOL_LINES = 10

    def __init__(
        self,
        file_path: str,
        title: str = "",
        show_thoughts: bool = True,
        show_tools: bool = True,
        expand_tools: bool = False,
    ) -> None:
        self.file_path = file_path
        self.title = title or os.path.basename(file_path)
        self.show_thoughts = show_thoughts
        self.show_tools = show_tools
        self.expand_tools = expand_tools
        self.search_query = ""
        self.steps = parse_transcript_file(file_path)
        self.lines: list[RenderedLine] = []
        self.user_turn_lines: list[int] = []
        self.match_lines: list[int] = []
        self._last_width = 0

    def rebuild(self, width: int) -> None:
        width = max(24, width)
        self._last_width = width
        self.lines = []
        self.user_turn_lines = []
        self.match_lines = []

        rule = "─" * max(10, width - 2)
        user_idx = 0
        search_pat = re.compile(re.escape(self.search_query), re.IGNORECASE) if self.search_query else None

        def add_line(text: str, style: str = "normal", is_turn: bool = False) -> None:
            idx = len(self.lines)
            if is_turn:
                self.user_turn_lines.append(idx)
            matched = bool(search_pat and search_pat.search(text))
            if matched:
                self.match_lines.append(idx)
            self.lines.append(RenderedLine(text=text, style=style, is_user_turn_start=is_turn, search_match=matched))

        for step in self.steps:
            if step.is_user:
                user_idx += 1
                if self.lines:
                    add_line("", "normal")
                hdr = f" USER #{user_idx}  ·  {step.created_at} "
                pad_rule = "━" * max(2, width - display_width(hdr) - 1)
                add_line(clip_to_width(f"━{hdr}{pad_rule}", width), "user_hdr", is_turn=True)
                wrapped, _ = wrap_text(step.content or "(empty)", width - 2)
                for ln in wrapped:
                    add_line(f"  {ln}", "bold")

            elif step.is_assistant:
                if self.show_thoughts and step.thinking:
                    add_line("", "normal")
                    add_line(clip_to_width(f"┄ THOUGHTS ┄ {rule}", width), "thought")
                    wrapped, _ = wrap_text(step.thinking, width - 2)
                    for ln in wrapped:
                        add_line(f"  {ln}", "thought")

                if step.content:
                    add_line("", "normal")
                    model_tag = f" ({step.model})" if step.model else ""
                    hdr = f" ASSISTANT{model_tag}  ·  {step.created_at} "
                    pad_rule = "─" * max(2, width - display_width(hdr) - 1)
                    add_line(clip_to_width(f"─{hdr}{pad_rule}", width), "asst_hdr")
                    wrapped, _ = wrap_text(step.content, width - 2)
                    for ln in wrapped:
                        add_line(f"  {ln}", "normal")

                if step.tool_calls and self.show_tools:
                    add_line("", "normal")
                    for tc in step.tool_calls:
                        name = str(tc.get("name") or "tool")
                        arg_summary = format_tool_args_compact(tc.get("args"), max_width=max(20, width - len(name) - 10))
                        line_txt = f"  ▸ {name}" + (f"  {arg_summary}" if arg_summary else "")
                        add_line(clip_to_width(line_txt, width), "tool_call")

            elif step.is_tool_output and self.show_tools:
                exit_tag = f" [exit {step.exit_code}]" if step.exit_code is not None else ""
                add_line(
                    clip_to_width(f"  ⚙ {step.tool_label}{exit_tag}", width),
                    "tool_out_hdr",
                )
                raw_lines = (step.content or "(no output)").splitlines() or ["(no output)"]
                limit = None if self.expand_tools else self.COMPACT_TOOL_LINES
                shown_raw = raw_lines if limit is None else raw_lines[:limit]
                for rln in shown_raw:
                    wrapped, _ = wrap_text(rln, max(12, width - 4))
                    for wln in wrapped:
                        add_line(f"    {wln}", "tool_out")
                if limit is not None and len(raw_lines) > limit:
                    omitted = len(raw_lines) - limit
                    add_line(f"    … (+{omitted} more lines — press e to expand)", "dim")

            elif step.is_error and step.error:
                add_line("", "normal")
                add_line(clip_to_width(f"! SYSTEM ERROR  ·  {step.created_at}", width), "error")
                wrapped, _ = wrap_text(step.error, width - 2)
                for ln in wrapped:
                    add_line(f"  {ln}", "error")

        if not self.lines:
            add_line("  (Transcript contains no renderable steps with current filters)", "dim")


class BrowserState:
    """Pure, testable session browser state (filtering, sorting, scope, scroll clamping)."""

    def __init__(
        self,
        all_sessions: list[Session],
        target_dir: str,
        initial_scope: str = "exact",
        initial_sort: str = "recent",
        include_subagents: bool = False,
        include_archived: bool = False,
        initial_grep_words: Optional[list[str]] = None,
        use_turn_matching: bool = False,
        search_all: bool = False,
        cache: Optional[TranscriptCache] = None,
    ) -> None:
        self.all_sessions = all_sessions
        self.target_dir = target_dir
        self.target_real = normalize_path(target_dir) or target_dir
        self.scope = initial_scope if initial_scope in SCOPES else "exact"
        self.sort_by = initial_sort if initial_sort in SORT_MODES else "recent"
        self.include_subagents = include_subagents
        self.include_archived = include_archived
        self.use_turn_matching = use_turn_matching
        self.search_all = search_all
        self.cache = cache

        self.filter_query = ""
        self.grep_words: list[str] = list(initial_grep_words or [])
        self.visible_sessions: list[Session] = []
        self.selected_idx = 0
        self.scroll_offset = 0
        self.preview_scroll = 0
        self.preview_visible = True

        self.recompute()

    def count_for_scope(self, scope: str, include_subagents: Optional[bool] = None) -> int:
        inc_sub = self.include_subagents if include_subagents is None else include_subagents
        return len(
            filter_sessions_by_scope(
                self.all_sessions,
                self.target_dir,
                scope=scope,
                include_subagents=inc_sub,
                include_archived=self.include_archived,
            )
        )

    def hidden_subagent_count(self) -> int:
        if self.include_subagents:
            return 0
        with_sub = self.count_for_scope(self.scope, include_subagents=True)
        without_sub = self.count_for_scope(self.scope, include_subagents=False)
        return max(0, with_sub - without_sub)

    def recompute(self, keep_uuid: Optional[str] = None) -> None:
        if keep_uuid is None and self.visible_sessions and 0 <= self.selected_idx < len(self.visible_sessions):
            keep_uuid = self.visible_sessions[self.selected_idx].uuid

        scoped = filter_sessions_by_scope(
            self.all_sessions,
            self.target_dir,
            scope=self.scope,
            include_subagents=self.include_subagents,
            include_archived=self.include_archived,
        )

        if self.grep_words:
            scoped = deep_grep_sessions(
                scoped,
                self.grep_words,
                use_turn_matching=self.use_turn_matching,
                search_all=self.search_all,
                cache=self.cache,
            )
        else:
            for s in scoped:
                if s.matched_snippets:
                    s.matched_snippets = []
                    s.total_matches = 0

        if self.sort_by == "duration":
            for s in scoped:
                if not s.enriched:
                    enrich_session(s, cache=self.cache, load_brain_files=False)

        scoped = sort_sessions(scoped, sort_by=self.sort_by)

        if self.filter_query.strip():
            # Preserves sort order within metadata-first and FTS5 body-match tiers
            scoped = filter_sessions_instant(scoped, self.filter_query)

        self.visible_sessions = scoped

        if keep_uuid:
            for idx, s in enumerate(self.visible_sessions):
                if s.uuid == keep_uuid:
                    self.selected_idx = idx
                    break
            else:
                self.selected_idx = 0
        else:
            self.selected_idx = 0
        self.preview_scroll = 0
        self.clamp_selection()

    @property
    def selected_session(self) -> Optional[Session]:
        if 0 <= self.selected_idx < len(self.visible_sessions):
            return self.visible_sessions[self.selected_idx]
        return None

    def clamp_selection(self, viewport_height: int = 10) -> None:
        n = len(self.visible_sessions)
        if n == 0:
            self.selected_idx = 0
            self.scroll_offset = 0
            return
        self.selected_idx = max(0, min(self.selected_idx, n - 1))
        vp = max(1, viewport_height)
        if self.selected_idx < self.scroll_offset:
            self.scroll_offset = self.selected_idx
        elif self.selected_idx >= self.scroll_offset + vp:
            self.scroll_offset = self.selected_idx - vp + 1
        max_scroll = max(0, n - vp)
        self.scroll_offset = max(0, min(self.scroll_offset, max_scroll))

    def move(self, delta: int, viewport_height: int = 10) -> None:
        if not self.visible_sessions:
            return
        old = self.selected_idx
        self.selected_idx = max(0, min(len(self.visible_sessions) - 1, self.selected_idx + delta))
        if self.selected_idx != old:
            self.preview_scroll = 0
        self.clamp_selection(viewport_height)

    def cycle_scope(self) -> str:
        idx = SCOPES.index(self.scope)
        self.scope = SCOPES[(idx + 1) % len(SCOPES)]
        self.recompute()
        return self.scope

    def cycle_sort(self) -> str:
        idx = SORT_MODES.index(self.sort_by)
        self.sort_by = SORT_MODES[(idx + 1) % len(SORT_MODES)]
        self.recompute()
        return self.sort_by

    def toggle_subagents(self) -> bool:
        self.include_subagents = not self.include_subagents
        self.recompute()
        return self.include_subagents


class AgyTUI:
    """Curses-driven interactive TUI for agy-sessions."""

    def __init__(
        self,
        state: Optional[BrowserState] = None,
        reload_fn: Optional[Callable[[], list[Session]]] = None,
        use_color: bool = True,
        direct_transcript_path: Optional[str] = None,
        direct_transcript_title: str = "",
        direct_session: Optional[Session] = None,
        show_thoughts: bool = True,
        show_tools: bool = True,
    ) -> None:
        self.state = state
        self.reload_fn = reload_fn
        self.use_color = use_color
        self.direct_transcript_only = state is None
        self.show_thoughts = show_thoughts
        self.show_tools = show_tools

        self.mode = "transcript" if direct_transcript_path else "list"
        self.show_help = False

        self.input_mode: Optional[str] = None
        self.input_buf = ""

        self.toast_text = ""
        self.toast_style = "green"
        self.toast_until = 0.0

        self.transcript_doc: Optional[TranscriptDocument] = None
        self.transcript_session: Optional[Session] = direct_session
        self.transcript_scroll = 0
        if direct_transcript_path:
            self.transcript_doc = TranscriptDocument(
                direct_transcript_path,
                title=direct_transcript_title,
                show_thoughts=show_thoughts,
                show_tools=show_tools,
            )

        self.artifact_session: Optional[Session] = None
        self.artifact_idx = 0
        self.artifact_scroll = 0
        self.artifact_return_mode = "list"

        self._list_rect = (0, 0, 0, 0)
        self._list_inner_h = 10

        self.result_action: Optional[tuple[str, Any]] = None

    def set_toast(self, text: str, style: str = "green", duration: float = 2.5) -> None:
        self.toast_text = text
        self.toast_style = style
        self.toast_until = time.monotonic() + duration

    def _init_colors(self) -> None:
        if not self.use_color or not curses.has_colors():
            self.use_color = False
            return
        curses.start_color()
        try:
            curses.use_default_colors()
            bg = -1
        except curses.error:
            bg = curses.COLOR_BLACK

        curses.init_pair(PAIR_NORMAL, -1 if bg == -1 else curses.COLOR_WHITE, bg)
        curses.init_pair(PAIR_ACCENT, curses.COLOR_CYAN, bg)
        curses.init_pair(PAIR_GREEN, curses.COLOR_GREEN, bg)
        curses.init_pair(PAIR_YELLOW, curses.COLOR_YELLOW, bg)
        curses.init_pair(PAIR_BLUE, curses.COLOR_BLUE, bg)
        curses.init_pair(PAIR_MAGENTA, curses.COLOR_MAGENTA, bg)
        curses.init_pair(PAIR_RED, curses.COLOR_RED, bg)
        curses.init_pair(PAIR_SELECTED, curses.COLOR_BLACK, curses.COLOR_CYAN)
        curses.init_pair(PAIR_SEARCH_HL, curses.COLOR_BLACK, curses.COLOR_YELLOW)
        curses.init_pair(PAIR_BADGE, curses.COLOR_CYAN, bg)

    def _attr(self, pair_id: int, extra: int = 0) -> int:
        if not self.use_color:
            if pair_id in (PAIR_SELECTED, PAIR_SEARCH_HL):
                return curses.A_REVERSE | extra
            return extra
        return curses.color_pair(pair_id) | extra

    def _safe_addstr(self, scr: Any, y: int, x: int, text: str, attr: int = 0, max_w: Optional[int] = None) -> None:
        rows, cols = scr.getmaxyx()
        if y < 0 or y >= rows or x >= cols:
            return
        if x < 0:
            x = 0
        avail = cols - x
        if max_w is not None:
            avail = min(avail, max_w)
        if y == rows - 1:
            avail = min(avail, max(0, cols - x - 1))
        if avail <= 0:
            return
        clipped = clip_to_width(text, avail)
        if not clipped:
            return
        try:
            scr.addstr(y, x, clipped, attr)
        except curses.error:
            pass

    def _draw_box(
        self,
        scr: Any,
        y: int,
        x: int,
        h: int,
        w: int,
        title: str = "",
        footer: str = "",
        border_attr: int = 0,
        title_attr: int = 0,
        scroll_pos: Optional[tuple[int, int, int]] = None,
    ) -> None:
        if h < 2 or w < 4:
            return
        inner_w = w - 2

        if title:
            t_clip = smart_truncate(title, max(1, inner_w - 4))
            t_w = display_width(t_clip)
            rem = max(0, inner_w - t_w - 3)
            self._safe_addstr(scr, y, x, "╭─ ", border_attr)
            self._safe_addstr(scr, y, x + 3, t_clip, title_attr or border_attr)
            self._safe_addstr(scr, y, x + 3 + t_w, " " + ("─" * rem) + "╮", border_attr)
        else:
            self._safe_addstr(scr, y, x, "╭" + ("─" * inner_w) + "╮", border_attr)

        thumb_start = -1
        thumb_end = -1
        inner_h = h - 2
        if scroll_pos and inner_h > 0:
            offset, vis, total = scroll_pos
            if total > vis and vis > 0:
                thumb_h = max(1, int(round((vis / total) * inner_h)))
                max_off = max(1, total - vis)
                thumb_start = int(round((offset / max_off) * max(0, inner_h - thumb_h)))
                thumb_end = thumb_start + thumb_h

        for row_i in range(inner_h):
            ry = y + 1 + row_i
            self._safe_addstr(scr, ry, x, "│", border_attr)
            if thumb_start <= row_i < thumb_end:
                self._safe_addstr(scr, ry, x + w - 1, "┃", self._attr(PAIR_ACCENT, curses.A_BOLD))
            else:
                self._safe_addstr(scr, ry, x + w - 1, "│", border_attr)

        if footer:
            f_clip = smart_truncate(footer, max(1, inner_w - 4))
            f_w = display_width(f_clip)
            left_fill = max(0, inner_w - f_w - 3)
            self._safe_addstr(scr, y + h - 1, x, "╰" + ("─" * left_fill) + " ", border_attr)
            self._safe_addstr(scr, y + h - 1, x + 1 + left_fill + 1, f_clip, self._attr(PAIR_NORMAL, curses.A_DIM))
            self._safe_addstr(scr, y + h - 1, x + 1 + left_fill + 1 + f_w, " ─╯", border_attr)
        else:
            self._safe_addstr(scr, y + h - 1, x, "╰" + ("─" * inner_w) + "╯", border_attr)

    def _draw_status_bar(self, scr: Any, y: int, cols: int) -> None:
        now = time.monotonic()
        if self.input_mode is not None:
            if self.input_mode == "filter":
                label = " Search: "
                hint = "  (↑/↓ select · Enter confirm · Tab transcript · Esc clear)"
            elif self.input_mode == "grep":
                label = " Deep Grep (all fields): "
                hint = "  (incl. tools & thoughts · Enter run · Esc cancel)"
            else:
                label = " Search transcript: "
                hint = "  (Enter jump · Esc clear)"

            self._safe_addstr(scr, y, 0, label, self._attr(PAIR_YELLOW, curses.A_BOLD))
            x = display_width(label)
            buf_avail = max(4, cols - x - display_width(hint) - 2)
            shown_buf = self.input_buf
            if display_width(shown_buf) > buf_avail:
                shown_buf = "…" + shown_buf[-(buf_avail - 1):]
            self._safe_addstr(scr, y, x, shown_buf, self._attr(PAIR_NORMAL, curses.A_BOLD))
            x += display_width(shown_buf)
            self._safe_addstr(scr, y, x, "█", self._attr(PAIR_ACCENT))
            x += 1
            if x + 4 < cols:
                self._safe_addstr(scr, y, x, hint, self._attr(PAIR_NORMAL, curses.A_DIM))
            return

        if self.toast_text and now < self.toast_until:
            pair = PAIR_GREEN if self.toast_style == "green" else (PAIR_RED if self.toast_style == "red" else PAIR_YELLOW)
            self._safe_addstr(scr, y, 1, self.toast_text, self._attr(pair, curses.A_BOLD), max_w=cols - 2)
            return

        if self.mode == "list" and self.state is not None:
            parts: list[tuple[str, int]] = []
            if self.state.filter_query:
                parts.append((f"[Filter: {self.state.filter_query}]", self._attr(PAIR_SEARCH_HL)))
            if self.state.grep_words:
                g_lbl = "Deep Grep (all)" if self.state.search_all else "Grep"
                parts.append((f"[{g_lbl}: {' '.join(self.state.grep_words)}]", self._attr(PAIR_SEARCH_HL)))
            if parts:
                x = 1
                for txt, attr in parts:
                    self._safe_addstr(scr, y, x, txt, attr)
                    x += display_width(txt) + 1
                self._safe_addstr(scr, y, x, "Esc to clear", self._attr(PAIR_NORMAL, curses.A_DIM))
            else:
                hint = "/ filter  ·  F deep grep  ·  w cycle scope  ·  s sort  ·  i subagents  ·  p preview  ·  ? help"
                self._safe_addstr(scr, y, 1, smart_truncate(hint, cols - 2), self._attr(PAIR_NORMAL, curses.A_DIM))
        elif self.mode == "transcript" and self.transcript_doc is not None:
            if self.transcript_doc.search_query:
                m_cnt = len(self.transcript_doc.match_lines)
                pill = f"[Search: {self.transcript_doc.search_query} ({m_cnt} hits)]"
                self._safe_addstr(scr, y, 1, pill, self._attr(PAIR_SEARCH_HL))
                self._safe_addstr(
                    scr,
                    y,
                    2 + display_width(pill),
                    "n/N next/prev match  ·  ]/[ next/prev prompt  ·  Esc clear",
                    self._attr(PAIR_NORMAL, curses.A_DIM),
                )
            else:
                doc = self.transcript_doc
                t_st = "ON" if doc.show_thoughts else "OFF"
                o_st = "ON" if doc.show_tools else "OFF"
                e_st = "FULL" if doc.expand_tools else "COMPACT"
                hint = f"n/N jump user prompt ({len(doc.user_turn_lines)})  ·  / search  ·  t thoughts:{t_st}  ·  o tools:{o_st}  ·  e output:{e_st}"
                self._safe_addstr(scr, y, 1, smart_truncate(hint, cols - 2), self._attr(PAIR_NORMAL, curses.A_DIM))

    def _draw_list_view(self, scr: Any, rows: int, cols: int) -> None:
        assert self.state is not None
        st = self.state

        # Row 0: Header
        short_dir = shorten_path(st.target_dir)
        missing_tag = " (moved)" if st.scope != "all" and not os.path.isdir(st.target_dir) else ""
        scope_lbl = SCOPE_LABELS[st.scope]
        hidden_sub = st.hidden_subagent_count()
        count_txt = f"{len(st.visible_sessions)} session{'s' if len(st.visible_sessions) != 1 else ''}"
        if hidden_sub > 0:
            count_txt += f" (+{hidden_sub} subagents hidden)"
        right_txt = f"Sort: {SORT_LABELS[st.sort_by]} "

        self._safe_addstr(scr, 0, 1, "agy-sessions", self._attr(PAIR_ACCENT, curses.A_BOLD))
        x = 14
        mid_budget = max(8, cols - x - display_width(right_txt) - 2)
        mid_str = f"·  {short_dir}{missing_tag}  [{scope_lbl}]  ·  {count_txt}"
        self._safe_addstr(scr, 0, x, smart_truncate(mid_str, mid_budget), self._attr(PAIR_NORMAL, curses.A_BOLD))
        if cols > display_width(right_txt) + 18:
            self._safe_addstr(scr, 0, cols - display_width(right_txt), right_txt, self._attr(PAIR_YELLOW, curses.A_BOLD))

        # Row 1: Status / Filter bar
        self._draw_status_bar(scr, 1, cols)

        body_y = 2
        body_h = max(3, rows - 3)

        show_preview = st.preview_visible and rows >= 12 and cols >= 60
        side_by_side = show_preview and cols >= 104

        if side_by_side:
            list_w = max(40, int(cols * 0.54))
            prev_w = cols - list_w
            list_rect = (body_y, 0, body_h, list_w)
            prev_rect = (body_y, list_w, body_h, prev_w)
        elif show_preview:
            list_h = max(5, int(body_h * 0.52))
            prev_h = max(4, body_h - list_h)
            list_rect = (body_y, 0, list_h, cols)
            prev_rect = (body_y + list_h, 0, prev_h, cols)
        else:
            list_rect = (body_y, 0, body_h, cols)
            prev_rect = None

        self._list_rect = list_rect
        ly, lx, lh, lw = list_rect
        inner_h = max(1, lh - 2)
        self._list_inner_h = inner_h
        st.clamp_selection(inner_h)

        total = len(st.visible_sessions)
        sel_hdr = f"Sessions ({st.selected_idx + 1}/{total})" if total else "Sessions (0)"
        if total > 0:
            vis_start = st.scroll_offset + 1
            vis_end = min(total, st.scroll_offset + inner_h)
            foot = f"{vis_start}-{vis_end}/{total}"
        else:
            foot = ""

        self._draw_box(
            scr,
            ly,
            lx,
            lh,
            lw,
            title=sel_hdr,
            footer=foot,
            border_attr=self._attr(PAIR_ACCENT),
            title_attr=self._attr(PAIR_ACCENT, curses.A_BOLD),
            scroll_pos=(st.scroll_offset, inner_h, total),
        )

        row_w = max(1, lw - 2)
        if total == 0:
            self._draw_empty_state(scr, ly + 1, lx + 2, inner_h, max(1, row_w - 2))
        else:
            now_ts = time.time()
            show_ws_badge = st.scope != "exact"
            for i in range(inner_h):
                idx = st.scroll_offset + i
                if idx >= total:
                    break
                sess = st.visible_sessions[idx]
                # Lazily hydrate untitled visible rows so they show their first prompt instead of "(untitled session)"
                if not sess.has_known_title and not sess.enriched and sess.has_transcript:
                    enrich_session(sess, cache=st.cache, load_brain_files=False)
                ry = ly + 1 + i
                is_sel = idx == st.selected_idx
                self._draw_session_row(scr, ry, lx + 1, row_w, sess, is_sel, show_ws_badge, now_ts)

        if prev_rect is not None:
            py, px, ph, pw = prev_rect
            sel = st.selected_session
            if sel is not None and not sel.enriched:
                enrich_session(sel, cache=st.cache, load_brain_files=True)
            self._draw_preview_pane(scr, py, px, ph, pw, sel)

        footer_text = " [Enter] Resume  [v] Transcript  [f] Artifacts  [/] Filter  [F] Grep  [w] Scope  [c] Copy  [?] Help  [q] Quit"
        self._safe_addstr(
            scr,
            rows - 1,
            0,
            smart_truncate(footer_text, max(1, cols - 1)),
            self._attr(PAIR_NORMAL, curses.A_DIM),
        )

    def _draw_empty_state(self, scr: Any, y: int, x: int, h: int, w: int) -> None:
        assert self.state is not None
        st = self.state
        lines: list[tuple[str, int]] = []
        if st.filter_query or st.grep_words:
            q = st.filter_query or " ".join(st.grep_words)
            lines.append((f'No sessions match "{q}".', self._attr(PAIR_YELLOW, curses.A_BOLD)))
            lines.append(("", 0))
            lines.append(("• Press Esc to clear the active search/filter", self._attr(PAIR_NORMAL, curses.A_DIM)))
            if st.scope != "all":
                lines.append(("• Press w to widen workspace scope", self._attr(PAIR_NORMAL, curses.A_DIM)))
        else:
            lines.append((f"No sessions found in {shorten_path(st.target_dir)} [{SCOPE_LABELS[st.scope]}].", self._attr(PAIR_YELLOW, curses.A_BOLD)))
            lines.append(("", 0))
            if st.scope == "exact":
                rec_cnt = st.count_for_scope("recursive")
                all_cnt = st.count_for_scope("all")
                if rec_cnt > 0:
                    lines.append((f"• Press w to include subfolders ({rec_cnt} sessions found)", self._attr(PAIR_ACCENT)))
                if all_cnt > 0:
                    lines.append((f"• Press w twice for all workspaces ({all_cnt} sessions)", self._attr(PAIR_NORMAL, curses.A_DIM)))
            elif st.scope == "recursive":
                all_cnt = st.count_for_scope("all")
                if all_cnt > 0:
                    lines.append((f"• Press w for all workspaces ({all_cnt} sessions)", self._attr(PAIR_ACCENT)))
            hidden_sub = st.hidden_subagent_count()
            if hidden_sub > 0:
                lines.append((f"• Press i to show {hidden_sub} hidden subagent session(s)", self._attr(PAIR_NORMAL, curses.A_DIM)))

        for i, (txt, attr) in enumerate(lines[:h]):
            self._safe_addstr(scr, y + i, x, smart_truncate(txt, w), attr)

    def _draw_session_row(
        self,
        scr: Any,
        y: int,
        x: int,
        w: int,
        sess: Session,
        is_sel: bool,
        show_ws_badge: bool,
        now_ts: float,
    ) -> None:
        if is_sel:
            self._safe_addstr(scr, y, x, " " * w, self._attr(PAIR_SELECTED))

        base_attr = self._attr(PAIR_SELECTED, curses.A_BOLD) if is_sel else self._attr(PAIR_NORMAL)
        dim_attr = self._attr(PAIR_SELECTED) if is_sel else self._attr(PAIR_NORMAL, curses.A_DIM)
        green_attr = self._attr(PAIR_SELECTED, curses.A_BOLD) if is_sel else self._attr(PAIR_GREEN, curses.A_BOLD)
        yellow_attr = self._attr(PAIR_SELECTED, curses.A_BOLD) if is_sel else self._attr(PAIR_YELLOW, curses.A_BOLD)
        cyan_attr = self._attr(PAIR_SELECTED) if is_sel else self._attr(PAIR_ACCENT)
        mag_attr = self._attr(PAIR_SELECTED) if is_sel else self._attr(PAIR_MAGENTA)

        cur_x = x
        end_x = x + w

        caret = "▸" if is_sel else " "
        self._safe_addstr(scr, y, cur_x, caret, base_attr)
        cur_x += 1

        if sess.is_running:
            self._safe_addstr(scr, y, cur_x, "●", green_attr)
        elif sess.pinned or sess.starred:
            self._safe_addstr(scr, y, cur_x, "★", yellow_attr)
        elif sess.is_subagent:
            self._safe_addstr(scr, y, cur_x, "↳", mag_attr)
        else:
            self._safe_addstr(scr, y, cur_x, " ", base_attr)
        cur_x += 2

        age = pad_to_width(format_relative_time(sess.mtime, now=now_ts), 6, align="right")
        self._safe_addstr(scr, y, cur_x, age, dim_attr)
        cur_x += 8

        right_pill = ""
        if w >= 52:
            pill_parts: list[str] = []
            if sess.child_ids:
                pill_parts.append(f"+{len(sess.child_ids)}")
            steps = sess.effective_steps
            if steps > 0:
                pill_parts.append(f"{format_compact_count(steps)}st")
            if pill_parts:
                right_pill = " " + " ".join(pill_parts) + " "
        right_w = display_width(right_pill)

        if show_ws_badge and (end_x - cur_x - right_w) >= 24:
            ws_lbl = "[" + smart_truncate(workspace_badge(sess.workspace), 14) + "] "
            self._safe_addstr(scr, y, cur_x, ws_lbl, cyan_attr)
            cur_x += display_width(ws_lbl)

        title_budget = max(4, end_x - cur_x - right_w - 1)
        title_str = smart_truncate(sess.display_title, title_budget)
        self._safe_addstr(scr, y, cur_x, title_str, base_attr)

        if right_pill and end_x - right_w > cur_x + display_width(title_str):
            self._safe_addstr(scr, y, end_x - right_w, right_pill, dim_attr)

    def _build_preview_lines(self, sess: Session, width: int) -> list[tuple[str, int]]:
        lines: list[tuple[str, int]] = []
        bold = self._attr(PAIR_NORMAL, curses.A_BOLD)
        dim = self._attr(PAIR_NORMAL, curses.A_DIM)
        normal = self._attr(PAIR_NORMAL)
        accent = self._attr(PAIR_ACCENT)
        green = self._attr(PAIR_GREEN, curses.A_BOLD)
        yellow = self._attr(PAIR_YELLOW, curses.A_BOLD)
        mag = self._attr(PAIR_MAGENTA)

        t_wrapped, _ = wrap_text(sess.display_title, width, max_lines=2)
        for ln in t_wrapped:
            lines.append((ln, bold))

        badges: list[str] = []
        if sess.is_running:
            badges.append("● LIVE")
        if sess.pinned:
            badges.append("★ PINNED")
        if sess.starred:
            badges.append("★ STARRED")
        if sess.is_subagent:
            badges.append("↳ SUBAGENT")
        if sess.child_ids:
            badges.append(f"+{len(sess.child_ids)} subagent{'s' if len(sess.child_ids) != 1 else ''}")
        if sess.profiles and sess.profiles != ["default"]:
            badges.append(f"profile:{','.join(sess.profiles)}")
        if badges:
            b_attr = green if sess.is_running else mag
            lines.append((smart_truncate("  ".join(badges), width), b_attr))

        lines.append(("─" * min(width, 60), dim))

        def add_kv(label: str, val: str, val_attr: int = normal) -> None:
            prefix = f"{label:<9} "
            rem = max(8, width - len(prefix))
            lines.append((prefix + smart_truncate(val, rem), val_attr))

        add_kv("ID:", sess.uuid, dim)
        ws_disp = shorten_path(sess.workspace)
        if sess.workspace != "Unknown Workspace" and not os.path.isdir(sess.workspace):
            ws_disp += " (moved/missing)"
        add_kv("Dir:", ws_disp, accent)
        rel = format_relative_time(sess.mtime)
        upd_str = (
            f"{rel} ago ({sess.mtime_str})"
            if rel not in ("now", "Yest", "N/A") and rel[-1] in "mhd"
            else f"{rel} ({sess.mtime_str})"
        )
        add_kv("Updated:", upd_str, normal)

        stat_parts = []
        if sess.duration_str and sess.duration_str != "N/A":
            stat_parts.append(sess.duration_str)
        if sess.user_prompts:
            stat_parts.append(f"{len(sess.user_prompts)} prompt{'s' if len(sess.user_prompts) != 1 else ''}")
        if sess.effective_steps:
            stat_parts.append(f"{sess.effective_steps} steps")
        if sess.tool_calls:
            stat_parts.append(f"{sess.tool_calls} tools")
        if sess.disk_size:
            stat_parts.append(format_size(sess.disk_size))
        if stat_parts:
            add_kv("Stats:", " · ".join(stat_parts), normal)

        if sess.models or sess.input_tokens or sess.output_tokens:
            m_parts = []
            if sess.models:
                m_parts.append(", ".join(sess.models[:2]) + ("…" if len(sess.models) > 2 else ""))
            if sess.input_tokens or sess.output_tokens:
                tok = f"{format_tokens(sess.input_tokens)} in / {format_tokens(sess.output_tokens)} out"
                if sess.cache_read_tokens:
                    tok += f" ({format_tokens(sess.cache_read_tokens)} cached)"
                m_parts.append(tok)
            add_kv("Model:", " · ".join(m_parts), dim)

        if sess.tool_breakdown:
            top = sorted(sess.tool_breakdown.items(), key=lambda kv: kv[1], reverse=True)[:4]
            t_str = ", ".join(f"{k}:{v}" for k, v in top)
            add_kv("Tools:", t_str, dim)

        if sess.tags:
            add_kv("Tags:", ", ".join(sess.tags), mag)

        if sess.matched_snippets:
            lines.append(("", normal))
            lines.append((f"Matched Snippets ({sess.total_matches}):", yellow))
            grep_words = self.state.grep_words if self.state else []
            for snip in sess.matched_snippets[:5]:
                tag = f"[S{snip['step_num']} {snip['desc']}] "
                centered = smart_snippet_truncate(snip["line"], grep_words, max(20, (width - 2) * 2 - len(tag)))
                wrapped, _ = wrap_text(tag + centered, max(10, width - 2), max_lines=2)
                for wln in wrapped:
                    lines.append((f"  {wln}", normal))
            if sess.total_matches > 5:
                lines.append((f"  … +{sess.total_matches - 5} more matches (press v to read)", dim))

        prompts = sess.user_prompts
        if not prompts and sess.history_first_prompt:
            prompts = [sess.history_first_prompt]
            if sess.history_last_prompt and sess.history_last_prompt != sess.history_first_prompt:
                prompts.append(sess.history_last_prompt)

        if prompts:
            lines.append(("", normal))
            lines.append(("First Prompt:", accent))
            p1_lines, p1_hidden = wrap_text(prompts[0], max(10, width - 2), max_lines=4)
            for ln in p1_lines:
                lines.append((f"  {ln}", normal))
            if p1_hidden > 0:
                lines.append((f"  [+{p1_hidden} chars — press v for full transcript]", dim))

            if len(prompts) > 1:
                lines.append(("", normal))
                lines.append((f"Last Prompt (#{len(prompts)}):", accent))
                pl_lines, pl_hidden = wrap_text(prompts[-1], max(10, width - 2), max_lines=4)
                for ln in pl_lines:
                    lines.append((f"  {ln}", normal))
                if pl_hidden > 0:
                    lines.append((f"  [+{pl_hidden} chars — press v for full transcript]", dim))
        elif not sess.has_transcript:
            lines.append(("", normal))
            lines.append(("No local JSONL transcript file (resumable via agy).", dim))

        if sess.brain_files:
            lines.append(("", normal))
            lines.append((f"Artifacts ({len(sess.brain_files)})  [press f to inspect]:", accent))
            for bf in sess.brain_files[:5]:
                lbl = f"  • {bf.path} ({format_size(bf.size)})"
                lines.append((smart_truncate(lbl, width), normal))
            if len(sess.brain_files) > 5:
                lines.append((f"  … +{len(sess.brain_files) - 5} more files", dim))

        lines.append(("", normal))
        cmd = format_resume_command(sess.uuid, sess.workspace, sess.primary_profile)
        lines.append(("Resume [Enter] / Copy [c]:", yellow))
        cmd_lines, _ = wrap_text(cmd, max(10, width - 2), max_lines=2)
        for ln in cmd_lines:
            lines.append((f"  {ln}", dim))

        return lines

    def _draw_preview_pane(self, scr: Any, y: int, x: int, h: int, w: int, sess: Optional[Session]) -> None:
        assert self.state is not None
        inner_h = max(1, h - 2)
        inner_w = max(8, w - 4)
        if sess is None:
            self._draw_box(
                scr,
                y,
                x,
                h,
                w,
                title="Preview",
                border_attr=self._attr(PAIR_NORMAL, curses.A_DIM),
                title_attr=self._attr(PAIR_NORMAL, curses.A_DIM),
            )
            self._safe_addstr(
                scr, y + 1, x + 2, "Select a session to inspect details.", self._attr(PAIR_NORMAL, curses.A_DIM), max_w=inner_w
            )
            return

        plines = self._build_preview_lines(sess, inner_w)
        max_scroll = max(0, len(plines) - inner_h)
        self.state.preview_scroll = max(0, min(self.state.preview_scroll, max_scroll))
        off = self.state.preview_scroll
        foot = "J/K scroll preview" if len(plines) > inner_h else ""

        self._draw_box(
            scr,
            y,
            x,
            h,
            w,
            title="Preview",
            footer=foot,
            border_attr=self._attr(PAIR_NORMAL, curses.A_DIM),
            title_attr=self._attr(PAIR_NORMAL, curses.A_BOLD),
            scroll_pos=(off, inner_h, len(plines)),
        )

        for i in range(inner_h):
            idx = off + i
            if idx >= len(plines):
                break
            txt, attr = plines[idx]
            self._safe_addstr(scr, y + 1 + i, x + 2, txt, attr, max_w=inner_w)

    def _draw_transcript_view(self, scr: Any, rows: int, cols: int) -> None:
        doc = self.transcript_doc
        if doc is None:
            return
        inner_w = max(24, cols - 2)
        if doc._last_width != inner_w:
            doc.rebuild(inner_w)

        self._safe_addstr(scr, 0, 1, "Transcript", self._attr(PAIR_ACCENT, curses.A_BOLD))
        title_budget = max(10, cols - 24)
        self._safe_addstr(scr, 0, 13, smart_truncate(f"·  {doc.title}", title_budget), self._attr(PAIR_NORMAL, curses.A_BOLD))

        self._draw_status_bar(scr, 1, cols)

        body_y = 2
        body_h = max(3, rows - 3)
        inner_h = max(1, body_h - 2)
        total = len(doc.lines)
        max_scroll = max(0, total - inner_h)
        self.transcript_scroll = max(0, min(self.transcript_scroll, max_scroll))
        pct = 100 if max_scroll == 0 else int(round((self.transcript_scroll / max_scroll) * 100))

        self._draw_box(
            scr,
            body_y,
            0,
            body_h,
            cols,
            title=f"Lines {self.transcript_scroll + 1}-{min(total, self.transcript_scroll + inner_h)} / {total}",
            footer=f"{pct}%",
            border_attr=self._attr(PAIR_ACCENT),
            title_attr=self._attr(PAIR_ACCENT, curses.A_BOLD),
            scroll_pos=(self.transcript_scroll, inner_h, total),
        )

        style_map = {
            "normal": self._attr(PAIR_NORMAL),
            "dim": self._attr(PAIR_NORMAL, curses.A_DIM),
            "bold": self._attr(PAIR_NORMAL, curses.A_BOLD),
            "user_hdr": self._attr(PAIR_ACCENT, curses.A_BOLD),
            "asst_hdr": self._attr(PAIR_GREEN, curses.A_BOLD),
            "thought": self._attr(PAIR_YELLOW, curses.A_DIM),
            "tool_call": self._attr(PAIR_MAGENTA, curses.A_BOLD),
            "tool_out_hdr": self._attr(PAIR_ACCENT, curses.A_BOLD),
            "tool_out": self._attr(PAIR_ACCENT, curses.A_DIM),
            "error": self._attr(PAIR_RED, curses.A_BOLD),
        }

        for i in range(inner_h):
            idx = self.transcript_scroll + i
            if idx >= total:
                break
            rl = doc.lines[idx]
            attr = self._attr(PAIR_SEARCH_HL) if rl.search_match else style_map.get(rl.style, self._attr(PAIR_NORMAL))
            self._safe_addstr(scr, body_y + 1 + i, 1, rl.text, attr, max_w=inner_w)

        back_lbl = "[q] Quit" if self.direct_transcript_only else "[Esc/q] Back"
        resume_lbl = "  [r] Resume  [f] Artifacts" if self.transcript_session is not None else ""
        footer = f" {back_lbl}  [j/k PgUp/Dn] Scroll  [n/N] Next/Prev  [/] Search  [t] Thoughts  [o] Tools  [e] Expand{resume_lbl}"
        self._safe_addstr(scr, rows - 1, 0, smart_truncate(footer, max(1, cols - 1)), self._attr(PAIR_NORMAL, curses.A_DIM))

    def _draw_artifacts_view(self, scr: Any, rows: int, cols: int) -> None:
        sess = self.artifact_session
        if sess is None:
            return
        files = sess.brain_files

        self._safe_addstr(scr, 0, 1, "Artifacts", self._attr(PAIR_ACCENT, curses.A_BOLD))
        self._safe_addstr(
            scr, 0, 12, smart_truncate(f"·  {sess.display_title} ({len(files)} files)", max(10, cols - 14)), self._attr(PAIR_NORMAL, curses.A_BOLD)
        )
        self._draw_status_bar(scr, 1, cols)

        body_y = 2
        body_h = max(3, rows - 3)

        if cols >= 90:
            left_w = max(28, int(cols * 0.34))
            right_w = cols - left_w
            l_rect = (body_y, 0, body_h, left_w)
            r_rect = (body_y, left_w, body_h, right_w)
        else:
            top_h = max(5, int(body_h * 0.35))
            l_rect = (body_y, 0, top_h, cols)
            r_rect = (body_y + top_h, 0, max(4, body_h - top_h), cols)

        ly, lx, lh, lw = l_rect
        self._draw_box(
            scr, ly, lx, lh, lw, title=f"Files ({len(files)})", border_attr=self._attr(PAIR_ACCENT), title_attr=self._attr(PAIR_ACCENT, curses.A_BOLD)
        )

        if not files:
            self._safe_addstr(scr, ly + 1, lx + 2, "No generated artifacts in this session.", self._attr(PAIR_NORMAL, curses.A_DIM), max_w=lw - 4)
        else:
            self.artifact_idx = max(0, min(self.artifact_idx, len(files) - 1))
            inner_h = max(1, lh - 2)
            start = max(0, self.artifact_idx - inner_h + 1)
            for i in range(inner_h):
                fidx = start + i
                if fidx >= len(files):
                    break
                bf = files[fidx]
                is_sel = fidx == self.artifact_idx
                if is_sel:
                    self._safe_addstr(scr, ly + 1 + i, lx + 1, " " * max(1, lw - 2), self._attr(PAIR_SELECTED))
                attr = self._attr(PAIR_SELECTED, curses.A_BOLD) if is_sel else self._attr(PAIR_NORMAL)
                lbl = f"{'▸ ' if is_sel else '  '}{bf.path} ({format_size(bf.size)})"
                self._safe_addstr(scr, ly + 1 + i, lx + 1, smart_truncate(lbl, max(4, lw - 2)), attr)

        ry, rx, rh, rw = r_rect
        c_inner_h = max(1, rh - 2)
        c_inner_w = max(10, rw - 4)
        if files:
            bf = files[self.artifact_idx]
            content = bf.read_content()
            if content is None:
                wrapped_lines = [f"(Binary or unreadable file: {bf.path}, {format_size(bf.size)})"]
            else:
                wrapped_lines, _ = wrap_text(content, c_inner_w)
            max_sc = max(0, len(wrapped_lines) - c_inner_h)
            self.artifact_scroll = max(0, min(self.artifact_scroll, max_sc))
            self._draw_box(
                scr,
                ry,
                rx,
                rh,
                rw,
                title=f"{bf.path} · {format_size(bf.size)} · {bf.mtime_str}",
                footer=f"{self.artifact_scroll + 1}/{max(1, len(wrapped_lines))}",
                border_attr=self._attr(PAIR_NORMAL, curses.A_DIM),
                title_attr=self._attr(PAIR_NORMAL, curses.A_BOLD),
                scroll_pos=(self.artifact_scroll, c_inner_h, len(wrapped_lines)),
            )
            for i in range(c_inner_h):
                idx = self.artifact_scroll + i
                if idx >= len(wrapped_lines):
                    break
                self._safe_addstr(scr, ry + 1 + i, rx + 2, wrapped_lines[idx], self._attr(PAIR_NORMAL), max_w=c_inner_w)
        else:
            self._draw_box(scr, ry, rx, rh, rw, title="Content", border_attr=self._attr(PAIR_NORMAL, curses.A_DIM))

        footer = " [Esc/q] Back  [↑/↓ j/k] Select file  [J/K PgUp/Dn] Scroll content  [c] Copy file path"
        self._safe_addstr(scr, rows - 1, 0, smart_truncate(footer, max(1, cols - 1)), self._attr(PAIR_NORMAL, curses.A_DIM))

    def _draw_help_overlay(self, scr: Any, rows: int, cols: int) -> None:
        help_rows = [
            ("Navigation", [
                ("↑/↓  j/k", "Move selection / scroll"),
                ("PgUp/Dn  ^U/^D", "Page up / down"),
                ("g / G  Home/End", "Jump to top / bottom"),
                ("J / K", "Scroll preview pane"),
                ("Mouse wheel", "Scroll list or transcript"),
            ]),
            ("Session Actions", [
                ("Enter", "Resume session directly in agy"),
                ("v / Tab / →", "Open scrollable transcript viewer"),
                ("f", "Inspect generated brain artifacts"),
                ("c / C", "Copy resume command / copy UUID"),
                ("r", "Refresh sessions from disk"),
            ]),
            ("Filter, Search & View", [
                ("/", "Instant search (titles, folders & messages via FTS5)"),
                ("F", "Deep grep all fields (incl. tools & thoughts)"),
                ("w", "Cycle scope: Exact → Subfolders → All"),
                ("s", "Cycle sort: Recent / Steps / Duration / Size / Title"),
                ("i", "Toggle hidden subagent & internal sessions"),
                ("p", "Toggle preview pane"),
                ("Esc / q", "Clear filter, go back, or quit"),
            ]),
        ]

        box_w = min(cols - 4, 68)
        content_lines: list[tuple[str, int]] = []
        for section, pairs in help_rows:
            if content_lines:
                content_lines.append(("", 0))
            content_lines.append((section, self._attr(PAIR_ACCENT, curses.A_BOLD)))
            for k, desc in pairs:
                content_lines.append((f"  {k:<16} {desc}", self._attr(PAIR_NORMAL)))

        box_h = min(rows - 2, len(content_lines) + 4)
        top = max(0, (rows - box_h) // 2)
        left = max(0, (cols - box_w) // 2)

        blank = " " * box_w
        for r in range(box_h):
            self._safe_addstr(scr, top + r, left, blank, self._attr(PAIR_NORMAL))

        self._draw_box(
            scr,
            top,
            left,
            box_h,
            box_w,
            title="Keyboard Shortcuts",
            footer="Press any key to close",
            border_attr=self._attr(PAIR_YELLOW, curses.A_BOLD),
            title_attr=self._attr(PAIR_YELLOW, curses.A_BOLD),
        )
        for i, (txt, attr) in enumerate(content_lines[: max(0, box_h - 2)]):
            self._safe_addstr(scr, top + 1 + i, left + 2, smart_truncate(txt, box_w - 4), attr)

    def _open_transcript_for_session(self, sess: Session) -> None:
        tpath = sess.best_transcript_path(prefer_full=True)
        if not tpath or not os.path.isfile(tpath):
            self.set_toast("No local transcript file for this session (press Enter to resume).", style="yellow")
            return
        self.transcript_session = sess
        self.transcript_doc = TranscriptDocument(
            tpath,
            title=sess.display_title,
            show_thoughts=self.show_thoughts,
            show_tools=self.show_tools,
        )
        self.transcript_scroll = 0
        self.mode = "transcript"

    def _open_artifacts_for_session(self, sess: Session, return_mode: str) -> None:
        if not sess.enriched:
            enrich_session(sess, cache=self.state.cache if self.state else None, load_brain_files=True)
        if not sess.brain_files:
            self.set_toast("No generated artifacts in this session.", style="yellow")
            return
        self.artifact_session = sess
        self.artifact_idx = 0
        self.artifact_scroll = 0
        self.artifact_return_mode = return_mode
        self.mode = "artifacts"

    def _handle_input_key(self, ch: Any, scr: Any = None) -> bool:
        if self.input_mode is None:
            return False

        if ch in (27, "\x1b"):
            mode = self.input_mode
            self.input_mode = None
            self.input_buf = ""
            if mode == "filter" and self.state is not None:
                self.state.filter_query = ""
                self.state.recompute()
            elif mode == "t_search" and self.transcript_doc is not None:
                self.transcript_doc.search_query = ""
                self.transcript_doc.rebuild(self.transcript_doc._last_width or 80)
            return True

        if ch in (10, 13, "\n", "\r", curses.KEY_ENTER):
            mode = self.input_mode
            val = self.input_buf.strip()
            self.input_mode = None
            if mode == "filter" and self.state is not None:
                self.state.filter_query = val
                self.state.recompute()
            elif mode == "grep" and self.state is not None:
                if scr is not None and val:
                    _, cols = scr.getmaxyx()
                    self._safe_addstr(scr, 1, 0, " " * max(1, cols - 1), self._attr(PAIR_NORMAL))
                    self._safe_addstr(scr, 1, 1, f'Deep searching all fields for "{val}"…', self._attr(PAIR_YELLOW, curses.A_BOLD))
                    scr.refresh()
                # Interactive F searches all fields (dialogue + thoughts + tool outputs)
                self.state.search_all = True
                self.state.grep_words = [w for w in val.split() if w]
                self.state.recompute()
                if self.state.grep_words:
                    self.set_toast(f"Deep grep found {len(self.state.visible_sessions)} session(s).")
            elif mode == "t_search" and self.transcript_doc is not None:
                self.transcript_doc.search_query = val
                self.transcript_doc.rebuild(self.transcript_doc._last_width or 80)
                if self.transcript_doc.match_lines:
                    nxt = [ln for ln in self.transcript_doc.match_lines if ln >= self.transcript_scroll]
                    self.transcript_scroll = nxt[0] if nxt else self.transcript_doc.match_lines[0]
                elif val:
                    self.set_toast(f'No matches for "{val}" in transcript.', style="yellow")
            return True

        if ch in (curses.KEY_BACKSPACE, 127, 8, "\x7f", "\b"):
            self.input_buf = self.input_buf[:-1]
            if self.input_mode == "filter" and self.state is not None:
                self.state.filter_query = self.input_buf
                self.state.recompute()
            return True

        if ch in (21, "\x15"):
            self.input_buf = ""
            if self.input_mode == "filter" and self.state is not None:
                self.state.filter_query = ""
                self.state.recompute()
            return True

        # Allow navigating results directly while typing in live / search (no Enter needed first!)
        if self.input_mode == "filter" and self.state is not None:
            page = max(1, self._list_inner_h - 1)
            if ch in (curses.KEY_DOWN, 14, "\x0e"):  # Down / Ctrl-N
                self.state.move(1, self._list_inner_h)
                return True
            if ch in (curses.KEY_UP, 16, "\x10"):  # Up / Ctrl-P
                self.state.move(-1, self._list_inner_h)
                return True
            if ch == curses.KEY_NPAGE:
                self.state.move(page, self._list_inner_h)
                return True
            if ch == curses.KEY_PPAGE:
                self.state.move(-page, self._list_inner_h)
                return True
            if ch == curses.KEY_HOME:
                self.state.move(-len(self.state.visible_sessions), self._list_inner_h)
                return True
            if ch == curses.KEY_END:
                self.state.move(len(self.state.visible_sessions), self._list_inner_h)
                return True
            if ch in ("\t", 9):  # Tab confirms filter & opens selected transcript directly
                self.input_mode = None
                sel = self.state.selected_session
                if sel is not None:
                    self._open_transcript_for_session(sel)
                return True
            if ch == curses.KEY_MOUSE:
                self._handle_mouse()
                return True

        if isinstance(ch, str) and ch.isprintable():
            self.input_buf += ch
            if self.input_mode == "filter" and self.state is not None:
                self.state.filter_query = self.input_buf
                self.state.recompute()
            return True

        return True

    def _jump_in_list(self, targets: list[int], forward: bool) -> None:
        if not targets:
            return
        if forward:
            after = [t for t in targets if t > self.transcript_scroll]
            self.transcript_scroll = after[0] if after else targets[0]
        else:
            before = [t for t in targets if t < self.transcript_scroll]
            self.transcript_scroll = before[-1] if before else targets[-1]

    def _handle_mouse(self) -> bool:
        try:
            _, mx, my, _, bstate = curses.getmouse()
        except curses.error:
            return False

        btn4 = getattr(curses, "BUTTON4_PRESSED", 0x00010000)
        btn5 = getattr(curses, "BUTTON5_PRESSED", 0x00200000)

        if self.mode == "list" and self.state is not None:
            if bstate & btn4:
                self.state.move(-3, self._list_inner_h)
            elif bstate & btn5:
                self.state.move(3, self._list_inner_h)
            elif bstate & (curses.BUTTON1_CLICKED | curses.BUTTON1_DOUBLE_CLICKED):
                ly, lx, lh, lw = self._list_rect
                if ly < my < ly + lh - 1 and lx < mx < lx + lw - 1:
                    clicked = self.state.scroll_offset + (my - ly - 1)
                    if 0 <= clicked < len(self.state.visible_sessions):
                        self.state.selected_idx = clicked
                        self.state.preview_scroll = 0
                        if bstate & curses.BUTTON1_DOUBLE_CLICKED:
                            sel = self.state.selected_session
                            if sel is not None:
                                self.result_action = ("resume", sel)
                                return True
        elif self.mode == "transcript":
            if bstate & btn4:
                self.transcript_scroll = max(0, self.transcript_scroll - 3)
            elif bstate & btn5:
                self.transcript_scroll += 3
        elif self.mode == "artifacts":
            if bstate & btn4:
                self.artifact_scroll = max(0, self.artifact_scroll - 3)
            elif bstate & btn5:
                self.artifact_scroll += 3
        return False

    def _run_loop(self, scr: Any) -> Optional[tuple[str, Any]]:
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        scr.keypad(True)
        try:
            curses.mousemask(curses.ALL_MOUSE_EVENTS | curses.REPORT_MOUSE_POSITION)
        except curses.error:
            pass
        self._init_colors()

        while True:
            rows, cols = scr.getmaxyx()
            scr.erase()

            if rows < 8 or cols < 36:
                msg = f"Terminal too small ({cols}x{rows}). Resize to >= 36x8 or press q."
                self._safe_addstr(scr, max(0, rows // 2), 1, msg, self._attr(PAIR_YELLOW, curses.A_BOLD))
            else:
                if self.mode == "list":
                    self._draw_list_view(scr, rows, cols)
                elif self.mode == "transcript":
                    self._draw_transcript_view(scr, rows, cols)
                elif self.mode == "artifacts":
                    self._draw_artifacts_view(scr, rows, cols)

                if self.show_help:
                    self._draw_help_overlay(scr, rows, cols)

            scr.refresh()

            try:
                ch = scr.get_wch()
            except curses.error:
                continue
            except KeyboardInterrupt:
                return None

            if ch == curses.KEY_RESIZE:
                continue

            if self.show_help:
                self.show_help = False
                continue

            if self.input_mode is not None:
                self._handle_input_key(ch, scr=scr)
                if self.result_action is not None:
                    return self.result_action
                continue

            if ch == curses.KEY_MOUSE:
                if self._handle_mouse():
                    return self.result_action
                continue

            if ch == "?":
                self.show_help = True
                continue

            if self.mode == "list":
                if self._handle_list_key(ch, rows):
                    return self.result_action
            elif self.mode == "transcript":
                if self._handle_transcript_key(ch, rows):
                    return self.result_action
            elif self.mode == "artifacts":
                self._handle_artifacts_key(ch, rows)

    def _handle_list_key(self, ch: Any, rows: int) -> bool:
        assert self.state is not None
        st = self.state
        page = max(1, self._list_inner_h - 1)
        half = max(1, self._list_inner_h // 2)

        if ch in ("q", "Q"):
            return True
        if ch in (27, "\x1b"):
            if st.filter_query or st.grep_words:
                st.filter_query = ""
                st.grep_words = []
                st.recompute()
                self.set_toast("Cleared search filter.", style="yellow")
                return False
            return True

        if ch in (curses.KEY_DOWN, "j"):
            st.move(1, self._list_inner_h)
        elif ch in (curses.KEY_UP, "k"):
            st.move(-1, self._list_inner_h)
        elif ch in (curses.KEY_NPAGE, 4, "\x04"):
            st.move(page if ch == curses.KEY_NPAGE else half, self._list_inner_h)
        elif ch in (curses.KEY_PPAGE, 21, "\x15"):
            st.move(-(page if ch == curses.KEY_PPAGE else half), self._list_inner_h)
        elif ch in (curses.KEY_HOME, "g"):
            st.move(-len(st.visible_sessions), self._list_inner_h)
        elif ch in (curses.KEY_END, "G"):
            st.move(len(st.visible_sessions), self._list_inner_h)
        elif ch == "J":
            st.preview_scroll += 3
        elif ch == "K":
            st.preview_scroll = max(0, st.preview_scroll - 3)
        elif ch in (10, 13, "\n", "\r", curses.KEY_ENTER):
            sel = st.selected_session
            if sel is not None:
                self.result_action = ("resume", sel)
                return True
        elif ch in ("v", "V", "\t", 9, curses.KEY_RIGHT):
            sel = st.selected_session
            if sel is not None:
                self._open_transcript_for_session(sel)
        elif ch == "f":
            sel = st.selected_session
            if sel is not None:
                self._open_artifacts_for_session(sel, return_mode="list")
        elif ch == "/":
            self.input_mode = "filter"
            self.input_buf = st.filter_query
        elif ch == "F":
            self.input_mode = "grep"
            self.input_buf = " ".join(st.grep_words)
        elif ch == "w":
            new_scope = st.cycle_scope()
            self.set_toast(f"Scope: {SCOPE_LABELS[new_scope]} ({len(st.visible_sessions)} sessions)")
        elif ch == "s":
            new_sort = st.cycle_sort()
            self.set_toast(f"Sorted by: {SORT_LABELS[new_sort]}")
        elif ch == "i":
            inc = st.toggle_subagents()
            self.set_toast("Showing subagent & internal sessions" if inc else "Hiding subagent & internal sessions")
        elif ch == "p":
            st.preview_visible = not st.preview_visible
        elif ch == "c":
            sel = st.selected_session
            if sel is not None:
                cmd = format_resume_command(sel.uuid, sel.workspace, sel.primary_profile)
                if copy_to_clipboard(cmd):
                    self.set_toast("Copied resume command to clipboard!")
                else:
                    self.set_toast(f"Resume: {cmd}", style="yellow", duration=4.0)
        elif ch == "C":
            sel = st.selected_session
            if sel is not None:
                if copy_to_clipboard(sel.uuid):
                    self.set_toast(f"Copied UUID {sel.uuid}")
                else:
                    self.set_toast(f"UUID: {sel.uuid}", style="yellow", duration=4.0)
        elif ch == "r" and self.reload_fn is not None:
            st.all_sessions = self.reload_fn()
            st.recompute()
            self.set_toast(f"Refreshed ({len(st.visible_sessions)} sessions)")
        return False

    def _handle_transcript_key(self, ch: Any, rows: int) -> bool:
        doc = self.transcript_doc
        if doc is None:
            return True
        page = max(1, rows - 6)
        half = max(1, page // 2)

        if ch in ("q", "Q", curses.KEY_LEFT, curses.KEY_BACKSPACE, 127, 8):
            if self.direct_transcript_only:
                return True
            self.mode = "list"
            return False
        if ch in (27, "\x1b"):
            if doc.search_query:
                doc.search_query = ""
                doc.rebuild(doc._last_width or 80)
                self.set_toast("Cleared transcript search.", style="yellow")
                return False
            if self.direct_transcript_only:
                return True
            self.mode = "list"
            return False

        if ch in (curses.KEY_DOWN, "j"):
            self.transcript_scroll += 1
        elif ch in (curses.KEY_UP, "k"):
            self.transcript_scroll = max(0, self.transcript_scroll - 1)
        elif ch in (curses.KEY_NPAGE, " ", 4, "\x04"):
            self.transcript_scroll += half if ch in (4, "\x04") else page
        elif ch in (curses.KEY_PPAGE, "b", 21, "\x15"):
            self.transcript_scroll = max(0, self.transcript_scroll - (half if ch in (21, "\x15") else page))
        elif ch in (curses.KEY_HOME, "g"):
            self.transcript_scroll = 0
        elif ch in (curses.KEY_END, "G"):
            self.transcript_scroll = max(0, len(doc.lines) - 1)
        elif ch == "n":
            targets = doc.match_lines if doc.search_query else doc.user_turn_lines
            self._jump_in_list(targets, forward=True)
        elif ch == "N":
            targets = doc.match_lines if doc.search_query else doc.user_turn_lines
            self._jump_in_list(targets, forward=False)
        elif ch == "]":
            self._jump_in_list(doc.user_turn_lines, forward=True)
        elif ch == "[":
            self._jump_in_list(doc.user_turn_lines, forward=False)
        elif ch == "/":
            self.input_mode = "t_search"
            self.input_buf = doc.search_query
        elif ch == "t":
            doc.show_thoughts = not doc.show_thoughts
            doc.rebuild(doc._last_width or 80)
            self.set_toast(f"Thoughts: {'ON' if doc.show_thoughts else 'OFF'}")
        elif ch == "o":
            doc.show_tools = not doc.show_tools
            doc.rebuild(doc._last_width or 80)
            self.set_toast(f"Tools: {'ON' if doc.show_tools else 'OFF'}")
        elif ch == "e":
            doc.expand_tools = not doc.expand_tools
            doc.rebuild(doc._last_width or 80)
            self.set_toast(f"Tool output: {'EXPANDED' if doc.expand_tools else 'COMPACT'}")
        elif ch == "r" and self.transcript_session is not None:
            self.result_action = ("resume", self.transcript_session)
            return True
        elif ch == "f" and self.transcript_session is not None:
            self._open_artifacts_for_session(self.transcript_session, return_mode="transcript")
        elif ch == "c" and self.transcript_session is not None:
            cmd = format_resume_command(
                self.transcript_session.uuid,
                self.transcript_session.workspace,
                self.transcript_session.primary_profile,
            )
            if copy_to_clipboard(cmd):
                self.set_toast("Copied resume command to clipboard!")
        return False

    def _handle_artifacts_key(self, ch: Any, rows: int) -> None:
        sess = self.artifact_session
        if sess is None:
            self.mode = self.artifact_return_mode
            return
        files = sess.brain_files
        page = max(1, rows - 8)

        if ch in ("q", "Q", 27, "\x1b", curses.KEY_LEFT):
            self.mode = self.artifact_return_mode
        elif ch in (curses.KEY_DOWN, "j") and files:
            self.artifact_idx = min(len(files) - 1, self.artifact_idx + 1)
            self.artifact_scroll = 0
        elif ch in (curses.KEY_UP, "k") and files:
            self.artifact_idx = max(0, self.artifact_idx - 1)
            self.artifact_scroll = 0
        elif ch in ("J", curses.KEY_NPAGE, 4, "\x04"):
            self.artifact_scroll += 3 if ch == "J" else page
        elif ch in ("K", curses.KEY_PPAGE, 21, "\x15"):
            self.artifact_scroll = max(0, self.artifact_scroll - (3 if ch == "K" else page))
        elif ch == "c" and files:
            bf = files[self.artifact_idx]
            if copy_to_clipboard(bf.full_path):
                self.set_toast(f"Copied path: {bf.path}")

    def run(self) -> Optional[tuple[str, Any]]:
        os.environ.setdefault("ESCDELAY", "25")
        return curses.wrapper(self._run_loop)
