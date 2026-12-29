"""
YouTube History Dialog ("Xem YTB") module for FB Video Watcher.

Provides a lightweight, Fluent-styled modal that fetches the user's recent
YouTube watch history directly from YouTube InnerTube (FEhistory) using
cookies.txt (read-only), automatically excluding 100% of YouTube Shorts.

Allows 1-click playback/resumption or multi-select queue addition without
ever opening a web browser.
"""

from __future__ import annotations

from pathlib import Path
import queue
import sys
import threading
import tkinter as tk
from tkinter import ttk, messagebox
from typing import Any, Callable, List, Optional
import webbrowser

from main.platform_utils import apply_window_icon, set_windows_dark_titlebar
from main.theme import ThemeManager
from main.timestamp import format_timestamp
from main.youtube_sync import (
    YouTubeHistoryItem,
    YouTubeHistoryResult,
    build_youtube_timestamp_url,
)


def _format_progress_label(item: YouTubeHistoryItem) -> str:
    """Format a concise human-readable progress string for a YouTubeHistoryItem."""
    if item.is_completed:
        return "✓ Đã xem xong"
    if item.is_exact_resume and item.resume_sec is not None and item.resume_sec >= 5.0:
        ts = format_timestamp(int(item.resume_sec * 1000))
        if item.percent_watched is not None and 0 < item.percent_watched < 100:
            return f"⏸ {ts} ({item.percent_watched}%)"
        return f"⏸ {ts}"
    if item.resume_sec is not None and item.resume_sec >= 5.0:
        ts = format_timestamp(int(item.resume_sec * 1000))
        if item.percent_watched is not None:
            return f"⏸ ~{ts} ({item.percent_watched}%)"
        return f"⏸ ~{ts}"
    if item.percent_watched is not None and item.percent_watched > 0:
        return f"▶ Mới mở ({item.percent_watched}%)"
    return "▶ Mới mở"


def _open_youtube_cookie_guide(parent: tk.Misc) -> None:
    """Open the bundled youtube_sync_guide.html help page in the default browser."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        doc_path = Path(sys._MEIPASS) / "main" / "docs" / "youtube_sync_guide.html"
    else:
        doc_path = Path(__file__).resolve().parent / "docs" / "youtube_sync_guide.html"
    if not doc_path.is_file():
        messagebox.showinfo(
            "Hướng dẫn Cookie YouTube",
            "Không tìm thấy file hướng dẫn youtube_sync_guide.html trong thư mục ứng dụng.",
            parent=parent,
        )
        return
    try:
        webbrowser.open(doc_path.as_uri())
    except Exception as exc:
        messagebox.showwarning(
            "Hướng dẫn Cookie YouTube",
            f"Không thể mở trình duyệt cho trang hướng dẫn: {exc}",
            parent=parent,
        )


class YouTubeHistoryDialog:
    """Modal window to browse and play/queue recent non-Shorts YouTube history."""

    def __init__(
        self,
        parent: tk.Tk,
        theme_mgr: ThemeManager,
        fetch_history_fn: Callable[[], YouTubeHistoryResult],
        on_play_item: Callable[[YouTubeHistoryItem, bool], None],
        on_add_to_queue: Optional[Callable[[List[YouTubeHistoryItem]], None]] = None,
        on_open_settings: Optional[Callable[[], None]] = None,
        executor: Optional[Any] = None,
    ):
        self.parent = parent
        self.theme = theme_mgr
        self.fetch_history_fn = fetch_history_fn
        self.on_play_item = on_play_item
        self.on_add_to_queue = on_add_to_queue
        self.on_open_settings = on_open_settings
        self.executor = executor

        self._closed: bool = False
        self._load_seq: int = 0
        self._is_loading: bool = False
        self._has_loaded_ok: bool = False
        self._all_items: List[YouTubeHistoryItem] = []
        self._filtered_items: List[YouTubeHistoryItem] = []
        self._skipped_shorts: int = 0
        self._result_queue: queue.SimpleQueue = queue.SimpleQueue()
        self._poll_timer_id: Optional[str] = None

        self.top = tk.Toplevel(parent)
        apply_window_icon(self.top)
        try:
            self._parent_withdrawn = parent.winfo_toplevel().state() == "withdrawn"
        except Exception:
            self._parent_withdrawn = False
        if self._parent_withdrawn:
            self.top.withdraw()

        self.top.title("📺 Xem YTB — Video YouTube gần đây (Bỏ qua Shorts)")
        self.top.minsize(680, 420)
        self.top.transient(parent)

        # Center dialog over parent
        parent.update_idletasks()
        pw, ph = parent.winfo_width(), parent.winfo_height()
        px, py = parent.winfo_rootx(), parent.winfo_rooty()
        w, h = 840, 520
        x = px + max(0, (pw - w) // 2)
        y = py + max(0, (ph - h) // 2)
        self.top.geometry(f"{w}x{h}+{x}+{y}")

        try:
            if parent.attributes("-topmost"):
                self.top.attributes("-topmost", True)
        except Exception:
            pass

        is_dark = getattr(self.theme, "current_theme", "dark") == "dark"
        try:
            set_windows_dark_titlebar(self.top, dark=is_dark)
            if hasattr(self.theme, "apply_window_chrome"):
                self.theme.apply_window_chrome(self.top, alpha=0.93, backdrop="acrylic")
        except Exception:
            pass

        self._build_ui()

        if not self._parent_withdrawn:
            self.top.lift()
            self.top.focus_force()

        self.top.protocol("WM_DELETE_WINDOW", self._on_close)
        self.top.bind("<Escape>", lambda _e: self._on_close())
        self.top.bind("<F5>", lambda _e: self.refresh())
        self.top.bind("<Return>", lambda _e: self._on_play_selected(from_start=False))

        self.refresh()

    def _build_ui(self) -> None:
        main_frame = ttk.Frame(self.top, padding=(12, 10))
        main_frame.pack(fill=tk.BOTH, expand=True)

        # 1. Top Search & Refresh Bar
        top_bar = ttk.Frame(main_frame)
        top_bar.pack(fill=tk.X, pady=(0, 8))

        ttk.Label(top_bar, text="🔍 Tìm kiếm:").pack(side=tk.LEFT, padx=(0, 6))

        self.search_var = tk.StringVar()
        self.search_var.trace_add("write", lambda *_: self._apply_filter())
        self.search_entry = ttk.Entry(top_bar, textvariable=self.search_var, font=("Segoe UI", 9))
        self.search_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        self.search_entry.focus_set()

        self.btn_refresh = ttk.Button(
            top_bar,
            text="🔄 Làm mới",
            command=self.refresh,
        )
        self.btn_refresh.pack(side=tk.LEFT, padx=(0, 8))

        self.lbl_count = ttk.Label(top_bar, text="Đang tải...", font=("Segoe UI", 9))
        self.lbl_count.pack(side=tk.RIGHT)

        # 2. Content container (switches between Treeview and Empty/Loading/Error state)
        self.content_holder = ttk.Frame(main_frame)
        self.content_holder.pack(fill=tk.BOTH, expand=True, pady=(0, 10))

        # 2a. Treeview panel
        self.tree_frame = ttk.Frame(self.content_holder)
        columns = ("title", "channel", "progress", "duration", "watched_group")
        self.tree = ttk.Treeview(
            self.tree_frame,
            columns=columns,
            show="headings",
            selectmode="extended",
        )
        self.tree.heading("title", text="Tiêu đề video", anchor="w")
        self.tree.heading("channel", text="Kênh", anchor="w")
        self.tree.heading("progress", text="Tiến độ xem", anchor="center")
        self.tree.heading("duration", text="Thời lượng", anchor="center")
        self.tree.heading("watched_group", text="Thời gian", anchor="center")

        self.tree.column("title", width=360, minwidth=180, anchor="w")
        self.tree.column("channel", width=150, minwidth=90, anchor="w")
        self.tree.column("progress", width=130, minwidth=95, anchor="center", stretch=False)
        self.tree.column("duration", width=75, minwidth=60, anchor="center", stretch=False)
        self.tree.column("watched_group", width=90, minwidth=70, anchor="center", stretch=False)

        scrollbar = ttk.Scrollbar(self.tree_frame, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        self.tree.bind("<Double-Button-1>", lambda _e: self._on_play_selected(from_start=False))
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self._update_action_buttons())

        # Right-click context menu
        self._ctx_menu = tk.Menu(self.top, tearoff=False)
        self._ctx_menu.add_command(
            label="▶ Xem tiếp ngay",
            command=lambda: self._on_play_selected(from_start=False),
        )
        self._ctx_menu.add_command(
            label="⏮ Phát lại từ đầu (0:00)",
            command=lambda: self._on_play_selected(from_start=True),
        )
        if self.on_add_to_queue:
            self._ctx_menu.add_command(
                label="➕ Thêm vào hàng đợi",
                command=self._on_add_selected_to_queue,
            )
        self._ctx_menu.add_separator()
        self._ctx_menu.add_command(
            label="📋 Sao chép liên kết (URL)",
            command=self._on_copy_selected_url,
        )

        def _on_right_click(event):
            row_id = self.tree.identify_row(event.y)
            if row_id:
                if row_id not in self.tree.selection():
                    self.tree.selection_set(row_id)
                self._ctx_menu.post(event.x_root, event.y_root)

        self.tree.bind("<Button-3>", _on_right_click)

        # 2b. State / Empty / Error panel
        self.state_frame = ttk.Frame(self.content_holder, padding=(24, 32))
        self.lbl_state_title = ttk.Label(
            self.state_frame,
            text="⏳ Đang tải lịch sử xem YouTube...",
            font=("Segoe UI", 11, "bold"),
            wraplength=640,
            justify="center",
        )
        self.lbl_state_title.pack(pady=(24, 8))

        self.lbl_state_detail = ttk.Label(
            self.state_frame,
            text="Đang đọc trực tiếp danh sách video gần đây và tự động bỏ qua YouTube Shorts.",
            font=("Segoe UI", 9),
            wraplength=640,
            justify="center",
        )
        self.lbl_state_detail.pack(pady=(0, 14))

        self.state_btn_bar = ttk.Frame(self.state_frame)
        self.state_btn_bar.pack()

        self.btn_open_settings = ttk.Button(
            self.state_btn_bar,
            text="⚙ Mở Cài đặt (Chọn cookies.txt)",
            style="Accent.TButton",
            command=self._on_open_settings_clicked,
        )
        self.btn_open_guide = ttk.Button(
            self.state_btn_bar,
            text="❓ Hướng dẫn xuất Cookie",
            command=lambda: _open_youtube_cookie_guide(self.top),
        )
        self.btn_retry = ttk.Button(
            self.state_btn_bar,
            text="🔄 Thử lại",
            command=self.refresh,
        )

        # 3. Bottom Action Bar
        btn_bar = ttk.Frame(main_frame)
        btn_bar.pack(fill=tk.X)

        self.btn_play = ttk.Button(
            btn_bar,
            text="▶ Xem ngay",
            style="Accent.TButton",
            command=lambda: self._on_play_selected(from_start=False),
            state="disabled",
        )
        self.btn_play.pack(side=tk.LEFT, padx=(0, 6))

        self.btn_play_start = ttk.Button(
            btn_bar,
            text="⏮ Từ đầu",
            command=lambda: self._on_play_selected(from_start=True),
            state="disabled",
        )
        self.btn_play_start.pack(side=tk.LEFT, padx=(0, 6))

        if self.on_add_to_queue:
            self.btn_add_queue = ttk.Button(
                btn_bar,
                text="➕ Thêm vào hàng đợi",
                command=self._on_add_selected_to_queue,
                state="disabled",
            )
            self.btn_add_queue.pack(side=tk.LEFT, padx=(0, 6))

        self.btn_copy = ttk.Button(
            btn_bar,
            text="📋 Sao chép URL",
            command=self._on_copy_selected_url,
            state="disabled",
        )
        self.btn_copy.pack(side=tk.LEFT, padx=(0, 6))

        self.lbl_feedback = ttk.Label(btn_bar, text="", font=("Segoe UI", 9, "italic"))
        self.lbl_feedback.pack(side=tk.LEFT, padx=(8, 0))

        self.btn_close = ttk.Button(
            btn_bar,
            text="Đóng",
            command=self._on_close,
        )
        self.btn_close.pack(side=tk.RIGHT)

        self._show_state_panel(
            title="⏳ Đang tải lịch sử xem YouTube...",
            detail="Đang đọc trực tiếp danh sách video gần đây và tự động bỏ qua YouTube Shorts.",
            show_settings=False,
            show_guide=False,
            show_retry=False,
        )

    def _cancel_poll_timer(self) -> None:
        if self._poll_timer_id is not None:
            try:
                self.top.after_cancel(self._poll_timer_id)
            except Exception:
                pass
            self._poll_timer_id = None

    def _start_polling_results(self) -> None:
        if self._closed or self._poll_timer_id is not None:
            return
        try:
            self._poll_timer_id = self.top.after(20, self._poll_result_queue)
        except Exception:
            self._poll_timer_id = None

    def _poll_result_queue(self) -> None:
        self._poll_timer_id = None
        if self._closed:
            return
        try:
            if not self.top.winfo_exists():
                return
        except Exception:
            return

        done = False
        while True:
            try:
                seq, result = self._result_queue.get_nowait()
            except queue.Empty:
                break
            if seq != self._load_seq:
                continue
            self._on_fetch_completed(seq, result)
            done = True

        if not done and not self._closed:
            self._start_polling_results()

    def _on_close(self) -> None:
        """Safely invalidate pending background loads, release grab, and destroy window."""
        self._closed = True
        self._load_seq += 1
        self._cancel_poll_timer()
        try:
            self.top.grab_release()
        except Exception:
            pass
        try:
            self.top.destroy()
        except Exception:
            pass

    def _show_state_panel(
        self,
        title: str,
        detail: str,
        show_settings: bool = False,
        show_guide: bool = False,
        show_retry: bool = False,
    ) -> None:
        self.tree_frame.pack_forget()
        self.lbl_state_title.config(text=title)
        self.lbl_state_detail.config(text=detail)
        for btn in (self.btn_open_settings, self.btn_open_guide, self.btn_retry):
            btn.pack_forget()
        if show_settings and self.on_open_settings:
            self.btn_open_settings.pack(side=tk.LEFT, padx=4)
        if show_guide:
            self.btn_open_guide.pack(side=tk.LEFT, padx=4)
        if show_retry:
            self.btn_retry.pack(side=tk.LEFT, padx=4)
        self.state_frame.pack(fill=tk.BOTH, expand=True)
        self._update_action_buttons()

    def _show_tree_panel(self) -> None:
        self.state_frame.pack_forget()
        self.tree_frame.pack(fill=tk.BOTH, expand=True)

    def refresh(self) -> None:
        """Fetch fresh YouTube watch history on a background worker thread."""
        if self._closed or self._is_loading:
            return
        self._is_loading = True
        self._has_loaded_ok = False
        self._load_seq += 1
        seq = self._load_seq
        self.btn_refresh.config(state="disabled")
        self.lbl_count.config(text="Đang tải...")
        self.lbl_feedback.config(text="")
        self._show_state_panel(
            title="⏳ Đang tải lịch sử xem YouTube...",
            detail="Đang đọc trực tiếp danh sách video gần đây và tự động bỏ qua YouTube Shorts.",
            show_settings=False,
            show_guide=False,
            show_retry=False,
        )

        def _worker() -> None:
            try:
                result = self.fetch_history_fn()
            except Exception as exc:
                result = YouTubeHistoryResult(
                    status="network_error",
                    summary="Không thể tải lịch sử YouTube",
                    detail=str(exc),
                )
            if self._closed:
                return
            self._result_queue.put((seq, result))

        self._start_polling_results()
        if self.executor is not None:
            try:
                self.executor.submit(_worker)
                return
            except Exception:
                pass
        threading.Thread(target=_worker, name="yt-history-browser", daemon=True).start()

    def _on_fetch_completed(self, seq: int, result: YouTubeHistoryResult) -> None:
        if self._closed or seq != self._load_seq:
            return
        try:
            if not self.top.winfo_exists():
                return
        except Exception:
            return

        self._is_loading = False
        self.btn_refresh.config(state="normal")
        self._skipped_shorts = int(getattr(result, "skipped_shorts_count", 0) or 0)

        if result.status != "ok":
            self._has_loaded_ok = False
            self._all_items = []
            self._filtered_items = []
            self.lbl_count.config(text="0 video")
            is_auth_issue = result.status in ("no_cookie", "auth_failed", "auth_rotated")
            self._show_state_panel(
                title=f"⚠ {result.summary or 'Không thể tải lịch sử YouTube'}",
                detail=result.detail or "Vui lòng kiểm tra kết nối mạng hoặc file cookies.txt.",
                show_settings=is_auth_issue,
                show_guide=is_auth_issue,
                show_retry=result.status != "privacy_blocked",
            )
            return

        self._all_items = list(result.items or ())
        if not self._all_items:
            self._has_loaded_ok = False
            self._filtered_items = []
            self.lbl_count.config(text="0 video")
            extra = (
                f"\n(Đã bỏ qua {self._skipped_shorts} YouTube Shorts.)"
                if self._skipped_shorts > 0
                else ""
            )
            self._show_state_panel(
                title="📭 Không có video YouTube nào trong lịch sử gần đây",
                detail=(
                    "Lịch sử xem trên tài khoản này đang trống hoặc chỉ gồm YouTube Shorts."
                    + extra
                ),
                show_settings=False,
                show_guide=False,
                show_retry=True,
            )
            return

        self._has_loaded_ok = True
        self._show_tree_panel()
        self._apply_filter()

    def _apply_filter(self) -> None:
        if not self._has_loaded_ok:
            return
        query = self.search_var.get().strip().lower()
        if not query:
            self._filtered_items = list(self._all_items)
        else:
            self._filtered_items = [
                it
                for it in self._all_items
                if (
                    query in it.title.lower()
                    or query in it.channel.lower()
                    or query in it.watched_group.lower()
                )
            ]
        self._populate_tree()

    def _populate_tree(self) -> None:
        for row in self.tree.get_children():
            self.tree.delete(row)

        for idx, item in enumerate(self._filtered_items):
            dur_str = (
                format_timestamp(int(item.duration_sec * 1000))
                if (item.duration_sec is not None and item.duration_sec > 0)
                else "--:--"
            )
            progress_str = _format_progress_label(item)
            self.tree.insert(
                "",
                tk.END,
                iid=str(idx),
                values=(
                    item.title,
                    item.channel or "—",
                    progress_str,
                    dur_str,
                    item.watched_group or "",
                ),
            )

        count = len(self._filtered_items)
        count_text = f"{count} video"
        if self._skipped_shorts > 0:
            count_text += f" (đã ẩn {self._skipped_shorts} Shorts)"
        self.lbl_count.config(text=count_text)
        self._update_action_buttons()

    def _get_selected_items(self) -> List[YouTubeHistoryItem]:
        sel = self.tree.selection()
        selected: List[YouTubeHistoryItem] = []
        for iid in sel:
            try:
                idx = int(iid)
                if 0 <= idx < len(self._filtered_items):
                    selected.append(self._filtered_items[idx])
            except (TypeError, ValueError):
                continue
        return selected

    def _update_action_buttons(self) -> None:
        selected = self._get_selected_items()
        state = "normal" if selected else "disabled"
        self.btn_play.config(state=state)
        self.btn_play_start.config(state=state)
        self.btn_copy.config(state=state)
        if hasattr(self, "btn_add_queue"):
            if len(selected) > 1:
                self.btn_add_queue.config(
                    state="normal",
                    text=f"➕ Thêm {len(selected)} video vào hàng đợi",
                )
            else:
                self.btn_add_queue.config(
                    state=state,
                    text="➕ Thêm vào hàng đợi",
                )

    def _on_play_selected(self, from_start: bool = False) -> None:
        selected = self._get_selected_items()
        if not selected:
            return
        chosen = selected[0]
        self._on_close()
        if self.on_play_item:
            self.on_play_item(chosen, from_start)

    def _on_add_selected_to_queue(self) -> None:
        selected = self._get_selected_items()
        if not selected or not self.on_add_to_queue:
            return
        self.on_add_to_queue(selected)
        self.lbl_feedback.config(text=f"✓ Đã thêm {len(selected)} video vào hàng đợi")

    def _on_copy_selected_url(self) -> None:
        selected = self._get_selected_items()
        if not selected:
            return
        urls: List[str] = []
        for it in selected:
            if it.resume_sec is not None and it.resume_sec >= 5.0 and not it.is_completed:
                ts_url = build_youtube_timestamp_url(
                    it.url,
                    int(it.resume_sec * 1000),
                    video_id=it.video_id,
                )
                urls.append(ts_url or it.url)
            else:
                urls.append(it.url)
        try:
            self.top.clipboard_clear()
            self.top.clipboard_append("\n".join(urls))
            self.lbl_feedback.config(text=f"📋 Đã sao chép {len(urls)} liên kết")
        except Exception:
            pass

    def _on_open_settings_clicked(self) -> None:
        cb = self.on_open_settings
        self._on_close()
        if cb:
            cb()
