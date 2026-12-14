"""Todoist API v1 (https://developer.todoist.com/api/v1/). The function reads the open
tasks of its project and their comments, creates tasks, adds comments, raises priority or
due date, and completes a task when a chat shows that its matter is done. It files a task in a section of the project, one section
for each area of life, and creates the sections that do not exist. It never deletes a
task and never changes a title.
"""

from __future__ import annotations

import time as clock
from dataclasses import dataclass
from datetime import date, datetime, time, timezone

import httpx

from .chats import ZONE

BASE_URL = "https://api.todoist.com/api/v1"
# Todoist priority: 4 is the most urgent, 1 is normal.
PRIORITY_NUMBERS = {"urgent": 4, "important": 3, "normal": 1}
PRIORITY_NAMES = {4: "urgent", 3: "important", 2: "important", 1: "normal"}
PAGE_SIZE = 200
ATTEMPTS = 3


class TodoistError(Exception):
    """A Todoist request failed. The message holds the status code only."""


class TodoistNotConfigured(TodoistError):
    """The owner did not store the Todoist token yet."""


@dataclass(frozen=True)
class TodoistTask:
    id: str
    title: str
    description: str
    priority: int
    due_date: date | None
    due_time: time | None
    # When the task was created (ISO time), or an empty string.
    added_at: str = ""
    # The section of the project that holds the task, or None.
    section_id: str | None = None


def _task(raw: dict) -> TodoistTask | None:
    """A task of an API answer, or None when it is completed or deleted."""
    if raw.get("checked") or raw.get("is_deleted") or raw.get("completed_at"):
        return None
    due_date, due_time = parse_due(raw.get("due"))
    return TodoistTask(
        id=str(raw["id"]),
        title=str(raw.get("content") or ""),
        description=str(raw.get("description") or ""),
        priority=int(raw.get("priority") or 1),
        due_date=due_date,
        due_time=due_time,
        added_at=str(raw.get("added_at") or ""),
        section_id=str(raw["section_id"]) if raw.get("section_id") else None,
    )


def due_fields(priority: str, due_date: date | None, due_time: time | None) -> dict:
    """The due fields of a Todoist request for one item.

    Only an urgent task gets a time: on the free plan, Todoist sends its automatic
    reminder for tasks with a date and a time. A normal task gets no due date.
    """
    if due_date is None or priority == "normal":
        return {}
    if priority == "urgent" and due_time is not None:
        local = datetime.combine(due_date, due_time, tzinfo=ZONE)
        return {"due_datetime": local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    return {"due_date": due_date.isoformat()}


def parse_due(due: dict | None) -> tuple[date | None, time | None]:
    """The due date of a Todoist task, in the time zone of the owner."""
    value = (due or {}).get("date")
    if not value:
        return None, None
    try:
        if "T" not in value:
            return date.fromisoformat(value), None
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if moment.tzinfo:
            moment = moment.astimezone(ZONE)
        return moment.date(), moment.time().replace(second=0, microsecond=0)
    except ValueError:
        return None, None


def is_more_urgent(new: tuple[date | None, time | None], old: tuple[date | None, time | None]) -> bool:
    """True when the new due date comes before the old one, or adds a date or a time."""
    new_date, new_time = new
    old_date, old_time = old
    if new_date is None:
        return False
    if old_date is None or new_date < old_date:
        return True
    if new_date > old_date or new_time is None:
        return False
    return old_time is None or new_time < old_time


class Todoist:
    def __init__(self, token: str, client: httpx.Client | None = None, sleep=clock.sleep) -> None:
        self._client = client or httpx.Client(timeout=20)
        self._headers = {"Authorization": f"Bearer {token}"}
        self._sleep = sleep
        self._project_ids: dict[str, str] = {}
        self._section_ids: dict[str, dict[str, str]] = {}
        self.requests = 0

    def _request(self, method: str, path: str, *, allow: tuple[int, ...] = (), **kwargs) -> httpx.Response:
        response = None
        for attempt in range(ATTEMPTS):
            self.requests += 1
            try:
                response = self._client.request(method, BASE_URL + path, headers=self._headers, **kwargs)
            except httpx.HTTPError as error:
                if attempt == ATTEMPTS - 1:
                    raise TodoistError(f"{method} {path.split('/')[1]}: {type(error).__name__}") from None
                self._sleep(2**attempt)
                continue
            if response.status_code == 429 or response.status_code >= 500:
                if attempt < ATTEMPTS - 1:
                    retry_after = response.headers.get("Retry-After", "")
                    self._sleep(min(float(retry_after), 30) if retry_after.isdigit() else 2**attempt)
                    continue
            break
        if response.status_code >= 400 and response.status_code not in allow:
            raise TodoistError(f"{method} {path.split('/')[1]}: HTTP {response.status_code}")
        return response

    def _pages(self, path: str, params: dict):
        """Every object of a paginated list."""
        cursor = None
        while True:
            query = {**params, "limit": PAGE_SIZE, **({"cursor": cursor} if cursor else {})}
            page = self._request("GET", path, params=query).json()
            yield from page.get("results", [])
            cursor = page.get("next_cursor")
            if not cursor:
                return

    def find_project(self, name: str) -> str | None:
        """The ID of the project with this name, or None. It creates nothing."""
        if name not in self._project_ids:
            for project in self._pages("/projects", {}):
                if project.get("name", "").strip().lower() == name.strip().lower():
                    self._project_ids[name] = str(project["id"])
                    break
        return self._project_ids.get(name)

    def project_id(self, name: str) -> str:
        """Finds the project by name, and creates it if it does not exist."""
        found = self.find_project(name)
        if found is None:
            created = self._request("POST", "/projects", json={"name": name}).json()
            found = self._project_ids[name] = str(created["id"])
        return found

    def sections(self, project: str, names: tuple[str, ...]) -> dict[str, str]:
        """The ID of the section of the project for each name. It creates the project and
        the sections that do not exist, in the order of the names: a new section goes
        after the existing ones. A section is found by its name, without case."""
        if project not in self._section_ids:
            project_id = self.project_id(project)
            found = {
                str(section.get("name", "")).strip().lower(): str(section["id"])
                for section in self._pages("/sections", {"project_id": project_id})
                if not section.get("is_deleted") and not section.get("is_archived")
            }
            self._section_ids[project] = found
        found = self._section_ids[project]
        for name in names:
            if name.lower() not in found:
                body = {"name": name, "project_id": self.project_id(project)}
                found[name.lower()] = str(self._request("POST", "/sections", json=body).json()["id"])
        return {name: found[name.lower()] for name in names}

    def move_task(self, task_id: str, section_id: str) -> None:
        """Moves the task to a section of its project. Nothing else of the task changes."""
        self._request("POST", f"/tasks/{task_id}/move", json={"section_id": section_id})

    def list_open_tasks(self, project: str) -> list[TodoistTask]:
        """Every open task of the project: the tasks of this function and the tasks that
        the owner created. An empty list when the project does not exist yet."""
        project_id = self.find_project(project)
        if project_id is None:
            return []
        tasks = (_task(raw) for raw in self._pages("/tasks", {"project_id": project_id}))
        return [task for task in tasks if task is not None]

    def list_comments(self, task_id: str) -> list[str]:
        """The text of the comments of a task, oldest first."""
        comments = [
            comment
            for comment in self._pages("/comments", {"task_id": task_id})
            if not comment.get("is_deleted") and comment.get("content")
        ]
        comments.sort(key=lambda comment: comment.get("posted_at") or "")
        return [str(comment["content"]) for comment in comments]

    def create_task(
        self,
        *,
        project: str,
        title: str,
        description: str,
        priority: int,
        due: dict,
        section_id: str | None = None,
    ) -> str:
        body = {
            "content": title,
            "description": description,
            "project_id": self.project_id(project),
            "priority": priority,
            **({"section_id": section_id} if section_id else {}),
            **due,
        }
        return str(self._request("POST", "/tasks", json=body).json()["id"])

    def get_open_task(self, task_id: str) -> TodoistTask | None:
        """The task, or None when the owner completed or deleted it."""
        response = self._request("GET", f"/tasks/{task_id}", allow=(404,))
        if response.status_code == 404:
            return None
        return _task(response.json())

    def update_task(self, task_id: str, changes: dict) -> None:
        """Changes priority or due date. The title is never in the changes."""
        if not changes.keys() <= {"priority", "due_date", "due_datetime"}:
            raise ValueError("only priority and due date can change")
        self._request("POST", f"/tasks/{task_id}", json=changes)

    def close_task(self, task_id: str) -> None:
        """Completes the task. The task stays in the history of Todoist, and the owner can
        reopen it. A task that is already gone is not an error."""
        self._request("POST", f"/tasks/{task_id}/close", allow=(404,))

    def add_comment(self, task_id: str, text: str) -> None:
        self._request("POST", "/comments", json={"task_id": task_id, "content": text})
