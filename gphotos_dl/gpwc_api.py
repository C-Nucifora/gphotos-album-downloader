"""Google Photos web API calls. The browser fallback does not import gpwc."""

from __future__ import annotations

import os
import re
import warnings
from contextlib import contextmanager
from email.message import Message
from email.utils import collapse_rfc2231_value
from functools import partial
from urllib.parse import parse_qs, urljoin, urlsplit

from .verify import is_raw_filename, is_raw_preview, raw_source_name

_SHARE_RE = re.compile(r"/(?:u/\d+/)?share/([\w-]+)(?:/photo/[\w-]+)?/?")
_HASH_RE = re.compile(r"[A-Za-z0-9_-]{27}")
_DOWNLOAD_HOSTS = ("google.com", "googleusercontent.com", "googlevideo.com", "googleapis.com")


def _check_download_url(url: str) -> None:
    parts = urlsplit(url)
    host = parts.hostname or ""
    if (
        parts.scheme != "https"
        or parts.username is not None
        or not any(host == d or host.endswith("." + d) for d in _DOWNLOAD_HOSTS)
    ):
        raise RuntimeError("Unexpected download host.")


def _check_redirect(response, **kwargs) -> None:
    """Requests runs this hook before following each redirect."""
    if response.is_redirect:
        try:
            _check_download_url(urljoin(response.url, response.headers["Location"]))
        except (ValueError, RuntimeError):
            response.close()
            raise


def parse_share_url(url: str) -> tuple[str | None, str | None]:
    """Read the album token and optional sharing key from a full Photos link."""
    parts = urlsplit(url or "")
    if parts.scheme != "https" or parts.netloc.lower() != "photos.google.com":
        return None, None
    match = _SHARE_RE.fullmatch(parts.path)
    if not match:
        return None, None
    return match[1], parse_qs(parts.query).get("key", [None])[0]


def account_from_url(url: str) -> int:
    """Use the account selected in a full Photos URL unless the caller overrides it."""
    match = re.match(r"/u/(\d+)/", urlsplit(url).path)
    return int(match[1]) if match else 0


def expand_share_url(url: str, timeout: float | None) -> str:
    """Resolve Google's short link without sending the user's session cookies."""
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc.lower() != "photos.app.goo.gl":
        return url
    import requests

    with requests.get(url, allow_redirects=False, stream=True, timeout=timeout) as response:
        if response.is_redirect:
            target = urljoin(url, response.headers["Location"])
            if parse_share_url(target)[0]:
                return target
    raise ValueError("Open the short link and copy the full photos.google.com/share/ URL.")


def item_kind(item) -> str:
    """Motion photos only have live_photo_duration. A video can be under a second."""
    return "video" if getattr(item, "video_duration", None) is not None else "photo"


def build_client(cookies_path: str, account_index: int = 0, *, timeout: float | None = 60):
    """Set a socket inactivity timeout on gpwc's session before its first GET."""
    try:
        from gpwc import Client
    except ImportError as exc:
        raise RuntimeError("Install the API client with 'python -m pip install .' from the repo.") from exc

    class PhotosClient(Client):
        def load_cookies_in_session(self):
            # gpwc creates its Session internally, just before calling this hook.
            self.session.request = partial(self.session.request, timeout=timeout)
            # A malformed expiry can cause cookiejar to print a raw cookie in
            # a warning, even when the subsequent exception is handled.
            with warnings.catch_warnings():
                warnings.filterwarnings(
                    "ignore", message="http.cookiejar bug!", category=UserWarning, module=r"http\.cookiejar"
                )
                super().load_cookies_in_session()
            # Cookie exports can contain sessions for unrelated services.
            jar = self.session.cookies
            for cookie in list(jar):
                domain = cookie.domain.lstrip(".")
                if domain not in {"google.com", "photos.google.com"}:
                    jar.clear(cookie.domain, cookie.path, cookie.name)
            self.session.hooks["response"].append(_check_redirect)

    try:
        return PhotosClient(cookies_path, account_index=account_index, log_level="WARNING")
    except Exception as exc:
        # MozillaCookieJar errors can include an entire cookie line.
        raise RuntimeError(
            f"Could not start the Google Photos session ({type(exc).__name__}). "
            "Check your connection, --account-index and Netscape cookies.txt. "
            "Export fresh cookies after signing in if needed."
        ) from None


def _execute(client, payload):
    try:
        response = payload.execute(client)
    except (IndexError, KeyError, AttributeError, TypeError, ValueError) as exc:
        # gpwc parses positional arrays. An expired session or Google changing
        # the response format can leave an expected field missing.
        raise RuntimeError(
            f"Could not read {type(payload).__name__} from Google Photos. Check session cookies."
        ) from exc
    if not response.success:
        raise RuntimeError(f"Google Photos rejected {type(payload).__name__}. Check access and cookies.")
    return response.data


def enumerate_album(
    client, album_media_key: str, auth_key: str | None, *, limit: int = 0
) -> tuple[list, str | None]:
    """Return the selected album entries and the key needed for later saves."""
    from gpwc import payloads

    items = []
    seen = set()
    page_id = None
    expected_count = None
    while True:
        page = _execute(client, payloads.GetAlbumPage(album_media_key, page_id, auth_key))
        if expected_count is None and isinstance(page.item_count, int):
            expected_count = page.item_count
        auth_key = auth_key or page.auth_key
        items.extend(page.items)
        if limit and len(items) >= limit:
            return items[:limit], auth_key
        page_id = page.next_page_id
        if not page_id:
            if not items and expected_count != 0:
                raise RuntimeError("No readable album entries. Check the share URL and signed-in account.")
            if expected_count is not None and len(items) < expected_count:
                raise RuntimeError(
                    f"Incomplete album listing. Google reported {expected_count} items "
                    f"but returned {len(items)}. Retry the request."
                )
            return items, auth_key
        if page_id in seen:
            raise RuntimeError("Google Photos repeated an album page. Retry the download.")
        seen.add(page_id)


def shared_filename(client, item, auth_key: str | None) -> str:
    """Look up the shared name before --raw-only makes any library changes."""
    from gpwc import payloads

    info = _execute(client, payloads.GetItemInfoExt(item.media_key, auth_key=auth_key))
    if info.dedup_key and info.dedup_key != item.dedup_key:
        raise RuntimeError("Shared file metadata belongs to a different photo.")
    if not isinstance(info.file_name, str) or not info.file_name:
        raise RuntimeError("Google Photos did not provide the shared filename.")
    return info.file_name


def find_existing(client, dedups: list[str]) -> dict[str, str]:
    """Look up library copies by hash, including saves older than the recent pages."""
    from gpwc import payloads

    wanted = set(dedups)
    hashes = {dk.partition(":")[0] for dk in wanted}
    hashes = sorted(h for h in hashes if _HASH_RE.fullmatch(h))
    if not hashes:
        return {}
    matches = _execute(client, payloads.GetRemoteMatchesByHash(hashes))
    # Different edits can share a hash prefix. Only the full key is an identity.
    return {m.dedup_key: m.media_key for m in matches if m.dedup_key in wanted and m.media_key}


def save_shared_to_library(client, album_media_key: str, shared_media_keys: list[str], auth_key: str | None):
    from gpwc import payloads

    return _execute(
        client,
        payloads.SaveSharedMediaToLibrary(
            album_media_key=album_media_key,
            item_media_keys=shared_media_keys,
            auth_key=auth_key,
        ),
    )


def resolve_owned_by_dedup(client, wanted_dedups, *, max_pages: int | None = 10) -> dict[str, str]:
    """Resolve saved library items by exact dedup key, newest first."""
    from gpwc import payloads

    wanted = set(wanted_dedups)
    found = {}
    seen = set()
    page_id = None
    while wanted and (max_pages is None or len(seen) < max_pages):
        page = _execute(client, payloads.GetLibraryPageByUploadedDate(page_id))
        for item in page.items:
            if item.dedup_key in wanted and item.media_key:
                found[item.dedup_key] = item.media_key
                wanted.remove(item.dedup_key)
        page_id = page.next_page_id
        if not page_id:
            break
        if page_id in seen:
            raise RuntimeError("Google Photos repeated a library page.")
        seen.add(page_id)
    return found


def original_metadata(client, keys: list[str]) -> dict:
    """Use library metadata when a download has a generic or missing filename."""
    from gpwc import payloads

    rows = _execute(client, payloads.GetBatchMediaInfo(keys))
    return {row.media_key: row for row in rows}


def _name_from_content_disposition(value: str) -> str | None:
    """Prefer RFC 5987 filename* over its ASCII fallback, in either order."""
    if not value:
        return None
    message = Message()
    message["Content-Disposition"] = value
    names = [v for k, v in message.get_params(header="content-disposition") or [] if k == "filename"]
    for name in names:
        if isinstance(name, tuple):
            return collapse_rfc2231_value(name)
    return names[0] if names else None


def _download_name(suggested: str | None, expected: str | None, *, raw_only: bool) -> str | None:
    if suggested and is_raw_preview(suggested):
        raise ValueError("Google returned a rendered preview of a RAW photo.")
    raw_name = raw_source_name(expected or "")
    if raw_name:
        if suggested and is_raw_filename(suggested):
            return suggested
        if suggested and os.path.splitext(suggested)[1]:
            raise ValueError("Google returned a different file type for a RAW photo.")
        return raw_name
    if raw_only and not is_raw_filename(suggested or ""):
        raise ValueError("Google did not return a recognized RAW file.")
    if suggested and os.path.splitext(suggested)[1]:
        return suggested
    return expected or suggested


@contextmanager
def fetch_original(
    client,
    media_key: str,
    *,
    dedup_key: str,
    expected_name: str | None = None,
    raw_only: bool = False,
    album_key: str | None = None,
    auth_key: str | None = None,
):
    """Open a streaming response for a library original or a shared video."""
    from gpwc import payloads

    info = _execute(client, payloads.GetItemInfo(media_key, album_media_key=album_key, auth_key=auth_key))
    if info.dedup_key and info.dedup_key != dedup_key:
        raise RuntimeError("Download metadata belongs to a different album item.")
    if info.is_partial_upload:
        raise RuntimeError("Google Photos has not finished uploading this item.")
    url = info.download_original_url or info.download_url
    if not url:
        raise RuntimeError("Google Photos did not supply a download URL.")
    _check_download_url(url)
    with client.session.get(url, stream=True) as response:
        if response.status_code != 200:
            raise RuntimeError(f"Download returned HTTP {response.status_code}.")
        mime = response.headers.get("Content-Type", "").partition(";")[0].strip().lower()
        if mime.startswith("text/") or mime in {
            "application/json",
            "application/xml",
            "application/xhtml+xml",
        }:
            raise ValueError("Google returned a web page or error. Check the session cookies.")
        suggested = _name_from_content_disposition(response.headers.get("Content-Disposition", ""))
        yield response, _download_name(suggested, expected_name, raw_only=raw_only)
