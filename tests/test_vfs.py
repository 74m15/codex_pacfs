import asyncio
import tempfile
import unittest
from base64 import b64decode
from pathlib import Path
from urllib.parse import urlsplit

from pacfs import MountError, VFS
from pacfs.backends import ConflictError
from pacfs.backends.drive import DriveBackend, DriveExportError
from pacfs.backends.local import LocalBackend
from pacfs.drive import FOLDER_MIME_TYPE, GoogleDrive, OneDrive, Response
from pacfs.drive._navigation import AmbiguousPathError
from pacfs.rpc import RemoteBackend, Server
from pacfs.service import Connection, Export
from pacfs.workspace import Workspace
from test_clients import ScriptedTransport, params, reply


class VFSTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def backend(self, name):
        root = self.root / name
        root.mkdir()
        return LocalBackend(root)

    async def test_nested_mount_boundaries_and_copy(self):
        source, target, hidden = map(self.backend, ("source", "target", "nested"))
        await source.mkdir("/sub")
        await source.write("/sub/file", b"origin content")
        await source.mkdir("/sub/shadow")
        await source.write("/sub/shadow/hidden", b"hidden content")
        await hidden.write("/foreign", b"nested mount")
        fs = VFS()
        fs.mount("/one", source, root="/sub")
        fs.mount("/one/shadow", hidden, read_only=True)
        fs.mount("/two", target)
        self.assertEqual(await fs.read("/one/shadow/foreign"), b"nested mount")
        self.assertEqual([name async for name, _ in fs.walk("/one")], ["/one/file"])
        with self.assertRaises(FileNotFoundError):
            await fs.read("/one/shadow/hidden")
        with self.assertRaises(PermissionError):
            await fs.write("/one/shadow/new", b"blocked")
        with self.assertRaises(MountError):
            await fs.remove("/one")
        await fs.copy_tree("/one", "/two/tree")
        self.assertEqual(await fs.read("/two/tree/file"), b"origin content")
        with self.assertRaises(FileNotFoundError):
            await fs.stat("/two/tree/shadow")

    async def test_mount_accepts_drive_clients_directly(self):
        providers = (
            (GoogleDrive, "/google", {"mimeType": FOLDER_MIME_TYPE}, "files", "/drive/v3/files/root"),
            (OneDrive, "/onedrive", {"folder": {}}, "value", "/v1.0/me/drive/root"),
        )
        for client, path, directory, children, root_url in providers:
            with self.subTest(provider=client.__name__):
                root = {"id": "my-root", "name": "Root", **directory}
                page = {children: [{"id": "first", "name": "file.txt", "size": 3}]}
                transport = ScriptedTransport(reply(root), reply(page), reply(root))
                fs = VFS()
                fs.mount(path, client(lambda _: "token", transport=transport))
                self.assertEqual(transport.calls, [])
                self.assertEqual(await fs.list(path), [
                    {"name": "file.txt", "kind": "file", "size": 3, "version": None},
                ])
                self.assertEqual((await fs.stat(path))["kind"], "directory")
                self.assertIn(root_url, transport.calls[0][1])

    async def test_invalid_backend_is_rejected_without_registering_the_mount(self):
        fs = VFS()
        with self.assertRaisesRegex(TypeError, r"missing backend methods: stat, list, read"):
            fs.mount("/invalid", object())
        self.assertEqual(await fs.list("/"), [])

    async def test_rpc_backend_accepts_the_vfs_operations(self):
        fs = VFS()
        local = self.backend("rpc")
        fs.mount("/remote", RemoteBackend.from_server(Server(local, "owner")))
        await fs.mkdir("/remote/a")
        self.assertEqual(await fs.list("/remote/a"), [])
        created = await fs.write("/remote/a/file", b"first", create_only=True)
        await fs.write("/remote/a/file", b"second", version=created["version"])
        await fs.rename("/remote/a/file", "/remote/a/renamed")
        self.assertEqual((await fs.stat("/remote/a/renamed"))["name"], "renamed")
        self.assertEqual(await fs.read("/remote/a/renamed"), b"second")
        await fs.remove("/remote/a/renamed")
        await fs.remove("/remote/a")
        self.assertEqual(await fs.list("/remote"), [])

    async def test_drive_subtree_mounts_resolve_relative_to_selected_ids(self):
        google_root = {"id": "google-folder", "name": "Shared", "mimeType": FOLDER_MIME_TYPE}
        document = {"id": "doc", "name": "one/two.txt", "mimeType": "text/plain", "size": "3"}
        google = ScriptedTransport(reply(google_root), reply({"files": [document]}),
                                   Response(200, b"abc"))
        one_root = {"id": "one-folder", "name": "Shared", "folder": {}}
        one = ScriptedTransport(reply(one_root), reply({"value": []}),
                                reply({"id": "new", "name": "file.txt", "size": 3}))
        fs = VFS()
        fs.mount("/google", DriveBackend(GoogleDrive(lambda _: "token", transport=google), "google-folder"))
        fs.mount("/microsoft", DriveBackend(OneDrive(lambda _: "token", transport=one), "one-folder"))
        self.assertEqual(await fs.read("/google/one%2Ftwo.txt"), b"abc")
        self.assertIn("'google-folder' in parents", params(google.calls[1])["q"][0])
        self.assertEqual((await fs.write("/microsoft/file.txt", b"xyz"))["size"], 3)
        self.assertIn("/items/one-folder:/file.txt:/content", one.calls[-1][1])

    async def test_drive_entry_identifiers_disambiguate_chunked_reads_inside_an_export(self):
        root = {"id": "root-id", "name": "Drive", "mimeType": FOLDER_MIME_TYPE}
        albums = [{"id": name, "name": "Album", "mimeType": FOLDER_MIME_TYPE}
                  for name in ("first", "second")]
        files = {"first": [{"id": "red", "name": "photo.bin", "size": 3}],
                 "second": [{"id": "blu", "name": "photo.bin", "size": 3}],
                 "root-id": albums}

        async def google(method, url, headers, body):
            route = urlsplit(url).path.rsplit("/", 1)[-1]
            if route == "root":
                return reply(root)
            if route == "files":
                query = params((method, url))["q"][0]
                parent = query.split("'")[1]
                return reply({"files": files[parent]})
            return Response(200, route.encode())

        fs = VFS()
        fs.mount("/google", GoogleDrive(lambda _: "token", transport=google))
        with self.assertRaises(AmbiguousPathError):
            await fs.stat("/google/Album")

        connection = Connection(Export(fs, "/google", read_only=True))
        self.addAsyncCleanup(connection.close)
        remote = RemoteBackend(connection.rpc)
        self.assertEqual([item["entry_id"] for item in await remote.list("/")], ["first", "second"])
        entries = await remote._call("list", path="/Album", entry_ids=["second"])
        self.assertEqual(entries[0]["entry_id"], "blu")
        path = "/Album/photo.bin"
        selected = {"path": path, "entry_ids": ["second", "blu"]}
        self.assertEqual((await remote._call("stat", **selected))["size"], 3)
        transfer = await remote._call("open_read", **selected)
        result = await remote._call("read_chunk", transfer_id=transfer["transfer_id"], offset=0)
        self.assertEqual(b64decode(result["data_b64"]), b"blu")
        with self.assertRaises(FileNotFoundError):
            await remote._call("stat", path=path, entry_ids=["first", "blu"])
        with self.assertRaises(PermissionError):
            await remote._call("stat", path="/", entry_ids=["second"])

    async def test_google_workspace_export_passes_mime_and_safe_error_through_chunked_rpc(self):
        root = reply({"id": "root-id", "name": "Drive", "mimeType": FOLDER_MIME_TYPE})
        native = "application/vnd.google-apps.document"
        listing = reply({"files": [{"id": "doc-id", "name": "Report", "mimeType": native}]})
        transport = ScriptedTransport(root, listing, root, listing, Response(200, b"office"),
                                      root, listing, reply({"error": {"message": "provider details",
                                          "errors": [{"reason": "exportSizeLimitExceeded"}]}}, 403))
        fs = VFS()
        fs.mount("/google", GoogleDrive(lambda _: "token", transport=transport))
        connection = Connection(Export(fs, "/google", read_only=True))
        self.addAsyncCleanup(connection.close)
        remote = RemoteBackend(connection.rpc)
        self.assertEqual((await remote.list("/"))[0]["mime_type"], native)
        mime_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

        async def export():
            transfer = await remote._call("open_read", path="/Report", export_mime_type=mime_type)
            return await remote._call("read_chunk", transfer_id=transfer["transfer_id"], offset=0)

        result = await export()
        self.assertEqual(b64decode(result["data_b64"]), b"office")
        with self.assertRaisesRegex(DriveExportError, r"^HTTP 403 \(exportSizeLimitExceeded\)$"):
            await export()
        for request in (transport.calls[4], transport.calls[7]):
            self.assertTrue(urlsplit(request[1]).path.endswith("/doc-id/export"))
            self.assertEqual(params(request), {"mimeType": [mime_type]})

    async def test_local_reads_external_changes_and_rejects_symlink(self):
        local = self.backend("local")
        path = local.root / "file"
        path.write_bytes(b"first")
        entry = await local.stat("/file")
        path.write_bytes(b"second")
        self.assertEqual(await local.read("/file"), b"second")
        with self.assertRaises(ConflictError):
            await local.write("/file", b"stale edit", version=entry["version"])
        outside = self.root / "outside"
        outside.write_bytes(b"external")
        (local.root / "link").symlink_to(outside)
        with self.assertRaises(PermissionError):
            await local.read("/link")

    async def test_workspace_publishes_edits_without_overwriting_external_changes(self):
        local = self.backend("local")
        await local.write("/file", b"original")
        stage = self.backend("stage")
        fs = VFS()
        fs.mount("/local", local)
        workspace = await Workspace.checkout(fs, "/local", stage.root)
        (stage.root / "file").write_bytes(b"edited using ordinary Python")
        self.assertEqual(await workspace.publish(), ["/local/file"])
        await local.write("/file", b"external edit")
        (stage.root / "file").write_bytes(b"stale edit")
        with self.assertRaises(ConflictError):
            await workspace.publish()
        self.assertEqual(await local.read("/file"), b"external edit")

    async def test_known_mount_cycle_and_forwarded_cycle(self):
        first, second = VFS(), VFS()
        a, b = Server(first, "first"), Server(second, "second")
        first.mount("/remote", RemoteBackend.from_server(b))
        with self.assertRaises(MountError):
            second.mount("/remote", RemoteBackend.from_server(a))
        # This connection is opaque at mount time, as an actual remote channel would be.
        second.mount("/remote", RemoteBackend(a.dispatch))
        with self.assertRaises(MountError):
            await RemoteBackend(a.dispatch).read("/remote/remote/file")

    async def test_idempotent_write_replay_after_response_is_lost(self):
        local = self.backend("local")
        server = Server(local, "owner")

        async def drop_response(request):
            await server.dispatch(request)
            raise ConnectionError("Response lost")

        with self.assertRaises(ConnectionError):
            await RemoteBackend(drop_response).write("/file", b"one", create_only=True,
                                                     mutation_id="unique-write")
        client = RemoteBackend(server.dispatch)
        await client.write("/file", b"one", create_only=True, mutation_id="unique-write")
        with self.assertRaises(ConflictError):
            await client.write("/file", b"two", create_only=True, mutation_id="unique-write")
        self.assertEqual(await client.read("/file"), b"one")

    async def test_lightweight_client_uses_same_protocol(self):
        from pacfs.rpc.micropython import Client

        server = Server(self.backend("micro"), "owner")
        client = Client(server.dispatch)
        await client.write("/file", b"\x00\xff", create_only=True)
        self.assertEqual(await client.read("/file"), b"\x00\xff")
        self.assertEqual((await client.call("list", path="/"))[0]["name"], "file")

    async def test_conditional_writes_conflict_across_two_clients(self):
        local = self.backend("local")
        server = Server(local, "owner")
        one, two = RemoteBackend(server.dispatch), RemoteBackend(server.dispatch)
        entry = await one.write("/file", b"original")
        results = await asyncio.gather(
            one.write("/file", b"one", version=entry["version"]),
            two.write("/file", b"two", version=entry["version"]),
            return_exceptions=True,
        )
        self.assertEqual(sum(isinstance(result, ConflictError) for result in results), 1)
