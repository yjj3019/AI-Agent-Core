import base64
import os
import struct
import tempfile
import unittest
import zlib
from pathlib import Path

import test_core  # noqa: F401  (sets up sys.path)
from test_core import Stub
from test_adaptive import ok

from lacore import AgentLoop, ChatClient, ImageError, LLMError, Reason, Router, image_part, user_content
from lacore.budget import IMAGE_TOKENS, has_images, messages_tokens
from lacore.compress import compress
from lacore.models import Catalog, ModelProfile


def png_bytes() -> bytes:
    def chunk(t, d):
        c = struct.pack(">I", len(d)) + t + d
        return c + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    raw = b"".join(b"\x00" + b"\xff\x00\x00" * 4 for _ in range(4))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 4, 4, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def catalog() -> Catalog:
    c = Catalog()
    c.register(ModelProfile("vis", vision=True, context_window=32000))
    c.register(ModelProfile("txt", vision=False, context_window=32000))
    return c


class ImagePartTests(unittest.TestCase):
    def test_bytes_path_url_and_data_uri(self):
        p = image_part(png_bytes())
        self.assertTrue(p["image_url"]["url"].startswith("data:image/png;base64,"))
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "a.bin"                      # extension is irrelevant: magic bytes decide
            f.write_bytes(png_bytes())
            self.assertTrue(image_part(f)["image_url"]["url"].startswith("data:image/png"))
            self.assertTrue(image_part(f, detail="low")["image_url"]["detail"] == "low")
        with self.assertRaises(ImageError):
            image_part("https://example.com/x.png")                    # remote is off by default
        self.assertEqual(image_part("https://example.com/x.png", allow_remote=True)["image_url"]["url"],
                         "https://example.com/x.png")
        uri = "data:image/png;base64," + base64.b64encode(png_bytes()).decode()
        self.assertEqual(image_part(uri)["image_url"]["url"], uri)

    def test_rejects_unsafe_or_invalid_sources(self):
        for bad in ("file:///etc/passwd", "ftp://x/y.png", "data:text/html;base64,AAAA", b"not an image", "/no/such.png"):
            with self.assertRaises(ImageError, msg=str(bad)):
                image_part(bad)
        with self.assertRaises(ImageError):
            image_part(png_bytes(), max_bytes=10)

    def test_str_path_is_never_read(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "a.png"
            f.write_bytes(png_bytes())
            for s in (str(f), "relative/a.png", "a.png"):
                with self.assertRaises(ImageError) as cm:
                    image_part(s)
                self.assertIn("pass a pathlib.Path", str(cm.exception))
                with self.assertRaises(ImageError):
                    user_content("x", [s])
            self.assertTrue(image_part(f)["image_url"]["url"].startswith("data:image/png"))

    def test_data_uri_is_validated(self):
        b64 = base64.b64encode(png_bytes()).decode()
        good = "data:image/png;base64," + b64
        self.assertEqual(image_part(good)["image_url"]["url"], good)
        self.assertEqual(image_part("data:image/png;base64," + b64[:8] + "\n " + b64[8:])["image_url"]["url"], good)
        junk = base64.b64encode(b"this is not an image at all").decode()
        for bad in ("data:image/png;base64," + junk,                       # wrong magic bytes
                    "data:image/jpeg;base64," + b64,                       # declared mime mismatch
                    "data:image/png;base64,@@@@",                          # not base64
                    "data:image/png;base64," + b64[:-1]):                  # bad padding/length
            with self.assertRaises(ImageError, msg=bad[:40]):
                image_part(bad)
        with self.assertRaises(ImageError):
            image_part(good, max_bytes=10)                                 # decoded size cap

    def test_prebuilt_dict_parts_are_validated(self):
        b64 = base64.b64encode(png_bytes()).decode()
        ok_part = {"type": "image_url", "image_url": {"url": "data:image/png;base64," + b64, "detail": "low"}}
        self.assertEqual(user_content("t", [ok_part])[1]["image_url"]["url"], "data:image/png;base64," + b64)
        self.assertEqual(user_content("t", [{"type": "image_url", "image_url": {"url": "https://e.com/a.png"}}],
                                      allow_remote=True)[1]["image_url"]["url"], "https://e.com/a.png")
        bads = [{"type": "image_url", "image_url": {"url": "file:///etc/passwd"}},
                {"type": "image_url", "image_url": {"url": "ftp://h/a.png"}},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(b"zzz").decode()}},
                {"type": "image", "image_url": {"url": "https://e.com/a.png"}},
                {"type": "text", "text": "hi"},
                {"type": "image_url", "image_url": {"url": "https://e.com/a.png"}, "extra": 1},
                {"type": "image_url", "image_url": "https://e.com/a.png"}]
        for bad in bads:
            with self.assertRaises(ImageError, msg=str(bad)):
                user_content("t", [bad])

    def test_remote_url_policy(self):
        for bad in ("https://user:pw@example.com/a.png", "http://user@example.com/a.png",
                    "https://example.com/" + "a" * 2100, "https:///nohost.png"):
            with self.assertRaises(ImageError, msg=bad[:40]):
                image_part(bad)
        for bad in ("https://example.com/a.png", "http://127.0.0.1/a.png"):
            with self.assertRaises(ImageError):
                image_part(bad, allow_remote=False)
            with self.assertRaises(ImageError):
                user_content("x", [bad], allow_remote=False)
            with self.assertRaises(ImageError):
                user_content("x", [{"type": "image_url", "image_url": {"url": bad}}], allow_remote=False)
        self.assertEqual(len(user_content("x", [png_bytes()], allow_remote=False)), 2)
        self.assertTrue(image_part("data:image/png;base64," + base64.b64encode(png_bytes()).decode(),
                                   allow_remote=False))

    def test_user_content_shapes(self):
        self.assertEqual(user_content("hi"), "hi")                      # text-only path unchanged
        parts = user_content("what is this?", [png_bytes()])
        self.assertEqual([p["type"] for p in parts], ["text", "image_url"])
        with self.assertRaises(ImageError):
            user_content("x", [png_bytes()] * 9)

    def test_token_accounting_counts_images(self):
        msgs = [{"role": "user", "content": user_content("a", [png_bytes(), png_bytes()])}]
        self.assertTrue(has_images(msgs))
        self.assertGreaterEqual(messages_tokens(msgs), 2 * IMAGE_TOKENS)


class VisionRoutingTests(unittest.TestCase):
    def setUp(self):
        self.stub = Stub()
        self.stub.responder = lambda req: ok("caption: a red square" if req["model"] == "vis" and
                                             "Describe this image" in str(req["messages"]) else f"answer by {req['model']}")

    def tearDown(self):
        self.stub.close()

    def router(self, role_map):
        return Router(ChatClient(self.stub.url, sleep=lambda s: None, max_retries=0), catalog(), role_map)

    def test_images_go_only_to_vision_models(self):
        r = self.router({"general": ("txt", "vis")})
        res = AgentLoop(r).run(user_content("look", [png_bytes()]))
        self.assertEqual(res.final, "answer by vis")
        self.assertEqual({q["model"] for q in self.stub.requests}, {"vis"})

    def test_text_only_chain_with_images_fails_fast(self):
        r = self.router({"general": ("txt",)})
        res = AgentLoop(r).run(user_content("look", [png_bytes()]))
        self.assertEqual(res.stop_reason, "error")
        self.assertIs(res.error_reason, Reason.BAD_REQUEST)
        self.assertEqual(self.stub.requests, [])

    def test_caption_fallback_keeps_text_chain_working(self):
        r = self.router({"general": ("txt",), "vision": ("vis",)})
        res = AgentLoop(r, vision_fallback_role="vision").run(user_content("what is it?", [png_bytes()]))
        self.assertEqual(res.final, "answer by txt")
        last_user = next(m for m in reversed(res.messages) if m["role"] == "user")["content"]
        self.assertIn("red square", last_user)
        self.assertIn("untrusted", last_user)                    # captions are labeled as untrusted data
        self.assertFalse(has_images(res.messages))
        txt_req = [q for q in self.stub.requests if q["model"] == "txt"][0]
        self.assertFalse(has_images(txt_req["messages"]))

    def test_caption_images_reports_usage_and_handles_image_type(self):
        from lacore.multimodal import caption_images, strip_images
        r = self.router({"vision": ("vis",)})
        seen = []
        img = {"type": "image", "image_url": {"url": "https://e.com/a.png"}}
        msgs = [{"role": "user", "content": [{"type": "text", "text": "q"}, user_content("", [png_bytes()])[0], img]}]
        out = caption_images(r, msgs, "vision", on_usage=seen.append)
        self.assertEqual(len(seen), 2)
        self.assertTrue(all(u.get("calls") == 1 for u in seen))
        self.assertFalse(has_images(out))
        self.assertIn("untrusted", out[0]["content"])
        self.assertEqual(strip_images([img, {"type": "text", "text": "a"}])[0]["type"], "text")
        caption_images(r, [{"role": "user", "content": [img]}], "vision")      # on_usage optional

    def test_compress_drops_old_images(self):
        msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "task"},
                {"role": "assistant", "content": "ok"}, {"role": "user", "content": user_content("old", [png_bytes()])}]
        for i in range(10):
            msgs += [{"role": "assistant", "content": "a" * 300}, {"role": "user", "content": "u" * 300}]
        out = compress(msgs, 600)
        self.assertFalse(has_images(out))


if __name__ == "__main__":
    unittest.main()


class ContentPartsTests(unittest.TestCase):
    def test_validate_content_parts(self):
        from lacore.multimodal import validate_content_parts
        uri = "data:image/png;base64," + base64.b64encode(png_bytes()).decode()
        self.assertEqual(validate_content_parts("hi"), "hi")
        good = [{"type": "text", "text": "a"}, {"type": "image_url", "image_url": {"url": uri, "detail": "low"}},
                {"type": "image_url", "image_url": {"url": "https://e.com/a.png"}}]
        self.assertIs(validate_content_parts(good, allow_remote=True), good)
        with self.assertRaises(ImageError):
            validate_content_parts(good)                                   # remote URL refused by default
        with self.assertRaises(ImageError):
            validate_content_parts({"type": "text"})                       # non str/list content
        bads = [[{"type": "image", "source": {}}], [{"type": "text", "text": 5}], ["x"],
                [{"type": "image_url", "image_url": {"url": "file:///etc/passwd"}}],
                [{"type": "image_url", "image_url": {"url": "https://u:p@e.com/a.png"}}],
                [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}],
                [{"type": "image_url", "image_url": {"url": "https://e.com/" + "a" * 2100}}],
                [{"type": "foo"}]]
        for b in bads:
            with self.assertRaises(ImageError, msg=str(b)):
                validate_content_parts(b)
        with self.assertRaises(ImageError):
            validate_content_parts(good[2:], allow_remote=False)
        with self.assertRaises(ImageError):
            validate_content_parts([good[1]] * 9)

    def test_caption_on_attempt(self):
        from lacore.multimodal import caption_images

        class R:
            def __init__(self): self.kw = []
            def chat(self, role, msgs, **kw):
                self.kw.append(kw)
                class Res: content = "cap"; usage = {}
                return Res()
        img = {"type": "image_url", "image_url": {"url": "https://e.com/a.png"}}
        msgs = [{"role": "user", "content": [img, img]}]
        r = R()
        caption_images(r, msgs, "v")
        self.assertTrue(all("on_attempt" not in k for k in r.kw))
        r2, hook = R(), (lambda *a, **k: None)
        caption_images(r2, msgs, "v", on_attempt=hook)
        self.assertEqual(len(r2.kw), 2)
        self.assertTrue(all(k.get("on_attempt") is hook for k in r2.kw))
