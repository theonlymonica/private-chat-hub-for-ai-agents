"""One run of the function: read the chats, ask the model, write the tasks, move the cursors.

The logs hold counts, timings and error types only. They never hold message text, task
titles, names or tokens.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone

from . import settings
from .chats import ZONE, Chat, Message, split_into_chunks
from .mail import MAIL_CHAT, MailNotConfigured
from .model import Item, OpenTask
from .state import TaskRef, fingerprint
from .todoist import (
    PRIORITY_NAMES,
    PRIORITY_NUMBERS,
    TodoistNotConfigured,
    due_fields,
    is_more_urgent,
    parse_due,
)


class RunFailed(Exception):
    """The run failed. The message holds error types and counts only."""


def log(event: str, **fields) -> None:
    print(json.dumps({"event": event, **fields}, sort_keys=True))


@dataclass
class RunContext:
    config: settings.Settings
    hub: object
    model: object
    todoist: object
    state: object
    dry_run: bool
    ignore_cursors: bool
    since: datetime
    now: datetime
    clock: object
    started: float
    counts: Counter = field(default_factory=Counter)
    errors: Counter = field(default_factory=Counter)
    proposals: list[dict] = field(default_factory=list)
    # The place of the current chat in the order of the run (oldest activity first).
    position: int = 0
    # The references of the tasks that the function created, and every open task of the
    # Todoist project (the tasks of the function and the tasks of the owner) with its
    # current state. Loaded once in a run, when the first chat has news. A task that the
    # run creates joins the list, so the next chats see it. In a dry run the proposed
    # tasks join the list too, with made-up identifiers.
    refs: list[TaskRef] | None = None
    open_tasks: list[OpenTask] = field(default_factory=list)
    # The tasks whose comments the run already read.
    comments_read: set[str] = field(default_factory=set)
    # The section of the Todoist project for each area. Empty in a dry run, which
    # creates nothing, and when no area is configured.
    sections: dict[str, str] = field(default_factory=dict)
    # Dry run: the area proposed for each task that has none.
    filing: list[dict] = field(default_factory=list)
    # The mailbox of the owner, read-only. None: the function reads no mail.
    mail: object = None

    def elapsed(self) -> float:
        return self.clock() - self.started


def describe(context_text: str, chat: Chat) -> str:
    """The Todoist description: the context lines, an empty line, the chat name."""
    return f"{context_text}\n\nchat: {chat.title}" if context_text else f"chat: {chat.title}"


def _notes(description: str) -> str:
    """The context lines of a description, without the line of the chat name."""
    if description.startswith("chat: "):
        return ""
    return description.rsplit("\n\nchat: ", 1)[0].strip()[-settings.TASK_NOTES_CHARACTERS :]


async def _load_open_tasks(run: RunContext) -> None:
    """Reads every open task of the Todoist project, once in a run."""
    if run.refs is not None:
        return
    refs = await asyncio.to_thread(run.state.load_tasks)
    try:
        listed = await asyncio.to_thread(run.todoist.list_open_tasks, run.config.todoist_project)
    except TodoistNotConfigured:
        if not run.dry_run:
            raise
        # A dry run works before the owner stores the token: it then knows no task.
        run.counts["todoist_not_configured"] = 1
        run.refs = refs
        return
    by_id = {task.id: task for task in listed}
    found: list[OpenTask] = []
    ours: set[str] = set()
    # The open tasks of the function that are in the project and in no section.
    unfiled: dict[str, str] = {}
    for ref in refs:
        if ref.status != "open":
            continue
        current = by_id.get(ref.task_id)
        if current is None:
            # Not in the project: closed, or moved to another project by the owner.
            current = await asyncio.to_thread(run.todoist.get_open_task, ref.task_id)
        if current is None:
            # The owner completed or deleted the task in Todoist.
            ref.status = "closed"
            run.counts["tasks_closed_by_owner"] += 1
            if not run.dry_run:
                await asyncio.to_thread(run.state.close_task, ref.task_id)
            continue
        ours.add(current.id)
        found.append(_open_task(current, chat_id=ref.chat_id, created=current.added_at or ref.created_at))
        if not ref.area and current.id in by_id and not current.section_id:
            unfiled[current.id] = current.title
    # The other open tasks of the project: the owner created them, by hand or with another
    # tool. New information about their matter goes to them too.
    theirs = [_open_task(task, chat_id="", created=task.added_at) for task in listed if task.id not in ours]
    run.open_tasks = sorted(found + theirs, key=lambda task: task.created)
    run.refs = refs
    run.counts["open_tasks"] = len(run.open_tasks)
    run.counts["open_tasks_of_the_owner"] = len(theirs)
    await _file_tasks(run, unfiled)


async def _file_tasks(run: RunContext, unfiled: dict[str, str]) -> None:
    """Finds the section of each area, and puts in its section every open task of the
    function that has no area yet (the tasks made before the areas, or made while
    Todoist had no sections). The model names the area from the title alone.

    A task is filed once. A task that the owner wrote, a task that the owner already
    put in a section, and a task that the owner moved to another project stay where
    they are. An error here does not stop the reading of the chats: the next run files
    what is left."""
    areas = run.config.task_areas
    if not areas:
        return
    try:
        if not run.dry_run:
            run.sections = await asyncio.to_thread(
                run.todoist.sections, run.config.todoist_project, areas
            )
        refs = {ref.task_id: ref for ref in run.refs}
        ids = list(unfiled)
        for start in range(0, len(ids), settings.FILING_BATCH):
            batch = {task_id: unfiled[task_id] for task_id in ids[start : start + settings.FILING_BATCH]}
            filing = await asyncio.to_thread(run.model.file, batch)
            run.counts["filing_requests"] += 1
            run.counts["model_input_tokens"] += filing.input_tokens
            run.counts["model_output_tokens"] += filing.output_tokens
            if filing.areas is None:
                run.counts["filing_requests_skipped"] += 1
                run.errors[f"model:{filing.error}"] += 1
                continue
            for task_id in batch:
                if task_id not in filing.areas:
                    run.counts["tasks_left_without_an_area"] += 1
                    continue
                area = run.config.area(filing.areas[task_id])
                if run.dry_run:
                    run.filing.append({"task_id": task_id, "title": batch[task_id], "area": area})
                else:
                    await asyncio.to_thread(run.todoist.move_task, task_id, run.sections[area])
                    await asyncio.to_thread(run.state.set_area, task_id, area)
                    refs[task_id].area = area
                run.counts["tasks_filed"] += 1
    except Exception as error:
        run.counts["filing_failed"] = 1
        run.errors[type(error).__name__] += 1


def _open_task(current, *, chat_id: str, created: str) -> OpenTask:
    return OpenTask(
        id=current.id,
        title=current.title,
        priority=PRIORITY_NAMES.get(current.priority, "normal"),
        due_date=current.due_date,
        due_time=current.due_time,
        # The title as it is now: the owner can change it.
        fingerprint=fingerprint(current.title),
        chat_id=chat_id,
        notes=_notes(current.description),
        created=created,
    )


async def _with_comments(run: RunContext, task: OpenTask) -> OpenTask:
    """The task with its comments in the notes. Each task is read once in a run, and
    only when the run needs its details."""
    if task.id in run.comments_read:
        return task
    run.comments_read.add(task.id)
    comments = await asyncio.to_thread(run.todoist.list_comments, task.id)
    run.counts["comment_lists_read"] += 1
    if not comments:
        return task
    notes = "\n".join(filter(None, [task.notes, *(_notes(comment) for comment in comments)]))
    updated = replace(task, notes=notes[-settings.TASK_NOTES_CHARACTERS :])
    run.open_tasks[run.open_tasks.index(task)] = updated
    return updated


async def _tasks_for_model(run: RunContext, chat: Chat) -> list[OpenTask]:
    """Every open task of this chat, then the newest of the other open tasks."""
    mine = [task for task in run.open_tasks if task.chat_id == chat.id]
    room = max(0, settings.OPEN_TASKS_FOR_MODEL - len(mine))
    others = [task for task in reversed(run.open_tasks) if task.chat_id != chat.id][:room]
    return [
        await _with_comments(run, task) if task.shows_details_to(chat.id) else task
        for task in mine + others
    ]


def _proposal(
    chat: Chat, action: str, item: Item, source: str, task_id: str, position: int = 0, area: str = ""
) -> dict:
    return {
        "chat": chat.title,
        "chat_position": position,
        "action": action,
        # For "create": the area that the task goes to. An existing task keeps its area.
        "area": area or None,
        # For "create": the made-up identifier of the proposed task. For "update": the
        # task that gets the new information, proposed in this run or open in Todoist.
        "task_id": task_id,
        "title": item.title,
        "context": item.context,
        "priority": item.priority,
        "due_date": item.due_date.isoformat() if item.due_date else None,
        "due_time": item.due_time.strftime("%H:%M") if item.due_time else None,
        "source_message_id": source,
    }


async def _create(run: RunContext, chat: Chat, item: Item, source: str) -> None:
    title_hash = fingerprint(item.title)
    due = due_fields(item.priority, item.due_date, item.due_time)
    due_date, due_time = parse_due({"date": due.get("due_datetime") or due.get("due_date")})
    # The area of the configured list, or the last one for a name that is not in it.
    area = run.config.area(item.area)
    if run.dry_run:
        task_id = f"proposed-{run.counts['tasks_created'] + 1}"
        run.proposals.append(_proposal(chat, "create", item, source, task_id, run.position, area))
    else:
        # Without a section (the sections could not be read), the task is created in
        # no section, and a later run files it.
        section_id = run.sections.get(area)
        task_id = await asyncio.to_thread(
            run.todoist.create_task,
            project=run.config.todoist_project,
            title=item.title,
            description=describe(item.context, chat),
            priority=PRIORITY_NUMBERS[item.priority],
            due=due,
            section_id=section_id,
        )
        ref = TaskRef(
            task_id=task_id,
            chat_id=chat.id,
            source_message_id=source,
            fingerprint=title_hash,
            area=area if section_id else "",
        )
        await asyncio.to_thread(run.state.put_task, ref)
        run.refs.append(ref)
    # A new task has no comment to read.
    run.comments_read.add(task_id)
    run.open_tasks.append(
        OpenTask(
            id=task_id,
            title=item.title,
            priority=item.priority,
            due_date=due_date,
            due_time=due_time,
            fingerprint=title_hash,
            chat_id=chat.id,
            notes=item.context,
            created=run.now.isoformat(),
        )
    )
    run.counts["tasks_created"] += 1


async def _update(run: RunContext, chat: Chat, target: OpenTask, item: Item, source: str) -> None:
    """Adds the new information as a comment. Priority and due date change only to a
    more urgent value. The title never changes."""
    target = await _with_comments(run, target)
    changes: dict = {}
    priority = target.priority
    if PRIORITY_NUMBERS[item.priority] > PRIORITY_NUMBERS[target.priority]:
        priority = item.priority
        changes["priority"] = PRIORITY_NUMBERS[item.priority]
    due = due_fields(priority, item.due_date, item.due_time)
    new_due = parse_due({"date": due.get("due_datetime") or due.get("due_date")})
    old_due = (target.due_date, target.due_time)
    if due and is_more_urgent(new_due, old_due):
        changes.update(due)
    else:
        new_due = old_due
    # The same lines again are not news.
    news = item.context if item.context and item.context not in target.notes else ""
    if not news and not changes:
        run.counts["items_without_news"] += 1
        return
    if run.dry_run:
        run.proposals.append(_proposal(chat, "update", item, source, target.id, run.position))
    else:
        if news:
            # The comment names the chat: the information can come from another chat
            # than the one of the task.
            await asyncio.to_thread(run.todoist.add_comment, target.id, describe(news, chat))
        if changes:
            await asyncio.to_thread(run.todoist.update_task, target.id, changes)
    notes = f"{target.notes}\n{news}".strip() if news else target.notes
    run.open_tasks[run.open_tasks.index(target)] = replace(
        target,
        priority=priority,
        due_date=new_due[0],
        due_time=new_due[1],
        notes=notes[-settings.TASK_NOTES_CHARACTERS :],
    )
    run.counts["tasks_updated"] += 1
    if target.chat_id != chat.id:
        run.counts["tasks_updated_from_another_chat"] += 1


def _most_recent(messages: list[Message], limit: int) -> list[Message]:
    """The last messages of the list that fit the limit, oldest first."""
    picked: list[Message] = []
    size = 0
    for message in reversed(messages):
        size += len(message.text or "") + 80
        if picked and size > limit:
            break
        picked.append(message)
    return picked[::-1]


async def _complete(run: RunContext, chat: Chat, target: OpenTask, item: Item, source: str) -> None:
    """The chat shows that the matter is done: a comment says what happened, then the
    task is completed. Only for a task that the function created: a task that the owner
    wrote gets the comment and stays open."""
    if not target.chat_id:
        run.counts["completions_left_to_the_owner"] += 1
        await _update(run, chat, target, item.model_copy(update={"priority": "normal", "due_date": None, "due_time": None}), source)
        return
    if run.dry_run:
        run.proposals.append(_proposal(chat, "complete", item, source, target.id, run.position))
    else:
        if item.context:
            await asyncio.to_thread(run.todoist.add_comment, target.id, describe(item.context, chat))
        await asyncio.to_thread(run.todoist.close_task, target.id)
        await asyncio.to_thread(run.state.close_task, target.id)
    for ref in run.refs or []:
        if ref.task_id == target.id:
            ref.status = "closed"
    run.open_tasks.remove(target)
    run.counts["tasks_completed"] += 1


async def _apply(run: RunContext, chat: Chat, chunk: list[Message], items: list[Item]) -> None:
    chunk_ids = {message.id for message in chunk}
    today = run.now.astimezone(ZONE).date()
    for item in items:
        source = item.source_message_id if item.source_message_id in chunk_ids else chunk[-1].id
        if item.action == "complete":
            target = next((task for task in run.open_tasks if task.id == item.existing_task_id), None)
            if target is None:
                # Done, and no open task for it: there is nothing to do.
                run.counts["completions_without_a_task"] += 1
            else:
                await _complete(run, chat, target, item, source)
            continue
        in_the_past = item.due_date is not None and item.due_date < today
        if in_the_past:
            # The prompt forbids a due date before today. The code does not trust it: a
            # new task for a date that has passed is never created, and an update never
            # brings a date of the past.
            run.counts["items_with_a_past_date"] += 1
            if item.action == "create":
                continue
            item = item.model_copy(update={"due_date": None, "due_time": None})
        title_hash = fingerprint(item.title)
        target = None
        if item.action == "update":
            target = next((task for task in run.open_tasks if task.id == item.existing_task_id), None)
        if target is None:
            # A new item with the title of an open task is an update of that task.
            target = next((task for task in run.open_tasks if task.fingerprint == title_hash), None)
        if target is not None:
            await _update(run, chat, target, item, source)
            continue
        closed_before = any(
            ref.status == "closed"
            and ref.chat_id == chat.id
            and ref.source_message_id == source
            and ref.fingerprint == title_hash
            for ref in run.refs
        )
        if closed_before:
            # The owner already completed or deleted this task for this message.
            run.counts["items_already_closed"] += 1
            continue
        await _create(run, chat, item, source)


async def _process_chat(run: RunContext, chat: Chat) -> None:
    stored = await asyncio.to_thread(run.state.load_cursor, chat.id)
    cursor = None if run.ignore_cursors else stored
    if (
        cursor
        and cursor.last_message_time
        and chat.last_activity
        and chat.last_activity <= cursor.last_message_time
    ):
        run.counts["chats_without_news"] += 1
        return

    fetched: list[Message] = []
    if cursor:
        fetched = await run.hub.messages_after(chat.id, cursor.sort_key)
        if fetched and cursor.chat_ref and fetched[0].chat_ref != cursor.chat_ref:
            # The chat number now names another chat (for example after a restore).
            run.counts["chats_renumbered"] += 1
            cursor = None
    if not cursor:
        fetched = await run.hub.messages_since(chat.id, run.since)
    run.counts["chats_read"] += 1
    run.counts["messages_read"] += len(fetched)
    if not fetched:
        return

    readable = [message for message in fetched if message.text]
    if not readable:
        if not run.dry_run:
            await asyncio.to_thread(run.state.save_cursor, chat.id, fetched[-1])
        return

    earlier = await run.hub.messages_before(chat.id, fetched[0].sort_key)
    context = [message for message in earlier if message.text][-settings.CONTEXT_MESSAGES :]
    await _load_open_tasks(run)

    chunks = split_into_chunks(readable)
    for index, chunk in enumerate(chunks):
        if index and run.elapsed() > settings.STOP_NEW_CHUNKS_AFTER_SECONDS:
            run.counts["chats_left_unfinished"] += 1
            return
        shown = await _tasks_for_model(run, chat)
        # What came after this chunk in the chat: it tells how a matter ended.
        later = _most_recent(readable[readable.index(chunk[-1]) + 1 :], settings.LATER_CHARACTERS)
        extraction = await asyncio.to_thread(
            run.model.extract, chat, context, chunk, shown, run.now, later
        )
        run.counts["chunks_sent"] += 1
        run.counts["messages_sent"] += len(chunk)
        run.counts["model_input_tokens"] += extraction.input_tokens
        run.counts["model_output_tokens"] += extraction.output_tokens
        if extraction.items is None:
            run.counts["chunks_skipped"] += 1
            run.errors[f"model:{extraction.error}"] += 1
        else:
            run.counts["items_returned"] += len(extraction.items)
            await _apply(run, chat, chunk, extraction.items)
        # The cursor moves only after the Todoist writes of the chunk succeeded.
        last = chunk[-1] if index < len(chunks) - 1 else fetched[-1]
        if not run.dry_run:
            await asyncio.to_thread(run.state.save_cursor, chat.id, last)
        context = (context + chunk)[-settings.CONTEXT_MESSAGES :]


async def _process_mail(run: RunContext) -> None:
    """The new emails of the inbox, after the chats: an email can add to a task, complete
    it, or (rarely) open one. The mailbox has one cursor, the time of the last email that
    was processed. It moves after the writes of each chunk, as for a chat."""
    stored = await asyncio.to_thread(run.state.load_cursor, MAIL_CHAT.id)
    cursor = None if run.ignore_cursors else stored
    if cursor:
        since = datetime.fromtimestamp(int(cursor.sort_key) / 1000, tz=timezone.utc)
    else:
        # The first read goes back a few days, not the whole look-back of the chats.
        since = max(run.since, run.now - timedelta(days=run.config.mail_lookback_days))
    try:
        mails = await asyncio.to_thread(run.mail.list_since, since, run.config.mail_query)
    except MailNotConfigured:
        if not run.dry_run:
            raise
        # A dry run works before the owner authorizes the mailbox: it then reads no mail.
        run.counts["mail_not_configured"] = 1
        return
    run.counts["mails_read"] = len(mails)
    if not mails:
        return
    new = [mail.as_message() for mail in mails]
    await _load_open_tasks(run)
    chunks = split_into_chunks(new)
    for index, chunk in enumerate(chunks):
        if run.elapsed() > settings.STOP_NEW_CHUNKS_AFTER_SECONDS:
            run.counts["mails_left_for_next_run"] = sum(len(left) for left in chunks[index:])
            return
        shown = await _tasks_for_model(run, MAIL_CHAT)
        extraction = await asyncio.to_thread(run.model.extract_mail, chunk, shown, run.now, MAIL_CHAT.id)
        run.counts["mail_chunks_sent"] += 1
        run.counts["mails_sent"] += len(chunk)
        run.counts["model_input_tokens"] += extraction.input_tokens
        run.counts["model_output_tokens"] += extraction.output_tokens
        if extraction.items is None:
            run.counts["mail_chunks_skipped"] += 1
            run.errors[f"model:{extraction.error}"] += 1
        else:
            run.counts["mail_items_returned"] += len(extraction.items)
            await _apply(run, MAIL_CHAT, chunk, extraction.items)
        if not run.dry_run:
            await asyncio.to_thread(run.state.save_cursor, MAIL_CHAT.id, chunk[-1])


async def run_once(config: settings.Settings, *, hub, model, todoist, state, event: dict, mail=None, now: datetime | None = None, clock=time.monotonic, started: float | None = None) -> dict:
    """Runs once. Returns the counts, and in a dry run also the proposed items."""
    now = now or datetime.now(timezone.utc)
    dry_run = config.dry_run or event.get("dry_run") is True
    lookback_days = config.lookback_days
    ignore_cursors = False
    if dry_run and event.get("lookback_days") is not None:
        # Only a dry run can look at another period. It reads that period again, also
        # for chats that already have a cursor.
        lookback_days = max(1, min(int(event["lookback_days"]), 365))
        ignore_cursors = True
    # Only a dry run can leave the chats out, to rehearse the mailbox alone.
    only_mail = dry_run and event.get("only") == "mail"
    run = RunContext(
        config=config,
        hub=hub,
        model=model,
        todoist=todoist,
        state=state,
        dry_run=dry_run,
        ignore_cursors=ignore_cursors,
        since=now - timedelta(days=lookback_days),
        now=now,
        clock=clock,
        started=clock() if started is None else started,
        mail=mail,
    )

    if config.task_areas and not only_mail:
        # Filing does not wait for a chat with news: a run with nothing new still puts
        # the tasks without an area in their sections.
        try:
            await _load_open_tasks(run)
        except Exception as error:
            run.counts["filing_failed"] = 1
            run.errors[type(error).__name__] += 1

    chats = [] if only_mail else await hub.list_chats(run.since)
    run.counts["chats_listed"] = len(chats)
    # Oldest activity first. A chat without a time goes first.
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    chats.sort(key=lambda chat: chat.last_activity or oldest)

    for position, chat in enumerate(chats):
        if run.elapsed() > settings.STOP_NEW_CHATS_AFTER_SECONDS:
            run.counts["chats_left_for_next_run"] = len(chats) - position
            break
        run.position = position
        try:
            await _process_chat(run, chat)
        except Exception as error:  # One chat must not stop the others.
            run.counts["chats_failed"] += 1
            run.errors[type(error).__name__] += 1

    # The mailbox comes after the chats, so that a confirmation email finds the task
    # that a chat of the same run opened. Until the owner turns it on for real runs
    # (mail_live), only a dry run reads it.
    if run.mail is not None and (dry_run or config.mail_live):
        position = len(chats)
        run.position = position
        if run.elapsed() > settings.STOP_NEW_CHATS_AFTER_SECONDS:
            run.counts["mail_left_for_next_run"] = 1
        else:
            try:
                await _process_mail(run)
            except Exception as error:  # The chats of this run keep their tasks.
                run.counts["mail_failed"] = 1
                run.errors[type(error).__name__] += 1

    summary = {
        "dry_run": dry_run,
        "lookback_days": lookback_days,
        "seconds": round(run.elapsed(), 1),
        "counts": dict(sorted(run.counts.items())),
        "errors": dict(sorted(run.errors.items())),
    }
    log("run_finished", **summary)
    if dry_run:
        return {**summary, "items": run.proposals, "filing": run.filing}
    return summary


class LazyTodoist:
    """Reads the token of the task app (Todoist or Asana) only when the run needs the
    app. Without a token, a dry run goes on with no known task, and a real run fails."""

    def __init__(self, secrets_client, secret_arn: str, destination: str = "todoist") -> None:
        if destination not in ("todoist", "asana"):
            raise ValueError("unknown task destination")
        self._secrets = secrets_client
        self._secret_arn = secret_arn
        self._destination = destination
        self._client = None

    def _get(self):
        if self._client is None:
            try:
                token = self._secrets.get_secret_value(SecretId=self._secret_arn).get("SecretString", "")
            except self._secrets.exceptions.ResourceNotFoundException:
                token = ""
            if not token.strip():
                raise TodoistNotConfigured("the token secret of the task app has no value")
            if self._destination == "asana":
                from .asana import Asana

                self._client = Asana(token.strip())
            else:
                from .todoist import Todoist

                self._client = Todoist(token.strip())
        return self._client

    def __getattr__(self, name: str):
        return getattr(self._get(), name)


class LazyMail:
    """Reads the authorization of the mailbox only when the run reads the mail. The
    secret holds a JSON object with client_id, client_secret and refresh_token, written
    by tools/gmail_authorize.py on the computer of the owner."""

    def __init__(self, secrets_client, secret_arn: str) -> None:
        self._secrets = secrets_client
        self._secret_arn = secret_arn
        self._client = None

    def _get(self):
        if self._client is None:
            from .mail import CREDENTIAL_KEYS, Gmail

            try:
                value = self._secrets.get_secret_value(SecretId=self._secret_arn).get("SecretString", "")
            except self._secrets.exceptions.ResourceNotFoundException:
                value = ""
            try:
                credentials = json.loads(value) if value.strip() else {}
            except ValueError:
                credentials = {}
            if not isinstance(credentials, dict) or not all(credentials.get(key) for key in CREDENTIAL_KEYS):
                raise MailNotConfigured("the secret of the mailbox has no authorization")
            self._client = Gmail(credentials)
        return self._client

    def __getattr__(self, name: str):
        return getattr(self._get(), name)


async def _main(config: settings.Settings, event: dict, started: float) -> dict:
    import boto3

    from .gateway import Hub, access_token
    from .model import Model
    from .state import State

    secrets = boto3.client("secretsmanager")
    token = access_token(config, secrets)
    async with Hub.connect(config.gateway_url, token) as hub:
        return await run_once(
            config,
            hub=hub,
            model=Model(
                boto3.client("bedrock-runtime"), config.model_id, config.task_language, config.task_areas
            ),
            todoist=LazyTodoist(secrets, config.destination_token_secret_arn, config.task_destination),
            state=State(boto3.resource("dynamodb").Table(config.state_table)),
            mail=LazyMail(secrets, config.mail_secret_arn) if config.mail_source == "gmail" else None,
            event=event,
            started=started,
        )


def handle(event: dict, context) -> dict:
    # The HTTP libraries log request URLs at INFO. Keep them out of the logs.
    logging.getLogger().setLevel(logging.WARNING)
    # The MCP SDK can log a message that it cannot parse: that would be chat content.
    logging.getLogger("mcp").setLevel(logging.CRITICAL)
    started = time.monotonic()
    try:
        config = settings.Settings.from_environment()
        result = asyncio.run(_main(config, event if isinstance(event, dict) else {}, started))
    except Exception as error:
        # Only the type: the text of an error can hold content or identifiers.
        log("run_failed", error=type(error).__name__)
        raise RunFailed(type(error).__name__) from None
    counts = result["counts"]
    if counts.get("chats_failed") or counts.get("filing_failed") or counts.get("mail_failed"):
        # The chats that went well keep their tasks and their cursors. The run still
        # counts as failed, so that the alarm tells the owner.
        failed = counts.get("chats_failed", 0)
        filing = "failed" if counts.get("filing_failed") else "ok"
        mail = "failed" if counts.get("mail_failed") else "ok"
        raise RunFailed(f"{failed} chats failed, filing {filing}, mail {mail}: {result['errors']}")

    import boto3

    boto3.client("cloudwatch").put_metric_data(
        Namespace=settings.METRIC_NAMESPACE,
        MetricData=[{"MetricName": settings.SUCCESS_METRIC, "Value": 1, "Unit": "Count"}],
    )
    return result
