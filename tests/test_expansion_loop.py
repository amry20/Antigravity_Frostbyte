"""Regression for Ronde B (Expansion Loop / Value Ratchet): post-LGTM arming,
deterministic proposal filtering (small auto-run, large deferred), isolated
budget + stop rules, re-arm cycle, and the per-hop broker hard cap."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from frostbyte import collab_blackboard as cb
from frostbyte import debate_engine
from frostbyte import smart_router
from frostbyte.debate_providers import DebateTurnResult


class ArmTriggerTests(unittest.TestCase):
    def test_approved_consensus_arms_expansion(self) -> None:
        from unittest.mock import patch
        import os

        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"FROSTBYTE_EXPANSION_MODE": "legacy"}):
            cdir = Path(td)
            sid = "arm1"
            cb.update_blackboard(sid, {"goal_summary": "g", "plan_consensus": "approved"}, base_dir=cdir)
            b = cb.set_consensus_state(sid, consensus="approved", approved_diff_hash="d1", base_dir=cdir)
            self.assertTrue(b.get("expansion_due"))
            self.assertEqual(b.get("expansion_state"), "armed")

    def test_proposed_state_rearms_after_next_lgtm(self) -> None:
        from unittest.mock import patch
        import os

        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"FROSTBYTE_EXPANSION_MODE": "legacy"}):
            cdir = Path(td)
            sid = "arm2"
            cb.update_blackboard(
                sid, {"goal_summary": "g", "expansion_state": "proposed", "expansion_active": {"title": "x", "files": []}},
                base_dir=cdir,
            )
            b = cb.set_consensus_state(sid, consensus="approved", base_dir=cdir)
            self.assertTrue(b.get("expansion_due"))
            self.assertEqual(b.get("expansion_state"), "armed")

    def test_done_state_never_rearms(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "arm3"
            cb.update_blackboard(sid, {"goal_summary": "g", "expansion_state": "done", "expansion_report": "r"}, base_dir=cdir)
            b = cb.set_consensus_state(sid, consensus="approved", base_dir=cdir)
            self.assertFalse(b.get("expansion_due"))


class PostCommitExpansionTests(unittest.TestCase):
    def test_default_mode_does_not_arm_mid_task(self) -> None:
        import os
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FROSTBYTE_EXPANSION_MODE", None)
            os.environ.pop("FROSTBYTE_EXPANSION_ENABLED", None)
            cdir = Path(td)
            sid = "pc1"
            cb.update_blackboard(
                sid,
                {
                    "goal_summary": "main task",
                    "plan_consensus": "approved",
                    "modified_files": ["src/frostbyte/hook.py"],
                    "last_test_summary": {"exit_code": 0, "verified": True},
                },
                base_dir=cdir,
            )
            # Even after consensus=approved or accept without commit -> still NOT armed
            b1 = cb.set_consensus_state(sid, consensus="approved", reviewer_signoff="approved", base_dir=cdir)
            self.assertFalse(b1.get("expansion_due"))
            b2 = cb.maybe_arm_expansion(sid, base_dir=cdir)
            self.assertFalse(b2.get("expansion_due"))
            cb.update_blackboard(sid, {"accept_report": {"accepted": True}}, base_dir=cdir)
            b3 = cb.maybe_arm_expansion(sid, base_dir=cdir)
            self.assertFalse(b3.get("expansion_due"))

    def test_arms_only_after_accept_pass_and_main_commit_in_both_architectures(self) -> None:
        import os
        from unittest.mock import patch

        for arch in ("verifier", "collaboration"):
            with tempfile.TemporaryDirectory() as td, patch.dict(
                os.environ, {"FROSTBYTE_ARCHITECTURE": arch}, clear=False
            ):
                os.environ.pop("FROSTBYTE_EXPANSION_MODE", None)
                cdir = Path(td)
                sid = f"pc-arch-{arch}"
                cb.update_blackboard(
                    sid,
                    {
                        "goal_summary": "main task",
                        "modified_files": ["src/frostbyte/hook.py"],
                        "accept_report": {"accepted": True},
                    },
                    base_dir=cdir,
                )
                cb.record_main_commit(sid, "abc1234", base_dir=cdir)
                b = cb.maybe_arm_expansion(sid, base_dir=cdir)
                self.assertTrue(b.get("expansion_due"), arch)
                self.assertEqual(b.get("expansion_state"), "armed", arch)

    def test_caps_at_three_ideas_and_records_metadata(self) -> None:
        import os
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FROSTBYTE_EXPANSION_MODE", None)
            cdir = Path(td)
            sid = "pc-cap"
            cb.update_blackboard(sid, {"expansion_state": "reviewing"}, base_dir=cdir)
            payload = {
                "proposals": [
                    {"title": f"Idea {i}", "why": "w", "files": [f"src/f{i}.py"],
                     "impact": "high", "confidence": "high", "test_cost": "low", "evidence": f"src/f{i}.py:10"}
                    for i in range(5)
                ],
                "nothing_above_value": False,
            }
            b = cb.record_expansion_proposals(sid, payload, base_dir=cdir)
            self.assertEqual(len(b["expansion_queue"]), 3)
            self.assertEqual(b["expansion_queue"][0]["impact"], "high")
            self.assertEqual(b["expansion_queue"][0]["evidence"], "src/f0.py:10")

    def test_failed_expansion_preserves_main_commit_and_blocks_rearm(self) -> None:
        import os
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FROSTBYTE_EXPANSION_MODE", None)
            cdir = Path(td)
            sid = "pc-fail"
            cb.update_blackboard(
                sid,
                {"modified_files": ["src/a.py"], "accept_report": {"accepted": True}},
                base_dir=cdir,
            )
            cb.record_main_commit(sid, "mainsha1", base_dir=cdir)
            cb.update_blackboard(sid, {"expansion_run_active": True}, base_dir=cdir)
            # Commit during expansion must NOT overwrite main_commit_sha
            cb.record_main_commit(sid, "expsha99", base_dir=cdir)
            self.assertEqual(cb.load_blackboard(sid, base_dir=cdir).get("main_commit_sha"), "mainsha1")
            # Failure rolls back only expansion state
            cb.record_expansion_failure(sid, "Idea 1", "pytest_failed", base_dir=cdir)
            b = cb.load_blackboard(sid, base_dir=cdir)
            self.assertEqual(b.get("main_commit_sha"), "mainsha1")
            self.assertTrue(b.get("accept_report", {}).get("accepted"))
            self.assertTrue(b.get("expansion_completed"))
            self.assertEqual(b["expansion_history"][-1]["status"], "rolled_back")
            # Cannot trigger a new expansion in the same session
            b2 = cb.maybe_arm_expansion(sid, base_dir=cdir)
            self.assertFalse(b2.get("expansion_due"))
            self.assertIn("Rolled back: Idea 1 (pytest_failed)", str(b.get("expansion_report") or ""))

    def test_env_rollback_off_and_legacy(self) -> None:
        import os
        from unittest.mock import patch

        with patch.dict(os.environ, {"FROSTBYTE_EXPANSION_MODE": "off"}):
            self.assertEqual(cb.expansion_mode(), "off")
            self.assertFalse(cb.expansion_enabled())
        with patch.dict(os.environ, {"FROSTBYTE_EXPANSION_MODE": "legacy"}):
            self.assertEqual(cb.expansion_mode(), "legacy")
            self.assertTrue(cb.expansion_enabled())
        with patch.dict(os.environ, {"FROSTBYTE_EXPANSION_ENABLED": "0"}):
            self.assertEqual(cb.expansion_mode(), "off")

    def test_runner_auto_records_main_commit_and_arms_from_idle(self) -> None:
        import os
        from unittest.mock import patch
        from frostbyte import runner

        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"FROSTBYTE_COLLAB_DIR": td}, clear=False
        ):
            os.environ.pop("FROSTBYTE_EXPANSION_MODE", None)
            os.environ.pop("FROSTBYTE_EXPANSION_ENABLED", None)
            sid = "fresh-idle-e2e"
            cb.update_blackboard(
                sid,
                {
                    "goal_summary": "small main task",
                    "modified_files": ["src/frostbyte/runner.py"],
                    "accept_report": {"accepted": True},
                    "expansion_state": "idle",
                },
            )
            # Quoted / failing / dry-run must NOT record commit or arm
            runner._record_main_commit_if_succeeded(sid, 'echo "git commit -m x"', 0, "[master deadbee] msg\n")
            runner._record_main_commit_if_succeeded(sid, 'git commit -m x', 1, "[master deadbee] msg\n")
            runner._record_main_commit_if_succeeded(sid, 'git commit --dry-run -m x', 0, "[master deadbee] msg\n")
            b0 = cb.load_blackboard(sid)
            self.assertFalse(b0.get("main_task_committed"))
            self.assertFalse(b0.get("expansion_due"))

            # Real successful git commit -> auto-records SHA and arms from idle
            runner._record_main_commit_if_succeeded(
                sid,
                'git commit -m "feat: main task"',
                0,
                "[master abc1234] feat: main task\n 1 file changed, 2 insertions(+)\n",
            )
            b1 = cb.load_blackboard(sid)
            self.assertTrue(b1.get("main_task_committed"))
            self.assertEqual(b1.get("main_commit_sha"), "abc1234")
            self.assertTrue(b1.get("expansion_due"))
            self.assertEqual(b1.get("expansion_state"), "armed")

            # Subsequent commit during expansion run must NOT overwrite main_commit_sha
            cb.update_blackboard(sid, {"expansion_run_active": True})
            runner._record_main_commit_if_succeeded(
                sid,
                'git commit -m "feat: expansion"',
                0,
                "[master def5678] feat: expansion\n 1 file changed, 1 insertion(+)\n",
            )
            b2 = cb.load_blackboard(sid)
            self.assertEqual(b2.get("main_commit_sha"), "abc1234")

    def test_completed_expansion_sets_flags_and_blocks_rearm_and_sha_overwrite(self) -> None:
        import os
        from unittest.mock import patch
        from frostbyte import runner

        with tempfile.TemporaryDirectory() as td, patch.dict(
            os.environ, {"FROSTBYTE_COLLAB_DIR": td}, clear=False
        ):
            os.environ.pop("FROSTBYTE_EXPANSION_MODE", None)
            os.environ.pop("FROSTBYTE_EXPANSION_ENABLED", None)
            sid = "fresh-done-e2e"
            cb.update_blackboard(
                sid,
                {
                    "goal_summary": "main task",
                    "modified_files": ["src/frostbyte/runner.py"],
                    "accept_report": {"accepted": True},
                    "expansion_state": "idle",
                },
            )
            # 1. Main commit arms expansion from idle
            runner._record_main_commit_if_succeeded(
                sid,
                'git commit -m "feat: main"',
                0,
                "[master 111aaaa] feat: main\n 1 file changed, 1 insertion(+)\n",
            )
            b1 = cb.load_blackboard(sid)
            self.assertEqual(b1.get("expansion_state"), "armed")
            self.assertEqual(b1.get("main_commit_sha"), "111aaaa")

            # 2. One idea becomes active and runs
            cb.update_blackboard(
                sid,
                {
                    "expansion_state": "active",
                    "expansion_due": False,
                    "expansion_run_active": True,
                    "expansion_active": {"title": "Idea A", "why": "w", "files": ["src/frostbyte/idea_a.py"]},
                    "expansion_queue": [],
                    "modified_files": ["src/frostbyte/runner.py", "src/frostbyte/idea_a.py"],
                },
            )
            # 3. Expansion finishes cleanly -> marks expansion_completed=True, clears expansion_run_active
            b2 = cb.advance_active_expansion_if_built(sid)
            self.assertEqual(b2.get("expansion_state"), "done")
            self.assertFalse(b2.get("expansion_run_active"))
            self.assertTrue(b2.get("expansion_completed"))

            # 4. Subsequent commit and maybe_arm_expansion cannot overwrite SHA or re-arm
            runner._record_main_commit_if_succeeded(
                sid,
                'git commit -m "feat: idea A"',
                0,
                "[master 222bbbb] feat: idea A\n 1 file changed, 1 insertion(+)\n",
            )
            b3 = cb.maybe_arm_expansion(sid)
            self.assertEqual(b3.get("main_commit_sha"), "111aaaa")
            self.assertFalse(b3.get("expansion_due"))
            self.assertEqual(b3.get("expansion_state"), "done")

    def test_all_deferred_proposals_set_expansion_completed_and_block_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "all-deferred"
            cb.update_blackboard(
                sid,
                {
                    "goal_summary": "main task",
                    "modified_files": ["src/a.py"],
                    "accept_report": {"accepted": True},
                    "expansion_state": "reviewing",
                    "expansion_run_active": True,
                },
                base_dir=cdir,
            )
            cb.update_blackboard(sid, {"main_task_committed": True, "main_commit_sha": "abc1111"}, base_dir=cdir)
            payload = {
                "proposals": [
                    {
                        "title": "Too large item",
                        "why": "spans many files",
                        "files": ["src/a.py", "src/b.py", "src/c.py"],
                        "evidence": "src/a.py:1",
                    }
                ],
                "nothing_above_value": False,
            }
            b = cb.record_expansion_proposals(sid, payload, base_dir=cdir)
            self.assertEqual(b.get("expansion_state"), "done")
            self.assertFalse(b.get("expansion_run_active"))
            self.assertTrue(b.get("expansion_completed"))
            # Subsequent commit cannot overwrite main_commit_sha
            cb.record_main_commit(sid, "xyz9999", base_dir=cdir)
            b2 = cb.load_blackboard(sid, base_dir=cdir)
            self.assertEqual(b2.get("main_commit_sha"), "abc1111")
            b3 = cb.maybe_arm_expansion(sid, base_dir=cdir)
            self.assertFalse(b3.get("expansion_due"))


class ProposalFilterTests(unittest.TestCase):
    def _board(self, cdir: Path, sid: str) -> None:
        cb.update_blackboard(sid, {"goal_summary": "g", "expansion_state": "reviewing"}, base_dir=cdir)

    def test_small_approved_large_deferred(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "prop1"
            self._board(cdir, sid)
            payload = {
                "proposals": [
                    {"title": "Wire CLI dispatch", "why": "subparser exists, no branch", "files": ["src/frostbyte/cli.py"]},
                    {"title": "Big rewrite", "why": "trust me", "files": ["src/a.py", "src/b.py", "src/c.py"]},
                    {"title": "Outside repo", "why": "?", "files": ["../windows/x.py"]},
                ],
                "nothing_above_value": False,
            }
            b = cb.record_expansion_proposals(sid, payload, response_chars=500, base_dir=cdir)
            q = {p["title"]: p["status"] for p in b["expansion_queue"]}
            self.assertEqual(q["Wire CLI dispatch"], "approved")
            self.assertEqual(q["Big rewrite"], "deferred")
            self.assertEqual(q["Outside repo"], "deferred")
            self.assertEqual(b["expansion_budget"]["calls"], 1)
            self.assertEqual(b["expansion_budget"]["chars"], 500)
            self.assertEqual(b["expansion_state"], "queued")

    def test_dedup_against_history(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "prop2"
            self._board(cdir, sid)
            p = {"proposals": [{"title": "Same idea", "why": "w", "files": ["src/x.py"]}]}
            cb.record_expansion_proposals(sid, p, base_dir=cdir)
            item = cb.pop_next_expansion(sid, base_dir=cdir)
            self.assertEqual(item["title"], "Same idea")
            # second round proposes the same title -> ignored, streak grows
            cb.update_blackboard(sid, {"expansion_state": "reviewing"}, base_dir=cdir)
            b = cb.record_expansion_proposals(sid, p, base_dir=cdir)
            self.assertEqual(int(b.get("expansion_no_value_streak") or 0), 1)

    def test_nothing_above_value_twice_finishes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "prop3"
            self._board(cdir, sid)
            b = cb.record_expansion_proposals(sid, {"proposals": [], "nothing_above_value": True}, base_dir=cdir)
            self.assertEqual(b["expansion_state"], "done")  # queue empty -> done with report
            self.assertIn("Expansion loop finished", b["expansion_report"])

    def test_call_budget_stop_rule(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "prop4"
            cb.update_blackboard(
                sid,
                {
                    "goal_summary": "g",
                    "expansion_state": "reviewing",
                    "expansion_budget": {"calls": 11, "chars": 0},
                    "expansion_queue": [{"title": "later", "why": "w", "files": ["src/y.py"], "status": "approved"}],
                },
                base_dir=cdir,
            )
            b = cb.record_expansion_proposals(
                sid, {"proposals": [{"title": "new idea", "why": "w", "files": ["src/z.py"]}]}, base_dir=cdir
            )
            self.assertEqual(b["expansion_state"], "done")
            self.assertIn("expansion_budget_calls", b["expansion_report"])

    def test_pop_sets_active_and_queue_drains(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "prop5"
            cb.update_blackboard(
                sid,
                {
                    "expansion_state": "queued",
                    "expansion_queue": [
                        {"title": "one", "why": "", "files": ["src/a.py"], "status": "approved"},
                        {"title": "big", "why": "", "files": ["src/1.py", "src/2.py", "src/3.py"], "status": "deferred"},
                    ],
                },
                base_dir=cdir,
            )
            item = cb.pop_next_expansion(sid, base_dir=cdir)
            self.assertEqual(item["title"], "one")
            b = cb.load_blackboard(sid, base_dir=cdir)
            self.assertEqual(b["expansion_state"], "proposed")
            self.assertEqual(b["expansion_active"]["title"], "one")
            # only deferred left -> done + report mentions deferred
            b2 = cb.pop_next_expansion(sid, base_dir=cdir)
            self.assertIsNone(b2)
            b3 = cb.load_blackboard(sid, base_dir=cdir)
            self.assertEqual(b3["expansion_state"], "done")
            self.assertIn("Deferred", b3["expansion_report"])

    def test_count_round_false_does_not_consume_budget(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "prop6"
            self._board(cdir, sid)
            b = cb.record_expansion_proposals(
                sid, {"proposals": [{"title": "CIE idea", "why": "w", "files": ["src/a.py"]}]},
                base_dir=cdir, count_round=False,
            )
            # queued for build, but the one-shot expansion budget is untouched
            self.assertEqual(b["expansion_state"], "queued")
            self.assertEqual(int(b.get("expansion_round") or 0), 0)
            self.assertEqual(int((b.get("expansion_budget") or {}).get("calls") or 0), 0)
            self.assertEqual([q["title"] for q in b["expansion_queue"]], ["CIE idea"])

    def test_drain_pops_queued_items_serially(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "prop7"
            cb.update_blackboard(
                sid,
                {
                    "expansion_state": "queued",
                    "expansion_queue": [
                        {"title": "one", "why": "", "files": ["src/a.py"], "status": "approved"},
                        {"title": "two", "why": "", "files": ["src/b.py"], "status": "approved"},
                    ],
                },
                base_dir=cdir,
            )
            b = cb.drain_next_expansion_to_active(sid, base_dir=cdir)
            self.assertEqual(b["expansion_active"]["title"], "one")  # first approved promoted
            self.assertEqual(b["expansion_state"], "proposed")
            # clear active (as if built) then drain again -> second item
            cb.update_blackboard(sid, {"expansion_active": None, "expansion_state": "queued"}, base_dir=cdir)
            b2 = cb.drain_next_expansion_to_active(sid, base_dir=cdir)
            self.assertEqual(b2["expansion_active"]["title"], "two")
            # no approved left -> drain is a no-op, active stays 'two'
            b3 = cb.drain_next_expansion_to_active(sid, base_dir=cdir)
            self.assertEqual(b3["expansion_active"]["title"], "two")

    def test_drain_respects_existing_active_and_stop_reason(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "prop8"
            # active already set -> drain must not steal the slot
            cb.update_blackboard(
                sid,
                {
                    "expansion_state": "proposed",
                    "expansion_active": {"title": "current", "why": "", "files": ["src/c.py"]},
                    "expansion_queue": [{"title": "next", "why": "", "files": ["src/d.py"], "status": "approved"}],
                },
                base_dir=cdir,
            )
            b = cb.drain_next_expansion_to_active(sid, base_dir=cdir)
            self.assertEqual(b["expansion_active"]["title"], "current")
            # stop reason (round >= max_rounds) -> drain is blocked even with no active
            cb.update_blackboard(
                sid,
                {
                    "expansion_state": "queued",
                    "expansion_active": None,
                    "expansion_round": 99,
                    "expansion_queue": [{"title": "after", "why": "", "files": ["src/e.py"], "status": "approved"}],
                },
                base_dir=cdir,
            )
            b2 = cb.drain_next_expansion_to_active(sid, base_dir=cdir)
            self.assertIsNone(b2.get("expansion_active"))


class CieBuildTriggerTests(unittest.TestCase):
    def test_next_cie_build_note_requires_pending_flag(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "cie1"
            cb.update_blackboard(
                sid,
                {"expansion_state": "queued", "expansion_queue": [{"title": "x", "why": "", "files": ["src/a.py"], "status": "approved"}]},
                base_dir=cdir,
            )
            # cie_build_pending not set -> no injection (never pre-empts the normal arm)
            self.assertEqual(cb.next_cie_build_note(sid, base_dir=cdir), "")

    def test_next_cie_build_note_drains_and_formats(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "cie2"
            cb.update_blackboard(
                sid,
                {
                    "cie_build_pending": True,
                    "expansion_state": "queued",
                    "expansion_queue": [{"title": "Wire retry guard", "why": "hardening", "files": ["src/frostbyte/a.py"], "status": "approved"}],
                },
                base_dir=cdir,
            )
            note = cb.next_cie_build_note(sid, base_dir=cdir)
            self.assertIn("FrostByte CIE - build now", note)
            self.assertIn("Wire retry guard", note)
            b = cb.load_blackboard(sid, base_dir=cdir)
            self.assertEqual(b["expansion_active"]["title"], "Wire retry guard")  # promoted to active

    def test_next_cie_build_note_self_clears_when_queue_empty(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "cie3"
            cb.update_blackboard(sid, {"cie_build_pending": True, "expansion_state": "queued", "expansion_queue": []}, base_dir=cdir)
            self.assertEqual(cb.next_cie_build_note(sid, base_dir=cdir), "")
            self.assertFalse(cb.load_blackboard(sid, base_dir=cdir).get("cie_build_pending"))

    def test_next_cie_build_note_honors_stop_reason(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td)
            sid = "cie4"
            cb.update_blackboard(
                sid,
                {
                    "cie_build_pending": True,
                    "expansion_state": "queued",
                    "expansion_round": 99,
                    "expansion_queue": [{"title": "late", "why": "", "files": ["src/a.py"], "status": "approved"}],
                },
                base_dir=cdir,
            )
            self.assertEqual(cb.next_cie_build_note(sid, base_dir=cdir), "")
            self.assertFalse(cb.load_blackboard(sid, base_dir=cdir).get("cie_build_pending"))


class MidCheckScopeTests(unittest.TestCase):
    def test_sanctioned_scope_line_present(self) -> None:
        p = smart_router.build_mid_task_check_prompt("diff", sanctioned_scope="Wire CLI dispatch src/frostbyte/cli.py")
        self.assertIn("Sanctioned scope (expansion loop, NOT drift)", p)
        self.assertIn("Wire CLI dispatch", p)
        p2 = smart_router.build_mid_task_check_prompt("diff")
        self.assertNotIn("Sanctioned scope", p2)


class HopCapTests(unittest.TestCase):
    def test_hop_block_hard_capped(self) -> None:
        from frostbyte import debate_engine as de
        from frostbyte.debate_providers import DebateTurnResult

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cdir = root / "collab"
            cdir.mkdir()
            ws = root / "ws"
            src = ws / "src" / "frostbyte"
            src.mkdir(parents=True)
            (src / "big.py").write_text("def f():\n    return '" + "x" * 60 + "'\n" + ("    # " + "y" * 60 + "\n" * 1) * 600, encoding="utf-8")
            sid = "hopcap"
            cb.update_blackboard(
                sid,
                {"goal_summary": "rangkum big", "workspace_cwd": str(ws), "plan_consensus": "none", "debate_status": "idle"},
                base_dir=cdir,
            )
            prompts: list[str] = []

            class FakeChallenger:
                name = "challenger"

                def run_turn(self, prompt, *, actor="", packet=None):
                    prompts.append(prompt)
                    if len(prompts) == 1:
                        return DebateTurnResult(
                            ok=True,
                            provider="native_flash",
                            turn={
                                "schema": "fb.debate.turn.v1",
                                "actor": "challenger",
                                "stance": "need_context",
                                "plan_hash": "",
                                "summary": "NEEDS_CONTEXT: src/frostbyte/big.py:1-600",
                                "reasoning": ["butuh semua"],
                                "confidence": 0.4,
                            },
                        )
                    return DebateTurnResult(
                        ok=True,
                        provider="native_flash",
                        turn={
                            "schema": "fb.debate.turn.v1",
                            "actor": "challenger",
                            "stance": "propose",
                            "plan_hash": "hop-v1",
                            "summary": "plan",
                            "reasoning": ["r"],
                            "confidence": 0.9,
                            "contract": [{"type": "flag", "name": "--x"}],
                            "what_if_risks": [
                                {"id": f"wi-{i}", "scenario": f"s{i}", "trigger": f"t{i}", "impact": f"i{i}", "mitigation": f"m{i}"}
                                for i in range(5)
                            ],
                        },
                    )

            board0 = cb.load_blackboard(sid, base_dir=cdir)
            board0 = de._maybe_prefetch_goal_context(sid, board0, de.DebateConfig(), base_dir=cdir)
            de.step_debate(sid, providers={"challenger": FakeChallenger()}, config=de.DebateConfig(), actor="challenger", base_dir=cdir)
            self.assertGreaterEqual(len(prompts), 2)
            self.assertLessEqual(len(prompts[1]), 13500)  # hop cap + header/shape
            self.assertIn("truncated", prompts[1])


if __name__ == "__main__":
    unittest.main()
