"""Send real HTTPX requests through both clients, checking the complete OpenAPI surface."""

import base64
import json
import logging
from email.parser import BytesParser
from email.policy import default
from urllib.parse import parse_qsl

import httpx
import jwt
import pytest
from conftest import (
    ACCOUNT,
    AGENT,
    API,
    CALLBACK,
    CANONICAL_API,
    DOCUMENT,
    ENROLLMENT,
    INSTALLATION,
    JOB,
    PRINTER,
    RELATIONSHIP,
    issued,
    oauth,
    result,
)
from jsonschema import Draft202012Validator, FormatChecker

from cloudprint_sdk import InvalidResponse, Onboarding

FILENAME = "CloudPrint Setup.exe"
CLIENT_ID = "0198b5c4-5ca1-7000-8000-000000000009"
SETUP = "https://connect.example.test/setup#token=single-use"
PERMISSIONS = ["printers:read"]
PAGING = {"limit": 5, "cursor": ACCOUNT}
OPTIONS = {
    "copies": 2,
    "intent": "shipping_label",
    "media_width_mm": 58,
    "media_height_mm": 40,
    "dpi": 203,
    "offset_x_mm": -0.5,
    "offset_y_mm": 1,
    "margin_top_mm": 2,
    "margin_bottom_mm": 0,
    "margin_left_mm": 1,
    "margin_right_mm": 0,
    "orientation": "portrait",
    "color_mode": "monochrome",
    "duplex_mode": "simplex",
    "scale_mode": "fit",
}


def operations(spec):
    ids = dict(
        installationId=INSTALLATION,
        relationshipId=RELATIONSHIP,
        agentId=AGENT,
        enrollmentId=ENROLLMENT,
        printJobId=JOB,
        filename=FILENAME,
    )
    for path, methods in spec["paths"].items():
        for method, operation in methods.items():
            actions = [""]
            for parameter in operation.get("parameters", []):
                if parameter.get("name") == "action":
                    actions = parameter["schema"]["enum"]
            for action in actions:
                yield (method.upper(), path.format(**ids, action=action)), operation


def sample(spec, schema, field=None):
    """Fill all fields, including nested printer capabilities, with synthetic JSON."""
    if "$ref" in schema:
        return sample(spec, spec["components"]["schemas"][schema["$ref"].split("/")[-1]], field)
    if "allOf" in schema:
        combined = {}
        for part in schema["allOf"]:
            combined.update(sample(spec, part))
        return combined
    if "properties" in schema:
        return {name: sample(spec, prop, name) for name, prop in schema["properties"].items()}
    if "items" in schema:
        return [sample(spec, schema["items"])]
    overrides = {
        "agent_id": AGENT,
        "agent_enrollment_id": ENROLLMENT,
        "account_id": ACCOUNT,
        "external_customer_id": "shop/1",
        "cloudprint_account_id": ACCOUNT,
        "installation_id": INSTALLATION,
        "printer_id": PRINTER,
        "relationship_id": RELATIONSHIP,
        "document_id": DOCUMENT,
        "print_job_id": JOB,
        "status": "active" if "active" in schema.get("enum", []) else None,
        "agent_onboarding_url": SETUP,
        "period": "2026-10",
        "sha256": "0" * 64,
        "filename": FILENAME,
        "download_url": "/download",
        "next_cursor": ACCOUNT,
    }
    if overrides.get(field) is not None:
        return overrides[field]
    if schema.get("format") == "uuid":
        return ACCOUNT
    if schema.get("format") == "date-time":
        return "2026-10-09T12:00:00Z"
    if "enum" in schema:
        return schema["enum"][0]
    if schema.get("example") is not None:
        return schema["example"]
    kind = schema["type"]
    if isinstance(kind, list):
        kind = kind[0]
    return {"integer": 1, "number": 1.5, "boolean": True, "string": "value"}[kind]


def multipart(request):
    content_type = request.headers["Content-Type"]
    message = BytesParser(policy=default).parsebytes(
        f"Content-Type: {content_type}\r\n\r\n".encode() + request.content
    )
    return {p.get_param("name", header="Content-Disposition"): p for p in message.iter_parts()}


def validate(spec, schema, data):
    Draft202012Validator(
        {**schema, "components": spec["components"]}, format_checker=FormatChecker()
    ).validate(data)


def check_body(spec, operation, request):
    content = operation["requestBody"]["content"]
    mime = request.headers["Content-Type"].split(";")[0]
    schema = content[mime]["schema"]
    if mime == "application/x-www-form-urlencoded":
        data = dict(parse_qsl(request.content.decode()))
        assert data == dict(
            grant_type="client_credentials",
            client_id=CLIENT_ID,
            client_secret="a +&=",
            scope="printers:read",
        )
    elif mime == "multipart/form-data":
        parts = multipart(request)
        assert parts["file"].get_filename() == "label.zpl"
        assert parts["file"].get_content_type() == "application/octet-stream"
        data = {name: part.get_payload(decode=True).decode() for name, part in parts.items()}
        assert data == dict(file="^XA^XZ", document_format="raw", document_raw_language="zpl")
    else:
        data = json.loads(request.content)
        key = request.headers.get("Idempotency-Key")
        if request.url.path.startswith("/developer-api/"):
            assert data == {"permissions": PERMISSIONS} and key is None
        elif key in ("setup", "invite"):
            assert data["agent_onboarding"] == {"return_uri": CALLBACK, "state": key + "-state"}
            if key == "setup":
                assert data["external_customer_id"] == "shop/1"
                assert data["permissions"] == PERMISSIONS
                assert data["name"] == "Shop"
            else:
                assert data["replaces_enrollment_id"] == ENROLLMENT
                assert data["name"] == "Desk"
        else:
            fields = {
                "stored": {"document_id": DOCUMENT},
                "raw": dict(
                    document_base64="XlhBXlha",
                    document_format="raw",
                    document_raw_language="zpl",
                    document_filename="label.zpl",
                ),
                "file": dict(
                    document_base64=base64.b64encode(b"%PDF-1.7").decode(),
                    document_format="pdf",
                    document_filename="invoice.pdf",
                ),
                "url": dict(
                    document_url="https://files.example.test/a.pdf",
                    document_format="pdf",
                    document_filename="a.pdf",
                ),
            }
            assert data == dict(printer_id=PRINTER, **fields[key], **OPTIONS)
        model = spec["components"]["schemas"][schema["$ref"].split("/")[-1]]
        assert data.keys() <= model["properties"].keys()
    validate(spec, schema, data)


async def test_public_api(sdk, spec, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    routes = dict(operations(spec))
    calls = []
    nonces = set()

    def respond(request):
        path = request.url.path
        route = (request.method, path)
        op = routes[route]
        calls.append(route)
        assert str(request.url).startswith(API + "/")
        assert request.headers["X-Request-Id"] == "order-42"
        auth = request.headers.get("authorization")
        if path.startswith("/api/v1/"):
            assert auth == ("Bearer issued" if nonces else "Bearer oauth")
        elif path.startswith(("/partner-api/", "/developer-api/")):
            aud = CANONICAL_API + ("/partner-api/v1" if path.startswith("/partner-api/") else path)
            assert auth.startswith("Bearer ")
            token = auth.removeprefix("Bearer ")
            assert jwt.get_unverified_header(token)["kid"] == "kid"
            claims = jwt.decode(
                token,
                sdk.key.public_key(),
                algorithms=["RS256"],
                audience=aud,
                issuer="app",
                subject="app",
            )
            assert claims["aud"] == aud and 0 < claims["exp"] - claims["iat"] <= 300
            assert claims["jti"] and claims["jti"] not in nonces
            nonces.add(claims["jti"])
        else:
            assert auth is None
        params = dict(request.url.params)
        if op["operationId"].startswith("list") and not path.endswith("/releases"):
            if "external_customer_id" in params:
                assert params == {"external_customer_id": "shop/1", "limit": "5"}
            else:
                assert params == {"limit": "5", "cursor": ACCOUNT}
        elif path.endswith("/usage"):
            assert params == {"period": "2026-10"}
        else:
            assert not params
        if "requestBody" in op:
            check_body(spec, op, request)
        else:
            assert not request.content
        code = next(c for c in op["responses"] if c.startswith("2"))
        if code == "204":
            return httpx.Response(204)
        content = op["responses"][code]["content"]
        if "application/octet-stream" in content:
            assert request.headers["Accept"] == "application/octet-stream"
            assert request.url.raw_path.endswith(b"/CloudPrint%20Setup.exe")
            return httpx.Response(200, content=b"binary\0")
        schema = content["application/json"]["schema"]
        if path == "/oauth/token":
            data = oauth()
        elif path.endswith("/access-tokens"):
            data = issued()
        else:
            data = sample(spec, schema)
            if path.endswith("/me"):
                data.update(installation_id=None, client_app_id=CLIENT_ID, scopes=PERMISSIONS)
            if "external_customer_id" in params:
                data["next_cursor"] = None
        validate(spec, schema, data)
        return httpx.Response(int(code), json=data)

    client = await sdk.account(
        respond, client_id=CLIENT_ID, request_id="order-42", scopes=PERMISSIONS
    )
    assert (await result(client.me())).account_id == ACCOUNT
    printers = await result(client.printers.list(**PAGING))
    assert printers.next_cursor == ACCOUNT
    assert printers.items[0].capabilities.language_profiles[0].language == "tspl"
    assert printers.items[0].endpoint.system_print_available
    assert (await result(client.agents.list(**PAGING))).items[0].update.status == "up_to_date"
    label = tmp_path / "label.zpl"
    label.write_bytes(b"^XA^XZ")
    doc = await result(client.documents.upload(label, language="zpl"))
    assert doc.id == DOCUMENT
    jobs = client.print_jobs
    job = await result(
        jobs.create(printer_id=PRINTER, document_id=doc.id, idempotency_key="stored", **OPTIONS)
    )
    assert job.id == JOB
    assert not (await result(jobs.get(job.id))).is_terminal
    assert (await result(jobs.list(**PAGING))).items[0].id == JOB
    pdf = tmp_path / "invoice.pdf"
    pdf.write_bytes(b"%PDF-1.7")
    await result(jobs.from_file(printer_id=PRINTER, file=pdf, idempotency_key="file", **OPTIONS))
    await result(
        jobs.from_base64(
            printer_id=PRINTER,
            document_base64="XlhBXlha",
            filename="label.zpl",
            language="zpl",
            idempotency_key="raw",
            **OPTIONS,
        )
    )
    await result(
        jobs.from_url(
            printer_id=PRINTER,
            url="https://files.example.test/a.pdf",
            filename="a.pdf",
            idempotency_key="url",
            **OPTIONS,
        )
    )

    app = await sdk.application(respond, request_id="order-42")
    printing = app.installation(INSTALLATION.upper(), permissions=PERMISSIONS)
    assert (await result(printing.access_token())).account_id == ACCOUNT
    assert (await result(printing.printers.list(**PAGING))).items[0].id == PRINTER
    accounts = app.managed_accounts
    account = await result(
        accounts.create(
            external_customer_id="shop/1",
            name="Shop",
            onboarding=Onboarding(CALLBACK, "setup-state"),
            idempotency_key="setup",
            permissions=PERMISSIONS,
        )
    )
    assert account.agent_onboarding_url.get_secret_value() == SETUP
    assert (
        (await result(accounts.list(limit=5, external_customer_id="shop/1")))
        .items[0]
        .is_ready_to_print
    )
    assert (await result(accounts.list(**PAGING))).next_cursor == ACCOUNT
    assert (await result(accounts.get(RELATIONSHIP))).is_ready_to_print
    invitations = accounts.invitations(RELATIONSHIP)
    invite = await result(
        invitations.create(
            onboarding=Onboarding(CALLBACK, "invite-state"),
            idempotency_key="invite",
            name="Desk",
            replaces_enrollment_id=ENROLLMENT,
        )
    )
    assert invite.id == ENROLLMENT
    for secret in (account, invite):
        assert (
            "single-use" not in repr(secret) + str(secret) + secret.model_dump_json() + caplog.text
        )
    assert (await result(invitations.get(invite.id))).status == "pending"
    assert (await result(invitations.list(**PAGING))).items[0].id == ENROLLMENT
    assert await result(invitations.revoke(invite.id)) is None
    agents = accounts.agents(RELATIONSHIP)
    assert (await result(agents.list(**PAGING))).items[0].id == AGENT
    assert await result(agents.revoke(AGENT)) is None
    for change in (accounts.suspend, accounts.resume, accounts.close):
        assert (await result(change(RELATIONSHIP))).relationship_id == RELATIONSHIP
    assert (await result(app.usage("2026-10"))).period == "2026-10"
    downloads = await sdk.downloads(respond, request_id="order-42")
    installer = (await result(downloads.releases())).releases[0].installers[0]
    chunks = await sdk.enter(downloads.download(installer.filename))
    data = [c async for c in chunks] if sdk.asynchronous else list(chunks)
    assert b"".join(data) == b"binary\0"
    assert set(calls) == set(routes)
    assert calls.count(("POST", "/oauth/token")) == 1


async def test_managed_account_replay_keeps_exact_payload_and_signs_again(sdk, spec):
    calls = []

    def respond(request):
        calls.append(request)
        model = spec["components"]["schemas"]["PartnerManagedAccount"]
        return httpx.Response(201 if len(calls) == 1 else 200, json=sample(spec, model))

    app = await sdk.application(respond)
    provisioning = dict(
        external_customer_id="shop/1",
        name="Shop",
        onboarding=Onboarding(CALLBACK, "saved-state"),
        idempotency_key="k" * 200,
    )
    first = await result(app.managed_accounts.create(**provisioning))
    second = await result(app.managed_accounts.create(**provisioning))
    assert first == second
    original, replay = calls
    assert original.content == replay.content and "permissions" not in json.loads(replay.content)
    assert original.headers["Idempotency-Key"] == replay.headers["Idempotency-Key"] == "k" * 200
    assert original.headers["Authorization"] != replay.headers["Authorization"]


async def test_onboarding_alone_does_not_confer_print_readiness(sdk, spec):
    data = sample(spec, spec["components"]["schemas"]["PartnerManagedAccountView"])
    data["onboarding_status"] = "ready"
    app = await sdk.application(lambda _: httpx.Response(200, json=data))
    accounts = app.managed_accounts
    for field in ("online_agent_count", "online_printer_count"):
        data["health"][field] = 0
        assert not (await result(accounts.get(RELATIONSHIP))).is_ready_to_print
        data["health"][field] = 1
    data["status"] = "suspended"
    assert not (await result(accounts.get(RELATIONSHIP))).is_ready_to_print


async def test_terminal_job_statuses(sdk, spec):
    data = sample(spec, spec["components"]["schemas"]["PrintJob"])

    def respond(request):
        return httpx.Response(200, json=oauth() if request.url.path == "/oauth/token" else data)

    client = await sdk.account(respond)
    for status in spec["components"]["schemas"]["PrintJob"]["properties"]["status"]["enum"]:
        data["status"] = status
        job = await result(client.print_jobs.get(JOB))
        assert job.is_terminal == (status in {"printed", "failed", "cancelled"})


@pytest.mark.parametrize("source", ["url", "base64"])
async def test_print_replay_matches_the_stored_printer_uuid(sdk, spec, source):
    stored = sample(spec, spec["components"]["schemas"]["PrintJob"])
    sent = []

    def respond(request):
        if request.url.path == "/oauth/token":
            return httpx.Response(200, json=oauth())
        assert request.headers["Idempotency-Key"] == "invoice"
        body = json.loads(request.content)
        # A replay compares the request string with the normalized ID of the stored job.
        if sent and body["printer_id"] != stored["printer_id"]:
            return httpx.Response(409)
        sent.append(request.content)
        return httpx.Response(201, json=stored)

    jobs = (await sdk.account(respond)).print_jobs
    for _ in range(2):
        if source == "url":
            job = await result(
                jobs.from_url(
                    printer_id=PRINTER.upper(),
                    url="https://files.example.test/invoice.pdf",
                    idempotency_key="invoice",
                )
            )
        else:
            job = await result(
                jobs.from_base64(
                    printer_id=PRINTER.upper(),
                    document_base64="JVBERi0xLjc=",
                    idempotency_key="invoice",
                )
            )
        assert job.id == JOB
    assert len(sent) == 2 and sent[0] == sent[1]


@pytest.mark.parametrize("field", ["printer_id", "document_id"])
async def test_print_does_not_accept_an_unrelated_job_or_resubmit(sdk, spec, field):
    submitted = []

    def respond(request):
        if request.url.path == "/oauth/token":
            return httpx.Response(200, json=oauth())
        submitted.append(request)
        job = sample(spec, spec["components"]["schemas"]["PrintJob"])
        job[field] = ACCOUNT
        return httpx.Response(201, json=job)

    jobs = (await sdk.account(respond)).print_jobs
    with pytest.raises(InvalidResponse):
        await result(
            jobs.create(printer_id=PRINTER, document_id=DOCUMENT, idempotency_key="invoice")
        )
    assert len(submitted) == 1


@pytest.mark.parametrize(
    "operation",
    ["provision", "exact", "get", "suspend", "invitation", "job"],
)
async def test_resource_identity_mismatch_fails_closed(sdk, spec, operation):
    def respond(request):
        if request.url.path == "/oauth/token":
            return httpx.Response(200, json=oauth())
        model = {
            "provision": "PartnerManagedAccount",
            "exact": "PartnerManagedAccountPage",
            "get": "PartnerManagedAccountView",
            "suspend": "PartnerManagedAccount",
            "invitation": "PartnerAgentEnrollment",
            "job": "PrintJob",
        }[operation]
        data = sample(spec, spec["components"]["schemas"][model])
        if operation == "exact":
            data["data"][0]["external_customer_id"] = "other"
            data["next_cursor"] = None
        elif operation == "provision":
            data["external_customer_id"] = "other"
        elif operation == "invitation":
            data["agent_enrollment_id"] = DOCUMENT
        elif operation == "job":
            data["print_job_id"] = DOCUMENT
        else:
            data["relationship_id"] = DOCUMENT
        return httpx.Response(200, json=data)

    accounts = (await sdk.application(respond)).managed_accounts
    client = await sdk.account(respond)
    calls = {
        "provision": lambda: accounts.create(
            external_customer_id="shop",
            name="Shop",
            onboarding=Onboarding(CALLBACK, "state"),
            idempotency_key="once",
        ),
        "exact": lambda: accounts.list(external_customer_id="shop"),
        "get": lambda: accounts.get(RELATIONSHIP),
        "suspend": lambda: accounts.suspend(RELATIONSHIP),
        "invitation": lambda: accounts.invitations(RELATIONSHIP).get(ENROLLMENT),
        "job": lambda: client.print_jobs.get(JOB),
    }
    with pytest.raises(InvalidResponse) as raised:
        await result(calls[operation]())
    assert SETUP not in repr(raised.value)


@pytest.mark.parametrize("duplicate", [True, False])
async def test_exact_lookup_cannot_return_multiple_customers_or_a_cursor(sdk, spec, duplicate):
    page = sample(spec, spec["components"]["schemas"]["PartnerManagedAccountPage"])
    if duplicate:
        page["data"] *= 2
        page["next_cursor"] = None
    app = await sdk.application(lambda _: httpx.Response(200, json=page))
    with pytest.raises(InvalidResponse):
        await result(app.managed_accounts.list(external_customer_id="shop/1"))
