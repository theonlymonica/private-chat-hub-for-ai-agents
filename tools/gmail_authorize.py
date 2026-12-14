#!/usr/bin/env python3
"""Authorizes the hub-tasks function to read the owner's Gmail mailbox, read-only.

The owner runs this once, on the owner's own computer, after creating a Google Cloud
project with an OAuth client of the type "Desktop app" (RUNBOOK.md):

    .venv/bin/python tools/gmail_authorize.py ~/Downloads/<client file>.json

What it does:

1. Opens the Google consent page in the browser. The only scope it asks for is
   gmail.readonly: read messages and settings, nothing else.
2. Receives the answer of Google on 127.0.0.1 (a port that is open only while this
   script waits) and exchanges it for a refresh token, with PKCE.
3. Checks that the Gmail API answers with that authorization.
4. Stores the client ID, the client secret and the refresh token in the Secrets Manager
   secret hub/gmail-oauth. It prints none of them.

Nothing of the Hub runs on this computer afterwards: the script ends, and the function
in AWS uses the secret. To take the access away, remove the app at
https://myaccount.google.com/connections or delete the OAuth client in Google Cloud.

Google OAuth for installed apps, from its reference page (December 2026):
authorization endpoint https://accounts.google.com/o/oauth2/v2/auth with client_id,
redirect_uri (a loopback address for a desktop client), response_type=code, scope,
code_challenge, code_challenge_method=S256 and state; token endpoint
https://oauth2.googleapis.com/token with client_id, client_secret, code, code_verifier,
grant_type=authorization_code and redirect_uri.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

AUTHORIZATION_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
CHECK_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages?maxResults=1"
SECRET_ID = "hub/gmail-oauth"
WAIT_SECONDS = 300


class Failed(Exception):
    """The message is for the owner. It holds no secret."""


def read_client(path: Path) -> tuple[str, str]:
    """The client ID and the client secret of the file that Google Cloud gives for an
    OAuth client. The values are under one top-level key, or at the top level."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        raise Failed(f"cannot read a JSON object from {path}") from None
    candidates = [data] + [value for value in data.values() if isinstance(value, dict)] if isinstance(data, dict) else []
    for candidate in candidates:
        if candidate.get("client_id") and candidate.get("client_secret"):
            return str(candidate["client_id"]), str(candidate["client_secret"])
    raise Failed("the file has no client_id and client_secret: download the JSON of the Desktop app client")


def challenge_for(verifier: str) -> str:
    """The PKCE challenge of a verifier, method S256."""
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


def authorization_url(client_id: str, redirect_uri: str, challenge: str, state: str) -> str:
    query = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": SCOPE,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
        # A refresh token, and the consent page also when the owner authorized before.
        "access_type": "offline",
        "prompt": "consent",
    }
    return f"{AUTHORIZATION_URL}?{urllib.parse.urlencode(query)}"


def read_answer(query: str, state: str) -> str:
    """The authorization code of the redirect that Google sent to the loopback address."""
    answer = urllib.parse.parse_qs(query)
    if answer.get("state", [""])[0] != state:
        raise Failed("the answer does not belong to this request (state mismatch)")
    if "error" in answer:
        raise Failed(f"Google answered: {answer['error'][0]}")
    if not answer.get("code"):
        raise Failed("the answer has no authorization code")
    return answer["code"][0]


def wait_for_answer(server: HTTPServer, state: str, seconds: float = WAIT_SECONDS) -> str:
    result: dict[str, str] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            query = urllib.parse.urlsplit(self.path).query
            if "state=" not in query:
                # For example the request of the browser for an icon.
                self.send_response(404)
                self.end_headers()
                return
            try:
                result["code"] = read_answer(query, state)
                text = "Done. You can close this window and go back to the terminal."
            except Failed as error:
                result["error"] = str(error)
                text = "The authorization did not complete. See the terminal."
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(text.encode())

        def log_message(self, *args):  # The request line holds the code: never log it.
            pass

    server.RequestHandlerClass = Handler
    deadline = time.monotonic() + seconds
    while not result:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Failed(f"no answer from the browser in {seconds} seconds")
        # One request, or nothing until the time is over.
        server.timeout = remaining
        server.handle_request()
    if "error" in result:
        raise Failed(result["error"])
    return result["code"]


def post_form(url: str, fields: dict[str, str], opener=urllib.request.urlopen) -> dict:
    request = urllib.request.Request(url, data=urllib.parse.urlencode(fields).encode(), method="POST")
    try:
        with opener(request, timeout=30) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as error:
        try:
            reason = json.loads(error.read()).get("error", "")
        except ValueError:
            reason = ""
        raise Failed(f"the token request failed: HTTP {error.code} {reason}".strip()) from None


def exchange(client_id: str, client_secret: str, code: str, verifier: str, redirect_uri: str, opener=urllib.request.urlopen) -> dict:
    """The answer of the token endpoint for an authorization code. It must hold a refresh
    token and the read-only scope."""
    tokens = post_form(
        TOKEN_URL,
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
            "code_verifier": verifier,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
        },
        opener,
    )
    if not tokens.get("refresh_token"):
        raise Failed("Google gave no refresh token")
    if SCOPE not in str(tokens.get("scope", "")).split():
        raise Failed("the authorization does not include the read-only Gmail scope")
    return tokens


def check_mailbox(access_token: str, opener=urllib.request.urlopen) -> None:
    request = urllib.request.Request(CHECK_URL, headers={"Authorization": f"Bearer {access_token}"})
    try:
        with opener(request, timeout=30) as response:
            response.read()
    except urllib.error.HTTPError as error:
        hint = " (is the Gmail API enabled in the Google Cloud project?)" if error.code == 403 else ""
        raise Failed(f"the Gmail API answered HTTP {error.code}{hint}") from None


def main() -> int:
    parser = argparse.ArgumentParser(description="Authorize hub-tasks to read the Gmail mailbox, read-only.")
    parser.add_argument("client_file", type=Path, help="the JSON file of the Desktop app OAuth client")
    parser.add_argument("--profile", default="my-aws-profile", help="AWS profile")
    parser.add_argument("--region", default="eu-central-1", help="AWS Region of the secret")
    parser.add_argument("--secret-id", default=SECRET_ID)
    arguments = parser.parse_args()
    try:
        client_id, client_secret = read_client(arguments.client_file.expanduser())
        import boto3
        from botocore.config import Config

        # Short timeouts: with the defaults, a connection to AWS that gets no answer leaves
        # the script waiting for minutes after the secret is already written.
        store = boto3.Session(profile_name=arguments.profile, region_name=arguments.region).client(
            "secretsmanager", config=Config(connect_timeout=10, read_timeout=20, retries={"max_attempts": 3})
        )
        # Before the browser opens: fail now if the secret is not there or not reachable.
        store.describe_secret(SecretId=arguments.secret_id)

        verifier = secrets.token_urlsafe(64)
        state = secrets.token_urlsafe(24)
        server = HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
        redirect_uri = f"http://127.0.0.1:{server.server_address[1]}"
        url = authorization_url(client_id, redirect_uri, challenge_for(verifier), state)
        print("Opening the Google consent page in the browser. If it does not open, copy this address:")
        print(url)
        webbrowser.open(url)
        try:
            code = wait_for_answer(server, state)
        finally:
            server.server_close()
        tokens = exchange(client_id, client_secret, code, verifier, redirect_uri)
        check_mailbox(tokens["access_token"])
        store.put_secret_value(
            SecretId=arguments.secret_id,
            SecretString=json.dumps(
                {"client_id": client_id, "client_secret": client_secret, "refresh_token": tokens["refresh_token"]}
            ),
        )
    except Failed as error:
        print(f"Not done: {error}", file=sys.stderr)
        return 1
    except Exception as error:  # For example no answer from AWS. The type only: no value.
        print(f"Not done: {type(error).__name__}. Run the script again.", file=sys.stderr)
        return 1
    print(f"Done. The authorization is in the secret {arguments.secret_id}. Nothing was printed or saved elsewhere.")
    print(f"You can now delete {arguments.client_file}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
