"""Credential handling and the in-process bearer token cache."""

from __future__ import annotations

import hashlib
import inspect
import json
import re
import secrets
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable
from threading import Lock

import anyio
import jwt
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from jwt.utils import base64url_encode
from pydantic import SecretStr

from ._requests import normalize_permissions, origin
from .errors import InvalidResponse, SigningError
from .models import AccountContext, AccountToken, InstallationToken, Permission

_BEARER = re.compile(r"[a-zA-Z0-9._~+/-]+=*")


def bearer(value: object) -> SecretStr:
    if not isinstance(value, str) or not _BEARER.fullmatch(value):
        raise ValueError("Provide the bare access token without the Bearer prefix.")
    return SecretStr(value)


def validate_context(
    context: AccountContext, token: AccountToken | InstallationToken, client_id: str
) -> None:
    if isinstance(token, InstallationToken):
        if (
            context.authorization_mode != "app_installation"
            or context.installation_id is None
            or context.installation_id.lower() != token.installation_id.lower()
            or context.account_id.lower() != token.account_id.lower()
            or set(context.permissions) != set(token.permissions)
        ):
            raise InvalidResponse("Account context does not match the installation token.")
    elif (
        context.authorization_mode != "client_credentials"
        or context.installation_id is not None
        or context.client_app_id is None
        or context.client_app_id.lower() != client_id.lower()
        or set(context.scopes) != set(token.scope.split())
    ):
        raise InvalidResponse("Account context does not match the OAuth client and token.")


def _encoded(value: dict[str, str | int]) -> bytes:
    return base64url_encode(json.dumps(value, separators=(",", ":")).encode())


class ApplicationKey:
    def __init__(
        self,
        client_id: str,
        key_id: str,
        private_key: bytes | str | None,
        signer: Callable[[bytes], bytes] | None,
        audience_origin: str,
    ) -> None:
        if not client_id.strip() or not key_id.strip():
            raise ValueError("An application client ID and key ID are required.")
        self.client_id = client_id
        self.key_id = key_id
        self.audience_origin: str = origin(audience_origin.removesuffix("/"))
        self._key: RSAPrivateKey | Callable[[bytes], bytes]
        self.fingerprint: str
        if private_key is None:
            if (
                not callable(signer)
                or inspect.iscoroutinefunction(signer)
                or inspect.iscoroutinefunction(type(signer).__call__)
            ):
                raise ValueError("Provide a private key or a synchronous RS256 signer.")
            self._key = signer
            # A remote key can rotate behind a callable. Never share across applications.
            self.fingerprint = secrets.token_hex(32)
            return
        if signer is not None:
            raise ValueError("Provide only one of private_key and signer.")
        pem = private_key.encode() if isinstance(private_key, str) else private_key
        try:
            key = serialization.load_pem_private_key(pem, password=None)
        except (ValueError, TypeError, UnsupportedAlgorithm):
            key = None
        if not isinstance(key, RSAPrivateKey) or key.key_size < 2048:
            raise ValueError("Use an unencrypted PEM RSA private key of at least 2048 bits.")
        self._key = key
        public = key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )
        self.fingerprint = hashlib.sha256(public).hexdigest()

    async def async_sign(self, audience_path: str) -> str:
        signed = await anyio.to_thread.run_sync(self._sign, audience_path)
        await anyio.lowlevel.checkpoint_if_cancelled()
        return self._fresh(*signed)

    def sign(self, audience_path: str) -> str:
        return self._fresh(*self._sign(audience_path))

    @staticmethod
    def _fresh(assertion: str, expires_at: int) -> str:
        if time.time() >= expires_at:
            raise SigningError("The application assertion expired during signing.")
        return assertion

    def _sign(self, audience_path: str) -> tuple[str, int]:
        now = int(time.time())
        expires_at = now + 120
        claims: dict[str, str | int] = {
            "iss": self.client_id,
            "sub": self.client_id,
            "aud": self.audience_origin + audience_path,
            "iat": now,
            "exp": expires_at,
            "jti": secrets.token_hex(16),
        }
        if isinstance(self._key, RSAPrivateKey):
            token = jwt.encode(claims, self._key, algorithm="RS256", headers={"kid": self.key_id})
            return token, expires_at
        header = _encoded({"alg": "RS256", "typ": "JWT", "kid": self.key_id})
        message = header + b"." + _encoded(claims)
        try:
            signature = self._key(message)
        except Exception:
            # Provider exceptions can include credentials. Raise outside the handler.
            pass
        else:
            if type(signature) is bytes and 256 <= len(signature) <= 1024:
                return (message + b"." + base64url_encode(signature)).decode("ascii"), expires_at
        raise SigningError("The application signer failed to return an RS256 signature.")


class Credentials:
    def __init__(
        self,
        api_url: str,
        client_id: str,
        secret: str | ApplicationKey,
        grants: Iterable[Permission] | None,
        installation_id: str | None = None,
    ) -> None:
        self.grants: list[Permission] | None = (
            normalize_permissions(grants) if grants is not None else None
        )
        self.client_id = client_id
        self.secret = secret
        self.installation_id = installation_id
        self.path: str = "/oauth/token"
        if isinstance(secret, ApplicationKey):
            self.path = f"/developer-api/v1/app-installations/{installation_id}/access-tokens"
            identity = [secret.key_id, secret.fingerprint, secret.audience_origin]
        else:
            if not client_id.strip() or not secret:
                raise ValueError("An account client ID and secret are required.")
            identity = [secret]
        scope = sorted(self.grants) if self.grants is not None else None
        self.cache_key: bytes = hashlib.sha256(
            json.dumps([api_url, self.path, client_id, identity, scope]).encode()
        ).digest()

    def validate(self, token: AccountToken | InstallationToken) -> None:
        value = token.access_token.get_secret_value()
        if token.token_type.lower() != "bearer" or not _BEARER.fullmatch(value):
            raise InvalidResponse("Invalid bearer token.")
        if isinstance(token, InstallationToken):
            if token.installation_id.lower() != self.installation_id:
                raise InvalidResponse("Token belongs to a different installation.")
            granted = set(token.permissions)
            if len(granted) != len(token.permissions):
                raise InvalidResponse("Duplicate installation token permission.")
        else:
            granted = set(token.scope.split())
        if self.grants is not None and granted != set(self.grants):
            raise InvalidResponse("Token permissions differ from the requested permissions.")


class TokenCache:
    """Bounded, thread-safe in-memory cache. Share an instance across trusted SDK clients."""

    _REFRESH_MARGIN = 30

    def __init__(self, max_size: int = 256) -> None:
        if max_size < 1:
            raise ValueError("Token cache size must be positive.")
        self._max_size = max_size
        self._lock = Lock()
        self._tokens: OrderedDict[bytes, tuple[float, AccountToken | InstallationToken]] = (
            OrderedDict()
        )

    def get(self, key: bytes) -> AccountToken | InstallationToken | None:
        with self._lock:
            entry = self._tokens.get(key)
            if entry is None:
                return None
            expires_at, token = entry
            remaining = expires_at - time.monotonic()
            if remaining <= self._REFRESH_MARGIN:
                del self._tokens[key]
                return None
            self._tokens.move_to_end(key)
            return token.model_copy(update={"expires_in": int(remaining)})

    def put(self, key: bytes, token: AccountToken | InstallationToken, issued_at: float) -> None:
        expires_at = issued_at + token.expires_in
        if expires_at - time.monotonic() <= self._REFRESH_MARGIN:
            return
        with self._lock:
            self._tokens[key] = (expires_at, token)
            self._tokens.move_to_end(key)
            if len(self._tokens) > self._max_size:
                self._tokens.popitem(last=False)

    def reject(self, key: bytes, rejected: AccountToken | InstallationToken) -> None:
        # A late 401 must not evict another client's new token.
        with self._lock:
            entry = self._tokens.get(key)
            if entry is not None and entry[1].access_token == rejected.access_token:
                del self._tokens[key]
