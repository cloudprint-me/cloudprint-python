"""Run published Python examples with synthetic inputs and in-memory HTTPX responses."""

import hashlib
import json
import re
import runpy
import sys
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
from conftest import (
    AGENT,
    CALLBACK,
    DOCUMENT,
    ENROLLMENT,
    INSTALLATION,
    JOB,
    PRINTER,
    RELATIONSHIP,
    issued,
    oauth,
    pem,
)
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding
from test_contract import SETUP, operations, sample

from cloudprint_sdk import APIError, InvalidResponse

ROOT = Path(__file__).resolve().parents[1]
PDF_URL = "https://files.example.test/private.pdf?token=synthetic"


@pytest.fixture
def managed_account(spec):
    return sample(spec, spec["components"]["schemas"]["PartnerManagedAccountView"])


@pytest.fixture
def requests(monkeypatch, tmp_path, key, spec, managed_account):
    monkeypatch.chdir(tmp_path)
    Path("key.pem").write_bytes(pem(key))
    Path("invoice.pdf").write_bytes(b"%PDF-1.7")
    Path("label.zpl").write_bytes(b"^XA^XZ")
    for name in ("APP_CLIENT_ID", "KEY_ID", "CLIENT_ID", "CLIENT_SECRET", "STATE"):
        monkeypatch.setenv("CLOUDPRINT_" + name, "synthetic")
    monkeypatch.setenv("CLOUDPRINT_PRIVATE_KEY_PATH", "key.pem")
    monkeypatch.setenv("CLOUDPRINT_PDF_URL", PDF_URL)
    monkeypatch.setenv("CLOUDPRINT_RETURN_URI", CALLBACK)
    routes = dict(operations(spec))
    calls = []
    permissions = []

    def respond(request):
        nonlocal permissions
        calls.append(request)
        path = request.url.path
        if path == "/oauth/token":
            form = parse_qs(request.content.decode())
            return httpx.Response(200, json=oauth(scope=form.get("scope", ["printers:read"])[0]))
        if path.endswith("/access-tokens"):
            permissions = json.loads(request.content)["permissions"]
            return httpx.Response(200, json=issued(permissions=permissions))
        if path.endswith("/limited"):
            return httpx.Response(429, json={"message": SETUP})
        if path.endswith("/" + RELATIONSHIP):
            return httpx.Response(200, json=managed_account)
        op = routes[request.method, path]
        code = next(code for code in op["responses"] if code.startswith("2"))
        content = op["responses"][code]["content"]
        if "application/octet-stream" in content:
            return httpx.Response(200, content=b"data")
        data = sample(spec, content["application/json"]["schema"])
        if "next_cursor" in data:
            data["next_cursor"] = None
        if path.endswith("/me"):
            data.update(authorization_mode="app_installation", permissions=permissions)
        if path.endswith("/accounts") and request.method == "POST":
            data["external_customer_id"] = json.loads(request.content)["external_customer_id"]
        if path.endswith("/" + ENROLLMENT):
            data.update(status="claimed", agent_id=AGENT)
        if path.endswith("/releases"):
            data["releases"][0]["installers"][0].update(
                platform="windows",
                compatibility_alias=False,
                size_bytes=4,
                sha256=hashlib.sha256(b"data").hexdigest(),
            )
        return httpx.Response(int(code), json=data)

    mock = httpx.MockTransport(respond)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", mock.handle_request)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", mock.handle_async_request)
    return calls


@pytest.mark.parametrize("guide", ["README.md", "docs/printing.md", "docs/applications.md"])
def test_packaged_guide_links(guide):
    markdown = (ROOT / guide).read_text(encoding="utf-8")
    urls = re.findall(r"\]\(([^)]+)\)", markdown)
    assert urls
    for url in urls:
        assert url.startswith("https://")
        prefix = "https://github.com/cloudprint-me/cloudprint-python/blob/main/"
        if url.startswith(prefix):
            assert (ROOT / url.removeprefix(prefix).split("#")[0]).is_file()


def run_snippets(guide, requests):
    markdown = (ROOT / guide).read_text(encoding="utf-8")
    blocks = re.findall(r"^```python\n(.*?)^```", markdown, re.M | re.S)
    assert blocks
    path = Path("guide.py")
    path.write_text("\n\n".join(blocks), encoding="utf-8")
    ns = runpy.run_path(str(path))
    assert all(r.method == "GET" or r.url.path == "/oauth/token" for r in requests)
    return ns


async def test_readme_examples(requests, capsys):
    ns = run_snippets("README.md", requests)
    assert requests[-1].url.path.endswith("/printers")
    assert PRINTER in capsys.readouterr().out
    await ns["list_printers"]()
    assert PRINTER in capsys.readouterr().out

    assert ns["print_invoice"](PRINTER, "invoice") == JOB
    assert ns["print_from_url"](PRINTER, PDF_URL, "url") == JOB
    assert ns["print_label"](PRINTER, "label") == JOB
    jobs = [r for r in requests if "Idempotency-Key" in r.headers]
    assert [r.headers["Idempotency-Key"] for r in jobs] == ["invoice", "url", "label"]
    invoice, remote, label = (json.loads(r.content) for r in jobs)
    assert invoice["document_filename"] == "invoice.pdf" and invoice["copies"] == 1
    assert remote["document_url"] == PDF_URL
    assert label["document_raw_language"] == "zpl"
    assert ns["job_status"](JOB)
    with pytest.raises(APIError) as error:
        ns["job_status"]("limited")
    assert error.value.status_code == 429
    output = capsys.readouterr().out
    assert "429" in output and SETUP not in output and PDF_URL not in output


def test_printing_examples(requests):
    ns = run_snippets("docs/printing.md", requests)
    assert Path("CloudPrintSetup.exe.part").read_bytes() == b"data"
    assert ns["printers_for_token"]("from-service")[0].id == PRINTER
    assert requests[-1].headers["Authorization"] == "Bearer from-service"
    assert ns["print_invoice"](PRINTER, "invoice").id == JOB
    assert ns["upload_pdf"]("invoice.pdf") == DOCUMENT
    assert ns["print_document"](PRINTER, DOCUMENT, "stored").id == JOB
    assert ns["print_receipt"](PRINTER, PDF_URL, "receipt").id == JOB
    assert ns["print_label"](PRINTER, "label").id == JOB
    assert ns["check_job"](JOB).printer_id == PRINTER
    assert [r.headers["Idempotency-Key"] for r in requests if "Idempotency-Key" in r.headers] == [
        "invoice",
        "stored",
        "receipt",
        "label",
    ]


def test_application_examples(requests, key, managed_account):
    ns = run_snippets("docs/applications.md", requests)
    assert not requests
    with ns["signed_application"](
        lambda data: key.sign(data, padding.PKCS1v15(), hashes.SHA256())
    ) as app:
        assert app.managed_accounts.list().items[0].relationship_id == RELATIONSHIP
    query = dict(setup_action="installed", state="ok", installation_id=INSTALLATION)
    assert ns["finish_installation"](query, "ok").installation_id == INSTALLATION
    assert ns["provision"]("customer", "name", "state", "key").installation_id == INSTALLATION
    assert ns["invite"](RELATIONSHIP, "state", "new").id == ENROLLMENT
    ready = dict(result="ready", agent_id=AGENT, state="ok")
    assert ns["connected_printers"](ready, "ok", RELATIONSHIP, ENROLLMENT)[0].id == PRINTER

    managed_account["cloudprint_account_id"] = DOCUMENT
    requests.clear()
    with pytest.raises(InvalidResponse):
        ns["connected_printers"](ready, "ok", RELATIONSHIP, ENROLLMENT)
    assert not any(r.url.path.endswith("/printers") for r in requests)


def run_cli(monkeypatch, name, *args):
    path = ROOT / "examples" / (name + ".py")
    monkeypatch.setattr(sys, "argv", [str(path), *args])
    runpy.run_path(str(path), run_name="__main__")


def test_read_only_commands_and_errors(requests, monkeypatch, capsys):
    run_cli(monkeypatch, "printing", "printers")
    run_cli(monkeypatch, "printing", "status", JOB)
    run_cli(monkeypatch, "application", "printers", INSTALLATION)
    run_cli(monkeypatch, "application", "accounts")
    assert not any("Idempotency-Key" in request.headers for request in requests)
    with pytest.raises(SystemExit) as exc:
        run_cli(monkeypatch, "printing", "status", "limited")
    assert exc.value.code == 1
    output = capsys.readouterr()
    assert "429" in output.err and SETUP not in output.err + output.out


@pytest.mark.parametrize("kind", ["pdf", "zpl", "url", "provision"])
def test_writes_need_explicit_permission(kind, requests, monkeypatch, capsys):
    if kind == "provision":
        name, flag = "application", "--create"
        args = [kind, "--customer-id", "shop", "--name", "Shop"]
    else:
        name, flag = "printing", "--submit"
        args = [kind, "--printer-id", PRINTER]
        if kind != "url":
            args.append("invoice.pdf" if kind == "pdf" else "label.zpl")
    args.extend(["--idempotency-key", "once"])
    with pytest.raises(SystemExit) as exc:
        run_cli(monkeypatch, name, *args)
    assert exc.value.code == 2 and not requests
    run_cli(monkeypatch, name, *args, flag)
    (request,) = [r for r in requests if "Idempotency-Key" in r.headers]
    assert request.headers["Idempotency-Key"] == "once"
    body = json.loads(request.content)
    if kind == "provision":
        assert body["external_customer_id"] == "shop"
    elif kind == "url":
        assert body["document_url"] == PDF_URL
    elif kind == "zpl":
        assert body["document_format"] == "raw" and body["document_raw_language"] == "zpl"
    else:
        assert body["document_format"] == "pdf"
    output = capsys.readouterr()
    assert SETUP not in output.out + output.err and PDF_URL not in output.out + output.err
