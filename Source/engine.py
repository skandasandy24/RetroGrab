"""Download engine: YouTube (yt-dlp), Instagram (yt-dlp + gallery-dl), Spotify (metadata + YouTube)."""
import logging
import os
import re

import yt_dlp
from yt_dlp.postprocessor import PostProcessor
from yt_dlp.utils import DownloadCancelled, sanitize_filename

import spotify
from common import ffmpeg_location, has_instagram_login, js_runtimes, load_instagram_session


class Cancelled(Exception):
    pass


class JobError(Exception):
    pass


THUMB_ONLY = "Thumbnail only"
VIDEO_SORT = {"mp4": ["ext:mp4:m4a"], "webm": ["ext:webm:webm"], "mkv": ["res"]}


def human_bytes(n):
    if not n:
        return "?"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TB"


def human_time(s):
    if s is None:
        return "--:--"
    s = int(s)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60:02d}:{s % 60:02d}"


class YDLLogger:
    def __init__(self, rep):
        self.rep = rep

    def debug(self, msg):
        if not msg.startswith("[debug] "):
            self.rep.log(msg)

    def info(self, msg):
        self.rep.log(msg)

    def warning(self, msg):
        self.rep.log("WARNING: " + msg)

    def error(self, msg):
        self.rep.log(msg)


def base_opts(rep, cancel, folder, on_saved=None):
    def progress_hook(d):
        if cancel.is_set():
            raise DownloadCancelled("Cancelled by user")
        info = d.get("info_dict") or {}
        if d["status"] == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            done = d.get("downloaded_bytes") or 0
            pct = done * 100 / total if total else None
            if pct is None and d.get("fragment_count"):
                pct = (d.get("fragment_index") or 0) * 100 / d["fragment_count"]
            kind = "audio" if info.get("vcodec") == "none" else ("video" if info.get("acodec") == "none" else "file")
            if kind != "audio" and info.get("height"):
                kind = f"{info['height']}p {kind}"
            rep.progress(pct, f"{(pct or 0):.1f}% of {human_bytes(total)}   ETA {human_time(d.get('eta'))}"
                              f"   ({kind} stream)", human_bytes(d.get("speed")) + "/s" if d.get("speed") else "")
            rep.status("Downloading...")
        elif d["status"] == "finished":
            rep.progress(100, "Stream finished.", "")

    def pp_hook(d):
        if cancel.is_set():
            raise DownloadCancelled("Cancelled by user")
        if d["status"] == "started":
            names = {"Merger": "Merging video + audio", "ExtractAudio": "Converting audio",
                     "VideoRemuxer": "Converting video", "EmbedThumbnail": "Embedding thumbnail",
                     "EmbedSubtitle": "Embedding subtitles"}
            pp = d.get("postprocessor", "")
            rep.status(next((v for k, v in names.items() if k in pp), "Processing") + "...")

    def title_hook(d):
        info = d.get("info_dict") or {}
        if info.get("title"):
            idx = info.get("playlist_index")
            n = info.get("n_entries") or info.get("playlist_count")
            prefix = f"[{idx}/{n}] " if idx and n else ""
            rep.title(prefix + info["title"])

    opts = {
        "logger": YDLLogger(rep),
        "noprogress": True,
        "progress_hooks": [title_hook, progress_hook],
        "postprocessor_hooks": [pp_hook],
        "js_runtimes": js_runtimes(),
        "paths": {"home": folder},
        "windowsfilenames": True,
        "retries": 5,
        "fragment_retries": 5,
        "concurrent_fragment_downloads": 4,
        "post_hooks": [on_saved] if on_saved else [],
    }
    ff = ffmpeg_location()
    if ff:
        opts["ffmpeg_location"] = ff
    return opts


def audio_pp(fmt, quality):
    q = "0" if quality.startswith("Best") or fmt in ("wav", "flac") else quality.split()[0]
    return {"key": "FFmpegExtractAudio", "preferredcodec": fmt, "preferredquality": q}


def apply_media_choice(opts, mode, fmt, quality, limit=None):
    """Fill format selection + postprocessors for Video+Audio / Video only / Audio only."""
    pps = opts.setdefault("postprocessors", [])
    if mode == "Audio only":
        opts["format"] = "ba/b"
        pps.append(audio_pp(fmt, quality))
        return
    if quality.startswith("Best"):
        h = ""
    else:  # `limit` is this video's real height for the label (vertical and widescreen videos differ)
        h = f"[height<={limit or quality.split('p')[0]}]"
    opts["format_sort"] = VIDEO_SORT.get(fmt, ["res"])
    if mode == "Video only":
        opts["format"] = f"bv{h}/bv*{h}/bv"
        pps.append({"key": "FFmpegVideoRemuxer", "preferedformat": fmt})
    else:
        opts["format"] = f"bv*{h}+ba/b{h}/bv*+ba/b"
        opts["merge_output_format"] = fmt


def _add_cookies(jar, cookies):
    """Put the (decrypted, in-memory) Instagram session into a cookie jar."""
    import http.cookiejar
    for c in cookies:
        jar.set_cookie(http.cookiejar.Cookie(
            0, c["name"], c["value"], None, False, c["domain"], True, c["domain"].startswith("."),
            c.get("path") or "/", True, bool(c.get("secure")), c.get("expires") or None, False, None, None, {}))


def _run_ydl(opts, urls, cancel, cookies=None, extra_pps=()):
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            if cookies:
                _add_cookies(ydl.cookiejar, cookies)
            for pp, when in extra_pps:
                ydl.add_post_processor(pp, when=when)
            code = ydl.download(urls)
    except DownloadCancelled:
        raise Cancelled()
    except yt_dlp.utils.DownloadError as e:
        if cancel.is_set():
            raise Cancelled()
        raise JobError(re.sub(r"^ERROR:\s*", "", str(e)))
    if cancel.is_set():
        raise Cancelled()
    if code:
        raise JobError("Some items failed - see Tools > Show log.")


# ---------------------------------------------------------------- YouTube
def quality_label(n):
    return {4320: "4320p (8K)", 2160: "2160p (4K)"}.get(n, f"{n}p")


def qualities_from_formats(formats):
    """-> ([labels, highest first], {label: real height}) for the video formats YouTube offers."""
    found = {}
    for f in formats or []:
        height = f.get("height")
        if not height or f.get("vcodec") in (None, "none"):
            continue
        m = re.match(r"(\d{3,4})p", str(f.get("format_note") or ""))
        n = int(m.group(1)) if m else min(height, f.get("width") or height)  # the "p" number is the short side
        found[n] = max(found.get(n, 0), height)
    return [quality_label(n) for n in sorted(found, reverse=True)], {quality_label(n): h for n, h in found.items()}


def video_qualities(url):
    """Asks YouTube which qualities one video really has. Nothing is downloaded."""
    class Quiet:
        def debug(self, msg): pass
        def info(self, msg): pass
        def warning(self, msg): pass
        def error(self, msg): pass

    opts = {"logger": Quiet(), "quiet": True, "no_warnings": True, "skip_download": True, "noplaylist": True,
            "socket_timeout": 12, "retries": 1, "js_runtimes": js_runtimes()}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    labels, heights = qualities_from_formats((info or {}).get("formats"))
    if not labels:
        raise JobError("no video formats found")
    return labels, heights


class PickThumbnail(PostProcessor):
    """Before anything is saved: keep YouTube's original JPGs, so nothing has to be re-encoded."""

    def __init__(self, rep, cancel):
        super().__init__()
        self.rep, self.cancel = rep, cancel

    def run(self, info):
        if self.cancel.is_set():
            raise DownloadCancelled("Cancelled by user")
        idx, n = info.get("playlist_index"), info.get("n_entries") or info.get("playlist_count")
        self.rep.title((f"[{idx}/{n}] " if idx and n else "") + (info.get("title") or info["id"]))
        self.rep.status("Saving thumbnail...")
        thumbs = info.get("thumbnails") or []
        jpgs = [t for t in thumbs if t["url"].split("?")[0].lower().endswith((".jpg", ".jpeg"))]
        info["thumbnails"] = jpgs or thumbs  # sorted worst to best; yt-dlp takes the best one that exists
        return [], info


class ThumbnailSaved(PostProcessor):
    """After the thumbnail is written: report the file, or fail if there wasn't one."""

    def __init__(self, rep):
        super().__init__()
        self.rep = rep

    def run(self, info):
        path = next((t["filepath"] for t in info.get("thumbnails") or [] if t.get("filepath")), None)
        if not path or not os.path.isfile(path):
            raise yt_dlp.utils.DownloadError("Couldn't get this video's thumbnail.")
        idx, n = info.get("playlist_index"), info.get("n_entries") or info.get("playlist_count")
        self.rep.progress(idx * 100 / n if idx and n else 100, "Thumbnail saved.", "")
        self.rep.saved(path, "YouTube")
        return [], info


def run_youtube_thumbnail(opts, url, rep, cancel):
    """Saves only the thumbnail (JPG) of a video, or of every video in a playlist."""
    opts.update(skip_download=True, writethumbnail=True, ignore_no_formats_error=True)
    if not opts["noplaylist"] or "/playlist" in url:
        opts["ignoreerrors"] = "only_download"  # one private video doesn't stop the rest
    opts["outtmpl"]["pl_thumbnail"] = ""  # not the playlist's own cover
    opts["postprocessors"] = [{"key": "FFmpegThumbnailsConvertor", "format": "jpg", "when": "before_dl"}]
    _run_ydl(opts, [url], cancel, extra_pps=[(PickThumbnail(rep, cancel), "pre_process"),
                                             (ThumbnailSaved(rep), "before_dl")])


def run_youtube(job, rep, cancel):
    o = job["opts"]
    folder = os.path.join(o["folder"], "YouTube")
    opts = base_opts(rep, cancel, folder, on_saved=lambda p: rep.saved(p, "YouTube"))
    opts["outtmpl"] = {"default": "%(title).150B [%(id)s].%(ext)s",
                       "pl_video": "%(playlist_title).80B/%(playlist_index)03d - %(title).150B [%(id)s].%(ext)s"}
    opts["noplaylist"] = not o.get("playlist")
    if o["mode"] == THUMB_ONLY:
        run_youtube_thumbnail(opts, job["url"], rep, cancel)
        return
    apply_media_choice(opts, o["mode"], o["fmt"], o["quality"], o.get("height_limit"))
    pps = opts["postprocessors"]
    if o.get("subs") and o["mode"] != "Audio only":
        opts.update(writesubtitles=True, subtitleslangs=["en.*", "en"])
        pps.append({"key": "FFmpegEmbedSubtitle", "already_have_subtitle": False})
    if o.get("thumb") and o["fmt"] not in ("webm", "opus", "wav"):
        opts["writethumbnail"] = True
        pps.append({"key": "EmbedThumbnail", "already_have_thumbnail": False})
    _run_ydl(opts, [job["url"]], cancel)


# -------------------------------------------------------------- Instagram
def instagram_kind(url):
    if re.search(r"instagram\.com/(?:[\w.]+/)?(?:reel|reels|tv)/", url):
        return "reel"
    if re.search(r"instagram\.com/(?:[\w.]+/)?p/", url):
        return "post"
    if "/stories/" in url:
        return "story"
    return "profile"


def _gallery_dl(url, folder, rep, cancel):
    from gallery_dl import config as gconfig, job as gjob, output as goutput

    gconfig.clear()
    gconfig.set((), "base-directory", folder)
    gconfig.set(("extractor",), "directory", ["{username}"])
    gconfig.set(("extractor",), "filename", "{username} {date:%Y-%m-%d} {shortcode}_{num:>02}.{extension}")
    gconfig.set(("extractor", "instagram"), "videos", True)
    gconfig.set(("downloader",), "progress", 0.0)
    gconfig.set(("output",), "mode", "null")
    session = load_instagram_session()
    if session:  # passed in memory - never written to disk unencrypted
        gconfig.set(("extractor", "instagram"), "cookies", {c["name"]: c["value"] for c in session})

    class Out(goutput.NullOutput):
        def start(self, path):
            if cancel.is_set():
                raise Cancelled()
            rep.title(os.path.basename(path))
            rep.progress(None, "Starting...", "")

        def skip(self, path):
            rep.log(f"Already have: {path}")

        def success(self, path):
            Job.count += 1
            rep.progress(100, f"Saved file {Job.count}", "")
            rep.log(f"Saved: {path}")
            rep.saved(path, "Instagram")

        def progress(self, total, done, rate):
            if cancel.is_set():
                raise Cancelled()
            pct = done * 100 / total if total else None
            rep.progress(pct, f"File {Job.count + 1}: {human_bytes(done)} of {human_bytes(total)}",
                         human_bytes(rate) + "/s")

    class Job(gjob.DownloadJob):
        count = 0

        def __init__(self, url, parent=None):
            super().__init__(url, parent)
            self.out = Out()

    login_wall = []

    class Handler(logging.Handler):
        def emit(self, record):
            msg = record.getMessage()
            if "login" in msg.lower():
                login_wall.append(msg)
            rep.log(f"[{record.name}] {msg}")

    handler = Handler(logging.INFO)
    logging.getLogger().addHandler(handler)
    logging.getLogger().setLevel(logging.INFO)
    rep.status("Downloading from Instagram...")
    try:
        status = Job(url).run()
    finally:
        logging.getLogger().removeHandler(handler)
    if cancel.is_set():
        raise Cancelled()
    if Job.count == 0 and status:
        if not has_instagram_login():
            raise JobError("Instagram wants you to log in. Click 'Log in to Instagram' on the Instagram tab.")
        if login_wall:
            raise JobError("Instagram didn't accept your login (it may have expired or been logged out). "
                           "Click 'Log in to Instagram...' again.")
        raise JobError("Instagram download failed - see Tools > Show log.")
    if status & 4:
        raise JobError(f"Saved {Job.count} file(s), but some failed.")


def run_instagram(job, rep, cancel):
    o = job["opts"]
    url = job["url"]
    folder = os.path.join(o["folder"], "Instagram")
    kind = instagram_kind(url)

    if o["ig_mode"] == "Audio only (MP3)" or (kind == "reel" and o["ig_mode"] == "Auto"):
        opts = base_opts(rep, cancel, folder, on_saved=lambda p: rep.saved(p, "Instagram"))
        opts["outtmpl"] = {"default": "%(uploader,channel|instagram).60B - %(title).80B [%(id)s].%(ext)s"}
        opts["noplaylist"] = kind != "profile"
        if o["ig_mode"] == "Audio only (MP3)":
            apply_media_choice(opts, "Audio only", "mp3", "Best")
        else:
            apply_media_choice(opts, "Video + Audio", "mp4", "Best")
        try:
            _run_ydl(opts, [url], cancel, cookies=load_instagram_session())
            return
        except JobError as e:
            if o["ig_mode"] == "Audio only (MP3)":
                if not has_instagram_login():
                    raise JobError(f"{e}  (Tip: log in to Instagram first.)")
                raise
            rep.log(f"yt-dlp couldn't get it ({e}); trying gallery-dl...")
    _gallery_dl(url, folder, rep, cancel)


# ---------------------------------------------------------------- Spotify
def run_spotify(job, rep, cancel):
    o = job["opts"]
    rep.status("Reading Spotify info...")
    rep.progress(None, "Contacting Spotify...", "")
    try:
        name, tracks = spotify.get_tracks(job["url"])
    except RuntimeError as e:
        raise JobError(str(e))
    except Exception as e:
        raise JobError(f"Couldn't read the Spotify link: {e}")
    if not tracks:
        raise JobError("No songs found at that Spotify link.")

    folder = os.path.join(o["folder"], "Spotify")
    if name and o.get("subfolder"):
        folder = os.path.join(folder, sanitize_filename(name))
    fmt = o["fmt"]
    rep.log(f"Spotify: {name or 'single track'} - {len(tracks)} song(s)")

    search_opts = {"logger": YDLLogger(rep), "quiet": True, "extract_flat": "in_playlist",
                   "js_runtimes": js_runtimes(), "noprogress": True}
    failed = []
    remembered = None  # language picked with "use for the rest of this album/playlist"
    ask = getattr(rep, "ask_language", None)
    with yt_dlp.YoutubeDL(search_opts) as searcher:
        for i, t in enumerate(tracks, 1):
            if cancel.is_set():
                raise Cancelled()
            label = f"{', '.join(t['artists'])} - {t['title']}"
            rep.title(f"[{i}/{len(tracks)}] {label}")
            rep.progress(None, "Searching YouTube for the best match...", "")
            rep.status(f"Song {i} of {len(tracks)}")
            try:
                candidates = spotify.gather(searcher, t, log=rep.log)
                if cancel.is_set():
                    raise Cancelled()
                versions = spotify.language_versions(searcher, t, candidates, log=rep.log)
                if cancel.is_set():
                    raise Cancelled()
                if len(versions) >= 2:
                    preferred = spotify.spotify_version(t)
                    if remembered in versions:
                        lang = remembered
                    elif ask:
                        answer = ask(label, list(versions), preferred, len(tracks) > 1)
                        if cancel.is_set():
                            raise Cancelled()
                        if not answer:
                            rep.log(f"Skipped (no language chosen): {label}")
                            continue
                        lang, keep = answer
                        if keep:
                            remembered = lang
                    else:
                        lang = next(iter(versions))
                    rep.log(f"Language for '{label}': {lang.title()}")
                    best = versions[lang]
                    if lang != preferred:
                        t = dict(t, title=f"{spotify.strip_language(t['title'])} [{lang.title()}]")
                        label = f"{', '.join(t['artists'])} - {t['title']}"
                else:
                    best = spotify.find_match(searcher, t, log=rep.log, candidates=candidates)
                base = sanitize_filename(label)[:180]
                target = os.path.join(folder, f"{base}.{fmt}")
                if o.get("skip_existing") and os.path.exists(target):
                    rep.log(f"Already have: {base}")
                    continue
                if not best:
                    raise JobError("no matching song found on YouTube")
                rep.log(f"Match for '{label}': {best.get('title')} ({best.get('channel') or best.get('uploader') or 'YouTube Music'})")

                saved = []
                opts = base_opts(rep, cancel, folder, on_saved=saved.append)
                opts["progress_hooks"] = opts["progress_hooks"][1:]  # keep the Spotify title
                opts["outtmpl"] = {"default": base.replace("%", "%%") + ".%(ext)s"}
                opts["noplaylist"] = True
                apply_media_choice(opts, "Audio only", fmt, o["quality"])
                _run_ydl(opts, [f"https://www.youtube.com/watch?v={best['id']}"], cancel)

                path = saved[-1] if saved else target
                rep.status("Adding song info & cover art...")
                cover_url = t.get("cover") or spotify.track_cover(t["id"])
                cover = spotify.download_bytes(cover_url) if cover_url else None
                try:
                    spotify.tag_file(path, t, cover)
                except Exception as e:
                    rep.log(f"WARNING: couldn't tag {base}: {e}")
                rep.saved(path, "Spotify")
            except Cancelled:
                raise
            except Exception as e:
                failed.append(label)
                rep.log(f"FAILED: {label} - {e}")
    if failed:
        if len(failed) == len(tracks):
            raise JobError("Couldn't download any of the songs - see Tools > Show log.")
        raise JobError(f"{len(tracks) - len(failed)} of {len(tracks)} songs saved; {len(failed)} failed.")


RUNNERS = {"YouTube": run_youtube, "Instagram": run_instagram, "Spotify": run_spotify}
