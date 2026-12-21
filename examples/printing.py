"""List printers, check a job or explicitly submit a PDF, ZPL label or hosted PDF."""

import argparse
import os
import sys
from pathlib import Path

from cloudprint_sdk import APIError, CloudPrint, CloudPrintError, TransportError


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("printers")
    actions.add_parser("status").add_argument("job_id")
    for action in ("pdf", "zpl", "url"):
        submit = actions.add_parser(action, allow_abbrev=False)
        if action != "url":
            submit.add_argument("file", type=Path)
        submit.add_argument("--printer-id", required=True)
        submit.add_argument("--idempotency-key", required=True)
        submit.add_argument(
            "--submit", action="store_true", required=True, help="Send to the printer"
        )
    args = parser.parse_args()

    with CloudPrint(
        client_id=os.environ["CLOUDPRINT_CLIENT_ID"],
        client_secret=os.environ["CLOUDPRINT_CLIENT_SECRET"],
    ) as client:
        if args.action == "printers":
            for printer in client.printers.iter_all():
                print(printer.id, printer.name, printer.status)
            return
        if args.action == "status":
            job = client.print_jobs.get(args.job_id)
        elif args.action == "url":
            job = client.print_jobs.from_url(
                printer_id=args.printer_id,
                url=os.environ["CLOUDPRINT_PDF_URL"],
                idempotency_key=args.idempotency_key,
            )
        else:
            job = client.print_jobs.from_file(
                printer_id=args.printer_id,
                file=args.file,
                language="zpl" if args.action == "zpl" else None,
                idempotency_key=args.idempotency_key,
            )
        print(job.id, job.status)


if __name__ == "__main__":
    try:
        main()
    except APIError as error:
        print(f"CloudPrint returned HTTP {error.status_code}.", file=sys.stderr)
        if error.status_code == 429:
            print("Wait before retrying. Reuse the original idempotency key.", file=sys.stderr)
        sys.exit(1)
    except TransportError:
        sys.exit("Unknown outcome. Reuse the same payload and idempotency key on retry.")
    except (CloudPrintError, KeyError, OSError, ValueError):
        sys.exit("Check the API response, credentials, file and print options.")
