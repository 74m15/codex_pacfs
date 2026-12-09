"""JSON-RPC server and client for exporting a backend or a VFS."""

import asyncio
import json
from collections import OrderedDict
from hashlib import sha256
from base64 import b64decode, b64encode
from contextvars import ContextVar
from contextlib import aclosing
from uuid import uuid4

from ..backends import BACKEND_METHODS, ConflictError, preserve_created_at
from ..backends.drive import DriveExportError, drive_copy_inventory
from ..vfs import MountError
from ..streams import CHUNK_SIZE, iter_backend, validate_chunk_size
from .copy import Copies, copy_diagnostic
from .transfers import Transfers, TransferLimitError

_MUTATIONS = {"write", "mkdir", "remove", "rename"}
_TRANSFER = {"open_read", "read_chunk", "open_write", "write_chunk", "finish_write", "close_transfer"}
_COPY = {"copy_stat", "copy_list", "copy_mkdir", "copy_start", "copy_poll", "copy_commit", "copy_close",
         "copy_limit", "copy_end"}
_METHODS = set(BACKEND_METHODS) | _TRANSFER | _COPY | {"list_many", "set_created_at"}
_LIST_BATCH_LIMIT = 15
_ERRORS = {
    "FileNotFoundError": FileNotFoundError, "FileExistsError": FileExistsError,
    "NotADirectoryError": NotADirectoryError, "IsADirectoryError": IsADirectoryError,
    "PermissionError": PermissionError, "MountError": MountError,
    "ConflictError": ConflictError, "OSError": OSError, "ValueError": ValueError,
    "NotImplementedError": NotImplementedError, "TransferLimitError": TransferLimitError,
    "DriveExportError": DriveExportError,
}
_route = ContextVar("pacfs_export_route", default=())
MAX_BYTES = 16 * 1024 * 1024


class RPCError(RuntimeError):
    pass


class Server:
    def __init__(self, backend, export_id, *, max_bytes=MAX_BYTES, chunk_size=CHUNK_SIZE,
                 max_transfer_bytes=1024 ** 3, transfer_ttl=600, max_transfers=32):
        if not isinstance(export_id, str) or not export_id:
            raise ValueError("A stable export ID is required")
        self.backend = backend
        self.export_id = export_id
        self.max_bytes = validate_chunk_size(max_bytes)
        if transfer_ttl <= 0 or type(max_transfers) is not int or max_transfers <= 0:
            raise ValueError("Transfer lifetime and session capacity must be positive")
        self._transfers = Transfers(
            backend, min(validate_chunk_size(chunk_size), self.max_bytes),
            validate_chunk_size(max_transfer_bytes), transfer_ttl, max_transfers,
        )
        self._mutations = OrderedDict()
        self._copies = Copies(backend, self._transfers.max_bytes) if hasattr(backend, "_copy_source") else None

    @property
    def active_transfers(self):
        copies = len(self._copies.stages) if self._copies else 0
        return copies + sum(session.receipt is None for session in self._transfers.sessions.values())

    async def close_transfers(self):
        if self._copies:
            await self._copies.end()
        for transfer_id in tuple(self._transfers.sessions):
            await self._transfers.close_transfer(transfer_id)
        self._transfers.sessions.clear()

    async def _list_many(self, folders):
        if not isinstance(folders, list) or not 1 <= len(folders) <= _LIST_BATCH_LIMIT:
            raise ValueError(f"Expected between 1 and {_LIST_BATCH_LIMIT} folders")
        if any(not isinstance(folder, dict) for folder in folders):
            raise ValueError("Expected parameters for each folder")

        async def list_one(folder):
            return await self.backend.list(**folder)

        results = await asyncio.gather(
            *(list_one(folder) for folder in folders), return_exceptions=True,
        )
        # Keep the export connection open until every listing finishes, even when one fails.
        for result in results:
            if isinstance(result, BaseException):
                raise result
        return results

    async def _apply(self, method, params, key, fingerprint):
        if method in _TRANSFER:
            return await getattr(self._transfers, method)(**params)
        if method in _COPY:
            return await self._copy_operation(method[5:], params)
        if method == "list_many":
            return await self._list_many(**params)
        if method == "set_created_at":
            return await self._set_created_at(**params)
        if method == "read":
            data = bytearray()
            async with aclosing(iter_backend(self.backend, params["path"])) as chunks:
                async for chunk in chunks:
                    if len(data) + len(chunk) > self.max_bytes:
                        raise TransferLimitError("Use a chunked download for this file")
                    data.extend(chunk)
            return data
        operation = getattr(self.backend, method)
        if key is None:
            return await operation(**params)
        previous = self._mutations.get(key)
        if previous is not None:
            previous_fingerprint, task = previous
            if previous_fingerprint != fingerprint:
                raise ConflictError("Mutation key already used with different parameters")
            self._mutations.move_to_end(key)
        else:
            if len(self._mutations) >= 256:
                for old_key, (_, old_task) in self._mutations.items():
                    if old_task.done():
                        del self._mutations[old_key]
                        break
                else:
                    raise OSError("Too many in-flight mutations")
            task = asyncio.create_task(operation(**params))
            task.add_done_callback(self._observe_mutation)
            self._mutations[key] = (fingerprint, task)
        return await asyncio.shield(task)

    async def _set_created_at(self, path, created_at=None):
        return await preserve_created_at(self.backend, path, created_at)

    async def _copy_operation(self, method, params):
        copies = self._copies
        if copies is None:
            raise NotImplementedError("Direct copy requires a VFS export")
        with copies.context():
            if method == "list":
                token = drive_copy_inventory.set(True)
                try:
                    return await self._list_many(**params)
                finally:
                    drive_copy_inventory.reset(token)
            if method == "stat":
                if params.pop("target_lookup", False):
                    return await copies.target_stat(**params)
                return await self.backend.stat(**params)
            if method == "mkdir":
                return await copies.mkdir(**params)
            if method == "limit":
                return copies.parallel_for(**params) if params else copies.parallel
            if method in ("poll", "close", "end"):
                return await getattr(copies, method)(**params)
            return getattr(copies, method)(**params)

    @staticmethod
    def _observe_mutation(task):
        if not task.cancelled():
            task.exception()

    async def dispatch(self, request):
        request_id = request.get("id") if isinstance(request, dict) else None
        response = {"jsonrpc": "2.0", "id": request_id}
        code = -32600
        try:
            if (not isinstance(request, dict) or request.get("jsonrpc") != "2.0"
                    or not isinstance(request_id, str)):
                raise ValueError("Invalid JSON-RPC request")
            method = request.get("method")
            if not isinstance(method, str) or not method.startswith("fs.") or method[3:] not in _METHODS:
                code = -32601
                raise ValueError("Unknown RPC method")
            code = -32602
            params = request.get("params", {})
            if not isinstance(params, dict):
                raise ValueError("Expected named parameters")
            params = dict(params)
            route = params.pop("route", [])
            if (not isinstance(route, list) or len(route) >= 16
                    or any(not isinstance(hop, str) or len(hop) > 256 for hop in route)):
                raise MountError("Invalid or excessive export route")
            if self.export_id in route:
                raise MountError("Export cycle")
            method = method[3:]
            key = params.pop("mutation_id", None)
            fingerprint = None
            if key is not None:
                if method not in _MUTATIONS or not isinstance(key, str) or not 1 <= len(key) <= 128:
                    raise ValueError("Invalid mutation_id")
                encoded = params.get("data_b64", "")
                if method == "write" and (
                    not isinstance(encoded, str) or len(encoded) > ((self.max_bytes + 2) // 3) * 4
                ):
                    raise TransferLimitError("RPC payload exceeds the message limit")
                fingerprint = sha256(json.dumps([method, params], sort_keys=True).encode()).digest()
            if method in ("write", "write_chunk"):
                limit = self.max_bytes if method == "write" else self._transfers.chunk_size
                encoded = params.pop("data_b64")
                if not isinstance(encoded, str) or len(encoded) > ((limit + 2) // 3) * 4:
                    raise TransferLimitError("RPC payload exceeds the message limit")
                params["data"] = b64decode(encoded, validate=True)
                if len(params["data"]) > limit:
                    raise TransferLimitError("RPC payload exceeds the message limit")
            if method != "copy_poll":
                await self._transfers.prune()
            code = -32000
            context = _route.set((*route, self.export_id))
            try:
                result = await self._apply(method, params, key, fingerprint)
            finally:
                _route.reset(context)
            if method == "read":
                result = {"data_b64": b64encode(result).decode("ascii")}
            elif method == "read_chunk":
                data, eof = result
                result = {"data_b64": b64encode(data).decode("ascii"), "eof": eof}
            response["result"] = result
        except Exception as error:
            kind = type(error).__name__
            if code == -32000 and method in _COPY:
                diagnostic = copy_diagnostic(error)
                response["error"] = {"code": code, "message": diagnostic["message"],
                                     "data": {"kind": diagnostic["kind"]}}
            elif isinstance(error, (KeyError, TypeError)):
                response["error"] = {"code": -32602, "message": "Invalid RPC parameters"}
            elif isinstance(error, DriveExportError):
                response["error"] = {"code": code, "message": str(error), "data": {"kind": kind}}
            elif kind in _ERRORS:
                message = "Filesystem operation failed" if code == -32000 else str(error)
                response["error"] = {"code": code, "message": message, "data": {"kind": kind}}
            else:
                response["error"] = {"code": -32603, "message": "Filesystem operation failed"}
        return response


class RemoteBackend:
    """The transport receives one request dictionary and returns its response."""

    def __init__(self, exchange):
        self.exchange = exchange
        self._sequence = 0

    @classmethod
    def from_server(cls, server):
        """Create an in-process export, visible to mount cycle validation."""
        backend = cls(server.dispatch)
        backend._local_export = server.backend
        return backend

    async def _call(self, method, **params):
        self._sequence += 1
        request_id = str(self._sequence)
        response = await self.exchange({
            "jsonrpc": "2.0", "id": request_id, "method": "fs." + method,
            "params": {**params, "route": list(_route.get())},
        })
        if response.get("id") != request_id or response.get("jsonrpc") != "2.0":
            raise RPCError("Unmatched JSON-RPC response")
        if "error" in response:
            error = response["error"]
            kind = (error.get("data") or {}).get("kind")
            raise _ERRORS.get(kind, RPCError)(error.get("message", "RPC request failed"))
        return response["result"]

    async def stat(self, path):
        return await self._call("stat", path=path)

    async def list(self, path):
        return await self._call("list", path=path)

    async def read(self, path):
        try:
            result = await self._call("read", path=path)
        except TransferLimitError:
            data = bytearray()
            async with aclosing(self.iter_read(path)) as chunks:
                async for chunk in chunks:
                    data.extend(chunk)
            return bytes(data)
        return b64decode(result["data_b64"], validate=True)

    async def _close_transfer(self, key):
        try:
            await self._call("close_transfer", transfer_id=key)
        except Exception:
            # The owner will expire abandoned transfers if the transport is gone.
            pass

    async def iter_read(self, path, *, chunk_size=CHUNK_SIZE):
        validate_chunk_size(chunk_size)
        transfer = await self._call("open_read", path=path)
        key = transfer["transfer_id"]
        offset = 0
        try:
            while True:
                result = await self._call("read_chunk", transfer_id=key, offset=offset)
                data = b64decode(result["data_b64"], validate=True)
                if result["eof"]:
                    if data:
                        raise RPCError("Unexpected data in the final download response")
                    return
                if not data:
                    raise RPCError("Empty download chunk")
                offset += len(data)
                for start in range(0, len(data), chunk_size):
                    yield data[start:start + chunk_size]
        finally:
            await self._close_transfer(key)

    async def write(self, path, data, *, version=None, create_only=False, mutation_id=None):
        if len(data) <= MAX_BYTES:
            try:
                return await self._call("write", path=path, data_b64=b64encode(data).decode("ascii"),
                                        version=version, create_only=create_only, mutation_id=mutation_id)
            except TransferLimitError:
                pass
        async def chunks():
            for offset in range(0, len(data), CHUNK_SIZE):
                yield data[offset:offset + CHUNK_SIZE]

        return await self.write_chunks(path, chunks(), version=version, create_only=create_only,
                                       transfer_id=mutation_id)

    async def write_chunks(self, path, chunks, *, version=None, create_only=False, transfer_id=None):
        key = uuid4().hex if transfer_id is None else transfer_id
        session = await self._call("open_write", path=path, transfer_id=key,
                                   version=version, create_only=create_only)
        size = validate_chunk_size(session["chunk_size"])
        offset = 0
        digest = sha256()
        # Aggregate source reads up to the negotiated size so an upload can
        # replay chunks even when the source delivers different read sizes.
        pending = bytearray()
        staged = session["offset"] if session.get("verify_checksum") else 0

        async def send(data):
            nonlocal offset
            digest.update(data)
            end = offset + len(data)
            if not session.get("committed") and end > staged:
                start = max(offset, staged)
                result = await self._call("write_chunk", transfer_id=key, offset=start,
                                          data_b64=b64encode(data[start - offset:]).decode("ascii"))
                if result["offset"] < end:
                    raise RPCError("Owner did not acknowledge the upload chunk")
            offset += len(data)

        try:
            async for chunk in chunks:
                view = memoryview(chunk)
                while view:
                    count = min(size - len(pending), len(view))
                    pending.extend(view[:count])
                    view = view[count:]
                    if len(pending) == size:
                        await send(pending)
                        pending.clear()
            if pending:
                await send(pending)
            return await self._call("finish_write", transfer_id=key, size=offset,
                                    checksum=digest.hexdigest())
        except BaseException:
            if transfer_id is None:
                await self._close_transfer(key)
            raise

    async def mkdir(self, path, *, mutation_id=None):
        return await self._call("mkdir", path=path, mutation_id=mutation_id)

    async def set_created_at(self, path, created_at):
        return await self._call("set_created_at", path=path, created_at=created_at)

    async def remove(self, path, *, mutation_id=None):
        return await self._call("remove", path=path, mutation_id=mutation_id)

    async def rename(self, source, target, *, mutation_id=None):
        return await self._call("rename", source=source, target=target, mutation_id=mutation_id)
