# Maintainer notes

Start with the [CLI quick start](README.md). A probe checks album access
without saving photos. A download can add photos to the signed-in account and
leave them there, even if the local download fails.

## Where to look

- `gphotos_dl/cli.py` selects the API path when the caller supplies `--cookies`.
  Older commands can still pass `--api`.
- `gphotos_dl/api_download.py` filters the album, saves selected photos to the
  library, then validates and records each download.
- `gphotos_dl/gpwc_api.py` handles Google Photos requests. Google can change
  this internal API. Check the gpwc revision in `pyproject.toml` when debugging
  album pagination, shared filenames or library lookups.
- `gphotos_dl/verify.py` checks file headers. Several RAW formats share a TIFF
  header, so a successful check alone can't prove the original is intact.
- `gphotos_dl/state.py` manages filenames and resume records. The latest
  `manifest.jsonl` record for each item takes precedence. Keep the manifest
  with its downloads.

## Checks

After installing the package, run `python -m unittest discover -s tests -t . -v`.
For a live read-only check, use `--api-probe` as shown in the README. The probe
doesn't verify that Google will return a RAW original.

Browser downloads are legacy and unverified. The
[original design](docs/superpowers/specs/2026-06-23-gphotos-album-downloader-design.md)
describes that version.
