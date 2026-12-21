from __future__ import annotations

import inspect
import json
import os
from contextlib import AsyncExitStack
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from cloudprint_sdk import (
    Application,
    AsyncApplication,
    AsyncCloudPrint,
    AsyncDownloads,
    CloudPrint,
    Downloads,
)

API = "https://api.example.test"
CANONICAL_API = "https://public-api.cloudprint.me"
CALLBACK = "https://shop.example.test/callback"
ACCOUNT = "0198b5c4-5ca1-7000-8000-000000000001"
INSTALLATION = "0198b5c4-5ca1-7000-8000-000000000002"
PRINTER = "0198b5c4-5ca1-7000-8000-000000000003"
DOCUMENT = "0198b5c4-5ca1-7000-8000-000000000004"
JOB = "0198b5c4-5ca1-7000-8000-000000000005"
RELATIONSHIP = "0198b5c4-5ca1-7000-8000-000000000006"
ENROLLMENT = "0198b5c4-5ca1-7000-8000-000000000007"
AGENT = "0198b5c4-5ca1-7000-8000-000000000008"


@pytest.fixture(scope="session")
def spec():
    fixture = Path(__file__).parent / "fixtures" / "openapi.json"
    return json.loads(Path(os.environ.get("CLOUDPRINT_OPENAPI", fixture)).read_bytes())


@pytest.fixture(scope="session")
def key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def pem(key):
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )


async def result(value):
    """Run the same behavioral assertions against both clients."""
    return await value if inspect.isawaitable(value) else value


class SDK:
    def __init__(self, mode, stack, key):
        self.asynchronous = mode == "async"
        self.stack = stack
        self.key = key

    async def enter(self, context):
        if self.asynchronous:
            return await self.stack.enter_async_context(context)
        return self.stack.enter_context(context)

    async def account(self, handler, **kwargs):
        cls = AsyncCloudPrint if self.asynchronous else CloudPrint
        options = dict(client_id="shop", client_secret="a +&=", api_url=API) | kwargs
        return await self.enter(cls(**options, transport=httpx.MockTransport(handler)))

    async def application(self, handler, **kwargs):
        cls = AsyncApplication if self.asynchronous else Application
        options = (
            dict(client_id="app", key_id="kid", private_key=pem(self.key), api_url=API) | kwargs
        )
        return await self.enter(cls(**options, transport=httpx.MockTransport(handler)))

    async def downloads(self, handler, **kwargs):
        cls = AsyncDownloads if self.asynchronous else Downloads
        return await self.enter(cls(api_url=API, transport=httpx.MockTransport(handler), **kwargs))


@pytest.fixture(params=["sync", "async"])
async def sdk(request, key):
    async with AsyncExitStack() as stack:
        yield SDK(request.param, stack, key)


def oauth(token="oauth", scope="printers:read", ttl=900):
    return dict(access_token=token, token_type="Bearer", expires_in=ttl, scope=scope)


def issued(installation=INSTALLATION, permissions=None, token="issued"):
    return dict(
        access_token=token,
        token_type="Bearer",
        expires_in=3600,
        account_id=ACCOUNT,
        installation_id=installation,
        permissions=permissions or ["printers:read"],
    )
