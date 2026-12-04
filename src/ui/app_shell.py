"""
Seal Desktop – Main Application Window
Shell layout: sidebar + page router, bilingual support (EN/AR), and startup auto-update check.
"""

from __future__ import annotations

import threading
import tkinter as tk
from collections.abc import Callable
from tkinter import messagebox

from ..core.api_server import ApiServer
from ..core.clipboard_monitor import ClipboardMonitor
from ..core.downloader import DownloadPreferences, downloader
from ..core.i18n import add_language_listener, remove_language_listener, set_language, t
from ..core.settings import settings
from ..core.updater import (
    CURRENT_VERSION,
    AppReleaseInfo,
    check_app_update,
    get_ytdlp_version,
    ytdlp_version_age_days,
)
from .pages.download_page import DownloadPage
from .pages.history_page import HistoryPage
from .pages.settings_page import SettingsPage
from .theme import FONTS, SIDEBAR_WIDTH, SPACING, apply_theme
from .theme import PALETTE as P
from .widgets import SealButton

# ──────────────────────────────────────────────
# Sidebar nav item
# ──────────────────────────────────────────────


class NavItem(tk.Frame):
    def __init__(
        self,
        parent: tk.Widget,
        icon: str,
        label: str,
        on_click: Callable,
        active: bool = False,
    ) -> None:
        super().__init__(parent, bg=P["bg_1"], cursor="hand2")
        self._on_click = on_click
        self._active = active
        self._icon = icon
        self._label = label

        self._indicator = tk.Frame(self, bg=P["bg_1"], width=4)
        self._indicator.pack(side="left", fill="y")

        self._content = tk.Frame(self, bg=P["bg_1"], cursor="hand2")
        self._content.pack(
            side="left", fill="both", expand=True, padx=SPACING["sm"], pady=SPACING["sm"]
        )

        self._icon_lbl = tk.Label(
            self._content,
            text=icon,
            bg=P["bg_1"],
            fg=P["text_primary"],
            font=("Segoe UI", 18),
            anchor="w",
            cursor="hand2",
        )
        self._icon_lbl.pack(side="left")

        self._text_lbl = tk.Label(
            self._content,
            text=label,
            bg=P["bg_1"],
            fg=P["text_primary"],
            font=FONTS["body"],
            anchor="w",
            padx=SPACING["sm"],
            cursor="hand2",
        )
        self._text_lbl.pack(side="left")

        for w in (self, self._content, self._icon_lbl, self._text_lbl, self._indicator):
            w.bind("<Button-1>", lambda _: self._on_click())
            w.bind("<Enter>", self._on_enter)
            w.bind("<Leave>", self._on_leave)

        if active:
            self.set_active(True)

    def set_label(self, label: str) -> None:
        self._label = label
        self._text_lbl.configure(text=label)

    def set_active(self, active: bool) -> None:
        self._active = active
        color = P["accent_dim"] if active else P["bg_1"]
        ind_color = P["accent"] if active else P["bg_1"]
        fg = P["accent_light"] if active else P["text_secondary"]

        for w in (self, self._content, self._icon_lbl, self._text_lbl):
            w.configure(bg=color)
        self._indicator.configure(bg=ind_color)
        self._text_lbl.configure(fg=fg)
        self._icon_lbl.configure(fg=fg if active else P["text_secondary"])

    def _on_enter(self, _e: tk.Event) -> None:
        if not self._active:
            color = P["bg_2"]
            for w in (self, self._content, self._icon_lbl, self._text_lbl):
                w.configure(bg=color)

    def _on_leave(self, _e: tk.Event) -> None:
        self.set_active(self._active)


# ──────────────────────────────────────────────
# App Shell
# ──────────────────────────────────────────────


class AppShell(tk.Frame):
    PAGES = ["download", "history", "settings"]

    def __init__(self, root: tk.Tk) -> None:
        apply_theme(settings.get("theme", "dark"))
        super().__init__(root, bg=P["bg_0"])
        self._root = root
        self.pack(fill="both", expand=True)
        self._current_page = "download"
        self._nav_items: dict[str, NavItem] = {}
        self._pages: dict[str, tk.Frame] = {}
        self._latest_release_info: AppReleaseInfo | None = None
        self._ytdlp_version_info: tuple[str, int] | None = None

        # Initialize language from settings
        set_language(settings.get("language", "en"))
        add_language_listener(self._retranslate)

        # Clipboard Monitor
        self._clipboard_monitor = ClipboardMonitor(root, self._on_clipboard_url_detected)
        if settings.get("clipboard_monitor", False):
            self._clipboard_monitor.start()

        # Browser Extension Companion API Server
        self._api_server: ApiServer | None = None
        if settings.get("api_server_enabled", True):
            port = int(settings.get("api_server_port", 48123))
            self._api_server = ApiServer(port=port, on_task_added=self._on_remote_task_added)
            self._api_server.start()

        # Global keyboard shortcuts
        root.bind("<Control-Return>", lambda _: self._trigger_download_shortcut())
        root.bind("<Control-v>", lambda _: self._on_paste_shortcut())
        root.bind("<Control-V>", lambda _: self._on_paste_shortcut())

        self._build_sidebar()
        self._build_content()
        self._navigate("download")

        # Startup auto-updater check
        if settings.get("auto_check_updates", True):
            self.after(3000, self._check_startup_update)
        self.after(500, self._check_startup_ytdlp_age)

    def destroy(self) -> None:
        if self._api_server:
            self._api_server.stop()
        self._clipboard_monitor.stop()
        remove_language_listener(self._retranslate)
        super().destroy()

    def _apply_theme(self) -> None:
        apply_theme(settings.get("theme", "dark"))
        for page in list(self._pages.values()):
            if page.winfo_exists():
                page.destroy()
        self._pages.clear()
        self._sidebar.destroy()
        self._content.destroy()
        self.configure(bg=P["bg_0"])
        self._nav_items.clear()
        self._build_sidebar()
        self._build_content()
        self._navigate(self._current_page)
        if self._latest_release_info:
            self._show_update_banner(self._latest_release_info)
        if self._ytdlp_version_info:
            self._show_ytdlp_age_warning(*self._ytdlp_version_info)

    def _build_sidebar(self) -> None:
        sidebar = tk.Frame(self, bg=P["bg_1"], width=SIDEBAR_WIDTH)
        self._sidebar = sidebar
        sidebar.pack(side="left", fill="y")
        sidebar.pack_propagate(False)

        # Logo
        logo_frame = tk.Frame(sidebar, bg=P["bg_1"], pady=SPACING["lg"])
        logo_frame.pack(fill="x")

        tk.Label(
            logo_frame,
            text="🦭",
            bg=P["bg_1"],
            font=("Segoe UI", 32),
        ).pack(side="left", padx=(SPACING["md"], 0))

        title_frame = tk.Frame(logo_frame, bg=P["bg_1"])
        title_frame.pack(side="left", padx=SPACING["sm"])

        self._logo_title = tk.Label(
            title_frame,
            text="Seal",
            bg=P["bg_1"],
            fg=P["text_primary"],
            font=FONTS["heading1"],
        )
        self._logo_title.pack(anchor="w")

        self._logo_sub = tk.Label(
            title_frame,
            text=t("app_subtitle"),
            bg=P["bg_1"],
            fg=P["accent"],
            font=FONTS["body_sm"],
        )
        self._logo_sub.pack(anchor="w")

        # Separator
        tk.Frame(sidebar, bg=P["divider"], height=1).pack(fill="x", padx=SPACING["md"])

        # Nav items
        nav_defs = [
            ("download", "⬇", t("nav_download")),
            ("history", "📋", t("nav_history")),
            ("settings", "⚙", t("nav_settings")),
        ]

        nav_container = tk.Frame(sidebar, bg=P["bg_1"])
        nav_container.pack(fill="x", pady=SPACING["sm"])

        for page_id, icon, label in nav_defs:
            item = NavItem(
                nav_container,
                icon=icon,
                label=label,
                on_click=lambda p=page_id: self._navigate(p),
                active=(page_id == self._current_page),
            )
            item.pack(fill="x", pady=1)
            self._nav_items[page_id] = item

        # Bottom: version
        bottom_frame = tk.Frame(sidebar, bg=P["bg_1"])
        bottom_frame.pack(side="bottom", fill="x", pady=SPACING["md"])
        tk.Frame(bottom_frame, bg=P["divider"], height=1).pack(
            fill="x", padx=SPACING["md"], pady=(0, SPACING["sm"])
        )
        self._version_lbl = tk.Label(
            bottom_frame,
            text=t("app_footer"),
            bg=P["bg_1"],
            fg=P["text_tertiary"],
            font=FONTS["caption"],
        )
        self._version_lbl.pack()

    def _build_content(self) -> None:
        self._content = tk.Frame(self, bg=P["bg_0"])
        self._content.pack(side="left", fill="both", expand=True)

        # Top update banner (hidden initially)
        self._update_banner = tk.Frame(
            self._content, bg=P["accent_dim"], padx=SPACING["md"], pady=SPACING["sm"]
        )
        self._update_banner_lbl = tk.Label(
            self._update_banner,
            text="",
            bg=P["accent_dim"],
            fg=P["accent_light"],
            font=FONTS["body"],
        )
        self._update_banner_lbl.pack(side="left")

        self._update_banner_btn = SealButton(
            self._update_banner,
            text="",
            variant="primary",
            command=self._on_update_banner_click,
            height=28,
        )
        self._update_banner_btn.pack(side="right")
        self._update_banner_dismiss = SealButton(
            self._update_banner,
            text="✕",
            variant="ghost",
            command=self._update_banner.pack_forget,
            height=28,
            width=28,
        )
        self._update_banner_dismiss.pack(side="right", padx=(0, SPACING["sm"]))

        self._ytdlp_banner = tk.Frame(
            self._content, bg=P["bg_2"], padx=SPACING["md"], pady=SPACING["sm"]
        )
        self._ytdlp_banner_lbl = tk.Label(
            self._ytdlp_banner,
            text="",
            bg=P["bg_2"],
            fg=P["warning"],
            font=FONTS["body"],
        )
        self._ytdlp_banner_lbl.pack(side="left", fill="x", expand=True)
        self._ytdlp_banner_btn = SealButton(
            self._ytdlp_banner,
            text=t("btn_open_settings"),
            variant="secondary",
            command=lambda: self._navigate("settings"),
            height=28,
        )
        self._ytdlp_banner_btn.pack(side="right")
        SealButton(
            self._ytdlp_banner,
            text="✕",
            variant="ghost",
            command=self._ytdlp_banner.pack_forget,
            height=28,
            width=28,
        ).pack(side="right", padx=(0, SPACING["sm"]))

    def _navigate(self, page_id: str) -> None:
        if page_id == self._current_page and page_id in self._pages:
            p = self._pages[page_id]
            if hasattr(p, "refresh"):
                p.refresh()
            return

        for pid, item in self._nav_items.items():
            item.set_active(pid == page_id)

        if self._current_page in self._pages:
            self._pages[self._current_page].pack_forget()

        self._current_page = page_id

        if page_id not in self._pages:
            page_cls = {
                "download": DownloadPage,
                "history": HistoryPage,
                "settings": SettingsPage,
            }[page_id]
            if page_id == "settings":
                page = page_cls(self._content, self._navigate, theme_callback=self._apply_theme)
            elif page_id == "history":
                page = page_cls(
                    self._content,
                    self._navigate,
                    redownload_callback=self._on_redownload_from_history,
                    retry_subtitles_callback=self._on_retry_subtitles_from_history,
                )
            else:
                page = page_cls(self._content, self._navigate)
            self._pages[page_id] = page

        self._pages[page_id].pack(fill="both", expand=True)

    def _on_clipboard_url_detected(self, url: str) -> None:
        if not settings.get("clipboard_monitor", False):
            return
        if messagebox.askyesno(
            t("clipboard_detected_title"),
            t("clipboard_detected_msg", url=url),
            parent=self._root,
        ):
            self._navigate("download")
            p = self._pages.get("download")
            if p and hasattr(p, "set_url"):
                p.set_url(url)

    def _on_remote_task_added(self, task_id: str) -> None:
        def _apply() -> None:
            self._navigate("download")
            try:
                self._root.deiconify()
                self._root.lift()
            except Exception:
                pass

        self._root.after(0, _apply)

    def _on_redownload_from_history(self, url: str) -> None:
        self._navigate("download")
        p = self._pages.get("download")
        if p and hasattr(p, "set_url"):
            p.set_url(url)

    def _on_retry_subtitles_from_history(self, entry: dict) -> None:
        url = entry.get("url")
        if not isinstance(url, str) or not url:
            return
        self._navigate("download")
        prefs = DownloadPreferences(
            extract_audio=entry.get("download_mode") == "audio",
            subtitles_only=entry.get("download_mode") == "subtitles",
            download_mode=entry.get("download_mode", "video"),
            embed_subtitles=bool(entry.get("embed_subtitles", False)),
            subtitle_source=entry.get("subtitle_source", settings.get("subtitle_source", "both")),
            subtitle_languages=entry.get(
                "subtitle_languages", settings.get("subtitle_languages", "en")
            ),
            output_dir=entry.get("subtitle_output_dir") or settings.get("output_dir"),
            output_template=entry.get("subtitle_output_template")
            or settings.get("output_template"),
            playlist_subdir=bool(
                entry.get("subtitle_playlist_subdir", settings.get("playlist_subdir", True))
            ),
            proxy=settings.get("proxy", ""),
            cookies_file=settings.get("cookies_file", ""),
        )
        downloader.queue_subtitle_retry(
            url,
            prefs,
            str(entry.get("title") or url),
            str(entry.get("output") or ""),
        )

    def _trigger_download_shortcut(self) -> None:
        if self._current_page == "download":
            p = self._pages.get("download")
            if p and hasattr(p, "_download_now"):
                p._download_now()

    def _on_paste_shortcut(self) -> None:
        focused = self._root.focus_get()
        if not isinstance(focused, (tk.Entry, tk.Text)):
            try:
                txt = self._root.clipboard_get().strip()
                if txt.startswith("http"):
                    self._navigate("download")
                    p = self._pages.get("download")
                    if p and hasattr(p, "set_url"):
                        p.set_url(txt)
            except Exception:  # noqa: BLE001
                pass

    def _check_startup_update(self) -> None:
        def on_result(info: AppReleaseInfo | None, error: str | None) -> None:
            if info and not error:
                self.after(0, lambda: self._show_update_banner(info))

        check_app_update(on_result)

    def _check_startup_ytdlp_age(self) -> None:
        def check() -> None:
            version = get_ytdlp_version()
            age_days = ytdlp_version_age_days(version)
            if age_days is not None and age_days > 30:
                try:
                    self.after(
                        0,
                        lambda: self._show_ytdlp_age_warning(version, age_days),
                    )
                except tk.TclError:
                    return

        threading.Thread(target=check, daemon=True, name="seal-ytdlp-age").start()

    def _show_ytdlp_age_warning(self, version: str, age_days: int) -> None:
        self._ytdlp_version_info = (version, age_days)
        self._ytdlp_banner_lbl.configure(
            text=t("ytdlp_stale_banner", version=version, days=age_days)
        )
        pack_kwargs: dict = {"fill": "x", "side": "top"}
        current_page_widget = self._pages.get(self._current_page)
        if (
            current_page_widget
            and current_page_widget.winfo_exists()
            and current_page_widget.winfo_manager() == "pack"
        ):
            pack_kwargs["before"] = current_page_widget
        self._ytdlp_banner.pack(**pack_kwargs)

    def _show_update_banner(self, info: AppReleaseInfo) -> None:
        self._latest_release_info = info
        self._update_banner_lbl.configure(
            text=f"🚀  {t('update_available_msg', version=info.version, current=CURRENT_VERSION)}"
        )
        self._update_banner_btn.configure_text(t("btn_download_update"))
        pack_kwargs: dict = {"fill": "x", "side": "top"}
        current_page_widget = self._pages.get(self._current_page)
        if (
            current_page_widget
            and current_page_widget.winfo_exists()
            and current_page_widget.winfo_manager() == "pack"
        ):
            pack_kwargs["before"] = current_page_widget
        self._update_banner.pack(**pack_kwargs)

    def _on_update_banner_click(self) -> None:
        info = self._latest_release_info
        if not info:
            return

        self._navigate("settings")
        settings_page = self._pages.get("settings")
        if isinstance(settings_page, SettingsPage):
            settings_page._show_update_dialog(info, download_immediately=True)

    def _retranslate(self) -> None:
        """Update navigation text when language switches."""
        self._logo_sub.configure(text=t("app_subtitle"))
        self._version_lbl.configure(text=t("app_footer"))
        self._ytdlp_banner_btn.configure_text(t("btn_open_settings"))
        if self._ytdlp_version_info:
            self._ytdlp_banner_lbl.configure(
                text=t(
                    "ytdlp_stale_banner",
                    version=self._ytdlp_version_info[0],
                    days=self._ytdlp_version_info[1],
                )
            )
        if "download" in self._nav_items:
            self._nav_items["download"].set_label(t("nav_download"))
        if "history" in self._nav_items:
            self._nav_items["history"].set_label(t("nav_history"))
        if "settings" in self._nav_items:
            self._nav_items["settings"].set_label(t("nav_settings"))
