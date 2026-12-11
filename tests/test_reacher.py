"""A self-hosted Reacher as an address verifier: tried first, mapped to
Sellbird's statuses, and an unsure answer falls through."""

import json
from types import SimpleNamespace as N

import httpx
import pytest

from sellbird.integrations import email_finder
from sellbird.integrations.email_finder import _verify_candidate, verify_reacher


def reacher(answer: dict, seen: list | None = None, status: int = 200):
    real = httpx.AsyncClient

    def handler(request):
        if seen is not None:
            seen.append(request)
        return httpx.Response(status, json=answer)

    def client(*args, **kwargs):
        kwargs.pop("transport", None)
        return real(*args, transport=httpx.MockTransport(handler), **kwargs)
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize("answer,status,catch_all", [
    ({"is_reachable": "safe", "smtp": {"is_catch_all": False}}, "valid", False),
    ({"is_reachable": "invalid", "smtp": {"is_catch_all": False}}, "invalid", False),
    ({"is_reachable": "risky", "smtp": {"is_catch_all": True}}, "catch_all", True),
    ({"is_reachable": "risky", "smtp": {"is_catch_all": False}}, "unknown", False),
    ({"is_reachable": "unknown", "smtp": {"type": "SmtpError"}}, "unknown", False),
])
async def test_reacher_verdicts(monkeypatch, answer, status, catch_all):
    seen = []
    monkeypatch.setattr(email_finder.httpx, "AsyncClient", reacher(answer, seen))
    verdict = await verify_reacher("jo@example.com", "http://reacher.test:8080/", "s3")
    assert verdict == {"status": status, "catch_all": catch_all}
    req = seen[0]
    assert req.method == "POST" and str(req.url) == "http://reacher.test:8080/v0/check_email"
    assert json.loads(req.content) == {"to_email": "jo@example.com"}
    assert req.headers["x-reacher-secret"] == "s3"


@pytest.mark.asyncio
async def test_reacher_down_is_none(monkeypatch):
    monkeypatch.setattr(email_finder.httpx, "AsyncClient", reacher({}, status=503))
    assert await verify_reacher("jo@example.com", "http://reacher.test:8080") is None


def env(**kw):
    base = dict(reacher_url="http://reacher.test:8080", reacher_secret="",
                reoon_api_key="", zerobounce_api_key="")
    return N(**{**base, **kw})


@pytest.mark.asyncio
@pytest.mark.parametrize("mx", ["google", "other"])
async def test_reacher_goes_first_and_settles_it(monkeypatch, mx):
    calls = []

    async def fake_reacher(email, url, secret=""):
        calls.append("reacher")
        return {"status": "valid", "catch_all": False}

    async def fake_reoon(email, key):
        calls.append("reoon")
        return {"status": "invalid", "catch_all": False}
    monkeypatch.setattr(email_finder, "verify_reacher", fake_reacher)
    monkeypatch.setattr(email_finder, "verify_reoon", fake_reoon)
    monkeypatch.setattr(email_finder, "_hunter_api_key", lambda: "")
    assert await _verify_candidate("jo@example.com", mx, env(reoon_api_key="k")) == ("verified", False)
    assert calls == ["reacher"]


@pytest.mark.asyncio
async def test_unsure_reacher_falls_through(monkeypatch):
    async def fake_reacher(email, url, secret=""):
        return {"status": "unknown", "catch_all": False}

    async def fake_reoon(email, key):
        return {"status": "safe", "catch_all": False}
    monkeypatch.setattr(email_finder, "verify_reacher", fake_reacher)
    monkeypatch.setattr(email_finder, "verify_reoon", fake_reoon)
    monkeypatch.setattr(email_finder, "_hunter_api_key", lambda: "")
    assert await _verify_candidate("jo@example.com", "google", env(reoon_api_key="k")) == ("verified", False)


@pytest.mark.asyncio
async def test_catch_all_from_reacher_is_risky(monkeypatch):
    async def fake_reacher(email, url, secret=""):
        return {"status": "catch_all", "catch_all": True}
    monkeypatch.setattr(email_finder, "verify_reacher", fake_reacher)
    monkeypatch.setattr(email_finder, "_hunter_api_key", lambda: "")
    assert await _verify_candidate("jo@example.com", "google", env()) == ("risky", True)


def test_env_reads_reacher(monkeypatch):
    from sellbird.config import load_env
    monkeypatch.setenv("REACHER_URL", " http://localhost:8080 ")
    monkeypatch.setenv("REACHER_SECRET", "")
    assert load_env().reacher_url == "http://localhost:8080"
