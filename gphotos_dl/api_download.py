"""Resumable shared-album downloads with no Playwright dependency."""

from __future__ import annotations

import errno
import os
import sys
import time
from contextlib import closing

from . import gpwc_api as api
from .metrics import TypeMetrics
from .state import (
    STATUS_FAILED,
    STATUS_OK,
    STATUS_SUSPECT,
    Manifest,
    Record,
    atomic_download,
)
from .verify import (
    classify_fidelity,
    is_raw_filename,
    is_raw_preview,
    raw_source_name,
    read_image_meta,
    validate_media_header,
)

_DISK_ERRORS = {errno.ENOSPC, errno.EACCES, errno.EROFS, getattr(errno, "EDQUOT", errno.ENOSPC)}


def _error(exc: Exception) -> str:
    """Avoid persisting signed download URLs, share keys or raw HTTP responses."""
    from requests import RequestException

    if isinstance(exc, RequestException):
        return f"Network error ({type(exc).__name__}). Check the connection and session cookies."
    if isinstance(exc, (OSError, RuntimeError, ValueError)) and "://" not in str(exc):
        return str(exc)
    return f"Unexpected Google Photos response ({type(exc).__name__}). Check access and cookies."


def _can_resume(manifest, dk, args) -> bool:
    if not manifest.should_skip(dk, retry_suspect=args.retry_suspect, retry_failed=True):
        return False
    name = manifest.filename_of(dk) or ""
    if is_raw_preview(name) or (args.raw_only and not is_raw_filename(name)):
        return False
    # Older versions accepted a JPEG or login page even under a RAW extension.
    try:
        with open(os.path.join(manifest.scan_dir, name), "rb") as fh:
            validate_media_header(fh.read(4096), name)
    except (OSError, ValueError):
        return False
    return True


def _resolve_photos(client, photos, album_key, auth_key, bar):
    """Reuse matching library originals. Save only the remaining shared photos."""
    # AlbumItem currently omits ownership. Honor an explicit flag if present.
    owned = {p.dedup_key: p.media_key for p in photos if getattr(p, "is_owned", None) is True}
    missing = {p.dedup_key: p.media_key for p in photos if p.dedup_key not in owned}
    if not missing:
        return owned, None
    try:
        owned.update(api.find_existing(client, list(missing)))
    except (OSError, RuntimeError, ValueError) as exc:
        # A failed lookup says nothing about ownership. Check the library
        # before saving shared photos if Google rejects the hash lookup.
        bar.write(f"Could not look up existing copies by hash. {_error(exc)}")
        try:
            owned.update(api.resolve_owned_by_dedup(client, missing, max_pages=None))
        except (OSError, RuntimeError, ValueError) as lookup_error:
            return owned, f"Could not check existing copies. {_error(lookup_error)}"
    missing = {dk: key for dk, key in missing.items() if dk not in owned}
    if not missing:
        return owned, None
    try:
        api.save_shared_to_library(client, album_key, list(missing.values()), auth_key)
    except (OSError, RuntimeError, ValueError) as exc:
        return owned, f"Could not save shared photos. {_error(exc)}"

    # New copies can take several seconds to appear. During the final pass,
    # include older saves that weren't found by hash or on the recent pages.
    error = "Could not find the saved copy in Google Photos."
    for attempt in range(5):
        if attempt:
            time.sleep(2)
        try:
            remaining = missing.keys() - owned.keys()
            owned.update(
                api.resolve_owned_by_dedup(client, remaining, max_pages=None if attempt == 4 else 10)
            )
            if missing.keys() <= owned.keys():
                break
        except (OSError, RuntimeError, ValueError) as exc:
            error = f"Could not look up the saved copy. {_error(exc)}"
    return owned, error


def _write_stream(response, dest: str, name: str, expected_size: int | None) -> int:
    """Check bytes before publishing. An interrupted stream leaves no final file."""
    length = response.headers.get("Content-Length")
    encoding = response.headers.get("Content-Encoding", "identity").lower()
    header = bytearray()
    with atomic_download(dest) as fh:
        for chunk in response.iter_content(chunk_size=1024 * 1024):
            if len(header) < 4096:
                header.extend(chunk[: 4096 - len(header)])
            fh.write(chunk)
        size = fh.tell()
        validate_media_header(bytes(header), name)
        if length and encoding == "identity" and size != int(length):
            raise ValueError(f"Incomplete download. Expected {length} bytes, got {size}.")
        if expected_size and is_raw_filename(name) and size != int(expected_size):
            raise ValueError(f"RAW size mismatch. Expected {expected_size} bytes, got {size}.")
    return size


def _download_item(client, item, key, metadata, shared_name, album_key, auth_key, manifest, args):
    kind = api.item_kind(item)
    dk = item.dedup_key
    video = kind == "video"
    expected_name = getattr(metadata, "file_name", None) or shared_name
    expected_size = getattr(metadata, "size", None)
    if shared_name and is_raw_filename(shared_name) and not is_raw_filename(expected_name):
        expected_name = shared_name
    started = time.monotonic()
    filename = None
    for attempt in range(1, args.max_retries + 1):
        try:
            with api.fetch_original(
                client,
                key,
                dedup_key=dk,
                expected_name=expected_name,
                raw_only=args.raw_only,
                album_key=album_key if video else None,
                auth_key=auth_key if video else None,
            ) as (response, suggested):
                ext = ".mp4" if video else ".jpg"
                name = suggested or f"{dk}{ext}"
                if (
                    not filename
                    or os.path.splitext(filename)[1] != (os.path.splitext(name)[1] or ext).lower()
                ):
                    filename = manifest.reserve(
                        name,
                        photo_id=dk,
                        prefix=args.prefix,
                        cleanup=args.cleanup,
                        sequential=args.sequential,
                        default_ext=ext,
                    )
                dest = os.path.join(manifest.scan_dir, filename)
                size = _write_stream(response, dest, filename, expected_size)
            break
        except (OSError, RuntimeError, ValueError) as exc:
            if isinstance(exc, OSError) and exc.errno in _DISK_ERRORS:
                # Do not save another batch to the account if local storage failed.
                raise
            if attempt == args.max_retries:
                return Record(
                    photo_id=dk, status=STATUS_FAILED, media_type=kind, attempts=attempt, note=_error(exc)
                )
            time.sleep(min(2 ** (attempt - 1), 20))

    width = height = has_exif = None
    status = STATUS_OK
    if not video and not is_raw_filename(filename):
        width, height, has_exif = read_image_meta(dest)
        status = classify_fidelity(width, height, has_exif, max_edge=args.suspect_max_edge)
    return Record(
        photo_id=dk,
        status=status,
        filename=filename,
        media_type=kind,
        bytes=size,
        width=width,
        height=height,
        has_exif=has_exif,
        attempts=attempt,
        seconds=round(time.monotonic() - started, 2),
    )


def _record(manifest, record, metrics, bar):
    manifest.append(record)
    if record.status == STATUS_FAILED:
        metrics.record_failure(record.media_type)
        bar.write(f"Failed ({record.media_type}). {record.note}")
    else:
        metrics.record_success(
            record.media_type, seconds=record.seconds, suspect=record.status == STATUS_SUSPECT
        )
        if record.status == STATUS_SUSPECT:
            bar.write(f"Possible preview saved as {record.filename}. Inspect it or use --retry-suspect.")
    bar.update(1)
    bar.set_postfix(**metrics.postfix())


def _process_api_batch(client, batch, album_key, auth_key, manifest, metrics, bar, args):
    photos = [item for item, _ in batch if api.item_kind(item) == "photo"]
    owned, error = _resolve_photos(client, photos, album_key, auth_key, bar)
    metadata = {}
    if owned:
        try:
            metadata = api.original_metadata(client, list(owned.values()))
        except (OSError, RuntimeError, ValueError) as exc:
            bar.write(f"Original metadata unavailable. Using download headers. {_error(exc)}")

    for item, shared_name in batch:
        kind = api.item_kind(item)
        key = item.media_key if kind == "video" else owned.get(item.dedup_key)
        if key:
            record = _download_item(
                client, item, key, metadata.get(key), shared_name, album_key, auth_key, manifest, args
            )
        else:
            record = Record(photo_id=item.dedup_key, status=STATUS_FAILED, media_type=kind, note=error)
        _record(manifest, record, metrics, bar)


def _raw_candidate(client, item, auth_key):
    return raw_source_name(api.shared_filename(client, item, auth_key))


def _run_api_download(args, client, album_key, auth_key, items, tqdm) -> int:
    out_dir = os.path.abspath(os.path.expanduser(args.out))
    os.makedirs(out_dir, exist_ok=True)
    metrics = TypeMetrics()
    batch = []
    seen = set()
    with (
        Manifest(os.path.join(out_dir, "manifest.jsonl"), scan_dir=out_dir) as manifest,
        closing(tqdm(total=len(items), unit="item", desc="Downloading")) as bar,
    ):
        manifest.check_writable()
        for item in items:
            dk = item.dedup_key
            kind = api.item_kind(item)
            name = None
            if (kind == "video" and (args.skip_videos or args.raw_only)) or (
                kind == "photo" and args.skip_photos
            ):
                metrics.record_filtered()
            elif not dk or not item.media_key:
                metrics.record_failure(kind)
                bar.write("Skipped an album entry with missing media identifiers.")
            elif dk in seen or _can_resume(manifest, dk, args):
                metrics.record_skip()
            else:
                if args.raw_only:
                    try:
                        name = _raw_candidate(client, item, auth_key)
                    except (OSError, RuntimeError, ValueError) as exc:
                        _record(
                            manifest,
                            Record(photo_id=dk, status=STATUS_FAILED, media_type=kind, note=_error(exc)),
                            metrics,
                            bar,
                        )
                        continue
                if not args.raw_only or name:
                    seen.add(dk)
                    batch.append((item, name))
                    if len(batch) >= args.batch_size:
                        _process_api_batch(client, batch, album_key, auth_key, manifest, metrics, bar, args)
                        batch = []
                    continue
                metrics.record_filtered()
            bar.update(1)
            bar.set_postfix(**metrics.postfix())
        if batch:
            _process_api_batch(client, batch, album_key, auth_key, manifest, metrics, bar, args)

    for line in metrics.summary_lines():
        print(line, file=sys.stderr)
    print(f"Output directory: {out_dir}", file=sys.stderr)
    if metrics.total_failed:
        print("Run the same command to retry failed items.", file=sys.stderr)
    return 1 if metrics.total_failed else 0


def run_api(args, tqdm) -> int:
    cookies_path = os.path.expanduser(args.cookies)
    if not os.path.isfile(cookies_path):
        print("Error: --cookies must point to a Netscape cookies.txt file.", file=sys.stderr)
        return 2
    timeout = args.request_timeout or None
    try:
        url = api.expand_share_url(args.album_url, timeout)
        album_key, auth_key = api.parse_share_url(url)
        if not album_key:
            raise ValueError("Use a full photos.google.com/share/ URL including its ?key= value.")
        account = args.account_index if args.account_index is not None else api.account_from_url(url)
    except (OSError, ValueError) as exc:
        print(f"Error reading share link. {_error(exc)}", file=sys.stderr)
        return 2

    try:
        client = api.build_client(cookies_path, account, timeout=timeout)
        with closing(client.session):
            items, auth_key = api.enumerate_album(client, album_key, auth_key, limit=args.limit)
            photos = [item for item in items if api.item_kind(item) == "photo"]
            print(f"Found {len(photos)} photos and {len(items) - len(photos)} videos.", file=sys.stderr)
            if args.api_probe:
                if args.raw_only:
                    count = sum(bool(_raw_candidate(client, item, auth_key)) for item in photos)
                    print(f"Found {count} RAW candidates by filename.", file=sys.stderr)
                print("Read-only probe complete. Nothing saved or downloaded.", file=sys.stderr)
                return 0
            if photos and not args.skip_photos:
                print(
                    "Shared photos may be saved to your Google Photos library and use storage. "
                    "The API leaves these copies in place.",
                    file=sys.stderr,
                )
            return _run_api_download(args, client, album_key, auth_key, items, tqdm)
    except Exception as exc:
        print(f"Download stopped. {_error(exc)}", file=sys.stderr)
        return 1
