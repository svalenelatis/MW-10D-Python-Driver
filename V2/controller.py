from dataclasses import dataclass
import math
from queue import Empty, Full, Queue
import threading
import time
from typing import Callable, Optional, Tuple

try:
    import serial
except ImportError:
    serial = None


SUCCESS_MARKER = b"\r\n*"
ERROR_MARKER = b"\r\n\x07?"
BOOT_MARKER = b"\r\n\x07{*}"
RECONNECT_DELAYS = (1.0, 2.0, 5.0, 10.0)
DEFAULT_RESPONSE_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True)
class WorkerEvent:
    kind: str
    request_id: Optional[int] = None
    command: Optional[str] = None
    data: bytes = b""
    message: str = ""
    elapsed_seconds: Optional[float] = None


class SerialWorker:
    """Owns the serial connection and runs one command/response transaction at a time."""

    def __init__(
        self,
        port: str = "/dev/ttyUSB0",
        baudrate: int = 9600,
        response_timeout: float = DEFAULT_RESPONSE_TIMEOUT_SECONDS,
        serial_factory: Optional[Callable[..., object]] = None,
        reconnect_delays: Tuple[float, ...] = RECONNECT_DELAYS,
    ) -> None:
        if not math.isfinite(response_timeout) or response_timeout <= 0:
            raise ValueError("Response timeout must be a positive finite number.")
        self.port = port
        self.baudrate = baudrate
        self.response_timeout = response_timeout
        self._serial_factory = serial_factory
        if not reconnect_delays or any(
            not math.isfinite(delay) or delay <= 0 for delay in reconnect_delays
        ):
            raise ValueError("Reconnect delays must contain positive values.")
        self._reconnect_delays = reconnect_delays
        self._idle_tail = bytearray()
        self.events: Queue = Queue()
        self._requests: Queue = Queue(maxsize=16)
        self._stop = threading.Event()
        self._state_lock = threading.Lock()
        self._connected = False
        self._busy = False
        self._connection = None
        self._thread: Optional[threading.Thread] = None
        self._next_connect = 0.0
        self._retry_index = 0

    @property
    def connected(self) -> bool:
        with self._state_lock:
            return self._connected

    @property
    def busy(self) -> bool:
        with self._state_lock:
            return self._busy

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="mw10d-serial", daemon=True)
        self._thread.start()

    def submit(self, request_id: int, command: str) -> bool:
        with self._state_lock:
            if not self._connected or self._stop.is_set():
                return False
            try:
                self._requests.put_nowait((request_id, command))
            except Full:
                return False
            self._busy = True
        return True

    def close(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)

    def _open_connection(self):
        if self._serial_factory is not None:
            return self._serial_factory(
                port=self.port,
                baudrate=self.baudrate,
                bytesize=8,
                parity="N",
                stopbits=1,
                timeout=0.05,
            )
        if serial is None:
            raise RuntimeError("PySerial is unavailable. Install V2 dependencies.")
        return serial.Serial(
            port=self.port,
            baudrate=self.baudrate,
            bytesize=serial.EIGHTBITS,
            parity=serial.PARITY_NONE,
            stopbits=serial.STOPBITS_ONE,
            timeout=0.05,
        )

    def _run(self) -> None:
        while not self._stop.is_set():
            if self._connection is None:
                self._try_connect()
                self._stop.wait(0.05)
                continue

            try:
                request = self._requests.get_nowait()
            except Empty:
                self._read_unsolicited()
                continue

            self._execute_request(request)

        self._close_connection()

    def _try_connect(self) -> None:
        now = time.monotonic()
        if now < self._next_connect:
            return
        try:
            self._connection = self._open_connection()
        except Exception as error:
            delay = self._reconnect_delays[
                min(self._retry_index, len(self._reconnect_delays) - 1)
            ]
            self._retry_index += 1
            self._next_connect = now + delay
            self.events.put(WorkerEvent("connection_error", message=str(error)))
            return

        self._retry_index = 0
        with self._state_lock:
            self._connected = True
        self.events.put(WorkerEvent("connected", message=f"Connected to {self.port}."))

    def _execute_request(self, request) -> None:
        request_id, command = request
        try:
            started_at = time.monotonic()
            wire_data = command.encode("ascii") + b"\r"
            self._connection.write(wire_data)
            self.events.put(WorkerEvent("sent", request_id, command, wire_data))
            response = bytearray()
            while not self._stop.is_set():
                data = self._read_bytes()
                if data:
                    response.extend(data)
                    completion = self._completion(response)
                    if completion is not None:
                        marker, kind, end = completion
                        transaction_data = bytes(response[:end])
                        self.events.put(
                            WorkerEvent(
                                kind,
                                request_id,
                                command,
                                transaction_data,
                                elapsed_seconds=time.monotonic() - started_at,
                            )
                        )
                        trailing = bytes(response[end:])
                        if trailing:
                            self._emit_unsolicited(trailing)
                        if kind == "boot":
                            self._drop_connection("Device reboot detected.")
                        break
                if time.monotonic() - started_at >= self.response_timeout:
                    self.events.put(
                        WorkerEvent(
                            "timeout",
                            request_id,
                            command,
                            bytes(response),
                            f"Timed out waiting for {command} response.",
                            elapsed_seconds=time.monotonic() - started_at,
                        )
                    )
                    self._drop_connection("Command response timed out.")
                    break
        except Exception as error:
            self.events.put(
                WorkerEvent("io_error", request_id, command, message=str(error))
            )
            self._drop_connection(f"Serial I/O failed: {error}")
        finally:
            with self._state_lock:
                self._busy = not self._requests.empty()

    def _read_bytes(self) -> bytes:
        waiting = self._connection.in_waiting
        return self._connection.read(waiting if waiting else 1)

    def _read_unsolicited(self) -> None:
        try:
            if not self._connection.in_waiting:
                time.sleep(0.01)
                return
            data = self._connection.read(self._connection.in_waiting)
            if data:
                self._emit_unsolicited(data)
        except Exception as error:
            self.events.put(WorkerEvent("io_error", message=str(error)))
            self._drop_connection(f"Serial I/O failed: {error}")

    def _completion(self, response: bytearray):
        markers = (
            (SUCCESS_MARKER, "response", True),
            (ERROR_MARKER, "rejected", False),
            (BOOT_MARKER, "boot", False),
        )
        matches = [
            (response.find(marker), marker, kind)
            for marker, kind, _succeeded in markers
            if response.find(marker) >= 0
        ]
        if not matches:
            return None
        index, marker, kind = min(matches, key=lambda match: match[0])
        return marker, kind, index + len(marker)

    def _emit_unsolicited(self, data: bytes) -> None:
        self.events.put(WorkerEvent("data", data=data))
        combined = bytes(self._idle_tail) + data
        if BOOT_MARKER in combined:
            self.events.put(WorkerEvent("boot", data=combined))
            self._idle_tail.clear()
        else:
            self._idle_tail = bytearray(combined[-(len(BOOT_MARKER) - 1) :])

    def _drop_connection(self, message: str) -> None:
        self._close_connection()
        self.events.put(WorkerEvent("disconnected", message=message))
        self._next_connect = time.monotonic() + self._reconnect_delays[
            min(self._retry_index, len(self._reconnect_delays) - 1)
        ]
        self._retry_index += 1

    def _close_connection(self) -> None:
        connection = self._connection
        self._connection = None
        self._idle_tail.clear()
        with self._state_lock:
            self._connected = False
        if connection is not None:
            try:
                connection.close()
            except OSError as error:
                self.events.put(WorkerEvent("close_error", message=str(error)))
