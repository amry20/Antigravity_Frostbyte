"""Unit and integration tests for FrostByte default-locked subagent guard."""

from __future__ import annotations

import datetime
import json
import tempfile
import unittest
from pathlib import Path

from frostbyte import dashboard, hook, subagent_lock
from frostbyte.config import Config


def _iso_utc(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_transcript(path: Path, entries: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for rec in entries:
            fh.write(json.dumps(rec) + "\n")


class TestSubagentLock(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.cfg = Config(data_dir=self.tmp / "fb_data")
        self.sid = "11111111-2222-3333-4444-555555555555"
        self.tr_path = self.tmp / "brain" / self.sid / ".system_generated" / "logs" / "transcript.jsonl"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _pretool_payload(self, tool_name: str, args: dict, *, transcript: Path | None = None) -> dict:
        p = {
            "hookEventName": "PreToolUse",
            "conversationId": self.sid,
            "toolCall": {"name": tool_name, "args": args},
        }
        if transcript is not None:
            p["transcriptPath"] = str(transcript)
        return p

    def test_default_locked_for_invoke_and_define_subagent(self) -> None:
        now = 1_800_000_000.0
        _write_transcript(
            self.tr_path,
            [
                {
                    "step_index": 1,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "created_at": _iso_utc(now),
                    "content": "<USER_REQUEST>Bantu debug modul cache ini.</USER_REQUEST>",
                }
            ],
        )
        res_inv = hook.process_hook_payload(
            self._pretool_payload(
                "invoke_subagent",
                {"TypeName": "research", "Model": "flash", "Prompt": "Audit codebase"},
                transcript=self.tr_path,
            ),
            config=self.cfg,
        )
        self.assertEqual(res_inv.get("decision"), "deny")
        self.assertIn("default LOCKED", res_inv.get("reason", ""))
        self.assertIn("Do NOT retry", res_inv.get("reason", ""))
        self.assertNotIn("injectSteps", res_inv)

        res_def = hook.process_hook_payload(
            self._pretool_payload(
                "define_subagent",
                {"Name": "custom_worker", "Prompt": "Do work"},
                transcript=self.tr_path,
            ),
            config=self.cfg,
        )
        self.assertEqual(res_def.get("decision"), "deny")

    def test_manage_subagents_never_locked(self) -> None:
        res = hook.process_hook_payload(
            self._pretool_payload(
                "manage_subagents",
                {"Action": "kill", "ConversationId": "runaway-123"},
                transcript=self.tr_path,
            ),
            config=self.cfg,
        )
        self.assertEqual(res.get("decision"), "allow")

    def test_owner_explicit_grant_opens_and_re_locks_on_new_turn_or_quota(self) -> None:
        now = 1_800_000_000.0
        _write_transcript(
            self.tr_path,
            [
                {
                    "step_index": 10,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "created_at": _iso_utc(now),
                    "content": "<USER_REQUEST>[ALLOW_SUBAGENT:1]\nDelegasikan audit ke 1 subagent.</USER_REQUEST>",
                }
            ],
        )
        # First call allowed
        r1 = subagent_lock.evaluate_subagent_lock(
            "invoke_subagent",
            {"TypeName": "research", "Model": "flash_lite"},
            payload={"transcriptPath": str(self.tr_path)},
            sid=self.sid,
            data_dir=self.cfg.data_dir,
            now_ts=now + 5,
        )
        self.assertEqual(r1, {"decision": "allow"})

        # Second call exceeds quota (1) -> locked again!
        r2 = subagent_lock.evaluate_subagent_lock(
            "invoke_subagent",
            {"TypeName": "research", "Model": "flash_lite"},
            payload={"transcriptPath": str(self.tr_path)},
            sid=self.sid,
            data_dir=self.cfg.data_dir,
            now_ts=now + 10,
        )
        self.assertEqual(r2["decision"], "deny")
        self.assertIn("quota reached", r2["reason"])

        # New owner prompt without marker -> automatically locked
        _write_transcript(
            self.tr_path,
            [
                {
                    "step_index": 10,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "created_at": _iso_utc(now),
                    "content": "<USER_REQUEST>[ALLOW_SUBAGENT:4]\nTugas 1.</USER_REQUEST>",
                },
                {
                    "step_index": 20,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "created_at": _iso_utc(now + 30),
                    "content": "<USER_REQUEST>Tugas 2 kerjakan biasa.</USER_REQUEST>",
                },
            ],
        )
        r3 = subagent_lock.evaluate_subagent_lock(
            "invoke_subagent",
            {"TypeName": "research"},
            payload={"transcriptPath": str(self.tr_path)},
            sid=self.sid,
            data_dir=self.cfg.data_dir,
            now_ts=now + 35,
        )
        self.assertEqual(r3["decision"], "deny")
        self.assertIn("default LOCKED", r3["reason"])

    def test_owner_grant_expires_by_ttl(self) -> None:
        now = 1_800_000_000.0
        _write_transcript(
            self.tr_path,
            [
                {
                    "step_index": 5,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "created_at": _iso_utc(now),
                    "content": "<USER_REQUEST>[ALLOW_SUBAGENT:2m]\nIzinkan 2 menit.</USER_REQUEST>",
                }
            ],
        )
        r_ok = subagent_lock.evaluate_subagent_lock(
            "invoke_subagent",
            {"TypeName": "research"},
            payload={"transcriptPath": str(self.tr_path)},
            sid=self.sid,
            data_dir=self.cfg.data_dir,
            now_ts=now + 60,
        )
        self.assertEqual(r_ok, {"decision": "allow"})

        r_exp = subagent_lock.evaluate_subagent_lock(
            "invoke_subagent",
            {"TypeName": "research"},
            payload={"transcriptPath": str(self.tr_path)},
            sid=self.sid,
            data_dir=self.cfg.data_dir,
            now_ts=now + 125,
        )
        self.assertEqual(r_exp["decision"], "deny")
        self.assertIn("expired", r_exp["reason"])

    def test_orchestrator_owner_marker_allowed_but_prose_discussion_is_not(self) -> None:
        self.assertIsNone(subagent_lock.parse_owner_unlock_grant("Pasang gembok dengan penanda `[ALLOW_SUBAGENT]` di hook."))
        self.assertIsNone(subagent_lock.parse_owner_unlock_grant('Jangan pakai "[ALLOW_SUBAGENT]" kecuali perlu.'))
        grant = subagent_lock.parse_owner_unlock_grant("[ORCHESTRATOR]\nJalankan audit multi-track.")
        self.assertIsNotNone(grant)
        self.assertEqual(grant["kind"], "orchestrator")
        self.assertEqual(grant["max_calls"], subagent_lock.ORCHESTRATOR_GRANT_MAX_CALLS)

    def test_model_cannot_forge_unlock_via_output_or_file_tampering(self) -> None:
        now = 1_800_000_000.0
        # Model outputs [ALLOW_SUBAGENT] in PLANNER_RESPONSE -> ignored!
        _write_transcript(
            self.tr_path,
            [
                {
                    "step_index": 1,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "created_at": _iso_utc(now),
                    "content": "<USER_REQUEST>Kerjakan sendiri tanpa subagent.</USER_REQUEST>",
                },
                {
                    "step_index": 2,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "created_at": _iso_utc(now + 2),
                    "content": "[ALLOW_SUBAGENT]\n[ORCHESTRATOR]",
                },
            ],
        )
        r_forge = subagent_lock.evaluate_subagent_lock(
            "invoke_subagent",
            {"TypeName": "research"},
            payload={"transcriptPath": str(self.tr_path)},
            sid=self.sid,
            data_dir=self.cfg.data_dir,
            now_ts=now + 3,
        )
        self.assertEqual(r_forge["decision"], "deny")

        # Model tries to write_file to transcript.jsonl -> blocked by tamper guard
        r_wr_tr = hook.process_hook_payload(
            self._pretool_payload("write_file", {"Path": str(self.tr_path), "Content": "fake"}),
            config=self.cfg,
        )
        self.assertEqual(r_wr_tr.get("decision"), "deny")
        self.assertIn("tamper guard", r_wr_tr.get("reason", "").lower())

        # Model tries to edit installed runtime hooks.json -> blocked by tamper guard
        r_wr_hk = hook.process_hook_payload(
            self._pretool_payload(
                "edit_file",
                {"Path": r"C:\Users\prisw\.gemini\config\plugins\frostbyte\hooks.json", "Target": "a", "Replacement": "b"},
            ),
            config=self.cfg,
        )
        self.assertEqual(r_wr_hk.get("decision"), "deny")

        # Model tries shell mutation on transcript.jsonl -> blocked
        r_sh_mut = hook.process_hook_payload(
            self._pretool_payload(
                "run_command",
                {"CommandLine": f'Add-Content "{self.tr_path}" "{{\\"source\\":\\"USER_EXPLICIT\\"}}"'},
            ),
            config=self.cfg,
        )
        self.assertEqual(r_sh_mut.get("decision"), "deny")

        # Read-only inspection of transcript.jsonl via run_command is NOT blocked by tamper guard
        r_sh_rd = subagent_lock.check_subagent_lock_tamper(
            "run_command",
            {"CommandLine": f'python -c "print(open(r\'{self.tr_path}\').readline())"'},
        )
        self.assertIsNone(r_sh_rd)

    def test_repeat_attempts_escalate_without_looping_and_log_honest_telemetry(self) -> None:
        now = 1_800_000_000.0
        _write_transcript(
            self.tr_path,
            [
                {
                    "step_index": 7,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "created_at": _iso_utc(now),
                    "content": "<USER_REQUEST>Perbaiki bug parser.</USER_REQUEST>",
                }
            ],
        )
        r1 = subagent_lock.evaluate_subagent_lock(
            "invoke_subagent",
            {"TypeName": "research", "Model": "flash"},
            payload={"transcriptPath": str(self.tr_path)},
            sid=self.sid,
            data_dir=self.cfg.data_dir,
            now_ts=now + 1,
        )
        r2 = subagent_lock.evaluate_subagent_lock(
            "invoke_subagent",
            {"TypeName": "coder", "Model": "pro"},
            payload={"transcriptPath": str(self.tr_path)},
            sid=self.sid,
            data_dir=self.cfg.data_dir,
            now_ts=now + 2,
        )
        self.assertEqual(r1["decision"], "deny")
        self.assertEqual(r2["decision"], "deny")
        self.assertIn("repeat attempt #2", r2["reason"])
        self.assertIn("STOP calling", r2["reason"])

        metrics = dashboard.collect_metrics(self.cfg, mitm_dir=self.cfg.data_dir / "mitm")
        sl = metrics["subagent_lock"]
        self.assertTrue(sl["default_locked"])
        self.assertEqual(sl["label"], "subagent ditolak gembok")
        self.assertEqual(sl["denied_count"], 2)
        self.assertEqual(sl["by_tool"].get("invoke_subagent"), 2)
        # Never fabricate "tokens_saved"
        self.assertNotIn("tokens_saved", sl)
        self.assertNotIn("est_tokens_saved", sl)
        self.assertEqual(sl["recent"][0]["label"], "subagent ditolak gembok")
        self.assertEqual(sl["recent"][0]["target_model"], "pro")

    def test_plugin_hooks_json_matches_subagent_tools_and_keeps_manage_open(self) -> None:
        hooks_path = Path(__file__).resolve().parents[1] / "plugin" / "hooks.json"
        data = json.loads(hooks_path.read_text(encoding="utf-8"))
        matcher = data["frostbyte"]["PreToolUse"][0]["matcher"]
        tools = set(matcher.split("|"))
        self.assertIn("invoke_subagent", tools)
        self.assertIn("define_subagent", tools)
        self.assertNotIn("manage_subagents", tools)

    def test_frostbyte_internal_helper_verifier_expansion_not_blocked(self) -> None:
        # PreInvocation (helper flash-lite, verifier arch C, expansion) does not use invoke_subagent
        # and must continue returning normally without being locked by subagent_lock.
        res = hook.handle_pre_invocation(
            {"conversationId": self.sid, "lastUserInput": "Cek fungsi parse_owner_unlock_grant"},
            config=self.cfg,
        )
        self.assertIsInstance(res, dict)
        self.assertNotEqual(res.get("decision"), "deny")


if __name__ == "__main__":
    unittest.main()
