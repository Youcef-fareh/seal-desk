"""
Seal Desktop – Comprehensive Unit Tests
Tests core downloader, sequential queue, pause/resume, deletion, i18n, updater, and settings.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from src.core.downloader import (
    Downloader,
    DownloadPreferences,
    DownloadState,
    DownloadTask,
    SubtitlePlan,
    YtDlpFailureKind,
    _fmt_bytes,
    _fmt_eta,
    _fmt_speed,
    audio_format_selector,
    audio_tracks,
    classify_ytdlp_failure,
    format_selector,
    plan_subtitles,
)
from src.core.ffmpeg_utils import get_ffmpeg_path, is_ffmpeg_available
from src.core.i18n import get_language, is_rtl, set_language, t
from src.core.updater import CURRENT_VERSION, _parse_version_tuple, is_newer_version

# ──────────────────────────────────────────────
# Utility function tests
# ──────────────────────────────────────────────


def test_fmt_bytes():
    assert _fmt_bytes(0) == "0.0 B"
    assert _fmt_bytes(1024) == "1.0 KB"
    assert _fmt_bytes(1024 * 1024) == "1.0 MB"
    assert _fmt_bytes(None) == ""


def test_fmt_speed():
    assert _fmt_speed(None) == ""
    assert "/s" in _fmt_speed(1024 * 512)


def test_fmt_eta():
    assert _fmt_eta(None) == ""
    assert _fmt_eta(61) == "01:01"
    assert _fmt_eta(3661) == "1:01:01"
    assert _fmt_eta(0) == "00:00"


def test_classify_ytdlp_failure_uses_first_real_error():
    failure = classify_ytdlp_failure(
        [
            "[yt-dlp output] T: ERROR: Unable to download subtitles: HTTP Error 429: Too Many Requests",
            "[yt-dlp output] T: During handling of the above exception, another exception occurred:",
            "[yt-dlp output] T: OSError: [Errno 9] Bad file descriptor",
            '[yt-dlp output] T: File "yt_dlp\\cookies.py", in save_cookies',
        ]
    )
    assert failure.kind == YtDlpFailureKind.RATE_LIMITED
    assert "429" in failure.headline


def test_classify_ytdlp_failure_other_categories():
    assert (
        classify_ytdlp_failure(
            ["ERROR: Sign in to confirm you’re not a bot"]
        ).kind
        == YtDlpFailureKind.BOT_CHECK
    )
    assert (
        classify_ytdlp_failure(
            ["WARNING: n challenge solving failed: Some formats may be missing"]
        ).kind
        == YtDlpFailureKind.JS_CHALLENGE
    )
    assert (
        classify_ytdlp_failure(
            ["OSError: [Errno 9] Bad file descriptor", "File in save_cookies"]
        ).kind
        == YtDlpFailureKind.COOKIE_FILE_IO
    )
    assert classify_ytdlp_failure([]).kind == YtDlpFailureKind.UNKNOWN


def test_subtitle_planner_splits_translated_and_prefers_manual():
    plan = plan_subtitles(
        {
            "language": "en",
            "subtitles": {"en": [{}], "ar": [{}]},
            "automatic_captions": {
                "en-orig": [{}],
                "ar": [{}],
                "fr": [{}],
            },
        },
        "en,ar,fr",
        "both",
    )
    assert plan.safe_manual == ["ar", "en"]
    assert plan.safe_auto == []
    assert plan.translated_auto == ["fr"]


def test_subtitle_planner_caps_all_translated_languages():
    captions = {f"lang-{index}": [{}] for index in range(7)}
    plan = plan_subtitles({"automatic_captions": captions}, "all", "auto")
    assert len(plan.translated_auto) == 5
    assert plan.cap_applied is True


def test_audio_track_parser_and_selector_validation():
    tracks = audio_tracks(
        [
            {
                "format_id": "100",
                "vcodec": "none",
                "acodec": "opus",
                "language": "es",
                "format_note": "Original",
            },
            {
                "format_id": "101",
                "vcodec": "none",
                "acodec": "opus",
                "language": "es",
                "format_note": "dubbed-auto",
            },
            {
                "format_id": "102",
                "vcodec": "none",
                "acodec": "opus",
                "language": "es",
                "format_note": "dubbed-auto",
            },
            {"format_id": "103", "vcodec": "none", "acodec": "opus"},
            {"format_id": "104", "vcodec": "avc1", "acodec": "opus", "language": "de"},
        ]
    )
    assert [(track.language, track.is_original, track.is_auto_dub) for track in tracks] == [
        ("es", True, False),
        ("es", False, True),
    ]
    assert tracks[1].format_ids == ("101", "102")
    assert format_selector(None) == "bv*[ext=mp4]+ba[ext=m4a]/bv*+ba/b"
    assert "ba[language^=es]" in format_selector("es")
    assert audio_format_selector("es") == "bestaudio[language^=es]/bestaudio/best"
    with pytest.raises(ValueError):
        format_selector("es;rm")


def test_cookie_copy_is_private_to_one_ytdlp_context_and_removed(tmp_path, monkeypatch):
    source = tmp_path / "cookies.txt"
    source.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    options_seen = []

    class FakeYDL:
        def __init__(self, options):
            options_seen.append(options)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr("yt_dlp.YoutubeDL", FakeYDL)
    dl = Downloader()
    prefs = DownloadPreferences(cookies_file=str(source))
    with dl.open_youtube_dl(prefs, {}) as _:
        copy_path = Path(options_seen[-1]["cookiefile"])
        assert copy_path != source
        assert copy_path.read_text(encoding="utf-8") == source.read_text(encoding="utf-8")
        assert copy_path.exists()
    assert not copy_path.exists()

    with pytest.raises(RuntimeError):
        with dl.open_youtube_dl(prefs, {}):
            copy_path = Path(options_seen[-1]["cookiefile"])
            raise RuntimeError("fake failure")
    assert not copy_path.exists()


def test_retry_subtitles_requeues_a_completed_pending_task(monkeypatch):
    dl = Downloader()
    task = DownloadTask(
        url="https://example.com/watch?v=fixture",
        state=DownloadState.COMPLETED,
        subtitle_state="PENDING_RETRY",
    )
    dl._tasks[task.task_id] = task
    started = []
    monkeypatch.setattr(dl, "start_queue", lambda: started.append(True))

    assert dl.retry_subtitles(task.task_id) is True
    assert task.state == DownloadState.QUEUED
    assert task.subtitle_retry_only is True
    assert started == [True]
    assert dl.retry_subtitles(task.task_id) is False


def test_runtime_download_concurrency_is_limited_to_four():
    dl = Downloader(max_concurrent_downloads=8)
    assert dl._max_concurrent == 4
    dl.set_max_concurrent(0)
    assert dl._max_concurrent == 1


def test_increasing_runtime_concurrency_fills_available_slots(monkeypatch):
    dl = Downloader(max_concurrent_downloads=1)
    dl._queue_running = True
    process_calls = []
    monkeypatch.setattr(dl, "_process_next_in_queue", lambda: process_calls.append(True))

    dl.set_max_concurrent(3)

    assert len(process_calls) == 3


def test_translated_subtitle_pass_builds_srt_conversion_opts(monkeypatch, tmp_path):
    monkeypatch.setattr("src.core.downloader.get_ffmpeg_path", lambda: "ffmpeg")
    prefs = DownloadPreferences(output_dir=str(tmp_path))
    opts = Downloader()._build_opts(
        DownloadTask(),
        prefs,
        threading.Event(),
        threading.Event(),
        subtitle_plan=SubtitlePlan(translated_auto=["fr"]),
        subtitle_pass="translated",
    )

    assert opts["skip_download"] is True
    assert opts["writeautomaticsub"] is True
    assert opts["subtitleslangs"] == ["fr"]
    assert {
        "key": "FFmpegSubtitlesConvertor",
        "format": "srt",
        "when": "before_dl",
    } in opts["postprocessors"]


def test_audio_fallback_notice_uses_selected_audio_format():
    task = DownloadTask()
    prefs = DownloadPreferences(audio_language="es")
    Downloader._record_audio_fallback(
        task,
        prefs,
        {
            "formats": [{"format_id": "140", "language": "en", "vcodec": "none"}],
            "requested_downloads": [
                {"format_id": "140", "language": "en", "vcodec": "none", "acodec": "opus"}
            ],
        },
        [],
    )
    assert task.warnings == [
        "Requested dub not available for this video; original audio was used."
    ]


def test_translated_429_does_not_fail_completed_media(monkeypatch, tmp_path):
    import yt_dlp

    monkeypatch.setattr(
        "src.core.downloader.TRANSLATED_SUBTITLE_BACKOFF_SECONDS",
        (0, 0),
    )
    monkeypatch.setattr(
        "src.core.downloader.TRANSLATED_SUBTITLE_MIN_GAP_SECONDS",
        0,
    )
    options_seen = []

    class FakeYDL:
        def __init__(self, options):
            self.options = options
            options_seen.append(options)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=False):
            return {
                "title": "Sample",
                "language": "en",
                "automatic_captions": {"en-orig": [{}], "ar": [{}]},
            }

        def download(self, urls):
            if self.options.get("subtitleslangs") == ["ar"]:
                raise yt_dlp.utils.DownloadError(
                    "Unable to download video subtitles for 'ar': HTTP Error 429: Too Many Requests"
                )

    monkeypatch.setattr("yt_dlp.YoutubeDL", FakeYDL)
    dl = Downloader()
    prefs = DownloadPreferences(
        embed_subtitles=True,
        subtitle_source="auto",
        subtitle_languages="en,ar",
        output_dir=str(tmp_path),
    )
    task = DownloadTask(url="https://example.com/watch?v=fixture", prefs=prefs)
    dl._tasks[task.task_id] = task

    dl._worker(task, prefs, threading.Event(), threading.Event())

    pass1 = next(options for options in options_seen if options.get("subtitleslangs") == ["en-orig"])
    pass2_attempts = [
        options
        for options in options_seen
        if options.get("skip_download") and options.get("subtitleslangs") == ["ar"]
    ]
    assert pass1.get("writeautomaticsub") is True
    assert len(pass2_attempts) == 3
    assert all(options.get("skip_download") is True for options in pass2_attempts)
    assert task.state == DownloadState.COMPLETED
    assert task.subtitle_state == "PENDING_RETRY"
    assert task.subtitle_warning is True


# ──────────────────────────────────────────────
# DownloadPreferences defaults
# ──────────────────────────────────────────────


def test_download_preferences_defaults():
    prefs = DownloadPreferences()
    assert prefs.extract_audio is False
    assert prefs.subtitles_only is False
    assert prefs.download_mode == "video"
    assert prefs.audio_format == "mp3"
    assert prefs.video_quality == "best"
    assert prefs.video_container == "mp4"
    assert prefs.video_codec == "h264"
    assert prefs.embed_metadata is True
    assert prefs.concurrent_fragments == 4


# ──────────────────────────────────────────────
# Downloader state machine & Queue tests
# ──────────────────────────────────────────────


def test_downloader_cancel():
    dl = Downloader()
    dl.cancel_download("nonexistent-id")  # Should not raise


def test_downloader_get_tasks_empty():
    dl = Downloader()
    assert dl.get_tasks() == []


def test_downloader_clear_completed_empty():
    dl = Downloader()
    dl.clear_completed()  # Should not raise


def test_download_task_defaults():
    t_task = DownloadTask()
    assert t_task.state == DownloadState.IDLE
    assert t_task.progress == 0.0
    assert t_task.task_id != ""


def test_downloader_queue_and_controls():
    dl = Downloader()
    prefs = DownloadPreferences()

    # Queue an item (should remain in QUEUED state until queue runs)
    task_id = dl.queue_download("https://example.com/watch?v=123", prefs)
    tasks = dl.get_tasks()
    assert len(tasks) == 1
    assert tasks[0].task_id == task_id
    assert tasks[0].state == DownloadState.QUEUED
    assert dl.get_queued_count() == 1

    # Pause the queued item
    dl.pause_download(task_id)
    assert tasks[0].state == DownloadState.PAUSED
    assert dl.get_queued_count() == 0

    # Resume the item
    dl.resume_download(task_id)
    assert tasks[0].state == DownloadState.QUEUED
    assert dl.get_queued_count() == 1

    # Delete the task from queue
    dl.delete_task(task_id)
    assert len(dl.get_tasks()) == 0
    assert dl.get_queued_count() == 0


def test_downloader_retry_reuses_failed_task(monkeypatch):
    dl = Downloader()
    before = DownloadTask(url="https://example.com/watch?v=before", state=DownloadState.QUEUED)
    task = DownloadTask(
        url="https://example.com/watch?v=retry",
        state=DownloadState.ERROR,
        error="temporary failure",
    )
    after = DownloadTask(url="https://example.com/watch?v=after", state=DownloadState.QUEUED)
    dl._tasks[before.task_id] = before
    dl._tasks[task.task_id] = task
    dl._tasks[after.task_id] = after
    dl._queue.extend((before.task_id, task.task_id, after.task_id))
    monkeypatch.setattr(dl, "start_queue", lambda: None)

    assert dl.retry_download(task.task_id) is True
    assert dl.retry_download(task.task_id) is False
    assert len(dl.get_tasks()) == 3
    assert task.state == DownloadState.QUEUED
    assert dl.get_queued_count() == 3
    assert dl._queue.count(task.task_id) == 1
    assert dl.get_queue_order() == [before.task_id, task.task_id, after.task_id]


def test_downloader_reorders_only_queued_tasks():
    dl = Downloader()
    first = DownloadTask(state=DownloadState.QUEUED)
    active = DownloadTask(state=DownloadState.DOWNLOADING)
    second = DownloadTask(state=DownloadState.QUEUED)
    third = DownloadTask(state=DownloadState.QUEUED)
    dl._tasks = {task.task_id: task for task in (first, active, second, third)}
    dl._queue = [first.task_id, active.task_id, second.task_id, third.task_id]

    assert dl.move_queue_item(third.task_id, 0) is True
    assert dl.get_queue_order() == [third.task_id, first.task_id, second.task_id]
    assert dl.reorder_queue(first.task_id, 1) is True
    assert dl.get_queue_order() == [third.task_id, second.task_id, first.task_id]
    assert dl.get_queue_positions() == {
        third.task_id: 1,
        second.task_id: 2,
        first.task_id: 3,
    }


def test_pending_queue_is_restored_and_ordered(monkeypatch):
    class FakeSettings:
        def __init__(self):
            self.values = {"pending_downloads": []}

        def get(self, key, default=None):
            return self.values.get(key, default)

        def set(self, key, value):
            self.values[key] = value

    fake_settings = FakeSettings()
    monkeypatch.setattr("src.core.downloader.settings", fake_settings)

    original = Downloader(persist_queue=True)
    first = DownloadTask(url="https://example.com/1", title="First", state=DownloadState.QUEUED)
    second = DownloadTask(
        url="https://example.com/2",
        title="Second",
        state=DownloadState.PAUSED,
        prefs=DownloadPreferences(extract_audio=True),
    )
    original._tasks = {first.task_id: first, second.task_id: second}
    original._queue = [first.task_id, second.task_id]
    original._persist_queue()

    restored = Downloader(persist_queue=True)

    assert restored.get_queue_order() == [first.task_id]
    assert [task.title for task in restored.get_tasks()] == ["First", "Second"]
    assert restored.get_tasks()[1].state == DownloadState.PAUSED
    assert restored.get_tasks()[1].is_audio is True


def test_downloader_queue_toggle():
    dl = Downloader()
    assert dl.is_queue_running() is False
    dl.start_queue()
    assert dl.is_queue_running() is True
    dl.pause_queue()
    assert dl.is_queue_running() is False


# ──────────────────────────────────────────────
# i18n Localization tests
# ──────────────────────────────────────────────


def test_i18n_translations():
    set_language("en")
    assert get_language() == "en"
    assert is_rtl() is False
    assert t("page_download_title") == "Download"
    assert "queue" in t("btn_add_queue").lower()

    # Switch to Arabic
    set_language("ar")
    assert get_language() == "ar"
    assert is_rtl() is True
    assert t("page_download_title") == "التحميل"
    assert "الانتظار" in t("btn_add_queue")

    # Formatting interpolation
    formatted = t("queue_summary", count=3, active=1)
    assert "3" in formatted and "1" in formatted

    # Fallback to key or en if unknown
    assert t("non_existent_key_xyz") == "non_existent_key_xyz"

    # Reset back to English
    set_language("en")
    assert get_language() == "en"


# ──────────────────────────────────────────────
# FFmpeg utilities tests
# ──────────────────────────────────────────────


def test_ffmpeg_utils():
    # Should safely return bool or None without exception
    assert isinstance(is_ffmpeg_available(), bool)
    path = get_ffmpeg_path()
    assert path is None or isinstance(path, str)


# ──────────────────────────────────────────────
# Updater version comparisons
# ──────────────────────────────────────────────


def test_updater_version_check():
    assert CURRENT_VERSION == "1.5.8"
    assert is_newer_version("v1.5.1") is False
    assert is_newer_version("v1.5.2") is False
    assert is_newer_version("v1.5.3") is False
    assert is_newer_version("v1.5.4") is False
    assert is_newer_version("v1.5.8") is False
    assert is_newer_version("v1.5.9") is True

    assert _parse_version_tuple("v1.2.0") == (1, 2, 0)
    assert _parse_version_tuple("1.0.0") == (1, 0, 0)
    assert _parse_version_tuple("v2.0-beta") == (2, 0)

    assert is_newer_version("1.2.1", "1.2.0") is True
    assert is_newer_version("1.2.0", "1.1.0") is True
    assert is_newer_version("v2.0.0", "1.1.0") is True
    assert is_newer_version("1.1.0", "1.1.0") is False
    assert is_newer_version("1.0.5", "1.1.0") is False


# ──────────────────────────────────────────────
# Settings tests
# ──────────────────────────────────────────────


def test_settings_get_default(monkeypatch, tmp_path):
    from src.core.settings import Settings

    monkeypatch.setattr("src.core.settings._config_path", lambda: tmp_path / "settings.json")
    s = Settings()
    assert s.get("download_mode") == "video"
    assert s.get("subtitles_only") is False
    assert s.get("extract_audio") is False
    assert s.get("audio_format") == "mp3"
    assert s.get("language") in ("en", "ar")
    assert s.get("video_container") in ("mp4", "mkv")
    assert isinstance(s.get("output_dir"), str)


def test_settings_set_get():
    from src.core.settings import Settings

    s = Settings()
    s._data["test_key"] = "test_value"
    assert s.get("test_key") == "test_value"


def test_settings_history():
    from src.core.settings import Settings

    s = Settings()
    s._data["history"] = []
    s.add_history({"url": "https://example.com", "title": "Test"})
    h = s.get_history()
    assert len(h) == 1
    assert h[0]["url"] == "https://example.com"

    # Duplicate URL should be deduped
    s.add_history({"url": "https://example.com", "title": "Test"})
    assert len(s.get_history()) == 1


def test_settings_clear_history():
    from src.core.settings import Settings

    s = Settings()
    s._data["history"] = [{"url": "x"}]
    s.clear_history()
    assert s.get_history() == []


def test_settings_backup_excludes_local_paths_but_includes_audio_language(monkeypatch, tmp_path):
    from src.core.settings import Settings

    monkeypatch.setattr("src.core.settings._config_path", lambda: tmp_path / "settings.json")
    s = Settings()
    s._data.update(
        {
            "audio_language": "es",
            "cookies_file": "C:\\private\\cookies.txt",
            "output_dir": "C:\\private\\downloads",
            "history": [{"output": "C:\\private\\downloads\\video.mp4"}],
            "pending_downloads": [{"prefs": {"cookies_file": "C:\\private\\cookies.txt"}}],
        }
    )

    backup = s.export_data()
    assert backup["audio_language"] == "es"
    assert "cookies_file" not in backup
    assert "output_dir" not in backup
    assert "history" not in backup
    assert "pending_downloads" not in backup

    s.import_data({"audio_language": "fr", "cookies_file": "C:\\backup\\cookies.txt"})
    assert s.get("audio_language") == "fr"
    assert s.get("cookies_file") == "C:\\private\\cookies.txt"


def test_legacy_history_entries_remain_readable():
    from src.core.settings import Settings

    s = Settings()
    legacy = {"url": "https://example.com", "title": "Old entry"}
    s._data["history"] = [legacy]
    assert s.get_history() == [legacy]


def test_video_codec_opts():
    import threading

    dl = Downloader()
    task = DownloadTask()
    cancel_ev = threading.Event()
    pause_ev = threading.Event()

    # Default h264 produces format_sort prioritizing h264 video and m4a/aac audio
    prefs_h264 = DownloadPreferences(video_codec="h264")
    opts_h264 = dl._build_opts(task, prefs_h264, cancel_ev, pause_ev)
    assert opts_h264.get("format_sort") == ["vcodec:h264", "acodec:m4a"]

    # vp9
    prefs_vp9 = DownloadPreferences(video_codec="vp9")
    opts_vp9 = dl._build_opts(task, prefs_vp9, cancel_ev, pause_ev)
    assert opts_vp9.get("format_sort") == ["vcodec:vp9"]

    # av1
    prefs_av1 = DownloadPreferences(video_codec="av1")
    opts_av1 = dl._build_opts(task, prefs_av1, cancel_ev, pause_ev)
    assert opts_av1.get("format_sort") == ["vcodec:av01"]

    # auto (no format_sort override)
    prefs_auto = DownloadPreferences(video_codec="auto")
    opts_auto = dl._build_opts(task, prefs_auto, cancel_ev, pause_ev)
    assert "format_sort" not in opts_auto


def test_video_without_ffmpeg_never_selects_separate_streams(monkeypatch):
    import threading

    monkeypatch.setattr("src.core.downloader.get_ffmpeg_path", lambda: None)

    dl = Downloader()
    task = DownloadTask()
    opts = dl._build_opts(
        task,
        DownloadPreferences(video_quality="best"),
        threading.Event(),
        threading.Event(),
    )

    assert opts["format"] == "best[ext=mp4]/best"
    assert "+" not in opts["format"]
    assert "merge_output_format" not in opts


def test_split_stream_download_requires_merged_file(tmp_path):
    import pytest
    import yt_dlp

    task = DownloadTask(output_path=str(tmp_path / "video.f397.mp4"))
    Path(task.output_path).touch()
    info = {"requested_formats": [{"format_id": "397"}, {"format_id": "251"}]}

    with pytest.raises(yt_dlp.utils.DownloadError, match="did not merge"):
        Downloader._validate_download_result(info, task, DownloadPreferences())


def test_split_stream_download_accepts_existing_merged_file(tmp_path):
    task = DownloadTask(output_path=str(tmp_path / "video.mp4"))
    Path(task.output_path).touch()
    info = {"requested_formats": [{"format_id": "397"}, {"format_id": "251"}]}

    Downloader._validate_download_result(info, task, DownloadPreferences())


def test_prefetch_task_info(monkeypatch):
    class FakeSettings:
        def __init__(self):
            self.values = {"pending_downloads": []}

        def get(self, key, default=None):
            return self.values.get(key, default)

        def set(self, key, value):
            self.values[key] = value

    fake_settings = FakeSettings()
    monkeypatch.setattr("src.core.downloader.settings", fake_settings)
    dl = Downloader(persist_queue=True)
    prefs = DownloadPreferences(video_codec="h264", video_quality="1080")
    task = DownloadTask(url="https://example.com/test", prefs=prefs, state=DownloadState.QUEUED)
    dl._tasks[task.task_id] = task
    dl._queue.append(task.task_id)

    fake_info = {
        "_type": "playlist",
        "title": "Awesome Sample Video",
        "uploader": "Test Channel",
        "duration": 180,
        "thumbnail": "https://example.com/thumb.jpg",
        "resolution": "1920x1080",
        "height": 1080,
        "filesize_approx": 52428800,
    }

    class FakeYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def extract_info(self, url, download=False):
            return fake_info

    monkeypatch.setattr("yt_dlp.YoutubeDL", FakeYDL)

    dl._prefetch_task_info(task.task_id)

    updated = dl._tasks[task.task_id]
    assert updated.title == "Awesome Sample Video"
    assert updated.uploader == "Test Channel"
    assert updated.duration_str == "03:00"
    assert updated.quality_label == "1920x1080 · H264"
    assert "~50.0 MB" in updated.estimated_size
    assert updated.is_playlist is True
    assert fake_settings.get("pending_downloads")[0]["title"] == "Awesome Sample Video"


def test_subtitles_build_opts():
    import threading

    dl = Downloader()
    prefs = DownloadPreferences(
        subtitles_only=True,
        subtitle_source="both",
        subtitle_languages="en,ar",
    )
    task = DownloadTask(url="https://example.com/watch?v=123", prefs=prefs)
    opts = dl._build_opts(task, prefs, threading.Event(), threading.Event())

    assert opts.get("skip_download") is True
    assert opts.get("writesubtitles") is True
    assert opts.get("writeautomaticsub") is True
    assert opts.get("subtitleslangs") == ["en", "ar"]
    assert opts.get("convertsubtitles") == "srt"


def test_subtitles_retry_youtube_reload_error(monkeypatch):
    import threading

    import yt_dlp

    dl = Downloader()
    prefs = DownloadPreferences(subtitles_only=True)
    task = DownloadTask(url="https://example.com/watch?v=subs", prefs=prefs)
    dl._tasks[task.task_id] = task
    attempts = 0

    class FakeYDL:
        def __init__(self, opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def extract_info(self, url, download=False):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise yt_dlp.utils.DownloadError("The page needs to be reloaded.")
            return {"title": "Subtitled video"}

        def download(self, urls):
            pass

    monkeypatch.setattr("yt_dlp.YoutubeDL", FakeYDL)
    dl._worker(task, prefs, threading.Event(), threading.Event())

    assert attempts == 2
    assert task.state == DownloadState.COMPLETED
    assert task.title == "Subtitled video"


def test_embedded_subtitle_failure_retries_media_without_subtitles(monkeypatch):
    import threading

    import yt_dlp

    dl = Downloader()
    prefs = DownloadPreferences(embed_subtitles=True)
    task = DownloadTask(url="https://example.com/watch?v=video", prefs=prefs)
    dl._tasks[task.task_id] = task
    options_seen = []

    class FakeYDL:
        def __init__(self, opts):
            options_seen.append(opts)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def extract_info(self, url, download=False):
            return {"title": "Video with subtitles", "subtitles": {"en": [{}]}}

        def download(self, urls):
            if options_seen[-1].get("writesubtitles"):
                raise yt_dlp.utils.PostProcessingError("Unable to embed subtitles")

    monkeypatch.setattr("yt_dlp.YoutubeDL", FakeYDL)
    dl._worker(task, prefs, threading.Event(), threading.Event())

    assert len(options_seen) == 3
    assert options_seen[1].get("writesubtitles") is True
    assert not options_seen[2].get("writesubtitles")
    assert task.state == DownloadState.COMPLETED
    assert task.subtitle_warning is True
    assert task.title == "Video with subtitles"


def test_embedded_subtitle_http_error_survives_cookie_save_failure(monkeypatch):
    import threading

    import yt_dlp

    dl = Downloader()
    prefs = DownloadPreferences(embed_subtitles=True, subtitle_languages="ar")
    task = DownloadTask(url="https://example.com/watch?v=video", prefs=prefs)
    dl._tasks[task.task_id] = task
    options_seen = []

    class FakeYDL:
        def __init__(self, opts):
            self.opts = opts
            options_seen.append(opts)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            if self.opts.get("writesubtitles"):
                raise OSError(9, "Bad file descriptor")

        def extract_info(self, url, download=False):
            return {
                "title": "Video with subtitles",
                "subtitles": {"ar": [{}]},
                "language": "en",
            }

        def download(self, urls):
            if self.opts.get("writesubtitles"):
                raise yt_dlp.utils.DownloadError(
                    "Unable to download video subtitles for 'ar': HTTP Error 429: Too Many Requests"
                )

    monkeypatch.setattr("yt_dlp.YoutubeDL", FakeYDL)
    dl._worker(task, prefs, threading.Event(), threading.Event())

    assert len(options_seen) == 3
    assert options_seen[1].get("writesubtitles") is True
    assert not options_seen[2].get("writesubtitles")
    assert task.state == DownloadState.COMPLETED
    assert task.subtitle_warning is True


def test_missing_subtitles_still_completes_media_download(monkeypatch):
    import threading

    dl = Downloader()
    prefs = DownloadPreferences(embed_subtitles=True, subtitle_languages="en")
    task = DownloadTask(url="https://example.com/watch?v=no-subs", prefs=prefs)
    dl._tasks[task.task_id] = task
    options_seen = []

    class FakeYDL:
        def __init__(self, opts):
            options_seen.append(opts)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def extract_info(self, url, download=False):
            return {"title": "No captions in source"}

        def download(self, urls):
            pass

    monkeypatch.setattr("yt_dlp.YoutubeDL", FakeYDL)
    dl._worker(task, prefs, threading.Event(), threading.Event())

    assert len(options_seen) == 2
    assert not options_seen[1].get("writesubtitles")
    assert task.state == DownloadState.COMPLETED
    assert task.subtitle_warning is False


def test_playlist_without_subtitles_retries_without_embedding(monkeypatch):
    import threading

    dl = Downloader()
    prefs = DownloadPreferences(embed_subtitles=True, subtitle_languages="en")
    task = DownloadTask(url="https://example.com/playlist?id=123", prefs=prefs)
    dl._tasks[task.task_id] = task
    options_seen = []

    class FakeYDL:
        def __init__(self, opts):
            options_seen.append(opts)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def extract_info(self, url, download=False):
            return {"_type": "playlist", "entries": [{"title": "No captions"}]}

        def download(self, urls):
            pass

    monkeypatch.setattr("yt_dlp.YoutubeDL", FakeYDL)
    dl._worker(task, prefs, threading.Event(), threading.Event())

    assert len(options_seen) == 2
    assert not options_seen[1].get("writesubtitles")
    assert task.state == DownloadState.COMPLETED
    assert task.subtitle_warning is False


def test_video_download_does_not_retry_youtube_reload_error(monkeypatch):
    import threading

    import yt_dlp

    dl = Downloader()
    prefs = DownloadPreferences()
    task = DownloadTask(url="https://example.com/watch?v=video", prefs=prefs)
    dl._tasks[task.task_id] = task
    attempts = 0

    class FakeYDL:
        def __init__(self, opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def extract_info(self, url, download=False):
            nonlocal attempts
            attempts += 1
            raise yt_dlp.utils.DownloadError("The page needs to be reloaded.")

    monkeypatch.setattr("yt_dlp.YoutubeDL", FakeYDL)
    dl._worker(task, prefs, threading.Event(), threading.Event())

    assert attempts == 1
    assert task.state == DownloadState.ERROR


def test_subtitles_prefetch(monkeypatch):
    dl = Downloader()
    prefs = DownloadPreferences(subtitles_only=True, subtitle_languages="en,fr")
    task_id = dl.queue_download("https://example.com/watch?v=subs", prefs)
    task = dl._tasks[task_id]
    assert task.is_subtitles is True

    fake_info = {
        "title": "Subtitled Video",
        "uploader": "Sub Channel",
        "duration": 120,
    }

    class FakeYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def extract_info(self, url, download=False):
            return fake_info

    monkeypatch.setattr("yt_dlp.YoutubeDL", FakeYDL)
    dl._prefetch_task_info(task.task_id)

    updated = dl._tasks[task.task_id]
    assert updated.title == "Subtitled Video"
    assert updated.is_subtitles is True
    assert "Subtitles" in updated.quality_label
