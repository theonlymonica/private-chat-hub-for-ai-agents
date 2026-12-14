"""The script that the owner runs once to authorize read-only access to Gmail.
No browser, no Google and no AWS here: the parts are tested one by one."""

import importlib.util
import io
import json
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location("gmail_authorize", Path(__file__).parent.parent / "tools" / "gmail_authorize.py")
tool = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(tool)


class Answer(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_the_client_file_is_read_in_both_layouts(tmp_path):
    nested = tmp_path / "nested.json"
    nested.write_text(json.dumps({"installed": {"client_id": "id", "client_secret": "cs", "token_uri": "x"}}))
    flat = tmp_path / "flat.json"
    flat.write_text(json.dumps({"client_id": "id2", "client_secret": "cs2"}))
    assert tool.read_client(nested) == ("id", "cs") and tool.read_client(flat) == ("id2", "cs2")
    empty = tmp_path / "empty.json"
    empty.write_text("{}")
    for path in (empty, tmp_path / "missing.json"):
        with pytest.raises(tool.Failed):
            tool.read_client(path)


def test_the_consent_page_asks_for_the_read_only_scope_alone_with_pkce():
    # The example of RFC 7636, appendix B.
    assert tool.challenge_for("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk") == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
    url = urllib.parse.urlsplit(tool.authorization_url("id", "http://127.0.0.1:5000", "challenge", "state1"))
    assert f"{url.scheme}://{url.netloc}{url.path}" == "https://accounts.google.com/o/oauth2/v2/auth"
    query = dict(urllib.parse.parse_qsl(url.query))
    assert query["scope"] == "https://www.googleapis.com/auth/gmail.readonly"
    assert (query["response_type"], query["code_challenge_method"], query["code_challenge"]) == ("code", "S256", "challenge")
    assert (query["client_id"], query["redirect_uri"], query["state"]) == ("id", "http://127.0.0.1:5000", "state1")
    assert "client_secret" not in query


def test_the_answer_of_google_is_accepted_only_with_the_same_state():
    assert tool.read_answer("state=s1&code=abc", "s1") == "abc"
    for query in ("state=other&code=abc", "state=s1&error=access_denied", "state=s1"):
        with pytest.raises(tool.Failed):
            tool.read_answer(query, "s1")


def test_the_loopback_server_takes_one_answer_and_logs_nothing(capsys):
    server = HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    port = server.server_address[1]

    def browser():
        # A stray request first, then the redirect of Google.
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/favicon.ico", timeout=5)
        except urllib.error.HTTPError:
            pass
        urllib.request.urlopen(f"http://127.0.0.1:{port}/?state=s1&code=the-code", timeout=5).read()

    thread = threading.Thread(target=browser)
    thread.start()
    try:
        assert tool.wait_for_answer(server, "s1", seconds=10) == "the-code"
    finally:
        thread.join()
        server.server_close()
    printed = capsys.readouterr()
    assert "the-code" not in printed.out + printed.err
    server = HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    try:
        with pytest.raises(tool.Failed):
            tool.wait_for_answer(server, "s1", seconds=0.2)
    finally:
        server.server_close()


def test_the_exchange_needs_a_refresh_token_and_the_scope():
    sent = {}

    def opener(request, timeout):
        sent["url"] = request.full_url
        sent["form"] = dict(urllib.parse.parse_qsl(request.data.decode()))
        return Answer(json.dumps(sent["answer"]).encode())

    sent["answer"] = {"access_token": "at", "refresh_token": "rt", "scope": f"openid {tool.SCOPE}"}
    tokens = tool.exchange("id", "cs", "code1", "verifier1", "http://127.0.0.1:5000", opener)
    assert tokens["refresh_token"] == "rt" and sent["url"] == "https://oauth2.googleapis.com/token"
    assert sent["form"] == {
        "client_id": "id", "client_secret": "cs", "code": "code1", "code_verifier": "verifier1",
        "grant_type": "authorization_code", "redirect_uri": "http://127.0.0.1:5000",
    }
    for answer in ({"access_token": "at", "scope": tool.SCOPE}, {"access_token": "at", "refresh_token": "rt", "scope": "https://mail.google.com/"}):
        sent["answer"] = answer
        with pytest.raises(tool.Failed):
            tool.exchange("id", "cs", "code1", "verifier1", "http://127.0.0.1:5000", opener)

    def refused(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 400, "Bad Request", {}, io.BytesIO(b'{"error": "invalid_grant"}'))

    with pytest.raises(tool.Failed) as failed:
        tool.exchange("id", "cs", "code1", "verifier1", "http://127.0.0.1:5000", refused)
    assert "invalid_grant" in str(failed.value) and "cs" not in str(failed.value).split()

    def forbidden(request, timeout):
        assert request.get_header("Authorization") == "Bearer at"
        raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", {}, io.BytesIO(b"{}"))

    with pytest.raises(tool.Failed) as failed:
        tool.check_mailbox("at", forbidden)
    assert "Gmail API enabled" in str(failed.value)
