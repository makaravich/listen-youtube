"""Download the audio track of a YouTube video and fit it into Telegram's upload limit."""
from __future__ import annotations

import copy
import logging
import math
import os
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import yt_dlp

from .config import Config

log = logging.getLogger(__name__)

YOUTUBE_URL_RE = re.compile(
    r"https?://(?:www\.|m\.|music\.)?(?:youtube\.com|youtu\.be|youtube-nocookie\.com)/\S+",
    re.IGNORECASE,
)


Progress = Callable[[str], None]


def _noop(_: str) -> None:
    pass


def bar(frac: float, width: int = 10) -> str:
    n = max(0, min(width, round(frac * width)))
    return "▰" * n + "▱" * (width - n) + f" {frac * 100:.0f}%"


def _mmss(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 60}:{sec % 60:02d}"


class DownloadError(Exception):
    """User-facing failure; the message is shown in the chat."""


@dataclass
class AudioResult:
    title: str
    uploader: str
    duration: int
    url: str
    parts: list[Path] = field(default_factory=list)
    thumbnail: Path | None = None
    bitrate_kbps: int = 0


def find_url(text: str) -> str | None:
    m = YOUTUBE_URL_RE.search(text or "")
    return m.group(0) if m else None


def _ffmpeg(*args: str) -> None:
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise DownloadError(f"ffmpeg error: {res.stderr.strip()[-300:]}")


def _download_hook(progress: Progress):
    def hook(d: dict) -> None:
        if d.get("status") != "downloading":
            return
        total = d.get("total_bytes") or d.get("total_bytes_estimate")
        done = d.get("downloaded_bytes") or 0
        title = (d.get("info_dict") or {}).get("title") or ""
        head = f"{title}\n" if title else ""
        if not total:
            progress(f"{head}Скачиваю… {done / 1048576:.1f} МБ")
            return
        line = f"{head}Скачиваю {bar(done / total)}\n{done / 1048576:.1f} / {total / 1048576:.1f} МБ"
        if d.get("speed"):
            line += f" · {d['speed'] / 1048576:.1f} МБ/с"
        if d.get("eta") is not None:
            line += f" · ещё {_mmss(d['eta'])}"
        progress(line)

    return hook


DEFAULT_FORMAT = "bestaudio[ext=m4a]/bestaudio/best"


def _ydl_opts(cfg: Config, out_dir: Path, progress: Progress, fmt: str = DEFAULT_FORMAT) -> dict:
    opts = {
        # m4a (itag 140/139, AAC) plays in Telegram's audio player without re-encoding.
        "format": fmt,
        "outtmpl": str(out_dir / "source.%(ext)s"),
        "noplaylist": True,
        "writethumbnail": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "retries": 3,
        "socket_timeout": 30,
        "progress_hooks": [_download_hook(progress)],
    }
    if cfg.cookies_file:
        opts["cookiefile"] = str(cfg.cookies_file)
    if cfg.proxy:
        opts["proxy"] = cfg.proxy
    return opts


def _make_thumbnail(out_dir: Path) -> Path | None:
    """Telegram wants JPEG, <=320px, <200 KB."""
    src = next((p for p in out_dir.glob("source.*") if p.suffix.lower() in {".jpg", ".jpeg", ".webp", ".png"}), None)
    if not src:
        return None
    dst = out_dir / "thumb.jpg"
    try:
        _ffmpeg("-i", str(src), "-vf", "scale=320:320:force_original_aspect_ratio=decrease", "-q:v", "5", str(dst))
    except DownloadError:
        return None
    return dst if dst.exists() and dst.stat().st_size < 200_000 else None


HEALTHCHECK_URL = "https://www.youtube.com/watch?v=jNQXAC9IVRw"  # "Me at the zoo": 19 s, never removed


def check_access(cfg: Config) -> tuple[bool, str]:
    """Blocking. Resolve formats of a known video with the current cookies, download nothing.

    Returns (ok, human-readable verdict). Also refreshes the cookie file: yt-dlp writes back
    whatever cookies Google rotated, which keeps the session alive.
    """
    if not cfg.cookies_file:
        return False, "Файл cookies не найден (YTDLP_COOKIES)."
    opts = _ydl_opts(cfg, cfg.work_dir, _noop) | {"skip_download": True, "writethumbnail": False}
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(HEALTHCHECK_URL, download=False)
    except yt_dlp.utils.DownloadError as e:
        msg = str(e)
        if "Sign in to confirm" in msg:
            return False, "Cookies протухли: YouTube снова просит подтвердить, что я не бот. Нужно выгрузить свежие."
        return False, f"Проверка не прошла, но причина не в cookies: {msg.removeprefix('ERROR: ')[:300]}"
    audio_formats = [f for f in info.get("formats") or [] if f.get("acodec") not in (None, "none")]
    if not audio_formats:
        return False, "YouTube отдал данные, но без аудиопотоков: возможно, пора обновлять yt-dlp или cookies."
    return True, "Cookies в порядке, YouTube отдаёт аудио."


def _map_error(e: Exception) -> DownloadError:
    msg = str(e)
    if "Sign in to confirm" in msg:
        return DownloadError("YouTube требует подтвердить, что я не бот: нужны свежие cookies (см. README).")
    if "Private video" in msg or "members-only" in msg:
        return DownloadError("Видео приватное или только для спонсоров.")
    if "live event" in msg or "is_live" in msg:
        return DownloadError("Прямую трансляцию скачать нельзя, дождись записи.")
    return DownloadError(f"yt-dlp: {msg.removeprefix('ERROR: ')[:400]}")


def _copy_info(obj):
    """Deep-copy an extractor result, sharing what cannot be copied.

    Right after a stream ends YouTube serves the recording as live_status=post_live, and yt-dlp
    builds those formats with lazily generated fragment lists (a LazyList over a generator).
    copy.deepcopy dies on them with "cannot pickle 'generator' object" — every link to a
    just-finished stream failed that way until YouTube finished processing it (2026-12-27).
    Containers are copied, so processing one copy never mutates the other; the lazy leaves are
    shared, which is safe: a LazyList caches what it has produced and a generator function is
    simply called again.
    """
    if isinstance(obj, dict):
        return {k: _copy_info(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_copy_info(v) for v in obj]
    try:
        return copy.deepcopy(obj)
    except TypeError:
        return obj


def probe(cfg: Config, url: str) -> dict:
    """Blocking. Fetch metadata and the format list, download nothing.

    The result is a processed copy (formats sorted, protocol filled in) for looking at, with the
    raw extractor output under "_raw" for download(): re-processing an already processed result
    in a new YoutubeDL gets 403 on the stream URLs, the raw one downloads fine.
    """
    opts = _ydl_opts(cfg, cfg.work_dir, _noop) | {"skip_download": True, "writethumbnail": False}
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            raw = ydl.extract_info(url, download=False, process=False)
            info = ydl.process_ie_result(_copy_info(raw), download=False)
    except yt_dlp.utils.DownloadError as e:
        raise _map_error(e) from e
    if info.get("is_live"):
        raise DownloadError("Прямую трансляцию скачать нельзя, дождись записи.")
    if info.get("live_status") == "post_live":
        log.info("post_live recording (YouTube still processing it): %s", url)
    info["_raw"] = raw
    info["_probed_at"] = time.time()
    return info


# ---------------------------------------------------------------------------
# Audio tracks (dubs)

# Names for the languages the owner actually picks; the rest come from yt-dlp's format_note.
LANG_NAMES = {"ru": "Русский", "en": "English", "be": "Беларуская", "uk": "Українська", "pl": "Polski"}
PRIORITY_LANGS = tuple(LANG_NAMES)


@dataclass
class Track:
    lang: str  # yt-dlp language code as in the formats, e.g. "en-US"
    label: str
    original: bool
    priority: bool  # shown without expanding the full list


def _audio_formats(info: dict) -> list[dict]:
    """Direct (non-HLS) audio-only formats, worst to best as yt-dlp sorted them."""
    return [
        f for f in info.get("formats") or []
        if f.get("vcodec") in (None, "none")
        and f.get("acodec") not in (None, "none")
        and f.get("protocol") in ("https", "http")
    ]


def _is_original(f: dict) -> bool:
    return (f.get("language_preference") or -1) >= 10 or "original" in (f.get("format_note") or "")


def _track_label(lang: str, note: str) -> str:
    base = lang.split("-")[0].lower()
    if base in LANG_NAMES:
        return LANG_NAMES[base]
    # "English (US) original (default), low" -> "English (US)"
    name = re.sub(r"\s+(original|\(default\)|dubbed(-auto)?)\b", "", note.split(",")[0]).strip()
    return name or lang


def audio_tracks(info: dict) -> list[Track]:
    """Distinct audio languages, original first, then RU/EN/BE/UK/PL, then the rest A-Z.

    Fewer than two languages means there is nothing to choose: an empty list.
    """
    by_lang: dict[str, Track] = {}
    for f in _audio_formats(info):
        lang = f.get("language")
        if not lang:
            continue
        t = by_lang.get(lang)
        if t is None:
            base = lang.split("-")[0].lower()
            t = by_lang[lang] = Track(lang, _track_label(lang, f.get("format_note") or ""), False, base in PRIORITY_LANGS)
        if _is_original(f):
            t.original = True
    if len(by_lang) < 2:
        return []

    def key(t: Track):
        base = t.lang.split("-")[0].lower()
        prio = PRIORITY_LANGS.index(base) if base in PRIORITY_LANGS else len(PRIORITY_LANGS)
        return (not t.original, prio, t.label.lower())

    return sorted(by_lang.values(), key=key)


# ---------------------------------------------------------------------------
# Format choice: prefer a stream that needs no re-encoding

def _est_size(f: dict, duration: int) -> float:
    size = f.get("filesize") or f.get("filesize_approx")
    if size:
        return float(size)
    kbps = f.get("abr") or f.get("tbr") or 0
    return kbps * 1000 / 8 * duration if kbps and duration else float("inf")


def _pick_format(cfg: Config, info: dict, lang: str | None) -> str:
    """yt-dlp format spec for the wanted track.

    Order: the best m4a that fits the upload limit as is (140, then 139 at ~48 kbps HE-AAC),
    else the smallest m4a if it's already low-bitrate (cut into parts without re-encoding),
    else the best audio of that track, to be re-encoded.
    """
    fmts = _audio_formats(info)
    if not fmts:
        return DEFAULT_FORMAT if not lang else f"bestaudio[language={lang}]/{DEFAULT_FORMAT}"
    if lang is None:
        # The track yt-dlp ranks best (the original one when the video has dubs).
        lang = fmts[-1].get("language")
    same = [f for f in fmts if f.get("language") == lang] or fmts
    duration = int(info.get("duration") or 0)

    m4a = sorted((f for f in same if f.get("ext") == "m4a"), key=lambda f: f.get("abr") or f.get("tbr") or 0, reverse=True)
    for f in m4a:
        if _est_size(f, duration) <= cfg.max_upload_bytes:
            return f["format_id"]
    if m4a and (m4a[-1].get("abr") or m4a[-1].get("tbr") or 999) <= cfg.min_bitrate_kbps * 1.15:
        return m4a[-1]["format_id"]
    return same[-1]["format_id"]


def download(cfg: Config, url: str, out_dir: Path, progress: Progress = _noop,
             info: dict | None = None, lang: str | None = None) -> AudioResult:
    """Blocking: run it in a thread. `progress` gets human-readable status lines.

    `info` is a probe() result to reuse (saves a YouTube request); `lang` picks the audio track.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    if info is None:
        info = probe(cfg, url)
    fmt = _pick_format(cfg, info, lang)
    log.info("format %s (lang=%s) for %s", fmt, lang, url)
    try:
        with yt_dlp.YoutubeDL(_ydl_opts(cfg, out_dir, progress, fmt)) as ydl:
            info = ydl.process_ie_result(_copy_info(info["_raw"]), download=True)
    except yt_dlp.utils.DownloadError as e:
        raise _map_error(e) from e

    audio = (info.get("requested_downloads") or [{}])[0].get("filepath")
    if not audio or not Path(audio).exists():
        raise DownloadError("yt-dlp ничего не скачал.")
    audio = Path(audio)

    result = AudioResult(
        title=info.get("title") or "audio",
        uploader=info.get("uploader") or info.get("channel") or "",
        duration=int(info.get("duration") or 0),
        url=info.get("webpage_url") or url,
        thumbnail=_make_thumbnail(out_dir),
    )
    result.parts, result.bitrate_kbps = _fit(cfg, audio, result.duration, out_dir, lambda t: progress(f"{result.title}\n{t}"))
    return result


# ---------------------------------------------------------------------------
# Fitting into the upload limit

def _kbps(path: Path, duration: int) -> int:
    return round(path.stat().st_size * 8 / duration / 1000) if duration > 0 else 0


def _fit(cfg: Config, audio: Path, duration: int, out_dir: Path, progress: Progress) -> tuple[list[Path], int]:
    """Return a list of .m4a files, each under the upload limit, and the bitrate to mention (0 = full quality)."""
    limit = cfg.max_upload_bytes
    is_m4a = audio.suffix.lower() == ".m4a"
    src_kbps = _kbps(audio, duration)
    # 140 (~128 kbps) is "full quality"; 139 (~48 kbps HE-AAC) is worth a note in the caption.
    shown_kbps = 0 if src_kbps >= 100 else src_kbps

    if is_m4a and audio.stat().st_size <= limit:
        return [audio], shown_kbps

    if duration <= 0:
        raise DownloadError("Не удалось узнать длительность видео.")

    # Already a low-bitrate m4a (139): cutting by time is instant, re-encoding would only lose quality.
    if is_m4a and src_kbps <= cfg.min_bitrate_kbps * 1.15:
        return _split(audio, src_kbps, duration, limit, out_dir, progress), src_kbps

    # Bitrate that fits the whole track into one file (5% margin for the container).
    fit_kbps = int(limit * 8 * 0.95 / duration / 1000)
    kbps = min(cfg.bitrate_kbps, fit_kbps)
    if kbps >= cfg.min_bitrate_kbps:
        dst = out_dir / "audio.m4a"
        _encode(audio, dst, kbps, duration, out_dir, progress)
        return [dst], kbps

    # Too long even at the minimum bitrate: encode once, then cut into parts by time.
    kbps = cfg.min_bitrate_kbps
    full = out_dir / "full.m4a"
    _encode(audio, full, kbps, duration, out_dir, progress)
    return _split(full, kbps, duration, limit, out_dir, progress), kbps


def _split(src: Path, kbps: int, duration: int, limit: int, out_dir: Path, progress: Progress) -> list[Path]:
    part_sec = int(limit * 8 * 0.9 / (max(kbps, 1) * 1000))
    n = math.ceil(duration / part_sec)
    # Even parts instead of N-1 full ones and a short tail.
    part_sec = math.ceil(duration / n)
    parts = []
    for i in range(n):
        progress(f"Режу на части: {i + 1}/{n}")
        dst = out_dir / f"part{i + 1:02d}.m4a"
        _ffmpeg("-ss", str(i * part_sec), "-t", str(part_sec), "-i", str(src), "-c", "copy", "-movflags", "+faststart", str(dst))
        parts.append(dst)
    return parts


# Re-encoding runs one ffmpeg per CPU on consecutive slices, then glues them without re-encoding.
# The AAC encoder is single-threaded, so this is ~N times faster on an N-core box.
MIN_SLICE_SEC = 300


def _encode(src: Path, dst: Path, kbps: int, duration: int, out_dir: Path, progress: Progress) -> None:
    # Low bitrates are almost always speech (lectures, podcasts): mono at 24 kHz sounds better there
    # and halves the encoder's work.
    mono = kbps < 64
    extra = ["-ac", "1", "-ar", "24000"] if mono else ["-ac", "2"]
    n = max(1, min(os.cpu_count() or 1, duration // MIN_SLICE_SEC))
    log.info("encoding %s -> %s at %dk, %s, %d slice(s)", src.name, dst.name, kbps, "mono" if mono else "stereo", n)
    label = f"Сжимаю до {kbps} kbps"
    progress(f"{label} {bar(0)}")

    slice_sec = math.ceil(duration / n)
    outs = [dst] if n == 1 else [out_dir / f"slice{i:02d}.m4a" for i in range(n)]
    done = [0.0] * n  # encoded seconds per slice
    started = time.monotonic()

    def run(i: int) -> None:
        seek = ["-ss", str(i * slice_sec), "-t", str(slice_sec)] if n > 1 else []
        cmd = [
            "nice", "-n", "10",
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostats", "-y",
            *seek, "-i", str(src), "-vn", "-c:a", "aac", "-b:a", f"{kbps}k", *extra,
            "-movflags", "+faststart", "-progress", "pipe:1", str(outs[i]),
        ]
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
            # Drain stderr in the background so a chatty failure can't block the pipe.
            err: list[str] = []
            t = threading.Thread(target=lambda: err.append(proc.stderr.read()), daemon=True)
            t.start()
            for line in proc.stdout:
                # -progress emits key=value blocks; out_time_us is the encoded position.
                if line.startswith("out_time_us="):
                    try:
                        done[i] = int(line.split("=", 1)[1]) / 1_000_000
                    except ValueError:
                        continue
                    progress(f"{label} {bar(min(sum(done) / duration, 1))}")
            proc.wait()
            t.join()
        if proc.returncode != 0:
            raise DownloadError(f"ffmpeg error: {''.join(err).strip()[-300:]}")

    with ThreadPoolExecutor(max_workers=n) as pool:
        for fut in [pool.submit(run, i) for i in range(n)]:
            fut.result()

    if n > 1:
        listing = out_dir / "slices.txt"
        listing.write_text("".join(f"file '{p.name}'\n" for p in outs))
        _ffmpeg("-f", "concat", "-safe", "0", "-i", str(listing), "-c", "copy", "-movflags", "+faststart", str(dst))
        for p in outs:
            p.unlink(missing_ok=True)
    log.info("encoded in %.0f s", time.monotonic() - started)
