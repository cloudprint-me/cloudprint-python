"""Read installation printers, list Managed Accounts, or provision one with explicit consent."""

import argparse
import os
import sys
from pathlib import Path

from cloudprint_sdk import APIError, Application, CloudPrintError, Onboarding


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("printers").add_argument("installation_id")
    actions.add_parser("accounts")
    create = actions.add_parser("provision", allow_abbrev=False)
    create.add_argument("--customer-id", required=True)
    create.add_argument("--name", required=True)
    create.add_argument("--idempotency-key", required=True)
    create.add_argument("--create", action="store_true", required=True, help="Create the account")
    args = parser.parse_args()

    with Application(
        client_id=os.environ["CLOUDPRINT_APP_CLIENT_ID"],
        key_id=os.environ["CLOUDPRINT_KEY_ID"],
        private_key=Path(os.environ["CLOUDPRINT_PRIVATE_KEY_PATH"]).read_bytes(),
    ) as app:
        if args.action == "printers":
            client = app.installation(args.installation_id, permissions=["printers:read"])
            for printer in client.printers.iter_all():
                print(printer.id, printer.name, printer.status)
        elif args.action == "accounts":
            for account in app.managed_accounts.iter_all():
                print(account.relationship_id, account.status, account.is_ready_to_print)
        else:
            created = app.managed_accounts.create(
                external_customer_id=args.customer_id,
                name=args.name,
                onboarding=Onboarding(
                    return_uri=os.environ["CLOUDPRINT_RETURN_URI"],
                    state=os.environ["CLOUDPRINT_STATE"],
                ),
                permissions=["printers:read"],
                idempotency_key=args.idempotency_key,
            )
            # Deliver the invitation privately in your application. Never print the link.
            print(created.relationship_id, created.status)


if __name__ == "__main__":
    try:
        main()
    except APIError as error:
        sys.exit(f"CloudPrint returned HTTP {error.status_code}.")
    except (CloudPrintError, KeyError, OSError, ValueError):
        sys.exit("Check application credentials and inputs. Keep the original key on retry.")
