"""From a draft to a listing that is online: the price and the quantity a buyer will see, and what
happens when eBay's answer is late, lost or broken. Real money depends on every one of them."""
import re

import pytest
import requests

from conftest import EMBER8, TIDE8, login, ophir_cards, query
from test_ebay import FakeEbay, Response, configured, connect, ebay, item_xml, own_listing, ready_draft  # noqa: F401  -- fixtures
from test_prices_and_assets import observe

# What a web server in front of an API answers while the API behind it is down: well-formed, but no answer.
UNAVAILABLE = Response(503, content=b"<html><body><b>Http/1.1 Service Unavailable</b></body> </html>")


class Shop(FakeEbay):
    """Remembers what is on sale, as eBay does: a listing is online from the moment the request
    arrives, whether or not the answer makes it back. It shows up in the account's active listings,
    and a request that repeats an item's <UUID> does not list it again."""

    def __init__(self):
        super().__init__()
        self.online, self.uuids, self.lost_answers, self.meanwhile = [], set(), 0, None

    def __call__(self, method, url, **kwargs):
        if kwargs.get("headers", {}).get("X-EBAY-API-CALL-NAME") == "AddFixedPriceItem":
            item = kwargs["data"].decode()
            field = lambda name: (re.search(rf"<{name}\b[^>]*>([^<]*)</{name}>", item) or [None, ""])[1]
            if not field("UUID") or field("UUID") not in self.uuids:
                self.uuids.add(field("UUID"))
                self.online.append((field("SKU"), field("StartPrice"), field("Quantity")))
                self.selling["ActiveList"] = f"<ActiveList><ItemArray>{item_xml('555000111222', 'Ember', field('StartPrice'), field('Quantity'), sku=field('SKU'))}</ItemArray></ActiveList>"
            if self.meanwhile:
                run, self.meanwhile = self.meanwhile, None
                run()
            if self.lost_answers:
                self.lost_answers -= 1
                raise requests.ReadTimeout("read timed out")
        return super().__call__(method, url, **kwargs)


@pytest.fixture
def shop(configured, monkeypatch):
    shop = Shop()
    monkeypatch.setattr(ophir_cards.ebay, "http", shop)
    return shop


@pytest.fixture
def draft(client, shop, monkeypatch, tmp_path):
    return f"/api/ebay/drafts/{ready_draft(client, monkeypatch, tmp_path)}"


def sent(fake, call):
    return [kwargs["data"].decode() for _, _, kwargs in fake.calls if kwargs.get("headers", {}).get("X-EBAY-API-CALL-NAME") == call]


def answer(monkeypatch, call, response):
    """eBay's next answers to one call are `response` (an exception is raised instead)."""
    original = ophir_cards.ebay.http

    def http(method, url, **kwargs):
        if kwargs.get("headers", {}).get("X-EBAY-API-CALL-NAME") != call:
            return original(method, url, **kwargs)
        if isinstance(response, Exception):
            raise response
        return response
    monkeypatch.setattr(ophir_cards.ebay, "http", http)


# ---- what goes out -----------------------------------------------------------------------------------

@pytest.mark.parametrize("price, quantity, expected", (("3,5", 2, "3.50"), ("0.01", 1, "0.01"), ("1199,90", 999, "1199.90")))
def test_price_and_quantity_go_out_as_the_draft_shows_them(client, shop, draft, price, quantity, expected):
    shown = client.patch(draft, json={"price": price, "quantity": quantity}).get_json()
    assert (f'{shown["price"]:.2f}', shown["quantity"]) == (expected, quantity)
    assert client.post(f"{draft}/verify").status_code == 200 and shop.online == [], "checking a listing does not put it online"
    assert client.post(f"{draft}/publish").status_code == 200
    assert shop.online == [(f"DL-{EMBER8}", expected, str(quantity))]
    checked, listed = (re.sub(r"Verify|<UUID>[^<]*</UUID>", "", sent(shop, call)[0]) for call in ("VerifyAddFixedPriceItem", "AddFixedPriceItem"))
    assert checked == listed, "what eBay checked is what goes online"


@pytest.mark.parametrize("price", ("0", "-3", "zwei", "1.234,50", 1_000_001, "nan", "inf"))
def test_a_price_that_is_none_is_refused_and_changes_nothing(client, shop, draft, price):
    before = query("SELECT * FROM ebay_drafts")
    assert client.patch(draft, json={"price": price}).status_code == 400
    assert query("SELECT * FROM ebay_drafts") == before


def test_a_draft_without_a_price_is_not_sent(client, shop, draft):
    assert client.patch(draft, json={"price": ""}).get_json()["price"] is None
    refused = client.post(f"{draft}/publish")
    assert refused.status_code == 400 and "Preis fehlt" in refused.get_json()["error"]
    assert shop.online == []


def from_a_sheet(client, label):
    """The price a draft gets that is made from a sheet carrying this label."""
    client.put("/api/ebay/preset", json={"game_id": "vcard", "price_fallback": "7"})
    sheet = client.post("/api/trade-sheets", json={"game_id": "vcard", "name": "Verkauf"}).get_json()["id"]
    client.post(f"/api/trade-sheets/{sheet}/cards", json={"variant_id": TIDE8, "quantity": 1, "label": label})
    assert client.post("/api/ebay/drafts", json={"sheet_id": sheet}).get_json()["created"] == 1
    return query("SELECT price FROM ebay_drafts WHERE sheet_id=?", (sheet,))[0]["price"]


@pytest.mark.parametrize("label, price", (("4,50 €", 4.5), ("4.50", 4.5), ("VB 12", 12.0), ("0,5", 0.5), ("1200,00 €", 1200.0), ("", 7.0), ("zu verschenken", 7.0), ("0 €", 7.0)))
def test_the_label_of_a_sheet_is_read_as_the_price(client, label, price):
    assert from_a_sheet(client, label) == price


@pytest.mark.xfail(strict=True, reason="BUG OC-6: the dot of a thousand is read as a decimal point, a card at 1.200 € goes out for 1.20 €")
@pytest.mark.parametrize("label, price", (("1.200 €", 1200.0), ("1.234,50 €", 1234.5)))
def test_a_thousand_on_a_label_is_a_thousand(client, label, price):
    assert from_a_sheet(client, label) == price


@pytest.mark.parametrize("market, rounding, minimum, price", (
    (4.32, "none", "0", 3.89), (4.32, "up99", "0", 3.99), (4.32, "up49", "0", 3.99), (3.67, "up49", "0", 3.49), (0.05, "none", "1,5", 1.5), (0.05, "up49", "0", 0.49),
))
def test_the_market_price_is_scaled_rounded_and_kept_above_the_minimum(client, market, rounding, minimum, price):
    observe(TIDE8, "cardmarket", market, "2026-09-01T06:00:00+00:00")
    client.put("/api/ebay/preset", json={"game_id": "vcard", "price_factor": "90", "price_rounding": rounding, "price_min": minimum})
    client.post("/api/ebay/drafts", json={"variant_ids": [TIDE8]})
    assert query("SELECT price FROM ebay_drafts")[0]["price"] == price


@pytest.mark.xfail(strict=True, reason="BUG OC-14: a price that already ends in ,49 is rounded up by another half euro")
@pytest.mark.parametrize("market", (2.49, 3.49))
def test_a_price_that_ends_in_49_already_is_not_rounded_up(client, market):
    observe(TIDE8, "cardmarket", market, "2026-09-01T06:00:00+00:00")
    client.put("/api/ebay/preset", json={"game_id": "vcard", "price_factor": "100", "price_rounding": "up49"})
    client.post("/api/ebay/drafts", json={"variant_ids": [TIDE8]})
    assert query("SELECT price FROM ebay_drafts")[0]["price"] == market


# ---- an answer that is an error, broken or missing -----------------------------------------------------

@pytest.mark.parametrize("broken", (
    Response(502, content=b"<html><head><title>502</title><body>Bad Gateway<br></body></html>"), Response(500, content=b""), Response(200, content=b"<AddFixedPriceItemResponse><Ack>Succ"),
), ids=("html", "empty", "cut off"))
def test_an_unreadable_answer_leaves_a_draft_that_can_be_sent_again(client, shop, draft, monkeypatch, broken):
    with monkeypatch.context() as patch:
        answer(patch, "AddFixedPriceItem", broken)
        response = client.post(f"{draft}/publish")
    assert response.status_code == 502 and response.get_json()["error"] == f"eBay hat unverständlich geantwortet (HTTP {broken.status_code})."
    assert query("SELECT status FROM ebay_drafts") == [{"status": "failed"}] and query("SELECT * FROM ebay_listings") == []

    assert client.patch(draft, json={"price": "3"}).get_json()["error"] == ""
    assert client.post(f"{draft}/publish").get_json()["item_id"] == "555000111222"
    assert shop.online == [(f"DL-{EMBER8}", "3.00", "1")]


def test_without_its_picture_a_card_is_not_listed(client, shop, draft, monkeypatch):
    original = ophir_cards.ebay.http
    monkeypatch.setattr(ophir_cards.ebay, "http", lambda method, url, **kwargs: Response(500, content=b"") if url.endswith("/image/create_image_from_file") else original(method, url, **kwargs))
    assert client.post(f"{draft}/publish").status_code == 502
    assert shop.online == [] and query("SELECT status FROM ebay_drafts") == [{"status": "failed"}]


@pytest.mark.xfail(strict=True, reason="BUG OC-5: a 503 page that parses as XML counts as success, the draft is marked published without a listing")
def test_an_unavailable_ebay_is_no_published_listing(client, shop, draft, monkeypatch):
    answer(monkeypatch, "AddFixedPriceItem", UNAVAILABLE)
    assert client.post(f"{draft}/publish").status_code == 502
    assert query("SELECT status FROM ebay_drafts") == [{"status": "failed"}]
    assert query("SELECT * FROM ebay_listings") == []


@pytest.mark.xfail(strict=True, reason="BUG OC-4: when eBay lists the card but the answer is lost, sending the draft again puts it online twice")
def test_a_lost_answer_does_not_lead_to_a_second_listing(client, shop, draft):
    """The request timed out after eBay had carried it out; the draft says "failed", so the user
    presses the button again."""
    shop.lost_answers = 1
    client.post(f"{draft}/publish")
    client.post(f"{draft}/publish")
    assert len(shop.online) == 1, "one card, one listing"


@pytest.mark.xfail(strict=True, reason="BUG OC-4: a second request while the first is still waiting for eBay lists the card a second time")
def test_publishing_twice_at_the_same_time_lists_the_card_once(client, shop, draft):
    """Two devices, or a second tab, while eBay takes its time over the first request."""
    shop.meanwhile = lambda: login().post(f"{draft}/publish")
    client.post(f"{draft}/publish")
    assert len(shop.online) == 1


REFUSED = Response(content=b"<ReviseFixedPriceItemResponse><Ack>Failure</Ack><Errors><SeverityCode>Error</SeverityCode><LongMessage>You cannot revise this item.</LongMessage></Errors></ReviseFixedPriceItemResponse>")


@pytest.mark.parametrize("response", (
    REFUSED, requests.ReadTimeout("read timed out"),
    pytest.param(UNAVAILABLE, marks=pytest.mark.xfail(strict=True, reason="BUG OC-5: a 503 page that parses as XML counts as success, the change is shown as made")),
), ids=("refused", "timeout", "503"))
def test_a_change_that_did_not_reach_ebay_is_not_shown_as_made(client, shop, monkeypatch, response):
    connect()
    own_listing("111", variant_id=EMBER8, title="Ember, alt")
    client.put("/api/ebay/preset", json={"game_id": "vcard", "title_template": "{name} {number}"})
    answer(monkeypatch, "ReviseFixedPriceItem", response)
    assert client.post("/api/ebay/listings/111/revise", json={"parts": ["title"]}).status_code == 502
    assert query("SELECT title FROM ebay_listings") == [{"title": "Ember, alt"}]


# ---- the token -----------------------------------------------------------------------------------------

def token_answer(monkeypatch, response):
    original = ophir_cards.ebay.http

    def http(method, url, **kwargs):
        if not url.endswith("/oauth2/token"):
            return original(method, url, **kwargs)
        if isinstance(response, Exception):
            raise response
        return response
    monkeypatch.setattr(ophir_cards.ebay, "http", http)


@pytest.mark.parametrize("failure, message", (
    (Response(400, {"error": "invalid_grant", "error_description": "the provided authorization grant code is invalid"}), "eBay hat die Anmeldung abgelehnt: the provided authorization grant code is invalid"),
    (requests.ConnectionError("no route"), "eBay ist nicht erreichbar (ConnectionError)."),
    (Response(200, content=b"<html>maintenance</html>"), "eBay hat die Anmeldung abgelehnt: 200"),
), ids=("refused", "unreachable", "no token in it"))
def test_a_token_that_cannot_be_renewed_sends_nothing_and_keeps_the_connection(client, shop, draft, monkeypatch, failure, message):
    query("UPDATE ebay_accounts SET access_expires_at='2020-01-01T00:00:00+00:00'")
    with monkeypatch.context() as patch:
        token_answer(patch, failure)
        response = client.post(f"{draft}/publish")
    assert response.status_code == 502 and response.get_json()["error"] == message
    assert shop.online == [] and query("SELECT refresh_token,last_error FROM ebay_accounts") == [{"refresh_token": "refresh", "last_error": message}]

    assert client.post(f"{draft}/publish").status_code == 200, "the next try renews the token and goes through"
    assert [kwargs["headers"]["X-EBAY-API-IAF-TOKEN"] for _, _, kwargs in shop.calls if "X-EBAY-API-IAF-TOKEN" in kwargs.get("headers", {})] == ["token-refresh_token"]
    assert query("SELECT last_error FROM ebay_accounts") == [{"last_error": ""}]


def test_a_connection_that_ran_out_asks_for_a_new_one(client, shop, draft):
    query("UPDATE ebay_accounts SET access_expires_at='2020-01-01T00:00:00+00:00',refresh_expires_at='2020-01-01T00:00:00+00:00'")
    response = client.post(f"{draft}/publish")
    assert response.status_code == 409 and "neu verbinden" in response.get_json()["error"]
    assert shop.calls == [], "nothing is asked with a token that cannot be renewed"
    assert client.get("/api/ebay/status").get_json()["connected"] is False
