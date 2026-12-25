"""The amounts on a sale sheet, in the text for the post and as the label on the card: what a buyer
is asked to pay. Cents, currency and "no price known" have to come out right."""
import pytest

from conftest import EMBER8, EMBER9, TIDE8, query
from test_ebay import connect, own_listing


@pytest.fixture
def sheet(client):
    sheet = client.post("/api/trade-sheets", json={"game_id": "vcard", "name": "Verkauf", "kind": "WTS"}).get_json()["id"]
    entries = [{"variant_id": EMBER8, "quantity": 1}, {"variant_id": EMBER9, "quantity": 2, "label": "7 € FP"}, {"variant_id": TIDE8, "quantity": 1}]
    client.post(f"/api/trade-sheets/{sheet}/cards", json={"entries": entries})
    return sheet


def amounts(client, sheet, **changes):
    """What stands behind each card's name in the text."""
    lines = client.patch(f"/api/trade-sheets/{sheet}", json=changes).get_json()["text"].splitlines()[2:]
    return [line.partition(") – ")[2] for line in lines]


def test_the_text_names_market_prices_in_euros_and_cents(client, sheet):
    for amount, shown in ((3, "3,00 €"), (0.1, "0,10 €"), ("19,99", "19,99 €"), (1234.5, "1234,50 €")):
        assert client.put(f"/api/variants/{EMBER8}/manual-price", json={"amount": amount}).status_code == 200
        client.put(f"/api/variants/{EMBER9}/manual-price", json={"amount": 100})
        assert amounts(client, sheet) == [shown, "7 € FP", ""], "an own label wins, and a card without a price does not cost 0,00 €"


def test_only_sheets_that_sell_name_the_market_price(client, sheet):
    client.put(f"/api/variants/{EMBER8}/manual-price", json={"amount": 3})
    for kind, first in (("WTS/WTT", "3,00 €"), ("WTT", ""), ("WTB", ""), ("WTB/WTT", "")):
        assert amounts(client, sheet, kind=kind)[:2] == [first, "7 € FP"], kind


def test_labels_taken_from_ebay_name_the_cheapest_offer_in_its_own_currency(client, sheet):
    connect()
    client.patch(f"/api/trade-sheets/{sheet}", json={"ebay_sync": False})
    own_listing("111", variant_id=EMBER8, price=12.5, quantity=1)
    own_listing("222", variant_id=EMBER8, price=9.99, quantity=2)
    own_listing("333", variant_id=EMBER8, price=1, quantity=1, sold=1)
    own_listing("444", variant_id=EMBER8, price=0.5, quantity=1, status="ended")
    own_listing("555", variant_id=TIDE8, price=20, quantity=1)
    query("UPDATE ebay_listings SET currency='USD' WHERE item_id='555'")
    own_listing("666", variant_id=EMBER9, price=None, quantity=1)
    cards = client.patch(f"/api/trade-sheets/{sheet}", json={"ebay_sync": True}).get_json()["cards"]  # catches up at once
    assert {card["variant_id"]: (card["quantity"], card["label"]) for card in cards} == {
        EMBER8: (3, "9,99 €"), TIDE8: (1, "20.00 USD"), EMBER9: (1, "7 € FP")}
