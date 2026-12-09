import asyncio
from collections import Counter, OrderedDict
from contextlib import aclosing
from contextvars import ContextVar
from time import monotonic
from urllib.parse import unquote

from ..drive import DriveError
from ..drive._http import DriveResponseError
from ..drive._navigation import AmbiguousPathError
from ..paths import entry_options, segments
from ..streams import CHUNK_SIZE, validate_chunk_size
from . import ConflictError


class DriveExportError(OSError):
    """A failure exporting a document, with a diagnostic safe to send over RPC."""


class DriveSourceChanged(ConflictError):
    """Source identity or metadata changed since the copy inventory."""


drive_copy_cache = ContextVar("drive_copy_cache", default=None)
drive_copy_inventory = ContextVar("drive_copy_inventory", default=False)


class DriveCopyCache:
    """Keep recent provider listings in a single copy connection."""

    def __init__(self):
        self.entries = OrderedDict()

    async def get(self, key, load):
        expiry, task = self.entries.get(key, (0, None))
        if task is None or (task.done() and monotonic() >= expiry):
            task = asyncio.create_task(load())
            self._store(key, task)
        else:
            self.entries.move_to_end(key)
        try:
            return await asyncio.shield(task)
        except Exception:
            if self.entries.get(key, (0, None))[1] is task:
                del self.entries[key]
            raise

    def remember(self, key, value):
        task = asyncio.get_running_loop().create_future()
        task.set_result(value)
        self._store(key, task)

    def recent(self, key):
        expiry, task = self.entries.get(key, (0, None))
        if task is not None and task.done() and not task.cancelled() and monotonic() < expiry:
            if task.exception() is None:
                return task.result()
        return None

    def _store(self, key, task):
        self.entries[key] = monotonic() + 15, task
        self.entries.move_to_end(key)
        if len(self.entries) > 48:
            for old, (_, previous) in self.entries.items():
                if old != key and previous.done():
                    del self.entries[old]
                    break

    def invalidate(self, key):
        self.entries.pop(key, None)

    async def close(self):
        tasks = [task for _, task in self.entries.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.entries.clear()


def _name(raw):
    if raw in (".", ".."):
        return "%2E" * len(raw)
    return raw.replace("%", "%25").replace("/", "%2F").replace("\\", "%5C")


class DriveBackend:
    """Mount a Google Drive or OneDrive directory identified by ID."""

    def __init__(self, client, root_id="root"):
        self.client = client
        self.root_id = root_id

    def _entry(self, item):
        self._check_identity(item)
        directory = self.client._is_folder(item)
        size = item.get("size")
        try:
            size = None if directory or size is None else int(size)
        except (ValueError, TypeError, OverflowError) as error:
            raise DriveResponseError("Drive item metadata contains an invalid size") from error
        entry = {"name": _name(item["name"]), "kind": "directory" if directory else "file",
                 "size": size, "version": None}
        if self.client.provider == "microsoft":
            filesystem_info = item.get("fileSystemInfo")
            original = filesystem_info.get("createdDateTime") if isinstance(filesystem_info, dict) else None
            created_at = original or item.get("createdDateTime")
        else:
            created_at = item.get("createdTime")
        if isinstance(created_at, str) and created_at:
            entry["created_at"] = created_at
        mime_type = item.get("mimeType")
        if not directory and mime_type and mime_type.startswith("application/vnd.google-apps."):
            entry["mime_type"] = mime_type
        if drive_copy_cache.get() and not directory:
            revision = item.get("version") or item.get("eTag") or item.get("modifiedTime")
            if revision is not None:
                entry["revision"] = str(revision)
        return entry

    @staticmethod
    def _check_identity(item):
        if (not isinstance(item, dict) or not isinstance(item.get("name"), str) or not item["name"]
                or not isinstance(item.get("id"), str) or not item["id"]):
            raise DriveResponseError("Drive item metadata is missing its name or ID")

    async def _resolve(self, parts, entry_ids=()):
        entry_options(entry_ids, len(parts))
        cache = drive_copy_cache.get()

        async def root():
            return await self.client.get_metadata(self.root_id)

        item = await cache.get((self, None), root) if cache else await root()
        self._check_identity(item)
        offset = len(parts) - len(entry_ids)
        for index, component in enumerate(parts):
            if not self.client._is_folder(item):
                raise NotADirectoryError(item["name"])
            name = unquote(component)
            parent_id = item["id"]
            if cache:
                children = await self._listed(parent_id)
                key = name.casefold() if self.client.provider == "microsoft" else name
                matches = children.get(key, ())
                if index >= offset:
                    matches = [child for child in matches if child["id"] == entry_ids[index - offset]]
                if len(matches) > 1:
                    raise AmbiguousPathError("Multiple matching Drive entries")
                item = matches[0] if matches else None
            elif index < offset:
                item = await self.client._child(parent_id, name)
            else:
                entry_id = entry_ids[index - offset]
                item = None
                async for child in self.client.list_children(parent_id):
                    if child["id"] == entry_id and self.client._same_name(child["name"], name):
                        item = child
                        break
            if item is None:
                raise FileNotFoundError(component)
        return item

    async def _resolve_copy_source(self, parts, entry_ids):
        """Resolve saved IDs under a verified parent, without listing its children."""
        entry_options(entry_ids, len(parts))
        if not entry_ids:
            return await self._resolve(parts)
        parent = await self._copy_source_folder(parts[:-1], entry_ids[:-1])
        if not self.client._is_folder(parent):
            raise NotADirectoryError(parent["name"])
        name, item_id = unquote(parts[-1]), entry_ids[-1]
        microsoft = self.client.provider == "microsoft"
        children = drive_copy_cache.get().recent((self, parent["id"])) or {}
        items = children.get(name.casefold() if microsoft else name, ())
        item = next((child for child in items if child["id"] == item_id
                     and (not microsoft or self.client._is_folder(child)
                          or "@microsoft.graph.downloadUrl" in child)), None)
        if item is None:
            try:
                item = await self.client.get_metadata(item_id)
            except DriveError as error:
                if error.status == 404:
                    raise FileNotFoundError(parts[-1]) from error
                raise
        self._check_identity(item)
        if (item["id"] != item_id or self.client._parent_id(item) != parent["id"]
                or not self.client._same_name(item["name"], name)
                or item.get("trashed") or "deleted" in item):
            raise DriveSourceChanged("L’elemento sorgente ha cambiato posizione o nome, oppure è stato eliminato")
        return item

    async def _copy_source_folder(self, parts, entry_ids):
        return await drive_copy_cache.get().get((self, "source-folder", parts, tuple(entry_ids)),
                                                lambda: self._resolve_copy_source(parts, entry_ids))

    async def _listed(self, parent_id):
        async def load():
            children = {}
            async for child in self.client.list_children(parent_id):
                self._check_identity(child)
                name = child["name"]
                key = name.casefold() if self.client.provider == "microsoft" else name
                children.setdefault(key, []).append(child)
            return children

        return await drive_copy_cache.get().get((self, parent_id), load)

    def _invalidate_listing(self, parent_id):
        if (cache := drive_copy_cache.get()) is not None:
            cache.invalidate((self, parent_id))

    def _remember_child(self, parent_id, child):
        cache = drive_copy_cache.get()
        if cache is None:
            return
        key = self, parent_id
        cached = cache.entries.get(key)
        if not cached:
            return
        _, task = cached
        if (not child or not {"id", "name"} <= child.keys() or not task.done()
                or task.cancelled() or task.exception() is not None):
            cache.invalidate(key)
            return
        name = child["name"]
        if self.client.provider == "microsoft":
            name = name.casefold()
        children = task.result()
        children[name] = [item for item in children.get(name, ()) if item["id"] != child["id"]] + [child]

    async def _parent(self, path):
        parts = segments(path)
        if not parts:
            raise PermissionError(path)
        item = await self._resolve(parts[:-1])
        if not self.client._is_folder(item):
            raise NotADirectoryError(path)
        name = unquote(parts[-1])
        if "\x00" in name:
            raise ValueError(path)
        return item["id"], name

    async def stat(self, path, *, entry_ids=()):
        return self._entry(await self._resolve(segments(path), entry_ids))

    async def list(self, path, *, entry_ids=()):
        inventory = drive_copy_inventory.get()
        resolve = self._copy_source_folder if inventory else self._resolve
        item = await resolve(segments(path), entry_ids)
        if not self.client._is_folder(item):
            raise NotADirectoryError(path)
        if drive_copy_cache.get():
            groups = await self._listed(item["id"])
            children = [(self._entry(child), child["id"]) for group in groups.values() for child in group]
        else:
            children = [(self._entry(child), child["id"])
                        async for child in self.client.list_children(item["id"])]
        names = Counter(entry["name"] for entry, _ in children)
        for entry, entry_id in children:
            if inventory:
                entry["drive_id"] = entry_id
            # Descendants extend the ID suffix of an already disambiguated directory.
            if entry_ids or names[entry["name"]] > 1:
                entry["entry_id"] = entry_id
        return [entry for entry, _ in children]

    async def read(self, path, *, entry_ids=(), export_mime_type=None):
        item = await self._resolve(segments(path), entry_ids)
        if self.client._is_folder(item):
            raise IsADirectoryError(path)
        return await self._read_item(item, export_mime_type)

    async def iter_read(self, path, *, chunk_size=CHUNK_SIZE, entry_ids=(), export_mime_type=None):
        validate_chunk_size(chunk_size)
        item = await self._resolve(segments(path), entry_ids)
        if self.client._is_folder(item):
            raise IsADirectoryError(path)
        read_chunks = getattr(self.client, "_read_chunks", None)
        if export_mime_type is not None or read_chunks is None:
            data = await self._read_item(item, export_mime_type)
            for offset in range(0, len(data), chunk_size):
                yield data[offset:offset + chunk_size]
            return

        if self.client.provider == "microsoft" and "@microsoft.graph.downloadUrl" not in item:
            item = await self.client.get_metadata(item["id"])
        block = bytearray()
        async with aclosing(read_chunks(item)) as chunks:
            async for data in chunks:
                rest = memoryview(data)
                while rest:
                    count = min(chunk_size - len(block), len(rest))
                    block.extend(rest[:count])
                    rest = rest[count:]
                    if len(block) == chunk_size:
                        yield bytes(block)
                        block.clear()
        if block:
            yield bytes(block)

    async def _read_item(self, item, export_mime_type):
        if export_mime_type is None:
            return await self.client.read_file(item["id"])
        if self.client.provider != "google":
            raise NotImplementedError("Document export requires Google Drive")
        try:
            return await self.client.read_file(item["id"], export_mime_type=export_mime_type)
        except DriveError as error:
            detail = f"HTTP {error.status}" + (f" ({error.reason})" if error.reason else "")
            raise DriveExportError(detail) from error
        except (ConnectionError, TimeoutError) as error:
            raise DriveExportError("Google Drive export request failed") from error

    async def write(self, path, data, *, version=None, create_only=False):
        if version is not None:
            raise NotImplementedError("Drive conditional writes are unavailable")
        parent, name = await self._parent(path)
        item = await self.client._child(parent, name)
        if item is None:
            child = await self.client.create_file(name, data, parent)
            self._remember_child(parent, child)
            return self._entry(child)
        if create_only:
            raise FileExistsError(path)
        if self.client._is_folder(item):
            raise IsADirectoryError(path)
        child = await self.client.write_file(item["id"], data)
        self._remember_child(parent, child)
        return self._entry(child)

    async def set_created_at(self, path, created_at, *, item=None):
        if item is None:
            item = await self._resolve(segments(path))
        else:
            self._check_identity(item)
        if self.client.provider == "microsoft":
            info = {"createdDateTime": created_at}
            filesystem_info = item.get("fileSystemInfo")
            modified = filesystem_info.get("lastModifiedDateTime") if isinstance(filesystem_info, dict) else None
            if modified is not None:
                info["lastModifiedDateTime"] = modified
            metadata = {"fileSystemInfo": info}
        else:
            metadata = {"createdTime": created_at}
        result = await self.client.update_metadata(item["id"], metadata)
        parent = self.client._parent_id(item)
        if parent is not None and isinstance(result, dict):
            self._remember_child(parent, {**item, **result})
        return True

    async def mkdir(self, path):
        parent, name = await self._parent(path)
        if await self.client._child(parent, name) is not None:
            raise FileExistsError(path)
        try:
            child = await self.client.create_folder(name, parent)
        except DriveError as error:
            if error.status == 409:
                self._invalidate_listing(parent)
                raise FileExistsError(path) from error
            raise
        self._remember_child(parent, child)
        return self._entry(child)

    async def remove(self, path):
        parent, name = await self._parent(path)
        item = await self.client._child(parent, name)
        if item is None:
            raise FileNotFoundError(path)
        if self.client._is_folder(item):
            async for _ in self.client.list_children(item["id"]):
                raise OSError("Directory not empty")
            await self.client.delete_folder(item["id"])
        else:
            await self.client.delete_file(item["id"])

    async def rename(self, source, target):
        old_parent, old_name = await self._parent(source)
        parent, name = await self._parent(target)
        item = await self.client._child(old_parent, old_name)
        if item is None:
            raise FileNotFoundError(source)
        if await self.client._child(parent, name) is not None:
            raise FileExistsError(target)
        if parent != old_parent:
            await self.client.move(item["id"], parent)
        if name != old_name:
            await self.client.update_metadata(item["id"], {"name": name})
