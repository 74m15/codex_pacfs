import json
from collections import deque
from urllib.parse import quote
from uuid import uuid4

from ._files import Destination, Source, read_source, write_destination
from ._http import Client, DriveError
from ._navigation import Navigation
from ._progress import ProgressCallback, notify
from ._search import filter_items, search_checks, search_timestamp

FOLDER_MIME_TYPE = "application/vnd.google-apps.folder"
FILE_FIELDS = "id,name,mimeType,parents,size,description,properties,appProperties,createdTime,modifiedTime,version,webViewLink,trashed,shortcutDetails"


_NATIVE_FILTERS = {
    "name": ("name", "="),
    "mime_type": ("mimeType", "="),
    "modified_after": ("modifiedTime", ">"),
    "modified_before": ("modifiedTime", "<"),
}


def _literal(value):
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


class GoogleDrive(Navigation, Client):
    """Google Drive v3 client. The user's My Drive root is named 'root'."""

    provider = "google"
    base_url = "https://www.googleapis.com"

    @staticmethod
    def _item(item_id):
        return "/drive/v3/files/" + quote(item_id, safe="")

    async def create_folder(self, name, parent_id="root"):
        result = await self._request(
            "POST", "/drive/v3/files", params={"fields": FILE_FIELDS},
            payload={"name": name, "mimeType": FOLDER_MIME_TYPE, "parents": [parent_id]},
        )
        return result.json()

    async def create_file(self, name, source: Source, parent_id="root", *,
                          content_type="application/octet-stream",
                          on_progress: ProgressCallback | None = None):
        if "\r" in content_type or "\n" in content_type:
            raise ValueError("Invalid content type")
        data = read_source(source)
        await notify(on_progress, "upload", 0, len(data))
        metadata = {"name": name, "parents": [parent_id]}
        if len(data) > 5 * 1024 * 1024:
            result = await self._upload_large("POST", "/upload/drive/v3/files", data,
                                              content_type, metadata)
            await notify(on_progress, "upload", len(data), len(data))
            return result
        boundary = uuid4().hex
        while boundary.encode("ascii") in data:
            boundary = uuid4().hex
        metadata = json.dumps(metadata).encode("utf-8")
        body = (
            f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode()
            + metadata
            + f"\r\n--{boundary}\r\nContent-Type: {content_type}\r\n\r\n".encode()
            + data
            + f"\r\n--{boundary}--\r\n".encode()
        )
        result = await self._request(
            "POST", "/upload/drive/v3/files",
            params={"uploadType": "multipart", "fields": FILE_FIELDS},
            body=body, content_type=f"multipart/related; boundary={boundary}",
        )
        await notify(on_progress, "upload", len(data), len(data))
        return result.json()

    async def write_file(self, item_id, source: Source, *,
                         content_type="application/octet-stream",
                          on_progress: ProgressCallback | None = None):
        """Replace the contents of an existing file by ID."""
        if "\r" in content_type or "\n" in content_type:
            raise ValueError("Invalid content type")
        data = read_source(source)
        await notify(on_progress, "upload", 0, len(data))
        path = "/upload" + self._item(item_id)
        if len(data) > 5 * 1024 * 1024:
            result = await self._upload_large("PATCH", path, data, content_type, {})
            await notify(on_progress, "upload", len(data), len(data))
            return result
        result = await self._request(
            "PATCH", path, params={"uploadType": "media", "fields": FILE_FIELDS},
            body=data, content_type=content_type,
        )
        await notify(on_progress, "upload", len(data), len(data))
        return result.json()

    async def _upload_large(self, method, path, data, content_type, metadata):
        session = await self._request(
            method, path,
            params={"uploadType": "resumable", "fields": FILE_FIELDS},
            payload=metadata,
            headers={"X-Upload-Content-Type": content_type,
                     "X-Upload-Content-Length": str(len(data))},
        )
        upload_url = session.headers.get("location")
        if not upload_url:
            raise DriveError(session.status, "Google Drive did not expose the upload URL")
        result = await self._request(
            "PUT", upload_url, body=data, content_type=content_type,
            headers={"Content-Range": f"bytes 0-{len(data) - 1}/{len(data)}"},
        )
        return result.json()

    async def read_file(self, item_id, destination: Destination | None = None, *,
                        export_mime_type=None, on_progress: ProgressCallback | None = None):
        path = self._item(item_id)
        if export_mime_type:
            result = await self._request("GET", path + "/export",
                                         params={"mimeType": export_mime_type},
                                         download_progress=on_progress)
        else:
            result = await self._request("GET", path, params={"alt": "media"},
                                         download_progress=on_progress)
        return write_destination(result.body, destination)

    def _read_chunks(self, item):
        return self._download_chunks(self._item(item["id"]), params={"alt": "media"})

    async def delete_file(self, item_id):
        """Permanently delete a Google Drive item."""
        await self._request("DELETE", self._item(item_id))

    async def delete_folder(self, folder_id):
        """Permanently delete a folder and its owned descendants."""
        if (await self.get_metadata(folder_id)).get("mimeType") != FOLDER_MIME_TYPE:
            raise ValueError("Expected a Google Drive folder")
        await self.delete_file(folder_id)

    async def move(self, item_id, parent_id):
        item = await self.get_metadata(item_id)
        if parent_id == "root":
            parent_id = (await self.get_metadata("root"))["id"]
        current = item.get("parents", [])
        if current == [parent_id]:
            return item
        params = {"fields": FILE_FIELDS}
        if parent_id not in current:
            params["addParents"] = parent_id
        previous = [parent for parent in current if parent != parent_id]
        if previous:
            params["removeParents"] = ",".join(previous)
        result = await self._request("PATCH", self._item(item_id), params=params, payload={})
        return result.json()

    async def get_metadata(self, item_id):
        result = await self._request("GET", self._item(item_id), params={"fields": FILE_FIELDS})
        return result.json()

    async def update_metadata(self, item_id, changes):
        result = await self._request("PATCH", self._item(item_id),
                                     params={"fields": FILE_FIELDS}, payload=dict(changes))
        return result.json()

    async def _list(self, query, on_progress):
        params = {"q": query, "pageSize": 1000, "fields": f"nextPageToken,files({FILE_FIELDS})"}
        completed = 0
        while True:
            page = (await self._request("GET", "/drive/v3/files", params=params)).json()
            items = page.get("files", [])
            token = page.get("nextPageToken")
            completed += len(items)
            await notify(on_progress, "list", completed, None if token else completed)
            for item in items:
                yield item
            if not token:
                return
            params["pageToken"] = token

    def list_children(self, parent_id="root", *, on_progress: ProgressCallback | None = None):
        return self._list(f"trashed = false and {_literal(parent_id)} in parents", on_progress)

    def read_folder(self, folder_id="root", *, on_progress: ProgressCallback | None = None):
        """Iterate over the folder's direct children."""
        return self.list_children(folder_id, on_progress=on_progress)

    @staticmethod
    def _is_folder(item):
        return item.get("mimeType") == FOLDER_MIME_TYPE

    @staticmethod
    def _parent_id(item):
        parents = item.get("parents", [])
        if len(parents) > 1:
            raise ValueError("Google Drive item has multiple parents")
        return parents[0] if parents else None

    async def copy_file(self, item_id, parent_id="root", *, name=None):
        """Copy a file through Google Drive and return the new metadata."""
        payload = {"parents": [parent_id]}
        if name is not None:
            payload["name"] = name
        result = await self._request("POST", self._item(item_id) + "/copy",
                                     params={"fields": FILE_FIELDS}, payload=payload)
        return result.json()

    async def copy_item(self, item_id, parent_id="root", *, name=None, on_progress=None):
        """Copy a file natively or recreate a folder tree and copy its files natively."""
        source = await self.get_metadata(item_id)
        if not self._is_folder(source):
            copied = await self.copy_file(source["id"], parent_id, name=name)
            await notify(on_progress, "copy", 1, 1)
            return copied

        target = await self.get_metadata(parent_id)
        if not self._is_folder(target):
            raise NotADirectoryError(parent_id)
        current = target
        seen = set()
        while current is not None:
            current_id = current["id"]
            if current_id == source["id"]:
                raise ValueError("Cannot copy a folder into itself or its descendants")
            if current_id in seen:
                raise ValueError("Parent cycle")
            seen.add(current_id)
            ancestor = self._parent_id(current)
            current = await self.get_metadata(ancestor) if ancestor is not None else None

        copied = await self.create_folder(source["name"] if name is None else name, target["id"])
        pending = deque([(source["id"], copied["id"])])
        completed = 1
        await notify(on_progress, "copy", completed)
        while pending:
            source_id, target_id = pending.popleft()
            async for child in self.list_children(source_id):
                if self._is_folder(child):
                    folder = await self.create_folder(child["name"], target_id)
                    pending.append((child["id"], folder["id"]))
                else:
                    await self.copy_file(child["id"], target_id)
                completed += 1
                await notify(on_progress, "copy", completed)
        await notify(on_progress, "copy", completed, completed)
        return copied

    def search_native(self, query, *, on_progress: ProgressCallback | None = None):
        """Execute a native Google Drive v3 files.list q expression."""
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query must be a non-empty string")
        return self._list(query, on_progress)

    def search(self, text=None, *, parent_id=None, item_type=None, recursive=None,
               filters=None, expression=None, predicate=None,
               on_progress: ProgressCallback | None = None):
        checks = search_checks(text, parent_id, item_type, recursive, filters, expression, predicate)
        if recursive:
            if item_type is not None:
                checks.append(lambda item: self._is_folder(item) == (item_type == "folder"))
            if text is not None:
                checks.append(lambda item: text.casefold() in item["name"].casefold())
            return filter_items(self.walk(parent_id or "root"), checks, predicate, on_progress)

        query = "trashed = false"
        if text is not None:
            if recursive is False:
                checks.append(lambda item: text.casefold() in item["name"].casefold())
            else:
                query += f" and fullText contains {_literal(text)}"
        if parent_id is not None or recursive is False:
            query += f" and {_literal(parent_id or 'root')} in parents"
        if item_type == "folder":
            query += f" and mimeType = '{FOLDER_MIME_TYPE}'"
        elif item_type == "file":
            query += f" and mimeType != '{FOLDER_MIME_TYPE}'"
        for key, value in (filters or {}).items():
            if key not in _NATIVE_FILTERS:
                continue
            field, operator = _NATIVE_FILTERS[key]
            if field.endswith("Time"):
                value = search_timestamp(value).isoformat().replace("+00:00", "Z")
            if isinstance(value, str):
                query += f" and {field} {operator} {_literal(value)}"
        if not checks and predicate is None:
            return self._list(query, on_progress)
        return filter_items(self._list(query, None), checks, predicate, on_progress)
