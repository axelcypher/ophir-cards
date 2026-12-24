"""hololive: how the provider files the cards of the official site's tournament pools."""
import importlib.util

import catalog_sync
from conftest import ROOT

spec = importlib.util.spec_from_file_location("hololive_provider", ROOT / "providers" / "hololive.py")
hololive = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hololive)

ENGLISH = "https://en.hololive-official-cardgame.com"


def product_tile(code):
    return f'<a class="anchor" href="/cardlist/cardsearch/?expansion={code}"><div class="name">Product {code}</div></a>'


def card(number, rarity="C"):
    return f'<li><a href="#"><img src="/images/{number}_{rarity}.png" alt="{number}"><p class="number">{number}</p><p class="name">Card {number}</p></a></li>'


PAGES = {
    f"{ENGLISH}/cardlist/": product_tile("hSD01") + product_tile("sele07"),
    f"{ENGLISH}/cardlist/cardsearch/?expansion=hSD01&view=text": card("hSD01-001") + card("hY01-001"),
    f"{ENGLISH}/cardlist/cardsearch/?expansion=sele07&view=text": card("hSD01-001") + card("hSD01-002", "P") + card("hY01-001"),
    "https://hololive-official-cardgame.com/cardlist/": "",
}


def fake_fetch(url):
    if url not in PAGES:
        raise RuntimeError(f"Quelle nicht erreichbar: {url}: HTTP Error 404")
    return PAGES[url]


def test_pool_cards_without_a_product_do_not_break_the_import(monkeypatch):
    """Regression: the cheer cards of a tournament pool failed the validation of the whole game."""
    monkeypatch.setattr(hololive, "fetch", fake_fetch)
    catalog = hololive.fetch_catalog()
    catalog_sync.validate(catalog, {"hololive": (1, 1)})

    printings = {(p["set_id"], p["collector_number"]): p["attributes"]["virtualPoolSource"] for p in catalog["printings"].values()}
    assert printings == {
        ("hololive-hsd01", "hSD01-001"): False,
        ("hololive-hsd01", "hSD01-002"): True,    # only the pool lists it, its product is known
        ("hololive-hsd01", "hY01-001"): False,    # the product's copy, not the pool's
    }
    assert {v["printing_id"] for v in catalog["variants"].values()} == set(catalog["printings"])
