"""Exercise the CLI and gpwc together, replacing only the HTTP transport."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs

import requests
from gpwc import payloads

from gphotos_dl.cli import main


def _response(body):
    response = requests.Response()
    response.status_code = 200
    response.raw = io.BytesIO(body)
    response.headers["Content-Length"] = str(len(body))
    return response


class AlbumDownloadTests(unittest.TestCase):
    def test_raw_only_saves_and_downloads_the_library_original_once(self):
        home = b"""<script data-id="_gd">window.WIZ_global_data = {
            "oPEP7c":"test", "FdrFJe":"sid", "cfb2h":"build", "SNlM0e":"token", "Im6cmf":"/photos"
        };</script>"""
        original = "https://lh3.googleusercontent.com/original"
        raw = b"II*\x00\x08\x00\x00\x00camera data"
        digest = "a" * 27
        shared = ["shared", None, None, digest]
        owned = ["owned", None, None, digest]
        metadata = [None, None, None, "DSC1234.ARW"] + [None] * 5 + [len(raw)]
        album = payloads.GetAlbumPage("album", auth_key="key")
        jpeg = payloads.GetItemInfoExt("jpeg", "key")
        replies = {
            album: [None, [shared, ["jpeg", None, None, "other"]]],
            payloads.GetItemInfoExt("shared", "key"): [["shared", None, "preview.ARW.jpg"]],
            jpeg: [["jpeg", None, "ordinary.jpg"]],
            payloads.GetRemoteMatchesByHash([digest]): [[]],
            payloads.SaveSharedMediaToLibrary("album", ["shared"], "key"): [],
            payloads.GetLibraryPageByUploadedDate(): [[owned]],
            payloads.GetBatchMediaInfo(["owned"]): [[None, [["owned", metadata]]]],
            payloads.GetItemInfo("owned"): [owned, original + "=preview"] + [None] * 5 + [original],
        }
        calls = []

        def send(request, **kwargs):
            if request.url == "https://photos.google.com/":
                return _response(home)
            if request.url == original:
                calls.append(original)
                return _response(raw)
            # Echo gpwc's per-request ID so its real parser decodes the reply.
            rpc, data, _, tag = json.loads(parse_qs(request.body)["f.req"][0])[0][0]
            args = json.loads(data)
            calls.append((rpc, args))
            reply = next(value for p, value in replies.items() if p.rpcid == rpc and p.data == args)
            frame = [["wrb.fr", rpc, json.dumps(reply), None, None, None, tag]]
            return _response(json.dumps(frame).encode())

        with tempfile.TemporaryDirectory() as tmp, patch.object(requests.Session, "send", side_effect=send):
            cookies = Path(tmp, "cookies.txt")
            cookies.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
            out = Path(tmp, "downloads")
            argv = [
                "https://photos.google.com/share/album?key=key",
                "--cookies",
                str(cookies),
                "--raw-only",
                "--out",
                str(out),
            ]
            with redirect_stderr(io.StringIO()) as log:
                self.assertEqual(main(argv), 0, log.getvalue())
                self.assertCountEqual(calls, [(p.rpcid, p.data) for p in replies] + [original])
                self.assertEqual((out / "DSC1234.arw").read_bytes(), raw)
                calls.clear()
                self.assertEqual(main(argv), 0, log.getvalue())
                self.assertEqual(calls, [(p.rpcid, p.data) for p in (album, jpeg)])
            self.assertCountEqual([p.name for p in out.iterdir()], ["DSC1234.arw", "manifest.jsonl"])
