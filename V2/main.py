import argparse
from collections import deque
from dataclasses import dataclass
import math
import sys
import time
import tkinter as tk
from queue import Empty
from tkinter import messagebox, ttk
from typing import Optional

from controller import SerialWorker, WorkerEvent
from protocol import (
    ActStatus,
    capacitor_command,
    describe_fault_vector,
    extract_act_status,
    parse_fault_vector,
    parse_uptime,
    preset_command,
    validate_maintenance_command,
)


POLL_INTERVAL_SECONDS = 0.2
RUT_INTERVAL_SECONDS = 1.0
RFV_INTERVAL_SECONDS = 3.0
RECONNECT_DELAYS = (1.0, 2.0, 5.0, 10.0)
STATUS_STALE_SECONDS = 1.0
FAULT_STALE_SECONDS = 6.0
RESPONSE_TIMEOUT_SECONDS = 1.0
GRAPH_WINDOW_SECONDS = 60.0
GRAPH_CHANNELS = {
    "DC Bias (RDC)": "rdc",
    "Peak-to-peak voltage (RPP)": "rpp",
    "C1 position (RCO)": "c1",
    "C2 position (RCT)": "c2",
}


@dataclass(frozen=True)
class PendingRequest:
    request_id: int
    kind: str
    command: str
    target: Optional[str] = None


def positive_seconds(value: str) -> float:
    try:
        interval = float(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be a number") from error
    if not math.isfinite(interval) or interval <= 0:
        raise argparse.ArgumentTypeError("must be a finite number greater than zero")
    return interval


def positive_integer(value: str) -> int:
    try:
        number = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be an integer") from error
    if number <= 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return number


def positive_seconds_list(value: str) -> tuple:
    try:
        delays = tuple(positive_seconds(part.strip()) for part in value.split(","))
    except argparse.ArgumentTypeError as error:
        raise argparse.ArgumentTypeError("use comma-separated positive seconds") from error
    if not delays:
        raise argparse.ArgumentTypeError("provide at least one retry delay")
    return delays


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="MW-10D V2 controller.")
    parser.add_argument("--port", default="/dev/ttyUSB0", help="serial device name")
    parser.add_argument("--baudrate", type=positive_integer, default=9600)
    parser.add_argument(
        "--poll-interval",
        type=positive_seconds,
        default=POLL_INTERVAL_SECONDS,
        metavar="SECONDS",
        help="ACT polling interval (default: 0.2 seconds)",
    )
    parser.add_argument(
        "--rut-interval",
        type=positive_seconds,
        default=RUT_INTERVAL_SECONDS,
        metavar="SECONDS",
        help="RUT uptime polling interval (default: 1 second)",
    )
    parser.add_argument(
        "--rfv-interval",
        type=positive_seconds,
        default=RFV_INTERVAL_SECONDS,
        metavar="SECONDS",
        help="RFV fault polling interval (default: 3 seconds)",
    )
    parser.add_argument(
        "--retry-delays",
        type=positive_seconds_list,
        default=RECONNECT_DELAYS,
        metavar="SECONDS,...",
        help="capped reconnect delays (default: 1,2,5,10 seconds)",
    )
    return parser.parse_args()


class MW10DApp:
    def __init__(
        self,
        root: tk.Tk,
        worker: SerialWorker,
        poll_interval: float = POLL_INTERVAL_SECONDS,
        rut_interval: float = RUT_INTERVAL_SECONDS,
        rfv_interval: float = RFV_INTERVAL_SECONDS,
    ) -> None:
        self.root = root
        self._style = ttk.Style(root)
        self.worker = worker
        self.poll_interval = poll_interval
        self.rut_interval = rut_interval
        self.rfv_interval = rfv_interval
        self._request_id = 0
        self._pending: Optional[PendingRequest] = None
        self._last_status: Optional[ActStatus] = None
        self._last_status_at = 0.0
        self._fault_vector: Optional[int] = None
        self._fault_at = 0.0
        self._uptime = "Unknown"
        self._next_act = 0.0
        self._next_rut = 0.0
        self._next_rfv = 0.0
        self._transition_target: Optional[str] = None
        self._transition_step: Optional[str] = None
        self._maintenance_acknowledged = False
        self._allow_auto_preset_c = False
        self._theme_name = "light"
        self._palette = {}
        self._closing = False
        self._graph_points = deque()
        self._graph_channel = "DC Bias (RDC)"
        self._status_message = "Connecting to device..."

        self._build_window()
        self._apply_theme()
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.worker.start()
        self.root.after(50, self._tick)
        self.root.after(250, self._draw_graph)

    def _build_window(self) -> None:
        self.root.title("MW-10D Controller - V2")
        self.root.geometry("1280x800")
        self.root.minsize(1000, 650)
        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(1, weight=1)

        header = ttk.Frame(self.root, padding=(12, 8))
        header.grid(row=0, column=0, sticky="ew")
        header.columnconfigure(0, weight=1)
        ttk.Label(header, text="MW-10D Controller", font=("", 18, "bold")).grid(
            row=0, column=0, sticky="w"
        )
        ttk.Label(header, text="RS-422 Monitor").grid(row=1, column=0, sticky="w")
        ttk.Button(header, text="Settings", command=self._open_settings).grid(
            row=0, column=1, rowspan=2, sticky="e", padx=(8, 4)
        )

        body = ttk.Frame(self.root, padding=(10, 0, 10, 10))
        body.grid(row=1, column=0, sticky="nsew")
        body.columnconfigure(0, weight=4, uniform="columns")
        body.columnconfigure(1, weight=5, uniform="columns")
        body.columnconfigure(2, weight=5, uniform="columns")
        body.rowconfigure(0, weight=1)

        self._build_terminal(body)
        center = ttk.Frame(body)
        center.grid(row=0, column=1, sticky="nsew", padx=6)
        center.columnconfigure(0, weight=1)
        center.rowconfigure(1, weight=1)
        self._build_control_strip(center)
        self._build_live_status(center)
        self._build_graph_and_controls(body)

        footer = ttk.Frame(self.root, padding=(10, 0, 10, 8))
        footer.grid(row=2, column=0, sticky="ew")
        footer.columnconfigure(0, weight=1)
        self._status_label = ttk.Label(footer, text=self._status_message)
        self._status_label.grid(row=0, column=0, sticky="w")
        self._connection_label = ttk.Label(footer, text="Disconnected")
        self._connection_label.grid(row=0, column=1, sticky="e")

    def _build_control_strip(self, parent: ttk.Frame) -> None:
        panel = ttk.LabelFrame(parent, text="Controls", padding=(10, 8))
        panel.grid(row=0, column=0, sticky="ew", pady=(8, 4))
        panel.columnconfigure(0, weight=1)
        panel.columnconfigure(1, weight=0)
        panel.columnconfigure(2, weight=0)
        panel.columnconfigure(3, weight=0)
        panel.columnconfigure(4, weight=1)

        self._mode_button = ttk.Button(
            panel,
            text="Mode: Unknown",
            command=self._open_mode_popup,
            style="Control.TButton",
        )
        self._mode_button.grid(
            row=0, column=0, columnspan=5, sticky="ew", pady=(0, 8)
        )

        ttk.Label(panel, text="Preset", font=("", 10, "bold")).grid(
            row=1, column=1, sticky="e", padx=(0, 6)
        )
        self._preset_value = tk.StringVar(value="")
        self._preset_select = ttk.Combobox(
            panel,
            textvariable=self._preset_value,
            state="disabled",
            width=7,
            font=("", 11),
            values=(),
        )
        self._preset_select.grid(row=1, column=2, sticky="ew", padx=(0, 6))
        self._preset_apply = ttk.Button(
            panel,
            text="Apply",
            command=self._apply_preset,
            state="disabled",
            style="Control.TButton",
        )
        self._preset_apply.grid(row=1, column=3, sticky="ew")

    def _build_terminal(self, parent: ttk.Frame) -> None:
        panel = ttk.LabelFrame(parent, text="Maintenance terminal", padding=8)
        panel.grid(row=0, column=0, sticky="nsew", padx=(0, 6), pady=8)
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(1, weight=1)
        self._maintenance_warning = ttk.Label(
            panel,
            text="Maintenance only - raw commands bypass GUI safety lockouts.",
            wraplength=320,
            foreground="#9b3b20",
        )
        self._maintenance_warning.grid(row=0, column=0, sticky="w", pady=(0, 6))

        self._terminal = tk.Text(
            panel,
            height=18,
            wrap="word",
            state="disabled",
            font=("TkFixedFont", 9),
        )
        self._terminal.grid(row=1, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(panel, orient="vertical", command=self._terminal.yview)
        scrollbar.grid(row=1, column=1, sticky="ns")
        self._terminal.configure(yscrollcommand=scrollbar.set)

        entry_frame = ttk.Frame(panel)
        entry_frame.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        entry_frame.columnconfigure(0, weight=1)
        self._terminal_entry = ttk.Entry(entry_frame)
        self._terminal_entry.grid(row=0, column=0, sticky="ew")
        self._terminal_entry.bind("<Return>", self._send_maintenance_command)
        self._terminal_send = ttk.Button(
            entry_frame,
            text="Send",
            command=self._send_maintenance_command,
            state="disabled",
        )
        self._terminal_send.grid(row=0, column=1, padx=(6, 0))

    def _build_live_status(self, parent: ttk.Frame) -> None:
        panel = ttk.LabelFrame(parent, text="Live readback", padding=10)
        panel.grid(row=1, column=0, sticky="nsew", pady=(4, 8))
        panel.columnconfigure(1, weight=1)
        for row in range(2, 7):
            panel.rowconfigure(row, weight=1, uniform="readback_rows")

        self._led = tk.Canvas(panel, width=22, height=22, highlightthickness=0)
        self._led.grid(row=0, column=0, sticky="w", padx=(0, 6))
        self._led_dot = self._led.create_oval(3, 3, 19, 19, fill="#d2a12e", outline="")
        self._device_state_label = ttk.Label(panel, text="State: Unknown", font=("", 11, "bold"))
        self._device_state_label.grid(row=0, column=1, sticky="w")

        rows = (
            ("C1 position (RCO)", "c1"),
            ("C2 position (RCT)", "c2"),
            ("DC Bias (RDC)", "rdc"),
            ("Peak-to-peak (RPP)", "rpp"),
            ("Mode / preset (RPS)", "rps"),
        )
        self._readback_labels = {}
        for row, (label, key) in enumerate(rows, start=2):
            ttk.Label(panel, text=label + ":").grid(
                row=row, column=0, sticky="w", padx=(0, 8), pady=8
            )
            font_size = 20 if key in ("c1", "c2") else 13
            value = ttk.Label(
                panel,
                text="Unknown",
                font=("", font_size, "bold"),
                anchor="e",
                justify="right",
                wraplength=260,
            )
            value.grid(row=row, column=1, sticky="ew", pady=8)
            self._readback_labels[key] = value

        self._live_panel = panel
        panel.bind("<Configure>", self._fit_live_readbacks)
        self.root.after_idle(self._fit_live_readbacks)
        self.root.after(100, self._fit_live_readbacks)
        ttk.Separator(panel).grid(row=7, column=0, columnspan=2, sticky="ew", pady=10)
        self._uptime_label = ttk.Label(panel, text="Device uptime: Unknown")
        self._uptime_label.grid(row=8, column=0, columnspan=2, sticky="w", pady=(4, 8))
        self._fault_label = ttk.Label(panel, text="Fault vector: Unknown", wraplength=300)
        self._fault_label.grid(row=9, column=0, columnspan=2, sticky="w")

    def _fit_live_readbacks(self, _event=None) -> None:
        if self._closing:
            return
        self.root.after_idle(self._apply_live_readback_wrap)

    def _apply_live_readback_wrap(self) -> None:
        if self._closing:
            return
        cell_width = self._live_panel.grid_bbox(1, 2)[2]
        if cell_width <= 1:
            return
        wraplength = max(100, cell_width - 8)
        for label in self._readback_labels.values():
            label.configure(wraplength=wraplength)

    def _build_graph_and_controls(self, parent: ttk.Frame) -> None:
        right = ttk.Frame(parent)
        right.grid(row=0, column=2, sticky="nsew", padx=(6, 0), pady=8)
        right.columnconfigure(0, weight=1)
        right.rowconfigure(0, weight=4)
        right.rowconfigure(1, weight=2, minsize=160)

        graph_panel = ttk.LabelFrame(right, text="Last 60 seconds", padding=8)
        graph_panel.grid(row=0, column=0, sticky="nsew", pady=(0, 6))
        graph_panel.columnconfigure(0, weight=1)
        graph_panel.rowconfigure(1, weight=1)
        graph_top = ttk.Frame(graph_panel)
        graph_top.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        graph_top.columnconfigure(0, weight=1)
        self._graph_select = ttk.Combobox(
            graph_top,
            values=tuple(GRAPH_CHANNELS),
            state="readonly",
        )
        self._graph_select.set(self._graph_channel)
        self._graph_select.grid(row=0, column=0, sticky="ew")
        self._graph_select.bind("<<ComboboxSelected>>", self._change_graph_channel)
        ttk.Button(graph_top, text="Reset graph", command=self._reset_graph).grid(
            row=0, column=1, padx=(6, 0)
        )
        self._graph_canvas = tk.Canvas(
            graph_panel,
            background="white",
            highlightthickness=1,
            highlightbackground="#a0a0a0",
        )
        self._graph_canvas.grid(row=1, column=0, sticky="nsew")

        self._manual_panel = ttk.LabelFrame(right, text="Manual capacitor control", padding=8)
        self._manual_panel.grid(row=1, column=0, sticky="nsew", pady=(6, 0))
        self._manual_panel.columnconfigure(0, weight=1)
        self._manual_panel.columnconfigure(1, weight=1)
        self._manual_widgets = []
        self._position_entries = {}

        for column, channel in enumerate(("C1", "C2")):
            cell = ttk.LabelFrame(self._manual_panel, text=channel, padding=6)
            cell.grid(row=0, column=column, sticky="nsew", padx=3)
            for step_column in range(4):
                cell.columnconfigure(step_column, weight=1, uniform="step-buttons")
            entry = ttk.Entry(cell, width=8, justify="center")
            entry.grid(row=0, column=0, columnspan=4, sticky="ew", pady=(0, 5))
            self._position_entries[channel] = entry
            for index, (delta, text) in enumerate(
                ((-10, "-10"), (-1, "-1"), (1, "+1"), (10, "+10"))
            ):
                button = ttk.Button(
                    cell,
                    text=text,
                    command=lambda selected=channel, amount=delta: self._step_capacitor(
                        selected, amount
                    ),
                )
                button.grid(row=1, column=index, padx=1, sticky="ew")
                self._manual_widgets.append(button)
            set_button = ttk.Button(
                cell,
                text="Set position",
                command=lambda selected=channel: self._set_capacitor(selected),
            )
            set_button.grid(row=2, column=0, columnspan=4, sticky="ew", pady=(5, 0))
            self._manual_widgets.extend((entry, set_button))

    def _append_terminal(self, text: str) -> None:
        self._terminal.configure(state="normal")
        self._terminal.insert(tk.END, text)
        self._terminal.see(tk.END)
        self._terminal.configure(state="disabled")

    def _append_bytes(self, data: bytes) -> None:
        self._append_terminal(data.decode("ascii", errors="backslashreplace"))

    def _tick(self) -> None:
        if self._closing:
            return
        while True:
            try:
                event = self.worker.events.get_nowait()
            except Empty:
                break
            self._handle_worker_event(event)

        now = time.monotonic()
        if self._last_status is not None and now - self._last_status_at >= STATUS_STALE_SECONDS:
            self._invalidate_status("ACT status is stale; controls are disabled.")
        if self._fault_vector is not None and now - self._fault_at >= FAULT_STALE_SECONDS:
            self._fault_vector = None
            self._fault_label.configure(text="Fault vector: Unknown")
            self._refresh_controls()

        if self._pending is None and self.worker.connected and not self.worker.busy:
            self._schedule_request(now)

        self._refresh_controls()
        self.root.after(50, self._tick)

    def _schedule_request(self, now: float) -> None:
        if self._transition_step in ("await_loc_readback", "await_tam_readback"):
            self._start_request("act", "ACT")
        elif self._transition_step == "send_tam":
            self._transition_step = "mode_tam"
            if not self._start_request("mode_tam", "TAM", self._transition_target):
                self._abort_mode_transition("Could not send tune-mode command.")
        elif now >= self._next_act and self._last_status is None:
            self._start_request("act", "ACT")
        elif now >= self._next_rfv:
            self._start_request("rfv", "RFV")
        elif now >= self._next_rut:
            self._start_request("rut", "RUT=")
        elif now >= self._next_act:
            self._start_request("act", "ACT")

    def _start_request(self, kind: str, command: str, target: Optional[str] = None) -> bool:
        self._request_id += 1
        request = PendingRequest(self._request_id, kind, command, target)
        self._pending = request
        if not self.worker.submit(request.request_id, request.command):
            self._pending = None
            return False
        if kind == "act":
            self._last_status = None
            self._show_unknown_readbacks()
            self._next_act = time.monotonic() + self.poll_interval
        elif kind == "rfv":
            self._next_rfv = time.monotonic() + self.rfv_interval
            self._fault_label.configure(text="Fault vector: Pending")
        elif kind == "rut":
            self._next_rut = time.monotonic() + self.rut_interval
            self._uptime = "Unknown"
            self._uptime_label.configure(text="Device uptime: Unknown")
        else:
            self._invalidate_status("Waiting for fresh device readback.")
        self._refresh_controls()
        return True

    def _handle_worker_event(self, event: WorkerEvent) -> None:
        if event.kind == "connected":
            self._connection_label.configure(text="Connected")
            self._status_message = event.message
            self._next_act = self._next_rut = self._next_rfv = 0.0
            self._invalidate_status("Connected; waiting for device readback.")
            self._append_terminal(event.message + "\n")
        elif event.kind == "connection_error":
            self._connection_label.configure(text="Connecting - retry scheduled")
            self._status_message = f"Connection error: {event.message}"
            self._invalidate_all(self._status_message)
            self._append_terminal(self._status_message + "\n")
        elif event.kind == "disconnected":
            self._connection_label.configure(text="Disconnected - reconnecting")
            self._status_message = event.message
            self._invalidate_all(self._status_message)
            self._append_terminal(event.message + "\n")
        elif event.kind == "sent":
            timestamp = time.strftime("%H:%M:%S")
            self._append_terminal(f"\r\n> [{timestamp}] {event.command}\r\n")
        elif event.kind in ("data",):
            self._append_bytes(event.data)
        elif event.kind == "boot":
            self._append_terminal("\n[Device reboot detected]\n")
            if self._pending is not None and self._pending.request_id == event.request_id:
                self._pending = None
            self._invalidate_all("Device reboot detected; state cleared.")
            self._next_act = self._next_rut = self._next_rfv = 0.0
            self._transition_target = None
            self._transition_step = None
        elif event.kind in ("response", "rejected", "timeout", "io_error"):
            self._append_bytes(event.data)
            request = self._pending
            if request is None or request.request_id != event.request_id:
                return
            self._pending = None
            if event.kind == "response":
                self._handle_response(request, event.data)
            elif event.kind == "rejected":
                self._status_message = f"Device rejected {request.command}."
                self._invalidate_status(self._status_message)
                self._after_action_failure(request)
            else:
                self._status_message = event.message or f"Serial error: {event.message}"
                self._invalidate_all(self._status_message)
                self._transition_target = None
                self._transition_step = None
        elif event.kind == "close_error":
            self._append_terminal(f"Serial close error: {event.message}\n")
        self._refresh_controls()
        self._set_status_message()

    def _handle_response(self, request: PendingRequest, response: bytes) -> None:
        now = time.monotonic()
        if request.kind == "act":
            status = extract_act_status(response)
            if status is None:
                self._record_graph_gap(now)
                self._invalidate_status("Invalid ACT response; state remains unknown.")
                if self._transition_step in ("await_loc_readback", "await_tam_readback"):
                    self._abort_mode_transition("Could not verify the selected mode.")
                return
            self._last_status = status
            self._last_status_at = now
            self._update_readback_display(status)
            self._status_message = "ACT status updated."
            self._record_graph_sample(status, now)
            self._advance_mode_transition(status)
        elif request.kind == "rfv":
            vector = parse_fault_vector(response)
            self._fault_at = now
            if vector is None:
                self._fault_vector = None
                self._fault_label.configure(text="Fault vector: Unknown")
                self._status_message = "Could not parse RFV response; controls remain locked."
            else:
                self._fault_vector = vector
                faults = describe_fault_vector(vector)
                if faults:
                    self._fault_label.configure(
                        text="Fault vector: Error - " + "; ".join(faults)
                    )
                    self._status_message = "Device fault detected; controls are locked."
                else:
                    self._fault_label.configure(text=f"Fault vector: OK (0x{vector:04X})")
                    self._status_message = "Fault vector clear."
        elif request.kind == "rut":
            uptime = parse_uptime(response)
            self._uptime = uptime or "Unknown"
            self._uptime_label.configure(text=f"Device uptime: {self._uptime}")
            if uptime is None:
                self._status_message = "Could not parse RUT response."
        elif request.kind == "mode_loc":
            self._transition_step = "await_loc_readback"
            self._next_act = now
            self._status_message = "Local control selected; verifying device mode."
        elif request.kind == "mode_tam":
            self._transition_step = "await_tam_readback"
            self._next_act = now
            self._status_message = "Tune mode command sent; verifying device mode."
        elif request.kind == "manual":
            self._status_message = f"{request.command} acknowledged; awaiting fresh ACT."
            self._next_act = now
        elif request.kind == "preset":
            self._status_message = f"{request.command} acknowledged; awaiting fresh ACT."
            self._next_act = now
        elif request.kind == "maintenance":
            self._status_message = "Maintenance command completed; re-reading device state."
            self._invalidate_all(self._status_message)
            self._next_act = self._next_rfv = self._next_rut = now
        self._refresh_controls()

    def _after_action_failure(self, request: PendingRequest) -> None:
        self._next_act = time.monotonic()
        if request.kind == "rfv":
            self._fault_vector = None
            self._fault_label.configure(text="Fault vector: Unknown")
        elif request.kind == "rut":
            self._uptime = "Unknown"
            self._uptime_label.configure(text="Device uptime: Unknown")
        elif request.kind in ("mode_loc", "mode_tam"):
            self._abort_mode_transition("Mode change failed; device state is not assumed.")
        elif request.kind == "maintenance":
            self._invalidate_all("Maintenance command outcome uncertain; state cleared.")
            self._next_act = self._next_rfv = self._next_rut = time.monotonic()

    def _advance_mode_transition(self, status: ActStatus) -> None:
        target = self._transition_target
        step = self._transition_step
        if target is None:
            return
        if status.mode == "Analog Remote":
            self._abort_mode_transition("Device remains in Analog Remote; mode change stopped.")
            return
        if status.mode == target:
            self._transition_target = None
            self._transition_step = None
            self._status_message = f"Device confirmed {target}."
            return
        if step == "await_loc_readback":
            self._transition_step = "send_tam"
        elif step == "await_tam_readback":
            self._abort_mode_transition(
                f"Device did not confirm {target}; no further mode command sent."
            )
        elif step is None:
            self._abort_mode_transition("Unexpected mode readback; no further mode command sent.")

    def _request_mode_change(self, target: str) -> None:
        if target not in ("Manual Tune", "Auto Tune"):
            return
        if not self._control_state_ready():
            self._status_message = "Mode changes require fresh status and a clear fault vector."
            self._set_status_message()
            return
        already_selected = self._last_status.mode == target
        confirmed = messagebox.askyesno(
            "Confirm mode change",
            (
                f"The device is already in {target}. Keep this mode?"
                if already_selected
                else f"Change the MW-10D to {target}?\n\n"
            )
            +
            "This changes device behavior. The controller will verify the result.",
            parent=self.root,
        )
        if not confirmed:
            return
        if already_selected:
            self._status_message = f"Device remains in {target}."
            self._set_status_message()
            return

        self._transition_target = target
        if self._last_status.mode == "Analog Remote":
            self._transition_step = "mode_loc"
            sent = self._start_request("mode_loc", "LOC", target)
        else:
            self._transition_step = "mode_tam"
            sent = self._start_request("mode_tam", "TAM", target)
        if not sent:
            self._transition_target = None
            self._transition_step = None
            self._status_message = "Mode command not sent; serial worker is busy."
            self._set_status_message()
            return
        self._status_message = f"Requesting {target}; waiting for device acknowledgement."
        self._set_status_message()

    def _open_mode_popup(self) -> None:
        popup = tk.Toplevel(self.root)
        popup.title("Select tuning mode")
        popup.transient(self.root)
        popup.resizable(False, False)
        frame = ttk.Frame(popup, padding=14)
        frame.grid(row=0, column=0)
        ttk.Label(frame, text="Select device tuning mode:").grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 10)
        )
        ttk.Button(
            frame,
            text="Automatic Tune",
            command=lambda: self._choose_mode(popup, "Auto Tune"),
        ).grid(row=1, column=0, padx=(0, 5))
        ttk.Button(
            frame,
            text="Manual Control",
            command=lambda: self._choose_mode(popup, "Manual Tune"),
        ).grid(row=1, column=1, padx=(5, 0))

    def _choose_mode(self, popup: tk.Toplevel, target: str) -> None:
        popup.destroy()
        self._request_mode_change(target)

    def _apply_preset(self) -> None:
        if not self._control_state_ready() or self._last_status is None:
            self._status_message = "Preset actions require fresh status and a clear fault vector."
            self._set_status_message()
            return
        preset = self._preset_value.get().upper()
        try:
            command = preset_command(self._last_status.mode, preset)
        except ValueError as error:
            self._status_message = str(error)
            self._set_status_message()
            return
        if preset == "C" and not self._allow_auto_preset_c:
            self._status_message = "Preset C is disabled until enabled in Settings."
            self._set_status_message()
            return
        if self._last_status.mode == "Manual Tune":
            action_warning = (
                "This recalls capacitor positions and may move the steppers. "
                "Confirm only when safe."
            )
        else:
            action_warning = (
                "This changes the Auto Tune starting preset and may affect the next tune."
            )
        confirmed = messagebox.askyesno(
            "Confirm preset action",
            f"Apply preset {preset} using {command}?\n\n{action_warning}",
            parent=self.root,
        )
        if not confirmed:
            return
        if not self._start_request("preset", command):
            self._status_message = "Preset command not sent; serial worker is busy."
            self._set_status_message()
            return
        self._invalidate_status("Preset command sent; waiting for fresh readback.")

    def _open_settings(self) -> None:
        popup = tk.Toplevel(self.root)
        popup.title("Settings")
        popup.transient(self.root)
        popup.resizable(False, False)
        frame = ttk.Frame(popup, padding=14)
        frame.grid(row=0, column=0, sticky="ew")
        frame.columnconfigure(1, weight=1)

        act_interval = tk.StringVar(value=f"{self.poll_interval:g}")
        rfv_interval = tk.StringVar(value=f"{self.rfv_interval:g}")
        allow_preset_c = tk.BooleanVar(value=self._allow_auto_preset_c)
        theme_name = tk.StringVar(value=self._theme_name.title())
        ttk.Label(frame, text="ACT poll interval (seconds)").grid(
            row=0, column=0, sticky="w", padx=(0, 12), pady=4
        )
        ttk.Entry(frame, textvariable=act_interval, width=12).grid(
            row=0, column=1, sticky="e", pady=4
        )
        ttk.Label(frame, text="Fault/error poll interval (seconds)").grid(
            row=1, column=0, sticky="w", padx=(0, 12), pady=4
        )
        ttk.Entry(frame, textvariable=rfv_interval, width=12).grid(
            row=1, column=1, sticky="e", pady=4
        )
        ttk.Separator(frame).grid(
            row=2, column=0, columnspan=2, sticky="ew", pady=(8, 10)
        )
        ttk.Label(
            frame,
            text="Preset C availability",
            font=("", 10, "bold"),
        ).grid(row=3, column=0, columnspan=2, sticky="w")
        ttk.Label(
            frame,
            text=(
                "The manual says Preset C is not valid in Automatic Control mode "
                "(DIP switch 12 ON). Enable only if the device configuration is known."
            ),
            wraplength=400,
        ).grid(row=4, column=0, columnspan=2, sticky="w", pady=(4, 8))
        ttk.Checkbutton(
            frame,
            text="Allow Preset C in Auto Tune",
            variable=allow_preset_c,
        ).grid(row=5, column=0, columnspan=2, sticky="w")
        ttk.Label(frame, text="Color theme").grid(
            row=6, column=0, sticky="w", padx=(0, 12), pady=(6, 0)
        )
        ttk.Combobox(
            frame,
            textvariable=theme_name,
            values=("Light", "Dark", "Blue"),
            state="readonly",
            width=12,
        ).grid(row=6, column=1, sticky="e", pady=(6, 0))
        ttk.Button(
            frame,
            text="Save",
            command=lambda: self._save_settings(
                popup,
                allow_preset_c.get(),
                theme_name.get(),
                act_interval.get(),
                rfv_interval.get(),
            ),
        ).grid(row=7, column=0, columnspan=2, sticky="e", pady=(12, 0))

    def _save_settings(
        self,
        popup: tk.Toplevel,
        allow_preset_c: bool,
        theme_name: str,
        act_interval_text: str,
        rfv_interval_text: str,
    ) -> None:
        try:
            act_interval = positive_seconds(act_interval_text.strip())
            rfv_interval = positive_seconds(rfv_interval_text.strip())
        except argparse.ArgumentTypeError as error:
            messagebox.showerror("Invalid setting", str(error), parent=popup)
            return
        theme_name = theme_name.lower()
        if theme_name not in ("light", "dark", "blue"):
            messagebox.showerror("Invalid setting", "Choose Light, Dark, or Blue.", parent=popup)
            return

        self.poll_interval = act_interval
        self.rfv_interval = rfv_interval
        self._next_act = time.monotonic() + self.poll_interval
        self._next_rfv = time.monotonic() + self.rfv_interval
        self._allow_auto_preset_c = allow_preset_c
        self._theme_name = theme_name
        popup.destroy()
        self._update_preset_controls()
        self._apply_theme()

    def _apply_theme(self) -> None:
        if "clam" in self._style.theme_names():
            self._style.theme_use("clam")
        palettes = {
            "light": {
                "background": "#f2f3f5",
                "panel": "#f8f9fa",
                "foreground": "#1c1c1c",
                "muted": "#606060",
                "border": "#b6bbc2",
                "input": "#ffffff",
                "button": "#e4e6e9",
                "active": "#d7dbe0",
                "disabled": "#dddfe2",
                "graph": "#ffffff",
                "graph_foreground": "#1c1c1c",
                "axis": "#68717d",
                "accent": "#1674bd",
                "accent_foreground": "#ffffff",
                "control_active": "#105c95",
                "warning": "#9b3b20",
            },
            "dark": {
                "background": "#202124",
                "panel": "#292a2d",
                "foreground": "#e8eaed",
                "muted": "#aeb4bb",
                "border": "#4a4d52",
                "input": "#303134",
                "button": "#3a3b3e",
                "active": "#4b4d51",
                "disabled": "#323336",
                "graph": "#1c1d1f",
                "graph_foreground": "#e8eaed",
                "axis": "#737980",
                "accent": "#6ab0f3",
                "accent_foreground": "#102033",
                "control_active": "#8ac5fa",
                "warning": "#ffb86b",
            },
            "blue": {
                "background": "#030816",
                "panel": "#09152b",
                "foreground": "#e6f3ff",
                "muted": "#9bb4d0",
                "border": "#1a3458",
                "input": "#050e1f",
                "button": "#0d2242",
                "active": "#1552a1",
                "disabled": "#111c30",
                "graph": "#d9e1e5",
                "graph_foreground": "#111111",
                "axis": "#000000",
                "accent": "#006dff",
                "accent_foreground": "#ffffff",
                "control_active": "#0058cc",
                "warning": "#ffd37a",
            },
        }
        palette = palettes[self._theme_name]
        self._palette = palette
        background = palette["background"]
        foreground = palette["foreground"]
        panel_background = palette["panel"]
        self.root.configure(background=background)
        self._style.configure(".", background=background, foreground=foreground)
        self._style.configure("TFrame", background=panel_background)
        self._style.configure(
            "TLabelframe",
            background=panel_background,
            bordercolor=palette["border"],
            foreground=foreground,
        )
        self._style.configure(
            "TLabelframe.Label",
            background=panel_background,
            foreground=foreground,
        )
        self._style.configure(
            "TLabel", background=panel_background, foreground=foreground
        )
        self._style.configure(
            "TButton",
            background=palette["button"],
            foreground=foreground,
        )
        self._style.map(
            "TButton",
            background=[
                ("active", palette["active"]),
                ("disabled", palette["disabled"]),
            ],
            foreground=[("disabled", palette["muted"])],
        )
        self._style.configure(
            "Control.TButton",
            background=palette["accent"],
            foreground=palette["accent_foreground"],
            padding=(14, 9),
            font=("", 12, "bold"),
        )
        self._style.map(
            "Control.TButton",
            background=[
                ("active", palette["control_active"]),
                ("disabled", palette["disabled"]),
            ],
            foreground=[
                ("active", palette["accent_foreground"]),
                ("disabled", palette["muted"]),
            ],
        )
        self._style.configure(
            "TEntry",
            fieldbackground=palette["input"],
            foreground=foreground,
        )
        self._style.configure(
            "TCombobox",
            fieldbackground=palette["input"],
            background=palette["button"],
            foreground=foreground,
        )
        self._style.map(
            "TCombobox",
            fieldbackground=[
                ("readonly", palette["input"]),
                ("disabled", palette["disabled"]),
            ],
            foreground=[("disabled", palette["muted"])],
        )
        self._style.configure(
            "TCheckbutton",
            background=panel_background,
            foreground=foreground,
        )
        self._style.configure("TSeparator", background=palette["border"])
        self._terminal.configure(
            background=palette["input"],
            foreground=foreground,
            insertbackground=foreground,
            selectbackground=palette["accent"],
            selectforeground=palette.get("accent_foreground", foreground),
        )
        self._maintenance_warning.configure(foreground=palette["warning"])
        self._graph_canvas.configure(
            background=palette["graph"],
            highlightbackground=palette["border"],
        )
        self._led.configure(background=panel_background)
        self._render_graph()

    def _step_capacitor(self, channel: str, delta: int) -> None:
        if not self._manual_controls_ready() or self._last_status is None:
            self._status_message = "Manual controls require fresh Manual Tune status and a clear fault vector."
            self._set_status_message()
            return
        current = self._last_status.c1 if channel == "C1" else self._last_status.c2
        if current is None:
            self._status_message = f"{channel} position is unknown; no move sent."
            self._set_status_message()
            return
        position = max(0, min(99, current + delta))
        self._send_manual_position(channel, position)

    def _set_capacitor(self, channel: str) -> None:
        if not self._manual_controls_ready():
            self._status_message = "Manual controls require fresh Manual Tune status and a clear fault vector."
            self._set_status_message()
            return
        text = self._position_entries[channel].get().strip()
        if not text.isdecimal() or not 0 <= int(text) <= 99:
            self._status_message = "Enter a whole-number capacitor position from 0 to 99."
            self._set_status_message()
            return
        self._send_manual_position(channel, int(text))

    def _send_manual_position(self, channel: str, position: int) -> None:
        try:
            command = capacitor_command(channel, position)
        except ValueError as error:
            self._status_message = str(error)
            self._set_status_message()
            return
        if not self._start_request("manual", command):
            self._status_message = "Stepper command not sent; serial worker is busy."
            self._set_status_message()
            return
        self._invalidate_status("Stepper command sent; waiting for fresh ACT.")

    def _send_maintenance_command(self, _event=None) -> None:
        text = self._terminal_entry.get()
        self._terminal_entry.delete(0, tk.END)
        try:
            command = validate_maintenance_command(text)
        except ValueError as error:
            self._status_message = str(error)
            self._set_status_message()
            return
        if (
            self._pending is not None
            or self.worker.busy
            or not self.worker.connected
            or self._transition_target is not None
        ):
            self._status_message = "Maintenance command not sent: serial link is busy or disconnected."
            self._set_status_message()
            return
        if not self._maintenance_acknowledged:
            confirmed = messagebox.askyesno(
                "Maintenance console warning",
                "Raw terminal commands are for maintenance and bypass the GUI safety "
                "lockouts. Device behavior may change.\n\nSend commands only when "
                "you understand their effect. Acknowledging this warning suppresses "
                "it for the rest of this application session.",
                parent=self.root,
            )
            if not confirmed:
                return
            self._maintenance_acknowledged = True
        self._transition_target = None
        self._transition_step = None
        if not self._start_request("maintenance", command):
            self._status_message = "Maintenance command not sent; serial worker is busy."
            self._set_status_message()
            return
        self._invalidate_all("Maintenance command sent; state cleared until readbacks return.")

    def _update_readback_display(self, status: ActStatus) -> None:
        self._readback_labels["rdc"].configure(
            text="Unknown" if status.rdc is None else f"{status.rdc:g}"
        )
        self._readback_labels["rpp"].configure(
            text="Unknown" if status.rpp is None else f"{status.rpp:g}"
        )
        self._readback_labels["c1"].configure(
            text="Unknown" if status.c1 is None else str(status.c1)
        )
        self._readback_labels["c2"].configure(
            text="Unknown" if status.c2 is None else str(status.c2)
        )
        if status.mode is None or status.preset is None:
            rps_text = "Unknown"
        else:
            rps_text = f"{status.mode} / preset {status.preset} ({status.rps})"
        self._readback_labels["rps"].configure(text=rps_text)
        self._device_state_label.configure(
            text=f"State: {status.mode or 'Unknown'}"
        )
        self._mode_button.configure(text=f"Mode: {status.mode or 'Unknown'}")
        for channel, value in (("C1", status.c1), ("C2", status.c2)):
            if value is not None and not self._position_entries[channel].get():
                self._position_entries[channel].insert(0, str(value))
        self._preset_value.set(status.preset or "")
        self._update_preset_controls()
        self._update_led()

    def _show_unknown_readbacks(self) -> None:
        for label in self._readback_labels.values():
            label.configure(text="Unknown")
        self._device_state_label.configure(text="State: Unknown")
        self._mode_button.configure(text="Mode: Unknown")
        self._update_preset_controls()
        self._update_led()

    def _update_preset_controls(self) -> None:
        mode = self._last_status.mode if self._last_status is not None else None
        if mode == "Manual Tune":
            values = tuple("0123456789")
        elif mode == "Auto Tune":
            values = tuple("0123456789AB" + ("C" if self._allow_auto_preset_c else ""))
        else:
            values = ()
        self._preset_select.configure(values=values)
        state = "readonly" if values and self._control_state_ready() else "disabled"
        self._preset_select.configure(state=state)
        self._preset_apply.configure(state="normal" if state == "readonly" else "disabled")

    def _record_graph_sample(self, status: ActStatus, timestamp: float) -> None:
        key = GRAPH_CHANNELS[self._graph_channel]
        value = getattr(status, key)
        self._graph_points.append((timestamp, value))
        self._prune_graph_points(timestamp)

    def _record_graph_gap(self, timestamp: float) -> None:
        self._graph_points.append((timestamp, None))
        self._prune_graph_points(timestamp)

    def _prune_graph_points(self, timestamp: float) -> None:
        cutoff = timestamp - GRAPH_WINDOW_SECONDS
        while self._graph_points and self._graph_points[0][0] < cutoff:
            self._graph_points.popleft()

    def _change_graph_channel(self, _event=None) -> None:
        self._graph_channel = self._graph_select.get()
        self._graph_points.clear()
        self._render_graph()

    def _reset_graph(self) -> None:
        self._graph_points.clear()
        self._render_graph()

    def _draw_graph(self) -> None:
        if self._closing:
            return
        self._render_graph()
        self.root.after(250, self._draw_graph)

    def _render_graph(self) -> None:
        canvas = self._graph_canvas
        canvas.delete("all")
        width = max(canvas.winfo_width(), 160)
        height = max(canvas.winfo_height(), 100)
        left, top, right, bottom = 48, 12, width - 12, height - 50
        canvas.create_line(left, top, left, bottom, fill=self._palette["axis"])
        canvas.create_line(left, bottom, right, bottom, fill=self._palette["axis"])
        canvas.create_text(
            left,
            bottom + 14,
            text="-60s",
            anchor="w",
            fill=self._palette["graph_foreground"],
        )
        canvas.create_text(
            right,
            bottom + 14,
            text="now",
            anchor="e",
            fill=self._palette["graph_foreground"],
        )

        now = time.monotonic()
        cutoff = now - GRAPH_WINDOW_SECONDS
        points = [(stamp, value) for stamp, value in self._graph_points if stamp >= cutoff]
        numeric = [value for _stamp, value in points if value is not None]
        if not numeric:
            canvas.create_text(
                (left + right) / 2,
                (top + bottom) / 2,
                text="Waiting for samples",
                fill=self._palette["graph_foreground"],
            )
            return

        low = min(numeric)
        high = max(numeric)
        if math.isclose(low, high):
            padding = max(abs(low) * 0.05, 1.0)
        else:
            padding = (high - low) * 0.08
        low -= padding
        high += padding
        canvas.create_text(
            4, top, text=f"{high:.3g}", anchor="nw", fill=self._palette["graph_foreground"]
        )
        canvas.create_text(
            4, bottom, text=f"{low:.3g}", anchor="sw", fill=self._palette["graph_foreground"]
        )

        segment = []
        for stamp, value in points + [(now, None)]:
            if value is None:
                if len(segment) >= 4:
                    canvas.create_line(*segment, fill=self._palette["accent"], width=2)
                elif len(segment) == 2:
                    canvas.create_oval(
                        segment[0] - 2,
                        segment[1] - 2,
                        segment[0] + 2,
                        segment[1] + 2,
                        fill=self._palette["accent"],
                        outline="",
                    )
                segment = []
                continue
            x = left + (stamp - cutoff) / GRAPH_WINDOW_SECONDS * (right - left)
            y = bottom - (value - low) / (high - low) * (bottom - top)
            segment.extend((x, y))

    def _control_state_ready(self) -> bool:
        return (
            self.worker.connected
            and not self.worker.busy
            and self._pending is None
            and self._last_status is not None
            and time.monotonic() - self._last_status_at < STATUS_STALE_SECONDS
            and self._fault_vector == 0
            and time.monotonic() - self._fault_at < FAULT_STALE_SECONDS
        )

    def _manual_controls_ready(self) -> bool:
        return (
            self._control_state_ready()
            and self._last_status is not None
            and self._last_status.mode == "Manual Tune"
        )

    def _refresh_controls(self) -> None:
        enabled = self._manual_controls_ready()
        state = "normal" if enabled else "disabled"
        for widget in self._manual_widgets:
            widget.configure(state=state)
        terminal_ready = (
            self.worker.connected
            and not self.worker.busy
            and self._pending is None
            and self._transition_target is None
        )
        self._terminal_send.configure(state="normal" if terminal_ready else "disabled")
        self._update_preset_controls()
        self._update_led()

    def _update_led(self) -> None:
        if not self.worker.connected:
            color = "#c43b32"
        elif self._fault_vector not in (0, None):
            color = "#c43b32"
        elif (
            self._pending is not None
            or self._last_status is None
            or self._fault_vector is None
            or time.monotonic() - self._last_status_at >= STATUS_STALE_SECONDS
        ):
            color = "#d2a12e"
        else:
            color = "#3a9d55"
        self._led.itemconfigure(self._led_dot, fill=color)

    def _invalidate_status(self, message: str) -> None:
        self._last_status = None
        self._show_unknown_readbacks()
        self._status_message = message
        self._set_status_message()

    def _invalidate_all(self, message: str) -> None:
        self._record_graph_gap(time.monotonic())
        self._invalidate_status(message)
        self._fault_vector = None
        self._fault_at = 0.0
        self._uptime = "Unknown"
        self._uptime_label.configure(text="Device uptime: Unknown")
        self._fault_label.configure(text="Fault vector: Unknown")
        self._refresh_controls()

    def _abort_mode_transition(self, message: str) -> None:
        self._transition_target = None
        self._transition_step = None
        self._invalidate_status(message)

    def _set_status_message(self) -> None:
        self._status_label.configure(text=self._status_message)
        self._update_led()

    def close(self) -> None:
        if self._closing:
            return
        self._closing = True
        self.worker.close()
        self.root.destroy()


def main() -> int:
    args = parse_args()
    worker = SerialWorker(
        port=args.port,
        baudrate=args.baudrate,
        response_timeout=RESPONSE_TIMEOUT_SECONDS,
        reconnect_delays=args.retry_delays,
    )
    try:
        root = tk.Tk()
    except tk.TclError as error:
        print(f"Tkinter error: {error}", file=sys.stderr)
        return 1
    MW10DApp(root, worker, args.poll_interval, args.rut_interval, args.rfv_interval)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
