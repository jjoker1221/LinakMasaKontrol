"""
Linak Masa Kontrolü - Windows Masaüstü Uygulaması
BLE2LIN / DPG / Idasen uyumlu yükseklik kontrol yazılımı.
System Tray (sistem tepsisi) ve Windows başlangıcında otomatik çalışma destekli.
"""

import asyncio
import ctypes
import json
import os
import subprocess
import sys
import threading
import time
import winreg
from pathlib import Path
from typing import Dict, List, Optional

import customtkinter as ctk
import pystray
from PIL import Image, ImageDraw

from linak_ble import DiscoveredDesk, LinakDeskController

APP_TITLE = "Linak Masa Kontrolü"
APP_USER_MODEL_ID = "LinakMasaKontrol.DesktopApp.1"
RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_REG_NAME = "LinakMasaKontrol"
MUTEX_NAME = "Local\\LinakMasaKontrol_SingleInstance_Mutex"
WAKE_EVENT_NAME = "Local\\LinakMasaKontrol_ShowWindow_Event"


def _get_resource_path(filename: str) -> Path:
    """Resolve bundled PyInstaller asset path or local script folder path."""
    base = getattr(sys, "_MEIPASS", None)
    if base:
        return Path(base) / filename
    return Path(__file__).resolve().parent / filename


def _get_config_path() -> Path:
    """Use per-user AppData so the app works cleanly from any Windows session."""
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        cfg_dir = Path(local_app) / "LinakMasaKontrol"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        return cfg_dir / "config.json"
    return Path(__file__).resolve().parent / "config.json"


CONFIG_PATH = _get_config_path()

DEFAULT_CONFIG = {
    "last_address": "",
    "last_name": "",
    "base_height_cm": 62.0,
    "min_height_cm": 62.0,
    "max_height_cm": 127.0,
    "use_ref_input": True,
    "use_cached_services": False,
    "autostart": True,
    "shortcut_created": False,
    "widget_enabled": False,
    "widget_x": None,
    "widget_y": None,
    "presets": [
        {"name": "Oturma", "height_cm": 74.0},
        {"name": "Yüksek Oturma", "height_cm": 80.0},
        {"name": "Ayakta", "height_cm": 108.0},
        {"name": "Özel", "height_cm": 115.0},
    ],
}


def load_config() -> dict:
    if CONFIG_PATH.exists():
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            merged = dict(DEFAULT_CONFIG)
            merged.update(data)
            return merged
        except Exception:
            pass
    return dict(DEFAULT_CONFIG)


def save_config(cfg: dict) -> None:
    try:
        CONFIG_PATH.write_text(
            json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception:
        pass


def get_autostart_command() -> str:
    """Build the command string registered in HKCU Run."""
    if getattr(sys, "frozen", False):
        exe_path = os.path.abspath(sys.executable)
        return f'"{exe_path}" --minimized'
    py_dir = Path(sys.executable).parent
    pyw = py_dir / "pythonw.exe"
    py_exe = str(pyw if pyw.exists() else sys.executable)
    script = os.path.abspath(__file__)
    return f'"{py_exe}" "{script}" --minimized'


def set_windows_autostart(enabled: bool) -> bool:
    """Enable or disable auto-start in current user's Windows Registry Run key."""
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_SET_VALUE
        ) as key:
            if enabled:
                winreg.SetValueEx(
                    key, RUN_REG_NAME, 0, winreg.REG_SZ, get_autostart_command()
                )
            else:
                try:
                    winreg.DeleteValue(key, RUN_REG_NAME)
                except FileNotFoundError:
                    pass
        return True
    except Exception:
        return False


def get_desktop_dir() -> Path:
    """Return the current user's actual Desktop path (supports OneDrive redirection)."""
    try:
        buf = ctypes.create_unicode_buffer(260)
        # CSIDL_DESKTOPDIRECTORY = 0x0010
        res = ctypes.windll.shell32.SHGetFolderPathW(None, 0x0010, None, 0, buf)
        if res == 0 and buf.value:
            return Path(buf.value)
    except Exception:
        pass
    return Path.home() / "Desktop"


def create_desktop_shortcut() -> bool:
    """Create 'Linak Masa Kontrolü.lnk' on the current user's Desktop."""
    try:
        desktop = get_desktop_dir()
        desktop.mkdir(parents=True, exist_ok=True)
        lnk_path = desktop / f"{APP_TITLE}.lnk"

        if getattr(sys, "frozen", False):
            target = os.path.abspath(sys.executable)
            args = ""
            workdir = os.path.dirname(target)
            icon_loc = f"{target},0"
        else:
            py_dir = Path(sys.executable).parent
            pyw = py_dir / "pythonw.exe"
            target = str(pyw if pyw.exists() else sys.executable)
            args = f'"{os.path.abspath(__file__)}"'
            workdir = str(Path(__file__).resolve().parent)
            ico = _get_resource_path("app.ico")
            icon_loc = f"{ico},0" if ico.exists() else f"{target},0"

        def _ps_esc(s: str) -> str:
            return s.replace("'", "''")

        ps_cmd = (
            "$ws = New-Object -ComObject WScript.Shell; "
            f"$sc = $ws.CreateShortcut('{_ps_esc(str(lnk_path))}'); "
            f"$sc.TargetPath = '{_ps_esc(target)}'; "
            f"$sc.Arguments = '{_ps_esc(args)}'; "
            f"$sc.WorkingDirectory = '{_ps_esc(workdir)}'; "
            f"$sc.IconLocation = '{_ps_esc(icon_loc)}'; "
            f"$sc.Description = '{_ps_esc(APP_TITLE)}'; "
            "$sc.Save()"
        )
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        r = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_cmd],
            capture_output=True,
            timeout=10,
            creationflags=creation_flags,
        )
        return r.returncode == 0 and lnk_path.exists()
    except Exception:
        return False


def acquire_single_instance_mutex():
    """Ensure only one instance runs per Windows user session; wake existing if already running."""
    kernel32 = ctypes.windll.kernel32
    mutex = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    last_err = kernel32.GetLastError()
    if last_err == 183:  # ERROR_ALREADY_EXISTS
        # Signal the running instance to restore its window from the system tray
        try:
            EVENT_MODIFY_STATE = 0x0002
            ev = kernel32.OpenEventW(EVENT_MODIFY_STATE, False, WAKE_EVENT_NAME)
            if ev:
                kernel32.SetEvent(ev)
                kernel32.CloseHandle(ev)
        except Exception:
            pass
        # Also fallback to FindWindowW
        try:
            user32 = ctypes.windll.user32
            hwnd = user32.FindWindowW(None, APP_TITLE)
            if hwnd:
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                user32.SetForegroundWindow(hwnd)
        except Exception:
            pass
        return None
    return mutex


def create_tray_icon_image() -> Image.Image:
    """Load the bundled app logo for the system tray (fallback to drawn icon)."""
    for fname in ("app_icon.png", "app.ico"):
        p = _get_resource_path(fname)
        if p.exists():
            try:
                img = Image.open(p).convert("RGBA")
                return img.resize((64, 64), Image.Resampling.LANCZOS)
            except Exception:
                pass
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([2, 2, 62, 62], radius=14, fill=(37, 99, 235, 255))
    draw.rounded_rectangle([12, 30, 52, 36], radius=2, fill=(248, 250, 252, 255))
    draw.rectangle([16, 36, 21, 52], fill=(203, 213, 225, 255))
    draw.rectangle([43, 36, 48, 52], fill=(203, 213, 225, 255))
    draw.polygon([(32, 11), (22, 23), (42, 23)], fill=(248, 250, 252, 255))
    return img


class AsyncLoopThread:
    """Dedicated background asyncio loop for WinRT BLE calls."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def submit(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    def stop(self):
        self.loop.call_soon_threadsafe(self.loop.stop)


class DeskWidget(ctk.CTkToplevel):
    """Compact, always-on-top, semi-transparent, draggable floating desk widget."""

    ALPHA_IDLE = 0.72
    ALPHA_HOVER = 0.96
    WIDTH = 208
    HEIGHT = 48

    def __init__(
        self,
        master: "LinakApp",
        on_press_up,
        on_press_down,
        on_release,
        on_open_main,
        on_move_end,
        pos_x: Optional[int] = None,
        pos_y: Optional[int] = None,
    ):
        super().__init__(master)
        self.master_app = master
        self._on_open_main = on_open_main
        self._on_move_end = on_move_end
        self._drag_ox = 0
        self._drag_oy = 0

        # Borderless, always on top, semi-transparent, excluded from taskbar
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.attributes("-alpha", self.ALPHA_IDLE)
        try:
            self.attributes("-toolwindow", True)
        except Exception:
            pass

        self.configure(fg_color="#0f172a")

        # Initial position (default: bottom-right above taskbar)
        sw = self.winfo_screenwidth()
        sh = self.winfo_screenheight()
        if pos_x is None or pos_y is None or pos_x < -50 or pos_x > sw - 40 or pos_y < -20 or pos_y > sh - 30:
            pos_x = sw - self.WIDTH - 20
            pos_y = sh - self.HEIGHT - 64
        self.geometry(f"{self.WIDTH}x{self.HEIGHT}+{int(pos_x)}+{int(pos_y)}")

        card = ctk.CTkFrame(
            self,
            fg_color="#0f172a",
            border_color="#334155",
            border_width=1,
            corner_radius=12,
        )
        card.pack(fill="both", expand=True)
        card.grid_columnconfigure(1, weight=1)
        card.grid_rowconfigure(0, weight=1)

        self.dot = ctk.CTkLabel(
            card,
            text="●",
            font=ctk.CTkFont(size=12),
            text_color="#f87171",
            width=16,
        )
        self.dot.grid(row=0, column=0, padx=(10, 2), pady=4)

        self.cm_label = ctk.CTkLabel(
            card,
            text="--.- cm",
            font=ctk.CTkFont(size=16, weight="bold"),
            text_color="#f8fafc",
            anchor="w",
        )
        self.cm_label.grid(row=0, column=1, padx=(2, 6), pady=4, sticky="ew")

        self.up_btn = ctk.CTkButton(
            card,
            text="▲",
            width=36,
            height=34,
            corner_radius=8,
            font=ctk.CTkFont(size=14, weight="bold"),
            fg_color="#2563eb",
            hover_color="#1d4ed8",
        )
        self.up_btn.grid(row=0, column=2, padx=(2, 3), pady=5)
        self.up_btn.bind("<ButtonPress-1>", lambda _e: on_press_up())
        self.up_btn.bind("<ButtonRelease-1>", lambda _e: on_release())

        self.down_btn = ctk.CTkButton(
            card,
            text="▼",
            width=36,
            height=34,
            corner_radius=8,
            font=ctk.CTkFont(size=14, weight="bold"),
            fg_color="#2563eb",
            hover_color="#1d4ed8",
        )
        self.down_btn.grid(row=0, column=3, padx=(2, 7), pady=5)
        self.down_btn.bind("<ButtonPress-1>", lambda _e: on_press_down())
        self.down_btn.bind("<ButtonRelease-1>", lambda _e: on_release())

        # Drag to reposition & double-click / right-click to open main window
        for w in (card, self.dot, self.cm_label):
            w.bind("<ButtonPress-1>", self._start_drag)
            w.bind("<B1-Motion>", self._do_drag)
            w.bind("<ButtonRelease-1>", self._end_drag)
            w.bind("<Double-Button-1>", lambda _e: self._on_open_main())
            w.bind("<Button-3>", lambda _e: self._on_open_main())

        self.bind("<Enter>", lambda _e: self.attributes("-alpha", self.ALPHA_HOVER))
        self.bind("<Leave>", lambda _e: self.attributes("-alpha", self.ALPHA_IDLE))

    def _start_drag(self, event):
        self._drag_ox = event.x_root - self.winfo_x()
        self._drag_oy = event.y_root - self.winfo_y()

    def _do_drag(self, event):
        nx = event.x_root - self._drag_ox
        ny = event.y_root - self._drag_oy
        self.geometry(f"+{nx}+{ny}")

    def _end_drag(self, _event):
        self._on_move_end(self.winfo_x(), self.winfo_y())

    def set_height(self, height_cm: Optional[float]):
        if height_cm is None:
            self.cm_label.configure(text="--.- cm")
        else:
            self.cm_label.configure(text=f"{height_cm:.1f} cm")

    def set_connected(self, connected: bool, connecting: bool = False):
        if connected:
            self.dot.configure(text_color="#4ade80")
        elif connecting:
            self.dot.configure(text_color="#fbbf24")
        else:
            self.dot.configure(text_color="#f87171")


class LinakApp(ctk.CTk):
    def __init__(self, start_minimized: bool = False):
        super().__init__()

        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")

        self.title(APP_TITLE)
        self.geometry("760x650")
        self.minsize(700, 590)
        self._apply_window_icon()

        self.cfg = load_config()
        self.async_runner = AsyncLoopThread()
        self.discovered: Dict[str, DiscoveredDesk] = {}
        self.current_height_cm: Optional[float] = None
        self._is_moving_manual = False
        self._tray_icon: Optional[pystray.Icon] = None
        self._tray_thread: Optional[threading.Thread] = None
        self._widget: Optional[DeskWidget] = None
        self._wake_event = None
        self._tray_notified = False
        self._exiting = False

        # Sync Windows auto-start registry entry on launch
        set_windows_autostart(bool(self.cfg.get("autostart", True)))

        # Create Desktop shortcut on first run in this Windows session
        if not self.cfg.get("shortcut_created", False):
            if create_desktop_shortcut():
                self.cfg["shortcut_created"] = True
                save_config(self.cfg)

        self.controller = LinakDeskController(
            base_height_cm=float(self.cfg.get("base_height_cm", 62.0)),
            on_height=self._cb_height,
            on_status=self._cb_status,
            on_log=self._cb_log,
        )

        self._build_ui()
        self.bind("<Escape>", lambda _e: self._on_stop_click())
        # Clicking X minimizes to system tray instead of quitting
        self.protocol("WM_DELETE_WINDOW", self._hide_to_tray)

        self._start_wake_listener()
        self._start_tray_icon()

        if start_minimized:
            self.withdraw()

        if bool(self.cfg.get("widget_enabled", False)):
            self.after(200, lambda: self._set_widget_visible(True))

        if self.cfg.get("last_address"):
            self._append_log("Uygulama hazır. Kayıtlı masaya otomatik bağlanılıyor...")
            self.after(400, self._on_connect_toggle)
        else:
            self._append_log("Uygulama hazır. Yakındaki Linak BLE masaları taranıyor...")
            self.after(400, self._on_scan_click)

    def _apply_window_icon(self) -> None:
        """Apply custom .ico to the CTk window (re-applied after 250ms to override CTk default)."""
        ico = _get_resource_path("app.ico")
        if ico.exists():
            ico_str = str(ico)
            try:
                self.iconbitmap(ico_str)
                self.after(250, lambda: self.iconbitmap(ico_str))
            except Exception:
                pass

    def _start_wake_listener(self) -> None:
        """Wait for a second instance's wake signal to restore the hidden window."""
        try:
            kernel32 = ctypes.windll.kernel32
            self._wake_event = kernel32.CreateEventW(None, False, False, WAKE_EVENT_NAME)
            if not self._wake_event:
                return

            def _wait_loop():
                INFINITE = 0xFFFFFFFF
                while not self._exiting:
                    res = kernel32.WaitForSingleObject(self._wake_event, INFINITE)
                    if self._exiting:
                        break
                    if res == 0:  # WAIT_OBJECT_0
                        try:
                            self.after(0, self._show_from_tray)
                        except Exception:
                            break

            threading.Thread(target=_wait_loop, daemon=True).start()
        except Exception:
            pass

    # ------------------------------------------------------------------ System Tray
    def _make_preset_tray_action(self, idx: int):
        """Return a strict 2-arg callback required by pystray.MenuItem."""
        def _action(_icon, _item):
            self.after(0, lambda: self._on_preset_go(idx))
        return _action

    def _build_tray_menu(self) -> pystray.Menu:
        preset_items = []
        for idx, preset in enumerate(self.cfg.get("presets", DEFAULT_CONFIG["presets"])):
            label = f"{preset['name']} ({preset['height_cm']:.1f} cm)"
            preset_items.append(
                pystray.MenuItem(label, self._make_preset_tray_action(idx))
            )

        return pystray.Menu(
            pystray.MenuItem(
                "Pencereyi Göster",
                lambda _icon, _item: self.after(0, self._show_from_tray),
                default=True,
            ),
            pystray.MenuItem(
                "Mini Widget",
                lambda _icon, _item: self.after(0, self._toggle_widget_from_tray),
                checked=lambda _item: bool(self.cfg.get("widget_enabled", False)),
            ),
            pystray.Menu.SEPARATOR,
            *preset_items,
            pystray.MenuItem(
                "■ Durdur",
                lambda _icon, _item: self.after(0, self._on_stop_click),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "Tamamen Çık",
                lambda _icon, _item: self.after(0, self._quit_app),
            ),
        )

    def _start_tray_icon(self) -> None:
        try:
            self._tray_icon = pystray.Icon(
                name="LinakMasaKontrol",
                icon=create_tray_icon_image(),
                title=APP_TITLE,
                menu=self._build_tray_menu(),
            )

            def _setup(icon: pystray.Icon):
                icon.visible = True
                self._cb_log("Sistem tepsisi simgesi aktif (sağ altta).")

            def _run_tray():
                try:
                    self._tray_icon.run(setup=_setup)
                except Exception as exc:
                    self._cb_log(f"Sistem tepsisi çalışma hatası: {exc}")

            self._tray_thread = threading.Thread(target=_run_tray, daemon=True)
            self._tray_thread.start()
        except Exception as e:
            self._append_log(f"Sistem tepsisi başlatılamadı: {e}")

    def _refresh_tray_menu(self) -> None:
        if self._tray_icon is not None:
            try:
                self._tray_icon.menu = self._build_tray_menu()
                self._tray_icon.update_menu()
            except Exception:
                pass

    def _update_tray_tooltip(self, text: str) -> None:
        if self._tray_icon is not None:
            try:
                self._tray_icon.title = text
            except Exception:
                pass

    def _hide_to_tray(self) -> None:
        self.withdraw()
        if self._widget is not None and bool(self.cfg.get("widget_enabled", False)):
            self.after(50, self._ensure_widget_on_top)
        if not self._tray_notified and self._tray_icon is not None:
            self._tray_notified = True
            try:
                self._tray_icon.notify(
                    "Arka planda çalışmaya devam ediyor. Açmak için simgeye tıklayın.",
                    APP_TITLE,
                )
            except Exception:
                pass

    def _ensure_widget_on_top(self) -> None:
        if self._widget is not None:
            try:
                self._widget.deiconify()
                self._widget.attributes("-topmost", True)
                self._widget.lift()
            except Exception:
                pass

    def _set_widget_visible(self, visible: bool) -> None:
        if visible:
            if self._widget is None:
                self._widget = DeskWidget(
                    master=self,
                    on_press_up=lambda: self._on_manual_press("up"),
                    on_press_down=lambda: self._on_manual_press("down"),
                    on_release=self._on_manual_release,
                    on_open_main=self._show_from_tray,
                    on_move_end=self._on_widget_moved,
                    pos_x=self.cfg.get("widget_x"),
                    pos_y=self.cfg.get("widget_y"),
                )
            self._widget.set_height(self.current_height_cm)
            self._widget.set_connected(self.controller.is_connected)
            self._ensure_widget_on_top()
        else:
            if self._widget is not None:
                try:
                    self._widget.destroy()
                except Exception:
                    pass
                self._widget = None

    def _on_widget_moved(self, x: int, y: int) -> None:
        self.cfg["widget_x"] = int(x)
        self.cfg["widget_y"] = int(y)
        save_config(self.cfg)

    def _toggle_widget_from_tray(self) -> None:
        new_val = not bool(self.cfg.get("widget_enabled", False))
        self.cfg["widget_enabled"] = new_val
        save_config(self.cfg)
        self.widget_var.set(new_val)
        self._set_widget_visible(new_val)
        self._refresh_tray_menu()

    def _show_from_tray(self) -> None:
        self.deiconify()
        self.state("normal")
        self.lift()
        self.focus_force()

    def _quit_app(self) -> None:
        if self._exiting:
            return
        self._exiting = True
        if self._wake_event:
            try:
                kernel32 = ctypes.windll.kernel32
                kernel32.SetEvent(self._wake_event)
                kernel32.CloseHandle(self._wake_event)
            except Exception:
                pass
            self._wake_event = None
        try:
            fut = self.async_runner.submit(self.controller.disconnect())
            fut.result(timeout=2.0)
        except Exception:
            pass
        if self._widget is not None:
            try:
                self._widget.destroy()
            except Exception:
                pass
            self._widget = None
        if self._tray_icon is not None:
            try:
                self._tray_icon.visible = False
                self._tray_icon.stop()
            except Exception:
                pass
            self._tray_icon = None
        self.async_runner.stop()
        self.destroy()

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        # ---- Top Connection Bar ----
        top = ctk.CTkFrame(self, corner_radius=12)
        top.grid(row=0, column=0, padx=16, pady=(14, 8), sticky="ew")
        top.grid_columnconfigure(1, weight=1)

        self.status_badge = ctk.CTkLabel(
            top,
            text="● Bağlı Değil",
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color="#f87171",
            width=140,
            anchor="w",
        )
        self.status_badge.grid(row=0, column=0, padx=(14, 8), pady=10)

        saved_addr = self.cfg.get("last_address", "").strip()
        saved_name = self.cfg.get("last_name", "").strip()
        if saved_addr:
            default_label = self._format_device_label(saved_name or "Linak Desk", saved_addr)
        else:
            default_label = "Cihaz seçin (Tara'ya basın)"
        self.device_var = ctk.StringVar(value=default_label)
        self.device_menu = ctk.CTkOptionMenu(
            top,
            variable=self.device_var,
            values=[default_label],
            height=34,
        )
        self.device_menu.grid(row=0, column=1, padx=6, pady=10, sticky="ew")

        self.scan_btn = ctk.CTkButton(
            top,
            text="Tara",
            width=84,
            height=34,
            fg_color="#334155",
            hover_color="#475569",
            command=self._on_scan_click,
        )
        self.scan_btn.grid(row=0, column=2, padx=6, pady=10)

        self.connect_btn = ctk.CTkButton(
            top,
            text="Bağlan",
            width=115,
            height=34,
            font=ctk.CTkFont(weight="bold"),
            command=self._on_connect_toggle,
        )
        self.connect_btn.grid(row=0, column=3, padx=(6, 14), pady=10)

        # ---- Main Content Area (2 columns) ----
        body = ctk.CTkFrame(self, fg_color="transparent")
        body.grid(row=1, column=0, padx=16, pady=(4, 14), sticky="nsew")
        body.grid_columnconfigure(0, weight=5)
        body.grid_columnconfigure(1, weight=6)
        body.grid_rowconfigure(0, weight=1)

        # Left column: Height display + Manual controls + Target slider
        left = ctk.CTkFrame(body, corner_radius=14)
        left.grid(row=0, column=0, padx=(0, 8), sticky="nsew")
        left.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            left,
            text="MEVCUT YÜKSEKLİK",
            font=ctk.CTkFont(size=11, weight="bold"),
            text_color="#94a3b8",
        ).grid(row=0, column=0, pady=(18, 2))

        self.height_label = ctk.CTkLabel(
            left,
            text="--.- cm",
            font=ctk.CTkFont(size=46, weight="bold"),
            text_color="#f8fafc",
        )
        self.height_label.grid(row=1, column=0, pady=(0, 2))

        self.motion_label = ctk.CTkLabel(
            left,
            text="Beklemede",
            font=ctk.CTkFont(size=12),
            text_color="#94a3b8",
        )
        self.motion_label.grid(row=2, column=0, pady=(0, 10))

        self.height_bar = ctk.CTkProgressBar(left, height=12, corner_radius=6)
        self.height_bar.set(0.0)
        self.height_bar.grid(row=3, column=0, padx=22, pady=(0, 18), sticky="ew")

        # Hold-to-move buttons
        self.up_btn = ctk.CTkButton(
            left,
            text="▲  YUKARI  (Basılı Tut)",
            height=54,
            corner_radius=10,
            font=ctk.CTkFont(size=15, weight="bold"),
            fg_color="#2563eb",
            hover_color="#1d4ed8",
        )
        self.up_btn.grid(row=4, column=0, padx=22, pady=(0, 10), sticky="ew")
        self.up_btn.bind("<ButtonPress-1>", lambda _e: self._on_manual_press("up"))
        self.up_btn.bind("<ButtonRelease-1>", lambda _e: self._on_manual_release())

        self.down_btn = ctk.CTkButton(
            left,
            text="▼  AŞAĞI  (Basılı Tut)",
            height=54,
            corner_radius=10,
            font=ctk.CTkFont(size=15, weight="bold"),
            fg_color="#2563eb",
            hover_color="#1d4ed8",
        )
        self.down_btn.grid(row=5, column=0, padx=22, pady=(0, 10), sticky="ew")
        self.down_btn.bind("<ButtonPress-1>", lambda _e: self._on_manual_press("down"))
        self.down_btn.bind("<ButtonRelease-1>", lambda _e: self._on_manual_release())

        self.stop_btn = ctk.CTkButton(
            left,
            text="■  DURDUR  (ESC)",
            height=40,
            corner_radius=10,
            font=ctk.CTkFont(size=14, weight="bold"),
            fg_color="#dc2626",
            hover_color="#b91c1c",
            command=self._on_stop_click,
        )
        self.stop_btn.grid(row=6, column=0, padx=22, pady=(2, 18), sticky="ew")

        # Target height section
        target_frame = ctk.CTkFrame(left, fg_color="#1e293b", corner_radius=10)
        target_frame.grid(row=7, column=0, padx=18, pady=(0, 16), sticky="ew")
        target_frame.grid_columnconfigure(0, weight=1)

        header_row = ctk.CTkFrame(target_frame, fg_color="transparent")
        header_row.grid(row=0, column=0, padx=12, pady=(10, 4), sticky="ew")
        header_row.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            header_row,
            text="Hedef Yükseklik",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color="#cbd5e1",
        ).grid(row=0, column=0, sticky="w")

        self.target_val_label = ctk.CTkLabel(
            header_row,
            text="75.0 cm",
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color="#60a5fa",
        )
        self.target_val_label.grid(row=0, column=1, sticky="e")

        min_h = float(self.cfg.get("min_height_cm", 62.0))
        max_h = float(self.cfg.get("max_height_cm", 127.0))
        self.target_slider = ctk.CTkSlider(
            target_frame,
            from_=min_h,
            to=max_h,
            number_of_steps=int((max_h - min_h) * 2),
            command=self._on_slider_change,
        )
        self.target_slider.set(75.0)
        self.target_slider.grid(row=1, column=0, padx=12, pady=(2, 8), sticky="ew")

        go_row = ctk.CTkFrame(target_frame, fg_color="transparent")
        go_row.grid(row=2, column=0, padx=12, pady=(0, 10), sticky="ew")
        go_row.grid_columnconfigure(0, weight=1)

        self.target_entry = ctk.CTkEntry(go_row, placeholder_text="cm (ör. 105.0)")
        self.target_entry.insert(0, "75.0")
        self.target_entry.grid(row=0, column=0, padx=(0, 8), sticky="ew")

        self.go_btn = ctk.CTkButton(
            go_row,
            text="Hedefe Git",
            width=100,
            fg_color="#059669",
            hover_color="#047857",
            font=ctk.CTkFont(weight="bold"),
            command=self._on_go_target_click,
        )
        self.go_btn.grid(row=0, column=1)

        # Right column: Tabs for Presets / Settings + Log
        right = ctk.CTkFrame(body, fg_color="transparent")
        right.grid(row=0, column=1, padx=(8, 0), sticky="nsew")
        right.grid_columnconfigure(0, weight=1)
        right.grid_rowconfigure(0, weight=3)
        right.grid_rowconfigure(1, weight=2)

        tabs = ctk.CTkTabview(right, corner_radius=14)
        tabs.grid(row=0, column=0, pady=(0, 8), sticky="nsew")
        tab_presets = tabs.add("Kayıtlı Konumlar")
        tab_settings = tabs.add("Ayarlar")

        # -- Presets Tab --
        tab_presets.grid_columnconfigure(0, weight=1)
        self.preset_buttons: List[ctk.CTkButton] = []
        presets = self.cfg.get("presets", DEFAULT_CONFIG["presets"])

        for idx, preset in enumerate(presets):
            row = ctk.CTkFrame(tab_presets, fg_color="#1e293b", corner_radius=10)
            row.grid(row=idx, column=0, padx=6, pady=6, sticky="ew")
            row.grid_columnconfigure(0, weight=1)

            go_preset_btn = ctk.CTkButton(
                row,
                text=f"{preset['name']}  —  {preset['height_cm']:.1f} cm",
                height=42,
                anchor="w",
                fg_color="#2563eb",
                hover_color="#1d4ed8",
                font=ctk.CTkFont(size=13, weight="bold"),
                command=lambda i=idx: self._on_preset_go(i),
            )
            go_preset_btn.grid(row=0, column=0, padx=(8, 6), pady=6, sticky="ew")
            self.preset_buttons.append(go_preset_btn)

            save_preset_btn = ctk.CTkButton(
                row,
                text="Kaydet",
                width=74,
                height=42,
                fg_color="#334155",
                hover_color="#475569",
                command=lambda i=idx: self._on_preset_save(i),
            )
            save_preset_btn.grid(row=0, column=1, padx=(0, 8), pady=6)

        # -- Settings Tab --
        tab_settings.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(
            tab_settings,
            text="Taban Yüksekliği (cm):",
            anchor="w",
        ).grid(row=0, column=0, padx=10, pady=(10, 6), sticky="w")

        self.base_entry = ctk.CTkEntry(tab_settings, width=90)
        self.base_entry.insert(0, str(self.cfg.get("base_height_cm", 62.0)))
        self.base_entry.grid(row=0, column=1, padx=10, pady=(10, 6), sticky="w")

        self.autostart_var = ctk.BooleanVar(
            value=bool(self.cfg.get("autostart", True))
        )
        ctk.CTkCheckBox(
            tab_settings,
            text="Windows başlangıcında arka planda otomatik başlat",
            variable=self.autostart_var,
        ).grid(row=1, column=0, columnspan=2, padx=10, pady=6, sticky="w")

        self.ref_input_var = ctk.BooleanVar(
            value=bool(self.cfg.get("use_ref_input", True))
        )
        ctk.CTkCheckBox(
            tab_settings,
            text="Doğrudan Hedef Konum (99fa0031) kullan",
            variable=self.ref_input_var,
        ).grid(row=2, column=0, columnspan=2, padx=10, pady=6, sticky="w")

        self.cached_svc_var = ctk.BooleanVar(
            value=bool(self.cfg.get("use_cached_services", False))
        )
        ctk.CTkCheckBox(
            tab_settings,
            text="Windows önbellekli GATT servislerini kullan",
            variable=self.cached_svc_var,
        ).grid(row=3, column=0, columnspan=2, padx=10, pady=6, sticky="w")

        self.widget_var = ctk.BooleanVar(
            value=bool(self.cfg.get("widget_enabled", False))
        )
        ctk.CTkCheckBox(
            tab_settings,
            text="Ekranda sabit mini widget göster (yarı şeffaf)",
            variable=self.widget_var,
            command=self._on_widget_checkbox_toggle,
        ).grid(row=4, column=0, columnspan=2, padx=10, pady=6, sticky="w")

        btn_row = ctk.CTkFrame(tab_settings, fg_color="transparent")
        btn_row.grid(row=5, column=0, columnspan=2, padx=10, pady=(10, 4), sticky="w")

        ctk.CTkButton(
            btn_row,
            text="Ayarları Kaydet",
            height=34,
            fg_color="#059669",
            hover_color="#047857",
            command=self._on_save_settings,
        ).grid(row=0, column=0, padx=(0, 6))

        ctk.CTkButton(
            btn_row,
            text="Masaüstü Kısayolu",
            height=34,
            fg_color="#334155",
            hover_color="#475569",
            command=self._on_create_shortcut_click,
        ).grid(row=0, column=1, padx=(0, 6))

        ctk.CTkButton(
            btn_row,
            text="Tamamen Çık",
            height=34,
            fg_color="#7f1d1d",
            hover_color="#991b1b",
            command=self._quit_app,
        ).grid(row=0, column=2)

        ctk.CTkLabel(
            tab_settings,
            text="Not: Pencereyi X ile kapattığınızda uygulama sistem tepsisinde\n"
            "çalışmaya devam eder. Widget'ı sürükleyip istediğiniz yere koyabilirsiniz.",
            font=ctk.CTkFont(size=11),
            text_color="#94a3b8",
            justify="left",
        ).grid(row=6, column=0, columnspan=2, padx=10, pady=(6, 4), sticky="w")

        # -- Bottom Right: Log Console --
        log_frame = ctk.CTkFrame(right, corner_radius=14)
        log_frame.grid(row=1, column=0, sticky="nsew")
        log_frame.grid_columnconfigure(0, weight=1)
        log_frame.grid_rowconfigure(1, weight=1)

        ctk.CTkLabel(
            log_frame,
            text="DURUM VE TANILAMA KAYDI",
            font=ctk.CTkFont(size=11, weight="bold"),
            text_color="#94a3b8",
        ).grid(row=0, column=0, padx=12, pady=(8, 2), sticky="w")

        self.log_box = ctk.CTkTextbox(
            log_frame,
            font=ctk.CTkFont(family="Consolas", size=11),
            state="disabled",
            wrap="word",
        )
        self.log_box.grid(row=1, column=0, padx=10, pady=(0, 10), sticky="nsew")

    # ------------------------------------------------------------------ Helpers
    @staticmethod
    def _format_device_label(name: str, address: str) -> str:
        return f"{name} ({address})"

    @staticmethod
    def _extract_address(label: str) -> str:
        if "(" in label and label.endswith(")"):
            return label.rsplit("(", 1)[1][:-1].strip()
        return label.strip()

    def _append_log(self, text: str):
        ts = time.strftime("%H:%M:%S")
        self.log_box.configure(state="normal")
        self.log_box.insert("end", f"[{ts}] {text}\n")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    # ------------------------------------------------------------------ BLE Callbacks
    def _cb_log(self, msg: str):
        if not self._exiting:
            self.after(0, lambda: self._append_log(msg))

    def _cb_status(self, connected: bool, msg: str):
        if self._exiting:
            return

        def _update():
            if connected:
                self.status_badge.configure(text=f"● {msg}", text_color="#4ade80")
                self.connect_btn.configure(
                    text="Kes", fg_color="#475569", hover_color="#64748b"
                )
                h_txt = (
                    f"{self.current_height_cm:.1f} cm"
                    if self.current_height_cm is not None
                    else "Bağlı"
                )
                self._update_tray_tooltip(f"{APP_TITLE} — {h_txt}")
                if self._widget is not None:
                    self._widget.set_connected(True)
            else:
                connecting = "bağlanıyor" in msg.lower()
                color = "#fbbf24" if connecting else "#f87171"
                self.status_badge.configure(text=f"● {msg}", text_color=color)
                self.connect_btn.configure(
                    text="Bağlan", fg_color="#2563eb", hover_color="#1d4ed8"
                )
                self._update_tray_tooltip(f"{APP_TITLE} — {msg}")
                if self._widget is not None:
                    self._widget.set_connected(False, connecting=connecting)

        self.after(0, _update)

    def _cb_height(self, height_cm: float, _raw_cm: float, speed: int):
        if self._exiting:
            return

        def _update():
            self.current_height_cm = height_cm
            self.height_label.configure(text=f"{height_cm:.1f} cm")
            self._update_tray_tooltip(f"{APP_TITLE} — {height_cm:.1f} cm")
            if self._widget is not None:
                self._widget.set_height(height_cm)

            min_h = float(self.cfg.get("min_height_cm", 62.0))
            max_h = float(self.cfg.get("max_height_cm", 127.0))
            ratio = (height_cm - min_h) / max(1.0, (max_h - min_h))
            self.height_bar.set(max(0.0, min(1.0, ratio)))

            if speed > 0:
                self.motion_label.configure(
                    text="▲ Yukarı hareket ediyor...", text_color="#60a5fa"
                )
            elif speed < 0:
                self.motion_label.configure(
                    text="▼ Aşağı hareket ediyor...", text_color="#60a5fa"
                )
            else:
                self.motion_label.configure(text="Sabit", text_color="#94a3b8")

        self.after(0, _update)

    # ------------------------------------------------------------------ Actions
    def _on_scan_click(self):
        self.scan_btn.configure(state="disabled", text="Taranıyor...")

        async def _do_scan():
            try:
                desks = await self.controller.scan(timeout=6.0)
                self.after(0, lambda: self._apply_scan_results(desks))
            except Exception as e:
                self._cb_log(f"Tarama hatası: {e}")
            finally:
                self.after(0, lambda: self.scan_btn.configure(state="normal", text="Tara"))

        self.async_runner.submit(_do_scan())

    def _apply_scan_results(self, desks: List[DiscoveredDesk]):
        self.discovered.clear()
        labels = []
        for d in desks:
            lbl = self._format_device_label(d.name, d.address)
            self.discovered[d.address] = d
            labels.append(lbl)

        if labels:
            self.device_menu.configure(values=labels)
            self.device_var.set(labels[0])
        else:
            self._append_log("Yakında yayın yapan Linak cihazı bulunamadı.")

    def _on_connect_toggle(self):
        if self.controller.is_connected:
            self.async_runner.submit(self.controller.disconnect())
            return

        label = self.device_var.get()
        addr = self._extract_address(label)
        if not addr or ":" not in addr:
            self._append_log("Önce 'Tara' butonuna basıp bir Linak cihazı seçin.")
            return
        name = label.split("(", 1)[0].strip() if "(" in label else addr

        self.cfg["last_address"] = addr
        self.cfg["last_name"] = name
        save_config(self.cfg)

        use_cached = bool(self.cached_svc_var.get())
        self.async_runner.submit(
            self.controller.connect(
                addr, name=name, use_cached_services=use_cached
            )
        )

    def _on_manual_press(self, direction: str):
        self._is_moving_manual = True
        self.async_runner.submit(self.controller.start_manual_move(direction))

    def _on_manual_release(self):
        if self._is_moving_manual:
            self._is_moving_manual = False
            self.async_runner.submit(self.controller.stop())

    def _on_stop_click(self):
        self._is_moving_manual = False
        self.async_runner.submit(self.controller.stop())

    def _on_slider_change(self, val: float):
        rounded = round(val * 2) / 2.0
        self.target_val_label.configure(text=f"{rounded:.1f} cm")
        self.target_entry.delete(0, "end")
        self.target_entry.insert(0, f"{rounded:.1f}")

    def _on_go_target_click(self):
        try:
            target_cm = float(self.target_entry.get().replace(",", "."))
        except ValueError:
            self._append_log("Geçerli bir sayı girin (ör. 105.0).")
            return
        self.target_val_label.configure(text=f"{target_cm:.1f} cm")
        self.async_runner.submit(
            self.controller.move_to_height(
                target_cm, use_ref_input=bool(self.ref_input_var.get())
            )
        )

    def _on_preset_go(self, idx: int):
        preset = self.cfg["presets"][idx]
        target_cm = float(preset["height_cm"])
        self.target_val_label.configure(text=f"{target_cm:.1f} cm")
        self.target_entry.delete(0, "end")
        self.target_entry.insert(0, f"{target_cm:.1f}")
        self.async_runner.submit(
            self.controller.move_to_height(
                target_cm, use_ref_input=bool(self.ref_input_var.get())
            )
        )

    def _on_preset_save(self, idx: int):
        if self.current_height_cm is None:
            self._append_log("Konumu kaydetmek için önce masaya bağlanın.")
            return
        h = round(self.current_height_cm, 1)
        preset = self.cfg["presets"][idx]
        preset["height_cm"] = h
        save_config(self.cfg)
        self.preset_buttons[idx].configure(text=f"{preset['name']}  —  {h:.1f} cm")
        self._refresh_tray_menu()
        self._append_log(f"'{preset['name']}' konumu {h:.1f} cm olarak kaydedildi.")

    def _on_create_shortcut_click(self):
        if create_desktop_shortcut():
            self.cfg["shortcut_created"] = True
            save_config(self.cfg)
            self._append_log("Masaüstüne 'Linak Masa Kontrolü' kısayolu oluşturuldu.")
        else:
            self._append_log("Masaüstü kısayolu oluşturulamadı.")

    def _on_widget_checkbox_toggle(self):
        enabled = bool(self.widget_var.get())
        self.cfg["widget_enabled"] = enabled
        save_config(self.cfg)
        self._set_widget_visible(enabled)
        self._refresh_tray_menu()
        self._append_log(f"Mini widget {'açıldı' if enabled else 'kapatıldı'}.")

    def _on_save_settings(self):
        try:
            base = float(self.base_entry.get().replace(",", "."))
        except ValueError:
            self._append_log("Taban yüksekliği geçerli bir sayı olmalıdır.")
            return

        autostart = bool(self.autostart_var.get())
        self.cfg["base_height_cm"] = base
        self.cfg["min_height_cm"] = base
        self.cfg["max_height_cm"] = base + 65.0
        self.cfg["autostart"] = autostart
        self.cfg["widget_enabled"] = bool(self.widget_var.get())
        self.cfg["use_ref_input"] = bool(self.ref_input_var.get())
        self.cfg["use_cached_services"] = bool(self.cached_svc_var.get())
        save_config(self.cfg)

        ok_reg = set_windows_autostart(autostart)
        self.controller.base_height_cm = base
        self.target_slider.configure(from_=base, to=base + 65.0)
        reg_msg = "Açık" if (autostart and ok_reg) else ("Kapalı" if not autostart else "Kayıt hatası")
        self._append_log(
            f"Ayarlar kaydedildi (Taban: {base:.1f} cm, Otomatik Başlatma: {reg_msg})."
        )


if __name__ == "__main__":
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
    except Exception:
        pass
    _mutex = acquire_single_instance_mutex()
    if _mutex is None:
        sys.exit(0)
    start_min = "--minimized" in sys.argv or "--tray" in sys.argv
    app = LinakApp(start_minimized=start_min)
    app.mainloop()
