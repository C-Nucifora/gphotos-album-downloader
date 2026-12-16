import io
import unittest
import warnings
from unittest.mock import MagicMock, Mock, mock_open, patch

import requests
from gpwc import Client, payloads
from gpwc.models import ApiResponse
from gpwc.parser import AlbumItem, parse_response_data

from gphotos_dl import gpwc_api as api


def _client(*replies):
    """Run gpwc's payloads and parsers against abbreviated RPC replies."""
    client = MagicMock(spec=Client)
    client.session = Mock()
    client.sent = []
    replies = iter(replies)

    def send(batch):
        (payload,) = batch
        client.sent.append(payload)
        raw = next(replies)
        data = parse_response_data(payload.rpcid, raw) if payload.parse_response else raw
        return [ApiResponse(payload.rpcid, data, raw is not None, payload.payload_id)]

    client.send_api_request.side_effect = send
    return client


def _response(status=200, **headers):
    response = requests.Response()
    response.status_code = status
    response.headers.update(headers)
    response.raw = io.BytesIO(b"original bytes")
    return response


class ParseShareUrlTests(unittest.TestCase):
    def test_full_share_url(self):
        album, key = api.parse_share_url(
            "https://photos.google.com/share/AF1QipTOKEN/photo/AF1QipX?key=MYKEY"
        )
        self.assertEqual(album, "AF1QipTOKEN")
        self.assertEqual(key, "MYKEY")

    def test_album_only(self):
        album, key = api.parse_share_url("https://photos.google.com/share/AF1QipTOKEN?key=MYKEY")
        self.assertEqual(album, "AF1QipTOKEN")
        self.assertEqual(key, "MYKEY")

    def test_no_key(self):
        album, key = api.parse_share_url("https://photos.google.com/share/AF1QipTOKEN")
        self.assertEqual(album, "AF1QipTOKEN")
        self.assertIsNone(key)

    def test_account_link_and_encoded_key(self):
        url = "https://photos.google.com/u/2/share/a-b_c/photo/p/?x=1&key=a%2Bb"
        self.assertEqual(api.parse_share_url(url), ("a-b_c", "a+b"))

    def test_not_a_share_url(self):
        for url in (
            "https://photos.google.com/photo/p",
            "https://photos.google.com/share/a/unrelated",
            "http://photos.google.com/share/a",
            "https://photos.google.com.example.org/share/a?key=private",
            "https://photos.google.com@elsewhere.example/share/a",
        ):
            with self.subTest(url=url):
                self.assertEqual(api.parse_share_url(url), (None, None))

    @patch("requests.get")
    def test_short_link_follows_only_a_photos_share_redirect(self, get):
        short = "https://photos.app.goo.gl/token"
        full = "https://photos.google.com/share/a?key=key"
        get.return_value = _response(302, Location=full)
        self.assertEqual(api.expand_share_url(short, 7), full)
        get.assert_called_once_with(short, allow_redirects=False, stream=True, timeout=7)
        self.assertTrue(get.return_value.raw.closed)
        get.return_value = _response(302, Location="https://other.example/share/a")
        with self.assertRaises(ValueError):
            api.expand_share_url(short, None)
        self.assertEqual(get.call_count, 2)


class ItemKindTests(unittest.TestCase):
    def test_video(self):
        for duration in (0, 1234):
            item = AlbumItem.from_data(["key", {"76647426": [duration]}])
            self.assertEqual(api.item_kind(item), "video")

    def test_photo(self):
        self.assertEqual(api.item_kind(AlbumItem.from_data(["key"])), "photo")

    def test_motion_photo_counts_as_photo(self):
        item = AlbumItem.from_data(["key", {"146008172": [None, 500]}])
        self.assertEqual(api.item_kind(item), "photo")


class ClientTests(unittest.TestCase):
    @patch("requests.Session.request")
    def test_unrelated_sessions_are_removed_from_the_cookie_jar(self, request):
        data = (
            "# Netscape HTTP Cookie File\n"
            ".google.com\tTRUE\t/\tTRUE\t0\tSID\ttest\n"
            "photos.google.com\tFALSE\t/\tTRUE\t0\tphoto\ttest\n"
            ".example.org\tTRUE\t/\tTRUE\t0\tunrelated\ttest\n"
        )
        request.return_value.text = (
            '<script data-id="_gd">window.WIZ_global_data = {"oPEP7c":"test"};</script>'
        )
        with patch("builtins.open", mock_open(read_data=data)):
            client = api.build_client("test.txt")
        self.addCleanup(client.session.close)
        self.assertCountEqual(client.session.cookies.keys(), ["SID", "photo"])

    @patch("requests.Session.request")
    @patch.object(Client, "load_cookies_from_file", return_value={})
    def test_first_request_uses_selected_account_and_timeout(self, load, request):
        url = "https://photos.google.com/u/2/"
        request.return_value.url = url
        request.return_value.text = (
            '<script data-id="_gd">window.WIZ_global_data = {"oPEP7c":"test"};</script>'
        )
        client = api.build_client("cookies.txt", account_index=2, timeout=9)
        self.addCleanup(client.session.close)
        self.assertEqual(request.call_args.args, ("GET", url))
        self.assertEqual(request.call_args.kwargs["timeout"], 9)

    @patch("requests.Session.request")
    def test_invalid_cookie_fields_stay_out_of_errors_and_warnings(self, request):
        data = "# Netscape HTTP Cookie File\n.invalid\tTRUE\t/\tTRUE\tprivate-expiry\tkey\tprivate-value\n"
        with (
            patch("builtins.open", mock_open(read_data=data)),
            warnings.catch_warnings(record=True) as caught,
        ):
            warnings.simplefilter("always")
            with self.assertRaisesRegex(RuntimeError, "cookies.txt") as error:
                api.build_client("cookies.txt")
        request.assert_not_called()
        self.assertNotIn("private-", str(error.exception))
        for warning in caught:
            self.assertNotIn("private-", str(warning.message))


class AlbumTests(unittest.TestCase):
    def test_short_last_page_cannot_hide_an_incomplete_album(self):
        album = ["album"] + [None] * 20 + [300]
        first = [None, [["a"]], "next", album]
        with self.assertRaisesRegex(RuntimeError, "Incomplete album"):
            api.enumerate_album(_client(first, []), "album", None)
        items, _ = api.enumerate_album(_client(first), "album", None, limit=1)
        self.assertEqual([item.media_key for item in items], ["a"])

    def test_reuses_page_auth_key_unless_supplied_and_stops_at_limit(self):
        album = ["album"] + [None] * 18 + ["from-page"]
        for supplied in (None, "from-link"):
            with self.subTest(supplied=supplied):
                client = _client([None, [["a"]], "next", album], [None, [["b"], ["c"]], "more"])
                items, key = api.enumerate_album(client, "album", supplied, limit=2)
                self.assertEqual([item.media_key for item in items], ["a", "b"])
                self.assertEqual(key, supplied or "from-page")
                self.assertEqual(
                    [p.data for p in client.sent],
                    [
                        ["album", None, None, supplied],
                        ["album", "next", None, key],
                    ],
                )

    def test_empty_album_needs_explicit_zero_count(self):
        album = ["album"] + [None] * 20 + [0]
        self.assertEqual(api.enumerate_album(_client([None, [], None, album]), "a", None), ([], None))
        with self.assertRaisesRegex(RuntimeError, "No readable"):
            api.enumerate_album(_client([]), "a", None)

    def test_repeated_page_tokens_raise(self):
        album = [None, [], "next"]
        library = [[], "next"]
        with self.assertRaisesRegex(RuntimeError, "repeated"):
            api.enumerate_album(_client(album, album), "a", None)
        with self.assertRaisesRegex(RuntimeError, "repeated"):
            api.resolve_owned_by_dedup(_client(library, library), ["missing"])

    def test_failed_save_is_not_treated_as_success(self):
        client = _client(None)
        with self.assertRaisesRegex(RuntimeError, "SaveSharedMediaToLibrary"):
            api.save_shared_to_library(client, "album", ["shared"], "auth")
        self.assertEqual(client.sent[0].data, [["shared"], "auth", "album"])

    def test_shared_filename_requires_matching_metadata(self):
        item = AlbumItem.from_data(["shared", None, None, "id"])
        row = ["shared", None, "photo.ARW"] + [None] * 8
        client = _client([row + ["id"]], [row + ["other"]], [[]])
        self.assertEqual(api.shared_filename(client, item, "auth"), "photo.ARW")
        self.assertEqual(client.sent[0].data, payloads.GetItemInfoExt("shared", "auth").data)
        for reason in ("different", "filename"):
            with self.assertRaisesRegex(RuntimeError, reason):
                api.shared_filename(client, item, "auth")


class LibraryTests(unittest.TestCase):
    def test_failed_lookup_does_not_count_as_an_empty_library(self):
        with self.assertRaisesRegex(RuntimeError, "GetRemoteMatchesByHash"):
            api.find_existing(_client(None), ["a" * 27])

    def test_hash_query_deduplicates_prefixes_but_only_accepts_exact_matches(self):
        prefix = "a" * 25 + "-_"
        key = prefix + ":1"
        client = _client(
            [
                [
                    [prefix, ["owned", None, None, key]],
                    [prefix, ["edit", None, None, prefix + ":2"]],
                    [prefix, [None, None, None, prefix + ":3"]],
                ]
            ]
        )
        self.assertEqual(api.find_existing(client, ["invalid"]), {})
        self.assertEqual(api.find_existing(client, [key, prefix + ":3", "invalid"]), {key: "owned"})
        self.assertEqual([p.data for p in client.sent], [payloads.GetRemoteMatchesByHash([prefix]).data])

    def test_library_scan_stops_at_first_exact_match(self):
        client = _client([[["wrong", None, None, "id:2"]], "next"], [[["owned", None, None, "id"]], "more"])
        self.assertEqual(api.resolve_owned_by_dedup(client, ["id"]), {"id": "owned"})
        self.assertEqual(client.sent[1].data, payloads.GetLibraryPageByUploadedDate("next").data)

    def test_metadata_follows_media_keys_even_when_results_are_reordered(self):
        rows = [["b", [None, None, None, "b.ARW"]], ["a", [None, None, None, "a.NEF"]]]
        metadata = api.original_metadata(_client([[None, rows]]), ["a", "b"])
        self.assertEqual(metadata["a"].file_name, "a.NEF")
        self.assertEqual(metadata["b"].file_name, "b.ARW")


class DownloadTests(unittest.TestCase):
    url = "https://lh3.googleusercontent.com/file"
    row = ["owned", None, None, "id"]

    def test_redirect_must_stay_on_a_google_download_host(self):
        for location in ("/another", "https://lh4.googleusercontent.com/original"):
            response = _response(302, Location=location)
            response.url = self.url
            api._check_redirect(response)
        for location in ("http://photos.google.com/photo", "https://example.com/login"):
            response = _response(302, Location=location)
            response.url = self.url
            with self.assertRaisesRegex(RuntimeError, "host"):
                api._check_redirect(response)
            self.assertTrue(response.raw.closed)

    def test_streams_original_url_and_prefers_encoded_filename_in_either_order(self):
        plain = 'filename="fallback.jpg"'
        encoded = "filename*=UTF-8''caf%C3%A9%201.ARW"
        for first, last in ((plain, encoded), (encoded, plain)):
            with self.subTest(first=first):
                client = _client([self.row, self.url + "=preview"] + [None] * 5 + [self.url])
                response = _response(**{"Content-Disposition": f"attachment; {first}; {last}"})
                client.session.get.return_value = response
                with api.fetch_original(client, "owned", dedup_key="id", raw_only=True) as (stream, name):
                    self.assertEqual(name, "café 1.ARW")
                    self.assertIs(stream, response)
                    self.assertEqual(stream.raw.tell(), 0)
                    self.assertEqual(next(stream.iter_content(8)), b"original")
                client.session.get.assert_called_once_with(self.url, stream=True)
                self.assertTrue(response.raw.closed)

    def test_shared_video_uses_album_credentials_and_gpwc_video_url(self):
        row = ["shared", [self.url], None, "id"] + [None] * 11 + [{"76647426": [0]}]
        client = _client([row])
        client.session.get.return_value = _response()
        with api.fetch_original(
            client, "shared", dedup_key="id", album_key="album", auth_key="key", expected_name="clip.mov"
        ) as (_, name):
            self.assertEqual(name, "clip.mov")
        self.assertEqual(client.sent[0].data, payloads.GetItemInfo("shared", "album", "key").data)
        client.session.get.assert_called_once_with(self.url + "=dv", stream=True)

    def test_rejects_bad_metadata_before_downloading(self):
        for info in (
            [["owned", None, None, "other"], self.url],
            [self.row + [None] * 8 + [[20]], self.url],
            [self.row, None],
            [self.row, "http://google.com/file"],
            [self.row, "https://googleusercontent.com.other.example/file"],
        ):
            with self.subTest(info=info):
                client = _client(info)
                with self.assertRaises(RuntimeError), api.fetch_original(client, "owned", dedup_key="id"):
                    self.fail("unexpected download")
                client.session.get.assert_not_called()

    def test_rejects_partial_downloads_and_error_pages_and_closes_stream(self):
        for status, mime, error in (
            (206, "image/jpeg", RuntimeError),
            (403, "application/octet-stream", RuntimeError),
            (200, "Text/HTML; charset=utf-8", ValueError),
            (200, "application/json", ValueError),
        ):
            with self.subTest(status=status, mime=mime):
                client = _client([self.row, self.url])
                response = _response(status, **{"Content-Type": mime})
                client.session.get.return_value = response
                with self.assertRaises(error), api.fetch_original(client, "owned", dedup_key="id"):
                    self.fail("unexpected download")
                self.assertTrue(response.raw.closed)

    def test_raw_metadata_supplies_name_but_cannot_disguise_previews(self):
        self.assertEqual(api._download_name("download", "DSC.ARW", raw_only=True), "DSC.ARW")
        self.assertEqual(api._download_name(None, "DSC.ARW.jpg", raw_only=False), "DSC.ARW")
        self.assertEqual(api._download_name("download", "DSC.ARW (1).jpg", raw_only=False), "DSC.ARW")
        for suggested, expected, raw_only in (
            ("DSC.ARW.jpg", None, False),
            ("DSC.jpg", "DSC.ARW", False),
            ("DSC.jpg", None, True),
            (None, None, True),
        ):
            with self.subTest(suggested=suggested, expected=expected), self.assertRaises(ValueError):
                api._download_name(suggested, expected, raw_only=raw_only)


if __name__ == "__main__":
    unittest.main()
