# Printing in Python

[Install the SDK](https://github.com/cloudprint-me/cloudprint-python/blob/main/README.md#install) and [connect a printer](https://cloudprint.me/docs/getting-started/).

## List printers

Create an Account API Client in [CloudPrint](https://my.cloudprint.me) with
`printers:read`. Set `CLOUDPRINT_CLIENT_ID` and `CLOUDPRINT_CLIENT_SECRET` on your server.
Keep credentials and signed URLs out of logs. This example only reads your printers.

```python
import os

from cloudprint_sdk import CloudPrint


def account() -> CloudPrint:
    return CloudPrint(
        client_id=os.environ["CLOUDPRINT_CLIENT_ID"],
        client_secret=os.environ["CLOUDPRINT_CLIENT_SECRET"],
    )


with account() as client:
    for printer in client.printers.iter_all(limit=50):
        print(printer.id, printer.name, printer.status)
```

Save the selected printer ID. Check its `capabilities`, `endpoint` and `status_evidence`
before requesting specific settings. Add `documents:write`, `print_jobs:write` and
`print_jobs:read` for uploads, printing and job status. Add `agents:read` for computers.

## Paging

Use `list(limit=50, cursor=cursor)` to fetch one page. Pass `page.next_cursor` unchanged
and stop when it is `None`. Use `iter_all()` to fetch items on demand or
`iter_pages()` to save a cursor after processing each page. The optional
`limit` controls the page size (1–100). Supply `cursor` to resume. Breaking the loop
stops further requests. A repeated cursor raises `InvalidResponse`. These methods
work on agents, printers, jobs, Managed Accounts, invitations and managed agents.
For an exact customer lookup use `accounts.list(external_customer_id=customer_id)`
without a cursor.

## Use an existing access token

If your service already manages Print API tokens, supply the raw value without the
`Bearer` prefix. `BearerClient` and `AsyncBearerClient` use that value only. They never
exchange or cache it, expose no token metadata and return a 401 as `APIError`
without retrying. Create a new client when you rotate the token.

```python
from cloudprint_sdk import BearerClient


def printers_for_token(token: str):
    with BearerClient(access_token=token) as client:
        return client.printers.list().items
```

## Print a PDF and check its status

The following examples reuse `account()`. Calling `print_invoice` sends a small PDF
to the selected printer. Save the returned job ID and query it later with `check_job`
in the error handling example.

```python
def print_invoice(printer_id: str, saved_key: str):
    with account() as client:
        return client.print_jobs.from_file(
            printer_id=printer_id,
            file="invoice.pdf",
            copies=1,
            idempotency_key=saved_key,
        )
```

`job.is_terminal` covers `printed`, `failed` and `cancelled`. A status of `printed`
means that the operating system accepted the job. The printer can still fail.

**Persist a unique idempotency key before each intended print.** After a timeout,
retry with that key and the exact same payload. For an intentional reprint, use a new
key. Use 1–128 visible ASCII characters without spaces for print jobs. Account and
invitation creation require a key and accept up to 200 characters. The SDK normalizes
printer and document UUIDs to lowercase before submission. If a response identifies a
different printer or stored document, the SDK raises `InvalidResponse`. Check the
original job before retrying with the same key.

### Documents, URLs and RAW labels

`from_file` reads a small file into memory and sends one Base64 request. For large
files, use multipart upload, save the document ID, then reuse it for retries.

```python
import base64


def upload_pdf(path: str):
    with account() as client:
        return client.documents.upload(path).id


def print_document(printer_id: str, document_id: str, saved_key: str):
    with account() as client:
        return client.print_jobs.create(
            printer_id=printer_id, document_id=document_id, idempotency_key=saved_key
        )


def print_receipt(printer_id: str, url: str, saved_key: str):
    with account() as client:
        return client.print_jobs.from_url(printer_id=printer_id, url=url, idempotency_key=saved_key)


def print_label(printer_id: str, saved_key: str):
    with account() as client:
        return client.print_jobs.from_base64(
            printer_id=printer_id,
            document_base64=base64.b64encode(b"^XA^FO30,30^FD1045^FS^XZ").decode("ascii"),
            filename="label.zpl",
            language="zpl",
            intent="shipping_label",
            media_width_mm=58,
            media_height_mm=40,
            dpi=203,
            idempotency_key=saved_key,
        )
```

CloudPrint must be able to fetch the URL over public HTTPS. Omit `language` for PDF.
For RAW data, use `"zpl"`, `"tspl"`, `"cpcl"` or `"escpos"` with upload, file, URL or
Base64 input. For an open binary stream, pass
`client.documents.upload(stream, filename="label.zpl", language="zpl")`. Seekable
streams are rewound. Position other streams at the start. The caller owns the stream.
Pipes and filtered streams such as `gzip.GzipFile` use chunked transfer encoding.

All four print methods accept the optional keywords in `PrintOptions`, including
`copies`, `intent`, `color_mode`, `duplex_mode`, `media_width_mm` and `media_height_mm`
together, `dpi`, `scale_mode`, `orientation`, `offset_x_mm`, `offset_y_mm`, and
`margin_top_mm`, `margin_right_mm`, `margin_bottom_mm`, `margin_left_mm`.

## Async applications

```python
import asyncio
import os

from cloudprint_sdk import AsyncCloudPrint


async def main() -> None:
    async with AsyncCloudPrint(
        client_id=os.environ["CLOUDPRINT_CLIENT_ID"],
        client_secret=os.environ["CLOUDPRINT_CLIENT_SECRET"],
    ) as client:
        async for printer in client.printers.iter_all():
            print(printer.id, printer.name)


asyncio.run(main())
```

Use `AsyncApplication` and `AsyncDownloads` in the same way. Await network operations.
Local helpers such as `app.installation(...)` and `app.authorization_url(...)` return
immediately. Use `async with` and `async for` for streamed downloads. Reuse clients
for the lifetime of your service or close them with `close()` or `await aclose()`.

## Configuration and errors

Pass `scopes=[...]` to the account client or `permissions=[...]` to `app.installation`
to request a subset of granted rights. You can pass any non-empty iterable of permissions.
Omitting it requests all effective grants.
OAuth and installation clients cache tokens in memory until 30 seconds before
expiry. Pass the same `token_cache=TokenCache()` instance to trusted clients to
share a bounded cache within a process. Entries are separate for each API origin,
credential, installation, audience and set of permissions. For a cached token,
`expires_in` gives the remaining lifetime in seconds when you call `access_token()`.

All top-level clients accept `request_id`, `timeout` (seconds or `httpx.Timeout`),
`api_url` and an HTTPX `transport` for testing. Applications also accept `account_url`.
Use HTTPS origins without a trailing slash. Read them from trusted configuration
only. Never accept these URLs from end users. A gateway set via `api_url` receives
the JWTs or tokens sent through it.

Overriding `api_url` changes HTTP routing, including the port. The JWT audience
(`aud`) still defaults to `https://public-api.cloudprint.me` plus the Partner API
base path or the installation token path. For a separate environment, pass its
`audience_origin` and matching keys to `Application` or `AsyncApplication`. The SDK
appends the path and leaves `api_url` and `account_url` unchanged.

The default connect timeout is 5 seconds. Read, write and pool timeouts are 60
seconds each. HTTP redirects and environment proxies are disabled.

```python
from cloudprint_sdk import APIError


def check_job(job_id: str):
    with account() as client:
        try:
            return client.print_jobs.get(job_id)
        except APIError as error:
            print(error.status_code, error.request_id, error.retry_after)
            raise
```

`APIError`, `SigningError`, `InvalidResponse` and `TransportError` inherit from
`CloudPrintError`. `APIError` also provides
`error`, `error_code`, `description`, `hint` and `details`. Treat server diagnostics
as sensitive. A malformed success response raises `InvalidResponse`. Local validation
can raise `ValueError`, and local file operations can raise `OSError`.

With OAuth or an installation, a Print API 401 invalidates the rejected token.
The SDK refreshes it and retries once when it can replay the request.
An installation client rejects a refreshed or cached token if the account ID
differs from the one it first received.
It never automatically retries a non-seekable upload,
a token exchange or a Partner API request. A `TransportError` can mean a write already
succeeded. Reuse the saved payload and key. Investigate 409 conflicts, correct 422
input, honor `retry_after` on 429 and use bounded backoff on 503.

## Run the printing examples

Download [printing.py](https://github.com/cloudprint-me/cloudprint-python/blob/main/examples/printing.py) and run it with your Account API Client from the directory where you saved it.

```sh
python printing.py printers
python printing.py status "$CLOUDPRINT_JOB_ID"
```

Run `python printing.py pdf --help` for the required inputs. The `pdf`,
`zpl` and `url` commands require a printer ID, an idempotency key and explicit
`--submit`. The URL command reads `CLOUDPRINT_PDF_URL` from the environment.

## Public installers

No credentials are required. Choose a matching platform and architecture from the
catalog. Stream the file to a temporary destination and check its size and digest
before use.

```python
import hashlib
from pathlib import Path

from cloudprint_sdk import Downloads

with Downloads() as downloads:
    catalog = downloads.releases()
    windows = next(
        item
        for release in catalog.releases
        for item in release.installers
        if item.platform == "windows" and not item.compatibility_alias
    )
    digest = hashlib.sha256()
    target = Path("CloudPrintSetup.exe.part")
    with downloads.download(windows.filename) as chunks, target.open("xb") as output:
        for chunk in chunks:
            digest.update(chunk)
            output.write(chunk)
    if target.stat().st_size != windows.size_bytes or digest.hexdigest() != windows.sha256:
        raise ValueError("Incomplete or corrupt installer")
```
