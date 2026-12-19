"""Round 10: debate/idea roles on native Antigravity flash (bridge/API opt-in only)."""
import os
import unittest
from unittest import mock

from frostbyte import debate_providers as dp


class NativeFlashBackendTests(unittest.TestCase):
    def test_default_backend_is_native_flash(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FROSTBYTE_DEBATE_BACKEND", None)
            os.environ.pop("FROSTBYTE_SYNTH_BACKEND", None)
            self.assertEqual(dp.debate_backend(), "native_flash")
            providers = dp.build_default_providers()
        self.assertEqual(set(providers), {"challenger", "helper"})
        self.assertIsInstance(providers["challenger"], dp.NativeFlashDebateProvider)
        # Retriever helper stays lean flash-lite (model None -> lite default).
        self.assertIsInstance(providers["helper"], dp.HelperDebateProvider)
        self.assertIsNone(providers["helper"].model)

    def test_stale_backend_env_is_ignored(self):
        # The legacy backend selector was removed with the old transport:
        # any stale value in the environment resolves to native flash.
        with mock.patch.dict(os.environ, {"FROSTBYTE_DEBATE_BACKEND": "legacy_transport"}):
            os.environ.pop("FROSTBYTE_SYNTH_BACKEND", None)
            self.assertEqual(dp.debate_backend(), "native_flash")
            providers = dp.build_default_providers()
        self.assertIsInstance(providers["challenger"], dp.NativeFlashDebateProvider)

    def test_flash_role_config_defaults_and_env_override(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            for k in ("FROSTBYTE_DEBATE_FLASH_MODEL", "FROSTBYTE_DEBATE_FLASH_TIMEOUT_SEC",
                      "FROSTBYTE_DEBATE_FLASH_MAX_TOKENS", "FROSTBYTE_DEBATE_FLASH_THINKING"):
                os.environ.pop(k, None)
            self.assertEqual(dp.debate_flash_model(), "gemini-3-flash")
            self.assertNotIn("lite", dp.debate_flash_model())
            self.assertGreaterEqual(dp.debate_flash_timeout_sec(), 60)
            self.assertGreaterEqual(dp.debate_flash_max_tokens(), 4096)
            self.assertEqual(dp.debate_flash_thinking_level(), "HIGH")
            prov = dp.NativeFlashDebateProvider()
            self.assertEqual(prov.model, "gemini-3-flash")
            self.assertEqual(prov.thinking_level, "HIGH")
        with mock.patch.dict(os.environ, {"FROSTBYTE_DEBATE_FLASH_MODEL": "gemini-9-flash",
                                          "FROSTBYTE_DEBATE_FLASH_THINKING": "bogus"}):
            self.assertEqual(dp.debate_flash_model(), "gemini-9-flash")
            self.assertEqual(dp.debate_flash_thinking_level(), "HIGH")

    def test_native_provider_passes_flash_model_and_thinking(self):
        prov = dp.NativeFlashDebateProvider()
        seen = {}

        def fake_call(prompt, **kw):
            seen.update(kw)
            return {"schema": "fb.debate.turn.v1", "actor": "challenger",
                    "stance": "counter", "summary": "s", "reasoning": ["r"],
                    "evidence": [], "confidence": 0.7}

        with mock.patch("frostbyte.smart_router.call_helper_llm_json", side_effect=fake_call), \
             mock.patch("frostbyte.state_store.resolve_mitm_dir", return_value=None):
            res = prov.run_turn("prompt", actor="challenger")
        self.assertTrue(res.ok, res.error)
        self.assertEqual(seen["helper_model"], "gemini-3-flash")
        self.assertEqual(seen["thinking_level"], "HIGH")
        self.assertGreaterEqual(seen["timeout_sec"], 60)
        self.assertGreaterEqual(seen["max_tokens"], 4096)

    def test_native_provider_error_surfaces_reason(self):
        prov = dp.NativeFlashDebateProvider()

        def fake_call(prompt, **kw):
            kw["error_out"]["error"] = "http_404"
            return None

        with mock.patch("frostbyte.smart_router.call_helper_llm_json", side_effect=fake_call), \
             mock.patch("frostbyte.state_store.resolve_mitm_dir", return_value=None):
            res = prov.run_turn("prompt", actor="challenger")
        self.assertFalse(res.ok)
        self.assertIn("http_404", res.error)


if __name__ == "__main__":
    unittest.main()
