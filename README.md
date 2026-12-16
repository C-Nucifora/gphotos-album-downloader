# Google Photos album downloader

[![CI](https://github.com/C-Nucifora/gphotos-album-downloader/actions/workflows/ci.yml/badge.svg)](https://github.com/C-Nucifora/gphotos-album-downloader/actions/workflows/ci.yml)

Download photos, camera RAW files and videos from a shared Google Photos album.
Once you have `cookies.txt`, use the `gphotos-dl` CLI with `--cookies`. It talks
to Google Photos through [gpwc](https://github.com/xob0t/google_photos_web_client)
without opening a browser. Google can change this unofficial web API.

## Install

You'll need Git and Python 3.10 or newer. The package includes a pinned
dependency on gpwc.

```sh
git clone https://github.com/C-Nucifora/gphotos-album-downloader.git
cd gphotos-album-downloader
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
```

## Check album access

Use a Netscape-format `cookies.txt` from a Google account that can open the
album. If you need one, follow [gpwc's cookie export instructions](https://github.com/xob0t/google_photos_web_client/blob/3ad4336b7c28b0562a473291b3eb0226ec82cd76/README.md#proper-way-to-extract-the-cookies).
**Keep the file private.** It can give someone access to your Google account.
Store it outside the repository and never send it with a bug report. Anyone
you share this tool with should use their own cookies.

Replace the URL and cookie path below. Use the full sharing link, including
`?key=...` if present. The CLI also tries to expand `photos.app.goo.gl` links.

```sh
gphotos-dl "https://photos.google.com/share/...?key=..." --cookies /path/to/cookies.txt --api-probe
```

This read-only check lists album counts without downloading files or changing
your library. Add `--raw-only` to the probe to count likely RAW photos by name.
The CLI uses the account number in `photos.google.com/u/N/` or account `0`
if the link has no number. Use `--account-index N` to override it.

## Download RAW photos

**Photo downloads can use Google storage.** For each selected photo, the CLI
looks for a copy in your personal Google Photos library. If it can't find one,
it saves a copy there before downloading it. The copy stays in your library.
With `--cookies`, the CLI never deletes photos or empties Trash.

```sh
gphotos-dl "https://photos.google.com/share/...?key=..." --cookies /path/to/cookies.txt --raw-only --out ~/Pictures/album
```

`--raw-only` skips videos and checks shared filenames for RAW extensions
such as `.ARW`, `.CR3`, `.DNG` and `.NEF` before saving photos. It checks file
signatures and rejects JPEG previews disguised as RAW files. If Google only
offers a JPEG, the CLI can't recover the RAW. A matching signature doesn't
guarantee a byte-for-byte copy of the camera original.

To download all photos and videos, omit `--raw-only`. For photos alone, replace
it with `--skip-videos`. For videos alone, use `--skip-photos`. Videos download
directly from the shared album.

## Resume and adjust a download

Run the same command again with the same output folder. Keep `manifest.jsonl`
alongside the files so the CLI can skip completed downloads and retry failures.
Add `--retry-suspect` to retry files flagged as possible previews. If the session
expires, export fresh cookies and rerun the command.

| Option | Default | Effect |
| --- | --- | --- |
| `--limit N` | `0` for all | Inspect the first N entries before filtering. With `--limit 5`, you may get fewer than 5 RAW files. |
| `--batch-size N` | `25` | Save up to N photos per batch. |
| `--max-retries N` | `3` | Make up to N download attempts per item, including the first. |
| `--request-timeout N` | `60` | Allow N seconds of network inactivity per request. Use `0` for no timeout. |

The CLI downloads one file at a time. The underlying client can retry network
errors within each attempt. Use `--sequential` for numbered files, `--prefix`
to add a filename prefix or `--cleanup` to tidy names. See `gphotos-dl --help`
for all options.

Older commands that include `--api` still work. Passing `--cookies` selects
the same mode. This mode rejects `--empty-trash`.

## Legacy browser mode

Running with just an album URL selects the older browser method. It's
deprecated, untested in this update and **not guaranteed to work**. Avoid
`--empty-trash`. It can permanently delete everything in your Google Photos
Trash, including unrelated items.

The optional `--login` and `--export-cookies PATH` helpers still require an
album URL. They also require `python -m pip install '.[browser]'` and
`playwright install chromium`.
