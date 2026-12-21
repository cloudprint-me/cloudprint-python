<a href="https://cloudprint.me/"><img src="https://raw.githubusercontent.com/cloudprint-me/.github/main/assets/logo.svg" alt="CloudPrint" width="56" height="56"></a>

# CloudPrint Python SDK

[![CI](https://github.com/cloudprint-me/cloudprint-python/actions/workflows/ci.yml/badge.svg?branch=main&event=push)](https://github.com/cloudprint-me/cloudprint-python/actions/workflows/ci.yml?query=branch%3Amain) [![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue?logo=python&logoColor=white)](https://www.python.org/downloads/) [![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/cloudprint-me/cloudprint-python/blob/main/LICENSE)
[![Coverage 99.49%](https://img.shields.io/badge/coverage-99.49%25-blue)](https://github.com/cloudprint-me/cloudprint-python/actions/workflows/ci.yml?query=branch%3Amain)

Send PDFs and RAW labels to a local printer from a Python server. The synchronous
and asynchronous clients return typed Pydantic models.

[Documentation](https://cloudprint.me/docs/) · [API reference](https://cloudprint.me/docs/api/v1/) · [CloudPrint account](https://my.cloudprint.me/) · [Examples](https://github.com/cloudprint-me/cloudprint-python/tree/main/examples)

![Your server sends a job to the CloudPrint API. CloudPrint Agent delivers it to the printer.](https://raw.githubusercontent.com/cloudprint-me/.github/main/assets/print-flow.jpg)

## Install

Use Python 3.11 or later. Run these commands in a virtual environment.

```sh
git clone --depth 1 https://github.com/cloudprint-me/cloudprint-python.git
cd cloudprint-python
python -m pip install .
```

## List your printers

1. [Install CloudPrint Agent](https://cloudprint.me/download-agent/) on a computer that can already print to your device. [Link it to your account](https://cloudprint.me/docs/getting-started/).
2. Create an [Account API Client](https://cloudprint.me/docs/api/authentication/) with `printers:read`. Set `CLOUDPRINT_CLIENT_ID` and `CLOUDPRINT_CLIENT_SECRET` on your server. Keep both out of source control and logs.

![Install CloudPrint Agent, link your account and check the printer.](https://raw.githubusercontent.com/cloudprint-me/.github/main/assets/agent-setup.jpg)

Save this as `printers.py` and run `python printers.py`. It only lists printers.

```python
import os

from cloudprint_sdk import CloudPrint

with CloudPrint(
    client_id=os.environ["CLOUDPRINT_CLIENT_ID"],
    client_secret=os.environ["CLOUDPRINT_CLIENT_SECRET"],
    scopes=["printers:read"],
) as client:
    for printer in client.printers.iter_all():
        print(printer.id, printer.name, printer.status, printer.agent_status)
```

## Print a PDF

Grant `documents:write` and `print_jobs:write`. Select a printer with both statuses
`online`. Set `CLOUDPRINT_PRINTER_ID` and save a unique `CLOUDPRINT_IDEMPOTENCY_KEY`
for this request. Run the [printing example](https://github.com/cloudprint-me/cloudprint-python/blob/main/examples/printing.py)
from the SDK directory with a small PDF. **`--submit` sends a real job.** Check the file and printer first.

```sh
python examples/printing.py pdf invoice.pdf \
  --printer-id "$CLOUDPRINT_PRINTER_ID" \
  --idempotency-key "$CLOUDPRINT_IDEMPOTENCY_KEY" --submit
```

With `print_jobs:read`, save the returned ID as `CLOUDPRINT_JOB_ID` and run
`python examples/printing.py status "$CLOUDPRINT_JOB_ID"`. A `printed` job reached the
operating system's print queue.

After a timeout, retry with the **same file, printer, options and key**. Use a new key
only for a new print. For HTTP 429, respect `Retry-After` when supplied.
See [errors and retries](https://github.com/cloudprint-me/cloudprint-python/blob/main/docs/printing.md#configuration-and-errors).

## More examples

- [Print large PDFs, ZPL labels and documents from URLs](https://github.com/cloudprint-me/cloudprint-python/blob/main/docs/printing.md#documents-urls-and-raw-labels).
- [List printers with the asynchronous client](https://github.com/cloudprint-me/cloudprint-python/blob/main/docs/printing.md#async-applications).
- [Connect customer accounts](https://github.com/cloudprint-me/cloudprint-python/blob/main/docs/applications.md) through the [Developer Platform](https://cloudprint.me/docs/developer-platform/).
- [Provision Managed Accounts and invite computers](https://github.com/cloudprint-me/cloudprint-python/blob/main/docs/applications.md#provision-a-managed-account). Try [application.py](https://github.com/cloudprint-me/cloudprint-python/blob/main/examples/application.py).

[API explorer](https://cloudprint.me/docs/api/v1/explorer/) · [OpenAPI](https://public-api.cloudprint.me/openapi.json) · [Issues](https://github.com/cloudprint-me/cloudprint-python/issues) · [Security](https://github.com/cloudprint-me/.github/blob/main/SECURITY.md) · [MIT license](https://github.com/cloudprint-me/cloudprint-python/blob/main/LICENSE)
