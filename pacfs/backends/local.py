import hashlib
import os
from pathlib import Path
import tempfile
from datetime import datetime, timezone

from . import ConflictError
from ..paths import segments
from ..streams import CHUNK_SIZE, validate_chunk_size


class LocalBackend:
    """Expose a directory from the owning CPython or Emscripten runtime."""

    def __init__(self, root):
        self.root = Path(root).resolve(strict=True)
        if not self.root.is_dir():
            raise NotADirectoryError(root)

    def _path(self, path):
        current = self.root
        for component in segments(path):
            if Path(component).anchor or (os.name == "nt" and ":" in component):
                raise PermissionError("Path component cannot designate a drive or stream")
            current /= component
            if current.is_symlink():
                raise PermissionError(f"Symbolic link: {current}")
        return current

    @staticmethod
    def _entry(file, *, versioned=True):
        stat = file.stat()
        directory = file.is_dir()
        if not directory and not file.is_file():
            raise OSError(f"Unsupported filesystem entry: {file}")
        version = None
        if not directory and versioned:
            digest = hashlib.sha256()
            with file.open("rb") as stream:
                for chunk in iter(lambda: stream.read(CHUNK_SIZE), b""):
                    digest.update(chunk)
            version = digest.hexdigest()
        entry = {"name": file.name, "kind": "directory" if directory else "file",
                 "size": None if directory else stat.st_size, "version": version}
        if (birthtime := getattr(stat, "st_birthtime", None)) is not None:
            entry["created_at"] = datetime.fromtimestamp(birthtime, timezone.utc).isoformat()
        return entry

    async def stat(self, path):
        return self._entry(self._path(path))

    async def stat_metadata(self, path):
        return self._entry(self._path(path), versioned=False)

    async def list(self, path):
        return self._list(path, versioned=True)

    async def list_metadata(self, path):
        return self._list(path, versioned=False)

    def _list(self, path, *, versioned):
        return [self._entry(child, versioned=versioned) for child in self._path(path).iterdir()
                if not child.is_symlink() and (child.is_dir() or child.is_file())]

    async def read(self, path):
        file = self._path(path)
        if not file.is_dir() and file.exists() and not file.is_file():
            raise OSError(f"Unsupported filesystem entry: {file}")
        return file.read_bytes()

    async def open_reader(self, path):
        file = self._path(path)
        if not file.is_dir() and file.exists() and not file.is_file():
            raise OSError(f"Unsupported filesystem entry: {file}")
        return file.open("rb")

    async def iter_read(self, path, *, chunk_size=CHUNK_SIZE):
        validate_chunk_size(chunk_size)
        file = self._path(path)
        if not file.is_dir() and file.exists() and not file.is_file():
            raise OSError(f"Unsupported filesystem entry: {file}")
        with file.open("rb") as stream:
            previous = os.fstat(stream.fileno())
            while chunk := stream.read(chunk_size):
                yield chunk
            current = os.fstat(stream.fileno())
            if (previous.st_size, previous.st_mtime_ns) != (current.st_size, current.st_mtime_ns):
                raise ConflictError("File changed during streaming read")

    async def write_chunks(self, path, chunks, *, version=None, create_only=False):
        file = self._path(path)
        temp = None
        try:
            with tempfile.NamedTemporaryFile(dir=file.parent, delete=False) as output:
                temp = Path(output.name)
                async for chunk in chunks:
                    output.write(chunk)
            if file.exists() and not file.is_file():
                raise IsADirectoryError(path)
            if create_only and file.exists():
                raise FileExistsError(path)
            if version is not None and (not file.exists() or self._entry(file)["version"] != version):
                raise ConflictError(path)
            os.replace(temp, file)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)
        return self._entry(file)

    async def write(self, path, data, *, version=None, create_only=False):
        file = self._path(path)
        if file.exists() and not file.is_file():
            raise IsADirectoryError(path)
        if create_only:
            with file.open("xb") as output:
                output.write(data)
        else:
            if version is not None and (not file.exists() or self._entry(file)["version"] != version):
                raise ConflictError(path)
            with tempfile.NamedTemporaryFile(dir=file.parent, delete=False) as output:
                temp = Path(output.name)
                try:
                    output.write(data)
                    output.close()
                    os.replace(temp, file)
                finally:
                    temp.unlink(missing_ok=True)
        return self._entry(file)

    async def mkdir(self, path):
        directory = self._path(path)
        directory.mkdir()
        return self._entry(directory)

    async def remove(self, path):
        target = self._path(path)
        if target == self.root:
            raise PermissionError(path)
        if target.is_dir():
            target.rmdir()
        else:
            target.unlink()

    async def rename(self, source, target):
        old, new = self._path(source), self._path(target)
        if self.root in (old, new):
            raise PermissionError(source)
        if new.exists():
            raise FileExistsError(target)
        old.rename(new)
