"""A whole price run (price_sync.synchronize) against canned market files. "The last valid prices
stay" is what the app promises when an import fails, so every way a file can be broken, empty or
missing has to leave the stored prices as they were -- above all, never at 0."""
import copy
import io
import json
import os
import sqlite3
import types
from urllib.error import HTTPError, URLError

import pytest

import price_sync
from conftest import EMBER8, EMBER8_HOLO, TIDE8, card, catalog_sync, ophir_cards, query
from test_prices_and_assets import price_of

RATES = b'<Envelope><Cube><Cube time="2026-12-01"><Cube currency="USD" rate="1.1"/><Cube currency="JPY" rate="160"/></Cube></Cube></Envelope>'


def stored():
    """Everything a run writes: the products, their prices, and what it notes about itself."""
    return [query("SELECT * FROM marketplace_products ORDER BY provider_id,variant_id"), query("SELECT * FROM price_observations ORDER BY id"),
            query("SELECT * FROM catalog_metadata WHERE key LIKE 'price_sync%' ORDER BY key")]


def serve(monkeypatch, files):
    """Answers the run's downloads from `files` ({part of the address: content, or an error to
    raise}) and returns the list of addresses asked for."""
    asked = []

    def urlopen(request, timeout=None):
        asked.append(request.full_url)
        content = next(content for part, content in files.items() if part in request.full_url)
        if isinstance(content, Exception):
            raise content
        return io.BytesIO(content if isinstance(content, bytes) else json.dumps(content).encode())
    monkeypatch.setattr(price_sync, "urlopen", urlopen)
    return asked


# ---- Cardmarket: one file of products, one of prices ---------------------------------------------------

@pytest.fixture
def market(monkeypatch):
    """VCard on the generic matcher, its first run done: Ember (PL8) at 4.50, the foil at 9.00.
    The files are those of the next day; a test breaks one of them and runs again."""
    query("DELETE FROM game_price_overrides")
    query("UPDATE games SET price_method=NULL")
    query("UPDATE games SET price_method='cardmarket',cardmarket_game_id=99 WHERE id='vcard'")
    names = [row["canonical_name"] for row in query("SELECT DISTINCT i.canonical_name FROM printings p JOIN card_identities i ON i.id=p.identity_id WHERE p.set_id='vcard-test' ORDER BY 1")]
    files = {
        "/productList/products_singles_99.json": {"createdAt": "2026-12-01T08:00:00+0100", "products": [
            {"idProduct": 1000 + index, "name": name, "idExpansion": 7, "dateAdded": "2025-01-31 00:00:00"} for index, name in enumerate(names)]},
        "/priceGuide/price_guide_99.json": {"createdAt": "2026-12-01T08:00:00+0100", "priceGuides": [
            {"idProduct": 1000 + index, "trend": 4.5 if name == "Ember (PL8)" else 2.0, "low": 1.0, "avg30": 2.0, "trend-foil": 9.0, "low-foil": 8.0, "avg30-foil": 8.5} for index, name in enumerate(names)]},
        "eurofxref": RATES,
    }
    serve(monkeypatch, files)
    price_sync.synchronize()
    for part in list(files)[:2]:
        files[part] = {**copy.deepcopy(files[part]), "createdAt": "2026-12-02T08:00:00+0100"}
    return types.SimpleNamespace(files=files, products=files["/productList/products_singles_99.json"], guide=files["/priceGuide/price_guide_99.json"])


def test_a_run_prices_each_finish_and_follows_a_change(client, market):
    assert [price_of(client, variant, "vcard-card-ember8")["price"] for variant in (EMBER8, EMBER8_HOLO)] == [4.5, 9.0]
    for row in market.guide["priceGuides"]:
        row["trend"] += 1
    price_sync.synchronize()
    assert [price_of(client, variant, "vcard-card-ember8")["price"] for variant in (EMBER8, EMBER8_HOLO)] == [5.5, 9.0]
    assert [row["amount"] for row in query("SELECT amount FROM price_observations WHERE variant_id=? AND metric='trend' ORDER BY id", (EMBER8,))] == [4.5, 5.5]


def every_price(value):
    def damage(market):
        for row in market.guide["priceGuides"]:
            row.update({key: value for key in row if key != "idProduct"})
    return damage


def replaced(part, content):
    return lambda market: market.files.update({next(key for key in market.files if part in key): content})


@pytest.mark.parametrize("damage", (
    every_price(0), every_price(None), every_price("4,50"), every_price(-1),
    lambda market: market.guide["priceGuides"].clear(), lambda market: market.guide.pop("priceGuides"),
    lambda market: market.products["products"].__delitem__(slice(3, None)),
    lambda market: [product.update(name=f'Neu: {product["name"]} / EN') for product in market.products["products"]],
    replaced("priceGuide", b"<html>We are down for maintenance</html>"), replaced("priceGuide", b'{"createdAt": "2026-12-02", "priceGuides": [{"idPro'), replaced("priceGuide", b""),
    replaced("productList", HTTPError("https://market.example.test", 503, "Service Unavailable", {}, None)), replaced("priceGuide", URLError("timed out")),
), ids=("all 0", "all null", "text", "negative", "no rows", "no list", "most products gone", "names changed", "html", "cut off", "empty file", "503", "no answer"))
def test_a_broken_file_leaves_every_price_alone(client, market, damage):
    before = stored()
    damage(market)
    with pytest.raises(Exception):
        price_sync.synchronize()
    assert stored() == before
    assert price_of(client, EMBER8, "vcard-card-ember8")["price"] == 4.5


def test_one_games_broken_file_does_not_stop_the_others(client, market):
    query("UPDATE games SET price_method='cardmarket',cardmarket_game_id=98 WHERE id='one-piece'")
    query("INSERT INTO marketplace_products(provider_id,external_product_id,variant_id,game_id,source_url,match_method,matched_at,attributes) SELECT 'cardmarket','op',id,'one-piece','','t','t','{}' FROM variants WHERE id NOT LIKE 'vcard-%' LIMIT 1")
    market.files["products_singles_98"] = HTTPError("https://market.example.test", 503, "Service Unavailable", {}, None)
    for row in market.guide["priceGuides"]:
        row["trend"] += 1
    with pytest.raises(RuntimeError, match="Nur ein Teil der Preise ist neu.*one-piece.*503"):
        price_sync.synchronize()
    assert price_of(client, EMBER8, "vcard-card-ember8")["price"] == 5.5
    assert len(query("SELECT * FROM marketplace_products WHERE game_id='one-piece'")) == 1, "the failed game keeps its products"
    with pytest.raises(RuntimeError):
        price_sync.synchronize(if_needed=True)   # not taken for done


@pytest.mark.parametrize("answer", (URLError("timed out"), b'<Envelope><Cube time="2026-12-02"><Cube currency="USD" rate="1.1"/></Cube></Envelope>'), ids=("no answer", "rates incomplete"))
def test_without_new_exchange_rates_the_last_ones_are_used(client, market, answer):
    market.files["eurofxref"] = answer
    for row in market.guide["priceGuides"]:
        row["trend"] += 1
    with pytest.raises(RuntimeError, match="ecb"):
        price_sync.synchronize()
    assert price_of(client, EMBER8, "vcard-card-ember8")["price"] == 5.5


def test_an_empty_product_list_leaves_every_price_alone(client, market):
    market.products["products"].clear()
    try:
        price_sync.synchronize()
    except RuntimeError:
        pass
    assert price_of(client, EMBER8, "vcard-card-ember8")["price"] == 4.5
    assert query("SELECT COUNT(*) n FROM marketplace_products")[0]["n"] > 0


@pytest.mark.parametrize("trend", (0, None, -1, "n/a"))
def test_a_card_without_a_price_today_does_not_fall_to_zero(client, market, trend):
    """One card of an otherwise good file: nobody sold it lately."""
    product = next(product["idProduct"] for product in market.products["products"] if product["name"] == "Ember (PL8)")
    next(row for row in market.guide["priceGuides"] if row["idProduct"] == product)["trend"] = trend
    price_sync.synchronize()
    assert price_of(client, EMBER8, "vcard-card-ember8")["price"] in (4.5, None), "the last price, or none -- but no 0"
    assert query("SELECT COUNT(*) n FROM price_observations WHERE amount<=0")[0]["n"] == 0
    assert price_of(client, TIDE8, "vcard-card-tide8")["price"] == 2.0


@pytest.mark.parametrize("game", ("lorcana", "one-piece"))
def test_the_large_games_have_a_floor_of_their_own(client, market, game):
    """A handful of matches for a game with thousands of cards is a broken run, not a small market:
    nothing of it is stored, and the other game is imported all the same."""
    query("UPDATE games SET price_method='cardmarket',cardmarket_game_id=98 WHERE id=?", (game,))
    market.files["products_singles_98"] = {"createdAt": "2026-12-02", "products": [{"idProduct": 1, "name": "Nami (OP01-016)", "idExpansion": 1, "dateAdded": "2022-12-02"}]}
    market.files["price_guide_98"] = {"createdAt": "2026-12-02", "priceGuides": [{"idProduct": 1, "trend": 1}]}
    with pytest.raises(RuntimeError, match="unter Sicherheitsgrenze"):
        price_sync.synchronize()
    assert {row["game_id"] for row in query("SELECT game_id FROM marketplace_products")} == {"vcard"}
    assert not query("SELECT * FROM price_observations WHERE variant_id NOT LIKE 'vcard-%'")


def test_the_same_days_files_are_imported_once(client, market):
    """--if-needed is what the scheduler runs; the button in the app always imports."""
    assert "skipped" not in price_sync.synchronize(if_needed=True)
    done = stored()
    assert "bereits importiert" in price_sync.synchronize(if_needed=True)["skipped"]
    assert stored() == done
    market.guide["createdAt"] = "2026-12-03T08:00:00+0100"
    assert "skipped" not in price_sync.synchronize(if_needed=True)


# ---- a shop read page by page -------------------------------------------------------------------------------

def shop_page(code, count, price):
    return "".join(
        f'<a href="https://yuyu-tei.jp/sell/hocg/card/{code}/{10000 + number}"><div class="product-img"><img src="x.jpg" alt="{code.upper()}-{number:03d} R カード{number}"></div></a>'
        f'<h4>カード{number}</h4><strong class="d-block">{price:,} 円</strong>' for number in range(1, count + 1)).encode()


@pytest.fixture
def shop(monkeypatch, tmp_path):
    """Three Japanese sets, 520 cards, one page per set; the first run is done, a card costs 1,600 yen."""
    query("UPDATE games SET price_method=NULL")
    catalog = {"sets": {}, "identities": {}, "printings": {}, "variants": {}, "sources": {}}
    for code, count in (("hbp01", 510), ("hbp02", 5), ("hbp03", 5)):
        catalog["sets"][f"hololive-{code}"] = {"id": f"hololive-{code}", "game_id": "hololive", "code": code.upper(), "name": code, "set_type": "Booster Set", "release_date": "2024-09-20",
                                               "printed_card_count": count, "classifications": [], "accent": "#123456"}
        for number in range(1, count + 1):
            card(catalog, "hololive", f"hololive-{code}", f"{code}-{number:03d}", f"カード{number}", "holomem", f"{code.upper()}-{number:03d}", "R", finishes=("R",), language="JP")
    catalog_sync.write_database(catalog, {"hololive"})
    files = {"/hbp01": shop_page("hbp01", 510, 1600), "/hbp02": shop_page("hbp02", 5, 1600), "/hbp03": shop_page("hbp03", 5, 1600), "eurofxref": RATES}
    pauses = []
    monkeypatch.setattr(price_sync, "YUYUTEI_CACHE", str(tmp_path / "pages"))
    monkeypatch.setattr(price_sync, "time", types.SimpleNamespace(sleep=pauses.append))
    asked = serve(monkeypatch, files)
    price_sync.synchronize()
    return types.SimpleNamespace(files=files, asked=asked, pauses=pauses, cache=tmp_path / "pages")


def next_day(shop):
    """The pages kept from the last run are a day old, and every price has gone up."""
    for path in shop.cache.iterdir():
        os.utime(path, (os.path.getmtime(path) - 86400, os.path.getmtime(path) - 86400))
    shop.files.update({"/hbp01": shop_page("hbp01", 510, 3200), "/hbp02": shop_page("hbp02", 5, 3200), "/hbp03": shop_page("hbp03", 5, 3200)})
    shop.asked.clear()
    shop.pauses.clear()


def pages_asked(shop):
    return [address.rsplit("/", 1)[-1] for address in shop.asked if "yuyu-tei" in address]


def newest_price(variant="hololive-print-hbp02-001-jp-r"):
    return query("SELECT amount FROM price_observations WHERE variant_id=? AND provider_id='yuyutei' ORDER BY id DESC LIMIT 1", (variant,))[0]["amount"]


def test_yen_become_euros_with_a_pause_between_the_pages(shop):
    assert query("SELECT COUNT(*) n,MIN(amount) low,MAX(amount) high FROM price_observations WHERE provider_id='yuyutei'") == [{"n": 520, "low": 10.0, "high": 10.0}], "1,600 yen at 160 a euro"
    assert pages_asked(shop) == ["hbp01", "hbp02", "hbp03"] and len(shop.pauses) == 2 and min(shop.pauses) >= 0.5
    next_day(shop)
    price_sync.synchronize()
    assert newest_price() == 20.0 and pages_asked(shop) == ["hbp01", "hbp02", "hbp03"], "yesterday's pages are not read again"


def test_a_shop_that_keeps_refusing_is_left_alone_for_the_run(shop):
    next_day(shop)
    before = stored()[:2]
    shop.files["/hbp02"] = HTTPError("https://shop.example.test", 429, "Too Many Requests", {}, None)
    price_sync.synchronize()
    assert pages_asked(shop) == ["hbp01", "hbp02", "hbp02"], "one more try after a rest, then no request at all"
    assert max(shop.pauses) >= 15
    assert stored()[:2] == before, "a third of the prices is no price list"

    # Later the same day: only the pages still missing are asked for.
    shop.files["/hbp02"] = shop_page("hbp02", 5, 3200)
    shop.asked.clear()
    assert "skipped" not in price_sync.synchronize(if_needed=True), "the day is not done yet"
    assert pages_asked(shop) == ["hbp02", "hbp03"] and newest_price() == 20.0


def test_one_refusal_is_waited_out(shop, monkeypatch):
    next_day(shop)
    refusals, answer = [HTTPError("https://shop.example.test", 429, "Too Many Requests", {}, None)], price_sync.urlopen

    def urlopen(request, timeout=None):
        if "/hbp02" in request.full_url and refusals:
            shop.asked.append(request.full_url)
            raise refusals.pop()
        return answer(request, timeout)
    monkeypatch.setattr(price_sync, "urlopen", urlopen)
    price_sync.synchronize()
    assert pages_asked(shop) == ["hbp01", "hbp02", "hbp02", "hbp03"] and newest_price() == 20.0


@pytest.mark.parametrize("page", (b"", b"<html>maintenance</html>", URLError("timed out"), HTTPError("https://shop.example.test", 500, "Server Error", {}, None)), ids=("empty", "html", "no answer", "500"))
def test_a_large_page_that_is_broken_leaves_the_shops_prices_alone(shop, page):
    next_day(shop)
    before = stored()[:2]
    shop.files["/hbp01"] = page
    price_sync.synchronize()
    assert stored()[:2] == before and newest_price("hololive-print-hbp01-001-jp-r") == 10.0


def test_a_set_the_shop_does_not_sell_is_no_failure(shop):
    next_day(shop)
    shop.files["/hbp03"] = HTTPError("https://shop.example.test", 404, "Not Found", {}, None)
    price_sync.synchronize()
    assert newest_price() == 20.0 and newest_price("hololive-print-hbp03-001-jp-r") == 10.0


def test_dollars_become_euros(shop):
    """The English cards come from another list, in dollars."""
    query("INSERT INTO printings SELECT 'hololive-print-en','hololive-card-hbp02-001','hololive','hololive-hbp02','hBP02-001','EN','R','{}','test'")
    query("INSERT INTO variants(id,printing_id,game_id,variant_code,finish,artwork_id,is_parallel,attributes,source_type) VALUES('en-r','hololive-print-en','hololive','normal','R','x',0,'{}','test')")
    product = {"productId": 5, "name": "Card (R)", "groupId": 1, "url": "https://shop.example.test/5", "extendedData": [{"name": "Number", "value": "hBP02-001"}]}
    prices = [{"productId": 5, "marketPrice": 5.5, "lowPrice": 1.1, "subTypeName": "Normal"}]
    connection = sqlite3.connect(ophir_cards.config.DB_PATH)
    connection.row_factory = sqlite3.Row
    try:
        for rows, expected in ((prices, [("en-r", {"trend": 5.0, "low": 1.0})]), ([{**prices[0], "marketPrice": 0}], []), ([{**prices[0], "marketPrice": None}], [])):
            mappings, _ = price_sync.map_hololive_tcgplayer(connection, [({"groupId": 1, "abbreviation": "hBP02E", "name": "Booster 2"}, [product], rows)], {"USD": 1.1, "JPY": 160.0, "date": "2026-12-01"})
            assert [(mapping["variant_id"], mapping["values"]) for mapping in mappings] == expected
    finally:
        connection.close()
