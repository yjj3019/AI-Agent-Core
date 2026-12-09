"""Module-level functions for tests that run a tool in a separate process (they must be importable and picklable)."""
import time


def add(a, b):
    return a + b


def sleep_long():
    time.sleep(60)
    return "never"


def fail():
    raise KeyError("boom")
