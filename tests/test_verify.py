import os
import tempfile
import unittest

from gphotos_dl.state import STATUS_OK, STATUS_SUSPECT
from gphotos_dl.verify import (
    classify_fidelity,
    is_raw_filename,
    is_raw_preview,
    read_image_meta,
    validate_media_header,
)

try:
    from PIL import Image  # noqa: F401

    HAS_PIL = True
except Exception:
    HAS_PIL = False


class RawFilenameTests(unittest.TestCase):
    def test_only_final_extension_counts(self):
        self.assertTrue(is_raw_filename("holiday.001.ArW"))
        for name in ("DSC.ARW.jpg", "DSC.RAF.xmp", "DSC.ARW/IMG.jpg", "raw", "x.tiff"):
            with self.subTest(name=name):
                self.assertFalse(is_raw_filename(name))

    def test_preview_needs_both_extensions(self):
        for name in ("DSC.ARW.jpg", "DSC.ARW (1).jpg", "photo.nef.JPEG", "a.b.Cr3.webp"):
            with self.subTest(name=name):
                self.assertTrue(is_raw_preview(name))
        for name in ("DSC.ARW", "DSC.jpg", "DSC.ARW.xmp", "DSC.raw-edited.jpg"):
            with self.subTest(name=name):
                self.assertFalse(is_raw_preview(name))


class MediaHeaderTests(unittest.TestCase):
    def test_recognizes_camera_containers(self):
        little = b"II*\x00\x08\x00\x00\x00"
        big = b"MM\x00*\x00\x00\x00\x08"
        for ext, header in (
            ("ARW", little), ("NEF", big), ("DNG", little), ("DNG", big),
            ("CR2", b"II*\x00\x10\x00\x00\x00CR\x02\x00"),
            ("CR3", b"\x00\x00\x00\x18ftypcrx "),
            ("CRW", b"II\x1a\x00\x00\x00HEAPCCDR"),
            ("RAF", b"FUJIFILMCCD-RAW 0201"),
            ("RW2", b"IIU\x00\x18\x00\x00\x00"),
            ("ORF", b"IIRO\x08\x00\x00\x00"),
        ):
            with self.subTest(ext=ext, header=header):
                name = "image." + ext
                self.assertTrue(is_raw_filename(name))
                validate_media_header(header, name)

    def test_rejects_mismatched_and_short_raw_headers(self):
        for name, header in (
            ("photo.arw", b"\xff\xd8\xff\xe1\x00\x16Exif"),
            ("photo.DNG", b"\x89PNG\r\n\x1a\n"),
            ("photo.nef", b"II*\x00"),
            ("photo.CR2", b"II*\x00\x08\x00\x00\x00"),
            ("photo.CR3", b"\x00\x00\x00\x18ftypheic"),
            ("photo.RAF", b"MM\x00*\x00\x00\x00\x08"),
        ):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "RAW"):
                validate_media_header(header, name)

    def test_rejects_error_responses_for_any_media(self):
        for header in (
            b"", b"  \n", b"\xef\xbb\xbf <!DOCTYPE html>", b"\n<html>",
            b'{"error":"denied"}', b" [1,2]", b")]}'\n[]", b"Access denied", b"503 error",
        ):
            with self.subTest(header=header), self.assertRaises(ValueError):
                validate_media_header(header, "movie.mp4")

    def test_other_media_need_no_fixed_signature(self):
        validate_media_header(b"photo", "photo.jpg")
        validate_media_header(b"video", "movie.mp4")
        validate_media_header(b"\xff\xd8\xff\xe0", "photo.jpg")


class ClassifyTests(unittest.TestCase):
    def test_small_and_no_exif_is_suspect(self):
        self.assertEqual(
            classify_fidelity(1200, 1600, has_exif=False, max_edge=1600),
            STATUS_SUSPECT,
        )

    def test_small_but_has_exif_is_ok(self):
        self.assertEqual(
            classify_fidelity(1200, 1600, has_exif=True, max_edge=1600), STATUS_OK
        )

    def test_large_is_ok_even_without_exif(self):
        self.assertEqual(
            classify_fidelity(4000, 3000, has_exif=False, max_edge=1600), STATUS_OK
        )

    def test_unknown_dimensions_never_suspect(self):
        self.assertEqual(
            classify_fidelity(None, None, has_exif=False, max_edge=1600), STATUS_OK
        )

    def test_unknown_exif_is_ok(self):
        self.assertEqual(
            classify_fidelity(800, 600, has_exif=None, max_edge=1600), STATUS_OK
        )


class ReadMetaTests(unittest.TestCase):
    def test_missing_file_returns_unknowns(self):
        self.assertEqual(read_image_meta("/no/such/file.jpg"), (None, None, None))

    @unittest.skipUnless(HAS_PIL, "Pillow not installed")
    def test_reads_dimensions(self):
        from PIL import Image

        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "x.jpg")
            Image.new("RGB", (320, 240), "blue").save(path)
            w, h, has_exif = read_image_meta(path)
            self.assertEqual((w, h), (320, 240))
            self.assertIn(has_exif, (False, True, None))


if __name__ == "__main__":
    unittest.main()
