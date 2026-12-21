import asyncio
import json
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event, get_ident
from urllib.parse import parse_qsl, urlsplit

import anyio
import httpx
import jwt
import pytest
from conftest import (
    ACCOUNT,
    API,
    CALLBACK,
    CANONICAL_API,
    DOCUMENT,
    INSTALLATION,
    PRINTER,
    issued,
    oauth,
    pem,
    result,
)
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa

from cloudprint_sdk import (
    APIError,
    Application,
    AsyncApplication,
    AsyncBearerClient,
    AsyncCloudPrint,
    BearerClient,
    CloudPrint,
    InvalidResponse,
    Onboarding,
    SigningError,
    TokenCache,
    callbacks,
)

GATEWAY = "https://gateway.example.test:8443"
CUSTOM_AUDIENCE = "https://service.example.test:9443"


def unexpected(request):
    pytest.fail(f"Unexpected {request.method} request")


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"api_url": "https://gateway.example.test"},
        {"api_url": GATEWAY},
        {"audience_origin": CUSTOM_AUDIENCE},
        {
            "api_url": GATEWAY,
            "audience_origin": CUSTOM_AUDIENCE,
            "account_url": "https://accounts.example.test:7443",
        },
    ],
)
@pytest.mark.parametrize("partner", [True, False])
async def test_application_audience_is_independent_of_http_origin(sdk, options, partner):
    token_path = f"/developer-api/v1/app-installations/{INSTALLATION}/access-tokens"
    path = "/partner-api/v1/accounts" if partner else token_path
    audience_origin = options.get("audience_origin", CANONICAL_API)
    audience = audience_origin + ("/partner-api/v1" if partner else token_path)

    def respond(request):
        assert str(request.url) == options.get("api_url", CANONICAL_API) + path
        claims = jwt.decode(
            request.headers["Authorization"].removeprefix("Bearer "),
            sdk.key.public_key(),
            algorithms=["RS256"],
            audience=audience,
        )
        assert claims["aud"] == audience
        if partner:
            return httpx.Response(200, json={"data": [], "next_cursor": None})
        return httpx.Response(200, json=issued())

    cls = AsyncApplication if sdk.asynchronous else Application
    app = await sdk.enter(
        cls(
            client_id="app",
            key_id="kid",
            private_key=pem(sdk.key),
            transport=httpx.MockTransport(respond),
            **options,
        )
    )
    consent = app.authorization_url(
        redirect_uri=CALLBACK, state="state", permissions=["printers:read"]
    )
    account = options.get("account_url", "https://my.cloudprint.me")
    assert consent.startswith(account + "/app/installations/new?")
    if partner:
        await result(app.managed_accounts.list())
    else:
        await result(app.installation(INSTALLATION.upper()).access_token())


async def test_shared_cache_separates_credentials_origins_and_grants(sdk):
    cache = TokenCache()
    tokens = []

    def issue(request):
        token = f"opaque-{len(tokens)}"
        tokens.append(token)
        if request.url.path == "/oauth/token":
            scope = dict(parse_qsl(request.content.decode())).get("scope", "agents:read")
            return httpx.Response(200, json=oauth(token, scope))
        installation = request.url.path.split("/")[-2]
        return httpx.Response(
            200, json=issued(installation, json.loads(request.content).get("permissions"), token)
        )

    async def account(**kwargs):
        client = await sdk.account(issue, token_cache=cache, **kwargs)
        return (await result(client.access_token())).access_token.get_secret_value()

    scopes = ["agents:read", "printers:read"]
    first = await account(scopes=scopes)
    assert await account(scopes=scopes[::-1]) == first
    scoped = [
        first,
        await account(),
        await account(scopes=["printers:read"]),
        await account(scopes=scopes, client_secret="another"),
        await account(scopes=scopes, client_id="another"),
        await account(scopes=scopes, api_url=API + ":8443"),
    ]

    async def installed(installation=INSTALLATION, permissions=None, **kwargs):
        app = await sdk.application(issue, token_cache=cache, **kwargs)
        client = app.installation(installation, permissions=permissions)
        return (await result(client.access_token())).access_token.get_secret_value()

    initial = await installed()
    assert await installed(INSTALLATION.upper()) == initial
    assert await installed(audience_origin=CANONICAL_API) == initial
    separate = await installed(audience_origin=CUSTOM_AUDIENCE)
    assert separate != initial
    assert await installed(audience_origin=CUSTOM_AUDIENCE + "/") == separate
    assert await installed() == initial
    scoped.extend(
        [
            initial,
            separate,
            await installed(ACCOUNT),
            await installed(permissions=["printers:read"]),
            await installed(key_id="rotated"),
            await installed(client_id="new"),
            await installed(api_url=API + ":8443"),
            await installed(private_key=pem(rsa.generate_private_key(65537, 2048))),
        ]
    )
    assert scoped == tokens and len(set(scoped)) == len(scoped)


async def test_no_reuse_near_expiry(sdk):
    tokens = iter(["short", "long"])
    client = await sdk.account(lambda _: httpx.Response(200, json=oauth(next(tokens), ttl=30)))
    assert (await result(client.access_token())).access_token.get_secret_value() == "short"
    assert (await result(client.access_token())).access_token.get_secret_value() == "long"


@pytest.mark.parametrize(
    "bad",
    [
        {"installation_id": ACCOUNT},
        {"account_id": " "},
        {"account_id": "not-a-uuid"},
        {"token_type": "Basic"},
        {"access_token": "a\rb"},
        {"expires_in": 0},
        {"permissions": ["print_jobs:write"]},
        {"permissions": []},
        {"permissions": ["printers:read", "printers:read"]},
    ],
)
async def test_bad_token_never_reaches_resource(sdk, bad):
    def issue(request):
        assert request.url.path.endswith("/access-tokens")
        return httpx.Response(200, json=issued() | bad)

    app = await sdk.application(issue)
    printing = app.installation(INSTALLATION, permissions=["printers:read"])
    with pytest.raises(InvalidResponse):
        await result(printing.printers.list())


async def test_replay_preserves_body_and_key_and_stops_at_second_401(sdk):
    requests = []
    tokens = iter(("one", "two", "three"))

    def handle(request):
        if request.url.path == "/oauth/token":
            return httpx.Response(200, json=oauth(next(tokens)))
        requests.append(request)
        return httpx.Response(401)

    client = await sdk.account(handle)
    with pytest.raises(APIError) as error:
        await result(
            client.print_jobs.from_url(
                printer_id=PRINTER,
                url="https://files.test/a.pdf",
                idempotency_key="receipt-1",
                copies=2,
            )
        )
    assert error.value.status_code == 401
    first, second = requests
    assert first.headers["Authorization"] == "Bearer one"
    assert second.headers["Authorization"] == "Bearer two"
    assert first.content == second.content
    assert first.headers["Idempotency-Key"] == second.headers["Idempotency-Key"] == "receipt-1"
    assert (await result(client.access_token())).access_token.get_secret_value() == "three"


async def test_rejected_installation_token_gets_new_assertion(sdk):
    assertions = []

    def handle(request):
        if request.url.path.endswith("/access-tokens"):
            assert json.loads(request.content) == {}
            assertions.append(
                jwt.decode(
                    request.headers["Authorization"][7:],
                    sdk.key.public_key(),
                    algorithms=["RS256"],
                    audience=CANONICAL_API + request.url.path,
                )["jti"]
            )
            return httpx.Response(200, json=issued(token=str(len(assertions))))
        if request.headers["Authorization"] == "Bearer 1":
            return httpx.Response(401)
        assert request.headers["Authorization"] == "Bearer 2"
        return httpx.Response(200, json={"agents": [], "next_cursor": None})

    client = (await sdk.application(handle)).installation(INSTALLATION)
    assert (await result(client.agents.list())).items == ()
    assert len(set(assertions)) == 2


async def test_installation_does_not_replay_a_write_under_another_account(sdk):
    accounts = iter([ACCOUNT, DOCUMENT, ACCOUNT])
    writes = []

    def respond(request):
        if request.url.path.endswith("/access-tokens"):
            account = next(accounts)
            token = issued(token=account, permissions=["print_jobs:write"])
            return httpx.Response(200, json=token | {"account_id": account})
        writes.append(request)
        return httpx.Response(401)

    client = (await sdk.application(respond)).installation(INSTALLATION)
    with pytest.raises(InvalidResponse):
        await result(
            client.print_jobs.create(
                printer_id=PRINTER, document_id=DOCUMENT, idempotency_key="invoice"
            )
        )
    assert len(writes) == 1
    assert (await result(client.access_token())).account_id == ACCOUNT


async def test_installation_rejects_a_switched_account_from_shared_cache(sdk, monkeypatch):
    cache = TokenCache()
    accounts = iter([ACCOUNT, DOCUMENT, ACCOUNT])

    def respond(request):
        account = next(accounts)
        return httpx.Response(200, json=issued(token=account) | {"account_id": account})

    first = (await sdk.application(respond, token_cache=cache)).installation(INSTALLATION)
    second = (await sdk.application(respond, token_cache=cache)).installation(INSTALLATION)
    assert (await result(first.access_token())).account_id == ACCOUNT
    now = time.monotonic()
    with monkeypatch.context() as clock:
        clock.setattr(time, "monotonic", lambda: now + 3600)
        assert (await result(second.access_token())).account_id == DOCUMENT
        with pytest.raises(InvalidResponse):
            await result(first.access_token())
        assert (await result(first.access_token())).account_id == ACCOUNT


def test_late_401_does_not_evict_a_new_shared_token():
    cache = TokenCache()
    sent = Event()
    renewed = Event()
    tokens = iter(("first", "second"))

    def handle(request):
        if request.url.path == "/oauth/token":
            return httpx.Response(200, json=oauth(next(tokens)))
        if request.headers["Authorization"] == "Bearer first":
            if request.headers["X-Request-Id"] == "slow":
                sent.set()
                assert renewed.wait(5)
            return httpx.Response(401)
        assert request.headers["Authorization"] == "Bearer second"
        return httpx.Response(200, json={"printers": [], "next_cursor": None})

    def client(name):
        return CloudPrint(
            client_id="a",
            client_secret="b",
            token_cache=cache,
            request_id=name,
            transport=httpx.MockTransport(handle),
        )

    with client("slow") as slow, client("fast") as fast, ThreadPoolExecutor(1) as pool:
        future = pool.submit(slow.printers.list)
        assert sent.wait(5)
        try:
            assert fast.printers.list().items == ()
        finally:
            renewed.set()
        assert future.result(timeout=5).items == ()


async def test_concurrent_async_calls_share_token():
    count = 0

    async def issue(request):
        nonlocal count
        count += 1
        await asyncio.sleep(0)
        return httpx.Response(200, json=oauth())

    async with AsyncCloudPrint(
        client_id="a", client_secret="b", transport=httpx.MockTransport(issue)
    ) as client:
        await asyncio.gather(*(client.access_token() for _ in range(10)))
    assert count == 1


async def test_invalid_credentials_and_partner_errors_are_not_retried(sdk):
    calls = []

    def reject(request):
        calls.append(request.url.path)
        return httpx.Response(401, json={"error": "invalid_client", "error_description": "bad key"})

    client = await sdk.account(reject)
    app = await sdk.application(reject)
    for call in (client.me, app.usage):
        with pytest.raises(APIError) as exc:
            await result(call())
        assert (exc.value.error, exc.value.description) == ("invalid_client", "bad key")
    assert calls == ["/oauth/token", "/partner-api/v1/usage"]


def test_consent_and_browser_callbacks(key):
    state = "a +/=&🖨"
    redirect = "http://[::1]:8000/callback?shop=42"
    with Application(
        client_id="app",
        key_id="kid",
        private_key=pem(key),
        transport=httpx.MockTransport(unexpected),
    ) as app:
        url = app.authorization_url(
            redirect_uri=redirect, state=state, permissions=["agents:read", "printers:read"]
        )
    assert url.startswith("https://my.cloudprint.me/app/installations/new?")
    assert dict(parse_qsl(urlsplit(url).query)) == dict(
        client_id="app", redirect_uri=redirect, state=state, permissions="agents:read printers:read"
    )
    for action in ("installed", "permissions_updated"):
        query = dict(state=state, setup_action=action, installation_id=INSTALLATION.upper())
        assert callbacks.installation(query, expected_state=state) == INSTALLATION
    assert (
        callbacks.installation(dict(state=state, setup_action="cancelled"), expected_state=state)
        is None
    )
    assert (
        callbacks.onboarding(
            dict(state=state, result="ready", agent_id=ACCOUNT), expected_state=state
        )
        == ACCOUNT
    )
    assert callbacks.onboarding(dict(state=state, result="expired"), expected_state=state) is None


@pytest.mark.parametrize(
    "query",
    [
        {},
        {"state": "wrong", "result": "expired", "setup_action": "cancelled"},
        {"state": ["saved"]},
        {"state": "saved", "result": "ready", "setup_action": "installed"},
        {"state": "saved", "setup_action": "unknown", "result": "unknown"},
        {
            "state": "saved",
            "result": "ready",
            "agent_id": "x",
            "setup_action": "installed",
            "installation_id": "x",
        },
    ],
)
def test_callback_rejects_bad_state_ids_and_unknown_results(query):
    for callback in (callbacks.installation, callbacks.onboarding):
        with pytest.raises(ValueError) as exc:
            callback(query, expected_state="saved")
        assert "saved" not in repr(exc.value)


@pytest.mark.parametrize(
    "uri,state",
    [
        ("http://example.test", "x"),
        ("https://*.example.test/return", "x"),
        ("https://shop.example.test:70000/return", "x"),
        ("https://shop.example.test:bad/return", "x"),
        (CALLBACK + "é" * 1024, "x"),
        (CALLBACK + "?agent.id=other", "x"),
        (CALLBACK + "#fragment", "x"),
        (CALLBACK + "?%73tate=", "x"),
        (CALLBACK + "?agent_id=other", "x"),
        (CALLBACK + "?result", "x"),
        (CALLBACK, "é" * 257),
        (CALLBACK, "a\nb"),
        (CALLBACK, ""),
    ],
)
def test_invalid_onboarding(uri, state):
    with pytest.raises(ValueError):
        Onboarding(uri, state)


def test_wrong_private_key_type_or_size():
    for value in (
        b"secret",
        pem(ec.generate_private_key(ec.SECP256R1())),
        pem(rsa.generate_private_key(65537, 1024)),
    ):
        with pytest.raises(ValueError) as exc:
            Application(client_id="app", key_id="kid", private_key=value)
        assert value.decode() not in str(exc.value)


async def test_implicit_grants_still_require_valid_installation_permissions(sdk):
    def issue(request):
        return httpx.Response(200, json=issued() | {"permissions": []})

    client = (await sdk.application(issue)).installation(INSTALLATION)
    with pytest.raises(InvalidResponse):
        await result(client.access_token())


async def test_account_context_validates_both_authorization_modes(sdk):
    context = {
        "account_id": ACCOUNT,
        "account_name": "Shop",
        "authorization_mode": "app_installation",
        "installation_id": INSTALLATION,
        "application_id": PRINTER,
        "application_name": "ERP",
        "permissions": ["printers:read"],
    }

    def respond(request):
        if request.url.path.endswith("/access-tokens"):
            return httpx.Response(200, json=issued())
        return httpx.Response(200, json=context)

    client = (await sdk.application(respond)).installation(INSTALLATION)
    assert (await result(client.me())).permissions == ("printers:read",)
    context.pop("permissions")
    with pytest.raises(InvalidResponse):
        await result(client.me())


async def test_single_pass_scopes_cannot_reuse_a_full_access_token(sdk):
    cache = TokenCache()

    def issue(request):
        form = dict(parse_qsl(request.content.decode()))
        scope = form.get("scope", "printers:read print_jobs:write")
        return httpx.Response(200, json=oauth(scope=scope))

    full = await sdk.account(issue, token_cache=cache)
    assert "print_jobs:write" in (await result(full.access_token())).scope
    limited = await sdk.account(issue, scopes=iter(["printers:read"]), token_cache=cache)
    assert (await result(limited.access_token())).scope == "printers:read"

    app = await sdk.application(unexpected)
    with pytest.raises(ValueError):
        app.installation(INSTALLATION, permissions=iter(()))


async def test_cached_token_reports_remaining_lifetime_and_refreshes(sdk, monkeypatch):
    tokens = iter(["initial", "refreshed"])
    client = await sdk.account(lambda _: httpx.Response(200, json=oauth(next(tokens), ttl=900)))
    # Whole seconds keep the expected remaining lifetime exact across clock boundaries.
    now = 1_000.0
    with monkeypatch.context() as clock:
        clock.setattr(time, "monotonic", lambda: now)
        original = await result(client.access_token())
        now += 600
        cached = await result(client.access_token())
        now += 270
        refreshed = await result(client.access_token())
    assert original.expires_in == 900
    assert cached.access_token == original.access_token
    assert cached.expires_in == 300
    assert refreshed.access_token.get_secret_value() == "refreshed"
    assert refreshed.expires_in == 900


@pytest.mark.parametrize("options", [{}, {"audience_origin": CUSTOM_AUDIENCE}])
async def test_remote_signer_signs_fresh_assertions_and_isolates_cache(sdk, options):
    cache = TokenCache()
    claims = []
    signing_threads = []
    current = get_ident()

    def sign(payload):
        signing_threads.append(get_ident())
        return sdk.key.sign(payload, padding.PKCS1v15(), hashes.SHA256())

    def send(request):
        token = request.headers["Authorization"].removeprefix("Bearer ")
        path = request.url.path
        assert str(request.url) == GATEWAY + path
        origin = options.get("audience_origin", CANONICAL_API)
        audience = origin + ("/partner-api/v1" if path.endswith("/accounts") else path)
        assert jwt.get_unverified_header(token) == {"kid": "kid", "typ": "JWT", "alg": "RS256"}
        assertion = jwt.decode(
            token,
            sdk.key.public_key(),
            algorithms=["RS256"],
            audience=audience,
            issuer="app",
            subject="app",
        )
        assert assertion["exp"] - assertion["iat"] == 120
        claims.append(assertion["jti"])
        if path.endswith("/accounts"):
            return httpx.Response(200, json={"data": [], "next_cursor": None})
        return httpx.Response(200, json=issued(token=f"access-{len(claims)}"))

    async def application():
        return await sdk.application(
            send, private_key=None, signer=sign, token_cache=cache, api_url=GATEWAY, **options
        )

    app = await application()
    await result(app.managed_accounts.list())
    await result(app.managed_accounts.list())
    client = app.installation(INSTALLATION)
    token = await result(client.access_token())
    assert (await result(client.access_token())).access_token == token.access_token
    other = await application()
    rotated = await result(other.installation(INSTALLATION).access_token())
    assert rotated.access_token != token.access_token
    assert len(set(claims)) == len(claims) == 4
    assert all((thread != current) == sdk.asynchronous for thread in signing_threads)


@pytest.mark.parametrize("failure", ["exception", "not-bytes", "empty", "short"])
async def test_signing_failure_is_private_and_never_sent(sdk, failure, caplog):
    def sign(payload):
        if failure == "exception":
            raise RuntimeError("sensitive provider failure")
        return {"not-bytes": "sensitive", "empty": b"", "short": b"sensitive"}[failure]

    app = await sdk.application(unexpected, private_key=None, signer=sign)
    for call in (app.usage, app.installation(INSTALLATION).access_token):
        with pytest.raises(SigningError) as raised:
            await result(call())
        assert raised.value.__context__ is None
        assert "sensitive" not in repr(raised.value) + str(raised.value) + caplog.text


async def test_application_requires_one_signing_method(sdk):
    async def invalid(payload):
        return b""

    for options in (
        {"signer": bytes},
        {"private_key": None},
        {"private_key": None, "signer": 42},
        {"private_key": None, "signer": invalid},
        {"key_id": " "},
    ):
        with pytest.raises(ValueError):
            await sdk.application(unexpected, **options)


async def test_bearer_client_never_exchanges_or_retries_a_token(sdk, caplog):
    calls = []

    def respond(request):
        calls.append(request.url.path)
        assert request.headers["X-Request-Id"] == "fixed"
        if request.url.path.endswith("/printers"):
            assert request.headers["Authorization"] == "Bearer alternate"
            return httpx.Response(200, json={"printers": [], "next_cursor": None})
        assert request.headers["Authorization"] == "Bearer token.private+/=="
        assert request.headers["Idempotency-Key"] == "once"
        return httpx.Response(401, json={"error_description": "token.private"})

    cls = AsyncBearerClient if sdk.asynchronous else BearerClient
    options = dict(transport=httpx.MockTransport(respond), request_id="fixed", api_url=API)
    client = await sdk.enter(cls(access_token="token.private+/==", **options))
    other = await sdk.enter(cls(access_token="alternate", **options))
    with pytest.raises(APIError) as raised:
        await result(
            client.print_jobs.create(
                printer_id=PRINTER, document_id=DOCUMENT, idempotency_key="once"
            )
        )
    assert raised.value.status_code == 401
    assert not hasattr(client, "access_token")
    assert not (await result(other.printers.list())).items
    assert calls == ["/api/v1/print-jobs", "/api/v1/printers"]
    assert "token.private" not in repr(client) + repr(raised.value) + caplog.text


@pytest.mark.parametrize("value", [None, "", "Bearer abc", "bad\r\nX: y", "⛔", "a,b", "=foo"])
async def test_bearer_input_validation(sdk, value):
    cls = AsyncBearerClient if sdk.asynchronous else BearerClient
    with pytest.raises(ValueError):
        cls(access_token=value, transport=httpx.MockTransport(unexpected))


async def test_cross_account_context_fails_closed(sdk):
    context = {
        "account_id": ACCOUNT,
        "account_name": "Shop",
        "authorization_mode": "app_installation",
        "installation_id": INSTALLATION,
        "application_id": PRINTER,
        "application_name": "ERP",
        "permissions": ["printers:read"],
    }

    def send(request):
        if request.url.path == "/oauth/token":
            return httpx.Response(200, json=oauth())
        if request.url.path.endswith("/access-tokens"):
            return httpx.Response(200, json=issued())
        return httpx.Response(200, json=context)

    with pytest.raises(InvalidResponse):
        await result((await sdk.account(send)).me())
    client = (await sdk.application(send)).installation(INSTALLATION)
    for field in ("account_id", "installation_id"):
        actual = context[field]
        context[field] = PRINTER
        with pytest.raises(InvalidResponse):
            await result(client.me())
        context[field] = actual


@pytest.mark.parametrize("partner", [True, False])
async def test_expired_assertion_never_leaves_the_client(sdk, monkeypatch, partner):
    now = int(time.time())
    monkeypatch.setattr(time, "time", lambda: now)

    def slow_signer(message):
        nonlocal now
        now += 120
        return sdk.key.sign(message, padding.PKCS1v15(), hashes.SHA256())

    app = await sdk.application(unexpected, private_key=None, signer=slow_signer)
    call = app.usage if partner else app.installation(INSTALLATION).access_token
    with pytest.raises(SigningError):
        await result(call())


@pytest.mark.parametrize(
    "origin",
    [
        "https://api.example.test:65536",
        "https://api.example.test:0",
        API + "/",
        API + "?query",
        "https://user@api.example.test",
    ],
)
async def test_invalid_application_origin_cannot_reach_signer(sdk, origin):
    with pytest.raises(ValueError):
        await sdk.application(unexpected, private_key=None, signer=unexpected, api_url=origin)


@pytest.mark.parametrize(
    "origin",
    [
        "",
        "http://service.example.test",
        "https://user@service.example.test",
        "https://service.example.test:0",
        "https://service.example.test:65536",
        CUSTOM_AUDIENCE + "/partner-api/v1",
        CUSTOM_AUDIENCE + "//",
        CUSTOM_AUDIENCE + "?key=value",
        CUSTOM_AUDIENCE + "#fragment",
    ],
)
async def test_invalid_audience_origin_fails_before_signing(sdk, origin):
    with pytest.raises(ValueError):
        await sdk.application(
            unexpected, private_key=None, signer=unexpected, audience_origin=origin
        )


async def test_isolated_token_cache_eviction(sdk):
    with pytest.raises(ValueError):
        TokenCache(max_size=0)
    cache = TokenCache(max_size=2)
    issued_for = []

    def issue(request):
        name = dict(parse_qsl(request.content.decode()))["client_id"]
        issued_for.append(name)
        return httpx.Response(200, json=oauth(token=name))

    for name in ("a", "b", "a", "c", "a", "b"):
        client = await sdk.account(issue, token_cache=cache, client_id=name)
        token = await result(client.access_token())
        assert token.access_token.get_secret_value() == name
    assert issued_for == ["a", "b", "c", "b"]


async def test_cancellation_during_signing_prevents_managed_account_write(key):
    with anyio.CancelScope() as scope:

        def sign(message):
            signature = key.sign(message, padding.PKCS1v15(), hashes.SHA256())
            anyio.from_thread.run_sync(scope.cancel)
            return signature

        async with AsyncApplication(
            client_id="app", key_id="kid", signer=sign, transport=httpx.MockTransport(unexpected)
        ) as app:
            await app.managed_accounts.create(
                external_customer_id="customer",
                name="Shop",
                onboarding=Onboarding(CALLBACK, "state"),
                idempotency_key="setup",
            )
    assert scope.cancelled_caught


async def test_closed_application_cannot_issue_or_reuse_tokens(sdk):
    signatures = []

    def sign(payload):
        signatures.append(True)
        return sdk.key.sign(payload, padding.PKCS1v15(), hashes.SHA256())

    app = await sdk.application(
        lambda _: httpx.Response(200, json=issued()), private_key=None, signer=sign
    )
    client = app.installation(INSTALLATION)
    await result(client.access_token())
    if sdk.asynchronous:
        await app.aclose()
    else:
        app.close()
    with pytest.raises(RuntimeError, match="closed"):
        await result(app.usage())
    assert len(signatures) == 1
    with pytest.raises(RuntimeError, match="closed"):
        await result(client.access_token())


@pytest.mark.parametrize("mismatch", ["client", "scopes", "permissions"])
async def test_context_must_match_the_authorized_client_and_grants(sdk, mismatch):
    exchanges = []
    installed = mismatch == "permissions"
    context = {
        "account_id": ACCOUNT,
        "account_name": "Shop",
        "authorization_mode": "app_installation" if installed else "client_credentials",
        "installation_id": INSTALLATION if installed else None,
    }
    if installed:
        context.update(application_id=PRINTER, application_name="App", permissions=["agents:read"])
    else:
        context.update(
            client_app_id=PRINTER if mismatch == "client" else DOCUMENT,
            client_app_name="Shop",
            scopes=["agents:read"] if mismatch == "scopes" else ["printers:read"],
        )

    def respond(request):
        if request.url.path.endswith("/me"):
            return httpx.Response(200, json=context)
        exchanges.append(request.url.path)
        return httpx.Response(200, json=issued() if installed else oauth())

    if installed:
        client = (await sdk.application(respond)).installation(INSTALLATION)
    else:
        client = await sdk.account(respond, client_id=DOCUMENT)
    with pytest.raises(InvalidResponse):
        await result(client.me())
    await result(client.access_token())
    assert len(exchanges) == 2


async def test_malformed_bearer_from_token_endpoint_stays_local(sdk):
    def respond(request):
        if request.url.path != "/oauth/token":
            unexpected(request)
        return httpx.Response(200, json=oauth("malformed,token"))

    client = await sdk.account(respond)
    with pytest.raises(InvalidResponse):
        await result(client.printers.list())


async def test_bearer_context_requires_a_valid_account_id(sdk):
    context = {
        "account_id": "invalid",
        "account_name": "Shop",
        "authorization_mode": "client_credentials",
        "installation_id": None,
        "client_app_id": DOCUMENT,
        "client_app_name": "Shop",
        "scopes": ["printers:read"],
    }
    cls = AsyncBearerClient if sdk.asynchronous else BearerClient
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=context))
    client = await sdk.enter(cls(access_token="synthetic", transport=transport))
    with pytest.raises(InvalidResponse):
        await result(client.me())
