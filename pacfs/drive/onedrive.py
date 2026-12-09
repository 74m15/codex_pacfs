from base64 import urlsafe_b64encode
from urllib.parse import quote, urlencode

from ._files import Destination, Source, read_source, write_destination
from ._http import Client, DriveError, DriveResponseError
from ._navigation import Navigation
from ._progress import ProgressCallback, notify
from ._search import filter_items, search_checks

_DRIVE = "/v1.0/me/drive"
_CHUNK_SIZE = 32 * 320 * 1024
_SIMPLE_UPLOAD_LIMIT = 10 * 1024 * 1024
_CONFLICT_BEHAVIOR = "@microsoft.graph.conflictBehavior"


class OneDrive(Navigation, Client):
    """Microsoft Graph client for the signed-in user's default OneDrive."""

    provider = "microsoft"
    base_url = "https://graph.microsoft.com"

    @staticmethod
    def _item(item_id):
        if item_id == "root":
            return _DRIVE + "/root"
        return _DRIVE + "/items/" + quote(item_id, safe="")

    def _item_path(self, parent_id, names):
        if any(name in ("", ".", "..") or any(char in name for char in "/\\\x00") for name in names):
            raise FileNotFoundError("Invalid OneDrive path component")
        base = self._item(parent_id)
        return base + ":/" + "/".join(quote(name, safe="") for name in names) if names else base

    async def _get_path_item(self, parent_id, names):
        return (await self._request("GET", self._item_path(parent_id, names))).json()

    async def create_folder(self, name, parent_id="root", *, conflict_behavior="fail"):
        result = await self._request(
            "POST", self._item(parent_id) + "/children",
            payload={"name": name, "folder": {},
                     "@microsoft.graph.conflictBehavior": conflict_behavior},
        )
        return result.json()

    async def create_file(self, name, source: Source, parent_id="root", *,
                          content_type="application/octet-stream", conflict_behavior="fail",
                          on_progress: ProgressCallback | None = None):
        path = self._item(parent_id) + ":/" + quote(name, safe="") + ":"
        return await self._upload(path, read_source(source), content_type, conflict_behavior, on_progress)

    async def write_file(self, item_id, source: Source, *,
                         content_type="application/octet-stream",
                          on_progress: ProgressCallback | None = None):
        """Replace the contents of an existing file by ID."""
        return await self._upload(self._item(item_id), read_source(source),
                                  content_type, "replace", on_progress)

    async def _upload(self, path, data, content_type, conflict_behavior, on_progress):
        await notify(on_progress, "upload", 0, len(data))
        if len(data) <= _SIMPLE_UPLOAD_LIMIT:
            result = await self._request(
                "PUT", path + "/content",
                params={_CONFLICT_BEHAVIOR: conflict_behavior},
                body=data, content_type=content_type,
            )
            await notify(on_progress, "upload", len(data), len(data))
            return result.json()

        upload_url = await self._upload_session(path, conflict_behavior)
        for start in range(0, len(data), _CHUNK_SIZE):
            chunk = data[start:start + _CHUNK_SIZE]
            result = await self._upload_fragment(upload_url, start, chunk, len(data))
            await notify(on_progress, "upload", start + len(chunk), len(data))
            if result.status in (200, 201):
                return result.json()
        raise DriveError(202, "OneDrive did not finalize the upload session")

    async def _upload_batch(self, uploads):
        query = urlencode({_CONFLICT_BEHAVIOR: "fail"})
        requests = [
            {"id": str(index), "method": "PUT", "url": path.removeprefix("/v1.0") + "/content?" + query,
             "headers": {"Content-Type": "application/octet-stream"},
             "body": urlsafe_b64encode(data).decode("ascii")}
            for index, (path, data) in enumerate(uploads)
        ]
        # A lost envelope response can contain committed writes. Reconcile
        # from the saved copy checkpoints instead of replaying the POST.
        response = await self._request("POST", "/v1.0/$batch", payload={"requests": requests}, retry_errors=False)
        result = response.json()
        if not isinstance(result, dict) or not isinstance(result.get("responses"), list):
            raise DriveResponseError("OneDrive batch returned an invalid response")
        return result["responses"]

    async def _upload_session(self, path, conflict_behavior):
        session = await self._request(
            "POST", path + "/createUploadSession",
            payload={"item": {"@microsoft.graph.conflictBehavior": conflict_behavior}},
        )
        return session.json()["uploadUrl"]

    async def _upload_fragment(self, url, offset, data, size):
        return await self._request(
            "PUT", url, authenticate=False, body=data, content_type="application/octet-stream",
            headers={"Content-Range": f"bytes {offset}-{offset + len(data) - 1}/{size}"},
        )

    async def _cancel_upload(self, url):
        await self._request("DELETE", url, authenticate=False)

    @staticmethod
    def _download_url(item):
        url = item.get("@microsoft.graph.downloadUrl")
        if not url:
            raise ValueError("OneDrive item does not provide a file download URL")
        return url

    def _read_chunks(self, item):
        return self._download_chunks(self._download_url(item), authenticate=False)

    async def read_file(self, item_id, destination: Destination | None = None, *,
                        on_progress: ProgressCallback | None = None):
        # Graph /content redirects. Fetch the preauthenticated URL directly so
        # browser CORS checks do not encounter an authenticated redirect.
        item = await self.get_metadata(item_id)
        download_url = self._download_url(item)
        result = await self._request("GET", download_url, authenticate=False,
                                     download_progress=on_progress)
        return write_destination(result.body, destination)

    async def delete_file(self, item_id):
        """Send a OneDrive item to the recycle bin."""
        await self._request("DELETE", self._item(item_id))

    async def delete_folder(self, folder_id):
        """Send a folder and its contents to the recycle bin."""
        if "folder" not in await self.get_metadata(folder_id):
            raise ValueError("Expected a OneDrive folder")
        await self.delete_file(folder_id)

    async def move(self, item_id, parent_id):
        if parent_id == "root":
            parent_id = (await self.get_metadata("root"))["id"]
        return await self.update_metadata(item_id, {"parentReference": {"id": parent_id}})

    async def get_metadata(self, item_id):
        return (await self._request("GET", self._item(item_id))).json()

    async def update_metadata(self, item_id, changes):
        return (await self._request("PATCH", self._item(item_id), payload=dict(changes))).json()

    async def _list(self, path, on_progress, item_type=None):
        completed = 0
        seen_pages = set()
        seen_items = set()
        while path:
            if path in seen_pages:
                raise DriveResponseError("OneDrive returned a repeated listing page")
            seen_pages.add(path)
            response = await self._request("GET", path)
            try:
                page = response.json()
            except ValueError as error:
                raise DriveResponseError(f"Invalid JSON in OneDrive listing (HTTP {response.status})") from error
            if (not isinstance(page, dict) or not isinstance(page.get("value"), list)
                    or any(not isinstance(item, dict) for item in page["value"])):
                raise DriveResponseError(f"Invalid item list in OneDrive response (HTTP {response.status})")
            path = page.get("@odata.nextLink")
            if path is not None and not isinstance(path, str):
                raise DriveResponseError(f"Invalid pagination link in OneDrive listing (HTTP {response.status})")
            items = []
            for item in page["value"]:
                if item_type is not None and item_type not in item:
                    continue
                entry_id = item.get("id")
                if isinstance(entry_id, str) and entry_id:
                    if entry_id in seen_items:
                        continue
                    seen_items.add(entry_id)
                items.append(item)
            completed += len(items)
            await notify(on_progress, "list", completed, None if path else completed)
            for item in items:
                yield item

    def list_children(self, parent_id="root", *, on_progress: ProgressCallback | None = None):
        return self._list(self._item(parent_id) + "/children", on_progress)

    def read_folder(self, folder_id="root", *, on_progress: ProgressCallback | None = None):
        """Iterate over the folder's direct children."""
        return self.list_children(folder_id, on_progress=on_progress)

    @staticmethod
    def _is_folder(item):
        return "folder" in item

    @staticmethod
    def _parent_id(item):
        return (item.get("parentReference") or {}).get("id")

    def _same_name(self, actual, expected):
        return actual.casefold() == expected.casefold()

    async def copy_file(self, item_id, parent_id="root", *, name=None):
        """Start a native file copy and return its monitor URL."""
        return await self.copy_item(item_id, parent_id, name=name)

    async def copy_item(self, item_id, parent_id="root", *, name=None):
        """Start a native file or folder copy and return its monitor URL."""
        if parent_id == "root":
            parent_id = (await self.get_metadata("root"))["id"]
        payload = {"parentReference": {"id": parent_id}}
        if name is not None:
            payload["name"] = name
        result = await self._request("POST", self._item(item_id) + "/copy", payload=payload)
        location = result.headers.get("location")
        if not location:
            raise DriveError(result.status, "OneDrive did not expose the copy monitor URL")
        return location

    async def get_copy_status(self, monitor_url):
        """Read the asynchronous copy status from a preauthenticated monitor URL."""
        result = await self._request("GET", monitor_url, authenticate=False)
        return result.json()

    def search(self, text=None, *, parent_id=None, item_type=None, recursive=None,
               filters=None, expression=None, predicate=None,
               on_progress: ProgressCallback | None = None):
        checks = search_checks(text, parent_id, item_type, recursive, filters, expression, predicate)
        parent = parent_id or "root"
        if text is not None and recursive is None:
            query = quote(text.replace("'", "''"), safe="")
            path = self._item(parent) + f"/search(q='{query}')"
            if not checks and predicate is None:
                return self._list(path, on_progress, item_type)
            return filter_items(self._list(path, None, item_type), checks, predicate, on_progress)

        if item_type is not None:
            checks.append(lambda item: item_type in item)
        if text is not None:
            checks.append(lambda item: text.casefold() in item["name"].casefold())
        if recursive or (recursive is None and parent_id is None):
            items = self.walk(parent)
        else:
            items = self.list_children(parent)
        return filter_items(items, checks, predicate, on_progress)
