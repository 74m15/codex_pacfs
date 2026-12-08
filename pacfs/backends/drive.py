from collections import Counter
from urllib.parse import unquote

from ..drive import DriveError
from ..paths import entry_options, segments


class DriveExportError(OSError):
    """A failure exporting a document, with a diagnostic safe to send over RPC."""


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
        directory = self.client._is_folder(item)
        size = item.get("size")
        entry = {"name": _name(item["name"]), "kind": "directory" if directory else "file",
                 "size": None if directory or size is None else int(size), "version": None}
        mime_type = item.get("mimeType")
        if not directory and mime_type and mime_type.startswith("application/vnd.google-apps."):
            entry["mime_type"] = mime_type
        return entry

    async def _resolve(self, parts, entry_ids=()):
        entry_options(entry_ids, len(parts))
        item = await self.client.get_metadata(self.root_id)
        offset = len(parts) - len(entry_ids)
        for index, component in enumerate(parts):
            if not self.client._is_folder(item):
                raise NotADirectoryError(item["name"])
            name = unquote(component)
            parent_id = item["id"]
            if index < offset:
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
        item = await self._resolve(segments(path), entry_ids)
        if not self.client._is_folder(item):
            raise NotADirectoryError(path)
        children = [(self._entry(child), child["id"])
                    async for child in self.client.list_children(item["id"])]
        names = Counter(entry["name"] for entry, _ in children)
        for entry, entry_id in children:
            # Descendants extend the ID suffix of an already disambiguated directory.
            if entry_ids or names[entry["name"]] > 1:
                entry["entry_id"] = entry_id
        return [entry for entry, _ in children]

    async def read(self, path, *, entry_ids=(), export_mime_type=None):
        item = await self._resolve(segments(path), entry_ids)
        if self.client._is_folder(item):
            raise IsADirectoryError(path)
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
            return self._entry(await self.client.create_file(name, data, parent))
        if create_only:
            raise FileExistsError(path)
        if self.client._is_folder(item):
            raise IsADirectoryError(path)
        return self._entry(await self.client.write_file(item["id"], data))

    async def mkdir(self, path):
        parent, name = await self._parent(path)
        if await self.client._child(parent, name) is not None:
            raise FileExistsError(path)
        return self._entry(await self.client.create_folder(name, parent))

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
