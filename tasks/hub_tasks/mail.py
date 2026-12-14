"""The mailbox of the owner as one more source of the run. Read-only.

The function asks Gmail for the sender, the subject and the snippet of the new messages
of the inbox. It never asks for the body or for an attachment, and it has no code that
sends, moves, labels or deletes a message. The only OAuth scope of the authorization is
gmail.readonly.

Gmail API and Google OAuth, from their reference pages (December 2026):

- a new access token: POST https://oauth2.googleapis.com/token with the form fields
  client_id, client_secret, refresh_token and grant_type=refresh_token. The answer has
  access_token and expires_in.
- the list: GET /gmail/v1/users/me/messages with q (the query format of the Gmail search
  box), labelIds, maxResults (500 at most) and pageToken. The answer has messages[].id
  and nextPageToken. The pages do not state the order of the list, so this code sorts.
- one message: GET /gmail/v1/users/me/messages/{id} with format=metadata and
  metadataHeaders. The answer has snippet ("a short part of the message text"),
  internalDate (epoch milliseconds, as a string) and payload.headers[] (name, value).
- in a query, "after:" takes a time in seconds.
"""

from __future__ import annotations

import html
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.header import decode_header, make_header
from email.utils import parseaddr

import httpx

from .chats import Chat, Message

TOKEN_URL = "https://oauth2.googleapis.com/token"
API_URL = "https://gmail.googleapis.com/gmail/v1/users/me"
SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
CREDENTIAL_KEYS = ("client_id", "client_secret", "refresh_token")
ATTEMPTS = 3
PAGE_SIZE = 500
SENDER_CHARACTERS = 120
SUBJECT_CHARACTERS = 200
SNIPPET_CHARACTERS = 300

# The run treats the mailbox as one more chat: the same cursor, the same task references,
# the same proposals. A task of the function that came from an email has this chat ID.
MAIL_CHAT = Chat(id="mail", title="Email", network="email", kind="mailbox", last_activity=None)


class MailError(Exception):
    """A request to the mail service failed. The message holds the step and the HTTP
    status only, never an address, a subject or a token."""


class MailNotConfigured(MailError):
    """The secret with the authorization of the mailbox has no value."""


class MailAuthorizationRefused(MailError):
    """Google refused the stored authorization (for example after a password change, or
    when the owner removed the access). The owner must authorize again."""


@dataclass(frozen=True)
class Mail:
    id: str
    timestamp: datetime
    sender: str
    subject: str
    snippet: str

    def as_message(self) -> Message:
        """The email in the form that the run uses for a chat message. The sort key is
        the time in milliseconds: it is what the cursor of the mailbox stores."""
        return Message(
            id=self.id,
            sort_key=str(int(self.timestamp.timestamp() * 1000)),
            chat_ref=MAIL_CHAT.id,
            timestamp=self.timestamp,
            sender=self.sender,
            is_owner=False,
            text=f"Subject: {self.subject}\n{self.snippet}".strip(),
        )


def _header(value: str, limit: int) -> str:
    """A header value as text: decoded when it is in the RFC 2047 form, on one line."""
    try:
        value = str(make_header(decode_header(value)))
    except Exception:  # A header that cannot be decoded stays as it is.
        pass
    return " ".join(value.split())[:limit]


def _sender(value: str) -> str:
    """The name and the address of the sender. The address tells a shop from a person."""
    name, address = parseaddr(_header(value, 1_000))
    return (f"{name} <{address}>" if name and address else address or name)[:SENDER_CHARACTERS]


def parse_mail(raw: dict) -> Mail:
    headers = {
        str(header.get("name", "")).lower(): str(header.get("value", ""))
        for header in (raw.get("payload") or {}).get("headers") or []
    }
    return Mail(
        id=str(raw["id"]),
        timestamp=datetime.fromtimestamp(int(raw["internalDate"]) / 1000, tz=timezone.utc),
        sender=_sender(headers.get("from", "")),
        subject=_header(headers.get("subject", ""), SUBJECT_CHARACTERS),
        # Gmail writes the snippet with HTML entities.
        snippet=" ".join(html.unescape(str(raw.get("snippet", ""))).split())[:SNIPPET_CHARACTERS],
    )


class Gmail:
    """The inbox of one Gmail account, through the Gmail API. Only GET requests to the
    mailbox, and one POST to the token endpoint of Google."""

    def __init__(self, credentials: dict, client: httpx.Client | None = None, sleep=time.sleep) -> None:
        self._credentials = {key: str(credentials[key]) for key in CREDENTIAL_KEYS}
        self._client = client or httpx.Client(timeout=30)
        self._sleep = sleep
        self._token = ""
        self.requests = 0

    def _request(self, step: str, method: str, url: str, **kwargs) -> httpx.Response:
        response = None
        for attempt in range(ATTEMPTS):
            self.requests += 1
            try:
                response = self._client.request(method, url, **kwargs)
            except httpx.HTTPError as error:
                if attempt == ATTEMPTS - 1:
                    raise MailError(f"{step}: {type(error).__name__}") from None
                self._sleep(2**attempt)
                continue
            if (response.status_code == 429 or response.status_code >= 500) and attempt < ATTEMPTS - 1:
                self._sleep(2**attempt)
                continue
            break
        return response

    def _access_token(self) -> str:
        if not self._token:
            response = self._request(
                "token", "POST", TOKEN_URL, data={**self._credentials, "grant_type": "refresh_token"}
            )
            if response.status_code in (400, 401):
                raise MailAuthorizationRefused("token: the authorization was refused")
            if response.status_code != 200:
                raise MailError(f"token: HTTP {response.status_code}")
            self._token = str(response.json()["access_token"])
        return self._token

    def _get(self, step: str, path: str, params) -> dict:
        response = self._request(
            step, "GET", API_URL + path, params=params, headers={"Authorization": f"Bearer {self._access_token()}"}
        )
        if response.status_code != 200:
            raise MailError(f"{step}: HTTP {response.status_code}")
        return response.json()

    def list_since(self, since: datetime, query: str = "") -> list[Mail]:
        """The messages of the inbox that arrived after this time, oldest first."""
        search = f"after:{int(since.timestamp())}"
        params = {"q": f"{search} {query}".strip(), "labelIds": "INBOX", "maxResults": PAGE_SIZE}
        ids: list[str] = []
        while True:
            page = self._get("list", "/messages", params)
            ids.extend(str(message["id"]) for message in page.get("messages") or [])
            if not page.get("nextPageToken"):
                break
            params = {**params, "pageToken": page["nextPageToken"]}
        metadata = [("format", "metadata"), ("metadataHeaders", "From"), ("metadataHeaders", "Subject")]
        mails = [parse_mail(self._get("message", f"/messages/{mail_id}", metadata)) for mail_id in ids]
        # The query counts in whole seconds: the exact comparison is here.
        return sorted((mail for mail in mails if mail.timestamp > since), key=lambda mail: (mail.timestamp, mail.id))
