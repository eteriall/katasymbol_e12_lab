#!/usr/bin/env python3
import asyncio
import json
import os
import queue
import threading
import time
import traceback
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from bleak import BleakScanner
from PIL import Image, ImageTk, ImageFont
import qrcode

from katasymbol_e12 import (
    CMD_RETURN_MAT,
    CMD_STOP_PRINT,
    E12Ble,
    SERVICE_PATTERNS,
    build_data_frames,
    material_summary,
    prepare_print_transfers,
    printable_x_bounds,
    render_image,
    render_text,
)


GUI_LABEL_WIDTH_MM = 12
GUI_LABEL_LENGTH_MM = 40
GUI_DENSITY = 2
GUI_PRINTHEAD_WIDTH_DOTS = 96
GUI_FINAL_DATA_ACK = True
GUI_BUF_FULL_BEFORE_DATA = False
GUI_WAIT_AFTER_START = True
GUI_STOP_AFTER_TRANSFER = False
GUI_STOP_AFTER_TRANSFER_DELAY = 6.0
GUI_POLL_COMPLETION = False
GUI_IGNORE_RIBBON_END = True
GUI_FONT_FAMILY = "Arial"
GUI_FONT_SIZE = 32
STATE_PATH = Path(
    os.environ.get("KATASYMBOL_E12_STATE", str(Path.home() / ".katasymbol-e12" / "gui_state.json"))
)

FONT_DIRS = [
    Path("/System/Library/Fonts"),
    Path("/System/Library/Fonts/Supplemental"),
    Path("/Library/Fonts"),
    Path.home() / "Library/Fonts",
    Path("/usr/share/fonts"),
    Path("/usr/local/share/fonts"),
    Path.home() / ".local/share/fonts",
    Path.home() / ".fonts",
    Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts",
    Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "Microsoft/Windows/Fonts",
]


class AsyncWorker:
    def __init__(self, result_queue: queue.Queue):
        self.result_queue = result_queue

    def submit(self, task_id, name, coro_factory, on_success=None, on_error=None):
        def runner():
            try:
                result = asyncio.run(coro_factory())
            except Exception as exc:
                self.result_queue.put(("error", task_id, name, exc, traceback.format_exc(), on_error))
            else:
                self.result_queue.put(("success", task_id, name, result, None, on_success))

        threading.Thread(target=runner, daemon=True).start()


class E12Gui(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("KATASYMBOL E12 Lab Tool")
        self.geometry("1200x860")
        self.minsize(980, 760)

        self.result_queue = queue.Queue()
        self.worker = AsyncWorker(self.result_queue)
        self.next_task_id = 0
        self.active_task_ids = set()
        self.devices = []
        self.label_width_mm = GUI_LABEL_WIDTH_MM
        self.label_length_mm = GUI_LABEL_LENGTH_MM

        self.address_var = tk.StringVar()
        self.status_var = tk.StringVar(value="Idle")
        self.width_var = tk.IntVar(value=GUI_LABEL_WIDTH_MM)
        self.length_var = tk.IntVar(value=GUI_LABEL_LENGTH_MM)
        self.density_var = tk.IntVar(value=GUI_DENSITY)
        self.printhead_dots_var = tk.IntVar(value=GUI_PRINTHEAD_WIDTH_DOTS)
        self.final_ack_var = tk.BooleanVar(value=GUI_FINAL_DATA_ACK)
        self.buf_full_before_var = tk.BooleanVar(value=GUI_BUF_FULL_BEFORE_DATA)
        self.wait_after_start_var = tk.BooleanVar(value=GUI_WAIT_AFTER_START)
        self.stop_after_transfer_var = tk.BooleanVar(value=GUI_STOP_AFTER_TRANSFER)
        self.stop_delay_var = tk.DoubleVar(value=GUI_STOP_AFTER_TRANSFER_DELAY)
        self.poll_completion_var = tk.BooleanVar(value=GUI_POLL_COMPLETION)
        self.ignore_ribbon_end_var = tk.BooleanVar(value=GUI_IGNORE_RIBBON_END)
        self.rotation_var = tk.IntVar(value=0)
        self.use_image_var = tk.BooleanVar(value=False)
        self.image_path_var = tk.StringVar()
        self.text_var = tk.StringVar(value="E12")
        self.custom_qr_var = tk.BooleanVar(value=False)
        self.font_family_var = tk.StringVar(value=GUI_FONT_FAMILY)
        self.font_size_var = tk.IntVar(value=GUI_FONT_SIZE)
        self.preview_zoom_var = tk.DoubleVar(value=1.0)
        self.batch_prefix_var = tk.StringVar(value="COB-")
        self.batch_next_var = tk.IntVar(value=1)
        self.batch_include_text_var = tk.BooleanVar(value=True)
        self.batch_preview_photo = None
        self.preview_photo = None
        self.preview_after_id = None
        self.save_after_id = None
        self.font_file_index = self._build_font_file_index()
        if GUI_FONT_FAMILY not in self.font_file_index:
            self.font_family_var.set(next(iter(self.font_file_index)))

        self._build_ui()
        self._load_state()
        self._install_state_traces()
        self.update_preview()
        self.update_batch_preview()
        self.after(100, self._poll_results)

    def _build_ui(self):
        root = ttk.Frame(self, padding=12)
        root.pack(fill=tk.BOTH, expand=True)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(0, weight=1)

        self.tabs = ttk.Notebook(root)
        self.tabs.grid(row=0, column=0, sticky="nsew")

        self.devices_tab = ttk.Frame(self.tabs, padding=10)
        self.manual_tab = ttk.Frame(self.tabs, padding=10)
        self.batch_tab = ttk.Frame(self.tabs, padding=10)
        self.tabs.add(self.devices_tab, text="Devices")
        self.tabs.add(self.manual_tab, text="Manual Print")
        self.tabs.add(self.batch_tab, text="Batch QR")

        self._build_devices_tab()
        self._build_manual_tab()
        self._build_batch_tab()

        status = ttk.Frame(root)
        status.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        ttk.Label(status, textvariable=self.status_var).pack(side=tk.LEFT)

    def _build_devices_tab(self):
        self.devices_tab.columnconfigure(0, weight=1)
        self.devices_tab.rowconfigure(0, weight=1)
        self.devices_tab.rowconfigure(1, weight=1)

        device = ttk.LabelFrame(self.devices_tab, text="Device", padding=10)
        device.grid(row=0, column=0, sticky="nsew", pady=(0, 10))
        device.columnconfigure(0, weight=1)

        self.device_list = tk.Listbox(device, height=16, exportselection=False)
        self.device_list.grid(row=0, column=0, columnspan=5, sticky="nsew")
        self.device_list.bind("<<ListboxSelect>>", self._select_device)
        device.rowconfigure(0, weight=1)

        ttk.Label(device, text="Address").grid(row=1, column=0, sticky="w", pady=(8, 0))
        ttk.Entry(device, textvariable=self.address_var).grid(row=2, column=0, columnspan=5, sticky="ew", pady=(2, 8))

        self.scan_btn = ttk.Button(device, text="Scan", command=self.scan)
        self.scan_btn.grid(row=3, column=0, sticky="ew", padx=(0, 6))
        self.probe_btn = ttk.Button(device, text="Probe", command=self.probe)
        self.probe_btn.grid(row=3, column=1, sticky="ew", padx=(0, 6))
        self.stop_btn = ttk.Button(device, text="Stop Print", command=self.stop_print)
        self.stop_btn.grid(row=3, column=2, sticky="ew", padx=(0, 6))
        self.reset_btn = ttk.Button(device, text="Reset State", command=self.reset_state)
        self.reset_btn.grid(row=3, column=3, sticky="ew", padx=(0, 6))
        ttk.Button(device, text="Clear Log", command=self.clear_log).grid(row=3, column=4, sticky="ew")

        log_frame = ttk.LabelFrame(self.devices_tab, text="Log", padding=10)
        log_frame.grid(row=1, column=0, sticky="nsew")
        log_frame.rowconfigure(0, weight=1)
        log_frame.columnconfigure(0, weight=1)
        self.log_text = tk.Text(log_frame, wrap=tk.WORD, height=14)
        self.log_text.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(log_frame, command=self.log_text.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=scroll.set)

    def _build_manual_tab(self):
        self.manual_tab.columnconfigure(0, weight=1)
        self.manual_tab.columnconfigure(1, weight=1)
        self.manual_tab.rowconfigure(0, weight=1)

        settings = ttk.LabelFrame(self.manual_tab, text="Manual Settings", padding=10)
        settings.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        self._build_print_settings(settings, include_text=True, include_image=True)

        preview = ttk.LabelFrame(self.manual_tab, text="Preview", padding=10)
        preview.grid(row=0, column=1, sticky="nsew")
        self.preview_canvas = self._build_preview_panel(preview, self.schedule_preview_update, self.preview_zoom_out, self.preview_zoom_in)

        actions = ttk.LabelFrame(self.manual_tab, text="Actions", padding=10)
        actions.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(10, 0))
        actions.columnconfigure((0, 1, 2), weight=1)
        self.dry_btn = ttk.Button(actions, text="Dry Run", command=self.dry_run)
        self.dry_btn.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        self.test_btn = ttk.Button(actions, text="Print Test", command=self.print_test)
        self.test_btn.grid(row=0, column=1, sticky="ew", padx=(0, 8))
        self.print_btn = ttk.Button(actions, text="Print Current", command=self.print_current)
        self.print_btn.grid(row=0, column=2, sticky="ew")

    def _build_batch_tab(self):
        self.batch_tab.columnconfigure(0, weight=1)
        self.batch_tab.columnconfigure(1, weight=1)
        self.batch_tab.rowconfigure(0, weight=1)

        left = ttk.Frame(self.batch_tab)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        left.columnconfigure(0, weight=1)

        batch = ttk.LabelFrame(left, text="Batch QR", padding=10)
        batch.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        batch.columnconfigure(1, weight=1)
        ttk.Label(batch, text="Prefix").grid(row=0, column=0, sticky="w")
        ttk.Entry(batch, textvariable=self.batch_prefix_var).grid(row=0, column=1, sticky="ew", padx=(8, 0))
        ttk.Label(batch, text="Next #").grid(row=1, column=0, sticky="w", pady=(8, 0))
        ttk.Spinbox(batch, from_=1, to=999999, textvariable=self.batch_next_var, width=10).grid(row=1, column=1, sticky="w", padx=(8, 0), pady=(8, 0))
        ttk.Checkbutton(batch, text="Print value text under QR", variable=self.batch_include_text_var).grid(row=2, column=0, columnspan=2, sticky="w", pady=(8, 0))
        self.batch_print_btn = ttk.Button(batch, text="Print Next QR", command=self.print_next_qr)
        self.batch_print_btn.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(10, 0))

        settings = ttk.LabelFrame(left, text="Batch Print Settings", padding=10)
        settings.grid(row=1, column=0, sticky="ew")
        self._build_print_settings(settings, include_text=False, include_image=False)

        preview = ttk.LabelFrame(self.batch_tab, text="QR Preview", padding=10)
        preview.grid(row=0, column=1, sticky="nsew")
        self.batch_preview_canvas = self._build_preview_panel(preview, self.schedule_preview_update, self.preview_zoom_out, self.preview_zoom_in)

    def _build_preview_panel(self, parent, on_configure, zoom_out, zoom_in):
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(0, weight=1)
        frame = ttk.Frame(parent)
        frame.grid(row=0, column=0, sticky="nsew")
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        canvas = tk.Canvas(frame, height=520, bg="#f4f4f4", highlightthickness=1, highlightbackground="#c8c8c8")
        canvas.grid(row=0, column=0, columnspan=4, sticky="nsew")
        canvas.bind("<Configure>", lambda _event: on_configure())
        ttk.Button(frame, text="-", width=3, command=zoom_out).grid(row=1, column=1, sticky="e", pady=(6, 0))
        ttk.Label(frame, textvariable=self.preview_zoom_var).grid(row=1, column=2, padx=8, pady=(6, 0))
        ttk.Button(frame, text="+", width=3, command=zoom_in).grid(row=1, column=3, sticky="w", pady=(6, 0))
        return canvas

    def _build_print_settings(self, settings, include_text, include_image):
        settings.columnconfigure(1, weight=1)
        settings.columnconfigure(3, weight=1)
        row = 0
        if include_text:
            ttk.Label(settings, text="Text / QR data").grid(row=row, column=0, sticky="w")
            self.text_input = tk.Text(settings, height=4, width=28, wrap=tk.NONE, undo=True)
            self.text_input.grid(row=row, column=1, columnspan=3, sticky="ew", padx=(8, 0))
            self.text_input.insert("1.0", self.text_var.get())
            self.text_input.edit_modified(False)
            self.text_input.bind("<<Modified>>", self._text_edited)
            self.text_var.trace_add("write", self._sync_text_input)
            row += 1
            ttk.Checkbutton(settings, text="Custom QR", variable=self.custom_qr_var, command=lambda: self.use_image_var.set(False)).grid(row=row, column=0, columnspan=4, sticky="w", pady=(8, 0))
            row += 1

            font_families = sorted(self.font_file_index)
            ttk.Label(settings, text="Font").grid(row=row, column=0, sticky="w", pady=(8, 0))
            ttk.Combobox(settings, textvariable=self.font_family_var, values=font_families, state="readonly").grid(row=row, column=1, sticky="ew", padx=(8, 0), pady=(8, 0))
            ttk.Label(settings, text="Size (px)").grid(row=row, column=2, sticky="e", pady=(8, 0))
            ttk.Spinbox(settings, from_=6, to=120, textvariable=self.font_size_var, width=8).grid(row=row, column=3, sticky="w", padx=(8, 0), pady=(8, 0))
            row += 1

        if include_image:
            ttk.Checkbutton(settings, text="Use image", variable=self.use_image_var, command=lambda: self.custom_qr_var.set(False)).grid(row=row, column=0, sticky="w", pady=(8, 0))
            ttk.Entry(settings, textvariable=self.image_path_var).grid(row=row, column=1, columnspan=2, sticky="ew", padx=(8, 6), pady=(8, 0))
            ttk.Button(settings, text="Browse", command=self.browse_image).grid(row=row, column=3, sticky="ew", pady=(8, 0))
            row += 1

        ttk.Label(settings, text="Strip width mm").grid(row=row, column=0, sticky="w", pady=(10, 0))
        ttk.Spinbox(settings, from_=6, to=48, textvariable=self.width_var, width=8).grid(row=row, column=1, sticky="w", padx=(8, 0), pady=(10, 0))
        ttk.Label(settings, text="Strip length mm").grid(row=row, column=2, sticky="e", pady=(10, 0))
        ttk.Spinbox(settings, from_=10, to=300, textvariable=self.length_var, width=8).grid(row=row, column=3, sticky="w", padx=(8, 0), pady=(10, 0))
        row += 1

        ttk.Label(settings, text="Density").grid(row=row, column=0, sticky="w", pady=(10, 0))
        ttk.Scale(settings, from_=1, to=15, variable=self.density_var, orient=tk.HORIZONTAL).grid(row=row, column=1, columnspan=2, sticky="ew", padx=(8, 8), pady=(10, 0))
        ttk.Label(settings, textvariable=self.density_var).grid(row=row, column=3, sticky="w", pady=(10, 0))
        row += 1

        ttk.Label(settings, text="Printhead dots").grid(row=row, column=0, sticky="w", pady=(10, 0))
        ttk.Spinbox(settings, from_=8, to=384, increment=8, textvariable=self.printhead_dots_var, width=8).grid(row=row, column=1, sticky="w", padx=(8, 0), pady=(10, 0))
        ttk.Label(settings, text="Rotation").grid(row=row, column=2, sticky="e", pady=(10, 0))
        ttk.Combobox(settings, textvariable=self.rotation_var, values=(0, 90, 180, 270), width=7, state="readonly").grid(row=row, column=3, sticky="w", padx=(8, 0), pady=(10, 0))
        row += 1

        ttk.Checkbutton(settings, text="Drain final data ack", variable=self.final_ack_var).grid(row=row, column=0, columnspan=2, sticky="w", pady=(10, 0))
        ttk.Checkbutton(settings, text="Send BUF_FULL before data", variable=self.buf_full_before_var).grid(row=row, column=2, columnspan=2, sticky="w", pady=(10, 0))
        row += 1
        ttk.Checkbutton(settings, text="Poll/wait after START_PRINT", variable=self.wait_after_start_var).grid(row=row, column=0, columnspan=2, sticky="w", pady=(6, 0))
        ttk.Checkbutton(settings, text="Send STOP_PRINT after transfer", variable=self.stop_after_transfer_var).grid(row=row, column=2, columnspan=2, sticky="w", pady=(6, 0))
        row += 1
        ttk.Label(settings, text="Delay s").grid(row=row, column=0, sticky="w", pady=(6, 0))
        ttk.Spinbox(settings, from_=0, to=30, increment=0.05, textvariable=self.stop_delay_var, width=8).grid(row=row, column=1, sticky="w", padx=(8, 0), pady=(6, 0))
        ttk.Checkbutton(settings, text="Poll completion after transfer", variable=self.poll_completion_var).grid(row=row, column=2, columnspan=2, sticky="w", pady=(6, 0))
        row += 1
        ttk.Checkbutton(settings, text="Ignore ribbon_end status", variable=self.ignore_ribbon_end_var).grid(row=row, column=0, columnspan=2, sticky="w", pady=(6, 0))

    def log(self, message):
        stamp = time.strftime("%H:%M:%S")
        self.log_text.insert(tk.END, f"[{stamp}] {message}\n")
        self.log_text.see(tk.END)
        self._save_state()

    def clear_log(self):
        self.log_text.delete("1.0", tk.END)
        self._save_state()

    def _state_dict(self):
        return {
            "devices": self.devices,
            "address": self.address_var.get(),
            "label_width_mm": self.label_width_mm,
            "label_length_mm": self.label_length_mm,
            "settings": {
                "width_mm": int(self.width_var.get()),
                "length_mm": int(self.length_var.get()),
                "density": int(self.density_var.get()),
                "printhead_dots": int(self.printhead_dots_var.get()),
                "rotation": int(self.rotation_var.get()),
                "final_ack": bool(self.final_ack_var.get()),
                "buf_full_before": bool(self.buf_full_before_var.get()),
                "wait_after_start": bool(self.wait_after_start_var.get()),
                "stop_after_transfer": bool(self.stop_after_transfer_var.get()),
                "stop_delay": float(self.stop_delay_var.get()),
                "poll_completion": bool(self.poll_completion_var.get()),
                "ignore_ribbon_end": bool(self.ignore_ribbon_end_var.get()),
                "use_image": bool(self.use_image_var.get()),
                "image_path": self.image_path_var.get(),
                "text": self.text_var.get(),
                "custom_qr": bool(self.custom_qr_var.get()),
                "font_family": self.font_family_var.get(),
                "font_size": int(self.font_size_var.get()),
                "preview_zoom": float(self.preview_zoom_var.get()),
                "batch_prefix": self.batch_prefix_var.get(),
                "batch_next": int(self.batch_next_var.get()),
                "batch_include_text": bool(self.batch_include_text_var.get()),
            },
            "log": self.log_text.get("1.0", tk.END).rstrip(),
        }

    def _save_state(self, *_args):
        if not hasattr(self, "log_text"):
            return
        try:
            STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
            STATE_PATH.write_text(json.dumps(self._state_dict(), indent=2), encoding="utf-8")
        except Exception:
            pass

    def _load_state(self):
        if not STATE_PATH.exists():
            return
        try:
            state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except Exception:
            return

        self.devices = state.get("devices", []) if isinstance(state.get("devices", []), list) else []
        self.device_list.delete(0, tk.END)
        for row in self.devices:
            mark = "*" if row.get("candidate") else " "
            services = ",".join(row.get("uuids", []))
            self.device_list.insert(tk.END, f"{mark} {row.get('address', '')}  {row.get('name', '')}  {services}")
        if self.devices:
            self.scan_btn.configure(text="Rescan")

        self.address_var.set(state.get("address", ""))
        self.label_width_mm = int(state.get("label_width_mm") or GUI_LABEL_WIDTH_MM)
        self.label_length_mm = int(state.get("label_length_mm") or GUI_LABEL_LENGTH_MM)

        settings = state.get("settings", {})
        self.width_var.set(int(settings.get("width_mm", self.label_width_mm)))
        self.length_var.set(int(settings.get("length_mm", self.label_length_mm)))
        self.density_var.set(int(settings.get("density", GUI_DENSITY)))
        self.printhead_dots_var.set(int(settings.get("printhead_dots", GUI_PRINTHEAD_WIDTH_DOTS)))
        self.rotation_var.set(int(settings.get("rotation", 0)))
        self.final_ack_var.set(bool(settings.get("final_ack", GUI_FINAL_DATA_ACK)))
        self.buf_full_before_var.set(bool(settings.get("buf_full_before", GUI_BUF_FULL_BEFORE_DATA)))
        self.wait_after_start_var.set(bool(settings.get("wait_after_start", GUI_WAIT_AFTER_START)))
        self.stop_after_transfer_var.set(bool(settings.get("stop_after_transfer", GUI_STOP_AFTER_TRANSFER)))
        self.stop_delay_var.set(float(settings.get("stop_delay", GUI_STOP_AFTER_TRANSFER_DELAY)))
        self.poll_completion_var.set(bool(settings.get("poll_completion", GUI_POLL_COMPLETION)))
        self.ignore_ribbon_end_var.set(bool(settings.get("ignore_ribbon_end", GUI_IGNORE_RIBBON_END)))
        self.use_image_var.set(bool(settings.get("use_image", False)))
        self.image_path_var.set(settings.get("image_path", ""))
        self.text_var.set(settings.get("text", "E12"))
        self.custom_qr_var.set(bool(settings.get("custom_qr", False)))
        self.font_family_var.set(settings.get("font_family", GUI_FONT_FAMILY))
        if self.font_family_var.get() not in self.font_file_index:
            self.font_family_var.set(next(iter(self.font_file_index)))
        self.font_size_var.set(int(settings.get("font_size", GUI_FONT_SIZE)))
        self.preview_zoom_var.set(float(settings.get("preview_zoom", 1.0)))
        self.batch_prefix_var.set(settings.get("batch_prefix", "COB-"))
        self.batch_next_var.set(int(settings.get("batch_next", 1)))
        self.batch_include_text_var.set(bool(settings.get("batch_include_text", True)))

        saved_log = state.get("log", "")
        if saved_log:
            self.log_text.insert("1.0", saved_log + "\n")
            self.log_text.see(tk.END)

    def _install_state_traces(self):
        vars_to_trace = [
            self.address_var,
            self.width_var,
            self.length_var,
            self.density_var,
            self.printhead_dots_var,
            self.rotation_var,
            self.final_ack_var,
            self.buf_full_before_var,
            self.wait_after_start_var,
            self.stop_after_transfer_var,
            self.stop_delay_var,
            self.poll_completion_var,
            self.ignore_ribbon_end_var,
            self.use_image_var,
            self.image_path_var,
            self.text_var,
            self.custom_qr_var,
            self.font_family_var,
            self.font_size_var,
            self.preview_zoom_var,
            self.batch_prefix_var,
            self.batch_next_var,
            self.batch_include_text_var,
        ]
        for var in vars_to_trace:
            var.trace_add("write", self._on_setting_changed)

    def _on_setting_changed(self, *_args):
        self.schedule_save_state()
        self.schedule_preview_update()

    def _text_edited(self, _event=None):
        if self.text_input.edit_modified():
            self.text_var.set(self.text_input.get("1.0", "end-1c"))
            self.text_input.edit_modified(False)

    def _sync_text_input(self, *_args):
        value = self.text_var.get()
        if self.text_input.get("1.0", "end-1c") != value:
            self.text_input.delete("1.0", tk.END)
            self.text_input.insert("1.0", value)
            self.text_input.edit_modified(False)

    def schedule_save_state(self):
        if self.save_after_id:
            self.after_cancel(self.save_after_id)
        self.save_after_id = self.after(350, self._run_scheduled_save)

    def _run_scheduled_save(self):
        self.save_after_id = None
        self._save_state()

    def schedule_preview_update(self):
        if self.preview_after_id:
            self.after_cancel(self.preview_after_id)
        self.preview_after_id = self.after(150, self._run_preview_updates)

    def _run_preview_updates(self):
        self.preview_after_id = None
        self.update_preview()
        self.update_batch_preview()

    def preview_zoom_in(self):
        self.preview_zoom_var.set(round(min(6.0, float(self.preview_zoom_var.get()) * 1.25), 2))

    def preview_zoom_out(self):
        self.preview_zoom_var.set(round(max(0.25, float(self.preview_zoom_var.get()) / 1.25), 2))

    def set_busy(self, label=None):
        busy = bool(self.active_task_ids)
        if label:
            self.status_var.set(label)
        elif not busy:
            self.status_var.set("Idle")
        buttons = [self.scan_btn, self.probe_btn, self.dry_btn, self.test_btn, self.print_btn, self.reset_btn]
        if hasattr(self, "batch_print_btn"):
            buttons.append(self.batch_print_btn)
        for button in buttons:
            button.configure(state=tk.DISABLED if busy else tk.NORMAL)
        self.stop_btn.configure(state=tk.NORMAL if self.address_var.get().strip() else tk.DISABLED)

    def submit(self, name, coro_factory, on_success=None, on_error=None):
        self.next_task_id += 1
        task_id = self.next_task_id
        self.active_task_ids.add(task_id)
        self.set_busy(name)
        self.log(f"{name} started")
        self.worker.submit(task_id, name, coro_factory, on_success, on_error)

    def _poll_results(self):
        while True:
            try:
                kind, task_id, name, value, tb, callback = self.result_queue.get_nowait()
            except queue.Empty:
                break
            if kind == "log":
                self.log(str(value))
                continue
            if task_id not in self.active_task_ids:
                self.log(f"{name} result ignored")
                continue
            self.active_task_ids.discard(task_id)
            self.set_busy()
            if kind == "success":
                self.log(f"{name} finished")
                if callback:
                    callback(value)
            else:
                self.log(f"{name} failed: {value}")
                self.log(tb.rstrip())
                if callback:
                    callback(value)
                messagebox.showerror(name, str(value))
        self.after(100, self._poll_results)

    def cancel_active_tasks(self):
        if self.active_task_ids:
            count = len(self.active_task_ids)
            self.active_task_ids.clear()
            self.set_busy()
            self.log(f"cancelled {count} active task result(s)")

    def _select_device(self, _event=None):
        selection = self.device_list.curselection()
        if not selection:
            return
        address = self.devices[selection[0]]["address"]
        self.address_var.set(address)
        self.stop_btn.configure(state=tk.NORMAL)
        self._save_state()

    def _current_address(self):
        address = self.address_var.get().strip()
        if not address:
            raise ValueError("Select or enter a BLE address first.")
        return address

    def _current_label_image(self):
        return self._rotated_label_image()

    def _base_label_image(self):
        width = int(self.width_var.get())
        length = int(self.length_var.get())
        if self.use_image_var.get():
            path = self.image_path_var.get().strip()
            if not path:
                raise ValueError("Choose an image path or disable Use image.")
            return render_image(path, width, length)
        text = self.text_var.get()
        if not text.strip():
            raise ValueError("Enter label text.")
        return render_text(text, width, length, self._selected_font_path(), int(self.font_size_var.get()), self._selected_font_index())

    def _selected_font_path(self):
        return self.font_file_index[self.font_family_var.get()][0]

    def _selected_font_index(self):
        return self.font_file_index[self.font_family_var.get()][1]

    def _build_font_file_index(self):
        index = {}
        suffixes = {".ttf", ".ttc", ".otf"}
        seen = set()
        for directory in FONT_DIRS:
            if not directory.exists():
                continue
            for root, _dirs, files in os.walk(directory):
                for filename in files:
                    path = Path(root) / filename
                    if path.suffix.lower() not in suffixes:
                        continue
                    if path in seen:
                        continue
                    seen.add(path)
                    face = 0
                    while True:
                        try:
                            font = ImageFont.truetype(str(path), 16, index=face)
                        except OSError:
                            break
                        family, style = font.getname()
                        name = family if style.lower() in ("regular", "normal", "roman", "book") else f"{family} {style}"
                        index.setdefault(name, (str(path), face))
                        if path.suffix.lower() != ".ttc":
                            break
                        face += 1
        return dict(sorted(index.items())) or {"Default": (None, 0)}

    def _rotated_label_image(self):
        rotation = int(self.rotation_var.get()) % 360
        if self.custom_qr_var.get():
            return self._custom_qr_image(rotation)
        if not self.use_image_var.get():
            return self._rotated_text_image(rotation)

        image = self._base_label_image()
        if rotation == 0:
            return image
        mask = image.point(lambda p: 255 if p < 250 else 0, mode="L")
        bbox = mask.getbbox()
        if not bbox:
            return image

        content = image.crop(bbox)
        content = content.rotate(-rotation, expand=True, fillcolor=255)

        if content.width > image.width or content.height > image.height:
            scale = min(image.width / content.width, image.height / content.height)
            new_size = (max(1, int(content.width * scale)), max(1, int(content.height * scale)))
            content = content.resize(new_size, Image.Resampling.LANCZOS)

        out = Image.new("L", image.size, 255)
        x = (out.width - content.width) // 2
        y = (out.height - content.height) // 2
        out.paste(content, (x, y))
        return out

    def _rotated_text_image(self, rotation):
        width = int(self.width_var.get())
        length = int(self.length_var.get())
        text = self.text_var.get()
        if not text.strip():
            raise ValueError("Enter label text.")

        if rotation in (90, 270):
            source = render_text(text, length, width, self._selected_font_path(), int(self.font_size_var.get()), self._selected_font_index())
        else:
            source = render_text(text, width, length, self._selected_font_path(), int(self.font_size_var.get()), self._selected_font_index())

        if rotation == 0:
            return source
        return source.rotate(-rotation, expand=True, fillcolor=255)

    def update_preview(self):
        if not hasattr(self, "preview_canvas"):
            return
        try:
            image = self._rotated_label_image()
        except Exception as exc:
            self._draw_preview_error(self.preview_canvas, str(exc))
            return
        self._draw_preview_image(self.preview_canvas, image)

    def update_batch_preview(self):
        if not hasattr(self, "batch_preview_canvas"):
            return
        try:
            image = self._batch_label_image()
        except Exception:
            self._draw_preview_error(self.batch_preview_canvas)
            return
        self._draw_preview_image(self.batch_preview_canvas, image)

    def _draw_preview_error(self, canvas, message="Preview unavailable"):
        cw = max(1, canvas.winfo_width())
        ch = max(1, canvas.winfo_height())
        canvas.delete("all")
        canvas.create_text(cw // 2, ch // 2, text=message, fill="#666", width=max(1, cw - 20))

    def _custom_qr_image(self, rotation):
        value = self.text_var.get()
        if not value.strip():
            raise ValueError("Enter QR data.")
        width = int(self.width_var.get()) * 8
        height = int(self.length_var.get()) * 8
        qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, border=4, box_size=1)
        qr.add_data(value)
        qr.make(fit=True)
        modules = qr.make_image(fill_color="black", back_color="white").convert("L")
        scale = min(width, height) // modules.width
        if scale < 1:
            raise ValueError("QR data is too long for this label. Shorten it or increase strip width.")
        code = modules.resize((modules.width * scale, modules.height * scale), Image.Resampling.NEAREST)
        code = code.rotate(-rotation, expand=True, fillcolor=255)
        canvas = Image.new("L", (width, height), 255)
        canvas.paste(code, ((width - code.width) // 2, (height - code.height) // 2))
        return canvas

    def _draw_preview_image(self, canvas, image):
        canvas.delete("all")
        cw = max(1, canvas.winfo_width())
        ch = max(1, canvas.winfo_height())

        pad = 10
        available_w = max(1, cw - 2 * pad)
        available_h = max(1, ch - 2 * pad)
        scale = min(available_w / image.width, available_h / image.height) * float(self.preview_zoom_var.get())
        preview_size = (max(1, int(image.width * scale)), max(1, int(image.height * scale)))
        left, right = printable_x_bounds(image.width, int(self.printhead_dots_var.get()))
        clipped = right - left < image.width
        preview = image.convert("RGB")
        if clipped:
            preview.paste("#ddd", (0, 0, left, image.height))
            preview.paste("#ddd", (right, 0, image.width, image.height))
        preview = preview.resize(preview_size, Image.Resampling.NEAREST)
        photo = ImageTk.PhotoImage(preview)
        if canvas is getattr(self, "batch_preview_canvas", None):
            self.batch_preview_photo = photo
        else:
            self.preview_photo = photo
        x = (cw - preview_size[0]) // 2
        y = (ch - preview_size[1]) // 2
        canvas.create_rectangle(x - 1, y - 1, x + preview_size[0] + 1, y + preview_size[1] + 1, outline="#222")
        canvas.create_image(x, y, image=photo, anchor="nw")
        geometry = f"{image.width} x {image.height} px ({int(self.width_var.get())}mm strip width, {int(self.length_var.get())}mm strip length)"
        if clipped:
            geometry += f"\nPrintable width: {right - left} dots"
        canvas.create_text(
            8,
            8,
            text=geometry,
            anchor="nw",
            fill="#555",
        )

    def _batch_value(self):
        return f"{self.batch_prefix_var.get()}{int(self.batch_next_var.get())}"

    def _rotate_content_on_canvas(self, image, rotation):
        if rotation == 0:
            return image
        mask = image.point(lambda p: 255 if p < 250 else 0, mode="L")
        bbox = mask.getbbox()
        if not bbox:
            return image
        content = image.crop(bbox).rotate(-rotation, expand=True, fillcolor=255)
        if content.width > image.width or content.height > image.height:
            scale = min(image.width / content.width, image.height / content.height)
            new_size = (max(1, int(content.width * scale)), max(1, int(content.height * scale)))
            content = content.resize(new_size, Image.Resampling.LANCZOS)
        out = Image.new("L", image.size, 255)
        out.paste(content, ((out.width - content.width) // 2, (out.height - content.height) // 2))
        return out

    def _batch_label_image(self):
        value = self._batch_value()
        width_px = int(self.width_var.get()) * 8
        length_px = int(self.length_var.get()) * 8
        canvas = Image.new("L", (width_px, length_px), 255)

        qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, border=2, box_size=10)
        qr.add_data(value)
        qr.make(fit=True)
        qr_img = qr.make_image(fill_color="black", back_color="white").convert("L")

        text_h = 0
        if self.batch_include_text_var.get():
            text_h = max(12, min(32, length_px // 6))
        max_qr = max(1, min(width_px, length_px - text_h - 4))
        qr_img = qr_img.resize((max_qr, max_qr), Image.Resampling.NEAREST)
        x = (width_px - qr_img.width) // 2
        y = max(0, (length_px - qr_img.height - text_h) // 2)
        canvas.paste(qr_img, (x, y))

        if self.batch_include_text_var.get():
            from PIL import ImageDraw, ImageFont

            draw = ImageDraw.Draw(canvas)
            font_path = self._selected_font_path()
            try:
                font = ImageFont.truetype(font_path, text_h, index=self._selected_font_index()) if font_path else ImageFont.load_default(size=text_h)
            except OSError:
                font = ImageFont.load_default(size=text_h)
            bbox = draw.textbbox((0, 0), value, font=font)
            tx = (width_px - (bbox[2] - bbox[0])) // 2
            ty = y + qr_img.height + 2
            draw.text((tx, ty), value, fill=0, font=font)

        return self._rotate_content_on_canvas(canvas, int(self.rotation_var.get()) % 360)

    def browse_image(self):
        path = filedialog.askopenfilename(
            title="Choose label image",
            filetypes=[("Images", "*.png *.jpg *.jpeg *.bmp *.gif *.tif *.tiff"), ("All files", "*.*")],
        )
        if path:
            self.image_path_var.set(path)
            self.custom_qr_var.set(False)
            self.use_image_var.set(True)
            self._save_state()

    def scan(self):
        async def run():
            devices = await asyncio.wait_for(BleakScanner.discover(timeout=8, return_adv=True), timeout=15)
            rows = []
            for device, adv in devices.values():
                name = device.name or adv.local_name or ""
                uuids = [u.lower() for u in adv.service_uuids]
                matched = any(u in SERVICE_PATTERNS for u in uuids)
                looks_like = bool(name and name[0] in "TGD" and len(name) >= 3 and name[1:3].isdigit())
                if matched or name:
                    rows.append({"address": device.address, "name": name, "uuids": uuids, "candidate": matched or looks_like})
            rows.sort(key=lambda r: (not r["candidate"], r["name"], r["address"]))
            return rows

        def done(rows):
            self.devices = rows
            self.device_list.delete(0, tk.END)
            for row in rows:
                mark = "*" if row["candidate"] else " "
                services = ",".join(row["uuids"])
                self.device_list.insert(tk.END, f"{mark} {row['address']}  {row['name']}  {services}")
            self.log(f"scan found {len(rows)} named devices")
            self.scan_btn.configure(text="Rescan")
            self._save_state()

        self.submit("Scan", run, done)

    def probe(self):
        address = self._current_address()

        async def run():
            async with E12Ble(address) as printer:
                ok = await printer.check()
                status = await printer.status()
                mat_resp = await printer.command(CMD_RETURN_MAT, require=True)
                return {
                    "notify": str(printer.notify_char),
                    "write": str(printer.write_char),
                    "check": ok,
                    "status": status,
                    "material": material_summary(mat_resp or b""),
                }

        def done(result):
            self.log(f"notify={result['notify']} write={result['write']}")
            self.log(f"check={result['check']}")
            self.log(f"status={result['status']}")
            self.log(f"material={result['material']}")
            e12_material = result["material"].get("e12_candidate", {})
            width = e12_material.get("width_mm")
            height = e12_material.get("height_mm")
            if isinstance(width, int) and width > 0 and isinstance(height, int) and height > 0:
                self.label_width_mm = width
                self.label_length_mm = height
                self.width_var.set(width)
                self.length_var.set(height)
                self.log(f"using label geometry {width}mm x {height}mm")
                self._save_state()

        self.submit("Probe", run, done)

    def dry_run(self):
        try:
            image = self._current_label_image()
            transfers = prepare_print_transfers(image, int(self.density_var.get()), int(self.printhead_dots_var.get()))
            compressed, _ = transfers[0]
            frames = [frame for block, _ in transfers for frame in build_data_frames(block)]
        except Exception as exc:
            messagebox.showerror("Dry Run", str(exc))
            return
        self.log(
            str(
                {
                    "image_px": image.size,
                    "label_mm": (int(self.width_var.get()), int(self.length_var.get())),
                    "printhead_dots": int(self.printhead_dots_var.get()),
                    "density": int(self.density_var.get()),
                    "rotation": int(self.rotation_var.get()),
                    "font_family": self.font_family_var.get(),
                    "font_size": int(self.font_size_var.get()),
                    "compressed_bytes": sum(len(block) for block, _ in transfers),
                    "buffer_speeds": [speed for _, speed in transfers],
                    "data_frames": len(frames),
                    "lzma_header": compressed[:13].hex(" "),
                    "first_frame_prefix": frames[0][:16].hex(" ") if frames else "",
                }
            )
        )

    def print_test(self):
        self.text_var.set("E12")
        self.custom_qr_var.set(False)
        self.use_image_var.set(False)
        self.print_current()

    def print_current(self):
        try:
            address = self._current_address()
            image = self._current_label_image()
        except Exception as exc:
            messagebox.showerror("Print", str(exc))
            return
        density = int(self.density_var.get())
        printhead_dots = int(self.printhead_dots_var.get())
        final_ack = bool(self.final_ack_var.get())
        buf_full_before = bool(self.buf_full_before_var.get())
        wait_after_start = bool(self.wait_after_start_var.get())
        stop_after_transfer = bool(self.stop_after_transfer_var.get())
        stop_delay = float(self.stop_delay_var.get())
        poll_completion = bool(self.poll_completion_var.get())
        ignore_ribbon_end = bool(self.ignore_ribbon_end_var.get())
        rotation = int(self.rotation_var.get())
        transfers = prepare_print_transfers(image, density, printhead_dots)
        self.log(
            f"prepared {len(transfers)} print buffer(s), "
            f"label={int(self.width_var.get())}x{int(self.length_var.get())}mm, "
            f"density={density}, printhead_dots={printhead_dots}, rotation={rotation}, "
            f"font={self.font_family_var.get()}:{int(self.font_size_var.get())}, "
            f"final_ack={final_ack}, buf_full_before={buf_full_before}, "
            f"wait_after_start={wait_after_start}, stop_after_transfer={stop_after_transfer}, "
            f"stop_delay={stop_delay}, poll_completion={poll_completion}, "
            f"ignore_ribbon_end={ignore_ribbon_end}"
        )

        async def run():
            async with E12Ble(address) as printer:
                try:
                    self.result_queue.put(("log", None, "Print", "connected; sending job", None, None))
                    def progress(message):
                        self.result_queue.put(("log", None, "Print", message, None, None))

                    await printer.print_compressed(
                        *transfers[0],
                        remaining_transfers=transfers[1:],
                        final_data_ack=final_ack,
                        buf_full_before_data=buf_full_before,
                        wait_after_start=wait_after_start,
                        stop_after_transfer=stop_after_transfer,
                        stop_after_transfer_delay=stop_delay,
                        poll_completion=poll_completion,
                        ignore_ribbon_end=ignore_ribbon_end,
                        progress=progress,
                    )
                    self.result_queue.put(("log", None, "Print", "printer reported completion" if poll_completion else "print data sent", None, None))
                except Exception:
                    self.result_queue.put(("log", None, "Print", "print failed; attempting STOP_PRINT", None, None))
                    try:
                        await printer.command(CMD_STOP_PRINT)
                    except Exception:
                        pass
                    raise

        self.submit("Print", run)

    def print_next_qr(self):
        address = self._current_address()
        value = self._batch_value()
        image = self._batch_label_image()
        density = int(self.density_var.get())
        printhead_dots = int(self.printhead_dots_var.get())
        final_ack = bool(self.final_ack_var.get())
        buf_full_before = bool(self.buf_full_before_var.get())
        wait_after_start = bool(self.wait_after_start_var.get())
        stop_after_transfer = bool(self.stop_after_transfer_var.get())
        stop_delay = float(self.stop_delay_var.get())
        poll_completion = bool(self.poll_completion_var.get())
        ignore_ribbon_end = bool(self.ignore_ribbon_end_var.get())
        transfers = prepare_print_transfers(image, density, printhead_dots)
        self.log(
            f"prepared QR {value}: {len(transfers)} print buffer(s), "
            f"label={int(self.width_var.get())}x{int(self.length_var.get())}mm, "
            f"density={density}, printhead_dots={printhead_dots}, rotation={int(self.rotation_var.get())}"
        )

        async def run():
            async with E12Ble(address) as printer:
                try:
                    self.result_queue.put(("log", None, "Batch QR", f"connected; printing {value}", None, None))

                    def progress(message):
                        self.result_queue.put(("log", None, "Batch QR", message, None, None))

                    await printer.print_compressed(
                        *transfers[0],
                        remaining_transfers=transfers[1:],
                        final_data_ack=final_ack,
                        buf_full_before_data=buf_full_before,
                        wait_after_start=wait_after_start,
                        stop_after_transfer=stop_after_transfer,
                        stop_after_transfer_delay=stop_delay,
                        poll_completion=poll_completion,
                        ignore_ribbon_end=ignore_ribbon_end,
                        progress=progress,
                    )
                    return value
                except Exception:
                    self.result_queue.put(("log", None, "Batch QR", "print failed; attempting STOP_PRINT", None, None))
                    try:
                        await printer.command(CMD_STOP_PRINT)
                    except Exception:
                        pass
                    raise

        def done(_printed_value):
            self.batch_next_var.set(int(self.batch_next_var.get()) + 1)
            self.log(f"Batch QR printed {value}; next is {self._batch_value()}")
            self._save_state()
            self.update_batch_preview()

        self.submit("Batch QR", run, done)

    def stop_print(self):
        self.cancel_active_tasks()
        address = self.address_var.get().strip()
        if not address:
            self.log("no address selected; active task cancellation only")
            return

        async def run():
            async with E12Ble(address) as printer:
                return await printer.command(CMD_STOP_PRINT)

        def done(resp):
            self.log(f"STOP_PRINT response={resp.hex(' ') if resp else None}")

        self.submit("Stop Print", run, done)

    def reset_state(self):
        address = self._current_address()

        async def run():
            async with E12Ble(address) as printer:
                stop_resp = await printer.command(CMD_STOP_PRINT)
                status = await printer.status()
                return stop_resp, status

        def done(result):
            stop_resp, status = result
            self.log(f"RESET STOP_PRINT response={stop_resp.hex(' ') if stop_resp else None}")
            self.log(f"RESET status={status}")

        self.submit("Reset State", run, done)


def main():
    app = E12Gui()
    app.mainloop()


if __name__ == "__main__":
    main()
