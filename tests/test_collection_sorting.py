"""The orders the collection offers, over two sets. A set without a release date is nothing unusual:
Lorcana's promo sets and One Piece's DON!! cards have none."""
import pytest

from conftest import EMBER8, EMBER9, SPARK_SET_TWO, TOPPER, query

FILLER = "vcard-print-filler1-en-normal"


@pytest.fixture
def owned(client):
    query("UPDATE printings SET collector_number='2' WHERE collector_number='002'")  # as Lorcana counts: 1, 2 ... 10
    query("UPDATE printings SET collector_number='10' WHERE collector_number='101'")
    for variant, quantity in ((FILLER, 1), (TOPPER, 2), (SPARK_SET_TWO, 5), (EMBER9, 3), (EMBER8, 1)):
        client.post("/api/collection", json={"variant_id": variant, "quantity": quantity})
    for variant, amount in ((EMBER8, 40), (EMBER9, 10), (SPARK_SET_TWO, 1)):
        client.put(f"/api/variants/{variant}/manual-price", json={"amount": amount})


def order(client, sort):
    response = client.get(f"/api/collection?game_id=vcard&sort={sort}")
    assert response.status_code == 200, sort
    return [card["variant_id"] for card in response.get_json()["cards"]]


def test_the_collection_comes_in_the_chosen_order(client, owned):
    for sort, cards in (
        ("number", [EMBER8, SPARK_SET_TWO, EMBER9, FILLER, TOPPER]), ("name", [TOPPER, EMBER8, EMBER9, FILLER, SPARK_SET_TWO]),
        ("value", [EMBER8, EMBER9, SPARK_SET_TWO, FILLER, TOPPER]), ("quantity", [SPARK_SET_TWO, EMBER9, TOPPER, EMBER8, FILLER]),
    ):
        assert order(client, sort) == cards, sort
    assert order(client, "set")[0] == SPARK_SET_TWO, "the older set first"


@pytest.mark.xfail(strict=True, reason="BUG OC-11: sorting the collection by set ends in a server error as soon as one owned card's set has no release date")
def test_cards_of_a_set_without_a_release_date_can_be_sorted_by_set(client, owned):
    query("UPDATE sets SET release_date=NULL WHERE id='vcard-two'")
    assert len(order(client, "set")) == 5
