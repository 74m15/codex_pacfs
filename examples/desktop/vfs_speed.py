"""Benchmark PacOS storage through the VFS API or the /virtual projection."""
import argparse
import asyncio
from contextlib import aclosing, asynccontextmanager, contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
from posixpath import basename, join
import shutil
import stat
import sys
import time
from uuid import uuid4

try:
    from pyterm_host import set_cooperative_interrupt, sleep as terminal_sleep
except ImportError:
    set_cooperative_interrupt = None
    terminal_sleep = None


ROOTS = ("/work", "/documenti")
PROJECTION_ROOT = Path("/virtual")
MODES = {"vfs": "API VFS", "projection": "Proiezione /virtual"}
SAMPLES = (
    ("piccolo", 4_000, "4 kB"),
    ("medio", 40_000, "40 kB"),
    ("grande", 400_000, "400 kB"),
    ("molto-grande", 4_000_000, "4 MB"),
    ("enorme", 40_000_000, "40 MB"),
)
BLOCK_SIZE = 128 * 1024
PAYLOAD = bytes([0xA5]) * BLOCK_SIZE
CSI = "\x1b["


class ProjectionBackend:
    def path(self, path):
        return PROJECTION_ROOT / path.lstrip("/")

    async def stat(self, path):
        info = self.path(path).stat()
        kind = "directory" if stat.S_ISDIR(info.st_mode) else "file" if stat.S_ISREG(info.st_mode) else "other"
        return {"kind": kind, "size": info.st_size}

    async def list(self, path):
        return [{"name": name} for name in os.listdir(self.path(path))]

    async def mkdir(self, path):
        self.path(path).mkdir()

    async def rmdir(self, path):
        self.path(path).rmdir()

    async def remove(self, path):
        self.path(path).unlink()

    async def write_chunks(self, path, chunks, *, create_only):
        with self.path(path).open("xb" if create_only else "wb", buffering=BLOCK_SIZE) as file:
            async for chunk in chunks:
                file.write(chunk)

    async def iter_read(self, path, *, chunk_size):
        with self.path(path).open("rb", buffering=chunk_size) as file:
            while chunk := file.read(chunk_size):
                yield chunk


def direct_backend():
    try:
        from pyterm_host import pacfs_vfs_peer
    except ImportError:
        raise RuntimeError(
            "Connessione API VFS non disponibile. Avvia il terminale da PacOS con gli asset aggiornati."
        ) from None
    from pacfs.rpc.pyodide import remote_from_js

    return remote_from_js(pacfs_vfs_peer)


@dataclass
class Branch:
    path: str
    total: int
    completed: int = 0
    reads: int = 0
    writes: int = 0
    fraction: float = 0
    started: float | None = None
    ended: float | None = None

    @property
    def progress(self):
        return self.completed + self.fraction

    def rates(self, now):
        elapsed = (self.ended or now) - self.started if self.started is not None else 0
        counts = (self.reads, self.writes, self.completed)
        return tuple(count / elapsed if elapsed > 0 else 0 for count in counts)


class Dashboard:
    def __init__(self, branches, iterations, mode):
        self.branches = branches
        self.iterations = iterations
        self.mode = mode
        self.ansi = "pyterm" in sys.modules or sys.stdout.isatty()
        self.status = "Preparazione dei rami VFS…"
        self.status_color = "33"
        self.last_draw = float("-inf")

    def __enter__(self):
        if self.ansi:
            print(CSI + "?1049h" + CSI + "?25l", end="", flush=True)
        if set_cooperative_interrupt is not None:
            self.previous_interrupt = set_cooperative_interrupt(True)
        return self

    def __exit__(self, *exc):
        try:
            if self.ansi:
                print(CSI + "0m" + CSI + "?1049l" + CSI + "?25h", end="", flush=True)
        finally:
            if set_cooperative_interrupt is not None:
                set_cooperative_interrupt(self.previous_interrupt)

    def lines(self, columns, now):
        def progress(label, value, total):
            ratio = value / total
            percentage = f"{ratio * 100:6.2f}%"
            width = max(1, min(27, columns - len(label) - len(percentage) - 5))
            filled = int(width * ratio)
            return f"{label} [{'#' * filled}{'-' * (width - filled)}] {percentage}"

        total = sum(branch.total for branch in self.branches)
        completed = sum(branch.progress for branch in self.branches)
        yield f"VFS Speed · {MODES[self.mode]}", "1;36"
        yield f"{self.iterations} ripetizioni per ramo", ""
        yield progress("Totale", completed, total), "1;32"
        for branch, color in zip(self.branches, ("36", "35"), strict=True):
            read, write, operations = branch.rates(now)
            yield progress(branch.path, branch.progress, branch.total), color
            yield f"  Letture/s {read:.1f}  Scritture/s {write:.1f}", ""
            yield f"  Operazioni/s {operations:.1f}", ""
        yield self.status, self.status_color

    def frame(self, columns, now, *, clip):
        lines = []
        for line, color in self.lines(columns, now):
            if clip:
                line = line[:columns]
            if color and self.ansi:
                line = CSI + color + "m" + line + CSI + "0m"
            lines.append(line)
        return "\n".join(lines)

    def draw(self, *, force=False):
        now = time.perf_counter()
        if not self.ansi or (not force and now - self.last_draw < 0.2):
            return False
        self.last_draw = now
        columns = max(1, shutil.get_terminal_size((64, 24)).columns - 1)
        frame = self.frame(columns, now, clip=True)
        print(CSI + "H" + CSI + "2J" + frame, end="", flush=True)
        return True

    async def update(self, *, force=False):
        if self.draw(force=force):
            if terminal_sleep is not None:
                # The host lets the terminal draw and reports Stop or Ctrl+C.
                if await terminal_sleep(0):
                    raise KeyboardInterrupt
            else:
                await asyncio.sleep(0)

    @asynccontextmanager
    async def measure(self, branch, label, kind=None):
        self.status = label
        branch.fraction = 0
        await self.update()
        yield
        branch.completed += 1
        branch.reads += kind == "read"
        branch.writes += kind == "write"
        branch.fraction = 0

    async def transfer(self, branch, done, size):
        branch.fraction = min(done / size, 0.99)
        await self.update()


@contextmanager
def remember(samples, path, remove):
    # A running request can commit before an interruption reaches Python.
    samples[path] = remove
    try:
        yield
    except FileExistsError:
        del samples[path]
        raise


async def write_sample(backend, path, size, progress):
    async def chunks():
        for offset in range(0, size, BLOCK_SIZE):
            block = PAYLOAD[:min(size - offset, BLOCK_SIZE)]
            yield block
            await progress(offset + len(block))

    await backend.write_chunks(path, chunks(), create_only=True)


async def read_sample(backend, path, size, progress):
    received = 0
    async with aclosing(backend.iter_read(path, chunk_size=BLOCK_SIZE)) as chunks:
        async for block in chunks:
            received += len(block)
            await progress(received)
    if received != size:
        raise OSError(f"Lettura incompleta di {path}")


async def run_branch(backend, remove_folder, dashboard, branch, root, samples):
    with remember(samples, root, remove_folder):
        await backend.mkdir(root)
    folder = join(root, "campione")

    branch.started = time.perf_counter()
    try:
        for trial in range(1, dashboard.iterations + 1):
            label = f"{branch.path} {trial}/{dashboard.iterations}"
            async with dashboard.measure(branch, label + " · Creazione cartella"):
                with remember(samples, folder, remove_folder):
                    await backend.mkdir(folder)
            for name, size, size_label in SAMPLES:
                path = join(folder, name + ".bin")

                async def progress(done):
                    await dashboard.transfer(branch, done, size)

                async with dashboard.measure(branch, f"{label} · Scrittura {size_label}", "write"):
                    with remember(samples, path, backend.remove):
                        await write_sample(backend, path, size, progress)
                async with dashboard.measure(branch, f"{label} · Metadati {size_label}"):
                    info = await backend.stat(path)
                    if info["kind"] != "file" or info["size"] != size:
                        raise OSError(f"Dimensione inattesa per {path}")
                async with dashboard.measure(branch, f"{label} · Elenco {size_label}"):
                    if not any(item["name"] == basename(path) for item in await backend.list(folder)):
                        raise OSError(f"File assente dall’elenco: {path}")
                async with dashboard.measure(branch, f"{label} · Lettura {size_label}", "read"):
                    await read_sample(backend, path, size, progress)
                async with dashboard.measure(branch, f"{label} · Cancellazione file"):
                    await backend.remove(path)
                    del samples[path]
            async with dashboard.measure(branch, label + " · Cancellazione cartella"):
                await remove_folder(folder)
                del samples[folder]
    finally:
        branch.ended = time.perf_counter()
        branch.fraction = 0


async def benchmark(iterations, mode):
    total = iterations * (2 + 5 * len(SAMPLES))
    branches = [Branch(root, total) for root in ROOTS]
    name = ".pacfs-speed-" + uuid4().hex
    dashboard = Dashboard(branches, iterations, mode)
    samples = {}
    failed = []
    outcome, failure = "Completato", None
    with dashboard:
        try:
            await dashboard.update(force=True)
            backend = direct_backend() if mode == "vfs" else ProjectionBackend()
            remove_folder = backend.remove if mode == "vfs" else backend.rmdir
            for branch in branches:
                dashboard.status = f"Verifica di {branch.path}…"
                try:
                    info = await backend.stat(branch.path)
                except FileNotFoundError:
                    info = {}
                if info.get("kind") != "directory":
                    raise OSError(f"{branch.path} non è disponibile. Controlla la radice dell’export.")
            for branch in branches:
                dashboard.status = f"Preparazione di {branch.path}…"
                await run_branch(backend, remove_folder, dashboard, branch, join(branch.path, name), samples)
        except (KeyboardInterrupt, asyncio.CancelledError):
            outcome = "Interrotto"
        except Exception as error:
            outcome = "Errore"
            failure = f"{dashboard.status} · {error}"
        finally:
            dashboard.status = "Rimozione delle cartelle del test…"
            dashboard.draw(force=True)
            for path, remove in reversed(samples.items()):
                try:
                    await remove(path)
                except FileNotFoundError:
                    pass
                except Exception:
                    failed.append(path)

    if failed:
        dashboard.status = "Pulizia incompleta · " + ", ".join(failed)
    else:
        dashboard.status = outcome + " · cartelle del test rimosse."
    dashboard.status_color = "1;31" if failed or failure else "1;33" if outcome == "Interrotto" else "1;32"
    print(dashboard.frame(64, time.perf_counter(), clip=False))
    if failure:
        print(failure, file=sys.stderr)
    return 1 if failed or failure else 130 if outcome == "Interrotto" else 0


def positive_integer(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("indica un numero intero positivo")
    return number


async def async_main(argv=None):
    parser = argparse.ArgumentParser(description="Misura i rami VFS /work e /documenti.")
    parser.add_argument("-n", "--iterations", type=positive_integer, default=20, metavar="N",
                        help="ripetizioni per ramo (default: %(default)s)")
    parser.add_argument("--mode", choices=MODES, default="vfs",
                        help="API VFS diretta o proiezione /virtual (default: %(default)s)")
    args = parser.parse_args(argv)
    return await benchmark(args.iterations, args.mode)


def main(argv=None):
    return asyncio.run(async_main(argv))


if __name__ == "__main__":
    raise SystemExit(main())
