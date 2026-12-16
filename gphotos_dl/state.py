"""Append-only JSONL manifest + resume logic + filename de-duplication.

The manifest is the source of truth for resume. Each downloaded item appends
one JSON line; the *last* line for a given photo id wins. A run can be Ctrl-C'd
at any point and resumed: every record is flushed+fsynced as it is written, so
the manifest always reflects completed work.

Status values:
    ok       - downloaded and looks like a genuine original
    suspect  - downloaded, but looks like a resized preview (small + no EXIF)
    failed   - all download attempts failed
    skipped  - intentionally not downloaded (e.g. unsupported item)

Dependency-free (stdlib only) so it unit-tests without a browser.
"""

from __future__ import annotations

import errno
import json
import os
import re
import shutil
import stat
import tempfile
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import BinaryIO

STATUS_OK = "ok"
STATUS_SUSPECT = "suspect"
STATUS_FAILED = "failed"
STATUS_SKIPPED = "skipped"


@contextmanager
def atomic_download(dest: str | os.PathLike[str]) -> Iterator[BinaryIO]:
    """Publish a complete, nonempty download without replacing an existing file."""
    with tempfile.TemporaryDirectory(dir=os.path.dirname(dest) or ".", prefix=".gphotos-") as tmp:
        staged = os.path.join(tmp, "media")
        with open(staged, "xb") as fh:
            yield fh
            fh.flush()
            if not os.fstat(fh.fileno()).st_size:
                raise OSError("empty download")
            os.fsync(fh.fileno())
        # On POSIX rename silently replaces an existing file. Linking the staged
        # file instead makes the existence check and publication one operation.
        if os.name == "nt":
            os.rename(staged, dest)
            return
        try:
            os.link(staged, dest)
        except OSError as exc:
            if exc.errno not in (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS):
                raise
            _copy_exclusive(staged, dest)


def _copy_exclusive(staged: str, dest: str | os.PathLike[str]) -> None:
    """Support volumes without hard links, e.g. exFAT. A hard kill during the
    copy can leave a partial file, but no successful manifest entry for it.
    """
    with open(staged, "rb") as source, open(dest, "xb") as output:
        try:
            shutil.copyfileobj(source, output)
            output.flush()
            os.fsync(output.fileno())
        except BaseException:
            # The user may have replaced the partial file during the copy.
            with suppress(FileNotFoundError):
                if os.path.samestat(os.fstat(output.fileno()), os.lstat(dest)):
                    os.unlink(dest)
            raise


@dataclass
class Record:
    photo_id: str
    status: str
    filename: str | None = None
    url: str | None = None
    media_type: str | None = None
    bytes: int | None = None
    width: int | None = None
    height: int | None = None
    has_exif: bool | None = None
    attempts: int = 0
    seconds: float | None = None
    note: str | None = None
    ts: str | None = None

    def to_json(self) -> str:
        data = asdict(self)
        if data.get("ts") is None:
            data["ts"] = datetime.now(timezone.utc).isoformat()
        return json.dumps(data, ensure_ascii=False)


# Characters that are illegal in filenames on common filesystems.
_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
# A trailing OS/Google "copy" marker like " (1)" or "(12)".
_COPY_SUFFIX = re.compile(r"\s*\(\d+\)\s*$")
# Runs of separators to collapse.
_SEPS = re.compile(r"[\s._-]*[\s_-][\s._-]*")
# Colons can introduce a drive-relative path or an alternate stream on Windows.
_PATH_CHARS = re.compile(r"[/\\:\x00]")


def validate_prefix(prefix: str) -> None:
    if _PATH_CHARS.search(prefix):
        raise ValueError("filename prefix cannot contain path separators, colons or NUL")


def _is_filename(name: object) -> bool:
    return isinstance(name, str) and name not in ("", ".", "..") and not _PATH_CHARS.search(name)


def tidy_stem(stem: str) -> str:
    """Clean a filename stem: drop filesystem-illegal chars, a trailing copy
    marker, and collapse separator runs to single underscores.

    'IMG 1234 (1)' -> 'IMG_1234'   ;   'a/b:c name' -> 'abc_name'
    """
    s = _ILLEGAL.sub("", stem)
    s = _COPY_SUFFIX.sub("", s).strip()
    s = _SEPS.sub("_", s)
    s = s.strip("._-")
    return s or "image"


def build_name(
    suggested: str,
    *,
    photo_id: str,
    prefix: str = "",
    cleanup: bool = False,
    sequential: bool = False,
    seq_index: int | None = None,
    default_ext: str = ".jpg",
) -> str:
    """Compute a download filename (before de-duplication).

    Pipeline: choose base name -> sequential numbering OR cleanup of the stem ->
    prepend prefix verbatim. Prefixes cannot contain path separators. Server
    filenames are reduced to a basename before applying naming options.
    The extension is preserved and lower-cased.
    """
    validate_prefix(prefix)
    base = (suggested or f"{photo_id}{default_ext}").replace("\\", "/").rsplit("/", 1)[-1]
    base = _PATH_CHARS.sub("", base)
    if base in ("", ".", ".."):
        base = "image" + default_ext
    stem, ext = os.path.splitext(base)
    ext = (ext or default_ext).lower()

    if sequential and seq_index is not None:
        stem = f"{seq_index:04d}"
    elif cleanup:
        stem = tidy_stem(stem)

    return f"{prefix}{stem}{ext}"


def _name_key(name: str) -> str:
    return unicodedata.normalize("NFC", name.casefold())


def dedupe_filename(name: str, used: set[str]) -> str:
    """Return a filename not present in ``used``, appending `` (n)`` if needed.

    ``photo.jpg`` -> ``photo.jpg`` (free) or ``photo (1).jpg`` (taken) etc.
    Comparison is case-insensitive to be safe on macOS's default filesystem.
    """
    return _unique_name(name, {_name_key(u) for u in used}, {})


def _unique_name(name: str, taken: set[str], next_suffix: dict[str, int]) -> str:
    key = _name_key(name)
    if key not in taken:
        return name
    root, ext = os.path.splitext(name)
    counter = next_suffix.get(key, 1)
    while True:
        candidate = f"{root} ({counter}){ext}"
        if _name_key(candidate) not in taken:
            next_suffix[key] = counter + 1
            return candidate
        counter += 1


def _open_manifest(path: str, flags: int) -> int:
    """Keep manifest reads and appends away from symlinks and special files."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(info.st_mode):
            raise OSError(f"Expected a regular manifest file at {path}")
    return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0), 0o666)


class Manifest:
    """Reads existing manifest state and appends new records durably."""

    def __init__(self, path: str, scan_dir: str | None = None):
        self.path = path
        self.scan_dir = scan_dir
        # photo_id -> last-seen record info (status, filename, url, media_type).
        # Insertion order preserves first-seen (album) order for targets().
        self._records: dict[str, dict] = {}
        self.used_filenames: set[str] = set()
        # Only media names count towards sequential numbering. Other entries
        # still block a name, including the manifest before the first append.
        self._manifest_key = _name_key(os.path.basename(self.path))
        self._taken = {self._manifest_key}
        self._next_suffix: dict[str, int] = {}
        self._fh = None
        # Seed reserved names from files already on disk so a resumed run never
        # overwrites a file that exists but isn't (yet) in the manifest, e.g. a
        # download that landed but crashed before its record was appended.
        if scan_dir:
            self._scan_dir(scan_dir)
        self._load()

    def _scan_dir(self, scan_dir: str) -> None:
        try:
            with os.scandir(scan_dir) as entries:
                for entry in entries:
                    if entry.is_file(follow_symlinks=False):
                        self._remember_filename(entry.name)
                    else:
                        self._taken.add(_name_key(entry.name))
        except FileNotFoundError:
            pass

    def _remember_filename(self, name: str) -> None:
        key = _name_key(name)
        if key not in self._taken:
            self._taken.add(key)
            self.used_filenames.add(name)

    def _load(self) -> None:
        try:
            fh = open(self.path, "rb", opener=_open_manifest)
        except FileNotFoundError:
            return
        with fh:
            for line in fh:
                try:
                    rec = json.loads(line.decode("utf-8"))
                except (ValueError, RecursionError):
                    continue  # A hard kill can split a UTF-8 character or JSON token.
                if not isinstance(rec, dict):
                    continue
                pid = rec.get("photo_id")
                if not isinstance(pid, str) or not pid or not isinstance(rec.get("status"), str):
                    continue
                fn = rec.get("filename")
                if fn is not None and not _is_filename(fn):
                    continue
                self._records[pid] = rec
                if fn:
                    self._remember_filename(fn)

    def status_of(self, photo_id: str) -> str | None:
        rec = self._records.get(photo_id)
        return rec.get("status") if rec else None

    def filename_of(self, photo_id: str) -> str | None:
        rec = self._records.get(photo_id)
        return rec.get("filename") if rec else None

    def check_writable(self) -> None:
        """Check the download directory and any manifest before saving to Google."""
        with tempfile.TemporaryFile(dir=os.path.dirname(self.path) or ".") as probe:
            probe.write(b"\n")
            probe.flush()
        if os.path.lexists(self.path):
            with open(self.path, "r+b", opener=_open_manifest):
                pass

    def targets(self, *, retry_suspect: bool = False) -> list[dict]:
        """Items to (re)download in targeted mode: failed/skipped always,
        suspect only when ``retry_suspect``. Only those with a saved URL, in
        first-seen (album) order. Each dict has photo_id, url, media_type.
        """
        wanted = {STATUS_FAILED, STATUS_SKIPPED}
        if retry_suspect:
            wanted.add(STATUS_SUSPECT)
        out: list[dict] = []
        for pid, rec in self._records.items():
            if rec.get("status") in wanted and isinstance(rec.get("url"), str) and rec["url"]:
                out.append(
                    {
                        "photo_id": pid,
                        "url": rec["url"],
                        "media_type": rec.get("media_type"),
                    }
                )
        return out

    def should_skip(
        self,
        photo_id: str,
        *,
        retry_suspect: bool = False,
        retry_failed: bool = False,
    ) -> bool:
        """Whether a previously-seen photo should be skipped on this run."""
        status = self.status_of(photo_id)
        if status is None:
            return False
        if status in (STATUS_OK, STATUS_SUSPECT) and self.scan_dir:
            rec = self._records[photo_id]
            filename = rec.get("filename")
            if not _is_filename(filename) or _name_key(filename) == self._manifest_key:
                return False
            try:
                info = os.lstat(os.path.join(self.scan_dir, filename))
            except (OSError, ValueError):
                return False
            if not stat.S_ISREG(info.st_mode):
                return False
            size = info.st_size
            if size == 0 or (rec.get("bytes") is not None and size != rec["bytes"]):
                return False
        if status == STATUS_OK:
            return True
        if status == STATUS_SUSPECT:
            return not retry_suspect
        if status in (STATUS_FAILED, STATUS_SKIPPED):
            return not retry_failed
        return False

    def reserve_filename(self, desired: str) -> str:
        """Pick a collision-free filename and reserve it immediately."""
        if not _is_filename(desired):
            raise ValueError("expected a filename without a path")
        name = _unique_name(desired, self._taken, self._next_suffix)
        self._remember_filename(name)
        return name

    def reserve(
        self,
        suggested: str,
        *,
        photo_id: str,
        prefix: str = "",
        cleanup: bool = False,
        sequential: bool = False,
        default_ext: str = ".jpg",
    ) -> str:
        """Build the final filename (cleanup/sequential/prefix), de-dupe, reserve.

        Sequential numbers continue from the count of files already reserved, so
        a resumed run keeps numbering upward rather than colliding.
        """
        seq_index = len(self.used_filenames) + 1 if sequential else None
        name = build_name(
            suggested,
            photo_id=photo_id,
            prefix=prefix,
            cleanup=cleanup,
            sequential=sequential,
            seq_index=seq_index,
            default_ext=default_ext,
        )
        return self.reserve_filename(name)

    def append(self, record: Record) -> None:
        if self._fh is None:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            # Keep a torn final line separate from the next complete record.
            self._fh = open(self.path, "a+b", opener=_open_manifest)
            if self._fh.seek(0, os.SEEK_END):
                self._fh.seek(-1, os.SEEK_END)
                if self._fh.read(1) != b"\n":
                    self._fh.write(b"\n")
        self._fh.write((record.to_json() + "\n").encode("utf-8"))
        self._fh.flush()
        os.fsync(self._fh.fileno())
        self._records[record.photo_id] = {
            "status": record.status,
            "filename": record.filename,
            "url": record.url,
            "media_type": record.media_type,
            "bytes": record.bytes,
        }
        if record.filename:
            self._remember_filename(record.filename)

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for rec in self._records.values():
            status = rec.get("status", "")
            out[status] = out.get(status, 0) + 1
        return out

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None

    def __enter__(self) -> "Manifest":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
