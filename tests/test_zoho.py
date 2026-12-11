"""Zoho Mail provider: sign-in, sending and replying, reading the inbox
without touching it, matching bounces, and failing loudly."""

import json
import time
from types import SimpleNamespace

import httpx
import pytest

from sellbird.integrations import zoho
from sellbird.integrations.mail_provider import get_mail_provider, NATIVE_PROVIDERS
from sellbird.integrations.zoho import (
    ZohoError,
    ZohoProvider,
    exchange_code,
    html_to_text,
    parse_header_block,
    region_domain,
    run_auth_flow,
)

ME = "owner@sender.example"


class Env:
    zoho_client_id = "1000.CLIENT"
    zoho_client_secret = "secret"
    zoho_region = "in"


def ok(data):
    return httpx.Response(200, json={"status": {"code": 200, "description": "success"}, "data": data})


def now_ms(days_ago=0.0):
    return str(int((time.time() - days_ago * 86400) * 1000))


class Zoho:
    """A tiny fake of the Zoho accounts server and Mail API."""

    def __init__(self):
        self.requests = []
        self.inbox = []          # list-view items, newest first
        self.contents = {}       # messageId -> HTML
        self.headers = {}        # messageId -> raw header text
        self.fail = {}           # (method, path suffix) -> status
        self.send_data = {"messageId": "900"}
        self.address = ME

    def __call__(self, request: httpx.Request):
        self.requests.append(request)
        path, method = request.url.path, request.method
        for (m, suffix), status in self.fail.items():
            if m == method and path.endswith(suffix):
                return httpx.Response(status, json={
                    "status": {"code": status, "description": "boom"},
                    "data": {"errorCode": "BOOM"}})
        if request.url.host.startswith("accounts."):
            return httpx.Response(200, json={"access_token": "at-1", "expires_in": 3600})
        if path == "/api/accounts":
            return ok([{"accountId": "42", "type": "ZOHO_ACCOUNT",
                        "primaryEmailAddress": self.address.title()}])
        if path == "/api/accounts/42/folders":
            return ok([{"folderId": "7", "path": "/Inbox", "folderType": "Inbox"},
                       {"folderId": "8", "path": "/Sent", "folderType": "Sent"},
                       {"folderId": "9", "path": "/Inbox/test", "folderType": "Inbox"}])
        if path == "/api/accounts/42/messages" and method == "POST":
            return ok(self.send_data)
        if path.startswith("/api/accounts/42/messages/") and method == "POST":
            return ok({"messageId": "901", "threadId": "t5"})
        if path == "/api/accounts/42/messages/view":
            start = int(request.url.params.get("start", 1)) - 1
            limit = int(request.url.params.get("limit", 10))
            return ok(self.inbox[start:start + limit])
        if path.endswith("/content"):
            mid = path.split("/")[-2]
            return ok({"messageId": mid, "content": self.contents.get(mid, "<div>hi</div>")})
        if path.endswith("/header"):
            mid = path.split("/")[-2]
            if mid not in self.headers:
                return httpx.Response(404, json={"status": {"code": 404}, "data": {}})
            return ok({"headerContent": self.headers[mid]})
        return httpx.Response(404, json={"status": {"code": 404}, "data": {}})


@pytest.fixture(autouse=True)
def token_file(tmp_path, monkeypatch):
    path = tmp_path / "zoho_token.json"
    path.write_text(json.dumps({"refresh_token": "rt-1", "region": "in"}))
    from sellbird import workspace_home
    home = workspace_home.Home.for_root(tmp_path)
    home = workspace_home.Home(**{**home.__dict__, "zoho_token_file": path})
    monkeypatch.setattr(zoho, "current_home", lambda: home)
    return path


def config(email=ME, logo=""):
    return SimpleNamespace(
        persona=SimpleNamespace(email=email, name="Owner", company="Acme"),
        channels=SimpleNamespace(email=SimpleNamespace(
            provider="zoho", signature=SimpleNamespace(logo=logo))),
    )


@pytest.fixture
def fake():
    return Zoho()


@pytest.fixture
def provider(fake):
    return ZohoProvider(config(), Env(), transport=httpx.MockTransport(fake))


def test_registered_as_native_provider():
    assert "zoho" in NATIVE_PROVIDERS
    p = get_mail_provider(config(), Env())
    assert isinstance(p, ZohoProvider)
    assert p.carries_headers is False


def test_regions_map_to_zoho_domains():
    assert region_domain("in") == "zoho.in"
    assert region_domain("com.au") == "zoho.com.au"
    assert region_domain("ca") == "zohocloud.ca"
    assert region_domain("") == "zoho.com"
    with pytest.raises(ZohoError):
        region_domain("mars")


def test_is_configured_needs_keys_and_token(token_file):
    assert ZohoProvider(config(), Env()).is_configured()
    class NoSecret(Env):
        zoho_client_secret = ""
    assert not ZohoProvider(config(), NoSecret()).is_configured()
    token_file.unlink()
    assert not ZohoProvider(config(), Env()).is_configured()


@pytest.mark.asyncio
async def test_send_new_email_uses_region_and_zoho_auth_header(provider, fake):
    fake.send_data = {"messageId": "900", "mailId": "<abc@mail.zoho.example>"}
    result = await provider.send_email("buyer@example.com", "Hi", "Hello there")
    assert result.ok
    assert result.message_id == "<abc@mail.zoho.example>"
    send = [r for r in fake.requests if r.url.path == "/api/accounts/42/messages"][0]
    assert send.url.host == "mail.zoho.in"
    assert send.headers["Authorization"] == "Zoho-oauthtoken at-1"
    body = json.loads(send.content)
    assert body["fromAddress"] == ME
    assert body["toAddress"] == "buyer@example.com"
    assert body["mailFormat"] == "plaintext"
    assert body["content"] == "Hello there"
    token_call = [r for r in fake.requests if r.url.host == "accounts.zoho.in"][0]
    assert b"grant_type=refresh_token" in token_call.content


@pytest.mark.asyncio
async def test_send_reads_message_id_from_sent_copy(provider, fake):
    fake.headers["900"] = "Message-ID: <sent1@mail.zoho.example>\nSubject: Hi\n"
    result = await provider.send_email("buyer@example.com", "Hi", "Hello")
    assert result.ok and result.message_id == "<sent1@mail.zoho.example>"
    assert any(r.url.path == "/api/accounts/42/folders/8/messages/900/header"
               for r in fake.requests)


@pytest.mark.asyncio
async def test_send_without_any_message_id_still_succeeds(provider, fake):
    result = await provider.send_email("buyer@example.com", "Hi", "Hello")
    assert result.ok and result.message_id == "zoho:900"


@pytest.mark.asyncio
async def test_reply_uses_reply_action(provider, fake):
    result = await provider.send_email("buyer@example.com", "Re: Hi", "Thanks", thread_ref="555")
    assert result.ok and result.thread_ref == "t5"
    reply = [r for r in fake.requests if r.url.path == "/api/accounts/42/messages/555"][0]
    assert json.loads(reply.content)["action"] == "reply"


@pytest.mark.asyncio
async def test_reply_to_missing_message_sends_new(provider, fake):
    fake.fail[("POST", "/messages/555")] = 404
    result = await provider.send_email("buyer@example.com", "Re: Hi", "Thanks", thread_ref="555")
    assert result.ok
    assert any(r.url.path == "/api/accounts/42/messages" for r in fake.requests)


@pytest.mark.asyncio
async def test_reply_5xx_is_uncertain_and_not_resent(provider, fake):
    fake.fail[("POST", "/messages/555")] = 502
    result = await provider.send_email("buyer@example.com", "Re: Hi", "Thanks", thread_ref="555")
    assert not result.ok and result.uncertain
    assert not any(r.url.path == "/api/accounts/42/messages" for r in fake.requests)


@pytest.mark.asyncio
async def test_send_4xx_fails_cleanly(provider, fake):
    fake.fail[("POST", "/api/accounts/42/messages")] = 400
    result = await provider.send_email("buyer@example.com", "Hi", "Hello")
    assert not result.ok and not result.uncertain
    assert "BOOM" in result.error


@pytest.mark.asyncio
async def test_send_refuses_wrong_account(fake):
    p = ZohoProvider(config(email="someone@sender.example"), Env(),
                     transport=httpx.MockTransport(fake))
    result = await p.send_email("buyer@example.com", "Hi", "Hello")
    assert not result.ok and "sellbird zoho auth" in result.error
    assert not any(r.method == "POST" and r.url.path.startswith("/api/") for r in fake.requests)


@pytest.mark.asyncio
async def test_custom_headers_refused(provider):
    result = await provider.send_email("buyer@example.com", "Hi", "x",
                                       headers=[("List-Unsubscribe", "<mailto:x@example.com>")])
    assert not result.ok


@pytest.mark.asyncio
async def test_logo_signature_holds_email(fake, tmp_path):
    logo = tmp_path / "logo.png"
    logo.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
    p = ZohoProvider(config(logo=str(logo)), Env(), transport=httpx.MockTransport(fake))
    result = await p.send_email("buyer@example.com", "Hi", "x")
    assert not result.ok and result.error.startswith("signature:")
    assert fake.requests == []


@pytest.mark.asyncio
async def test_429_is_retried_once(provider, fake, monkeypatch):
    calls = {"n": 0}
    inner = fake.__call__

    def flaky(request):
        if request.url.path == "/api/accounts/42/messages" and calls["n"] == 0:
            calls["n"] += 1
            return httpx.Response(429, headers={"Retry-After": "0"})
        return inner(request)
    p = ZohoProvider(config(), Env(), transport=httpx.MockTransport(flaky))
    result = await p.send_email("buyer@example.com", "Hi", "x")
    assert result.ok and calls["n"] == 1


@pytest.mark.asyncio
async def test_get_replies_reads_last_week_and_skips_own(provider, fake):
    fake.inbox = [
        {"messageId": "1", "folderId": "7", "fromAddress": "buyer@example.com",
         "sender": "Buyer", "subject": "Re: Hi", "receivedTime": now_ms(0.1)},
        {"messageId": "2", "folderId": "7", "fromAddress": ME, "subject": "note",
         "receivedTime": now_ms(0.2)},
        {"messageId": "3", "folderId": "7", "fromAddress": "&lt;MAILER-DAEMON@mx.example.net&gt;",
         "subject": "Undeliverable: Hi", "receivedTime": now_ms(1)},
        {"messageId": "4", "folderId": "7", "fromAddress": "old@example.com",
         "subject": "old", "receivedTime": now_ms(9)},
    ]
    fake.contents["1"] = ("<div>Sounds good, call me.<br>Thursday?</div>"
                          "<blockquote><div>Original pitch</div></blockquote>")
    fake.headers["1"] = "Message-ID: <r1@example.com>\nIn-Reply-To: <abc@mail.zoho.example>\n"
    fake.headers["3"] = "In-Reply-To: <abc@mail.zoho.example>\n"
    replies = await provider.get_replies()
    assert [m.provider_id for m in replies] == ["zoho:1", "zoho:3"]
    reply, bounce = replies
    assert reply.from_email == "buyer@example.com"
    assert "Sounds good, call me.\nThursday?" in reply.body
    assert "> Original pitch" in reply.body
    assert reply.message_id == "<r1@example.com>"
    assert reply.in_reply_to == "<abc@mail.zoho.example>"
    assert reply.thread_ref == "1" and not reply.is_bounce
    assert bounce.is_bounce and bounce.from_email == "mailer-daemon@mx.example.net"
    # Never touches the mail: only GETs.
    assert all(r.method == "GET" for r in fake.requests if r.url.host.startswith("mail."))
    # Uses the real Inbox, not a user folder of type Inbox.
    view = [r for r in fake.requests if r.url.path.endswith("/messages/view")][0]
    assert view.url.params["folderId"] == "7"


@pytest.mark.asyncio
async def test_bodies_are_cached_across_cycles(provider, fake):
    fake.inbox = [{"messageId": "1", "folderId": "7", "fromAddress": "buyer@example.com",
                   "subject": "Re", "receivedTime": now_ms(0.1)}]
    await provider.get_replies()
    await provider.get_replies()
    assert sum(r.url.path.endswith("/content") for r in fake.requests) == 1


@pytest.mark.asyncio
async def test_get_replies_pages_through_inbox(provider, fake):
    fake.inbox = [{"messageId": str(i), "folderId": "7", "fromAddress": f"p{i}@example.com",
                   "subject": "Re", "receivedTime": now_ms(0.01 * i)} for i in range(1, 6)]
    replies = await provider.get_replies(limit=2)
    assert len(replies) == 5


@pytest.mark.asyncio
async def test_get_replies_refuses_partial_read(provider, fake, monkeypatch):
    monkeypatch.setattr(zoho, "MAX_INBOX_PAGES", 2)
    fake.inbox = [{"messageId": str(i), "folderId": "7", "fromAddress": f"p{i}@example.com",
                   "subject": "Re", "receivedTime": now_ms(0)} for i in range(1, 8)]
    with pytest.raises(ZohoError, match="partial read"):
        await provider.get_replies(limit=2)


@pytest.mark.asyncio
async def test_get_replies_fails_loudly_on_api_error(provider, fake):
    fake.fail[("GET", "/messages/view")] = 500
    with pytest.raises(ZohoError):
        await provider.get_replies()


@pytest.mark.asyncio
async def test_missing_token_says_how_to_fix(token_file, fake):
    token_file.unlink()
    p = ZohoProvider(config(), Env(), transport=httpx.MockTransport(fake))
    with pytest.raises(ZohoError, match="sellbird zoho auth"):
        await p.get_replies()


@pytest.mark.asyncio
async def test_test_connection(provider):
    good, detail = await provider.test_connection()
    assert good and detail == f"Connected as {ME}"


@pytest.mark.asyncio
async def test_test_connection_bad_region(fake):
    class Bad(Env):
        zoho_region = "mars"
    good, detail = await ZohoProvider(config(), Bad(), transport=httpx.MockTransport(fake)).test_connection()
    assert not good and "ZOHO_REGION" in detail


def test_exchange_code_saves_token(fake):
    saved = {}
    def handler(request):
        if request.url.host == "accounts.zoho.in":
            assert b"grant_type=authorization_code" in request.content
            return httpx.Response(200, json={"access_token": "at", "refresh_token": "rt-new"})
        return fake(request)
    assert exchange_code("id", "secret", "in", "code", save=saved.update,
                         expected_address=ME, transport=httpx.MockTransport(handler))
    assert saved["refresh_token"] == "rt-new" and saved["region"] == "in"


def test_exchange_code_refuses_wrong_account(fake):
    saved = {}
    fake.address = "other@sender.example"
    def handler(request):
        if request.url.host == "accounts.zoho.in":
            return httpx.Response(200, json={"access_token": "at", "refresh_token": "rt"})
        return fake(request)
    assert not exchange_code("id", "secret", "in", "code", save=saved.update,
                             expected_address=ME, transport=httpx.MockTransport(handler))
    assert saved == {}


def test_exchange_code_rejected(capsys):
    def handler(request):
        return httpx.Response(200, json={"error": "invalid_code"})
    assert not exchange_code("id", "secret", "in", "code", save=lambda d: None,
                             transport=httpx.MockTransport(handler))
    assert "expired" in capsys.readouterr().out


def test_auth_flow_needs_keys_and_a_code(capsys):
    assert not run_auth_flow("", "", "in")
    assert not run_auth_flow("id", "secret", "in", read_code=lambda _: "")
    def no_tty(_):
        raise EOFError
    assert not run_auth_flow("id", "secret", "in", read_code=no_tty)
    assert "own terminal" in capsys.readouterr().out


def test_html_to_text_and_headers():
    assert html_to_text("<p>One</p><p>Two&nbsp;</p>") == "One\nTwo"
    assert html_to_text("") == ""
    h = parse_header_block("Message-ID: <a@b.example>\nSubject: long\n  folded\nIn-Reply-To: <x@y.example>")
    assert h["message-id"] == "<a@b.example>"
    assert h["subject"] == "long folded"
    assert h["in-reply-to"] == "<x@y.example>"
    assert parse_header_block({"Message-ID": ["<a@b.example>"]})["message-id"] == "<a@b.example>"
