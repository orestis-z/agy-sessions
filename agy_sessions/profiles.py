"""Profile discovery and resume command helpers (compatible with agyp)."""

from __future__ import annotations

import os
import shlex
import sys
from pathlib import Path
from typing import Optional

_agyp = None
_agyp_loaded = False


def _load_agyp():
    global _agyp, _agyp_loaded
    if _agyp_loaded:
        return _agyp
    _agyp_loaded = True
    candidate_dirs = []
    if sys.argv and sys.argv[0]:
        candidate_dirs.append(os.path.join(os.path.dirname(os.path.abspath(sys.argv[0])), "experiments"))
        candidate_dirs.append(os.path.join(os.path.dirname(os.path.realpath(sys.argv[0])), "experiments"))
    candidate_dirs.append(os.path.expanduser("~/.local/bin/experiments"))
    for exp_dir in candidate_dirs:
        if os.path.isdir(exp_dir):
            if exp_dir not in sys.path:
                sys.path.insert(0, exp_dir)
            try:
                import agyp  # type: ignore
                _agyp = agyp
                return _agyp
            except Exception:
                pass
    return None


def get_default_base_dir() -> Path:
    env_override = os.environ.get("AGY_BASE_DIR")
    if env_override:
        return Path(env_override).expanduser()
    return Path(os.path.expanduser("~/.gemini/antigravity-cli"))


def get_all_profiles() -> list[str]:
    if os.environ.get("AGY_BASE_DIR"):
        return ["default"]
    agyp = _load_agyp()
    if agyp:
        try:
            profs = agyp.list_all_profiles()
            if profs:
                return list(profs)
        except Exception:
            pass
    profiles = ["default"]
    pdir = Path(os.environ.get("AGY_PROFILES_DIR", "~/.config/agy-profiles")).expanduser()
    if pdir.is_dir():
        for p in sorted(pdir.iterdir()):
            if p.is_dir() and not p.name.startswith("."):
                profiles.append(p.name)
    return profiles


def get_profile_gemini_dir(profile_name: Optional[str]) -> Path:
    if os.environ.get("AGY_BASE_DIR") and (not profile_name or profile_name == "default"):
        return get_default_base_dir()
    agyp = _load_agyp()
    if agyp:
        try:
            return Path(agyp.get_gemini_cli_dir(profile_name))
        except Exception:
            pass
    if not profile_name or profile_name == "default":
        return get_default_base_dir()
    pdir = Path(os.environ.get("AGY_PROFILES_DIR", "~/.config/agy-profiles")).expanduser()
    return pdir / profile_name / ".gemini" / "antigravity-cli"


def find_session_locations(
    conv_id: str, profile_filter: Optional[str] = None
) -> list[tuple[str, Path]]:
    agyp = _load_agyp()
    if agyp and not os.environ.get("AGY_BASE_DIR"):
        try:
            locs = [(p, Path(g)) for p, g in agyp.find_session_locations(conv_id)]
            if profile_filter:
                locs = [(p, g) for p, g in locs if p == profile_filter]
            if locs:
                return locs
        except Exception:
            pass
    found: list[tuple[str, Path]] = []
    for prof in get_all_profiles():
        if profile_filter and prof != profile_filter:
            continue
        gdir = get_profile_gemini_dir(prof)
        db_file = gdir / "conversations" / f"{conv_id}.db"
        pb_file = gdir / "conversations" / f"{conv_id}.pb"
        brain_dir = gdir / "brain" / conv_id
        if db_file.exists() or pb_file.exists() or brain_dir.exists():
            found.append((prof, gdir))
    return found


def build_resume_argv(conv_id: str, profile: str = "default") -> list[str]:
    if not profile or profile == "default":
        return ["agy", "--conversation", conv_id]
    return ["agyp", profile, "--conversation", conv_id]


def format_resume_command(
    conv_id: str, workspace: Optional[str], profile: str = "default"
) -> str:
    argv = build_resume_argv(conv_id, profile)
    cli_cmd = " ".join(shlex.quote(a) for a in argv)
    if workspace and workspace != "Unknown Workspace":
        return f"cd {shlex.quote(workspace)} && {cli_cmd}"
    return cli_cmd
