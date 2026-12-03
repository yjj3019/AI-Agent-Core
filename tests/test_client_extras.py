"""embed / rerank / async wrappers: claimed in DESIGN.md, so they need tests that can fail."""
import asyncio
import unittest

import test_core  # noqa: F401  (sets up sys.path)
from test_core import Stub
from test_adaptive import ok
from test_regression import FakeTransport, READ_TOOL, router_for

from lacore import AgentLoop, ChatClient, LLMError, MCPClient, Reason


def responder(req):
    if "input" in req:
        return 200, {"data": [{"index": i, "embedding": [float(len(t)), 1.0]} for i, t in enumerate(req["input"])]}, {}
    if "query" in req:
        docs = req["documents"]
        return 200, {"results": [{"index": i, "relevance_score": 1.0 / (1 + i)} for i in reversed(range(len(docs)))]}, {}
    return ok("hello")


class ClientExtrasTests(unittest.TestCase):
    def setUp(self):
        self.stub = Stub()
        self.stub.responder = responder
        self.client = ChatClient(self.stub.url, sleep=lambda s: None, max_retries=0)

    def tearDown(self):
        self.stub.close()

    def test_embed_batches_and_keeps_order(self):
        vecs = self.client.embed(["a", "bb", "ccc"], batch_size=2)
        self.assertEqual([v[0] for v in vecs], [1.0, 2.0, 3.0])
        self.assertEqual(len(self.stub.requests), 2)               # 2 batches

    def test_embed_truncates_inputs_over_the_model_limit(self):
        self.client.embed(["x" * 100000], max_input_tokens=100)
        sent = self.stub.requests[0]["input"][0]
        self.assertLess(len(sent), 2000)

    def test_embed_rejects_mismatched_response(self):
        self.stub.responder = lambda req: (200, {"data": []}, {})
        with self.assertRaises(LLMError) as cm:
            self.client.embed(["a"])
        self.assertIs(cm.exception.reason, Reason.SERVER)

    def test_rerank_sorts_best_first_and_applies_top_n(self):
        out = self.client.rerank("q", ["d0", "d1", "d2"], top_n=2)
        self.assertEqual([i for i, _ in out], [0, 1])
        self.assertGreater(out[0][1], out[1][1])

    def test_rerank_accepts_tei_style_lists(self):
        self.stub.responder = lambda req: (200, [{"index": 1, "score": 0.9}, {"index": 0, "score": 0.1}], {})
        self.assertEqual(self.client.rerank("q", ["a", "b"])[0][0], 1)

    def test_async_wrappers(self):
        async def go():
            res = await self.client.achat("m", [{"role": "user", "content": "hi"}])
            run = await AgentLoop(router_for(self.stub)).arun("hi")
            mcp = await MCPClient("x", FakeTransport([READ_TOOL])).acall_tool("get_ticket", {})
            return res.content, run.final, mcp
        content, final, mcp = asyncio.run(go())
        self.assertEqual((content, final), ("hello", "hello"))
        self.assertIn("done get_ticket", mcp[0])


if __name__ == "__main__":
    unittest.main()
