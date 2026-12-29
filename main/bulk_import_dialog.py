"""Bulk Import Dialog for extracting video URLs, playlists, and context from raw text.

Allows users to paste Facebook posts, forum threads, multi-episode lists, or
YouTube playlist URLs (e.g. https://www.youtube.com/playlist?list=...),
automatically preview all extracted video links in sequential order, optionally
trim/select specific items, and batch-import them into the playback queue.
"""

import queue
import threading
import tkinter as tk
from tkinter import ttk, messagebox
from typing import Any, Callable, List, Optional, Set

from main.constants import MAX_QUEUE_ITEMS
from main.platform_utils import set_windows_dark_titlebar, apply_window_icon
from main.text_parser import ParsedVideoItem, SmartTextParser
from main.theme import ThemeManager
from main.timestamp import format_timestamp


class BulkImportDialog:
    """Modal dialog for parsing arbitrary text and expanding playlist URLs into queue items."""

    def __init__(
        self,
        parent: tk.Tk,
        theme_mgr: ThemeManager,
        on_import_to_queue: Callable[[List[ParsedVideoItem]], None],
        on_replace_and_play: Optional[Callable[[List[ParsedVideoItem]], None]] = None,
        initial_text: str = "",
        resolve_collection_fn: Optional[Callable[[str], Any]] = None,
        executor: Optional[Any] = None,
    ):
        self.parent = parent
        self.theme = theme_mgr
        self.on_import_to_queue = on_import_to_queue
        self.on_replace_and_play = on_replace_and_play
        self.resolve_collection_fn = resolve_collection_fn
        self.executor = executor
        self.parsed_items: List[ParsedVideoItem] = []

        self._is_closed: bool = False
        self._analysis_seq: int = 0
        self._cancel_event: threading.Event = threading.Event()
        self._watch_playlist_urls: List[str] = []
        self._worker_queue: queue.SimpleQueue = queue.SimpleQueue()
        self._poll_timer_id: Optional[str] = None

        self.top = tk.Toplevel(parent)
        apply_window_icon(self.top)
        try:
            self._parent_withdrawn = parent.winfo_toplevel().state() == "withdrawn"
        except Exception:
            self._parent_withdrawn = False
        if self._parent_withdrawn:
            self.top.withdraw()

        self.top.title("📋 Nhập danh sách video / Playlist")
        self.top.minsize(720, 540)
        self.top.transient(parent)

        # Center over parent
        parent.update_idletasks()
        pw, ph = parent.winfo_width(), parent.winfo_height()
        px, py = parent.winfo_rootx(), parent.winfo_rooty()
        w, h = 820, 580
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
            set_windows_dark_titlebar(self.top, is_dark)
            if hasattr(self.theme, "apply_window_chrome"):
                self.theme.apply_window_chrome(self.top, alpha=0.93, backdrop="acrylic")
        except Exception:
            pass

        self._build_ui()

        if initial_text:
            self.text_input.insert("1.0", initial_text)
            self._analyze_text()

        self.top.protocol("WM_DELETE_WINDOW", self._on_close)
        self.top.bind("<Escape>", lambda _e: self._on_close())
        self.top.grab_set()
        self.text_input.focus_set()

    def _build_ui(self) -> None:
        palette = getattr(self.theme, "PALETTES", {}).get(
            getattr(self.theme, "current_theme", "dark"),
            {
                "bg": "#202020",
                "fg": "#f0f0f0",
                "surface": "#2c2c2c",
                "entry_bg": "#2d2d2d",
                "entry_fg": "#ffffff",
                "accent": "#4cc2ff",
            },
        )
        bg = palette.get("bg", "#202020")
        entry_bg = palette.get("entry_bg", "#2d2d2d")
        entry_fg = palette.get("entry_fg", "#ffffff")
        accent = palette.get("accent", "#4cc2ff")
        self.top.configure(bg=bg)

        main_frame = ttk.Frame(self.top, padding=12)
        main_frame.pack(fill=tk.BOTH, expand=True)

        # 1. Header instruction
        header_lbl = ttk.Label(
            main_frame,
            text="Dán URL Playlist YouTube, bài đăng Facebook, hoặc danh sách liên kết video vào đây:",
            font=("Segoe UI", 10, "bold"),
        )
        header_lbl.pack(anchor="w", pady=(0, 6))

        # 2. Input Text Frame with Scrollbar
        input_frame = ttk.Frame(main_frame)
        input_frame.pack(fill=tk.BOTH, expand=False, pady=(0, 8))

        text_scroll = ttk.Scrollbar(input_frame, orient=tk.VERTICAL)
        self.text_input = tk.Text(
            input_frame,
            height=5,
            wrap=tk.WORD,
            bg=entry_bg,
            fg=entry_fg,
            insertbackground=entry_fg,
            relief="flat",
            highlightthickness=1,
            highlightcolor=accent,
            font=("Segoe UI", 9),
            yscrollcommand=text_scroll.set,
        )
        text_scroll.config(command=self.text_input.yview)
        self.text_input.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        text_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        # 3. Control toolbar above results
        tool_frame = ttk.Frame(main_frame)
        tool_frame.pack(fill=tk.X, pady=(0, 6))

        self.btn_analyze = ttk.Button(
            tool_frame,
            text="🔍 Phân tích liên kết",
            command=self._analyze_text,
        )
        self.btn_analyze.pack(side=tk.LEFT, padx=(0, 6))

        self.btn_cancel_analysis = ttk.Button(
            tool_frame,
            text="⏹ Hủy",
            command=self._cancel_analysis,
        )
        # Packed dynamically only while async playlist expansion is running

        self.btn_paste = ttk.Button(
            tool_frame,
            text="📋 Dán từ Clipboard",
            command=self._paste_clipboard,
        )
        self.btn_paste.pack(side=tk.LEFT, padx=(0, 6))

        self.btn_clear = ttk.Button(
            tool_frame,
            text="🧹 Xóa văn bản",
            command=self._clear_text,
        )
        self.btn_clear.pack(side=tk.LEFT, padx=(0, 6))

        self.btn_expand_watch_pl = ttk.Button(
            tool_frame,
            text="📂 Bung cả Playlist",
            command=self._expand_detected_watch_playlists,
        )
        # Shown only when mixed pasted links contain watch?v=...&list=PL...

        self.skip_shorts_var = tk.BooleanVar(value=False)
        self.chk_skip_shorts = ttk.Checkbutton(
            tool_frame,
            text="Bỏ qua Shorts",
            variable=self.skip_shorts_var,
        )
        self.chk_skip_shorts.pack(side=tk.RIGHT, padx=(6, 0))

        # Status row
        status_frame = ttk.Frame(main_frame)
        status_frame.pack(fill=tk.X, pady=(0, 6))
        self.lbl_status = ttk.Label(
            status_frame,
            text="Chưa phân tích",
            font=("Segoe UI", 9, "italic"),
        )
        self.lbl_status.pack(side=tk.LEFT)

        # 4. Preview Treeview
        tree_frame = ttk.Frame(main_frame)
        tree_frame.pack(fill=tk.BOTH, expand=True, pady=(0, 8))

        columns = ("stt", "desc", "duration", "source", "url")
        self.tree = ttk.Treeview(
            tree_frame,
            columns=columns,
            show="headings",
            selectmode="extended",
        )
        self.tree.heading("stt", text="#", anchor="center")
        self.tree.heading("desc", text="Tiêu đề / Ngữ cảnh", anchor="w")
        self.tree.heading("duration", text="Thời lượng", anchor="center")
        self.tree.heading("source", text="Nguồn", anchor="center")
        self.tree.heading("url", text="URL Video", anchor="w")

        self.tree.column("stt", width=42, minwidth=35, anchor="center", stretch=False)
        self.tree.column("desc", width=250, minwidth=120, anchor="w")
        self.tree.column("duration", width=75, minwidth=60, anchor="center", stretch=False)
        self.tree.column("source", width=80, minwidth=65, anchor="center", stretch=False)
        self.tree.column("url", width=320, minwidth=180, anchor="w")

        tree_scroll_y = ttk.Scrollbar(tree_frame, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=tree_scroll_y.set)

        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        tree_scroll_y.pack(side=tk.RIGHT, fill=tk.Y)

        self.tree.bind("<<TreeviewSelect>>", lambda _e: self._update_selection_buttons())
        self.tree.bind("<Delete>", lambda _e: self._remove_selected_items())

        # Right-click context menu for removing or selectively adding items
        self._ctx_menu = tk.Menu(self.top, tearoff=False)
        self._ctx_menu.add_command(
            label="➕ Thêm các mục đã chọn vào hàng đợi",
            command=self._import_selected_to_queue,
        )
        self._ctx_menu.add_command(
            label="📋 Sao chép URL đã chọn",
            command=self._copy_selected_urls,
        )
        self._ctx_menu.add_separator()
        self._ctx_menu.add_command(
            label="🗑 Bỏ mục đã chọn khỏi danh sách (Delete)",
            command=self._remove_selected_items,
        )

        def _on_tree_right_click(event):
            row_id = self.tree.identify_row(event.y)
            if row_id:
                if row_id not in self.tree.selection():
                    self.tree.selection_set(row_id)
                self._ctx_menu.post(event.x_root, event.y_root)

        self.tree.bind("<Button-3>", _on_tree_right_click)

        # 5. Bottom action bar
        btn_bar = ttk.Frame(main_frame)
        btn_bar.pack(fill=tk.X, pady=(6, 0))

        self.btn_add_queue = ttk.Button(
            btn_bar,
            text="[+] Thêm vào hàng đợi",
            style="Accent.TButton",
            command=self._import_to_queue,
            state="disabled",
        )
        self.btn_add_queue.pack(side=tk.LEFT, padx=(0, 6))

        self.btn_add_selected = ttk.Button(
            btn_bar,
            text="[+] Thêm mục đã chọn",
            command=self._import_selected_to_queue,
            state="disabled",
        )
        self.btn_add_selected.pack(side=tk.LEFT, padx=(0, 6))

        if self.on_replace_and_play:
            self.btn_play_now = ttk.Button(
                btn_bar,
                text="[▶] Thay thế & Phát ngay",
                command=self._replace_and_play,
                state="disabled",
            )
            self.btn_play_now.pack(side=tk.LEFT, padx=(0, 6))

        btn_close = ttk.Button(
            btn_bar,
            text="Đóng",
            command=self._on_close,
        )
        btn_close.pack(side=tk.RIGHT)

    def _cancel_poll_timer(self) -> None:
        if self._poll_timer_id is not None:
            try:
                self.top.after_cancel(self._poll_timer_id)
            except Exception:
                pass
            self._poll_timer_id = None

    def _start_polling_worker(self) -> None:
        if self._is_closed or self._poll_timer_id is not None:
            return
        try:
            self._poll_timer_id = self.top.after(20, self._poll_worker_queue)
        except Exception:
            self._poll_timer_id = None

    def _poll_worker_queue(self) -> None:
        self._poll_timer_id = None
        if self._is_closed:
            return
        try:
            if not self.top.winfo_exists():
                return
        except Exception:
            return

        finished = False
        while True:
            try:
                seq, kind, payload = self._worker_queue.get_nowait()
            except queue.Empty:
                break
            if seq != self._analysis_seq:
                continue
            if kind == "status":
                self._apply_status_if_current(seq, payload)
            elif kind == "done":
                items, warning_note = payload
                self._on_analysis_complete(seq, items, warning_note)
                finished = True

        if not finished and not self._is_closed:
            self._start_polling_worker()

    def _on_close(self) -> None:
        """Safely cancel in-flight analysis, release grab, and destroy BulkImportDialog."""
        self._is_closed = True
        self._analysis_seq += 1
        self._cancel_event.set()
        self._cancel_poll_timer()
        try:
            self.top.grab_release()
        except Exception:
            pass
        try:
            self.top.destroy()
        except Exception:
            pass

    def _cancel_analysis(self) -> None:
        """Abort an active background playlist expansion cleanly."""
        self._analysis_seq += 1
        self._cancel_event.set()
        self._cancel_poll_timer()
        self._set_analyzing_state(False)
        self.lbl_status.config(text="Đã hủy phân tích playlist.")

    def _set_analyzing_state(self, busy: bool) -> None:
        if self._is_closed:
            return
        try:
            if not self.top.winfo_exists():
                return
        except Exception:
            return
        if busy:
            self.btn_analyze.config(state="disabled")
            self.btn_paste.config(state="disabled")
            self.btn_expand_watch_pl.pack_forget()
            self.btn_cancel_analysis.pack(side=tk.LEFT, padx=(0, 6), after=self.btn_analyze)
            self.btn_add_queue.config(state="disabled")
            self.btn_add_selected.config(state="disabled")
            if hasattr(self, "btn_play_now"):
                self.btn_play_now.config(state="disabled")
        else:
            self.btn_cancel_analysis.pack_forget()
            self.btn_analyze.config(state="normal")
            self.btn_paste.config(state="normal")

    def _paste_clipboard(self) -> None:
        try:
            clip = self.top.clipboard_get()
            if clip:
                self.text_input.delete("1.0", tk.END)
                self.text_input.insert("1.0", clip)
                self._analyze_text()
        except Exception:
            messagebox.showwarning("Clipboard", "Không thể đọc dữ liệu từ clipboard.", parent=self.top)

    def _clear_text(self) -> None:
        self._analysis_seq += 1
        self._cancel_event.set()
        self._cancel_poll_timer()
        self._set_analyzing_state(False)
        self.text_input.delete("1.0", tk.END)
        for item in self.tree.get_children():
            self.tree.delete(item)
        self.parsed_items.clear()
        self._watch_playlist_urls.clear()
        self.btn_expand_watch_pl.pack_forget()
        self.lbl_status.config(text="Đã xóa văn bản")
        self.btn_add_queue.config(state="disabled", text="[+] Thêm vào hàng đợi")
        self.btn_add_selected.config(state="disabled", text="[+] Thêm mục đã chọn")
        if hasattr(self, "btn_play_now"):
            self.btn_play_now.config(state="disabled")

    @staticmethod
    def _is_youtube_short_url(url: str) -> bool:
        return "/shorts/" in (url or "").lower()

    def _analyze_text(self, force_expand_watch_playlists: bool = False) -> None:
        raw_text = self.text_input.get("1.0", tk.END)
        initial_items = SmartTextParser.parse_text(raw_text)

        self._analysis_seq += 1
        self._cancel_event.set()
        self._cancel_poll_timer()
        self._watch_playlist_urls.clear()
        self.btn_expand_watch_pl.pack_forget()

        if not initial_items:
            self._render_parsed_items([], warning_note="")
            return

        # Identify which entries should be expanded as playlists:
        # 1. Pure playlist URLs (/playlist?list=..., /playlist/..., /album/...) ALWAYS expand.
        # 2. A single watch?v=...&list=PL... URL pasted alone into Queue BulkImportDialog
        #    also expands automatically (matches user workflow for expanding playlists in Queue).
        # 3. Multiple mixed links with watch?v=...&list=PL... stay individual unless
        #    user clicks '📂 Bung cả Playlist' (force_expand_watch_playlists=True).
        expand_targets: List[tuple[int, str]] = []
        detected_watch_pl: List[str] = []
        single_item_mode = len(initial_items) == 1

        for idx, it in enumerate(initial_items):
            if SmartTextParser.is_pure_playlist_url(it.url):
                expand_targets.append((idx, it.url))
            else:
                watch_pl = SmartTextParser.extract_watch_playlist_url(it.url)
                if watch_pl:
                    if watch_pl not in detected_watch_pl:
                        detected_watch_pl.append(watch_pl)
                    if single_item_mode or force_expand_watch_playlists:
                        expand_targets.append((idx, watch_pl))

        if not expand_targets or self.resolve_collection_fn is None:
            filtered = initial_items
            if self.skip_shorts_var.get():
                filtered = [it for it in initial_items if not self._is_youtube_short_url(it.url)]
            self._watch_playlist_urls = detected_watch_pl if (self.resolve_collection_fn is not None) else []
            self._render_parsed_items(filtered, warning_note="")
            if self._watch_playlist_urls:
                self.btn_expand_watch_pl.pack(side=tk.LEFT, padx=(0, 6))
            return

        # Run playlist expansion off the Tkinter UI thread
        seq = self._analysis_seq
        cancel_ev = threading.Event()
        self._cancel_event = cancel_ev
        skip_shorts = bool(self.skip_shorts_var.get())
        target_map = dict(expand_targets)
        total_pl = len(expand_targets)

        self._set_analyzing_state(True)
        for row in self.tree.get_children():
            self.tree.delete(row)
        self.parsed_items.clear()
        self.lbl_status.config(
            text=f"⏳ Đang phân tích {total_pl} playlist (chỉ lấy metadata, không tải video)..."
        )

        def _worker() -> None:
            expanded: List[ParsedVideoItem] = []
            seen_keys: Set[str] = set()
            seen_playlists: Set[str] = set()
            warnings: List[str] = []
            pl_done = 0
            truncated_by_cap = False

            try:
                for idx, item in enumerate(initial_items):
                    if cancel_ev.is_set():
                        return
                    if len(expanded) >= MAX_QUEUE_ITEMS:
                        truncated_by_cap = True
                        break

                    pl_url = target_map.get(idx)
                    if pl_url:
                        if pl_url in seen_playlists:
                            continue
                        seen_playlists.add(pl_url)
                        pl_done += 1
                        self._post_status(
                            seq,
                            f"⏳ Đang bung playlist ({pl_done}/{total_pl})...",
                        )
                        try:
                            collection = self.resolve_collection_fn(pl_url)
                        except Exception as exc:
                            warnings.append(f"Lỗi playlist #{pl_done}: {exc}")
                            continue
                        if cancel_ev.is_set():
                            return

                        entries = getattr(collection, "entries", ()) or ()
                        if not entries:
                            warnings.append(f"Playlist #{pl_done} không có video khả dụng.")
                            continue

                        for entry in entries:
                            if cancel_ev.is_set():
                                return
                            if len(expanded) >= MAX_QUEUE_ITEMS:
                                truncated_by_cap = True
                                break
                            entry_url = SmartTextParser.clean_tracking_params(
                                str(getattr(entry, "source_url", "") or "").strip()
                            )
                            if not entry_url:
                                continue
                            if skip_shorts and self._is_youtube_short_url(entry_url):
                                continue
                            key = SmartTextParser.get_canonical_key(entry_url)
                            if key in seen_keys:
                                continue
                            seen_keys.add(key)
                            title = str(getattr(entry, "title", "") or "").strip()
                            src = SmartTextParser.detect_source_name(entry_url)
                            expanded.append(
                                ParsedVideoItem(
                                    url=entry_url,
                                    description=title,
                                    source_name=src,
                                    canonical_key=key,
                                    duration_ms=getattr(entry, "duration_ms", None),
                                    content_id=getattr(entry, "content_id", None),
                                )
                            )
                    else:
                        if skip_shorts and self._is_youtube_short_url(item.url):
                            continue
                        key = item.canonical_key or SmartTextParser.get_canonical_key(item.url)
                        if key in seen_keys:
                            continue
                        seen_keys.add(key)
                        expanded.append(item)
            except Exception as exc:
                warnings.append(f"Lỗi phân tích: {exc}")

            if cancel_ev.is_set():
                return

            note_parts = list(warnings)
            if truncated_by_cap:
                note_parts.append(f"giới hạn tối đa {MAX_QUEUE_ITEMS} video")
            warning_note = " | ".join(note_parts)
            self._post_complete(seq, expanded, warning_note)

        self._start_polling_worker()
        if self.executor is not None:
            try:
                self.executor.submit(_worker)
                return
            except Exception:
                pass
        t = threading.Thread(target=_worker, name="bulk-playlist-expand", daemon=True)
        t.start()

    def _expand_detected_watch_playlists(self) -> None:
        if not self._watch_playlist_urls:
            return
        self._analyze_text(force_expand_watch_playlists=True)

    def _post_status(self, seq: int, text: str) -> None:
        if self._is_closed:
            return
        self._worker_queue.put((seq, "status", text))

    def _apply_status_if_current(self, seq: int, text: str) -> None:
        if self._is_closed or seq != self._analysis_seq:
            return
        try:
            if self.top.winfo_exists():
                self.lbl_status.config(text=text)
        except Exception:
            pass

    def _post_complete(self, seq: int, items: List[ParsedVideoItem], warning_note: str) -> None:
        if self._is_closed:
            return
        self._worker_queue.put((seq, "done", (items, warning_note)))

    def _on_analysis_complete(
        self,
        seq: int,
        items: List[ParsedVideoItem],
        warning_note: str,
    ) -> None:
        if self._is_closed or seq != self._analysis_seq:
            return
        try:
            if not self.top.winfo_exists():
                return
        except Exception:
            return
        self._set_analyzing_state(False)
        self._render_parsed_items(items, warning_note=warning_note)

    def _render_parsed_items(
        self,
        items: List[ParsedVideoItem],
        warning_note: str = "",
    ) -> None:
        self.parsed_items = list(items)
        for row in self.tree.get_children():
            self.tree.delete(row)

        if not self.parsed_items:
            msg = "Không tìm thấy liên kết video hợp lệ nào."
            if warning_note:
                msg = f"{msg} ({warning_note})"
            self.lbl_status.config(text=msg)
            self.btn_add_queue.config(state="disabled", text="[+] Thêm vào hàng đợi")
            self.btn_add_selected.config(state="disabled", text="[+] Thêm mục đã chọn")
            if hasattr(self, "btn_play_now"):
                self.btn_play_now.config(state="disabled")
            return

        yt_count = sum(1 for it in self.parsed_items if it.source_name == "YouTube")
        fb_count = sum(1 for it in self.parsed_items if it.source_name == "Facebook")
        other_count = len(self.parsed_items) - yt_count - fb_count

        for idx, it in enumerate(self.parsed_items, start=1):
            desc_display = it.description if it.description else f"#{idx}"
            dur_str = (
                format_timestamp(it.duration_ms)
                if (it.duration_ms is not None and it.duration_ms > 0)
                else "--:--"
            )
            self.tree.insert(
                "",
                tk.END,
                iid=str(idx - 1),
                values=(idx, desc_display, dur_str, it.source_name, it.url),
            )

        summary_parts = []
        if yt_count:
            summary_parts.append(f"{yt_count} YouTube")
        if fb_count:
            summary_parts.append(f"{fb_count} Facebook")
        if other_count:
            summary_parts.append(f"{other_count} Khác")

        summary_str = f"Đã tìm thấy {len(self.parsed_items)} liên kết ({', '.join(summary_parts)})"
        if warning_note:
            summary_str += f" — ⚠ {warning_note}"
        self.lbl_status.config(text=summary_str)

        self.btn_add_queue.config(
            state="normal",
            text=f"[+] Thêm {len(self.parsed_items)} video vào hàng đợi",
        )
        if hasattr(self, "btn_play_now"):
            self.btn_play_now.config(state="normal")
        self._update_selection_buttons()

    def _get_selected_items(self) -> List[ParsedVideoItem]:
        sel = self.tree.selection()
        selected: List[ParsedVideoItem] = []
        for iid in sel:
            try:
                idx = int(iid)
                if 0 <= idx < len(self.parsed_items):
                    selected.append(self.parsed_items[idx])
            except (TypeError, ValueError):
                continue
        return selected

    def _update_selection_buttons(self) -> None:
        selected = self._get_selected_items()
        if selected:
            self.btn_add_selected.config(
                state="normal",
                text=f"[+] Thêm {len(selected)} mục đã chọn",
            )
        else:
            self.btn_add_selected.config(
                state="disabled",
                text="[+] Thêm mục đã chọn",
            )

    def _remove_selected_items(self) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        drop_indices: Set[int] = set()
        for iid in sel:
            try:
                drop_indices.add(int(iid))
            except (TypeError, ValueError):
                continue
        if not drop_indices:
            return
        remaining = [it for idx, it in enumerate(self.parsed_items) if idx not in drop_indices]
        self._render_parsed_items(remaining)

    def _copy_selected_urls(self) -> None:
        selected = self._get_selected_items()
        if not selected:
            return
        urls_text = "\n".join(it.url for it in selected)
        try:
            self.top.clipboard_clear()
            self.top.clipboard_append(urls_text)
        except Exception:
            pass

    def _import_to_queue(self) -> None:
        if not self.parsed_items:
            return
        self.on_import_to_queue(self.parsed_items)
        self._on_close()

    def _import_selected_to_queue(self) -> None:
        selected = self._get_selected_items()
        if not selected:
            return
        self.on_import_to_queue(selected)
        self._on_close()

    def _replace_and_play(self) -> None:
        if not self.parsed_items or not self.on_replace_and_play:
            return
        self.on_replace_and_play(self.parsed_items)
        self._on_close()
