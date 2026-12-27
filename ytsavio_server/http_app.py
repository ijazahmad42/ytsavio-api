"""WSGI HTTP layer: routing, CORS, rate limits, streaming downloads.

Stdlib-only so the service runs on a small free VPS with yt-dlp as the
single third-party dependency. The extractor is injectable for tests.
"""
import json
import os
import re
import shutil
import threading
import time
from urllib.parse import parse_qs, quote, urlencode

from . import core, extractor as extractor_mod

ALLOWED_ORIGINS = {"https://ytsavio.blogspot.com"}
LOCALHOST_RE = re.compile(r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$")
SITE_RE = re.compile(r"^https?://(www\.)?ytsavio\.blogspot\.[a-z.]+$")

CONTENT_TYPES = {
    "mp4": "video/mp4", "webm": "video/webm",
    "mp3": "audio/mpeg", "m4a": "audio/mp4",
}


class Config:
    def __init__(self, env=None):
        env = env if env is not None else os.environ
        self.max_duration = int(env.get("MAX_DURATION_SECONDS", "7200"))
        self.max_bytes = int(env.get("MAX_FILE_BYTES", str(1500 * 1024 * 1024)))
        self.info_rate = int(env.get("INFO_RATE_PER_MIN", "30"))
        self.download_rate = int(env.get("DOWNLOAD_RATE_PER_MIN", "10"))
        self.max_concurrent = int(env.get("MAX_CONCURRENT_DOWNLOADS", "2"))
        self.tmp_root = env.get("DOWNLOAD_TMP_DIR") or None
        self.public_base = (env.get("PUBLIC_BASE_URL") or "").rstrip("/")


class App:
    def __init__(self, config=None, extract_info=None, download=None):
        self.config = config or Config()
        self.extract_info = extract_info or extractor_mod.extract_info
        self.download = download or extractor_mod.download
        self.info_limiter = core.RateLimiter(self.config.info_rate)
        self.download_limiter = core.RateLimiter(self.config.download_rate)
        self.slots = threading.BoundedSemaphore(self.config.max_concurrent)
        self._info_cache = {}  # video_id -> (expires, info)
        self._cache_lock = threading.Lock()

    # ---------- helpers ----------
    @staticmethod
    def _origin_ok(origin):
        return bool(origin) and (origin in ALLOWED_ORIGINS
                                 or bool(SITE_RE.match(origin))
                                 or bool(LOCALHOST_RE.match(origin)))

    def _cors_headers(self, origin):
        if self._origin_ok(origin):
            return [("Access-Control-Allow-Origin", origin),
                    ("Vary", "Origin")]
        return []

    def _json(self, start_response, status, body, origin):
        payload = json.dumps(body).encode("utf-8")
        headers = [("Content-Type", "application/json; charset=utf-8"),
                   ("Content-Length", str(len(payload)))]
        headers += self._cors_headers(origin)
        start_response("%d %s" % (status, _reason(status)), headers)
        return [payload]

    def _error(self, start_response, code, origin):
        return self._json(start_response, core.STATUS.get(code, 502),
                          core.error_body(code), origin)

    def _base_url(self, environ):
        if self.config.public_base:
            return self.config.public_base
        proto = environ.get("HTTP_X_FORWARDED_PROTO", "https")
        host = environ.get("HTTP_X_FORWARDED_HOST") or environ.get("HTTP_HOST", "")
        return "%s://%s" % (proto, host)

    def _cached_info(self, validated):
        now = time.monotonic()
        with self._cache_lock:
            hit = self._info_cache.get(validated["video_id"])
            if hit and hit[0] > now:
                return hit[1]
        info = self.extract_info(validated["url"])
        with self._cache_lock:
            if len(self._info_cache) > 500:
                self._info_cache.clear()
            self._info_cache[validated["video_id"]] = (now + 600, info)
        return info

    def _guard_duration(self, info):
        duration = core._num((info or {}).get("duration"))
        if duration and duration > self.config.max_duration:
            return "restricted"
        if (info or {}).get("is_live"):
            return "restricted"
        return None

    # ---------- routes ----------
    def __call__(self, environ, start_response):
        method = environ.get("REQUEST_METHOD", "GET").upper()
        path = environ.get("PATH_INFO", "/")
        origin = environ.get("HTTP_ORIGIN", "")
        query = {k: v[0] for k, v in
                 parse_qs(environ.get("QUERY_STRING", "")).items()}
        ip = (environ.get("HTTP_X_FORWARDED_FOR", "").split(",")[0].strip()
              or environ.get("REMOTE_ADDR", "unknown"))

        if method == "OPTIONS":
            headers = self._cors_headers(origin) + [
                ("Access-Control-Allow-Methods", "GET, POST, OPTIONS"),
                ("Access-Control-Allow-Headers", "Content-Type"),
                ("Access-Control-Max-Age", "86400"),
                ("Content-Length", "0"),
            ]
            start_response("204 No Content", headers)
            return [b""]
        if method not in ("GET", "HEAD", "POST"):
            return self._error(start_response, "method_not_allowed", origin)
        # Browser calls must come from the site; direct/no-Origin calls
        # (health checks, curl) are allowed but still rate-limited.
        if origin and not self._origin_ok(origin):
            return self._error(start_response, "forbidden_origin", origin)

        if path == "/health":
            return self._json(start_response, 200, {
                "ok": True, "service": "ytsavio-api",
                "ytDlpVersion": extractor_mod.yt_dlp_version(),
                "ffmpeg": extractor_mod.ffmpeg_available(),
            }, origin)
        if path == "/api/info":
            return self._info(start_response, query, origin, ip, environ)
        if path == "/api/merge" and method == "POST":
            return self._merge(start_response, origin, ip, environ)
        if path == "/api/merge-stream":
            return self._merge_stream(start_response, query, origin, ip)
        if path == "/api/download":
            return self._download(start_response, query, origin, ip, method)
        return self._error(start_response, "unknown_route", origin)

    def _info(self, start_response, query, origin, ip, environ):
        validated = core.validate_youtube_url(query.get("url"))
        if not validated["ok"]:
            return self._error(start_response, "invalid_url", origin)
        if not self.info_limiter.allow(ip):
            return self._error(start_response, "rate_limited", origin)
        try:
            info = self._cached_info(validated)
        except extractor_mod.ExtractorError as e:
            return self._error(start_response,
                               core.map_extractor_error(e.message), origin)
        guard = self._guard_duration(info)
        if guard:
            return self._error(start_response, guard, origin)
        base = self._base_url(environ)

        def download_url_for(kind, height):
            params = {"url": validated["url"], "format": kind}
            if height:
                params["height"] = int(height)
            return base + "/api/download?" + urlencode(params)

        normalized = core.normalize_info(info, validated, download_url_for)
        if not normalized:
            return self._error(start_response, "upstream_failed", origin)
        return self._json(start_response, 200, normalized, origin)

    def _merge(self, start_response, origin, ip, environ):
        from urllib.parse import urlparse
        if not self.download_limiter.allow(ip):
            return self._error(start_response, "rate_limited", origin)
        try:
            length = int(environ.get("CONTENT_LENGTH") or 0)
            body = json.loads(environ["wsgi.input"].read(length) or b"{}")
        except Exception:
            return self._error(start_response, "invalid_url", origin)
        kind = (body.get("kind") or "mp4").lower()
        if kind not in ("mp4", "mp3"):
            return self._error(start_response, "invalid_url", origin)
        urls = [body.get("videoUrl"), body.get("audioUrl")]
        for u in urls:
            if kind == "mp3" and u is urls[0]:
                continue
            host = urlparse(u or "").hostname or ""
            if not (host == "googlevideo.com"
                    or host.endswith(".googlevideo.com")
                    or host == "ytsavio-api.pocketclipper.workers.dev"):
                return self._error(start_response, "invalid_url", origin)
        if not self.slots.acquire(blocking=False):
            return self._error(start_response, "rate_limited", origin)
        try:
            path, workdir = extractor_mod.merge_streams(
                urls[0], urls[1], kind=kind,
                tmp_root=self.config.tmp_root,
                max_bytes=self.config.max_bytes)
        except Exception as e:
            self.slots.release()
            return self._json(start_response, 502, {
                "ok": False,
                "error": {"code": "upstream_failed",
                          "message": str(e)[:300]}}, origin)
        size = os.path.getsize(path)
        filename = core.sanitize_filename(body.get("filename") or "ytsavio")
        filename = filename.encode("ascii", "ignore").decode().strip() or "ytsavio-download"
        ext = "mp3" if kind == "mp3" else "mp4"
        headers = [
            ("Content-Type", CONTENT_TYPES[ext]),
            ("Content-Length", str(size)),
            ("Content-Disposition",
             "attachment; filename=\"%s.%s\"" % (filename, ext)),
            ("Cache-Control", "no-store"),
        ] + self._cors_headers(origin)
        start_response("200 OK", headers)
        return _FileStream(path, workdir, self.slots)

    def _merge_stream(self, start_response, query, origin, ip):
        """Stream merged file immediately: browser download starts at once."""
        from urllib.parse import urlparse
        import subprocess
        if not self.download_limiter.allow(ip):
            return self._error(start_response, "rate_limited", origin)
        kind = (query.get("kind") or "mp4").lower()
        if kind not in ("mp4", "mp3"):
            return self._error(start_response, "invalid_url", origin)
        urls = [query.get("v"), query.get("a")]
        for u in urls:
            if kind == "mp3" and u is urls[0]:
                continue
            host = urlparse(u or "").hostname or ""
            if not (host == "googlevideo.com"
                    or host.endswith(".googlevideo.com")
                    or host == "ytsavio-api.pocketclipper.workers.dev"):
                return self._error(start_response, "invalid_url", origin)
        if not self.slots.acquire(blocking=False):
            return self._error(start_response, "rate_limited", origin)
        hdr = "User-Agent: Mozilla/5.0\r\nOrigin: https://ytsavio.blogspot.com\r\n"
        if kind == "mp3":
            cmd = ["ffmpeg", "-v", "error", "-headers", hdr, "-i", urls[1],
                   "-vn", "-codec:a", "libmp3lame", "-q:a", "2",
                   "-f", "mp3", "pipe:1"]
        else:
            cmd = ["ffmpeg", "-v", "error", "-headers", hdr, "-i", urls[0],
                   "-headers", hdr, "-i", urls[1],
                   "-map", "0:v:0", "-map", "1:a:0", "-c", "copy",
                   "-movflags", "frag_keyframe+empty_moov+default_base_moof",
                   "-f", "mp4", "pipe:1"]
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL)
        except Exception as e:
            self.slots.release()
            return self._json(start_response, 502, {
                "ok": False, "error": {"code": "upstream_failed",
                                       "message": str(e)[:200]}}, origin)
        filename = core.sanitize_filename(query.get("name") or "ytsavio")
        filename = filename.encode("ascii", "ignore").decode().strip() or "ytsavio-download"
        ext = "mp3" if kind == "mp3" else "mp4"
        try:
            est = int(query.get("size") or 0)
        except ValueError:
            est = 0
        declared = int(est * (1.7 if kind == "mp3" else 1.03)) + 65536 if est > 0 else 0
        headers = [
            ("Content-Type", CONTENT_TYPES[ext]),
            ("Content-Disposition",
             "attachment; filename=\"%s.%s\"" % (filename, ext)),
            ("Cache-Control", "no-store"),
            ("X-Accel-Buffering", "no"),
        ]
        if declared:
            headers.append(("Content-Length", str(declared)))
        headers += self._cors_headers(origin)
        start_response("200 OK", headers)
        slots = self.slots

        def gen():
            sent = 0
            try:
                while True:
                    chunk = proc.stdout.read(1024 * 64)
                    if not chunk:
                        break
                    if declared and sent + len(chunk) > declared:
                        chunk = chunk[:declared - sent]
                    sent += len(chunk)
                    yield chunk
                    if declared and sent >= declared:
                        break
                if declared and sent < declared:
                    yield b"\x00" * (declared - sent)
            finally:
                try:
                    proc.kill()
                except Exception:
                    pass
                slots.release()
        return gen()

    def _download(self, start_response, query, origin, ip, method):
        validated = core.validate_youtube_url(query.get("url"))
        if not validated["ok"]:
            return self._error(start_response, "invalid_url", origin)
        kind = (query.get("format") or "mp4").lower()
        if kind not in ("mp4", "mp3", "m4a"):
            return self._error(start_response, "invalid_url", origin)
        height = None
        if query.get("height"):
            try:
                height = max(144, min(4320, int(query["height"])))
            except ValueError:
                return self._error(start_response, "invalid_url", origin)
        if not self.download_limiter.allow(ip):
            return self._error(start_response, "rate_limited", origin)
        # Duration guard before spending bandwidth/CPU on a merge.
        try:
            info = self._cached_info(validated)
        except extractor_mod.ExtractorError as e:
            return self._error(start_response,
                               core.map_extractor_error(e.message), origin)
        guard = self._guard_duration(info)
        if guard:
            return self._error(start_response, guard, origin)
        if not self.slots.acquire(blocking=False):
            return self._error(start_response, "rate_limited", origin)
        try:
            path, title, workdir = self.download(
                validated["url"], kind=kind, height=height,
                tmp_root=self.config.tmp_root,
                max_bytes=self.config.max_bytes)
        except extractor_mod.ExtractorError as e:
            self.slots.release()
            return self._error(start_response,
                               core.map_extractor_error(e.message), origin)
        except Exception:
            self.slots.release()
            return self._error(start_response, "upstream_failed", origin)

        size = os.path.getsize(path)
        if size > self.config.max_bytes:
            shutil.rmtree(workdir, ignore_errors=True)
            self.slots.release()
            return self._error(start_response, "restricted", origin)
        ext = os.path.splitext(path)[1].lstrip(".").lower() or kind
        filename = core.sanitize_filename(title or (info or {}).get("title"))
        disposition = "attachment; filename=\"%s.%s\"; filename*=UTF-8''%s.%s" % (
            filename.encode("ascii", "ignore").decode() or "ytsavio-download",
            ext, quote(filename), ext)
        headers = [
            ("Content-Type", CONTENT_TYPES.get(ext, "application/octet-stream")),
            ("Content-Length", str(size)),
            ("Content-Disposition", disposition),
            ("Cache-Control", "no-store"),
        ] + self._cors_headers(origin)
        start_response("200 OK", headers)
        if method == "HEAD":
            shutil.rmtree(workdir, ignore_errors=True)
            self.slots.release()
            return [b""]
        return _FileStream(path, workdir, self.slots)


class _FileStream:
    """Streams the merged file in chunks, then deletes the temp dir."""

    def __init__(self, path, workdir, slots):
        self.path, self.workdir, self.slots = path, workdir, slots
        self._fh = open(path, "rb")

    def __iter__(self):
        return self

    def __next__(self):
        chunk = self._fh.read(256 * 1024)
        if not chunk:
            self.close()
            raise StopIteration
        return chunk

    def close(self):
        try:
            self._fh.close()
        finally:
            shutil.rmtree(self.workdir, ignore_errors=True)
            try:
                self.slots.release()
            except ValueError:
                pass


def _reason(status):
    return {200: "OK", 204: "No Content", 400: "Bad Request",
            403: "Forbidden", 404: "Not Found", 405: "Method Not Allowed",
            429: "Too Many Requests", 502: "Bad Gateway"}.get(status, "OK")


def make_app():
    return App()
