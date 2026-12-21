import gzip
import io
import logging
import os
from contextlib import AsyncExitStack
from urllib.parse import parse_qsl

import anyio
import httpx
import pytest
from conftest import API, CALLBACK, DOCUMENT, PRINTER, RELATIONSHIP, oauth, result
from test_contract import multipart

from cloudprint_sdk import (
    APIError,
    AsyncBearerClient,
    AsyncDownloads,
    BearerClient,
    CloudPrint,
    Downloads,
    InvalidResponse,
    Onboarding,
    TransportError,
    _files,
)


def no_request(request):
    pytest.fail(f"Unexpected {request.method} request")


def with_token(handler):
    def respond(request):
        if request.url.path == "/oauth/token":
            return httpx.Response(200, json=oauth())
        return handler(request)

    return respond


async def test_async_upload_rejects_async_only_multipart_stream(monkeypatch):
    request = httpx.Request("POST", API + "/api/v1/documents")
    encoded = httpx.Request(request.method, request.url, stream=httpx.AsyncByteStream())
    monkeypatch.setattr(_files, "sync_upload", lambda *_: encoded)
    upload = _files.Upload(io.BytesIO(b"%PDF-1.7"), "file.pdf", None)

    with pytest.raises(RuntimeError, match="multipart"):
        await _files.async_upload(request, upload)


async def test_multipart_rewinds_seekable_stream_on_401(sdk):
    payload = b"%PDF-1.7\0" + b"x" * 180_000
    file = io.BytesIO(payload)
    file.seek(10)
    calls = []
    tokens = iter(("one", "two"))

    def handle(request):
        if request.url.path == "/oauth/token":
            return httpx.Response(200, json=oauth(next(tokens)))
        assert int(request.headers["Content-Length"]) == len(request.content)
        parts = multipart(request)
        assert parts["file"].get_payload(decode=True) == payload
        assert parts["file"].get_content_type() == "application/pdf"
        assert parts["document_format"].get_payload(decode=True) == b"pdf"
        calls.append(request.headers["Authorization"])
        if len(calls) == 1:
            return httpx.Response(401)
        return httpx.Response(
            201,
            json=dict(
                document_id=DOCUMENT,
                original_filename="file.pdf",
                mime_type="application/pdf",
                document_format="pdf",
                document_raw_language=None,
                size_bytes=len(payload),
            ),
        )

    client = await sdk.account(handle)
    uploaded = await result(client.documents.upload(file, filename="file.pdf"))
    assert uploaded.size_bytes == len(payload)
    assert not file.closed
    assert calls == ["Bearer one", "Bearer two"]


@pytest.mark.parametrize("buffering", [-1, 0])
async def test_pipe_upload_has_no_false_length_or_empty_retry(sdk, buffering):
    attempts = []

    def handler(request):
        attempts.append(request)
        assert multipart(request)["file"].get_payload(decode=True) == b"%PDF-1.7"
        assert "Content-Length" not in request.headers
        return httpx.Response(401)

    client = await sdk.account(with_token(handler))
    reader, writer = os.pipe()
    with os.fdopen(reader, "rb", buffering=buffering) as stream:
        with os.fdopen(writer, "wb") as target:
            target.write(b"%PDF-1.7")
        with pytest.raises(APIError):
            await result(client.documents.upload(stream, filename="file.pdf"))
        assert not stream.closed
    assert len(attempts) == 1


@pytest.mark.parametrize("status", [307, 403, 409, 422, 429, 503])
async def test_no_retry_or_redirect_on_api_errors(sdk, status, caplog):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(
            status,
            headers={
                "Location": "https://other.example.test",
                "X-Request-Id": "trace",
                "Retry-After": "0",
            },
            json={
                "error": "validation",
                "error_code": "document.failed",
                "message": "token=private",
                "details": {"field": "document_url"},
            },
        )

    caplog.set_level(logging.DEBUG)
    client = await sdk.account(with_token(handler))
    with pytest.raises(APIError) as raised:
        await result(
            client.print_jobs.from_url(
                printer_id=PRINTER, url="https://files.example.test/invoice.pdf?token=private"
            )
        )
    err = raised.value
    assert len(calls) == 1
    assert err.status_code == status and err.retry_after == "0" and err.request_id == "trace"
    assert err.error_code == "document.failed" and err.error == "validation"
    assert err.details == {"field": "document_url"}
    assert "private" not in repr(err) + str(err) + caplog.text


async def test_transport_failure_cannot_leak_credentials(sdk, caplog):
    def handle(request):
        assert dict(parse_qsl(request.content.decode()))["client_secret"] == "credential"
        raise httpx.ReadTimeout("credential", request=request)

    caplog.set_level(logging.DEBUG)
    client = await sdk.account(handle, client_secret="credential")
    with pytest.raises(TransportError) as raised:
        await result(client.me())
    assert raised.value.__context__ is None
    assert "credential" not in repr(client) + str(raised.value) + repr(raised.value) + caplog.text


async def test_token_and_onboarding_are_redacted(sdk, caplog):
    caplog.set_level(logging.DEBUG)
    client = await sdk.account(lambda _: httpx.Response(200, json=oauth("private-value")))
    token = await result(client.access_token())
    assert "private-value" not in str(token) + repr(token) + token.model_dump_json() + caplog.text
    assert "private-value" not in repr(Onboarding(CALLBACK, "private-value"))
    invalid = await sdk.account(
        lambda _: httpx.Response(200, json={"access_token": "private-value"})
    )
    with pytest.raises(InvalidResponse) as raised:
        await result(invalid.access_token())
    assert raised.value.__context__ is None
    assert "private-value" not in repr(raised.value) + str(raised.value)


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"printers": []},
        {"printers": [], "next_cursor": 123},
        {"printers": [], "next_cursor": " "},
        {"printers": {}, "next_cursor": None},
        {"printers": [{}], "next_cursor": None},
    ],
)
async def test_invalid_page_cannot_be_mistaken_for_last_page(sdk, data):
    client = await sdk.account(with_token(lambda _: httpx.Response(200, json=data)))
    with pytest.raises(InvalidResponse):
        await result(client.printers.list())


async def test_cursor_survives_round_trip(sdk):
    cursor = "a+/ =%&"

    def handler(request):
        assert dict(request.url.params) == {"cursor": cursor, "limit": "100"}
        return httpx.Response(200, json={"printers": [], "next_cursor": None, "extra": True})

    client = await sdk.account(with_token(handler))
    page = await result(client.printers.list(cursor=cursor, limit=100))
    assert page.next_cursor is None and not page.items


@pytest.mark.parametrize(
    "options",
    [
        {"copies": True},
        {"copies": 0},
        {"copies": 100},
        {"margin_top_mm": -1},
        {"dpi": 71},
        {"media_height_mm": 20},
        {"media_width_mm": 0, "media_height_mm": 42},
        {"offset_x_mm": float("inf")},
        {"color_mode": "rgb"},
        {"unknown_option": 1},
        {"idempotency_key": "x" * 129},
        {"idempotency_key": "bad key"},
        {"idempotency_key": "\r\n"},
    ],
)
async def test_invalid_print_options_fail_before_auth(sdk, options):
    client = await sdk.account(no_request)
    with pytest.raises(ValueError):
        await result(client.print_jobs.create(printer_id=PRINTER, document_id=DOCUMENT, **options))


@pytest.mark.parametrize("invitation", [True, False])
async def test_partner_creation_requires_a_key_before_signing(sdk, invitation):
    def signer(_):
        pytest.fail("A request without an idempotency key must not be signed")

    app = await sdk.application(no_request, private_key=None, signer=signer)
    accounts = app.managed_accounts
    onboarding = Onboarding(CALLBACK, "state")
    with pytest.raises(ValueError, match="Idempotency"):
        if invitation:
            await result(
                accounts.invitations(RELATIONSHIP).create(
                    onboarding=onboarding, idempotency_key=None
                )
            )
        else:
            await result(
                accounts.create(
                    external_customer_id="shop",
                    name="Shop",
                    onboarding=onboarding,
                    idempotency_key=None,
                )
            )


async def test_reject_invalid_resource_arguments_before_sending(sdk):
    app = await sdk.application(no_request)
    accounts = app.managed_accounts
    client = await sdk.account(no_request)
    downloads = await sdk.downloads(no_request)
    for call in (
        lambda: accounts.list(external_customer_id="A", cursor="B"),
        lambda: accounts.list(limit=101),
        lambda: accounts.list(cursor=""),
        lambda: accounts.get(".."),
        lambda: accounts.invitations(RELATIONSHIP).create(
            onboarding=Onboarding(CALLBACK, "new"), idempotency_key="k" * 201
        ),
        lambda: client.documents.upload(io.StringIO("text"), filename="label.zpl"),
        lambda: client.documents.upload(io.BytesIO(), filename="../label.zpl"),
        lambda: client.documents.upload(io.BytesIO(), filename="l", language="unknown"),
        lambda: client.printers.list(limit=False),
        lambda: client.print_jobs.get("path/other"),
    ):
        with pytest.raises(ValueError):
            await result(call())
    with pytest.raises(ValueError):
        app.installation("bad-id")
    with pytest.raises(ValueError):
        app.installation(RELATIONSHIP, permissions=[])
    with pytest.raises(ValueError):
        await sdk.enter(downloads.download("../file"))
    with pytest.raises(ValueError):
        CloudPrint(client_id="a", client_secret="b", api_url="http://api.example.test")


class BinaryStream(httpx.SyncByteStream, httpx.AsyncByteStream):
    closed = False

    def __iter__(self):
        yield b"first"
        raise AssertionError("Downloaded beyond first chunk")

    async def __aiter__(self):
        for chunk in self:
            yield chunk

    def close(self):
        self.closed = True

    async def aclose(self):
        self.close()


async def test_download_is_lazy_and_closes_early(sdk):
    stream = BinaryStream()
    downloads = await sdk.downloads(lambda _: httpx.Response(200, stream=stream))
    async with AsyncExitStack() as stack:
        context = downloads.download("setup.exe")
        if sdk.asynchronous:
            chunks = await stack.enter_async_context(context)
            first = await anext(chunks)
        else:
            chunks = stack.enter_context(context)
            first = next(chunks)
        assert first == b"first" and not stream.closed
    assert stream.closed


@pytest.mark.parametrize("status", [200, 503])
async def test_download_interruption_closes_stream_and_hides_transport_details(sdk, status):
    class InterruptedStream(BinaryStream):
        def __iter__(self):
            yield b"partial"
            raise httpx.ReadError("sensitive transport details")

    stream = InterruptedStream()
    downloads = await sdk.downloads(lambda _: httpx.Response(status, stream=stream))
    with pytest.raises(TransportError) as raised:
        async with AsyncExitStack() as stack:
            context = downloads.download("setup.exe")
            if sdk.asynchronous:
                chunks = await stack.enter_async_context(context)
                assert await anext(chunks) == b"partial"
                await anext(chunks)
            else:
                chunks = stack.enter_context(context)
                assert next(chunks) == b"partial"
                next(chunks)
    assert stream.closed
    assert "sensitive" not in str(raised.value) + repr(raised.value)


async def test_download_error_headers_without_json(sdk):
    client = await sdk.downloads(lambda _: httpx.Response(429, headers={"Retry-After": "0"}))
    with pytest.raises(APIError) as raised:
        await sdk.enter(client.download("setup.exe"))
    assert raised.value.retry_after == "0"


async def test_validation_does_not_echo_misplaced_signed_url(sdk):
    client = await sdk.account(no_request)
    with pytest.raises(ValueError) as raised:
        await result(
            client.print_jobs.create(
                printer_id=PRINTER, document_id=DOCUMENT, url="https://files.test/doc?token=private"
            )
        )
    assert "private" not in repr(raised.value) + str(raised.value)


async def test_malformed_invitation_response_hides_url(sdk):
    url = "https://connect.example.test/setup#token=private"
    app = await sdk.application(lambda _: httpx.Response(201, json={"agent_onboarding_url": url}))
    with pytest.raises(InvalidResponse) as raised:
        await result(
            app.managed_accounts.invitations(RELATIONSHIP).create(
                onboarding=Onboarding(CALLBACK, "state"), idempotency_key="key"
            )
        )
    assert raised.value.__context__ is None
    assert "private" not in str(raised.value) + repr(raised.value)


async def test_wrapped_stream_uses_logical_size_instead_of_file_descriptor(sdk, tmp_path):
    payload = b"%PDF-1.7" + b"x" * 5000
    source = tmp_path / "invoice.pdf.gz"
    source.write_bytes(gzip.compress(payload))

    def receive(request):
        assert multipart(request)["file"].get_payload(decode=True) == payload
        if "Content-Length" in request.headers:
            assert int(request.headers["Content-Length"]) == len(request.content)
        else:
            assert request.headers["Transfer-Encoding"] == "chunked"
        return httpx.Response(
            201,
            json=dict(
                document_id=DOCUMENT,
                original_filename="invoice.pdf",
                mime_type="application/pdf",
                document_format="pdf",
                document_raw_language=None,
                size_bytes=len(payload),
            ),
        )

    client = await sdk.account(with_token(receive))
    with gzip.open(source, "rb") as stream:
        uploaded = await result(client.documents.upload(stream, filename="invoice.pdf"))
        assert not stream.closed
    assert uploaded.size_bytes == len(payload)


async def test_context_manager_forwards_exit_to_transport(sdk):
    exits = []

    class Transport(httpx.MockTransport):
        def __exit__(self, exc_type, exc, traceback):
            exits.append(exc_type)

        async def __aexit__(self, exc_type, exc, traceback):
            exits.append(exc_type)

    transport = Transport(no_request)
    with pytest.raises(ValueError, match="cancelled"):
        async with AsyncExitStack() as stack:
            if sdk.asynchronous:
                await stack.enter_async_context(AsyncDownloads(transport=transport))
            else:
                stack.enter_context(Downloads(transport=transport))
            raise ValueError("cancelled")
    assert exits == [ValueError]


async def test_fixed_token_does_not_replay_seekable_upload(sdk):
    calls = []

    def reject(request):
        calls.append(request.url.path)
        assert multipart(request)["file"].get_payload(decode=True) == b"%PDF-1.7"
        return httpx.Response(401)

    cls = AsyncBearerClient if sdk.asynchronous else BearerClient
    client = await sdk.enter(cls(access_token="fixed", transport=httpx.MockTransport(reject)))
    stream = io.BytesIO(b"%PDF-1.7")
    with pytest.raises(APIError) as error:
        await result(client.documents.upload(stream, filename="document.pdf"))
    assert error.value.status_code == 401
    assert calls == ["/api/v1/documents"]
    assert not stream.closed


async def test_cancelled_bearer_write_never_reaches_transport():
    async with AsyncBearerClient(
        access_token="synthetic", transport=httpx.MockTransport(no_request)
    ) as client:
        with anyio.CancelScope() as scope:
            scope.cancel()
            await client.print_jobs.create(
                printer_id=PRINTER, document_id=DOCUMENT, idempotency_key="once"
            )
        assert scope.cancelled_caught


@pytest.mark.parametrize("streaming", [True, False])
async def test_cancelled_read_releases_response_and_transport(streaming):
    closed = []

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"partial"
            scope.cancel()
            await anyio.sleep(0)

        async def aclose(self):
            await anyio.sleep(0)
            closed.append("response")

    class Transport(httpx.MockTransport):
        async def __aexit__(self, exc_type, exc, traceback):
            await anyio.sleep(0)
            closed.append("transport")

    with anyio.CancelScope() as scope:
        transport = Transport(lambda _: httpx.Response(200, stream=Stream()))
        async with AsyncDownloads(transport=transport) as client:
            if streaming:
                async with client.download("setup.exe") as chunks:
                    assert await anext(chunks) == b"partial"
                    await anext(chunks)
            else:
                await client.releases()
    assert scope.cancelled_caught
    assert closed == ["response", "transport"]


async def test_explicit_close_finishes_within_cancelled_scope():
    class Transport(httpx.MockTransport):
        closed = False

        async def aclose(self):
            await anyio.sleep(0)
            self.closed = True

    transport = Transport(no_request)
    client = AsyncDownloads(transport=transport)
    with anyio.CancelScope() as scope:
        scope.cancel()
        await client.aclose()
    assert transport.closed
