"""The tests talk to servers on this machine only, so the proxy variables of whoever runs them are removed, in this one place.

A full run (`python -m unittest discover -s tests`) imports every test file before the first test starts, and this one first.
A single file run on its own does not load it: unset the variables yourself there.
"""
import os
import unittest

_PROXY = ("http_proxy", "https_proxy", "all_proxy")
for _name in [k for k in os.environ if k.lower() in _PROXY]:
    del os.environ[_name]


class NoProxy(unittest.TestCase):
    def test_no_proxy_variable_reaches_the_tests(self):
        self.assertEqual([k for k in os.environ if k.lower() in _PROXY], [])


if __name__ == "__main__":
    unittest.main()
