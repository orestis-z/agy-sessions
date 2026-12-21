# agy-sessions

Fast, scrollable interactive TUI & CLI browser for Antigravity (`agy`) conversation sessions — inspired by [`agy-explore`](https://github.com/dpavlin/agy-explore), with zero mandatory third-party dependencies.

![agy-sessions interactive TUI demo](assets/demo.gif)

<details>
<summary>Static screenshots (Session Browser &amp; Transcript Viewer)</summary>

![agy-sessions session browser](assets/screenshot.png)

![agy-sessions transcript viewer](assets/transcript.png)

</details>

## Features

- **Scrollable Split-Pane TUI**: Browse sessions with a live side-by-side preview pane (adapts to stacked layout on narrow terminals), scrollbar indicator, keyboard (`↑`/`↓`, `j`/`k`, `PgUp`/`PgDn`), and mouse wheel support.
- **Readable Titles & Truncation**: Uses conversation titles/previews from `conversation_summaries.db` and `annotations/`, wraps and caps long prompts in the preview pane, and truncates lines at clean word boundaries (display-width-aware for Unicode/CJK/emojis).
- **One-Key Resume (`Enter`)**: Exits cleanly into the session's workspace and launches `agy --conversation <id>` (or `agyp` for multi-profile setups).
- **Scrollable Transcript Viewer (`v` / `Tab`)**: Jump between user prompts (`n`/`N`), search inside transcripts (`/`), toggle thoughts (`t`) and tool logs (`o`), and expand or collapse long tool outputs (`e`).
- **Artifacts Inspector (`f`)**: Browse and read generated brain files (`implementation_plan.md`, `walkthrough.md`, etc.) directly inside the TUI.
- **Fast Startup**: Reads metadata directly from `conversation_summaries.db`, `cache/conversation_metadata.json`, and an mtime/size disk cache, parsing transcripts lazily on demand.
- **Clean Session List**: Hides child/internal subagent sessions by default (toggle anytime with `i`), showing `(+N)` badges on parent sessions and a `●` live indicator on active runs.
- **Flexible Folder Scoping**: Point at any folder (`agy-sessions ~/repos/foo`), include subfolders (`-r`), or cycle `Exact folder → Folder + subfolders → All workspaces` with `w`.
- **Two-Tier Fast Search (`/` & `F`)**: `/` searches titles, folders, tags, UUIDs, **and** all user/assistant messages live as you type via Antigravity's SQLite `conversations_fts` index (~5 ms); `F` (or `--grep --search-all`) deep-greps everything including tool outputs and thoughts with match-centered snippets.
- **Short UUID Prefix Lookup**: Open a transcript with a unique prefix like `agy-sessions 8f4a2c19`.
- **Script-Friendly Output**: Automatically switches to a width-aware compact table when piped, plus `--plain`, `--json`, `-v`/`-vv`, `--limit`, `--max-len`, and familiar `agy-explore` CLI flags.

## Installation

Clone the repository and install with `uv`:

```bash
git clone https://github.com/orestis-z/agy-sessions.git
uv tool install -e ./agy-sessions
```

Or add lightweight shell functions to `~/.zshrc` (runs directly with `python3`, no build step required):

```zsh
agy-sessions() {
  PYTHONPATH="$HOME/repos/agy-sessions${PYTHONPATH:+:$PYTHONPATH}" python3 -m agy_sessions "$@"
}
```

## Usage

```bash
agy-sessions                     # Interactive scrollable TUI for current folder
agy-sessions ~/repos/my-app      # Interactive TUI for a specific folder
agy-sessions -r                  # Include subfolders (great for monorepos / worktrees)
agy-sessions -a                  # Explore sessions across all workspaces
agy-sessions <uuid-or-prefix>    # Open scrollable transcript viewer
agy-sessions <uuid> | less -R    # Stream colored transcript non-interactively
agy-sessions --plain --limit 15  # Compact truncated table
agy-sessions --json              # Machine-readable JSON output
agy-sessions --grep stripe auth  # Full-text search across transcripts
```

## Keyboard Shortcuts (TUI)

| Key | Action |
|---|---|
| `↑`/`↓`, `j`/`k`, Mouse wheel | Scroll sessions / transcript |
| `PgUp`/`PgDn`, `Ctrl-u`/`Ctrl-d`, `g`/`G` | Page / top / bottom |
| `J` / `K` | Scroll preview pane |
| `Enter` | Resume selected session in `agy` |
| `v` / `Tab` / `→` | Open scrollable transcript viewer |
| `f` | Inspect generated brain artifacts |
| `/` | Live instant search (titles, folders & messages via FTS5) |
| `F` | Deep grep all fields (dialogue, tool outputs & thoughts) |
| `w` | Cycle scope: Exact folder → Subfolders → All |
| `s` | Cycle sort: Recent / Steps / Duration / Size / Title |
| `i` | Toggle hidden subagent & internal sessions |
| `p` | Toggle preview pane |
| `c` / `C` | Copy resume command / Copy UUID to clipboard |
| `r` | Refresh sessions from disk |
| `?` | Help overlay |
| `Esc` / `q` | Clear filter / Back / Quit |

## Acknowledgments

Inspired by [dpavlin/agy-explore](https://github.com/dpavlin/agy-explore), whose CLI flags and `agyp` multi-profile conventions `agy-sessions` remains compatible with.
