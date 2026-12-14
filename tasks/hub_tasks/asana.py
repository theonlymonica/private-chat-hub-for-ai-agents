"""Asana API 1.0 (https://developers.asana.com/reference/rest-api-reference).

The same methods as the Todoist client, so the run does not know which app it writes to.
The function reads the open tasks
of its project and their comments, creates tasks, adds comments, raises priority or due
date, completes a task, and files a task in a section of the project. It never deletes a
task and never changes a title.

Differences from Todoist that this module hides:

- Asana has no priority on a task. The priority is a tag: "Urgent" or "Important". A
  normal task has no tag.
- In Asana a task of a project is always in a section: a task that nobody filed is in the
  first section of the project. This module reports that section as no section.
- A request body and an answer are wrapped in {"data": ...}.
"""

from __future__ import annotations

import time as clock

import httpx

from .todoist import ATTEMPTS, TodoistError, TodoistTask, parse_due

BASE_URL = "https://app.asana.com/api/1.0"
PAGE_SIZE = 100
# Todoist priority numbers (4 is the most urgent) to the name and the colour of the tag.
PRIORITY_TAGS = {4: ("Urgent", "dark-red"), 3: ("Important", "dark-orange")}
TASK_FIELDS = (
    "name,notes,completed,due_on,due_at,created_at,tags.name,"
    "memberships.project.gid,memberships.section.gid"
)


class AsanaError(TodoistError):
    """An Asana request failed. The message holds the status code only."""


def _due(due: dict) -> dict:
    """The due fields of the run (due_date or due_datetime) as Asana fields."""
    if due.get("due_datetime"):
        return {"due_at": due["due_datetime"]}
    if due.get("due_date"):
        return {"due_on": due["due_date"]}
    return {}


def _priority(raw: dict) -> int:
    names = {str(tag.get("name", "")).strip().lower() for tag in raw.get("tags") or []}
    for number, (name, _) in sorted(PRIORITY_TAGS.items(), reverse=True):
        if name.lower() in names:
            return number
    return 1


class Asana:
    def __init__(self, token: str, client: httpx.Client | None = None, sleep=clock.sleep) -> None:
        self._client = client or httpx.Client(timeout=20)
        self._headers = {"Authorization": f"Bearer {token}"}
        self._sleep = sleep
        self._workspaces: list[dict] | None = None
        # Project name to (project ID, workspace ID).
        self._projects: dict[str, tuple[str, str]] = {}
        # Project ID to its sections, in the order of the project: (ID, name).
        self._sections: dict[str, list[tuple[str, str]]] = {}
        self._tag_ids: dict[int, str] = {}
        self.requests = 0

    def _request(self, method: str, path: str, *, allow: tuple[int, ...] = (), **kwargs) -> httpx.Response:
        response = None
        for attempt in range(ATTEMPTS):
            self.requests += 1
            try:
                response = self._client.request(method, BASE_URL + path, headers=self._headers, **kwargs)
            except httpx.HTTPError as error:
                if attempt == ATTEMPTS - 1:
                    raise AsanaError(f"{method} {path.split('/')[1]}: {type(error).__name__}") from None
                self._sleep(2**attempt)
                continue
            if response.status_code == 429 or response.status_code >= 500:
                if attempt < ATTEMPTS - 1:
                    retry_after = response.headers.get("Retry-After", "")
                    self._sleep(min(float(retry_after), 30) if retry_after.isdigit() else 2**attempt)
                    continue
            break
        if response.status_code >= 400 and response.status_code not in allow:
            raise AsanaError(f"{method} {path.split('/')[1]}: HTTP {response.status_code}")
        return response

    def _send(self, method: str, path: str, data: dict, *, allow: tuple[int, ...] = ()) -> dict:
        response = self._request(method, path, allow=allow, json={"data": data})
        if response.status_code >= 400 or not response.content:
            return {}
        return response.json().get("data") or {}

    def _pages(self, path: str, params: dict):
        """Every object of a paginated list."""
        offset = None
        while True:
            query = {**params, "limit": PAGE_SIZE, **({"offset": offset} if offset else {})}
            page = self._request("GET", path, params=query).json()
            yield from page.get("data", [])
            offset = (page.get("next_page") or {}).get("offset")
            if not offset:
                return

    # ------------------------------------------------------------ project
    def _all_workspaces(self) -> list[dict]:
        if self._workspaces is None:
            self._workspaces = list(self._pages("/workspaces", {"opt_fields": "name,is_organization"}))
        return self._workspaces

    def _find(self, name: str) -> tuple[str, str] | None:
        if name not in self._projects:
            wanted = name.strip().lower()
            for workspace in self._all_workspaces():
                params = {"archived": "false", "opt_fields": "name"}
                for project in self._pages(f"/workspaces/{workspace['gid']}/projects", params):
                    if str(project.get("name", "")).strip().lower() == wanted:
                        self._projects[name] = (str(project["gid"]), str(workspace["gid"]))
                        return self._projects[name]
        return self._projects.get(name)

    def find_project(self, name: str) -> str | None:
        """The ID of the project with this name, or None. It creates nothing."""
        found = self._find(name)
        return found[0] if found else None

    def project_id(self, name: str) -> str:
        """Finds the project by name in every workspace of the owner. If it does not
        exist, creates it in the first workspace, with the board layout."""
        found = self._find(name)
        if found is None:
            workspaces = self._all_workspaces()
            if not workspaces:
                raise AsanaError("no workspace")
            workspace = workspaces[0]
            data = {"name": name, "workspace": str(workspace["gid"]), "default_view": "board"}
            if workspace.get("is_organization"):
                # In an organization a project belongs to a team.
                teams = self._pages("/users/me/teams", {"organization": str(workspace["gid"])})
                team = next(iter(teams), None)
                if team is None:
                    raise AsanaError("no team")
                data["team"] = str(team["gid"])
            created = self._send("POST", "/projects", data)
            found = self._projects[name] = (str(created["gid"]), str(workspace["gid"]))
        return found[0]

    def _project_sections(self, project_id: str) -> list[tuple[str, str]]:
        if project_id not in self._sections:
            listed = self._pages(f"/projects/{project_id}/sections", {"opt_fields": "name"})
            self._sections[project_id] = [(str(s["gid"]), str(s.get("name", ""))) for s in listed]
        return self._sections[project_id]

    def sections(self, project: str, names: tuple[str, ...]) -> dict[str, str]:
        """The ID of the section of the project for each name. It creates the project and
        the sections that do not exist, in the order of the names: a new section goes
        after the existing ones. A section is found by its name, without case."""
        project_id = self.project_id(project)
        existing = self._project_sections(project_id)
        found = {name.strip().lower(): section_id for section_id, name in existing}
        for name in names:
            if name.lower() not in found:
                created = self._send("POST", f"/projects/{project_id}/sections", {"name": name})
                found[name.lower()] = str(created["gid"])
                existing.append((found[name.lower()], name))
        return {name: found[name.lower()] for name in names}

    # -------------------------------------------------------------- tasks
    def _task(self, raw: dict, project_id: str | None, unfiled_section: str | None) -> TodoistTask | None:
        """A task of an API answer, or None when it is completed."""
        if raw.get("completed"):
            return None
        section_id = None
        for membership in raw.get("memberships") or []:
            if project_id and str((membership.get("project") or {}).get("gid")) == project_id:
                section_id = str((membership.get("section") or {}).get("gid") or "") or None
        if section_id == unfiled_section:
            section_id = None
        due_date, due_time = parse_due({"date": raw.get("due_at") or raw.get("due_on")})
        return TodoistTask(
            id=str(raw["gid"]),
            title=str(raw.get("name") or ""),
            description=str(raw.get("notes") or ""),
            priority=_priority(raw),
            due_date=due_date,
            due_time=due_time,
            added_at=str(raw.get("created_at") or ""),
            section_id=section_id,
        )

    def list_open_tasks(self, project: str) -> list[TodoistTask]:
        """Every open task of the project: the tasks of this function and the tasks that
        the owner created. An empty list when the project does not exist yet."""
        project_id = self.find_project(project)
        if project_id is None:
            return []
        sections = self._project_sections(project_id)
        # A task that nobody filed is in the first section of the project.
        unfiled = sections[0][0] if sections else None
        params = {"completed_since": "now", "opt_fields": TASK_FIELDS}
        tasks = (
            self._task(raw, project_id, unfiled)
            for raw in self._pages(f"/projects/{project_id}/tasks", params)
        )
        return [task for task in tasks if task is not None]

    def get_open_task(self, task_id: str) -> TodoistTask | None:
        """The task, or None when the owner completed or deleted it. An identifier that
        Asana does not know (400 or 404) is a task that is gone."""
        response = self._request("GET", f"/tasks/{task_id}", allow=(400, 404), params={"opt_fields": TASK_FIELDS})
        if response.status_code >= 400:
            return None
        return self._task(response.json().get("data") or {}, None, None)

    def list_comments(self, task_id: str) -> list[str]:
        """The text of the comments of a task, oldest first. Asana also lists what
        happened to the task (system stories): those are left out."""
        params = {"opt_fields": "text,resource_subtype,created_at"}
        comments = [
            story
            for story in self._pages(f"/tasks/{task_id}/stories", params)
            if story.get("resource_subtype") == "comment_added" and story.get("text")
        ]
        comments.sort(key=lambda story: story.get("created_at") or "")
        return [str(story["text"]) for story in comments]

    def _tag_id(self, priority: int, workspace_id: str) -> str:
        """The tag of the priority: found by name without case, or created."""
        if priority not in self._tag_ids:
            name, color = PRIORITY_TAGS[priority]
            for tag in self._pages(f"/workspaces/{workspace_id}/tags", {"opt_fields": "name"}):
                if str(tag.get("name", "")).strip().lower() == name.lower():
                    self._tag_ids[priority] = str(tag["gid"])
                    break
            else:
                data = {"name": name, "workspace": workspace_id}
                created = self._send("POST", "/tags", {**data, "color": color}, allow=(400,))
                if not created:
                    # Asana refused the colour: the tag is made without one.
                    created = self._send("POST", "/tags", data)
                self._tag_ids[priority] = str(created["gid"])
        return self._tag_ids[priority]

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
        project_id = self.project_id(project)
        data = {"name": title, "notes": description, "projects": [project_id], **_due(due)}
        if priority in PRIORITY_TAGS:
            data["tags"] = [self._tag_id(priority, self._projects[project][1])]
        task_id = str(self._send("POST", "/tasks", data)["gid"])
        if section_id:
            self.move_task(task_id, section_id)
        return task_id

    def update_task(self, task_id: str, changes: dict) -> None:
        """Changes priority or due date. The title is never in the changes."""
        if not changes.keys() <= {"priority", "due_date", "due_datetime"}:
            raise ValueError("only priority and due date can change")
        due = _due(changes)
        if due:
            self._send("PUT", f"/tasks/{task_id}", due)
        if changes.get("priority") in PRIORITY_TAGS:
            fields = {"opt_fields": "tags.name,workspace.gid"}
            current = self._request("GET", f"/tasks/{task_id}", params=fields).json().get("data") or {}
            workspace_id = str((current.get("workspace") or {}).get("gid") or "")
            wanted = self._tag_id(changes["priority"], workspace_id)
            self._send("POST", f"/tasks/{task_id}/addTag", {"tag": wanted})
            # The tag of the old priority goes away: a task has one priority.
            old_names = {name.lower() for name, _ in PRIORITY_TAGS.values()}
            for tag in current.get("tags") or []:
                if str(tag.get("gid")) != wanted and str(tag.get("name", "")).strip().lower() in old_names:
                    self._send("POST", f"/tasks/{task_id}/removeTag", {"tag": str(tag["gid"])})

    def close_task(self, task_id: str) -> None:
        """Completes the task. The task stays in Asana, and the owner can reopen it. A
        task that is already gone is not an error."""
        self._send("PUT", f"/tasks/{task_id}", {"completed": True}, allow=(404,))

    def move_task(self, task_id: str, section_id: str) -> None:
        """Moves the task to a section of its project. Nothing else of the task changes."""
        self._send("POST", f"/sections/{section_id}/addTask", {"task": task_id})

    def add_comment(self, task_id: str, text: str) -> None:
        self._send("POST", f"/tasks/{task_id}/stories", {"text": text})
