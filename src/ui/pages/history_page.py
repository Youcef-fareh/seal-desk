"""
Seal Desktop – History Page
Shows all previously downloaded items with search, folder opening, and bilingual support.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tkinter as tk
from collections.abc import Callable
from datetime import datetime

from ...core.i18n import add_language_listener, remove_language_listener, t
from ...core.settings import settings
from ..theme import FONTS, SPACING
from ..theme import PALETTE as P
from ..widgets import SealButton, SealEntry, SealLabel, SealScrollFrame


class HistoryRow(tk.Frame):
    def __init__(
        self,
        parent: tk.Widget,
        entry: dict,
        on_redownload: Callable[[str], None] | None = None,
        on_retry_subtitles: Callable[[dict], None] | None = None,
    ) -> None:
        super().__init__(parent, bg=P["bg_1"], padx=SPACING["md"], pady=SPACING["sm"])
        self._entry = entry
        self._on_redownload = on_redownload
        self._on_retry_subtitles = on_retry_subtitles
        self._build()

    def _build(self) -> None:
        if self._entry.get("is_subtitles"):
            icon = "💬"
        elif self._entry.get("is_audio"):
            icon = "🎵"
        else:
            icon = "🎬"
        title = self._entry.get("title") or self._entry.get("url", "")

        row = tk.Frame(self, bg=P["bg_1"])
        row.pack(fill="x")

        tk.Label(
            row,
            text=f"{icon}  {title[:80]}",
            bg=P["bg_1"],
            fg=P["text_primary"],
            font=FONTS["body"],
            anchor="w",
        ).pack(side="left", fill="x", expand=True)

        if self._on_redownload and self._entry.get("url"):
            SealButton(
                row,
                text="↻",
                variant="ghost",
                command=lambda: self._on_redownload(self._entry.get("url", "")),
                height=28,
                width=28,
            ).pack(side="right", padx=(4, 0))

        if (
            self._on_retry_subtitles
            and self._entry.get("url")
            and self._entry.get("subtitle_state") in ("PENDING_RETRY", "FAILED")
        ):
            SealButton(
                row,
                text=t("btn_retry_subtitles"),
                variant="secondary",
                command=lambda: self._on_retry_subtitles(self._entry),
                height=28,
            ).pack(side="right", padx=(4, 0))

        if self._entry.get("output") and os.path.exists(self._entry["output"]):
            SealButton(
                row,
                text="📂",
                variant="ghost",
                command=self._open_folder,
                height=28,
            ).pack(side="right", padx=(4, 0))

        url = self._entry.get("url", "")
        tk.Label(
            self,
            text=url[:100],
            bg=P["bg_1"],
            fg=P["text_tertiary"],
            font=FONTS["caption"],
            anchor="w",
        ).pack(fill="x")

        downloaded_at = self._entry.get("downloaded_at")
        if downloaded_at:
            try:
                ts = datetime.fromisoformat(downloaded_at.replace("Z", "+00:00"))
                stamp = ts.strftime("%Y-%m-%d %H:%M")
            except ValueError:
                stamp = str(downloaded_at)
            tk.Label(
                self,
                text=f"🕒 {stamp}",
                bg=P["bg_1"],
                fg=P["text_tertiary"],
                font=FONTS["caption"],
                anchor="w",
            ).pack(fill="x")

        tk.Frame(self, bg=P["divider"], height=1).pack(fill="x", pady=(SPACING["sm"], 0))

    def _open_folder(self) -> None:
        path = self._entry.get("output", "")
        if not path:
            return
        folder = os.path.dirname(path) if os.path.isfile(path) else path
        if sys.platform == "win32":
            os.startfile(folder)
        elif sys.platform == "darwin":
            subprocess.run(["open", folder])
        else:
            subprocess.run(["xdg-open", folder])


class HistoryPage(tk.Frame):
    def __init__(
        self,
        parent: tk.Widget,
        nav_callback: Callable,
        redownload_callback: Callable[[str], None] | None = None,
        retry_subtitles_callback: Callable[[dict], None] | None = None,
    ) -> None:
        super().__init__(parent, bg=P["bg_0"])
        self._nav = nav_callback
        self._redownload = redownload_callback
        self._retry_subtitles = retry_subtitles_callback
        self._all_entries: list[dict] = []
        add_language_listener(self._retranslate)

        self._build()
        self._load()

    def destroy(self) -> None:
        remove_language_listener(self._retranslate)
        super().destroy()

    def _build(self) -> None:
        header_row = tk.Frame(self, bg=P["bg_0"], padx=SPACING["lg"], pady=SPACING["md"])
        header_row.pack(fill="x")

        self._title_lbl = SealLabel(header_row, t("history_title"), style="heading2", bg=P["bg_0"])
        self._title_lbl.pack(side="left")

        self._clear_btn = SealButton(
            header_row,
            text=t("btn_clear_all"),
            variant="danger",
            command=self._clear,
            height=32,
        )
        self._clear_btn.pack(side="right")

        # Search
        search_row = tk.Frame(self, bg=P["bg_0"], padx=SPACING["lg"])
        search_row.pack(fill="x", pady=(0, SPACING["sm"]))

        self._search_entry = SealEntry(search_row, placeholder=t("search_history_placeholder"))
        self._search_entry.pack(fill="x")
        self._search_entry.bind_entry("<KeyRelease>", lambda _: self._filter())

        # Scroll area
        self._scroll = SealScrollFrame(self)
        self._scroll.pack(fill="both", expand=True, padx=SPACING["lg"])

        self._empty_lbl = tk.Label(
            self._scroll.inner,
            text=t("empty_history"),
            bg=P["bg_0"],
            fg=P["text_tertiary"],
            font=FONTS["body"],
            justify="center",
        )

    def _load(self) -> None:
        self._all_entries = settings.get_history()
        self._render(self._all_entries)

    def _render(self, entries: list[dict]) -> None:
        for w in self._scroll.inner.winfo_children():
            # Never destroy the placeholder: it is reused (and re-texted on language change)
            if w is not self._empty_lbl:
                w.destroy()

        self._empty_lbl.pack_forget()
        if not entries:
            self._empty_lbl.pack(expand=True, pady=60)
            return

        for entry in entries:
            HistoryRow(
                self._scroll.inner,
                entry,
                on_redownload=self._redownload,
                on_retry_subtitles=self._retry_subtitles,
            ).pack(fill="x")

    def _filter(self) -> None:
        q = self._search_entry.get().lower()
        if not q:
            self._render(self._all_entries)
        else:
            filtered = [
                e
                for e in self._all_entries
                if q in (e.get("title") or "").lower() or q in (e.get("url") or "").lower()
            ]
            self._render(filtered)

    def _clear(self) -> None:
        settings.clear_history()
        self._all_entries = []
        self._render([])

    def refresh(self) -> None:
        self._load()

    def _retranslate(self) -> None:
        self._title_lbl.configure_text(t("history_title"))
        self._clear_btn.configure_text(t("btn_clear_all"))
        self._empty_lbl.configure(text=t("empty_history"))
        self._search_entry.update_placeholder(t("search_history_placeholder"))
        self._filter()
