import errno
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gphotos_dl.state import (
    STATUS_FAILED,
    STATUS_OK,
    STATUS_SUSPECT,
    Manifest,
    Record,
    atomic_download,
    build_name,
    dedupe_filename,
    tidy_stem,
)


class DownloadTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dest = Path(tmp.name, "image.jpg")

    def test_publishes_only_after_success(self):
        with atomic_download(self.dest) as fh:
            fh.write(b"photo")
            self.assertFalse(self.dest.exists())
        self.assertEqual(self.dest.read_bytes(), b"photo")
        self.assertEqual(list(self.dest.parent.iterdir()), [self.dest])

    def test_interrupted_and_empty_downloads_leave_nothing(self):
        with self.assertRaises(KeyboardInterrupt):
            with atomic_download(self.dest) as fh:
                fh.write(b"partial")
                raise KeyboardInterrupt
        with self.assertRaisesRegex(OSError, "empty"):
            with atomic_download(self.dest):
                pass
        self.assertEqual(list(self.dest.parent.iterdir()), [])

    def test_destination_created_during_transfer_survives(self):
        with self.assertRaises(FileExistsError):
            with atomic_download(self.dest) as fh:
                fh.write(b"new")
                self.dest.write_bytes(b"existing")
        self.assertEqual(self.dest.read_bytes(), b"existing")
        self.assertEqual(list(self.dest.parent.iterdir()), [self.dest])

    @unittest.skipIf(os.name == "nt", "Windows uses rename")
    def test_no_hard_link_support(self):
        unsupported = OSError(errno.ENOTSUP, "no hard links")
        with patch("gphotos_dl.state.os.link", side_effect=unsupported):
            with patch("gphotos_dl.state.shutil.copyfileobj", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    with atomic_download(self.dest) as fh:
                        fh.write(b"photo")
                self.assertEqual(list(self.dest.parent.iterdir()), [])
            with atomic_download(self.dest) as fh:
                fh.write(b"photo")
            with self.assertRaises(FileExistsError):
                with atomic_download(self.dest) as fh:
                    fh.write(b"new")
        self.assertEqual(self.dest.read_bytes(), b"photo")

    @unittest.skipIf(os.name == "nt", "Windows uses rename")
    def test_failed_copy_leaves_replacement_alone(self):
        def replace_then_fail(source, output):
            self.dest.unlink()
            self.dest.write_bytes(b"replacement")
            raise OSError("copy interrupted")

        unsupported = OSError(errno.ENOTSUP, "no hard links")
        with patch("gphotos_dl.state.os.link", side_effect=unsupported), \
                patch("gphotos_dl.state.shutil.copyfileobj", side_effect=replace_then_fail):
            with self.assertRaisesRegex(OSError, "copy interrupted"):
                with atomic_download(self.dest) as fh:
                    fh.write(b"photo")
        self.assertEqual(self.dest.read_bytes(), b"replacement")


class TidyStemTests(unittest.TestCase):
    def test_spaces_and_copy_suffix(self):
        self.assertEqual(tidy_stem("IMG 1234 (1)"), "IMG_1234")

    def test_illegal_chars_removed(self):
        self.assertEqual(tidy_stem("a/b:c name"), "abc_name")

    def test_collapses_repeated_separators(self):
        self.assertEqual(tidy_stem("photo___name"), "photo_name")

    def test_empty_falls_back(self):
        self.assertEqual(tidy_stem("   "), "image")

    def test_dotted_names_preserved(self):
        self.assertEqual(tidy_stem("a.b.c"), "a.b.c")


class BuildNameTests(unittest.TestCase):
    def test_cleanup(self):
        self.assertEqual(
            build_name("IMG 1234 (1).JPG", photo_id="X", cleanup=True), "IMG_1234.jpg"
        )

    def test_prefix_verbatim_no_cleanup(self):
        self.assertEqual(
            build_name("IMG_1234.JPG", photo_id="X", prefix="uqr-"), "uqr-IMG_1234.jpg"
        )

    def test_sequential(self):
        self.assertEqual(
            build_name("whatever.mov", photo_id="X", sequential=True, seq_index=7),
            "0007.mov",
        )

    def test_sequential_with_prefix(self):
        self.assertEqual(
            build_name(
                "x.jpg", photo_id="X", prefix="uqr-", sequential=True, seq_index=3
            ),
            "uqr-0003.jpg",
        )

    def test_cleanup_with_prefix(self):
        self.assertEqual(
            build_name("My Photo (2).PNG", photo_id="X", cleanup=True, prefix="a_"),
            "a_My_Photo.png",
        )

    def test_empty_suggested_uses_photo_id_and_default_ext(self):
        self.assertEqual(
            build_name("", photo_id="AF1", default_ext=".mp4"), "AF1.mp4"
        )

    def test_server_filename_cannot_escape_output_directory(self):
        for suggested in ("../../photo.jpg", "/tmp/photo.jpg", r"..\..\photo.jpg"):
            with self.subTest(suggested=suggested):
                self.assertEqual(build_name(suggested, photo_id="X"), "photo.jpg")

    def test_windows_drive_and_stream_names(self):
        for suggested in ("D:photo.jpg", "photo.jpg:stream"):
            with self.subTest(suggested=suggested):
                self.assertNotIn(":", build_name(suggested, photo_id="X"))

    def test_unsafe_prefix_is_rejected(self):
        for prefix in ("../", "/tmp/", "..\\", "D:"):
            with self.subTest(prefix=prefix):
                with self.assertRaises(ValueError):
                    build_name("photo.jpg", photo_id="X", prefix=prefix)


class DedupeTests(unittest.TestCase):
    def test_free_name_unchanged(self):
        self.assertEqual(dedupe_filename("a.jpg", set()), "a.jpg")

    def test_collision_appends_counter(self):
        self.assertEqual(dedupe_filename("a.jpg", {"a.jpg"}), "a (1).jpg")

    def test_multiple_collisions(self):
        used = {"a.jpg", "a (1).jpg"}
        self.assertEqual(dedupe_filename("a.jpg", used), "a (2).jpg")

    def test_case_insensitive(self):
        self.assertEqual(dedupe_filename("A.JPG", {"a.jpg"}), "A (1).JPG")

    def test_unicode_normalization(self):
        self.assertEqual(dedupe_filename("Café.jpg", {"CAFE\u0301.JPG"}), "Café (1).jpg")


class ManifestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "manifest.jsonl")

    def tearDown(self):
        self.tmp.cleanup()

    def test_append_then_reload(self):
        with Manifest(self.path) as m:
            m.append(Record(photo_id="AAA", status=STATUS_OK, filename="a.jpg"))
            m.append(Record(photo_id="BBB", status=STATUS_FAILED))

        m2 = Manifest(self.path)
        self.assertEqual(m2.status_of("AAA"), STATUS_OK)
        self.assertEqual(m2.status_of("BBB"), STATUS_FAILED)
        self.assertIn("a.jpg", m2.used_filenames)

    def test_should_skip_rules(self):
        with Manifest(self.path) as m:
            m.append(Record(photo_id="ok", status=STATUS_OK))
            m.append(Record(photo_id="sus", status=STATUS_SUSPECT))
            m.append(Record(photo_id="fail", status=STATUS_FAILED))

        m2 = Manifest(self.path)
        self.assertTrue(m2.should_skip("ok"))
        self.assertFalse(m2.should_skip("new"))
        self.assertTrue(m2.should_skip("sus"))
        self.assertFalse(m2.should_skip("sus", retry_suspect=True))
        self.assertTrue(m2.should_skip("fail"))
        self.assertFalse(m2.should_skip("fail", retry_failed=True))

    def test_last_record_wins(self):
        with Manifest(self.path) as m:
            m.append(Record(photo_id="X", status=STATUS_FAILED))
            m.append(Record(photo_id="X", status=STATUS_OK, filename="x.jpg"))
        m2 = Manifest(self.path)
        self.assertEqual(m2.status_of("X"), STATUS_OK)
        self.assertEqual(m2.filename_of("X"), "x.jpg")
        self.assertIsNone(m2.filename_of("absent"))
        self.assertTrue(m2.should_skip("X"))

    def test_reserve_filename_avoids_collision(self):
        m = Manifest(self.path)
        first = m.reserve_filename("photo.jpg")
        second = m.reserve_filename("photo.jpg")
        self.assertEqual(first, "photo.jpg")
        self.assertEqual(second, "photo (1).jpg")
        self.assertEqual(m.reserve_filename("Photo (2).jpg"), "Photo (2).jpg")
        self.assertEqual(m.reserve_filename("PHOTO.JPG"), "PHOTO (3).JPG")

    def test_manifest_and_directories_block_names_without_consuming_numbers(self):
        Path(self.tmp.name, "album.jpg").mkdir()
        m = Manifest(self.path, scan_dir=self.tmp.name)
        self.assertEqual(m.reserve("first.jpg", photo_id="1", sequential=True), "0001.jpg")
        self.assertEqual(m.reserve_filename("MANIFEST.JSONL"), "MANIFEST (1).JSONL")
        self.assertEqual(m.reserve_filename("album.jpg"), "album (1).jpg")

    def test_dangling_symlink_blocks_name_and_cannot_satisfy_resume(self):
        link = Path(self.tmp.name, "link.jpg")
        target = Path(self.tmp.name, "other.jpg")
        link.symlink_to(target)
        with Manifest(self.path, scan_dir=self.tmp.name) as m:
            self.assertEqual(m.reserve("first.jpg", photo_id="1", sequential=True), "0001.jpg")
            self.assertEqual(m.reserve_filename("link.jpg"), "link (1).jpg")
            m.append(Record(photo_id="other", status=STATUS_OK, filename="link.jpg", bytes=4))
            target.write_bytes(b"abcd")
            self.assertFalse(m.should_skip("other"))

    def test_manifest_symlink_cannot_redirect_append(self):
        target = Path(self.tmp.name, "other")
        target.write_bytes(b"existing")
        with Manifest(self.path) as m:
            Path(self.path).symlink_to(target)
            with self.assertRaises(OSError):
                m.append(Record(photo_id="new", status=STATUS_OK))
        with self.assertRaises(OSError):
            Manifest(self.path)
        self.assertEqual(target.read_bytes(), b"existing")

    def test_reserve_sequential_increments(self):
        m = Manifest(self.path)
        a = m.reserve("first.jpg", photo_id="1", sequential=True)
        b = m.reserve("second.mov", photo_id="2", sequential=True)
        self.assertEqual(a, "0001.jpg")
        self.assertEqual(b, "0002.mov")

    def test_reserve_cleanup_and_prefix(self):
        m = Manifest(self.path)
        name = m.reserve("My Pic (1).JPG", photo_id="1", cleanup=True, prefix="uqr-")
        self.assertEqual(name, "uqr-My_Pic.jpg")

    def test_targets_selects_failed_and_suspect(self):
        with Manifest(self.path) as m:
            m.append(Record(photo_id="ok1", status=STATUS_OK, url="u/ok1", filename="a.jpg"))
            m.append(Record(photo_id="f1", status=STATUS_FAILED, url="u/f1", media_type="video"))
            m.append(Record(photo_id="s1", status=STATUS_SUSPECT, url="u/s1"))
            m.append(Record(photo_id="f2", status=STATUS_FAILED))  # no url -> excluded

        m2 = Manifest(self.path)
        default = m2.targets()
        self.assertEqual([t["photo_id"] for t in default], ["f1"])
        self.assertEqual(default[0]["url"], "u/f1")
        self.assertEqual(default[0]["media_type"], "video")

        with_suspect = m2.targets(retry_suspect=True)
        self.assertEqual([t["photo_id"] for t in with_suspect], ["f1", "s1"])

    def test_targets_preserves_album_order(self):
        with Manifest(self.path) as m:
            m.append(Record(photo_id="b", status=STATUS_FAILED, url="u/b"))
            m.append(Record(photo_id="a", status=STATUS_FAILED, url="u/a"))
        m2 = Manifest(self.path)
        self.assertEqual([t["photo_id"] for t in m2.targets()], ["b", "a"])

    def test_scan_dir_seeds_used_filenames(self):
        # A file landed on disk but its record was never appended (crash window).
        with open(os.path.join(self.tmp.name, "orphan.jpg"), "w") as fh:
            fh.write("x")
        m = Manifest(self.path, scan_dir=self.tmp.name)
        # The manifest file itself must not be treated as a reserved photo name.
        self.assertIn("orphan.jpg", m.used_filenames)
        self.assertNotIn(os.path.basename(self.path), m.used_filenames)
        # Reserving the same name now avoids overwriting the orphan.
        self.assertEqual(m.reserve_filename("orphan.jpg"), "orphan (1).jpg")

    def test_tolerates_torn_final_line(self):
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write(Record(photo_id="AAA", status=STATUS_OK).to_json() + "\n")
            fh.write('{"photo_id": "BBB", "status":')  # truncated by a hard kill
        m = Manifest(self.path)
        self.assertEqual(m.status_of("AAA"), STATUS_OK)
        self.assertIsNone(m.status_of("BBB"))

    def test_append_after_torn_line_survives_reload(self):
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write('{"photo_id": "torn", "status":')
        with Manifest(self.path) as m:
            m.append(Record(photo_id="new", status=STATUS_OK))
        self.assertEqual(Manifest(self.path).status_of("new"), STATUS_OK)

    def test_bad_rows_and_torn_utf8_do_not_hide_good_records(self):
        Path(self.path).write_bytes(
            b'{"photo_id":"first","status":"ok"}\n'
            b'null\n[]\n{"photo_id":[],"status":"ok"}\n'
            b'{"photo_id":"first","status":[]}\n'
            b'{"photo_id":"bad","status":"ok","filename":[]}\n'
            b'{"photo_id":"broken","filename":"\xf0\x9f'
        )
        with Manifest(self.path) as m:
            m.append(Record(photo_id="last", status=STATUS_OK, filename="café.jpg"))
        m = Manifest(self.path)
        self.assertEqual(m.counts(), {STATUS_OK: 2})
        self.assertEqual(m.status_of("first"), STATUS_OK)
        self.assertEqual(m.filename_of("last"), "café.jpg")

    def test_resume_redownloads_missing_or_truncated_file(self):
        with Manifest(self.path) as m:
            m.append(Record(photo_id="photo", status=STATUS_OK, filename="a.jpg", bytes=4))
        m = Manifest(self.path, scan_dir=self.tmp.name)
        self.assertFalse(m.should_skip("photo"))
        with open(os.path.join(self.tmp.name, "a.jpg"), "wb") as fh:
            fh.write(b"ab")
        self.assertFalse(m.should_skip("photo"))
        with open(os.path.join(self.tmp.name, "a.jpg"), "wb") as fh:
            fh.write(b"abcd")
        self.assertTrue(m.should_skip("photo"))


if __name__ == "__main__":
    unittest.main()
