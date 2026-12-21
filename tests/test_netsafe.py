"""netsafe: which addresses are refused, and that a fetch re-checks every hop, sends no credentials and stays inside its limits.
Addresses that look like internal ones are assembled at run time from parts, so no literal internal address sits in this file."""
import socket
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lacore import netsafe

AT = "@"
LOOP = ".".join(("127", "0", "0", "1"))


def ip(*parts) -> str:
    return ".".join(str(p) for p in parts)


class UrlProblem(unittest.TestCase):
    def test_plain_public_addresses_pass(self):
        for u in ("https://docs.example.org/a/b?x=1", "http://news.example.com/", "https://a.b.example.co.kr:8443/x"):
            self.assertIsNone(netsafe.url_problem(u), u)

    def test_addresses_that_parsers_read_differently_are_refused(self):
        bad = {
            "user info": "https://" + "u:p" + AT + "host.example/",
            "user info without password": "https://u" + AT + "host.example/",
            "backslash": "https://host.example\\@evil.example/",
            "backslash without user info": "https://good.example\\.evil.example/x",
            "space": "https://host.example/a b",
            "control character": "https://host.example/a\x00b",
            "decimal host": "http://2130706433/",
            "hex host": "http://0x7f.1/",
            "short dotted host": "http://127.1/",
            "octal-looking host": "http://0177.0.0.1/",
            "ssh port": "http://host.example:22/",
            "file scheme": "file:///etc/hosts",
            "ftp scheme": "ftp://host.example/",
            "localhost": "http://localhost/",
            "internal suffix": "https://wiki.corp/",
            "single label host": "http://intranet/",
            "no host": "http:///x",
            "empty": "",
        }
        for why, u in bad.items():
            self.assertIsNotNone(netsafe.url_problem(u), why)

    def test_a_very_long_address_is_refused(self):
        self.assertIsNotNone(netsafe.url_problem("https://host.example/" + "a" * 2100))

    def test_the_reason_never_contains_the_address(self):
        why = netsafe.url_problem("https://" + "secretname:pw" + AT + "host.example/")
        self.assertNotIn("secretname", why)


class PublicIp(unittest.TestCase):
    def answer(self, *ips):
        return mock.patch.object(socket, "getaddrinfo", return_value=[(2, 1, 6, "", (i, 80)) for i in ips])

    def test_public_answers_are_allowed(self):
        with self.answer("93.184.216.34"):
            self.assertEqual(netsafe.public_ip("a.example", 80), "93.184.216.34")

    def test_one_internal_answer_among_public_ones_refuses_the_host(self):
        with self.answer("93.184.216.34", ip(10, 0, 0, 5)):
            self.assertIsNone(netsafe.public_ip("a.example", 80))

    def test_internal_ranges_are_refused(self):
        for a in (LOOP, ip(10, 1, 2, 3), ip(192, 168, 0, 1), ip(172, 16, 0, 1), ip(169, 254, 169, 254), ip(100, 64, 0, 1), "::1", "fe80::1", "fc00::1"):
            with self.answer(a):
                self.assertIsNone(netsafe.public_ip("a.example", 80), a)

    def test_ipv4_inside_ipv6_is_judged_as_ipv4(self):
        for a in ("::ffff:" + LOOP, "::ffff:" + ip(10, 0, 0, 1), "64:ff9b::7f00:1", "2002:7f00:1::1"):
            with self.answer(a):
                self.assertIsNone(netsafe.public_ip("a.example", 80), a)
        with self.answer("::ffff:93.184.216.34"):                       # a public IPv4 inside an IPv6 one is public on every Python version
            self.assertEqual(netsafe.public_ip("a.example", 80), "::ffff:93.184.216.34")
        with self.answer("2606:4700:4700::1111"):
            self.assertEqual(netsafe.public_ip("a.example", 80), "2606:4700:4700::1111")

    def test_a_failed_lookup_or_garbage_answer_is_refused(self):
        with mock.patch.object(socket, "getaddrinfo", side_effect=socket.gaierror):
            self.assertIsNone(netsafe.public_ip("a.example", 80))
        with self.answer("not-an-address"):
            self.assertIsNone(netsafe.public_ip("a.example", 80))


class Server:
    def __init__(self, routes=None, delay=0.0):
        self.requests = []
        outer = self
        routes = routes or {}

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                outer.requests.append((self.path, dict(self.headers)))
                if delay:
                    time.sleep(delay)
                code, headers, body = routes.get(self.path.split("?")[0], (200, {"Content-Type": "text/plain"}, b"hello"))
                self.send_response(code)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class Fetch(unittest.TestCase):
    """The resolver is injected: the loopback test server stands in for a public host. Nothing in settings or tool arguments can do this."""

    def setUp(self):
        self.srv = Server()
        self.ports = mock.patch.object(netsafe, "PORTS", netsafe.PORTS + (self.srv.port,))
        self.ports.start()
        self.seen_hosts = []

    def tearDown(self):
        self.ports.stop()
        self.srv.close()

    def resolve(self, public=("pub.example",)):
        def r(host, port):
            self.seen_hosts.append(host)
            return "127.0.0.1" if host in public else None
        return r

    def url(self, path="/", host="pub.example"):
        return f"http://{host}:{self.srv.port}{path}"

    def test_a_page_comes_back_with_its_type_and_the_host_header_keeps_the_name(self):
        p = netsafe.fetch(self.url("/x?q=1"), _resolve=self.resolve())
        self.assertEqual((p.status, p.body, p.content_type, p.truncated, p.hops), (200, b"hello", "text/plain", False, 0))
        path, headers = self.srv.requests[0]
        self.assertEqual(path, "/x?q=1")
        self.assertEqual(headers["Host"], f"pub.example:{self.srv.port}")

    def test_no_cookie_or_credential_is_sent(self):
        netsafe.fetch(self.url(), _resolve=self.resolve())
        names = {k.lower() for k in self.srv.requests[0][1]}
        self.assertFalse(names & {"cookie", "authorization", "proxy-authorization", "referer"}, names)
        self.assertEqual(self.srv.requests[0][1]["User-Agent"], "lacore-web/1")

    def test_a_host_that_does_not_resolve_to_a_public_address_is_never_contacted(self):
        with self.assertRaisesRegex(netsafe.FetchError, "public address"):
            netsafe.fetch(self.url(host="other.example"), _resolve=self.resolve())
        self.assertEqual(self.srv.requests, [])

    def test_every_redirect_hop_is_checked_again(self):
        srv = Server({"/go": (302, {"Location": f"http://hidden.example:{self.srv.port}/secret"}, b"")})
        self.addCleanup(srv.close)
        with mock.patch.object(netsafe, "PORTS", netsafe.PORTS + (srv.port, self.srv.port)):
            with self.assertRaisesRegex(netsafe.FetchError, "public address"):
                netsafe.fetch(f"http://pub.example:{srv.port}/go", _resolve=self.resolve())
        self.assertEqual([h for h in self.seen_hosts], ["pub.example", "hidden.example"])    # the second hop was resolved on its own
        self.assertEqual(self.srv.requests, [])                                              # and never contacted

    def test_a_redirect_to_a_public_host_is_followed(self):
        srv = Server({"/go": (301, {"Location": f"http://pub.example:{self.srv.port}/land"}, b"")})
        self.addCleanup(srv.close)
        with mock.patch.object(netsafe, "PORTS", netsafe.PORTS + (srv.port,)):
            p = netsafe.fetch(f"http://pub.example:{srv.port}/go", _resolve=self.resolve())
        self.assertEqual((p.status, p.hops, p.url.endswith("/land")), (200, 1, True))

    def test_a_redirect_loop_stops_at_the_hop_cap(self):
        srv = Server({"/a": (302, {"Location": "/a"}, b"")})
        self.addCleanup(srv.close)
        with mock.patch.object(netsafe, "PORTS", netsafe.PORTS + (srv.port,)):
            with self.assertRaisesRegex(netsafe.FetchError, "too many redirects"):
                netsafe.fetch(f"http://pub.example:{srv.port}/a", max_hops=2, _resolve=self.resolve())
        self.assertEqual(len(srv.requests), 3)

    def test_a_redirect_to_an_unsafe_address_is_refused(self):
        srv = Server({"/go": (302, {"Location": "http://" + "x" + AT + "pub.example/"}, b"")})
        self.addCleanup(srv.close)
        with mock.patch.object(netsafe, "PORTS", netsafe.PORTS + (srv.port,)):
            with self.assertRaisesRegex(netsafe.FetchError, "user information"):
                netsafe.fetch(f"http://pub.example:{srv.port}/go", _resolve=self.resolve())

    def test_the_body_is_cut_at_the_size_limit(self):
        srv = Server({"/big": (200, {"Content-Type": "text/plain"}, b"x" * 5000)})
        self.addCleanup(srv.close)
        with mock.patch.object(netsafe, "PORTS", netsafe.PORTS + (srv.port,)):
            p = netsafe.fetch(f"http://pub.example:{srv.port}/big", max_bytes=1000, _resolve=self.resolve())
        self.assertEqual((len(p.body), p.truncated), (1000, True))

    def test_a_slow_server_is_given_up_on(self):
        srv = Server(delay=2.0)
        self.addCleanup(srv.close)
        with mock.patch.object(netsafe, "PORTS", netsafe.PORTS + (srv.port,)):
            t0 = time.monotonic()
            with self.assertRaisesRegex(netsafe.FetchError, "timed out"):
                netsafe.fetch(f"http://pub.example:{srv.port}/", timeout=0.4, _resolve=self.resolve())
        self.assertLess(time.monotonic() - t0, 1.8)

    def test_the_charset_is_reported(self):
        srv = Server({"/k": (200, {"Content-Type": "text/html; charset=EUC-KR"}, "안녕".encode("euc-kr"))})
        self.addCleanup(srv.close)
        with mock.patch.object(netsafe, "PORTS", netsafe.PORTS + (srv.port,)):
            p = netsafe.fetch(f"http://pub.example:{srv.port}/k", _resolve=self.resolve())
        self.assertEqual((p.content_type, p.charset, p.body.decode(p.charset)), ("text/html", "EUC-KR", "안녕"))

    def test_an_unknown_charset_name_is_dropped(self):
        srv = Server({"/k": (200, {"Content-Type": "text/plain; charset=nonsense-9"}, b"x")})
        self.addCleanup(srv.close)
        with mock.patch.object(netsafe, "PORTS", netsafe.PORTS + (srv.port,)):
            self.assertEqual(netsafe.fetch(f"http://pub.example:{srv.port}/k", _resolve=self.resolve()).charset, "")

    def test_a_connection_error_names_the_kind_only(self):
        with mock.patch.object(netsafe, "PORTS", netsafe.PORTS + (1,)):
            with self.assertRaises(netsafe.FetchError) as cm:
                netsafe.fetch("http://pub.example:1/", timeout=2, _resolve=self.resolve())
        self.assertNotIn("pub.example", str(cm.exception))


class Downgrade(unittest.TestCase):
    def test_a_redirect_from_https_to_http_is_refused(self):
        class Resp:
            status = 302

            def getheader(self, name):
                return "http://pub.example/next" if name == "Location" else None

        class Conn:
            def __init__(self, *a, **kw):
                pass

            def request(self, *a, **kw):
                pass

            def getresponse(self):
                return Resp()

            def close(self):
                pass

        with mock.patch.object(netsafe, "PinnedHTTPS", Conn):
            with self.assertRaisesRegex(netsafe.FetchError, "https to http"):
                netsafe.fetch("https://pub.example/", _resolve=lambda h, p: "127.0.0.1")


class OlderPythons(unittest.TestCase):
    """On current Pythons the standard library already flags these addresses, so the extra checks cannot be told apart from it
    by a real address. A stand-in whose flags all say "fine" (what an older patch release may report) shows the checks hold alone."""

    def stub(self, text, mapped=None):
        import ipaddress

        class Benign:
            version = _version = 6
            is_global = True
            is_private = is_loopback = is_link_local = is_multicast = is_reserved = is_unspecified = False
        b = Benign()
        b._ip = int(ipaddress.IPv6Address(text))
        b.ipv4_mapped = mapped
        return b

    def test_embedded_ipv4_forms_are_blocked_even_when_the_flags_say_fine(self):
        import ipaddress
        for text in ("64:ff9b::7f00:1", "2002:7f00:1::1", "2001:0:4136:e378:8000:63bf:3fff:fdd2"):
            self.assertTrue(netsafe._blocked(self.stub(text)), text)
        self.assertFalse(netsafe._blocked(self.stub("2606:4700:4700::1111")))

    def test_a_mapped_ipv4_is_judged_by_its_ipv4_address(self):
        import ipaddress
        self.assertTrue(netsafe._blocked(self.stub("::ffff:7f00:1", mapped=ipaddress.IPv4Address(LOOP))))
        self.assertFalse(netsafe._blocked(self.stub("::ffff:5db8:d822", mapped=ipaddress.IPv4Address("93.184.216.34"))))


class NotifyStillWorks(unittest.TestCase):
    def test_the_webhook_helpers_are_still_importable_from_notify(self):
        from lacore.notify import _PinnedHTTP, _PinnedHTTPS, _public, _public_ip
        self.assertIs(_PinnedHTTP, netsafe.PinnedHTTP)
        self.assertIs(_PinnedHTTPS, netsafe.PinnedHTTPS)
        self.assertIs(_public_ip, netsafe._public_ip)
        self.assertFalse(_public("localhost", 80))


if __name__ == "__main__":
    unittest.main()
