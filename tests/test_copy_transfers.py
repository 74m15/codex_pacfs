import asyncio
import base64
from datetime import datetime, timezone
from hashlib import sha256
import json
import unittest
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

from pacfs.drive import GoogleDrive, OneDrive
from pacfs.drive._http import Response
from pacfs.drive.onedrive import _CHUNK_SIZE
from pacfs.rpc import Server
from pacfs.service import VFSService
from pacfs.streams import CHUNK_SIZE


CREATED = "2017-02-03T08:09:10Z"


def reply(data, status=200):
    return Response(status, json.dumps(data).encode())


class CopyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.payload = bytes(range(256)) * (80 * 1024) + b"end"
        self.root = {"id": "root-g", "name": "Root", "mimeType": "application/vnd.google-apps.folder"}
        self.source = {"id": "source", "name": "test.bin", "size": str(len(self.payload)),
                       "version": "1", "parents": ["root-g"], "createdTime": CREATED}
        self.fragments = []
        self.saved = {}
        self.calls = []
        self.can_read = asyncio.Event()
        self.canceled = asyncio.Event()
        self.block_after_first = False
        self.rate_limited = False
        self.rate_limit_headers = {}
        self.graph_pages = {}
        self.download_requested = False
        self.reject_timestamp = False
        self.service = VFSService()
        google = GoogleDrive(lambda _: "test", max_retries=0, transport=self.google)
        microsoft = OneDrive(lambda _: "test", max_retries=0, transport=self.graph)
        google._read_chunks = self.chunks
        self.service.register_backend("google", google)
        self.service.register_backend("onedrive", microsoft)
        self.service.mount("/google", "google", read_only=True)
        self.service.mount("/onedrive", "onedrive")
        self.service.create_export("test")
        self.connection = self.service.connect("test")
        self.addAsyncCleanup(self.service.stop)

    async def google(self, method, url, headers, body):
        path = urlsplit(url).path
        self.calls.append(path)
        if path.endswith("/root"):
            return reply(self.root)
        if path.endswith("/files"):
            if self.rate_limited:
                return Response(429, b"{}", self.rate_limit_headers)
            return reply({"files": [self.source]})
        if path.endswith("/source"):
            if method == "PATCH":
                self.source.update(json.loads(body))
            return reply(self.source)
        raise AssertionError(path)

    async def chunks(self, item):
        self.assertEqual(item["id"], "source")
        yield self.payload[:_CHUNK_SIZE]
        # The second source block waits for the destination to accept the first one.
        await asyncio.wait_for(self.can_read.wait(), timeout=2)
        yield self.payload[_CHUNK_SIZE:]

    async def graph(self, method, url, headers, body):
        path = unquote(urlsplit(url).path)
        self.calls.append(path)
        root = {"id": "root-m", "name": "Root", "folder": {}}
        parent = {"id": "target", "name": "target", "folder": {}}
        if path.endswith("/root"):
            return reply(root)
        if path.endswith("/root:/target"):
            return reply(parent)
        if path.endswith("root-m/children"):
            return reply({"value": [parent]})
        if method == "PATCH":
            item = next(item for item in self.saved.values() if path.endswith("/" + item["id"]))
            if self.reject_timestamp:
                return reply({}, 403)
            item.update(json.loads(body))
            return reply(item)
        if path.endswith("target/children"):
            if method == "POST":
                name = json.loads(body)["name"]
                item = {"id": "folder-id", "name": name, "folder": {}, "parentReference": {"id": "target"}}
                self.saved[name] = item
                return reply(item, 201)
            query = urlsplit(url).query
            if query in self.graph_pages:
                return reply(self.graph_pages[query])
            return reply({"value": list(self.saved.values())})
        if path == "/download":
            self.assertNotIn("Authorization", headers)
            self.download_requested = True

            async def download():
                yield b"abc"
                yield b"defghij"

            return Response(200, b"", stream=download())
        if path.endswith("/createUploadSession"):
            self.assertEqual(json.loads(body), {"item": {"@microsoft.graph.conflictBehavior": "fail"}})
            return reply({"uploadUrl": "https://transfer.example/session"})
        if path == "/session" and method == "DELETE":
            self.assertNotIn("Authorization", headers)
            self.canceled.set()
            return reply(None, 204)
        if path == "/session" and method == "PUT":
            self.assertNotIn("Authorization", headers)
            start = sum(map(len, self.fragments))
            self.assertEqual(headers["Content-Range"], f"bytes {start}-{start + len(body) - 1}/{len(self.payload)}")
            self.fragments.append(body)
            if not self.block_after_first:
                self.can_read.set()
            if start + len(body) != len(self.payload):
                return reply({}, 202)
            item = {"id": "saved", "name": "test.bin", "size": len(self.payload)}
            self.saved["test.bin"] = item
            return reply(item, 201)
        raise AssertionError(path)

    async def request(self, method, *, expected_error=None, **params):
        response = await self.connection.rpc({"id": method, "jsonrpc": "2.0",
                                              "method": "fs." + method, "params": params})
        if expected_error is not None:
            self.assertEqual(response.get("error", {}).get("data", {}).get("kind"), expected_error, response)
            return
        self.assertNotIn("error", response)
        return response["result"]

    async def start(self, **options):
        await self.request("copy_list", folders=[{"path": "/google"}])
        before = await self.request("copy_stat", path="/google/test.bin")
        await self.request("copy_stat", path="/onedrive/target/test.bin", expected_error="FileNotFoundError")
        await self.request("copy_start", transfer_id="id", source="/google/test.bin",
                           target="/onedrive/target/test.bin", before=before, create_only=True, **options)

    async def wait(self, state):
        async def poll():
            while True:
                result = await self.request("copy_poll", transfer_id="id")
                self.assertNotEqual(result["state"], "failed", result)
                if result["state"] == state:
                    return result
        return await asyncio.wait_for(poll(), timeout=3)

    async def test_streams_and_holds_final_fragment_until_commit(self):
        await self.start(created_at=CREATED)
        self.assertTrue(self.connection.busy)
        staged = await self.wait("ready")
        receipt = staged["ready"]
        self.assertEqual(receipt["size"], len(self.payload))
        hashes = b"".join(sha256(self.payload[i:i + CHUNK_SIZE]).digest()
                          for i in range(0, len(self.payload), CHUNK_SIZE))
        self.assertEqual(receipt["fingerprint"], base64.b64encode(sha256(hashes).digest()).decode())
        self.assertFalse(self.saved)
        block = 10 * 1024 * 1024
        self.assertEqual([len(fragment) for fragment in self.fragments], [block, block])
        self.assertEqual(staged["bytes"], len(self.payload))
        self.assertEqual(staged["uploaded"], 2 * block)
        self.assertEqual(b"".join(self.fragments), self.payload[:2 * block])
        await self.request("copy_commit", transfer_id="id")
        self.assertEqual((await self.wait("done"))["uploaded"], len(self.payload))
        self.assertEqual(self.saved["test.bin"]["fileSystemInfo"], {"createdDateTime": CREATED})
        self.assertEqual(b"".join(self.fragments), self.payload)
        self.assertEqual(self.calls.count("/drive/v3/files"), 1)
        self.assertEqual(self.calls.count("/v1.0/me/drive/items/target/children"), 1)
        await self.request("copy_close", transfer_id="id")
        self.assertFalse(self.connection.busy)
        self.assertFalse(self.canceled.is_set())

    async def test_onedrive_streaming_continues_above_the_staging_limit(self):
        self.connection.server = Server(self.connection.export, "test", max_transfer_bytes=_CHUNK_SIZE)
        self.reject_timestamp = True
        await self.start(created_at=CREATED)
        receipt = (await self.wait("ready"))["ready"]
        self.assertEqual(receipt["size"], len(self.payload))
        self.assertFalse(self.saved)
        await self.request("copy_commit", transfer_id="id")
        self.assertEqual((await self.wait("done"))["uploaded"], len(self.payload))
        self.assertNotIn("fileSystemInfo", self.saved["test.bin"])
        self.assertEqual(b"".join(self.fragments), self.payload)
        await self.request("copy_close", transfer_id="id")

    async def test_folder_without_an_inventory_timestamp_uses_the_current_time(self):
        begin = datetime.now(timezone.utc)
        await self.request("copy_mkdir", path="/onedrive/target/folder")
        timestamp = self.saved["folder"]["fileSystemInfo"]["createdDateTime"]
        self.assertLessEqual(begin, datetime.fromisoformat(timestamp))
        self.assertLessEqual(datetime.fromisoformat(timestamp), datetime.now(timezone.utc))
        metadata = await self.request("copy_stat", path="/onedrive/target/folder")
        self.assertEqual(metadata["created_at"], timestamp)

    async def test_copy_inventory_reads_google_creation_time(self):
        entries = await self.request("copy_list", folders=[{"path": "/google"}])
        self.assertEqual(entries[0][0]["created_at"], CREATED)
        self.assertEqual(entries[0][0]["drive_id"], "source")

    async def test_copy_reuses_new_target_folder_and_reads_source_by_saved_id(self):
        entries = await self.request("copy_list", folders=[{"path": "/google"}])
        before = entries[0][0]
        await self.request("copy_end")  # Resume with an empty connection cache.
        self.calls.clear()
        await self.request("copy_mkdir", path="/onedrive/target/folder", optimistic=True)
        await self.request("copy_start", transfer_id="id", source="/google/test.bin",
                           target="/onedrive/target/folder/test.bin", before=before,
                           entry_ids=[before["drive_id"]], create_only=True, optimistic=True)
        await self.wait("ready")
        await self.request("copy_commit", transfer_id="id")
        await self.wait("done")
        self.assertEqual(self.calls.count("/v1.0/me/drive/root:/target"), 1)
        self.assertIn("/v1.0/me/drive/items/folder-id:/test.bin:/createUploadSession", self.calls)
        self.assertEqual([path for path in self.calls if path.endswith("/children")],
                         ["/v1.0/me/drive/items/target/children"])  # Folder creation.
        self.assertNotIn("/drive/v3/files", self.calls)
        self.assertEqual(b"".join(self.fragments), self.payload)
        await self.request("copy_close", transfer_id="id")

    async def test_copy_saved_id_requires_the_inventoried_parent_and_revision(self):
        (entries,) = await self.request("copy_list", folders=[{"path": "/google"}])
        before = entries[0]
        await self.request("copy_end")
        for changes, diagnostic in [({"parents": ["elsewhere"]}, "posizione"),
                                    ({"parents": ["root-g"], "version": "2"}, "revisione")]:
            with self.subTest(changes=changes):
                self.source.update(changes)
                await self.request("copy_start", transfer_id="id", source="/google/test.bin",
                                   target="/onedrive/target/test.bin", before=before,
                                   entry_ids=[before["drive_id"]], create_only=True, optimistic=True)
                result = await self.request("copy_poll", transfer_id="id")
                self.assertEqual(result["state"], "failed")
                self.assertEqual(result["error"]["kind"], "ConflictError")
                self.assertEqual(result["error"]["operation"], "source_metadata")
                self.assertIn(diagnostic, result["error"]["message"])
                self.assertFalse(self.fragments)
                await self.request("copy_close", transfer_id="id")

    async def test_creation_time_write_respects_permissions_and_uses_google_metadata(self):
        new_timestamp = "2021-08-06T09:10:11Z"
        self.assertFalse(await self.request("set_created_at", path="/google/test.bin", created_at=new_timestamp))
        self.assertEqual(self.source["createdTime"], CREATED)
        self.service.mount("/google-write", "google")
        self.assertTrue(await self.request("set_created_at", path="/google-write/test.bin", created_at=new_timestamp))
        self.assertEqual(self.source["createdTime"], new_timestamp)

    async def test_whole_file_staging_still_checks_the_configured_limit(self):
        self.connection.server = Server(self.connection.export, "test", max_transfer_bytes=_CHUNK_SIZE)
        before = await self.request("copy_stat", path="/google/test.bin")
        # Replacing an existing destination uses a whole-file staging path.
        await self.request("copy_start", transfer_id="id", source="/google/test.bin",
                           target="/onedrive/target/test.bin", before=before)
        result = await self.request("copy_poll", transfer_id="id")
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["error"], {
            "kind": "TransferLimitError", "operation": "prepare_transfer",
            "message": f"Copy exceeds the staging limit of {_CHUNK_SIZE} bytes (source: {len(self.payload)} bytes)",
        })
        self.assertFalse(any(path.endswith("/createUploadSession") for path in self.calls))
        await self.request("copy_close", transfer_id="id")

    async def test_onedrive_recovery_reads_committed_file_in_chunks(self):
        self.connection.server = Server(self.connection.export, "test", chunk_size=4, max_transfer_bytes=6)
        self.saved["test.bin"] = {"id": "saved", "name": "test.bin", "size": 10,
                                  "@microsoft.graph.downloadUrl": "https://transfer.example/download"}
        transfer = await self.request("open_read", path="/onedrive/target/test.bin")
        self.assertFalse(self.download_requested)
        transfer_id = transfer["transfer_id"]
        for offset, expected in ((0, b"abcd"), (4, b"efgh"), (8, b"ij"), (10, b"")):
            result = await self.request("read_chunk", transfer_id=transfer_id, offset=offset)
            self.assertEqual(base64.b64decode(result["data_b64"]), expected)
            self.assertEqual(result["eof"], not expected)
        self.assertTrue(self.download_requested)
        await self.request("close_transfer", transfer_id=transfer_id)

    async def test_cancel_staged_upload_while_source_waits(self):
        self.block_after_first = True
        await self.start()
        self.assertEqual((await self.request("copy_poll", transfer_id="id"))["state"], "preparing")
        self.assertEqual(len(self.fragments), 1)
        await self.request("copy_close", transfer_id="id")
        self.assertTrue(self.canceled.is_set())
        self.assertFalse(self.saved)
        self.assertFalse(self.connection.busy)

    async def test_copy_cannot_write_from_a_read_only_export(self):
        self.service.create_export("reader", read_only=True)
        self.connection = self.service.connect("reader")
        before = {"kind": "file", "size": len(self.payload)}
        await self.request("copy_start", transfer_id="id", source="/google/test.bin",
                           target="/onedrive/target/test.bin", before=before,
                           create_only=True, expected_error="PermissionError")
        self.assertFalse(self.fragments)

    async def test_onedrive_parent_listing_deduplicates_an_item_across_pages(self):
        prefix = "https://graph.microsoft.com/v1.0/me/drive/items/target/children"
        item = {"id": "same-item", "name": "test.bin", "size": 6}
        self.graph_pages = {
            "": {"value": [item], "@odata.nextLink": prefix + "?page=2"},
            "page=2": {"value": [item], "@odata.nextLink": prefix + "?page=3"},
            "page=3": {"value": [item]},
        }
        entry = await self.request("copy_stat", path="/onedrive/target/test.bin")
        self.assertEqual(entry["size"], 6)
        self.assertEqual(self.calls.count("/v1.0/me/drive/items/target/children"), 3)

    async def test_onedrive_reports_ambiguity_and_malformed_pages_after_http_200(self):
        prefix = "https://graph.microsoft.com/v1.0/me/drive/items/target/children"
        self.graph_pages = {
            "": {"value": [{"id": "id-one", "name": "test.bin"}], "@odata.nextLink": prefix + "?page=2"},
            "page=2": {"value": [{"id": "id-two", "name": "test.bin"}]},
        }
        async def target_error():
            response = await self.connection.rpc({"id": "stat", "jsonrpc": "2.0", "method": "fs.copy_stat",
                                                  "params": {"path": "/onedrive/target/test.bin"}})
            return response["error"]

        error = await target_error()
        self.assertEqual(error["data"]["kind"], "AmbiguousPathError")
        self.assertEqual(error["message"], "More than one Drive item has the same name")
        await self.request("copy_end")

        self.graph_pages["page=2"] = {"value": None}
        error = await target_error()
        self.assertEqual(error["data"]["kind"], "DriveResponseError")
        self.assertIn("HTTP 200", error["message"])

    async def test_provider_throttling_reduces_the_next_batch(self):
        self.assertEqual(await self.request("copy_limit"), 3)
        self.rate_limited = True
        response = await self.connection.rpc({"id": "list", "jsonrpc": "2.0", "method": "fs.copy_list",
                                              "params": {"folders": [{"path": "/google"}]}})
        self.assertIn("error", response)
        self.assertEqual(await self.request("copy_limit"), 1)

    async def test_retry_after_holds_new_requests_to_the_throttled_provider(self):
        now = 0
        sleeps = []

        async def sleep(delay):
            nonlocal now
            sleeps.append(delay)
            now += delay

        self.rate_limited = True
        self.rate_limit_headers = {"Retry-After": "45"}
        folders = [{"path": "/google"}]
        with patch("pacfs.rpc.copy.monotonic", side_effect=lambda: now):
            response = await self.connection.rpc({"id": "list", "jsonrpc": "2.0", "method": "fs.copy_list",
                                                  "params": {"folders": folders}})
            self.assertIn("error", response)
            now = 31
            self.assertEqual(await self.request("copy_limit"), 1)
            self.rate_limited = False
            with patch("pacfs.rpc.copy.asyncio.sleep", side_effect=sleep):
                await self.request("copy_list", folders=folders)
            self.assertEqual(sleeps, [14])
            self.assertEqual(await self.request("copy_limit"), 3)
