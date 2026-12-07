def segments(path):
    if not isinstance(path, str) or not path.startswith("/"):
        raise ValueError("An absolute path is required")
    parts = tuple(part for part in path.split("/") if part)
    if any(part in (".", "..") or "\x00" in part or "\\" in part for part in parts):
        raise ValueError("Invalid path component")
    return parts


def absolute(parts):
    return "/" + "/".join(parts)


def within(path, root):
    return path[:len(root)] == root


def entry_options(entry_ids, depth):
    """Allow stable identifiers for a suffix of the requested path."""
    if not isinstance(entry_ids, (list, tuple)) or any(
        not isinstance(item, str) or not item for item in entry_ids
    ):
        raise ValueError("Invalid path entry identifiers")
    if len(entry_ids) > depth:
        raise PermissionError("Entry identifiers cannot change the path root")
    return {"entry_ids": entry_ids} if entry_ids else {}
