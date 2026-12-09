"""Backend interface. Paths are absolute within the backend's namespace."""

from datetime import datetime, timezone
from typing import Protocol, TypedDict


BACKEND_METHODS = ("stat", "list", "read", "write", "mkdir", "remove", "rename")


class _OptionalEntry(TypedDict, total=False):
    created_at: str


class Entry(_OptionalEntry):
    name: str
    kind: str
    size: int | None
    version: str | None


async def preserve_created_at(backend, path, created_at=None, **options):
    """Apply optional metadata to an already-created item."""
    setter = getattr(backend, "set_created_at", None)
    if setter is None:
        return False
    try:
        timestamp = created_at if isinstance(created_at, str) else datetime.now(timezone.utc).isoformat()
        return await setter(path, timestamp, **options)
    except Exception:
        # A backend or provider can reject optional metadata after the contents are saved.
        return False


class ConflictError(OSError):
    """A requested write would overwrite a different revision."""


class Backend(Protocol):
    async def stat(self, path: str) -> Entry: ...
    async def list(self, path: str) -> list[Entry]: ...
    async def read(self, path: str) -> bytes: ...
    async def write(self, path: str, data: bytes, *, version=None, create_only=False) -> Entry: ...
    async def mkdir(self, path: str) -> Entry: ...
    async def remove(self, path: str) -> None: ...
    async def rename(self, source: str, target: str) -> None: ...
