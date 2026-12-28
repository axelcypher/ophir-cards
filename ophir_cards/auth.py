"""Signing in: local passwords and the optional OAuth/OIDC provider. With the shared sign-in of the
Ophir apps (ophir_cards/shared_auth.py) a slave sends all of it to the master, and the master
serves it under the auth path of the shared host."""

import json
import math
import os
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash

from catalog_provider_contract import slug
from secret_files import secret
from oauth_client import OAuthConfigError, build_authorization_request, exchange_code, extract_identity, fetch_userinfo, id_token_claims

from .config import OAUTH_CONFIG_DEFAULTS, OAUTH_CONFIG_PATH, OAUTH_ENVIRONMENT, OAUTH_PROVIDER_KEY, jload, now_iso
from .web import app, db
from .schema import ensure_user_lists
from .shared_auth import next_target, signs_in_elsewhere, start_page, to_auth_path, with_query


def oauth_environment():
    """The client credentials and discovery URL the environment supplies, once OAUTH_CLIENT_ID is
    set; {} otherwise. Each may come as a file, too (OAUTH_CLIENT_SECRET_FILE, see secret_files.py). A value a secrets template rendered for a key missing in Vault ("<no value>")
    counts as unset."""
    values = {field: secret(name).strip() for field, name in OAUTH_ENVIRONMENT.items()}
    values = {field: value for field, value in values.items() if value and value != "<no value>"}
    return values if values.get("client_id") else {}


def resolve_oauth_config():
    # File wins whenever it's mounted -- the Admin UI shows those fields read-only in that
    # case (see api_admin_oauth). Without a mounted file, settings live in app_settings and
    # are read fresh on every call (no in-process caching of this dict) so an Admin UI save
    # takes effect on the very next login click, no restart needed. Client credentials in the
    # environment (OAUTH_CLIENT_ID, ...) replace those of app_settings and switch SSO on; the
    # rest (button label, endpoints, claims, account matching) stays with the Admin UI.
    path = Path(OAUTH_CONFIG_PATH)
    if path.is_file():
        try:
            file_config = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            file_config = {}
        return {**OAUTH_CONFIG_DEFAULTS, **file_config, "source": "file"}
    row = db().execute("SELECT value FROM app_settings WHERE key='oauth_config'").fetchone()
    stored = jload(row["value"], {}) if row else {}
    environment = oauth_environment()
    if environment:
        return {**OAUTH_CONFIG_DEFAULTS, **stored, **environment, "enabled": True, "source": "environment",
                "environment_fields": sorted(environment)}
    return {**OAUTH_CONFIG_DEFAULTS, **stored, "source": "database"}


OAUTH_ERROR_MESSAGES = {
    "not_configured": "Single Sign-On ist auf diesem Server nicht aktiviert.",
    "state_mismatch": "Die Anmeldeanfrage ist abgelaufen oder ungültig. Bitte erneut versuchen.",
    "provider_error": "Der Identity Provider hat die Anmeldung abgelehnt oder ist nicht erreichbar.",
    "no_account": "Kein Konto bei Ophir Cards ist mit dieser Identität verknüpft. Bitte zuerst mit Benutzername/Passwort anmelden und das Konto in den Einstellungen unter „Single Sign-On“ verbinden.",
    "already_linked": "Diese SSO-Identität ist bereits mit einem anderen Konto verknüpft.",
}


def unique_username_from(candidate):
    base = slug(candidate) or "user"
    username, suffix = base, 1
    while db().execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
        suffix += 1
        username = f"{base}-{suffix}"
    return username


def email_is_verified(claims, email):
    """Whether the provider has verified `email`, the address the account is matched by. Only a provider that says so has vouched for the address: OIDC's email_verified true, as
    Google sends it (its older endpoints as the string "true"). Authentik sends false from 2025.10
    on unless a scope mapping vouches for it; a provider that sends nothing proves nothing.
    The claim speaks for the standard "email" claim alone, not for another one set as email_claim."""
    if not email or str(claims.get("email") or "").strip().lower() != email.strip().lower():
        return False
    verified = claims.get("email_verified")
    return verified is True or (isinstance(verified, str) and verified.lower() == "true")


def resolve_oauth_identity(config, subject, email, display_name, email_verified=False):
    """Walks the account-matching chain for a login (not link) OAuth callback and
    returns the matched/created users row, or None if no account could be resolved.
    Order is cumulative: exact identity match always applies; email-matching and
    auto-provisioning are opt-in escalations controlled by account_matching."""
    connection = db()
    matched = connection.execute(
        "SELECT * FROM users WHERE oauth_provider=? AND oauth_subject=?", (OAUTH_PROVIDER_KEY, subject),
    ).fetchone()
    if matched:
        return matched
    mode = config.get("account_matching") or "manual"
    if mode in ("email", "auto_provision") and email:
        candidate = connection.execute(
            "SELECT * FROM users WHERE oauth_subject='' AND lower(email)=lower(?)", (email,),
        ).fetchone()
        known = candidate or connection.execute("SELECT 1 FROM users WHERE lower(email)=lower(?)", (email,)).fetchone()
        if known and not email_verified:
            # An address the provider has not verified proves nothing about who is logging in.
            # Neither is the existing account handed over, nor a second account created next to
            # it under the same address.
            return None
        if candidate:
            connection.execute(
                "UPDATE users SET oauth_provider=?, oauth_subject=? WHERE id=?", (OAUTH_PROVIDER_KEY, subject, candidate["id"]),
            )
            connection.commit()
            return connection.execute("SELECT * FROM users WHERE id=?", (candidate["id"],)).fetchone()
    if mode == "auto_provision":
        username = unique_username_from(email.split("@")[0] if email else display_name or subject)
        connection.execute(
            "INSERT INTO users(username,display_name,password_hash,role,created_at,email,oauth_provider,oauth_subject) VALUES(?,?,?,?,?,?,?,?)",
            (username, display_name or username, "", "user", now_iso(), email, OAUTH_PROVIDER_KEY, subject),
        )
        ensure_user_lists(connection, connection.execute("SELECT id FROM users WHERE oauth_provider=? AND oauth_subject=?", (OAUTH_PROVIDER_KEY, subject)).fetchone()["id"])
        connection.commit()
        return connection.execute(
            "SELECT * FROM users WHERE oauth_provider=? AND oauth_subject=?", (OAUTH_PROVIDER_KEY, subject),
        ).fetchone()
    return None


# Password guessing: after this many failed sign-ins within the window, for one username or from
# one address, further attempts are turned away without looking at the password, until the oldest
# of them has left the window. Per username catches guesses spread over many addresses, per address
# one client trying many usernames. Behind a proxy every client has the proxy's address unless
# TRUST_PROXY_HEADERS is set.
LOGIN_FAILURE_WINDOW = timedelta(minutes=15)
LOGIN_FAILURES_PER_USERNAME = 10
LOGIN_FAILURES_PER_IP = 30


def login_window_start():
    return (datetime.now(timezone.utc) - LOGIN_FAILURE_WINDOW).replace(microsecond=0).isoformat()


def login_retry_after(connection, ip, username):
    """Seconds until a sign-in from `ip` for `username` is looked at again; 0 = now."""
    since, now = login_window_start(), datetime.now(timezone.utc)
    wait = 0
    for column, value, limit in (("username", username, LOGIN_FAILURES_PER_USERNAME), ("ip", ip, LOGIN_FAILURES_PER_IP)):
        # The limit-th most recent failure: once it has left the window, there is room again.
        row = connection.execute(
            f"SELECT failed_at FROM login_failures WHERE {column}=? AND failed_at>? ORDER BY failed_at DESC LIMIT 1 OFFSET ?",
            (value, since, limit - 1),
        ).fetchone()
        if row:
            free_at = datetime.fromisoformat(row["failed_at"]) + LOGIN_FAILURE_WINDOW
            wait = max(wait, 1, math.ceil((free_at - now).total_seconds()))
    return wait


def forget_login_failures(connection, ip, username):
    """Writes only when there is something to forget, and never makes a correct sign-in fail: a
    catalogue import may be holding the write lock."""
    if not connection.execute("SELECT 1 FROM login_failures WHERE ip=? AND username=? LIMIT 1", (ip, username)).fetchone():
        return
    try:
        connection.execute("DELETE FROM login_failures WHERE ip=? AND username=?", (ip, username))
        connection.commit()
    except sqlite3.OperationalError as error:
        connection.rollback()
        app.logger.warning("Failed sign-ins could not be cleared: %s", error)


def record_login_failure(connection, ip, username):
    try:
        connection.execute("DELETE FROM login_failures WHERE failed_at<=?", (login_window_start(),))
        connection.execute("INSERT INTO login_failures(ip,username,failed_at) VALUES(?,?,?)", (ip, username, now_iso()))
        connection.commit()
    except sqlite3.OperationalError as error:
        # Locked for longer than busy_timeout (10 s): that wait slows guessing down well enough.
        connection.rollback()
        app.logger.warning("A failed sign-in could not be counted: %s", error)


@app.route("/login", methods=["GET", "POST"])
def login():
    if signs_in_elsewhere():
        return to_auth_path("/login", request.values.get("next"))
    oauth_config = resolve_oauth_config()
    oauth_context = {
        "oauth_enabled": oauth_config["enabled"], "oauth_provider_name": oauth_config["provider_name"],
    }
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        connection = db()
        # Counted in lower case ("Admin" is a guess at admin too) and cut short, so a huge field
        # cannot bloat the table.
        ip, counted_name = request.remote_addr or "", username.lower()[:200]
        wait = login_retry_after(connection, ip, counted_name)
        if wait:
            minutes = math.ceil(wait / 60)
            error = f"Zu viele fehlgeschlagene Anmeldeversuche. Bitte in {minutes} {'Minute' if minutes == 1 else 'Minuten'} erneut versuchen."
            return render_template("login.html", error=error, **oauth_context), 429, {"Retry-After": str(wait)}
        row = connection.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
        if row and row["password_hash"] and check_password_hash(row["password_hash"], password):
            # Only this address's own typos are forgiven: a guesser elsewhere keeps counting.
            forget_login_failures(connection, ip, counted_name)
            session.clear()
            session["user_id"], session["signed_in_at"] = row["id"], int(time.time())
            return redirect(next_target())
        record_login_failure(connection, ip, counted_name)
        return render_template("login.html", error="Benutzername oder Passwort ist nicht korrekt.", **oauth_context), 401
    if session.get("user_id"):
        return redirect(next_target())
    error = OAUTH_ERROR_MESSAGES.get(request.args.get("error"))
    return render_template("login.html", error=error, **oauth_context)


def oauth_failure_redirect(link_flow, error_code, target=None):
    # An already-authenticated user hitting this from the Settings "Verbinden" button never sees
    # /login (it immediately bounces anyone with a session straight to "/") -- routing those
    # failures there would silently swallow the error. Send them to "/" with a query flag the SPA
    # itself reads and toasts (see init() in static/js/main.js) instead. A genuine logged-out login attempt
    # still gets the server-rendered banner on /login as before.
    target = target or start_page()
    if link_flow:
        return redirect(with_query(target, oauth_error=error_code))
    return redirect(login_url(error=error_code, target=target))


def login_url(error, target):
    """The sign-in page with an error, keeping where the sign-in was to end unless that is the
    start page anyway."""
    return url_for("login", error=error, **({"next": target} if target != start_page() else {}))


@app.get("/oauth/login")
def oauth_login():
    if signs_in_elsewhere():
        # One redirect URI for every Ophir app on the host: <auth path>/oauth/callback.
        return to_auth_path("/oauth/login", request.args.get("next"))
    config = resolve_oauth_config()
    link_flow = bool(session.get("user_id"))
    target = next_target()
    if not config["enabled"]:
        return oauth_failure_redirect(link_flow, "not_configured", target)
    try:
        auth_url, state, code_verifier = build_authorization_request(config, url_for("oauth_callback", _external=True))
    except OAuthConfigError as error:
        app.logger.warning("SSO login could not be started: %s", error)
        return oauth_failure_redirect(link_flow, "provider_error", target)
    session["oauth_state"] = state
    session["oauth_code_verifier"] = code_verifier
    # Where the round trip ends: the page that started it (a slave's start page, Settings).
    session["oauth_next"] = target
    # Only set (and only ever trusted) when the browser already carries an authenticated
    # session -- marks this round trip on the callback as "link this identity to my
    # current account" (started from Settings) rather than "log me in as whoever this
    # identity resolves to" (started from the logged-out /login page).
    session["oauth_link_user_id"] = session.get("user_id")
    return redirect(auth_url)


@app.get("/oauth/callback")
def oauth_callback():
    config = resolve_oauth_config()
    link_user_id = session.pop("oauth_link_user_id", None)
    expected_state = session.pop("oauth_state", None)
    code_verifier = session.pop("oauth_code_verifier", None)
    target = session.pop("oauth_next", None) or start_page()
    if not config["enabled"] or not expected_state or request.args.get("state") != expected_state:
        return oauth_failure_redirect(link_user_id, "state_mismatch", target)
    code = request.args.get("code")
    if not code:
        return oauth_failure_redirect(link_user_id, "provider_error", target)
    # The login page only says "the provider refused or cannot be reached". Which step failed and
    # what the provider answered goes to the log -- without it a wrong client secret, an
    # unreachable token endpoint and a missing claim all look the same.
    step = "token exchange"
    try:
        redirect_uri = url_for("oauth_callback", _external=True)
        token = exchange_code(config, redirect_uri, code, code_verifier)
        step = "userinfo request"
        # An OIDC provider states who signed in twice: in the ID token that comes with the tokens,
        # and at its userinfo endpoint. Either is enough; a provider that refuses the second
        # request (Authentik does for some provider setups) must not make the login fail.
        claims = id_token_claims(config, token)
        try:
            userinfo = fetch_userinfo(config, token)
            if "email" in userinfo and userinfo["email"] != claims.get("email"):
                claims.pop("email_verified", None)  # it spoke for the ID token's address
            claims = {**claims, **userinfo}
        except OAuthConfigError as error:
            if not claims.get(config.get("subject_claim") or "sub"):
                raise
            app.logger.warning("SSO: the userinfo request failed, using the ID token's claims instead: %s", error)
        step = "reading the identity"
        subject, email, display_name = extract_identity(config, claims)
    except OAuthConfigError as error:
        app.logger.warning("SSO login failed at the %s (redirect URI %s): %s", step, url_for("oauth_callback", _external=True), error)
        return oauth_failure_redirect(link_user_id, "provider_error", target)

    connection = db()
    if link_user_id:
        conflict = connection.execute(
            "SELECT id FROM users WHERE oauth_provider=? AND oauth_subject=? AND id!=?", (OAUTH_PROVIDER_KEY, subject, link_user_id),
        ).fetchone()
        if conflict:
            return oauth_failure_redirect(link_user_id, "already_linked", target)
        connection.execute(
            "UPDATE users SET oauth_provider=?, oauth_subject=?, email=CASE WHEN email='' THEN ? ELSE email END WHERE id=?",
            (OAUTH_PROVIDER_KEY, subject, email, link_user_id),
        )
        connection.commit()
        session["user_id"] = link_user_id
        return redirect(with_query(target, linked="1"))

    matched = resolve_oauth_identity(config, subject, email, display_name, email_verified=email_is_verified(claims, email))
    if not matched:
        return redirect(login_url(error="no_account", target=target))
    session.clear()
    session["user_id"], session["signed_in_at"] = matched["id"], int(time.time())
    return redirect(target)


@app.post("/logout")
def logout():
    if signs_in_elsewhere():
        return to_auth_path("/logout", request.values.get("next"))
    # In master mode the end of the session also takes back the host-wide sign-in (shared_auth.py).
    session.clear()
    return redirect(next_target() if request.values.get("next") else url_for("login"))
