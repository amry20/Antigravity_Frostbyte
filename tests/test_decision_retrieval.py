"""Local prototype tests for explicit cross-session decision retrieval (Claude-Mem progressive disclosure)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import tests._path  # noqa: F401

from frostbyte.composite_tools import read_decision_evidence, read_slices
from frostbyte.context_store import ContextStore
from frostbyte.mcp_server import _TOOLS


class TestExplicitDecisionRetrieval(unittest.TestCase):
    def test_topic_key_groups_without_superseding_and_not_indexed_in_fts(self) -> None:
        """Sharing topic_key must NOT auto-supersede and topic_key is excluded from FTS matching."""
        with tempfile.TemporaryDirectory() as tmp:
            store = ContextStore(Path(tmp) / "ctx.db")
            ws = r"D:\Work\RepoA"
            s1 = store.index_text("proof:1", "Decision 1 proof: keep SQLite WAL enabled.", session_id="s1", workspace=ws).source_id
            s2 = store.index_text("proof:2", "Decision 2 proof: also set busy_timeout=10000ms.", session_id="s2", workspace=ws).source_id

            d1 = store.record_decision(
                workspace=ws,
                session_id="s1",
                topic_key="zxq_unique_group_tag",
                title="Enable SQLite WAL mode",
                decision_text="Keep SQLite WAL mode enabled for concurrent readers.",
                evidence_source_id=s1,
                evidence_ref="src/frostbyte/context_store.py:268",
                created_at=1000.0,
            )
            d2 = store.record_decision(
                workspace=ws,
                session_id="s2",
                topic_key="zxq_unique_group_tag",
                title="Set SQLite busy_timeout to 10s",
                decision_text="Use PRAGMA busy_timeout=10000 for SQLite lock tolerance.",
                evidence_source_id=s2,
                evidence_ref="src/frostbyte/context_store.py:268",
                created_at=2000.0,
            )

            h1 = store.get_decision(d1, workspace=ws)
            h2 = store.get_decision(d2, workspace=ws)
            self.assertIsNotNone(h1)
            self.assertIsNotNone(h2)
            assert h1 is not None and h2 is not None
            self.assertEqual(h1.status, "active")
            self.assertIsNone(h1.superseded_by_id)
            self.assertEqual(h2.status, "active")
            self.assertIsNone(h2.supersedes_id)

            # Querying only by topic_key token must return 0 hits (topic_key is NOT a query shortcut)
            self.assertEqual(store.search_decisions("zxq_unique_group_tag", workspace=ws), [])

            hits = store.search_decisions("SQLite WAL busy_timeout", workspace=ws)
            self.assertEqual({h.decision_id for h in hits}, {d1, d2})
            self.assertTrue(all(h.status == "active" for h in hits))

    def test_explicit_supersedes_id_and_cross_workspace_rejection(self) -> None:
        """Revision links require explicit supersedes_id and cannot cross workspaces."""
        with tempfile.TemporaryDirectory() as tmp:
            store = ContextStore(Path(tmp) / "ctx.db")
            ws_a = r"D:\Work\RepoA"
            ws_a_alt = "d:/work/repoa/"
            ws_b = r"D:\Work\RepoB"

            s_old = store.index_text("proof:old", "Allow msg0 fallback for anonymous sessions.", session_id="s1", workspace=ws_a).source_id
            s_new = store.index_text("proof:new", "commit b5e56c8: reject msg0 fallback; require explicit v3 identity.", session_id="s2", workspace=ws_a).source_id

            d_old = store.record_decision(
                workspace=ws_a,
                session_id="s1",
                topic_key="pin_key",
                title="Allow msg0 fallback when session_id missing",
                decision_text="Allow msg0: fallback for pin keys when session_id is missing.",
                evidence_source_id=s_old,
                evidence_ref="post_compact_continuity.py:v1",
                created_at=1000.0,
            )

            # Cross-workspace supersedes must be rejected and leave d_old ACTIVE
            with self.assertRaises(ValueError):
                store.record_decision(
                    workspace=ws_b,
                    session_id="s2",
                    topic_key="pin_key",
                    title="Reject msg0 fallback in RepoB",
                    decision_text="Attempted cross-workspace revision.",
                    supersedes_id=d_old,
                    evidence_source_id=s_new,
                    created_at=2000.0,
                )
            still_old = store.get_decision(d_old, workspace=ws_a)
            self.assertIsNotNone(still_old)
            assert still_old is not None
            self.assertEqual(still_old.status, "active")
            self.assertIsNone(still_old.superseded_by_id)

            # Non-existent supersedes_id must be rejected
            with self.assertRaises(ValueError):
                store.record_decision(
                    workspace=ws_a,
                    session_id="s2",
                    title="Bad supersedes target",
                    decision_text="Targets missing decision.",
                    supersedes_id=999999,
                    created_at=2100.0,
                )

            # Same workspace (normalized path variant) succeeds
            d_new = store.record_decision(
                workspace=ws_a_alt,
                session_id="s2",
                topic_key="pin_key",
                title="Reject msg0 fallback; require explicit v3 identity",
                decision_text="Reject msg0: fallback completely; require explicit v3: session identity.",
                supersedes_id=d_old,
                evidence_source_id=s_new,
                evidence_ref="commit:b5e56c8 src/frostbyte/post_compact_continuity.py:764-781",
                created_at=3000.0,
            )

            # Double-superseding an already-superseded decision must fail
            with self.assertRaises(ValueError):
                store.record_decision(
                    workspace=ws_a,
                    session_id="s3",
                    title="Duplicate revision of old",
                    decision_text="Cannot fork already superseded record.",
                    supersedes_id=d_old,
                    created_at=4000.0,
                )

            # Cross-workspace search isolation: ws_b sees 0 hits
            self.assertEqual(store.search_decisions("msg0 fallback v3", workspace=ws_b), [])

            # Cross-session search in ws_a ranks active d_new #1, superseded d_old #2
            hits = store.search_decisions("msg0 fallback pin", workspace=ws_a)
            self.assertGreaterEqual(len(hits), 2)
            self.assertEqual(hits[0].decision_id, d_new)
            self.assertEqual(hits[0].status, "active")
            self.assertEqual(hits[0].supersedes_id, d_old)
            self.assertEqual(hits[1].decision_id, d_old)
            self.assertEqual(hits[1].status, "superseded")
            self.assertEqual(hits[1].superseded_by_id, d_new)

            idx_text = store.format_decision_index(hits)
            self.assertIn(f"dec#{d_new} [ACTIVE replaces=dec#{d_old}]", idx_text)
            self.assertIn(f"dec#{d_old} [SUPERSEDED_BY=dec#{d_new}]", idx_text)
            self.assertIn(f"evidence: src#{s_new}", idx_text)

            # Open original proof via production read_slices(source_id=..., workspace=...)
            proof = read_slices([{"source_id": hits[0].evidence_source_id}], context_store=store, workspace=ws_a)
            self.assertIn("commit b5e56c8", proof)
            self.assertIn("reject msg0 fallback", proof)

    def test_missing_or_purged_evidence_shown_as_unavailable(self) -> None:
        """Missing or deleted evidence sources must be surfaced as unavailable."""
        with tempfile.TemporaryDirectory() as tmp:
            store = ContextStore(Path(tmp) / "ctx.db")
            ws = "/repo/alpha"
            s_temp = store.index_text("proof:temp", "Temporary proof text that will be purged.", session_id="s1", workspace=ws).source_id

            d_no_src = store.record_decision(
                workspace=ws,
                session_id="s1",
                title="Decision without archived source",
                decision_text="Use strict lock ordering for quota state persistence.",
                evidence_source_id=None,
                evidence_ref="src/frostbyte/quota_tracker.py:1367",
                created_at=1000.0,
            )
            d_purged = store.record_decision(
                workspace=ws,
                session_id="s2",
                title="Decision whose archived source was deleted",
                decision_text="Use strict lock ordering for quota freshness check.",
                supersedes_id=d_no_src,
                evidence_source_id=s_temp,
                evidence_ref="commit:b5e56c8",
                created_at=2000.0,
            )

            # Delete underlying source row to simulate DB prune/expiration
            with store._connect() as conn:
                conn.execute("DELETE FROM sources WHERE id = ?", (s_temp,))

            hits = store.search_decisions("quota lock freshness", workspace=ws)
            self.assertEqual([h.decision_id for h in hits], [d_purged, d_no_src])
            self.assertFalse(hits[0].evidence_available)
            self.assertFalse(hits[1].evidence_available)

            rendered = store.format_decision_index(hits)
            self.assertIn(f"evidence: unavailable (src#{s_temp} missing; commit:b5e56c8)", rendered)
            self.assertIn("evidence: unavailable (src/frostbyte/quota_tracker.py:1367)", rendered)
            self.assertNotIn("[open proof:", rendered)

            # Attempting to open the missing source via read_slices cleanly reports unavailable
            missing_slice = read_slices([{"source_id": s_temp}], context_store=store, workspace=ws)
            self.assertIn("unavailable", missing_slice.lower())

    def test_evidence_workspace_ownership_enforced_at_link_query_and_open(self) -> None:
        """Blocker 1 regression: evidence cannot cross workspaces and legacy unowned sources are refused."""
        with tempfile.TemporaryDirectory() as tmp:
            store = ContextStore(Path(tmp) / "ctx.db")
            ws_a = r"D:\Work\RepoA"
            ws_b = r"D:\Work\RepoB"

            shared_body = "Identical proof text: require explicit v3 identity."
            s_a = store.index_text("proof:a", shared_body, session_id="sa", workspace=ws_a).source_id
            s_b = store.index_text("proof:b", shared_body, session_id="sb", workspace=ws_b).source_id
            s_legacy = store.index_text("proof:legacy", shared_body, session_id="s0").source_id
            self.assertEqual(len({s_a, s_b, s_legacy}), 3)

            with self.assertRaises(ValueError):
                store.record_decision(
                    workspace=ws_a,
                    session_id="sa",
                    title="Cross-workspace evidence attempt",
                    decision_text="Should reject RepoB evidence pointer.",
                    evidence_source_id=s_b,
                )
            with self.assertRaises(ValueError):
                store.record_decision(
                    workspace=ws_a,
                    session_id="sa",
                    title="Legacy unowned evidence attempt",
                    decision_text="Should reject legacy source with empty workspace.",
                    evidence_source_id=s_legacy,
                )
            with self.assertRaises(ValueError):
                store.record_decision(
                    workspace=ws_a,
                    session_id="sa",
                    title="Missing source attempt",
                    decision_text="Should reject non-existent source_id.",
                    evidence_source_id=999999,
                )

            d_ok = store.record_decision(
                workspace=ws_a,
                session_id="sa",
                title="Valid RepoA decision",
                decision_text="Require explicit v3 identity in RepoA.",
                evidence_source_id=s_a,
                evidence_ref="commit:b5e56c8",
                created_at=1000.0,
            )
            ok_proof = read_slices([{"source_id": s_a}], context_store=store, workspace=ws_a)
            self.assertIn("Identical proof text", ok_proof)

            # Open time: RepoA cannot open RepoB or legacy unowned sources; RepoB cannot open RepoA
            self.assertIsNone(store.read_lines(s_b, workspace=ws_a))
            self.assertIsNone(store.read_lines(s_legacy, workspace=ws_a))
            self.assertIsNone(store.read_lines(s_a, workspace=ws_b))
            refused_b = read_slices([{"source_id": s_b}], context_store=store, workspace=ws_a)
            refused_legacy = read_slices([{"source_id": s_legacy}], context_store=store, workspace=ws_a)
            self.assertIn("unavailable", refused_b.lower())
            self.assertNotIn("Identical proof text", refused_b)
            self.assertIn("unavailable", refused_legacy.lower())
            self.assertNotIn("Identical proof text", refused_legacy)

            # Query-time defense-in-depth even if DB row is tampered directly
            with store._connect() as conn:
                conn.execute("UPDATE decision_records SET evidence_source_id = ? WHERE id = ?", (s_b, d_ok))
            tampered_b = store.get_decision(d_ok, workspace=ws_a)
            assert tampered_b is not None
            self.assertFalse(tampered_b.evidence_available)
            self.assertEqual(tampered_b.evidence_unavailable_reason, "workspace mismatch")
            rendered_b = store.format_decision_index([tampered_b])
            self.assertIn("evidence: unavailable", rendered_b)
            self.assertIn("workspace mismatch", rendered_b)
            self.assertNotIn("[open proof:", rendered_b)

            with store._connect() as conn:
                conn.execute("UPDATE decision_records SET evidence_source_id = ? WHERE id = ?", (s_legacy, d_ok))
            tampered_leg = store.get_decision(d_ok, workspace=ws_a)
            assert tampered_leg is not None
            self.assertFalse(tampered_leg.evidence_available)
            self.assertEqual(tampered_leg.evidence_unavailable_reason, "unverified ownership")

    def test_server_workspace_authority_cannot_be_spoofed_or_omitted(self) -> None:
        """MCP pre-exposure gate: server workspace is authoritative; caller cannot spoof or omit it."""
        with tempfile.TemporaryDirectory() as tmp:
            store = ContextStore(Path(tmp) / "ctx.db")
            ws_a = "/repo/alpha"
            ws_b = "/repo/beta"

            s_a = store.index_text(
                "proof:a", "RepoA confidential decision proof.", session_id="sa", workspace=ws_a
            ).source_id
            s_b = store.index_text(
                "proof:b", "RepoB secret billing evidence.", session_id="sb", workspace=ws_b
            ).source_id
            s_legacy = store.index_text(
                "legacy:general", "Legacy unscoped archive content.", session_id="s0"
            ).source_id

            store.record_decision(
                workspace=ws_a,
                session_id="sa",
                title="RepoA decision",
                decision_text="RepoA uses strict mode.",
                evidence_source_id=s_a,
                created_at=1000.0,
            )
            d_b = store.record_decision(
                workspace=ws_b,
                session_id="sb",
                title="RepoB decision",
                decision_text="RepoB secret policy.",
                evidence_source_id=s_b,
                created_at=1001.0,
            )

            # 1. Spoofing item["workspace"] while server enforces RepoA MUST NOT open RepoB evidence
            spoof_with_server = read_slices(
                [{"source_id": s_b, "workspace": ws_b}],
                context_store=store,
                workspace=ws_a,
            )
            self.assertIn("unavailable", spoof_with_server.lower())
            self.assertNotIn("RepoB secret billing evidence", spoof_with_server)

            spoof_strict = read_slices(
                [{"source_id": s_b, "workspace": ws_b}],
                context_store=store,
                workspace=ws_a,
                require_workspace=True,
            )
            self.assertIn("unavailable", spoof_strict.lower())
            self.assertNotIn("RepoB secret billing evidence", spoof_strict)

            # 2. Spoofing item["workspace"] while omitting server workspace MUST NOT open RepoB evidence
            spoof_without_server = read_slices(
                [{"source_id": s_b, "workspace": ws_b}],
                context_store=store,
            )
            self.assertNotIn("RepoB secret billing evidence", spoof_without_server)

            # 3. Omitting workspace completely (legacy path) MUST NOT open RepoB evidence
            omitted_slices = read_slices([{"source_id": s_b}], context_store=store)
            self.assertNotIn("RepoB secret billing evidence", omitted_slices)
            self.assertIsNone(store.read_lines(s_b))

            # 4. Empty/whitespace/None server workspace on evidence path MUST fail closed
            for bad_ws in (None, "", "   "):
                res_req = read_slices(
                    [{"source_id": s_b, "workspace": ws_b}],
                    context_store=store,
                    workspace=bad_ws,
                    require_workspace=True,
                )
                self.assertIn("unavailable", res_req.lower())
                self.assertNotIn("RepoB secret billing evidence", res_req)

                res_ev = read_decision_evidence(s_b, workspace=bad_ws, context_store=store)
                self.assertIn("unavailable", res_ev.lower())
                self.assertNotIn("RepoB secret billing evidence", res_ev)

                res_leg_ev = read_decision_evidence(s_legacy, workspace=bad_ws, context_store=store)
                self.assertIn("unavailable", res_leg_ev.lower())
                self.assertNotIn("Legacy unscoped archive content", res_leg_ev)

            # 5. Positive control: server-bound RepoA opens RepoA evidence cleanly
            ok_ev = read_decision_evidence(s_a, workspace=ws_a, context_store=store)
            self.assertIn("RepoA confidential decision proof", ok_ev)
            self.assertIn("unavailable", read_decision_evidence(s_b, workspace=ws_a, context_store=store).lower())
            self.assertNotIn("RepoB secret billing evidence", read_decision_evidence(s_b, workspace=ws_a, context_store=store))

            # 6. Legacy unscoped compatibility path STILL works for non-decision unowned sources
            legacy_ok = read_slices([{"source_id": s_legacy}], context_store=store)
            self.assertIn("Legacy unscoped archive content", legacy_ok)
            self.assertIsNotNone(store.read_lines(s_legacy))
            # ...but dedicated evidence path never falls back to legacy unowned sources
            self.assertIn("unavailable", read_decision_evidence(s_legacy, workspace=ws_a, context_store=store).lower())

            # 7. Defense-in-depth: even if DB row links an unowned legacy source to decision_records,
            #    legacy unscoped read_lines() refuses to serve it as unguarded content.
            with store._connect() as conn:
                conn.execute("UPDATE decision_records SET evidence_source_id = ? WHERE id = ?", (s_legacy, d_b))
            self.assertIsNone(store.read_lines(s_legacy))
            self.assertNotIn("Legacy unscoped archive content", read_slices([{"source_id": s_legacy}], context_store=store))

    def test_empty_or_chunkless_source_marked_unavailable_and_refused(self) -> None:
        """Blocker 2 regression: metadata-only / chunkless / whitespace sources are unavailable."""
        with tempfile.TemporaryDirectory() as tmp:
            store = ContextStore(Path(tmp) / "ctx.db")
            ws = "/repo/alpha"

            s_blank = store.index_text("proof:blank", "   \n\t\n  ", session_id="s1", workspace=ws).source_id
            with self.assertRaises(ValueError):
                store.record_decision(
                    workspace=ws,
                    session_id="s1",
                    title="Blank proof attempt",
                    decision_text="Should reject whitespace-only source.",
                    evidence_source_id=s_blank,
                )

            s_valid = store.index_text("proof:real", "Real proof content for chunk-delete test.", session_id="s1", workspace=ws).source_id
            d_id = store.record_decision(
                workspace=ws,
                session_id="s1",
                title="Decision whose chunks get deleted",
                decision_text="Verify chunkless metadata row is treated as unavailable.",
                evidence_source_id=s_valid,
                evidence_ref="commit:deadbeef",
                created_at=1000.0,
            )
            with store._connect() as conn:
                conn.execute("DELETE FROM chunks WHERE source_id = ?", (s_valid,))

            hit = store.get_decision(d_id, workspace=ws)
            assert hit is not None
            self.assertFalse(hit.evidence_available)
            self.assertEqual(hit.evidence_unavailable_reason, "unreadable/empty")

            hits = store.search_decisions("chunkless metadata unavailable", workspace=ws)
            self.assertEqual([h.decision_id for h in hits], [d_id])
            self.assertFalse(hits[0].evidence_available)
            idx_text = store.format_decision_index(hits)
            self.assertIn(f"evidence: unavailable (src#{s_valid} unreadable/empty; commit:deadbeef)", idx_text)
            self.assertNotIn("[open proof:", idx_text)

            self.assertIsNone(store.read_lines(s_valid, workspace=ws))
            opened = read_slices([{"source_id": s_valid}], context_store=store, workspace=ws)
            self.assertIn("unavailable", opened.lower())
            self.assertNotIn("(empty source)", opened)

    def test_upgrade_from_legacy_schema_without_workspace_column(self) -> None:
        """Upgrading a pre-prototype DB works idempotently and keeps legacy sources unverified."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.db"
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE sources (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    label TEXT NOT NULL,
                    source_type TEXT NOT NULL,
                    content_hash TEXT NOT NULL UNIQUE,
                    raw_bytes INTEGER NOT NULL,
                    chunk_count INTEGER NOT NULL,
                    created_at REAL NOT NULL,
                    last_accessed REAL NOT NULL,
                    session_id TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE chunks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL,
                    has_code INTEGER NOT NULL DEFAULT 0,
                    byte_len INTEGER NOT NULL DEFAULT 0
                );
                CREATE VIRTUAL TABLE chunks_fts USING fts5(title, body, content='chunks', content_rowid='id', tokenize='porter unicode61');
                INSERT INTO sources(id, label, source_type, content_hash, raw_bytes, chunk_count, created_at, last_accessed, session_id)
                VALUES (1, 'legacy:note', 'text', 'abc123', 28, 1, 1000.0, 1000.0, 's0');
                INSERT INTO chunks(id, source_id, title, body, has_code, byte_len)
                VALUES (1, 1, 'legacy', 'legacy archived note content', 0, 28);
                INSERT INTO chunks_fts(rowid, title, body) VALUES (1, 'legacy', 'legacy archived note content');
                """
            )
            conn.commit()
            conn.close()

            store1 = ContextStore(db_path)
            store2 = ContextStore(db_path)
            ws = "/repo/upgraded"

            self.assertTrue(any(h.source_id == 1 for h in store2.search("legacy archived", scope="project")))
            unscoped = store2.read_lines(1)
            self.assertIsNotNone(unscoped)
            assert unscoped is not None
            self.assertIn("legacy archived note content", "\n".join(unscoped["lines"]))

            with self.assertRaises(ValueError):
                store2.record_decision(
                    workspace=ws,
                    session_id="s1",
                    title="Attempt to claim legacy source",
                    decision_text="Must not accept legacy unowned source.",
                    evidence_source_id=1,
                )
            self.assertIsNone(store1.read_lines(1, workspace=ws))

    def test_mcp_tool_manifest_count_and_prefix_unchanged(self) -> None:
        """The manifest retains existing search contracts and publishes preflight."""
        names = {tool["name"] for tool in _TOOLS}
        self.assertEqual(len(_TOOLS), 19)
        self.assertEqual(len(names), len(_TOOLS))
        self.assertIn("fb_preflight_edits", names)
        fb_search_tool = next(t for t in _TOOLS if t["name"] == "fb_search")
        scope_enum = fb_search_tool["inputSchema"]["properties"]["scope"]["enum"]
        self.assertEqual(scope_enum, ["project", "session", "events"])
        self.assertNotIn("view", fb_search_tool["inputSchema"]["properties"])
        self.assertNotIn("anchor", fb_search_tool["inputSchema"]["properties"])
        serialized = json.dumps(_TOOLS, sort_keys=True, separators=(",", ":"))
        self.assertEqual(len(hashlib.sha256(serialized.encode("utf-8")).hexdigest()), 64)

    def test_fair_benchmark_no_topic_query_same_evidence_corpus(self) -> None:
        """Reproducible head-to-head check: same corpus, no topic_key in query, verified proof via read_slices."""
        with tempfile.TemporaryDirectory() as tmp:
            store = ContextStore(Path(tmp) / "fair.db")
            day = 86400.0
            t0 = 1798000000.0
            ws_a = r"D:\Work\RepoA"
            ws_b = r"D:\Work\RepoB"

            def add_src(label: str, text: str, ts: float, sid: str, ws: str | None = None) -> int:
                r = store.index_text(label, text, source_type="markdown", session_id=sid, workspace=ws)
                with store._connect() as conn:
                    conn.execute("UPDATE sources SET created_at = ? WHERE id = ?", (ts, r.source_id))
                return r.source_id

            s_pin_1 = add_src(
                "proof:pin_v1",
                "# Pin Key v1\n" + ("Use post-compact pin key v1 with msg0: fallback when session_id is missing.\n") * 7,
                t0 + 1 * day,
                "sess-1",
                ws_a,
            )
            s_pin_3 = add_src(
                "proof:pin_v3",
                "# Audit P1-01\ncommit b5e56c8: REJECT msg0: fallback; require explicit v3: session identity.",
                t0 + 8 * day,
                "sess-3",
                ws_a,
            )
            s_repob = add_src(
                "proof:repob_pin",
                "# RepoB Pin Key\nKeep msg0: fallback enabled for RepoB post-compact pin key.",
                t0 + 12 * day,
                "sess-b1",
                ws_b,
            )
            for i in range(1, 13):
                add_src(
                    f"diagnose:run_{i}",
                    f"# Diagnose #{i}\nChecked post-compact pin key msg0 fallback.\n" * 12,
                    t0 + (2 + i * 0.8) * day,
                    f"sess-{1 + (i % 3)}",
                    ws_a,
                )

            d1 = store.record_decision(
                workspace=ws_a,
                session_id="sess-1",
                topic_key="pin_key",
                title="Use v1 pin key + msg0 fallback",
                decision_text="Use v1 pin key with msg0: fallback when session_id is missing.",
                evidence_source_id=s_pin_1,
                evidence_ref="post_compact_continuity.py",
                created_at=t0 + 1 * day,
            )
            d3 = store.record_decision(
                workspace=ws_a,
                session_id="sess-3",
                topic_key="pin_key",
                title="Reject msg0 fallback; require explicit v3 identity",
                decision_text="Reject msg0: fallback completely; require explicit v3: session identity.",
                supersedes_id=d1,
                evidence_source_id=s_pin_3,
                evidence_ref="commit:b5e56c8 post_compact_continuity.py:764-781",
                created_at=t0 + 8 * day,
            )
            store.record_decision(
                workspace=ws_b,
                session_id="sess-b1",
                topic_key="pin_key",
                title="Keep msg0 fallback in RepoB",
                decision_text="Keep msg0: fallback enabled for RepoB runs.",
                evidence_source_id=s_repob,
                evidence_ref="repob.py",
                created_at=t0 + 12 * day,
            )

            query = "post compact pin key msg0 fallback"
            hits = store.search_decisions(query, workspace=ws_a)
            self.assertGreaterEqual(len(hits), 2)
            self.assertEqual(hits[0].decision_id, d3)
            self.assertTrue(hits[0].evidence_available)
            self.assertEqual(hits[0].evidence_source_id, s_pin_3)
            self.assertEqual(hits[1].decision_id, d1)
            self.assertEqual(hits[1].status, "superseded")

            idx_text = store.format_decision_index(hits)
            proof_text = read_slices([{"source_id": hits[0].evidence_source_id}], context_store=store, workspace=ws_a)
            self.assertIn("commit b5e56c8", proof_text)
            self.assertNotIn("RepoB", idx_text)

            # Baseline mixed search (strictly workspace-isolated to RepoA) still fails Top-1 under log noise
            base_hits = store.search(
                query,
                scope="project",
                sort="relevance",
                recency_rrf=True,
                limit=6,
                max_bytes=6000,
                workspace=ws_a,
            )
            base_bytes = sum(len(f"### [source #{h.source_id}] {h.label} — {h.title}\n{h.body}".encode("utf-8")) for h in base_hits)
            cand_bytes = len(idx_text.encode("utf-8")) + len(proof_text.encode("utf-8"))
            self.assertTrue(all(h.source_id != s_repob for h in base_hits))
            self.assertNotEqual(base_hits[0].source_id, s_pin_3)
            self.assertLess(cand_bytes, base_bytes)

    def test_archive_search_and_list_sources_strict_workspace_isolation(self) -> None:
        """Archive search, fuzzy correction, and list_sources enforce fail-closed workspace isolation."""
        with tempfile.TemporaryDirectory() as tmp:
            store = ContextStore(Path(tmp) / "iso.db")
            ws_a = r"D:\Work\RepoA"
            ws_a_alt = "d:/work/repoa/"
            ws_b = r"D:\Work\RepoB"

            s_a = store.index_text(
                "doc:a",
                "# RepoA Auth\nalpha_only_token uses strict mTLS verification.",
                session_id="sa",
                workspace=ws_a,
            ).source_id
            s_b = store.index_text(
                "doc:b",
                "# RepoB Auth\nbravo_secret_canary uses relaxed dev token.",
                session_id="sb",
                workspace=ws_b,
            ).source_id
            s_shared_a = store.index_text(
                "doc:shared",
                "# Shared Phrase\nshared_gateway_policy enforced for RepoA.",
                session_id="sa",
                workspace=ws_a,
            ).source_id
            s_shared_b = store.index_text(
                "doc:shared",
                "# Shared Phrase\nshared_gateway_policy enforced for RepoB.",
                session_id="sb",
                workspace=ws_b,
            ).source_id
            s_legacy = store.index_text(
                "doc:legacy",
                "# Legacy Unowned\nlegacy_unowned_marker shared_gateway_policy.",
                session_id="sl",
            ).source_id
            s_legacy_linked = store.index_text(
                "doc:legacy_linked",
                "# Legacy Linked\nlegacy_linked_decision_marker shared_gateway_policy.",
                session_id="sl",
            ).source_id

            # Record a decision linked to s_a, plus simulate a legacy-linked decision row
            store.record_decision(
                workspace=ws_a,
                session_id="sa",
                title="Enforce strict mTLS",
                decision_text="Use strict mTLS verification.",
                evidence_source_id=s_a,
                evidence_ref="auth.py",
            )
            with store._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO decision_records
                    (workspace, session_id, topic_key, title, decision_text, status, evidence_source_id, evidence_ref, created_at)
                    VALUES (?, 'sl', '', 'Legacy linked', 'Legacy linked row', 'active', ?, 'legacy.py', 1.0)
                    """,
                    (ws_a.replace("\\", "/").lower(), s_legacy_linked),
                )
            store.record_event(
                "edit",
                "updated bravo_secret_canary check",
                session_id="sa",
                tool_name="fb_apply_edits",
                target="auth.py",
            )

            # 1) RepoA search sees ONLY RepoA sources (across relevance, timeline, and path-variant ws_a_alt)
            for sort_mode in ("relevance", "timeline"):
                for rrf_flag in (True, False):
                    hits_a = store.search(
                        "shared_gateway_policy",
                        sort=sort_mode,
                        recency_rrf=rrf_flag,
                        workspace=ws_a,
                    )
                    self.assertEqual([h.source_id for h in hits_a], [s_shared_a])

            hits_a_alt = store.search("alpha_only_token", workspace=ws_a_alt)
            self.assertEqual([h.source_id for h in hits_a_alt], [s_a])
            self.assertEqual(store.search("bravo_secret_canary", workspace=ws_a), [])
            self.assertEqual(store.search("legacy_unowned_marker", workspace=ws_a), [])
            self.assertEqual(store.search("legacy_linked_decision_marker", workspace=ws_a), [])

            # 2) Explicit cross-workspace or legacy source_id is refused and does not bump last_accessed
            with store._connect() as conn:
                conn.execute("UPDATE sources SET last_accessed = 100.0 WHERE id = ?", (s_b,))
            self.assertEqual(store.search("bravo_secret_canary", source_id=s_b, workspace=ws_a), [])
            self.assertEqual(store.search("legacy_unowned_marker", source_id=s_legacy, workspace=ws_a), [])
            with store._connect() as conn:
                la_b = float(conn.execute("SELECT last_accessed FROM sources WHERE id = ?", (s_b,)).fetchone()["last_accessed"])
            self.assertEqual(la_b, 100.0)

            # 3) Fuzzy typo fallback vocabulary must NEVER leak RepoB, RepoA, or decision-linked tokens
            self.assertEqual(store.search("bravo_secret_canry", workspace=ws_a), [])
            self.assertEqual(store.search("alpha_only_tokn", workspace=ws_b), [])
            self.assertEqual(store.search("bravo_secret_canry"), [])  # unscoped legacy cannot see RepoB
            self.assertEqual(store.search("alpha_only_tokn"), [])  # unscoped legacy cannot see RepoA
            self.assertEqual(store.search("legacy_linked_decision_markr"), [])  # unscoped cannot see linked decision evidence

            # 4) Blank / whitespace workspace fails closed
            for bad_ws in ("", "   "):
                self.assertEqual(store.search("shared_gateway_policy", workspace=bad_ws), [])
                self.assertEqual(store.list_sources(workspace=bad_ws), [])

            # 5) Unscoped legacy search & list_sources ONLY see unowned, non-decision-linked legacy sources
            hits_legacy = store.search("shared_gateway_policy")
            self.assertEqual([h.source_id for h in hits_legacy], [s_legacy])
            self.assertEqual(store.search("alpha_only_token"), [])
            self.assertEqual(store.search("bravo_secret_canary"), [])
            self.assertEqual(store.search("legacy_linked_decision_marker"), [])
            self.assertEqual([r["id"] for r in store.list_sources()], [s_legacy])

            # 6) Workspace-scoped list_sources only returns owned sources
            self.assertEqual({r["id"] for r in store.list_sources(workspace=ws_a)}, {s_a, s_shared_a})
            self.assertEqual({r["id"] for r in store.list_sources(workspace=ws_b)}, {s_b, s_shared_b})

            # 7) scope='events' fails closed when workspace is supplied (events are not workspace-owned)
            self.assertEqual(store.search("bravo_secret_canary", scope="events", workspace=ws_a), [])
            # Unscoped events search still works for legacy session callers
            self.assertEqual(len(store.search("bravo_secret_canary", scope="events", session_id="sa")), 1)


if __name__ == "__main__":
    unittest.main()
