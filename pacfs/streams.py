"""Shared chunk operations for streaming and whole-file backends."""
from contextlib import aclosing, contextmanager
from dataclasses import dataclass
from os import PathLike, replace
from pathlib import Path
from tempfile import NamedTemporaryFile

CHUNK_SIZE = 1024 * 1024


@dataclass(frozen=True)
class TransferProgress:
    operation: str
    completed: int
    total: int | None


async def tracked_chunks(chunks, operation, callback):
    count = 0
    await callback(TransferProgress(operation, 0, None))
    async for chunk in chunks:
        yield chunk
        count += len(chunk)
        await callback(TransferProgress(operation, count, None))


def validate_chunk_size(size):
    if type(size) is not int or size <= 0:
        raise ValueError("chunk_size must be a positive integer")
    return size


@contextmanager
def binary_stream(value, mode):
    if isinstance(value, (str, PathLike)):
        with open(value, mode) as stream:
            yield stream
    else:
        yield value


async def source_chunks(source, size):
    with binary_stream(source, "rb") as stream:
        while True:
            chunk = stream.read(size)
            if not isinstance(chunk, (bytes, bytearray, memoryview)):
                raise TypeError("Expected a binary source stream")
            if not chunk:
                break
            yield bytes(chunk)


async def store_chunks(chunks, destination):
    if isinstance(destination, (str, PathLike)):
        target = Path(destination)
        with NamedTemporaryFile(dir=target.parent, delete=False) as stream:
            temp = Path(stream.name)
            try:
                written = await store_chunks(chunks, stream)
                stream.close()
                replace(temp, target)
            finally:
                temp.unlink(missing_ok=True)
        return written
    written = 0
    with binary_stream(destination, "wb") as stream:
        async for chunk in chunks:
            data = memoryview(chunk)
            while data:
                count = stream.write(data)
                if not isinstance(count, int) or not 0 < count <= len(data):
                    raise OSError("Destination did not accept the bytes")
                data = data[count:]
                written += count
    return written


async def iter_backend(backend, path, chunk_size=CHUNK_SIZE, **options):
    validate_chunk_size(chunk_size)
    if hasattr(backend, "iter_read"):
        async with aclosing(backend.iter_read(path, chunk_size=chunk_size, **options)) as chunks:
            async for chunk in chunks:
                yield chunk
    else:
        data = await backend.read(path, **options)
        for offset in range(0, len(data), chunk_size):
            yield data[offset:offset + chunk_size]


async def write_backend(backend, path, chunks, *, version=None, create_only=False):
    if hasattr(backend, "write_chunks"):
        return await backend.write_chunks(path, chunks, version=version, create_only=create_only)
    data = bytearray()
    async for chunk in chunks:
        data.extend(chunk)
    return await backend.write(path, bytes(data), version=version, create_only=create_only)
