"""eBay: a connected seller account and its listings, listing drafts made from cards, and other
people's eBay listings followed as a card's price.

Everything goes through eBay's official APIs, which need an application registered in eBay's
developer program (client id, client secret and the "RuName" that names the address eBay sends a
user back to). An admin enters those once (Admin -> eBay) or the container gets them as
EBAY_CLIENT_ID / EBAY_CLIENT_SECRET / EBAY_RU_NAME.

* Connecting: the user signs in at eBay and allows Ophir Cards access (OAuth authorization code).
  The refresh token is kept per user in ebay_accounts; access tokens live two hours and are
  renewed on demand.
* Own listings: the Trading API's GetMyeBaySelling lists active, sold and unsold listings. The
  background job (ebay_sync.py) asks every LISTING_SYNC_MINUTES; "Jetzt abgleichen" asks at once.
* Drafts: made from cards (a sheet, the collection's selection) with the user's preset
  ("Angebotsvorlage"). They stay in Ophir Cards until the user publishes one; publishing uploads
  the card image (Media API, upload_picture) and lists it (AddFixedPriceItem) with the seller's
  business policies. eBay's own API cannot create drafts in Seller Hub.
* Tracked listings: any listing URL entered in a card's price tab is read through the Browse API
  with an application token (no user account needed). The active ones' median and lowest price
  are stored as the card's "ebay" provider price, change-only like every other price feed, so the
  totals, the price history and the price tab pick them up without knowing about eBay.
"""

import base64
import hashlib
import html
import io
import json
import os
import re
import secrets
import statistics
import time
import uuid
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode
from xml.sax.saxutils import escape as xml_escape

import requests
from flask import g, jsonify, redirect, request, session, url_for

import sheet_render
from secret_files import secret

from . import search
from .config import jload, now_iso, read_amount
from .web import admin_required, app, db, login_required, user_id
from .prices import latest_price_sql
from .images import card_image
from .ebay_photos import card_photos, listing_pictures


PRICE_PROVIDER = "ebay"
CONFIG_KEY = "ebay_config"
APP_TOKEN_KEY = "ebay_app_token"
DELETION_TOKEN_KEY = "ebay_deletion_token"
# eBay's notification keys by environment and id. They do not change, so each is fetched once and
# kept in app_settings under this prefix; PUBLIC_KEYS saves the process reading it again.
PUBLIC_KEY_PREFIX = "ebay_public_key:"
PUBLIC_KEYS = {}
# A key id is a UUID; it goes into the URL of eBay's public-key endpoint, so nothing else may.
KEY_ID = re.compile(r"[A-Za-z0-9_-]{1,100}")
# When this process last asked eBay for a key. Anyone can post notices with made-up key ids, and
# each would otherwise cost a request to eBay. eBay itself uses very few keys, so a handful of
# lookups a minute is plenty; a notice turned away because of this is sent again by eBay.
KEY_LOOKUPS = []
KEY_LOOKUPS_PER_MINUTE = 10
PRESET_SETTING = "ebayPreset"
CONFIG_DEFAULTS = {"client_id": "", "client_secret": "", "ru_name": "", "environment": "production", "marketplace": "EBAY_DE"}
ENVIRONMENTS = {
    "production": {"auth": "https://auth.ebay.com/oauth2/authorize", "api": "https://api.ebay.com", "apiz": "https://apiz.ebay.com",
                   "apim": "https://apim.ebay.com"},
    "sandbox": {"auth": "https://auth.sandbox.ebay.com/oauth2/authorize", "api": "https://api.sandbox.ebay.com", "apiz": "https://apiz.sandbox.ebay.com",
                "apim": "https://apim.sandbox.ebay.com"},
}
MARKETPLACES = {
    "EBAY_DE": {"label": "eBay.de", "site_id": 77, "site": "Germany", "currency": "EUR", "country": "DE", "domain": "www.ebay.de", "language": "de_DE"},
    "EBAY_AT": {"label": "eBay.at", "site_id": 16, "site": "Austria", "currency": "EUR", "country": "AT", "domain": "www.ebay.at", "language": "de_AT"},
    "EBAY_FR": {"label": "eBay.fr", "site_id": 71, "site": "France", "currency": "EUR", "country": "FR", "domain": "www.ebay.fr", "language": "fr_FR"},
    "EBAY_IT": {"label": "eBay.it", "site_id": 101, "site": "Italy", "currency": "EUR", "country": "IT", "domain": "www.ebay.it", "language": "it_IT"},
    "EBAY_ES": {"label": "eBay.es", "site_id": 186, "site": "Spain", "currency": "EUR", "country": "ES", "domain": "www.ebay.es", "language": "es_ES"},
    "EBAY_GB": {"label": "eBay.co.uk", "site_id": 3, "site": "UK", "currency": "GBP", "country": "GB", "domain": "www.ebay.co.uk", "language": "en_GB"},
    "EBAY_US": {"label": "eBay.com", "site_id": 0, "site": "US", "currency": "USD", "country": "US", "domain": "www.ebay.com", "language": "en_US"},
}
# Views and impressions (the traffic report) need sell.analytics.readonly. Accounts connected
# before it was asked for keep their scopes (LEGACY_SCOPES): a token cannot be renewed for more
# than was granted, so the statistics take a new connection.
LEGACY_SCOPES = (
    "https://api.ebay.com/oauth/api_scope",
    "https://api.ebay.com/oauth/api_scope/sell.inventory",
    "https://api.ebay.com/oauth/api_scope/sell.account.readonly",
    "https://api.ebay.com/oauth/api_scope/commerce.identity.readonly",
)
ANALYTICS_SCOPE = "https://api.ebay.com/oauth/api_scope/sell.analytics.readonly"
USER_SCOPES = (*LEGACY_SCOPES, ANALYTICS_SCOPE)
APP_SCOPE = "https://api.ebay.com/oauth/api_scope"
TRADING_COMPATIBILITY_LEVEL = "1349"
TRADING_NS = "urn:ebay:apis:eBLBaseComponents"
# Trading cards in eBay's "CCG Individual Cards" category are described by the card's condition
# (ConditionID 4000, "ungraded") plus this descriptor (name 40001).
CARD_CONDITION_DESCRIPTOR = "40001"
CARD_CONDITIONS = {
    "400010": "Near Mint oder besser", "400011": "Leicht bespielt (Excellent)",
    "400012": "Mäßig bespielt (Very Good)", "400013": "Stark bespielt (Poor)",
}
COLLECTION_CONDITIONS = {
    "Mint": "400010", "Near Mint": "400010", "Excellent": "400011", "Light Played": "400011",
    "Good": "400012", "Played": "400012", "Poor": "400013",
}
UNGRADED_CONDITION_ID = "4000"
LANGUAGE_NAMES = {
    "EN": "Englisch", "DE": "Deutsch", "JP": "Japanisch", "JA": "Japanisch", "FR": "Französisch", "IT": "Italienisch",
    "ES": "Spanisch", "PT": "Portugiesisch", "KO": "Koreanisch", "ZH": "Chinesisch", "CN": "Chinesisch",
}
# The preset: what a draft is made of. Shipping, payment and where the cards are sent from are the
# seller's and hold for every game; everything else -- above all the item specifics, which name a
# game's manufacturer and its foil -- is kept per game.
PRESET_DEFAULTS = {
    "category_id": "183454",
    "condition": "collection",
    "title_template": "{name} {set_code} {number} {finish} {language} {game}",
    "description_template": "<h2>{name}</h2>\n<p>{set_name} ({set_code}) · Nr. {number}<br>\nSeltenheit: {rarity} · Sprache: {language_name}</p>\n<p>Zustand: {condition}</p>\n<p>Versand gut geschützt in Sleeve und Toploader.</p>",
    "aspects": "Spiel: {game}\nEdition: {set_name}\nKartenname: {name}\nCharacter: {character}\nSeltenheit: {rarity}\nHersteller: {manufacturer}\n"
               "Besonderheiten: {features}\nOberflächeneffekt: {surface}\nSprache: {language_name}\nHerstellungsjahr: {year}\nKartenzustand: {condition}\nBewertet: {graded}",
    "game_label": "", "manufacturer": "", "surface_foil": "Foil", "surface_normal": "Normal",
    "price_factor": 100, "price_min": 1.0, "price_rounding": "none", "price_fallback": None,
    "quantity": "one", "best_offer": False,
    "fulfillment_policy_id": "", "payment_policy_id": "", "return_policy_id": "",
    "postal_code": "", "location": "",
    # Shipping and returns: through the seller's business policies, or -- for accounts without
    # them, as private sellers usually are -- written into every listing ("direct").
    # shipping_paid_by "Seller" is free shipping: the costs below are then not charged.
    "shipping_mode": "direct", "shipping_paid_by": "Buyer", "shipping_service": "", "shipping_cost": 0.0, "shipping_additional_cost": 0.0,
    "dispatch_days": 2, "returns_accepted": False, "returns_days": 30, "return_shipping_paid_by": "Buyer",
}
SHARED_PRESET_KEYS = ("fulfillment_policy_id", "payment_policy_id", "return_policy_id", "postal_code", "location", "best_offer",
                      "shipping_mode", "shipping_paid_by", "shipping_service", "shipping_cost", "shipping_additional_cost", "dispatch_days",
                      "returns_accepted", "returns_days", "return_shipping_paid_by")
SHIPPING_MODES = ("direct", "policies")
DISPATCH_DAYS = (0, 1, 2, 3, 4, 5, 10)
RETURN_DAYS = (14, 30, 60)
GAME_PRESET_DEFAULTS = {
    "lorcana": {"game_label": "Disney Lorcana", "manufacturer": "Ravensburger"},
    "one-piece": {"game_label": "One Piece Card Game", "manufacturer": "Bandai"},
    "hololive": {"game_label": "hololive OFFICIAL CARD GAME", "manufacturer": "Bushiroad"},
    "vcard": {"game_label": "VCard", "manufacturer": "Gamer Supps", "surface_foil": "Holo"},
}
HTML_TAG = re.compile(r"</?[a-zA-Z][a-zA-Z0-9]*(?:\s[^<>]*)?/?>")
PRICE_ROUNDINGS = ("none", "up99", "up49")
TITLE_LIMIT = 80
FIRST_EDITION = re.compile(r"\b1st\s+Edition\b", re.I)
DESCRIPTION_LIMIT = 4000
DRAFT_BATCH_LIMIT = 400
TRACKED_PER_CARD = 20
# How often the background job looks at what changed.
TRACKED_REFRESH_HOURS = 6
LISTING_SYNC_MINUTES = 30
SYNC_PAGES = 10
ITEM_URL = re.compile(r"(?:/itm/(?:[^/?#]+/)?|[?&](?:item|itm|itemId)=)(\d{9,15})(?:\D|$)", re.I)
PLAIN_ITEM_ID = re.compile(r"^\s*(\d{9,15})\s*$")
VARIATION_ID = re.compile(r"[?&]var=(\d{6,20})(?:\D|$)")


class EbayError(Exception):
    """Something eBay or the setup refused; the message is shown to the user as it is."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


class AlreadyListed(EbayError):
    """eBay already has a listing made with the same <UUID> (error 488); `item_id` is that listing."""

    def __init__(self, message, item_id):
        super().__init__(message, 502)
        self.item_id = item_id


def http(method, url, **kwargs):
    """Every request to eBay goes through here (the tests replace it)."""
    return requests.request(method, url, timeout=kwargs.pop("timeout", 30), **kwargs)


def utc(text):
    try:
        value = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def later(seconds):
    return (datetime.now(timezone.utc) + timedelta(seconds=int(seconds or 0))).replace(microsecond=0).isoformat()


def is_past(text, margin_seconds=0):
    moment = utc(text)
    return moment is None or moment <= datetime.now(timezone.utc) + timedelta(seconds=margin_seconds)


# ---- Configuration ------------------------------------------------------------------------------

def ebay_config(connection):
    """The application's keys: from the environment when EBAY_CLIENT_ID is set (then read-only in
    the admin UI), else from app_settings."""
    if os.environ.get("EBAY_CLIENT_ID"):
        config = {
            "client_id": os.environ.get("EBAY_CLIENT_ID", ""), "client_secret": secret("EBAY_CLIENT_SECRET"),
            "ru_name": os.environ.get("EBAY_RU_NAME", ""), "environment": os.environ.get("EBAY_ENVIRONMENT", "production"),
            "marketplace": os.environ.get("EBAY_MARKETPLACE", "EBAY_DE"), "source": "environment",
        }
    else:
        row = connection.execute("SELECT value FROM app_settings WHERE key=?", (CONFIG_KEY,)).fetchone()
        config = {**CONFIG_DEFAULTS, **(jload(row[0], {}) if row else {}), "source": "database"}
    if config["environment"] not in ENVIRONMENTS:
        config["environment"] = "production"
    if config["marketplace"] not in MARKETPLACES:
        config["marketplace"] = "EBAY_DE"
    return config


def is_configured(config):
    return bool(config["client_id"] and config["client_secret"])


def hosts(config):
    return ENVIRONMENTS[config["environment"]]


def marketplace(config):
    return MARKETPLACES[config["marketplace"]]


def require_config(connection, for_users=False):
    config = ebay_config(connection)
    if not is_configured(config) or (for_users and not config["ru_name"]):
        raise EbayError("Die eBay-Anbindung ist auf diesem Server nicht eingerichtet. Ein Admin trägt die Schlüssel der eBay-Anwendung unter Admin → eBay ein.", 409)
    return config


# ---- Tokens -------------------------------------------------------------------------------------

def token_request(config, form):
    credentials = base64.b64encode(f'{config["client_id"]}:{config["client_secret"]}'.encode()).decode()
    try:
        response = http("POST", f'{hosts(config)["api"]}/identity/v1/oauth2/token', data=form,
                        headers={"Content-Type": "application/x-www-form-urlencoded", "Authorization": f"Basic {credentials}"})
    except requests.RequestException as error:
        raise EbayError(f"eBay ist nicht erreichbar ({error.__class__.__name__}).", 502)
    payload = response_json(response)
    if response.status_code != 200 or "access_token" not in payload:
        raise EbayError(f'eBay hat die Anmeldung abgelehnt: {payload.get("error_description") or payload.get("error") or response.status_code}', 502)
    return payload


def app_token(connection):
    """An application token (client credentials) for reading public listings; cached until shortly
    before it runs out."""
    config = require_config(connection)
    row = connection.execute("SELECT value FROM app_settings WHERE key=?", (APP_TOKEN_KEY,)).fetchone()
    cached = jload(row[0], {}) if row else {}
    if cached.get("token") and cached.get("environment") == config["environment"] and cached.get("client_id") == config["client_id"] and not is_past(cached.get("expires_at"), 120):
        return cached["token"]
    payload = token_request(config, {"grant_type": "client_credentials", "scope": APP_SCOPE})
    connection.execute(
        "INSERT INTO app_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (APP_TOKEN_KEY, json.dumps({"token": payload["access_token"], "expires_at": later(payload.get("expires_in", 7200)),
                                    "environment": config["environment"], "client_id": config["client_id"]})),
    )
    connection.commit()
    return payload["access_token"]


def account(connection, uid):
    return connection.execute("SELECT * FROM ebay_accounts WHERE user_id=?", (uid,)).fetchone()


def granted_scopes(row):
    return row["scopes"] or " ".join(LEGACY_SCOPES)


def user_token(connection, uid):
    """The user's access token, renewed with the refresh token when it has run out."""
    config = require_config(connection, for_users=True)
    row = account(connection, uid)
    if not row or not row["refresh_token"]:
        raise EbayError("Es ist kein eBay-Konto verbunden. Verbinde es unter Einstellungen → eBay.", 409)
    if row["access_token"] and not is_past(row["access_expires_at"], 120):
        return row["access_token"]
    if is_past(row["refresh_expires_at"]):
        raise EbayError("Die Verbindung zu eBay ist abgelaufen. Bitte unter Einstellungen → eBay neu verbinden.", 409)
    try:
        payload = token_request(config, {"grant_type": "refresh_token", "refresh_token": row["refresh_token"], "scope": granted_scopes(row)})
    except EbayError as error:
        connection.execute("UPDATE ebay_accounts SET last_error=? WHERE user_id=?", (str(error), uid))
        connection.commit()
        raise
    connection.execute(
        "UPDATE ebay_accounts SET access_token=?,access_expires_at=?,last_error='' WHERE user_id=?",
        (payload["access_token"], later(payload.get("expires_in", 7200)), uid),
    )
    connection.commit()
    return payload["access_token"]


def response_json(response):
    try:
        payload = response.json()
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def rest_error(payload, fallback):
    errors = payload.get("errors") or []
    if errors and isinstance(errors, list):
        return "; ".join(str(error.get("longMessage") or error.get("message") or error.get("errorId")) for error in errors[:3])
    return payload.get("error_description") or fallback


def rest_get(connection, url, token, config, params=None):
    try:
        response = http("GET", url, params=params, headers={
            "Authorization": f"Bearer {token}", "Accept": "application/json",
            "X-EBAY-C-MARKETPLACE-ID": config["marketplace"], "Accept-Language": marketplace(config)["language"].replace("_", "-"),
        })
    except requests.RequestException as error:
        raise EbayError(f"eBay ist nicht erreichbar ({error.__class__.__name__}).", 502)
    return response, response_json(response)


# ---- Trading API (XML) --------------------------------------------------------------------------

def strip_namespaces(root):
    for element in root.iter():
        element.tag = element.tag.rsplit("}", 1)[-1]
    return root


def text(element, path, default=""):
    found = element.find(path) if element is not None else None
    return found.text.strip() if found is not None and found.text else default


def number(element, path):
    try:
        return float(text(element, path))
    except ValueError:
        return None


def trading_call(connection, uid, call, body):
    """One Trading API call with the user's OAuth token. Returns the answer's root element (without
    namespaces) and its warnings; eBay's errors become an EbayError."""
    config = require_config(connection, for_users=True)
    token = user_token(connection, uid)
    headers = {
        "X-EBAY-API-COMPATIBILITY-LEVEL": TRADING_COMPATIBILITY_LEVEL, "X-EBAY-API-CALL-NAME": call,
        "X-EBAY-API-SITEID": str(marketplace(config)["site_id"]), "X-EBAY-API-IAF-TOKEN": token,
    }
    document = (f'<?xml version="1.0" encoding="utf-8"?><{call}Request xmlns="{TRADING_NS}">'
                f'<ErrorLanguage>{marketplace(config)["language"]}</ErrorLanguage><WarningLevel>High</WarningLevel>{body}</{call}Request>')
    url = f'{hosts(config)["api"]}/ws/api.dll'
    try:
        response = http("POST", url, headers={**headers, "Content-Type": "text/xml;charset=utf-8"}, data=document.encode("utf-8"))
    except requests.RequestException as error:
        raise EbayError(f"eBay ist nicht erreichbar ({error.__class__.__name__}).", 502)
    try:
        root = strip_namespaces(ET.fromstring(response.content))
    except ET.ParseError:
        raise EbayError(f"eBay hat unverständlich geantwortet (HTTP {response.status_code}).", 502)
    errors, warnings = [], []
    for error in root.findall("Errors"):
        message = text(error, "LongMessage") or text(error, "ShortMessage") or text(error, "ErrorCode")
        (warnings if text(error, "SeverityCode") == "Warning" else errors).append(message)
    duplicate = next((error for error in root.findall("Errors") if text(error, "ErrorCode") == "488"), None)
    if duplicate is not None:
        named = re.search(r"item ID\s*=\s*(\d{9,})", text(duplicate, "LongMessage"), re.I)
        parameters = (text(parameter, "Value") for parameter in duplicate.findall("ErrorParameters"))
        item_id = named.group(1) if named else next((value for value in parameters if re.fullmatch(r"\d{9,}", value)), "")
        if item_id:
            raise AlreadyListed("eBay: " + "; ".join(dict.fromkeys(errors)), item_id)
    if text(root, "Ack") == "Failure" or errors:
        raise EbayError("eBay: " + ("; ".join(dict.fromkeys(errors)) or "Anfrage abgelehnt."), 502)
    # An error page may parse as XML, too; only what eBay acknowledged was carried out.
    if response.status_code != 200 or not text(root, "Ack"):
        raise EbayError(f"eBay hat unverständlich geantwortet (HTTP {response.status_code}).", 502)
    return root, warnings


# ---- Connecting an account ----------------------------------------------------------------------

def status_payload(connection, uid):
    config = ebay_config(connection)
    row = account(connection, uid)
    connected = bool(row and row["refresh_token"] and not is_past(row["refresh_expires_at"]))
    return {
        "configured": is_configured(config) and bool(config["ru_name"]), "can_track": is_configured(config),
        "marketplace": config["marketplace"], "marketplace_label": marketplace(config)["label"], "currency": marketplace(config)["currency"],
        "environment": config["environment"], "connected": connected, "username": row["username"] if row else "",
        "expired": bool(row and row["refresh_token"] and not connected),
        "listings_synced_at": row["listings_synced_at"] if row else None, "last_error": row["last_error"] if row else "",
        "refresh_expires_at": row["refresh_expires_at"] if row else None, "conditions": CARD_CONDITIONS,
        # Connected before views could be read: reconnecting grants the traffic report.
        "stats_need_reconnect": connected and ANALYTICS_SCOPE not in granted_scopes(row).split(),
    }


@app.get("/api/ebay/status")
@login_required
def ebay_status():
    return jsonify(status_payload(db(), user_id()))


@app.get("/ebay/connect")
@login_required
def ebay_connect():
    try:
        config = require_config(db(), for_users=True)
    except EbayError:
        return redirect(url_for("index", ebay="not_configured"))
    state = secrets.token_urlsafe(24)
    session["ebay_oauth_state"] = state
    query = urlencode({"client_id": config["client_id"], "response_type": "code", "redirect_uri": config["ru_name"],
                       "scope": " ".join(USER_SCOPES), "state": state, "prompt": "login"})
    return redirect(f'{hosts(config)["auth"]}?{query}')


@app.get("/ebay/callback")
@login_required
def ebay_callback():
    """Where eBay sends the user back to (the RuName's "accept" and "decline" URL)."""
    expected = session.pop("ebay_oauth_state", None)
    if request.args.get("error") or not request.args.get("code"):
        return redirect(url_for("index", ebay="denied"))
    if not expected or not secrets.compare_digest(expected, request.args.get("state", "")):
        return redirect(url_for("index", ebay="state"))
    try:
        config = require_config(db(), for_users=True)
        payload = token_request(config, {"grant_type": "authorization_code", "code": request.args["code"], "redirect_uri": config["ru_name"]})
        username = ""
        try:
            response, identity = rest_get(db(), f'{hosts(config)["apiz"]}/commerce/identity/v1/user/', payload["access_token"], config)
            username = str(identity.get("username") or "") if response.status_code == 200 else ""
        except EbayError:
            pass
    except EbayError as error:
        app.logger.warning("eBay connection failed: %s", error)
        return redirect(url_for("index", ebay="failed"))
    stamp = now_iso()
    db().execute(
        """INSERT INTO ebay_accounts(user_id,username,access_token,access_expires_at,refresh_token,refresh_expires_at,environment,connected_at,last_error,scopes)
           VALUES(?,?,?,?,?,?,?,?,'',?) ON CONFLICT(user_id) DO UPDATE SET username=excluded.username,access_token=excluded.access_token,
           access_expires_at=excluded.access_expires_at,refresh_token=excluded.refresh_token,refresh_expires_at=excluded.refresh_expires_at,
           environment=excluded.environment,connected_at=excluded.connected_at,last_error='',scopes=excluded.scopes""",
        (user_id(), username, payload["access_token"], later(payload.get("expires_in", 7200)), payload.get("refresh_token", ""),
         later(payload.get("refresh_token_expires_in", 47304000)), config["environment"], stamp, " ".join(USER_SCOPES)),
    )
    db().commit()
    return redirect(url_for("index", ebay="connected"))


@app.post("/api/ebay/disconnect")
@login_required
def ebay_disconnect():
    """Forgets the tokens. The listings and sales seen so far stay, as history."""
    db().execute("DELETE FROM ebay_accounts WHERE user_id=?", (user_id(),))
    db().commit()
    return jsonify({"disconnected": True})


@app.errorhandler(EbayError)
def ebay_error(error):
    return jsonify({"error": str(error)}), error.status


# ---- Admin: the application's keys --------------------------------------------------------------

@app.get("/api/admin/ebay")
@admin_required
def admin_get_ebay():
    config = ebay_config(db())
    return jsonify({
        **{key: value for key, value in config.items() if key != "client_secret"}, "client_secret_set": bool(config["client_secret"]),
        "callback_url": url_for("ebay_callback", _external=True), "deletion_endpoint": deletion_endpoint(),
        "deletion_token": deletion_token(db()), "marketplaces": {key: value["label"] for key, value in MARKETPLACES.items()},
    })


@app.post("/api/admin/ebay")
@admin_required
def admin_save_ebay():
    if ebay_config(db())["source"] == "environment":
        return jsonify({"error": "Die eBay-Anwendung wird über Umgebungsvariablen (EBAY_CLIENT_ID …) eingerichtet und kann hier nicht bearbeitet werden."}), 400
    payload = request.get_json(force=True) or {}
    row = db().execute("SELECT value FROM app_settings WHERE key=?", (CONFIG_KEY,)).fetchone()
    config = {**CONFIG_DEFAULTS, **(jload(row[0], {}) if row else {})}
    for key in ("client_id", "ru_name"):
        if key in payload:
            config[key] = str(payload[key] or "").strip()
    if payload.get("environment") in ENVIRONMENTS:
        config["environment"] = payload["environment"]
    if payload.get("marketplace") in MARKETPLACES:
        config["marketplace"] = payload["marketplace"]
    # Blank means "keep the stored secret" -- the form never receives it (as with the SSO secret).
    if payload.get("client_secret"):
        config["client_secret"] = str(payload["client_secret"]).strip()
    db().execute("INSERT INTO app_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (CONFIG_KEY, json.dumps(config)))
    db().execute("DELETE FROM app_settings WHERE key=?", (APP_TOKEN_KEY,))
    db().commit()
    return jsonify({"saved": True})


# ---- Marketplace account deletion ---------------------------------------------------------------
# eBay only hands out production keys to applications that listen for "this eBay account was
# deleted": the developer portal registers an endpoint URL and a verification token, checks the
# endpoint once with a challenge, and from then on posts every deleted account on all of eBay --
# thousands a day. Each is verified against eBay's signature before the username is looked at:
# answering an unknown name differently from a known one would let anyone probe which eBay
# accounts Ophir Cards knows. Only those naming an account Ophir Cards knows (a connected seller,
# a buyer in the sales) are acted on; the rest are just acknowledged.

def deletion_token(connection):
    """The verification token entered in the developer portal: EBAY_VERIFICATION_TOKEN (or
    EBAY_VERIFICATION_TOKEN_FILE), else one
    made up once (64 characters of the alphabet eBay allows)."""
    token = secret("EBAY_VERIFICATION_TOKEN")
    if token:
        return token
    row = connection.execute("SELECT value FROM app_settings WHERE key=?", (DELETION_TOKEN_KEY,)).fetchone()
    if row:
        return row[0]
    token = secrets.token_urlsafe(48)
    connection.execute("INSERT INTO app_settings(key,value) VALUES(?,?)", (DELETION_TOKEN_KEY, token))
    connection.commit()
    return token


def deletion_endpoint():
    """The URL as registered at eBay -- it is part of the challenge's hash. Behind a proxy that
    rewrites the host, EBAY_DELETION_ENDPOINT names it."""
    return os.environ.get("EBAY_DELETION_ENDPOINT") or url_for("ebay_account_deletion", _external=True)


def public_key(connection, kid):
    from cryptography.hazmat.primitives import serialization
    if not isinstance(kid, str) or not KEY_ID.fullmatch(kid):
        raise EbayError("Die Benachrichtigung nennt keine gültige Schlüssel-ID.")
    config = require_config(connection)
    name = f'{PUBLIC_KEY_PREFIX}{config["environment"]}:{kid}'
    if name not in PUBLIC_KEYS:
        stored = connection.execute("SELECT value FROM app_settings WHERE key=?", (name,)).fetchone()
        if stored:
            PUBLIC_KEYS[name] = stored[0]
    if name not in PUBLIC_KEYS:
        now = time.monotonic()
        KEY_LOOKUPS[:] = [at for at in KEY_LOOKUPS if now - at < 60]
        if len(KEY_LOOKUPS) >= KEY_LOOKUPS_PER_MINUTE:
            raise EbayError("Zu viele unbekannte Schlüssel-IDs in kurzer Zeit.")
        KEY_LOOKUPS.append(now)
        response, payload = rest_get(connection, f'{hosts(config)["api"]}/commerce/notification/v1/public_key/{kid}', app_token(connection), config)
        if response.status_code != 200 or not payload.get("key"):
            raise EbayError(rest_error(payload, "eBay hat den Schlüssel der Benachrichtigung nicht geliefert."), 502)
        body = re.sub(r"-----(BEGIN|END) PUBLIC KEY-----|\s", "", payload["key"])
        key = "-----BEGIN PUBLIC KEY-----\n" + "\n".join(body[i:i + 64] for i in range(0, len(body), 64)) + "\n-----END PUBLIC KEY-----\n"
        serialization.load_pem_public_key(key.encode())  # ValueError: a broken answer is not kept
        connection.execute("INSERT INTO app_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (name, key))
        connection.commit()
        PUBLIC_KEYS[name] = key
    return PUBLIC_KEYS[name]


def signed_by_ebay(connection, body, header):
    """X-EBAY-SIGNATURE is base64 JSON naming the key (kid) and an ECDSA/SHA1 signature of the body."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    try:
        signature = json.loads(base64.b64decode(header or ""))
        key = serialization.load_pem_public_key(public_key(connection, signature["kid"]).encode())
        key.verify(base64.b64decode(signature["signature"]), body, ec.ECDSA(hashes.SHA1()))
        return True
    except (InvalidSignature, ValueError, KeyError, TypeError, RecursionError, EbayError) as error:
        app.logger.warning("eBay account deletion notice not verified: %s", error or type(error).__name__)
        return False


@app.route("/ebay/account-deletion", methods=["GET", "POST"])
def ebay_account_deletion():
    """Open to eBay without a login. GET is the portal's challenge, POST a deleted account."""
    connection = db()
    if request.method == "GET":
        challenge = request.args.get("challenge_code", "")
        if not challenge:
            return jsonify({"error": "challenge_code fehlt"}), 400
        digest = hashlib.sha256((challenge + deletion_token(connection) + deletion_endpoint()).encode()).hexdigest()
        return jsonify({"challengeResponse": digest})
    if not signed_by_ebay(connection, request.get_data(), request.headers.get("X-EBAY-SIGNATURE")):
        return "", 412
    data = request.get_json(silent=True)
    for part in ("notification", "data"):
        data = data.get(part) if isinstance(data, dict) else None
    username = str(data.get("username") or "") if isinstance(data, dict) else ""
    known = username and (
        connection.execute("SELECT 1 FROM ebay_accounts WHERE username=?", (username,)).fetchone()
        or connection.execute("SELECT 1 FROM ebay_sales WHERE buyer=? LIMIT 1", (username,)).fetchone())
    if not known:
        return "", 204
    connection.execute("DELETE FROM ebay_accounts WHERE username=?", (username,))
    connection.execute("UPDATE deals SET partner='' WHERE partner=? AND id IN (SELECT deal_id FROM ebay_sales WHERE buyer=?)", (username, username))
    connection.execute("UPDATE ebay_sales SET buyer='' WHERE buyer=?", (username,))
    connection.commit()
    app.logger.info("eBay account deletion: removed what Ophir Cards stored about an eBay account")
    return "", 204


# ---- The listing preset -------------------------------------------------------------------------

def preset_defaults(game_id, game_name=""):
    return {**PRESET_DEFAULTS, "game_label": game_name, **GAME_PRESET_DEFAULTS.get(game_id, {})}


def clean_preset(raw, defaults):
    raw = raw if isinstance(raw, dict) else {}
    preset = dict(defaults)
    for key in ("title_template", "description_template", "aspects", "fulfillment_policy_id", "payment_policy_id",
                "return_policy_id", "postal_code", "location", "game_label", "manufacturer", "surface_foil", "surface_normal"):
        if key in raw:
            preset[key] = str(raw[key] or "").strip()[:DESCRIPTION_LIMIT]
    if re.fullmatch(r"\d{1,10}", str(raw.get("category_id", "")).strip()):
        preset["category_id"] = str(raw["category_id"]).strip()
    if raw.get("condition") in ("collection", *CARD_CONDITIONS):
        preset["condition"] = raw["condition"]
    if raw.get("price_rounding") in PRICE_ROUNDINGS:
        preset["price_rounding"] = raw["price_rounding"]
    if raw.get("quantity") in ("one", "owned"):
        preset["quantity"] = raw["quantity"]
    preset["best_offer"] = bool(raw.get("best_offer", preset["best_offer"]))
    if raw.get("shipping_mode") in SHIPPING_MODES:
        preset["shipping_mode"] = raw["shipping_mode"]
    elif all(raw.get(key) for key in ("fulfillment_policy_id", "payment_policy_id", "return_policy_id")):
        preset["shipping_mode"] = "policies"    # saved before there was a choice
    if re.fullmatch(r"[A-Za-z0-9_]{2,60}", str(raw.get("shipping_service", "")).strip()):
        preset["shipping_service"] = str(raw["shipping_service"]).strip()
    elif "shipping_service" in raw:
        preset["shipping_service"] = ""
    for key in ("shipping_cost", "shipping_additional_cost"):
        try:
            preset[key] = min(1000.0, max(0.0, read_amount(raw.get(key, preset[key]) or 0)))
        except ValueError:
            pass
    for key, allowed in (("dispatch_days", DISPATCH_DAYS), ("returns_days", RETURN_DAYS)):
        try:
            if int(raw.get(key, preset[key])) in allowed:
                preset[key] = int(raw.get(key, preset[key]))
        except (TypeError, ValueError):
            pass
    preset["returns_accepted"] = bool(raw.get("returns_accepted", preset["returns_accepted"]))
    if raw.get("shipping_paid_by") in ("Buyer", "Seller"):
        preset["shipping_paid_by"] = raw["shipping_paid_by"]
    if raw.get("return_shipping_paid_by") in ("Buyer", "Seller"):
        preset["return_shipping_paid_by"] = raw["return_shipping_paid_by"]
    for key, low, high in (("price_factor", 1, 1000), ("price_min", 0, 100000)):
        try:
            preset[key] = min(high, max(low, read_amount(raw.get(key, preset[key]))))
        except ValueError:
            pass
    try:
        fallback = raw.get("price_fallback", preset["price_fallback"])
        preset["price_fallback"] = read_amount(fallback) if fallback not in (None, "") else None
    except ValueError:
        preset["price_fallback"] = None
    for key in ("title_template", "game_label"):
        if not preset[key]:
            preset[key] = defaults[key]
    return preset


def stored_presets(connection, uid):
    """{"shared": {...}, "games": {game_id: {...}}}. The first version kept one flat preset for all
    games; it stands for the shared part and for every game until a game gets its own."""
    row = connection.execute("SELECT value FROM user_settings WHERE user_id=? AND key=?", (uid, PRESET_SETTING)).fetchone()
    stored = jload(row[0], {}) if row else {}
    stored = stored if isinstance(stored, dict) else {}
    if stored and "games" not in stored and "shared" not in stored:
        return {"shared": stored, "games": {}, "legacy": stored}
    return {"shared": stored.get("shared") or {}, "games": stored.get("games") or {}}


def game_name(connection, game_id):
    row = connection.execute("SELECT name FROM games WHERE id=?", (game_id,)).fetchone()
    return row[0] if row else None


def load_preset(connection, uid, game_id):
    stored = stored_presets(connection, uid)
    own = stored["games"].get(game_id) or stored.get("legacy") or {}
    shared = {key: stored["shared"][key] for key in SHARED_PRESET_KEYS if key in stored["shared"]}
    return clean_preset({**own, **shared}, preset_defaults(game_id, game_name(connection, game_id) or ""))


@app.route("/api/ebay/preset", methods=["GET", "PUT"])
@login_required
def ebay_preset():
    payload = request.get_json(force=True) if request.method == "PUT" else request.args
    game_id = (payload or {}).get("game_id")
    name = game_name(db(), game_id)
    if name is None:
        return jsonify({"error": "Spiel nicht gefunden."}), 404
    defaults = preset_defaults(game_id, name)
    if request.method == "PUT":
        preset = clean_preset(payload, defaults)
        stored = stored_presets(db(), user_id())
        stored.pop("legacy", None)
        stored["shared"] = {key: preset[key] for key in SHARED_PRESET_KEYS}
        stored["games"][game_id] = {key: value for key, value in preset.items() if key not in SHARED_PRESET_KEYS}
        db().execute("INSERT INTO user_settings(user_id,key,value) VALUES(?,?,?) ON CONFLICT(user_id,key) DO UPDATE SET value=excluded.value",
                     (user_id(), PRESET_SETTING, json.dumps(stored)))
        db().commit()
    return jsonify({**load_preset(db(), user_id(), game_id), "game_id": game_id, "defaults": defaults, "shared_keys": SHARED_PRESET_KEYS})


@app.get("/api/ebay/policies")
@login_required
def ebay_policies():
    """The seller's business policies (shipping, payment, returns) to pick in the preset."""
    config = require_config(db(), for_users=True)
    token = user_token(db(), user_id())
    result = {}
    for kind, path, key, id_key in (("fulfillment", "fulfillment_policy", "fulfillmentPolicies", "fulfillmentPolicyId"),
                                    ("payment", "payment_policy", "paymentPolicies", "paymentPolicyId"),
                                    ("return", "return_policy", "returnPolicies", "returnPolicyId")):
        response, payload = rest_get(db(), f'{hosts(config)["api"]}/sell/account/v1/{path}', token, config, {"marketplace_id": config["marketplace"]})
        if response.status_code != 200 and not_opted_in(payload):
            # Private sellers usually have no business policies; the preset then ships directly.
            return jsonify({"available": False, "fulfillment": [], "payment": [], "return": []})
        if response.status_code != 200:
            raise EbayError(f"Die Richtlinien konnten nicht geladen werden: {rest_error(payload, response.status_code)}", 502)
        result[kind] = [{"id": str(policy.get(id_key)), "name": policy.get("name") or str(policy.get(id_key))} for policy in payload.get(key) or []]
    return jsonify({"available": True, **result})


def not_opted_in(payload):
    """eBay's answer for an account that does not use business policies (errorId 20403)."""
    return any(str(error.get("errorId")) == "20403" or re.search(r"not (eligible|opted)", str(error.get("message") or ""), re.I)
               for error in payload.get("errors") or [])


SHIPPING_SERVICES = {}


@app.get("/api/ebay/shipping-services")
@login_required
def ebay_shipping_services():
    """The domestic shipping services of the marketplace (GeteBayDetails), once per process."""
    config = require_config(db(), for_users=True)
    if config["marketplace"] not in SHIPPING_SERVICES:
        root, _ = trading_call(db(), user_id(), "GeteBayDetails", "<DetailName>ShippingServiceDetails</DetailName>")
        services = []
        for detail in root.findall("ShippingServiceDetails"):
            if text(detail, "ValidForSellingFlow") != "true" or text(detail, "InternationalService") == "true":
                continue
            services.append({"id": text(detail, "ShippingService"), "name": text(detail, "Description") or text(detail, "ShippingService"),
                             "category": text(detail, "ShippingCategory")})
        SHIPPING_SERVICES[config["marketplace"]] = sorted(services, key=lambda service: service["name"].lower())
    return jsonify(SHIPPING_SERVICES[config["marketplace"]])


# ---- Drafts -------------------------------------------------------------------------------------

CARD_SQL = f"""SELECT v.id variant_id,v.game_id,v.finish,v.variant_code,v.is_parallel,v.attributes variant_attributes,
      i.id identity_id,i.canonical_name,p.id printing_id,p.collector_number,p.language,p.rarity,
      s.code set_code,s.name set_name,s.accent set_accent,s.release_date,g.name game_name,g.short_name game_short_name,g.accent,
      {latest_price_sql('v')} price
    FROM variants v JOIN printings p ON p.id=v.printing_id JOIN card_identities i ON i.id=p.identity_id
      JOIN sets s ON s.id=p.set_id JOIN games g ON g.id=v.game_id"""


def fill(template, values):
    """{placeholder} -> value; unknown placeholders vanish, everything else stays as written."""
    return re.sub(r"\{(\w+)\}", lambda match: str(values.get(match.group(1), "")), template)


def round_price(amount, rounding):
    if rounding == "up99":
        return int(amount) + 0.99
    if rounding == "up49":
        return int(amount) + (0.49 if round(amount - int(amount), 2) <= 0.49 else 0.99)
    return round(amount, 2)


LABEL_CURRENCY = r"(?:[€$£]|EUR|USD|GBP)"
# A whole number as written, never the tail of a longer one: "1 250 €" stays unread instead of being 250.
LABEL_AMOUNT = r"(?<![\d.,])(?<!\d )([1-9]\d{0,2}(?:\.\d{3})+(?:,\d{1,2})?|\d+(?:[.,]\d{1,2})?)(?:[.,]-+)?"
LABEL_PRICE = re.compile(rf"{LABEL_CURRENCY} *{LABEL_AMOUNT}|{LABEL_AMOUNT} *{LABEL_CURRENCY}|^(?:VH?B *)?{LABEL_AMOUNT}(?: *VH?B)?$", re.I)


def label_price(label):
    """A sheet's price label ("4,50 €", "4.50", "1.250 €", "VB 12") read as an amount, if it is one.
    The label is also the place for a note, so next to other words only a number with a currency
    counts: "PSA 10 – 250 €" is 250, "PSA 10" is no price."""
    match = LABEL_PRICE.search(str(label or "").strip())
    return read_amount(next(filter(None, match.groups()))) if match else None


def draft_price(card, preset, label=None):
    own = label_price(label)
    if own:
        return own
    if card["price"] is not None:
        return max(preset["price_min"], round_price(card["price"] * preset["price_factor"] / 100, preset["price_rounding"]))
    return preset["price_fallback"]


def card_condition(connection, uid, variant_id, preset):
    if preset["condition"] != "collection":
        return preset["condition"]
    row = connection.execute(
        "SELECT condition FROM collection_entries WHERE user_id=? AND variant_id=? AND is_graded=0 AND quantity>0 ORDER BY quantity DESC LIMIT 1",
        (uid, variant_id),
    ).fetchone()
    return COLLECTION_CONDITIONS.get(row["condition"] if row else "Near Mint", "400010")


def ungraded_copies(connection, uid, variant_id, preset):
    """How many copies a draft may offer: ungraded ones, and only those in the condition it names
    when that comes from the collection."""
    rows = connection.execute(
        "SELECT condition,quantity FROM collection_entries WHERE user_id=? AND variant_id=? AND is_graded=0 AND quantity>0", (uid, variant_id)).fetchall()
    condition = card_condition(connection, uid, variant_id, preset)
    return sum(row["quantity"] for row in rows if preset["condition"] != "collection" or COLLECTION_CONDITIONS.get(row["condition"], "400010") == condition)


def character_name(name):
    """The character a card shows: "Elsa - Snow Queen" -> "Elsa", "Ember (PL8)" -> "Ember"."""
    return re.sub(r"\s*\([^)]*\)\s*$", "", str(name).split(" - ")[0]).strip()


def card_values(card, condition, quantity, preset):
    finish = "" if card["finish"] in ("Normal", "standard", "normal") else card["finish"]
    edition = str(jload(card["variant_attributes"], {}).get("editionLabel") or "")
    foil = sheet_render.is_holo(card["finish"], card["variant_code"], card["rarity"], card["game_id"], card["is_parallel"])
    # What sets a print apart beyond its finish: so far the first print run (VCard's 1st Edition).
    features = "1st Edition" if "1st edition" in f'{card["finish"]} {edition}'.lower() else ""
    return {
        "name": card["canonical_name"], "set_name": card["set_name"], "set_code": card["set_code"], "number": card["collector_number"],
        "rarity": card["rarity"], "finish": finish, "language": card["language"], "language_name": LANGUAGE_NAMES.get(card["language"], card["language"]),
        "game": preset["game_label"] or card["game_name"], "game_short": card["game_short_name"], "condition": CARD_CONDITIONS.get(condition, ""),
        "quantity": quantity, "character": character_name(card["canonical_name"]), "manufacturer": preset["manufacturer"],
        "edition": edition, "features": features, "surface": preset["surface_foil"] if foil else preset["surface_normal"],
        "year": str(card["release_date"] or "")[:4], "graded": "Nein",
    }


def is_html(text):
    return bool(HTML_TAG.search(str(text or "")))


def description_html(text, title=""):
    """What goes to eBay: a description written in HTML as it is, plain text with its line breaks."""
    if is_html(text):
        return text
    return "<br>".join(xml_escape(line) for line in str(text or "").splitlines()) or xml_escape(title)


def build_draft(connection, uid, card, preset, quantity, label=None, sheet_id=None, currency="EUR"):
    condition = card_condition(connection, uid, card["variant_id"], preset)
    values = card_values(card, condition, quantity, preset)
    # eBay allows 80 characters; "1st Edition" spelled out pushed long names over. Brackets in a
    # card's name ("Ember (PL8)") go, their content stays: they only cost characters in a title.
    title = FIRST_EDITION.sub("1st Ed", fill(preset["title_template"], values)).replace("(", " ").replace(")", " ")
    title = re.sub(r"\s+([,.;:!?])", r"\1", re.sub(r"\s+", " ", title)).strip()[:TITLE_LIMIT].strip()
    # In an HTML description the card's own text must not turn into markup.
    template = preset["description_template"]
    escaped = {key: html.escape(str(value), quote=False) for key, value in values.items()} if is_html(template) else values
    description = fill(template, escaped).strip()[:DESCRIPTION_LIMIT]
    aspects = []
    for line in preset["aspects"].splitlines():
        name, separator, value = line.partition(":")
        value = re.sub(r"\s+", " ", fill(value, values)).strip()[:65]
        if separator and name.strip() and value:
            aspects.append([name.strip()[:65], value])
    stamp = now_iso()
    return {
        "user_id": uid, "game_id": card["game_id"], "variant_id": card["variant_id"], "sheet_id": sheet_id, "title": title,
        "description": description, "price": draft_price(card, preset, label), "currency": currency, "quantity": max(1, min(999, quantity)),
        "condition": condition, "aspects": json.dumps(aspects, ensure_ascii=False), "created_at": stamp, "updated_at": stamp,
    }


def draft_rows(connection, uid, where="", args=()):
    rows = connection.execute(
        f"""SELECT d.*,i.canonical_name,p.collector_number,p.language,p.rarity,s.code set_code,s.name set_name,v.finish,v.game_id variant_game,
              {latest_price_sql('v')} market_price,
              COALESCE((SELECT SUM(c.quantity) FROM collection_entries c WHERE c.user_id=d.user_id AND c.variant_id=d.variant_id),0) owned
            FROM ebay_drafts d LEFT JOIN variants v ON v.id=d.variant_id LEFT JOIN printings p ON p.id=v.printing_id
              LEFT JOIN card_identities i ON i.id=p.identity_id LEFT JOIN sets s ON s.id=p.set_id
            WHERE d.user_id=? {where} ORDER BY d.status='published',d.updated_at DESC,d.id DESC""", (uid, *args),
    ).fetchall()
    domain = marketplace(ebay_config(connection))["domain"]
    result = []
    for row in rows:
        item = dict(row)
        item["aspects"] = jload(item["aspects"], [])
        item["item_url"] = f'https://{domain}/itm/{item["item_id"]}' if item["item_id"] else None
        result.append(item)
    photos = card_photos(connection, uid, [item["variant_id"] for item in result])
    for item in result:
        item["photos"] = photos[item["variant_id"]]
    return result


@app.route("/api/ebay/drafts", methods=["GET", "POST"])
@login_required
def ebay_drafts():
    uid = user_id()
    if request.method == "GET":
        game_id = request.args.get("game_id")
        return jsonify({"drafts": draft_rows(db(), uid, "AND d.game_id=?" if game_id else "", (game_id,) if game_id else ())})
    payload = request.get_json(force=True) or {}
    presets = {}
    currency = marketplace(ebay_config(db()))["currency"]
    # What to make drafts of: every card of a sheet (with its count and price label), or a list of
    # cards (from the collection, with the preset's count).
    wanted = []
    if payload.get("sheet_id"):
        sheet = db().execute("SELECT * FROM trade_sheets WHERE id=? AND user_id=?", (payload["sheet_id"], uid)).fetchone()
        if not sheet:
            return jsonify({"error": "Sheet nicht gefunden."}), 404
        only = set(payload.get("variant_ids") or [])
        for entry in db().execute("SELECT variant_id,quantity,label FROM trade_sheet_cards WHERE sheet_id=?", (sheet["id"],)):
            if not only or entry["variant_id"] in only:
                wanted.append((entry["variant_id"], entry["quantity"], entry["label"], sheet["id"]))
    else:
        for variant_id in [value for value in (payload.get("variant_ids") or []) if isinstance(value, str)]:
            wanted.append((variant_id, None, None, None))
    if not wanted:
        return jsonify({"error": "Keine Karten ausgewählt."}), 400
    if len(wanted) > DRAFT_BATCH_LIMIT:
        return jsonify({"error": f"Höchstens {DRAFT_BATCH_LIMIT} Entwürfe auf einmal."}), 400
    db().execute("BEGIN IMMEDIATE")
    created, skipped, listed, graded = [], 0, 0, 0
    for variant_id, quantity, label, sheet_id in wanted:
        card = db().execute(f"{CARD_SQL} WHERE v.id=?", (variant_id,)).fetchone()
        # A card that is on sale already -- an active listing with copies left -- gets no draft.
        if card and db().execute("SELECT 1 FROM ebay_listings WHERE user_id=? AND variant_id=? AND status='active' AND quantity>quantity_sold",
                                 (uid, variant_id)).fetchone():
            listed += 1
            continue
        # A card that already has an open draft gets no second one.
        if not card or db().execute("SELECT 1 FROM ebay_drafts WHERE user_id=? AND variant_id=? AND status!='published'", (uid, variant_id)).fetchone():
            skipped += 1
            continue
        preset = presets.get(card["game_id"]) or presets.setdefault(card["game_id"], load_preset(db(), uid, card["game_id"]))
        if quantity is None:
            owned = ungraded_copies(db(), uid, variant_id, preset)
            # Drafts describe ungraded cards: one held only as graded copies would go out as Near Mint.
            if not owned and db().execute("SELECT 1 FROM collection_entries WHERE user_id=? AND variant_id=? AND is_graded=1 AND quantity>0", (uid, variant_id)).fetchone():
                graded += 1
                continue
            quantity = owned if preset["quantity"] == "owned" and owned else 1
        draft = build_draft(db(), uid, card, preset, quantity, label, sheet_id, currency)
        cursor = db().execute(f"INSERT INTO ebay_drafts({','.join(draft)}) VALUES({','.join('?' * len(draft))})", tuple(draft.values()))
        created.append(cursor.lastrowid)
    db().commit()
    return jsonify({"created": len(created), "skipped": skipped, "listed": listed, "graded": graded, "ids": created}), 201


def own_draft(draft_id):
    return db().execute("SELECT * FROM ebay_drafts WHERE id=? AND user_id=?", (draft_id, user_id())).fetchone()


@app.route("/api/ebay/drafts/<int:draft_id>", methods=["PATCH", "DELETE"])
@login_required
def ebay_draft(draft_id):
    draft = own_draft(draft_id)
    if not draft:
        return jsonify({"error": "Entwurf nicht gefunden."}), 404
    if request.method == "DELETE":
        db().execute("DELETE FROM ebay_drafts WHERE id=?", (draft_id,))
        db().commit()
        return jsonify({"deleted": True})
    if draft["status"] == "published":
        return jsonify({"error": "Ein eingestelltes Angebot wird bei eBay geändert, nicht hier."}), 400
    payload = request.get_json(force=True) or {}
    changes = {}
    if "title" in payload:
        changes["title"] = re.sub(r"\s+", " ", str(payload["title"] or "")).strip()[:TITLE_LIMIT]
    if "description" in payload:
        changes["description"] = str(payload["description"] or "").strip()[:DESCRIPTION_LIMIT]
    if "price" in payload:
        try:
            amount = read_amount(payload["price"]) if payload["price"] not in (None, "") else None
        except ValueError:
            return jsonify({"error": "Der Preis muss eine Zahl sein."}), 400
        if amount is not None and not 0 < amount <= 1_000_000:
            return jsonify({"error": "Der Preis muss größer als 0 sein."}), 400
        changes["price"] = amount
    if "quantity" in payload:
        try:
            changes["quantity"] = max(1, min(999, int(payload["quantity"])))
        except (TypeError, ValueError):
            return jsonify({"error": "Die Menge muss eine Zahl sein."}), 400
    if payload.get("condition") in CARD_CONDITIONS:
        changes["condition"] = payload["condition"]
    if changes:
        changes.update(updated_at=now_iso(), error="", status="draft")
        db().execute(f"UPDATE ebay_drafts SET {','.join(f'{key}=?' for key in changes)} WHERE id=?", (*changes.values(), draft_id))
        db().commit()
    return jsonify(draft_rows(db(), user_id(), "AND d.id=?", (draft_id,))[0])


def listing_uuid(draft):
    """The <UUID> a draft goes out with, the same at every try: eBay lists it once, however often it
    is sent. Made of what tells the draft from any other, also from one with the same id on another
    server."""
    return uuid.uuid5(uuid.NAMESPACE_URL, f'ophir-cards/{draft["user_id"]}/{draft["id"]}/{draft["variant_id"]}/{draft["created_at"]}').hex.upper()


def item_xml(connection, uid, draft, preset, pictures=(), listing_id=""):
    """The <Item> of AddFixedPriceItem / VerifyAddFixedPriceItem for a draft; `listing_id`: its <UUID>."""
    config = ebay_config(connection)
    site = marketplace(config)
    problems = []
    if not draft["title"]:
        problems.append("Titel fehlt")
    if not draft["price"]:
        problems.append("Preis fehlt")
    policies = preset["shipping_mode"] == "policies"
    missing = [label for key, label in (("fulfillment_policy_id", "Versand"), ("payment_policy_id", "Zahlung"), ("return_policy_id", "Rücknahme")) if not preset[key]]
    if policies and missing:
        problems.append(f"Richtlinie für {', '.join(missing)} in der Angebotsvorlage wählen")
    if not policies and not preset["shipping_service"]:
        problems.append("Versandart in der Angebotsvorlage wählen")
    if not preset["postal_code"]:
        problems.append("Postleitzahl in der Angebotsvorlage eintragen")
    if problems:
        raise EbayError("Noch nicht bereit: " + "; ".join(problems) + ".")
    description = description_html(draft["description"], draft["title"])
    aspects = "".join(f"<NameValueList><Name>{xml_escape(name)}</Name><Value>{xml_escape(value)}</Value></NameValueList>"
                      for name, value in jload(draft["aspects"], []))
    sku = f'DL-{draft["variant_id"]}'
    return f"""<Item>
{f"<UUID>{listing_id}</UUID>" if listing_id else ""}
<Title>{xml_escape(draft["title"])}</Title>
<Description><![CDATA[{description.replace("]]>", "]]&gt;")}]]></Description>
<PrimaryCategory><CategoryID>{xml_escape(preset["category_id"])}</CategoryID></PrimaryCategory>
<CategoryMappingAllowed>true</CategoryMappingAllowed>
<StartPrice currencyID="{site["currency"]}">{draft["price"]:.2f}</StartPrice>
<ConditionID>{UNGRADED_CONDITION_ID}</ConditionID>
<ConditionDescriptors><ConditionDescriptor><Name>{CARD_CONDITION_DESCRIPTOR}</Name><Value>{xml_escape(draft["condition"])}</Value></ConditionDescriptor></ConditionDescriptors>
<Country>{site["country"]}</Country><Currency>{site["currency"]}</Currency><Site>{site["site"]}</Site>
<PostalCode>{xml_escape(preset["postal_code"])}</PostalCode>{f'<Location>{xml_escape(preset["location"])}</Location>' if preset["location"] else ''}
<ListingDuration>GTC</ListingDuration><ListingType>FixedPriceItem</ListingType>
<Quantity>{int(draft["quantity"])}</Quantity>
{f'<SKU>{xml_escape(sku)}</SKU>' if len(sku) <= 50 else ''}
{f'<PictureDetails>{"".join(f"<PictureURL>{xml_escape(url)}</PictureURL>" for url in pictures)}</PictureDetails>' if pictures else ''}
{f'<ItemSpecifics>{aspects}</ItemSpecifics>' if aspects else ''}
{'<BestOfferDetails><BestOfferEnabled>true</BestOfferEnabled></BestOfferDetails>' if preset["best_offer"] else ''}
{seller_profiles(preset) if policies else direct_shipping(preset, site["currency"])}
</Item>"""


def seller_profiles(preset):
    return f"""<SellerProfiles>
<SellerShippingProfile><ShippingProfileID>{xml_escape(preset["fulfillment_policy_id"])}</ShippingProfileID></SellerShippingProfile>
<SellerReturnProfile><ReturnProfileID>{xml_escape(preset["return_policy_id"])}</ReturnProfileID></SellerReturnProfile>
<SellerPaymentProfile><PaymentProfileID>{xml_escape(preset["payment_policy_id"])}</PaymentProfileID></SellerPaymentProfile>
</SellerProfiles>"""


def direct_shipping(preset, currency):
    """Shipping and returns written into the listing, for accounts without business policies.
    Payment needs nothing: eBay handles it for every seller."""
    if preset["returns_accepted"]:
        returns = (f'<ReturnPolicy><ReturnsAcceptedOption>ReturnsAccepted</ReturnsAcceptedOption><ReturnsWithinOption>Days_{preset["returns_days"]}</ReturnsWithinOption>'
                   f'<ShippingCostPaidByOption>{preset["return_shipping_paid_by"]}</ShippingCostPaidByOption></ReturnPolicy>')
    else:
        returns = "<ReturnPolicy><ReturnsAcceptedOption>ReturnsNotAccepted</ReturnsAcceptedOption></ReturnPolicy>"
    free = preset["shipping_paid_by"] == "Seller"
    cost, additional = (0.0, 0.0) if free else (preset["shipping_cost"], preset["shipping_additional_cost"])
    return f"""<DispatchTimeMax>{int(preset["dispatch_days"])}</DispatchTimeMax>
<ShippingDetails><ShippingType>Flat</ShippingType><ShippingServiceOptions><ShippingServicePriority>1</ShippingServicePriority>
<ShippingService>{xml_escape(preset["shipping_service"])}</ShippingService>
<FreeShipping>{"true" if free else "false"}</FreeShipping>
<ShippingServiceCost currencyID="{currency}">{cost:.2f}</ShippingServiceCost>
<ShippingServiceAdditionalCost currencyID="{currency}">{additional:.2f}</ShippingServiceAdditionalCost>
</ShippingServiceOptions></ShippingDetails>
{returns}"""


def listing_fees(root):
    total = 0.0
    for fee in root.findall("Fees/Fee"):
        if text(fee, "Name") == "ListingFee":
            return number(fee, "Fee") or 0.0
        total += number(fee, "Fee") or 0.0
    return round(total, 2)


MEDIA_IMAGE_UPLOAD = "/commerce/media/v1_beta/image/create_image_from_file"


def upload_picture(connection, uid, name, payload, content_type):
    """Puts a picture on eBay's picture servers (EPS) and returns its URL for a listing's
    PictureURL. Through the Media API with the user's token (scope sell.inventory): the Trading
    API's UploadSiteHostedPictures, used before, was switched off in October 2026 and answers 404.
    The Media API's images live on the apim host; api.ebay.com answers 404 for this path."""
    config = require_config(connection, for_users=True)
    token = user_token(connection, uid)
    try:
        # files= makes the multipart/form-data body (and its boundary); the field must be "image".
        response = http("POST", f'{hosts(config)["apim"]}{MEDIA_IMAGE_UPLOAD}', timeout=90,
                        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                        files={"image": (name, payload, content_type)})
    except requests.RequestException as error:
        raise EbayError(f"eBay ist nicht erreichbar ({error.__class__.__name__}).", 502)
    body = response_json(response)
    url = body.get("imageUrl")
    if response.status_code not in (200, 201) or not url:
        raise EbayError("eBay hat das Bild nicht angenommen: " + rest_error(body, f"HTTP {response.status_code}"), 502)
    return url


def upload_card_picture(connection, uid, variant_id):
    """The card's image on eBay's picture servers: listings need a public HTTPS image, and this
    server is usually not one."""
    card = connection.execute(f"{CARD_SQL} WHERE v.id=?", (variant_id,)).fetchone()
    cached = card_image(dict(card), variant_id) if card else None
    if not cached:
        raise EbayError("Für diese Karte gibt es kein Kartenbild, das hochgeladen werden könnte.")
    path, content_type, _ = cached
    payload = path.read_bytes()
    if content_type not in ("image/jpeg", "image/png"):
        from PIL import Image
        with Image.open(io.BytesIO(payload)) as image:
            buffer = io.BytesIO()
            image.convert("RGB").save(buffer, "JPEG", quality=92)
        payload, content_type = buffer.getvalue(), "image/jpeg"
    return upload_picture(connection, uid, "card.jpg" if content_type == "image/jpeg" else "card.png", payload, content_type)


@app.post("/api/ebay/drafts/<int:draft_id>/verify")
@login_required
def verify_ebay_draft(draft_id):
    """eBay checks the listing without putting it online and names its fees."""
    draft = own_draft(draft_id)
    if not draft:
        return jsonify({"error": "Entwurf nicht gefunden."}), 404
    preset = load_preset(db(), user_id(), draft["game_id"])
    try:
        item_xml(db(), user_id(), draft, preset)   # cheap checks first: no picture upload for a draft that cannot go out
        user_token(db(), user_id())
        pictures = listing_pictures(db(), user_id(), draft["variant_id"], upload_card_picture)
        root, warnings = trading_call(db(), user_id(), "VerifyAddFixedPriceItem", item_xml(db(), user_id(), draft, preset, pictures))
    except EbayError as error:
        db().execute("UPDATE ebay_drafts SET error=? WHERE id=?", (str(error), draft_id))
        db().commit()
        raise
    fees = listing_fees(root)
    db().execute("UPDATE ebay_drafts SET error='',fees=? WHERE id=?", (fees, draft_id))
    db().commit()
    return jsonify({"ok": True, "fees": fees, "warnings": warnings})


@app.post("/api/ebay/drafts/<int:draft_id>/publish")
@login_required
def publish_ebay_draft(draft_id):
    uid = user_id()
    draft = own_draft(draft_id)
    if not draft:
        return jsonify({"error": "Entwurf nicht gefunden."}), 404
    if draft["status"] == "published":
        return jsonify({"error": "Dieser Entwurf ist schon eingestellt."}), 400
    preset = load_preset(db(), uid, draft["game_id"])
    try:
        item_xml(db(), uid, draft, preset)   # cheap checks first: no picture upload for a draft that cannot go out
        user_token(db(), uid)
        pictures = listing_pictures(db(), uid, draft["variant_id"], upload_card_picture)
        root, warnings = trading_call(db(), uid, "AddFixedPriceItem", item_xml(db(), uid, draft, preset, pictures, listing_uuid(draft)))
        item_id, fees, already_listed = text(root, "ItemID"), listing_fees(root), False
    except AlreadyListed as listed:
        # An earlier try went through, only its answer was lost (or another device was faster).
        item_id, fees, already_listed = listed.item_id, draft["fees"], True
        warnings = ["Das Angebot stand schon bei eBay, es wurde kein zweites eingestellt. Danach geänderte Angaben stehen dort nicht."]
    except EbayError as error:
        # Not over a "published" that another request has written meanwhile.
        db().execute("UPDATE ebay_drafts SET status='failed',error=?,updated_at=? WHERE id=? AND status!='published'", (str(error), now_iso(), draft_id))
        db().commit()
        raise
    stamp = now_iso()
    config = ebay_config(db())
    db().execute("UPDATE ebay_drafts SET status='published',item_id=?,error='',fees=?,published_at=?,updated_at=? WHERE id=?",
                 (item_id, fees, stamp, stamp, draft_id))
    db().execute(
        """INSERT INTO ebay_listings(user_id,item_id,variant_id,title,sku,price,currency,quantity,status,url,image_url,started_at,synced_at)
           VALUES(?,?,?,?,?,?,?,?,'active',?,?,?,?) ON CONFLICT(user_id,item_id) DO UPDATE SET variant_id=excluded.variant_id""",
        (uid, item_id, draft["variant_id"], draft["title"], f'DL-{draft["variant_id"]}'[:50], draft["price"], marketplace(config)["currency"],
         draft["quantity"], f'https://{marketplace(config)["domain"]}/itm/{item_id}', pictures[0], stamp, stamp),
    )
    db().commit()
    return jsonify({"published": True, "item_id": item_id, "url": f'https://{marketplace(config)["domain"]}/itm/{item_id}', "warnings": warnings,
                    "already_listed": already_listed})


# ---- Revising listings with the preset ----------------------------------------------------------
# A listing made elsewhere (or from an older preset) can be brought in line with the current one:
# ReviseFixedPriceItem replaces the parts chosen -- title, description, item specifics, shipping
# and returns, the card's own photos -- and leaves price and quantity as they are.
REVISE_PARTS = ("title", "description", "aspects", "shipping", "pictures")


def revision(connection, uid, listing):
    """What the preset makes of a listing's card: (draft-like fields, preset)."""
    card = connection.execute(f"{CARD_SQL} WHERE v.id=?", (listing["variant_id"],)).fetchone()
    if not card:
        raise EbayError("Die zugeordnete Karte gibt es im Katalog nicht mehr.", 404)
    preset = load_preset(connection, uid, card["game_id"])
    available = max(1, (listing["quantity"] or 1) - (listing["quantity_sold"] or 0))
    return build_draft(connection, uid, dict(card), preset, available), preset


def revise_xml(connection, listing, draft, preset, parts, pictures=()):
    config = ebay_config(connection)
    pieces = [f'<ItemID>{xml_escape(listing["item_id"])}</ItemID>']
    if pictures:
        pieces.append(f'<PictureDetails>{"".join(f"<PictureURL>{xml_escape(url)}</PictureURL>" for url in pictures)}</PictureDetails>')
    if "title" in parts:
        if not draft["title"]:
            raise EbayError("Die Vorlage ergibt keinen Titel.")
        pieces.append(f'<Title>{xml_escape(draft["title"])}</Title>')
    if "description" in parts:
        description = description_html(draft["description"], draft["title"])
        pieces.append(f'<Description><![CDATA[{description.replace("]]>", "]]&gt;")}]]></Description>')
    if "aspects" in parts:
        aspects = "".join(f"<NameValueList><Name>{xml_escape(name)}</Name><Value>{xml_escape(value)}</Value></NameValueList>"
                          for name, value in jload(draft["aspects"], []))
        if aspects:
            pieces.append(f"<ItemSpecifics>{aspects}</ItemSpecifics>")
    if "shipping" in parts:
        if preset["shipping_mode"] == "policies":
            if not all(preset[key] for key in ("fulfillment_policy_id", "payment_policy_id", "return_policy_id")):
                raise EbayError("In der Angebotsvorlage fehlen Richtlinien für Versand, Zahlung oder Rücknahme.")
            pieces.append(seller_profiles(preset))
        else:
            if not preset["shipping_service"]:
                raise EbayError("In der Angebotsvorlage ist keine Versandart gewählt.")
            pieces.append(direct_shipping(preset, marketplace(config)["currency"]))
        pieces.append(f'<BestOfferDetails><BestOfferEnabled>{"true" if preset["best_offer"] else "false"}</BestOfferEnabled></BestOfferDetails>')
    return f"<Item>{''.join(pieces)}</Item>"


def own_listing(item_id):
    return db().execute("SELECT * FROM ebay_listings WHERE user_id=? AND item_id=?", (user_id(), item_id)).fetchone()


@app.get("/api/ebay/listings/revisions")
@login_required
def ebay_listing_revisions():
    """The active listings with a card, each with the title the preset would give it."""
    uid, result = user_id(), []
    for listing in db().execute("SELECT * FROM ebay_listings WHERE user_id=? AND status='active' ORDER BY started_at DESC", (uid,)).fetchall():
        entry = {"item_id": listing["item_id"], "title": listing["title"], "variant_id": listing["variant_id"], "url": listing["url"],
                 "photos": db().execute("SELECT COUNT(*) FROM ebay_photos WHERE user_id=? AND variant_id=?", (uid, listing["variant_id"])).fetchone()[0]}
        if listing["variant_id"]:
            try:
                entry["new_title"] = revision(db(), uid, listing)[0]["title"]
            except EbayError as error:
                entry["error"] = str(error)
        result.append(entry)
    return jsonify(result)


@app.post("/api/ebay/listings/<item_id>/revise")
@login_required
def revise_ebay_listing(item_id):
    listing = own_listing(item_id)
    if not listing:
        return jsonify({"error": "Angebot nicht gefunden."}), 404
    if listing["status"] != "active":
        return jsonify({"error": "Nur aktive Angebote lassen sich ändern."}), 400
    if not listing["variant_id"]:
        return jsonify({"error": "Ordne dem Angebot zuerst eine Karte zu."}), 400
    parts = [part for part in (request.get_json(force=True) or {}).get("parts") or [] if part in REVISE_PARTS]
    if not parts:
        return jsonify({"error": "Nichts zum Ändern gewählt."}), 400
    draft, preset = revision(db(), user_id(), listing)
    pictures = []
    if "pictures" in parts:
        # Only the user's own photos: a listing's pictures are never swapped for the catalogue image.
        if not db().execute("SELECT 1 FROM ebay_photos WHERE user_id=? AND variant_id=?", (user_id(), listing["variant_id"])).fetchone():
            if parts == ["pictures"]:
                return jsonify({"error": "Für diese Karte gibt es keine eigenen Fotos."}), 400
        else:
            pictures = listing_pictures(db(), user_id(), listing["variant_id"], upload_card_picture)
    _, warnings = trading_call(db(), user_id(), "ReviseFixedPriceItem", revise_xml(db(), listing, draft, preset, parts, pictures))
    if "title" in parts:
        db().execute("UPDATE ebay_listings SET title=? WHERE user_id=? AND item_id=?", (draft["title"], user_id(), item_id))
    if pictures:
        db().execute("UPDATE ebay_listings SET image_url=? WHERE user_id=? AND item_id=?", (pictures[0], user_id(), item_id))
    db().commit()
    return jsonify({"revised": True, "title": draft["title"], "warnings": warnings})


# ---- The account's own listings -----------------------------------------------------------------

def selling_list(name, extra=""):
    pages = "".join(f"<{list_name}><Include>false</Include></{list_name}>" for list_name in ("ActiveList", "SoldList", "UnsoldList") if list_name != name)
    return f"<{name}><Include>true</Include>{extra}<Pagination><EntriesPerPage>200</EntriesPerPage><PageNumber>{{page}}</PageNumber></Pagination></{name}>{pages}<DetailLevel>ReturnAll</DetailLevel>"


def item_link(connection, uid, item_id, sku):
    """The card a listing sells: from the draft it was published from, else from its SKU."""
    row = connection.execute("SELECT variant_id FROM ebay_drafts WHERE user_id=? AND item_id=?", (uid, item_id)).fetchone()
    if row:
        return row[0]
    if sku.startswith("DL-") and connection.execute("SELECT 1 FROM variants WHERE id=?", (sku[3:],)).fetchone():
        return sku[3:]
    return None


def sync_listings(connection, uid):
    """Brings ebay_listings and ebay_sales up to what eBay reports for the account."""
    stamp = now_iso()
    seen_active, counts = set(), {"active": 0, "sold": 0, "unsold": 0}

    def pages(name, extra=""):
        for page in range(1, SYNC_PAGES + 1):
            root, _ = trading_call(connection, uid, "GetMyeBaySelling", selling_list(name, extra).replace("{page}", str(page)))
            section = root.find(name)
            yield section
            if section is None or page >= int(text(section, "PaginationResult/TotalNumberOfPages", "1") or 1):
                break

    def upsert(item, status):
        item_id = text(item, "ItemID")
        if not item_id:
            return None
        sku = text(item, "SKU")
        price = number(item, "SellingStatus/CurrentPrice") or number(item, "BuyItNowPrice") or number(item, "StartPrice")
        currency_element = item.find("SellingStatus/CurrentPrice")
        currency = currency_element.get("currencyID", "") if currency_element is not None else ""
        quantity = int(number(item, "Quantity") or 0)
        sold = int(number(item, "SellingStatus/QuantitySold") or 0)
        connection.execute(
            """INSERT INTO ebay_listings(user_id,item_id,variant_id,title,sku,price,currency,quantity,quantity_sold,status,url,image_url,watch_count,started_at,ended_at,synced_at,shipping_cost)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(user_id,item_id) DO UPDATE SET
               shipping_cost=COALESCE(excluded.shipping_cost,ebay_listings.shipping_cost),
               variant_id=COALESCE(ebay_listings.variant_id,excluded.variant_id),title=excluded.title,sku=excluded.sku,
               price=COALESCE(excluded.price,ebay_listings.price),currency=CASE WHEN excluded.currency!='' THEN excluded.currency ELSE ebay_listings.currency END,
               quantity=CASE WHEN excluded.quantity>0 THEN excluded.quantity ELSE ebay_listings.quantity END,
               quantity_sold=MAX(ebay_listings.quantity_sold,excluded.quantity_sold),status=excluded.status,
               url=CASE WHEN excluded.url!='' THEN excluded.url ELSE ebay_listings.url END,
               image_url=CASE WHEN excluded.image_url!='' THEN excluded.image_url ELSE ebay_listings.image_url END,
               watch_count=excluded.watch_count,started_at=CASE WHEN excluded.started_at!='' THEN excluded.started_at ELSE ebay_listings.started_at END,
               ended_at=excluded.ended_at,synced_at=excluded.synced_at""",
            (uid, item_id, item_link(connection, uid, item_id, sku), text(item, "Title"), sku, price, currency, quantity, sold, status,
             text(item, "ListingDetails/ViewItemURL"), text(item, "PictureDetails/GalleryURL") or text(item, "PictureDetails/PictureURL"),
             int(number(item, "WatchCount") or 0), text(item, "ListingDetails/StartTime"),
             text(item, "ListingDetails/EndTime") if status != "active" else "", stamp,
             number(item, "ShippingDetails/ShippingServiceOptions/ShippingServiceCost")),
        )
        return item_id

    # Only these can have ended: what goes online after its list was read is in no list either.
    active_before = {row[0] for row in connection.execute("SELECT item_id FROM ebay_listings WHERE user_id=? AND status='active'", (uid,))}
    # Every page is fetched before anything is written: the first write takes the database's
    # write lock, and the app's own writes would wait out (or give up on) every eBay call after it.
    # A call that fails now leaves the stored listings as they were instead of half updated.
    active_pages = list(pages("ActiveList"))
    unsold_pages = list(pages("UnsoldList", "<DurationInDays>60</DurationInDays>"))
    sold_pages = list(pages("SoldList", "<DurationInDays>60</DurationInDays>"))
    for section in active_pages:
        for item in section.findall("ItemArray/Item") if section is not None else []:
            if upsert(item, "active"):
                seen_active.add(text(item, "ItemID"))
                counts["active"] += 1
    for section in unsold_pages:
        for item in section.findall("ItemArray/Item") if section is not None else []:
            if text(item, "ItemID") not in seen_active and upsert(item, "unsold"):
                counts["unsold"] += 1
    for section in sold_pages:
        for transaction in section.iter("Transaction") if section is not None else []:
            item = transaction.find("Item")
            item_id = text(item, "ItemID")
            if not item_id:
                continue
            if item_id not in seen_active:
                upsert(item, "sold")
            # (An Element without children is falsy: "or" cannot pick the first one found.)
            candidates = (transaction.find("TotalTransactionPrice"), transaction.find("TotalPrice"), item.find("SellingStatus/CurrentPrice"))
            price_element = next((element for element in candidates if element is not None), None)
            price = float(price_element.text) if price_element is not None and price_element.text else None
            cursor = connection.execute(
                """INSERT OR IGNORE INTO ebay_sales(user_id,item_id,transaction_id,title,sku,quantity,price,currency,buyer,sold_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (uid, item_id, text(transaction, "TransactionID") or text(transaction, "OrderLineItemID") or text(transaction, "CreatedDate"),
                 text(item, "Title"), text(item, "SKU"), int(number(transaction, "QuantityPurchased") or 1), price,
                 price_element.get("currencyID", "") if price_element is not None else "", text(transaction, "Buyer/UserID"), text(transaction, "CreatedDate")),
            )
            counts["sold"] += cursor.rowcount
    # What was active and is not any more ended without eBay saying how (outside the 60 days).
    connection.executemany(
        "UPDATE ebay_listings SET status='ended',synced_at=? WHERE user_id=? AND status='active' AND item_id=?",
        [(stamp, uid, item_id) for item_id in active_before - seen_active],
    )
    connection.execute("UPDATE ebay_accounts SET listings_synced_at=?,last_error='' WHERE user_id=?", (stamp, uid))
    connection.commit()
    try:
        sync_traffic(connection, uid)
    except EbayError as error:
        # Views are a bonus; the listings themselves are up to date.
        app.logger.warning("eBay traffic report for user %s failed: %s", uid, error)
    deals_from_sales(connection, uid)
    update_sheets_from_listings(connection, uid)
    connection.commit()
    return counts


def price_label(price, currency):
    return (f"{price:.2f} €".replace(".", ",") if currency in ("EUR", "") else f"{price:.2f} {currency}") if price is not None else ""


@contextmanager
def on_connection(connection):
    """deals.py works on db(); the background sync (ebay_sync.py) has its own connection and no
    request. The connection is lent, not handed over: the app context must not close it."""
    with app.app_context():
        g.db = connection
        try:
            yield
        finally:
            g.pop("db", None)


def deals_from_sales(connection, uid):
    """Every sale of a listing whose card is known becomes a finished deal ("Vorgang"), once:
    the buyer as partner, eBay as platform, the sold copies going out at their price, the money
    coming in. Finishing it books as finishing any deal does (deals.book_done): the copies leave
    the collection and the sheets offering them. A sale whose listing has no card waits until
    one is linked. Returns how many deals were made."""
    from .deals import book_done, log_event, set_card, touch_sheets

    # Read and booked under one write lock: a sync by hand and the background run at the same moment
    # would else both find the same sale without a deal. The caller may hold the lock already.
    if not connection.in_transaction:
        connection.execute("BEGIN IMMEDIATE")
    sales = connection.execute(
        """SELECT sa.*,l.variant_id,l.url,v.game_id FROM ebay_sales sa
             JOIN ebay_listings l ON l.user_id=sa.user_id AND l.item_id=sa.item_id JOIN variants v ON v.id=l.variant_id
           WHERE sa.user_id=? AND sa.deal_id IS NULL ORDER BY sa.sold_at,sa.id""", (uid,)).fetchall()
    if not sales:
        connection.commit()
        return 0
    made = 0
    with on_connection(connection):
        for sale in sales:
            known = booked_deal(connection, uid, sale)
            if known:
                connection.execute("UPDATE ebay_sales SET deal_id=? WHERE id=?", (known["id"], sale["id"]))
                continue
            sold_at = sale["sold_at"] or now_iso()
            quantity = max(1, int(sale["quantity"] or 1))
            total = round(sale["price"], 2) if sale["price"] is not None else 0.0
            note = f'eBay-Verkauf: {sale["title"]}' + (f' ({sale["currency"]})' if sale["currency"] not in ("", "EUR") else "")
            deal_id = connection.execute(
                """INSERT INTO deals(user_id,game_id,partner,platform,url,note,money_in,created_at,updated_at)
                   VALUES(?,?,?,'eBay',?,?,?,?,?)""",
                (uid, sale["game_id"], sale["buyer"][:80], sale["url"] if sale["url"].startswith("https://") else "", note[:2000], total, sold_at, now_iso()),
            ).lastrowid
            deal = own_deal_of(connection, deal_id)
            error = set_card(deal, {"side": "give", "variant_id": sale["variant_id"], "quantity": quantity,
                                    "unit_price": round(total / quantity, 2) if sale["price"] is not None else None})
            if error:   # the card left the catalogue: no deal, and not again next time
                connection.execute("DELETE FROM deals WHERE id=?", (deal_id,))
                connection.execute("UPDATE ebay_sales SET deal_id=0 WHERE id=?", (sale["id"],))
                continue
            log_event(deal_id, "created", "aus einem eBay-Verkauf")
            detail = book_done(deal)
            connection.execute("UPDATE deals SET status='done',completed_at=? WHERE id=?", (sold_at, deal_id))
            log_event(deal_id, "done", detail)
            touch_sheets(uid, [sale["variant_id"]])
            connection.execute("UPDATE ebay_sales SET deal_id=? WHERE id=?", (deal_id, sale["id"]))
            made += 1
    connection.commit()
    return made


def booked_deal(connection, uid, sale):
    """The deal this sale already is, when a restored backup brought it: the backup holds the deals,
    but not which sale each belongs to, and its collection is already without the sold copies. Same
    card, sold at the same moment to the same buyer (or a buyer removed since), and not the deal of
    another sale."""
    if not sale["sold_at"]:
        return None
    return connection.execute(
        """SELECT d.id FROM deals d JOIN deal_cards c ON c.deal_id=d.id AND c.side='give' AND c.variant_id=?
           WHERE d.user_id=? AND d.platform='eBay' AND d.created_at=? AND d.partner IN (?,'')
             AND NOT EXISTS (SELECT 1 FROM ebay_sales s WHERE s.user_id=d.user_id AND s.deal_id=d.id)
           ORDER BY c.quantity=? DESC,d.partner='',d.id LIMIT 1""",
        (sale["variant_id"], uid, sale["sold_at"], sale["buyer"][:80], max(1, int(sale["quantity"] or 1)))).fetchone()


def own_deal_of(connection, deal_id):
    return connection.execute("SELECT * FROM deals WHERE id=?", (deal_id,)).fetchone()


def update_sheets_from_listings(connection, uid):
    """Sale sheets (WTS) that follow eBay (trade_sheets.ebay_sync) take quantity and price of
    their cards from the account's active listings of them: as many copies as are still
    available, the cheapest listing's price as the label. A card whose listing sold out leaves
    the sheet; one whose listing ended unsold stays, without the eBay price."""
    listings = {}
    for row in connection.execute(
        "SELECT item_id,variant_id,price,currency,quantity-quantity_sold available,status FROM ebay_listings WHERE user_id=? AND variant_id IS NOT NULL", (uid,)):
        listings.setdefault(row["variant_id"], []).append(row)
    entries = connection.execute(
        """SELECT e.id,e.sheet_id,e.variant_id,e.quantity,e.label,e.ebay_item FROM trade_sheet_cards e JOIN trade_sheets t ON t.id=e.sheet_id
           WHERE t.user_id=? AND t.ebay_sync=1 AND (t.kind='WTS' OR t.kind='WTS/WTT')""", (uid,)).fetchall()
    changed = set()
    for entry in entries:
        rows = listings.get(entry["variant_id"], [])
        active = sorted((row for row in rows if row["status"] == "active" and row["available"] > 0), key=lambda row: (row["price"] is None, row["price"] or 0))
        if active:
            cheapest = active[0]
            update = (min(99, sum(row["available"] for row in active)), price_label(cheapest["price"], cheapest["currency"]) or entry["label"], cheapest["item_id"])
            if update != (entry["quantity"], entry["label"], entry["ebay_item"]):
                connection.execute("UPDATE trade_sheet_cards SET quantity=?,label=?,ebay_item=? WHERE id=?", (*update, entry["id"]))
                changed.add(entry["sheet_id"])
        elif entry["ebay_item"]:
            last = next((row for row in rows if row["item_id"] == entry["ebay_item"]), None)
            if last and last["status"] == "sold":
                connection.execute("DELETE FROM trade_sheet_cards WHERE id=?", (entry["id"],))
            else:
                connection.execute("UPDATE trade_sheet_cards SET label='',ebay_item='' WHERE id=?", (entry["id"],))
            changed.add(entry["sheet_id"])
    for sheet_id in changed:
        connection.execute("UPDATE trade_sheets SET updated_at=? WHERE id=?", (now_iso(), sheet_id))
    return len(changed)


TRAFFIC_METRICS = {
    "LISTING_VIEWS_TOTAL": "view_count", "LISTING_IMPRESSION_TOTAL": "impression_count",
    "CLICK_THROUGH_RATE": "click_through_rate", "SALES_CONVERSION_RATE": "conversion_rate",
}
TRAFFIC_DAYS = 90
TRAFFIC_BATCH = 200


def sync_traffic(connection, uid):
    """Views, impressions, click-through and conversion of the account's listings of the last 90
    days, from the Analytics API's traffic report -- when the account granted it."""
    row = account(connection, uid)
    if not row or ANALYTICS_SCOPE not in granted_scopes(row).split():
        return
    listing_ids = [item[0] for item in connection.execute(
        "SELECT item_id FROM ebay_listings WHERE user_id=? AND (status='active' OR ended_at>=?) ORDER BY status!='active',started_at DESC",
        (uid, (datetime.now(timezone.utc) - timedelta(days=TRAFFIC_DAYS)).isoformat()))]
    if not listing_ids:
        return
    config, token = require_config(connection, for_users=True), user_token(connection, uid)
    # eBay counts days in its own (Pacific) time; today there may not have started yet.
    last = (datetime.now(timezone.utc) - timedelta(hours=8)).date()
    first = last - timedelta(days=TRAFFIC_DAYS - 1)
    # Written after the reports are in (also when a later batch fails), not between the calls:
    # a write holds the database's write lock until the caller commits.
    updates = []
    try:
        fetch_traffic(connection, config, token, listing_ids, first, last, updates)
    finally:
        for values, item_id in updates:
            connection.execute(f"UPDATE ebay_listings SET {','.join(f'{column}=?' for column in values)} WHERE user_id=? AND item_id=?",
                               (*values.values(), uid, item_id))


def fetch_traffic(connection, config, token, listing_ids, first, last, updates):
    """The traffic report in batches of TRAFFIC_BATCH listings; appends ({column: value}, item_id)
    to `updates` as each batch comes in."""
    for start in range(0, len(listing_ids), TRAFFIC_BATCH):
        batch = listing_ids[start:start + TRAFFIC_BATCH]
        response, payload = rest_get(connection, f'{hosts(config)["api"]}/sell/analytics/v1/traffic_report', token, config, {
            "dimension": "LISTING", "metric": ",".join(TRAFFIC_METRICS),
            "filter": f'marketplace_ids:{{{config["marketplace"]}}},date_range:[{first:%Y%m%d}..{last:%Y%m%d}],listing_ids:{{{"|".join(batch)}}}',
        })
        if response.status_code != 200:
            raise EbayError(rest_error(payload, f"Traffic report: HTTP {response.status_code}"), 502)
        keys = [metric.get("key") for metric in (payload.get("header") or {}).get("metrics") or []]
        for record in payload.get("records") or []:
            item_id = str(((record.get("dimensionValues") or [{}])[0] or {}).get("value") or "")
            values = {}
            for key, metric in zip(keys, record.get("metricValues") or []):
                if key in TRAFFIC_METRICS and metric.get("value") is not None:
                    values[TRAFFIC_METRICS[key]] = metric["value"]
            if item_id and values:
                updates.append((values, item_id))


@app.post("/api/ebay/listings/sync")
@login_required
def sync_ebay_listings():
    try:
        counts = sync_listings(db(), user_id())
    except EbayError as error:
        db().execute("UPDATE ebay_accounts SET last_error=? WHERE user_id=?", (str(error), user_id()))
        db().commit()
        raise
    return jsonify({"synced": True, **counts})


@app.get("/api/ebay/listings")
@login_required
def ebay_listings():
    uid, game_id = user_id(), request.args.get("game_id")
    rows = db().execute(
        f"""SELECT l.*,i.canonical_name,p.collector_number,s.code set_code,v.finish,v.game_id,{latest_price_sql('v')} market_price
            FROM ebay_listings l LEFT JOIN variants v ON v.id=l.variant_id LEFT JOIN printings p ON p.id=v.printing_id
              LEFT JOIN card_identities i ON i.id=p.identity_id LEFT JOIN sets s ON s.id=p.set_id
            WHERE l.user_id=? AND (l.variant_id IS NULL OR v.game_id=? OR ? IS NULL)
            ORDER BY CASE l.status WHEN 'active' THEN 0 WHEN 'sold' THEN 1 ELSE 2 END,l.started_at DESC""", (uid, game_id, game_id),
    ).fetchall()
    sales = db().execute(
        """SELECT sa.*,l.variant_id FROM ebay_sales sa LEFT JOIN ebay_listings l ON l.user_id=sa.user_id AND l.item_id=sa.item_id
           WHERE sa.user_id=? ORDER BY sa.sold_at DESC LIMIT 50""", (uid,),
    ).fetchall()
    listings = [dict(row) for row in rows]
    for listing in listings:
        listing["popularity"] = popularity(listing)
        listing["market_ratio"] = market_ratio(listing)
    # The ranking: the active listings by popularity, 1 the most popular.
    for rank, listing in enumerate(sorted((row for row in listings if row["status"] == "active"), key=lambda row: -row["popularity"]), 1):
        listing["rank"] = rank
    photos = card_photos(db(), uid, [listing["variant_id"] for listing in listings if listing["variant_id"]])
    for listing in listings:
        listing["photos"] = photos.get(listing["variant_id"], [])
    return jsonify({"listings": listings, "sales": [dict(row) for row in sales], "summary": sales_summary(uid, game_id, listings),
                    "status": status_payload(db(), uid)})


def sales_summary(uid, game_id, listings):
    """What is on offer on eBay now, for the numbers on top of the "Verkäufe" tab. What has been
    sold comes from the deals there: every eBay sale is booked as one (deals_from_sales)."""
    active = [listing for listing in listings if listing["status"] == "active"]
    available = lambda listing: max(0, (listing["quantity"] or 0) - (listing["quantity_sold"] or 0))
    ratios = [listing["market_ratio"] for listing in active if listing["market_ratio"] is not None]
    return {
        "active": len(active),
        "offered_copies": sum(available(listing) for listing in active),
        "offered_value": round(sum((listing["price"] or 0) * available(listing) for listing in active), 2),
        "watchers": sum(listing["watch_count"] or 0 for listing in active),
        "market_ratio": round(sum(ratios) / len(ratios)) if ratios else None,
    }


def market_ratio(listing):
    """The listing's price with shipping as a percentage of the card's market value: 97 is 3 %
    below it, 105 is 5 % above. None without a market value (or not in EUR, as market values are)."""
    if not listing.get("market_price") or listing.get("price") is None or listing.get("currency") not in ("EUR", ""):
        return None
    return round((listing["price"] + (listing.get("shipping_cost") or 0)) / listing["market_price"] * 100)


def popularity(listing):
    """Ophir Cards' measure of how much interest a listing draws -- eBay does not say where it
    ranks one: a watcher counts like ten views, a sale like twenty-five, a hundred impressions
    like one view."""
    return round((listing.get("view_count") or 0) + 10 * (listing.get("watch_count") or 0)
                 + 25 * (listing.get("quantity_sold") or 0) + (listing.get("impression_count") or 0) / 100, 1)


SUGGESTIONS = 6


@app.get("/api/ebay/listings/<item_id>/suggestions")
@login_required
def ebay_listing_suggestions(item_id):
    """The cards of the user's collection a listing most likely sells, judged by its title: a
    card counts when every word of its name is in the title (a letter off allowed), and ranks
    higher the more of its number, set, finish and rarity is there too."""
    listing = db().execute("SELECT title FROM ebay_listings WHERE user_id=? AND item_id=?", (user_id(), item_id)).fetchone()
    if not listing:
        return jsonify({"error": "Angebot nicht gefunden."}), 404
    rows = db().execute(
        f"""SELECT v.id variant_id,i.canonical_name,p.collector_number,p.language,p.rarity,s.name set_name,s.code set_code,v.finish,
              v.game_id,g.short_name game_name,SUM(c.quantity) quantity,{latest_price_sql('v')} price
            FROM collection_entries c JOIN variants v ON v.id=c.variant_id JOIN printings p ON p.id=v.printing_id
              JOIN card_identities i ON i.id=p.identity_id JOIN sets s ON s.id=p.set_id JOIN games g ON g.id=v.game_id
            WHERE c.user_id=? GROUP BY v.id HAVING SUM(c.quantity)>0""", (user_id(),)).fetchall()
    scored = [(search.title_score(listing["title"], dict(row)), dict(row)) for row in rows]
    best = sorted(((score, row) for score, row in scored if score > 0), key=lambda pair: -pair[0])[:SUGGESTIONS]
    return jsonify([{**row, "score": score} for score, row in best])


@app.patch("/api/ebay/listings/<item_id>")
@login_required
def link_ebay_listing(item_id):
    """Links one of the account's listings to the card it sells (or unlinks it with null)."""
    variant_id = (request.get_json(force=True) or {}).get("variant_id")
    if variant_id and not db().execute("SELECT 1 FROM variants WHERE id=?", (variant_id,)).fetchone():
        return jsonify({"error": "Diese Karte gibt es im Katalog nicht."}), 404
    cursor = db().execute("UPDATE ebay_listings SET variant_id=? WHERE user_id=? AND item_id=?", (variant_id or None, user_id(), item_id))
    if not cursor.rowcount:
        return jsonify({"error": "Angebot nicht gefunden."}), 404
    if variant_id:
        deals_from_sales(db(), user_id())
    update_sheets_from_listings(db(), user_id())
    db().commit()
    return jsonify({"linked": bool(variant_id)})


# ---- Listings followed as a card's price --------------------------------------------------------

def parse_item_id(value):
    """The listing's number; for one variation of a listing with variations (the link's var=...)
    "<item>-<variation>", since each variation has its own price."""
    value = str(value or "").strip()
    match = PLAIN_ITEM_ID.match(value) or ITEM_URL.search(value)
    if not match:
        return None
    variation = VARIATION_ID.search(value)
    return f"{match.group(1)}-{variation.group(1)}" if variation else match.group(1)


def item_url(config, item_id):
    item, _, variation = item_id.partition("-")
    return f'https://{marketplace(config)["domain"]}/itm/{item}' + (f"?var={variation}" if variation else "")


def fetch_item(connection, item_id):
    """One public listing through the Browse API: (fields to store, status)."""
    config = require_config(connection)
    item, _, variation = item_id.partition("-")
    params = {"legacy_item_id": item, **({"legacy_variation_id": variation} if variation else {})}
    response, payload = rest_get(connection, f'{hosts(config)["api"]}/buy/browse/v1/item/get_item_by_legacy_id',
                                 app_token(connection), config, params)
    if response.status_code == 404:
        return {"status": "ended", "error": ""}
    if any("item_group" in str(error.get("message") or error.get("longMessage") or "") for error in payload.get("errors") or []):
        # A listing with variations needs the one meant -- the link eBay shows once one is picked.
        return {"status": "error", "error": "Das Angebot hat mehrere Varianten. Auf eBay die gewünschte Variante auswählen und den Link mit „var=…“ einfügen."}
    if response.status_code != 200:
        return {"status": "error", "error": rest_error(payload, f"HTTP {response.status_code}")[:300]}
    price = payload.get("price") or {}
    shipping = ((payload.get("shippingOptions") or [{}])[0] or {}).get("shippingCost") or {}
    availability = ((payload.get("estimatedAvailabilities") or [{}])[0] or {}).get("estimatedAvailabilityStatus")
    ended = availability == "OUT_OF_STOCK" or (payload.get("itemEndDate") and is_past(payload["itemEndDate"]))
    try:
        amount = round(float(price.get("value")), 2) if price.get("value") is not None else None
        shipping_amount = round(float(shipping.get("value")), 2) if shipping.get("value") is not None else None
    except (TypeError, ValueError):
        amount, shipping_amount = None, None
    return {
        "status": "ended" if ended else "active", "error": "", "title": str(payload.get("title") or "")[:200],
        "price": amount, "currency": str(price.get("currency") or ""), "shipping": shipping_amount,
        "url": str(payload.get("itemWebUrl") or ""), "image_url": str((payload.get("image") or {}).get("imageUrl") or ""),
        "end_date": str(payload.get("itemEndDate") or ""),
    }


def refresh_tracked(connection, rows):
    """Reads the followed listings (rows with id and item_id) from eBay, then stores what came
    back. Nothing is written while eBay is being asked: the first write takes the database's
    write lock until the caller commits, and up to sixty calls of up to 30 s each would hold the
    app's own writes off for longer than they wait."""
    found = []
    for row in rows:
        try:
            fields = fetch_item(connection, row["item_id"])
        except EbayError as error:
            fields = {"status": "error", "error": str(error)[:300]}
        fields["checked_at"] = now_iso()
        found.append((row["id"], fields))
    for tracked_id, fields in found:
        connection.execute(f"UPDATE ebay_tracked_items SET {','.join(f'{key}=?' for key in fields)} WHERE id=?", (*fields.values(), tracked_id))


def store_metric(connection, variant_id, metric, amount, stamp):
    latest = connection.execute(
        "SELECT id,amount,observed_at FROM price_observations WHERE variant_id=? AND provider_id=? AND metric=? ORDER BY observed_at DESC,id DESC LIMIT 1",
        (variant_id, PRICE_PROVIDER, metric),
    ).fetchone()
    if latest and latest[2] == stamp:
        connection.execute("UPDATE price_observations SET amount=? WHERE id=?", (amount, latest[0]))
    elif not latest or latest[1] != amount:
        connection.execute(
            "INSERT INTO price_observations(variant_id,provider_id,metric,amount,currency,observed_at) VALUES(?,?,?,?,'EUR',?)",
            (variant_id, PRICE_PROVIDER, metric, amount, stamp),
        )


def update_card_price(connection, variant_id):
    """The card's "ebay" price from its followed listings: the median of the active ones in EUR
    (item price, without shipping) and the lowest. With no active listing left the last price
    stays as it was; with no listing left at all the price source goes away."""
    rows = connection.execute("SELECT * FROM ebay_tracked_items WHERE variant_id=?", (variant_id,)).fetchall()
    if not rows:
        connection.execute("DELETE FROM price_observations WHERE variant_id=? AND provider_id=?", (variant_id, PRICE_PROVIDER))
        connection.execute("DELETE FROM marketplace_products WHERE variant_id=? AND provider_id=?", (variant_id, PRICE_PROVIDER))
        return
    active = sorted((row for row in rows if row["status"] == "active" and row["price"] and row["currency"] == "EUR"), key=lambda row: row["price"])
    if not active:
        return
    game_id = connection.execute("SELECT game_id FROM variants WHERE id=?", (variant_id,)).fetchone()
    if not game_id:
        return
    stamp = now_iso()
    cheapest = active[0]
    connection.execute(
        """INSERT INTO marketplace_products(provider_id,external_product_id,variant_id,game_id,source_url,match_method,matched_at,attributes)
           VALUES(?,?,?,?,?,'manual',?,?) ON CONFLICT(provider_id,variant_id) DO UPDATE SET
           external_product_id=excluded.external_product_id,source_url=excluded.source_url,attributes=excluded.attributes""",
        (PRICE_PROVIDER, cheapest["item_id"], variant_id, game_id[0], cheapest["url"], stamp, json.dumps({"listings": len(active)})),
    )
    store_metric(connection, variant_id, "trend", round(statistics.median(row["price"] for row in active), 2), stamp)
    store_metric(connection, variant_id, "low", cheapest["price"], stamp)


def tracked_payload(variant_id):
    rows = db().execute("SELECT * FROM ebay_tracked_items WHERE variant_id=? ORDER BY status!='active',price IS NULL,price,id", (variant_id,)).fetchall()
    return {"items": [dict(row) for row in rows], "can_track": is_configured(ebay_config(db()))}


@app.route("/api/variants/<variant_id>/ebay-items", methods=["GET", "POST"])
@login_required
def variant_ebay_items(variant_id):
    if not db().execute("SELECT 1 FROM variants WHERE id=?", (variant_id,)).fetchone():
        return jsonify({"error": "variant not found"}), 404
    if request.method == "GET":
        return jsonify(tracked_payload(variant_id))
    require_config(db())
    item_id = parse_item_id((request.get_json(force=True) or {}).get("url"))
    if not item_id:
        return jsonify({"error": "Das ist kein Link zu einem eBay-Angebot (…/itm/123456789012) und keine Artikelnummer."}), 400
    if db().execute("SELECT COUNT(*) FROM ebay_tracked_items WHERE variant_id=?", (variant_id,)).fetchone()[0] >= TRACKED_PER_CARD:
        return jsonify({"error": f"Pro Karte werden höchstens {TRACKED_PER_CARD} Angebote beobachtet."}), 400
    if db().execute("SELECT 1 FROM ebay_tracked_items WHERE variant_id=? AND item_id=?", (variant_id, item_id)).fetchone():
        return jsonify({"error": "Dieses Angebot wird für diese Karte schon beobachtet."}), 409
    config = ebay_config(db())
    cursor = db().execute(
        "INSERT INTO ebay_tracked_items(variant_id,item_id,url,added_by,created_at) VALUES(?,?,?,?,?)",
        (variant_id, item_id, item_url(config, item_id), user_id(), now_iso()),
    )
    db().commit()
    refresh_tracked(db(), [{"id": cursor.lastrowid, "item_id": item_id}])
    update_card_price(db(), variant_id)
    db().commit()
    return jsonify(tracked_payload(variant_id)), 201


@app.delete("/api/variants/<variant_id>/ebay-items/<item_id>")
@login_required
def remove_variant_ebay_item(variant_id, item_id):
    cursor = db().execute("DELETE FROM ebay_tracked_items WHERE variant_id=? AND item_id=?", (variant_id, item_id))
    if not cursor.rowcount:
        return jsonify({"error": "Angebot nicht gefunden."}), 404
    update_card_price(db(), variant_id)
    db().commit()
    return jsonify(tracked_payload(variant_id))


@app.post("/api/variants/<variant_id>/ebay-items/refresh")
@login_required
def refresh_variant_ebay_items(variant_id):
    require_config(db())
    refresh_tracked(db(), db().execute("SELECT id,item_id FROM ebay_tracked_items WHERE variant_id=?", (variant_id,)).fetchall())
    update_card_price(db(), variant_id)
    db().commit()
    return jsonify(tracked_payload(variant_id))


# ---- Background job (ebay_sync.py) --------------------------------------------------------------

def run_due(connection, tracked_limit=60):
    """What is due: followed listings not read for TRACKED_REFRESH_HOURS (ended ones once a day,
    in case eBay reports them differently later), then every connected account's listings when
    they were last read LISTING_SYNC_MINUTES ago."""
    summary = {"tracked": 0, "accounts": 0, "errors": []}
    config = ebay_config(connection)
    if not is_configured(config):
        return summary
    fresh = (datetime.now(timezone.utc) - timedelta(hours=TRACKED_REFRESH_HOURS)).replace(microsecond=0).isoformat()
    day = (datetime.now(timezone.utc) - timedelta(hours=24)).replace(microsecond=0).isoformat()
    due = connection.execute(
        """SELECT id,item_id,variant_id FROM ebay_tracked_items
           WHERE checked_at IS NULL OR (status!='ended' AND checked_at<?) OR (status='ended' AND checked_at<? AND created_at>?)
           ORDER BY checked_at IS NOT NULL,checked_at LIMIT ?""",
        (fresh, day, (datetime.now(timezone.utc) - timedelta(days=30)).isoformat(), tracked_limit),
    ).fetchall()
    refresh_tracked(connection, [{"id": row[0], "item_id": row[1]} for row in due])
    summary["tracked"] += len(due)
    for variant_id in {row[2] for row in due}:
        update_card_price(connection, variant_id)
    connection.commit()
    if not config["ru_name"]:
        return summary
    stale = (datetime.now(timezone.utc) - timedelta(minutes=LISTING_SYNC_MINUTES)).replace(microsecond=0).isoformat()
    for (uid,) in connection.execute(
        "SELECT user_id FROM ebay_accounts WHERE refresh_token!='' AND (listings_synced_at IS NULL OR listings_synced_at<?)", (stale,),
    ).fetchall():
        try:
            sync_listings(connection, uid)
            summary["accounts"] += 1
        except EbayError as error:
            connection.execute("UPDATE ebay_accounts SET last_error=?,listings_synced_at=? WHERE user_id=?", (str(error), now_iso(), uid))
            connection.commit()
            summary["errors"].append(f"user {uid}: {error}")
    return summary
