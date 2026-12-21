from __future__ import annotations

import time
from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import asdict
from os import PathLike
from pathlib import Path
from types import TracebackType
from typing import BinaryIO, Generic, Self, TypeVar, Unpack

import anyio
import httpx
from pydantic import BaseModel, SecretStr

from . import _files
from ._auth import ApplicationKey, Credentials, TokenCache, bearer, validate_context
from ._files import Upload, async_cleanup
from ._requests import (
    ACCOUNT_URL,
    ACCOUNTS,
    API_URL,
    JOBS,
    PARTNER,
    PrintOptions,
    authorization_url,
    canonical_id,
    check_customer,
    check_resource,
    document_fields,
    headers,
    idempotency,
    normalize_permissions,
    origin,
    pagination,
    print_body,
    segment,
)
from .callbacks import Onboarding
from .errors import APIError, InvalidResponse, TransportError, decode
from .models import (
    AccountContext,
    AccountToken,
    Agent,
    AgentPage,
    InstallationToken,
    Invitation,
    IssuedInvitation,
    ManagedAccount,
    ManagedAccountView,
    ManagedAgent,
    Page,
    Permission,
    Printer,
    PrinterPage,
    PrintJob,
    PrintJobPage,
    RawLanguage,
    ReleaseCatalog,
    UploadedDocument,
    Usage,
)

T = TypeVar("T", bound=BaseModel)
_DEFAULT_TIMEOUT = httpx.Timeout(60, connect=5)


class _Session:
    def __init__(
        self,
        api_url: str,
        request_id: str | None,
        timeout: float | httpx.Timeout,
        transport: httpx.AsyncBaseTransport | None,
    ) -> None:
        self.url: str = origin(api_url)
        self.headers: dict[str, str] = headers(request_id)
        self.http: httpx.AsyncClient = httpx.AsyncClient(
            timeout=timeout, transport=transport, follow_redirects=False, trust_env=False
        )

    def ensure_open(self) -> None:
        if self.http.is_closed:
            raise RuntimeError("The CloudPrint client is closed.")

    async def send(self, request: httpx.Request, *, stream: bool = False) -> httpx.Response:
        # Honor pending cancellation even when a transport performs no async I/O.
        await anyio.sleep(0)
        try:
            response = await self.http.send(request, stream=True)
            if not stream:
                try:
                    await response.aread()
                finally:
                    with async_cleanup():
                        await response.aclose()
            return response
        except httpx.HTTPError:
            pass
        raise TransportError("CloudPrint request failed. The outcome may be unknown.")


class _Owner:
    def __init__(self, session: _Session) -> None:
        self._session = session

    async def __aenter__(self) -> Self:
        await self._session.http.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        with async_cleanup():
            await self._session.http.__aexit__(exc_type, exc, traceback)

    async def aclose(self) -> None:
        with async_cleanup():
            await self._session.http.aclose()


class _Tokens:
    def __init__(self, session: _Session, auth: Credentials, cache: TokenCache) -> None:
        self._api = session
        self._auth = auth
        self._cache = cache
        self._lock = anyio.Lock()
        self._account_id: str | None = None

    def _check_account(self, token: AccountToken | InstallationToken) -> None:
        if isinstance(token, InstallationToken):
            account_id = token.account_id.lower()
            if self._account_id is not None and self._account_id != account_id:
                self.reject(token)
                raise InvalidResponse("The installation token identifies a different account.")
            self._account_id = account_id

    async def access_token(self) -> AccountToken | InstallationToken:
        """Obtain a bearer token, reusing a valid cached token when possible."""
        async with self._lock:
            self._api.ensure_open()
            auth = self._auth
            cached = self._cache.get(auth.cache_key)
            if cached is not None:
                self._check_account(cached)
                return cached
            url = self._api.url + auth.path
            issued_at = time.monotonic()
            if isinstance(auth.secret, ApplicationKey):
                assertion = await auth.secret.async_sign(auth.path)
                request = httpx.Request(
                    "POST",
                    url,
                    headers={
                        **self._api.headers,
                        "Authorization": "Bearer " + assertion,
                    },
                    json={} if auth.grants is None else {"permissions": auth.grants},
                )
                token = decode(await self._api.send(request), InstallationToken)
            else:
                form = {
                    "grant_type": "client_credentials",
                    "client_id": auth.client_id,
                    "client_secret": auth.secret,
                }
                if auth.grants is not None:
                    form["scope"] = " ".join(auth.grants)
                request = httpx.Request("POST", url, headers=self._api.headers, data=form)
                token = decode(await self._api.send(request), AccountToken)
            auth.validate(token)
            self._check_account(token)
            self._cache.put(auth.cache_key, token, issued_at)
            return token

    def reject(self, token: AccountToken | InstallationToken) -> None:
        self._cache.reject(self._auth.cache_key, token)

    def check_context(
        self, context: AccountContext, token: AccountToken | InstallationToken
    ) -> None:
        try:
            validate_context(context, token, self._auth.client_id)
        except InvalidResponse:
            self.reject(token)
            raise


class _PrintAPI:
    def __init__(self, session: _Session, auth: _Tokens | SecretStr) -> None:
        self._api = session
        self._auth = auth

    async def request(
        self,
        method: str,
        path: str,
        model: type[T],
        *,
        params: dict[str, str] | None = None,
        body: dict[str, object] | None = None,
        key: str | None = None,
        upload: Upload | None = None,
    ) -> T:
        extra = {} if key is None else idempotency(key, 128)

        async def send(secret: SecretStr) -> httpx.Response:
            request = httpx.Request(
                method,
                self._api.url + path,
                params=params,
                json=body,
                headers={
                    **self._api.headers,
                    **extra,
                    "Authorization": "Bearer " + secret.get_secret_value(),
                },
            )
            if upload is not None:
                request = await _files.async_upload(request, upload)
            return await self._api.send(request)

        if isinstance(self._auth, SecretStr):
            return decode(await send(self._auth), model)

        retry = upload is None or upload.seekable
        while True:
            token = await self._auth.access_token()
            response = await send(token.access_token)
            if response.status_code == 401:
                self._auth.reject(token)
                if retry:
                    retry = False
                    continue
            result = decode(response, model)
            if isinstance(result, AccountContext):
                self._auth.check_context(result, token)
            return result


class _Printing:
    def __init__(self, session: _Session, auth: _Tokens | SecretStr) -> None:
        self._printing = _PrintAPI(session, auth)
        self.agents: Agents = Agents(self._printing)
        self.printers: Printers = Printers(self._printing)
        self.documents: Documents = Documents(self._printing)
        self.print_jobs: PrintJobs = PrintJobs(self._printing)

    async def me(self) -> AccountContext:
        return await self._printing.request("GET", "/api/v1/me", AccountContext)


class AsyncBearerClient(_Printing, _Owner):
    """Print with a supplied access token. A rejected token is never refreshed or retried."""

    def __init__(
        self,
        *,
        access_token: str,
        api_url: str = API_URL,
        request_id: str | None = None,
        timeout: float | httpx.Timeout = _DEFAULT_TIMEOUT,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        token = bearer(access_token)
        session = _Session(api_url, request_id, timeout, transport)
        _Owner.__init__(self, session)
        _Printing.__init__(self, session, token)


class AsyncPrinting(_Printing):
    """Printing resources bound to one account or installation."""

    def __init__(self, session: _Session, auth: Credentials, cache: TokenCache) -> None:
        self._tokens = _Tokens(session, auth, cache)
        super().__init__(session, self._tokens)

    async def access_token(self) -> AccountToken | InstallationToken:
        return await self._tokens.access_token()


class AsyncCloudPrint(AsyncPrinting, _Owner):
    """CloudPrint Account API client using OAuth client credentials."""

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        scopes: Iterable[Permission] | None = None,
        api_url: str = API_URL,
        token_cache: TokenCache | None = None,
        request_id: str | None = None,
        timeout: float | httpx.Timeout = _DEFAULT_TIMEOUT,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        auth = Credentials(api_url, client_id, client_secret, scopes)
        session = _Session(api_url, request_id, timeout, transport)
        _Owner.__init__(self, session)
        AsyncPrinting.__init__(self, session, auth, token_cache or TokenCache())


class _Resource:
    def __init__(self, client: _PrintAPI) -> None:
        self._request = client.request


class _Paginated(ABC, Generic[T]):
    @abstractmethod
    async def list(self, *, limit: int | None = None, cursor: str | None = None) -> Page[T]: ...

    def iter_all(self, *, limit: int | None = None, cursor: str | None = None) -> AsyncIterator[T]:
        """Yield items lazily. The limit controls page size, not the total number of items."""
        pages = self.iter_pages(limit=limit, cursor=cursor)
        return (item async for page in pages for item in page.items)

    async def iter_pages(
        self, *, limit: int | None = None, cursor: str | None = None
    ) -> AsyncIterator[Page[T]]:
        """Fetch one page on demand, retaining its cursor for resumable operations."""
        seen = {cursor} if cursor is not None else set[str]()
        while True:
            await anyio.sleep(0)
            page = await self.list(limit=limit, cursor=cursor)
            cursor = page.next_cursor
            if cursor in seen:
                raise InvalidResponse("CloudPrint returned a repeated pagination cursor.")
            yield page
            if cursor is None:
                return
            seen.add(cursor)


class Agents(_Resource, _Paginated[Agent]):
    async def list(self, *, limit: int | None = None, cursor: str | None = None) -> AgentPage:
        return await self._request(
            "GET", "/api/v1/agents", AgentPage, params=pagination(limit, cursor)
        )


class Printers(_Resource, _Paginated[Printer]):
    async def list(self, *, limit: int | None = None, cursor: str | None = None) -> PrinterPage:
        return await self._request(
            "GET", "/api/v1/printers", PrinterPage, params=pagination(limit, cursor)
        )


class Documents(_Resource):
    async def upload(
        self,
        file: str | PathLike[str] | BinaryIO,
        *,
        filename: str | None = None,
        language: RawLanguage | None = None,
    ) -> UploadedDocument:
        """Upload a path or a caller-owned binary stream as multipart data."""
        if isinstance(file, (str, PathLike)):
            path = Path(file)
            async with _files.async_file(path) as stream:
                return await self.upload(
                    stream, filename=path.name if filename is None else filename, language=language
                )
        if filename is None:
            raise ValueError("Specify a filename when uploading a stream.")
        upload = Upload(file, filename, language)
        return await self._request("POST", "/api/v1/documents", UploadedDocument, upload=upload)


class PrintJobs(_Resource, _Paginated[PrintJob]):
    async def get(self, print_job_id: str) -> PrintJob:
        job = await self._request("GET", f"{JOBS}/{segment(print_job_id)}", PrintJob)
        check_resource(print_job_id, job.id)
        return job

    async def list(self, *, limit: int | None = None, cursor: str | None = None) -> PrintJobPage:
        return await self._request("GET", JOBS, PrintJobPage, params=pagination(limit, cursor))

    async def _submit(
        self,
        path: str,
        body: dict[str, object],
        key: str | None,
        filename: str | None = None,
    ) -> PrintJob:
        if filename is not None:
            body["document_filename"] = filename
        job = await self._request("POST", path, PrintJob, body=body, key=key)
        if job.printer_id.lower() != body["printer_id"] or (
            "document_id" in body and job.document_id.lower() != body["document_id"]
        ):
            raise InvalidResponse("The print job does not match the requested printer or document.")
        return job

    async def create(
        self,
        *,
        printer_id: str,
        document_id: str,
        idempotency_key: str | None = None,
        **options: Unpack[PrintOptions],
    ) -> PrintJob:
        """Submit a previously uploaded document."""
        body = print_body(printer_id, options)
        body["document_id"] = canonical_id(document_id)
        return await self._submit(JOBS, body, idempotency_key)

    async def from_file(
        self,
        *,
        printer_id: str,
        file: str | PathLike[str],
        language: RawLanguage | None = None,
        idempotency_key: str | None = None,
        **options: Unpack[PrintOptions],
    ) -> PrintJob:
        """Send a small file in one request. Use documents.upload for large files."""
        path = Path(file)
        return await self.from_base64(
            printer_id=printer_id,
            document_base64=await _files.async_read(path),
            filename=path.name,
            language=language,
            idempotency_key=idempotency_key,
            **options,
        )

    async def from_base64(
        self,
        *,
        printer_id: str,
        document_base64: str,
        filename: str | None = None,
        language: RawLanguage | None = None,
        idempotency_key: str | None = None,
        **options: Unpack[PrintOptions],
    ) -> PrintJob:
        body = print_body(printer_id, options)
        body.update(document_fields(language))
        body["document_base64"] = document_base64
        return await self._submit(JOBS + "/from-base64", body, idempotency_key, filename)

    async def from_url(
        self,
        *,
        printer_id: str,
        url: str,
        filename: str | None = None,
        language: RawLanguage | None = None,
        idempotency_key: str | None = None,
        **options: Unpack[PrintOptions],
    ) -> PrintJob:
        body = print_body(printer_id, options)
        body.update(document_fields(language))
        body["document_url"] = url
        return await self._submit(JOBS + "/from-url", body, idempotency_key, filename)


class _PartnerAPI:
    def __init__(self, session: _Session, key: ApplicationKey) -> None:
        self._session = session
        self._key = key

    async def send(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        body: dict[str, object] | None = None,
        extra: dict[str, str] | None = None,
    ) -> httpx.Response:
        session = self._session
        session.ensure_open()
        assertion = await self._key.async_sign(PARTNER)
        request = httpx.Request(
            method,
            session.url + path,
            params=params,
            json=body,
            headers={**session.headers, **(extra or {}), "Authorization": "Bearer " + assertion},
        )
        response = await session.send(request)
        if not response.is_success:
            raise APIError(response)
        return response

    async def get(self, path: str, model: type[T], params: dict[str, str] | None = None) -> T:
        return decode(await self.send("GET", path, params=params), model)

    async def create(self, path: str, model: type[T], body: dict[str, object], key: str) -> T:
        extra = idempotency(key, 200)
        return decode(await self.send("POST", path, body=body, extra=extra), model)


class AsyncApplication(_Owner):
    """Developer Platform client. Installation clients share its connection pool."""

    def __init__(
        self,
        *,
        client_id: str,
        key_id: str,
        private_key: str | bytes | None = None,
        signer: Callable[[bytes], bytes] | None = None,
        api_url: str = API_URL,
        account_url: str = ACCOUNT_URL,
        audience_origin: str = API_URL,
        token_cache: TokenCache | None = None,
        request_id: str | None = None,
        timeout: float | httpx.Timeout = _DEFAULT_TIMEOUT,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._account_url = origin(account_url)
        self._key = ApplicationKey(client_id, key_id, private_key, signer, audience_origin)
        self._cache = token_cache or TokenCache()
        super().__init__(_Session(api_url, request_id, timeout, transport))
        self._partner = _PartnerAPI(self._session, self._key)
        self.managed_accounts: ManagedAccounts = ManagedAccounts(self._partner)

    def authorization_url(
        self, *, redirect_uri: str, state: str, permissions: Iterable[Permission]
    ) -> str:
        """Build a consent URL. Store state with the signed-in customer before redirecting."""
        return authorization_url(
            self._account_url, self._key.client_id, redirect_uri, state, permissions
        )

    def installation(
        self, installation_id: str, *, permissions: Iterable[Permission] | None = None
    ) -> AsyncPrinting:
        auth = Credentials(
            self._session.url,
            self._key.client_id,
            self._key,
            permissions,
            canonical_id(installation_id),
        )
        return AsyncPrinting(self._session, auth, self._cache)

    async def usage(self, period: str | None = None) -> Usage:
        params = {"period": period} if period is not None else None
        return await self._partner.get(PARTNER + "/usage", Usage, params)


class ManagedAccounts(_Paginated[ManagedAccountView]):
    def __init__(self, api: _PartnerAPI) -> None:
        self._api = api

    async def create(
        self,
        *,
        external_customer_id: str,
        name: str,
        onboarding: Onboarding,
        idempotency_key: str,
        permissions: Iterable[Permission] | None = None,
    ) -> ManagedAccount:
        """Provision the account and its first invitation together."""
        body: dict[str, object] = {
            "external_customer_id": external_customer_id,
            "name": name,
            "agent_onboarding": asdict(onboarding),
        }
        if permissions is not None:
            body["permissions"] = normalize_permissions(permissions)
        account = await self._api.create(ACCOUNTS, ManagedAccount, body, idempotency_key)
        check_customer(external_customer_id, account.external_customer_id)
        return account

    async def list(
        self,
        *,
        limit: int | None = None,
        cursor: str | None = None,
        external_customer_id: str | None = None,
    ) -> Page[ManagedAccountView]:
        params = pagination(limit, cursor)
        if external_customer_id is not None:
            if cursor is not None or not external_customer_id.strip():
                raise ValueError("Provide a non-empty customer ID without a cursor.")
            params["external_customer_id"] = external_customer_id
        page = await self._api.get(ACCOUNTS, Page[ManagedAccountView], params)
        if external_customer_id is not None:
            if len(page.items) > 1 or page.next_cursor is not None:
                raise InvalidResponse("An exact customer lookup returned a paginated result.")
            if page.items:
                check_customer(external_customer_id, page.items[0].external_customer_id)
        return page

    async def get(self, relationship_id: str) -> ManagedAccountView:
        account = await self._api.get(f"{ACCOUNTS}/{segment(relationship_id)}", ManagedAccountView)
        check_resource(relationship_id, account.relationship_id)
        return account

    async def suspend(self, relationship_id: str) -> ManagedAccount:
        return await self._change(relationship_id, "suspend")

    async def resume(self, relationship_id: str) -> ManagedAccount:
        return await self._change(relationship_id, "resume")

    async def close(self, relationship_id: str) -> ManagedAccount:
        return await self._change(relationship_id, "close")

    async def _change(self, relationship_id: str, action: str) -> ManagedAccount:
        path = f"{ACCOUNTS}/{segment(relationship_id)}/{action}"
        account = decode(await self._api.send("POST", path), ManagedAccount)
        check_resource(relationship_id, account.relationship_id)
        return account

    def invitations(self, relationship_id: str) -> Invitations:
        return Invitations(self._api, f"{ACCOUNTS}/{segment(relationship_id)}/agent-enrollments")

    def agents(self, relationship_id: str) -> ManagedAgents:
        return ManagedAgents(self._api, f"{ACCOUNTS}/{segment(relationship_id)}/agents")


class Invitations(_Paginated[Invitation]):
    def __init__(self, api: _PartnerAPI, path: str) -> None:
        self._api = api
        self._path = path

    async def create(
        self,
        *,
        onboarding: Onboarding,
        idempotency_key: str,
        name: str | None = None,
        replaces_enrollment_id: str | None = None,
    ) -> IssuedInvitation:
        body: dict[str, object] = {"agent_onboarding": asdict(onboarding)}
        if name is not None:
            body["name"] = name
        if replaces_enrollment_id is not None:
            body["replaces_enrollment_id"] = replaces_enrollment_id
        return await self._api.create(self._path, IssuedInvitation, body, idempotency_key)

    async def list(
        self, *, limit: int | None = None, cursor: str | None = None
    ) -> Page[Invitation]:
        return await self._api.get(self._path, Page[Invitation], pagination(limit, cursor))

    async def get(self, enrollment_id: str) -> Invitation:
        invitation = await self._api.get(f"{self._path}/{segment(enrollment_id)}", Invitation)
        check_resource(enrollment_id, invitation.id)
        return invitation

    async def revoke(self, enrollment_id: str) -> None:
        await self._api.send("DELETE", f"{self._path}/{segment(enrollment_id)}")


class ManagedAgents(_Paginated[ManagedAgent]):
    def __init__(self, api: _PartnerAPI, path: str) -> None:
        self._api = api
        self._path = path

    async def list(
        self, *, limit: int | None = None, cursor: str | None = None
    ) -> Page[ManagedAgent]:
        return await self._api.get(self._path, Page[ManagedAgent], pagination(limit, cursor))

    async def revoke(self, agent_id: str) -> None:
        await self._api.send("DELETE", f"{self._path}/{segment(agent_id)}")


class AsyncDownloads(_Owner):
    """Public agent releases and streamed installers. No credentials required."""

    def __init__(
        self,
        *,
        api_url: str = API_URL,
        request_id: str | None = None,
        timeout: float | httpx.Timeout = _DEFAULT_TIMEOUT,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        super().__init__(_Session(api_url, request_id, timeout, transport))

    async def releases(self) -> ReleaseCatalog:
        url = self._session.url + "/agent-download-api/v1/releases"
        request = httpx.Request("GET", url, headers=self._session.headers)
        return decode(await self._session.send(request), ReleaseCatalog)

    @asynccontextmanager
    async def download(self, filename: str) -> AsyncGenerator[AsyncIterator[bytes], None]:
        """Stream a catalog filename inside a context manager, closing even on early exit."""
        url = self._session.url + "/agent-download-api/v1/installers/" + segment(filename)
        request = httpx.Request(
            "GET", url, headers={**self._session.headers, "Accept": "application/octet-stream"}
        )
        response = await self._session.send(request, stream=True)
        try:
            if not response.is_success:
                try:
                    await response.aread()
                except httpx.HTTPError:
                    raise TransportError("CloudPrint download interrupted.") from None
                raise APIError(response)
            yield self._chunks(response)
        finally:
            with async_cleanup():
                await response.aclose()

    async def _chunks(self, response: httpx.Response) -> AsyncIterator[bytes]:
        try:
            async for chunk in response.aiter_bytes():
                if chunk:
                    yield chunk
            return
        except httpx.HTTPError:
            pass
        raise TransportError("CloudPrint download interrupted.")
