import asyncio
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import fakesdk  # noqa: E402
import llm  # noqa: E402
import worker  # noqa: E402

CONFIG = {"model": "claude-sonnet-5"}
REQUEST = {"signal": {"instId": "BTC-USDT-SWAP", "action": "open_long", "price": 100, "stopLoss": 95},
           "strategy": {"name": "majors-trend", "params": []}}


def run(coro):
    return asyncio.run(coro)


class Env(unittest.TestCase):
    def test_prepare_environment(self):
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "leak", "CLAUDE_CODE_OAUTH_TOKEN": "leak", "HOME": "/dev/null/home"}, clear=False):
            worker.prepare_environment()
            self.assertNotIn("ANTHROPIC_API_KEY", os.environ)
            self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", os.environ)
            self.assertEqual(os.environ["HOME"], "/tmp")


class Calls(unittest.TestCase):
    def setUp(self):
        self.sdk = fakesdk.install()

    def test_review_options_and_mapping(self):
        self.sdk.messages = [
            fakesdk.AssistantMessage(content=[fakesdk.ToolUseBlock("t1", "StructuredOutput", {"action": "execute"})],
                                     model="claude-sonnet-5-20260901"),
            fakesdk.ResultMessage(structured_output={"action": "execute", "size_scale": 0.5, "stop_loss": 96, "confidence": 0.7,
                                                     "rationale": "趋势确认", "param_change": {"fast": 30}}),
        ]
        decision, meta = run(llm.review(REQUEST, CONFIG))
        self.assertEqual(decision, {"action": "execute", "sizeScale": 0.5, "stopLoss": 96.0, "takeProfit": 0.0, "confidence": 0.7,
                                    "rationale": "趋势确认", "paramChange": {"fast": 30.0}, "model": "claude-sonnet-5-20260901",
                                    "costUsd": 0.0123, "latencyMs": meta["latencyMs"]})
        self.assertEqual(meta["promptVersion"], "review_v1")
        self.assertEqual(len(meta["promptSha"]), 12)
        self.assertEqual(meta["toolCalls"][0]["name"], "StructuredOutput")
        call = self.sdk.calls[0]
        opts = call["options"]  # agentd query options: no credential, proxy or env (agentd's)
        self.assertEqual(opts["tools"], [])
        self.assertNotIn("mcpServers", opts)
        self.assertNotIn("env", opts)
        self.assertEqual(opts["model"], "claude-sonnet-5")
        self.assertEqual(opts["outputFormat"]["type"], "json_schema")
        self.assertEqual(opts["outputFormat"]["schema"]["properties"]["action"]["enum"], ["execute", "skip"])
        self.assertIs(opts["persistSession"], False)
        self.assertIn("risk-aware reviewer", opts["systemPrompt"])
        self.assertIn("# Signal to review", call["prompt"])
        self.assertIn("**BTC-USDT-SWAP**", call["prompt"])

    def test_review_without_structured_output_fails(self):
        self.sdk.messages = [fakesdk.ResultMessage(structured_output=None, result="I think...")]
        with self.assertRaisesRegex(llm.CallError, "no valid structured decision"):
            run(llm.review(REQUEST, CONFIG))

    def test_error_result(self):
        self.sdk.messages = [fakesdk.ResultMessage(subtype="error_during_execution", is_error=True, errors=["Connection error."],
                                                   api_error_status=None)]
        with self.assertRaises(llm.CallError) as cm:
            run(llm.review(REQUEST, CONFIG))
        self.assertTrue(cm.exception.network)

    def test_sdk_exception_before_result(self):
        self.sdk.raise_exc = RuntimeError("CLI connection failed: ECONNREFUSED")
        with self.assertRaises(llm.CallError) as cm:
            run(llm.review(REQUEST, CONFIG))
        self.assertTrue(cm.exception.network)

    def test_reflect_and_test(self):
        self.sdk.messages = [fakesdk.ResultMessage(structured_output={"memory": "## Record\n- 2 decisions", "changes": "first"})]
        out = run(llm.reflect({"strategy": "s", "decisions": []}, CONFIG))
        self.assertEqual(out["memory"], "## Record\n- 2 decisions")
        self.assertEqual(out["promptVersion"], "reflect_v1")
        self.assertEqual(self.sdk.calls[0]["options"]["outputFormat"]["schema"], llm.MEMORY_SCHEMA)

        self.sdk.messages = [fakesdk.AssistantMessage(content=[fakesdk.TextBlock("OK")], model="m"), fakesdk.ResultMessage()]
        out = run(llm.test(CONFIG))
        self.assertEqual(out["reply"], "OK")
        opts = self.sdk.calls[1]["options"]
        self.assertNotIn("outputFormat", opts)

    def test_prompts_exist(self):
        for name in (llm.REVIEW_PROMPT, llm.REFLECT_PROMPT):
            body, sha = llm.load_prompt(name)
            self.assertIn("StructuredOutput", body)
            self.assertEqual(len(sha), 12)


if __name__ == "__main__":
    unittest.main()
