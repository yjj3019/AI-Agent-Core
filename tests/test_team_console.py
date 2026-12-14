import base64
import struct
import sys
import threading
import time
import unittest
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _review_fakes import server                             # noqa: E402
from lacore.routing import ModelSelector, assess             # noqa: E402


class AnswerOnlyRoutingTests(unittest.TestCase):
    def test_without_tools_a_request_for_the_answer_only_starts_on_general(self):
        for q in ("남는 재고는 몇 개? 숫자만 적어 줘.", "Which host wins? Reply with the name only.",
                  "위 규칙대로면 어느 서버가 선택될까? 이름만."):
            self.assertEqual(ModelSelector().pick(q).tier, "general", q)

    def test_tools_hints_and_caps_still_decide(self):
        q = "남는 재고는 몇 개? 숫자만 적어 줘."
        self.assertEqual(ModelSelector().pick(q, has_tools=True).tier, "fast")
        self.assertEqual(ModelSelector().pick(q, hint="fast").tier, "fast")
        self.assertEqual(ModelSelector(max_tier="fast").pick(q).tier, "fast")

    def test_ordinary_easy_questions_stay_where_they_were(self):
        for q in ("오늘 날씨가 뭐야?", "이름만으로는 사용자를 구분할 수 없는 이유가 뭐야?", "What is the difference between TCP and UDP?"):
            self.assertNotIn("answer-only", assess(q).reasons, q)


class Fake:
    """Loopback model server: plan -> workers -> synthesis -> critique."""

    def __init__(self, test):
        self.lock, self.live, self.peak, self.offered, self.bodies = threading.Lock(), 0, 0, set(), []
        client, srv = server(self.handle)
        test.addCleanup(srv.server_close)
        test.addCleanup(srv.shutdown)
        from lacore.webui.server import App
        self.app = App()
        test.addCleanup(self.app.close)
        self.app.client = client

    def handle(self, body, send):
        with self.lock:
            self.live += 1
            self.peak = max(self.peak, self.live)
            self.bodies.append(body)
            self.offered.update(t["function"]["name"] for t in body.get("tools") or [])
        time.sleep(0.02)
        with self.lock:
            self.live -= 1
        system = body["messages"][0]["content"]
        if system.startswith("Split"):
            send({"content": '["a","b","c"]'}, "stop")
        elif system.startswith("Review"):
            send({"content": '{"ok": true}'}, "stop")
        else:
            send({"content": "TEAM-ANSWER"}, "stop")

    def chat(self, **body):
        from lacore.webui.server import Job
        job = Job("chat")
        self.app.chat(job, {"message": "점검해줘", "conv": "c", **body})
        return job


class TeamOptInTests(unittest.TestCase):
    def test_the_team_runs_one_request_at_a_time_and_is_never_offered_a_write_tool(self):
        f = Fake(self)
        job = f.chat(team=True)
        r = job.result
        self.assertEqual((job.status, r["stop_reason"], r["final"], r["team"]["mode"]), ("done", "done", "TEAM-ANSWER", "team"))
        self.assertEqual(len(r["team"]["plan"]), 3)
        self.assertEqual(f.peak, 1)
        self.assertIn("add_numbers", f.offered)
        self.assertNotIn("write_note", f.offered)
        self.assertGreaterEqual(r["usage"]["calls"], 6)

    def test_the_next_turn_sees_the_team_answer_and_a_team_turn_sees_the_earlier_one(self):
        f = Fake(self)
        self.assertEqual(f.chat(team=True, message="첫 질문 ALPHA").result["team"]["mode"], "team")
        f.bodies.clear()
        f.chat(message="두 번째")
        self.assertIn("TEAM-ANSWER", str(f.bodies[-1]["messages"]))
        f.bodies.clear()
        f.chat(team=True, message="세 번째")
        self.assertIn("ALPHA", str(f.bodies[0]["messages"]))

    def test_without_the_flag_no_team_runs(self):
        f = Fake(self)
        self.assertIsNone(f.chat().result.get("team"))
        self.assertFalse(any(b["messages"][0]["content"].startswith("Split") for b in f.bodies))

    def test_attached_files_reach_the_team_and_stay_in_the_conversation(self):
        f = Fake(self)
        data = "data:text/plain;base64," + base64.b64encode(b"MARKER-7731 disk 91%").decode()
        f.chat(team=True, files=[{"name": "a.log", "data": data}])
        self.assertTrue(f.bodies[0]["messages"][0]["content"].startswith("Split"))
        self.assertIn("MARKER-7731", str(f.bodies[0]["messages"]))
        self.assertIn("MARKER-7731", str(f.app.convs["c"]))

    def test_verification_and_images_are_refused_rather_than_ignored(self):
        f = Fake(self)
        with self.assertRaises(ValueError):
            f.chat(team=True, verify=True)
        with self.assertRaises(ValueError):
            f.chat(team=True, images=["data:image/png;base64,AAAA"])
        self.assertEqual(f.bodies, [])

    def test_a_picture_sent_as_a_file_is_refused_too(self):
        def chunk(kind, data):
            return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
               + chunk(b"IDAT", zlib.compress(bytes(4))) + chunk(b"IEND", b""))
        f = Fake(self)
        files = [{"name": "p.png", "data": "data:image/png;base64," + base64.b64encode(png).decode()}]
        for body in ({"files": files}, {}):                     # in the same message, and later in that conversation
            with self.assertRaises(ValueError):
                f.chat(team=True, **body)
        self.assertEqual(f.bodies, [])
        f.chat()                                                # without the team the picture still goes
        self.assertIn("image_url", str(f.bodies[0]["messages"]))

    def test_the_page_is_told_which_stage_a_team_run_is_in(self):
        f = Fake(self)
        stages = [e["text"] for e in f.chat(team=True).events if e["t"] == "stage"]
        self.assertEqual(stages, ["팀: 작업 나누는 중", "팀: 하위 작업 0/3", "팀: 하위 작업 1/3", "팀: 하위 작업 2/3",
                                  "팀: 하위 작업 3/3", "팀: 결과 종합 중", "팀: 종합 검토 중"])

    def test_a_checked_answer_says_it_is_being_checked(self):
        f = Fake(self)
        stages = [e["text"] for e in f.chat(verify=True).events if e["t"] == "stage"]
        self.assertEqual(stages, ["답변 검증 중"])

    def test_a_stopped_run_sends_nothing(self):
        from lacore.webui.server import Job
        f = Fake(self)
        job = Job("chat")
        job.cancel.set()
        f.app.chat(job, {"message": "점검해줘", "conv": "c", "team": True})
        self.assertEqual((job.result["stop_reason"], f.bodies), ("cancelled", []))


if __name__ == "__main__":
    unittest.main()
