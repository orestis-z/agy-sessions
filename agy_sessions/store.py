"""Fast multi-profile Antigravity session discovery, caching, enrichment, and search."""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import sys
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from .profiles import get_all_profiles, get_profile_gemini_dir
from .textutil import clean_user_prompt, format_duration, sanitize_single_line

DEBUG_MODE = False

_PBTXT_STR_RE = re.compile(r'^([a-zA-Z0-9_]+)\s*:\s*"((?:[^"\\]|\\.)*)"\s*$', re.MULTILINE)
_PBTXT_BOOL_RE = re.compile(r"^([a-zA-Z0-9_]+)\s*:\s*(true|false)\s*$", re.MULTILINE)
_FTS_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")


def debug_log(msg: str) -> None:
    if DEBUG_MODE:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        sys.stderr.write(f"[DEBUG {ts}] {msg}\n")
        sys.stderr.flush()


def clean_workspace_path(path_str: Any) -> Optional[str]:
    if not path_str or not isinstance(path_str, str):
        return None
    p = path_str.strip().strip("\"'")
    if p.startswith("file://"):
        p = p[7:]
    p = urllib.parse.unquote(p)
    if len(p) > 1 and p.endswith("/"):
        p = p[:-1]
    return p or None


def normalize_path(path_str: Optional[str]) -> Optional[str]:
    if not path_str or path_str == "Unknown Workspace":
        return None
    expanded = os.path.expanduser(path_str)
    try:
        return os.path.realpath(expanded)
    except OSError:
        return os.path.normpath(os.path.abspath(expanded))


def parse_iso_timestamp(val: Any) -> Optional[float]:
    """Parse RFC 3339 / SQLite datetime strings into POSIX epoch seconds."""
    if not val or not isinstance(val, str):
        return None
    s = val.strip()
    if not s or s.startswith("0001-01-01"):
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        s = s.replace(" ", "T", 1)
        m = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(.*)$", s)
        if m:
            base, frac, tz = m.groups()
            if frac:
                frac = (frac + "000000")[:6]
                s = f"{base}.{frac}{tz}"
            else:
                s = f"{base}{tz}"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def is_text_file(filepath: str) -> bool:
    try:
        with open(filepath, "rb") as f:
            chunk = f.read(2048)
        if b"\x00" in chunk:
            return False
        chunk.decode("utf-8", errors="strict")
        return True
    except Exception:
        return False


@dataclass
class BrainFile:
    path: str
    full_path: str
    size: int
    mtime: float
    mtime_str: str
    ext: str
    is_text: bool = False
    _content_loaded: bool = False
    _content: Optional[str] = None

    def read_content(self) -> Optional[str]:
        if self._content_loaded:
            return self._content
        self._content_loaded = True
        if not self.is_text:
            self.is_text = is_text_file(self.full_path)
        if not self.is_text:
            return None
        try:
            with open(self.full_path, "r", encoding="utf-8", errors="replace") as f:
                self._content = f.read()
        except Exception:
            self._content = None
        return self._content


@dataclass
class Session:
    uuid: str
    profiles: list[str]
    gemini_dir: str
    workspace: str = "Unknown Workspace"
    workspace_real: Optional[str] = None
    title: str = ""
    preview: str = ""
    status: str = ""
    not_fully_idle: bool = False
    parent_id: str = ""
    nesting_depth: int = 0
    is_internal: bool = False
    child_ids: list[str] = field(default_factory=list)
    pinned: bool = False
    starred: bool = False
    archived: bool = False
    tags: list[str] = field(default_factory=list)
    mtime: float = 0.0
    mtime_str: str = "N/A"
    db_step_count: int = 0
    transcript_path: Optional[str] = None
    transcript_full_path: Optional[str] = None
    conv_db_path: Optional[str] = None
    brain_dir: Optional[str] = None
    disk_size: int = 0
    history_first_prompt: str = ""
    history_last_prompt: str = ""

    # Enriched lazily from transcript + brain artifacts
    enriched: bool = False
    user_prompts: list[str] = field(default_factory=list)
    duration_sec: Optional[float] = None
    duration_str: str = "N/A"
    total_steps: int = 0
    tool_calls: int = 0
    thoughts: int = 0
    tool_breakdown: dict[str, int] = field(default_factory=dict)
    models: list[str] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    brain_files: list[BrainFile] = field(default_factory=list)
    matched_snippets: list[dict[str, Any]] = field(default_factory=list)
    total_matches: int = 0

    @property
    def is_running(self) -> bool:
        return self.status == "CASCADE_RUN_STATUS_RUNNING" or self.not_fully_idle

    @property
    def is_subagent(self) -> bool:
        return bool(self.parent_id) or self.nesting_depth > 0 or self.is_internal

    @property
    def has_transcript(self) -> bool:
        return bool(self.transcript_path or self.transcript_full_path)

    @property
    def effective_steps(self) -> int:
        return self.total_steps if self.enriched and self.total_steps > 0 else self.db_step_count

    @property
    def has_known_title(self) -> bool:
        return bool(
            sanitize_single_line(self.title)
            or sanitize_single_line(self.preview)
            or (self.user_prompts and sanitize_single_line(self.user_prompts[0]))
            or sanitize_single_line(self.history_first_prompt)
        )

    @property
    def display_title(self) -> str:
        for candidate in (
            self.title,
            self.preview,
            self.user_prompts[0] if self.user_prompts else "",
            self.history_first_prompt,
        ):
            clean = sanitize_single_line(candidate)
            if clean:
                return clean
        return "(untitled session)"

    @property
    def primary_profile(self) -> str:
        return self.profiles[0] if self.profiles else "default"

    def best_transcript_path(self, prefer_full: bool = False) -> Optional[str]:
        if prefer_full:
            return self.transcript_full_path or self.transcript_path
        return self.transcript_path or self.transcript_full_path

    def to_dict(self) -> dict[str, Any]:
        return {
            "uuid": self.uuid,
            "title": self.display_title,
            "raw_title": self.title,
            "preview": self.preview,
            "profiles": self.profiles,
            "workspace": self.workspace,
            "mtime": self.mtime,
            "mtime_str": self.mtime_str,
            "is_running": self.is_running,
            "is_subagent": self.is_subagent,
            "parent_id": self.parent_id,
            "child_count": len(self.child_ids),
            "pinned": self.pinned,
            "starred": self.starred,
            "archived": self.archived,
            "tags": self.tags,
            "steps": self.effective_steps,
            "duration_sec": self.duration_sec,
            "duration": self.duration_str,
            "tool_calls": self.tool_calls,
            "thoughts": self.thoughts,
            "models": self.models,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "disk_size": self.disk_size,
            "user_prompts": self.user_prompts,
            "brain_files": [f.path for f in self.brain_files],
            "has_transcript": self.has_transcript,
        }


class TranscriptCache:
    """Lightweight JSON disk cache keyed by transcript (path, mtime_ns, size)."""

    MAX_ENTRIES = 2000

    def __init__(self, cache_path: Optional[Path] = None) -> None:
        if cache_path is not None:
            self.path = cache_path
        else:
            xdg = os.environ.get("XDG_CACHE_HOME")
            base = Path(xdg).expanduser() if xdg else Path(os.path.expanduser("~/.cache"))
            self.path = base / "agy-sessions" / "index_v1.json"
        self._data: dict[str, dict[str, Any]] = {}
        self._dirty = False
        self._load()

    def _load(self) -> None:
        try:
            if self.path.is_file():
                with open(self.path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict):
                    self._data = raw
        except Exception as ex:
            debug_log(f"Cache load skipped ({self.path}): {ex}")
            self._data = {}

    def get(self, file_path: str, mtime_ns: int, size: int) -> Optional[dict[str, Any]]:
        entry = self._data.get(file_path)
        if not entry:
            return None
        if entry.get("mtime_ns") == mtime_ns and entry.get("size") == size:
            return entry.get("meta")
        return None

    def put(self, file_path: str, mtime_ns: int, size: int, meta: dict[str, Any]) -> None:
        self._data[file_path] = {"mtime_ns": mtime_ns, "size": size, "meta": meta}
        self._dirty = True

    def save(self) -> None:
        if not self._dirty:
            return
        try:
            if len(self._data) > self.MAX_ENTRIES:
                items = sorted(
                    self._data.items(),
                    key=lambda kv: kv[1].get("mtime_ns", 0),
                    reverse=True,
                )[: self.MAX_ENTRIES]
                self._data = dict(items)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._data, f)
            os.replace(tmp, self.path)
            self._dirty = False
        except Exception as ex:
            debug_log(f"Cache save skipped ({self.path}): {ex}")


def _connect_ro(db_path: str) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)


def _load_summaries_db(gemini_dir: str) -> dict[str, dict[str, Any]]:
    results: dict[str, dict[str, Any]] = {}
    sdb = os.path.join(gemini_dir, "conversation_summaries.db")
    if not os.path.isfile(sdb):
        return results
    try:
        with contextlib.closing(_connect_ro(sdb)) as conn:
            cur = conn.cursor()
            cur.execute("PRAGMA table_info(conversation_summaries)")
            available = {row[1] for row in cur.fetchall()}
            wanted = [
                "conversation_id",
                "title",
                "preview",
                "step_count",
                "last_modified_time",
                "workspace_uris",
                "status",
                "parent_conversation_id",
                "nesting_depth",
                "not_fully_idle",
                "last_user_input_time",
            ]
            cols = [c for c in wanted if c in available]
            if "conversation_id" not in cols:
                return results
            sql = f"SELECT {', '.join(cols)} FROM conversation_summaries"
            for row in cur.execute(sql):
                rec = dict(zip(cols, row))
                cid = rec.get("conversation_id")
                if not cid:
                    continue
                ws = None
                ws_raw = rec.get("workspace_uris")
                if ws_raw:
                    try:
                        uris = json.loads(ws_raw)
                        if isinstance(uris, list) and uris:
                            ws = clean_workspace_path(uris[0])
                    except Exception:
                        m = re.search(r"file://(/[^\s\"'\]]+)", str(ws_raw))
                        if m:
                            ws = clean_workspace_path(m.group(1))
                rec["workspace"] = ws
                results[cid] = rec
            try:
                for cid, pid in cur.execute("SELECT conversation_id, parent_id FROM conversation_parents"):
                    if cid in results and pid and not results[cid].get("parent_conversation_id"):
                        results[cid]["parent_conversation_id"] = pid
            except sqlite3.OperationalError:
                pass
        debug_log(f"Loaded {len(results)} summaries from {sdb}")
    except Exception as ex:
        debug_log(f"Failed reading {sdb}: {ex}")
    return results


def _load_metadata_cache(gemini_dir: str) -> dict[str, dict[str, Any]]:
    results: dict[str, dict[str, Any]] = {}
    meta_path = os.path.join(gemini_dir, "cache", "conversation_metadata.json")
    if not os.path.isfile(meta_path):
        return results
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        for cid, meta in (raw.get("conversations") or {}).items():
            ws = None
            summary = meta.get("summary") or {}
            uris = summary.get("WorkspaceURIs")
            if isinstance(uris, list) and uris:
                ws = clean_workspace_path(uris[0])
            results[cid] = {
                "workspace": ws,
                "is_internal": bool(meta.get("is_internal", False)),
                "last_modified_time": meta.get("last_modified_time"),
                "title": summary.get("Title") or summary.get("title") or "",
                "preview": summary.get("Summary") or summary.get("summary") or "",
            }
        debug_log(f"Loaded {len(results)} entries from {meta_path}")
    except Exception as ex:
        debug_log(f"Failed reading {meta_path}: {ex}")
    return results


def _load_last_conversations(gemini_dir: str) -> dict[str, str]:
    mappings: dict[str, str] = {}
    path = os.path.join(gemini_dir, "cache", "last_conversations.json")
    if not os.path.isfile(path):
        return mappings
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            for ws, cid in data.items():
                clean_ws = clean_workspace_path(ws)
                if cid and clean_ws:
                    mappings[cid] = clean_ws
    except Exception as ex:
        debug_log(f"Failed reading {path}: {ex}")
    return mappings


def _load_annotations(gemini_dir: str) -> dict[str, dict[str, Any]]:
    results: dict[str, dict[str, Any]] = {}
    ann_dir = os.path.join(gemini_dir, "annotations")
    if not os.path.isdir(ann_dir):
        return results
    try:
        for entry in os.scandir(ann_dir):
            if not entry.name.endswith(".pbtxt") or not entry.is_file():
                continue
            cid = entry.name[:-6]
            try:
                with open(entry.path, "r", encoding="utf-8", errors="replace") as f:
                    txt = f.read(8192)
            except Exception:
                continue
            rec: dict[str, Any] = {"tags": []}
            for m in _PBTXT_STR_RE.finditer(txt):
                k, raw_v = m.group(1), m.group(2)
                try:
                    val = json.loads(f'"{raw_v}"')
                except Exception:
                    val = raw_v
                if k == "tags":
                    rec["tags"].append(val)
                else:
                    rec[k] = val
            for m in _PBTXT_BOOL_RE.finditer(txt):
                rec[m.group(1)] = m.group(2) == "true"
            if rec:
                results[cid] = rec
        debug_log(f"Loaded {len(results)} annotations from {ann_dir}")
    except Exception as ex:
        debug_log(f"Failed scanning {ann_dir}: {ex}")
    return results


def _load_history(gemini_dir: str) -> dict[str, dict[str, Any]]:
    """Load workspace and first/last prompt fallbacks from history.jsonl."""
    results: dict[str, dict[str, Any]] = {}
    hist_path = os.path.join(gemini_dir, "history.jsonl")
    if not os.path.isfile(hist_path):
        return results
    try:
        with open(hist_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                cid = d.get("conversationId")
                if not cid:
                    continue
                ws = clean_workspace_path(d.get("workspace"))
                disp = sanitize_single_line(str(d.get("display") or ""))
                ts = d.get("timestamp")
                if isinstance(ts, (int, float)) and ts > 1e12:
                    ts = ts / 1000.0
                rec = results.get(cid)
                if rec is None:
                    results[cid] = {
                        "workspace": ws,
                        "first_prompt": disp,
                        "last_prompt": disp,
                        "timestamp": ts if isinstance(ts, (int, float)) else None,
                    }
                else:
                    if ws and not rec["workspace"]:
                        rec["workspace"] = ws
                    if disp:
                        if not rec["first_prompt"]:
                            rec["first_prompt"] = disp
                        rec["last_prompt"] = disp
                    if isinstance(ts, (int, float)):
                        if rec["timestamp"] is None or ts > rec["timestamp"]:
                            rec["timestamp"] = ts
        debug_log(f"Loaded {len(results)} history records from {hist_path}")
    except Exception as ex:
        debug_log(f"Failed reading {hist_path}: {ex}")
    return results


def _infer_workspace_from_conv_db(conv_db: str) -> Optional[str]:
    if not os.path.isfile(conv_db):
        return None
    try:
        with contextlib.closing(_connect_ro(conv_db)) as conn:
            cur = conn.cursor()
            cur.execute("SELECT data FROM trajectory_metadata_blob WHERE id = 'main'")
            row = cur.fetchone()
            if row and row[0]:
                m = re.search(rb"file://(/[^\x00-\x1f\x7f-\xff\s\"'\)]+)", row[0])
                if m:
                    return clean_workspace_path(m.group(1).decode("utf-8", "ignore"))
    except Exception:
        pass
    return None


def _infer_workspace_from_transcript(log_path: str) -> Optional[str]:
    candidates: dict[str, int] = {}
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            for i, line in enumerate(f):
                if i > 50:
                    break
                if not line.strip():
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                for tc in d.get("tool_calls") or []:
                    args = tc.get("args") or {}
                    if not isinstance(args, dict):
                        continue
                    for k in ("DirectoryPath", "Cwd", "SearchDirectory", "SearchPath"):
                        p = clean_workspace_path(args.get(k))
                        if p and os.path.isabs(p) and not p.startswith("/tmp") and ".gemini" not in p:
                            candidates[p] = candidates.get(p, 0) + 3
                    for k in ("AbsolutePath", "TargetFile", "Path"):
                        p = clean_workspace_path(args.get(k))
                        if p and os.path.isabs(p) and not p.startswith("/tmp") and ".gemini" not in p:
                            pdir = os.path.dirname(p)
                            candidates[pdir] = candidates.get(pdir, 0) + 1
    except Exception:
        return None
    if candidates:
        return max(candidates.items(), key=lambda x: x[1])[0]
    return None


def get_generated_brain_files(session_uuid: str, gemini_dir: str) -> list[BrainFile]:
    session_dir = os.path.join(gemini_dir, "brain", session_uuid)
    files_found: list[BrainFile] = []
    if not os.path.isdir(session_dir):
        return files_found

    for root, dirs, files in os.walk(session_dir):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d != ".system_generated"]
        for fname in files:
            if fname.endswith(".metadata.json") or fname.startswith("."):
                continue
            full_path = os.path.join(root, fname)
            rel_path = os.path.relpath(full_path, session_dir)
            try:
                st = os.stat(full_path)
                size_bytes = st.st_size
                mtime = st.st_mtime
                mtime_str = datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M")
            except OSError:
                size_bytes = 0
                mtime = 0.0
                mtime_str = "N/A"
            ext = os.path.splitext(fname)[1].lower()
            files_found.append(
                BrainFile(
                    path=rel_path,
                    full_path=full_path,
                    size=size_bytes,
                    mtime=mtime,
                    mtime_str=mtime_str,
                    ext=ext,
                    is_text=is_text_file(full_path),
                )
            )
    return sorted(files_found, key=lambda x: x.path)


def discover_sessions(
    profile_filter: Optional[str] = None,
    resolve_unknown_workspaces: bool = False,
) -> list[Session]:
    """Phase 1 fast discovery across profiles (<30ms typical for ~1,000 sessions)."""
    all_profiles = get_all_profiles()
    if profile_filter:
        profiles_to_scan = [p for p in all_profiles if p == profile_filter]
        if not profiles_to_scan:
            raise ValueError(
                f"Profile '{profile_filter}' not found. Available profiles: {', '.join(all_profiles)}"
            )
    else:
        profiles_to_scan = all_profiles

    sessions_by_id: dict[str, Session] = {}

    for prof in profiles_to_scan:
        gdir = str(get_profile_gemini_dir(prof))
        if not os.path.isdir(gdir):
            continue

        summaries = _load_summaries_db(gdir)
        meta_cache = _load_metadata_cache(gdir)
        last_convs = _load_last_conversations(gdir)
        annotations = _load_annotations(gdir)
        history = _load_history(gdir)

        brain_root = os.path.join(gdir, "brain")
        brain_ids: set[str] = set()
        if os.path.isdir(brain_root):
            try:
                for entry in os.scandir(brain_root):
                    if entry.is_dir() and not entry.name.startswith("."):
                        brain_ids.add(entry.name)
            except OSError:
                pass

        convs_root = os.path.join(gdir, "conversations")
        conv_db_map: dict[str, tuple[str, int, float]] = {}
        if os.path.isdir(convs_root):
            try:
                for entry in os.scandir(convs_root):
                    if entry.is_file() and (entry.name.endswith(".db") or entry.name.endswith(".pb")):
                        cid = entry.name[:-3]
                        try:
                            st = entry.stat()
                            conv_db_map[cid] = (entry.path, st.st_size, st.st_mtime)
                        except OSError:
                            conv_db_map[cid] = (entry.path, 0, 0.0)
            except OSError:
                pass

        candidate_ids = brain_ids | set(conv_db_map.keys()) | set(summaries.keys())

        for cid in candidate_ids:
            if cid in sessions_by_id:
                if prof not in sessions_by_id[cid].profiles:
                    sessions_by_id[cid].profiles.append(prof)
                continue

            t_compact = os.path.join(brain_root, cid, ".system_generated", "logs", "transcript.jsonl")
            t_full = os.path.join(brain_root, cid, ".system_generated", "logs", "transcript_full.jsonl")
            has_compact = os.path.isfile(t_compact)
            has_full = os.path.isfile(t_full)

            db_info = conv_db_map.get(cid)
            conv_db_path = db_info[0] if db_info else None

            if not has_compact and not has_full and not conv_db_path:
                continue

            s_rec = summaries.get(cid) or {}
            m_rec = meta_cache.get(cid) or {}
            a_rec = annotations.get(cid) or {}
            h_rec = history.get(cid) or {}

            ws = (
                s_rec.get("workspace")
                or m_rec.get("workspace")
                or last_convs.get(cid)
                or h_rec.get("workspace")
            )
            if not ws and resolve_unknown_workspaces:
                if conv_db_path and conv_db_path.endswith(".db"):
                    ws = _infer_workspace_from_conv_db(conv_db_path)
                if not ws and (has_compact or has_full):
                    ws = _infer_workspace_from_transcript(t_compact if has_compact else t_full)
            if not ws:
                ws = "Unknown Workspace"

            mtime_candidates: list[float] = []
            disk_size = db_info[1] if db_info else 0
            if has_compact:
                try:
                    st = os.stat(t_compact)
                    mtime_candidates.append(st.st_mtime)
                    disk_size += st.st_size
                except OSError:
                    pass
            if has_full:
                try:
                    st = os.stat(t_full)
                    mtime_candidates.append(st.st_mtime)
                    disk_size += st.st_size
                except OSError:
                    pass
            for raw_ts in (s_rec.get("last_modified_time"), m_rec.get("last_modified_time")):
                parsed_ts = parse_iso_timestamp(raw_ts)
                if parsed_ts:
                    mtime_candidates.append(parsed_ts)
            if db_info and db_info[2]:
                mtime_candidates.append(db_info[2])
            if h_rec.get("timestamp"):
                mtime_candidates.append(float(h_rec["timestamp"]))

            mtime = max(mtime_candidates) if mtime_candidates else 0.0
            mtime_str = (
                datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M:%S")
                if mtime > 0
                else "N/A"
            )

            title = str(a_rec.get("title") or s_rec.get("title") or m_rec.get("title") or "")
            preview = str(s_rec.get("preview") or m_rec.get("preview") or "")

            sess = Session(
                uuid=cid,
                profiles=[prof],
                gemini_dir=gdir,
                workspace=ws,
                workspace_real=normalize_path(ws),
                title=title,
                preview=preview,
                status=str(s_rec.get("status") or ""),
                not_fully_idle=bool(s_rec.get("not_fully_idle") or False),
                parent_id=str(s_rec.get("parent_conversation_id") or ""),
                nesting_depth=int(s_rec.get("nesting_depth") or 0),
                is_internal=bool(m_rec.get("is_internal", False)),
                pinned=bool(a_rec.get("pinned", False)),
                starred=bool(a_rec.get("starred", False)),
                archived=bool(a_rec.get("archived", False)),
                tags=list(a_rec.get("tags") or []),
                mtime=mtime,
                mtime_str=mtime_str,
                db_step_count=int(s_rec.get("step_count") or 0),
                transcript_path=t_compact if has_compact else None,
                transcript_full_path=t_full if has_full else None,
                conv_db_path=conv_db_path,
                brain_dir=os.path.join(brain_root, cid) if cid in brain_ids else None,
                disk_size=disk_size,
                history_first_prompt=str(h_rec.get("first_prompt") or ""),
                history_last_prompt=str(h_rec.get("last_prompt") or ""),
            )
            sessions_by_id[cid] = sess

    for sess in sessions_by_id.values():
        if sess.parent_id and sess.parent_id in sessions_by_id:
            sessions_by_id[sess.parent_id].child_ids.append(sess.uuid)

    sessions = list(sessions_by_id.values())
    sessions.sort(key=lambda s: (s.pinned, s.mtime), reverse=True)
    return sessions


def resolve_session_workspace(sess: Session) -> None:
    """Lazily infer workspace for a single session if still unknown."""
    if sess.workspace != "Unknown Workspace":
        return
    ws = None
    if sess.conv_db_path and sess.conv_db_path.endswith(".db"):
        ws = _infer_workspace_from_conv_db(sess.conv_db_path)
    if not ws:
        tpath = sess.best_transcript_path(prefer_full=False)
        if tpath:
            ws = _infer_workspace_from_transcript(tpath)
    if ws:
        sess.workspace = ws
        sess.workspace_real = normalize_path(ws)


def enrich_session(
    sess: Session,
    cache: Optional[TranscriptCache] = None,
    load_brain_files: bool = True,
) -> Session:
    """Populate prompts, duration, models, tokens, tools, and artifacts on demand."""
    if sess.enriched:
        if load_brain_files and not sess.brain_files and sess.brain_dir:
            sess.brain_files = get_generated_brain_files(sess.uuid, sess.gemini_dir)
        return sess

    resolve_session_workspace(sess)

    log_path = sess.best_transcript_path(prefer_full=False)
    if log_path and os.path.isfile(log_path):
        meta = None
        st = None
        try:
            st = os.stat(log_path)
            if cache is not None:
                meta = cache.get(log_path, st.st_mtime_ns, st.st_size)
        except OSError:
            st = None

        if meta is None:
            meta = _parse_transcript_metadata(log_path)
            if cache is not None and st is not None:
                cache.put(log_path, st.st_mtime_ns, st.st_size, meta)

        sess.user_prompts = list(meta.get("user_prompts") or [])
        sess.duration_sec = meta.get("duration_sec")
        sess.duration_str = format_duration(sess.duration_sec)
        sess.total_steps = int(meta.get("total_steps") or 0)
        sess.tool_calls = int(meta.get("tool_calls") or 0)
        sess.thoughts = int(meta.get("thoughts") or 0)
        sess.tool_breakdown = dict(meta.get("tool_breakdown") or {})
        sess.models = list(meta.get("models") or [])
        sess.input_tokens = int(meta.get("input_tokens") or 0)
        sess.output_tokens = int(meta.get("output_tokens") or 0)
        sess.cache_read_tokens = int(meta.get("cache_read_tokens") or 0)

    if load_brain_files and sess.brain_dir:
        sess.brain_files = get_generated_brain_files(sess.uuid, sess.gemini_dir)

    sess.enriched = True
    return sess


def _parse_transcript_metadata(log_path: str) -> dict[str, Any]:
    user_prompts: list[str] = []
    start_ts: Optional[float] = None
    end_ts: Optional[float] = None
    total_steps = 0
    tool_calls = 0
    thoughts = 0
    tool_breakdown: dict[str, int] = {}
    models_seen: list[str] = []
    models_set: set[str] = set()
    input_tokens = 0
    output_tokens = 0
    cache_read_tokens = 0

    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if not line.strip():
                    continue
                total_steps += 1
                try:
                    data = json.loads(line)
                except json.JSONDecodeError:
                    continue

                t_val = parse_iso_timestamp(data.get("created_at"))
                if t_val is not None:
                    if start_ts is None or t_val < start_ts:
                        start_ts = t_val
                    if end_ts is None or t_val > end_ts:
                        end_ts = t_val

                model = data.get("model")
                if model and isinstance(model, str) and model not in models_set:
                    models_set.add(model)
                    models_seen.append(model)

                input_tokens += int(data.get("input_tokens") or 0)
                output_tokens += int(data.get("output_tokens") or 0)
                cache_read_tokens += int(data.get("cache_read_tokens") or 0)

                if data.get("thinking"):
                    thoughts += 1

                tcs = data.get("tool_calls")
                step_type = data.get("type")
                if tcs and isinstance(tcs, list):
                    tool_calls += len(tcs)
                    for tc in tcs:
                        if isinstance(tc, dict):
                            name = str(tc.get("name") or "unknown")
                            tool_breakdown[name] = tool_breakdown.get(name, 0) + 1
                elif step_type in ("RUN_COMMAND", "VIEW_FILE", "LIST_DIRECTORY", "GREP_SEARCH", "COMMAND_OUTPUT"):
                    tool_calls += 1
                    k = str(step_type).lower()
                    tool_breakdown[k] = tool_breakdown.get(k, 0) + 1

                if data.get("source") == "USER_EXPLICIT" and step_type == "USER_INPUT":
                    clean = clean_user_prompt(str(data.get("content") or ""), single_line=True)
                    if clean:
                        user_prompts.append(clean)
    except Exception as ex:
        debug_log(f"Error parsing transcript metadata {log_path}: {ex}")

    duration_sec = (end_ts - start_ts) if (start_ts is not None and end_ts is not None) else None
    return {
        "user_prompts": user_prompts,
        "duration_sec": duration_sec,
        "total_steps": total_steps,
        "tool_calls": tool_calls,
        "thoughts": thoughts,
        "tool_breakdown": tool_breakdown,
        "models": models_seen,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read_tokens,
    }


def matches_workspace_scope(sess: Session, target_real: str, scope: str) -> bool:
    """Check whether session belongs to target directory under scope ('exact'|'recursive'|'all')."""
    if scope == "all":
        return True
    ws_real = sess.workspace_real
    if not ws_real:
        return False
    if scope == "exact":
        return ws_real == target_real
    if scope == "recursive":
        if target_real == os.sep:
            return True
        return ws_real == target_real or ws_real.startswith(target_real + os.sep)
    return True


def filter_sessions_by_scope(
    sessions: list[Session],
    target_dir: str,
    scope: str = "exact",
    include_subagents: bool = False,
    include_archived: bool = False,
) -> list[Session]:
    target_real = normalize_path(target_dir) or target_dir
    out: list[Session] = []
    for s in sessions:
        if not include_subagents and s.is_subagent:
            continue
        if not include_archived and s.archived:
            continue
        if matches_workspace_scope(s, target_real, scope):
            out.append(s)
    return out


def _fts_term_matches(gemini_dir: str, terms: list[str]) -> dict[str, set[str]]:
    """Query SQLite conversations_fts per term, returning {term: {conversation_id, ...}}."""
    out: dict[str, set[str]] = {}
    sdb = os.path.join(gemini_dir, "conversation_summaries.db")
    if not os.path.isfile(sdb) or not terms:
        return out
    try:
        with contextlib.closing(_connect_ro(sdb)) as conn:
            cur = conn.cursor()
            for term in terms:
                sub_tokens = _FTS_TOKEN_RE.findall(term)
                if not sub_tokens:
                    continue
                fts_expr = " ".join(f'"{tok}"*' for tok in sub_tokens)
                rows = cur.execute(
                    "SELECT DISTINCT conversation_id FROM conversations_fts WHERE conversations_fts MATCH ?",
                    (fts_expr,),
                ).fetchall()
                out[term] = {r[0] for r in rows}
    except Exception as ex:
        debug_log(f"FTS5 live query skipped for {sdb}: {ex}")
    return out


def filter_sessions_instant(sessions: list[Session], query: str) -> list[Session]:
    """Fast live filter across session metadata + full conversation text via SQLite FTS5.

    Preserves input order within two tiers:
      1. Metadata matches (all terms match title/preview/folder/UUID/tags/prompts)
      2. Full-text matches (remaining terms matched via conversations_fts message bodies)
    """
    terms = [t.lower() for t in query.strip().split() if t.strip()]
    if not terms:
        return list(sessions)

    # Pre-fetch per-term FTS5 hits once per gemini_dir (~3-5ms total)
    fts_by_dir: dict[str, dict[str, set[str]]] = {}
    for gdir in {s.gemini_dir for s in sessions}:
        fts_by_dir[gdir] = _fts_term_matches(gdir, terms)

    meta_tier: list[Session] = []
    fts_tier: list[Session] = []

    for s in sessions:
        haystack_parts = [
            s.display_title,
            s.title,
            s.preview,
            s.workspace,
            s.uuid,
            s.history_first_prompt,
            s.history_last_prompt,
            " ".join(s.tags),
            " ".join(s.models),
        ]
        if s.user_prompts:
            haystack_parts.append(s.user_prompts[0])
            if len(s.user_prompts) > 1:
                haystack_parts.append(s.user_prompts[-1])
        haystack = " ".join(haystack_parts).lower()

        if all(t in haystack for t in terms):
            meta_tier.append(s)
            continue

        dir_fts = fts_by_dir.get(s.gemini_dir) or {}
        if all((t in haystack) or (s.uuid in dir_fts.get(t, ())) for t in terms):
            fts_tier.append(s)

    return meta_tier + fts_tier


def sort_sessions(sessions: list[Session], sort_by: str = "recent") -> list[Session]:
    """Return a newly sorted copy of sessions (pinned sessions stay on top for 'recent')."""
    if sort_by == "steps":
        return sorted(sessions, key=lambda s: (s.effective_steps, s.mtime), reverse=True)
    if sort_by == "duration":
        return sorted(sessions, key=lambda s: (s.duration_sec or -1.0, s.mtime), reverse=True)
    if sort_by == "size":
        return sorted(sessions, key=lambda s: (s.disk_size, s.mtime), reverse=True)
    if sort_by == "title":
        return sorted(sessions, key=lambda s: (s.display_title.lower(), -s.mtime))
    return sorted(sessions, key=lambda s: (s.pinned, s.mtime), reverse=True)


def _fts_candidate_ids(gemini_dir: str, words: list[str]) -> Optional[tuple[set[str], set[str]]]:
    """Query SQLite conversations_fts to rapidly narrow candidate conversation IDs."""
    sdb = os.path.join(gemini_dir, "conversation_summaries.db")
    if not os.path.isfile(sdb) or not words:
        return None
    try:
        with contextlib.closing(_connect_ro(sdb)) as conn:
            cur = conn.cursor()
            matching_sets: list[set[str]] = []
            for w in words:
                sub_tokens = _FTS_TOKEN_RE.findall(w)
                if not sub_tokens:
                    return None
                fts_expr = " ".join(f'"{tok}"*' for tok in sub_tokens)
                rows = cur.execute(
                    "SELECT DISTINCT conversation_id FROM conversations_fts WHERE conversations_fts MATCH ?",
                    (fts_expr,),
                ).fetchall()
                matching_sets.append({r[0] for r in rows})
            if not matching_sets:
                return None
            matched = set.intersection(*matching_sets)
            indexed = {
                r[0]
                for r in cur.execute("SELECT DISTINCT conversation_id FROM conversations_fts").fetchall()
            }
            return matched, indexed
    except Exception as ex:
        debug_log(f"FTS5 query fallback for {sdb}: {ex}")
        return None


def _extract_searchable_segments(step_data: dict[str, Any], search_all: bool = False) -> list[tuple[str, str]]:
    """Return list of (role_label, text) segments for a single transcript JSONL step."""
    source = str(step_data.get("source") or "")
    step_type = str(step_data.get("type") or "")
    segs: list[tuple[str, str]] = []

    if search_all:
        if source == "USER_EXPLICIT" and step_type == "USER_INPUT":
            if step_data.get("content"):
                segs.append(("User", clean_user_prompt(str(step_data["content"]), single_line=False)))
        elif source == "MODEL" and step_type == "PLANNER_RESPONSE":
            if step_data.get("content"):
                segs.append(("Assistant", str(step_data["content"])))
            if step_data.get("thinking"):
                segs.append(("Thought", str(step_data["thinking"])))
            for tc in step_data.get("tool_calls") or []:
                if isinstance(tc, dict):
                    tc_parts = []
                    if tc.get("name"):
                        tc_parts.append(str(tc["name"]))
                    if tc.get("args"):
                        tc_parts.append(json.dumps(tc["args"]))
                    if tc_parts:
                        segs.append(("Tool Call", " ".join(tc_parts)))
        elif source == "MODEL":
            if step_data.get("content"):
                segs.append(("Tool Output", str(step_data["content"])))
            if step_data.get("thinking"):
                segs.append(("Thought", str(step_data["thinking"])))
        else:
            label = step_type.replace("_", " ").title() if step_type else "System"
            if step_data.get("content"):
                segs.append((label, str(step_data["content"])))
            if step_data.get("error"):
                segs.append((label, str(step_data["error"])))
    else:
        if source == "USER_EXPLICIT" and step_type == "USER_INPUT" and step_data.get("content"):
            segs.append(("User", clean_user_prompt(str(step_data["content"]), single_line=False)))
        elif source == "MODEL" and step_type == "PLANNER_RESPONSE" and step_data.get("content"):
            segs.append(("Assistant", str(step_data["content"])))

    return segs


def _file_contains_all_substrings(file_path: str, needles_lower: list[bytes]) -> bool:
    """Fast C-level lowercase byte scan to skip non-matching transcripts before JSON parsing."""
    if not needles_lower:
        return True
    remaining = set(needles_lower)
    overlap = max(len(n) for n in needles_lower)
    tail = b""
    try:
        with open(file_path, "rb") as f:
            while remaining:
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
                buf = tail + chunk.lower()
                found_now = [n for n in remaining if n in buf]
                for n in found_now:
                    remaining.remove(n)
                tail = buf[-overlap:] if len(buf) >= overlap else buf
    except OSError:
        return False
    return not remaining


def deep_grep_sessions(
    sessions: list[Session],
    words: list[str],
    use_turn_matching: bool = False,
    search_all: bool = False,
    cache: Optional[TranscriptCache] = None,
    max_snippets: int = 10,
) -> list[Session]:
    """Deep full-text grep across session transcripts (FTS5 + fast raw-byte pre-filtered)."""
    clean_words = [w.strip() for w in words if w.strip()]
    if not clean_words:
        return list(sessions)

    patterns = [re.compile(rf"\b{re.escape(w)}", re.IGNORECASE) for w in clean_words]
    low_words = [w.lower() for w in clean_words]
    # Fast byte/line pre-check is safe whenever all search words are simple ASCII identifiers
    can_fast_precheck = all(
        w.isascii() and all(ch.isalnum() or ch in "-_." for ch in w) for w in clean_words
    )
    needles_bytes = [w.encode("ascii") for w in low_words] if can_fast_precheck else []

    fts_by_dir: dict[str, Optional[tuple[set[str], set[str]]]] = {}
    if not search_all:
        for gdir in {s.gemini_dir for s in sessions}:
            fts_by_dir[gdir] = _fts_candidate_ids(gdir, clean_words)

    matched_sessions: list[Session] = []

    for sess in sessions:
        fts_info = fts_by_dir.get(sess.gemini_dir)
        if fts_info is not None:
            fts_matched, fts_indexed = fts_info
            if sess.uuid in fts_indexed and sess.uuid not in fts_matched:
                continue

        log_path = sess.best_transcript_path(prefer_full=search_all)
        if not log_path or not os.path.isfile(log_path):
            continue

        # Fast C-level file pre-check skips non-matching multi-MB transcripts in milliseconds!
        if can_fast_precheck and not _file_contains_all_substrings(log_path, needles_bytes):
            continue

        steps_searchable: list[tuple[str, str, str, str, int]] = []
        try:
            with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                for idx, line in enumerate(f, 1):
                    if not line.strip():
                        continue
                    # Skip json.loads on lines that cannot possibly match (preserving USER_INPUT markers for --turn)
                    if can_fast_precheck:
                        line_low = line.lower()
                        has_word = any(w in line_low for w in low_words)
                        if not has_word:
                            if use_turn_matching and '"USER_INPUT"' in line:
                                steps_searchable.append(("USER_EXPLICIT", "USER_INPUT", "User", "", idx))
                            continue
                    try:
                        data = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    src = str(data.get("source") or "")
                    st_type = str(data.get("type") or "")
                    segs = _extract_searchable_segments(data, search_all=search_all)
                    if segs:
                        for desc, text in segs:
                            steps_searchable.append((src, st_type, desc, text, idx))
                    elif use_turn_matching and src == "USER_EXPLICIT" and st_type == "USER_INPUT":
                        steps_searchable.append((src, st_type, "User", "", idx))
        except Exception:
            continue

        if use_turn_matching:
            turns: list[str] = []
            cur_parts: list[str] = []
            for src, st_type, _, text, _ in steps_searchable:
                if src == "USER_EXPLICIT" and st_type == "USER_INPUT":
                    if cur_parts:
                        turns.append(" ".join(cur_parts))
                        cur_parts = []
                if text:
                    cur_parts.append(text)
            if cur_parts:
                turns.append(" ".join(cur_parts))
            is_match = any(all(p.search(turn) for p in patterns) for turn in turns)
        else:
            joined = " ".join(t for _, _, _, t, _ in steps_searchable if t)
            is_match = all(p.search(joined) for p in patterns)

        if not is_match:
            continue

        candidates: list[dict[str, Any]] = []
        for _, _, desc, text, step_num in steps_searchable:
            if not text:
                continue
            for line in text.splitlines():
                ls = sanitize_single_line(line)
                if not ls:
                    continue
                hit_words = {w for w, pat in zip(clean_words, patterns) if pat.search(ls)}
                if hit_words:
                    candidates.append(
                        {
                            "step_num": step_num,
                            "desc": desc,
                            "line": ls,
                            "matched_words": hit_words,
                            "index": len(candidates),
                        }
                    )

        selected: list[dict[str, Any]] = []
        uncovered = set(clean_words)
        while len(selected) < max_snippets and uncovered:
            best = None
            best_cov = 0
            for c in candidates:
                if c in selected:
                    continue
                cov = len(c["matched_words"] & uncovered)
                if cov > best_cov or (
                    cov == best_cov
                    and cov > 0
                    and best is not None
                    and len(c["matched_words"]) > len(best["matched_words"])
                ):
                    best = c
                    best_cov = cov
            if best is None or best_cov == 0:
                break
            selected.append(best)
            uncovered -= best["matched_words"]

        if len(selected) < max_snippets:
            for c in candidates:
                if len(selected) >= max_snippets:
                    break
                if c not in selected:
                    selected.append(c)

        selected.sort(key=lambda c: c["index"])

        enrich_session(sess, cache=cache, load_brain_files=True)
        sess.matched_snippets = selected
        sess.total_matches = len(candidates)
        matched_sessions.append(sess)

    return matched_sessions
