"""Use HTTPX's multipart encoder and keep disk reads off the event loop."""

from __future__ import annotations

import base64
import io
import re
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import BinaryIO, cast

import anyio
import httpx

from ._requests import document_fields
from .models import RawLanguage


def sync_read(path: Path) -> str:
    return base64.b64encode(path.read_bytes()).decode("ascii")


async def async_read(path: Path) -> str:
    return await anyio.to_thread.run_sync(sync_read, path)


def sync_file(path: Path) -> BinaryIO:
    return path.open("rb")


def async_cleanup() -> anyio.CancelScope:
    """Allow close operations to finish while unwinding a cancelled request."""
    return anyio.CancelScope(shield=True)


@asynccontextmanager
async def async_file(path: Path) -> AsyncGenerator[BinaryIO, None]:
    stream = await anyio.to_thread.run_sync(sync_file, path)
    try:
        yield stream
    finally:
        with async_cleanup():
            await anyio.to_thread.run_sync(stream.close)


class Upload:
    def __init__(self, stream: BinaryIO, filename: str, language: RawLanguage | None) -> None:
        if not filename.strip() or re.search(r'[/\\\x00-\x1f\x7f"]', filename):
            raise ValueError("Provide a filename without path components or quotes.")
        if isinstance(stream, io.TextIOBase) or not stream.readable():
            raise ValueError("Open the document for reading in binary mode.")
        self.stream = stream
        self.filename = filename
        self.fields: dict[str, str] = document_fields(language)
        self.mime = "application/pdf" if language is None else "application/octet-stream"
        self.seekable: bool = stream.seekable()


class _StreamingReader(io.BufferedIOBase):
    """Expose a caller-owned stream without passing through fileno() or seek()."""

    def __init__(self, stream: BinaryIO) -> None:
        self._stream = stream

    def readable(self) -> bool:
        return True

    def read(self, size: int | None = -1, /) -> bytes:
        return self._stream.read(-1 if size is None else size)


def sync_upload(request: httpx.Request, upload: Upload) -> httpx.Request:
    request.headers.pop("Content-Length", None)
    stream = upload.stream
    if upload.seekable:
        stream.seek(0)
    # HTTPX probes fileno() for length and seeks before reading. For a pipe or
    # a filter such as gzip, only read() describes the actual bytes to send.
    plain = isinstance(getattr(stream, "raw", stream), (io.FileIO, io.BytesIO))
    if not upload.seekable or not plain:
        # typeshed declares BinaryIO on concrete readers but not on BufferedIOBase.
        stream = cast(BinaryIO, _StreamingReader(stream))
    return httpx.Request(
        request.method,
        request.url,
        headers=request.headers,
        data=upload.fields,
        files={"file": (upload.filename, stream, upload.mime)},
    )


class _AsyncMultipart(httpx.AsyncByteStream):
    def __init__(self, stream: httpx.SyncByteStream) -> None:
        self._stream = stream

    async def __aiter__(self) -> AsyncIterator[bytes]:
        chunks = iter(self._stream)
        while (chunk := await anyio.to_thread.run_sync(next, chunks, None)) is not None:
            yield chunk


async def async_upload(request: httpx.Request, upload: Upload) -> httpx.Request:
    encoded = await anyio.to_thread.run_sync(sync_upload, request, upload)
    if not isinstance(encoded.stream, httpx.SyncByteStream):
        raise RuntimeError("The HTTPX multipart encoder must return a synchronous byte stream.")
    encoded.stream = _AsyncMultipart(encoded.stream)
    return encoded
