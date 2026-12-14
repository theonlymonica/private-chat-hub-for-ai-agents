"""Access to the chats: a Cognito machine token, then the MCP tools of the Hub gateway.

The function reaches Beeper only through the gateway URL, and it calls only the two
read tools below. The AgentCore Policy of the gateway denies every write tool anyway.
"""

from __future__ import annotations

import json
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import httpx

from . import settings
from .chats import Chat, FormatError, Message, parse_chat_list, parse_message_page

# The gateway names each tool <target name>___<tool name>.
TARGET = "beeper"
READ_TOOLS = frozenset({"search_chats", "list_messages"})

CHAT_PAGE_SIZE = 200
MAX_CHAT_PAGES = 20
# list_messages returns 20 messages for each call.
MAX_FORWARD_PAGES = 100
MAX_BACKWARD_PAGES = 150
CALL_TIMEOUT_SECONDS = 60
TOKEN_MARGIN_SECONDS = 5 * 60


class HubError(Exception):
    """A tool call through the gateway failed. The message holds no chat content."""


_token_cache = {"value": None, "expires_at": 0.0}


def access_token(config: settings.Settings, secrets_client, post=httpx.post, now=time.time) -> str:
    """Client credentials grant. The token stays in memory until 5 minutes before its end."""
    if _token_cache["value"] and now() < _token_cache["expires_at"] - TOKEN_MARGIN_SECONDS:
        return _token_cache["value"]
    secret = json.loads(
        secrets_client.get_secret_value(SecretId=config.cognito_client_secret_arn)["SecretString"]
    )
    response = post(
        config.cognito_token_url,
        auth=(secret["client_id"], secret["client_secret"]),
        data={"grant_type": "client_credentials", "scope": settings.SCOPE},
        timeout=20,
    )
    if response.status_code != 200:
        raise HubError(f"Cognito token endpoint answered {response.status_code}")
    body = response.json()
    _token_cache["value"] = body["access_token"]
    _token_cache["expires_at"] = now() + float(body.get("expires_in", 3600))
    return _token_cache["value"]


class Hub:
    """The read operations that the function needs, over one MCP session."""

    def __init__(self, client) -> None:
        self._client = client
        self.calls = 0

    @classmethod
    @asynccontextmanager
    async def connect(cls, url: str, token: str):
        # Imported here: the unit tests use a fake Hub and do not need the MCP SDK.
        from mcp import Client
        from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

        async with create_mcp_http_client(headers={"Authorization": f"Bearer {token}"}) as http:
            transport = streamable_http_client(url, http_client=http)
            # "legacy" is the initialize handshake. The gateway speaks protocol 2025-03-26.
            async with Client(
                transport, mode="legacy", read_timeout_seconds=CALL_TIMEOUT_SECONDS
            ) as client:
                yield cls(client)

    async def _call(self, tool: str, arguments: dict) -> str:
        if tool not in READ_TOOLS:
            raise ValueError(f"{tool} is not a read tool of this function")
        self.calls += 1
        try:
            result = await self._client.call_tool(f"{TARGET}___{tool}", arguments)
        except Exception as error:  # The text of the error can hold tool arguments.
            raise HubError(f"{tool}: {type(error).__name__}") from None
        if result.is_error:
            raise HubError(f"{tool}: the tool returned an error")
        return "".join(part.text for part in result.content if part.type == "text")

    async def list_chats(self, active_after: datetime) -> list[Chat]:
        """Chats with activity after the given time."""
        arguments = {
            "lastActivityAfter": active_after.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "limit": CHAT_PAGE_SIZE,
        }
        chats: dict[str, Chat] = {}
        for _ in range(MAX_CHAT_PAGES):
            page, older_cursor = parse_chat_list(await self._call("search_chats", arguments))
            for chat in page:
                chats.setdefault(chat.id, chat)
            if not older_cursor or not page:
                break
            arguments = {**arguments, "cursor": older_cursor, "direction": "before"}
        return list(chats.values())

    async def _page(self, chat_id: str, cursor: str | None, direction: str | None) -> tuple[list[Message], bool]:
        arguments = {"chatID": chat_id}
        if cursor:
            arguments.update(cursor=cursor, direction=direction)
        return parse_message_page(await self._call("list_messages", arguments))

    async def messages_after(self, chat_id: str, cursor: str) -> list[Message]:
        """Messages after the cursor, oldest first. A very long backlog comes in several runs."""
        messages: list[Message] = []
        for _ in range(MAX_FORWARD_PAGES):
            page, has_more = await self._page(chat_id, cursor, "after")
            if not page:
                break
            messages.extend(page)
            cursor = page[-1].sort_key
            if not has_more:
                break
        return messages

    async def messages_since(self, chat_id: str, since: datetime) -> list[Message]:
        """Messages from the given time, oldest first. For a chat without a cursor."""
        messages: list[Message] = []
        cursor = None
        for _ in range(MAX_BACKWARD_PAGES):
            page, has_more = await self._page(chat_id, cursor, "before" if cursor else None)
            if not page:
                break
            messages.extend(page)
            if page[0].timestamp < since or not has_more:
                break
            cursor = page[0].sort_key
        messages = [message for message in messages if message.timestamp >= since]
        messages.sort(key=lambda message: message.order)
        return messages

    async def messages_before(self, chat_id: str, cursor: str) -> list[Message]:
        """The page of messages before the cursor, oldest first: context for the model."""
        page, _ = await self._page(chat_id, cursor, "before")
        return page


__all__ = ["FormatError", "Hub", "HubError", "access_token"]
