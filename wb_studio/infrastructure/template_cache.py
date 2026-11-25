"""Mockup templates kept on local disk: a template downloaded once is never downloaded again.

The template bank lives in S3 and every card reads the same few hundred photos, so without a cache each card
pulls the same PNGs again and a busy run drowns the storage in identical GetObject calls (InternalError,
IncompleteRead, pool timeouts). Here:

* the bytes of every template are written to disk once, atomically, and checked to decode as an image;
* S3 is asked only a HEAD per key per run, so a template removed from the bank stops being used and a
  replaced one (new ETag) is fetched again; if the HEAD itself cannot get through, the cached copy is used;
* concurrent requests for one key share a single download;
* network failures are retried with backoff before the card ever sees them.
"""
from __future__ import annotations

import asyncio
import io
import os
import random
import re
from pathlib import Path

from PIL import Image

TRANSIENT_CODES = {"InternalError", "ServiceUnavailable", "SlowDown", "RequestTimeout", "Throttling",
                   "ThrottlingException", "RequestTimeTooSkewed", "500", "502", "503", "504"}
MISSING_CODES = {"404", "NoSuchKey", "NotFound"}


def is_transient(error: BaseException) -> bool:
    """A failure that the same request may not repeat: network, timeouts, 5xx, throttling, a cut stream."""
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        name = type(error).__name__
        response = getattr(error, "response", None)
        if isinstance(response, dict):  # botocore ClientError
            code = str(response.get("Error", {}).get("Code", ""))
            status = response.get("ResponseMetadata", {}).get("HTTPStatusCode") or 0
            if code in TRANSIENT_CODES or status >= 500 or status == 429:
                return True
        status = getattr(response, "status_code", None)  # httpx.HTTPStatusError
        if isinstance(status, int) and (status >= 500 or status in (408, 425, 429)):
            return True
        if name in {"PoolTimeout", "ConnectTimeout", "ReadTimeout", "WriteTimeout", "ConnectError", "ReadError",
                    "WriteError", "RemoteProtocolError", "LocalProtocolError", "NetworkError", "TimeoutException",
                    "TransportError", "ProxyError",
                    "EndpointConnectionError", "ConnectTimeoutError", "ReadTimeoutError", "ConnectionClosedError",
                    "ResponseStreamingError", "IncompleteReadError", "ProtocolError", "IncompleteRead",
                    "APIConnectionError", "APITimeoutError", "RateLimitError", "InternalServerError",
                    "ConnectionError", "ConnectionResetError", "ConnectionAbortedError", "BrokenPipeError",
                    "TimeoutError", "TruncatedImage"}:
            return True
        text = str(error)
        if re.search(r"timed out|connection (reset|aborted|broken)|IncompleteRead|Нет ответа от API|"
                     r"temporarily unavailable|try again", text, re.IGNORECASE):
            return True
        error = error.__cause__ or error.__context__
    return False


class TruncatedImage(OSError):
    """Bytes arrived but do not decode: the download was cut, fetch it again."""


def check_image(raw: bytes) -> None:
    try:
        with Image.open(io.BytesIO(raw)) as image:
            image.verify()
    except Exception as error:  # noqa: BLE001 — any decode failure means a broken download
        raise TruncatedImage(f"не читается как изображение: {error}") from error


async def with_retries(call, *, attempts: int = 7, base: float = 1.0, cap: float = 30.0):
    """Await `call()` until it succeeds or fails for a reason a retry will not fix."""
    for attempt in range(1, attempts + 1):
        try:
            return await call()
        except Exception as error:  # noqa: BLE001
            if attempt == attempts or not is_transient(error):
                raise
            await asyncio.sleep(min(cap, base * 2 ** (attempt - 1)) * (0.5 + random.random()))


def writable_folder(preferred: str | os.PathLike) -> Path:
    """The cache folder, or the first writable fallback: a read-only mount must never stop a run."""
    import tempfile

    for candidate in (Path(preferred), Path.home() / ".cache" / "printflow-template-cache",
                      Path(tempfile.gettempdir()) / "printflow-template-cache"):
        try:
            folder = candidate.resolve()
            folder.mkdir(parents=True, exist_ok=True)
            probe = folder / f".probe.{os.getpid()}"
            probe.write_bytes(b"")
            probe.unlink()
            return folder
        except OSError:
            continue
    raise OSError("Нет ни одной папки для кэша шаблонов, доступной на запись")


class CachedTemplateStorage:
    """Read-through disk cache in front of the S3 storage; writes and listings go straight to S3."""

    def __init__(self, inner, folder: str | os.PathLike, *, downloads: int = 16):
        self.inner = inner
        self.folder = writable_folder(folder)
        self.slots = asyncio.Semaphore(downloads)
        self.heads: dict[tuple[str, str], str | None] = {}  # this run's answer from S3: ETag, or None if missing
        self.flights: dict[tuple[str, str], asyncio.Future] = {}

    # --- the rest of the storage interface is the S3 one
    @property
    def client(self):
        return self.inner.client

    def url(self, bucket: str, key: str) -> str:
        return self.inner.url(bucket, key)

    async def put(self, bucket: str, key: str, data: bytes, content_type: str) -> str:
        url = await with_retries(lambda: self.inner.put(bucket, key, data, content_type))
        self.heads.pop((bucket, key), None)  # a key written in this run is read fresh, never from an older copy
        self.path(bucket, key).unlink(missing_ok=True)
        return url

    async def delete(self, bucket: str, keys: list[str]) -> int:
        return await self.inner.delete(bucket, keys)

    # --- cached reads
    def path(self, bucket: str, key: str) -> Path:
        path = (self.folder / bucket / key).resolve()
        if not path.is_relative_to(self.folder):
            raise ValueError("Недопустимый путь шаблона")
        return path

    def stored_etag(self, path: Path) -> str | None:
        marker = path.with_name(path.name + ".etag")
        return marker.read_text(encoding="utf-8").strip() if marker.is_file() and path.is_file() else None

    async def head(self, bucket: str, key: str) -> str | None:
        """ETag of the object in S3, None when it is not there. Asked once per key per run."""
        if (bucket, key) in self.heads:
            return self.heads[(bucket, key)]

        async def ask():
            async with self.slots:
                try:
                    answer = await asyncio.to_thread(self.inner.client.head_object, Bucket=bucket, Key=key)
                except Exception as error:  # noqa: BLE001
                    code = str(getattr(error, "response", {}).get("Error", {}).get("Code", ""))
                    if code in MISSING_CODES:
                        return None
                    raise
                return str(answer.get("ETag", "")).strip('"') or "-"

        try:
            etag = await with_retries(ask)
        except Exception:
            path = self.path(bucket, key)
            if path.is_file():  # S3 cannot be asked right now: trust what we already have
                return self.stored_etag(path) or "-"
            raise
        self.heads[(bucket, key)] = etag
        return etag

    async def exists(self, bucket: str, key: str) -> bool:
        return await self.head(bucket, key) is not None

    async def get(self, bucket: str, key: str) -> bytes:
        path = self.path(bucket, key)
        etag = await self.head(bucket, key)
        if etag is None:
            raise FileNotFoundError(f"Шаблона нет в хранилище: {bucket}/{key}")
        if path.is_file() and (self.stored_etag(path) == etag or etag == "-"):
            return path.read_bytes()
        flight = self.flights.get((bucket, key))
        if flight is None:
            flight = asyncio.ensure_future(self.download(bucket, key, path, etag))
            self.flights[(bucket, key)] = flight
            flight.add_done_callback(lambda _: self.flights.pop((bucket, key), None))
        return await asyncio.shield(flight)

    async def download(self, bucket: str, key: str, path: Path, etag: str) -> bytes:
        async def once():
            async with self.slots:
                raw = await self.inner.get(bucket, key)
            check_image(raw)
            return raw

        raw = await with_retries(once)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f"{path.name}.{os.getpid()}.{random.randrange(1 << 30)}.tmp")
        temporary.write_bytes(raw)
        temporary.replace(path)
        marker = path.with_name(path.name + ".etag")
        marker_tmp = marker.with_name(marker.name + f".{os.getpid()}.tmp")
        marker_tmp.write_text(etag, encoding="utf-8")
        marker_tmp.replace(marker)
        return raw
