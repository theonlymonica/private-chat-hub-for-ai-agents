"""Configuration of the function. Every value comes from an environment variable.

The environment holds no secret: only the ARNs of the secrets.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

# The only OAuth scope of the Hub, and the only one that the app client hub-tasks can get.
SCOPE = "hub/read"
# The time zone of the owner. The model sees message times in this zone, and due times
# from the model are in this zone.
TIME_ZONE = "Europe/Berlin"
METRIC_NAMESPACE = "Hub"
SUCCESS_METRIC = "TasksRunSucceeded"

# The function takes no new chat after this time, and no new chunk after the second
# value. The Lambda timeout is 30 minutes, the maximum of Lambda.
STOP_NEW_CHATS_AFTER_SECONDS = 26 * 60
STOP_NEW_CHUNKS_AFTER_SECONDS = 28 * 60

CONTEXT_MESSAGES = 20
# Text of the new messages in one request to the model. About 6,000 to 8,000 tokens:
# a wide margin for any current model, with room for the context messages, the open
# tasks and the answer.
CHUNK_CHARACTERS = 24_000
MESSAGE_CHARACTERS = 4_000
# The limit of one answer, reasoning included. Amazon Ergo reasons before it answers, and
# one chunk of a test run used all of 6,000 tokens for it. When an
# answer stops at the limit, the function asks once more with the second limit.
MODEL_MAX_TOKENS = 16_000
MODEL_MAX_TOKENS_SECOND_TRY = 32_000
# A long chat goes to the model in chunks, oldest first. With each chunk the model also
# gets the most recent messages of the chat, up to this size, to see how a matter ended.
LATER_CHARACTERS = 8_000
# The model sees every open task of the chat, and the newest open tasks of the other
# chats up to this total, so that one matter has one task also across chats.
OPEN_TASKS_FOR_MODEL = 120
# Characters of the known details of a task that the model sees.
TASK_NOTES_CHARACTERS = 1_500
# Tasks in one request that asks the model for the area of tasks without one.
FILING_BATCH = 100


def parse_areas(value: str) -> tuple[str, ...]:
    """The areas of a comma-separated list, in order and without repeats. The word
    "none" means no areas."""
    if value.strip().lower() == "none":
        return ()
    areas: list[str] = []
    for name in value.split(","):
        name = " ".join(name.split())
        if name and name.lower() not in {area.lower() for area in areas}:
            areas.append(name)
    return tuple(areas)


@dataclass(frozen=True)
class Settings:
    model_id: str
    gateway_url: str
    cognito_token_url: str
    cognito_client_secret_arn: str
    todoist_token_secret_arn: str
    state_table: str
    lookback_days: int
    todoist_project: str
    task_language: str
    dry_run: bool
    # The areas of life that the tasks are filed in: one section of the Todoist project
    # for each, in this order. The last one is for a task that fits no other area.
    # Empty: the function uses no sections.
    task_areas: tuple[str, ...] = ()
    # The app that holds the tasks: "todoist" or "asana". The project name, the areas
    # and every rule are the same for both.
    task_destination: str = "todoist"
    asana_token_secret_arn: str = ""
    # The mailbox that the function also reads: "none" or "gmail". Read-only.
    mail_source: str = "none"
    mail_secret_arn: str = ""
    # False: only a dry run reads the mailbox, to rehearse. True: every run does.
    mail_live: bool = False
    # How far back the first read of the mailbox goes. After it, the cursor decides.
    mail_lookback_days: int = 14
    # Added to the search of new emails, in the format of the Gmail search box: for
    # example "-from:news@example.com" keeps a sender out.
    mail_query: str = ""

    @property
    def destination_token_secret_arn(self) -> str:
        if self.task_destination == "asana":
            return self.asana_token_secret_arn
        return self.todoist_token_secret_arn

    def area(self, name: str) -> str:
        """The configured area with this name, or the last one."""
        for area in self.task_areas:
            if area.lower() == " ".join(name.split()).lower():
                return area
        return self.task_areas[-1] if self.task_areas else ""

    @classmethod
    def from_environment(cls) -> "Settings":
        env = os.environ
        return cls(
            model_id=env["MODEL_ID"],
            gateway_url=env["GATEWAY_URL"],
            cognito_token_url=env["COGNITO_TOKEN_URL"],
            cognito_client_secret_arn=env["COGNITO_CLIENT_SECRET_ARN"],
            todoist_token_secret_arn=env.get("TODOIST_TOKEN_SECRET_ARN", ""),
            state_table=env["STATE_TABLE"],
            lookback_days=int(env.get("LOOKBACK_DAYS", "42")),
            todoist_project=env.get("TODOIST_PROJECT", "Chat"),
            task_language=env.get("TASK_LANGUAGE", "en"),
            dry_run=env.get("DRY_RUN", "false").strip().lower() == "true",
            task_areas=parse_areas(env.get("TASK_AREAS", "")),
            task_destination=env.get("TASK_DESTINATION", "todoist").strip().lower(),
            asana_token_secret_arn=env.get("ASANA_TOKEN_SECRET_ARN", ""),
            mail_source=env.get("MAIL_SOURCE", "none").strip().lower(),
            mail_secret_arn=env.get("MAIL_SECRET_ARN", ""),
            mail_live=env.get("MAIL_LIVE", "false").strip().lower() == "true",
            mail_lookback_days=int(env.get("MAIL_LOOKBACK_DAYS", "14")),
            mail_query=env.get("MAIL_QUERY", "").strip(),
        )
