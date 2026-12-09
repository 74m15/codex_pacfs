import asyncio
import json
import re
import sys
from inspect import isawaitable
from contextvars import ContextVar
from contextlib import aclosing
from http.client import IncompleteRead, RemoteDisconnected
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from time import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


from ._progress import notify


@dataclass
class Response:
    status: int
    body: bytes
    headers: dict[str, str] = field(default_factory=dict)
    stream: object = None

    def json(self):
        return json.loads(self.body) if self.body else None


class DriveError(Exception):
    """An HTTP error from a drive provider."""

    def __init__(self, status, detail="", *, reason=None):
        self.status = status
        self.reason = reason
        super().__init__(f"HTTP {status}" + (f" ({detail})" if detail else ""))


class DriveResponseError(OSError):
    """A provider response with an unexpected format and a safe diagnostic."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_READ_SIZE = 256 * 1024
observe_throttle = ContextVar("drive_throttle", default=None)


def _retry_after(headers):
    value = next((value.strip() for key, value in headers.items() if key.lower() == "retry-after"), "")
    if re.fullmatch(r"[0-9]{1,10}", value):
        return int(value)
    if value:
        try:
            return max(0, parsedate_to_datetime(value).timestamp() - time())
        except (ValueError, TypeError, OverflowError, OSError):
            pass
    return 0


def _open_request(method, url, headers, body):
    request = Request(url, data=body, headers=headers, method=method)
    try:
        return build_opener(_NoRedirect()).open(request, timeout=60)
    except HTTPError as error:
        return error
    except (URLError, RemoteDisconnected):
        raise ConnectionError("Drive request failed") from None


def _content_length(headers):
    value = headers.get("content-length", "")
    if headers.get("content-encoding", "identity") == "identity" and value.isdecimal():
        return int(value)
    return None


async def _read_download(read, headers, progress):
    data = bytearray()
    total = _content_length(headers)
    while chunk := await read():
        data.extend(chunk)
        await progress(len(data), total)
    if total is not None and len(data) != total:
        raise ConnectionError("Incomplete drive download")
    if total is None or not data:
        await progress(len(data), len(data))
    return bytes(data)


async def default_transport(method, url, headers, body, *, download_progress=None, stream=False):
    if sys.platform == "emscripten":
        from pyodide.ffi import JsException
        from pyodide.http import AbortError, pyfetch

        options = {"method": method, "headers": headers, "redirect": "error", "credentials": "omit"}
        if body is not None:
            options["body"] = body
        try:
            response = await pyfetch(url, **options)
            response_headers = response.headers
            if stream and response.ok and response.js_response.body:
                async def chunks():
                    reader = response.js_response.body.getReader()
                    done = False
                    try:
                        while not done:
                            chunk = await reader.read()
                            done = chunk.done
                            if not done:
                                yield chunk.value.to_py().tobytes()
                    except (AbortError, JsException):
                        raise ConnectionError("Drive download failed") from None
                    finally:
                        try:
                            if not done:
                                await reader.cancel()
                        except JsException:
                            pass
                        finally:
                            reader.releaseLock()
                return Response(response.status, b"", response_headers, chunks())
            if download_progress is not None and response.ok and response.js_response.body:
                reader = response.js_response.body.getReader()

                async def read():
                    chunk = await reader.read()
                    return b"" if chunk.done else chunk.value.to_py().tobytes()

                try:
                    data = await _read_download(read, response_headers, download_progress)
                finally:
                    reader.releaseLock()
            else:
                data = await response.bytes()
                if download_progress is not None and response.ok:
                    await download_progress(len(data), len(data))
            return Response(response.status, data, response_headers)
        except (AbortError, JsException):
            raise ConnectionError("Drive request failed") from None

    result = await asyncio.to_thread(_open_request, method, url, headers, body)
    response_headers = {k.lower(): v for k, v in result.headers.items()}
    if stream and 200 <= result.status < 300:
        async def chunks():
            with result:
                try:
                    while data := await asyncio.to_thread(result.read, _READ_SIZE):
                        yield data
                except IncompleteRead:
                    raise ConnectionError("Incomplete drive response") from None
        return Response(result.status, b"", response_headers, chunks())
    with result:
        try:
            if download_progress is not None and 200 <= result.status < 300:
                async def read():
                    return await asyncio.to_thread(result.read, _READ_SIZE)

                data = await _read_download(read, response_headers, download_progress)
            else:
                data = await asyncio.to_thread(result.read)
        except IncompleteRead:
            raise ConnectionError("Incomplete drive response") from None
        return Response(result.status, data, response_headers)


class _CallbackError(Exception):
    pass


class Client:
    base_url: str

    provider: str

    def __init__(self, token_provider, *, max_retries=4, transport=None):
        if not callable(token_provider):
            raise TypeError("token_provider must be callable")
        if isinstance(max_retries, bool) or not isinstance(max_retries, int) or max_retries < 0:
            raise ValueError("max_retries must be a non-negative integer")
        self._token_provider = token_provider
        self._max_retries = max_retries
        self._transport = default_transport if transport is None else transport

    async def _get_token(self):
        token = self._token_provider(self.provider)
        if isawaitable(token):
            token = await token
        if not isinstance(token, str) or not token.strip():
            raise ValueError("token_provider must return a non-empty access token")
        return token

    async def _request(self, method, path, *, params=None, payload=None, body=None,
                       content_type=None, authenticate=True, headers=None, download_progress=None,
                       stream=False, retry_errors=True):
        url = path if path.startswith("https://") else self.base_url + path
        parts = urlsplit(url)
        if authenticate and (parts.scheme, parts.netloc) != (
            "https", urlsplit(self.base_url).netloc
        ):
            raise ValueError("Unexpected authenticated endpoint")
        if not authenticate and (not path.startswith("https://") or not parts.hostname
                                 or parts.username is not None):
            raise ValueError("Expected an HTTPS transfer URL")
        if params:
            url += ("&" if parts.query else "?") + urlencode(params)
        headers = {} if headers is None else dict(headers)
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            content_type = "application/json"
        if content_type:
            headers["Content-Type"] = content_type
        throttle = observe_throttle.get()
        max_retries = self._max_retries if retry_errors else 0
        for retry in range(max_retries + 1):
            if throttle is not None:
                await throttle.wait_for_provider(self.provider)
            attempt_headers = headers.copy()

            async def report(completed, total):
                try:
                    await notify(download_progress, "download", completed, total, attempt=retry + 1)
                except Exception as error:
                    raise _CallbackError() from error

            try:
                if download_progress is not None:
                    await report(0, None)
                token = await self._get_token() if authenticate else None
                if token is not None:
                    attempt_headers["Authorization"] = f"Bearer {token}"
                if self._transport is default_transport and (download_progress is not None or stream):
                    response = await self._transport(
                        method, url, attempt_headers, body,
                        download_progress=report if download_progress is not None else None, stream=stream,
                    )
                else:
                    response = await self._transport(method, url, attempt_headers, body)
                    if download_progress is not None and 200 <= response.status < 300:
                        await report(len(response.body), len(response.body))
            except _CallbackError as error:
                raise error.__cause__ from None
            except (ConnectionError, TimeoutError):
                if retry == max_retries:
                    raise
            else:
                if 200 <= response.status < 300:
                    return response
                status = response.status
                if status == 429 and throttle is not None:
                    throttle.pause_provider(self.provider, _retry_after(response.headers))
                if retry == max_retries or not (
                    status in (401, 408, 429) or 500 <= status < 600
                ):
                    raise self._response_error(response, token)
            await asyncio.sleep(2 ** min(retry, 3))

    async def _download_chunks(self, path, **options):
        response = await self._request("GET", path, stream=True, **options)
        if response.stream is None:
            for offset in range(0, len(response.body), _READ_SIZE):
                yield response.body[offset:offset + _READ_SIZE]
            return
        size = 0
        async with aclosing(response.stream) as chunks:
            async for chunk in chunks:
                size += len(chunk)
                yield chunk
        total = _content_length(response.headers)
        if total is not None and size != total:
            raise ConnectionError("Incomplete drive download")

    @staticmethod
    def _response_error(response, token):
        detail = ""
        reason = None
        if token is not None:
            try:
                data = response.json()
                error = data.get("error") if isinstance(data, dict) else None
                if isinstance(error, dict):
                    candidate = error.get("message", "")
                    if isinstance(candidate, str):
                        detail = candidate.replace(token, "[redacted]")[:500]
                    reasons = error.get("errors")
                    if isinstance(reasons, list) and reasons and isinstance(reasons[0], dict):
                        candidate = reasons[0].get("reason")
                        if isinstance(candidate, str) and token not in candidate and re.fullmatch(
                            r"[A-Za-z][A-Za-z0-9_]{0,63}", candidate
                        ):
                            reason = candidate
            except ValueError:
                pass
        return DriveError(response.status, detail, reason=reason)
