import errno
import io
import json
import tempfile
import types
import unittest
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from gphotos_dl.cli import _type_skipped, main
from gphotos_dl.state import STATUS_FAILED, STATUS_OK, Manifest, Record

ALBUM = "https://photos.google.com/share/album?key=private"
RAW = b"II*\x00\x08\x00\x00\x00" + b"sample data"


def _args(skip_videos=False, skip_photos=False):
    return types.SimpleNamespace(skip_videos=skip_videos, skip_photos=skip_photos)


class TypeSkipTests(unittest.TestCase):
    def test_skip_videos(self):
        self.assertTrue(_type_skipped("video", _args(skip_videos=True)))
        self.assertFalse(_type_skipped("photo", _args(skip_videos=True)))

    def test_skip_photos(self):
        self.assertTrue(_type_skipped("photo", _args(skip_photos=True)))
        self.assertFalse(_type_skipped("video", _args(skip_photos=True)))

    def test_neither_skipped_by_default(self):
        self.assertFalse(_type_skipped("photo", _args()))
        self.assertFalse(_type_skipped("video", _args()))


def _item(key="dedup", duration=None):
    return types.SimpleNamespace(
        media_key=f"shared-{key}",
        dedup_key=key,
        video_duration=duration,
    )


def _stream(content=b"photo", name="photo.jpg", *, length=None):
    response = Mock()
    response.headers = {"Content-Length": str(length if length is not None else len(content))}
    response.iter_content.return_value = [content[:2], content[2:]]
    return nullcontext((response, name))


class ApiCliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name) / "out"
        self.path = self.out / "manifest.jsonl"
        self.cookies = Path(tmp.name) / "cookies.txt"
        self.cookies.touch()
        self.stderr = io.StringIO()
        self.item = _item()
        self.client = Mock()
        self.build = self._patch("build_client", return_value=self.client)
        self.album = self._patch("enumerate_album", return_value=([self.item], "auth"))
        self.name = self._patch("shared_filename", return_value="photo.ARW")
        self.lookup = self._patch("find_existing", return_value={})
        self.save = self._patch("save_shared_to_library")
        self.resolve = self._patch("resolve_owned_by_dedup", return_value={"dedup": "owned"})
        self.metadata = self._patch("original_metadata", return_value={})
        self.fetch = self._patch("fetch_original", return_value=_stream())
        sleep = patch("gphotos_dl.api_download.time.sleep")
        sleep.start()
        self.addCleanup(sleep.stop)

    def _patch(self, name, **kwargs):
        patcher = patch("gphotos_dl.gpwc_api." + name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _run(self, *options):
        with redirect_stderr(self.stderr), redirect_stdout(self.stderr):
            return main([ALBUM, "--cookies", str(self.cookies), "--out", str(self.out), *options])

    def _last(self):
        return json.loads(self.path.read_text(encoding="utf-8").splitlines()[-1])

    def test_cookies_select_api_and_alias_still_works(self):
        for options in ((), ("--api",)):
            self.assertEqual(self._run(*options), 0, self.stderr.getvalue())
        self.build.assert_called_with(str(self.cookies), 0, timeout=60)
        self.save.assert_called_once_with(self.client, "album", ["shared-dedup"], "auth")
        self.fetch.assert_called_once()
        self.assertEqual(self._last()["status"], STATUS_OK)
        self.assertEqual((self.out / "photo.jpg").read_bytes(), b"photo")
        self.assertNotIn("private", self.stderr.getvalue())
        self.assertEqual(self.client.session.close.call_count, 2)

    def test_probe_is_read_only_and_uses_selected_account(self):
        self.assertEqual(
            self._run("--api-probe", "--account-index", "2", "--request-timeout", "0", "--limit", "3"), 0
        )
        self.build.assert_called_once_with(str(self.cookies), 2, timeout=None)
        self.album.assert_called_once_with(self.client, "album", "private", limit=3)
        self.save.assert_not_called()
        self.fetch.assert_not_called()
        self.assertFalse(self.out.exists())

    def test_unwritable_output_cannot_trigger_library_saves(self):
        with patch("tempfile.TemporaryFile", side_effect=PermissionError("read-only directory")):
            self.assertEqual(self._run(), 1)
        self.save.assert_not_called()
        self.fetch.assert_not_called()
        self.assertIn("read-only directory", self.stderr.getvalue())

    def test_full_disk_stops_before_saving_another_batch(self):
        self.album.return_value = ([self.item, _item("second")], "auth")
        self.fetch.side_effect = OSError(errno.ENOSPC, "disk full")
        self.assertEqual(self._run("--batch-size", "1"), 1)
        self.save.assert_called_once()
        self.fetch.assert_called_once()
        self.assertIn("disk full", self.stderr.getvalue())

    def test_numeric_metadata_size_as_text_can_still_match(self):
        self.metadata.return_value = {
            "owned": types.SimpleNamespace(file_name="photo.ARW", size=str(len(RAW)))
        }
        self.fetch.return_value = _stream(RAW, "photo.ARW")
        self.assertEqual(self._run("--raw-only"), 0)
        self.assertEqual((self.out / "photo.arw").read_bytes(), RAW)

    def test_account_in_url_is_used_unless_explicitly_overridden(self):
        link = "https://photos.google.com/u/3/share/album?key=private"
        for options, expected in (([], 3), (["--account-index", "0"], 0)):
            with self.subTest(options=options), redirect_stderr(self.stderr):
                self.assertEqual(main([link, "--cookies", str(self.cookies), "--api-probe", *options]), 0)
                self.build.assert_called_with(str(self.cookies), expected, timeout=60)

    def test_raw_probe_includes_raw_preview_names_and_excludes_video(self):
        self.album.return_value = ([self.item, _item("jpeg"), _item("video", 0)], "auth")
        self.name.side_effect = ["photo.ARW.jpg", "photo.jpg"]
        self.assertEqual(self._run("--api-probe", "--raw-only"), 0)
        self.assertIn("1 RAW candidate", self.stderr.getvalue())
        self.save.assert_not_called()
        self.assertFalse(self.out.exists())

    def test_conflicting_or_invalid_options_cannot_modify_the_library(self):
        for options in (
            ("--empty-trash",),
            ("--skip-photos", "--raw-only"),
            ("--skip-videos", "--skip-photos"),
            ("--max-retries", "0"),
            ("--batch-size", "-1"),
            ("--limit", "-1"),
            ("--request-timeout", "nan"),
            ("--request-timeout", "-2"),
            ("--account-index", "-1"),
            ("--prefix", "../"),
            ("--save-to-library",),
            ("--targeted",),
        ):
            with self.subTest(options=options):
                self.assertEqual(self._run(*options), 2)
        self.build.assert_not_called()
        self.save.assert_not_called()

    def test_missing_credentials_and_invalid_links_are_actionable(self):
        for option in ("--api-probe", "--api", "--raw-only"):
            with redirect_stderr(self.stderr):
                self.assertEqual(main([ALBUM, option]), 2)
        self.assertIn("--cookies", self.stderr.getvalue())
        with redirect_stderr(self.stderr):
            self.assertEqual(main(["https://example.com/share/id", "--cookies", str(self.cookies)]), 2)
        self.cookies.unlink()
        self.assertEqual(self._run(), 2)
        self.build.assert_not_called()

    def test_owned_item_downloads_without_save(self):
        self.item.is_owned = True
        self.assertEqual(self._run(), 0)
        self.assertEqual(self.fetch.call_args.args[1], self.item.media_key)
        self.lookup.assert_not_called()
        self.save.assert_not_called()

    def test_existing_copy_and_duplicate_are_not_saved_twice(self):
        self.album.return_value = ([self.item, self.item], "auth")
        self.lookup.return_value = {"dedup": "already-saved"}
        self.assertEqual(self._run(), 0)
        self.assertEqual(self.fetch.call_args.args[1], "already-saved")
        self.fetch.assert_called_once()
        self.save.assert_not_called()

    def test_lookup_failure_checks_library_before_saving(self):
        self.lookup.side_effect = RuntimeError("hash lookup unavailable")
        self.assertEqual(self._run(), 0)
        self.assertEqual(self.fetch.call_args.args[1], "owned")
        self.save.assert_not_called()

    def test_failed_preflight_does_not_save_unknown_photos(self):
        self.lookup.side_effect = RuntimeError("hash lookup unavailable")
        self.resolve.side_effect = RuntimeError("library unavailable")
        self.assertEqual(self._run(), 1)
        self.save.assert_not_called()
        self.fetch.assert_not_called()

    def test_library_resolution_failure_can_resume(self):
        self.resolve.side_effect = RuntimeError("library unavailable")
        self.assertEqual(self._run(), 1)
        self.assertEqual(self._last()["status"], STATUS_FAILED)
        self.assertIsNone(self.resolve.call_args.kwargs["max_pages"])
        self.fetch.assert_not_called()
        self.resolve.side_effect = None
        self.assertEqual(self._run(), 0)
        self.assertEqual(self._last()["status"], STATUS_OK)

    def test_transient_error_then_short_transfer_retries_without_partial_files(self):
        self.fetch.side_effect = [RuntimeError("temporary"), _stream(length=20), _stream()]
        self.assertEqual(self._run(), 0)
        self.assertEqual(self._last()["attempts"], 3)
        self.assertEqual((self.out / "photo.jpg").read_bytes(), b"photo")
        self.assertEqual(sorted(p.name for p in self.out.iterdir()), ["manifest.jsonl", "photo.jpg"])

    def test_shared_video_with_no_filename_uses_mp4_and_never_saves(self):
        self.item.video_duration = 0
        self.fetch.return_value = _stream(b"video", None)
        self.assertEqual(self._run("--skip-photos"), 0)
        self.assertTrue((self.out / "dedup.mp4").exists())
        self.assertEqual(self.fetch.call_args.kwargs["album_key"], "album")
        self.assertEqual(self.fetch.call_args.kwargs["auth_key"], "auth")
        self.save.assert_not_called()
        self.lookup.assert_not_called()

    def test_raw_only_filters_before_library_changes(self):
        self.album.return_value = ([_item("jpeg"), self.item, _item("video", 5)], "auth")
        self.name.side_effect = ["ordinary.jpg", "photo.ARW"]
        self.fetch.return_value = _stream(RAW, "photo.ARW")
        self.assertEqual(self._run("--raw-only", "--sequential"), 0)
        self.save.assert_called_once_with(self.client, "album", ["shared-dedup"], "auth")
        self.assertEqual((self.out / "0001.arw").read_bytes(), RAW)
        self.assertEqual(self._last()["bytes"], len(RAW))

    def test_raw_only_recovers_name_from_numbered_preview(self):
        self.name.return_value = "IMG.ARW (1).jpg"
        self.fetch.return_value = _stream(RAW, "IMG.ARW")
        self.assertEqual(self._run("--raw-only"), 0)
        self.assertEqual(self.fetch.call_args.kwargs["expected_name"], "IMG.ARW")

    def test_missing_raw_metadata_fails_before_saving(self):
        self.name.side_effect = RuntimeError("no filename")
        self.assertEqual(self._run("--raw-only"), 1)
        self.save.assert_not_called()
        self.assertEqual(self._last()["status"], STATUS_FAILED)

    def test_raw_resume_recovers_previews_bad_headers_and_truncated_files(self):
        self.out.mkdir()
        for name, content in (("pic.ARW.jpg", b"preview"), ("bad.arw", b"fake"), ("short.arw", RAW[:8])):
            with self.subTest(name=name):
                (self.out / name).write_bytes(content)
                with Manifest(str(self.path)) as manifest:
                    manifest.append(
                        Record(
                            photo_id="dedup",
                            status=STATUS_OK,
                            filename=name,
                            bytes=len(RAW) if name == "short.arw" else len(content),
                        )
                    )
                self.fetch.return_value = _stream(RAW, "original.ARW")
                self.assertEqual(self._run("--raw-only"), 0)
                self.assertEqual((self.out / self._last()["filename"]).read_bytes(), RAW)
                self.assertEqual((self.out / name).read_bytes(), content)
        self.assertEqual(self.fetch.call_count, 3)
        self.assertEqual(self._run("--raw-only"), 0)
        self.assertEqual(self.fetch.call_count, 3)

    def test_bad_raw_and_size_mismatch_leave_only_a_failure_record(self):
        self.metadata.return_value = {
            "owned": types.SimpleNamespace(file_name="photo.ARW", size=len(RAW) + 1)
        }
        for body in (b"\xff\xd8\xffJPEG preview", b"<html>sign in", b"", RAW):
            with self.subTest(body=body):
                self.fetch.return_value = _stream(body, "photo.ARW")
                self.assertEqual(self._run("--raw-only", "--max-retries", "1"), 1)
                self.assertEqual(self._last()["status"], STATUS_FAILED)
                self.assertEqual(list(self.out.iterdir()), [self.path])

    def test_download_errors_redact_signed_urls(self):
        self.fetch.side_effect = requests.ConnectionError("https://example.org/?key=secret")
        self.assertEqual(self._run(), 1)
        self.assertEqual(self._last()["status"], STATUS_FAILED)
        self.assertNotIn("secret", self.stderr.getvalue() + self.path.read_text())

    def test_interrupt_closes_session_and_discards_partial_media(self):
        def interrupted():
            yield RAW
            raise KeyboardInterrupt

        response = Mock(headers={})
        response.iter_content.return_value = interrupted()
        self.fetch.return_value = nullcontext((response, "photo.ARW"))
        self.assertEqual(self._run("--raw-only"), 130)
        self.assertEqual(list(self.out.iterdir()), [])
        self.client.session.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
