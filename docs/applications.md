# Developer Platform and Managed Accounts

[Install the SDK](https://github.com/cloudprint-me/cloudprint-python/blob/main/README.md#install).
Connect [an existing CloudPrint account](https://cloudprint.me/docs/developer-platform/) when a customer already uses CloudPrint.
Use [Managed Accounts](https://cloudprint.me/docs/developer-platform/managed-accounts/) to create a new account for a customer and invite their first computer.

## Set up an application

Create an Application in the [Developer Portal](https://developer.cloudprint.me).
Register the exact callback URI and upload the public key. Keep the matching RSA
private key (at least 2048 bits, unencrypted PEM) on the server.

```python
import os
import secrets
from pathlib import Path

from cloudprint_sdk import Application, InvalidResponse, Onboarding, Permission, callbacks

permissions: list[Permission] = [
    "printers:read",
    "documents:write",
    "print_jobs:write",
    "print_jobs:read",
]
callback_uri = "https://shop.example.com/cloudprint/callback"


def application() -> Application:
    return Application(
        client_id=os.environ["CLOUDPRINT_APP_CLIENT_ID"],
        key_id=os.environ["CLOUDPRINT_KEY_ID"],
        private_key=Path(os.environ["CLOUDPRINT_PRIVATE_KEY_PATH"]).read_bytes(),
    )
```

## Sign with a KMS or HSM

Pass a synchronous `signer` callable instead of `private_key`. It receives the exact
JWT signing input as bytes. Sign those bytes once with RSA PKCS#1 v1.5 and SHA-256
(RS256) using the registered key. Return the raw signature bytes. Configure a
timeout in your signing provider. `AsyncApplication` runs this callable in a worker
thread, so use a thread-safe adapter.

```python
from collections.abc import Callable


def signed_application(sign_rs256: Callable[[bytes], bytes]) -> Application:
    return Application(
        client_id=os.environ["CLOUDPRINT_APP_CLIENT_ID"],
        key_id=os.environ["CLOUDPRINT_KEY_ID"],
        signer=sign_rs256,
    )
```

The SDK sets the key ID, audience, issuer, subject, a fresh JWT ID and a 120-second
lifetime. It raises `SigningError` before sending if the provider fails, the result
is outside the supported range of 256–1024 bytes, or the assertion has expired.
CloudPrint verifies the signature. Each Application instance using an external
signer has its own token cache entries. Recreate it after rotating the remote key.

## Connect a customer's existing account

Generate a new state, bind it to the signed-in customer and pending operation in your
server-side session, then redirect the browser to the consent URL.

```python
state = secrets.token_urlsafe(32)
with application() as app:
    consent_url = app.authorization_url(
        redirect_uri=callback_uri,
        state=state,
        permissions=permissions,
    )
```

On return, supply the decoded callback query as a single-value mapping. Reject
duplicate parameters before flattening the query. Load and consume the saved state
once. Both callback helpers compare state in constant time and raise `ValueError` on
a mismatch or malformed result.

```python
def finish_installation(query: dict[str, str], saved_state: str):
    installation_id = callbacks.installation(query, expected_state=saved_state)
    if installation_id is None:  # The customer cancelled.
        return None
    with application() as app:
        client = app.installation(installation_id, permissions=permissions)
        return client.me()
```

Verify the returned account before saving the installation against your customer.
Resolve future installation IDs from that authenticated tenant mapping. Never use
an arbitrary browser-supplied ID to authorize printing. An installation client shares
its parent application's connections, so use it inside the parent's lifetime.

## Provision a Managed Account

The first call creates the account and its first invitation. Generate a single-use
state with `secrets.token_urlsafe(32)`. Persist the state, key and complete request
before submitting. The registered return URI must omit `result`, `state` and `agent_id`.

```python
def provision(customer_id: str, name: str, saved_state: str, saved_key: str):
    with application() as app:
        return app.managed_accounts.create(
            external_customer_id=customer_id,
            name=name,
            onboarding=Onboarding(return_uri=callback_uri, state=saved_state),
            permissions=permissions,
            idempotency_key=saved_key,
        )
```

Save the returned `relationship_id` for administration, `installation_id` for printing,
and `agent_enrollment_id` for this setup attempt. When `account.agent_onboarding_url`
is present, use `account.agent_onboarding_url.get_secret_value()` only when handing
the complete link to the intended user. Preserve the fragment. Never log, cache or
rebuild this URL. Send `Cache-Control: private, no-store` on responses carrying it.

To connect another computer, use fresh state and a new key. Pass
`replaces_enrollment_id` to replace a pending invitation. After a lost response,
repeat the exact request. The SDK signs each call with a new RS256 assertion.

```python
def invite(relationship_id: str, saved_state: str, saved_key: str):
    with application() as app:
        return app.managed_accounts.invitations(relationship_id).create(
            name="Warehouse desk",
            onboarding=Onboarding(callback_uri, saved_state),
            idempotency_key=saved_key,
        )
```

On return, consume the saved state once and check the exact invitation on the server.
Verify that the installation belongs to the expected Managed Account before listing
printers. A connected computer may have no online printers.

```python
def connected_printers(
    query: dict[str, str], saved_state: str, relationship_id: str, enrollment_id: str
):
    agent_id = callbacks.onboarding(query, expected_state=saved_state)
    if agent_id is None:  # The invitation expired.
        return []
    with application() as app:
        accounts = app.managed_accounts
        invite = accounts.invitations(relationship_id).get(enrollment_id)
        if invite.status != "claimed" or invite.agent_id != agent_id:
            return []
        account = accounts.get(relationship_id)
        if not account.is_ready_to_print or account.installation_id is None:
            return []
        client = app.installation(account.installation_id, permissions=["printers:read"])
        if client.me().account_id.lower() != account.cloudprint_account_id.lower():
            raise InvalidResponse("The installation belongs to a different Managed Account.")
        printers = client.printers.iter_all()
        return [
            p
            for p in printers
            if p.agent_id == agent_id and p.agent_status == "online" and p.status == "online"
        ]
```

## Resource guide

| Object | Methods |
| --- | --- |
| Account or installation client | `me()`, `access_token()`, `agents.list()`, `printers.list()`, `documents.upload()` |
| `client.print_jobs` | `create()`, `from_file()`, `from_base64()`, `from_url()`, `get()`, `list()` |
| `app` | `authorization_url()`, `installation()`, `usage(period="2026-10")` |
| `accounts = app.managed_accounts` | `create()`, `get()`, `list()`, `suspend()`, `resume()`, `close()` |
| `accounts.invitations(relationship_id)` | `create()`, `get()`, `list()`, `revoke()` |
| `accounts.agents(relationship_id)` | `list()`, `revoke()` |

Access tokens and invitation links use Pydantic `SecretStr`. Extract their value only
when required. The SDK attaches tokens automatically.

## Run the application examples

Set `CLOUDPRINT_APP_CLIENT_ID`, `CLOUDPRINT_KEY_ID` and `CLOUDPRINT_PRIVATE_KEY_PATH`.
Download [application.py](https://github.com/cloudprint-me/cloudprint-python/blob/main/examples/application.py) and run these read-only commands from the directory where you saved it.

```sh
python application.py printers "$INSTALLATION_ID"
python application.py accounts
```

Run `python application.py provision --help` for the required inputs.
Creating an account requires `--create`, a customer ID, a name, a saved idempotency key,
`CLOUDPRINT_RETURN_URI` and the corresponding saved `CLOUDPRINT_STATE`. The command
prints the relationship ID and status only.
