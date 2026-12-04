"""
Seal Desktop – Download Page
Supports multi-link staged queueing, successive execution, pause/resume,
audio-video merger controls, and full Arabic/English bilingual interface.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
import tkinter as tk
from collections.abc import Callable
from pathlib import Path
from tkinter import filedialog, messagebox

from ...core.downloader import (
    AudioTrack,
    DownloadPreferences,
    DownloadState,
    DownloadTask,
    audio_tracks,
    downloader,
)
from ...core.ffmpeg_utils import download_ffmpeg_async, is_ffmpeg_available
from ...core.i18n import add_language_listener, remove_language_listener, t
from ...core.js_runtime import get_javascript_runtimes
from ...core.logger import YtDlpLogger, export_sanitized_log
from ...core.notifications import send_notification
from ...core.settings import settings
from ..theme import FONTS, SPACING
from ..theme import PALETTE as P
from ..widgets import (
    SealButton,
    SealCard,
    SealEntry,
    SealLabel,
    SealProgressBar,
    SealScrollFrame,
)

# ──────────────────────────────────────────────
# Download card (one per download in queue/active)
# ──────────────────────────────────────────────


class DownloadCard(SealCard):
    def __init__(
        self,
        parent: tk.Widget,
        task: DownloadTask,
        on_delete: Callable[[str], None],
        on_move: Callable[[str, str], None] | None = None,
        on_drag_drop: Callable[[str, int], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.task = task
        self._on_delete = on_delete
        self._on_move = on_move
        self._on_drag_drop = on_drag_drop
        self._build()

    def _build(self) -> None:
        pad = SPACING["md"]
        self.configure(padx=pad, pady=pad)

        # Row 1: Type icon + title + actions
        row1 = tk.Frame(self, bg=P["bg_1"])
        row1.pack(fill="x")

        self._drag_handle = tk.Label(
            row1,
            text="⠿",
            bg=P["bg_1"],
            fg=P["text_tertiary"],
            font=FONTS["heading3"],
            cursor="fleur",
        )
        self._drag_handle.pack(side="left", padx=(0, SPACING["xs"]))
        self._drag_handle.bind("<ButtonRelease-1>", self._drop_dragged_item)

        if getattr(self.task, "is_subtitles", False):
            type_icon = "💬"
        elif self.task.is_audio:
            type_icon = "🎵"
        elif self.task.is_playlist:
            type_icon = "📑"
        else:
            type_icon = "🎬"
        self._title_lbl = tk.Label(
            row1,
            text=f"{type_icon}  {self.task.title[:80]}",
            bg=P["bg_1"],
            fg=P["text_primary"],
            font=FONTS["heading3"],
            anchor="w",
        )
        self._title_lbl.pack(side="left", fill="x", expand=True)

        # Action buttons frame (Delete, Pause/Resume, Open Folder, Reorder)
        self._actions_frame = tk.Frame(row1, bg=P["bg_1"])
        self._actions_frame.pack(side="right")

        self._up_btn = SealButton(
            self._actions_frame,
            text="▲",
            variant="ghost",
            command=self._move_up,
            width=26,
            height=28,
        )

        self._down_btn = SealButton(
            self._actions_frame,
            text="▼",
            variant="ghost",
            command=self._move_down,
            width=26,
            height=28,
        )

        self._top_btn = SealButton(
            self._actions_frame,
            text="⇈",
            variant="ghost",
            command=self._move_to_top,
            width=26,
            height=28,
        )

        self._bottom_btn = SealButton(
            self._actions_frame,
            text="⇊",
            variant="ghost",
            command=self._move_to_bottom,
            width=26,
            height=28,
        )

        self._folder_btn = SealButton(
            self._actions_frame,
            text="📂",
            variant="ghost",
            command=self._open_folder,
            width=32,
            height=28,
        )

        self._pause_btn = SealButton(
            self._actions_frame,
            text="⏸",
            variant="ghost",
            command=self._toggle_pause,
            width=32,
            height=28,
        )
        self._pause_btn.pack(side="left", padx=(4, 0))

        self._retry_btn = SealButton(
            self._actions_frame,
            text="↻",
            variant="secondary",
            command=self._retry,
            width=32,
            height=28,
        )
        self._retry_btn.pack(side="left", padx=(4, 0))

        self._retry_subtitle_btn = SealButton(
            self._actions_frame,
            text=t("btn_retry_subtitles"),
            variant="secondary",
            command=self._retry_subtitles,
            height=28,
        )

        self._delete_btn = SealButton(
            self._actions_frame,
            text="🗑",
            variant="ghost",
            command=self._delete,
            width=32,
            height=28,
        )
        self._delete_btn.pack(side="left", padx=(4, 0))

        # Row 2: State label + transfer stats
        row2 = tk.Frame(self, bg=P["bg_1"])
        row2.pack(fill="x", pady=(4, 0))

        self._state_lbl = tk.Label(
            row2, bg=P["bg_1"], fg=P["accent"], font=FONTS["body_sm"], anchor="w"
        )
        self._state_lbl.pack(side="left")

        self._stats_lbl = tk.Label(
            row2, bg=P["bg_1"], fg=P["text_secondary"], font=FONTS["body_sm"], anchor="e"
        )
        self._stats_lbl.pack(side="right")

        # Row 3: Progress bar
        self._pbar = SealProgressBar(self, height=6)
        self._pbar.pack(fill="x", pady=(8, 4))

        # Row 4: URL
        self._url_lbl = tk.Label(
            self,
            text=self.task.url[:85] + ("…" if len(self.task.url) > 85 else ""),
            bg=P["bg_1"],
            fg=P["text_tertiary"],
            font=FONTS["caption"],
            anchor="w",
        )
        self._url_lbl.pack(fill="x")

        self._subtitle_warning_lbl = tk.Label(
            self,
            text=t("subtitle_unavailable"),
            bg=P["bg_1"],
            fg=P["warning"],
            font=FONTS["caption"],
            anchor="w",
        )
        self._error_hint_lbl = tk.Label(
            self,
            text="",
            bg=P["bg_1"],
            fg=P["text_secondary"],
            font=FONTS["caption"],
            anchor="w",
            justify="left",
        )
        # Separator
        self._separator = tk.Frame(self, bg=P["divider"], height=1)
        self._separator.pack(fill="x", pady=(pad, 0))

        if self.task.subtitle_warning:
            self._subtitle_warning_lbl.configure(
                text=" · ".join(self.task.warnings) or t("subtitle_unavailable")
            )
            self._subtitle_warning_lbl.pack(fill="x", pady=(3, 0), before=self._separator)

        self.refresh(self.task)

    def refresh(self, task: DownloadTask, queue_position: int | None = None) -> None:
        self.task = task

        state_labels = {
            DownloadState.IDLE: (t("state_idle"), P["text_secondary"]),
            DownloadState.QUEUED: (t("state_queued"), P["warning"]),
            DownloadState.FETCHING_INFO: (t("state_fetching"), P["info"]),
            DownloadState.DOWNLOADING: (t("state_downloading"), P["accent"]),
            DownloadState.DOWNLOADING_PLAYLIST: (
                t("state_playlist", index=task.playlist_index, count=task.playlist_count),
                P["accent"],
            ),
            DownloadState.PAUSED: (t("state_paused"), P["warning"]),
            DownloadState.CONVERTING: (t("state_converting"), P["accent_light"]),
            DownloadState.COMPLETED: (t("state_completed"), P["success"]),
            DownloadState.CANCELLED: (t("state_cancelled"), P["text_secondary"]),
            DownloadState.ERROR: (t("state_error"), P["error"]),
        }
        label, color = state_labels.get(task.state, ("…", P["text_secondary"]))
        if task.state == DownloadState.QUEUED and queue_position is not None:
            label = f"{label} · {t('queue_position', position=queue_position)}"

        title_text = task.title[:80] if task.title else task.url[:80]
        if getattr(task, "is_subtitles", False):
            type_icon = "💬"
        elif task.is_audio:
            type_icon = "🎵"
        elif task.is_playlist:
            type_icon = "📑"
        else:
            type_icon = "🎬"
        self._title_lbl.configure(text=f"{type_icon}  {title_text}")
        self._state_lbl.configure(text=label, fg=color)

        stats = ""
        if task.state in (DownloadState.QUEUED, DownloadState.PAUSED) and not task.speed:
            parts = []
            if task.quality_label:
                parts.append(task.quality_label)
            if task.estimated_size or task.size:
                parts.append(task.estimated_size or task.size)
            if task.duration_str:
                parts.append(task.duration_str)
            stats = " · ".join(parts)
        else:
            if task.speed:
                stats += f"{task.speed}  "
            if task.size:
                stats += f"{task.size}  "
            if task.eta:
                stats += f"ETA {task.eta}"
        self._stats_lbl.configure(text=stats.strip())

        if task.uploader:
            url_display = f"👤 {task.uploader} · {task.url[:70]}"
        else:
            url_display = task.url[:85] + ("…" if len(task.url) > 85 else "")
        self._url_lbl.configure(text=url_display)

        if task.subtitle_warning:
            self._subtitle_warning_lbl.configure(
                text=" · ".join(task.warnings) or t("subtitle_unavailable")
            )
            self._subtitle_warning_lbl.pack(fill="x", pady=(3, 0), before=self._separator)
        else:
            self._subtitle_warning_lbl.pack_forget()

        if task.error_hint:
            hint_key = f"failure_hint_{task.failure_kind.casefold()}"
            hint_text = t(hint_key) if task.failure_kind else task.error_hint
            self._error_hint_lbl.configure(text=hint_text)
            self._error_hint_lbl.pack(fill="x", pady=(3, 0), before=self._separator)
        else:
            self._error_hint_lbl.pack_forget()

        self._pbar.set_progress(task.progress)

        # Update button states
        if task.state == DownloadState.QUEUED and self._on_move:
            self._up_btn.pack(side="left", padx=(2, 0))
            self._down_btn.pack(side="left", padx=(2, 0))
            self._top_btn.pack(side="left", padx=(2, 0))
            self._bottom_btn.pack(side="left", padx=(2, 0))
            self._drag_handle.pack(side="left", padx=(0, SPACING["xs"]))
        else:
            self._up_btn.pack_forget()
            self._down_btn.pack_forget()
            self._top_btn.pack_forget()
            self._bottom_btn.pack_forget()
            self._drag_handle.pack_forget()

        if task.state == DownloadState.PAUSED:
            self._pause_btn.configure_text("▶")
            self._pause_btn.pack(side="left", padx=(4, 0))
        elif task.state in (
            DownloadState.DOWNLOADING,
            DownloadState.DOWNLOADING_PLAYLIST,
            DownloadState.FETCHING_INFO,
        ):
            self._pause_btn.configure_text("⏸")
            self._pause_btn.pack(side="left", padx=(4, 0))
        elif task.state == DownloadState.QUEUED:
            self._pause_btn.configure_text("⏸")
            self._pause_btn.pack(side="left", padx=(4, 0))
        else:
            self._pause_btn.pack_forget()

        if task.state == DownloadState.ERROR:
            self._retry_btn.pack(side="left", padx=(4, 0))
        else:
            self._retry_btn.pack_forget()

        if (
            task.state == DownloadState.COMPLETED
            and task.url
            and task.subtitle_state in ("PENDING_RETRY", "FAILED")
        ):
            self._retry_subtitle_btn.pack(side="left", padx=(4, 0))
        else:
            self._retry_subtitle_btn.pack_forget()

        if task.state == DownloadState.COMPLETED and task.output_path:
            self._folder_btn.pack(side="left", padx=(4, 0))
        else:
            self._folder_btn.pack_forget()

        if task.state == DownloadState.ERROR and task.error:
            self._state_lbl.configure(text=f"{t('state_error')}: {task.error[:80]}")

    def _move_up(self) -> None:
        if self._on_move:
            self._on_move(self.task.task_id, "up")

    def _move_down(self) -> None:
        if self._on_move:
            self._on_move(self.task.task_id, "down")

    def _move_to_top(self) -> None:
        if self._on_move:
            self._on_move(self.task.task_id, "top")

    def _move_to_bottom(self) -> None:
        if self._on_move:
            self._on_move(self.task.task_id, "bottom")

    def _drop_dragged_item(self, event: tk.Event) -> None:
        if self._on_drag_drop and self.task.state == DownloadState.QUEUED:
            self._on_drag_drop(self.task.task_id, event.y_root)

    def _toggle_pause(self) -> None:
        if self.task.state == DownloadState.PAUSED:
            downloader.resume_download(self.task.task_id)
        else:
            downloader.pause_download(self.task.task_id)

    def _retry(self) -> None:
        if self.task.state != DownloadState.ERROR or not self.task.url:
            return
        downloader.retry_download(self.task.task_id)

    def _retry_subtitles(self) -> None:
        if self.task.state == DownloadState.COMPLETED and self.task.url:
            downloader.retry_subtitles(self.task.task_id)

    def _delete(self) -> None:
        self._on_delete(self.task.task_id)

    def _open_folder(self) -> None:
        path = self.task.output_path or settings.get("output_dir")
        folder = os.path.dirname(path) if os.path.isfile(path) else path
        if not os.path.exists(folder):
            folder = settings.get("output_dir")

        if sys.platform == "win32":
            os.startfile(folder)
        elif sys.platform == "darwin":
            subprocess.run(["open", folder])
        else:
            subprocess.run(["xdg-open", folder])


# ──────────────────────────────────────────────
# Main Download Page
# ──────────────────────────────────────────────


class DownloadPage(tk.Frame):
    def __init__(self, parent: tk.Widget, nav_callback: Callable) -> None:
        super().__init__(parent, bg=P["bg_0"])
        self._nav = nav_callback
        self._task_cards: dict[str, DownloadCard] = {}
        self._queue_status_filter = "all"
        self._queue_type_filter = "all"
        self._queue_search_var = tk.StringVar()
        self._prefs = self._load_prefs()

        downloader.on_task_updated = self._on_task_updated
        downloader.on_queue_status_changed = self._on_queue_status_changed
        add_language_listener(self._retranslate)

        self._build()

    def destroy(self) -> None:
        remove_language_listener(self._retranslate)
        super().destroy()

    def _load_prefs(self) -> DownloadPreferences:
        s = settings
        return DownloadPreferences(
            extract_audio=s.get("extract_audio"),
            subtitles_only=s.get("subtitles_only", False),
            download_mode=s.get("download_mode", "video"),
            audio_format=s.get("audio_format"),
            video_quality=s.get("video_quality"),
            video_container=s.get("video_container", "mp4"),
            video_codec=s.get("video_codec", "h264"),
            embed_metadata=s.get("embed_metadata"),
            embed_thumbnail=s.get("embed_thumbnail"),
            embed_subtitles=s.get("embed_subtitles"),
            subtitle_source=s.get("subtitle_source", "manual"),
            subtitle_languages=s.get("subtitle_languages"),
            audio_language=s.get("audio_language", ""),
            output_dir=s.get("output_dir"),
            output_template=s.get("output_template"),
            playlist_subdir=s.get("playlist_subdir"),
            restrict_filenames=s.get("restrict_filenames"),
            proxy=s.get("proxy"),
            rate_limit=s.get("rate_limit"),
            concurrent_fragments=s.get("concurrent_fragments"),
            use_aria2c=s.get("use_aria2c"),
            cookies_file=s.get("cookies_file"),
        )

    def _build(self) -> None:
        # ── FFmpeg warning banner (if missing) ───────
        self._banner_frame = tk.Frame(self, bg=P["bg_2"], padx=SPACING["md"], pady=SPACING["sm"])
        if not is_ffmpeg_available():
            self._render_ffmpeg_banner()

        # ── Top input area ──────────────────────────
        self._input_area = tk.Frame(self, bg=P["bg_1"], padx=SPACING["lg"], pady=SPACING["md"])
        self._input_area.pack(fill="x", padx=SPACING["lg"], pady=(SPACING["md"], 0))

        self._header_lbl = SealLabel(
            self._input_area, t("page_download_title"), style="heading2", bg=P["bg_1"]
        )
        self._header_lbl.pack(anchor="w", pady=(0, SPACING["sm"]))

        # URL row
        url_row = tk.Frame(self._input_area, bg=P["bg_1"])
        url_row.pack(fill="x")

        self._url_entry = SealEntry(
            url_row,
            placeholder=t("url_placeholder"),
        )
        self._url_entry.pack(side="left", fill="x", expand=True)
        self._url_entry.bind_entry("<Return>", lambda _: self._queue_item())

        # Buttons: Add to Queue and Download Now
        self._add_queue_btn = SealButton(
            url_row,
            text=t("btn_add_queue"),
            icon="➕",
            variant="secondary",
            command=self._queue_item,
            height=40,
        )
        self._add_queue_btn.pack(side="left", padx=(SPACING["sm"], 0))

        self._dl_btn = SealButton(
            url_row,
            text=t("btn_download_now"),
            icon="⬇",
            variant="primary",
            command=self._download_now,
            height=40,
        )
        self._dl_btn.pack(side="left", padx=(SPACING["sm"], 0))

        # ── Quick options row ────────────────────────
        opts_row = tk.Frame(self._input_area, bg=P["bg_1"])
        opts_row.pack(fill="x", pady=(SPACING["sm"], 0))

        # Mode dropdown (Video + Audio / Audio only / Subtitles only)
        self._mode_lbl = SealLabel(
            opts_row, t("label_download_mode"), style="body", color="text_secondary", bg=P["bg_1"]
        )
        self._mode_lbl.pack(side="left", padx=(0, SPACING["xs"]))

        initial_mode = settings.get("download_mode") or (
            "audio"
            if settings.get("extract_audio")
            else ("subtitles" if settings.get("subtitles_only") else "video")
        )
        self._mode_var = tk.StringVar(value=initial_mode)
        self._mode_display_var = tk.StringVar(value=t(f"mode_{initial_mode}"))

        self._mode_menu = tk.OptionMenu(
            opts_row,
            self._mode_display_var,
            t("mode_video"),
            t("mode_audio"),
            t("mode_subtitles"),
        )
        self._mode_menu["menu"].delete(0, "end")
        for m_val in ("video", "audio", "subtitles"):
            self._mode_menu["menu"].add_command(
                label=t(f"mode_{m_val}"),
                command=lambda v=m_val: self._on_mode_change(v),
            )
        self._style_menu(self._mode_menu)
        self._mode_menu.pack(side="left")

        # Quality dropdown
        self._quality_lbl = SealLabel(
            opts_row, t("video_quality"), style="body", color="text_secondary", bg=P["bg_1"]
        )
        self._quality_lbl.pack(side="left", padx=(SPACING["md"], SPACING["xs"]))

        self._quality_var = tk.StringVar(value=settings.get("video_quality"))
        quality_opts = ["best", "2160", "1440", "1080", "720", "480", "360"]
        self._q_menu = tk.OptionMenu(opts_row, self._quality_var, *quality_opts)
        self._style_menu(self._q_menu)
        self._q_menu.pack(side="left")

        # Codec dropdown (avoids unsupported formats like av01)
        self._codec_lbl = SealLabel(
            opts_row, t("video_codec"), style="body", color="text_secondary", bg=P["bg_1"]
        )
        self._codec_lbl.pack(side="left", padx=(SPACING["md"], SPACING["xs"]))

        self._codec_var = tk.StringVar(value=settings.get("video_codec", "h264"))
        codec_opts = ["h264", "auto", "vp9", "av1"]
        self._c_menu = tk.OptionMenu(opts_row, self._codec_var, *codec_opts)
        self._style_menu(self._c_menu)
        self._c_menu.pack(side="left")

        # Audio format dropdown
        self._format_lbl = SealLabel(
            opts_row, t("audio_format"), style="body", color="text_secondary", bg=P["bg_1"]
        )
        self._format_lbl.pack(side="left", padx=(SPACING["md"], SPACING["xs"]))

        self._audio_fmt_var = tk.StringVar(value=settings.get("audio_format"))
        audio_fmts = ["mp3", "m4a", "opus", "flac", "wav", "best"]
        self._af_menu = tk.OptionMenu(opts_row, self._audio_fmt_var, *audio_fmts)
        self._style_menu(self._af_menu)
        self._af_menu.pack(side="left")

        self._audio_tracks: list[AudioTrack] = []
        self._audio_track_formats: list[dict] = []
        self._audio_language_values: dict[str, str] = {}
        self._audio_language_lbl = SealLabel(
            opts_row,
            t("label_audio_language"),
            style="body",
            color="text_secondary",
            bg=P["bg_1"],
        )
        self._audio_language_var = tk.StringVar(value="")
        self._audio_language_menu = tk.OptionMenu(opts_row, self._audio_language_var, "")
        self._style_menu(self._audio_language_menu)

        # Output folder picker
        self._out_btn = SealButton(
            opts_row,
            text=f"📁  {t('output_folder')}",
            variant="secondary",
            command=self._pick_output_dir,
            height=32,
        )
        self._out_btn.pack(side="right")

        self._out_lbl = tk.Label(
            opts_row,
            text=self._short_path(settings.get("output_dir")),
            bg=P["bg_1"],
            fg=P["text_secondary"],
            font=FONTS["body_sm"],
        )
        self._out_lbl.pack(side="right", padx=(0, SPACING["sm"]))

        # ── Subtitle options row ─────────────────────
        sub_row = tk.Frame(self._input_area, bg=P["bg_1"])
        sub_row.pack(fill="x", pady=(SPACING["xs"], 0))

        self._sub_src_lbl = SealLabel(
            sub_row, t("sub_source_label"), style="body", color="text_secondary", bg=P["bg_1"]
        )
        self._sub_src_lbl.pack(side="left", padx=(0, SPACING["xs"]))

        self._sub_src_var = tk.StringVar(value=settings.get("subtitle_source", "manual"))
        _sub_src_display = {
            "manual": t("sub_source_manual"),
            "auto": t("sub_source_auto"),
            "both": t("sub_source_both"),
        }
        _sub_src_opts = ["manual", "auto", "both"]
        self._sub_src_menu = tk.OptionMenu(
            sub_row,
            self._sub_src_var,
            *_sub_src_opts,
        )
        self._sub_src_menu["menu"].delete(0, "end")
        for val in _sub_src_opts:
            self._sub_src_menu["menu"].add_command(
                label=t(f"sub_source_{val}"),
                command=lambda v=val: self._on_sub_source_change(v),
            )
        self._style_menu(self._sub_src_menu)
        self._sub_src_menu.pack(side="left")

        # Subtitle languages inline hint
        self._sub_lang_hint_lbl = SealLabel(
            sub_row,
            f"🌐 {t('label_sub_languages')}: {settings.get('subtitle_languages', 'en')}",
            style="body_sm",
            color="text_tertiary",
            bg=P["bg_1"],
        )
        self._sub_lang_hint_lbl.pack(side="left", padx=(SPACING["md"], 0))

        # Format picker & Playlist picker buttons
        self._pick_fmt_btn = SealButton(
            sub_row,
            text=f"🎯 {t('btn_pick_format')}",
            variant="secondary",
            command=self._open_format_picker,
            height=28,
        )
        self._pick_fmt_btn.pack(side="right", padx=(SPACING["xs"], 0))

        self._pick_pl_btn = SealButton(
            sub_row,
            text=f"📑 {t('btn_select_items')}",
            variant="secondary",
            command=self._open_playlist_picker,
            height=28,
        )
        self._pick_pl_btn.pack(side="right", padx=(SPACING["xs"], 0))

        # ── Queue Controls Bar ──────────────────────
        controls_bar = tk.Frame(self, bg=P["bg_0"])
        controls_bar.pack(fill="x", padx=SPACING["lg"], pady=(SPACING["md"], 0))

        self._list_title = SealLabel(
            controls_bar,
            t("downloads_header"),
            style="heading3",
            color="text_secondary",
            bg=P["bg_0"],
        )
        self._list_title.pack(side="left")

        self._queue_info_lbl = tk.Label(
            controls_bar,
            text="",
            bg=P["bg_0"],
            fg=P["accent_light"],
            font=FONTS["body_sm"],
        )
        self._queue_info_lbl.pack(side="left", padx=(SPACING["md"], 0))

        self._clear_btn = SealButton(
            controls_bar,
            text=t("btn_clear_done"),
            variant="ghost",
            command=self._clear_done,
            height=28,
        )
        self._clear_btn.pack(side="right")

        self._export_log_btn = SealButton(
            controls_bar,
            text=t("btn_export_log"),
            variant="ghost",
            command=self._export_diagnostic_log,
            height=28,
        )
        self._export_log_btn.pack(side="right", padx=(0, SPACING["sm"]))

        self._queue_toggle_btn = SealButton(
            controls_bar,
            text=t("btn_start_queue"),
            variant="secondary",
            command=self._toggle_queue,
            height=28,
        )
        self._queue_toggle_btn.pack(side="right", padx=(0, SPACING["sm"]))

        filter_bar = tk.Frame(self, bg=P["bg_0"])
        filter_bar.pack(fill="x", padx=SPACING["lg"], pady=(SPACING["sm"], 0))

        self._queue_search_hint = tk.Label(
            filter_bar,
            text=t("queue_search_placeholder"),
            bg=P["bg_0"],
            fg=P["text_secondary"],
            font=FONTS["caption"],
        )
        self._queue_search_hint.pack(side="left", padx=(0, SPACING["xs"]))

        self._queue_search_entry = tk.Entry(
            filter_bar,
            textvariable=self._queue_search_var,
            bg=P["entry_bg"],
            fg=P["text_primary"],
            insertbackground=P["accent"],
            relief="flat",
            font=FONTS["body_sm"],
            width=28,
        )
        self._queue_search_entry.pack(side="left", padx=(0, SPACING["sm"]), ipady=5)
        self._queue_search_var.trace_add("write", lambda *_: self._apply_task_filters())

        self._status_filter_var = tk.StringVar(value=t("queue_filter_all"))
        self._status_filter_menu = tk.OptionMenu(
            filter_bar,
            self._status_filter_var,
            t("queue_filter_all"),
        )
        self._status_filter_menu.pack(side="left", padx=(0, SPACING["xs"]))
        self._build_filter_menu(
            self._status_filter_menu,
            "queue_filter",
            ("all", "active", "queued", "paused", "finished", "failed"),
            self._set_status_filter,
        )
        self._style_menu(self._status_filter_menu)

        self._type_filter_var = tk.StringVar(value=t("queue_type_all"))
        self._type_filter_menu = tk.OptionMenu(
            filter_bar,
            self._type_filter_var,
            t("queue_type_all"),
        )
        self._type_filter_menu.pack(side="left", padx=(0, SPACING["sm"]))
        self._build_filter_menu(
            self._type_filter_menu,
            "queue_type",
            ("all", "video", "audio", "subtitles", "playlist"),
            self._set_type_filter,
        )
        self._style_menu(self._type_filter_menu)

        js_runtimes = get_javascript_runtimes()
        runtime_text = (
            t("js_runtime_ready", runtime=", ".join(name.title() for name in js_runtimes))
            if js_runtimes
            else t("js_runtime_missing")
        )
        self._js_runtime_lbl = tk.Label(
            filter_bar,
            text=runtime_text,
            bg=P["bg_0"],
            fg=P["text_secondary"] if js_runtimes else P["warning"],
            font=FONTS["caption"],
            anchor="e",
        )
        self._js_runtime_lbl.pack(side="right", padx=(SPACING["sm"], 0))

        # ── Downloads scroll list area ──────────────
        self._scroll = SealScrollFrame(self)
        self._scroll.pack(fill="both", expand=True, padx=SPACING["lg"], pady=SPACING["sm"])

        self._empty_lbl = tk.Label(
            self._scroll.inner,
            text=t("empty_downloads"),
            bg=P["bg_0"],
            fg=P["text_tertiary"],
            font=FONTS["body"],
            justify="center",
        )
        self._empty_lbl.pack(expand=True, pady=60)
        self._no_results_lbl = tk.Label(
            self._scroll.inner,
            text=t("queue_no_results"),
            bg=P["bg_0"],
            fg=P["text_tertiary"],
            font=FONTS["body"],
            justify="center",
        )

        # Populate any existing tasks
        for task in downloader.get_tasks():
            self._create_card(task)
        self._update_opts_visibility()
        self._update_queue_label()

    def _render_ffmpeg_banner(self) -> None:
        self._banner_frame.pack(fill="x", padx=SPACING["lg"], pady=(SPACING["sm"], 0))
        for w in self._banner_frame.winfo_children():
            w.destroy()

        b_left = tk.Frame(self._banner_frame, bg=P["bg_2"])
        b_left.pack(side="left", fill="x", expand=True)

        tk.Label(
            b_left,
            text=t("ffmpeg_banner_title"),
            bg=P["bg_2"],
            fg=P["warning"],
            font=FONTS["heading3"],
            anchor="w",
        ).pack(fill="x")

        tk.Label(
            b_left,
            text=t("ffmpeg_banner_desc"),
            bg=P["bg_2"],
            fg=P["text_secondary"],
            font=FONTS["body_sm"],
            anchor="w",
        ).pack(fill="x")

        self._install_ffmpeg_btn = SealButton(
            self._banner_frame,
            text=t("btn_install_ffmpeg_quick"),
            variant="primary",
            command=self._install_ffmpeg_quick,
            height=30,
        )
        self._install_ffmpeg_btn.pack(side="right", padx=(SPACING["sm"], 0))

    def _install_ffmpeg_quick(self) -> None:
        self._install_ffmpeg_btn.configure_text(t("status_installing"))

        def on_prog(_pct: float, msg: str) -> None:
            self.after(0, lambda: self._install_ffmpeg_btn.configure_text(msg[:20]))

        def on_done(success: bool, msg: str) -> None:
            def _apply() -> None:
                if success:
                    self._banner_frame.pack_forget()
                    messagebox.showinfo(
                        "FFmpeg",
                        t("ffmpeg_installed_success"),
                    )
                else:
                    self._install_ffmpeg_btn.configure_text(t("btn_install_ffmpeg_quick"))
                    messagebox.showwarning("FFmpeg", msg)

            self.after(0, _apply)

        download_ffmpeg_async(on_prog, on_done)

    def _style_menu(self, menu: tk.OptionMenu) -> None:
        menu.configure(
            bg=P["bg_2"],
            fg=P["text_primary"],
            activebackground=P["bg_3"],
            activeforeground=P["text_primary"],
            highlightthickness=0,
            relief="flat",
            font=FONTS["body"],
            bd=0,
        )
        menu["menu"].configure(
            bg=P["bg_2"],
            fg=P["text_primary"],
            activebackground=P["accent"],
            activeforeground="white",
            font=FONTS["body"],
            bd=0,
        )

    def _build_filter_menu(
        self,
        menu: tk.OptionMenu,
        key_prefix: str,
        values: tuple[str, ...],
        callback: Callable[[str], None],
    ) -> None:
        menu["menu"].delete(0, "end")
        for value in values:
            menu["menu"].add_command(
                label=t(f"{key_prefix}_{value}"),
                command=lambda selected=value: callback(selected),
            )

    def _set_status_filter(self, value: str) -> None:
        self._queue_status_filter = value
        self._status_filter_var.set(t(f"queue_filter_{value}"))
        self._apply_task_filters()

    def _set_type_filter(self, value: str) -> None:
        self._queue_type_filter = value
        self._type_filter_var.set(t(f"queue_type_{value}"))
        self._apply_task_filters()

    def _task_matches_filters(self, task: DownloadTask) -> bool:
        active_states = {
            DownloadState.FETCHING_INFO,
            DownloadState.DOWNLOADING,
            DownloadState.DOWNLOADING_PLAYLIST,
            DownloadState.CONVERTING,
        }
        status_filter = self._queue_status_filter
        if status_filter == "active" and task.state not in active_states:
            return False
        if status_filter == "queued" and task.state != DownloadState.QUEUED:
            return False
        if status_filter == "paused" and task.state != DownloadState.PAUSED:
            return False
        if status_filter == "finished" and task.state not in (
            DownloadState.COMPLETED,
            DownloadState.CANCELLED,
        ):
            return False
        if status_filter == "failed" and task.state != DownloadState.ERROR:
            return False

        type_filter = self._queue_type_filter
        if type_filter == "video" and (task.is_audio or task.is_subtitles):
            return False
        if type_filter == "audio" and not task.is_audio:
            return False
        if type_filter == "subtitles" and not task.is_subtitles:
            return False
        if type_filter == "playlist" and not task.is_playlist:
            return False

        query = self._queue_search_var.get().strip().casefold()
        if query:
            searchable = " ".join(
                (task.title, task.url, task.uploader, task.quality_label)
            ).casefold()
            if query not in searchable:
                return False
        return True

    def _ordered_task_ids(self) -> list[str]:
        tasks = {task.task_id: task for task in downloader.get_tasks()}
        queue_order = downloader.get_queue_order()
        state_groups = (
            {
                DownloadState.FETCHING_INFO,
                DownloadState.DOWNLOADING,
                DownloadState.DOWNLOADING_PLAYLIST,
                DownloadState.CONVERTING,
            },
            {DownloadState.QUEUED},
            {DownloadState.PAUSED},
            {DownloadState.COMPLETED, DownloadState.CANCELLED},
            {DownloadState.ERROR},
        )
        ordered: list[str] = []
        for states in state_groups:
            if states == {DownloadState.QUEUED}:
                ordered.extend(task_id for task_id in queue_order if task_id in tasks)
            else:
                ordered.extend(
                    task_id
                    for task_id, task in tasks.items()
                    if task.state in states and task_id not in ordered
                )
        ordered.extend(task_id for task_id in tasks if task_id not in ordered)
        return ordered

    def _apply_single_task_filter(self, card: DownloadCard) -> None:
        if self._task_matches_filters(card.task):
            if not card.winfo_manager():
                card.pack(fill="x", pady=(0, SPACING["md"]))
        else:
            card.pack_forget()

    def _apply_task_filters(self) -> None:
        tasks = downloader.get_tasks()
        for card in self._task_cards.values():
            card.pack_forget()

        if not tasks:
            self._no_results_lbl.pack_forget()
            self._empty_lbl.pack(expand=True, pady=60)
            return

        self._empty_lbl.pack_forget()
        queue_positions = downloader.get_queue_positions()
        visible = 0
        task_map = {task.task_id: task for task in tasks}
        for task_id in self._ordered_task_ids():
            card = self._task_cards.get(task_id)
            task = task_map.get(task_id)
            if not card or not task or not self._task_matches_filters(task):
                continue
            card.refresh(task, queue_positions.get(task_id))
            card.pack(fill="x", pady=(0, SPACING["md"]))
            visible += 1

        if visible:
            self._no_results_lbl.pack_forget()
        else:
            self._no_results_lbl.pack(expand=True, pady=60)

    def _export_diagnostic_log(self) -> None:
        destination = filedialog.asksaveasfilename(
            title=t("diagnostic_export_title"),
            defaultextension=".txt",
            initialfile="seal_desktop_diagnostics.txt",
            filetypes=(("Text files", "*.txt"),),
        )
        if not destination:
            return
        try:
            exported = export_sanitized_log(destination)
        except OSError as exc:
            messagebox.showerror(
                t("diagnostic_export_title"),
                t("diagnostic_export_failed", error=str(exc)),
            )
            return
        messagebox.showinfo(
            t("diagnostic_export_title"),
            t("diagnostic_export_success", path=str(exported)),
        )

    # ── Actions ───────────────────────────────

    def _collect_current_prefs(self) -> DownloadPreferences:
        prefs = self._load_prefs()
        mode = self._mode_var.get()
        prefs.download_mode = mode
        prefs.extract_audio = mode == "audio"
        prefs.subtitles_only = mode == "subtitles"
        prefs.audio_format = self._audio_fmt_var.get()
        prefs.video_quality = self._quality_var.get()
        prefs.video_codec = self._codec_var.get()
        prefs.subtitle_source = self._sub_src_var.get()
        prefs.subtitle_languages = settings.get("subtitle_languages", "en")
        prefs.audio_language = self._audio_language_values.get(
            self._audio_language_var.get(),
            settings.get("audio_language", ""),
        )
        settings.set("audio_language", prefs.audio_language)
        return prefs

    # Accepts any syntactically valid HTTP(S) URL — platform validation is
    # delegated to yt-dlp which natively supports 1000+ sites.
    _URL_RE = re.compile(r"^https?://[^\s/$.?#][^\s]*$", re.IGNORECASE)

    def _validate_url(self, url: str) -> bool:
        """Return True if url looks like a valid HTTP(S) link, show warning otherwise."""
        if self._URL_RE.match(url):
            return True
        messagebox.showwarning(
            t("invalid_url_title"),
            t("invalid_url_msg"),
        )
        return False

    def _queue_item(self) -> None:
        """Add link to the staged queue without immediately starting it."""
        url = self._url_entry.get().strip()
        if not url:
            return
        if not self._validate_url(url):
            return

        prefs = self._collect_current_prefs()
        self._url_entry.clear()
        task_id = downloader.queue_download(url, prefs)

        t_obj = next((x for x in downloader.get_tasks() if x.task_id == task_id), None)
        if t_obj:
            self._create_card(t_obj)
        self._update_queue_label()

    def _download_now(self) -> None:
        """Add link and immediately start sequential queue execution."""
        url = self._url_entry.get().strip()
        if not url:
            return
        if not self._validate_url(url):
            return

        prefs = self._collect_current_prefs()
        self._url_entry.clear()
        task_id = downloader.start_download(url, prefs)

        t_obj = next((x for x in downloader.get_tasks() if x.task_id == task_id), None)
        if t_obj:
            self._create_card(t_obj)
        self._update_queue_label()

    def _toggle_queue(self) -> None:
        if downloader.is_queue_running():
            downloader.pause_queue()
        else:
            downloader.start_queue()
        self._update_queue_label()

    def _on_queue_status_changed(self, running: bool) -> None:
        self.after(0, lambda: self._update_queue_label(running))

    def _update_queue_label(self, running: bool | None = None) -> None:
        if running is None:
            running = downloader.is_queue_running()

        btn_txt = t("btn_pause_queue") if running else t("btn_start_queue")
        self._queue_toggle_btn.configure_text(btn_txt)

        tasks = downloader.get_tasks()
        q_count = sum(1 for t_item in tasks if t_item.state == DownloadState.QUEUED)
        active_count = sum(
            1
            for t_item in tasks
            if t_item.state
            in (
                DownloadState.DOWNLOADING,
                DownloadState.DOWNLOADING_PLAYLIST,
                DownloadState.FETCHING_INFO,
                DownloadState.CONVERTING,
            )
        )
        if q_count or active_count:
            self._queue_info_lbl.configure(
                text=t("queue_summary", count=q_count, active=active_count)
            )
        else:
            self._queue_info_lbl.configure(text="")

    def _on_task_updated(self, task: DownloadTask) -> None:
        self.after(0, self._refresh_card, task)

    def _refresh_card(self, task: DownloadTask) -> None:
        card = self._task_cards.get(task.task_id)
        previous_state = card.task.state if card else None
        if card:
            position = downloader.get_queue_positions().get(task.task_id)
            card.refresh(task, position)
        else:
            self._create_card(task)

        if task.state == DownloadState.COMPLETED:
            settings.add_history(
                {
                    "url": task.url,
                    "title": task.title,
                    "output": task.output_path,
                    "is_audio": task.is_audio,
                    "is_subtitles": getattr(task, "is_subtitles", False),
                    "download_mode": "subtitles"
                    if getattr(task, "is_subtitles", False)
                    else ("audio" if task.is_audio else "video"),
                    "subtitle_state": task.subtitle_state,
                    "subtitle_reason": task.subtitle_reason,
                    "subtitle_attempts": task.subtitle_attempts,
                    "warnings": list(task.warnings),
                    "subtitle_languages": task.prefs.subtitle_languages,
                    "subtitle_source": task.prefs.subtitle_source,
                    "embed_subtitles": task.prefs.embed_subtitles,
                    "subtitle_output_dir": task.prefs.output_dir,
                    "subtitle_output_template": task.prefs.output_template,
                    "subtitle_playlist_subdir": task.prefs.playlist_subdir,
                    "audio_language": task.prefs.audio_language,
                }
            )
            if settings.get("desktop_notifications", True):
                if getattr(task, "is_subtitles", False):
                    send_notification(
                        t("notify_subs_completed_title"),
                        t("notify_subs_completed_msg", title=(task.title or "Subtitles")[:60]),
                    )
                else:
                    send_notification(
                        t("notify_completed_title"),
                        t("notify_completed_msg", title=(task.title or "Download")[:60]),
                    )
        elif task.state == DownloadState.ERROR:
            if settings.get("desktop_notifications", True):
                send_notification(
                    t("notify_error_title"),
                    t(
                        "notify_error_msg",
                        title=(task.title or "Download")[:40],
                        error=(task.error or "")[:60],
                    ),
                )
            if task.error:
                # Detect unsupported-site / no-extractor errors from yt-dlp and
                # surface a friendly dialog instead of the raw exception string.
                _err_lower = task.error.lower()
                if (
                    "no suitable" in _err_lower
                    or "unsupported url" in _err_lower
                    or "unable to extract" in _err_lower
                    or "ie_key" in _err_lower
                ):
                    messagebox.showwarning(
                        t("unsupported_site_title"),
                        t("unsupported_site_msg"),
                    )
        if previous_state != task.state:
            self._apply_task_filters()
        elif card:
            self._apply_single_task_filter(card)
        self._update_queue_label()

    def _create_card(self, task: DownloadTask) -> None:
        if task.task_id in self._task_cards:
            self._task_cards[task.task_id].refresh(
                task, downloader.get_queue_positions().get(task.task_id)
            )
            return

        card = DownloadCard(
            self._scroll.inner,
            task,
            on_delete=self._delete_task,
            on_move=self._move_task,
            on_drag_drop=self._move_task_to_y,
        )
        self._task_cards[task.task_id] = card
        self._apply_task_filters()

    def _move_task(self, task_id: str, operation: str) -> None:
        if operation in ("up", "down"):
            moved = downloader.reorder_queue(task_id, -1 if operation == "up" else 1)
        else:
            positions = downloader.get_queue_positions()
            if task_id not in positions:
                return
            target = 0 if operation == "top" else len(positions) - 1
            moved = downloader.move_queue_item(task_id, target)
        if moved:
            self._apply_task_filters()

    def _move_task_to_y(self, task_id: str, y_root: int) -> None:
        queued_order = [
            queued_id for queued_id in downloader.get_queue_order() if queued_id != task_id
        ]
        queued_cards = [
            card
            for card in self._task_cards.values()
            if card.task.state == DownloadState.QUEUED and card.winfo_manager()
        ]
        queued_cards = [card for card in queued_cards if card.task.task_id != task_id]
        queued_cards.sort(key=lambda card: card.winfo_rooty())
        position = len(queued_order)
        for card in queued_cards:
            card_task_id = card.task.task_id
            if card_task_id not in queued_order:
                continue
            queue_index = queued_order.index(card_task_id)
            midpoint = card.winfo_rooty() + card.winfo_height() / 2
            if y_root < midpoint:
                position = queue_index
                break
            position = queue_index + 1
        if downloader.move_queue_item(task_id, position):
            self._apply_task_filters()

    def _delete_task(self, task_id: str) -> None:
        downloader.delete_task(task_id)
        if task_id in self._task_cards:
            self._task_cards[task_id].destroy()
            del self._task_cards[task_id]

        if not self._task_cards:
            self._empty_lbl.pack(expand=True, pady=60)
        self._apply_task_filters()
        self._update_queue_label()

    def _clear_done(self) -> None:
        downloader.clear_completed()
        done = [
            k
            for k, c in self._task_cards.items()
            if c.task.state
            in (DownloadState.COMPLETED, DownloadState.CANCELLED, DownloadState.ERROR)
        ]
        for k in done:
            self._task_cards[k].destroy()
            del self._task_cards[k]

        if not self._task_cards:
            self._empty_lbl.pack(expand=True, pady=60)
        self._apply_task_filters()
        self._update_queue_label()

    def _on_mode_change(self, mode: str) -> None:
        settings.set("download_mode", mode)
        settings.set("extract_audio", mode == "audio")
        settings.set("subtitles_only", mode == "subtitles")
        self._set_mode(mode)

    def _set_mode(self, mode: str) -> None:
        """Update the mode UI without touching the saved defaults."""
        self._mode_var.set(mode)
        self._mode_display_var.set(t(f"mode_{mode}"))
        self._update_opts_visibility()

    def _on_sub_source_change(self, val: str) -> None:
        self._sub_src_var.set(val)
        settings.set("subtitle_source", val)

    def _update_audio_tracks(self, formats: list[dict]) -> None:
        self._audio_track_formats = list(formats)
        self._audio_tracks = audio_tracks(formats)
        menu = self._audio_language_menu["menu"]
        menu.delete(0, "end")
        self._audio_language_values.clear()

        original_label = t("audio_original_default")
        self._audio_language_values[original_label] = ""
        menu.add_command(
            label=original_label,
            command=lambda label=original_label: self._select_audio_language(label),
        )

        for track in self._audio_tracks:
            if track.is_original:
                label = t("audio_original_track", language=track.language)
            else:
                label = f"{track.label} ({track.language})"
            if track.is_auto_dub:
                label = f"{label} {t('audio_auto_dub')}"
            self._audio_language_values[label] = track.language
            menu.add_command(
                label=label,
                command=lambda choice=label: self._select_audio_language(choice),
            )

        saved_language = settings.get("audio_language", "")
        selected = next(
            (
                label
                for label, language in self._audio_language_values.items()
                if language == saved_language
            ),
            original_label,
        )
        self._audio_language_var.set(selected)
        self._update_audio_language_visibility()

    def _select_audio_language(self, label: str) -> None:
        self._audio_language_var.set(label)
        settings.set("audio_language", self._audio_language_values.get(label, ""))

    def _update_audio_language_visibility(self) -> None:
        if len(self._audio_tracks) <= 1 or self._mode_var.get() == "subtitles":
            self._audio_language_lbl.pack_forget()
            self._audio_language_menu.pack_forget()
            return
        self._audio_language_lbl.pack(side="left", padx=(SPACING["md"], SPACING["xs"]))
        self._audio_language_menu.pack(side="left")

    def _update_opts_visibility(self) -> None:
        mode = self._mode_var.get()
        if mode == "video":
            self._quality_lbl.pack(side="left", padx=(SPACING["md"], SPACING["xs"]))
            self._q_menu.pack(side="left")
            self._codec_lbl.pack(side="left", padx=(SPACING["md"], SPACING["xs"]))
            self._c_menu.pack(side="left")
            self._format_lbl.pack_forget()
            self._af_menu.pack_forget()
            self._update_audio_language_visibility()
        elif mode == "audio":
            self._quality_lbl.pack_forget()
            self._q_menu.pack_forget()
            self._codec_lbl.pack_forget()
            self._c_menu.pack_forget()
            self._format_lbl.pack(side="left", padx=(SPACING["md"], SPACING["xs"]))
            self._af_menu.pack(side="left")
            self._update_audio_language_visibility()
        else:  # subtitles
            self._quality_lbl.pack_forget()
            self._q_menu.pack_forget()
            self._codec_lbl.pack_forget()
            self._c_menu.pack_forget()
            self._format_lbl.pack_forget()
            self._af_menu.pack_forget()
            self._audio_language_lbl.pack_forget()
            self._audio_language_menu.pack_forget()

    def _pick_output_dir(self) -> None:
        d = filedialog.askdirectory(initialdir=settings.get("output_dir"))
        if d:
            settings.set("output_dir", d)
            self._out_lbl.configure(text=self._short_path(d))

    def set_url(self, url: str) -> None:
        """Populate the URL entry field and focus it."""
        self._url_entry.set(url)
        self._url_entry.focus()

    def _open_format_picker(self) -> None:
        url = self._url_entry.get().strip()
        if not url:
            return
        if not self._validate_url(url):
            return

        prefs = self._collect_current_prefs()
        self._pick_fmt_btn.configure_text(f"⏳ {t('status_checking')}")

        def fetch() -> None:
            try:

                ydl_opts = {
                    "skip_download": True,
                    "quiet": True,
                    "no_warnings": True,
                    "logger": YtDlpLogger(),
                }
                if prefs.proxy:
                    ydl_opts["proxy"] = prefs.proxy
                with downloader.open_youtube_dl(prefs, ydl_opts) as ydl:
                    info = ydl.extract_info(url, download=False)
                self.after(0, lambda: self._show_format_modal(url, info))
            except Exception as exc:  # noqa: BLE001
                err_msg = str(exc)[:250]
                self.after(
                    0, lambda msg=err_msg: messagebox.showerror(t("format_picker_title"), msg)
                )
            finally:
                self.after(
                    0, lambda: self._pick_fmt_btn.configure_text(f"🎯 {t('btn_pick_format')}")
                )

        threading.Thread(target=fetch, daemon=True, name="seal-fetch-fmt").start()

    def _show_format_modal(self, url: str, info: dict) -> None:
        formats = info.get("formats", [])
        self._update_audio_tracks(formats)
        if not formats:
            messagebox.showinfo(t("format_picker_title"), "No separate formats found.")
            return

        dlg = tk.Toplevel(self)
        dlg.title(t("format_picker_title"))
        dlg.geometry("560x480")
        dlg.configure(bg=P["bg_1"])
        dlg.transient(self.winfo_toplevel())
        dlg.grab_set()

        pad = SPACING["md"]
        tk.Label(
            dlg,
            text=f"🎯  {t('format_picker_title')}",
            bg=P["bg_1"],
            fg=P["accent"],
            font=FONTS["heading2"],
        ).pack(anchor="w", padx=pad, pady=(pad, 4))

        title_str = (info.get("title") or url)[:70]
        tk.Label(
            dlg,
            text=title_str,
            bg=P["bg_1"],
            fg=P["text_primary"],
            font=FONTS["body"],
        ).pack(anchor="w", padx=pad, pady=(0, pad))

        scroll = SealScrollFrame(dlg)
        scroll.pack(fill="both", expand=True, padx=pad, pady=(0, pad))

        selected_fmt_id = tk.StringVar()
        seen = set()

        for f in formats:
            fid = f.get("format_id", "")
            ext = f.get("ext", "")
            vcodec = f.get("vcodec", "none")
            acodec = f.get("acodec", "none")
            height = f.get("height")
            fps = f.get("fps")
            note = f.get("format_note", "")

            if vcodec == "none" and acodec == "none":
                continue

            is_video = vcodec != "none"
            if is_video:
                desc = f"🎬 {height}p" if height else f"🎬 {note or ext}"
                if fps:
                    desc += f" {fps}fps"
                desc += f" ({ext}, {vcodec[:8]})"
            else:
                desc = f"🎵 Audio only ({ext}, {acodec[:8]})"

            key = (is_video, height, ext)
            if key in seen:
                continue
            seen.add(key)

            if not selected_fmt_id.get():
                selected_fmt_id.set(fid)

            row = tk.Frame(scroll.inner, bg=P["bg_2"], pady=4, padx=8)
            row.pack(fill="x", pady=2)

            rb = tk.Radiobutton(
                row,
                text=desc,
                value=fid,
                variable=selected_fmt_id,
                bg=P["bg_2"],
                fg=P["text_primary"],
                selectcolor=P["bg_3"],
                activebackground=P["bg_2"],
                activeforeground=P["accent_light"],
                font=FONTS["body_sm"],
                anchor="w",
            )
            rb.pack(side="left", fill="x", expand=True)

        btn_row = tk.Frame(dlg, bg=P["bg_1"])
        btn_row.pack(fill="x", padx=pad, pady=(0, pad))

        def _apply_choice() -> None:
            chosen_id = selected_fmt_id.get()
            chosen_fmt = next((f for f in formats if f.get("format_id") == chosen_id), None)
            if chosen_fmt:
                if chosen_fmt.get("vcodec") == "none":
                    self._set_mode("audio")
                    self._audio_fmt_var.set(chosen_fmt.get("ext", "mp3"))
                else:
                    self._set_mode("video")
                    h = chosen_fmt.get("height")
                    if h:
                        h_str = str(h)
                        if h_str in ("2160", "1440", "1080", "720", "480", "360"):
                            self._quality_var.set(h_str)
            dlg.destroy()

        SealButton(
            btn_row,
            text=t("btn_pick_format"),
            variant="primary",
            command=_apply_choice,
            height=32,
        ).pack(side="left")

        SealButton(
            btn_row,
            text=t("btn_close"),
            variant="ghost",
            command=dlg.destroy,
            height=32,
        ).pack(side="right")

    def _open_playlist_picker(self) -> None:
        url = self._url_entry.get().strip()
        if not url:
            return
        if not self._validate_url(url):
            return

        prefs = self._collect_current_prefs()
        self._pick_pl_btn.configure_text(f"⏳ {t('status_checking')}")

        def fetch() -> None:
            try:

                ydl_opts = {
                    "extract_flat": "in_playlist",
                    "skip_download": True,
                    "quiet": True,
                    "no_warnings": True,
                    "logger": YtDlpLogger(),
                }
                if prefs.proxy:
                    ydl_opts["proxy"] = prefs.proxy
                with downloader.open_youtube_dl(prefs, ydl_opts) as ydl:
                    info = ydl.extract_info(url, download=False)
                self.after(0, lambda: self._show_playlist_modal(info))
            except Exception as exc:  # noqa: BLE001
                err_msg = str(exc)[:250]
                self.after(
                    0, lambda msg=err_msg: messagebox.showerror(t("playlist_picker_title"), msg)
                )
            finally:
                self.after(
                    0, lambda: self._pick_pl_btn.configure_text(f"📑 {t('btn_select_items')}")
                )

        threading.Thread(target=fetch, daemon=True, name="seal-fetch-pl").start()

    def _show_playlist_modal(self, info: dict) -> None:
        raw_entries = list(info.get("entries") or [])
        if not raw_entries:
            messagebox.showinfo(t("playlist_picker_title"), "No playlist items found.")
            return

        dlg = tk.Toplevel(self)
        dlg.title(t("playlist_picker_title"))
        dlg.geometry("640x540")
        dlg.configure(bg=P["bg_1"])
        dlg.transient(self.winfo_toplevel())
        dlg.grab_set()

        pad = SPACING["md"]
        tk.Label(
            dlg,
            text=f"📑  {t('playlist_picker_title')}",
            bg=P["bg_1"],
            fg=P["accent"],
            font=FONTS["heading2"],
        ).pack(anchor="w", padx=pad, pady=(pad, 4))

        pl_title = info.get("title") or "Playlist"
        tk.Label(
            dlg,
            text=f"{pl_title} ({len(raw_entries)} items)",
            bg=P["bg_1"],
            fg=P["text_secondary"],
            font=FONTS["body"],
        ).pack(anchor="w", padx=pad, pady=(0, pad))

        tool_row = tk.Frame(dlg, bg=P["bg_1"])
        tool_row.pack(fill="x", padx=pad, pady=(0, SPACING["xs"]))

        item_vars: list[tuple[dict, tk.BooleanVar]] = []

        def _select_all() -> None:
            for _, v in item_vars:
                v.set(True)

        def _deselect_all() -> None:
            for _, v in item_vars:
                v.set(False)

        SealButton(
            tool_row, text=t("ctx_select_all"), variant="ghost", command=_select_all, height=26
        ).pack(side="left")
        SealButton(
            tool_row, text="Deselect All", variant="ghost", command=_deselect_all, height=26
        ).pack(side="left", padx=(SPACING["sm"], 0))

        scroll = SealScrollFrame(dlg)
        scroll.pack(fill="both", expand=True, padx=pad, pady=(0, pad))

        for idx, entry in enumerate(raw_entries, 1):
            if not entry:
                continue
            e_title = entry.get("title") or entry.get("id") or f"Item {idx}"
            dur = entry.get("duration")
            dur_str = f" ({int(dur // 60)}:{int(dur % 60):02d})" if dur else ""

            var = tk.BooleanVar(value=True)
            item_vars.append((entry, var))

            row = tk.Frame(scroll.inner, bg=P["bg_2"], pady=3, padx=6)
            row.pack(fill="x", pady=1)

            cb = tk.Checkbutton(
                row,
                text=f"{idx}. {e_title[:65]}{dur_str}",
                variable=var,
                bg=P["bg_2"],
                fg=P["text_primary"],
                selectcolor=P["bg_3"],
                activebackground=P["bg_2"],
                activeforeground=P["accent_light"],
                font=FONTS["body_sm"],
                anchor="w",
            )
            cb.pack(side="left", fill="x", expand=True)

        btn_row = tk.Frame(dlg, bg=P["bg_1"])
        btn_row.pack(fill="x", padx=pad, pady=(0, pad))

        def _queue_selected() -> None:
            prefs = self._collect_current_prefs()
            queued_any = False
            for entry, var in item_vars:
                if var.get():
                    e_url = entry.get("url") or entry.get("webpage_url") or entry.get("id")
                    if e_url:
                        if not e_url.startswith("http"):
                            e_url = f"https://www.youtube.com/watch?v={e_url}"
                        task_id = downloader.queue_download(e_url, prefs)
                        t_obj = next(
                            (x for x in downloader.get_tasks() if x.task_id == task_id), None
                        )
                        if t_obj:
                            self._create_card(t_obj)
                        queued_any = True
            if queued_any:
                downloader.start_queue()
                self._update_queue_label()
            dlg.destroy()

        SealButton(
            btn_row,
            text=t("btn_download_selected"),
            variant="primary",
            command=_queue_selected,
            height=32,
        ).pack(side="left")

        SealButton(
            btn_row,
            text=t("btn_close"),
            variant="ghost",
            command=dlg.destroy,
            height=32,
        ).pack(side="right")

    def _retranslate(self) -> None:
        """Update texts in this page when language changes."""
        self._header_lbl.configure_text(t("page_download_title"))
        self._add_queue_btn.configure_text(t("btn_add_queue"))
        self._dl_btn.configure_text(t("btn_download_now"))
        self._mode_lbl.configure_text(t("label_download_mode"))
        self._mode_display_var.set(t(f"mode_{self._mode_var.get()}"))
        self._mode_menu["menu"].delete(0, "end")
        for m_val in ("video", "audio", "subtitles"):
            self._mode_menu["menu"].add_command(
                label=t(f"mode_{m_val}"),
                command=lambda v=m_val: self._on_mode_change(v),
            )
        self._quality_lbl.configure_text(t("video_quality"))
        self._codec_lbl.configure_text(t("video_codec"))
        self._format_lbl.configure_text(t("audio_format"))
        self._audio_language_lbl.configure_text(t("label_audio_language"))
        self._update_audio_tracks(self._audio_track_formats)
        self._out_btn.configure_text(f"📁  {t('output_folder')}")
        self._list_title.configure_text(t("downloads_header"))
        self._clear_btn.configure_text(t("btn_clear_done"))
        self._export_log_btn.configure_text(t("btn_export_log"))
        self._empty_lbl.configure(text=t("empty_downloads"))
        self._no_results_lbl.configure(text=t("queue_no_results"))
        self._queue_search_hint.configure(text=t("queue_search_placeholder"))
        self._status_filter_var.set(t(f"queue_filter_{self._queue_status_filter}"))
        self._type_filter_var.set(t(f"queue_type_{self._queue_type_filter}"))
        self._build_filter_menu(
            self._status_filter_menu,
            "queue_filter",
            ("all", "active", "queued", "paused", "finished", "failed"),
            self._set_status_filter,
        )
        self._build_filter_menu(
            self._type_filter_menu,
            "queue_type",
            ("all", "video", "audio", "subtitles", "playlist"),
            self._set_type_filter,
        )
        js_runtimes = get_javascript_runtimes()
        self._js_runtime_lbl.configure(
            text=(
                t("js_runtime_ready", runtime=", ".join(name.title() for name in js_runtimes))
                if js_runtimes
                else t("js_runtime_missing")
            ),
            fg=P["text_secondary"] if js_runtimes else P["warning"],
        )
        self._url_entry.update_placeholder(t("url_placeholder"))
        self._sub_src_lbl.configure_text(t("sub_source_label"))
        self._pick_fmt_btn.configure_text(f"🎯 {t('btn_pick_format')}")
        self._pick_pl_btn.configure_text(f"📑 {t('btn_select_items')}")
        # Rebuild sub-source menu labels for current language
        self._sub_src_menu["menu"].delete(0, "end")
        for val in ("manual", "auto", "both"):
            self._sub_src_menu["menu"].add_command(
                label=t(f"sub_source_{val}"),
                command=lambda v=val: self._sub_src_var.set(v),
            )
        self._sub_lang_hint_lbl.configure(
            text=f"🌐 {t('label_sub_languages')}: {settings.get('subtitle_languages', 'en')}"
        )
        self._update_queue_label()

        self._apply_task_filters()

    @staticmethod
    def _short_path(p: str) -> str:
        path = Path(p)
        home = Path.home()
        try:
            rel = path.relative_to(home)
            return "~/" + str(rel)
        except ValueError:
            return str(path)[-40:]
