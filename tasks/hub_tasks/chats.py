"""Chats and messages as the Beeper MCP tools return them. No network code here.

Verified through the gateway with Beeper Server 4.3 (December 2026):

- search_chats answers with Markdown text, one block per chat:

      ## <title> (chatID: <number>)
      Chat on <network> (<account ID>) with <participants>.
      **Type**: single | group
      **Last Activity**: <ISO time, UTC>

  and, when there are more chats, a line with the cursor of the next page:

      Next page (older): cursor='<cursor>', direction='before'

- list_messages answers with JSON text: {"items": [...], "hasMore": bool,
  "oldestCursor": str, "newestCursor": str}. The items are newest first. Each item has
  id, sortKey, chatID, timestamp, senderName, isSender (true for the owner), type and,
  when present, text and attachments. With cursor=<sortKey> and direction="after" the
  answer holds the 20 messages that follow the cursor.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from . import settings

ZONE = ZoneInfo(settings.TIME_ZONE)

_HEADING = re.compile(r"^## (?P<title>.*) \(chatID: (?P<id>[^()\s]+)\)\s*$")
_NETWORK = re.compile(r"^Chat on (?P<network>.+?) \(")
_TYPE = re.compile(r"^\*\*Type\*\*:\s*(?P<type>\S+)\s*$", re.IGNORECASE)
_LAST_ACTIVITY = re.compile(r"^\*\*Last Activity\*\*:\s*(?P<time>\S+)\s*$", re.IGNORECASE)
_OLDER_PAGE = re.compile(r"cursor='(?P<cursor>[^']+)',\s*direction='before'")

# Message types that carry a file and can come without text.
_MEDIA_TYPES = {"IMAGE", "VIDEO", "VOICE", "AUDIO", "FILE", "STICKER", "LOCATION"}


class FormatError(Exception):
    """The answer of a Beeper tool does not have the layout that this code knows."""


@dataclass(frozen=True)
class Chat:
    id: str
    title: str
    network: str
    kind: str
    last_activity: datetime | None


@dataclass(frozen=True)
class Message:
    id: str
    sort_key: str
    chat_ref: str
    timestamp: datetime
    sender: str
    is_owner: bool
    # Text for the model: the message text, with a placeholder for each attachment.
    # Empty for messages that the function skips (reactions, deleted messages, no text).
    text: str

    @property
    def order(self) -> int:
        return int(self.sort_key)

    def for_model(self) -> dict:
        local = self.timestamp.astimezone(ZONE)
        return {
            "id": self.id,
            "time": local.strftime("%Y-%m-%d %H:%M"),
            "sender": self.sender,
            "owner": self.is_owner,
            "text": self.text,
        }


def parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def parse_chat_list(text: str) -> tuple[list[Chat], str | None]:
    """Returns the chats of one search_chats answer and the cursor of the older page."""
    chats: list[Chat] = []
    current: dict | None = None
    older_cursor = None

    def close() -> None:
        if current is not None:
            chats.append(Chat(**current))

    for line in text.splitlines():
        if line.startswith("## "):
            close()
            match = _HEADING.match(line)
            if not match:
                raise FormatError("chat heading without a chat ID")
            current = {
                "id": match["id"],
                "title": match["title"].strip(),
                "network": "",
                "kind": "",
                "last_activity": None,
            }
            continue
        if line.startswith("# "):
            close()
            current = None
            continue
        if current is None:
            page = _OLDER_PAGE.search(line)
            if page and "older" in line.lower():
                older_cursor = page["cursor"]
            continue
        if match := _NETWORK.match(line):
            current["network"] = match["network"]
        elif match := _TYPE.match(line):
            current["kind"] = match["type"]
        elif match := _LAST_ACTIVITY.match(line):
            try:
                current["last_activity"] = parse_time(match["time"])
            except ValueError as error:
                raise FormatError("last activity is not an ISO time") from error
    close()
    return chats, older_cursor


def _attachment_kind(attachment: dict) -> str:
    kind = str(attachment.get("type") or "").lower()
    if kind and kind != "unknown":
        return {"img": "image"}.get(kind, kind)
    mime = str(attachment.get("mimeType") or "")
    return mime.split("/")[0] if "/" in mime else "file"


def message_text(raw: dict) -> str:
    """The text that the model sees for one message, or "" when the message is skipped."""
    kind = str(raw.get("type") or "").upper()
    if raw.get("isDeleted") or raw.get("isHidden") or kind == "REACTION":
        return ""
    text = str(raw.get("text") or "").strip()
    if len(text) > settings.MESSAGE_CHARACTERS:
        text = text[: settings.MESSAGE_CHARACTERS] + " […]"
    placeholders = []
    attachments = [a for a in (raw.get("attachments") or []) if isinstance(a, dict)]
    for attachment in attachments:
        if attachment.get("isVoiceNote") or kind == "VOICE":
            placeholders.append("[voice message]")
        else:
            placeholders.append(f"[attachment: {_attachment_kind(attachment)}]")
    if not attachments and not text and kind in _MEDIA_TYPES:
        placeholders.append(
            "[voice message]" if kind == "VOICE" else f"[attachment: {kind.lower()}]"
        )
    return " ".join(part for part in [text, *placeholders] if part)


def parse_message_page(text: str) -> tuple[list[Message], bool]:
    """Returns the messages of one list_messages answer, oldest first, and hasMore."""
    try:
        page = json.loads(text)
        items = page["items"]
        messages = [
            Message(
                id=str(raw["id"]),
                sort_key=str(raw["sortKey"]),
                chat_ref=hashlib.sha256(str(raw.get("chatID", "")).encode()).hexdigest()[:16],
                timestamp=parse_time(raw["timestamp"]),
                sender=str(raw.get("senderName") or ""),
                is_owner=bool(raw.get("isSender")),
                text=message_text(raw),
            )
            for raw in items
        ]
        has_more = bool(page.get("hasMore"))
    except (ValueError, KeyError, TypeError) as error:
        raise FormatError(f"list_messages answer: {type(error).__name__}") from None
    messages.sort(key=lambda message: message.order)
    return messages, has_more


def split_into_chunks(messages: list[Message], limit: int = settings.CHUNK_CHARACTERS) -> list[list[Message]]:
    """Splits the messages, in order, into chunks whose text fits the limit."""
    chunks: list[list[Message]] = []
    current: list[Message] = []
    size = 0
    for message in messages:
        # 80 characters for the JSON keys, the time and the sender of each message.
        cost = len(message.text) + len(message.sender) + 80
        if current and size + cost > limit:
            chunks.append(current)
            current, size = [], 0
        current.append(message)
        size += cost
    if current:
        chunks.append(current)
    return chunks
