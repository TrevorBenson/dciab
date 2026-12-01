"""hack/fetch_crds.py retries the failures a second try can fix (lab run 46589885522 failed on
one HTTP 618 "jwt:expired" from GitHub's release download) and nothing else."""
import importlib.util
import io
import urllib.error
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("fetch_crds", ROOT / "hack" / "fetch_crds.py")
fetch_crds = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fetch_crds)


def _http(code, reason="x"):
    return urllib.error.HTTPError("https://example.invalid/f", code, reason, {}, io.BytesIO())


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _fake(monkeypatch, outcomes):
    calls = []

    def urlopen(url, timeout):
        calls.append(url)
        o = outcomes.pop(0)
        if isinstance(o, BaseException):
            raise o
        return _Resp(o)
    monkeypatch.setattr(fetch_crds.urllib.request, "urlopen", urlopen)
    return calls


@pytest.mark.parametrize("first", [_http(618, "jwt:expired"), _http(502), _http(429), _http(408),
                                   urllib.error.URLError("reset"), TimeoutError("slow")])
def test_retries_what_another_try_can_fix(monkeypatch, first):
    calls = _fake(monkeypatch, [first, b"crd"])
    slept = []
    assert fetch_crds.download("https://example.invalid/f", sleep=slept.append) == b"crd"
    assert len(calls) == 2 and slept == [fetch_crds.RETRY_DELAY]


@pytest.mark.parametrize("code", [403, 404])
def test_fails_at_once_on_a_client_error(monkeypatch, code):
    calls = _fake(monkeypatch, [_http(code), b"never"])
    with pytest.raises(urllib.error.HTTPError):
        fetch_crds.download("https://example.invalid/f", sleep=lambda s: None)
    assert len(calls) == 1


def test_gives_up_after_its_retries(monkeypatch):
    calls = _fake(monkeypatch, [_http(618, "jwt:expired")] * fetch_crds.RETRIES)
    with pytest.raises(urllib.error.HTTPError):
        fetch_crds.download("https://example.invalid/f", sleep=lambda s: None)
    assert len(calls) == fetch_crds.RETRIES
