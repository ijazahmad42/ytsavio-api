"""yt-dlp wrapper: info extraction + server-side merge / MP3 conversion.

Uses the yt-dlp library API only (original code, no MeTube/YTSave code).
No YouTube login/cookies are used: public videos only, which matches
the site's own/permission-only wording. Private, age-restricted and
members-only videos therefore fail with the mapped error codes.
"""
import os
import shutil
import tempfile


class ExtractorError(Exception):
    def __init__(self, message):
        super().__init__(message)
        self.message = message


def _ydl_opts(extra=None):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 30,
        "retries": 3,
        "fragment_retries": 3,
        "concurrent_fragment_downloads": 4,
        # Never read a user's browser cookies / login session.
        "cookiesfrombrowser": None,
    }
    if extra:
        opts.update(extra)
    return opts


def _import_ydl():
    try:
        import yt_dlp
    except ImportError as e:  # pragma: no cover - deploy-time guard
        raise ExtractorError("yt-dlp is not installed: %s" % e)
    return yt_dlp


def yt_dlp_version():
    try:
        import yt_dlp
        return yt_dlp.version.__version__
    except Exception:
        return None


def ffmpeg_available():
    return shutil.which("ffmpeg") is not None


CLIENTS = [None, ["android_vr"], ["ios"], ["web_embedded"], ["mweb"], ["tv"]]


def _client_opts(client):
    if not client:
        return {}
    return {"extractor_args": {"youtube": {"player_client": client}}}


def extract_info(url):
    """Return the raw yt-dlp info dict for one public video.

    YouTube bot-checks datacenter IPs intermittently per client, so try
    several player clients before giving up.
    """
    yt_dlp = _import_ydl()
    last = None
    for client in CLIENTS:
        try:
            opts = _ydl_opts({"skip_download": True})
            opts.update(_client_opts(client))
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
            if info and (info.get("formats") or info.get("url")):
                return info
            last = ExtractorError("No formats returned")
        except Exception as e:
            last = e
    raise ExtractorError(str(last))


def format_selector(kind, height):
    """yt-dlp format selector for a merged MP4 / M4A / MP3-source."""
    if kind in ("mp3", "m4a"):
        return "ba[ext=m4a]/ba/b"
    h = int(height) if height else None
    if h:
        return ("bv*[height<=%d][ext=mp4]+ba[ext=m4a]/"
                "bv*[height<=%d]+ba/b[height<=%d]/b" % (h, h, h))
    return "bv*[ext=mp4]+ba[ext=m4a]/bv*+ba/b"


def download(url, kind="mp4", height=None, tmp_root=None,
             max_bytes=None):
    """Download + merge/convert into a fresh temp dir.

    Returns (file_path, title, cleanup_dir). Caller must delete
    cleanup_dir after streaming. Raises ExtractorError on failure;
    the temp dir is removed before raising.
    """
    yt_dlp = _import_ydl()
    workdir = tempfile.mkdtemp(prefix="ytsavio-", dir=tmp_root)
    try:
        opts = _ydl_opts({
            "format": format_selector(kind, height),
            "outtmpl": os.path.join(workdir, "%(id)s.%(ext)s"),
            "merge_output_format": "mp4" if kind == "mp4" else None,
            "restrictfilenames": True,
        })
        if max_bytes:
            opts["max_filesize"] = int(max_bytes)
        if kind == "mp3":
            opts["postprocessors"] = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }]
        elif kind == "m4a":
            opts["postprocessors"] = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "m4a",
            }]
        info = None
        last = None
        for client in CLIENTS:
            try:
                o = dict(opts); o.update(_client_opts(client))
                with yt_dlp.YoutubeDL(o) as ydl:
                    info = ydl.extract_info(url, download=True)
                break
            except Exception as e:
                last = e
                for f in os.listdir(workdir):
                    try: os.remove(os.path.join(workdir, f))
                    except OSError: pass
        if info is None:
            raise ExtractorError(str(last))
        files = [os.path.join(workdir, f) for f in os.listdir(workdir)
                 if os.path.isfile(os.path.join(workdir, f))
                 and not f.endswith((".part", ".ytdl"))]
        if not files:
            raise ExtractorError("Download produced no file.")
        files.sort(key=lambda p: os.path.getsize(p), reverse=True)
        return files[0], (info or {}).get("title"), workdir
    except ExtractorError:
        shutil.rmtree(workdir, ignore_errors=True)
        raise
    except Exception as e:
        shutil.rmtree(workdir, ignore_errors=True)
        raise ExtractorError(str(e))


def merge_streams(video_url, audio_url, kind="mp4", tmp_root=None,
                  max_bytes=None):
    """Download googlevideo streams and merge/convert with ffmpeg.

    Returns (file_path, cleanup_dir). Host validation is done by caller.
    """
    import subprocess
    import urllib.request
    workdir = tempfile.mkdtemp(prefix="ytsavio-merge-", dir=tmp_root)
    try:
        def fetch(url, name):
            path = os.path.join(workdir, name)
            req = urllib.request.Request(
                url, headers={"User-Agent": "Mozilla/5.0",
                         "Origin": "https://ytsavio.blogspot.com"})
            total = 0
            with urllib.request.urlopen(req, timeout=120) as r, \
                    open(path, "wb") as f:
                while True:
                    chunk = r.read(1024 * 256)
                    if not chunk:
                        break
                    total += len(chunk)
                    if max_bytes and total > max_bytes:
                        raise ExtractorError("File too large")
                    f.write(chunk)
            return path
        out = os.path.join(workdir, "out." + ("mp3" if kind == "mp3" else "mp4"))
        if kind == "mp3":
            src = fetch(audio_url, "audio.in")
            cmd = ["ffmpeg", "-y", "-i", src, "-vn", "-codec:a",
                   "libmp3lame", "-q:a", "2", out]
        else:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=2) as pool:
                fv = pool.submit(fetch, video_url, "video.in")
                fa = pool.submit(fetch, audio_url, "audio.in")
                v, a = fv.result(), fa.result()
            cmd = ["ffmpeg", "-y", "-i", v, "-i", a, "-c", "copy",
                   "-movflags", "+faststart", out]
        proc = subprocess.run(cmd, capture_output=True, timeout=900)
        if proc.returncode != 0 or not os.path.isfile(out) \
                or os.path.getsize(out) == 0:
            raise ExtractorError("ffmpeg merge failed")
        return out, workdir
    except Exception as e:
        shutil.rmtree(workdir, ignore_errors=True)
        if isinstance(e, ExtractorError):
            raise
        raise ExtractorError(str(e))
