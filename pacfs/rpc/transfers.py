"""Bounded, replayable chunk sessions owned by the export."""
from dataclasses import dataclass, field
from hashlib import sha256
from tempfile import TemporaryFile
from time import monotonic
from uuid import uuid4

import asyncio

from ..backends import ConflictError
from ..paths import entry_options, segments
from ..streams import iter_backend, source_chunks, write_backend


class TransferLimitError(ValueError):
    """The request exceeds a configured transport or transfer limit."""


@dataclass
class _Session:
    mode: str
    resource: object
    options: tuple = ()
    offset: int = 0
    previous: tuple | None = None
    receipt: tuple | None = None
    digest: object = field(default_factory=sha256)
    touched: float = field(default_factory=monotonic)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def close(self):
        if self.mode == "read":
            await self.resource.aclose()
        elif self.resource is not None:
            self.resource.close()
            self.resource = None


class Transfers:
    def __init__(self, backend, chunk_size, max_bytes, ttl, max_sessions):
        self.backend = backend
        self.chunk_size = chunk_size
        self.max_bytes = max_bytes
        self.ttl = ttl
        self.max_sessions = max_sessions
        self.sessions = {}

    async def prune(self):
        for key, session in list(self.sessions.items()):
            if (self.sessions.get(key) is session and monotonic() - session.touched >= self.ttl
                    and not session.lock.locked()):
                del self.sessions[key]
                await session.close()

    async def _allocate(self, key, session):
        if len(self.sessions) >= self.max_sessions:
            # Completed uploads are retained for replay but can be evicted to admit new work.
            for old, entry in self.sessions.items():
                if entry.receipt is not None and not entry.lock.locked():
                    del self.sessions[old]
                    break
            else:
                await session.close()
                raise TransferLimitError("Too many active transfers")
        self.sessions[key] = session

    def _session(self, key, mode=None):
        entry = self.sessions.get(key)
        if entry is None or (mode is not None and entry.mode != mode):
            raise FileNotFoundError("Transfer not found or expired")
        entry.touched = monotonic()
        return entry

    async def open_read(self, path, *, entry_ids=(), export_mime_type=None):
        options = entry_options(entry_ids, len(segments(path))) if entry_ids else {}
        if export_mime_type is not None:
            if not isinstance(export_mime_type, str) or not export_mime_type:
                raise ValueError("Invalid export MIME type")
            options["export_mime_type"] = export_mime_type
        key = uuid4().hex
        await self._allocate(key, _Session("read", iter_backend(self.backend, path, self.chunk_size, **options)))
        return {"transfer_id": key, "chunk_size": self.chunk_size}

    async def open_write(self, path, *, transfer_id=None, version=None, create_only=False):
        key = uuid4().hex if transfer_id is None else transfer_id
        if not isinstance(key, str) or not 1 <= len(key) <= 128:
            raise ValueError("Invalid transfer_id")
        options = path, version, create_only
        entry = self.sessions.get(key)
        if entry is None:
            entry = _Session("write", TemporaryFile(), options)
            await self._allocate(key, entry)
        elif entry.mode != "write" or entry.options != options:
            raise ConflictError("Transfer ID already used for another file or options")
        entry.touched = monotonic()
        return {"transfer_id": key, "chunk_size": self.chunk_size, "offset": entry.offset,
                "committed": entry.receipt is not None, "verify_checksum": True}

    async def read_chunk(self, transfer_id, offset):
        entry = self._session(transfer_id, "read")
        async with entry.lock:
            if entry.previous is not None and offset == entry.previous[0]:
                return entry.previous[1]
            if type(offset) is not int or offset != entry.offset:
                raise ValueError("Invalid download offset")
            data = await anext(entry.resource, b"")
            result = (data, not data)
            entry.previous = offset, result
            entry.offset += len(data)
            return result

    async def write_chunk(self, transfer_id, offset, data):
        entry = self._session(transfer_id, "write")
        async with entry.lock:
            if entry.receipt is not None:
                raise ConflictError("Upload is already committed")
            if type(offset) is not int or offset < 0 or offset > entry.offset or not data:
                raise ValueError("Invalid upload offset or empty chunk")
            end = offset + len(data)
            if end > self.max_bytes:
                raise TransferLimitError("Upload exceeds the maximum transfer size")
            if offset < entry.offset:
                entry.resource.seek(offset)
                if end > entry.offset or entry.resource.read(len(data)) != data:
                    raise ConflictError("A replayed chunk differs from staged data")
            else:
                entry.resource.seek(offset)
                entry.resource.write(data)
                entry.digest.update(data)
                entry.offset = end
            return {"offset": entry.offset}

    async def finish_write(self, transfer_id, size, checksum=None):
        entry = self._session(transfer_id, "write")
        async with entry.lock:
            if type(size) is not int or size != entry.offset:
                raise ValueError("Upload length does not match the staged data")
            if checksum is not None and checksum != entry.digest.hexdigest():
                raise ConflictError("Upload checksum does not match the staged data")
            if entry.receipt is None:
                path, version, create_only = entry.options
                entry.resource.seek(0)
                result = await write_backend(
                    self.backend, path, source_chunks(entry.resource, self.chunk_size),
                    version=version, create_only=create_only,
                )
                entry.receipt = (result,)
                await entry.close()
            return entry.receipt[0]

    async def close_transfer(self, transfer_id):
        entry = self.sessions.get(transfer_id)
        if entry is not None:
            async with entry.lock:
                if entry.receipt is None:
                    self.sessions.pop(transfer_id, None)
                    await entry.close()
