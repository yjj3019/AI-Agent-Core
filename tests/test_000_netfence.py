"""Tests may not reach the network. Imported first (the name sorts first), so the fence is up before any other test module
loads: a test that resolves a real host name fails at once with a clear message instead of passing on a developer's laptop
and hanging in a closed network. Loopback is allowed. LACORE_TESTS_ALLOW_NETWORK=1 lifts the fence."""
import os
import socket
import unittest

_real_getaddrinfo = socket.getaddrinfo
_ALLOWED = {"localhost", "127.0.0.1", "::1", "0.0.0.0", "", None}


def _fenced(host, *args, **kwargs):
    name = host.decode("ascii", "replace") if isinstance(host, bytes) else host
    if name in _ALLOWED or name == "[::1]":
        return _real_getaddrinfo(host, *args, **kwargs)
    raise socket.gaierror(socket.EAI_NONAME, f"network fence: a test tried to resolve {name!r}; use 127.0.0.1 or a fake")


if os.environ.get("LACORE_TESTS_ALLOW_NETWORK") != "1":
    socket.getaddrinfo = _fenced


class NetworkFenceTests(unittest.TestCase):
    @unittest.skipIf(os.environ.get("LACORE_TESTS_ALLOW_NETWORK") == "1", "the fence is lifted")
    def test_a_real_host_name_does_not_resolve_and_loopback_does(self):
        with self.assertRaises(socket.gaierror) as cm:
            socket.getaddrinfo("example.com", 80)
        self.assertIn("network fence", str(cm.exception))
        self.assertTrue(socket.getaddrinfo("127.0.0.1", 80))
        self.assertTrue(socket.getaddrinfo("localhost", 80))


if __name__ == "__main__":
    unittest.main()
