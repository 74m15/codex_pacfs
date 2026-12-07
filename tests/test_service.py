import asyncio
import errno
import tempfile
import unittest
from base64 import b64decode, b64encode
from pathlib import Path

from pacfs.backends import ConflictError
from pacfs.backends.local import LocalBackend
from pacfs.rpc import RemoteBackend
from pacfs.service import VFSService


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "shared").mkdir()
        (self.root / "secret").write_bytes(b"outside export")
        self.vfs = VFSService()
        self.vfs.register_backend("local", LocalBackend(self.root))
        self.vfs.mount("/work", "local")
        self.vfs.create_export("share", root="/work/shared")

    async def open(self, connection, path, mode):
        return (await connection.operation("open_file", {"path": path, "mode": mode}))["handle"]

    async def read(self, connection, handle, offset, length):
        reply = await connection.operation("read_at", {"handle": handle, "offset": offset, "length": length})
        return b64decode(reply["data_b64"])

    async def write(self, connection, handle, data, offset=0):
        return await connection.operation("write_at", {
            "handle": handle, "offset": offset, "data_b64": b64encode(data).decode(),
        })

    async def test_export_scope_revocation_and_read_only(self):
        self.vfs.create_export("ro", root="/work/shared", read_only=True)
        read_only = self.vfs.connect("ro")
        remote = RemoteBackend(read_only.rpc)
        self.assertEqual(await remote.list("/"), [])
        with self.assertRaises((ValueError, PermissionError)):
            await remote.read("/../secret")
        with self.assertRaises(PermissionError):
            await remote.write("/file", b"no")
        with self.assertRaises(PermissionError):
            await self.open(read_only, "/file", "w")
        await self.vfs.revoke("ro")
        with self.assertRaises(PermissionError):
            await read_only.operation("stat", {"path": "/"})
        self.assertNotIn("ro", self.vfs.status()["exports"])

    async def test_batched_listing_is_concurrent_ordered_and_bound_to_the_export(self):
        reached_limit = asyncio.Event()
        release = asyncio.Event()
        started = []
        backend = LocalBackend(self.root)

        async def list_folder(path):
            started.append(path)
            if len(started) == 15:
                reached_limit.set()
            await release.wait()
            return [{"name": path}]

        backend.list = list_folder
        self.vfs.register_backend("batch", backend)
        self.vfs.mount("/batch", "batch")
        self.vfs.create_export("batch", root="/batch/shared", read_only=True)
        connection = self.vfs.connect("batch")
        remote = RemoteBackend(connection.rpc)
        folders = [{"path": f"/folder-{index}"} for index in range(15)]
        task = asyncio.create_task(remote._call("list_many", folders=folders))
        try:
            await asyncio.wait_for(reached_limit.wait(), timeout=2)
            self.assertTrue(connection.busy)
            self.assertFalse(task.done())
        finally:
            release.set()
            result = await task
        self.assertEqual(result, [[{"name": "/shared" + item["path"]}] for item in folders])
        with self.assertRaises(ValueError):
            await remote._call("list_many", folders=folders + [{"path": "/excess"}])
        with self.assertRaises(ValueError):
            await remote._call("list_many", folders=[{"path": "/../secret"}])
        self.assertEqual(len(started), 15)

    async def test_seek_staging_close_retry_and_affected_mount_busy(self):
        file = self.root / "shared" / "data"
        file.write_bytes(b"existing")
        connection = self.vfs.connect("share")
        reader = await self.open(connection, "/data", "rb")
        self.assertEqual(await self.read(connection, reader, 3, 3), b"sti")
        with self.assertRaises(OSError) as caught:
            self.vfs.unmount("/work")
        self.assertEqual(caught.exception.errno, errno.EBUSY)
        await connection.operation("close_file", {"handle": reader})

        writer = await self.open(connection, "/data", "w+")
        await self.write(connection, writer, b"new")
        self.assertEqual(await self.read(connection, writer, 1, 2), b"ew")
        self.assertEqual(file.read_bytes(), b"existing")
        await connection.operation("close_file", {"handle": writer})
        await connection.operation("close_file", {"handle": writer})
        self.assertEqual(file.read_bytes(), b"new")
        self.vfs.unmount("/work")

    async def test_version_conflict_and_revoke_discard_staged_changes(self):
        file = self.root / "shared" / "data"
        file.write_bytes(b"existing")
        owner, other = self.vfs.connect("share"), self.vfs.connect("share")
        key = await self.open(owner, "/data", "wb")
        await self.write(owner, key, b"staged")
        with self.assertRaises(OSError) as caught:
            await self.write(other, key, b"not your handle")
        self.assertEqual(caught.exception.errno, errno.EBADF)
        await RemoteBackend(other.rpc).write("/data", b"updated elsewhere")
        with self.assertRaises(ConflictError):
            await owner.operation("close_file", {"handle": key})
        await self.vfs.revoke("share")
        self.assertEqual(file.read_bytes(), b"updated elsewhere")
        self.assertFalse(owner.files)

    async def test_stop_disposes_files_and_pending_rpc_transfers(self):
        connected = self.vfs.connect("share")
        await self.open(connected, "/preview", "w")
        remote = RemoteBackend(connected.rpc)
        await remote._call("open_write", path="/unfinished")
        status = self.vfs.status()["exports"]["share"]
        self.assertEqual((status["open_files"], status["active_transfers"]), (1, 1))
        await self.vfs.stop()
        self.assertEqual(self.vfs.status()["state"], "stopped")
        self.assertFalse(connected.files)
        self.assertFalse(connected.server.active_transfers)
        self.assertEqual(list((self.root / "shared").iterdir()), [])
