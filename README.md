<a href="https://cloudprint.me/"><img src="https://raw.githubusercontent.com/cloudprint-me/.github/main/assets/logo.svg" alt="CloudPrint" width="56" height="56"></a>

# CloudPrint SDK for Python

[![PyPI](https://img.shields.io/pypi/v/cloudprint-sdk)](https://pypi.org/project/cloudprint-sdk/)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue?logo=python&logoColor=white)](https://www.python.org/downloads/)
[![CI](https://github.com/cloudprint-me/cloudprint-python/actions/workflows/ci.yml/badge.svg?branch=main&event=push)](https://github.com/cloudprint-me/cloudprint-python/actions/workflows/ci.yml?query=branch%3Amain)
[![Coverage 99.49%](https://img.shields.io/badge/coverage-99.49%25-blue)](https://github.com/cloudprint-me/cloudprint-python/actions/workflows/ci.yml?query=branch%3Amain)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/cloudprint-me/cloudprint-python/blob/main/LICENSE)

The official Python SDK for [CloudPrint](https://cloudprint.me/). Print PDFs, shipping labels and receipts on local printers from your Python application. Both synchronous and asynchronous clients return typed Pydantic models.

[Documentation](https://cloudprint.me/docs/) · [API Reference](https://cloudprint.me/docs/api/v1/) · [Examples](https://github.com/cloudprint-me/cloudprint-python/tree/main/examples)

## Install

Requires Python 3.11 or later.

```sh
python -m pip install cloudprint-sdk
```

## Getting started

[Connect a printer](https://cloudprint.me/docs/getting-started/) using [CloudPrint Agent](https://cloudprint.me/download-agent/). Create an [Account API Client](https://cloudprint.me/docs/api/authentication/) in your [CloudPrint account](https://my.cloudprint.me/). Set `CLOUDPRINT_CLIENT_ID` and `CLOUDPRINT_CLIENT_SECRET` on your server. Keep both out of source control and logs.

Grant only the scopes you need. To list printers, start with `printers:read`.

| Scope | Purpose |
| --- | --- |
| `printers:read` | List printers and inspect their capabilities |
| `documents:write` | Upload documents |
| `print_jobs:write` | Submit print jobs |
| `print_jobs:read` | Check job status |

The SDK obtains and renews OAuth tokens automatically. The examples below use this helper to request only the scopes each operation needs.

```python
import os

from cloudprint_sdk import CloudPrint, Permission


def account(*scopes: Permission) -> CloudPrint:
    return CloudPrint(
        client_id=os.environ["CLOUDPRINT_CLIENT_ID"],
        client_secret=os.environ["CLOUDPRINT_CLIENT_SECRET"],
        scopes=scopes,
    )
```

## Usage

### List your printers

```python
with account("printers:read") as client:
    for printer in client.printers.iter_all():
        print(printer.id, printer.name, printer.status, printer.agent_status)
```

Choose a printer whose `status` and `agent_status` are both `online`. Keep its `id` as `printer_id`. The iterator fetches pages as needed.

The next three functions use the same `account` helper. **Calling any of them sends a real print job.** Confirm the printer and document first. Create and save a unique idempotency key for each intended job.

### Print a PDF

Put `invoice.pdf` in your working directory. Call `print_invoice(printer_id, saved_key)` and save the returned job ID.

```python
def print_invoice(printer_id: str, saved_key: str) -> str:
    with account("documents:write", "print_jobs:write") as client:
        job = client.print_jobs.from_file(
            printer_id=printer_id,
            file="invoice.pdf",
            copies=1,
            idempotency_key=saved_key,
        )
        return job.id
```

For large PDFs, [upload the file once and print by document ID](https://github.com/cloudprint-me/cloudprint-python/blob/main/docs/printing.md#documents-urls-and-raw-labels). Print options include paper size, resolution, orientation, duplex printing, margins and scaling.

### Print from a URL

Use a public HTTPS URL that CloudPrint can reach on port 443. Keep signed URLs out of logs.

```python
def print_from_url(printer_id: str, url: str, saved_key: str) -> str:
    with account("documents:write", "print_jobs:write") as client:
        job = client.print_jobs.from_url(printer_id=printer_id, url=url, idempotency_key=saved_key)
        return job.id
```

### Print a shipping label

Use a thermal printer that accepts RAW ZPL commands. Put those commands in `label.zpl`.

```python
def print_label(printer_id: str, saved_key: str) -> str:
    with account("documents:write", "print_jobs:write") as client:
        job = client.print_jobs.from_file(
            printer_id=printer_id,
            file="label.zpl",
            language="zpl",
            idempotency_key=saved_key,
        )
        return job.id
```

CloudPrint supports ZPL, TSPL, CPCL and ESC/POS. Check the printer's `capabilities.language_profiles` and `endpoint.raw_passthrough_available` before sending RAW data.

### Check job status

Use the saved job ID to check progress without submitting another job.

```python
from cloudprint_sdk import APIError


def job_status(job_id: str) -> str:
    with account("print_jobs:read") as client:
        try:
            return client.print_jobs.get(job_id).status
        except APIError as error:
            print(error.status_code, error.request_id, error.retry_after)
            raise
```

| Status | Meaning |
| --- | --- |
| `pending` | Waiting for an agent |
| `reserved` | An agent has claimed the job |
| `printing` | The agent is processing the job |
| `printed` | The operating system's print queue accepted the job |
| `failed` | Printing failed |
| `cancelled` | The job was cancelled |

A `printed` status does not confirm physical output.

### Errors and retries

After a timeout, the server may already have accepted the job. Retry with the **same key, printer, document and options**. Keep file and URL content unchanged. Use a new key for an intentional reprint. On HTTP 429, respect `Retry-After` when supplied.

See [error handling and authentication](https://github.com/cloudprint-me/cloudprint-python/blob/main/docs/printing.md#configuration-and-errors) for timeouts, token caching and retry behavior.

### Async applications

Use `async with` and `async for` to list printers from an asynchronous application. Await `list_printers()` in your event loop.

```python
import os

from cloudprint_sdk import AsyncCloudPrint


async def list_printers() -> None:
    async with AsyncCloudPrint(
        client_id=os.environ["CLOUDPRINT_CLIENT_ID"],
        client_secret=os.environ["CLOUDPRINT_CLIENT_SECRET"],
        scopes=["printers:read"],
    ) as client:
        async for printer in client.printers.iter_all():
            print(printer.id, printer.name)
```

## Developer Platform

- [Connect existing accounts](https://github.com/cloudprint-me/cloudprint-python/blob/main/docs/applications.md) so customers can authorize your application to print through their accounts.
- [Provision Managed Accounts](https://github.com/cloudprint-me/cloudprint-python/blob/main/docs/applications.md#provision-a-managed-account) to create accounts for customers and invite them to connect computers.

## Documentation

- [Printing guide](https://github.com/cloudprint-me/cloudprint-python/blob/main/docs/printing.md) · [SDK resources](https://github.com/cloudprint-me/cloudprint-python/blob/main/docs/applications.md#resource-guide)
- [Printing examples](https://github.com/cloudprint-me/cloudprint-python/blob/main/docs/printing.md#run-the-printing-examples) · [Application examples](https://github.com/cloudprint-me/cloudprint-python/blob/main/docs/applications.md#run-the-application-examples)
- [API explorer](https://cloudprint.me/docs/api/v1/explorer/) · [OpenAPI](https://public-api.cloudprint.me/openapi.json)

## Support

[Open an issue](https://github.com/cloudprint-me/cloudprint-python/issues) to report a bug or request a feature. For vulnerabilities, follow the [security policy](https://github.com/cloudprint-me/.github/blob/main/SECURITY.md).

## License

[MIT](https://github.com/cloudprint-me/cloudprint-python/blob/main/LICENSE)
