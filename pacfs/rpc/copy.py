"""Private, staged copies between paths in a single VFS export."""
import asyncio
from base64 import b64encode
from contextlib import aclosing, contextmanager, suppress
from hashlib import sha256
from tempfile import TemporaryFile
from time import monotonic
from urllib.parse import quote, unquote

from ..backends import ConflictError, preserve_created_at
from ..backends.drive import DriveBackend, DriveCopyCache, DriveExportError, DriveSourceChanged, drive_copy_cache
from ..drive import DriveError
from ..drive._http import DriveResponseError, observe_throttle
from ..drive._navigation import AmbiguousPathError
from ..drive.onedrive import OneDrive, _CHUNK_SIZE, _SIMPLE_UPLOAD_LIMIT
from ..paths import segments
from ..streams import CHUNK_SIZE, iter_backend, source_chunks, write_backend
from .copy_uploads import CopyCommitUncertain, OneDriveCopyUploads
from .transfers import TransferLimitError

_MAX_PARALLEL = 10
_LARGE_FILE_PARALLEL = 3
_STAGED_BYTES_BUDGET = 48 * 1024 ** 2


class CopyConcurrency:
    """Probe higher concurrency using the rate of completed small copies."""

    def __init__(self):
        self.limit = _LARGE_FILE_PARALLEL
        self.previous_rate = None
        self.reset_sample()

    def reset_sample(self):
        self.started = None
        self.samples = 0
        self.last_observation = None

    def observe(self, now):
        if self.last_observation is not None and now - self.last_observation > 2:
            self.reset_sample()
        self.last_observation = now
        if self.started is None:
            self.started = now
            return
        self.samples += 1
        if self.samples < max(6, 2 * self.limit):
            return
        rate = self.samples / max(now - self.started, 0.001)
        if self.previous_rate is None or rate >= self.previous_rate * 1.05:
            self.limit = min(_MAX_PARALLEL, self.limit + 1)
        elif rate < self.previous_rate * 0.85:
            self.limit = max(_LARGE_FILE_PARALLEL, self.limit - 1)
        self.previous_rate = rate
        self.started = now
        self.samples = 0

    def throttled(self):
        self.limit = max(_LARGE_FILE_PARALLEL, self.limit // 2)
        self.previous_rate = None
        self.reset_sample()


def copy_diagnostic(error):
    kind = type(error).__name__
    if isinstance(error, (DriveExportError, DriveResponseError, TransferLimitError, CopyCommitUncertain)):
        message = str(error)
    elif isinstance(error, DriveError):
        message = f"HTTP {error.status}" + (f" ({error.reason})" if error.reason else "")
    elif isinstance(error, AmbiguousPathError):
        message = "More than one Drive item has the same name"
    elif isinstance(error, DriveSourceChanged):
        kind, message = "ConflictError", str(error)
    elif isinstance(error, ConflictError):
        message = "The source or destination changed during the copy"
    else:
        message = f"Filesystem operation failed ({kind})"
    return {"kind": kind, "message": message}


class _Fingerprint:
    def __init__(self):
        self.blocks = sha256()
        self.block = sha256()
        self.offset = 0

    def update(self, data):
        data = memoryview(data)
        while data:
            length = min(len(data), CHUNK_SIZE - self.offset)
            self.block.update(data[:length])
            data = data[length:]
            self.offset += length
            if self.offset == CHUNK_SIZE:
                self.blocks.update(self.block.digest())
                self.block = sha256()
                self.offset = 0

    def encoded(self):
        if self.offset:
            self.blocks.update(self.block.digest())
        return b64encode(self.blocks.digest()).decode("ascii")


class _Copy:
    def __init__(self, copies, source, target, entry_ids, before, export_mime_type, version, create_only,
                 created_at, batch_contents, optimistic):
        self.copies = copies
        self.source = source
        self.target = target
        self.entry_ids = entry_ids
        self.before = before
        self.mime = export_mime_type
        self.version = version
        self.create_only = create_only
        self.created_at = created_at
        self.batch_contents = batch_contents
        self.optimistic = optimistic
        self.batched = False
        self.task = None
        self.changed = asyncio.Event()
        self.state = "preparing"
        self.operation = "prepare_transfer"
        self.size = 0
        self.uploaded = 0
        self.ready = None
        self.error = None
        self.fingerprint = _Fingerprint()
        self.file = None
        self.upload_url = None
        self.upload_client = None
        self.upload_path = None
        self.parent = None
        self.last = None

    @property
    def scheduled_size(self):
        return None if self.mime is not None else self.before.get("size")

    @staticmethod
    def _check_source_metadata(expected, actual):
        fields = {"kind": "tipo", "size": "dimensione", "version": "versione",
                  "mime_type": "tipo MIME", "revision": "revisione"}
        changed = [label for key, label in fields.items() if expected.get(key) != actual.get(key)]
        if changed:
            raise DriveSourceChanged("Metadati della sorgente cambiati (" + ", ".join(changed) + ")")

    async def _read(self):
        export = self.copies.backend
        backend, real, options = export._copy_source(self.source, self.entry_ids)
        if isinstance(backend, DriveBackend):
            self.operation = "source_metadata"
            raw = await backend._resolve_copy_source(segments(real), self.entry_ids)
            before = backend._entry(raw)
            if raw.get("trashed") or "deleted" in raw:
                raise DriveSourceChanged("L’elemento sorgente è stato eliminato")
            self._check_source_metadata(self.before, before)
            self.operation = "prepare_transfer"
            if self.mime:
                data = await backend._read_item(raw, self.mime)
                for offset in range(0, len(data), CHUNK_SIZE):
                    yield data[offset:offset + CHUNK_SIZE]
            else:
                if backend.client.provider == "microsoft" and "@microsoft.graph.downloadUrl" not in raw:
                    raw = await backend.client.get_metadata(raw["id"])
                    self._check_source_metadata(before, backend._entry(raw))
                async with aclosing(backend.client._read_chunks(raw)) as chunks:
                    async for chunk in chunks:
                        yield chunk
            after = await backend.client.get_metadata(raw["id"])
            self._check_source_metadata(before, backend._entry(after))
            if (any(raw.get(key) != after.get(key) for key in (
                        "id", "name", "mimeType", "parents", "version", "modifiedTime", "eTag"
                    ))
                    or backend.client._parent_id(raw) != backend.client._parent_id(after)
                    or after.get("trashed") or "deleted" in after):
                raise DriveSourceChanged("L’elemento sorgente è cambiato durante la lettura")
        else:
            if self.mime is not None:
                raise DriveExportError("Il mount non supporta l’esportazione Google Drive")
            async with aclosing(iter_backend(backend, real, CHUNK_SIZE, **options)) as chunks:
                async for chunk in chunks:
                    yield chunk
            after = await backend.stat(real)
            self._check_source_metadata(self.before, after)
        if self.mime is None and self.before.get("size") not in (None, self.size):
            raise ConflictError("Source length changed during copy")
        if export._copy_source(self.source, self.entry_ids) != (backend, real, options):
            raise ConflictError("Source mount changed during copy")

    @staticmethod
    def _check_staging_size(size, limit):
        if limit is not None and size is not None and size > limit:
            raise TransferLimitError(f"Copy exceeds the staging limit of {limit} bytes (source: {size} bytes)")

    async def _read_checked(self, staging_limit):
        async with aclosing(self._read()) as chunks:
            async for data in chunks:
                self.size += len(data)
                self._check_staging_size(self.size, staging_limit)
                if self.mime is None and self.before.get("size") is not None and self.size > self.before["size"]:
                    raise ConflictError("Source length changed during copy")
                self.fingerprint.update(data)
                yield data

    async def _stream_upload(self, chunks, total):
        # Keep one fragment in the queue while the consumer sends another.
        queue = asyncio.Queue(maxsize=1)

        async def produce():
            block = bytearray()
            async for chunk in chunks:
                remaining = memoryview(chunk)
                while remaining:
                    length = min(len(remaining), _CHUNK_SIZE - len(block))
                    block.extend(remaining[:length])
                    remaining = remaining[length:]
                    if len(block) == _CHUNK_SIZE:
                        await queue.put(bytes(block))
                        block.clear()
            if block:
                await queue.put(bytes(block))
            await queue.put(None)

        async def upload():
            self.upload_url = await self._write_to_onedrive(
                self.upload_client._upload_session(self.upload_path, "fail")
            )
            offset = 0
            while (chunk := await queue.get()) is not None:
                if offset + len(chunk) == total:
                    # Only commit the last fragment after the client durably saves the fingerprint.
                    self.last = offset, chunk, total
                else:
                    response = await self._write_to_onedrive(
                        self.upload_client._upload_fragment(self.upload_url, offset, chunk, total)
                    )
                    if response.status != 202:
                        raise DriveError(response.status, "Unexpected OneDrive upload status")
                    self.uploaded = offset + len(chunk)
                offset += len(chunk)
            if self.last is None:
                raise ConflictError("Source length changed during copy")

        tasks = [asyncio.create_task(operation()) for operation in (produce, upload)]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _write_to_onedrive(self, operation):
        try:
            return await operation
        except DriveError as error:
            if error.status == 409:
                self.destination[0]._invalidate_listing(self.parent)
                raise FileExistsError(self.target) from error
            raise

    async def prepare(self):
        self.operation = "destination_metadata"
        self.destination = self.copies.backend._copy_target(self.target)
        backend, real = self.destination
        expected = self.before.get("size")
        if isinstance(backend, DriveBackend) and isinstance(backend.client, OneDrive) and self.create_only:
            self.upload_client = backend.client
            if self.optimistic:
                self.parent, name = await self.copies.target_parent(backend, real)
                self.upload_path = self.upload_client._item_path(self.parent, (name,)) + ":"
            else:
                self.parent, name = await backend._parent(real)
                self.upload_path = self.upload_client._item(self.parent) + ":/" + quote(name, safe="") + ":"

        self.operation = "prepare_transfer"
        streaming = (self.upload_client is not None and self.mime is None
                     and expected is not None and expected > _SIMPLE_UPLOAD_LIMIT)
        source, _, _ = self.copies.backend._copy_source(self.source, self.entry_ids)
        # A bounded pipeline needs no whole-file staging when the source streams too.
        staging_limit = None if streaming and hasattr(source, "iter_read") else self.copies.max_bytes
        if self.mime is None:
            self._check_staging_size(expected, staging_limit)
        async with aclosing(self._read_checked(staging_limit)) as chunks:
            if streaming:
                await self._stream_upload(chunks, expected)
            else:
                self.file = TemporaryFile()
                async for chunk in chunks:
                    self.file.write(chunk)
        self.ready = {"target": self.target, "size": self.size, "fingerprint": self.fingerprint.encoded()}
        self.state = "ready"

    async def commit(self):
        self.operation = "write"
        if self.destination != self.copies.backend._copy_target(self.target):
            raise ConflictError("Destination mount changed during copy")
        backend, real = self.destination
        if self.optimistic and self.upload_client:
            parent, _ = await self.copies.target_parent(backend, real)
            if parent != self.parent:
                raise ConflictError("Destination folder changed during copy")
        try:
            if self.upload_url:
                response = await self._write_to_onedrive(
                    self.upload_client._upload_fragment(self.upload_url, *self.last)
                )
                if response.status not in (200, 201):
                    raise DriveError(response.status, "OneDrive did not finalize the upload session")
                self.upload_url = None
                self.uploaded = self.size
                item = response.json()
            elif self.upload_client:
                async def uploaded(progress):
                    self.uploaded = progress.completed

                self.file.seek(0)
                data = self.file.read()
                if self.batch_contents:
                    batch = self.copies.batch_for(self.upload_client)
                    item, self.batched = await self._write_to_onedrive(batch.upload(self.upload_path, data, uploaded))
                    self.uploaded = self.size
                else:
                    item = await self._write_to_onedrive(
                        self.upload_client._upload(self.upload_path, data, "application/octet-stream", "fail", uploaded)
                    )
            else:
                self.file.seek(0)
                async with aclosing(source_chunks(self.file, CHUNK_SIZE)) as chunks:
                    await write_backend(backend, real, chunks, version=self.version, create_only=self.create_only)
                self.uploaded = self.size
            if self.upload_client:
                backend._remember_child(self.parent, item)
                await preserve_created_at(backend, real, self.created_at, item=item)
            else:
                await preserve_created_at(backend, real, self.created_at)
        except Exception:
            if self.parent is not None:
                backend._invalidate_listing(self.parent)
            raise
        self.state = "done"

    async def close(self):
        if self.task and not self.task.done():
            if self.state != "committing":
                self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        if self.file is not None:
            self.file.close()
        if self.upload_url is not None:
            with suppress(DriveError, ConnectionError, TimeoutError, asyncio.TimeoutError):
                await asyncio.wait_for(self.upload_client._cancel_upload(self.upload_url), timeout=5)


class Copies:
    def __init__(self, backend, max_bytes):
        self.backend = backend
        self.max_bytes = max_bytes
        self.stages = {}
        self.cache = DriveCopyCache()
        self.target_folders = DriveCopyCache()
        self.throttled_until = 0
        self.retry_after = {}
        self.concurrency = CopyConcurrency()
        self.peak_active = 0
        self.uploads = {}

    def batch_for(self, client):
        if client not in self.uploads:
            self.uploads[client] = OneDriveCopyUploads(client, self)
        return self.uploads[client]

    @staticmethod
    def _onedrive(backend):
        return isinstance(backend, DriveBackend) and isinstance(backend.client, OneDrive)

    @staticmethod
    def _target_key(backend, names):
        return backend, tuple(name.casefold() for name in names)

    async def _target_item(self, backend, names):
        try:
            item = await backend.client._get_path_item(backend.root_id, names)
        except DriveError as error:
            if error.status == 404:
                raise FileNotFoundError("/".join(names)) from error
            raise
        backend._check_identity(item)
        if "deleted" in item:
            raise FileNotFoundError("/".join(names))
        return item

    async def target_parent(self, backend, real):
        names = tuple(map(unquote, segments(real)))
        parents, name = names[:-1], names[-1]

        async def load():
            return await self._target_item(backend, parents)

        parent = await self.target_folders.get(self._target_key(backend, parents), load)
        if not backend.client._is_folder(parent):
            raise NotADirectoryError(real)
        return parent["id"], name

    async def target_stat(self, path):
        backend, real = self.backend._copy_target(path)
        if not self._onedrive(backend):
            return await self.backend.stat(path)
        names = tuple(map(unquote, segments(real)))
        item = await self._target_item(backend, names)
        if backend.client._is_folder(item):
            self.target_folders.remember(self._target_key(backend, names), item)
        return backend._entry(item)

    async def mkdir(self, path, created_at=None, *, optimistic=False):
        if optimistic:
            backend, real = self.backend._copy_target(path)
            if self._onedrive(backend):
                parent, name = await self.target_parent(backend, real)
                try:
                    item = await backend.client.create_folder(name, parent)
                except DriveError as error:
                    if error.status == 409:
                        raise FileExistsError(path) from error
                    raise
                entry = backend._entry(item)
                if entry["kind"] != "directory" or not backend.client._same_name(item["name"], name):
                    raise DriveResponseError("Unexpected metadata after creating a OneDrive folder")
                names = tuple(map(unquote, segments(real)))
                self.target_folders.remember(self._target_key(backend, names), item)
                backend._remember_child(parent, item)
                await preserve_created_at(backend, real, created_at, item=item)
                return entry
        entry = await self.backend.mkdir(path)
        await preserve_created_at(self.backend, path, created_at)
        return entry

    @property
    def parallel(self):
        return 1 if monotonic() < self.throttled_until else self.concurrency.limit

    def _capacity(self, size):
        active = [stage.scheduled_size for stage in self.stages.values()]
        if any(value is None or value > _SIMPLE_UPLOAD_LIMIT for value in [size, *active]):
            return _LARGE_FILE_PARALLEL
        if size + sum(active) > _STAGED_BYTES_BUDGET:
            return len(active)
        return _MAX_PARALLEL

    def parallel_for(self, size=None):
        if size is not None and (type(size) is not int or size < 0):
            raise ValueError("Invalid copy size")
        return min(self.parallel, self._capacity(size))

    def pause_provider(self, provider, delay):
        now = monotonic()
        until = max(self.retry_after.get(provider, 0), now + delay)
        self.retry_after[provider] = until
        if now >= self.throttled_until:
            self.concurrency.throttled()
        self.throttled_until = max(self.throttled_until, until, now + 30)

    async def wait_for_provider(self, provider):
        while (delay := self.retry_after.get(provider, 0) - monotonic()) > 0:
            await asyncio.sleep(delay)

    @contextmanager
    def context(self):
        cache = drive_copy_cache.set(self.cache)
        watch = observe_throttle.set(self)
        try:
            yield
        finally:
            observe_throttle.reset(watch)
            drive_copy_cache.reset(cache)

    def start(self, transfer_id, source, target, before, *, entry_ids=(), export_mime_type=None,
              version=None, create_only=False, created_at=None, batch_contents=False, optimistic=False):
        if not isinstance(transfer_id, str) or not 1 <= len(transfer_id) <= 128:
            raise ValueError("Invalid copy transfer ID")
        if (not isinstance(before, dict) or before.get("kind") != "file"
                or (before.get("size") is not None and (type(before["size"]) is not int or before["size"] < 0))
                or (export_mime_type is not None and (not isinstance(export_mime_type, str) or not export_mime_type))
                or any(type(flag) is not bool for flag in (create_only, batch_contents, optimistic))):
            raise ValueError("Invalid source metadata or copy options")
        size = None if export_mime_type is not None else before.get("size")
        if transfer_id in self.stages or len(self.stages) >= self._capacity(size):
            raise TransferLimitError("Too many active copies or too much data in preparation")
        self.backend._copy_source(source, entry_ids)
        self.backend._copy_target(target)
        stage = self.stages[transfer_id] = _Copy(
            self, source, target, entry_ids, before, export_mime_type, version, create_only, created_at,
            batch_contents, optimistic,
        )
        self.peak_active = max(self.peak_active, len(self.stages))
        self._schedule(stage, stage.prepare)

    def _schedule(self, stage, operation):
        stage.changed.clear()

        async def run():
            with self.context():
                try:
                    await operation()
                except Exception as error:
                    stage.error = {**copy_diagnostic(error), "operation": stage.operation}
                    stage.state = "failed"
                finally:
                    stage.changed.set()

        stage.task = asyncio.create_task(run())

    def _stage(self, transfer_id):
        if transfer_id not in self.stages:
            raise FileNotFoundError("Copy transfer not found")
        return self.stages[transfer_id]

    async def poll(self, transfer_id):
        stage = self._stage(transfer_id)
        if stage.state in ("preparing", "committing"):
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stage.changed.wait(), timeout=0.25)
        return {"state": stage.state, "bytes": stage.size, "uploaded": stage.uploaded, "ready": stage.ready,
                "error": stage.error, "batched": stage.batched}

    def commit(self, transfer_id):
        stage = self._stage(transfer_id)
        if stage.state == "ready":
            stage.state = "committing"
            self._schedule(stage, stage.commit)
        elif stage.state not in ("committing", "done"):
            raise ConflictError("Copy transfer is not ready")

    async def close(self, transfer_id):
        stage = self.stages.get(transfer_id)
        if stage is not None:
            await stage.close()
            now = monotonic()
            if (stage.state == "done" and now >= self.throttled_until
                    and self.peak_active >= self.concurrency.limit
                    and all(item.scheduled_size is not None and item.scheduled_size <= _SIMPLE_UPLOAD_LIMIT
                            for item in self.stages.values())):
                self.concurrency.observe(now)
            del self.stages[transfer_id]
            if not self.stages:
                self.peak_active = 0

    async def end(self):
        await asyncio.gather(*(self.close(key) for key in tuple(self.stages)))
        await self.cache.close()
        await self.target_folders.close()
        self.cache = DriveCopyCache()
        self.concurrency.reset_sample()
        self.uploads.clear()
