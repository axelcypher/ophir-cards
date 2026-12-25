"""The whole backup file, not one part of it: everything a user entered has to come back in another
account, a second run must not change it, and a restore that breaks off must leave nothing behind."""
import pytest

import catalog_sync
from conftest import ADMIN, BOOST, ELSA, EMBER8, EMBER8_HOLO, EMBER9, LEAF8, TIDE8, login, query, sample_catalog, stored_collection
from test_deals import move, new_deal


def full_account(client):
    """At least one of everything a user can enter by hand, with the characters that break a
    careless export, and with dates that are not today's."""
    for payload in (
        {"variant_id": EMBER8, "quantity": 3, "notes": "Ecke geknickt; „Größe“ <b>ok</b>\r\nzweite Zeile"},
        {"variant_id": EMBER8, "quantity": 1, "is_graded": True, "grade_label": "PSA 10", "price_override": 250},
        {"variant_id": EMBER8_HOLO, "quantity": 2, "condition": "Played", "notes": "'; DROP TABLE decks; --"},
        {"variant_id": TIDE8, "quantity": 4},
        {"variant_id": ELSA, "quantity": 2, "price_override": 0.5},
    ):
        assert client.post("/api/collection", json=payload).status_code == 200
    for game, name, cards, cover in (("vcard", 'Feuer & "Wasser"', ((EMBER8, 3), (BOOST, 2)), BOOST), ("lorcana", "Eiskönigin", ((ELSA, 4),), ELSA)):
        deck = client.post("/api/decks", json={"game_id": game, "name": name}).get_json()["id"]
        for variant, quantity in cards:
            assert client.post(f"/api/decks/{deck}/cards", json={"variant_id": variant, "zone": "auto", "delta": quantity}).status_code == 200
        assert client.patch(f"/api/decks/{deck}", json={"cover_variant_id": cover, "notes": "Für Samstag\nmit Äpfeln"}).status_code == 200
    client.post("/api/watchlist", json={"variant_id": LEAF8})
    wanted = client.post("/api/watchlists", json={"game_id": "vcard", "name": "Tausch 50%"}).get_json()["id"]
    client.post("/api/watchlist", json={"variant_id": EMBER8_HOLO, "list_id": wanted})
    client.patch(f"/api/watchlists/{wanted}/entries/{EMBER8_HOLO}", json={"quantity": 3})
    for kind, label in (("WTS", "4,50 €"), ("WTB", "")):
        sheet = client.post("/api/trade-sheets", json={"game_id": "vcard", "name": f"Mai {kind}", "kind": kind}).get_json()["id"]
        client.patch(f"/api/trade-sheets/{sheet}", json={"subtitle": "Versand möglich", "background": "ember", "sort": "rarity", "layout": "3x3"})
        client.post(f"/api/trade-sheets/{sheet}/cards", json={"variant_id": EMBER8, "quantity": 2, "label": label})
        client.post(f"/api/trade-sheets/{sheet}/cards", json={"variant_id": TIDE8, "quantity": 1})
    trade = new_deal(client, ("give", TIDE8, 1, 2.5), ("get", EMBER9, 1, None), partner="alice", url="https://forum.example/t/1", money_in=6, shipping=1.6, note="Übergabe")
    move(client, trade, "done")
    client.post(f'/api/deals/{trade["id"]}/receive')
    move(client, new_deal(client, ("give", EMBER8, 1, 4.5), partner="bob"), "reserved")
    move(client, new_deal(client, ("get", BOOST, 2, 0.1), partner="carol", money_out=0.2), "cancelled")
    query("UPDATE collection_entries SET created_at='2025-03-01T10:00:00+00:00',last_added_at='2025-04-02T11:00:00+00:00'")
    query("UPDATE decks SET created_at='2025-03-03T10:00:00+00:00',updated_at='2025-04-04T11:00:00+00:00'")
    query("UPDATE named_watchlist_entries SET created_at='2025-03-05T10:00:00+00:00'")
    query("UPDATE trade_sheets SET created_at='2025-03-06T10:00:00+00:00'")
    query("UPDATE deals SET created_at='2025-03-07T10:00:00+00:00',updated_at='2025-03-08T10:00:00+00:00'")


PARTS = {
    "collection": ("collection_entries", {}),
    "decks": ("decks", {"cards": ("deck_cards", "deck_id")}),
    "watchlists": ("named_watchlists", {"entries": ("named_watchlist_entries", "list_id")}),
    "trade_sheets": ("trade_sheets", {"cards": ("trade_sheet_cards", "sheet_id")}),
    "deals": ("deals", {"cards": ("deal_cards", "deal_id"), "events": ("deal_events", "deal_id")}),
}
# Row numbers, the switches a backup leaves out on purpose (docs/code/backup.md), and stamps that
# only say when a list was made or a sheet's picture last redrawn.
NOT_IN_A_BACKUP = {"id", "user_id", "deck_id", "list_id", "sheet_id", "deal_id", "scout", "scout_communities", "ebay_sync", "ebay_item", "watchlists.created_at", "trade_sheets.updated_at"}


def entered(client, *also_ignored):
    """Everything the account holds, read from the tables and not from its own backup: what the
    backup forgets has to show."""
    with client.session_transaction() as session:
        uid = session["user_id"]
    ignored = {*NOT_IN_A_BACKUP, *also_ignored}

    def kept(part, row):
        return {column: value for column, value in row.items() if column not in ignored and f"{part}.{column}" not in ignored}

    holds = {}
    for part, (table, children) in PARTS.items():
        holds[part] = []
        for row in query(f"SELECT * FROM {table} WHERE user_id=? ORDER BY id", (uid,)):
            for name, (child, parent) in children.items():
                row[name] = sorted((kept(name, entry) for entry in query(f"SELECT * FROM {child} WHERE {parent}=?", (row["id"],))), key=str)
            holds[part].append(kept(part, row))
    holds["collection"].sort(key=str)
    return holds


def restore(client, backup, strategy="add"):
    return client.post("/api/import/json/apply", json={**backup, "strategy": strategy})


# ---- there and back ----------------------------------------------------------------------------------

def test_everything_comes_back_in_another_account(client, admin):
    full_account(client)
    before = entered(client)
    assert [len(before[part]) for part in ("collection", "decks", "trade_sheets", "deals")] == [6, 2, 2, 3], "the sample has something in every part"
    assert {entry["variant_id"]: entry["quantity"] for watchlist in before["watchlists"] for entry in watchlist["entries"]} == {LEAF8: 1, EMBER8_HOLO: 3}

    assert restore(admin, client.get("/api/export.json").get_json()).status_code == 200

    assert entered(admin) == before
    assert entered(client) == before, "the account the file came from is not touched"


def test_restoring_the_whole_file_again_changes_nothing(client):
    full_account(client)
    backup, before = client.get("/api/export.json").get_json(), entered(client, "decks.updated_at")
    for _ in range(2):
        assert restore(client, backup, "replace").status_code == 200
        assert entered(client, "decks.updated_at") == before


def test_a_restore_stays_in_its_own_account(client, admin):
    """Both accounts have a deck, a list and a sheet of the same names; the one that restores must
    not reach the other one's."""
    full_account(client)
    before, backup = entered(client), client.get("/api/export.json").get_json()
    assert restore(admin, backup).status_code == 200
    changed = {**backup, "decks": [{**deck, "cards": deck["cards"][:1]} for deck in backup["decks"]], "trade_sheets": [{**sheet, "cards": sheet["cards"][:1]} for sheet in backup["trade_sheets"]]}
    changed["watchlists"] = [{**watchlist, "entries": [{**entry, "quantity": 7} for entry in watchlist["entries"]]} for watchlist in backup["watchlists"]]
    result = restore(admin, changed, "replace").get_json()
    assert (result["decks_restored"], result["sheets_restored"], result["watchlist_entries_restored"]) == (2, 2, 2)
    assert entered(client) == before

    assert client.post(f"/api/import/{result['operation_id']}/undo").status_code == 404, "somebody else's import"
    assert {entry["quantity"] for watchlist in entered(admin)["watchlists"] for entry in watchlist["entries"]} == {7}


def test_replace_leaves_alone_what_the_file_does_not_name(client):
    """A file from before decks and sheets were part of it, or one of a single game, is no order to
    delete the rest."""
    full_account(client)
    before = entered(client)
    tide = next(row for row in client.get("/api/export.json").get_json()["collection"] if row["variant_id"] == TIDE8)
    assert restore(client, {"collection": [{**tide, "quantity": 9}]}, "replace").get_json()["applied"] == 1
    assert entered(client) == {**before, "collection": [{**row, "quantity": 9, "last_added_at": now["last_added_at"]} if row["variant_id"] == TIDE8 else row
                                                        for row, now in zip(before["collection"], entered(client)["collection"])]}


@pytest.mark.xfail(strict=True, reason="BUG OC-2: of several decks or sheets with the same name only one survives a restore")
@pytest.mark.parametrize("strategy", ("add", "replace"))
def test_decks_and_sheets_of_the_same_name_all_come_back(client, admin, strategy):
    """The app itself names every new one "Neues Deck" or "Neues Sheet"."""
    for variant in (EMBER8, TIDE8):
        deck = client.post("/api/decks", json={"game_id": "vcard", "name": "Neues Deck"}).get_json()["id"]
        client.post(f"/api/decks/{deck}/cards", json={"variant_id": variant, "zone": "auto", "delta": 2})
        sheet = client.post("/api/trade-sheets", json={"game_id": "vcard"}).get_json()["id"]
        client.post(f"/api/trade-sheets/{sheet}/cards", json={"variant_id": variant, "quantity": 1})

    restore(admin, client.get("/api/export.json").get_json(), strategy)

    names = [[card["variant_id"] for card in item["cards"]] for part in ("decks", "trade_sheets") for item in entered(admin)[part]]
    assert names == [[EMBER8], [TIDE8], [EMBER8], [TIDE8]]


@pytest.mark.xfail(strict=True, reason="BUG OC-9: two deals with one partner in the same second count as one, and the restore drops the second")
def test_two_sales_to_one_buyer_in_one_purchase_both_come_back(client, admin):
    """What eBay reports for a buyer who takes two cards at once: one buyer, one moment, two sales."""
    for money in (9, 3):
        new_deal(client, ("give", EMBER8, 1, money), partner="buyer-a", money_in=money)
    query("UPDATE deals SET created_at='2026-10-01T12:00:00+00:00'")
    restore(admin, client.get("/api/export.json").get_json())
    assert [deal["money_in"] for deal in entered(admin)["deals"]] == [9.0, 3.0]


# ---- older files and another catalogue ---------------------------------------------------------------

def test_a_file_from_before_a_set_was_renamed_still_finds_its_cards(client):
    """Lorcana's set codes once were numbers, and card names drift upstream; an old file has
    neither ids nor today's names."""
    row = {"game": "Disney Lorcana", "set_code": "1", "set_name": "The First Chapter", "collector_number": "1", "canonical_name": "Elsa – Snow Queen",
           "language": "EN", "finish": "Normal", "condition": "Near Mint", "quantity": 2, "notes": None}
    preview = client.post("/api/import/json/preview", json={"collection": [row]}).get_json()[0]
    assert (preview["status"], preview["match"]["variant_id"]) == ("matched", ELSA) and "„Elsa - Snow Queen“ statt „Elsa – Snow Queen“" in preview["message"]
    assert restore(client, {"collection": [row]}).get_json()["applied"] == 1
    assert [(entry["variant_id"], entry["quantity"]) for entry in stored_collection()] == [(ELSA, 2)]


def test_a_card_that_fits_twice_is_left_for_the_user(client):
    """Two prints that share set, number, language and finish: guessing would book the wrong card."""
    query("UPDATE printings SET collector_number='001' WHERE id='vcard-print-tide8-en'")
    row = {"game": "VCard Trading Card Game", "set_code": "1", "set_name": "Test Set", "collector_number": "001", "canonical_name": "Renamed since", "language": "EN", "finish": "Normal", "quantity": 1}
    assert [item["status"] for item in client.post("/api/import/json/preview", json={"collection": [row]}).get_json()] == ["ambiguous"]
    result = restore(client, {"collection": [row, {**row, "canonical_name": "Tide (PL8)"}]}).get_json()
    assert (result["applied"], result["total"]) == (1, 2)
    assert [entry["variant_id"] for entry in stored_collection()] == [TIDE8], "with its name it is the one card"


def test_a_restore_from_before_the_catalogue_was_there_can_be_completed(client):
    """A fresh server knows its games before their cards are imported. Whoever restores too early
    repeats it with "replace" once the catalogue is complete."""
    full_account(client)
    backup, before = client.get("/api/export.json").get_json(), entered(client, "decks.updated_at")
    for table in ("collection_entries", "deck_cards", "decks", "named_watchlist_entries", "named_watchlists", "trade_sheet_cards", "trade_sheets", "deal_cards", "deal_events", "deals",
                  "variants", "printings", "card_identities"):
        query(f"DELETE FROM {table}")
    early = restore(client, backup).get_json()
    assert (early["applied"], early["total"]) == (0, 6)

    catalog_sync.write_database(sample_catalog(), {"vcard", "lorcana", "one-piece"})
    client.get("/api/bootstrap")
    assert restore(client, backup, "replace").get_json()["applied"] == 6
    after = entered(client, "decks.updated_at")
    for part in ("collection", "decks", "trade_sheets"):
        assert after[part] == before[part], part


# ---- a restore that breaks off -----------------------------------------------------------------------

@pytest.mark.parametrize("table", ("deck_cards", "trade_sheet_cards", "deal_events", "import_operations"))
def test_a_restore_that_breaks_off_leaves_nothing_behind(client, admin, table):
    """Collection, decks, lists, sheets and deals are written one after the other. A failure in a
    late part must take the early ones with it, or a second try would double the collection."""
    full_account(client)
    backup, before = client.get("/api/export.json").get_json(), entered(client)
    empty = entered(admin)
    query(f"CREATE TRIGGER broken_disk BEFORE INSERT ON {table} BEGIN SELECT RAISE(ABORT, 'disk is broken'); END")
    try:
        assert restore(admin, backup).status_code >= 400
    finally:
        query("DROP TRIGGER broken_disk")
    assert entered(admin) == empty
    assert query("SELECT COUNT(*) n FROM import_operations")[0]["n"] == 0

    assert restore(admin, backup).status_code == 200
    assert entered(admin) == before, "the second try works as if there had been no first"


def test_a_damaged_row_writes_nothing_at_all(client, admin):
    """The broken entry sits in the last sheet, when collection and decks are already written."""
    full_account(client)
    backup, empty = client.get("/api/export.json").get_json(), entered(admin)
    backup["trade_sheets"][-1]["cards"][-1]["quantity"] = "drei"
    assert restore(admin, backup).status_code >= 400
    assert entered(admin) == empty


# ---- taking a restore back ---------------------------------------------------------------------------

def test_undo_takes_the_whole_restore_back(client, admin):
    """The account already has cards, decks, lists and sheets of its own, some of the same name."""
    full_account(client)
    backup = client.get("/api/export.json").get_json()
    admin.post("/api/collection", json={"variant_id": EMBER8, "quantity": 7, "notes": "meine", "price_override": 3})
    deck = admin.post("/api/decks", json={"game_id": "vcard", "name": 'Feuer & "Wasser"'}).get_json()["id"]
    admin.post(f"/api/decks/{deck}/cards", json={"variant_id": TIDE8, "zone": "auto", "delta": 4})
    admin.patch(f"/api/decks/{deck}", json={"cover_variant_id": TIDE8})
    admin.post("/api/watchlist", json={"variant_id": LEAF8})
    query("UPDATE named_watchlist_entries SET quantity=5 WHERE list_id IN (SELECT id FROM named_watchlists WHERE user_id=2)")
    sheet = admin.post("/api/trade-sheets", json={"game_id": "vcard", "name": "Mai WTS", "kind": "WTS"}).get_json()["id"]
    admin.post(f"/api/trade-sheets/{sheet}/cards", json={"variant_id": LEAF8, "quantity": 1, "label": "2 €"})
    before = entered(admin, "decks.updated_at")

    result = restore(admin, backup, "replace").get_json()
    assert entered(admin, "decks.updated_at") != before
    assert admin.post(f"/api/import/{result['operation_id']}/undo").status_code == 200

    assert entered(admin, "decks.updated_at") == before
    assert admin.post(f"/api/import/{result['operation_id']}/undo").status_code == 404, "an import is taken back once"
    assert entered(admin, "decks.updated_at") == before


@pytest.mark.xfail(strict=True, reason="BUG OC-10: undo of an import that names a card twice stops half way, at the quantity after the first line")
@pytest.mark.parametrize("strategy", ("add", "replace"))
def test_undo_returns_to_the_quantity_before_the_import(client, strategy):
    """A pasted list often has a card on two lines."""
    client.post("/api/collection", json={"variant_id": EMBER8, "quantity": 5})
    operation = client.post("/api/import/apply", json={"text": "1 1:001 EN\n2 1:001 EN", "game_id": "vcard", "strategy": strategy}).get_json()
    assert operation["applied"] == 2
    client.post(f"/api/import/{operation['operation_id']}/undo")
    assert [(row["variant_id"], row["quantity"]) for row in stored_collection()] == [(EMBER8, 5)]


def test_a_backup_needs_a_login(anonymous, client):
    full_account(client)
    before = entered(client)
    assert anonymous.get("/api/export.json").status_code == 401 and anonymous.get("/api/export.csv").status_code == 401
    assert restore(anonymous, {"collection": []}).status_code == 401
    assert login(ADMIN).get("/api/export.json").get_json()["collection"] == [], "an export is the own account's, also for an admin"
    assert entered(client) == before
