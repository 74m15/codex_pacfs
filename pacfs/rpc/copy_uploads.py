"""Coalesce opt-in OneDrive content uploads after their checkpoints are durable."""

import asyncio
from dataclasses import dataclass

from ..drive import DriveError
from ..drive._http import DriveResponseError, _retry_after


_MIN_FILE = 64 * 1024
_MAX_FILE = 512 * 1024
_MAX_BATCH_BYTES = 2 * 1024 ** 2
_MAX_BATCH_ITEMS = 8
_BATCH_DELAY = 0.015
_MAX_BATCHES_IN_FLIGHT = 2
_UNSUPPORTED = {400, 405, 413, 415, 422, 501}


class CopyCommitUncertain(OSError):
    """The provider may have written the file without returning a receipt."""


@dataclass
class _Upload:
    path: str
    data: bytes
    result: asyncio.Future


class OneDriveCopyUploads:
    def __init__(self, client, throttle):
        self.client = client
        self.throttle = throttle
        self.enabled = True
        self.pending = []
        self.task = None
        self.sending = set()

    async def upload(self, path, data, progress):
        if self.enabled and _MIN_FILE <= len(data) <= _MAX_FILE:
            result = asyncio.get_running_loop().create_future()
            self.pending.append(_Upload(path, data, result))
            if self.task is None:
                self.task = asyncio.create_task(self._flush())
            item = await asyncio.shield(result)
            if item is not None:
                return item, True
        item = await self.client._upload(path, data, "application/octet-stream", "fail", progress)
        return item, False

    async def _flush(self):
        try:
            while self.pending:
                if len(self.sending) >= _MAX_BATCHES_IN_FLIGHT:
                    done, _ = await asyncio.wait(self.sending, return_when=asyncio.FIRST_COMPLETED)
                    self.sending.difference_update(done)
                pending_size = sum(len(entry.data) for entry in self.pending)
                if len(self.pending) < _MAX_BATCH_ITEMS and pending_size < _MAX_BATCH_BYTES:
                    await asyncio.sleep(_BATCH_DELAY)
                count, size = 0, 0
                for entry in self.pending[:_MAX_BATCH_ITEMS]:
                    if size + len(entry.data) > _MAX_BATCH_BYTES:
                        break
                    count += 1
                    size += len(entry.data)
                group = self.pending[:count]
                del self.pending[:count]
                if self.enabled and len(group) > 1:
                    sending = asyncio.create_task(self._send(group))
                    self.sending.add(sending)
                    sending.add_done_callback(self.sending.discard)
                else:
                    for entry in group:
                        entry.result.set_result(None)
        finally:
            self.task = None

    def _pause(self, headers):
        self.throttle.pause_provider("microsoft", max(1, _retry_after(headers)))

    async def _send(self, group):
        try:
            responses = await self.client._upload_batch([(entry.path, entry.data) for entry in group])
        except DriveError as error:
            if error.status in _UNSUPPORTED or error.status == 404:
                self.enabled = False
            elif error.status == 429:
                self._pause({})
            else:
                for entry in group:
                    entry.result.set_exception(error if error.status in (401, 403) else
                                               CopyCommitUncertain("No confirmation of the OneDrive batch upload"))
                return
            for entry in group:
                entry.result.set_result(None)
            return
        except Exception:
            for entry in group:
                entry.result.set_exception(CopyCommitUncertain("No confirmation of the OneDrive batch upload"))
            return

        by_id = {}
        for reply in responses:
            if isinstance(reply, dict) and isinstance(reply.get("id"), str):
                key = reply["id"]
                by_id[key] = None if key in by_id else reply
        for index, entry in enumerate(group):
            try:
                item = self._result(entry, by_id.get(str(index)))
            except Exception as error:
                entry.result.set_exception(error)
            else:
                entry.result.set_result(item)

    def _result(self, entry, reply):
        status = reply.get("status") if reply is not None else None
        if type(status) is not int or status == 408 or (500 <= status < 600 and status not in _UNSUPPORTED):
            raise CopyCommitUncertain("No confirmation of the OneDrive batch upload")
        if status in (200, 201):
            item = reply.get("body")
            if (not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]
                    or not isinstance(item.get("name"), str) or not item["name"]
                    or item.get("size") != len(entry.data)):
                self.enabled = False
                raise DriveResponseError("Unexpected file metadata after a OneDrive batch upload")
            return item
        if status == 429:
            headers = reply.get("headers")
            retry_headers = {key: value for key, value in headers.items()
                             if isinstance(value, str)} if isinstance(headers, dict) else {}
            self._pause(retry_headers)
            return None
        if status in _UNSUPPORTED:
            self.enabled = False
            return None
        raise DriveError(status)
