from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from examples.desktop import vfs_speed
from pacfs.backends.local import LocalBackend
from pacfs.rpc import RemoteBackend, Server


class PyTermSpeedTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.roots = tuple(self.root / root for root in ("work", "documenti"))
        for root in self.roots:
            root.mkdir()
            (root / "keep.txt").write_text("preserve", encoding="utf-8")
        mounted = patch.object(vfs_speed, "PROJECTION_ROOT", self.root)
        mounted.start()
        self.addCleanup(mounted.stop)

    def assert_clean(self):
        for root in self.roots:
            kept = root / "keep.txt"
            self.assertEqual(list(root.iterdir()), [kept])
            self.assertEqual(kept.read_text(encoding="utf-8"), "preserve")

    def test_default_runs_twenty_trials_per_branch(self):
        samples = tuple((name, 128, label) for name, size, label in vfs_speed.SAMPLES)
        backend = RemoteBackend.from_server(Server(LocalBackend(self.root), "speed-test"))
        with patch.object(vfs_speed, "SAMPLES", samples), patch.object(
            vfs_speed, "write_sample", wraps=vfs_speed.write_sample
        ) as writes, patch.object(vfs_speed, "direct_backend", return_value=backend), patch.object(
            vfs_speed, "ProjectionBackend", side_effect=AssertionError("Projection must not be used")
        ), redirect_stdout(StringIO()) as output:
            self.assertEqual(vfs_speed.main([]), 0)
        self.assertEqual(writes.call_count, 20 * 2 * len(samples))
        self.assertEqual(output.getvalue().count("100.00%"), 3)
        self.assertIn("VFS Speed · API VFS", output.getvalue())
        self.assertIn("Completato · cartelle del test rimosse.", output.getvalue())
        self.assertNotIn(vfs_speed.CSI, output.getvalue())
        self.assert_clean()

    def test_interruption_removes_partially_written_file(self):
        async def interrupt(backend, path, size, progress):
            backend.path(path).write_bytes(b"partial")
            raise KeyboardInterrupt

        with patch.object(vfs_speed, "write_sample", side_effect=interrupt), redirect_stdout(
            StringIO()
        ) as output:
            self.assertEqual(vfs_speed.main(["--mode", "projection", "-n", "1"]), 130)
        self.assertIn("VFS Speed · Proiezione /virtual", output.getvalue())
        self.assertIn("Interrotto · cartelle del test rimosse.", output.getvalue())
        self.assert_clean()

    def test_failed_delete_is_retried_during_cleanup(self):
        unlink = Path.unlink
        failed_once = False

        def fail_first(path, *args, **kwargs):
            nonlocal failed_once
            if path.name == "piccolo.bin" and not failed_once:
                failed_once = True
                raise OSError("Temporary error")
            return unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", fail_first), redirect_stdout(StringIO()), redirect_stderr(
            StringIO()
        ) as errors:
            self.assertEqual(vfs_speed.main(["--mode", "projection", "--iterations", "1"]), 1)
        self.assertTrue(failed_once)
        self.assertIn("Temporary error", errors.getvalue())
        self.assert_clean()

    def test_vt100_colors_survive_clipping_and_reset_on_exit(self):
        branches = [vfs_speed.Branch(root, 1) for root in vfs_speed.ROOTS]
        with redirect_stdout(StringIO()) as output, patch.object(output, "isatty", return_value=True):
            with vfs_speed.Dashboard(branches, 1, "vfs") as dashboard:
                frame = dashboard.frame(9, 0, clip=True)
        csi = vfs_speed.CSI
        self.assertIn(csi + "1;36mVFS Speed" + csi + "0m", frame)
        self.assertIn(csi + "35m/document" + csi + "0m", frame)
        self.assertTrue(output.getvalue().endswith(csi + "0m" + csi + "?1049l" + csi + "?25h"))
