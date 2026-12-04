"""
Seal Desktop - Core Downloader
Wraps yt-dlp with rich state management, sequential queue processing,
audio/video stream merging, pause/resume, and multi-download handling.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields, replace
from enum import Enum, auto
from pathlib import Path

import yt_dlp

from .ffmpeg_utils import get_ffmpeg_path
from .js_runtime import get_javascript_runtimes
from .logger import YtDlpLogger, get_logger
from .settings import settings

_log = get_logger()
TRANSLATED_SUBTITLE_LIMIT = 5
TRANSLATED_SUBTITLE_BACKOFF_SECONDS = (60, 300)
TRANSLATED_SUBTITLE_MIN_GAP_SECONDS = 10
_translated_subtitle_lock = threading.Lock()
_last_translated_subtitle_start = 0.0

# ──────────────────────────────────────────────
# State enums
# ──────────────────────────────────────────────


class DownloadState(Enum):
    IDLE = auto()
    QUEUED = auto()
    FETCHING_INFO = auto()
    DOWNLOADING = auto()
    DOWNLOADING_PLAYLIST = auto()
    PAUSED = auto()
    CONVERTING = auto()
    COMPLETED = auto()
    CANCELLED = auto()
    ERROR = auto()


class YtDlpFailureKind(Enum):
    RATE_LIMITED = "RATE_LIMITED"
    BOT_CHECK = "BOT_CHECK"
    SIGN_IN_REQUIRED = "SIGN_IN_REQUIRED"
    FORMAT_UNAVAILABLE = "FORMAT_UNAVAILABLE"
    JS_CHALLENGE = "JS_CHALLENGE"
    COOKIE_FILE_IO = "COOKIE_FILE_IO"
    NETWORK = "NETWORK"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class YtDlpFailure:
    kind: YtDlpFailureKind
    headline: str
    hint: str


@dataclass
class SubtitlePlan:
    safe_manual: list[str] = field(default_factory=list)
    safe_auto: list[str] = field(default_factory=list)
    translated_auto: list[str] = field(default_factory=list)
    cap_applied: bool = False

    @property
    def safe_languages(self) -> list[str]:
        return list(dict.fromkeys(self.safe_manual + self.safe_auto))


@dataclass(frozen=True)
class AudioTrack:
    language: str
    label: str
    is_original: bool
    is_auto_dub: bool
    format_ids: tuple[str, ...]


def classify_ytdlp_failure(output_lines: list[str] | str) -> YtDlpFailure:
    """Classify yt-dlp diagnostics while ignoring cookie-save cleanup noise."""
    lines = output_lines.splitlines() if isinstance(output_lines, str) else output_lines
    output = [str(line).strip() for line in lines if str(line).strip()]
    errors = [line for line in output if "ERROR:" in line.upper()]
    meaningful_errors = [
        line
        for line in errors
        if not (
            "bad file descriptor" in line.casefold()
            and "save_cookies" in "\n".join(output).casefold()
        )
    ]
    cookie_failure = "bad file descriptor" in "\n".join(output).casefold() and (
        "save_cookies" in "\n".join(output).casefold()
    )
    headline = (
        meaningful_errors[0]
        if meaningful_errors
        else (
            errors[0]
            if errors
            else (output[0] if output else "yt-dlp did not provide an error message.")
        )
    )
    searchable = headline.casefold()
    full_output = "\n".join(output).casefold()
    if "http error 429" in searchable or "too many requests" in searchable:
        kind = YtDlpFailureKind.RATE_LIMITED
        hint = "Retry subtitles later; repeated requests may remain rate-limited."
    elif "sign in to confirm you" in searchable and "not a bot" in searchable:
        kind = YtDlpFailureKind.BOT_CHECK
        hint = "Update the app/yt-dlp, or use your own cookies.txt if appropriate."
    elif (
        "sign in" in searchable
        or re.search(r"\bage\b", searchable)
        or "private video" in searchable
        or "members-only" in searchable
    ):
        kind = YtDlpFailureKind.SIGN_IN_REQUIRED
        hint = "This media may require access; only use your own cookies.txt."
    elif "requested format is not available" in searchable:
        kind = YtDlpFailureKind.FORMAT_UNAVAILABLE
        hint = "Choose another quality or format."
    elif (
        "n challenge" in full_output
        or "javascript runtime" in full_output
        or "challenge solver" in full_output
    ):
        kind = YtDlpFailureKind.JS_CHALLENGE
        hint = "Some formats may be missing; update the app/yt-dlp and check JavaScript runtime support."
    elif (cookie_failure and not meaningful_errors) or (
        "cookies file" in searchable
        and ("does not exist" in searchable or "private copy" in searchable)
    ):
        kind = YtDlpFailureKind.COOKIE_FILE_IO
        headline = next(
            (line for line in output if "bad file descriptor" in line.casefold()), headline
        )
        hint = "The cookie file could not be saved safely; retry after updating the app."
    elif any(
        term in searchable
        for term in (
            "timed out",
            "connection",
            "network",
            "http error",
            "unable to download webpage",
            "unable to connect",
        )
    ):
        kind = YtDlpFailureKind.NETWORK
        hint = "Check your connection or proxy settings, then retry."
    else:
        kind = YtDlpFailureKind.UNKNOWN
        hint = "Check the diagnostics log for details, then retry."
    return YtDlpFailure(kind, headline, hint)


def _language_code(key: str) -> str:
    return key.casefold().removesuffix("-orig")


def _requested_language(key: str, requested: list[str]) -> bool:
    if "all" in requested:
        return True
    code = _language_code(key)
    return any(
        code == language or code.startswith(f"{language}-") or language.startswith(f"{code}-")
        for language in requested
        if language
    )


def plan_subtitles(
    info: dict,
    subtitle_languages: str,
    subtitle_source: str = "both",
    translated_limit: int = TRANSLATED_SUBTITLE_LIMIT,
) -> SubtitlePlan:
    """Split requested manual/original captions from translated auto-captions."""
    requested = [part.strip().casefold() for part in subtitle_languages.split(",") if part.strip()]
    if not requested:
        return SubtitlePlan()

    entries = info.get("entries") or []
    candidates = entries if info.get("_type") == "playlist" and entries else [info]
    manual_keys: set[str] = set()
    auto_keys: set[str] = set()
    original_languages: set[str] = set()
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        if subtitle_source in ("manual", "both"):
            manual_keys.update(candidate.get("subtitles") or {})
        if subtitle_source in ("auto", "both"):
            auto_keys.update(candidate.get("automatic_captions") or {})
        original = candidate.get("language")
        if isinstance(original, str) and original.strip():
            original_languages.add(_language_code(original.strip()))

    manual = sorted(key for key in manual_keys if _requested_language(key, requested))
    safe_manual = manual if subtitle_source in ("manual", "both") else []
    safe_auto: list[str] = []
    translated: list[str] = []
    manual_codes = {_language_code(key) for key in safe_manual}

    for key in sorted(auto_keys):
        if not _requested_language(key, requested):
            continue
        code = _language_code(key)
        if any(
            code == manual_code
            or code.startswith(f"{manual_code}-")
            or manual_code.startswith(f"{code}-")
            for manual_code in manual_codes
        ):
            continue
        if key.casefold().endswith("-orig") or any(
            code == original or code.startswith(f"{original}-") or original.startswith(f"{code}-")
            for original in original_languages
        ):
            safe_auto.append(key)
        else:
            translated.append(key)

    limit = max(0, translated_limit)
    cap_applied = len(translated) > limit
    return SubtitlePlan(
        safe_manual=safe_manual,
        safe_auto=safe_auto,
        translated_auto=translated[:limit],
        cap_applied=cap_applied,
    )


_AUDIO_LANGUAGE_RE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$")


def format_selector(audio_lang: str | None, prefer_mp4: bool = True) -> str:
    if audio_lang is None:
        return "bv*[ext=mp4]+ba[ext=m4a]/bv*+ba/b" if prefer_mp4 else "bv*+ba/b"
    if not _AUDIO_LANGUAGE_RE.fullmatch(audio_lang):
        raise ValueError("Invalid audio language code.")
    if prefer_mp4:
        return (
            f"bv*[ext=mp4]+ba[language^={audio_lang}][ext=m4a]/"
            f"bv*+ba[language^={audio_lang}]/"
            "bv*[ext=mp4]+ba[ext=m4a]/bv*+ba/b"
        )
    return f"bv*+ba[language^={audio_lang}]/bv*+ba/b"


def audio_format_selector(audio_lang: str | None) -> str:
    if audio_lang is None:
        return "bestaudio/best"
    if not _AUDIO_LANGUAGE_RE.fullmatch(audio_lang):
        raise ValueError("Invalid audio language code.")
    return f"bestaudio[language^={audio_lang}]/bestaudio/best"


def audio_tracks(formats: list[dict]) -> list[AudioTrack]:
    grouped: dict[tuple[str, bool, bool], dict[str, object]] = {}
    for fmt in formats:
        if fmt.get("vcodec") != "none" or fmt.get("acodec") in (None, "none"):
            continue
        language = fmt.get("language")
        if not isinstance(language, str) or not language.strip():
            continue
        language = language.strip()
        note = str(fmt.get("format_note") or "").strip()
        normalized_note = note.casefold().replace("_", "-")
        is_auto_dub = (
            "auto-dub" in normalized_note
            or "dubbed-auto" in normalized_note
            or ("auto" in normalized_note and "dub" in normalized_note)
        )
        is_original = "original" in normalized_note
        key = (language.casefold(), is_original, is_auto_dub)
        group = grouped.setdefault(
            key,
            {
                "language": language,
                "label": note or language,
                "format_ids": [],
            },
        )
        format_id = str(fmt.get("format_id") or "")
        ids = group["format_ids"]
        if format_id and format_id not in ids:
            ids.append(format_id)

    tracks = [
        AudioTrack(
            language=str(value["language"]),
            label=str(value["label"]),
            is_original=key[1],
            is_auto_dub=key[2],
            format_ids=tuple(value["format_ids"]),
        )
        for key, value in grouped.items()
    ]
    return sorted(tracks, key=lambda track: (not track.is_original, track.language.casefold()))


# ──────────────────────────────────────────────
# Data classes
# ──────────────────────────────────────────────


@dataclass
class DownloadPreferences:
    extract_audio: bool = False
    subtitles_only: bool = False
    download_mode: str = "video"  # "video" | "audio" | "subtitles"
    audio_format: str = "mp3"  # mp3 | m4a | opus | flac | wav | best
    video_format: str = "bestvideo+bestaudio/best"
    video_quality: str = "best"  # best | 2160 | 1440 | 1080 | 720 | 480 | 360
    video_container: str = "mp4"  # mp4 | mkv
    video_codec: str = "h264"  # h264 | auto | vp9 | av1
    embed_metadata: bool = True
    embed_thumbnail: bool = True
    embed_subtitles: bool = False
    # "manual" = uploaded subs only, "auto" = auto-generated only, "both" = both sources
    subtitle_source: str = "manual"
    subtitle_languages: str = "en"
    audio_language: str = ""
    extract_chapters: bool = False
    sponsorblock_remove: bool = False  # Remove sponsor/intro/outro segments
    output_dir: str = str(Path.home() / "Downloads" / "Seal")
    output_template: str = "%(title).200B.%(ext)s"
    playlist_subdir: bool = True
    restrict_filenames: bool = False
    proxy: str = ""
    rate_limit: str = ""  # e.g. "1M"
    concurrent_fragments: int = 4
    use_aria2c: bool = False
    cookies_file: str = ""
    extra_args: str = ""


@dataclass
class VideoInfo:
    title: str = ""
    uploader: str = ""
    duration: int = 0  # seconds
    thumbnail: str = ""
    url: str = ""
    ext: str = ""
    filesize: int = 0
    is_playlist: bool = False
    playlist_count: int = 0
    formats: list = field(default_factory=list)


@dataclass
class DownloadTask:
    task_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    url: str = ""
    title: str = "Unknown"
    state: DownloadState = DownloadState.IDLE
    progress: float = 0.0  # 0.0 – 1.0
    speed: str = ""
    eta: str = ""
    size: str = ""
    error: str = ""
    playlist_index: int = 0
    playlist_count: int = 0
    thumbnail_url: str = ""
    output_path: str = ""
    is_audio: bool = False
    is_subtitles: bool = False
    is_playlist: bool = False
    subtitle_warning: bool = False
    subtitle_state: str = "NOT_REQUESTED"
    subtitle_reason: str = ""
    subtitle_attempts: int = 0
    warnings: list[str] = field(default_factory=list)
    failure_kind: str = ""
    error_hint: str = ""
    subtitle_retry_only: bool = False
    prefs: DownloadPreferences = field(default_factory=DownloadPreferences)
    uploader: str = ""
    duration_str: str = ""
    quality_label: str = ""
    estimated_size: str = ""


# ──────────────────────────────────────────────
# Progress hook helpers
# ──────────────────────────────────────────────


def _fmt_bytes(n: int | None) -> str:
    if n is None:
        return ""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024.0:
            return f"{n:.1f} {unit}"
        n /= 1024.0
    return str(n)


def _fmt_speed(bps: float | None) -> str:
    if bps is None:
        return ""
    return _fmt_bytes(int(bps)) + "/s"


def _fmt_eta(seconds: int | None) -> str:
    if seconds is None:
        return ""
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h:d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


# ──────────────────────────────────────────────
# Main Downloader
# ──────────────────────────────────────────────


class Downloader:
    """
    Download manager supporting both sequential batch queues and direct execution.
    Manages task lifecycles: Queued -> Fetching -> Downloading -> Paused / Completed.
    """

    def __init__(self, max_concurrent_downloads: int = 1, persist_queue: bool = False) -> None:
        self._tasks: dict[str, DownloadTask] = {}
        self._queue: list[str] = []  # Ordered task_ids
        self._threads: dict[str, threading.Thread] = {}
        self._cancel_flags: dict[str, threading.Event] = {}
        self._pause_flags: dict[str, threading.Event] = {}
        self._lock = threading.RLock()
        self._queue_running: bool = False
        self._active_task_id: str | None = None
        # Semaphore controlling how many tasks may download simultaneously
        self._max_concurrent = max(1, min(4, max_concurrent_downloads))
        self._dl_semaphore = threading.Semaphore(self._max_concurrent)
        self._persist_queue_enabled = persist_queue
        # Track all currently active (running) task IDs
        self._active_task_ids: set[str] = set()

        # Callbacks – set by the UI layer
        self.on_task_updated: Callable[[DownloadTask], None] = lambda _: None
        self.on_info_fetched: Callable[[VideoInfo], None] = lambda _: None
        self.on_error: Callable[[str, str], None] = lambda _id, _msg: None
        self.on_queue_status_changed: Callable[[bool], None] = lambda _: None
        if self._persist_queue_enabled:
            self._restore_pending_queue()

    # ── Public API ────────────────────────────

    def fetch_info(self, url: str, prefs: DownloadPreferences) -> VideoInfo | None:
        """Synchronously fetch video/playlist metadata (runs in caller's thread)."""
        ydl_opts = self._base_opts(prefs, quiet=True)
        ydl_opts.update(
            {
                "skip_download": True,
                "dump_single_json": True,
                "flat_playlist": True,
                "noplaylist": False,
                "playlistend": 1,
            }
        )
        try:
            with self.open_youtube_dl(prefs, ydl_opts) as ydl:
                info = ydl.extract_info(url, download=False)
                if info is None:
                    return None
                is_pl = info.get("_type") == "playlist"
                entries = info.get("entries") or []
                first = entries[0] if entries else info
                return VideoInfo(
                    title=info.get("title") or first.get("title") or "Unknown",
                    uploader=first.get("uploader") or first.get("channel") or "",
                    duration=first.get("duration") or 0,
                    thumbnail=first.get("thumbnail") or "",
                    url=url,
                    ext=first.get("ext") or "",
                    filesize=first.get("filesize_approx") or 0,
                    is_playlist=is_pl,
                    playlist_count=len(entries) if is_pl else 1,
                    formats=first.get("formats") or [],
                )
        except Exception:  # noqa: BLE001
            return None

    @contextmanager
    def open_youtube_dl(self, prefs: DownloadPreferences, options: dict) -> Iterator:
        """Create a yt-dlp instance with a private per-process cookie copy."""
        ydl_options = dict(options)
        cookie_copy: Path | None = None
        configured_path = prefs.cookies_file.strip()
        if configured_path:
            cookie_source = Path(configured_path).expanduser()
            if not cookie_source.is_file():
                raise yt_dlp.utils.DownloadError("The configured cookies file does not exist.")
            fd, temp_path = tempfile.mkstemp(prefix="seal-cookies-", suffix=".txt")
            os.close(fd)
            cookie_copy = Path(temp_path)
            try:
                shutil.copyfile(cookie_source, cookie_copy)
                try:
                    os.chmod(cookie_copy, 0o600)
                except OSError:
                    _log.debug("Could not restrict permissions on temporary cookie copy")
                ydl_options["cookiefile"] = str(cookie_copy)
            except OSError as exc:
                try:
                    cookie_copy.unlink(missing_ok=True)
                except OSError as cleanup_error:
                    _log.error(
                        "Could not remove incomplete temporary cookies copy: %s", cleanup_error
                    )
                raise yt_dlp.utils.DownloadError(
                    f"Could not make a private copy of the configured cookies file: {exc}"
                ) from exc

        try:
            ydl = yt_dlp.YoutubeDL(ydl_options)
            ydl.__enter__()
            try:
                yield ydl
            except BaseException as primary_error:
                try:
                    ydl.__exit__(
                        type(primary_error),
                        primary_error,
                        primary_error.__traceback__,
                    )
                except OSError as cleanup_error:
                    _log.warning(
                        "yt-dlp cleanup failed after a download error: %s",
                        cleanup_error,
                    )
                raise
            else:
                ydl.__exit__(None, None, None)
        finally:
            if cookie_copy is not None:
                try:
                    cookie_copy.unlink(missing_ok=True)
                except OSError as exc:
                    _log.error("Could not remove temporary cookies copy: %s", exc)

    def queue_download(self, url: str, prefs: DownloadPreferences) -> str:
        """
        Stage a download in the queue without running it immediately.
        Returns the new task_id.
        """
        task = DownloadTask(
            url=url,
            is_audio=prefs.extract_audio and not prefs.subtitles_only,
            is_subtitles=prefs.subtitles_only,
            prefs=prefs,
            state=DownloadState.QUEUED,
        )
        with self._lock:
            self._tasks[task.task_id] = task
            self._queue.append(task.task_id)

        self._persist_queue()
        self._update_task(task)

        # Pre-fetch metadata in background so queue items display title, size, and quality
        threading.Thread(
            target=self._prefetch_task_info,
            args=(task.task_id,),
            daemon=True,
            name=f"seal-prefetch-{task.task_id[:8]}",
        ).start()

        # If queue is already running, advance queue
        if self._queue_running and not self._active_task_id:
            self._process_next_in_queue()
        return task.task_id

    @staticmethod
    def _validate_download_result(
        info: dict, task: DownloadTask, prefs: DownloadPreferences
    ) -> None:
        if prefs.subtitles_only:
            return

        requested_formats = info.get("requested_formats") or []
        if len(requested_formats) < 2:
            return

        output_path = Path(task.output_path) if task.output_path else None
        if output_path is None or not output_path.is_file():
            raise yt_dlp.utils.DownloadError(
                "The media streams downloaded, but the merged output file was not found."
            )

        format_ids = {str(fmt.get("format_id", "")) for fmt in requested_formats}
        if any(output_path.stem.endswith(f".f{format_id}") for format_id in format_ids):
            raise yt_dlp.utils.DownloadError(
                "The media streams downloaded, but yt-dlp did not merge them into one file."
            )

    def set_max_concurrent(self, n: int) -> None:
        """Adjust the maximum number of simultaneous downloads at runtime."""
        n = max(1, min(4, n))
        should_advance = False
        with self._lock:
            if n == self._max_concurrent:
                return
            should_advance = n > self._max_concurrent and self._queue_running
            self._max_concurrent = n
            self._dl_semaphore = threading.Semaphore(n)
        if should_advance:
            for _ in range(n):
                self._process_next_in_queue()

    def start_download(self, url: str, prefs: DownloadPreferences) -> str:
        """Queue and immediately trigger sequential download processing."""
        task_id = self.queue_download(url, prefs)
        self.start_queue()
        return task_id

    def retry_download(self, task_id: str) -> bool:
        """Re-queue a failed task without creating a duplicate task or card."""
        with self._lock:
            task = self._tasks.get(task_id)
            if not task or task.state != DownloadState.ERROR:
                return False

            task.state = DownloadState.QUEUED
            task.progress = 0.0
            task.speed = ""
            task.eta = ""
            task.size = ""
            task.error = ""
            task.output_path = ""
            task.subtitle_warning = False
            task.subtitle_state = "NOT_REQUESTED"
            task.subtitle_reason = ""
            task.subtitle_attempts = 0
            task.warnings.clear()
            task.subtitle_retry_only = False
            task.failure_kind = ""
            task.error_hint = ""
            self._cancel_flags.pop(task_id, None)
            self._pause_flags.pop(task_id, None)
            if task_id not in self._queue:
                self._queue.append(task_id)
            self._update_task(task)

        self._persist_queue()
        self.start_queue()
        return True

    def retry_subtitles(self, task_id: str) -> bool:
        """Retry only subtitle extraction for a completed media task."""
        with self._lock:
            task = self._tasks.get(task_id)
            if (
                not task
                or task.state != DownloadState.COMPLETED
                or not task.url
                or task.subtitle_state not in ("PENDING_RETRY", "FAILED")
            ):
                return False
            task.subtitle_retry_only = True
            task.state = DownloadState.QUEUED
            task.progress = 0.0
            task.error = ""
            task.error_hint = ""
            task.failure_kind = ""
            task.subtitle_state = "NOT_REQUESTED"
            task.subtitle_reason = ""
            task.warnings = [
                warning for warning in task.warnings if "subtitle" not in warning.casefold()
            ]
            task.subtitle_warning = bool(task.warnings)
            self._cancel_flags.pop(task_id, None)
            self._pause_flags.pop(task_id, None)
            if task_id not in self._queue:
                self._queue.append(task_id)
            self._update_task(task)

        self._persist_queue()
        self.start_queue()
        return True

    def queue_subtitle_retry(
        self,
        url: str,
        prefs: DownloadPreferences,
        title: str = "",
        output_path: str = "",
    ) -> str:
        """Create a subtitle-only retry task from a history entry."""
        task = DownloadTask(
            url=url,
            title=title or url,
            output_path=output_path,
            state=DownloadState.QUEUED,
            is_audio=prefs.extract_audio,
            is_subtitles=prefs.subtitles_only,
            prefs=prefs,
            subtitle_state="PENDING_RETRY",
            subtitle_retry_only=True,
        )
        with self._lock:
            self._tasks[task.task_id] = task
            self._queue.append(task.task_id)
        self._persist_queue()
        self._update_task(task)
        self.start_queue()
        return task.task_id

    def start_queue(self) -> None:
        """Start sequential download processing for all queued tasks."""
        with self._lock:
            self._queue_running = True
        self.on_queue_status_changed(True)
        threading.Thread(
            target=self._process_next_in_queue,
            daemon=True,
            name="seal-queue-start",
        ).start()

    def pause_queue(self) -> None:
        """Pause sequential processing."""
        with self._lock:
            self._queue_running = False
        self.on_queue_status_changed(False)

    def is_queue_running(self) -> bool:
        return self._queue_running

    def pause_download(self, task_id: str) -> None:
        """Pause a specific downloading or queued task."""
        with self._lock:
            task = self._tasks.get(task_id)
            if not task:
                return

            if task.state == DownloadState.QUEUED:
                task.state = DownloadState.PAUSED
                self._update_task(task)
                self._persist_queue()
                return

            if task.state in (
                DownloadState.DOWNLOADING,
                DownloadState.DOWNLOADING_PLAYLIST,
                DownloadState.FETCHING_INFO,
            ):
                task.state = DownloadState.PAUSED
                if task_id in self._pause_flags:
                    self._pause_flags[task_id].set()
                if task_id in self._cancel_flags:
                    self._cancel_flags[task_id].set()
                self._update_task(task)
                self._persist_queue()

    def resume_download(self, task_id: str) -> None:
        """Resume a paused task without forcibly restarting a stopped queue."""
        with self._lock:
            task = self._tasks.get(task_id)
            if not task or task.state != DownloadState.PAUSED:
                return
            task.state = DownloadState.QUEUED
            self._update_task(task)
            should_resume_queue = self._queue_running

        self._persist_queue()
        self.on_queue_status_changed(should_resume_queue)
        # Only continue the queue if it was already running; a paused task should
        # remain queued until the queue is explicitly started again.
        if should_resume_queue and not self._active_task_id:
            threading.Thread(
                target=self._process_next_in_queue,
                daemon=True,
                name="seal-queue-resume",
            ).start()

    def cancel_download(self, task_id: str) -> None:
        """Cancel an active task."""
        with self._lock:
            ev = self._cancel_flags.get(task_id)
            task = self._tasks.get(task_id)
            if task:
                task.state = DownloadState.CANCELLED
                self._update_task(task)
        if ev:
            ev.set()
        self._persist_queue()

    def delete_task(self, task_id: str) -> None:
        """Completely remove a task from memory and queue, cancelling if active."""
        self.cancel_download(task_id)
        with self._lock:
            if task_id in self._queue:
                self._queue.remove(task_id)
            self._tasks.pop(task_id, None)
            self._threads.pop(task_id, None)
            self._cancel_flags.pop(task_id, None)
            self._pause_flags.pop(task_id, None)
            was_active = self._active_task_id == task_id
            if was_active:
                self._active_task_id = None

        self._persist_queue()
        # Always advance queue when running — not only when the deleted task was
        # the active one. Fixes B1: deleting a PAUSED/QUEUED task while another
        # download was active would leave the queue frozen.
        if self._queue_running:
            threading.Thread(
                target=self._process_next_in_queue,
                daemon=True,
                name="seal-queue-after-delete",
            ).start()

    def get_tasks(self) -> list[DownloadTask]:
        with self._lock:
            return list(self._tasks.values())

    def get_queued_count(self) -> int:
        with self._lock:
            return sum(1 for t in self._tasks.values() if t.state == DownloadState.QUEUED)

    def clear_completed(self) -> None:
        with self._lock:
            done = [
                k
                for k, v in self._tasks.items()
                if v.state
                in (DownloadState.COMPLETED, DownloadState.CANCELLED, DownloadState.ERROR)
            ]
            for k in done:
                if k in self._queue:
                    self._queue.remove(k)
                self._tasks.pop(k, None)
                self._threads.pop(k, None)
                self._cancel_flags.pop(k, None)
                self._pause_flags.pop(k, None)
        self._persist_queue()

    def reorder_queue(self, task_id: str, direction: int) -> bool:
        """
        Move a queued task up (-1) or down (+1) in the queue.
        Returns True if moved, False otherwise.
        """
        with self._lock:
            queued_ids = self._queued_ids_locked()
            if task_id not in queued_ids:
                return False
            new_idx = queued_ids.index(task_id) + direction
            if not 0 <= new_idx < len(queued_ids):
                return False
            queued_ids.remove(task_id)
            queued_ids.insert(new_idx, task_id)
            self._replace_queued_order_locked(queued_ids)
        self._persist_queue()
        return True

    def move_queue_item(self, task_id: str, position: int) -> bool:
        """Move a queued task to a zero-based position among queued tasks."""
        with self._lock:
            queued_ids = self._queued_ids_locked()
            if task_id not in queued_ids or not queued_ids:
                return False
            target = max(0, min(position, len(queued_ids) - 1))
            queued_ids.remove(task_id)
            queued_ids.insert(target, task_id)
            self._replace_queued_order_locked(queued_ids)
        self._persist_queue()
        return True

    def get_queue_positions(self) -> dict[str, int]:
        """Return one-based positions for queued tasks."""
        with self._lock:
            return {task_id: index for index, task_id in enumerate(self._queued_ids_locked(), 1)}

    def get_queue_order(self) -> list[str]:
        """Return queued task IDs in their current execution order."""
        with self._lock:
            return self._queued_ids_locked()

    def _queued_ids_locked(self) -> list[str]:
        return [
            task_id
            for task_id in self._queue
            if (task := self._tasks.get(task_id)) and task.state == DownloadState.QUEUED
        ]

    def _replace_queued_order_locked(self, queued_ids: list[str]) -> None:
        replacements = iter(queued_ids)
        queued_set = set(queued_ids)
        self._queue = [
            next(replacements) if task_id in queued_set else task_id for task_id in self._queue
        ]

    def _restore_pending_queue(self) -> None:
        pending = settings.get("pending_downloads", [])
        if not isinstance(pending, list):
            _log.warning("Ignoring invalid persisted download queue")
            return

        valid_pref_names = {item.name for item in fields(DownloadPreferences)}
        for record in pending:
            if not isinstance(record, dict):
                continue
            url = record.get("url")
            if not isinstance(url, str) or not url:
                continue
            raw_prefs = record.get("prefs")
            if not isinstance(raw_prefs, dict):
                raw_prefs = {}
            prefs_data = {key: value for key, value in raw_prefs.items() if key in valid_pref_names}
            try:
                prefs = DownloadPreferences(**prefs_data)
            except (TypeError, ValueError) as exc:
                _log.warning("Skipping a queued download with invalid preferences: %s", exc)
                continue

            task_id = record.get("task_id")
            if not isinstance(task_id, str) or not task_id or task_id in self._tasks:
                task_id = str(uuid.uuid4())
            was_paused = record.get("state") == DownloadState.PAUSED.name
            try:
                subtitle_attempts = max(0, int(record.get("subtitle_attempts") or 0))
            except (TypeError, ValueError):
                subtitle_attempts = 0
            raw_warnings = record.get("warnings")
            warnings = (
                [warning for warning in raw_warnings if isinstance(warning, str)]
                if isinstance(raw_warnings, list)
                else []
            )
            task = DownloadTask(
                task_id=task_id,
                url=url,
                title=str(record.get("title") or "Unknown"),
                state=DownloadState.PAUSED if was_paused else DownloadState.QUEUED,
                is_audio=prefs.extract_audio and not prefs.subtitles_only,
                is_subtitles=prefs.subtitles_only,
                is_playlist=bool(record.get("is_playlist", False)),
                prefs=prefs,
                subtitle_state=str(record.get("subtitle_state") or "NOT_REQUESTED"),
                subtitle_reason=str(record.get("subtitle_reason") or ""),
                subtitle_attempts=subtitle_attempts,
                warnings=warnings,
                subtitle_retry_only=bool(record.get("subtitle_retry_only", False)),
            )
            self._tasks[task_id] = task
            self._queue.append(task_id)

        if self._tasks:
            _log.info("Restored %d pending download(s) from the previous session", len(self._tasks))

    def _persist_queue(self) -> None:
        if not self._persist_queue_enabled:
            return
        terminal_states = {
            DownloadState.COMPLETED,
            DownloadState.CANCELLED,
            DownloadState.ERROR,
        }
        with self._lock:
            pending = [
                {
                    "task_id": task.task_id,
                    "url": task.url,
                    "title": task.title,
                    "state": task.state.name,
                    "is_playlist": task.is_playlist,
                    "subtitle_state": task.subtitle_state,
                    "subtitle_reason": task.subtitle_reason,
                    "subtitle_attempts": task.subtitle_attempts,
                    "warnings": task.warnings,
                    "subtitle_retry_only": task.subtitle_retry_only,
                    "prefs": asdict(task.prefs),
                }
                for task_id in self._queue
                if (task := self._tasks.get(task_id)) and task.state not in terminal_states
            ]
        settings.set("pending_downloads", pending)

    # ── Queue Runner ──────────────────────────

    def _process_next_in_queue(self) -> None:
        """Selects and triggers the next task sequentially (one after one)."""
        thread: threading.Thread | None = None
        with self._lock:
            if not self._queue_running:
                return

            # With concurrent support we may launch multiple tasks
            if len(self._active_task_ids) >= self._max_concurrent:
                return

            # Find next QUEUED task in queue order
            next_task: DownloadTask | None = None
            for tid in self._queue:
                t = self._tasks.get(tid)
                if t and t.state == DownloadState.QUEUED and tid not in self._active_task_ids:
                    next_task = t
                    break

            if not next_task:
                return

            self._active_task_id = next_task.task_id
            self._active_task_ids.add(next_task.task_id)
            cancel_ev = threading.Event()
            pause_ev = threading.Event()
            self._cancel_flags[next_task.task_id] = cancel_ev
            self._pause_flags[next_task.task_id] = pause_ev

            thread = threading.Thread(
                target=self._worker,
                args=(next_task, next_task.prefs, cancel_ev, pause_ev),
                daemon=True,
                name=f"seal-dl-{next_task.task_id[:8]}",
            )
            self._threads[next_task.task_id] = thread
            thread.start()

    def _on_task_finished(self, task_id: str) -> None:
        """Called when a worker finishes its run; triggers the next queued item."""
        with self._lock:
            if self._active_task_id == task_id:
                self._active_task_id = None
            self._active_task_ids.discard(task_id)

        self._persist_queue()
        if self._queue_running:
            # Potentially start the next task now that a slot has freed up
            self._process_next_in_queue()

    # ── Internal Worker ───────────────────────

    def _update_task(self, task: DownloadTask) -> None:
        with self._lock:
            # Guard: if the task was deleted while a background thread was still
            # running (e.g. prefetch), do NOT re-insert it (fixes ghost-task bug B2).
            if task.task_id not in self._tasks:
                return
            self._tasks[task.task_id] = task
        self.on_task_updated(task)

    def _prefetch_task_info(self, task_id: str) -> None:
        """Fetch video metadata in background for queued tasks without starting download."""
        with self._lock:
            task = self._tasks.get(task_id)
            if not task or task.state not in (DownloadState.QUEUED, DownloadState.PAUSED):
                return
            prefs = task.prefs
            url = task.url

        ydl_opts = self._base_opts(prefs, quiet=True)
        ydl_opts.update(
            {
                "skip_download": True,
                "extract_flat": "in_playlist",
                "noplaylist": False,
                "playlistend": 1,
            }
        )

        if prefs.extract_audio:
            ydl_opts["format"] = "bestaudio/best"
        else:
            if prefs.video_quality == "best":
                ydl_opts["format"] = "bestvideo+bestaudio/best"
            else:
                h = prefs.video_quality
                ydl_opts["format"] = f"bestvideo[height<={h}]+bestaudio/best[height<={h}]"

            if prefs.video_codec == "h264":
                ydl_opts["format_sort"] = ["vcodec:h264", "acodec:m4a"]
            elif prefs.video_codec == "vp9":
                ydl_opts["format_sort"] = ["vcodec:vp9"]
            elif prefs.video_codec == "av1":
                ydl_opts["format_sort"] = ["vcodec:av01"]

        try:
            with self.open_youtube_dl(prefs, ydl_opts) as ydl:
                info = ydl.extract_info(url, download=False)
                if not info:
                    return

            with self._lock:
                task = self._tasks.get(task_id)
                if not task:
                    return

                entries = info.get("entries") or []
                first = entries[0] if entries else info
                task.is_playlist = info.get("_type") == "playlist"
                task.playlist_count = len(entries) if task.is_playlist else 0

                # Title
                raw_title = info.get("title") or first.get("title")
                if raw_title:
                    task.title = raw_title

                # Thumbnail & Uploader
                task.thumbnail_url = first.get("thumbnail") or info.get("thumbnail") or ""
                task.uploader = first.get("uploader") or first.get("channel") or ""

                # Duration
                dur = first.get("duration") or 0
                if dur:
                    task.duration_str = _fmt_eta(dur)

                # Quality Label
                if prefs.subtitles_only:
                    task.quality_label = f"Subtitles · {prefs.subtitle_languages.upper()}"
                    task.is_subtitles = True
                elif prefs.extract_audio:
                    task.quality_label = f"Audio · {prefs.audio_format.upper()}"
                else:
                    res = first.get("resolution")
                    if not res and first.get("height"):
                        res = f"{first.get('height')}p"
                    codec_tag = prefs.video_codec.upper() if prefs.video_codec != "auto" else "Auto"
                    task.quality_label = f"{res} · {codec_tag}" if res else codec_tag

                # Estimated size calculation
                est_bytes = None
                req_fmts = first.get("requested_formats")
                if req_fmts:
                    sz_parts = []
                    for f in req_fmts:
                        sz = f.get("filesize") or f.get("filesize_approx")
                        if not sz and f.get("tbr") and dur:
                            sz = int(f.get("tbr") * 1024 * dur / 8)
                        if sz:
                            sz_parts.append(sz)
                    if sz_parts:
                        est_bytes = sum(sz_parts)

                if not est_bytes:
                    est_bytes = first.get("filesize") or first.get("filesize_approx")
                if not est_bytes and dur and first.get("tbr"):
                    est_bytes = int(first.get("tbr") * 1024 * dur / 8)

                if est_bytes and est_bytes > 0:
                    task.estimated_size = f"~{_fmt_bytes(est_bytes)}"
                    if not task.size:
                        task.size = task.estimated_size

            self._update_task(task)
            self._persist_queue()

        except Exception as exc:  # noqa: BLE001
            _log.warning("Could not prefetch metadata for %s: %s", url, exc)

    def _worker(
        self,
        task: DownloadTask,
        prefs: DownloadPreferences,
        cancel_ev: threading.Event,
        pause_ev: threading.Event,
    ) -> None:
        task.state = DownloadState.FETCHING_INFO
        retry_only = task.subtitle_retry_only
        media_complete = retry_only and not prefs.subtitles_only
        self._update_task(task)
        _log.info("Starting download: %s", task.url)
        output_lines: list[str] = []
        try:
            info_opts = self._base_opts(prefs, quiet=True, output_lines=output_lines)
            info_opts.update({"skip_download": True, "noplaylist": False})
            reload_attempts = 0
            while True:
                try:
                    with self.open_youtube_dl(prefs, info_opts) as ydl:
                        info = ydl.extract_info(task.url, download=False)
                    break
                except yt_dlp.utils.YoutubeDLError as exc:
                    if (
                        prefs.subtitles_only
                        and reload_attempts == 0
                        and "the page needs to be reloaded" in str(exc).casefold()
                    ):
                        reload_attempts += 1
                        continue
                    raise
            if not info:
                raise yt_dlp.utils.DownloadError("yt-dlp returned no media information.")

            first = (info.get("entries") or [info])[0] or info
            task.title = info.get("title") or first.get("title") or task.url
            task.thumbnail_url = first.get("thumbnail") or info.get("thumbnail") or ""
            task.is_playlist = info.get("_type") == "playlist"
            task.playlist_count = len(info.get("entries") or []) if task.is_playlist else 0
            task.uploader = first.get("uploader") or first.get("channel") or ""
            self._update_task(task)

            if cancel_ev.is_set():
                task.state = DownloadState.PAUSED if pause_ev.is_set() else DownloadState.CANCELLED
                self._update_task(task)
                return

            requested_subtitles = prefs.embed_subtitles or prefs.subtitles_only
            plan = (
                plan_subtitles(info, prefs.subtitle_languages, prefs.subtitle_source)
                if requested_subtitles
                else SubtitlePlan()
            )
            if plan.cap_applied:
                task.warnings.append(
                    f"Only the first {TRANSLATED_SUBTITLE_LIMIT} translated subtitle languages were requested."
                )

            if task.subtitle_retry_only:
                retry_plan = plan
                if not retry_plan.safe_languages and not retry_plan.translated_auto:
                    task.subtitle_state = "FAILED"
                    task.subtitle_reason = "No requested subtitle tracks are available."
                    task.warnings.append(task.subtitle_reason)
                else:
                    self._run_translated_subtitle_pass(
                        task,
                        prefs,
                        info,
                        retry_plan,
                        cancel_ev,
                        pause_ev,
                        output_lines,
                        retry_only=True,
                    )
                task.subtitle_retry_only = False
            else:
                task.state = (
                    DownloadState.DOWNLOADING_PLAYLIST
                    if task.is_playlist
                    else DownloadState.DOWNLOADING
                )
                self._update_task(task)

                safe_opts = self._build_opts(
                    task,
                    prefs,
                    cancel_ev,
                    pause_ev,
                    output_lines=output_lines,
                    subtitle_plan=plan,
                    subtitle_pass="safe",
                )
                safe_line_start = len(output_lines)
                downloaded_info: dict | None = None
                try:
                    downloaded_info = self._process_download_result(task, prefs, info, safe_opts)
                    safe_error = self._subtitle_error_from_lines(output_lines[safe_line_start:])
                    if safe_error:
                        raise yt_dlp.utils.DownloadError(safe_error)
                    self._validate_download_result(downloaded_info or info, task, prefs)
                    if plan.safe_languages and task.subtitle_state == "NOT_REQUESTED":
                        task.subtitle_state = "OK"
                    media_complete = not prefs.subtitles_only
                except Exception as exc:  # noqa: BLE001
                    failure = classify_ytdlp_failure(output_lines + [str(exc)])
                    if (
                        requested_subtitles
                        and plan.safe_languages
                        and self._is_subtitle_failure(failure, exc)
                        and not prefs.subtitles_only
                        and not cancel_ev.is_set()
                        and not pause_ev.is_set()
                    ):
                        task.subtitle_state = "FAILED"
                        task.subtitle_reason = failure.headline
                        task.warnings.append(
                            f"Original/manual subtitles failed: {failure.headline}"
                        )
                        _log.warning(
                            "Safe subtitles failed for %s; retrying media without subtitles",
                            task.url,
                        )
                        media_opts = self._build_opts(
                            task,
                            replace(prefs, embed_subtitles=False),
                            cancel_ev,
                            pause_ev,
                            output_lines=output_lines,
                            subtitle_plan=SubtitlePlan(),
                            subtitle_pass="safe",
                        )
                        downloaded_info = self._process_download_result(
                            task, prefs, info, media_opts
                        )
                        self._validate_download_result(downloaded_info or info, task, prefs)
                        media_complete = True
                    else:
                        raise

                self._record_audio_fallback(
                    task,
                    prefs,
                    downloaded_info if isinstance(downloaded_info, dict) else info,
                    output_lines,
                )
                if any("n challenge solving failed" in line.casefold() for line in output_lines):
                    warning = "Some formats may be missing; update the app/yt-dlp and check JavaScript runtime support."
                    if warning not in task.warnings:
                        task.warnings.append(warning)
                if plan.translated_auto:
                    self._run_translated_subtitle_pass(
                        task,
                        prefs,
                        info,
                        plan,
                        cancel_ev,
                        pause_ev,
                        output_lines,
                    )

            if pause_ev.is_set() or cancel_ev.is_set():
                if media_complete:
                    task.subtitle_state = "PENDING_RETRY"
                    task.subtitle_reason = "Subtitle request was interrupted."
                    task.warnings.append(task.subtitle_reason)
                    task.state = DownloadState.COMPLETED
                else:
                    task.state = (
                        DownloadState.PAUSED if pause_ev.is_set() else DownloadState.CANCELLED
                    )
            else:
                task.state = DownloadState.COMPLETED
                task.progress = 1.0
                if task.output_path.endswith(".part"):
                    cleaned = task.output_path[:-5]
                    if Path(cleaned).exists():
                        task.output_path = cleaned
                if prefs.subtitles_only:
                    self._find_subtitle_output(task, prefs)
                _log.info("Completed: %s -> %s", task.url, task.output_path)
            task.subtitle_warning = bool(task.warnings)
            self._update_task(task)

        except yt_dlp.utils.DownloadError as exc:
            if pause_ev.is_set():
                task.state = DownloadState.PAUSED
            elif cancel_ev.is_set():
                task.state = DownloadState.CANCELLED
            else:
                task.state = DownloadState.ERROR
                failure = classify_ytdlp_failure(output_lines + [str(exc)])
                task.failure_kind = failure.kind.value
                task.error = failure.headline
                task.error_hint = failure.hint
                _log.error("DownloadError for %s: %s", task.url, failure.headline)
            self._update_task(task)
        except Exception as exc:  # noqa: BLE001
            if pause_ev.is_set():
                task.state = DownloadState.PAUSED
            elif cancel_ev.is_set():
                task.state = DownloadState.CANCELLED
            else:
                task.state = DownloadState.ERROR
                failure = classify_ytdlp_failure(output_lines + [str(exc)])
                task.failure_kind = failure.kind.value
                task.error = failure.headline
                task.error_hint = failure.hint
                _log.exception("Unexpected error for %s", task.url)
            self._update_task(task)
        finally:
            self._on_task_finished(task.task_id)

    @staticmethod
    def _subtitle_error_from_lines(output_lines: list[str]) -> str:
        for line in output_lines:
            if "ERROR:" in line.upper() and any(
                marker in line.casefold() for marker in ("subtitle", "subtitles", "caption")
            ):
                return line.strip()
        return ""

    @staticmethod
    def _is_subtitle_failure(failure: YtDlpFailure, exc: Exception) -> bool:
        combined = f"{failure.headline} {exc}".casefold()
        return "subtitle" in combined or "caption" in combined

    def _process_download_result(
        self,
        task: DownloadTask,
        prefs: DownloadPreferences,
        info: dict,
        options: dict,
    ) -> dict | None:
        with self.open_youtube_dl(prefs, options) as ydl:
            process_result = getattr(ydl, "process_ie_result", None)
            if callable(process_result):
                result = process_result(info, download=True)
                return result if isinstance(result, dict) else None
            else:
                ydl.download([task.url])
        return None

    @staticmethod
    def _find_subtitle_output(task: DownloadTask, prefs: DownloadPreferences) -> None:
        if task.output_path and Path(task.output_path).exists():
            return
        out_dir = Path(prefs.output_dir)
        if not out_dir.exists():
            return
        candidates = [path for ext in (".srt", ".vtt", ".ass") for path in out_dir.glob(f"*{ext}")]
        if candidates:
            candidates.sort(key=lambda path: path.stat().st_mtime, reverse=True)
            task.output_path = str(candidates[0])

    def _run_translated_subtitle_pass(
        self,
        task: DownloadTask,
        prefs: DownloadPreferences,
        info: dict,
        plan: SubtitlePlan,
        cancel_ev: threading.Event,
        pause_ev: threading.Event,
        output_lines: list[str],
        retry_only: bool = False,
    ) -> None:
        global _last_translated_subtitle_start
        if not retry_only and not plan.translated_auto:
            return
        total_attempts = len(TRANSLATED_SUBTITLE_BACKOFF_SECONDS) + 1
        for attempt in range(total_attempts):
            if cancel_ev.is_set() or pause_ev.is_set():
                task.subtitle_state = "PENDING_RETRY"
                task.subtitle_reason = "Subtitle request was interrupted."
                task.warnings.append(task.subtitle_reason)
                return

            acquired = False
            try:
                while not acquired:
                    acquired = _translated_subtitle_lock.acquire(timeout=0.1)
                    if not acquired and (cancel_ev.is_set() or pause_ev.is_set()):
                        break
                if not acquired:
                    task.subtitle_state = "PENDING_RETRY"
                    task.subtitle_reason = "Subtitle request was interrupted."
                    task.warnings.append(task.subtitle_reason)
                    return

                wait_for = max(
                    0.0,
                    TRANSLATED_SUBTITLE_MIN_GAP_SECONDS
                    - (time.monotonic() - _last_translated_subtitle_start),
                )
                if cancel_ev.wait(wait_for) or pause_ev.is_set():
                    task.subtitle_state = "PENDING_RETRY"
                    task.subtitle_reason = "Subtitle request was interrupted."
                    task.warnings.append(task.subtitle_reason)
                    return
                _last_translated_subtitle_start = time.monotonic()
                task.subtitle_attempts += 1
                subtitle_pass = "retry" if retry_only else "translated"
                line_start = len(output_lines)
                try:
                    options = self._build_opts(
                        task,
                        prefs,
                        cancel_ev,
                        pause_ev,
                        output_lines=output_lines,
                        subtitle_plan=plan,
                        subtitle_pass=subtitle_pass,
                    )
                    self._process_download_result(task, prefs, info, options)
                    logged_error = self._subtitle_error_from_lines(output_lines[line_start:])
                    if logged_error:
                        raise yt_dlp.utils.DownloadError(logged_error)
                    if task.subtitle_state != "FAILED":
                        task.subtitle_state = "OK"
                        task.subtitle_reason = ""
                    return
                except Exception as exc:  # noqa: BLE001
                    if cancel_ev.is_set() or pause_ev.is_set():
                        task.subtitle_state = "PENDING_RETRY"
                        task.subtitle_reason = "Subtitle request was interrupted."
                        task.warnings.append(task.subtitle_reason)
                        return
                    failure = classify_ytdlp_failure(output_lines[line_start:] + [str(exc)])
                    _log.warning(
                        "Translated subtitle pass failed for %s: %s",
                        task.url,
                        failure.headline,
                    )
            finally:
                if acquired:
                    _translated_subtitle_lock.release()

            task.subtitle_reason = failure.headline
            if failure.kind == YtDlpFailureKind.RATE_LIMITED:
                if attempt < len(TRANSLATED_SUBTITLE_BACKOFF_SECONDS):
                    delay = TRANSLATED_SUBTITLE_BACKOFF_SECONDS[attempt]
                    if cancel_ev.wait(delay) or pause_ev.is_set():
                        task.subtitle_state = "PENDING_RETRY"
                        task.warnings.append(
                            f"Translated subtitles pending retry: {failure.headline}"
                        )
                        return
                    continue
                task.subtitle_state = "PENDING_RETRY"
                task.warnings.append(
                    f"Translated subtitles pending retry after {task.subtitle_attempts} attempts: "
                    f"{failure.headline}"
                )
                return

            task.subtitle_state = "FAILED"
            task.warnings.append(f"Translated subtitles failed: {failure.headline}")
            return

        task.subtitle_state = "PENDING_RETRY"
        task.warnings.append("Translated subtitles pending retry.")

    @staticmethod
    def _record_audio_fallback(
        task: DownloadTask,
        prefs: DownloadPreferences,
        info: dict,
        output_lines: list[str],
    ) -> None:
        requested = prefs.audio_language
        if not requested:
            return
        formats = info.get("formats") or []
        format_map = {str(fmt.get("format_id", "")): fmt for fmt in formats}
        requested_formats = info.get("requested_downloads") or info.get("requested_formats") or []
        actual_audio = next(
            (
                fmt
                for fmt in requested_formats
                if isinstance(fmt, dict)
                and fmt.get("vcodec") == "none"
                and fmt.get("acodec") not in (None, "none")
            ),
            None,
        )
        if actual_audio and not actual_audio.get("language"):
            actual_audio = format_map.get(str(actual_audio.get("format_id", "")), actual_audio)
        for line in output_lines:
            match = re.search(r"Downloading\s+\d+\s+format\(s\):\s*(.+)", line, re.IGNORECASE)
            if not match or actual_audio:
                continue
            for format_id in reversed(match.group(1).split("+")):
                candidate = format_map.get(format_id.strip())
                if candidate and candidate.get("vcodec") == "none":
                    actual_audio = candidate
                    break
        if not actual_audio:
            return
        language = str(actual_audio.get("language") or "")
        if not language.casefold().startswith(requested.casefold()):
            task.warnings.append(
                "Requested dub not available for this video; original audio was used."
            )

    def _progress_hook(
        self, task: DownloadTask, cancel_ev: threading.Event, pause_ev: threading.Event
    ) -> Callable:
        def hook(d: dict) -> None:
            if pause_ev.is_set() or cancel_ev.is_set():
                raise yt_dlp.utils.DownloadError("Operation interrupted by user")

            status = d.get("status")
            if status == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                downloaded = d.get("downloaded_bytes") or 0
                task.progress = downloaded / total if total else 0.0
                task.speed = _fmt_speed(d.get("speed"))
                task.eta = _fmt_eta(d.get("eta"))
                task.size = _fmt_bytes(total)
                if task.state not in (
                    DownloadState.DOWNLOADING,
                    DownloadState.DOWNLOADING_PLAYLIST,
                    DownloadState.PAUSED,
                ):
                    task.state = DownloadState.DOWNLOADING
                self._update_task(task)

            elif status == "finished":
                if not task.output_path or task.prefs.subtitles_only:
                    fn = d.get("filename") or ""
                    if fn:
                        task.output_path = fn
                task.state = DownloadState.CONVERTING
                task.progress = 0.99
                self._update_task(task)

            elif status == "error":
                task.state = DownloadState.ERROR
                task.error = str(d.get("error") or "Unknown error")
                self._update_task(task)

        return hook

    def _postproc_hook(self, task: DownloadTask) -> Callable:
        def hook(d: dict) -> None:
            if d.get("status") == "finished":
                info = d.get("info_dict") or {}
                final = info.get("filepath") or info.get("filename")
                if final:
                    if not task.prefs.subtitles_only or Path(final).exists():
                        task.output_path = final
                self._update_task(task)

        return hook

    def _playlist_hook(self, task: DownloadTask) -> Callable:
        def hook(d: dict) -> None:
            idx = d.get("playlist_index")
            count = d.get("n_entries")
            if idx:
                task.playlist_index = idx
            if count:
                task.playlist_count = count
            self._update_task(task)

        return hook

    def _base_opts(
        self,
        prefs: DownloadPreferences,
        quiet: bool = False,
        output_lines: list[str] | None = None,
    ) -> dict:
        opts: dict = {
            "quiet": quiet,
            "no_warnings": quiet,
            "ignoreerrors": False,
            "noplaylist": False,
            "logger": YtDlpLogger(output_lines),
        }
        if prefs.proxy:
            opts["proxy"] = prefs.proxy

        ffmpeg_bin = get_ffmpeg_path()
        if ffmpeg_bin:
            opts["ffmpeg_location"] = ffmpeg_bin
        js_runtimes = get_javascript_runtimes()
        if js_runtimes:
            opts["js_runtimes"] = js_runtimes

        return opts

    def _build_opts(
        self,
        task: DownloadTask,
        prefs: DownloadPreferences,
        cancel_ev: threading.Event,
        pause_ev: threading.Event,
        output_lines: list[str] | None = None,
        subtitle_plan: SubtitlePlan | None = None,
        subtitle_pass: str = "all",
    ) -> dict:
        if prefs.audio_language and not _AUDIO_LANGUAGE_RE.fullmatch(prefs.audio_language):
            raise ValueError("Invalid audio language code.")
        out_dir = prefs.output_dir
        Path(out_dir).mkdir(parents=True, exist_ok=True)

        if prefs.playlist_subdir:
            outtmpl = str(
                Path(out_dir) / "%(playlist_title,title|Unknown)s" / prefs.output_template
            )
        else:
            outtmpl = str(Path(out_dir) / prefs.output_template)

        opts = self._base_opts(prefs, quiet=True, output_lines=output_lines)
        opts.update(
            {
                "outtmpl": outtmpl,
                "progress_hooks": [self._progress_hook(task, cancel_ev, pause_ev)],
                "postprocessor_hooks": [self._postproc_hook(task)],
                "match_filter": yt_dlp.utils.match_filter_func("!is_live"),
                "concurrent_fragment_downloads": prefs.concurrent_fragments,
                "retries": 5,
                "fragment_retries": 5,
                "continuedl": True,  # Allows resume from .part files
            }
        )

        has_ffmpeg = bool(opts.get("ffmpeg_location"))

        if subtitle_plan is not None:
            if prefs.subtitles_only or subtitle_pass in ("translated", "retry"):
                opts["skip_download"] = True
            if subtitle_pass == "safe":
                manual_langs = subtitle_plan.safe_manual
                auto_langs = subtitle_plan.safe_auto
            elif subtitle_pass == "translated":
                manual_langs = []
                auto_langs = subtitle_plan.translated_auto
            else:
                manual_langs = subtitle_plan.safe_manual
                auto_langs = list(
                    dict.fromkeys(subtitle_plan.safe_auto + subtitle_plan.translated_auto)
                )

            subtitle_langs = list(dict.fromkeys(manual_langs + auto_langs))
            if subtitle_langs:
                opts["subtitleslangs"] = subtitle_langs
                opts["writesubtitles"] = bool(manual_langs)
                opts["writeautomaticsub"] = bool(auto_langs)
                opts["convertsubtitles"] = "srt"
                if subtitle_pass == "safe":
                    opts["sleep_interval_subtitles"] = 5
                    opts["retries"] = 5
                    opts["extractor_retries"] = 3
                elif subtitle_pass == "translated":
                    opts["sleep_interval_subtitles"] = 10
                    opts["sleep_interval_requests"] = 1
                    opts["retries"] = 3

                if (
                    prefs.embed_subtitles
                    and not prefs.subtitles_only
                    and subtitle_pass == "safe"
                    and has_ffmpeg
                ):
                    opts.setdefault("postprocessors", [])
                    opts["postprocessors"].append(
                        {"key": "FFmpegEmbedSubtitle", "already_have_subtitle": False}
                    )
                if has_ffmpeg and (
                    prefs.subtitles_only or subtitle_pass in ("translated", "retry")
                ):
                    opts.setdefault("postprocessors", [])
                    opts["postprocessors"].append(
                        {
                            "key": "FFmpegSubtitlesConvertor",
                            "format": "srt",
                            "when": "before_dl",
                        }
                    )
        elif prefs.subtitles_only:
            opts["skip_download"] = True
            langs = [s.strip() for s in prefs.subtitle_languages.split(",") if s.strip()]
            if not langs:
                langs = ["en"]
            if "all" in langs:
                opts["allsubtitles"] = True
            else:
                opts["subtitleslangs"] = langs

            src = prefs.subtitle_source or "both"
            if src in ("manual", "both"):
                opts["writesubtitles"] = True
            if src in ("auto", "both"):
                opts["writeautomaticsub"] = True

            opts["convertsubtitles"] = "srt"
            if has_ffmpeg:
                opts.setdefault("postprocessors", [])
                opts["postprocessors"].append(
                    {"key": "FFmpegSubtitlesConvertor", "format": "srt", "when": "before_dl"}
                )

        elif prefs.extract_audio:
            if has_ffmpeg:
                opts["format"] = audio_format_selector(prefs.audio_language or None)
                opts["postprocessors"] = [
                    {
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": prefs.audio_format,
                        "preferredquality": "320" if prefs.audio_format == "mp3" else "0",
                    }
                ]
                if prefs.embed_thumbnail:
                    opts["postprocessors"].append(
                        {"key": "EmbedThumbnail", "already_have_thumbnail": False}
                    )
                    opts["writethumbnail"] = True
                if prefs.embed_metadata:
                    opts["postprocessors"].append({"key": "FFmpegMetadata", "add_metadata": True})
            else:
                # Without ffmpeg, download best direct audio without extraction
                if prefs.audio_language:
                    opts["format"] = (
                        f"bestaudio[language^={prefs.audio_language}]/"
                        "bestaudio[ext=m4a]/bestaudio[ext=mp3]/bestaudio/best"
                    )
                else:
                    opts["format"] = "bestaudio[ext=m4a]/bestaudio[ext=mp3]/bestaudio/best"

        else:
            # Video mode: ensure audio and video are NEVER separated
            container = prefs.video_container or "mp4"

            if has_ffmpeg:
                # With ffmpeg: download best separate video + audio streams and MERGE them into a single file
                if prefs.audio_language:
                    fmt = format_selector(
                        prefs.audio_language,
                        prefer_mp4=container.casefold() == "mp4",
                    )
                    if prefs.video_quality != "best":
                        fmt = fmt.replace(
                            "bv*",
                            f"bv*[height<={prefs.video_quality}]",
                        )
                elif prefs.video_quality == "best":
                    fmt = "bestvideo+bestaudio/best"
                else:
                    h = prefs.video_quality
                    fmt = f"bestvideo[height<={h}]+bestaudio/best[height<={h}]"
                opts["format"] = fmt
                opts["merge_output_format"] = container

                # Codec compatibility preference:
                # By default, yt-dlp prefers AV1 (av01), which causes playback errors
                # ("Pas de module de décodage approprié pour le format: av01")
                # on older VLC builds and systems without AV1 decoders.
                # 'h264' ensures broad playback compatibility across all devices and players.
                if prefs.video_codec == "h264":
                    opts["format_sort"] = ["vcodec:h264", "acodec:m4a"]
                elif prefs.video_codec == "vp9":
                    opts["format_sort"] = ["vcodec:vp9"]
                elif prefs.video_codec == "av1":
                    opts["format_sort"] = ["vcodec:av01"]

                if prefs.embed_metadata:
                    opts.setdefault("postprocessors", [])
                    opts["postprocessors"].append({"key": "FFmpegMetadata", "add_metadata": True})
                if prefs.extract_chapters:
                    opts["addchapters"] = True
                if prefs.sponsorblock_remove:
                    opts.setdefault("postprocessors", [])
                    opts["postprocessors"].append(
                        {
                            "key": "SponsorBlock",
                            "categories": ["sponsor", "intro", "outro", "selfpromo", "filler"],
                        }
                    )
                    opts["postprocessors"].append(
                        {
                            "key": "ModifyChapters",
                            "remove_sponsor_segments": [
                                "sponsor",
                                "intro",
                                "outro",
                                "selfpromo",
                                "filler",
                            ],
                        }
                    )
                if prefs.embed_subtitles and subtitle_plan is None:
                    langs = [s.strip() for s in prefs.subtitle_languages.split(",") if s.strip()]
                    if not langs:
                        langs = ["en"]
                    opts["subtitleslangs"] = langs
                    # Choose subtitle source(s)
                    if prefs.subtitle_source in ("manual", "both"):
                        opts["writesubtitles"] = True
                    if prefs.subtitle_source in ("auto", "both"):
                        opts["writeautomaticsub"] = True
                    # Convert to SRT for maximum compatibility
                    opts["convertsubtitles"] = "srt"
                    opts.setdefault("postprocessors", [])
                    opts["postprocessors"].append(
                        {"key": "FFmpegEmbedSubtitle", "already_have_subtitle": False}
                    )
                if prefs.subtitles_only or subtitle_pass in ("translated", "retry"):
                    opts.setdefault("postprocessors", [])
                    opts["postprocessors"].append(
                        {
                            "key": "FFmpegSubtitlesConvertor",
                            "format": "srt",
                            "when": "before_dl",
                        }
                    )
            else:
                # WITHOUT ffmpeg: yt-dlp CANNOT merge separate video and audio streams!
                # If we used bestvideo+bestaudio, it would leave two unmerged files.
                # Therefore, only request a pre-muxed format containing both streams.
                if prefs.audio_language:
                    lang = prefs.audio_language
                    if not _AUDIO_LANGUAGE_RE.fullmatch(lang):
                        raise ValueError("Invalid audio language code.")
                    if prefs.video_quality == "best":
                        fmt = f"best[language^={lang}][ext=mp4]/best[language^={lang}]/best"
                    else:
                        h = prefs.video_quality
                        fmt = (
                            f"best[height<={h}][language^={lang}][ext=mp4]/"
                            f"best[height<={h}][language^={lang}]/best[height<={h}]/best"
                        )
                elif prefs.video_quality == "best":
                    fmt = "best[ext=mp4]/best"
                else:
                    h = prefs.video_quality
                    fmt = f"best[height<={h}][ext=mp4]/best[height<={h}]/best"
                opts["format"] = fmt
                if prefs.video_codec == "h264":
                    opts["format_sort"] = ["vcodec:h264", "acodec:m4a"]

        if prefs.restrict_filenames:
            opts["restrictfilenames"] = True

        if prefs.rate_limit:
            opts["ratelimit"] = prefs.rate_limit

        if prefs.use_aria2c:
            opts["external_downloader"] = "aria2c"
            opts["external_downloader_args"] = [
                "--min-split-size=1M",
                "--max-connection-per-server=16",
                "--max-concurrent-downloads=16",
                "--split=16",
            ]

        # Extra raw args
        if prefs.extra_args:
            for part in prefs.extra_args.split():
                opts.setdefault("_raw_options", []).append(part)

        return opts


# ── Singleton ─────────────────────────────────
try:
    _configured_concurrency = int(settings.get("max_concurrent_downloads", 1) or 1)
except (TypeError, ValueError):
    _log.warning("Invalid max_concurrent_downloads setting; using one worker")
    _configured_concurrency = 1
_configured_concurrency = max(1, min(4, _configured_concurrency))
if settings.get("max_concurrent_downloads") != _configured_concurrency:
    settings.set("max_concurrent_downloads", _configured_concurrency)
downloader = Downloader(
    max_concurrent_downloads=_configured_concurrency,
    persist_queue=True,
)
