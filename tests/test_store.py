"""Integration tests for store discovery, scope filtering, caching, FTS5 grep, and TUI state."""

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agy_sessions.store import (
    TranscriptCache,
    deep_grep_sessions,
    discover_sessions,
    enrich_session,
    filter_sessions_by_scope,
    filter_sessions_instant,
    sort_sessions,
)
from agy_sessions.tui import BrowserState, TranscriptDocument


def _build_fixture_store(root: Path) -> dict[str, Path]:
    """Create a realistic mock ~/.gemini/antigravity-cli store with SQLite + FTS5 + transcripts."""
    ws_root = root / "repos"
    ws_app = ws_root / "my-app"
    ws_sub = ws_app / "packages" / "web"
    ws_other = ws_root / "other-proj"
    for p in (ws_app, ws_sub, ws_other):
        p.mkdir(parents=True, exist_ok=True)

    gdir = root / "antigravity-cli"
    (gdir / "brain").mkdir(parents=True)
    (gdir / "conversations").mkdir(parents=True)
    (gdir / "cache").mkdir(parents=True)
    (gdir / "annotations").mkdir(parents=True)

    # Create conversation_summaries.db with FTS5 table matching real agy schema
    sdb = gdir / "conversation_summaries.db"
    con = sqlite3.connect(sdb)
    con.execute(
        """
        CREATE TABLE conversation_summaries (
            conversation_id text PRIMARY KEY,
            title text NOT NULL DEFAULT '',
            preview text NOT NULL DEFAULT '',
            step_count integer NOT NULL DEFAULT 0,
            last_modified_time datetime NOT NULL,
            workspace_uris text NOT NULL,
            status text NOT NULL DEFAULT '',
            parent_conversation_id text NOT NULL DEFAULT '',
            nesting_depth integer NOT NULL DEFAULT 0,
            not_fully_idle numeric NOT NULL DEFAULT false
        )
        """
    )
    con.execute(
        """
        CREATE VIRTUAL TABLE conversations_fts USING fts5(
            conversation_id UNINDEXED,
            title,
            workspace,
            user_body,
            agent_body
        )
        """
    )

    sessions_spec = [
        (
            "11111111-aaaa-bbbb-cccc-000000000001",
            "",
            "Fix Stripe webhook idempotency",
            42,
            "2026-12-21 15:00:00+00:00",
            json.dumps([f"file://{ws_app}"]),
            "CASCADE_RUN_STATUS_RUNNING",
            "",
            0,
            1,
        ),
        (
            "22222222-aaaa-bbbb-cccc-000000000002",
            "",
            "Subagent research helper",
            12,
            "2026-12-21 14:55:00+00:00",
            json.dumps([f"file://{ws_app}"]),
            "CASCADE_RUN_STATUS_IDLE",
            "11111111-aaaa-bbbb-cccc-000000000001",
            1,
            0,
        ),
        (
            "33333333-aaaa-bbbb-cccc-000000000003",
            "",
            "Refactor web checkout table",
            85,
            "2026-12-20 10:00:00+00:00",
            json.dumps([f"file://{ws_sub}"]),
            "CASCADE_RUN_STATUS_IDLE",
            "",
            0,
            0,
        ),
        (
            "44444444-aaaa-bbbb-cccc-000000000004",
            "",
            "",
            10,
            "2026-12-19 08:00:00+00:00",
            json.dumps([f"file://{ws_other}"]),
            "CASCADE_RUN_STATUS_IDLE",
            "",
            0,
            0,
        ),
    ]
    con.executemany(
        "INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?)",
        sessions_spec,
    )
    con.execute(
        "INSERT INTO conversations_fts VALUES (?,?,?,?,?)",
        (
            "11111111-aaaa-bbbb-cccc-000000000001",
            "Stripe webhook",
            str(ws_app),
            "Please fix duplicate webhook retries for Stripe invoices",
            "Added idempotency key persistence in database.",
        ),
    )
    con.execute(
        "INSERT INTO conversations_fts VALUES (?,?,?,?,?)",
        (
            "33333333-aaaa-bbbb-cccc-000000000003",
            "Checkout table",
            str(ws_sub),
            "Make the checkout table scrollable",
            "Updated layout components.",
        ),
    )
    con.commit()
    con.close()

    # Annotation custom title + pinned on session 1
    (gdir / "annotations" / "11111111-aaaa-bbbb-cccc-000000000001.pbtxt").write_text(
        'title: "Stripe Webhook Fix"\npinned: true\ntags: "billing"\n',
        encoding="utf-8",
    )

    # Write metadata cache marking session 2 internal
    (gdir / "cache" / "conversation_metadata.json").write_text(
        json.dumps(
            {
                "conversations": {
                    "22222222-aaaa-bbbb-cccc-000000000002": {
                        "is_internal": True,
                        "last_modified_time": "2026-12-21T14:55:00Z",
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    # Create transcripts + brain artifacts
    def write_transcript(cid: str, steps: list[dict], artifact_text: str | None = None):
        logs_dir = gdir / "brain" / cid / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        lines = "\n".join(json.dumps(s) for s in steps) + "\n"
        (logs_dir / "transcript.jsonl").write_text(lines, encoding="utf-8")
        (logs_dir / "transcript_full.jsonl").write_text(lines, encoding="utf-8")
        if artifact_text is not None:
            (gdir / "brain" / cid / "plan.md").write_text(artifact_text, encoding="utf-8")

    write_transcript(
        "11111111-aaaa-bbbb-cccc-000000000001",
        [
            {
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-21T14:50:00Z",
                "content": "<USER_REQUEST>\nPlease fix duplicate webhook retries for Stripe invoices.\n</USER_REQUEST>",
            },
            {
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-21T14:52:00Z",
                "model": "gemini-4-neon-xhigh",
                "input_tokens": 12000,
                "output_tokens": 900,
                "cache_read_tokens": 5000,
                "thinking": "Inspecting webhook handler first.",
                "content": "Added idempotency key persistence in database.",
                "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest"}}],
            },
            {
                "source": "MODEL",
                "type": "GENERIC",
                "created_at": "2026-12-21T14:53:00Z",
                "exit_code": 0,
                "content": "\n".join(f"test line {i}" for i in range(25)),
            },
            {
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-21T15:00:00Z",
                "content": "<USER_REQUEST>\nLooks awesome, ship it!\n</USER_REQUEST>",
            },
        ],
        artifact_text="# Implementation Plan\n\nPersist idempotency keys.\n",
    )
    write_transcript(
        "22222222-aaaa-bbbb-cccc-000000000002",
        [
            {
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-21T14:51:00Z",
                "content": "Search Stripe SDK docs",
            }
        ],
    )
    write_transcript(
        "33333333-aaaa-bbbb-cccc-000000000003",
        [
            {
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-20T09:00:00Z",
                "content": "Make the checkout table scrollable",
            },
            {
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-20T10:00:00Z",
                "content": "Updated layout components.",
            },
        ],
    )
    write_transcript(
        "44444444-aaaa-bbbb-cccc-000000000004",
        [
            {
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-19T08:00:00Z",
                "content": "Untitled session first prompt fallback",
            }
        ],
    )

    return {
        "gdir": gdir,
        "ws_root": ws_root,
        "ws_app": ws_app,
        "ws_sub": ws_sub,
        "ws_other": ws_other,
    }


class TestStoreAndBrowserState(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = _build_fixture_store(Path(self.tmp.name))
        self.env_patch = mock.patch.dict(os.environ, {"AGY_BASE_DIR": str(self.paths["gdir"])})
        self.env_patch.start()
        self.cache = TranscriptCache(Path(self.tmp.name) / "cache.json")

    def tearDown(self):
        self.env_patch.stop()
        self.tmp.cleanup()

    def test_discovery_metadata_subagent_linking_and_scopes(self):
        sessions = discover_sessions()
        self.assertEqual(len(sessions), 4)
        by_id = {s.uuid: s for s in sessions}

        s1 = by_id["11111111-aaaa-bbbb-cccc-000000000001"]
        self.assertEqual(s1.display_title, "Stripe Webhook Fix")
        self.assertTrue(s1.is_running)
        self.assertTrue(s1.pinned)
        self.assertEqual(s1.tags, ["billing"])
        self.assertEqual(s1.child_ids, ["22222222-aaaa-bbbb-cccc-000000000002"])

        s2 = by_id["22222222-aaaa-bbbb-cccc-000000000002"]
        self.assertTrue(s2.is_subagent)

        # Exact scope on ws_app excludes subagent and subfolder
        exact = filter_sessions_by_scope(sessions, str(self.paths["ws_app"]), scope="exact", include_subagents=False)
        self.assertEqual([s.uuid for s in exact], ["11111111-aaaa-bbbb-cccc-000000000001"])

        # Recursive scope on ws_app includes ws_sub
        rec = filter_sessions_by_scope(sessions, str(self.paths["ws_app"]), scope="recursive", include_subagents=False)
        self.assertEqual(
            {s.uuid for s in rec},
            {
                "11111111-aaaa-bbbb-cccc-000000000001",
                "33333333-aaaa-bbbb-cccc-000000000003",
            },
        )

        # Exact scope with subagents included shows s2 too
        with_sub = filter_sessions_by_scope(sessions, str(self.paths["ws_app"]), scope="exact", include_subagents=True)
        self.assertEqual(len(with_sub), 2)

    def test_enrichment_and_cache_roundtrip(self):
        sessions = discover_sessions()
        s1 = next(s for s in sessions if s.uuid.startswith("11111111"))
        enrich_session(s1, cache=self.cache, load_brain_files=True)
        self.assertEqual(len(s1.user_prompts), 2)
        self.assertEqual(s1.duration_str, "10m 0s")
        self.assertEqual(s1.models, ["gemini-4-neon-xhigh"])
        self.assertEqual(s1.input_tokens, 12000)
        self.assertEqual(s1.output_tokens, 900)
        self.assertEqual(s1.tool_calls, 1)
        self.assertEqual([f.path for f in s1.brain_files], ["plan.md"])
        self.assertIn("Persist idempotency keys", s1.brain_files[0].read_content() or "")

        self.cache.save()
        reloaded = TranscriptCache(self.cache.path)
        s1_fresh = next(s for s in discover_sessions() if s.uuid.startswith("11111111"))
        enrich_session(s1_fresh, cache=reloaded, load_brain_files=False)
        self.assertEqual(s1_fresh.models, ["gemini-4-neon-xhigh"])
        self.assertEqual(len(s1_fresh.user_prompts), 2)

    def test_fts5_deep_grep_and_instant_filter(self):
        sessions = discover_sessions()
        all_non_sub = filter_sessions_by_scope(sessions, str(self.paths["ws_root"]), scope="all")

        inst = filter_sessions_instant(all_non_sub, "webhook billing")
        self.assertEqual([s.uuid for s in inst], ["11111111-aaaa-bbbb-cccc-000000000001"])

        # Instant filter also searches full conversation text via FTS5 + cross-field (folder + body)
        fts_only = filter_sessions_instant(all_non_sub, "persistence")
        self.assertEqual([s.uuid for s in fts_only], ["11111111-aaaa-bbbb-cccc-000000000001"])

        cross_field = filter_sessions_instant(all_non_sub, "my-app persistence")
        self.assertEqual([s.uuid for s in cross_field], ["11111111-aaaa-bbbb-cccc-000000000001"])

        grepped = deep_grep_sessions(all_non_sub, ["idempotency", "Stripe"], cache=self.cache)
        self.assertEqual([s.uuid for s in grepped], ["11111111-aaaa-bbbb-cccc-000000000001"])
        self.assertGreaterEqual(grepped[0].total_matches, 2)
        self.assertTrue(len(grepped[0].matched_snippets) >= 2)

        # Deep grep with search_all=True finds tool output and labels it "Tool Output" (not "Thought")
        tool_grep = deep_grep_sessions(all_non_sub, ["line", "12"], search_all=True, cache=self.cache)
        self.assertEqual([s.uuid for s in tool_grep], ["11111111-aaaa-bbbb-cccc-000000000001"])
        self.assertTrue(any(sn["desc"] == "Tool Output" for sn in tool_grep[0].matched_snippets))

        # Sorting by steps puts 85-step session first
        by_steps = sort_sessions(all_non_sub, sort_by="steps")
        self.assertEqual(by_steps[0].uuid, "33333333-aaaa-bbbb-cccc-000000000003")

    def test_browser_state_navigation_and_transcript_doc(self):
        sessions = discover_sessions()
        st = BrowserState(sessions, str(self.paths["ws_app"]), initial_scope="exact", cache=self.cache)
        self.assertEqual(len(st.visible_sessions), 1)
        self.assertEqual(st.hidden_subagent_count(), 1)

        self.assertEqual(st.cycle_scope(), "recursive")
        self.assertEqual(len(st.visible_sessions), 2)
        self.assertEqual(st.cycle_scope(), "all")
        self.assertEqual(len(st.visible_sessions), 3)

        st.move(2, viewport_height=2)
        self.assertEqual(st.selected_idx, 2)
        self.assertEqual(st.scroll_offset, 1)

        st.toggle_subagents()
        self.assertEqual(len(st.visible_sessions), 4)

        # TranscriptDocument compact vs expanded tool outputs + search
        s1 = next(s for s in sessions if s.uuid.startswith("11111111"))
        doc = TranscriptDocument(s1.transcript_full_path, title=s1.display_title)
        doc.rebuild(70)
        self.assertEqual(len(doc.user_turn_lines), 2)
        compact_count = len(doc.lines)
        self.assertTrue(any("more lines" in ln.text for ln in doc.lines))

        doc.expand_tools = True
        doc.rebuild(70)
        self.assertGreater(len(doc.lines), compact_count)

        doc.search_query = "idempotency"
        doc.rebuild(70)
        self.assertGreaterEqual(len(doc.match_lines), 1)

    def test_tui_filter_allows_arrow_navigation_without_enter(self):
        import curses
        from agy_sessions.tui import AgyTUI

        sessions = discover_sessions()
        st = BrowserState(sessions, str(self.paths["ws_root"]), initial_scope="all", cache=self.cache)
        tui = AgyTUI(state=st, use_color=False)
        tui._handle_list_key("/", 24)
        self.assertEqual(tui.input_mode, "filter")

        # Type a filter matching multiple sessions ("e" matches all 3) and navigate with Down/Up directly
        tui._handle_input_key("e")
        self.assertGreaterEqual(len(st.visible_sessions), 2)
        self.assertEqual(st.selected_idx, 0)

        tui._handle_input_key(curses.KEY_DOWN)
        self.assertEqual(st.selected_idx, 1)
        self.assertEqual(tui.input_mode, "filter")  # Still in search bar so user can keep refining

        tui._handle_input_key(curses.KEY_UP)
        self.assertEqual(st.selected_idx, 0)

        # Tab opens transcript directly from live search
        tui._handle_input_key("\t")
        self.assertIsNone(tui.input_mode)
        self.assertEqual(tui.mode, "transcript")


if __name__ == "__main__":
    unittest.main()
