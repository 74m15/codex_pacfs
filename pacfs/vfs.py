from contextlib import aclosing
from dataclasses import dataclass

from .backends import BACKEND_METHODS, Backend, preserve_created_at
from .backends.drive import DriveBackend
from .drive import GoogleDrive, OneDrive
from .paths import absolute, entry_options, segments, within
from .streams import (
    CHUNK_SIZE, TransferProgress, iter_backend, source_chunks, store_chunks,
    tracked_chunks, validate_chunk_size, write_backend,
)


class MountError(OSError):
    """The path crosses or would modify a mount boundary."""


@dataclass(frozen=True)
class _Mount:
    backend: Backend
    root: tuple
    read_only: bool


class VFS:
    def __init__(self):
        self._mounts = {}

    def mount(self, path, backend: Backend | GoogleDrive | OneDrive, *, root="/", read_only=False):
        """Mount a backend or adapt a Drive client from its default root."""
        key = segments(path)
        if isinstance(backend, VFS):
            raise MountError("Mount a backend or an RPC export instead of a VFS view")
        if key in self._mounts:
            raise MountError(f"Already mounted: {path}")
        if isinstance(backend, (GoogleDrive, OneDrive)):
            backend = DriveBackend(backend)
        missing = [name for name in BACKEND_METHODS if not callable(getattr(backend, name, None))]
        if missing:
            raise TypeError(f"{type(backend).__name__} is missing backend methods: {', '.join(missing)}")
        if self._has_dependency(backend, set()):
            raise MountError("Mount creates a local export cycle")
        self._mounts[key] = _Mount(backend, segments(root), read_only)

    def _has_dependency(self, backend, seen):
        if backend is self:
            return True
        if id(backend) in seen:
            return False
        seen.add(id(backend))
        if isinstance(backend, VFS):
            return any(self._has_dependency(mount.backend, seen) for mount in backend._mounts.values())
        dependency = getattr(backend, "_local_export", None)
        return dependency is not None and self._has_dependency(dependency, seen)

    def unmount(self, path):
        key = segments(path)
        if key not in self._mounts:
            raise MountError(f"No mount at {path}")
        del self._mounts[key]

    def _resolve(self, path):
        for length in range(len(path), -1, -1):
            mount = self._mounts.get(path[:length])
            if mount is not None:
                return mount, absolute(mount.root + path[length:])
        raise FileNotFoundError(absolute(path))

    def _virtual_children(self, path):
        return {
            key[len(path)] for key in self._mounts
            if len(key) > len(path) and within(key, path)
        }

    @staticmethod
    def _directory(name):
        return {"name": name, "kind": "directory", "size": None, "version": None}

    def _writable(self, path):
        parts = segments(path)
        if parts in self._mounts or self._virtual_children(parts):
            raise MountError(f"Cannot modify a mount point or its ancestor: {path}")
        mount, real = self._resolve(parts)
        if mount.read_only:
            raise PermissionError(path)
        return mount, real

    @staticmethod
    def _entry_options(mount, real, entry_ids):
        options = entry_options(entry_ids, len(segments(real)) - len(mount.root))
        if options and not isinstance(mount.backend, DriveBackend):
            raise NotImplementedError("This mount does not use Drive entry identifiers")
        return options

    async def stat(self, path, *, entry_ids=()):
        return await self._stat(path, versioned=True, entry_ids=entry_ids)

    async def stat_metadata(self, path):
        """Read metadata without computing a version if supported by the backend."""
        return await self._stat(path, versioned=False)

    async def _stat(self, path, *, versioned, entry_ids=()):
        parts = segments(path)
        if not entry_ids and (not parts or self._virtual_children(parts)):
            return self._directory(parts[-1] if parts else "")
        mount, real = self._resolve(parts)
        stat = mount.backend.stat if versioned else getattr(mount.backend, "stat_metadata", mount.backend.stat)
        result = await stat(real, **self._entry_options(mount, real, entry_ids))
        return {**result, "name": parts[-1]}

    async def list(self, path, *, entry_ids=()):
        return await self._list(path, versioned=True, entry_ids=entry_ids)

    async def list_metadata(self, path):
        """List entries without computing versions if supported by the backend."""
        return await self._list(path, versioned=False)

    async def _list(self, path, *, versioned, entry_ids=()):
        parts = segments(path)
        children = self._virtual_children(parts)
        try:
            mount, real = self._resolve(parts)
            listdir = mount.backend.list if versioned else getattr(mount.backend, "list_metadata", mount.backend.list)
            entries = await listdir(real, **self._entry_options(mount, real, entry_ids))
        except (FileNotFoundError, NotADirectoryError):
            if entry_ids or (not children and parts):
                raise
            entries = []
        return [item for item in entries if item["name"] not in children] + [
            self._directory(name) for name in sorted(children)
        ]

    async def read(self, path):
        parts = segments(path)
        if not parts or self._virtual_children(parts):
            raise IsADirectoryError(path)
        mount, real = self._resolve(parts)
        return await mount.backend.read(real)

    async def open_reader(self, path):
        """Return a seekable backend reader when the backend provides one."""
        parts = segments(path)
        if not parts or self._virtual_children(parts):
            raise IsADirectoryError(path)
        mount, real = self._resolve(parts)
        open_reader = getattr(mount.backend, "open_reader", None)
        return await open_reader(real) if open_reader is not None else None

    async def iter_read(self, path, *, chunk_size=CHUNK_SIZE, entry_ids=(), export_mime_type=None):
        parts = segments(path)
        if not parts or self._virtual_children(parts):
            raise IsADirectoryError(path)
        mount, real = self._resolve(parts)
        options = self._entry_options(mount, real, entry_ids)
        if export_mime_type is not None:
            if not isinstance(mount.backend, DriveBackend):
                raise NotImplementedError("This mount does not export Google Drive documents")
            options["export_mime_type"] = export_mime_type
        async with aclosing(iter_backend(mount.backend, real, chunk_size, **options)) as chunks:
            async for chunk in chunks:
                yield chunk

    async def read_into(self, path, destination, *, chunk_size=CHUNK_SIZE, on_progress=None):
        """Read into a local path or open binary stream and return bytes written."""
        validate_chunk_size(chunk_size)
        async with aclosing(self.iter_read(path, chunk_size=chunk_size)) as chunks:
            source = tracked_chunks(chunks, "download", on_progress) if on_progress else chunks
            async with aclosing(source) as stream:
                count = await store_chunks(stream, destination)
        if on_progress is not None:
            await on_progress(TransferProgress("download", count, count))
        return count

    async def write_chunks(self, path, chunks, *, version=None, create_only=False):
        mount, real = self._writable(path)
        return await write_backend(mount.backend, real, chunks, version=version, create_only=create_only)

    async def write_from(self, path, source, *, version=None, create_only=False,
                         chunk_size=CHUNK_SIZE, on_progress=None):
        """Write from a local path or open binary stream."""
        validate_chunk_size(chunk_size)
        async with aclosing(source_chunks(source, chunk_size)) as chunks:
            source_stream = tracked_chunks(chunks, "upload", on_progress) if on_progress else chunks
            async with aclosing(source_stream) as stream:
                entry = await self.write_chunks(path, stream, version=version, create_only=create_only)
        if on_progress is not None:
            await on_progress(TransferProgress("upload", entry["size"], entry["size"]))
        return entry

    async def write(self, path, data, *, version=None, create_only=False):
        mount, real = self._writable(path)
        return await mount.backend.write(real, bytes(data), version=version, create_only=create_only)

    async def mkdir(self, path):
        mount, real = self._writable(path)
        return await mount.backend.mkdir(real)

    async def set_created_at(self, path, created_at):
        mount, real = self._writable(path)
        return await preserve_created_at(mount.backend, real, created_at)

    async def remove(self, path):
        """Remove a file or empty directory."""
        mount, real = self._writable(path)
        await mount.backend.remove(real)

    async def rename(self, source, target):
        origin, old = self._writable(source)
        dest, new = self._writable(target)
        if origin is not dest:
            raise MountError("Rename must stay within one mount")
        await origin.backend.rename(old, new)

    async def walk(self, path):
        """Yield (path, entry) pairs within the starting mount, excluding its root."""
        parts = segments(path)
        mount, real = self._resolve(parts)
        pending = [(parts, real)]
        while pending:
            virtual, actual = pending.pop()
            for entry in await mount.backend.list(actual):
                name = entry["name"]
                if segments("/" + name) != (name,):
                    raise ValueError(f"Invalid backend entry: {name!r}")
                child = virtual + (name,)
                if child in self._mounts:
                    continue
                yield absolute(child), entry
                if entry["kind"] == "directory":
                    pending.append((child, absolute(segments(actual) + (name,))))

    async def copy_file(self, source, target, *, create_only=True):
        """Copy one file, including between mounts."""
        async with aclosing(self.iter_read(source)) as chunks:
            return await self.write_chunks(target, chunks, create_only=create_only)

    async def copy_tree(self, source, target):
        """Copy a directory tree without crossing nested mounts."""
        src, dst = segments(source), segments(target)
        if within(dst, src):
            raise MountError("Destination is inside the source")
        origin, old = self._resolve(src)
        dest, new = self._writable(target)
        if origin.backend is dest.backend and within(segments(new), segments(old)):
            raise MountError("Destination is inside an alias of the source")
        entries = [(segments(path)[len(src):], entry) async for path, entry in self.walk(source)]
        for relative, _ in entries:
            self._writable(absolute(dst + relative))
        await dest.backend.mkdir(new)
        for relative, entry in entries:
            output = absolute(dst + relative)
            if entry["kind"] == "directory":
                await self.mkdir(output)
            else:
                await self.copy_file(absolute(src + relative), output)
