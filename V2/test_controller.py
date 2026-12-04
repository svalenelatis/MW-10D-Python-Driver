import threading
import time
import unittest
from queue import Empty

from controller import BOOT_MARKER, SerialWorker


class FakeSerial:
    def __init__(self, **_kwargs) -> None:
        self.is_open = True
        self._incoming = bytearray()
        self.writes = []

    @property
    def in_waiting(self) -> int:
        return len(self._incoming)

    def write(self, data: bytes) -> int:
        self.writes.append(data)
        if data == b"ACT\r":
            packet = b" 0.0 " + b" 0.0 " + b"   75" + b"   34" + b"11"
            self._incoming.extend(b"ACT\r\n" + packet + b"\r\n*")
        return len(data)

    def read(self, size: int) -> bytes:
        result = bytes(self._incoming[:size])
        del self._incoming[:size]
        return result

    def close(self) -> None:
        self.is_open = False


class SerialWorkerTests(unittest.TestCase):
    def test_rejects_nonpositive_response_timeout(self) -> None:
        with self.assertRaises(ValueError):
            SerialWorker(response_timeout=0)

    def test_runs_one_command_response_transaction(self) -> None:
        connection = FakeSerial()
        worker = SerialWorker(
            serial_factory=lambda **_kwargs: connection,
            response_timeout=0.5,
            reconnect_delays=(0.01,),
        )
        worker.start()
        try:
            self.assertTrue(self._wait_for_event(worker, "connected"))
            self.assertTrue(worker.submit(7, "ACT"))
            response = self._wait_for_event(worker, "response")
            self.assertEqual(response.request_id, 7)
            self.assertIsNotNone(response.elapsed_seconds)
            self.assertGreaterEqual(response.elapsed_seconds, 0.0)
            self.assertIn(b"ACT\r\n", response.data)
            self.assertEqual(connection.writes, [b"ACT\r"])
        finally:
            worker.close()

    def test_queues_request_while_another_transaction_is_in_progress(self) -> None:
        class DelayedSerial(FakeSerial):
            def __init__(self, **kwargs) -> None:
                super().__init__(**kwargs)
                self.read_started = threading.Event()
                self.release_read = threading.Event()
                self._delayed = False

            def read(self, size: int) -> bytes:
                if not self._delayed:
                    self._delayed = True
                    self.read_started.set()
                    self.release_read.wait(timeout=1.0)
                return super().read(size)

        connection = DelayedSerial()
        worker = SerialWorker(
            serial_factory=lambda **_kwargs: connection,
            response_timeout=0.5,
            reconnect_delays=(0.01,),
        )
        worker.start()
        try:
            self.assertTrue(self._wait_for_event(worker, "connected"))
            self.assertTrue(worker.submit(1, "ACT"))
            self.assertTrue(connection.read_started.wait(timeout=1.0))
            self.assertTrue(worker.busy)
            self.assertTrue(worker.submit(2, "ACT"))
            connection.release_read.set()

            response_ids = []
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline and len(response_ids) < 2:
                try:
                    event = worker.events.get(timeout=0.05)
                except Empty:
                    continue
                if event.kind == "response":
                    response_ids.append(event.request_id)
            self.assertEqual(response_ids, [1, 2])
            self.assertEqual(connection.writes, [b"ACT\r", b"ACT\r"])
        finally:
            connection.release_read.set()
            worker.close()

    def test_detects_boot_marker_split_across_idle_reads(self) -> None:
        worker = SerialWorker(serial_factory=lambda **_kwargs: FakeSerial())
        worker._emit_unsolicited(BOOT_MARKER[:5])
        worker._emit_unsolicited(BOOT_MARKER[5:])

        events = []
        while not worker.events.empty():
            events.append(worker.events.get_nowait())
        self.assertEqual(sum(event.kind == "boot" for event in events), 1)

    @staticmethod
    def _wait_for_event(worker: SerialWorker, kind: str):
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            try:
                event = worker.events.get(timeout=0.05)
            except Empty:
                continue
            if event.kind == kind:
                return event
        raise AssertionError(f"Timed out waiting for {kind} event.")


if __name__ == "__main__":
    unittest.main()
