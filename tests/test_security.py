"""Session handling, cross-site writes, access to images and SSO account matching."""
import json

from conftest import EMBER8, ophir_cards, query

WRITE = json.dumps({"variant_id": EMBER8, "delta": 1})


def sign_in(client, username="demo", password="wrong", ip="203.0.113.7"):
    return client.post("/login", data={"username": username, "password": password}, environ_base={"REMOTE_ADDR": ip})


def test_password_guessing_is_throttled_per_username(anonymous):
    """Regression: POST /login took any number of guesses, and a fresh database starts with
    admin/admin. Guesses spread over many addresses still count for the one account."""
    limit = ophir_cards.auth.LOGIN_FAILURES_PER_USERNAME
    for attempt in range(limit):
        assert sign_in(anonymous, "demo" if attempt % 2 else "DEMO", ip=f"203.0.113.{attempt}").status_code == 401
    throttled = sign_in(anonymous, password="demo-pass", ip="198.51.100.1")
    assert throttled.status_code == 429 and 0 < int(throttled.headers["Retry-After"]) <= 15 * 60
    assert "Zu viele fehlgeschlagene Anmeldeversuche" in throttled.get_data(as_text=True)
    assert anonymous.get("/api/bootstrap").status_code == 401, "not even the right password is looked at"
    assert query("SELECT COUNT(*) n FROM login_failures")[0]["n"] == limit, "a turned-away attempt does not prolong the wait"

    assert sign_in(anonymous, "admin", "admin", ip="198.51.100.1").status_code == 302, "other accounts sign in as usual"
    query("UPDATE login_failures SET failed_at='2026-01-01T00:00:00+00:00'")
    assert sign_in(ophir_cards.app.test_client(), password="demo-pass").status_code == 302, "the failures expire"


def test_password_guessing_is_throttled_per_address(anonymous):
    for attempt in range(ophir_cards.auth.LOGIN_FAILURES_PER_IP):
        assert sign_in(anonymous, f"user-{attempt}").status_code == 401
    assert sign_in(anonymous, password="demo-pass").status_code == 429
    assert sign_in(anonymous, password="demo-pass", ip="198.51.100.1").status_code == 302, "other addresses sign in as usual"


def test_a_successful_sign_in_forgets_only_its_own_failures(anonymous):
    for _ in range(3):
        sign_in(anonymous, ip="203.0.113.9")
    sign_in(anonymous, ip="198.51.100.1")
    assert sign_in(anonymous, password="demo-pass", ip="198.51.100.1").status_code == 302
    assert [row["ip"] for row in query("SELECT ip FROM login_failures")] == ["203.0.113.9"] * 3, "a guesser elsewhere keeps counting"


def test_session_cookie_is_samesite_lax(anonymous):
    response = anonymous.post("/login", data={"username": "demo", "password": "demo-pass"})
    cookie = response.headers["Set-Cookie"]
    assert "SameSite=Lax" in cookie and "HttpOnly" in cookie


def test_cross_site_writes_are_rejected(client):
    # What a <form> on another website can send: no JSON content type, cookies attached.
    for headers in ({"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"}, {"Origin": "https://evil.example"}):
        response = client.post("/api/collection", data=WRITE, content_type="text/plain", headers=headers)
        assert response.status_code == 403, headers
    assert query("SELECT COUNT(*) n FROM collection_entries")[0]["n"] == 0


def test_own_and_non_browser_writes_pass(client):
    for headers in ({"Sec-Fetch-Site": "same-origin"}, {"Sec-Fetch-Site": "none"}, {"Origin": "http://localhost"}, {}):
        assert client.post("/api/collection", data=WRITE, content_type="application/json", headers=headers).status_code == 200, headers


def test_api_requires_a_session(anonymous):
    assert anonymous.get("/api/bootstrap").status_code == 401
    assert anonymous.post("/api/collection", json={"variant_id": EMBER8, "delta": 1}).status_code == 401
    assert anonymous.get("/api/admin/providers").status_code == 401


def test_admin_api_is_closed_to_normal_users(client):
    assert client.get("/api/admin/providers").status_code == 403


def test_card_images_need_a_login(anonymous, client):
    for url in (f"/art/{EMBER8}.svg", f"/foil-mask/{EMBER8}.webp", "/set-logo/vcard-test", "/game-logo/vcard"):
        assert anonymous.get(url).status_code == 302, url
    assert client.get(f"/art/{EMBER8}.svg").status_code == 200


def test_public_endpoints_stay_public(anonymous):
    for url in ("/health", "/login", "/service-worker.js", "/static/manifest.json"):
        assert anonymous.get(url).status_code == 200, url


def test_image_placeholder_is_not_cached_as_the_real_image(client):
    """Regression: the stand-in for an image that could not be fetched was served immutable for a
    year, which pinned it in browsers and the service worker."""
    response = client.get(f"/art/{EMBER8}.svg")  # the fixture catalogue has no image URLs
    assert response.mimetype == "image/svg+xml"
    assert response.headers["X-Image-Source"] == "placeholder"
    assert "immutable" not in response.headers["Cache-Control"]


def resolve(mode, email, verified=True):
    with ophir_cards.app.app_context():
        row = ophir_cards.auth.resolve_oauth_identity({"account_matching": mode}, "subject-1", email, "Name", email_verified=verified)
        return dict(row) if row else None


def test_sso_links_a_user_by_verified_email():
    query("UPDATE users SET email='demo@example.com' WHERE username='demo'")
    assert resolve("email", "demo@example.com")["username"] == "demo"
    assert query("SELECT oauth_subject s FROM users WHERE username='demo'")[0]["s"] == "subject-1"


def test_sso_does_not_hand_over_or_duplicate_an_account_for_an_unverified_email():
    query("UPDATE users SET email='demo@example.com' WHERE username='demo'")
    for mode in ("email", "auto_provision"):
        assert resolve(mode, "demo@example.com", verified=False) is None, mode
    assert query("SELECT COUNT(*) n FROM users")[0]["n"] == 2
    assert query("SELECT oauth_subject s FROM users WHERE username='demo'")[0]["s"] == ""


def test_sso_links_an_admin_by_email_like_any_other_account():
    query("UPDATE users SET email='admin@example.com' WHERE username='admin'")
    assert resolve("auto_provision", "admin@example.com")["username"] == "admin"
    assert query("SELECT COUNT(*) n FROM users")[0]["n"] == 2, "no second account next to the admin"


def test_sso_auto_provision_creates_a_ready_to_use_account_for_an_unknown_identity():
    created = resolve("auto_provision", "neu@example.com")
    assert (created["username"], created["role"], created["email"]) == ("neu", "user", "neu@example.com")
    lists = query("SELECT COUNT(*) n FROM named_watchlists WHERE user_id=?", (created["id"],))[0]["n"]
    assert lists == query("SELECT COUNT(*) n FROM games")[0]["n"], "a default watchlist for every game"


def test_sso_email_mode_links_but_never_creates():
    assert resolve("email", "ganz-neu@example.com") is None
    assert query("SELECT COUNT(*) n FROM users")[0]["n"] == 2


def test_sso_manual_mode_only_accepts_linked_identities():
    query("UPDATE users SET email='demo@example.com' WHERE username='demo'")
    assert resolve("manual", "demo@example.com") is None
    query("UPDATE users SET oauth_provider='generic', oauth_subject='subject-1' WHERE username='demo'")
    assert resolve("manual", "")["username"] == "demo"


def test_a_failed_sso_login_says_why_in_the_log(anonymous, monkeypatch, caplog):
    """Regression: every failure after the return from the provider ended in the same message on
    the login page and nothing in the log, so a wrong secret could not be told from a network problem."""
    config = {**ophir_cards.config.OAUTH_CONFIG_DEFAULTS, "enabled": True, "client_id": "id", "client_secret": "secret"}
    monkeypatch.setattr(ophir_cards.auth, "resolve_oauth_config", lambda: config)

    def refuse(*args):
        raise ophir_cards.auth.OAuthConfigError("invalid_client: Client authentication failed")

    monkeypatch.setattr(ophir_cards.auth, "exchange_code", refuse)
    with anonymous.session_transaction() as session:
        session["oauth_state"], session["oauth_code_verifier"] = "state-1", "verifier"
    with caplog.at_level("WARNING"):
        response = anonymous.get("/oauth/callback?code=abc&state=state-1")
    assert response.status_code == 302 and response.headers["Location"].endswith("/login?error=provider_error")
    assert "token exchange" in caplog.text and "invalid_client" in caplog.text and "/oauth/callback" in caplog.text
    assert "secret" not in caplog.text.replace("invalid_client", "") and "abc" not in caplog.text


def id_token(claims):
    import base64
    part = lambda value: base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()
    return f'{part({"alg": "RS256"})}.{part(claims)}.signature'


SSO_CONFIG = {"enabled": True, "client_id": "ophir-cards", "client_secret": "secret", "account_matching": "email"}


def sso_callback(anonymous, monkeypatch, token, userinfo):
    import oauth_client

    monkeypatch.setattr(ophir_cards.auth, "resolve_oauth_config", lambda: {**ophir_cards.config.OAUTH_CONFIG_DEFAULTS, **SSO_CONFIG})
    monkeypatch.setattr(ophir_cards.auth, "exchange_code", lambda *args: token)

    def fetch(config, token):
        if isinstance(userinfo, Exception):
            raise userinfo
        return userinfo

    monkeypatch.setattr(ophir_cards.auth, "fetch_userinfo", fetch)
    with anonymous.session_transaction() as session:
        session["oauth_state"], session["oauth_code_verifier"] = "state-1", "verifier"
    return anonymous.get("/oauth/callback?code=abc&state=state-1"), oauth_client


def test_sso_login_works_when_the_provider_refuses_the_userinfo_request(anonymous, monkeypatch, caplog):
    """Regression: Authentik answered the userinfo request with 403 although the token exchange
    had succeeded; the ID token that came with the tokens already says who signed in."""
    import time

    query("UPDATE users SET email='demo@example.com' WHERE username='demo'")
    token = {"access_token": "at", "id_token": id_token({"sub": "abc-123", "email": "demo@example.com", "email_verified": True, "aud": "ophir-cards", "exp": time.time() + 300})}
    refusal = ophir_cards.auth.OAuthConfigError("Userinfo-Endpunkt antwortet mit 403: Forbidden")
    with caplog.at_level("WARNING"):
        response, _ = sso_callback(anonymous, monkeypatch, token, refusal)
    assert response.status_code == 302 and response.headers["Location"].endswith("/")
    assert anonymous.get("/api/bootstrap").get_json()["user"]["username"] == "demo"
    assert query("SELECT oauth_subject s FROM users WHERE username='demo'")[0]["s"] == "abc-123"
    assert "userinfo request failed" in caplog.text and "403" in caplog.text


def test_sso_userinfo_wins_over_the_id_token_and_no_claims_at_all_fail(anonymous, monkeypatch):
    import time

    query("UPDATE users SET email='demo@example.com' WHERE username='demo'")
    token = {"access_token": "at", "id_token": id_token({"sub": "from-id-token", "aud": "ophir-cards", "exp": time.time() + 300})}
    response, _ = sso_callback(anonymous, monkeypatch, token, {"sub": "from-userinfo", "email": "demo@example.com", "email_verified": True})
    assert response.headers["Location"].endswith("/")
    assert query("SELECT oauth_subject s FROM users WHERE username='demo'")[0]["s"] == "from-userinfo"

    fresh = ophir_cards.app.test_client()
    refused, _ = sso_callback(fresh, monkeypatch, {"access_token": "at"}, ophir_cards.auth.OAuthConfigError("403"))
    assert refused.headers["Location"].endswith("/login?error=provider_error")


def test_sso_only_counts_an_email_the_provider_says_it_verified():
    """Google sends email_verified true (its older endpoints the string "true"); Authentik from
    2025.10 on sends false unless a scope mapping vouches for the address."""
    def verified(email="a@example.com", **claims):
        return ophir_cards.auth.email_is_verified({"email": "a@example.com", **claims}, email)
    assert verified(email_verified=True) and verified(email_verified="true") and verified(email_verified="True")
    for claims in ({}, {"email_verified": None}, {"email_verified": False}, {"email_verified": "false"}, {"email_verified": 1}, {"email_verified": "yes"}):
        assert not verified(**claims), claims
    assert not verified("admin@example.com", upn="admin@example.com", email_verified=True), "vouches for the email claim, not for another one"


def test_sso_does_not_mix_the_id_tokens_verification_with_userinfos_address(anonymous, monkeypatch):
    import time

    query("UPDATE users SET email='admin@example.com' WHERE username='admin'")
    token = {"access_token": "at", "id_token": id_token({"sub": "attacker", "email": "own@example.com", "email_verified": True, "aud": "ophir-cards", "exp": time.time() + 300})}
    response, _ = sso_callback(anonymous, monkeypatch, token, {"sub": "attacker", "email": "admin@example.com"})
    assert response.headers["Location"].endswith("/login?error=no_account")


def test_sso_uses_the_id_tokens_verified_address_when_userinfo_names_none(anonymous, monkeypatch):
    import time

    query("UPDATE users SET email='demo@example.com' WHERE username='demo'")
    token = {"access_token": "at", "id_token": id_token({"sub": "abc", "email": "demo@example.com", "email_verified": True, "aud": "ophir-cards", "exp": time.time() + 300})}
    sso_callback(anonymous, monkeypatch, token, {"sub": "abc"})
    assert query("SELECT oauth_subject s FROM users WHERE username='demo'")[0]["s"] == "abc"


def test_sso_makes_no_second_account_for_an_unverified_address_in_use(anonymous, monkeypatch):
    query("UPDATE users SET email='admin@example.com', oauth_provider='generic', oauth_subject='the-admin' WHERE username='admin'")
    accounts = query("SELECT COUNT(*) n FROM users")
    response, _ = sso_callback(anonymous, monkeypatch, {"access_token": "at"}, {"sub": "attacker", "email": "admin@example.com", "email_verified": False})
    assert response.headers["Location"].endswith("/login?error=no_account") and query("SELECT COUNT(*) n FROM users") == accounts


def test_a_correct_sign_in_does_not_wait_for_the_write_lock(anonymous):
    """A catalogue import may hold the lock for a while; a sign-in without failures only reads."""
    import sqlite3

    lock = sqlite3.connect(ophir_cards.config.DB_PATH)
    lock.execute("BEGIN IMMEDIATE")
    try:
        assert sign_in(anonymous, password="demo-pass").status_code == 302
    finally:
        lock.rollback()
        lock.close()


def test_sso_without_email_verified_does_not_take_over_an_account(anonymous, monkeypatch):
    """Regression: a provider that sends no email_verified claim at all counted as having verified
    the address, so anyone who could set that address at the provider got the matching account."""
    query("UPDATE users SET email='admin@example.com' WHERE username='admin'")
    response, _ = sso_callback(anonymous, monkeypatch, {"access_token": "at"}, {"sub": "attacker", "email": "admin@example.com"})
    assert response.headers["Location"].endswith("/login?error=no_account")
    assert query("SELECT oauth_subject s FROM users WHERE username='admin'")[0]["s"] == ""
    assert anonymous.get("/api/bootstrap").status_code == 401


def test_an_id_token_for_someone_else_or_out_of_date_is_not_used():
    import time

    import oauth_client

    config, soon = {"client_id": "ophir-cards"}, time.time() + 300
    claims = lambda **changes: oauth_client.id_token_claims(config, {"id_token": id_token({"sub": "s", "aud": "ophir-cards", "exp": soon, **changes})})
    assert claims()["sub"] == "s"
    assert claims(aud=["other", "ophir-cards"])["sub"] == "s"
    assert claims(aud="another-client") == {} and claims(exp=time.time() - 5) == {} and claims(exp="never") == {}
    assert oauth_client.id_token_claims(config, {"id_token": "not.a-token"}) == {}
    assert oauth_client.id_token_claims(config, {"id_token": "a.%%%.c"}) == {}
    assert oauth_client.id_token_claims(config, {"access_token": "only"}) == {} and oauth_client.id_token_claims(config, "plain") == {}


def test_a_server_without_its_own_secret_key_does_not_start(monkeypatch):
    import pytest

    from ophir_cards.web import DEVELOPMENT_SECRET_KEY, require_secret_key

    for unusable in (DEVELOPMENT_SECRET_KEY, "", "<no value>"):
        monkeypatch.setitem(ophir_cards.app.config, "SECRET_KEY", unusable)
        with pytest.raises(SystemExit):
            require_secret_key()
        require_secret_key(debug=True)  # the local debug server only warns
    monkeypatch.setitem(ophir_cards.app.config, "SECRET_KEY", "a-long-random-key-of-this-server")
    require_secret_key()


def test_sso_credentials_from_the_environment_replace_the_stored_ones(admin, monkeypatch):
    stored = {"enabled": False, "provider_name": "Authentik", "client_id": "old", "client_secret": "old-secret",
              "discovery_url": "https://old.example/.well-known/openid-configuration", "account_matching": "email"}
    query("INSERT INTO app_settings(key,value) VALUES('oauth_config',?)", (json.dumps(stored),))
    assert admin.get("/api/admin/oauth").get_json()["source"] == "database"

    monkeypatch.setenv("OAUTH_CLIENT_ID", "ophir")
    monkeypatch.setenv("OAUTH_CLIENT_SECRET", "from-vault")
    monkeypatch.setenv("OAUTH_DISCOVERY_URL", "<no value>")  # what the template renders for a missing key
    shown = admin.get("/api/admin/oauth").get_json()
    assert shown["source"] == "environment" and shown["enabled"] is True
    assert shown["client_id"] == "ophir" and shown["client_secret_set"] and "client_secret" not in shown
    assert shown["discovery_url"] == stored["discovery_url"], "a key missing in Vault keeps the stored value"
    assert shown["provider_name"] == "Authentik" and shown["account_matching"] == "email"
    with ophir_cards.app.test_request_context():
        assert ophir_cards.auth.resolve_oauth_config()["client_secret"] == "from-vault"

    # The form still saves what is not the environment's, and nothing that is.
    assert admin.post("/api/admin/oauth", json={**stored, "provider_name": "Ophir SSO", "client_id": "typed", "client_secret": "typed", "enabled": False}).status_code == 200
    saved = json.loads(query("SELECT value FROM app_settings WHERE key='oauth_config'")[0]["value"])
    assert saved["provider_name"] == "Ophir SSO"
    assert (saved["client_id"], saved["client_secret"], saved["enabled"]) == ("old", "old-secret", False)
