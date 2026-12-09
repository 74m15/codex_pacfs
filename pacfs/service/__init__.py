"""Administrative control and scoped connections for a shared VFS."""
import asyncio
import errno
from collections import OrderedDict
from dataclasses import dataclass, field
from uuid import uuid4

from ..paths import absolute, entry_options, segments, within
from ..rpc import Server
from ..streams import iter_backend
from ..vfs import VFS
from .files import FILE_BLOCK, OpenFile, file_mode


class Export:
    """An explicitly rooted view, shared by RPC and projected file handles."""

    def __init__(self, vfs, root="/", *, read_only=False):
        self.vfs = vfs
        self.root = segments(root)
        self.read_only = read_only
        self.revoked = False

    def _path(self, path, *, write=False):
        if self.revoked:
            raise PermissionError("Export revoked")
        relative = segments(path)
        if write and (self.read_only or not relative):
            raise PermissionError(path)
        return absolute(self.root + relative)

    async def stat(self, path, *, entry_ids=()):
        return await self.vfs.stat(self._path(path), **entry_options(entry_ids, len(segments(path))))

    async def stat_metadata(self, path):
        return await self.vfs.stat_metadata(self._path(path))

    async def list(self, path, *, entry_ids=()):
        return await self.vfs.list(self._path(path), **entry_options(entry_ids, len(segments(path))))

    async def list_metadata(self, path):
        return await self.vfs.list_metadata(self._path(path))

    async def read(self, path):
        return await self.vfs.read(self._path(path))

    async def write(self, path, data, *, version=None, create_only=False):
        return await self.vfs.write(self._path(path, write=True), data,
                                    version=version, create_only=create_only)

    async def mkdir(self, path):
        return await self.vfs.mkdir(self._path(path, write=True))

    async def set_created_at(self, path, created_at):
        return await self.vfs.set_created_at(self._path(path, write=True), created_at)

    async def remove(self, path):
        await self.vfs.remove(self._path(path, write=True))

    async def rename(self, source, target):
        await self.vfs.rename(self._path(source, write=True), self._path(target, write=True))

    async def open_reader(self, path):
        return await self.vfs.open_reader(self._path(path))

    def iter_read(self, path, *, chunk_size=FILE_BLOCK, entry_ids=(), export_mime_type=None):
        options = entry_options(entry_ids, len(segments(path)))
        if export_mime_type is not None:
            options["export_mime_type"] = export_mime_type
        return iter_backend(self.vfs, self._path(path), chunk_size, **options)

    async def write_chunks(self, path, chunks, *, version=None, create_only=False):
        return await self.vfs.write_chunks(self._path(path, write=True), chunks,
                                           version=version, create_only=create_only)

    def _copy_source(self, path, entry_ids):
        resolved = self._path(path)
        parts = segments(resolved)
        entry_options(entry_ids, len(segments(path)))
        if not parts or self.vfs._virtual_children(parts):
            raise IsADirectoryError(path)
        mount, real = self.vfs._resolve(parts)
        return mount.backend, real, self.vfs._entry_options(mount, real, entry_ids)

    def _copy_target(self, path):
        mount, real = self.vfs._writable(self._path(path, write=True))
        return mount.backend, real


class Connection:
    """A capability for one export, with private handles and RPC transfers."""

    def __init__(self, export):
        self.export = export
        self.server = Server(export, uuid4().hex)
        self.files = {}
        self.completed = OrderedDict()
        self.closed = False
        self._lock = asyncio.Lock()

    @property
    def busy(self):
        return self._lock.locked() or bool(self.files) or self.server.active_transfers

    def _check(self):
        if self.closed or self.export.revoked:
            raise PermissionError("Export connection is closed")

    async def rpc(self, request):
        params = request.get("params") if isinstance(request, dict) else None
        route = params.get("route") if isinstance(params, dict) else None
        if isinstance(route, list) and self.server.export_id in route:
            return await self.server.dispatch(request)
        if isinstance(request, dict) and request.get("method") == "fs.copy_poll":
            # Long polls only observe copy state. Holding the lock would serialize other requests.
            self._check()
            return await self.server.dispatch(request)
        async with self._lock:
            self._check()
            return await self.server.dispatch(request)

    async def operation(self, method, params):
        async with self._lock:
            self._check()
            if method == "open_file":
                if len(self.files) >= 128:
                    raise OSError(errno.EMFILE, "Too many open files")
                mode = file_mode(params["mode"])
                path = params["path"]
                resolved = self.export._path(path, write=mode.writable)
                if mode.writable:
                    self.export.vfs._writable(resolved)
                handle = await OpenFile.open(self.export, path, mode)
                key = uuid4().hex
                self.files[key] = handle
                return {"handle": key, "size": handle.size, "block_size": FILE_BLOCK}

            if method in {"read_at", "write_at", "size", "truncate", "close_file", "abort_file"}:
                key = params["handle"]
                if method == "close_file" and key in self.completed:
                    return None
                if key not in self.files:
                    raise OSError(errno.EBADF, "Invalid file handle")
                file = self.files[key]
                if method == "read_at":
                    return await file.read_at(self.export, params["offset"], params["length"])
                if method == "write_at":
                    return file.write_at(params["offset"], params["data_b64"])
                if method == "size":
                    return file.size
                if method == "truncate":
                    return file.truncate(params["size"])
                if method == "close_file":
                    await file.commit(self.export)
                    self.completed[key] = None
                    if len(self.completed) > 128:
                        self.completed.popitem(last=False)
                del self.files[key]
                await file.dispose()
                return None

            if method == "stat":
                return await self.export.stat_metadata(**params)
            if method not in {"list", "mkdir", "rename", "remove"}:
                raise ValueError(f"Unknown projection operation: {method}")
            return await getattr(self.export, method)(**params)

    async def close(self):
        self.closed = True
        async with self._lock:
            for file in self.files.values():
                await file.dispose()
            self.files.clear()
            await self.server.close_transfers()


@dataclass
class _RegisteredExport:
    export: Export
    connections: set = field(default_factory=set)


class VFSService:
    def __init__(self):
        self.vfs = VFS()
        self.backends = {}
        self.mounts = {}
        self.exports = {}
        self.stopped = False

    def _check(self):
        if self.stopped:
            raise RuntimeError("VFS service is stopped")

    def register_backend(self, name, backend):
        self._check()
        if not isinstance(name, str) or not name or name in self.backends:
            raise ValueError(f"Invalid or duplicate backend name: {name!r}")
        self.backends[name] = backend

    def unregister_backend(self, name):
        self._check()
        if any(mount["backend"] == name for mount in self.mounts.values()):
            raise OSError(errno.EBUSY, name)
        del self.backends[name]

    def _busy(self, path):
        for entry in self.exports.values():
            root = entry.export.root
            if (within(path, root) or within(root, path)) and any(c.busy for c in entry.connections):
                raise OSError(errno.EBUSY, absolute(path))

    def mount(self, path, name, *, root="/", read_only=False):
        self._check()
        self._busy(segments(path))
        key = absolute(segments(path))
        self.vfs.mount(key, self.backends[name], root=root, read_only=read_only)
        self.mounts[key] = {"backend": name, "root": root, "read_only": read_only}

    def unmount(self, path):
        self._check()
        key = absolute(segments(path))
        self._busy(segments(key))
        self.vfs.unmount(key)
        del self.mounts[key]

    def create_export(self, name, *, root="/", read_only=False):
        self._check()
        if not isinstance(name, str) or not name or name in self.exports:
            raise ValueError(f"Invalid or duplicate export name: {name!r}")
        self.exports[name] = _RegisteredExport(Export(self.vfs, root, read_only=read_only))

    def connect(self, name):
        self._check()
        entry = self.exports[name]
        if entry.export.revoked:
            raise PermissionError("Export revoked")
        connection = Connection(entry.export)
        entry.connections.add(connection)
        return connection

    async def disconnect(self, connection):
        await connection.close()
        for entry in self.exports.values():
            entry.connections.discard(connection)

    async def revoke(self, name):
        entry = self.exports[name]
        entry.export.revoked = True
        await asyncio.gather(*(connection.close() for connection in entry.connections))
        self.exports.pop(name, None)

    def status(self):
        return {
            "state": "stopped" if self.stopped else "ready",
            "backends": sorted(self.backends),
            "mounts": dict(self.mounts),
            "exports": {
                name: {"root": absolute(entry.export.root), "read_only": entry.export.read_only,
                       "connections": len(entry.connections),
                       "busy_connections": sum(c.busy for c in entry.connections),
                       "open_files": sum(len(c.files) for c in entry.connections),
                       "active_transfers": sum(c.server.active_transfers for c in entry.connections)}
                for name, entry in self.exports.items()
            },
        }

    async def stop(self):
        self.stopped = True
        await asyncio.gather(*(self.revoke(name) for name in tuple(self.exports)))
