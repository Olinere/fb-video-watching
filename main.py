"""
Entry point for FB Video Watcher desktop application.
"""

import sys
import tkinter as tk
from pathlib import Path

# Ensure project root is in sys.path
PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from main.constants import CONFIG_DIR, APP_NAME
from main.vlc_installer import is_vlc_available, get_vlc_status, VLCStatus, VLC_VERSION
from main.vlc_setup_dialog import run_vlc_setup, prompt_vlc_update
from main.settings import SettingsManager
from main.app import Application
from main.windows_integration import parse_launch_args
from main.platform_utils import send_to_existing_instance, start_ipc_server, stop_ipc_server
import logging

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(APP_NAME)


def main() -> None:
    """Main startup sequence."""
    try:
        launch_request = parse_launch_args(sys.argv[1:])
    except Exception as exc:
        logger.warning(f"Lỗi phân tích tham số khởi động: {exc}")
        from main.windows_integration import LaunchRequest
        launch_request = LaunchRequest()

    # Attempt forwarding to an existing active instance first (Single Instance guard)
    payload = {
        "action": launch_request.action or "focus",
        "items": list(launch_request.items),
        "privacy": launch_request.privacy,
        "cookie": launch_request.cookie,
        "ua": launch_request.ua,
        "referer": launch_request.referer,
        "title": launch_request.title,
    }
    if send_to_existing_instance(payload):
        if launch_request.items:
            logger.info("Đã chuyển yêu cầu mở video tới tiến trình đang chạy.")
        else:
            logger.info("Ứng dụng đang chạy. Đã đưa cửa sổ hiện tại lên trên cùng.")
        sys.exit(0)

    # 1. Ensure configuration directory exists
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass

    # 2. Check VLC status; handle missing, outdated, or up-to-date
    vlc_status, installed_vlc_ver = get_vlc_status()

    if vlc_status in (VLCStatus.MISSING, VLCStatus.UNSUPPORTED):
        # VLC is missing entirely or ancient (< 3.0.0) -> mandatory setup
        result = run_vlc_setup()

        if result == "installed":
            # VLC was just installed — restart the app so libvlc loads cleanly
            logger.info("VLC vừa được cài đặt. Đang khởi động lại ứng dụng...")
            import os
            os.execv(sys.executable, [sys.executable] + sys.argv)
            return  # unreachable on POSIX; on Windows execv replaces the process

        elif result == "skipped":
            logger.info("Người dùng từ chối cài VLC. Thoát ứng dụng.")
            sys.exit(0)

        else:  # "failed" or "cancelled"
            logger.warning(f"Thiết lập VLC kết thúc với trạng thái: {result}. Thoát.")
            sys.exit(1)

    elif vlc_status == VLCStatus.SUPPORTED_OUTDATED:
        # Existing VLC is installed and supported (>= 3.0.0, e.g. 3.0.21)!
        # Check if user previously opted to skip update reminder for this version
        sm = SettingsManager()
        skipped_ver = sm.get("ui", "skip_vlc_update_version")

        if skipped_ver != VLC_VERSION:
            action, skip_future = prompt_vlc_update(installed_vlc_ver or "3.0")
            if skip_future:
                sm.set("ui", "skip_vlc_update_version", VLC_VERSION)

            if action == "update":
                result = run_vlc_setup(skip_prompt=True)
                if result == "installed":
                    logger.info("VLC vừa được cập nhật. Đang khởi động lại ứng dụng...")
                    import os
                    os.execv(sys.executable, [sys.executable] + sys.argv)
                    return
                logger.info("Cập nhật VLC không hoàn tất, tiếp tục sử dụng VLC hiện tại.")
            else:
                logger.info(f"Người dùng chọn giữ lại VLC {installed_vlc_ver} hiện tại và tiếp tục.")

    # 3. Set Windows AppUserModelID early so taskbar icon binds immediately
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("fbvideowatcher.desktop.app")
        except Exception:
            pass

    # 4. Launch GUI Mainloop
    try:
        from tkinterdnd2 import TkinterDnD
        root = TkinterDnD.Tk()
    except Exception as e:
        logger.warning(f"Không thể tải TkinterDnD ({e}). Dùng tk.Tk tiêu chuẩn.")
        root = tk.Tk()

    # Hide window immediately during startup so Windows Explorer does not
    # cache the default Tk feather icon on the taskbar before our icon is bound.
    root.withdraw()
    from main.constants import ICON_FILE
    from main.platform_utils import apply_window_icon
    apply_window_icon(root, ICON_FILE)

    app = Application(root, privacy_enabled=launch_request.privacy)
    root.deiconify()

    # Listen for incoming requests from other instances via Named Pipe
    def _on_ipc_payload(payload: dict) -> None:
        action = payload.get("action", "play")
        items = payload.get("items", [])
        privacy = payload.get("privacy", False)
        cookie = payload.get("cookie", "")
        ua = payload.get("ua", "")
        referer = payload.get("referer", "")
        title = payload.get("title", "")
        if privacy and not app.persistence_policy.is_enabled():
            app.persistence_policy.enabled = True
            if hasattr(app, "youtube_sync") and app.youtube_sync:
                app.youtube_sync.purge_active_session_and_checkpoint()
            root.after(0, lambda: app.gui.set_privacy_state(True))
        def _dispatch() -> None:
            from main.platform_utils import bring_window_to_front
            bring_window_to_front(root)
            if items:
                if action == "queue":
                    for item in items:
                        app.handle_add_to_queue(item)
                else:
                    app.handle_play_request(
                        items[0],
                        cookie=cookie,
                        ua=ua,
                        referer=referer,
                        title=title,
                    )
                    for item in items[1:]:
                        app.handle_add_to_queue(item)
        root.after(0, _dispatch)

    start_ipc_server(_on_ipc_payload)

    # External inputs use the same application callbacks as the GUI.  The
    # contract carries source URLs only; direct stream URLs are never accepted.
    if launch_request.items:
        def _consume_launch_request() -> None:
            if launch_request.action == "queue":
                for item in launch_request.items:
                    app.handle_add_to_queue(item)
            else:
                app.handle_play_request(
                    launch_request.items[0],
                    cookie=launch_request.cookie,
                    ua=launch_request.ua,
                    referer=launch_request.referer,
                    title=launch_request.title,
                )
                for item in launch_request.items[1:]:
                    app.handle_add_to_queue(item)
        root.after(0, _consume_launch_request)

    try:
        root.mainloop()
    finally:
        stop_ipc_server()
        # Window is already withdrawn & destroyed (0ms visible delay): let best-effort
        # YouTube exit watchtime ping complete cleanly (bounded <= 2.5s) before process exit.
        if hasattr(app, "youtube_sync") and app.youtube_sync:
            try:
                app.youtube_sync.wait_for_exit_flush(timeout=2.5)
            except Exception:
                pass


if __name__ == "__main__":
    main()
