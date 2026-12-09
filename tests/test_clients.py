import json
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from pacfs.drive import DriveError, FOLDER_MIME_TYPE, GoogleDrive, OneDrive, Response
from examples.transfer_my_drive import transfer


def reply(payload, status=200, headers=None):
    return Response(status, json.dumps(payload).encode(), headers or {})


class ScriptedTransport:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.calls = []

    async def __call__(self, method, url, headers, body):
        self.calls.append((method, url, headers, body))
        return next(self.responses)


class ClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_google_content_and_metadata(self):
        transport = ScriptedTransport(
            reply({"id": "folder"}), reply({"id": "file"}), Response(200, b"\x00\xff"),
            reply({"id": "file", "parents": ["folder"]}), reply({"id": "root-id"}),
            reply({"id": "file", "parents": ["root-id"]}),
            reply({"id": "file", "name": "updated"}), Response(204, b""),
        )
        client = GoogleDrive(lambda _: "token", transport=transport)
        self.assertEqual((await client.create_folder("dir"))["id"], "folder")
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source"
            source.write_bytes(b"\x00\xff")
            await client.create_file("file", source, "folder")
            dest = Path(tmp) / "output"
            await client.read_file("file", dest)
            self.assertEqual(dest.read_bytes(), source.read_bytes())
        await client.move("file", "root")
        await client.update_metadata("file", {"name": "updated"})
        await client.delete_file("file")
        self.assertEqual(json.loads(transport.calls[0][3])["mimeType"], FOLDER_MIME_TYPE)
        self.assertIn(b"\r\n\r\n\x00\xff\r\n", transport.calls[1][3])
        move = params(transport.calls[5])
        self.assertEqual(move["addParents"], ["root-id"])
        self.assertEqual(move["removeParents"], ["folder"])
        self.assertEqual(json.loads(transport.calls[6][3]), {"name": "updated"})
        self.assertEqual(transport.calls[7][0], "DELETE")

    async def test_google_search_and_resumable_upload(self):
        upload_url = "https://www.googleapis.com/upload/drive/v3/files?upload_id=session"
        transport = ScriptedTransport(
            reply({"nextPageToken": "next", "files": []}),
            reply({"files": [{"id": "hit"}]}),
            Response(200, b"", {"location": upload_url}), reply({"id": "large"}),
        )
        client = GoogleDrive(lambda _: "token", transport=transport)
        matches = [item async for item in client.search("a'b\\c", parent_id="root")]
        self.assertEqual(matches, [{"id": "hit"}])
        self.assertIn(r"'a\'b\\c'", params(transport.calls[0])["q"][0])
        self.assertEqual(params(transport.calls[1])["pageToken"], ["next"])
        data = b"x" * (5 * 1024 * 1024 + 1)
        await client.create_file("large.bin", BytesIO(data))
        self.assertEqual(params(transport.calls[2])["uploadType"], ["resumable"])
        self.assertEqual(transport.calls[3][1], upload_url)
        self.assertEqual(transport.calls[3][2]["Content-Range"], f"bytes 0-{len(data)-1}/{len(data)}")

    async def test_onedrive_content_metadata_and_search(self):
        download = "https://download.example/content?signature=temporary"
        next_page = "https://graph.microsoft.com/v1.0/me/drive/root/search?cursor=42"
        transport = ScriptedTransport(
            reply({"id": "folder"}), reply({"id": "file"}),
            reply({"@microsoft.graph.downloadUrl": download}), Response(200, b"012"),
            reply({"id": "root-id"}), reply({"id": "file"}),
            reply({"id": "file", "name": "updated"}),
            reply({"value": [], "@odata.nextLink": next_page}),
            reply({"value": [{"id": "file"}]}), Response(204, b""),
        )
        client = OneDrive(lambda _: "token", transport=transport)
        await client.create_folder("folder")
        stream = BytesIO(b"skip012")
        stream.seek(4)
        await client.create_file("a #.bin", stream, "folder", conflict_behavior="rename")
        self.assertEqual(await client.read_file("file"), b"012")
        await client.move("file", "root")
        await client.update_metadata("file", {"name": "updated"})
        self.assertEqual([item async for item in client.search("a'b")], [{"id": "file"}])
        await client.delete_file("file")
        self.assertIn("/items/folder:/a%20%23.bin:/content", transport.calls[1][1])
        self.assertEqual(transport.calls[1][3], b"012")
        self.assertEqual(params(transport.calls[1])["@microsoft.graph.conflictBehavior"], ["rename"])
        self.assertEqual(transport.calls[3], ("GET", download, {}, None))
        self.assertEqual(json.loads(transport.calls[5][3]), {"parentReference": {"id": "root-id"}})
        self.assertIn("search(q='a%27%27b')", transport.calls[7][1])
        self.assertEqual(transport.calls[8][1], next_page)

    async def test_onedrive_large_upload_and_credential_boundaries(self):
        upload = "https://upload.example/session"
        transport = ScriptedTransport(
            reply({"uploadUrl": upload}),
            reply({}, 202), reply({"id": "file"}, 201),
            reply({"value": [], "@odata.nextLink": "https://upload.example/unrelated"}),
        )
        client = OneDrive(lambda _: "token", transport=transport)
        data = b"x" * (10 * 1024 * 1024 + 1)
        self.assertEqual(await client.create_file("large", data), {"id": "file"})
        offset = 0
        for _, url, headers, chunk in transport.calls[1:]:
            self.assertEqual(url, upload)
            self.assertNotIn("Authorization", headers)
            self.assertEqual(headers["Content-Range"], f"bytes {offset}-{offset+len(chunk)-1}/{len(data)}")
            offset += len(chunk)
        self.assertEqual(offset, len(data))
        with self.assertRaisesRegex(ValueError, "Unexpected authenticated endpoint"):
            _ = [item async for item in client.list_children()]
        self.assertEqual(len(transport.calls), 4)

    async def test_google_overwrite_uses_existing_id_for_both_upload_modes(self):
        upload_url = "https://www.googleapis.com/upload/drive/v3/files/id?upload_id=session"
        transport = ScriptedTransport(
            reply({"id": "id"}), Response(200, b"", {"location": upload_url}),
            reply({"id": "id"}),
        )
        client = GoogleDrive(lambda _: "token", transport=transport)
        self.assertEqual(await client.write_file("id", BytesIO(b"abc")), {"id": "id"})
        self.assertEqual(await client.write_file("id", b"x" * (6 * 1024 * 1024)), {"id": "id"})
        for call, mode in zip(transport.calls[:2], ("media", "resumable")):
            self.assertEqual(call[0], "PATCH")
            self.assertEqual(urlsplit(call[1]).path, "/upload/drive/v3/files/id")
            self.assertEqual(params(call)["uploadType"], [mode])
        self.assertEqual(transport.calls[0][3], b"abc")
        self.assertEqual(transport.calls[2][1], upload_url)

    async def test_onedrive_overwrite_uses_existing_id_for_both_upload_modes(self):
        transport = ScriptedTransport(
            reply({"id": "id"}),
            reply({"uploadUrl": "https://upload.example/session"}),
            reply({}, 202),
            reply({"id": "id"}, 200),
        )
        client = OneDrive(lambda _: "token", transport=transport)
        self.assertEqual(await client.write_file("id", b""), {"id": "id"})
        self.assertEqual(await client.write_file("id", b"x" * (11 * 1024 * 1024)), {"id": "id"})
        self.assertEqual(urlsplit(transport.calls[0][1]).path, "/v1.0/me/drive/items/id/content")
        self.assertEqual(urlsplit(transport.calls[1][1]).path, "/v1.0/me/drive/items/id/createUploadSession")
        self.assertEqual(json.loads(transport.calls[1][3])["item"]["@microsoft.graph.conflictBehavior"],
                         "replace")

    async def test_folder_listing_search_and_delete(self):
        for provider, pages, file_meta, folder_meta in (
            (GoogleDrive, [{"files": [{"id": "child"}]}, {"files": [{"id": "folder"}]}],
             {"mimeType": "text/plain"}, {"mimeType": FOLDER_MIME_TYPE}),
            (OneDrive, [{"value": [{"id": "child"}]},
                        {"value": [{"id": "file", "file": {}}, {"id": "folder", "folder": {}}]}],
             {"file": {}}, {"folder": {}}),
        ):
            with self.subTest(provider=provider.__name__):
                transport = ScriptedTransport(
                    *(reply(page) for page in pages), reply(file_meta), reply(folder_meta),
                    Response(204, b""),
                )
                client = provider(lambda _: "token", transport=transport)
                self.assertEqual([item["id"] async for item in client.read_folder("parent")], ["child"])
                self.assertEqual([item["id"] async for item in client.search("x", item_type="folder")],
                                 ["folder"])
                with self.assertRaises(ValueError):
                    await client.delete_folder("file")
                await client.delete_folder("folder")
                self.assertEqual([call[0] for call in transport.calls], ["GET"] * 4 + ["DELETE"])

    async def test_provider_error_never_creates_download_destination(self):
        transport = ScriptedTransport(reply({"error": {"message": "invalid secret"}}, 401))
        client = GoogleDrive(lambda _: "secret", transport=transport, max_retries=0)
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp) / "output"
            with self.assertRaises(DriveError) as error:
                await client.read_file("file", destination)
            self.assertEqual(error.exception.status, 401)
            self.assertNotIn("secret", str(error.exception))
            self.assertFalse(destination.exists())

    async def test_transfer_copies_tree_exports_and_reports_unsupported_items(self):
        google = ScriptedTransport(
            reply({"files": [
                {"id": "sub", "name": "Sub", "mimeType": FOLDER_MIME_TYPE},
                {"id": "empty", "name": "Empty", "mimeType": FOLDER_MIME_TYPE},
                {"id": "doc", "name": "Doc", "mimeType": "application/vnd.google-apps.document"},
                {"id": "shortcut", "name": "Link", "mimeType": "application/vnd.google-apps.shortcut"},
            ]}),
            Response(200, b"export"), reply({"files": []}),
            reply({"files": [{"id": "bin", "name": "a:b", "mimeType": "application/octet-stream"}]}),
            Response(200, b"binary"),
        )
        one = ScriptedTransport(
            reply({"value": [{"id": "google", "name": "Google", "folder": {}}]}),
            reply({"id": "sub-target"}), reply({"id": "empty-target"}),
            reply({"name": "Doc.docx"}), reply({"name": "a_b"}),
        )
        messages = []
        failures = await transfer(GoogleDrive(lambda _: "g", transport=google), OneDrive(lambda _: "o", transport=one),
                                  report=messages.append)
        self.assertEqual(failures, 1)
        self.assertTrue(any("Link" in message for message in messages))
        self.assertIn("/files/doc/export", google.calls[1][1])
        self.assertEqual(one.calls[3][3], b"export")
        self.assertIn("/items/sub-target:/a_b:/content", one.calls[4][1])
        self.assertEqual(one.calls[4][3], b"binary")


def params(call):
    return parse_qs(urlsplit(call[1]).query)
