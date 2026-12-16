"""CLI for cookie-based downloads and the deprecated Playwright fallback."""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import sys
import time

from . import __version__, api_download, browser, downloader, lightbox, saver
from .metrics import TypeMetrics
from .navigation import NavigationTracker, StopReason
from .state import (
    STATUS_FAILED,
    STATUS_OK,
    STATUS_SUSPECT,
    Manifest,
    Record,
    validate_prefix,
)
from .urls import is_lightbox_url, photo_id_from_url


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="gphotos-dl",
        description=(
            "Download photos, RAW files and videos from a shared Google Photos album. "
            "Use --cookies with a Netscape cookies.txt file. Selected photos can be "
            "saved to your Google Photos library and use storage."
        ),
        allow_abbrev=False,
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("album_url", help="URL of the shared Google Photos album")
    p.add_argument("--out", default="./downloads", help="directory to save files into")
    p.add_argument("--cookies", metavar="PATH", help="use the web API with a private Netscape cookies.txt file")
    p.add_argument("--api-probe", action="store_true", help="check album access and count items without saving")
    p.add_argument("--raw-only", action="store_true", help="select RAW photos by name and check their file headers")
    p.add_argument("--api", action="store_true", help="select the API explicitly (implied by --cookies)")
    p.add_argument("--account-index", type=int, help="override the account in /u/N/ (otherwise account 0)")
    p.add_argument(
        "--request-timeout", type=float, default=60, metavar="SEC",
        help="API socket timeout in seconds of inactivity (0 disables timeouts)",
    )
    p.add_argument("--max-retries", type=int, default=3, help="download attempts per item")
    p.add_argument(
        "--prefix",
        default="",
        help="string prepended verbatim to every filename, e.g. 'trip-'",
    )
    p.add_argument(
        "--cleanup",
        action="store_true",
        help="tidy filenames: strip unsafe chars/copy-suffixes, collapse separators",
    )
    p.add_argument(
        "--sequential",
        action="store_true",
        help="rename downloads to zero-padded numbers in order (0001.jpg, ...)",
    )
    p.add_argument(
        "--suspect-max-edge",
        type=int,
        default=1600,
        help="images with long edge <= this AND no EXIF are flagged 'suspect'",
    )
    p.add_argument(
        "--retry-suspect",
        action="store_true",
        help="re-download items previously flagged 'suspect'",
    )
    p.add_argument(
        "--skip-videos",
        action="store_true",
        help="skip videos",
    )
    p.add_argument(
        "--skip-photos",
        action="store_true",
        help="don't download photos (e.g. to grab only videos)",
    )
    p.add_argument(
        "--batch-size",
        type=int,
        default=25,
        help="number of photos to save per API batch or legacy cleanup batch",
    )
    p.add_argument(
        "--limit",
        type=int,
        default=0,
        help="stop after N items this run (0 = no limit); handy for a test run",
    )
    legacy = p.add_argument_group(
        "Legacy browser options",
        "Browser downloads are deprecated and may no longer work. Use --cookies for the supported CLI workflow.",
    )
    legacy.add_argument(
        "--profile",
        default="./.gphotos-profile",
        help="Chromium user-data dir that persists your Google login",
    )
    legacy.add_argument(
        "--dwell",
        type=float,
        default=2.5,
        help="seconds to wait before each download so Google serves the "
        "original instead of a resized preview (raise if you get 'suspect' files)",
    )
    legacy.add_argument("--min-delay", type=float, default=0.8, help="min seconds between items")
    legacy.add_argument("--max-delay", type=float, default=2.0, help="max seconds between items")
    legacy.add_argument(
        "--download-timeout",
        type=float,
        default=30.0,
        help="seconds to wait for a download to START after Shift+D (a real one "
        "starts in 1-2s); the file transfer itself then runs as long as needed",
    )
    legacy.add_argument(
        "--nav-timeout",
        type=float,
        default=8.0,
        help="seconds to wait for the lightbox to advance to the next photo",
    )
    legacy.add_argument(
        "--targeted",
        action="store_true",
        help="retry only items already recorded failed/suspect by jumping "
        "directly to their saved URLs (fast; won't discover items never reached)",
    )
    legacy.add_argument(
        "--retry-failed",
        action="store_true",
        help="re-attempt items previously recorded 'failed'/'skipped' (walk mode)",
    )
    legacy.add_argument(
        "--debug",
        action="store_true",
        help="on each failure, write the live DOM (item label, controls) to <out>/debug",
    )
    legacy.add_argument(
        "--probe-save",
        action="store_true",
        help="diagnostic: click 'Save' on the first/open photo and report how "
        "Google exposes the saved library copy's id, then exit",
    )
    legacy.add_argument(
        "--save-to-library",
        action="store_true",
        help="save shared photos to "
        "your library and download that copy. Videos download directly.",
    )
    legacy.add_argument(
        "--empty-trash",
        action="store_true",
        help="legacy save mode only. Move "
        "each saved copy to Trash and EMPTY YOUR ENTIRE GOOGLE PHOTOS TRASH every "
        "--batch-size photos. This permanently deletes unrelated items too.",
    )
    legacy.add_argument(
        "--start-open",
        action="store_true",
        help="a photo is already open in the lightbox; skip auto-opening the first",
    )
    legacy.add_argument(
        "--login",
        action="store_true",
        help="one-time sign-in: open Google Photos and wait while you log in, "
        "saving the session to the profile, then exit. Required before --save-to-library.",
    )
    legacy.add_argument(
        "--assume-logged-in",
        action="store_true",
        help="skip the login wait (use when the profile is already authenticated)",
    )
    legacy.add_argument(
        "--headless",
        action="store_true",
        help="run without a visible window (NOT recommended; downloads are flakier)",
    )
    legacy.add_argument(
        "--export-cookies",
        metavar="PATH",
        help="launch your saved Playwright profile (--profile) and write its "
        "Google cookies to PATH (Netscape cookies.txt) for use with --api, then exit",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return p


def run_export_cookies(args) -> int:
    """Reuse the authenticated Playwright profile to write a cookies.txt for gpwc."""
    from playwright.sync_api import sync_playwright

    profile_dir = os.path.abspath(args.profile)
    out = os.path.expanduser(args.export_cookies)
    with sync_playwright() as pw:
        try:
            context = browser.launch_context(pw, profile_dir=profile_dir, headless=True)
        except browser.ProfileLockedError as exc:
            print(f"\nError: {exc}", file=sys.stderr)
            return 2
        try:
            page = browser.get_page(context)
            try:
                page.goto(browser.PHOTOS_HOME, wait_until="domcontentloaded")
                page.wait_for_timeout(1500)
            except Exception:
                pass
            count = browser.export_cookies_txt(context, out)
        finally:
            context.close()

    if count == 0:
        print(f"No cookies found in the profile {profile_dir!r}. Run --login first.", file=sys.stderr)
        return 1
    print(f"Wrote {count} cookies to {out}", file=sys.stderr)
    print(f'Now run:  gphotos-dl "<share-url>" --api-probe --cookies {out}', file=sys.stderr)
    return 0


def _load_tqdm():
    try:
        from tqdm import tqdm

        return tqdm
    except Exception:
        class _Fallback:  # minimal stand-in if tqdm is missing
            def __init__(self, *a, **k):
                self.n = 0

            def update(self, x=1):
                self.n += x
                if self.n % 25 == 0:
                    print(f"  ...{self.n} items processed", file=sys.stderr)

            def set_postfix(self, **k):
                pass

            def write(self, msg):
                print(msg, file=sys.stderr)

            def close(self):
                pass

        return _Fallback


def _resume_hint(args) -> str:
    return (
        f"Resume any time with the same command:\n"
        f"  gphotos-dl {args.album_url!r} --out {args.out!r} --profile {args.profile!r}"
    )


def _type_skipped(kind, args) -> bool:
    return (kind == "video" and args.skip_videos) or (kind == "photo" and args.skip_photos)


def _log_media_probe(debug_dir, page, photo_id, kind):
    """With --debug, append the media-detection signals + decision per item, so a
    misclassified video can be diagnosed from real data."""
    if not debug_dir:
        return
    try:
        signals = lightbox.probe_signals(page) or {}
        os.makedirs(debug_dir, exist_ok=True)
        with open(os.path.join(debug_dir, "media-probe.jsonl"), "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"photo_id": photo_id, "decided": kind, **signals}) + "\n")
    except Exception:
        pass


def _record_unexpected(manifest, metrics, bar, photo_id, url, exc):
    """Isolate a per-item failure so one bad item never kills a long run."""
    try:
        manifest.append(
            Record(photo_id=photo_id, status=STATUS_FAILED, url=url, note=f"unexpected error: {exc}")
        )
    except Exception:
        pass
    metrics.record_failure(None)
    bar.write(f"  error: {photo_id} — {exc}")


def _process_download(
    page,
    *,
    photo_id,
    args,
    out_dir,
    manifest,
    event_timeout_ms,
    debug_dir,
    metrics,
    bar,
    kind=None,
    fallback_kind="photo",
):
    """Pause video, download the open item, record it, tally. ``kind`` may be
    passed in to avoid a second media-type probe."""
    kind = kind or lightbox.media_type(page) or fallback_kind
    lightbox.pause_videos(page)
    record = downloader.download_current(
        page,
        out_dir=out_dir,
        manifest=manifest,
        dwell_s=args.dwell,
        event_timeout_ms=event_timeout_ms,
        max_retries=args.max_retries,
        suspect_max_edge=args.suspect_max_edge,
        media_type=kind,
        prefix=args.prefix,
        cleanup=args.cleanup,
        sequential=args.sequential,
        debug_dir=debug_dir,
        photo_id=photo_id,
    )
    manifest.append(record)
    if record.status == STATUS_FAILED:
        metrics.record_failure(record.media_type)
        bar.write(f"  failed ({kind}): {photo_id} — {record.note}")
    else:
        metrics.record_success(
            record.media_type,
            seconds=record.seconds,
            suspect=(record.status == STATUS_SUSPECT),
        )
        if record.status == STATUS_SUSPECT:
            bar.write(
                f"  suspect (looks resized): {record.filename} "
                f"[{record.width}x{record.height}] — raise --dwell and re-run "
                "with --retry-suspect"
            )
    return record


def _run_walk(page, args, out_dir, manifest, metrics, tqdm, event_timeout_ms, nav_timeout_ms, debug_dir):
    """Step through the whole album lightbox, downloading new items."""
    tracker = NavigationTracker()
    bar = tqdm(total=None, unit="item", desc="Downloading")
    try:
        processed = 0
        while True:
            photo_id = photo_id_from_url(page.url)
            if photo_id is None:
                bar.write("Left the photo view; stopping.")
                break
            if photo_id in tracker:
                bar.write("Returned to an already-seen photo; stopping.")
                break

            skip = False
            try:
                skip = manifest.should_skip(
                    photo_id,
                    retry_suspect=args.retry_suspect,
                    retry_failed=args.retry_failed,
                )
                if skip:
                    # Already done: walk past it — no media probe, no pause, no
                    # dwell, and (below) no inter-item delay.
                    metrics.record_skip()
                else:
                    kind = lightbox.media_type(page)
                    _log_media_probe(debug_dir, page, photo_id, kind)
                    if _type_skipped(kind, args):
                        skip = True  # treat as a cheap skip (no download, no delay)
                        metrics.record_filtered()
                    else:
                        _process_download(
                            page,
                            photo_id=photo_id,
                            args=args,
                            out_dir=out_dir,
                            manifest=manifest,
                            event_timeout_ms=event_timeout_ms,
                            debug_dir=debug_dir,
                            metrics=metrics,
                            bar=bar,
                            kind=kind,
                        )
            except Exception as exc:
                _record_unexpected(manifest, metrics, bar, photo_id, page.url, exc)

            tracker.mark_seen(photo_id)
            processed += 1
            bar.update(1)
            bar.set_postfix(**metrics.postfix())

            if args.limit and processed >= args.limit:
                bar.write(f"Reached --limit of {args.limit}; stopping.")
                break

            try:
                changed = lightbox.goto_next(page, timeout_ms=nav_timeout_ms)
            except Exception as exc:
                bar.write(f"Navigation error: {exc}; stopping (progress saved).")
                break
            reason = tracker.evaluate(new_url=page.url, url_changed=changed)
            if reason is StopReason.URL_STABLE:
                bar.write("Reached the end of the album (no further items).")
                break
            if reason is StopReason.REVISITED:
                bar.write("Looped back to a seen item; reached the end.")
                break
            if reason is StopReason.NOT_A_PHOTO:
                bar.write("Navigation left the album; stopping.")
                break

            if not skip:  # throttle only after a real download
                time.sleep(random.uniform(args.min_delay, args.max_delay))
    finally:
        bar.close()


def _run_targeted(page, args, out_dir, manifest, metrics, tqdm, event_timeout_ms, debug_dir):
    """Jump directly to each manifest-recorded failed/suspect item's URL."""
    targets = manifest.targets(retry_suspect=args.retry_suspect)
    if args.limit:
        targets = targets[: args.limit]
    if not targets:
        print(
            "Targeted mode: no failed/suspect items with a saved URL to retry. "
            "(Run a normal walk first to discover/record items.)",
            file=sys.stderr,
        )
        return

    print(f"Targeted retry of {len(targets)} item(s).", file=sys.stderr)
    bar = tqdm(total=len(targets), unit="item", desc="Retrying")
    try:
        for target in targets:
            try:
                page.goto(target["url"], wait_until="domcontentloaded")
                page.wait_for_timeout(1200)
            except Exception as exc:
                _record_targeted_failure(manifest, metrics, bar, target, f"goto failed: {exc}")
                bar.update(1)
                bar.set_postfix(**metrics.postfix())
                continue

            pid = photo_id_from_url(page.url)
            if pid is None or not is_lightbox_url(page.url):
                _record_targeted_failure(
                    manifest, metrics, bar, target,
                    f"deep-link did not open the item (landed on {page.url})",
                )
                bar.update(1)
                bar.set_postfix(**metrics.postfix())
                continue

            try:
                kind = lightbox.media_type(page) or (target.get("media_type") or "photo")
                if _type_skipped(kind, args):
                    metrics.record_filtered()
                else:
                    _process_download(
                        page,
                        photo_id=pid,
                        args=args,
                        out_dir=out_dir,
                        manifest=manifest,
                        event_timeout_ms=event_timeout_ms,
                        debug_dir=debug_dir,
                        metrics=metrics,
                        bar=bar,
                        kind=kind,
                    )
            except Exception as exc:
                _record_unexpected(manifest, metrics, bar, pid, page.url, exc)
            bar.update(1)
            bar.set_postfix(**metrics.postfix())
            time.sleep(random.uniform(args.min_delay, args.max_delay))
    finally:
        bar.close()


def _save_then_download_photo(
    share_page, lib_page, *, photo_id, args, out_dir, manifest,
    event_timeout_ms, debug_dir, metrics, bar,
):
    """For one shared photo: Save it to the library, then download the library
    copy (the true original). Records under the shared photo_id for resume."""
    # Safety net: never Save a video through the photo path. If a <video> is
    # present, this was misclassified — route it correctly instead.
    if lightbox.has_video(share_page):
        if args.skip_videos:
            metrics.record_filtered()
            bar.write(f"  skipped (video detected): {photo_id}")
        else:
            _process_download(
                share_page, photo_id=photo_id, args=args, out_dir=out_dir,
                manifest=manifest, event_timeout_ms=event_timeout_ms,
                debug_dir=debug_dir, metrics=metrics, bar=bar, kind="video",
            )
        return

    shared_url = share_page.url
    library_id, clicked = saver.save_and_get_library_id(share_page)
    if not library_id:
        # Capture the live toolbar so we can see the real Save control / login state.
        context = downloader._capture_failure_context(share_page)
        if debug_dir:
            downloader._write_debug(
                debug_dir, photo_id,
                {"url": shared_url, "clicked_save": clicked, "phase": "save", **context},
            )
        controls = context.get("controls")
        if not clicked:
            note = ("save-to-library: 'Save' control not found — signed in? "
                    f"controls={controls}")
            short = "Save control not found (signed in? try --login)"
        else:
            note = f"save-to-library: clicked Save but no new library id. controls={controls}"
            short = "clicked Save but no library id"
        manifest.append(Record(
            photo_id=photo_id, status=STATUS_FAILED, url=shared_url, media_type="photo",
            note=note[:600],
        ))
        metrics.record_failure("photo")
        bar.write(f"  failed (photo): {photo_id} — {short}")
        return
    if not saver.open_library_item(lib_page, library_id):
        manifest.append(Record(
            photo_id=photo_id, status=STATUS_FAILED,
            url=saver.LIBRARY_PHOTO_URL.format(library_id), media_type="photo",
            note=f"save-to-library: could not open saved copy {library_id}",
        ))
        metrics.record_failure("photo")
        bar.write(f"  failed (photo): {photo_id} — could not open saved copy")
        return
    # Download the owned library copy (full original), recorded under shared id.
    record = _process_download(
        lib_page, photo_id=photo_id, args=args, out_dir=out_dir, manifest=manifest,
        event_timeout_ms=event_timeout_ms, debug_dir=debug_dir, metrics=metrics,
        bar=bar, kind="photo",
    )
    # Storage management: move the saved copy to Trash once we have the file.
    if args.empty_trash and record is not None and record.status in (STATUS_OK, STATUS_SUSPECT):
        saver.delete_open_library_item(lib_page)
    return record


def _run_save_mode(share_page, context, args, out_dir, manifest, metrics, tqdm,
                   event_timeout_ms, nav_timeout_ms, debug_dir):
    """Walk the shared album; for each photo Save-to-library then download the
    library copy (true original). Videos download directly from the share."""
    lib_page = context.new_page()
    tracker = NavigationTracker()
    bar = tqdm(total=None, unit="item", desc="Save+download")
    if args.empty_trash:
        print(
            f"\n*** --empty-trash ON: every {args.batch_size} saved photos, your "
            "ENTIRE Google Photos Trash will be emptied (global, irreversible). ***\n",
            file=sys.stderr,
        )
    trash_sink = None
    if debug_dir:
        def trash_sink(controls):  # capture Trash controls if Empty-trash not found
            downloader._write_debug(debug_dir, "empty-trash-controls", {"controls": controls})
    saved_since_empty = 0
    try:
        processed = 0
        while True:
            photo_id = photo_id_from_url(share_page.url)
            if photo_id is None:
                bar.write("Left the photo view; stopping.")
                break
            if photo_id in tracker:
                bar.write("Returned to an already-seen item; stopping.")
                break

            skip = False
            try:
                skip = manifest.should_skip(
                    photo_id, retry_suspect=args.retry_suspect, retry_failed=args.retry_failed,
                )
                if skip:
                    metrics.record_skip()
                else:
                    kind = lightbox.media_type(share_page)
                    _log_media_probe(debug_dir, share_page, photo_id, kind)
                    lightbox.pause_videos(share_page)
                    if _type_skipped(kind, args):
                        skip = True
                        metrics.record_filtered()
                    elif kind == "video":
                        # Videos already come full-res from the share — download directly.
                        _process_download(
                            share_page, photo_id=photo_id, args=args, out_dir=out_dir,
                            manifest=manifest, event_timeout_ms=event_timeout_ms,
                            debug_dir=debug_dir, metrics=metrics, bar=bar, kind="video",
                        )
                    else:
                        record = _save_then_download_photo(
                            share_page, lib_page, photo_id=photo_id, args=args, out_dir=out_dir,
                            manifest=manifest, event_timeout_ms=event_timeout_ms,
                            debug_dir=debug_dir, metrics=metrics, bar=bar,
                        )
                        if (args.empty_trash and record is not None
                                and record.status in (STATUS_OK, STATUS_SUSPECT)):
                            saved_since_empty += 1
                            if saved_since_empty >= args.batch_size:
                                bar.write(f"  emptying Trash after {saved_since_empty} saved...")
                                if not saver.empty_trash(lib_page, controls_sink=trash_sink):
                                    bar.write("  WARNING: 'Empty trash' control not found; "
                                              "skipped (storage not reclaimed).")
                                saved_since_empty = 0
            except Exception as exc:
                _record_unexpected(manifest, metrics, bar, photo_id, share_page.url, exc)

            tracker.mark_seen(photo_id)
            processed += 1
            bar.update(1)
            bar.set_postfix(**metrics.postfix())

            if args.limit and processed >= args.limit:
                bar.write(f"Reached --limit of {args.limit}; stopping.")
                break

            try:
                changed = lightbox.goto_next(share_page, timeout_ms=nav_timeout_ms)
            except Exception as exc:
                bar.write(f"Navigation error: {exc}; stopping (progress saved).")
                break
            reason = tracker.evaluate(new_url=share_page.url, url_changed=changed)
            if reason is not StopReason.CONTINUE:
                bar.write({
                    StopReason.URL_STABLE: "Reached the end of the album.",
                    StopReason.REVISITED: "Looped back to a seen item; reached the end.",
                    StopReason.NOT_A_PHOTO: "Navigation left the album; stopping.",
                }.get(reason, "Stopping."))
                break

            if not skip:
                time.sleep(random.uniform(args.min_delay, args.max_delay))

        if args.empty_trash and saved_since_empty > 0:
            bar.write("  emptying Trash (final batch)...")
            saver.empty_trash(lib_page, controls_sink=trash_sink)
    finally:
        bar.close()
        try:
            lib_page.close()
        except Exception:
            pass


def _record_targeted_failure(manifest, metrics, bar, target, note):
    record = Record(
        photo_id=target["photo_id"],
        status=STATUS_FAILED,
        url=target["url"],
        media_type=target.get("media_type"),
        note=note,
    )
    manifest.append(record)
    metrics.record_failure(target.get("media_type"))
    bar.write(f"  failed: {target['photo_id']} — {note}")


def run(args) -> int:
    from playwright.sync_api import sync_playwright

    out_dir = os.path.abspath(args.out)
    os.makedirs(out_dir, exist_ok=True)
    manifest_path = os.path.join(out_dir, "manifest.jsonl")
    profile_dir = os.path.abspath(args.profile)
    tqdm = _load_tqdm()

    event_timeout_ms = int(args.download_timeout * 1000)
    nav_timeout_ms = int(args.nav_timeout * 1000)
    debug_dir = os.path.join(out_dir, "debug") if args.debug else None

    with sync_playwright() as pw:
        try:
            context = browser.launch_context(pw, profile_dir=profile_dir, headless=args.headless)
        except browser.ProfileLockedError as exc:
            print(f"\nError: {exc}", file=sys.stderr)
            return 2

        page = browser.get_page(context)
        try:
            if args.login:
                browser.interactive_login(page)
                return 0

            browser.ensure_logged_in(
                page,
                assume_logged_in=args.assume_logged_in,
                require_login=args.save_to_library,
            )

            print(f"Opening album: {args.album_url}", file=sys.stderr)
            try:
                page.goto(args.album_url, wait_until="domcontentloaded")
            except Exception as exc:
                raise RuntimeError(f"Failed to load the album page: {exc}") from exc
            page.wait_for_timeout(2_000)

            if args.probe_save:
                from . import probe

                if not args.start_open:
                    lightbox.open_first_photo(page)
                result = probe.probe_save(page)
                print(json.dumps(result, indent=2))
                return 0

            manifest = Manifest(manifest_path, scan_dir=out_dir)
            metrics = TypeMetrics()
            try:
                if args.save_to_library:
                    if not args.start_open:
                        lightbox.open_first_photo(page)
                    _run_save_mode(
                        page, context, args, out_dir, manifest, metrics, tqdm,
                        event_timeout_ms, nav_timeout_ms, debug_dir,
                    )
                elif args.targeted:
                    _run_targeted(
                        page, args, out_dir, manifest, metrics, tqdm,
                        event_timeout_ms, debug_dir,
                    )
                else:
                    if not args.start_open:
                        lightbox.open_first_photo(page)
                    _run_walk(
                        page, args, out_dir, manifest, metrics, tqdm,
                        event_timeout_ms, nav_timeout_ms, debug_dir,
                    )
            finally:
                manifest.close()

            print("\n--- Summary ---", file=sys.stderr)
            print("This run:", file=sys.stderr)
            for line in metrics.summary_lines():
                print(f"  {line}", file=sys.stderr)
            print(f"Manifest totals (all runs): {manifest.counts()}", file=sys.stderr)
            print(f"Files saved to: {out_dir}", file=sys.stderr)
            if metrics.total_suspect:
                print(
                    "Some files look like resized previews. Raise --dwell (e.g. 5) "
                    "and re-run with --retry-suspect.",
                    file=sys.stderr,
                )
            if metrics.total_failed:
                print(
                    f"{metrics.total_failed} item(s) failed — re-run with --targeted "
                    "(fast) or --retry-failed to retry them (add --debug to capture why).",
                    file=sys.stderr,
                )
            return 0
        finally:
            context.close()


def _validate_api_args(args):
    if not args.cookies:
        raise ValueError("Provide --cookies PATH to a signed-in Netscape cookies.txt file.")
    if args.empty_trash:
        raise ValueError("--empty-trash is unavailable in API mode. Saved copies stay in your library.")
    if args.save_to_library or args.probe_save or args.targeted or args.login or args.export_cookies:
        raise ValueError("Do not combine --cookies or API options with a legacy browser action.")
    if args.skip_photos and (args.skip_videos or args.raw_only):
        raise ValueError("--skip-photos conflicts with --skip-videos and --raw-only.")
    if args.limit < 0 or (args.account_index is not None and args.account_index < 0):
        raise ValueError("--limit and --account-index must be nonnegative.")
    if args.batch_size < 1 or args.max_retries < 1:
        raise ValueError("--batch-size and --max-retries must be positive.")
    if not math.isfinite(args.request_timeout) or args.request_timeout < 0:
        raise ValueError("--request-timeout must be a finite, nonnegative number.")
    validate_prefix(args.prefix)


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.cookies is not None or args.api or args.api_probe or args.raw_only:
        try:
            _validate_api_args(args)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        try:
            return api_download.run_api(args, _load_tqdm())
        except KeyboardInterrupt:
            print("Interrupted. Run the same command to resume.", file=sys.stderr)
            return 130

    if not args.login and not args.export_cookies:
        print("Browser downloads are deprecated and may no longer work. "
              "Use --cookies PATH for the supported CLI workflow.", file=sys.stderr)
    try:
        if args.export_cookies:
            return run_export_cookies(args)
        return run(args)
    except ModuleNotFoundError as exc:
        if exc.name != "playwright":
            raise
        print("Use --cookies PATH for API downloads. Legacy browser commands require "
              "python -m pip install '.[browser]' and playwright install chromium.", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nInterrupted. Progress is saved.", file=sys.stderr)
        print(_resume_hint(args), file=sys.stderr)
        return 130
    except RuntimeError as exc:
        print(f"\nError: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # backstop: Playwright errors are not RuntimeError
        print(f"\nUnexpected error: {exc}", file=sys.stderr)
        print(_resume_hint(args), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
