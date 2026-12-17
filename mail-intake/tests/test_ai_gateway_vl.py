import io
import os
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import role_settings  # noqa: E402
import vl_crop  # noqa: E402


class AiGatewayVisionTests(unittest.TestCase):
    def test_role_selection_sets_provider_and_model(self):
        env = {}
        with mock.patch.object(role_settings, "load", return_value={"roles": {"vl": {"provider": "ai_gateway", "model": "meituan/longcat-2.5"}}}):
            applied = role_settings.apply_to_env("vl", env)
        self.assertEqual(applied, {"provider": "ai_gateway", "model": "meituan/longcat-2.5"})
        self.assertEqual(env["MAIL_INTAKE_VL_PROVIDER"], "ai_gateway")
        self.assertEqual(env["AI_GATEWAY_VISION_MODEL"], "meituan/longcat-2.5")

    def test_resolvers_use_gateway_key_model_and_base(self):
        with mock.patch.dict(os.environ, {"MAIL_INTAKE_VL_PROVIDER": "ai_gateway", "AI_GATEWAY_API_KEY": "k"}, clear=False):
            os.environ.pop("AI_GATEWAY_VISION_MODEL", None)
            os.environ.pop("MAIL_INTAKE_VL_MODEL", None)
            os.environ.pop("AI_GATEWAY_BASE_URL", None)
            with mock.patch.object(role_settings, "stored_api_key", return_value=None, create=True):
                self.assertEqual(vl_crop.resolve_vl_api_key(), "k")
            self.assertEqual(vl_crop.resolve_vl_model(), "meituan/longcat-2.5")
            self.assertEqual(vl_crop.resolve_vl_base_url(), "https://ai-gateway.vercel.sh/v1")

    def test_http_json_waits_out_rate_limit(self):
        calls = []

        class Resp(io.BytesIO):
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_urlopen(req, timeout=0):
            calls.append(req.full_url)
            if len(calls) < 3:
                raise urllib.error.HTTPError(req.full_url, 429, "rate", {}, io.BytesIO(b'{"error":"rate"}'))
            return Resp(b'{"choices": []}')

        slept = []
        with mock.patch.object(vl_crop.urllib.request, "urlopen", fake_urlopen), mock.patch.object(vl_crop, "_sleep", slept.append):
            status, data = vl_crop._http_json("POST", "https://ai-gateway.vercel.sh/v1/chat/completions", token="k", body={})
        self.assertEqual((status, data), (200, {"choices": []}))
        self.assertEqual(len(calls), 3)
        self.assertEqual(slept, [15.0, 30.0])

    def test_http_json_gives_up_after_retries(self):
        def always_429(req, timeout=0):
            raise urllib.error.HTTPError(req.full_url, 429, "rate", {}, io.BytesIO(b"{}"))

        with mock.patch.object(vl_crop.urllib.request, "urlopen", always_429), mock.patch.object(vl_crop, "_sleep", lambda s: None):
            with self.assertRaisesRegex(RuntimeError, "HTTP 429"):
                vl_crop._http_json("POST", "https://x/v1/chat/completions", token="k", body={})


if __name__ == "__main__":
    unittest.main()
