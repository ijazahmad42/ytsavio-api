"""Pure core logic for the YTsavio self-hosted backend.

Original implementation. No network access in this module: URL
validation, yt-dlp info normalization into the existing frontend shape,
error mapping, filename sanitizing and rate limiting. Everything here
is unit-tested with mocked extractor output.
"""
import re
import time
from urllib.parse import urlparse, parse_qs

MESSAGES = {
    "invalid_url": "That link is not a valid public YouTube video link. "
                   "Copy the link from the Share button and try again.",
    "private_or_deleted": "This video could not be found. It may be "
                          "private, deleted, or the link may be wrong.",
    "restricted": "This video is restricted (for example age-restricted, "
                  "members-only, or blocked in some regions), so it "
                  "cannot be downloaded here.",
    "upstream_failed": "The download service had a temporary problem. "
                       "Please wait a moment and try again.",
    "rate_limited": "Too many requests. Please wait a minute and try again.",
    "forbidden_origin": "This service only works from ytsavio.blogspot.com.",
    "unknown_route": "Unknown route.",
    "method_not_allowed": "Method not allowed.",
}

STATUS = {
    "invalid_url": 400,
    "private_or_deleted": 404,
    "restricted": 403,
    "upstream_failed": 502,
    "rate_limited": 429,
    "forbidden_origin": 403,
    "unknown_route": 404,
    "method_not_allowed": 405,
}


def error_body(code):
    return {"ok": False,
            "error": {"code": code,
                      "message": MESSAGES.get(code, MESSAGES["upstream_failed"])}}


# ---------------- URL validation (mirrors backend/worker.js) ----------------

YT_HOSTS = {
    "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
    "youtube-nocookie.com", "www.youtube-nocookie.com",
}
SHORT_HOSTS = {"youtu.be", "www.youtu.be"}
ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


def validate_youtube_url(raw_input):
    """Return {ok, video_id, type, url} or {ok: False, code}."""
    raw = str(raw_input or "").strip()
    if not raw:
        return {"ok": False, "code": "invalid_url"}
    if ID_RE.match(raw):
        return {"ok": True, "video_id": raw, "type": "video",
                "url": "https://www.youtube.com/watch?v=" + raw}
    try:
        url = urlparse(raw)
    except ValueError:
        return {"ok": False, "code": "invalid_url"}
    if url.scheme not in ("https", "http") or not url.hostname:
        return {"ok": False, "code": "invalid_url"}
    host = url.hostname.lower()
    parts = [p for p in url.path.split("/") if p]
    video_id = None
    kind = "video"
    if host in SHORT_HOSTS:
        video_id = parts[0] if parts else ""
    elif host in YT_HOSTS:
        if host == "music.youtube.com":
            kind = "music"
        head = parts[0].lower() if parts else ""
        if head == "watch":
            video_id = (parse_qs(url.query).get("v") or [""])[0]
        elif head in ("shorts", "live", "embed", "v"):
            video_id = parts[1] if len(parts) > 1 else ""
            if head == "shorts":
                kind = "shorts"
            elif head == "live":
                kind = "live"
        else:
            return {"ok": False, "code": "invalid_url"}  # channel/playlist/...
    else:
        return {"ok": False, "code": "invalid_url"}
    if not ID_RE.match(video_id or ""):
        return {"ok": False, "code": "invalid_url"}
    return {"ok": True, "video_id": video_id, "type": kind,
            "url": "https://www.youtube.com/watch?v=" + video_id}


def sanitize_filename(name, fallback="ytsavio-download"):
    clean = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", str(name or ""))
    clean = re.sub(r"\s+", " ", clean).strip()[:120].strip()
    if not clean or clean in (".", ".."):
        clean = fallback
    return clean


# ---------------- yt-dlp info normalization ----------------

def _num(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return v
    if isinstance(v, str) and re.match(r"^\d+(\.\d+)?$", v.strip()):
        return float(v) if "." in v else int(v)
    return None


def _str(v):
    return v.strip() if isinstance(v, str) and v.strip() else None


def _container(ext, vcodec, acodec):
    ext = (ext or "").lower()
    if ext in ("mp4", "m4v"):
        return "mp4"
    if ext == "webm":
        return "webm"
    if ext in ("m4a", "aac"):
        return "m4a"
    if ext == "mp3":
        return "mp3"
    if ext == "opus":
        return "webm"
    return ext or "mp4"


def normalize_format(f, kind, download_url):
    """One yt-dlp format dict -> frontend format shape.

    kind: 'muxed' | 'video' | 'audio'. `url` is this server's own
    /api/download URL (server-side merge), not a googlevideo link, so
    the browser just saves the finished file.
    """
    if not isinstance(f, dict):
        return None
    height = _num(f.get("height"))
    bitrate = _num(f.get("tbr"))
    if bitrate is not None:
        bitrate = int(bitrate * 1000)  # yt-dlp tbr is kbit/s
    label = _str(f.get("format_note"))
    if kind == "audio":
        abr = _num(f.get("abr"))
        label = ("%d kbps" % round(abr)) if abr else (label or "Audio")
    elif height:
        label = "%dp" % int(height)
        if f.get("fps") and _num(f.get("fps")) and _num(f.get("fps")) > 30:
            label += str(int(_num(f.get("fps"))))
    ext = (f.get("ext") or "").lower()
    mime = ""
    if kind in ("muxed", "video"):
        mime = "video/" + ("webm" if ext == "webm" else "mp4")
    else:
        mime = "audio/" + ("webm" if ext in ("webm", "opus") else "mp4")
    return {
        "itag": _num(f.get("format_id")) if str(f.get("format_id", "")).isdigit()
                else None,
        "formatId": str(f.get("format_id")) if f.get("format_id") else None,
        "qualityLabel": label or "Best",
        "height": int(height) if height else None,
        "width": int(_num(f.get("width"))) if _num(f.get("width")) else None,
        "fps": _num(f.get("fps")),
        "mimeType": mime,
        "container": _container(ext, f.get("vcodec"), f.get("acodec")),
        "hasAudio": kind in ("muxed", "audio"),
        "hasVideo": kind in ("muxed", "video"),
        "contentLength": _num(f.get("filesize")) or _num(f.get("filesize_approx")),
        "bitrate": bitrate,
        "url": download_url,
        "serverMerge": True,
    }


def normalize_info(info, requested, download_url_for):
    """yt-dlp extract_info dict -> {ok, video, formats, audioFormats, muxed}.

    download_url_for(kind, height) -> absolute https URL on this server.
    Returns None when no usable formats exist.
    """
    if not isinstance(info, dict):
        return None
    raw_formats = info.get("formats") or []
    muxed, formats, audio = [], [], []
    seen_heights = set()
    for f in raw_formats:
        if not isinstance(f, dict):
            continue
        if f.get("protocol") in ("mhtml",) or f.get("ext") == "mhtml":
            continue
        vcodec = f.get("vcodec") or "none"
        acodec = f.get("acodec") or "none"
        has_v, has_a = vcodec != "none", acodec != "none"
        height = _num(f.get("height"))
        if has_v and has_a:
            nf = normalize_format(f, "muxed",
                                  download_url_for("mp4", height))
            if nf:
                muxed.append(nf)
        elif has_v:
            # One entry per height (best bitrate wins after sorting):
            # the server picks the exact stream at download time.
            nf = normalize_format(f, "video",
                                  download_url_for("mp4", height))
            if nf:
                formats.append(nf)
        elif has_a:
            nf = normalize_format(f, "audio", download_url_for("m4a", None))
            if nf:
                audio.append(nf)
    formats.sort(key=lambda x: (-(x["height"] or 0), -(x["bitrate"] or 0)))
    deduped = []
    for f in formats:
        if f["height"] in seen_heights:
            continue
        seen_heights.add(f["height"])
        deduped.append(f)
    formats = deduped
    muxed.sort(key=lambda x: (-(x["height"] or 0), -(x["bitrate"] or 0)))
    audio.sort(key=lambda x: -(x["bitrate"] or 0))
    # Keep best audio per container to avoid a long duplicate list.
    seen_c, audio_dedup = set(), []
    for f in audio:
        if f["container"] in seen_c:
            continue
        seen_c.add(f["container"])
        audio_dedup.append(f)
    audio = audio_dedup
    if not muxed and not formats and not audio:
        return None
    thumbs = [t for t in (info.get("thumbnails") or [])
              if isinstance(t, dict) and isinstance(t.get("url"), str)]
    thumbs.sort(key=lambda t: -(_num(t.get("width")) or 0))
    video_id = _str(info.get("id")) or (requested or {}).get("video_id")
    return {
        "ok": True,
        "video": {
            "id": video_id,
            "title": _str(info.get("title")),
            "author": _str(info.get("uploader")) or _str(info.get("channel")),
            "durationSeconds": _num(info.get("duration")),
            "viewCount": _num(info.get("view_count")),
            "thumbnail": thumbs[0]["url"] if thumbs else (
                "https://img.youtube.com/vi/%s/hqdefault.jpg" % video_id
                if video_id else None),
        },
        "formats": formats,
        "audioFormats": audio,
        "muxed": muxed,
        "serverMerge": True,
        "mp3Url": download_url_for("mp3", None),
    }


# ---------------- Error mapping ----------------

def map_extractor_error(message):
    """yt-dlp error text -> existing frontend error code."""
    text = str(message or "").lower()
    if "private video" in text or "this video is private" in text:
        return "private_or_deleted"
    if any(s in text for s in (
            "sign in to confirm your age", "age-restricted", "age restricted",
            "members-only", "members only", "join this channel",
            "not available in your country", "blocked it in your country",
            "copyright", "sign in to confirm you're not a bot",
            "sign in to confirm you’re not a bot")):
        return "restricted"
    if any(s in text for s in (
            "video unavailable", "has been removed", "no longer available",
            "does not exist", "deleted", "account associated",
            "this live event will begin", "premieres in")):
        return "private_or_deleted"
    return "upstream_failed"


# ---------------- Rate limiting ----------------

class RateLimiter:
    """Fixed-window per-IP limiter (in-memory, single process)."""

    def __init__(self, limit, window_seconds=60, clock=time.monotonic):
        self.limit = limit
        self.window = window_seconds
        self.clock = clock
        self.hits = {}  # ip -> [window_start, count]

    def allow(self, ip):
        now = self.clock()
        start, count = self.hits.get(ip or "unknown", (now, 0))
        if now - start >= self.window:
            start, count = now, 0
        count += 1
        self.hits[ip or "unknown"] = (start, count)
        if len(self.hits) > 10000:  # bound memory
            self.hits = {k: v for k, v in self.hits.items()
                          if now - v[0] < self.window}
        return count <= self.limit
