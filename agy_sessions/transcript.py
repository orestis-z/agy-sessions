"""Structured transcript parser and plain/ANSI transcript renderer."""

from __future__ import annotations

import json
import shutil
import sys
from dataclasses import dataclass, field
from typing import Any, Optional, TextIO

from .textutil import clean_user_prompt, sanitize_multiline, sanitize_single_line, smart_truncate


TOOL_STEP_TYPES = {
    "GENERIC",
    "RUN_COMMAND",
    "VIEW_FILE",
    "LIST_DIRECTORY",
    "GREP_SEARCH",
    "COMMAND_OUTPUT",
    "CODE_ACTION",
    "READ_URL_CONTENT",
    "SEARCH_WEB",
    "ASK_QUESTION",
}


@dataclass
class TranscriptStep:
    step_num: int
    source: str
    step_type: str
    created_at: str
    content: str = ""
    thinking: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    tool_label: str = ""
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    exit_code: Optional[int] = None
    error: str = ""

    @property
    def is_user(self) -> bool:
        return self.source == "USER_EXPLICIT" and self.step_type == "USER_INPUT"

    @property
    def is_assistant(self) -> bool:
        return self.source == "MODEL" and self.step_type == "PLANNER_RESPONSE"

    @property
    def is_tool_output(self) -> bool:
        return self.source == "MODEL" and self.step_type in TOOL_STEP_TYPES

    @property
    def is_error(self) -> bool:
        return self.source == "SYSTEM" and self.step_type == "ERROR_MESSAGE"


def format_tool_args_compact(args: Any, max_width: int = 90) -> str:
    """Turn tool call args into a concise single-line summary."""
    if not isinstance(args, dict) or not args:
        return ""
    priority_keys = (
        "CommandLine",
        "Path",
        "AbsolutePath",
        "TargetFile",
        "DirectoryPath",
        "Query",
        "query",
        "Pattern",
        "toolSummary",
        "Description",
        "Url",
        "Prompt",
    )
    parts: list[str] = []
    seen = set()
    for k in priority_keys:
        if k in args and args[k] not in (None, "", []):
            val = args[k]
            if isinstance(val, str):
                val = val.strip()
                if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
                    try:
                        val = json.loads(val)
                    except Exception:
                        pass
            val_str = sanitize_single_line(str(val))
            parts.append(f"{k}={smart_truncate(val_str, 50)}")
            seen.add(k)
            if len(parts) >= 2:
                break
    if not parts:
        for k, v in list(args.items())[:2]:
            if k in seen:
                continue
            val_str = sanitize_single_line(str(v))
            parts.append(f"{k}={smart_truncate(val_str, 40)}")
    return smart_truncate(", ".join(parts), max_width)


def parse_transcript_file(file_path: str) -> list[TranscriptStep]:
    """Parse a transcript JSONL file into structured TranscriptStep entries."""
    steps: list[TranscriptStep] = []
    pending_tool_calls: list[str] = []

    with open(file_path, "r", encoding="utf-8", errors="replace") as f:
        for line_num, line in enumerate(f, 1):
            if not line.strip():
                continue
            try:
                raw = json.loads(line)
            except json.JSONDecodeError:
                continue

            source = str(raw.get("source") or "")
            step_type = str(raw.get("type") or "")
            created_at = str(raw.get("created_at") or "N/A")
            raw_content = str(raw.get("content") or "")
            thinking = sanitize_multiline(str(raw.get("thinking") or "")).strip()
            tool_calls = raw.get("tool_calls") or []
            if not isinstance(tool_calls, list):
                tool_calls = []

            tool_label = ""
            content = raw_content.strip()

            if source == "USER_EXPLICIT" and step_type == "USER_INPUT":
                pending_tool_calls.clear()
                content = clean_user_prompt(raw_content, single_line=False)
            elif source == "MODEL" and step_type == "PLANNER_RESPONSE":
                content = sanitize_multiline(raw_content).strip()
                for tc in tool_calls:
                    if isinstance(tc, dict):
                        pending_tool_calls.append(str(tc.get("name") or "tool"))
            elif source == "MODEL" and step_type in TOOL_STEP_TYPES:
                tool_label = pending_tool_calls.pop(0) if pending_tool_calls else step_type
                if step_type != "GENERIC" and step_type.lower() != tool_label.lower():
                    tool_label = f"{tool_label} ({step_type})"
                content = sanitize_multiline(raw_content).strip()
            else:
                content = sanitize_multiline(raw_content).strip()

            err_text = ""
            if source == "SYSTEM" and step_type == "ERROR_MESSAGE":
                err_text = sanitize_multiline(str(raw.get("error") or raw_content)).strip()

            steps.append(
                TranscriptStep(
                    step_num=line_num,
                    source=source,
                    step_type=step_type,
                    created_at=created_at,
                    content=content,
                    thinking=thinking,
                    tool_calls=tool_calls,
                    tool_label=tool_label,
                    model=str(raw.get("model") or ""),
                    input_tokens=int(raw.get("input_tokens") or 0),
                    output_tokens=int(raw.get("output_tokens") or 0),
                    cache_read_tokens=int(raw.get("cache_read_tokens") or 0),
                    exit_code=raw.get("exit_code"),
                    error=err_text,
                )
            )

    return steps


def render_transcript_plain(
    file_path: str,
    stream: Optional[TextIO] = None,
    use_color: bool = True,
    show_thoughts: bool = True,
    show_tools: bool = True,
    max_tool_lines: Optional[int] = None,
) -> None:
    """Render a transcript JSONL to stdout/stream with optional ANSI colors."""
    out = stream or sys.stdout
    term_w = min(100, max(60, shutil.get_terminal_size((80, 24)).columns))
    heavy_rule = "=" * term_w
    light_rule = "-" * term_w

    if use_color:
        R = "\033[0m"
        B = "\033[1m"
        D = "\033[2m"
        RED = "\033[31m"
        GRN = "\033[32m"
        YEL = "\033[33m"
        BLU = "\033[34m"
        MAG = "\033[35m"
        CYN = "\033[36m"
    else:
        R = B = D = RED = GRN = YEL = BLU = MAG = CYN = ""

    print(f"{B}{CYN}[*] Transcript: {file_path}{R}\n", file=out)
    steps = parse_transcript_file(file_path)

    user_idx = 0
    for step in steps:
        if step.is_user:
            user_idx += 1
            print(f"{B}{BLU}{heavy_rule}{R}", file=out)
            print(f"{B}{BLU}USER #{user_idx} | {step.created_at}{R}", file=out)
            print(f"{B}{BLU}{heavy_rule}{R}", file=out)
            print(f"{step.content}\n", file=out)

        elif step.is_assistant:
            if show_thoughts and step.thinking:
                print(f"{D}{YEL}{light_rule}{R}", file=out)
                print(f"{D}{YEL}THOUGHTS{R}", file=out)
                print(f"{D}{YEL}{light_rule}{R}", file=out)
                print(f"{D}{YEL}{step.thinking}{R}\n", file=out)

            if step.content:
                model_tag = f" ({step.model})" if step.model else ""
                print(f"{B}{GRN}{light_rule}{R}", file=out)
                print(f"{B}{GRN}ASSISTANT{model_tag} | {step.created_at}{R}", file=out)
                print(f"{B}{GRN}{light_rule}{R}", file=out)
                print(f"{step.content}\n", file=out)

            if step.tool_calls and show_tools:
                print(f"{B}{MAG}TOOL CALLS:{R}", file=out)
                for tc in step.tool_calls:
                    tc_name = tc.get("name", "tool")
                    summary = format_tool_args_compact(tc.get("args"), max_width=term_w - 8)
                    print(f"  {B}{tc_name}{R} {D}{summary}{R}", file=out)
                print(file=out)

        elif step.is_tool_output and show_tools:
            exit_tag = f" [exit {step.exit_code}]" if step.exit_code is not None else ""
            print(f"{B}{CYN}TOOL OUTPUT | {step.tool_label}{exit_tag} | {step.created_at}{R}", file=out)
            lines = step.content.splitlines()
            if max_tool_lines and len(lines) > max_tool_lines:
                for ln in lines[:max_tool_lines]:
                    print(f"{CYN}{ln}{R}", file=out)
                print(f"{D}... (+{len(lines) - max_tool_lines} more lines; pass --full to show all){R}\n", file=out)
            else:
                print(f"{CYN}{step.content}{R}\n", file=out)

        elif step.is_error and step.error:
            print(f"{B}{RED}SYSTEM ERROR | {step.created_at}{R}", file=out)
            print(f"{RED}{step.error}{R}\n", file=out)
