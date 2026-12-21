# agy-sessions

Fast, scrollable interactive TUI & CLI explorer for Antigravity (`agy`) conversation sessions — inspired by `agy-explore`, built from scratch with zero mandatory third-party dependencies.

![agy-sessions interactive TUI](assets/screenshot.png)

<details>
<summary>Scrollable Transcript Viewer (press <code>v</code> or <code>Tab</code>)</summary>

![agy-sessions transcript viewer](assets/transcript.png)

</details>

## Highlights

- **Scrollable interactive TUI** (split session list + live preview pane, mouse wheel support, responsive narrow/wide layouts, scrollbar indicator).
- **Clean sentence & title truncation**: pulls auto-generated summaries/titles from `conversation_summaries.db` and `annotations/`, wraps and caps long prompts with word-boundary `…` truncation (display-width-aware for Unicode/CJK/emojis).
- **Direct resume on `Enter`**: exits cleanly into the session's workspace and runs `agy --conversation <id>` (or `agyp` for profiles).
- **Scrollable Transcript Viewer (`v` / `Tab`)**: jump between user prompts (`n`/`N`), search inside transcripts (`/`), toggle thoughts (`t`) and tools (`o`), expand/collapse long tool outputs (`e`).
- **Artifacts Inspector (`f`)**: browse and read generated brain files (`implementation_plan.md`, `walkthrough.md`, etc.) right inside the TUI.
- **Instant startup (~30ms)**: indexes directly from `conversation_summaries.db` + `cache/conversation_metadata.json` + disk metadata cache instead of eagerly reading every multi-MB `transcript_full.jsonl`.
- **Subagent filtering**: hides noisy child/internal subagent sessions by default (toggle with `i`), showing `(+N)` badges on parent sessions.
- **Flexible folder scoping**: pass any folder (`agy-sessions ~/repos/foo`), include subfolders (`-r`), or cycle Exact → Subfolders → All with `w`.
- **FTS5-accelerated deep search (`F` / `--grep`)**: uses Antigravity's built-in SQLite `conversations_fts` index for fast full-text transcript search.
- **Short UUID prefix lookup**: run `agy-sessions 2e2b5b72` instead of pasting the full 36-char UUID.
- **Script-friendly non-interactive modes**: auto-switches to a width-aware compact table when piped, plus `--plain`, `--json`, `-v/-vv`, `--limit`, `--max-len`, and full `agy-explore` flag compatibility.

## Installation

Clone the repository and install with `uv`:

```bash
git clone https://github.com/orestis-z/agy-sessions.git
uv tool install -e ./agy-sessions
```

Or add lightweight shell functions to `~/.zshrc` (invokes `python3` directly with zero dependencies):

```zsh
agy-sessions() {
  PYTHONPATH="$HOME/repos/agy-sessions${PYTHONPATH:+:$PYTHONPATH}" python3 -m agy_sessions "$@"
}
agy-explore() { agy-sessions "$@"; }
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
| `/` | Live instant filter (title, prompt, path, UUID) |
| `F` | Deep full-text grep across transcripts |
| `w` | Cycle scope: Exact folder → Subfolders → All |
| `s` | Cycle sort: Recent / Steps / Duration / Size / Title |
| `i` | Toggle hidden subagent & internal sessions |
| `p` | Toggle preview pane |
| `c` / `C` | Copy resume command / Copy UUID to clipboard |
| `r` | Refresh sessions from disk |
| `?` | Help overlay |
| `Esc` / `q` | Clear filter / Back / Quit |
