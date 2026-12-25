"""How often Reddit is asked, and what a bad answer does. The other watcher tests hand the feed in;
here it comes over HTTP from a server on this machine, with the headers that say when to come back."""
import re
import sqlite3
from datetime import datetime, timezone

import pytest

from conftest import ophir_cards, query
from test_image_downloads import source  # noqa: F401  -- fixture
from test_watcher import entry, feed, inbox, open_gate, post, run_job, sheet  # noqa: F401  -- fixtures

watcher = ophir_cards.watcher


@pytest.fixture
def reddit(source, monkeypatch):
    """The post's comments come from /feed of the server on this machine."""
    monkeypatch.setattr(watcher, "feed_url", lambda name, external_id: f"{source.url}/feed")
    return source


def pause_after(ask):
    """(answer, for how many seconds nobody may ask again), counted from before the request."""
    started = datetime.now(timezone.utc)
    answer = ask()
    connection = sqlite3.connect(ophir_cards.config.DB_PATH)
    try:
        return answer, watcher.wait_seconds(connection, started)
    finally:
        connection.close()


def test_the_headers_of_an_answer_decide_when_to_ask_again(client, post, reddit):
    check = lambda: client.post(f"/api/sheet-posts/{post}/check")
    reddit.pages["/feed"] = (200, {"x-ratelimit-remaining": "0.0", "x-ratelimit-reset": "48"}, feed(entry("t1_a", "buyer", "Ember PL8 please", 5)))
    answer, seconds = pause_after(check)
    assert answer.get_json()["new"] == 1 and 50 <= seconds < 65
    refused = check()
    assert refused.status_code == 429 and refused.get_json()["wait"] > 0
    assert run_job()["waiting"] > 0 and reddit.asked == ["/feed"], "neither the button nor the job gets past the pause"


@pytest.mark.parametrize("status, headers, expected", (
    (429, {"x-ratelimit-remaining": "0.0", "x-ratelimit-reset": "300"}, 302),
    pytest.param(429, {"Retry-After": "600"}, 600, marks=pytest.mark.xfail(strict=True, reason="BUG OC-15: after a refusal without rate limit headers the watcher waits 2 seconds, whatever Retry-After says")),
    pytest.param(500, {}, 65, marks=pytest.mark.xfail(strict=True, reason="BUG OC-15: after a server error the watcher waits 2 seconds instead of 65")),
    pytest.param(403, {}, 65, marks=pytest.mark.xfail(strict=True, reason="BUG OC-15: after a 403 the watcher waits 2 seconds instead of 65")),
))
def test_after_a_refusal_nobody_asks_for_a_while(client, post, reddit, status, headers, expected):
    reddit.pages["/feed"] = (status, headers, b"")
    answer, seconds = pause_after(lambda: client.post(f"/api/sheet-posts/{post}/check"))
    assert answer.status_code == 502
    assert expected <= seconds <= expected + 30


@pytest.mark.parametrize("page", ((200, {}, b"<html><body>please log in<br></body></html>"), (200, {}, b""), (200, {}, feed(entry("t1_b", "other", "x", 6))[:-40])), ids=("login page", "empty", "cut off"))
def test_a_page_that_is_no_feed_keeps_the_inbox_and_backs_off(client, post, reddit, page):
    check = lambda: client.post(f"/api/sheet-posts/{post}/check")
    reddit.pages["/feed"] = (200, {}, feed(entry("t1_a", "buyer", "Ember PL8 please", 5)))
    check()
    open_gate()
    before = inbox(client)["items"]
    reddit.pages["/feed"] = page
    refused, seconds = pause_after(check)
    assert refused.status_code == 502 and refused.get_json()["error"] == refused.get_json()["post"]["last_error"] == "Die Antwort von Reddit ist kein lesbarer Feed."
    assert inbox(client)["items"] == before and len(before) == 1
    assert 65 <= seconds <= 95


def test_a_server_that_is_gone_is_asked_again_after_a_minute(client, post, reddit, monkeypatch):
    monkeypatch.setattr(watcher, "feed_url", lambda name, external_id: "http://127.0.0.1:1/feed")
    summary, seconds = pause_after(run_job)
    assert re.match("Reddit ist nicht erreichbar", summary["error"]) and 65 <= seconds <= 95
    assert query("SELECT status,last_error!='' noted FROM sheet_posts") == [{"status": "watching", "noted": 1}], "the post stays on the list"
