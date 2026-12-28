"""Watching what happens around a sheet: comments on the posts it was published as, and other
people's posts that name its cards. Both end up in the user's inbox.

Reading only -- nothing here ever posts or replies. A user links a post to a sheet by its URL;
the watcher (post_watch.py, once a minute) then reads that post's comment feed and stores what
is new. A user also lists communities per game; the watcher reads their newest posts and files
those that fit one of the user's sheets: for a sheet of offers the posts that want one of its
cards, for a sheet of wanted cards the posts that have one. So far the only source is Reddit,
read through its public Atom feeds without a login.

Reddit allows an anonymous client about one request a minute and says so in its answer's
headers. Every request -- the background job's and a user's "check now" -- therefore goes through
one gate (next_request_at in app_settings), and each run asks for a single feed: the one that
has waited longest.
"""

import html
import json
import re
import sqlite3
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from flask import jsonify, request

from .config import jload, now_iso
from .web import app, db, login_required, user_id
from .sheets import WANTED_SHEET_KINDS, own_sheet

USER_AGENT = "OphirCards/1.0 (self-hosted collection manager; reads public feeds of posts the user follows)"
ATOM = {"a": "http://www.w3.org/2005/Atom"}
POSTS_PER_SHEET = 12
# A post nobody has commented on for this long is no longer asked for.
QUIET_DAYS = 30
# Accounts whose comments are not worth an inbox entry on any post.
IGNORED_AUTHORS = {"automoderator"}
GATE_KEY = "reddit_next_request_at"
FALLBACK_PAUSE_SECONDS = 65
POST_STATES = ("watching", "done")
COMMUNITIES_PER_GAME = 8
# A community's newest posts do not change by the minute; it is read no more often than this.
COMMUNITY_INTERVAL_SECONDS = 300
# Posts older than this are not reported: whoever wrote them has most likely found a partner.
FIND_DAYS = 7


class FeedError(Exception):
    """The feed could not be read; `retry_after` is how long the source wants us to wait."""

    def __init__(self, message, retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after


# ---- Reddit ---------------------------------------------------------------------------------------

REDDIT_URL = re.compile(r"^https?://(?:[a-z0-9-]+\.)?reddit\.com/(?:r/([A-Za-z0-9_]{2,24})/)?comments/([a-z0-9]{4,12})(?:[/?#]|$)", re.I)
REDDIT_SHORT_URL = re.compile(r"^https?://redd\.it/([a-z0-9]{4,12})(?:[/?#]|$)", re.I)


def parse_post_url(url):
    """(source, external id, community) of a post URL, or None when it is not one we can watch."""
    url = str(url or "").strip()
    match = REDDIT_URL.match(url)
    if match:
        return "reddit", match.group(2).lower(), match.group(1) or ""
    match = REDDIT_SHORT_URL.match(url)
    if match:
        return "reddit", match.group(1).lower(), ""
    return None


def feed_url(source, external_id):
    return f"https://www.reddit.com/comments/{external_id}/.rss?limit=100&sort=new"


COMMUNITY = re.compile(r"^(?:(?:https?://)?(?:[a-z0-9-]+\.)?reddit\.com)?/?(?:r/)?([A-Za-z0-9_]{2,21})/?$", re.I)


def community_name(text):
    """The name of a subreddit however it was typed -- "vcardtrades", "r/vcardtrades", its address --
    in lower case; '' when it is none."""
    match = COMMUNITY.match(str(text or "").strip())
    return match.group(1).lower() if match else ""


def listing_url(source, name):
    return f"https://www.reddit.com/r/{name}/new/.rss?limit=100"


def fetch_feed(url):
    """The feed's bytes and how many seconds to wait before the next request. Raises FeedError."""
    try:
        response = urlopen(Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/atom+xml"}), timeout=20)
        payload = response.read(2_000_000)
        return payload, pause_from(response.headers)
    except HTTPError as error:
        wait = pause_after_refusal(error.headers)
        if error.code == 429:
            raise FeedError("Reddit lässt gerade keine weitere Abfrage zu.", wait) from error
        if error.code in (403, 404):
            raise FeedError(f"Nicht (mehr) lesbar ({error.code}).", wait) from error
        raise FeedError(f"Reddit antwortet mit {error.code}.", wait) from error
    except (URLError, OSError) as error:
        raise FeedError(f"Reddit ist nicht erreichbar: {error}") from error


def pause_from(headers):
    """Seconds until the next request is allowed, from the rate limit headers of an answer."""
    try:
        remaining = float(headers.get("x-ratelimit-remaining", "1"))
        reset = float(headers.get("x-ratelimit-reset") or headers.get("retry-after") or 0)
    except (TypeError, ValueError):
        return FALLBACK_PAUSE_SECONDS
    return max(2, int(reset) + 2) if remaining < 1 else 2


def pause_after_refusal(headers):
    """Seconds until the next request after an error answer: its own wait, else the fallback."""
    if headers.get("x-ratelimit-remaining") is not None:
        wait = pause_from(headers)
        if wait > 2:
            return wait
    try:
        return max(2, int(headers.get("retry-after") or FALLBACK_PAUSE_SECONDS))
    except ValueError:
        return FALLBACK_PAUSE_SECONDS


def plain_text(markup):
    """Reddit delivers a comment as HTML; the inbox shows it as text."""
    text = re.sub(r"<!--.*?-->", "", markup or "", flags=re.S)
    text = re.sub(r"<(?:br\s*/?|/p|/li|/blockquote|/h\d)>", "\n", text, flags=re.I)
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+", " ", text)).strip()


def feed_entries(payload):
    """(community, [entry, ...]) of a feed. An entry is {external_id, author, title, body, url,
    posted_at}; its external_id says what it is: t3_ a post, t1_ a comment."""
    try:
        root = ET.fromstring(payload)
    except ET.ParseError as error:
        raise FeedError("Die Antwort von Reddit ist kein lesbarer Feed.") from error
    community, entries = "", []
    for category in root.findall("a:category", ATOM):
        term = (category.get("term") or "").strip()
        if term and term != "reddit.com":
            community = term
    for entry in root.findall("a:entry", ATOM):
        link = entry.find("a:link", ATOM)
        author = (entry.findtext("a:author/a:name", default="", namespaces=ATOM) or "").strip()
        entries.append({
            "external_id": (entry.findtext("a:id", default="", namespaces=ATOM) or "").strip(),
            "author": re.sub(r"^/?u/", "", author),
            "title": (entry.findtext("a:title", default="", namespaces=ATOM) or "").strip(),
            "body": plain_text(entry.findtext("a:content", default="", namespaces=ATOM))[:4000],
            "url": link.get("href") if link is not None else "",
            "posted_at": (entry.findtext("a:published", default="", namespaces=ATOM) or entry.findtext("a:updated", default="", namespaces=ATOM) or "").strip(),
        })
    return community, entries


def parse_feed(payload):
    """(title of the post, its author, community, [comment, ...]) from a post's comment feed; the
    post itself is not one of the comments."""
    community, entries = feed_entries(payload)
    post = next((entry for entry in entries if entry["external_id"].startswith("t3_")), {"title": "", "author": ""})
    return post["title"], post["author"], community, [entry for entry in entries if entry["external_id"].startswith("t1_")]


# What the feed appends to every post's text.
SUBMITTED_BY = re.compile(r"\s*submitted by\s+/u/\S+\s*(?:\[link\])?\s*(?:\[comments\])?\s*$")


def parse_listing(payload):
    """The posts of a community's feed of new posts."""
    posts = [entry for entry in feed_entries(payload)[1] if entry["external_id"].startswith("t3_")]
    for post in posts:
        post["body"] = SUBMITTED_BY.sub("", post["body"])
    return posts


# ---- Which cards a comment talks about --------------------------------------------------------

def words(text):
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def cards_mentioned(body, cards):
    """The sheet's cards a comment names. `certain` when the whole name is there ("Monarch PL8")
    or the collector number next to part of it; otherwise the name without its bracketed part
    matched ("Monarch"), which several cards of a sheet can share."""
    text = f" {words(body)} "
    found = []
    for card in cards:
        full = words(card["canonical_name"])
        base = words(re.sub(r"\([^)]*\)", "", card["canonical_name"]))
        if full and f" {full} " in text:
            certain = True
        elif base and len(base) >= 3 and f" {base} " in text:
            number = words(card["collector_number"]).lstrip("0")
            has_number = bool(number) and re.search(rf"(?<![0-9])0*{re.escape(number)}(?![0-9])", text) is not None
            certain = has_number and base != full
        else:
            continue
        found.append({"variant_id": card["variant_id"], "name": card["canonical_name"], "finish": card["finish"], "certain": certain, "base": base})
    # "Ember PL8" names one Ember for certain; the other Embers of the sheet are not meant then.
    settled = {match["base"] for match in found if match["certain"]}
    return [{key: value for key, value in match.items() if key != "base"} for match in found if match["certain"] or match["base"] not in settled]


# ---- What a post offers and what it asks for ------------------------------------------------------

HAVE_WANT = re.compile(r"\[\s*(h|have|haves|w|want|wants)\s*\]", re.I)
SELLING = re.compile(r"\b(?:wts|fs|for sale|selling)\b|\[s\]", re.I)
BUYING = re.compile(r"\b(?:wtb|lf|iso|looking for|buying)\b|\[b\]", re.I)


def post_sides(title, body):
    """[(side, text), ...] of a post: which of its text says what the author has ("has"), what
    they want ("wants"), and which only mentions things ("mentions"). Trade communities put that
    into the title -- "[H] Monarch PL8 [W] PayPal" -- or tag the whole post as WTS or WTB."""
    parts = HAVE_WANT.split(title)
    if len(parts) > 1:
        sides = [("has" if marker.lower().startswith("h") else "wants", text) for marker, text in zip(parts[1::2], parts[2::2])]
        return sides + [("mentions", body)]
    selling, buying = bool(SELLING.search(title)), bool(BUYING.search(title))
    side = "has" if selling and not buying else "wants" if buying and not selling else "mentions"
    return [(side, f"{title}\n{body}")]


def cards_found(post, cards, wanted):
    """The sheet's cards a post is about, each with the side it stands on. For a sheet of wanted
    cards (`wanted`) that is what the author has, for a sheet of offers what they want; a card
    that only stands on the other side is no find."""
    needed, found, other_side = "has" if wanted else "wants", {}, set()
    for side, text in post_sides(post["title"], post["body"]):
        for match in cards_mentioned(text, cards):
            if side not in (needed, "mentions"):
                other_side.add(match["variant_id"])
                continue
            known = found.get(match["variant_id"])
            better = (side == needed, match["certain"])
            if not known or better > (known["side"] == needed, known["certain"]):
                found[match["variant_id"]] = {**match, "side": side}
    # "[W] Ember PL8" says where the card stands; the text below repeating its name does not undo that.
    return [match for match in found.values() if match["side"] == needed or match["variant_id"] not in other_side]


# ---- Checking a post ----------------------------------------------------------------------------

def setting(connection, uid, key, default=""):
    row = connection.execute("SELECT value FROM user_settings WHERE user_id=? AND key=?", (uid, key)).fetchone()
    return jload(row[0], default) if row else default


def own_name(connection, uid):
    """The user's Reddit name in lower case, however it was typed ("Name", "u/Name", "/u/Name")."""
    return str(setting(connection, uid, "redditUsername") or "").strip().lower().lstrip("/").removeprefix("u/")


def wait_seconds(connection, now=None):
    """How long until the source may be asked again; 0 when it may be asked now."""
    row = connection.execute("SELECT value FROM app_settings WHERE key=?", (GATE_KEY,)).fetchone()
    if not row:
        return 0
    try:
        allowed = datetime.fromisoformat(row[0])
    except ValueError:
        return 0
    return max(0, int((allowed - (now or datetime.now(timezone.utc))).total_seconds()) + 1)


def close_gate(connection, seconds):
    until = (datetime.now(timezone.utc) + timedelta(seconds=seconds)).replace(microsecond=0).isoformat()
    connection.execute("INSERT INTO app_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (GATE_KEY, until))


def check_post(connection, post):
    """Reads one post's comments and stores the new ones. Returns how many were new for the owner
    of `post`. The caller commits. Raises FeedError; the post rows then carry the reason.

    A post can be linked to several sheets. It is read once for all of them, and a comment lands
    in a user's inbox once: under the sheet linked first, matched against the cards of all their
    sheets linked to the post. Without a Reddit name in the settings the post's author counts as
    the user -- a linked post is their own."""
    stamp = now_iso()
    links = connection.execute("SELECT * FROM sheet_posts WHERE source=? AND external_id=? ORDER BY id", (post["source"], post["external_id"])).fetchall()
    readers = sorted({link["user_id"] for link in links if link["status"] == "watching" or link["id"] == post["id"]})
    ids = [link["id"] for link in links if link["user_id"] in readers]
    try:
        payload, pause = fetch_feed(feed_url(post["source"], post["external_id"]))
        title, author, community, comments = parse_feed(payload)
    except FeedError as error:
        close_gate(connection, error.retry_after or FALLBACK_PAUSE_SECONDS)
        connection.execute(f"UPDATE sheet_posts SET last_checked_at=?,last_error=? WHERE id IN ({marks(ids)})", (stamp, str(error), *ids))
        raise
    close_gate(connection, pause)
    result = 0
    for uid in readers:
        own = [link for link in links if link["user_id"] == uid]
        own_ids, home = [link["id"] for link in own], own[0]
        skipped = sorted((IGNORED_AUTHORS | {own_name(connection, uid) or author.lower()}) - {""})
        # One's own replies filed before the post's author was known to be one's own.
        connection.execute(f"DELETE FROM inbox_items WHERE kind='comment' AND post_id IN ({marks(own_ids)}) AND LOWER(author) IN ({marks(skipped)})", (*own_ids, *skipped))
        cards = list({card["variant_id"]: card for link in own for card in cards_of_sheet(connection, link["sheet_id"])}.values())
        new = 0
        for comment in comments:
            if comment["author"].lower() in skipped:
                continue
            new += connection.execute(
                """INSERT INTO inbox_items(user_id,sheet_id,post_id,kind,external_id,author,body,url,community,posted_at,matches,created_at)
                   SELECT ?,?,?,'comment',?,?,?,?,?,?,?,? WHERE NOT EXISTS(SELECT 1 FROM inbox_items WHERE user_id=? AND kind='comment' AND external_id=?)""",
                (uid, home["sheet_id"], home["id"], comment["external_id"], comment["author"], comment["body"], comment["url"],
                 community or home["community"], comment["posted_at"], json.dumps(cards_mentioned(comment["body"], cards)), stamp,
                 uid, comment["external_id"]),
            ).rowcount
        connection.execute(
            f"UPDATE sheet_posts SET last_checked_at=?,last_error='',title=CASE WHEN ?!='' THEN ? ELSE title END,community=CASE WHEN ?!='' THEN ? ELSE community END,last_activity_at=CASE WHEN ?>0 THEN ? ELSE last_activity_at END WHERE id IN ({marks(own_ids)})",
            (stamp, title, title[:300], community, community, new, stamp, *own_ids),
        )
        if uid == post["user_id"]:
            result = new
    return result


def marks(values):
    return ",".join("?" * len(values))


# The links of the same user to the same post as link ?, that one included.
SAME_POST = """SELECT o.id FROM sheet_posts p JOIN sheet_posts o ON o.user_id=p.user_id AND o.source=p.source AND o.external_id=p.external_id
               WHERE p.id=?"""


def hand_over_comments(connection, link_ids):
    """Before links go (on their own or with their sheet): the comments filed under them move to
    another sheet of the same user that is linked to the same post, if there is one."""
    for link_id in link_ids:
        heir = connection.execute(
            f"SELECT id,sheet_id FROM sheet_posts WHERE id IN ({SAME_POST}) AND id NOT IN ({marks(link_ids)}) ORDER BY id LIMIT 1", (link_id, *link_ids),
        ).fetchone()
        if heir:
            connection.execute("UPDATE inbox_items SET post_id=?,sheet_id=? WHERE post_id=?", (heir[0], heir[1], link_id))


def cards_of_sheet(connection, sheet_id):
    return [dict(row) for row in connection.execute(
        """SELECT e.variant_id,i.canonical_name,p.collector_number,v.finish FROM trade_sheet_cards e
           JOIN variants v ON v.id=e.variant_id JOIN printings p ON p.id=v.printing_id JOIN card_identities i ON i.id=p.identity_id
           WHERE e.sheet_id=?""", (sheet_id,))]


# ---- Searching a community ----------------------------------------------------------------------

def is_recent(posted_at, days=FIND_DAYS):
    try:
        return datetime.fromisoformat(posted_at) >= datetime.now(timezone.utc) - timedelta(days=days)
    except (TypeError, ValueError):
        return True     # no readable date is no reason to drop a post


def file_finds(connection, source, name, posts, stamp=None):
    """Files the posts of a community that fit a sheet of somebody who has that community in
    their list. Returns how many inbox entries were new."""
    stamp, new = stamp or now_iso(), 0
    posts = [post for post in posts if post["author"].lower() not in IGNORED_AUTHORS and is_recent(post["posted_at"])]
    for reader in connection.execute("SELECT user_id,game_id FROM watch_communities WHERE source=? AND name=?", (source, name)).fetchall():
        uid = reader["user_id"]
        own = own_name(connection, uid)
        # A post of one's own that is linked to a sheet is watched for its comments already.
        linked = {f't3_{row[0]}' for row in connection.execute("SELECT external_id FROM sheet_posts WHERE user_id=? AND source=?", (uid, source))}
        sheets = connection.execute("SELECT * FROM trade_sheets WHERE user_id=? AND game_id=? AND scout=1", (uid, reader["game_id"])).fetchall()
        for sheet in sheets:
            chosen = {entry for entry in sheet["scout_communities"].split(",") if entry}
            cards = cards_of_sheet(connection, sheet["id"]) if not chosen or name in chosen else []
            for post in posts if cards else []:
                if post["external_id"] in linked or (own and post["author"].lower() == own):
                    continue
                matches = cards_found(post, cards, sheet["kind"] in WANTED_SHEET_KINDS)
                if not matches:
                    continue
                new += connection.execute(
                    """INSERT OR IGNORE INTO inbox_items(user_id,sheet_id,kind,external_id,author,title,body,url,community,posted_at,matches,created_at)
                       VALUES(?,?,'post',?,?,?,?,?,?,?,?,?)""",
                    (uid, sheet["id"], post["external_id"], post["author"], post["title"][:300], post["body"][:1500], post["url"],
                     name, post["posted_at"], json.dumps(matches), stamp),
                ).rowcount
    return new


def check_community(connection, source, name):
    """Reads a community's newest posts and files what fits. Returns how many entries were new.
    The caller commits. Raises FeedError; the feed row then carries the reason.

    Nothing is written before the feed has been read: the first write opens the transaction and
    takes the database's write lock, which the app's own writes would otherwise wait for (or give
    up on) for as long as the source takes to answer."""
    stamp = now_iso()
    feed_row = "INSERT OR IGNORE INTO community_feeds(source,name) VALUES(?,?)"
    try:
        payload, pause = fetch_feed(listing_url(source, name))
        posts = parse_listing(payload)
    except FeedError as error:
        connection.execute(feed_row, (source, name))
        close_gate(connection, error.retry_after or FALLBACK_PAUSE_SECONDS)
        connection.execute("UPDATE community_feeds SET last_checked_at=?,last_error=? WHERE source=? AND name=?", (stamp, str(error), source, name))
        raise
    connection.execute(feed_row, (source, name))
    close_gate(connection, pause)
    new = file_finds(connection, source, name, posts, stamp)
    connection.execute("UPDATE community_feeds SET last_checked_at=?,last_error='' WHERE source=? AND name=?", (stamp, source, name))
    return new


def run_due(connection):
    """What the background job does each time: retire posts that have gone quiet, then read the
    one feed that has waited longest -- a watched post's comments or a community's new posts --
    if the source may be asked at all. Returns a short summary for the log."""
    connection.row_factory = sqlite3.Row
    quiet = (datetime.now(timezone.utc) - timedelta(days=QUIET_DAYS)).replace(microsecond=0).isoformat()
    retired = connection.execute(
        "UPDATE sheet_posts SET status='done' WHERE status='watching' AND COALESCE(last_activity_at,created_at)<?", (quiet,),
    ).rowcount
    connection.commit()
    waiting = wait_seconds(connection)
    if waiting:
        return {"retired": retired, "waiting": waiting}
    post = connection.execute(
        "SELECT * FROM sheet_posts WHERE status='watching' ORDER BY COALESCE(last_checked_at,'') ,id LIMIT 1",
    ).fetchone()
    rested = (datetime.now(timezone.utc) - timedelta(seconds=COMMUNITY_INTERVAL_SECONDS)).replace(microsecond=0).isoformat()
    community = connection.execute(
        """SELECT w.source,w.name,COALESCE(f.last_checked_at,'') last_checked_at FROM watch_communities w
           LEFT JOIN community_feeds f ON f.source=w.source AND f.name=w.name
           WHERE COALESCE(f.last_checked_at,'')<? GROUP BY w.source,w.name ORDER BY last_checked_at,w.name LIMIT 1""", (rested,),
    ).fetchone()
    if community and (not post or community["last_checked_at"] <= (post["last_checked_at"] or "")):
        try:
            return {"retired": retired, "community": community["name"], "new": check_community(connection, community["source"], community["name"])}
        except FeedError as error:
            return {"retired": retired, "community": community["name"], "error": str(error)}
        finally:
            connection.commit()
    if not post:
        return {"retired": retired, "watching": 0}
    try:
        new = check_post(connection, post)
        return {"retired": retired, "checked": post["id"], "new": new}
    except FeedError as error:
        return {"retired": retired, "checked": post["id"], "error": str(error)}
    finally:
        connection.commit()


# ---- API ------------------------------------------------------------------------------------------

def post_payload(row):
    post = {key: row[key] for key in ("id", "sheet_id", "source", "url", "community", "title", "status", "created_at", "last_checked_at", "last_activity_at", "last_error")}
    post["new"] = db().execute(f"SELECT COUNT(*) FROM inbox_items WHERE state='new' AND post_id IN ({SAME_POST})", (row["id"],)).fetchone()[0]
    return post


def own_post(post_id):
    return db().execute("SELECT * FROM sheet_posts WHERE id=? AND user_id=?", (post_id, user_id())).fetchone()


@app.route("/api/trade-sheets/<int:sheet_id>/posts", methods=["GET", "POST"])
@login_required
def sheet_posts(sheet_id):
    sheet = own_sheet(sheet_id)
    if not sheet:
        return jsonify({"error": "sheet not found"}), 404
    if request.method == "POST":
        payload = request.get_json(force=True)
        url = str((payload if isinstance(payload, dict) else {}).get("url") or "").strip()
        parsed = parse_post_url(url)
        if not parsed:
            return jsonify({"error": "Das ist keine Adresse eines Reddit-Posts (…/comments/<id>/…)."}), 400
        if db().execute("SELECT COUNT(*) FROM sheet_posts WHERE sheet_id=?", (sheet_id,)).fetchone()[0] >= POSTS_PER_SHEET:
            return jsonify({"error": f"Ein Sheet kann höchstens {POSTS_PER_SHEET} Posts haben."}), 400
        source, external_id, community = parsed
        if db().execute("SELECT 1 FROM sheet_posts WHERE sheet_id=? AND source=? AND external_id=?", (sheet_id, source, external_id)).fetchone():
            return jsonify({"error": "Dieser Post ist mit dem Sheet schon verknüpft."}), 409
        cursor = db().execute(
            "INSERT INTO sheet_posts(user_id,sheet_id,source,external_id,url,community,created_at) VALUES(?,?,?,?,?,?,?)",
            (user_id(), sheet_id, source, external_id, url[:500], community, now_iso()),
        )
        db().commit()
        return jsonify(post_payload(own_post(cursor.lastrowid))), 201
    rows = db().execute("SELECT * FROM sheet_posts WHERE sheet_id=? AND user_id=? ORDER BY id DESC", (sheet_id, user_id())).fetchall()
    return jsonify([post_payload(row) for row in rows])


@app.route("/api/sheet-posts/<int:post_id>", methods=["PATCH", "DELETE"])
@login_required
def sheet_post(post_id):
    post = own_post(post_id)
    if not post:
        return jsonify({"error": "post not found"}), 404
    if request.method == "DELETE":
        hand_over_comments(db(), [post_id])
        db().execute("DELETE FROM inbox_items WHERE post_id=?", (post_id,))
        db().execute("DELETE FROM sheet_posts WHERE id=?", (post_id,))
        db().commit()
        return jsonify({"deleted": True})
    status = (request.get_json(force=True) or {}).get("status")
    if status not in POST_STATES:
        return jsonify({"error": "Unbekannter Status."}), 400
    # Watching again starts the quiet period anew.
    db().execute("UPDATE sheet_posts SET status=?,last_activity_at=CASE WHEN ?='watching' THEN ? ELSE last_activity_at END WHERE id=?",
                 (status, status, now_iso(), post_id))
    db().commit()
    return jsonify(post_payload(own_post(post_id)))


@app.post("/api/sheet-posts/<int:post_id>/check")
@login_required
def check_sheet_post(post_id):
    post = own_post(post_id)
    if not post:
        return jsonify({"error": "post not found"}), 404
    waiting = wait_seconds(db())
    if waiting:
        return jsonify({"error": f"Reddit erlaubt die nächste Abfrage in {waiting} Sekunden.", "wait": waiting}), 429
    try:
        new = check_post(db(), post)
    except FeedError as error:
        db().commit()
        return jsonify({"error": str(error), "post": post_payload(own_post(post_id))}), 502
    db().commit()
    return jsonify({"new": new, "post": post_payload(own_post(post_id))})


def community_payload(row):
    return {key: row[key] for key in ("id", "game_id", "source", "name", "created_at", "last_checked_at", "last_error")}


def own_community(community_id):
    return db().execute(
        """SELECT w.*,f.last_checked_at,COALESCE(f.last_error,'') last_error FROM watch_communities w
           LEFT JOIN community_feeds f ON f.source=w.source AND f.name=w.name WHERE w.id=? AND w.user_id=?""", (community_id, user_id()),
    ).fetchone()


@app.route("/api/communities", methods=["GET", "POST"])
@login_required
def communities():
    """The communities whose new posts are searched for the cards of the user's sheets, per game."""
    if request.method == "POST":
        payload = request.get_json(force=True)
        payload = payload if isinstance(payload, dict) else {}
        game_id, name = payload.get("game_id"), community_name(payload.get("name"))
        if not db().execute("SELECT 1 FROM games WHERE id=?", (game_id,)).fetchone():
            return jsonify({"error": "Spiel nicht gefunden"}), 404
        if not name:
            return jsonify({"error": "Das ist kein Name eines Subreddits (z. B. r/vcardtrades)."}), 400
        if db().execute("SELECT 1 FROM watch_communities WHERE user_id=? AND game_id=? AND source='reddit' AND name=?", (user_id(), game_id, name)).fetchone():
            return jsonify({"error": f"r/{name} steht schon auf der Liste."}), 409
        if db().execute("SELECT COUNT(*) FROM watch_communities WHERE user_id=? AND game_id=?", (user_id(), game_id)).fetchone()[0] >= COMMUNITIES_PER_GAME:
            return jsonify({"error": f"Je Spiel sind höchstens {COMMUNITIES_PER_GAME} Subreddits möglich."}), 400
        cursor = db().execute("INSERT INTO watch_communities(user_id,game_id,source,name,created_at) VALUES(?,?,'reddit',?,?)", (user_id(), game_id, name, now_iso()))
        db().execute("INSERT OR IGNORE INTO community_feeds(source,name) VALUES('reddit',?)", (name,))
        db().commit()
        return jsonify(community_payload(own_community(cursor.lastrowid))), 201
    clauses, values = ["w.user_id=?"], [user_id()]
    if request.args.get("game_id"):
        clauses.append("w.game_id=?")
        values.append(request.args["game_id"])
    rows = db().execute(
        f"""SELECT w.*,f.last_checked_at,COALESCE(f.last_error,'') last_error FROM watch_communities w
            LEFT JOIN community_feeds f ON f.source=w.source AND f.name=w.name WHERE {' AND '.join(clauses)} ORDER BY w.name""", values,
    ).fetchall()
    return jsonify([community_payload(row) for row in rows])


@app.delete("/api/communities/<int:community_id>")
@login_required
def remove_community(community_id):
    """Takes a community off the list. What was found there stays in the inbox."""
    community = own_community(community_id)
    if not community:
        return jsonify({"error": "community not found"}), 404
    db().execute("DELETE FROM watch_communities WHERE id=?", (community_id,))
    db().execute("DELETE FROM community_feeds WHERE source=? AND name=? AND NOT EXISTS(SELECT 1 FROM watch_communities w WHERE w.source=community_feeds.source AND w.name=community_feeds.name)",
                 (community["source"], community["name"]))
    db().commit()
    return jsonify({"deleted": True})


@app.post("/api/communities/<int:community_id>/check")
@login_required
def check_own_community(community_id):
    community = own_community(community_id)
    if not community:
        return jsonify({"error": "community not found"}), 404
    waiting = wait_seconds(db())
    if waiting:
        return jsonify({"error": f"Reddit erlaubt die nächste Abfrage in {waiting} Sekunden.", "wait": waiting}), 429
    try:
        new = check_community(db(), community["source"], community["name"])
    except FeedError as error:
        db().commit()
        return jsonify({"error": str(error), "community": community_payload(own_community(community_id))}), 502
    db().commit()
    return jsonify({"new": new, "community": community_payload(own_community(community_id))})


def inbox_count(uid):
    return db().execute("SELECT COUNT(*) FROM inbox_items WHERE user_id=? AND state='new'", (uid,)).fetchone()[0]


@app.get("/api/inbox")
@login_required
def inbox():
    """Newest first: comments on the user's posts (kind 'comment') and other people's posts that
    fit a sheet (kind 'post'). `state=all` includes what has been dealt with; `game_id` narrows
    to one game."""
    clauses, values = ["i.user_id=?"], [user_id()]
    if request.args.get("state") != "all":
        clauses.append("i.state='new'")
    if request.args.get("game_id"):
        clauses.append("t.game_id=?")
        values.append(request.args["game_id"])
    rows = db().execute(
        f"""SELECT i.*,p.url post_url,p.title post_title,t.name sheet_name,t.kind sheet_kind,t.game_id
            FROM inbox_items i JOIN trade_sheets t ON t.id=i.sheet_id LEFT JOIN sheet_posts p ON p.id=i.post_id
            WHERE {' AND '.join(clauses)} ORDER BY i.posted_at DESC,i.id DESC LIMIT 200""", values,
    ).fetchall()
    items = []
    for row in rows:
        item = dict(row)
        item["matches"] = jload(item["matches"], [])
        items.append(item)
    return jsonify({"items": items, "new": inbox_count(user_id())})


@app.patch("/api/inbox/<int:item_id>")
@login_required
def update_inbox_item(item_id):
    state = (request.get_json(force=True) or {}).get("state")
    if state not in ("new", "done"):
        return jsonify({"error": "Unbekannter Status."}), 400
    changed = db().execute("UPDATE inbox_items SET state=? WHERE id=? AND user_id=?", (state, item_id, user_id())).rowcount
    db().commit()
    if not changed:
        return jsonify({"error": "entry not found"}), 404
    return jsonify({"saved": True, "new": inbox_count(user_id())})


@app.post("/api/inbox/done")
@login_required
def finish_inbox():
    """Marks everything new as dealt with -- of one post when `post_id` is given, of one game when
    `game_id` is."""
    payload = request.get_json(silent=True) or {}
    post_id, game_id = payload.get("post_id"), payload.get("game_id")
    if post_id:
        db().execute(f"UPDATE inbox_items SET state='done' WHERE user_id=? AND state='new' AND post_id IN ({SAME_POST})", (user_id(), post_id))
    elif game_id:
        db().execute("UPDATE inbox_items SET state='done' WHERE user_id=? AND state='new' AND sheet_id IN (SELECT id FROM trade_sheets WHERE game_id=?)",
                     (user_id(), game_id))
    else:
        db().execute("UPDATE inbox_items SET state='done' WHERE user_id=? AND state='new'", (user_id(),))
    db().commit()
    return jsonify({"saved": True, "new": inbox_count(user_id())})
