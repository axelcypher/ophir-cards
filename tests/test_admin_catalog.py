"""What an admin does to the shared catalogue. Every account's collection hangs off it, so a card or
game that is added, imported again or deleted must take exactly its own data with it."""
import pytest

import catalog_sync
from conftest import ELSA, EMBER8, NAMI, query, sample_catalog
from test_account_isolation import every_row
from test_backup_round_trip import entered, full_account

PROMO = {"canonical_name": "Turnierpreis", "key": "prize", "new_set_code": "Promo 26", "new_set_name": "Turnierpreise", "collector_number": "T-1", "rarity": "Promo"}
MANUAL = "/api/admin/games/lorcana/manual-cards"


def create(admin, **overrides):
    return admin.post(MANUAL, json={**PROMO, **overrides})


def owned(client):
    return {card["variant_id"]: card["quantity"] for card in client.get("/api/export.json").get_json()["collection"]}


def test_a_manual_card_can_be_owned_and_outlives_the_next_import(admin, client):
    made = create(admin)
    assert made.status_code == 201
    made = made.get_json()
    unused = create(admin, key="second", canonical_name="Zweiter Preis").get_json()
    assert client.post("/api/collection", json={"variant_id": made["variant_id"], "quantity": 2}).status_code == 200
    detail = client.get(f"/api/cards/{made['identity_id']}").get_json()
    assert (detail["canonical_name"], [variant["collector_number"] for variant in detail["variants"]]) == ("Turnierpreis", ["T-1"])

    catalog_sync.write_database(sample_catalog(), {"vcard", "lorcana", "one-piece"})  # which has never heard of either card

    assert owned(client) == {made["variant_id"]: 2}
    assert {card["id"] for card in admin.get(MANUAL).get_json()} == {made["identity_id"], unused["identity_id"]}


def test_a_manual_card_never_replaces_an_imported_one(admin):
    before = every_row()
    refused = create(admin, key="elsa", canonical_name="Etwas anderes")
    assert refused.status_code == 409 and "importierten Karte" in refused.get_json()["error"]
    for overrides, status in (({"canonical_name": " "}, 400), ({"new_set_code": ""}, 400), ({"set_id": "vcard-test"}, 404)):
        assert create(admin, **overrides).status_code == status, overrides
    assert admin.post("/api/admin/games/nope/manual-cards", json=PROMO).status_code == 404
    assert every_row() == before, "not even the new set of a refused card is left"
    assert admin.delete("/api/admin/games/lorcana/manual-cards/lorcana-card-elsa").status_code == 400
    assert every_row() == before


def test_deleting_a_manual_card_takes_only_that_card_out_of_everything(admin, client):
    full_account(client)
    before = entered(client, "decks.updated_at")
    made = create(admin).get_json()
    variant = made["variant_id"]
    deck = client.get("/api/decks?game_id=lorcana").get_json()[0]["id"]
    sheet = client.post("/api/trade-sheets", json={"game_id": "lorcana", "name": "Preise"}).get_json()["id"]
    client.post("/api/collection", json={"variant_id": variant, "quantity": 2})
    client.post(f"/api/decks/{deck}/cards", json={"variant_id": variant, "zone": "auto", "delta": 1})
    client.post("/api/watchlist", json={"variant_id": variant})
    client.post(f"/api/trade-sheets/{sheet}/cards", json={"variant_id": variant, "quantity": 1})
    client.post("/api/ebay/drafts", json={"variant_ids": [variant]})
    client.put(f"/api/variants/{variant}/manual-price", json={"amount": 5})

    assert admin.delete(f"{MANUAL}/{made['identity_id']}").get_json() == {"deleted": True}

    client.delete(f"/api/trade-sheets/{sheet}")
    assert entered(client, "decks.updated_at") == before
    left = [table for table, rows in every_row().items() if any(variant == value for row in rows for value in row.values())]
    assert left == [] and query("PRAGMA foreign_key_check") == []


@pytest.mark.xfail(strict=True, reason="BUG OC-16: a manual card that is some deck's cover cannot be deleted, the admin only reads that it refers to missing data")
def test_a_manual_card_can_be_deleted_while_a_deck_shows_it_as_its_cover(admin, client):
    made = create(admin).get_json()
    deck = client.post("/api/decks", json={"game_id": "lorcana", "name": "Mit Preis"}).get_json()["id"]
    client.post(f"/api/decks/{deck}/cards", json={"variant_id": made["variant_id"], "zone": "auto", "delta": 1})
    assert client.patch(f"/api/decks/{deck}", json={"cover_variant_id": made["variant_id"]}).status_code == 200
    assert admin.delete(f"{MANUAL}/{made['identity_id']}").status_code == 200
    assert client.get(f"/api/decks/{deck}").status_code == 200


def test_deleting_a_game_leaves_the_other_games_alone(admin, client):
    full_account(client)
    for variant in (EMBER8, NAMI):
        admin.post("/api/collection", json={"variant_id": variant, "quantity": 1})
    before = entered(client)

    assert admin.delete("/api/admin/games/vcard").get_json() == {"deleted": True}

    after = entered(client)
    for part in ("decks", "watchlists", "trade_sheets", "deals"):
        assert after[part] == [item for item in before[part] if item["game_id"] != "vcard"], part
    assert after["collection"] == [row for row in before["collection"] if row["variant_id"] == ELSA] != []
    assert owned(admin) == {NAMI: 1}
    assert query("PRAGMA foreign_key_check") == []
    assert {game["id"] for game in client.get("/api/bootstrap").get_json()["games"]} == {"lorcana", "one-piece", "hololive"}
    assert admin.delete("/api/admin/games/vcard").status_code == 404


def test_an_import_that_breaks_or_comes_back_empty_removes_no_card(admin):
    """Started with the button in the administration, which runs it as a process of its own."""
    catalogue = lambda: {table: rows for table, rows in every_row().items() if table in ("sets", "card_identities", "printings", "variants")}
    before = catalogue()
    for code, reason in (
        ("def fetch_catalog():\n    raise RuntimeError('Quelle nicht erreichbar')\n", "Quelle nicht erreichbar"),
        ("from catalog_provider_contract import empty_catalog\n\n\ndef fetch_catalog():\n    return empty_catalog()\n", "lorcana ist unvollständig"),
    ):
        assert admin.patch("/api/admin/providers/lorcana", json={"code": code}).status_code == 200
        answer = admin.post("/api/admin/providers/lorcana/run").get_json()
        assert (answer["returncode"], answer["status"]) == (1, "error") and reason in answer["error"], answer
    assert catalogue() == before
