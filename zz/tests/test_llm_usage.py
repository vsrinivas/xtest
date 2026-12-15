import httpx
import unittest

from zz.config import DEFAULTS
from zz.llm import LLM


class TestLLMUsage(unittest.TestCase):
    def test_usage_by_model_and_summary(self):
        llm = LLM({**DEFAULTS, "api_key": "test"})
        try:
            self.assertEqual(llm.format_usage_summary(), "")
            llm._record_usage(
                "gemma-4-31b-it",
                {
                    "prompt_tokens": 1200,
                    "completion_tokens": 300,
                    "total_tokens": 1500,
                    "prompt_tokens_details": {"cached_tokens": 800},
                },
            )
            llm._record_usage(
                "gemma-4-31b-it",
                {"prompt_tokens": 500, "completion_tokens": 100},
            )
            single = llm.format_usage_summary()
            self.assertIn("gemma-4-31b-it", single)
            self.assertIn("1,700 (800)", single)
            self.assertIn("400", single)
            self.assertIn("2,100", single)
            self.assertNotIn("\n  Total ", single)

            llm._record_usage(
                "gemma-4-26b",
                {"prompt_tokens": 300, "completion_tokens": 50, "total_tokens": 350},
            )
            multi = llm.format_usage_summary()
            self.assertIn("gemma-4-26b", multi)
            self.assertIn("\n  Total ", multi)
            self.assertIn("2,450", multi)
        finally:
            llm.close()

    def test_read_stream_reasoning_callback(self):
        llm = LLM({**DEFAULTS, "api_key": "test"})
        try:
            sse = (
                'data: {"choices":[{"delta":{"reasoning_content":"step 1 "}}]}\n\n'
                'data: {"choices":[{"delta":{"content":"42"},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":2}}\n\n'
                "data: [DONE]\n\n"
            ).encode()
            resp = httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse)
            thinks, toks = [], []
            out = llm._read_stream(resp, on_token=toks.append, on_thinking=thinks.append)
            self.assertEqual("".join(thinks), "step 1 ")
            self.assertEqual("".join(toks), "42")
            self.assertEqual(out["choices"][0]["message"]["reasoning_content"], "step 1 ")
        finally:
            llm.close()


if __name__ == "__main__":
    unittest.main()
