"""Reading back from eBay when something goes wrong on the way: a failed call must not end listings,
empty prices, or book a sale twice, and one account's trouble must not reach the others."""
import re
import threading

import pytest
import requests

from conftest import EMBER8, TIDE8, ophir_cards, query
from test_ebay import ITEM, Response, background_connection, configured, connect, ebay, item_xml, listing, ready_draft, sold, trading  # noqa: F401  -- fixtures
from test_ebay_publishing import UNAVAILABLE, answer
from test_prices_and_assets import price_of


def sales(*transactions):
    return "<SoldList><OrderTransactionArray><OrderTransaction>" + "".join(transactions) + "</OrderTransaction></OrderTransactionArray></SoldList>"


def paged(monkeypatch, pages, failing=None):
    """The account's active listings, page by page; the page `failing` cannot be read."""
    original = ophir_cards.ebay.http

    def http(method, url, **kwargs):
        if kwargs.get("headers", {}).get("X-EBAY-API-CALL-NAME") != "GetMyeBaySelling" or b"<ActiveList><Include>true" not in kwargs["data"]:
            return original(method, url, **kwargs)
        page = int(re.search(rb"<PageNumber>(\d+)<", kwargs["data"])[1])
        if page == failing:
            raise requests.ReadTimeout("read timed out")
        return trading("GetMyeBaySelling", f"<ActiveList><ItemArray>{pages[page - 1]}</ItemArray><PaginationResult><TotalNumberOfPages>{len(pages)}</TotalNumberOfPages></PaginationResult></ActiveList>")
    monkeypatch.setattr(ophir_cards.ebay, "http", http)


def stored():
    """The listings and what the sheets that follow them say."""
    return (query("SELECT item_id,status,price,quantity,quantity_sold FROM ebay_listings ORDER BY item_id"),
            query("SELECT variant_id,quantity,label FROM trade_sheet_cards ORDER BY id"))


@pytest.fixture
def synced(client, configured, monkeypatch):
    """Two listings on two pages, read once, and a sheet that shows their prices."""
    connect()
    sheet = client.post("/api/trade-sheets", json={"game_id": "vcard", "name": "Verkauf", "kind": "WTS"}).get_json()["id"]
    client.patch(f"/api/trade-sheets/{sheet}", json={"ebay_sync": True})
    client.post(f"/api/trade-sheets/{sheet}/cards", json={"entries": [{"variant_id": EMBER8, "quantity": 1}, {"variant_id": TIDE8, "quantity": 1}]})
    pages = [item_xml("111", "Ember PL8", "5.00", 3, 1, f"DL-{EMBER8}"), item_xml("222", "Tide PL8", "1200.00", 1, 0, f"DL-{TIDE8}")]
    with monkeypatch.context() as patch:
        paged(patch, pages)
        assert client.post("/api/ebay/listings/sync").get_json() == {"synced": True, "active": 2, "sold": 0, "unsold": 0}
    return pages


def test_every_page_is_read_and_reaches_the_sheet(synced):
    assert stored() == ([{"item_id": "111", "status": "active", "price": 5.0, "quantity": 3, "quantity_sold": 1}, {"item_id": "222", "status": "active", "price": 1200.0, "quantity": 1, "quantity_sold": 0}],
                        [{"variant_id": EMBER8, "quantity": 2, "label": "5,00 €"}, {"variant_id": TIDE8, "quantity": 1, "label": "1200,00 €"}])


def test_a_page_that_cannot_be_read_changes_nothing(client, configured, synced, monkeypatch):
    before = stored()
    configured.selling["SoldList"] = sales(sold("111", "Ember PL8", "5.00", 1, "t-1", "buyer-a", sku=f"DL-{EMBER8}"))
    with monkeypatch.context() as patch:
        paged(patch, [item_xml("111", "Ember PL8", "6.00", 3, 2, f"DL-{EMBER8}"), synced[1]], failing=2)
        refused = client.post("/api/ebay/listings/sync")
    assert refused.status_code == 502 and "nicht erreichbar" in refused.get_json()["error"]
    assert stored() == before and query("SELECT * FROM ebay_sales") == [] and query("SELECT * FROM deals") == []
    assert "nicht erreichbar" in client.get("/api/ebay/status").get_json()["last_error"], "the user is told why the numbers are old"


@pytest.mark.parametrize("name", ("UnsoldList", "SoldList"))
def test_a_list_that_ebay_refuses_changes_nothing(client, configured, synced, monkeypatch, name):
    before, original = stored(), ophir_cards.ebay.http
    refusal = Response(content=b"<GetMyeBaySellingResponse><Ack>Failure</Ack><Errors><SeverityCode>Error</SeverityCode><LongMessage>Call limit reached.</LongMessage></Errors></GetMyeBaySellingResponse>")
    configured.selling["ActiveList"] = f"<ActiveList><ItemArray>{item_xml('333', 'Neu', '1.00')}</ItemArray></ActiveList>"
    monkeypatch.setattr(ophir_cards.ebay, "http", lambda method, url, **kwargs: refusal if f"<{name}><Include>true".encode() in (kwargs.get("data") or b"") else original(method, url, **kwargs))
    refused = client.post("/api/ebay/listings/sync")
    assert (refused.status_code, refused.get_json()["error"]) == (502, "eBay: Call limit reached.")
    assert stored() == before


def test_an_unavailable_ebay_ends_no_listing(client, synced, monkeypatch):
    before = stored()
    answer(monkeypatch, "GetMyeBaySelling", UNAVAILABLE)
    client.post("/api/ebay/listings/sync")
    assert stored() == before


def test_a_listing_published_during_a_sync_stays_active(client, configured, monkeypatch, tmp_path):
    """The background job reads the lists every half hour; a listing that goes online after its
    list was read is not in it, and has not ended either."""
    draft_id, original, published = ready_draft(client, monkeypatch, tmp_path), ophir_cards.ebay.http, []

    def http(method, url, **kwargs):
        response = original(method, url, **kwargs)
        if b"<ActiveList><Include>true" in (kwargs.get("data") or b"") and not published:
            published.append(client.post(f"/api/ebay/drafts/{draft_id}/publish").status_code)
        return response
    monkeypatch.setattr(ophir_cards.ebay, "http", http)
    connection = background_connection()
    try:
        ophir_cards.ebay.sync_listings(connection, 1)
    finally:
        connection.close()
    assert published == [200]
    assert query("SELECT item_id,status FROM ebay_listings") == [{"item_id": "555000111222", "status": "active"}]


# ---- the background job --------------------------------------------------------------------------------

def test_one_account_in_trouble_does_not_hold_up_the_next(configured, monkeypatch):
    """And neither is asked again before it is due."""
    connect(1)
    connect(2)
    query("UPDATE ebay_accounts SET access_expires_at='2020-01-01T00:00:00+00:00',refresh_token='revoked' WHERE user_id=1")
    configured.selling["ActiveList"] = f"<ActiveList><ItemArray>{item_xml('111', 'Ember PL8', '5.00')}</ItemArray></ActiveList>"
    original = ophir_cards.ebay.http
    revoked = Response(400, {"error": "invalid_grant", "error_description": "revoked by the user"})
    monkeypatch.setattr(ophir_cards.ebay, "http", lambda method, url, **kwargs: revoked if isinstance(kwargs.get("data"), dict) and kwargs["data"].get("refresh_token") == "revoked" else original(method, url, **kwargs))
    connection = background_connection()
    try:
        summary = ophir_cards.ebay.run_due(connection)
        assert (summary["accounts"], summary["errors"]) == (1, ["user 1: eBay hat die Anmeldung abgelehnt: revoked by the user"])
        assert query("SELECT user_id,item_id FROM ebay_listings") == [{"user_id": 2, "item_id": "111"}]
        assert [bool(row["last_error"]) for row in query("SELECT last_error FROM ebay_accounts ORDER BY user_id")] == [True, False]
        asked = len(configured.calls)
        assert ophir_cards.ebay.run_due(connection) == {"tracked": 0, "accounts": 0, "errors": []} and len(configured.calls) == asked
    finally:
        connection.close()


# ---- a followed listing without a usable price ----------------------------------------------------------

@pytest.mark.parametrize("response", (
    Response(payload={**listing(5), "price": {"value": "0", "currency": "EUR"}}), Response(payload={**listing(5), "price": {"value": "n/a", "currency": "EUR"}}),
    Response(payload={**listing(5), "price": None}), Response(payload={**listing(1), "price": {"value": "1", "currency": "USD"}}), Response(payload={}),
    Response(500, {"errors": [{"message": "Internal error"}]}), Response(200, content=b"<html>maintenance</html>"), Response(429, content=b""), requests.ConnectTimeout("no answer"),
), ids=("zero", "text", "none", "dollars", "empty", "500", "html", "429", "timeout"))
def test_a_card_keeps_its_price_when_ebay_has_none(client, configured, monkeypatch, response):
    configured.items = {ITEM: listing(5)}
    client.post(f"/api/variants/{EMBER8}/ebay-items", json={"url": ITEM})
    original = ophir_cards.ebay.http

    def http(method, url, **kwargs):
        if not url.endswith("/get_item_by_legacy_id"):
            return original(method, url, **kwargs)
        if isinstance(response, Exception):
            raise response
        return response
    monkeypatch.setattr(ophir_cards.ebay, "http", http)
    assert client.post(f"/api/variants/{EMBER8}/ebay-items/refresh").status_code == 200
    assert price_of(client, EMBER8, "vcard-card-ember8")["price"] == 5.0
    assert [row["amount"] for row in query("SELECT amount FROM price_observations WHERE provider_id='ebay' AND metric='trend'")] == [5.0]


# ---- sales ------------------------------------------------------------------------------------------------

def copies(user_id):
    return query("SELECT COALESCE(SUM(quantity),0) n FROM collection_entries WHERE user_id=?", (user_id,))[0]["n"]


def test_a_sale_is_booked_only_once_when_its_booking_broke_off(client, configured):
    """The sale is stored, then its deal cannot be written. The next run books it -- once."""
    connect()
    client.post("/api/collection", json={"variant_id": EMBER8, "quantity": 3})
    configured.selling = {"ActiveList": "<ActiveList/>", "UnsoldList": "<UnsoldList/>", "SoldList": sales(sold("111", "Ember PL8", "9.00", 2, "t-1", "buyer-a", sku=f"DL-{EMBER8}"))}
    query("CREATE TRIGGER broken_disk BEFORE INSERT ON deal_events WHEN NEW.kind='done' BEGIN SELECT RAISE(ABORT, 'disk is broken'); END")
    try:
        assert client.post("/api/ebay/listings/sync").status_code >= 400
    finally:
        query("DROP TRIGGER broken_disk")
    assert copies(1) == 3 and query("SELECT * FROM deals") == [], "a booking that broke off is not half done"
    for _ in range(2):
        assert client.post("/api/ebay/listings/sync").status_code == 200
        assert (copies(1), query("SELECT status,money_in FROM deals")) == (1, [{"status": "done", "money_in": 9.0}])


def test_a_sale_that_came_back_with_the_backup_is_not_booked_again(client, admin, configured):
    """The backup holds the finished deal, and the collection without the sold copy. The account
    it is restored into connects the same eBay account."""
    connect(1)
    client.post("/api/collection", json={"variant_id": EMBER8, "quantity": 3})
    configured.selling = {"ActiveList": "<ActiveList/>", "UnsoldList": "<UnsoldList/>", "SoldList": sales(sold("111", "Ember PL8", "9.00", 1, "t-1", "buyer-a", sku=f"DL-{EMBER8}"))}
    client.post("/api/ebay/listings/sync")
    assert admin.post("/api/import/json/apply", json=client.get("/api/export.json").get_json()).get_json()["deals_restored"] == 1
    assert copies(2) == copies(1) == 2
    connect(2)
    admin.post("/api/ebay/listings/sync")
    assert (copies(2), len(admin.get("/api/deals").get_json()["deals"])) == (2, 1)
    # A second copy the same buyer took in the same order is a sale of its own.
    configured.selling["SoldList"] = sales(*(sold("111", "Ember PL8", "9.00", 1, transaction, "buyer-a", sku=f"DL-{EMBER8}") for transaction in ("t-1", "t-2")))
    for _ in range(2):
        admin.post("/api/ebay/listings/sync")
        assert (copies(2), len(admin.get("/api/deals").get_json()["deals"])) == (1, 2)


def test_two_syncs_at_once_book_a_sale_once(client, configured, monkeypatch):
    """The second one starts while the first is already booking."""
    client.post("/api/collection", json={"variant_id": EMBER8, "quantity": 5})
    connection = background_connection()
    connection.execute("INSERT INTO ebay_listings(user_id,item_id,variant_id,title,url,synced_at) VALUES(1,'111',?,'Ember PL8','','2026-12-01T10:00:00+00:00')", (EMBER8,))
    connection.execute("INSERT INTO ebay_sales(user_id,item_id,transaction_id,title,quantity,price,currency,buyer,sold_at) VALUES(1,'111','t-1','Ember PL8',1,5,'EUR','kim','2026-12-01T10:00:00.000Z')")
    connection.commit()
    original, second = ophir_cards.ebay.on_connection, []

    def book_meanwhile():
        other = background_connection()
        ophir_cards.ebay.deals_from_sales(other, 1)
        other.close()

    def overtaken(lent):
        if not second:
            second.append(threading.Thread(target=book_meanwhile))
            second[0].start()
            second[0].join(0.5)   # without the lock it is through by now, with it it waits
        return original(lent)
    monkeypatch.setattr(ophir_cards.ebay, "on_connection", overtaken)
    ophir_cards.ebay.deals_from_sales(connection, 1)
    second[0].join()
    connection.close()
    assert query("SELECT COUNT(*) n FROM deals") == [{"n": 1}] and copies(1) == 4
