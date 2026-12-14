"""State in DynamoDB: one cursor for each chat, and one reference for each created task.

The table holds identifiers, times, a hash of each task title and the area that the task
was filed in (a name of the configured list). It holds no message text, no task title
and no name of a person or of a chat.

    pk = chat#<chat ID>, sk = cursor          the last processed message of the chat
    pk = tasks,          sk = task#<task ID>  a Todoist task that the function created

All task references share one partition key: a run reads the open tasks of every chat
with one query, so that new information about a matter goes to its existing task also
when it comes from another chat.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone

from .chats import Message, parse_time

TASKS_PK = "tasks"


def fingerprint(title: str) -> str:
    """A short hash of the title without case, accents and punctuation."""
    plain = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode().lower()
    words = re.findall(r"[a-z0-9]+", plain)
    return hashlib.sha256(" ".join(words).encode()).hexdigest()[:16]


@dataclass(frozen=True)
class Cursor:
    sort_key: str
    chat_ref: str
    last_message_time: datetime | None


@dataclass
class TaskRef:
    task_id: str
    chat_id: str
    source_message_id: str
    fingerprint: str
    # "open", or "closed" when the owner completed or deleted the task in Todoist. A closed
    # reference stays: the function does not create the same task again for that message.
    status: str = "open"
    created_at: str = ""
    # The area that the function filed the task in. Empty: not filed yet. A task is filed
    # once: after that, the owner can move it and the function leaves it where it is.
    area: str = ""


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class State:
    def __init__(self, table) -> None:
        self._table = table

    def load_cursor(self, chat_id: str) -> Cursor | None:
        from boto3.dynamodb.conditions import Key

        page = self._table.query(
            KeyConditionExpression=Key("pk").eq(f"chat#{chat_id}") & Key("sk").eq("cursor"),
            ConsistentRead=True,
        )
        if not page.get("Items"):
            return None
        item = page["Items"][0]
        last = item.get("last_message_time")
        return Cursor(
            sort_key=item["sort_key"],
            chat_ref=item.get("chat_ref", ""),
            last_message_time=parse_time(last) if last else None,
        )

    def load_tasks(self) -> list[TaskRef]:
        """The references of every task, open and closed, oldest first."""
        from boto3.dynamodb.conditions import Key

        tasks: list[TaskRef] = []
        arguments = {"KeyConditionExpression": Key("pk").eq(TASKS_PK), "ConsistentRead": True}
        while True:
            page = self._table.query(**arguments)
            for item in page.get("Items", []):
                tasks.append(
                    TaskRef(
                        task_id=item["task_id"],
                        chat_id=item.get("chat_id", ""),
                        source_message_id=item.get("source_message_id", ""),
                        fingerprint=item.get("fingerprint", ""),
                        status=item.get("status", "open"),
                        created_at=item.get("created_at", ""),
                        area=item.get("area", ""),
                    )
                )
            if "LastEvaluatedKey" not in page:
                break
            arguments["ExclusiveStartKey"] = page["LastEvaluatedKey"]
        tasks.sort(key=lambda task: task.created_at)
        return tasks

    def save_cursor(self, chat_id: str, message: Message) -> None:
        self._table.put_item(
            Item={
                "pk": f"chat#{chat_id}",
                "sk": "cursor",
                "sort_key": message.sort_key,
                "chat_ref": message.chat_ref,
                "last_message_time": message.timestamp.astimezone(timezone.utc).isoformat(),
                "last_run": _now(),
            }
        )

    def put_task(self, task: TaskRef) -> None:
        task.created_at = task.created_at or _now()
        self._table.put_item(
            Item={
                "pk": TASKS_PK,
                "sk": f"task#{task.task_id}",
                "task_id": task.task_id,
                "chat_id": task.chat_id,
                "source_message_id": task.source_message_id,
                "fingerprint": task.fingerprint,
                "status": task.status,
                "created_at": task.created_at,
                **({"area": task.area} if task.area else {}),
            }
        )

    def set_area(self, task_id: str, area: str) -> None:
        self._table.update_item(
            Key={"pk": TASKS_PK, "sk": f"task#{task_id}"},
            UpdateExpression="SET area = :area",
            ExpressionAttributeValues={":area": area},
        )

    def close_task(self, task_id: str) -> None:
        self._table.update_item(
            Key={"pk": TASKS_PK, "sk": f"task#{task_id}"},
            UpdateExpression="SET #status = :closed, closed_at = :now",
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={":closed": "closed", ":now": _now()},
        )
