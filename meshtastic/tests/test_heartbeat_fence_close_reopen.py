"""Fenced heartbeat send spanning close -> reopen on one interface (Probe B).

Promotes the deterministic session probe recorded in ``mtjk-lifecycle.md``
(SS 3/6.2) into a repo-native pytest. A StreamInterface heartbeat send parks
inside its transport write (after ``_heartbeat_inflight`` was incremented and
the connection fence captured the current generation); ``close()`` on another
thread retires the connection lifetime (generation bump plus heartbeat
session bump) and blocks in its drain handshake; the send is then released.

Pinned contract at this ordering:

- the parked heartbeat never reaches the old transport: the fence check in
  ``StreamInterface._write_bytes`` drops it;
- close's drain handshake completes and orders exactly one disconnect frame
  after the drop;
- reopen of the same object starts a fresh heartbeat session on the new
  transport, and the generation advances at every boundary;
- the final shutdown cancels the heartbeat timer, drains the in-flight
  counter, and leaves the exit-close registry empty.
"""

import threading
from typing import Any

import pytest

from ..protobuf import mesh_pb2
from ..stream_interface import (
    START1,
    START2,
    StreamInterface,
    _open_stream_interfaces,
)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("reset_mt_config")]

_WAIT_SECONDS = 10.0


def _toradio_frame(msg: mesh_pb2.ToRadio) -> bytes:
    """Frame one ToRadio protobuf exactly as ``_send_to_radio_impl`` does."""
    payload = msg.SerializeToString()
    return (
        bytes([START1, START2, (len(payload) >> 8) & 0xFF, len(payload) & 0xFF])
        + payload
    )


_DISCONNECT_FRAME = _toradio_frame(mesh_pb2.ToRadio(disconnect=True))
_HEARTBEAT_FRAME = _toradio_frame(mesh_pb2.ToRadio(heartbeat=mesh_pb2.Heartbeat()))


class _RecordingStream:
    """Minimal stream that records writes and reports closed state."""

    def __init__(self) -> None:
        self.written: list[bytes] = []
        self.closed = False

    @property
    def is_open(self) -> bool:
        """Report whether the stream is still open."""
        return not self.closed

    def write(self, data: bytes) -> int:
        """Record one write; writing to a closed stream is an error."""
        if self.closed:
            raise OSError("write on closed stream")
        self.written.append(bytes(data))
        return len(data)

    def flush(self) -> None:
        """Accept the transport flush contract without buffering state."""

    def read(self, length: int) -> bytes:
        """Report an idle device so the reader loop parks in its backoff."""
        _ = length
        return b""

    def close(self) -> None:
        """Mark the stream closed."""
        self.closed = True


class _OrderedRecordingStream(_RecordingStream):
    """Record whether heartbeat completion precedes the disconnect write."""

    def __init__(self, heartbeat_completed: threading.Event) -> None:
        super().__init__()
        self._heartbeat_completed = heartbeat_completed
        self.disconnect_after_heartbeat_completion: list[bool] = []

    def write(self, data: bytes) -> int:
        """Record ordering when the disconnect frame is written."""
        raw = bytes(data)
        if raw == _DISCONNECT_FRAME:
            self.disconnect_after_heartbeat_completion.append(
                self._heartbeat_completed.is_set()
            )
        return super().write(raw)


def test_parked_heartbeat_is_fenced_from_old_stream_across_close_reopen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A heartbeat parked past close must never write into the old transport."""
    iface = StreamInterface(noProto=True, connectNow=False)
    heartbeat_completed = threading.Event()
    stream1 = _OrderedRecordingStream(heartbeat_completed)
    iface.stream = stream1
    release_hb = threading.Event()
    hb_thread: threading.Thread | None = None
    closer: threading.Thread | None = None
    reader: threading.Thread | None = None
    reader2: threading.Thread | None = None
    try:
        iface.connect()
        iface.noProto = False  # let close() exercise the real disconnect frame
        reader = iface._rxThread

        gen_before = iface._connection_generation
        retire_records: list[int] = []
        retire_seen = threading.Event()
        real_disconnect = iface._delivery_runtime._disconnect

        def recording_disconnect(generation: int) -> Any:
            """Record the retired generation before delegating to the runtime."""
            retire_records.append(generation)
            retire_seen.set()
            return real_disconnect(generation)

        monkeypatch.setattr(
            iface._delivery_runtime, "_disconnect", recording_disconnect
        )

        hb_thread_entered = threading.Event()
        real_send_heartbeat = iface.sendHeartbeat

        def parked_send_heartbeat() -> None:
            """Park the heartbeat transport write until the retire step is seen."""
            hb_thread_entered.set()
            assert release_hb.wait(
                timeout=_WAIT_SECONDS
            ), "heartbeat send was never released"
            real_send_heartbeat()
            heartbeat_completed.set()

        monkeypatch.setattr(iface, "sendHeartbeat", parked_send_heartbeat)

        hb_thread = threading.Thread(target=iface._connected, daemon=True)
        hb_thread.start()
        assert hb_thread_entered.wait(timeout=_WAIT_SECONDS)
        # The parked heartbeat has written nothing yet (sanity for the drop check).
        assert _HEARTBEAT_FRAME not in b"".join(stream1.written)

        closer = threading.Thread(target=iface.close, daemon=True)
        closer.start()
        # Ordering requirement: release the parked send only once a lifetime
        # retire step is observed, so it resumes after the lifetime it was
        # fenced to has been retired. The reader and closer record their
        # retirement after releasing _heartbeat_lock, so either may appear
        # first; both lifetimes are checked after the threads finish.
        assert retire_seen.wait(timeout=_WAIT_SECONDS)

        release_hb.set()
        hb_thread.join(timeout=_WAIT_SECONDS)
        closer.join(timeout=2 * _WAIT_SECONDS)
        assert not closer.is_alive()

        # The parked heartbeat was dropped by the connection fence: the frame
        # never reached the old transport.
        assert _HEARTBEAT_FRAME not in b"".join(stream1.written)
        # Close's disconnect is written exactly once, after the drop and after
        # the parked heartbeat send completed.
        assert b"".join(stream1.written).count(_DISCONNECT_FRAME) == 1
        assert stream1.written[-1] == _DISCONNECT_FRAME
        assert stream1.disconnect_after_heartbeat_completion == [True]
        assert iface._closing is True
        assert iface._connection_generation > gen_before
        assert iface._heartbeat_inflight == 0
        if reader is not None:
            reader.join(timeout=_WAIT_SECONDS)
            assert not reader.is_alive()
        assert list(_open_stream_interfaces) == []
        assert gen_before in retire_records

        # Reopen the same object: noProto through connect() (skips the
        # unsatisfiable config wait), then real protocol writes for the fresh
        # heartbeat session.
        iface.noProto = True
        stream2 = _RecordingStream()
        iface.stream = stream2
        gen_after_close = iface._connection_generation
        iface.connect()
        iface.noProto = False
        assert iface._connection_generation > gen_after_close
        reader2 = iface._rxThread
        assert reader2 is not None and reader2.is_alive()

        iface._connected()  # production entry point once config completes
        assert _HEARTBEAT_FRAME in b"".join(stream2.written)

        timer = iface.heartbeatTimer
        iface.close()
        if reader2 is not None:
            reader2.join(timeout=_WAIT_SECONDS)
        assert timer is not None and timer.finished.is_set()
        assert iface.heartbeatTimer is None
        assert iface._heartbeat_inflight == 0
        assert list(_open_stream_interfaces) == []
    finally:
        release_hb.set()
        try:
            for thread in (hb_thread, closer):
                if thread is not None and thread.is_alive():
                    thread.join(timeout=2 * _WAIT_SECONDS)
        finally:
            try:
                iface.close()
            finally:
                for thread in (reader, reader2):
                    if thread is not None and thread.is_alive():
                        thread.join(timeout=_WAIT_SECONDS)
