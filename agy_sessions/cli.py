"""CLI entrypoint, argument parser, non-interactive table/cards/JSON renderer, and resume exec."""

from __future__ import annotations

import json
import os
import shutil
import sys
from collections import Counter
from typing import Optional

from . import __version__
from . import store as store_mod
from .profiles import build_resume_argv, find_session_locations, format_resume_command
from .store import (
    Session,
    TranscriptCache,
    deep_grep_sessions,
    discover_sessions,
    enrich_session,
    filter_sessions_by_scope,
    sort_sessions,
)
from .textutil import (
    format_compact_count,
    format_relative_time,
    format_size,
    format_tokens,
    highlight_ansi,
    pad_to_width,
    shorten_path,
    smart_snippet_truncate,
    smart_truncate,
    workspace_badge,
)
from .transcript import render_transcript_plain
from .tui import AgyTUI, BrowserState, SCOPE_LABELS, SORT_MODES


def _ansi(use_color: bool) -> dict[str, str]:
    if not use_color:
        return {k: "" for k in ("R", "B", "D", "RED", "GRN", "YEL", "BLU", "MAG", "CYN", "WHT")}
    return {
        "R": "\033[0m",
        "B": "\033[1m",
        "D": "\033[2m",
        "RED": "\033[31m",
        "GRN": "\033[32m",
        "YEL": "\033[33m",
        "BLU": "\033[34m",
        "MAG": "\033[35m",
        "CYN": "\033[36m",
        "WHT": "\033[37m",
    }


def print_help(use_color: bool = True) -> None:
    c = _ansi(use_color)
    print(f"{c['B']}agy-sessions {__version__}{c['R']} — Scrollable TUI & CLI explorer for Antigravity (agy) sessions\n")
    print(f"{c['B']}Usage:{c['R']}")
    print("  agy-sessions [directory]           Interactive scrollable TUI for current (or given) folder")
    print("  agy-sessions -r, --recursive       Include sessions from subdirectories too")
    print("  agy-sessions -a, --all             Explore sessions across all workspaces")
    print("  agy-sessions <id|prefix>           Open scrollable transcript viewer (or stream when piped)")
    print("  agy-sessions <path_to_jsonl_file>  Open specific JSONL transcript file\n")
    print(f"{c['B']}Options:{c['R']}")
    print("  -a, --all                List sessions across all workspaces")
    print("  -r, --recursive          Include subdirectories of the target folder")
    print("  -p, --profile <name>     Filter to a specific agyp profile (default: all profiles)")
    print("  --plain, --list          Non-interactive width-aware output (auto-enabled when piped)")
    print("  --json                   Output sessions as JSON (for scripting / jq)")
    print("  --limit <N>              Limit number of sessions shown in plain/JSON mode")
    print("  --max-len <N>            Max display length for titles/prompts in plain mode (0 = unlimited)")
    print("  --full                   Do not truncate prompts or tool outputs in plain mode")
    print("  --sort <mode>            Sort order: recent (default), steps, duration, size, title")
    print("  --include-subagents      Include child/internal subagent sessions (hidden by default)")
    print("  --include-archived       Include archived sessions")
    print("  --grep <words...>        Full-text search across transcripts (FTS5-accelerated)")
    print("  --turn                   Restrict --grep to match all words within a single turn")
    print("  --search-all             Search thoughts & tool calls/outputs too in --grep")
    print("  --first <N>              Number of first prompts to show in verbose plain mode (default: 1)")
    print("  --last <M>               Number of last prompts to show in verbose plain mode (default: 1)")
    print("  -v, -vv                  Verbose plain output (-v: detailed cards + tools/files, -vv: file contents)")
    print("  --no-color               Disable ANSI colors")
    print("  --no-thoughts            Hide assistant thoughts in transcript viewer/renderer")
    print("  --no-tools               Hide tool calls/outputs in transcript viewer/renderer")
    print("  -d, --debug              Enable debug telemetry logging to stderr")
    print("  -V, --version            Show version and exit\n")
    print(f"{c['B']}Interactive TUI shortcuts:{c['R']}")
    print("  ↑/↓ j/k PgUp/Dn   Scroll sessions          Enter        Resume session directly in agy")
    print("  v / Tab / →       Scrollable transcript    f            Inspect generated brain artifacts")
    print("  /                 Instant search (FTS5)    F            Deep grep (incl. tools & thoughts)")
    print("  w                 Cycle folder scope       s            Cycle sort order")
    print("  i                 Toggle subagents         c / C        Copy resume command / UUID")
    print("  p                 Toggle preview pane      ?            Show full shortcut overlay")


def parse_args(argv: list[str]) -> dict:
    opts: dict = {
        "help": False,
        "version": False,
        "use_color": True,
        "show_thoughts": True,
        "show_tools": True,
        "show_all": False,
        "recursive": False,
        "plain": False,
        "as_json": False,
        "full": False,
        "include_subagents": False,
        "include_archived": False,
        "verbosity": 0,
        "debug": False,
        "num_first": 1,
        "num_last": 1,
        "limit": None,
        "max_len": None,
        "sort_by": "recent",
        "profile_filter": None,
        "grep_words": [],
        "use_turn_matching": False,
        "search_all": False,
        "positional": [],
    }

    i = 0
    n = len(argv)
    while i < n:
        arg = argv[i]
        if arg in ("-h", "--help"):
            opts["help"] = True
        elif arg in ("-V", "--version"):
            opts["version"] = True
        elif arg == "--no-color":
            opts["use_color"] = False
        elif arg == "--no-thoughts":
            opts["show_thoughts"] = False
        elif arg == "--no-tools":
            opts["show_tools"] = False
        elif arg in ("-a", "--all"):
            opts["show_all"] = True
        elif arg in ("-r", "--recursive"):
            opts["recursive"] = True
        elif arg in ("--plain", "--list", "--no-tui"):
            opts["plain"] = True
        elif arg == "--json":
            opts["as_json"] = True
            opts["plain"] = True
        elif arg == "--full":
            opts["full"] = True
        elif arg in ("--include-subagents", "--subagents"):
            opts["include_subagents"] = True
        elif arg == "--include-archived":
            opts["include_archived"] = True
        elif arg in ("-d", "--debug"):
            opts["debug"] = True
        elif arg in ("--turn", "--grep-turn"):
            opts["use_turn_matching"] = True
        elif arg in ("--search-all", "--all-fields"):
            opts["search_all"] = True
        elif arg == "--verbose":
            opts["verbosity"] = max(opts["verbosity"], 1)
        elif arg in ("--first", "--last", "--limit", "--max-len"):
            if i + 1 >= n:
                raise ValueError(f"{arg} requires a numeric argument.")
            try:
                val = int(argv[i + 1])
            except ValueError as exc:
                raise ValueError(f"{arg} requires a numeric argument.") from exc
            key = {
                "--first": "num_first",
                "--last": "num_last",
                "--limit": "limit",
                "--max-len": "max_len",
            }[arg]
            opts[key] = val
            i += 1
        elif arg == "--sort":
            if i + 1 >= n:
                raise ValueError("--sort requires a value (recent, steps, duration, size, title).")
            sv = argv[i + 1].lower()
            if sv not in SORT_MODES:
                raise ValueError(f"Invalid --sort '{sv}'. Choose from: {', '.join(SORT_MODES)}")
            opts["sort_by"] = sv
            i += 1
        elif arg in ("-p", "--profile"):
            if i + 1 >= n:
                raise ValueError("--profile requires a profile name.")
            opts["profile_filter"] = argv[i + 1]
            i += 1
        elif arg == "--grep":
            i += 1
            while i < n and not argv[i].startswith("-"):
                opts["grep_words"].extend([w.strip() for w in argv[i].split() if w.strip()])
                i += 1
            continue
        elif arg == "--":
            opts["positional"].extend(argv[i + 1 :])
            break
        elif arg.startswith("-") and not arg.startswith("--") and len(arg) > 1:
            for ch in arg[1:]:
                if ch == "v":
                    opts["verbosity"] += 1
                elif ch == "a":
                    opts["show_all"] = True
                elif ch == "r":
                    opts["recursive"] = True
                elif ch == "d":
                    opts["debug"] = True
                elif ch == "h":
                    opts["help"] = True
                elif ch == "V":
                    opts["version"] = True
                else:
                    raise ValueError(f"Unknown option: -{ch}")
        elif arg.startswith("--"):
            raise ValueError(f"Unknown option: {arg}")
        else:
            opts["positional"].append(arg)
        i += 1

    if opts["verbosity"] > 0:
        opts["plain"] = True

    return opts


def render_plain_compact_table(
    sessions: list[Session],
    target_dir: str,
    scope: str,
    hidden_subagents: int,
    use_color: bool,
    max_len: Optional[int],
    search_words: Optional[list[str]] = None,
    cache: Optional[TranscriptCache] = None,
    total_before_limit: Optional[int] = None,
) -> None:
    c = _ansi(use_color)
    term_w = shutil.get_terminal_size((100, 24)).columns

    header_dir = shorten_path(target_dir)
    missing_note = " (moved/missing)" if scope != "all" and not os.path.isdir(target_dir) else ""
    sub_note = f" ({hidden_subagents} subagents hidden; pass --include-subagents)" if hidden_subagents else ""
    if total_before_limit is not None and total_before_limit > len(sessions):
        cnt_lbl = f"showing {len(sessions)} of {total_before_limit} sessions"
    else:
        cnt_lbl = f"{len(sessions)} session(s)"
    print(f"{c['B']}{c['CYN']}agy-sessions{c['R']} · {header_dir}{missing_note} [{SCOPE_LABELS[scope]}] · {cnt_lbl}{c['D']}{sub_note}{c['R']}")

    if not sessions:
        print(f"{c['YEL']}No matching sessions found.{c['R']} Try {c['B']}agy-sessions -r{c['R']} (subfolders) or {c['B']}agy-sessions -a{c['R']} (all).")
        return

    show_ws = scope != "exact"
    age_w = 6
    id_w = 8
    steps_w = 5
    ws_w = 16 if show_ws else 0
    fixed = 4 + age_w + 2 + id_w + 2 + steps_w + 2 + (ws_w + 2 if show_ws else 0)
    auto_title_w = max(24, term_w - fixed)
    if max_len is not None:
        title_w = 10000 if max_len == 0 else max_len
    else:
        title_w = auto_title_w

    hdr = f"  {'#':>2}  {'AGE':>{age_w}}  {'ID':<{id_w}}  {'STEPS':>{steps_w}}"
    if show_ws:
        hdr += f"  {'FOLDER':<{ws_w}}"
    hdr += "  TITLE"
    print(f"{c['D']}{hdr}{c['R']}")
    print(f"{c['D']}{'─' * min(term_w, max(60, len(hdr) + 20))}{c['R']}")

    for idx, s in enumerate(sessions, 1):
        if not s.has_known_title and not s.enriched and s.has_transcript:
            enrich_session(s, cache=cache, load_brain_files=False)

        dot = f"{c['GRN']}●{c['R']}" if s.is_running else (f"{c['YEL']}★{c['R']}" if (s.pinned or s.starred) else " ")
        age = pad_to_width(format_relative_time(s.mtime), age_w, align="right")
        short_id = s.uuid[:8]
        steps_str = pad_to_width(format_compact_count(s.effective_steps), steps_w, align="right")
        title = s.display_title if max_len == 0 else smart_truncate(s.display_title, title_w)
        if search_words:
            title = highlight_ansi(title, search_words, c["B"] + c["YEL"], c["WHT"], c["R"])

        row = f"{dot} {idx:>2}  {c['D']}{age}{c['R']}  {c['CYN']}{short_id}{c['R']}  {c['D']}{steps_str}{c['R']}"
        if show_ws:
            ws_col = pad_to_width(workspace_badge(s.workspace), ws_w)
            row += f"  {c['MAG']}{ws_col}{c['R']}"
        row += f"  {c['WHT']}{title}{c['R']}"
        if s.child_ids:
            row += f" {c['D']}(+{len(s.child_ids)}){c['R']}"
        print(row)

        if s.matched_snippets:
            snip_w = max(40, term_w - 24) if max_len != 0 else 10000
            for snip in s.matched_snippets[:3]:
                line_t = snip["line"] if max_len == 0 else smart_snippet_truncate(snip["line"], search_words, snip_w)
                line_hl = highlight_ansi(line_t, search_words, c["B"] + c["YEL"], c["WHT"], c["R"])
                print(f"      {c['D']}[S{snip['step_num']} {snip['desc']}]{c['R']} {line_hl}")
            if s.total_matches > 3:
                print(f"      {c['D']}… +{s.total_matches - 3} more matches{c['R']}")


def render_plain_verbose(
    sessions: list[Session],
    use_color: bool,
    verbosity: int,
    num_first: int,
    num_last: int,
    max_len: Optional[int],
    full: bool,
    search_words: Optional[list[str]] = None,
) -> None:
    c = _ansi(use_color)
    term_w = min(100, max(60, shutil.get_terminal_size((80, 24)).columns))
    rule = "=" * term_w
    prompt_cap = 0 if (full or max_len == 0) else (max_len or 180)

    def clip_val(txt: str) -> str:
        return txt if prompt_cap == 0 else smart_truncate(txt, prompt_cap)

    for idx, s in enumerate(sessions, 1):
        profs = ", ".join(s.profiles)
        live = f" {c['GRN']}[LIVE]{c['R']}" if s.is_running else ""
        print(f"\n{c['B']}{c['BLU']}{rule}{c['R']}")
        print(f"{c['B']}{c['GRN']}[#{idx}] {clip_val(s.display_title)}{c['R']}{live}")
        print(f"{c['D']}     ID: {s.uuid}  (Profile: {profs}){c['R']}")
        print(f"{c['B']}{c['BLU']}{rule}{c['R']}")
        print(f"  {c['B']}Project Directory:{c['R']} {c['CYN']}{s.workspace}{c['R']}")
        print(f"  {c['B']}Active Duration:  {c['R']} {s.duration_str} (Last Activity: {s.mtime_str})")
        print(
            f"  {c['B']}Statistics:       {c['R']} {s.effective_steps} steps | "
            f"{len(s.user_prompts)} prompts | {s.tool_calls} tool calls | {s.thoughts} thoughts | {format_size(s.disk_size)}"
        )
        if s.models or s.input_tokens:
            tok = f"{format_tokens(s.input_tokens)} in / {format_tokens(s.output_tokens)} out"
            print(f"  {c['B']}Models / Tokens:  {c['R']} {', '.join(s.models) or 'N/A'} ({tok})")
        if s.tool_breakdown:
            b_str = ", ".join(f"{k}: {v}" for k, v in sorted(s.tool_breakdown.items(), key=lambda kv: -kv[1]))
            print(f"  {c['B']}Tool Breakdown:   {c['R']} {c['CYN']}{clip_val(b_str)}{c['R']}")

        if s.brain_files:
            print(f"  {c['B']}Generated Files ({len(s.brain_files)}):{c['R']}")
            for bf in s.brain_files:
                p_hl = highlight_ansi(bf.path, search_words, c["B"] + c["YEL"], c["CYN"], c["R"])
                print(f"    {c['CYN']}- {p_hl} ({format_size(bf.size)}, {bf.mtime_str}){c['R']}")
            counts = Counter(bf.ext for bf in s.brain_files)
            ext_stats = ", ".join(f"{cnt} {ext or 'no-ext'}" for ext, cnt in counts.items())
            tot_sz = sum(bf.size for bf in s.brain_files)
            print(f"  {c['B']}Files Summary:    {c['R']} {c['CYN']}{len(s.brain_files)} file(s) ({ext_stats}) | {format_size(tot_sz)}{c['R']}")

        prompts = s.user_prompts
        if num_first == 1:
            val = f'"{clip_val(prompts[0])}"' if prompts else '"N/A"'
            print(f"  {c['B']}First Prompt:     {c['R']} {highlight_ansi(val, search_words, c['B'] + c['YEL'], c['WHT'], c['R'])}")
        elif num_first > 1:
            sub = prompts[:num_first]
            print(f"  {c['B']}First Prompts ({len(sub)}):{c['R']}")
            for p in sub:
                print(f"    - \"{highlight_ansi(clip_val(p), search_words, c['B'] + c['YEL'], c['WHT'], c['R'])}\"")

        if num_last == 1:
            val = f'"{clip_val(prompts[-1])}"' if prompts else '"N/A"'
            print(f"  {c['B']}Last Prompt:      {c['R']} {highlight_ansi(val, search_words, c['B'] + c['YEL'], c['WHT'], c['R'])}")
        elif num_last > 1:
            sub = prompts[-num_last:]
            print(f"  {c['B']}Last Prompts ({len(sub)}):{c['R']}")
            for p in sub:
                print(f"    - \"{highlight_ansi(clip_val(p), search_words, c['B'] + c['YEL'], c['WHT'], c['R'])}\"")

        resume_cmd = format_resume_command(s.uuid, s.workspace, s.primary_profile)
        print(f"  {c['B']}{c['YEL']}Resume CLI:{c['R']}       {c['B']}{resume_cmd}{c['R']}")

        if s.matched_snippets:
            print(f"  {c['B']}Matched Snippets ({s.total_matches}):{c['R']}")
            for snip in s.matched_snippets:
                line_t = snip["line"] if prompt_cap == 0 else smart_snippet_truncate(snip["line"], search_words, prompt_cap)
                line_hl = highlight_ansi(line_t, search_words, c["B"] + c["YEL"], c["WHT"], c["R"])
                print(f"    {c['D']}[Step {snip['step_num']} | {snip['desc']}]{c['R']} {line_hl}")
            if s.total_matches > len(s.matched_snippets):
                print(f"    {c['D']}... and {s.total_matches - len(s.matched_snippets)} more matching lines ...{c['R']}")

        if verbosity >= 2 and s.brain_files:
            print(f"\n  {c['B']}Generated Files Content:{c['R']}")
            for bf in s.brain_files:
                content = bf.read_content()
                if content is not None:
                    print(f"    {c['CYN']}[File: {bf.path}]{c['R']}")
                    print(f"    {c['D']}{'-' * (term_w - 4)}{c['R']}")
                    for ln in content.splitlines():
                        print(f"    {highlight_ansi(ln, search_words, c['B'] + c['YEL'], c['WHT'], c['R'])}")
                    print(f"    {c['D']}{'-' * (term_w - 4)}{c['R']}")

    print(f"\n{rule}\n")


def exec_resume_session(sess: Session) -> None:
    """Cleanly chdir to workspace (if present) and exec agy/agyp to resume the session."""
    argv = build_resume_argv(sess.uuid, sess.primary_profile)
    ws = sess.workspace
    target_ws_msg = ""
    if ws and ws != "Unknown Workspace":
        if os.path.isdir(ws):
            os.chdir(ws)
            target_ws_msg = f" in {shorten_path(ws)}"
        else:
            sys.stderr.write(f"[!] Workspace directory no longer exists ({ws}); resuming from current directory.\n")

    sys.stderr.write(f"[*] Resuming \"{smart_truncate(sess.display_title, 70)}\" ({sess.uuid}){target_ws_msg}...\n")
    sys.stderr.flush()
    try:
        os.execvp(argv[0], argv)
    except FileNotFoundError:
        sys.stderr.write(f"[-] Error: Could not find '{argv[0]}' on PATH.\n")
        sys.stderr.write(f"    Run manually: {format_resume_command(sess.uuid, sess.workspace, sess.primary_profile)}\n")
        sys.exit(127)


def _resolve_transcript_target(
    target: str, profile_filter: Optional[str]
) -> tuple[Optional[str], Optional[Session], Optional[str]]:
    """Resolve a file path, exact conversation UUID, or unique UUID prefix.

    Returns (transcript_path, optional Session, optional error_message).
    """
    if os.path.isfile(target):
        return target, None, None

    locations = find_session_locations(target, profile_filter=profile_filter)
    for prof, gdir in locations:
        gdir_str = str(gdir)
        t_full = os.path.join(gdir_str, "brain", target, ".system_generated", "logs", "transcript_full.jsonl")
        t_compact = os.path.join(gdir_str, "brain", target, ".system_generated", "logs", "transcript.jsonl")
        found = t_full if os.path.isfile(t_full) else (t_compact if os.path.isfile(t_compact) else None)
        if found:
            sess = Session(
                uuid=target,
                profiles=[prof],
                gemini_dir=gdir_str,
                transcript_path=t_compact if os.path.isfile(t_compact) else None,
                transcript_full_path=t_full if os.path.isfile(t_full) else None,
                brain_dir=os.path.join(gdir_str, "brain", target),
            )
            return found, sess, None

    # Try unique UUID prefix match (e.g., 8-char short ID printed in table)
    if len(target) >= 4:
        all_s = discover_sessions(profile_filter=profile_filter)
        t_low = target.lower()
        matches = [s for s in all_s if s.uuid.lower().startswith(t_low)]
        if len(matches) == 1:
            s = matches[0]
            tp = s.best_transcript_path(prefer_full=True)
            if tp and os.path.isfile(tp):
                return tp, s, None
            return None, s, f"Session {s.uuid} exists but has no local JSONL transcript file."
        if len(matches) > 1:
            sample = ", ".join(m.uuid[:12] for m in matches[:5])
            return None, None, f"Ambiguous ID prefix '{target}' matched {len(matches)} sessions: {sample}"

    return None, None, None


def main(argv: Optional[list[str]] = None) -> None:
    try:
        opts = parse_args(sys.argv[1:] if argv is None else argv)
    except ValueError as exc:
        sys.stderr.write(f"[-] Error: {exc}\n")
        sys.exit(2)

    if opts["version"]:
        print(f"agy-sessions {__version__}")
        sys.exit(0)

    is_tty = sys.stdout.isatty() and sys.stdin.isatty()
    use_color = opts["use_color"] and (is_tty or not opts["plain"])
    if os.environ.get("NO_COLOR"):
        use_color = False

    if opts["help"]:
        print_help(use_color=use_color)
        sys.exit(0)

    store_mod.DEBUG_MODE = opts["debug"]
    cache = TranscriptCache()

    try:
        target_dir = os.getcwd()
        pos = opts["positional"]

        if pos:
            target = pos[0]
            expanded_target = os.path.expanduser(target)
            if os.path.isdir(expanded_target):
                target_dir = os.path.abspath(expanded_target)
            else:
                tpath, direct_sess, err_msg = _resolve_transcript_target(expanded_target, opts["profile_filter"])
                if err_msg:
                    sys.stderr.write(f"[-] Error: {err_msg}\n")
                    sys.exit(1)
                if tpath:
                    if is_tty and not opts["plain"]:
                        if direct_sess is not None and direct_sess.workspace == "Unknown Workspace":
                            all_s = discover_sessions(profile_filter=opts["profile_filter"])
                            for s in all_s:
                                if s.uuid == direct_sess.uuid:
                                    direct_sess = s
                                    break
                        tui = AgyTUI(
                            state=None,
                            use_color=use_color,
                            direct_transcript_path=tpath,
                            direct_transcript_title=direct_sess.display_title if direct_sess else os.path.basename(tpath),
                            direct_session=direct_sess,
                            show_thoughts=opts["show_thoughts"],
                            show_tools=opts["show_tools"],
                        )
                        action = tui.run()
                        if action and action[0] == "resume":
                            exec_resume_session(action[1])
                    else:
                        render_transcript_plain(
                            tpath,
                            use_color=use_color,
                            show_thoughts=opts["show_thoughts"],
                            show_tools=opts["show_tools"],
                            max_tool_lines=None if opts["full"] else 25,
                        )
                    sys.exit(0)
                elif os.sep in target or target.startswith(("~", ".")):
                    # Allow querying historical sessions for moved/deleted folders!
                    target_dir = os.path.abspath(expanded_target)
                else:
                    sys.stderr.write(
                        f"[-] Error: Could not resolve '{target}' to a directory, transcript file, or conversation ID.\n"
                    )
                    sys.exit(1)

        scope = "all" if opts["show_all"] else ("recursive" if opts["recursive"] else "exact")
        all_sessions = discover_sessions(profile_filter=opts["profile_filter"])

        if is_tty and not opts["plain"]:
            state = BrowserState(
                all_sessions=all_sessions,
                target_dir=target_dir,
                initial_scope=scope,
                initial_sort=opts["sort_by"],
                include_subagents=opts["include_subagents"],
                include_archived=opts["include_archived"],
                initial_grep_words=opts["grep_words"],
                use_turn_matching=opts["use_turn_matching"],
                search_all=opts["search_all"],
                cache=cache,
            )
            tui = AgyTUI(
                state=state,
                reload_fn=lambda: discover_sessions(profile_filter=opts["profile_filter"]),
                use_color=use_color,
                show_thoughts=opts["show_thoughts"],
                show_tools=opts["show_tools"],
            )
            action = tui.run()
            cache.save()
            if action and action[0] == "resume":
                exec_resume_session(action[1])
            sys.exit(0)

        scoped = filter_sessions_by_scope(
            all_sessions,
            target_dir,
            scope=scope,
            include_subagents=opts["include_subagents"],
            include_archived=opts["include_archived"],
        )
        hidden_sub = 0
        if not opts["include_subagents"]:
            with_sub = filter_sessions_by_scope(
                all_sessions,
                target_dir,
                scope=scope,
                include_subagents=True,
                include_archived=opts["include_archived"],
            )
            hidden_sub = max(0, len(with_sub) - len(scoped))

        if opts["grep_words"]:
            scoped = deep_grep_sessions(
                scoped,
                opts["grep_words"],
                use_turn_matching=opts["use_turn_matching"],
                search_all=opts["search_all"],
                cache=cache,
            )

        need_enrich = (
            opts["verbosity"] > 0
            or opts["as_json"]
            or opts["sort_by"] == "duration"
        )
        if need_enrich:
            for s in scoped:
                enrich_session(s, cache=cache, load_brain_files=(opts["verbosity"] > 0 or opts["as_json"]))

        scoped = sort_sessions(scoped, sort_by=opts["sort_by"])
        total_before_limit = len(scoped)
        if opts["limit"] is not None and opts["limit"] > 0:
            scoped = scoped[: opts["limit"]]

        if opts["as_json"]:
            print(json.dumps([s.to_dict() for s in scoped], indent=2))
        elif opts["verbosity"] > 0:
            render_plain_verbose(
                scoped,
                use_color=use_color,
                verbosity=opts["verbosity"],
                num_first=opts["num_first"],
                num_last=opts["num_last"],
                max_len=opts["max_len"],
                full=opts["full"],
                search_words=opts["grep_words"],
            )
        else:
            render_plain_compact_table(
                scoped,
                target_dir=target_dir,
                scope=scope,
                hidden_subagents=hidden_sub,
                use_color=use_color,
                max_len=opts["max_len"],
                search_words=opts["grep_words"],
                cache=cache,
                total_before_limit=total_before_limit,
            )
    except ValueError as exc:
        sys.stderr.write(f"[-] Error: {exc}\n")
        sys.exit(1)
    except BrokenPipeError:
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
        except Exception:
            pass
        sys.exit(0)
    except KeyboardInterrupt:
        sys.exit(130)
    finally:
        cache.save()
