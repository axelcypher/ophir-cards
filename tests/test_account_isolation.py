"""Rights between accounts, asked of every route the app has rather than of a hand-picked few: which
ones open without a login, which ones are for admins, that another account's ids open and change
nothing, and that a deleted account is gone for good."""
import re

import pytest

from conftest import EMBER8, EMBER9, LEAF8, TIDE8, login, ophir_cards, query
from test_backup_round_trip import entered, full_account
from test_ebay import configured, connect, ebay, own_listing, photo_dir, upload_photo  # noqa: F401  -- fixtures

LISTING = "110000000001"
# What opens without an account. A new route is not in here: it asks for a login or is added on purpose.
FOR_VISITORS = {
    "health", "login", "logout", "oauth_login", "oauth_callback", "service_worker", "static", "ebay_account_deletion",
    "public_profile_page", "public_profile_data", "public_game_sets", "public_set_cards", "public_card_art", "public_game_logo", "public_set_logo",
    "card_back", "op_filter_icon", "lorcana_filter_icon", "glass_plate_asset", "foil_base_reflection_asset", "lorcana_foil_texture_asset", "lorcana_foil_presets_asset",
}


def routes(**arguments):
    """(rule, method, path) of everything the app answers. An argument that is not given is 1 or "x"."""
    for rule in ophir_cards.app.url_map.iter_rules():
        path = re.sub(r"<(\w+:)?(\w+)>", lambda found: str(arguments.get(found[2], 1 if found[1] == "int:" else "x")), rule.rule)
        for method in sorted(rule.methods - {"HEAD", "OPTIONS"}):
            yield rule, method, path


def tables(having=None):
    names = [table["name"] for table in query("SELECT name FROM sqlite_master WHERE type='table'")]
    return [name for name in names if having is None or any(column["name"] == having for column in query(f"PRAGMA table_info({name})"))]


def every_row():
    """The whole database: what "changes nothing" is measured by."""
    return {name: query(f"SELECT * FROM {name} ORDER BY rowid") for name in tables()}


@pytest.fixture
def belongings(client, configured, photo_dir):  # noqa: F811
    """The user owns at least one of everything that has a number of its own: {name in the address: id}."""
    full_account(client)
    connect()
    own_listing(LISTING, variant_id=TIDE8)
    query("INSERT INTO ebay_sales(user_id,item_id,transaction_id,price,sold_at) VALUES(1,?,'1',3,'t')", (LISTING,))
    upload_photo(client)
    sheet = client.get("/api/trade-sheets?game_id=vcard").get_json()[0]["id"]
    post = client.post(f"/api/trade-sheets/{sheet}/posts", json={"url": "https://redd.it/1abc23"}).get_json()["id"]
    query("INSERT INTO inbox_items(user_id,sheet_id,post_id,kind,external_id,created_at) VALUES(1,?,?,'comment','t1_a','t')", (sheet, post))
    client.post("/api/settings", json={"activeGameId": "vcard"})
    client.post("/api/collection", json={"variant_id": EMBER8, "delta": 1, "request_id": "offline-1"})
    return {
        "deck_id": client.get("/api/decks?game_id=vcard").get_json()[0]["id"], "list_id": client.get("/api/watchlists?game_id=vcard").get_json()[0]["id"],
        "sheet_id": sheet, "post_id": post, "photo_id": query("SELECT id FROM ebay_photos")[0]["id"], "deal_id": query("SELECT id FROM deals")[0]["id"],
        "draft_id": client.post("/api/ebay/drafts", json={"variant_ids": [EMBER8]}).get_json()["ids"][0],
        "community_id": client.post("/api/communities", json={"game_id": "vcard", "name": "vcardtrades"}).get_json()["id"],
        "operation_id": client.post("/api/import/apply", json={"text": "1 1:002 EN", "game_id": "vcard", "strategy": "add"}).get_json()["operation_id"],
    }


def test_everything_but_the_public_pages_needs_a_login(anonymous):
    for rule, method, path in routes():
        if rule.endpoint in FOR_VISITORS:
            continue
        response = anonymous.open(path, method=method, json=None if method == "GET" else {})
        if path.startswith("/api/"):
            assert response.status_code == 401, f"{method} {rule.rule}"
        else:
            assert (response.status_code, response.headers.get("Location")) == (302, "/login"), f"{method} {rule.rule}"


def test_the_administration_is_closed_to_other_accounts(client):
    before = every_row()
    asked = [(method, rule.rule, client.open(path, method=method, json=None if method == "GET" else {}).status_code)
             for rule, method, path in routes() if path.startswith("/api/admin/")]
    assert len(asked) > 20 and [entry for entry in asked if entry[2] != 403] == []
    assert every_row() == before


def test_another_accounts_ids_open_and_change_nothing(client, admin, belongings):
    """The numbers are counted up, so the next account's are easy to guess. An admin manages
    accounts, but does not get to see what is in them either."""
    arguments = {**belongings, "variant_id": LEAF8, "kind": "image", "fmt": "jpg"}
    payload = {"variant_id": LEAF8, "variant_ids": [LEAF8], "delta": 1, "quantity": 7, "name": "Übernommen", "title": "Übernommen", "note": "Übernommen",
               "price": 1, "side": "give", "status": "done", "text": "1 1:001 EN", "strategy": "replace", "crop": {"x": 0, "y": 0, "w": 1, "h": 1},
               "parts": ["price"], "target_list_id": admin.get("/api/watchlists?game_id=vcard").get_json()[0]["id"]}
    numbered = [(method, rule.rule, path) for rule, method, path in routes(**arguments) if rule.arguments & belongings.keys()]
    numbered += [(method, rule.rule, path) for rule, method, path in routes(item_id=LISTING) if rule.rule.startswith("/api/ebay/listings/<item_id>")]
    before = every_row()
    for method, rule, path in numbered:
        assert admin.open(path, method=method, json=None if method == "GET" else payload).status_code == 404, f"{method} {rule}"
    assert every_row() == before
    # The same addresses do open for their owner, so it was not the ids that were wrong.
    opened = [(rule, client.get(path).status_code) for method, rule, path in numbered if method == "GET"]
    assert len(opened) >= 9 and [entry for entry in opened if entry[1] != 200] == []


def test_another_accounts_ids_in_the_request_itself_are_refused(admin, belongings):
    own_list = admin.get("/api/watchlists?game_id=vcard").get_json()[0]["id"]
    admin.post("/api/watchlist", json={"variant_id": EMBER9, "list_id": own_list})
    before = every_row()
    for path, payload in (
        ("/api/watchlist", {"variant_id": EMBER9, "list_id": belongings["list_id"]}),
        (f"/api/watchlists/{own_list}/entries/move", {"variant_ids": [EMBER9], "target_list_id": belongings["list_id"]}),
        ("/api/ebay/drafts", {"sheet_id": belongings["sheet_id"]}),
    ):
        assert admin.post(path, json=payload).status_code == 404, path
    assert admin.post("/api/ebay/photos/order", json={"variant_id": EMBER8, "ids": [belongings["photo_id"]]}).get_json() == []
    assert every_row() == before


def test_an_account_cannot_make_itself_an_admin_or_take_anothers_name_or_address(client, admin):
    """The address counts as much as the name: sign-in with SSO finds the account by it."""
    admin.patch("/api/account", json={"email": "admin@example.test"})
    before = query("SELECT * FROM users ORDER BY id")
    assert client.patch("/api/account", json={"role": "admin"}).status_code == 400
    for taken in ({"username": "ADMIN"}, {"email": "Admin@Example.test"}):
        assert client.patch("/api/account", json=taken).status_code == 409, taken
    assert query("SELECT * FROM users ORDER BY id") == before
    changed = client.patch("/api/account", json={"display_name": "Alice", "email": "alice@example.test", "role": "admin", "id": 2, "password_hash": ""})
    assert changed.status_code == 200 and (changed.get_json()["id"], changed.get_json()["role"]) == (1, "user")
    assert query("SELECT * FROM users WHERE id=2") == before[1:] and query("SELECT password_hash FROM users WHERE id=1")[0]["password_hash"] == before[0]["password_hash"]


def test_a_password_is_only_changed_by_who_knows_the_old_one(client):
    for payload in ({"new_password": "ein-neues-passwort"}, {"new_password": "ein-neues-passwort", "current_password": "falsch"}):
        assert client.post("/api/account/password", json=payload).status_code == 401
    assert client.post("/api/account/password", json={"new_password": "kurz", "current_password": "demo-pass"}).status_code == 400
    assert client.post("/api/account/password", json={"new_password": "ein-neues-passwort", "current_password": "demo-pass"}).status_code == 200
    assert login(("demo", "ein-neues-passwort")).get("/api/bootstrap").status_code == 200
    assert ophir_cards.app.test_client().post("/login", data={"username": "demo", "password": "demo-pass"}).status_code == 401


def test_a_deleted_account_leaves_nothing_behind(admin, belongings, photo_dir):  # noqa: F811
    """Found through the tables themselves, so that one added later is not forgotten here."""
    full_account(admin)
    kept = entered(admin)
    owned = {name: len(query(f"SELECT 1 FROM {name} WHERE user_id=1")) for name in tables("user_id")}
    assert {name for name, count in owned.items() if not count} <= {"sheet_backgrounds", "watchlist_entries"}, "all but these are filled (test_sheet_backgrounds.py has the first, the second is only read)"
    assert query("PRAGMA foreign_key_check") == [] and len(list(photo_dir.iterdir())) == 2

    assert admin.delete("/api/admin/users/1").get_json() == {"deleted": True}

    assert {name: len(query(f"SELECT 1 FROM {name} WHERE user_id=1")) for name in owned} == dict.fromkeys(owned, 0)
    assert query("PRAGMA foreign_key_check") == [], "no deck, list, sheet or deal cards without their owner"
    assert list(photo_dir.iterdir()) == []
    assert entered(admin) == kept, "the other account keeps everything"


def test_the_session_of_a_deleted_account_does_not_open_the_next_one(admin):
    account = lambda name, role: admin.post("/api/admin/users", json={"username": name, "password": f"{name}-geheim-1", "display_name": name, "role": role}).get_json()["id"]
    former = account("alice", "user")
    session = login(("alice", "alice-geheim-1"))
    admin.delete(f"/api/admin/users/{former}")
    assert account("bob", "admin") > former
    assert session.get("/api/admin/users").status_code == 401
    assert session.get("/api/bootstrap").status_code == 401
