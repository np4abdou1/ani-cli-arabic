"""Bounded checks shared by the CLI, downloader and status probes."""
from dataclasses import replace
from urllib.parse import urljoin

import requests
from curl_cffi import CurlError


def identify(data):
    if data[4:8] in (b"ftyp", b"styp", b"moof", b"moov", b"mdat"):
        return "mp4"
    if data.startswith(b"\x1aE\xdf\xa3"):
        return "matroska"
    if data.lstrip().startswith(b"#EXTM3U"):
        return "hls"
    if len(data) > 376 and all(data[i] == 71 for i in (0, 188, 376)):
        return "mpeg-ts"
    return None


def probe(url, headers=None, *, session=None):
    state = _probe(url, headers, session)
    if state in ("ReadTimeout", "ConnectTimeout", "ConnectionError", "Timeout"):
        return _probe(url, headers, session)
    return state


def _probe(url, headers=None, session=None):
    """Read at most 4 KiB per step. Never persist signed URLs or request headers."""
    for depth in range(4):
        if not url or not url.startswith(("http://", "https://")):
            return "invalid URL"
        try:
            options = dict(timeout=(10, 12), headers={**(headers or {}), "Range": "bytes=0-4095"})
            stream = (session.stream("GET", url, **options) if session is not None
                      else requests.get(url, stream=True, **options))
            with stream as response:
                if response.status_code not in (200, 206):
                    return f"HTTP {response.status_code}"
                chunks = response.iter_content() if session is not None else response.iter_content(4096)
                data = b""
                for chunk in chunks:
                    data += chunk[:4096 - len(data)]
                    if len(data) >= 4096 or (len(data) >= 377 and identify(data) != "hls"):
                        break
                kind = identify(data)
                if kind != "hls":
                    return "verified" if kind else "unrecognized media"
                lines = data.decode("utf8", "replace").splitlines()
                # Only follow a complete URI, never a truncated last line.
                if len(data) == 4096 and not data.endswith(b"\n"):
                    lines.pop()
                child = next((line.strip() for line in lines if line.strip()
                              and not line.strip().startswith("#")), None)
                if not child:
                    return "empty playlist"
                url = urljoin(response.url, child)
        except (requests.RequestException, CurlError) as exc:
            return type(exc).__name__
    return "playlist depth exceeded"


def playable(selected, server_data, refresh=None):
    """Try the selected option first, then same-resolution alternatives and backups."""
    tried = set()
    for attempt in range(2):
        if attempt:
            if refresh is None:
                break
            server_data = refresh() or {}
        choices = list(server_data.get("Qualities") or [])
        choices.sort(key=lambda q: (q.name != selected.name, q.resolution != selected.resolution))
        if not attempt:
            choices.insert(0, selected)
        for option in choices:
            url = option.direct_url or (server_data.get("CurrentEpisode") or {}).get(option.server_key)
            key = (url, tuple(sorted((option.headers or {}).items())))
            if not url or key in tried:
                continue
            tried.add(key)
            if probe(url, option.headers) == "verified":
                return replace(option, direct_url=url)
    return None
