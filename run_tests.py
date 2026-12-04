"""Minimal test runner supporting plain functions and unittest classes.

The project ships with only the Python standard library.  Run everything with::

    python3 -I run_tests.py            # all tests
    python3 -I run_tests.py http       # only labels containing "http"
"""

import importlib.util
import os
import sys
import traceback
import unittest

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
TESTS_DIR = os.path.join(PROJECT_DIR, "tests")
for path in (PROJECT_DIR, TESTS_DIR):
    if path not in sys.path:
        sys.path.insert(0, path)


def load_module(path):
    name = "testmod_" + os.path.splitext(os.path.basename(path))[0]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def collect(module):
    """Yield (label, callable) for module-level test functions and TestCases."""
    for name in sorted(dir(module)):
        if not name.startswith("test_"):
            continue
        func = getattr(module, name)
        if callable(func):
            yield f"{name}", func
    for name in sorted(dir(module)):
        cls = getattr(module, name)
        if not isinstance(cls, type) or not issubclass(cls, unittest.TestCase):
            continue
        if cls is unittest.TestCase:
            continue
        for method_name in sorted(m for m in dir(cls) if m.startswith("test_")):
            yield f"{name}.{method_name}", _make_case(cls, method_name)


def _make_case(cls, method_name):
    def run():
        case = cls(method_name)
        case.setUp()
        try:
            getattr(case, method_name)()
        finally:
            case.tearDown()
    run.__name__ = method_name
    return run


def main(selected=None):
    files = sorted(
        f for f in os.listdir(TESTS_DIR)
        if f.startswith("test_") and f.endswith(".py")
    )
    failures = []
    passed = 0
    for filename in files:
        module = load_module(os.path.join(TESTS_DIR, filename))
        for name, func in collect(module):
            label = f"{filename}::{name}"
            if selected and selected not in label:
                continue
            try:
                func()
            except Exception:
                failures.append((label, traceback.format_exc()))
                print(f"FAIL  {label}")
            else:
                passed += 1
                print(f"ok    {label}")
    print()
    if failures:
        print(f"{len(failures)} failed, {passed} passed\n")
        for label, trace in failures:
            print(f"--- {label} ---")
            print(trace)
        return 1
    print(f"{passed} passed")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else None))
