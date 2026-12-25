"""Card images on their way from a provider's server. What is stored is served for good
("immutable"), so only a whole picture may be stored. The provider is a web server on this machine
that can answer with an error, with something else, or break off half way."""
import io
import json
import os
import threading
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from PIL import Image

from conftest import ELSA, EMBER8, ophir_cards, query
from test_ebay import connect, configured, ebay, own_listing, photo_bytes, photo_dir, upload_photo  # noqa: F401  -- fixtures

images = ophir_cards.images


@pytest.fixture
def source(monkeypatch):
    """`source.pages` is what the server has: {path: (status, headers, body)}; `source.asked` what
    it was asked for. A body shorter than its Content-Length is a connection that broke off."""
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    state = types.SimpleNamespace(pages={}, asked=[])

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            state.asked.append(self.path)
            status, headers, body = state.pages.get(self.path, (404, {}, b""))
            self.send_response(status)
            for name, value in {"Content-Length": len(body), **headers}.items():
                self.send_header(name, str(value))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    state.url = f"http://127.0.0.1:{server.server_port}"
    yield state
    server.shutdown()
    server.server_close()


@pytest.fixture
def scan(source, tmp_path, monkeypatch):
    """Elsa's picture comes from /scan.jpg of that server; nothing is cached yet."""
    for name in ("IMAGE_CACHE", "IMAGE_SOURCE_CACHE", "IMAGE_LOCK_CACHE", "IMAGE_TRIM_CACHE", "IMAGE_THUMB_CACHE"):
        monkeypatch.setattr(images, name, tmp_path / name.lower())
    query("UPDATE variants SET attributes=? WHERE id=?", (json.dumps({"imageUrl": f"{source.url}/scan.jpg"}), ELSA))
    buffer = io.BytesIO()
    Image.effect_noise((630, 880), 60).convert("RGB").save(buffer, "JPEG", quality=80)
    return buffer.getvalue()


def shown(client):
    """What the card's picture is right now: "stand-in", the size of a picture that can be read to
    its end, or "broken"."""
    response = client.get(f"/art/{ELSA}.svg")
    assert response.status_code == 200
    if response.mimetype == "image/svg+xml":
        assert response.headers["Cache-Control"] == "private, max-age=3600", "a stand-in must not stay in the browser"
        return "stand-in"
    try:
        picture = Image.open(io.BytesIO(response.get_data()))
        picture.load()
        return picture.size
    except OSError:
        return "broken"


def pause_is_over():
    """Failed downloads are tried again after ten minutes."""
    for marker in images.IMAGE_LOCK_CACHE.glob("*.miss"):
        past = os.path.getmtime(marker) - images.MISS_RETRY_SECONDS - 1
        os.utime(marker, (past, past))


def test_a_picture_is_fetched_once(client, source, scan):
    source.pages["/scan.jpg"] = (200, {"Content-Type": "image/jpeg"}, scan)
    assert shown(client) == shown(client) == (630, 880) and source.asked == ["/scan.jpg"]
    assert client.get(f"/art/{ELSA}.svg").get_data() == scan
    # Some picture servers do not say what they send.
    query("UPDATE variants SET attributes=? WHERE id=?", (json.dumps({"imageUrl": f"{source.url}/untyped"}), ELSA))
    source.pages["/untyped"] = (200, {"Content-Type": "application/octet-stream"}, scan)
    assert shown(client) == (630, 880) and client.get(f"/art/{ELSA}.svg").mimetype == "image/jpeg"


@pytest.mark.parametrize("page", (
    (404, {}, b""), (503, {"Content-Type": "image/jpeg"}, b"x" * 5000), (200, {"Content-Type": "text/html"}, b"<html>" + b"please log in " * 400), (200, {"Content-Type": "image/gif"}, b"GIF89a" + b"\0" * 40),
), ids=("missing", "503", "login page", "tracking pixel"))
def test_what_is_no_picture_is_not_kept(client, source, scan, page):
    source.pages["/scan.jpg"] = page
    assert shown(client) == shown(client) == "stand-in" and len(source.asked) == 1, "and not asked for again on every view"
    source.pages["/scan.jpg"] = (200, {"Content-Type": "image/jpeg"}, scan)
    pause_is_over()
    assert shown(client) == (630, 880)


@pytest.mark.xfail(strict=True, reason="BUG OC-13: a download that breaks off half way is kept as the card's picture for good")
def test_a_download_that_breaks_off_is_not_kept(client, source, scan):
    source.pages["/scan.jpg"] = (200, {"Content-Type": "image/jpeg", "Content-Length": len(scan)}, scan[:len(scan) // 3])
    assert shown(client) != "broken"
    source.pages["/scan.jpg"] = (200, {"Content-Type": "image/jpeg"}, scan)
    pause_is_over()
    assert shown(client) == (630, 880)


@pytest.mark.xfail(strict=True, reason="BUG OC-13: a picture of more than 5 MB is cut off at 5,000,000 bytes and kept that way")
def test_a_large_picture_is_whole_or_not_there(client, source, scan):
    buffer = io.BytesIO()
    Image.new("RGB", (1400, 1300), "#336699").save(buffer, "PNG", compress_level=0)
    source.pages["/scan.jpg"] = (200, {"Content-Type": "image/png"}, buffer.getvalue())
    assert shown(client) in ((1400, 1300), "stand-in")


def test_a_name_in_an_address_never_leads_out_of_its_folder(client):
    """These pictures are files found by a part of the address; all but the last two need no login."""
    for address in ("/op-filter-icon/{}", "/lorcana-filter-icon/{}", "/assets/lorcana/foil/{}.png", "/card-back/{}", "/api/trade-sheets/backgrounds/{}.jpg", "/art/{}.svg"):
        for name in ("../" * 12 + "etc/passwd", "..%2f" * 12 + "etc%2fpasswd", "%2fetc%2fpasswd", "..", "..%5c..%5cVERSION", "%00", "%2e%2e%2fVERSION"):
            assert client.get(address.format(name), follow_redirects=True).status_code == 404, (address, name)


# ---- photos for eBay -----------------------------------------------------------------------------------------

def test_a_picture_that_unpacks_to_hundreds_of_megapixels_is_refused(client, photo_dir):
    """A file of a few kilobytes that would take gigabytes once opened."""
    buffer = io.BytesIO()
    Image.new("1", (20000, 20000)).save(buffer, "PNG")
    assert len(buffer.getvalue()) < 200_000
    refused = upload_photo(client, payload=buffer.getvalue())
    assert refused.status_code == 400 and "kein Bild" in refused.get_json()["error"]
    assert query("SELECT * FROM ebay_photos") == [] and not list(photo_dir.glob("*"))


def test_a_file_over_the_limit_is_refused(client, photo_dir, monkeypatch):
    monkeypatch.setattr(ophir_cards.ebay_photos, "UPLOAD_LIMIT", len(photo_bytes()) - 1)
    refused = upload_photo(client)
    assert refused.status_code == 400 and "größer als" in refused.get_json()["error"]
    assert query("SELECT * FROM ebay_photos") == [] and not photo_dir.exists()


def test_a_listing_makes_the_server_fetch_from_ebay_only(client, configured, photo_dir):
    """The addresses come from the listing, and whoever wrote it chose them."""
    connect()
    own_listing("111", variant_id=EMBER8, title="Ember")
    configured.item_pictures = [
        "http://i.ebayimg.com/a/s-l500.jpg", "https://i.ebayimg.com.example.test/a.jpg", "https://ebayimg.com@192.0.2.1/a.jpg", "https://192.0.2.1/a.jpg?x=.ebayimg.com", "https://192.0.2.1#.ebayimg.com",
        "https://notebayimg.com/a.jpg", "file:///etc/passwd", "http://127.0.0.1/a.jpg", "//i.ebayimg.com/a.jpg"]
    configured.picture_files = dict.fromkeys(configured.item_pictures, photo_bytes())
    assert client.post("/api/ebay/listings/111/photos/import").get_json() == {"found": 0, "added": 0, "errors": [], "photos": []}
    assert not [url for method, url, _ in configured.calls if method == "GET"]
