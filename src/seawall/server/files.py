"""The workspace's files over the API: list a directory, download a file, upload one.

A client that is not on this machine has no other way to hand its project to the agent or to get
the result back. Paths are relative to the workspace root and never leave it: symlinks are
followed first and the check is made on where they lead. Credential files and Seawall's own state
are refused even when they lie inside the workspace.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import os
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, AsyncIterator

from seawall.config.paths import get_config_dir, get_data_dir
from seawall.permissions.sensitive import is_sensitive_path
from seawall.server.errors import ApiError, not_found

UPLOAD_PREFIX = ".seawall-upload-"  # uploads in progress; never listed
MAX_LISTED = 2000
WRITE_CHUNK = 1024 * 1024


@dataclass(frozen=True)
class _Upload:
    """A file being received, next to where it will end up."""

    target: Path
    part: Path
    handle: IO[bytes]


class WorkspaceFiles:
    """Files under one workspace root. All disk work runs off the event loop."""

    def __init__(self, root: Path, *, max_file_bytes: int) -> None:
        self.root = root.resolve()
        self.max_file_bytes = max_file_bytes

    # --- paths ----------------------------------------------------------------------------------

    def _resolve(self, requested: str) -> Path:
        """Where ``requested`` really is, or an error if a client may not go there."""
        try:
            resolved = (self.root / requested).resolve()
        except (ValueError, OSError, RuntimeError) as exc:  # a NUL byte, a name too long, a symlink loop
            raise ApiError(422, "bad_path", f"not a usable path: {exc}") from exc
        if resolved != self.root and self.root not in resolved.parents:
            raise ApiError(403, "path_outside_workspace", "the path must be inside the server's workspace root")
        if self._protected(resolved):
            raise ApiError(403, "path_protected", "credential files and the server's own files are not available")
        return resolved

    def _protected(self, resolved: Path) -> bool:
        if is_sensitive_path(resolved):
            return True
        for own in (get_config_dir().resolve(), get_data_dir().resolve()):
            if resolved == own or own in resolved.parents:
                return True
        return False

    def _name(self, path: Path) -> str:
        relative = path.relative_to(self.root).as_posix()
        return "" if relative == "." else relative

    # --- reading --------------------------------------------------------------------------------

    async def list(self, requested: str) -> dict[str, Any]:
        """The entries of a directory, directories first, at most ``MAX_LISTED`` of them."""
        return await asyncio.to_thread(self._list, requested)

    def _list(self, requested: str) -> dict[str, Any]:
        directory = self._resolve(requested)
        entries: list[dict[str, Any]] = []
        try:
            with os.scandir(directory) as found:
                for item in found:
                    entry = self._entry(directory, item.name)
                    if entry is not None:
                        entries.append(entry)
        except FileNotFoundError as exc:
            raise not_found("directory") from exc
        except NotADirectoryError as exc:
            raise ApiError(422, "not_a_directory", "the path is a file; download it instead") from exc
        except OSError as exc:
            raise _io_error(exc) from exc
        entries.sort(key=lambda entry: (entry["type"] != "directory", entry["name"]))
        return {
            "path": self._name(directory),
            "entries": entries[:MAX_LISTED],
            "truncated": len(entries) > MAX_LISTED,
        }

    def _entry(self, directory: Path, name: str) -> dict[str, Any] | None:
        """One line of a listing, or None for something a client could not open anyway."""
        if name.startswith(UPLOAD_PREFIX):
            return None
        try:
            info = self._resolve(str(directory / name)).stat()
        except (ApiError, OSError):  # protected, a link that leads out or nowhere, or just deleted
            return None
        if stat.S_ISDIR(info.st_mode):
            kind, size = "directory", None
        elif stat.S_ISREG(info.st_mode):
            kind, size = "file", info.st_size
        else:
            return None  # a socket, a pipe, a device
        # A file name need not be valid UTF-8, and JSON must be.
        shown = name.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
        parent = self._name(directory)
        return {
            "name": shown,
            "path": f"{parent}/{shown}" if parent else shown,
            "type": kind,
            "size": size,
            "modified_at": info.st_mtime,
        }

    async def open_for_download(self, requested: str) -> Path:
        """The real path of a regular file a client may read."""
        return await asyncio.to_thread(self._downloadable, requested)

    def _downloadable(self, requested: str) -> Path:
        path = self._resolve(requested)
        try:
            mode = path.stat().st_mode
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise not_found("file") from exc
        except OSError as exc:
            raise _io_error(exc) from exc
        if not stat.S_ISREG(mode):  # opening a pipe would wait for ever
            raise ApiError(422, "not_a_file", "only regular files can be downloaded")
        if not os.access(path, os.R_OK):
            raise ApiError(403, "permission_denied", "the server may not read this file")
        return path

    # --- writing --------------------------------------------------------------------------------

    async def save(self, requested: str, chunks: AsyncIterator[bytes], *, overwrite: bool) -> tuple[dict[str, Any], bool]:
        """Store an upload and return its listing entry and whether it is a new file.

        The bytes go to a temporary file beside the target, which takes its place only once
        everything has arrived: an upload that fails or is cut off never leaves half a file.
        """
        upload = await asyncio.to_thread(self._begin, requested, overwrite)
        try:
            size = 0
            buffer = bytearray()
            async for chunk in chunks:
                size += len(chunk)
                if size > self.max_file_bytes:
                    raise self.too_large()
                buffer += chunk
                if len(buffer) >= WRITE_CHUNK:
                    await asyncio.to_thread(upload.handle.write, bytes(buffer))
                    buffer.clear()
            return await asyncio.to_thread(self._commit, upload, bytes(buffer), overwrite)
        except OSError as exc:
            raise _io_error(exc) from exc
        finally:
            await asyncio.shield(asyncio.to_thread(_discard, upload))

    def too_large(self) -> ApiError:
        return ApiError(413, "file_too_large", f"files are limited to {self.max_file_bytes} bytes")

    def _begin(self, requested: str, overwrite: bool) -> _Upload:
        target = self._resolve(requested)
        try:
            self._check_target(target, overwrite)
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, part = tempfile.mkstemp(prefix=UPLOAD_PREFIX, dir=target.parent)
        except (FileExistsError, NotADirectoryError) as exc:
            raise ApiError(422, "not_a_directory", "a part of the path is a file, not a directory") from exc
        except OSError as exc:
            raise _io_error(exc) from exc
        return _Upload(target, Path(part), os.fdopen(fd, "wb"))

    def _check_target(self, target: Path, overwrite: bool) -> None:
        if target == self.root or target.is_dir():
            raise ApiError(409, "is_a_directory", "a directory is in the way")
        if target.exists() and not target.is_file():
            raise ApiError(422, "not_a_file", "only regular files can be replaced")
        if target.exists() and not overwrite:
            raise ApiError(409, "file_exists", "the file exists; pass overwrite=1 to replace it")

    def _commit(self, upload: _Upload, rest: bytes, overwrite: bool) -> tuple[dict[str, Any], bool]:
        upload.handle.write(rest)
        upload.handle.flush()
        os.fsync(upload.handle.fileno())
        upload.handle.close()
        # The agent may have been at work while the bytes came in: check again.
        if self._resolve(str(upload.target)) != upload.target:
            raise ApiError(409, "path_changed", "the path changed during the upload; try again")
        self._check_target(upload.target, overwrite)
        created = not upload.target.exists()
        os.chmod(upload.part, _new_file_mode() if created else stat.S_IMODE(upload.target.stat().st_mode))
        os.replace(upload.part, upload.target)
        entry = self._entry(upload.target.parent, upload.target.name)
        if entry is None:
            raise not_found("file")  # deleted again already
        return entry, created


def _new_file_mode() -> int:
    umask = os.umask(0)
    os.umask(umask)
    return 0o666 & ~umask


def _discard(upload: _Upload) -> None:
    """Close and remove what is left of an upload. Nothing is, if it went through."""
    with contextlib.suppress(OSError):
        upload.handle.close()
    with contextlib.suppress(OSError):
        upload.part.unlink()


def _io_error(exc: OSError) -> ApiError:
    if exc.errno in (errno.ENOSPC, errno.EDQUOT):
        return ApiError(507, "disk_full", "the server's disk is full")
    if exc.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
        return ApiError(403, "permission_denied", "the server may not do that here")
    if exc.errno == errno.ENAMETOOLONG:
        return ApiError(422, "bad_path", "the path is too long")
    return ApiError(500, "io_error", f"the file could not be handled: {exc.strerror or type(exc).__name__}")
