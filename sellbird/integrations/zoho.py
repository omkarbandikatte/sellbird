"""Zoho Mail mailbox provider — the Zoho Mail REST API, no SDK.

Zoho's free plan has no IMAP or SMTP, so the SMTP+IMAP provider can't use a
free Zoho mailbox. Its REST API works on the free plan, and this provider
uses that instead.

Setup (one-time):
1. https://api-console.zoho.com (or .in, .eu, ... for your data centre) →
   Add Client → Self Client → Create. Copy the Client ID and Client Secret
   into .env as ZOHO_CLIENT_ID / ZOHO_CLIENT_SECRET, and set ZOHO_REGION to
   your data centre (com, eu, in, com.au, jp, ca, sa or uk).
2. Run ``sellbird zoho auth`` in your own terminal. It prints the scopes to
   paste into the console's Generate Code tab, then asks for the code
   (hidden) and stores the refresh token in data/zoho_token.json (mode 600).
   Revoke it any time by deleting the Self Client in the API console.

Sellbird never marks your mail read or moves it: it reads the last 7 days of
the inbox and remembers what it has handled. Mail is sent as the signed-in
account's primary address. Zoho can't add custom headers, so List-Unsubscribe
isn't set (carries_headers is False), and a logo signature isn't supported:
with channels.email.signature.logo set, email waits in the Outbox.
"""

import asyncio
import getpass
import json
import logging
import re
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

import httpx
from bs4 import BeautifulSoup

from sellbird.paths import PROJECT_ROOT
from sellbird.workspace_home import current_home
from sellbird.integrations.mail_provider import (
    InboundMessage,
    MailIdentity,
    MailProvider,
    SendResult,
    TokenSource,
    identity_from_config,
    looks_like_bounce,
    missing_token_text,
    save_if_signed_in_as,
)
from sellbird.integrations.signature import SignatureError, load_signature

logger = logging.getLogger("sellbird.zoho")

TOKEN_FILE = PROJECT_ROOT / "data" / "zoho_token.json"
SCOPE = "ZohoMail.accounts.READ,ZohoMail.folders.READ,ZohoMail.messages.ALL"
# Zoho data centres: the region in ZOHO_REGION -> the domain both its
# accounts server and its Mail API live under.
REGIONS = {
    "com": "zoho.com",
    "eu": "zoho.eu",
    "in": "zoho.in",
    "com.au": "zoho.com.au",
    "au": "zoho.com.au",
    "jp": "zoho.jp",
    "ca": "zohocloud.ca",
    "sa": "zoho.sa",
    "uk": "zoho.uk",
}
REPLY_WINDOW_DAYS = 7
PAGE_SIZE = 100
# Inbox pages read per cycle. More than this and the read fails, and sending
# is held, rather than acting on a partial inbox.
MAX_INBOX_PAGES = 20
MAX_RETRY_AFTER_SECONDS = 10
# Bodies and headers already fetched, by Zoho messageId: each cycle re-lists
# the last week, and fetching every body again would be one call per email.
MAX_CACHED = 2000

TIMEOUT = httpx.Timeout(connect=10.0, read=30.0, write=30.0, pool=10.0)

_BLOCKS = ["p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "table"]
_MESSAGE_ID = re.compile(r"^\s*<[^<>\s]+@[^<>\s]+>\s*$")


class ZohoError(RuntimeError):
    """`uncertain`: the request may have been processed (read/write timeout,
    dropped connection, 5xx), so a caller that must not repeat it can't assume
    it failed."""

    def __init__(self, message: str = "", uncertain: bool = False):
        super().__init__(message)
        self.uncertain = uncertain


def region_domain(region: str) -> str:
    """The Zoho domain for a ZOHO_REGION value. Raises ZohoError for one
    Zoho doesn't have, rather than quietly signing in at the wrong one."""
    key = (region or "com").strip().lower().lstrip(".")
    if key.startswith("zoho."):
        key = key[len("zoho."):]
    if key not in REGIONS:
        raise ZohoError(
            f"ZOHO_REGION '{region}' isn't a Zoho data centre. Use one of: "
            + ", ".join(k for k in REGIONS if k != "au"))
    return REGIONS[key]


def accounts_url(region: str) -> str:
    return f"https://accounts.{region_domain(region)}"


def mail_url(region: str) -> str:
    return f"https://mail.{region_domain(region)}"


def _load_token() -> dict | None:
    token_file = current_home().zoho_token_file
    try:
        if token_file.is_file():
            data = json.loads(token_file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("refresh_token"):
                return data
    except (OSError, json.JSONDecodeError) as e:
        logger.warning(f"Could not read Zoho token file: {e}")
    return None


def _save_token(data: dict):
    token_file = current_home().zoho_token_file
    token_file.parent.mkdir(parents=True, exist_ok=True)
    token_file.write_text(json.dumps(data, indent=2), encoding="utf-8")
    try:
        token_file.chmod(0o600)
    except OSError:
        pass


def html_to_text(html: str) -> str:
    """A Zoho message body (always HTML) as plain text, paragraphs kept."""
    if not html:
        return ""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "head"]):
        tag.decompose()
    for br in soup.find_all("br"):
        br.replace_with("\n")
    # Block elements end a line; inline ones (b, a, span) don't.
    for block in soup.find_all(_BLOCKS):
        block.append("\n")
    # Zoho marks quoted mail with blockquote; ">" lets strip_quoted_reply cut it.
    for quote in soup.find_all("blockquote"):
        lines = quote.get_text("").strip().split("\n")
        quote.replace_with("\n" + "\n".join("> " + l for l in lines) + "\n")
    text = soup.get_text("")
    text = re.sub(r"[ \t\xa0]+\n", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def parse_header_block(raw) -> dict:
    """Raw RFC 822 header text (folded lines allowed) as a lowercase dict.
    Zoho may also answer with a dict of header name -> value or list."""
    if isinstance(raw, dict):
        out = {}
        for k, v in raw.items():
            if isinstance(v, list):
                v = v[0] if v else ""
            out[str(k).lower()] = str(v).strip()
        return out
    out: dict = {}
    name = None
    for line in str(raw or "").replace("\r\n", "\n").split("\n"):
        if line[:1] in (" ", "\t") and name:
            out[name] += " " + line.strip()
            continue
        if ":" in line:
            key, _, value = line.partition(":")
            name = key.strip().lower()
            if name and name not in out:
                out[name] = value.strip()
            elif name:
                name = None   # keep the first of a repeated header
    return out


class ZohoProvider(MailProvider):
    name = "zoho"

    def __init__(self, config, env, transport=None, *,
                 identity: MailIdentity | None = None,
                 tokens: TokenSource | None = None):
        self.config = config
        self.client_id = getattr(env, "zoho_client_id", "")
        self.client_secret = getattr(env, "zoho_client_secret", "")
        self.region = getattr(env, "zoho_region", "") or "com"
        self._transport = transport  # httpx.MockTransport in tests
        self._access_token = ""
        self._access_expires = 0.0
        self._account: dict | None = None
        self._inbox_folder = ""
        self._cache: dict[str, tuple[str, dict]] = {}
        self._warned_headers = False
        self._main_mailbox = identity is None
        self.identity = identity or identity_from_config(config)
        self._tokens = tokens

    def _load(self) -> dict | None:
        return self._tokens.load() if self._tokens else _load_token()

    def is_configured(self) -> bool:
        return bool(self.client_id and self.client_secret and self._load())

    def _client(self) -> httpx.AsyncClient:
        extra = {"transport": self._transport} if self._transport is not None else {}
        return httpx.AsyncClient(timeout=TIMEOUT, **extra)

    async def _token(self) -> str:
        """A valid access token (Zoho's last an hour; refresh tokens don't rotate)."""
        if self._access_token and time.time() < self._access_expires - 60:
            return self._access_token
        stored = self._load()
        if not stored:
            raise ZohoError(missing_token_text(
                self._tokens, "not authorized. Run 'sellbird zoho auth'."))
        region = stored.get("region") or self.region
        try:
            async with self._client() as client:
                resp = await client.post(f"{accounts_url(region)}/oauth/v2/token", data={
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                    "grant_type": "refresh_token",
                    "refresh_token": stored["refresh_token"],
                })
        except httpx.HTTPError as e:
            raise ZohoError(f"token refresh failed: {e}") from e
        try:
            data = resp.json()
        except ValueError:
            data = {}
        if resp.status_code != 200 or not isinstance(data, dict) or not data.get("access_token"):
            reason = data.get("error") if isinstance(data, dict) else ""
            raise ZohoError(
                f"token refresh rejected ({resp.status_code} {reason or ''}). "
                + ("Connect this inbox again." if self._tokens
                   else "Re-run 'sellbird zoho auth'."))
        self._access_token = data["access_token"]
        self._access_expires = time.time() + float(data.get("expires_in", 3600))
        return self._access_token

    def _base(self) -> str:
        stored = self._load() or {}
        return mail_url(stored.get("region") or self.region)

    async def _request(self, method: str, path: str, **kwargs):
        """One Mail API call; returns the envelope's `data`. Raises ZohoError
        on failure. Retries once on a 429 with a short Retry-After (a 429 was
        never processed, so even a send is safe to repeat); never on a 5xx."""
        token = await self._token()
        headers = {"Authorization": f"Zoho-oauthtoken {token}"}
        url = f"{self._base()}{path}"
        for attempt in (1, 2):
            try:
                async with self._client() as client:
                    resp = await client.request(method, url, headers=headers, **kwargs)
            except httpx.HTTPError as e:
                never_left = isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout))
                raise ZohoError(f"{method} {path} failed: {e}",
                                uncertain=not never_left) from e
            if attempt == 1 and resp.status_code == 429:
                try:
                    wait = float(resp.headers.get("Retry-After", "5"))
                except ValueError:
                    wait = 5.0
                if wait <= MAX_RETRY_AFTER_SECONDS:
                    await asyncio.sleep(wait)
                    continue
            break
        try:
            body = resp.json()
        except ValueError:
            body = None
        if resp.status_code >= 400:
            detail = ""
            if isinstance(body, dict):
                d = body.get("data")
                detail = (d.get("errorCode") or d.get("moreInfo") or "") if isinstance(d, dict) else ""
                detail = detail or str((body.get("status") or {}).get("description", ""))
            raise ZohoError(
                f"Zoho {resp.status_code} on {method} {path}: {detail or resp.text[:200]}",
                uncertain=resp.status_code >= 500)
        if not isinstance(body, dict):
            raise ZohoError(f"Zoho {resp.status_code} on {method} {path}: malformed JSON")
        code = (body.get("status") or {}).get("code", resp.status_code)
        if str(code) not in ("200", "201"):
            raise ZohoError(f"Zoho status {code} on {method} {path}: "
                            f"{(body.get('status') or {}).get('description', '')}")
        return body.get("data")

    async def _account_info(self) -> dict:
        if self._account is None:
            data = await self._request("GET", "/api/accounts")
            if not isinstance(data, list) or not data:
                raise ZohoError("Zoho returned no mail account for this sign-in")
            # The Zoho mailbox itself, not an IMAP/POP account added to it.
            mine = [a for a in data if isinstance(a, dict)
                    and str(a.get("type", "ZOHO_ACCOUNT")).upper() == "ZOHO_ACCOUNT"]
            account = (mine or data)[0]
            if not isinstance(account, dict) or not account.get("accountId"):
                raise ZohoError("malformed Zoho account: no accountId")
            self._account = account
        return self._account

    async def _my_address(self) -> str:
        return _account_address(await self._account_info())

    async def _check_identity(self) -> str:
        """The signed-in account must be this inbox's address (persona.email
        for the main mailbox), or a wrong token would send cold email from it."""
        me = await self._my_address()
        expected = (self.identity.address or "").strip().lower()
        if expected and me != expected:
            if self._main_mailbox:
                raise ZohoError(
                    f"signed in as {me}, but persona.email is {expected}. Run "
                    f"'sellbird zoho auth' again and sign in as {expected}.")
            raise ZohoError(f"signed in as {me}, but this inbox is {expected}. "
                            f"Connect it again and sign in as {expected}.")
        return me

    async def _folder_id(self, kind: str) -> str:
        """The account's own Inbox or Sent folder (by path, since folders a
        user makes can carry folderType Inbox too)."""
        if kind == "Inbox" and self._inbox_folder:
            return self._inbox_folder
        account_id = (await self._account_info())["accountId"]
        folders = await self._request("GET", f"/api/accounts/{account_id}/folders")
        if not isinstance(folders, list):
            raise ZohoError("malformed folder list")
        found = ""
        for f in folders:
            if isinstance(f, dict) and str(f.get("path", "")).strip("/").lower() == kind.lower():
                found = str(f.get("folderId", ""))
                break
        if not found:
            for f in folders:
                if isinstance(f, dict) and f.get("folderType") == kind:
                    found = str(f.get("folderId", ""))
                    break
        if not found:
            raise ZohoError(f"no {kind} folder in this Zoho account")
        if kind == "Inbox":
            self._inbox_folder = found
        return found

    async def send_email(
        self,
        to_email: str,
        subject: str,
        body: str,
        thread_ref: str = "",
        in_reply_to: str = "",
        headers=(),
    ) -> SendResult:
        """Send one plain-text email. A reply goes through Zoho's reply
        action on the prospect's message, which threads it; if that message
        is gone, it goes out as a new email."""
        if headers:  # carries_headers is False
            return SendResult(ok=False, error="Zoho Mail can't add custom headers")
        try:
            if load_signature(self.config) is not None:
                return SendResult(ok=False, error=(
                    "signature: Zoho Mail can't embed a logo; clear "
                    "channels.email.signature.logo to send plain text"))
        except SignatureError as e:
            return SendResult(ok=False, error=f"signature: {e}"[:300])
        try:
            me = await self._check_identity()
            account_id = (await self._account_info())["accountId"]
            content = {
                "fromAddress": me,
                "toAddress": to_email,
                "subject": subject,
                "content": body,
                "mailFormat": "plaintext",
                "askReceipt": "no",
            }
            data = None
            if thread_ref:
                try:
                    data = await self._request(
                        "POST", f"/api/accounts/{account_id}/messages/{thread_ref}",
                        json={**content, "action": "reply"})
                except ZohoError as e:
                    if e.uncertain:
                        raise
                    logger.warning(f"Zoho: reply failed ({e}); sending as new.")
                    data = None
            if data is None:
                data = await self._request(
                    "POST", f"/api/accounts/{account_id}/messages", json=content)
        except ZohoError as e:
            if e.uncertain:
                logger.error(f"Zoho send to {to_email} may have gone out: {e}")
                return SendResult(ok=False, error=str(e)[:300], uncertain=True)
            logger.error(f"Zoho send failed to {to_email}: {e}")
            return SendResult(ok=False, error=str(e)[:300])
        except KeyError as e:
            return SendResult(ok=False, error=f"malformed Zoho response: {e}")
        data = data if isinstance(data, dict) else {}
        zoho_id = str(data.get("messageId", "") or "")
        message_id = await self._rfc_message_id(data, zoho_id)
        return SendResult(
            ok=True,
            message_id=message_id,
            thread_ref=str(data.get("threadId", "") or zoho_id),
        )

    async def _rfc_message_id(self, data: dict, zoho_id: str) -> str:
        """The sent email's RFC Message-ID, which bounces and replies are
        matched on. Zoho's send answer may carry it; otherwise it's read
        from the copy in Sent. Never fails the send: without it a bounce
        still counts toward the bounce limit, it just can't name the
        address."""
        for key in ("mailId", "messageIdString", "rfcMessageId"):
            value = data.get(key)
            if isinstance(value, str) and _MESSAGE_ID.match(value):
                return value.strip()
        if not zoho_id:
            return ""
        try:
            sent = await self._folder_id("Sent")
            hdrs = await self._headers(sent, zoho_id)
            if _MESSAGE_ID.match(hdrs.get("message-id", "")):
                return hdrs["message-id"].strip()
        except ZohoError as e:
            logger.info(f"Zoho: couldn't read the sent email's Message-ID ({e})")
        return f"zoho:{zoho_id}"

    async def _headers(self, folder_id: str, message_id: str) -> dict:
        account_id = (await self._account_info())["accountId"]
        data = await self._request(
            "GET", f"/api/accounts/{account_id}/folders/{folder_id}/messages/{message_id}/header",
            params={"raw": "true"})
        raw = data.get("headerContent", data) if isinstance(data, dict) else data
        return parse_header_block(raw)

    async def _body_and_headers(self, folder_id: str, message_id: str) -> tuple[str, dict]:
        cached = self._cache.get(message_id)
        if cached is not None:
            return cached
        account_id = (await self._account_info())["accountId"]
        data = await self._request(
            "GET", f"/api/accounts/{account_id}/folders/{folder_id}/messages/{message_id}/content",
            params={"includeBlockContent": "true"})
        if not isinstance(data, dict) or not isinstance(data.get("content", ""), str):
            raise ZohoError(f"malformed content for message {message_id}")
        body = html_to_text(data.get("content", ""))[:5000]
        try:
            hdrs = await self._headers(folder_id, message_id)
        except ZohoError as e:
            # Headers only sharpen bounce matching; a reply is still a reply.
            if not self._warned_headers:
                logger.warning(f"Zoho: couldn't read message headers ({e}); "
                               "bounces won't name the address that bounced.")
                self._warned_headers = True
            hdrs = {}
        if len(self._cache) >= MAX_CACHED:
            self._cache.pop(next(iter(self._cache)))
        self._cache[message_id] = (body, hdrs)
        return body, hdrs

    async def get_replies(self, limit: int = 50) -> list[InboundMessage]:
        """The last week of the inbox, newest first, minus your own mail.
        Raises on any failure, so the heartbeat holds sends rather than
        acting on a partial inbox."""
        me = await self._check_identity()
        account_id = (await self._account_info())["accountId"]
        folder_id = await self._folder_id("Inbox")
        since_ms = (datetime.now(timezone.utc)
                    - timedelta(days=REPLY_WINDOW_DAYS)).timestamp() * 1000
        size = max(1, min(int(limit) if limit else PAGE_SIZE, 200))
        out: list[InboundMessage] = []
        seen: set[str] = set()
        for page in range(MAX_INBOX_PAGES):
            items = await self._request(
                "GET", f"/api/accounts/{account_id}/messages/view",
                params={"folderId": folder_id, "start": str(page * size + 1),
                        "limit": str(size), "sortBy": "date", "sortorder": "false"})
            if items is None:
                items = []
            if not isinstance(items, list):
                raise ZohoError(f"inbox page {page + 1}: not a list")
            reached_end = len(items) < size
            for item in items:
                if not isinstance(item, dict):
                    raise ZohoError("malformed inbox message: not an object")
                received = _ms(item.get("receivedTime"))
                if received and received < since_ms:
                    reached_end = True
                    continue
                msg = await self._parse(item, folder_id, received)
                if msg and msg.from_email != me and msg.provider_id not in seen:
                    seen.add(msg.provider_id)
                    out.append(msg)
            if reached_end:
                return out
        raise ZohoError(
            f"inbox has more than {MAX_INBOX_PAGES} pages; refusing a partial read")

    async def _parse(self, item: dict, folder_id: str, received: float) -> InboundMessage | None:
        msg_id = str(item.get("messageId") or "")
        if not msg_id:
            raise ZohoError("malformed inbox message: no messageId")
        from_email = _address(item.get("fromAddress") or item.get("sender") or "")
        if not from_email:
            return None
        subject = str(item.get("subject") or "")
        body, hdrs = await self._body_and_headers(
            str(item.get("folderId") or folder_id), msg_id)
        date = (datetime.fromtimestamp(received / 1000, timezone.utc).isoformat()
                if received else "")
        return InboundMessage(
            provider_id=f"zoho:{msg_id}",
            from_email=from_email,
            subject=subject,
            body=body or str(item.get("summary") or ""),
            message_id=hdrs.get("message-id", ""),
            in_reply_to=hdrs.get("in-reply-to", ""),
            # Zoho's message id: what the reply action needs to answer it.
            thread_ref=msg_id,
            date=date,
            is_bounce=looks_like_bounce(from_email, subject),
            headers=hdrs,
        )

    async def test_connection(self) -> tuple[bool, str]:
        if not (self.client_id and self.client_secret):
            return False, "ZOHO_CLIENT_ID / ZOHO_CLIENT_SECRET missing from .env"
        try:
            region_domain(self.region)
        except ZohoError as e:
            return False, str(e)
        if not self._load():
            return False, missing_token_text(
                self._tokens, "Not authorized yet — run 'sellbird zoho auth'")
        try:
            me = await self._check_identity()
            account_id = (await self._account_info())["accountId"]
            folder_id = await self._folder_id("Inbox")
            await self._request("GET", f"/api/accounts/{account_id}/messages/view",
                                params={"folderId": folder_id, "limit": "1"})
        except ZohoError as e:
            return False, str(e)[:300]
        return True, f"Connected as {me}"


def _address(value) -> str:
    """An address from Zoho's fromAddress/sender ("Name <a@b>", "a@b", or
    HTML-escaped &lt;a@b&gt;), lowercased."""
    text = str(value or "").replace("&lt;", "<").replace("&gt;", ">")
    m = re.search(r"<([^<>\s]+@[^<>\s]+)>", text) or re.search(r"([^\s<>\"',;]+@[^\s<>\"',;]+)", text)
    return m.group(1).strip().lower() if m else ""


def _ms(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _account_address(account: dict) -> str:
    for key in ("primaryEmailAddress", "mailboxAddress"):
        value = account.get(key)
        if isinstance(value, str) and "@" in value:
            return value.strip().lower()
    return ""


def authorized_address(access_token: str, region: str, transport=None) -> str:
    """The primary address a fresh access token belongs to, lowercased."""
    with httpx.Client(timeout=TIMEOUT, transport=transport) as client:
        resp = client.get(f"{mail_url(region)}/api/accounts",
                          headers={"Authorization": f"Zoho-oauthtoken {access_token}"})
    resp.raise_for_status()
    data = resp.json().get("data") or []
    mine = [a for a in data if isinstance(a, dict)
            and str(a.get("type", "ZOHO_ACCOUNT")).upper() == "ZOHO_ACCOUNT"]
    return _account_address((mine or data)[0]) if (mine or data) else ""


def exchange_code(client_id: str, client_secret: str, region: str, code: str, *,
                  save: Callable[[dict], None] | None = None,
                  expected_address: str | None = None, transport=None) -> bool:
    """Trade a Self Client code for a refresh token and store it, unless the
    account it belongs to isn't the one expected."""
    with httpx.Client(timeout=TIMEOUT, transport=transport) as client:
        resp = client.post(f"{accounts_url(region)}/oauth/v2/token", data={
            "grant_type": "authorization_code",
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
        })
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if not isinstance(data, dict) or not data.get("refresh_token"):
        reason = data.get("error") if isinstance(data, dict) else ""
        print(f"  Zoho didn't accept the code ({resp.status_code} {reason or ''}).")
        if reason == "invalid_client":
            print("  Check ZOHO_CLIENT_ID, ZOHO_CLIENT_SECRET and ZOHO_REGION in .env.")
        elif reason == "invalid_code":
            print("  The code is used or expired: generate a new one and run this again.")
        return False
    record = {
        "refresh_token": data["refresh_token"],
        "region": region,
        "scope": data.get("scope", SCOPE),
        "obtained_at": int(time.time()),
    }
    return save_if_signed_in_as(
        record, expected_address,
        lambda: authorized_address(data.get("access_token", ""), region, transport),
        save or _save_token)


def run_auth_flow(client_id: str, client_secret: str, region: str = "com", *,
                  save: Callable[[dict], None] | None = None,
                  expected_address: str | None = None,
                  read_code: Callable[[str], str] = getpass.getpass) -> bool:
    """One-time sign-in through a Zoho Self Client: the user generates a code
    in the API console and types it here (hidden)."""
    if not (client_id and client_secret):
        print("  Set ZOHO_CLIENT_ID and ZOHO_CLIENT_SECRET (and ZOHO_REGION) in .env first.")
        print("  (api-console.zoho.com → Add Client → Self Client)")
        return False
    try:
        console = f"https://api-console.{region_domain(region)}"
    except ZohoError as e:
        print(f"  {e}")
        return False
    print(f"\n  1. Open {console} → your Self Client → Generate Code.")
    print(f"  2. Scope: {SCOPE}")
    print("     Time duration: 10 minutes. Description: Sellbird. Click Create.")
    print("  3. Copy the code and paste it below (it won't be shown).\n")
    try:
        code = read_code("  Code: ").strip()
    except (EOFError, KeyboardInterrupt):
        print("\n  No code entered. Run this in your own terminal.")
        return False
    if not code:
        print("  No code entered.")
        return False
    if not exchange_code(client_id, client_secret, region, code,
                         save=save, expected_address=expected_address):
        return False
    print("  ✓ Zoho Mail authorized." if save else
          f"  ✓ Zoho Mail authorized. Token stored at {current_home().zoho_token_file}")
    return True
