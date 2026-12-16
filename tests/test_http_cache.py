import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import requests

from tools import net
from tools.settings import DEFAULT_CACHE_TTL


class FakeSession:
    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return "cached"


def fake_module(session_cls=FakeSession):
    return types.SimpleNamespace(CachedSession=session_cls)


class CachedGetTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        patches = [mock.patch.object(net, "_session", None), mock.patch.object(net, "CACHE_PATH", Path(self.dir.name) / "http"),
                   mock.patch.dict(os.environ, {}, clear=False)]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        os.environ.pop("AI_JOB_SEARCH_HTTP_CACHE", None)
        os.environ.pop("AI_JOB_SEARCH_HTTP_CACHE_TTL", None)

    def test_plain_requests_when_library_missing(self):
        with mock.patch.dict(sys.modules, {"requests_cache": None}):
            self.assertIs(net.cached_get(), requests.get)

    def test_plain_requests_when_disabled(self):
        os.environ["AI_JOB_SEARCH_HTTP_CACHE"] = "off"
        with mock.patch.dict(sys.modules, {"requests_cache": fake_module()}):
            self.assertIs(net.cached_get(), requests.get)

    def test_zero_ttl_bypasses_cache(self):
        with mock.patch.dict(sys.modules, {"requests_cache": fake_module()}):
            self.assertIs(net.cached_get(0), requests.get)

    def test_cached_session_gets_per_call_expiry(self):
        with mock.patch.dict(sys.modules, {"requests_cache": fake_module()}):
            getter = net.cached_get(120)
            self.assertEqual(getter("https://x", timeout=5), "cached")
            self.assertEqual(net._session.calls, [("https://x", {"expire_after": 120, "timeout": 5})])

    def test_default_ttl_comes_from_environment(self):
        os.environ["AI_JOB_SEARCH_HTTP_CACHE_TTL"] = "90"
        self.assertEqual(net.default_cache_ttl(), 90.0)
        os.environ["AI_JOB_SEARCH_HTTP_CACHE_TTL"] = "junk"
        self.assertEqual(net.default_cache_ttl(), DEFAULT_CACHE_TTL)

    def test_get_with_retry_uses_cached_getter(self):
        with mock.patch.dict(sys.modules, {"requests_cache": fake_module()}):
            class Ok(str):
                status_code = 200
            net._session = None
            session_get = mock.Mock(return_value=Ok("body"))
            with mock.patch.object(net, "cached_get", return_value=session_get) as factory:
                net.get_with_retry("https://x", cache_ttl=60)
            factory.assert_called_once_with(60)
            session_get.assert_called_once()


if __name__ == "__main__":
    unittest.main()
