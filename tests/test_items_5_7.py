import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _review_fakes import server                             # noqa: E402
from lacore import settings as S                             # noqa: E402
from lacore.memory import MemoryStore                        # noqa: E402
from lacore.secretstore import SecretStore                   # noqa: E402
from lacore.semantic import SemanticRanker                   # noqa: E402
from lacore.tools import ToolSpec                            # noqa: E402


class WordRecallTests(unittest.TestCase):
    """recall() puts notes into the prompt by itself, so it matches more strictly than search()."""

    def store(self, *notes, **kw):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        s = MemoryStore(Path(d.name) / "m.json", **kw)
        for n in notes:
            s.add(n)
        return s

    def test_function_words_and_the_middle_of_a_word_do_not_recall(self):
        s = self.store("The load balancer is in rack 4", "컨테이너 이미지는 사내 레지스트리에 올린다")
        self.assertEqual(s.recall("What is the capital of France"), "")
        self.assertEqual(s.recall("파이썬에서 리스트 뒤집기"), "")

    def test_one_keyword_still_recalls_its_note_in_a_tiny_store(self):
        s = self.store("백업은 매일 03시에 실행된다")
        self.assertIn("03시", s.recall("백업 언제 해?"))
        self.assertIn("03시", s.recall("백업"))

    def test_search_is_as_broad_as_before(self):
        s = self.store("The load balancer is in rack 4")
        self.assertEqual(len(s.search("What is the capital of France")), 1)

    def test_the_ranker_path_is_unchanged(self):
        s = self.store("The load balancer is in rack 4",
                       ranker=SemanticRanker(lambda texts: [[1.0, 0.0] for _ in texts]))
        self.assertIn("rack 4", s.recall("What is the capital of France"))


class SavedKeyTests(unittest.TestCase):
    KEY = "dummy-key-for-tests"

    def setup_settings(self, address="http://127.0.0.1:1/v1", save=True):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        path = Path(d.name) / "settings.json"
        data = S.validate({})
        data["model"]["base_url"], data["model"]["api_key_env"] = "http://127.0.0.1:1/v1", ""
        data = S.save(path, data)
        if save:
            SecretStore(path.with_name("secrets.json")).put("model", address, self.KEY)
        return path, data

    def test_the_saved_key_is_read_from_beside_the_settings_file(self):
        path, data = self.setup_settings()
        self.assertEqual(S.saved_keys(data, path), {"model": self.KEY})
        self.assertEqual(S.client_for(data, "model", S.saved_keys(data, path)).api_key, self.KEY)

    def test_a_key_saved_for_another_address_is_not_used(self):
        path, data = self.setup_settings(address="http://127.0.0.1:2/v1")
        self.assertEqual(S.saved_keys(data, path), {})

    def test_no_secrets_file_means_no_key_and_none_is_made(self):
        path, data = self.setup_settings(save=False)
        self.assertEqual(S.saved_keys(data, path), {})
        self.assertFalse(path.with_name("secrets.json").exists())

    def test_a_named_environment_variable_wins(self):
        import os
        path, data = self.setup_settings()
        data["model"]["api_key_env"] = "LACORE_TEST_KEY_VAR"
        os.environ["LACORE_TEST_KEY_VAR"] = "from-env"
        self.addCleanup(os.environ.pop, "LACORE_TEST_KEY_VAR", None)
        self.assertEqual(S.saved_keys(data, path), {})

    def test_the_command_line_tools_use_it(self):
        for name in ("agentbench", "bench", "accept"):
            text = (Path(__file__).resolve().parents[1] / "src" / "lacore" / f"{name}.py").read_text("utf-8")
            self.assertIn("S.saved_keys(", text, name)


class ResumeFailoverTests(unittest.TestCase):
    def test_a_stream_cut_after_an_approved_write_is_answered_by_the_backup(self):
        from lacore.webui.server import App, Job
        ran, cut = [], []

        def handle(body, send):
            if not any(m["role"] == "tool" for m in body["messages"]):
                send({"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "write_it", "arguments": "{}"}}]},
                     "tool_calls")
            elif not cut:
                cut.append(body["model"])
                send({"content": "Hel"})
                return False
            else:
                send({"content": "written"}, "stop")
        client, srv = server(handle)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        app = App()
        self.addCleanup(app.close)
        app.client = client
        app.registry.register(ToolSpec("write_it", "writes", {"type": "object", "properties": {}},
                                       lambda: ran.append(1) or "ok", readonly=False, kind="write"))
        first = Job("chat")
        app.chat(first, {"message": "write it", "conv": "c"})
        self.assertEqual(first.status, "needs_approval")
        second = Job("chat")
        app.approve(second, first, {p["call_id"]: "once" for p in first.result["pending"]})
        shown = "".join(e["text"] for e in second.events if e["t"] == "delta")
        self.assertEqual((second.result["stop_reason"], second.result["final"], shown, len(ran)),
                         ("done", "written", "written", 1))


if __name__ == "__main__":
    unittest.main()
