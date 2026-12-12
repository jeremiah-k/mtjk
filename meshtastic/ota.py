"""Meshtastic ESP32 Unified OTA."""

import hashlib
import logging
import socket
import time
from typing import Callable, Protocol

from meshtastic.host_port import parseHostAndPort

logger = logging.getLogger(__name__)
OTA_SOCKET_TIMEOUT_SECONDS = 15
OTA_CHUNK_SIZE_BYTES = 1024
FILE_HASH_READ_CHUNK_SIZE_BYTES = 4096
# Device responses are short lines, so the cap only ever rejects a
# malfunctioning or foreign peer. A peer that never sends a newline cannot
# grow the buffer without bound.
OTA_MAX_RESPONSE_LINE_BYTES = 4096
# After the start command the device replies ERASING and then blocks
# synchronously inside its erase/begin step for the whole image region of the
# target app partition, sending nothing until the handshake result. The erase
# is proportional to the image size (multi-MB images on large-flash boards)
# and slow flash can take tens of seconds, so the ready budget covers it with
# margin while staying finite. A device that never answers the start command
# still fails per read after OTA_SOCKET_TIMEOUT_SECONDS, retryably.
OTA_READY_PHASE_TIMEOUT_SECONDS: float = 120.0
# The device verifies synchronously and short (hash finalize, image
# validation, boot-partition update) before answering, and it ACKs every
# received chunk during the transfer, so the verification loop first drains an
# ACK backlog and then reads the final line. The budget equals the per-read
# timeout, so a single stalled read keeps exactly the wait it had while a
# trickling peer is bounded by the phase.
OTA_VERIFY_PHASE_TIMEOUT_SECONDS: float = 15.0
OTA_PROGRESS_LOG_PERCENT_STEP: float = 5.0
MISSING_FIRMWARE_ERROR: str = "Firmware file {filename} does not exist"
EMPTY_FIRMWARE_ERROR: str = "Firmware file {filename} is empty"
READ_FIRMWARE_ERROR: str = "Unable to read firmware file {filename}: {error}"
OTA_DESTINATION_ENV_LABEL: str = "OTA destination"
INVALID_OTA_DESTINATION_ERROR: str = "Invalid OTA destination {destination!r}: {error}"
OTA_TRANSPORT_ERROR: str = "OTA transport to {endpoint} failed during {stage}: {error}"
OTA_RESPONSE_LINE_LIMIT_ERROR: str = (
    "Device response exceeded {limit} bytes during {stage}"
)
OTA_RESPONSE_ENCODING_ERROR: str = (
    "Device response was not valid UTF-8 during {stage}: {error}"
)
OTA_PHASE_TIMEOUT_ERROR: str = "Device did not finish {stage} within {limit} seconds"
DEFAULT_RESPONSE_STAGE: str = "read response"


def _monotonic_time() -> float:
    """Return the monotonic clock reading used for OTA phase budgets."""
    return time.monotonic()


def _format_endpoint(host: str, port: int) -> str:
    """Return a host:port string with IPv6 literals bracketed."""
    if ":" in host and not host.startswith("["):
        return f"[{host}]:{port}"
    return f"{host}:{port}"


class _SHA256Digest(Protocol):
    """Minimal digest protocol returned by hashlib.sha256()."""

    def update(self, data: bytes, /) -> None:
        """Update the digest with bytes."""

    def digest(self) -> bytes:
        """Return raw digest bytes."""
        ...  # pylint: disable=unnecessary-ellipsis

    def hexdigest(self) -> str:
        """Return digest as hexadecimal string."""
        ...  # pylint: disable=unnecessary-ellipsis


class OTAError(Exception):
    """Exception for OTA errors."""


class OTATransportError(OTAError):
    """Retryable transport failure before the final firmware write."""


def _phase_timeout_error(stage: str, budget_seconds: float | None) -> OTAError:
    """Build the non-retryable error for an expired OTA response-phase budget."""
    return OTAError(
        OTA_PHASE_TIMEOUT_ERROR.format(
            stage=stage,
            limit=budget_seconds,
        )
    )


class ESP32WiFiOTA:
    """ESP32 WiFi Unified OTA updates."""

    def __init__(self, filename: str, hostname: str, port: int = 3232) -> None:
        normalized_host, normalized_port = self._normalize_destination(hostname, port)
        self._filename = filename
        self._hostname = normalized_host
        self._port = normalized_port
        self._socket: socket.socket | None = None

        self._file_bytes: bytes = b""
        self._size = 0
        self._file_hash: _SHA256Digest = hashlib.sha256()
        self._refresh_firmware_metadata()

    @staticmethod
    def _normalize_destination(hostname: str, port: int) -> tuple[str, int]:
        """Validate and normalize OTA destination host/port."""
        try:
            return parseHostAndPort(
                hostname,
                default_port=port,
                env_var=OTA_DESTINATION_ENV_LABEL,
            )
        except ValueError as exc:
            raise OTAError(
                INVALID_OTA_DESTINATION_ERROR.format(
                    destination=hostname,
                    error=exc,
                )
            ) from exc

    def _refresh_firmware_metadata(self) -> tuple[int, _SHA256Digest]:
        """Refresh cached firmware size/hash from disk and validate non-empty file.

        Returns
        -------
        tuple[int, _SHA256Digest]
            The firmware size in bytes and corresponding SHA-256 digest.
        """
        image = bytearray()
        file_hash = hashlib.sha256()
        try:
            with open(self._filename, "rb") as firmware:
                for block in iter(
                    lambda: firmware.read(FILE_HASH_READ_CHUNK_SIZE_BYTES), b""
                ):
                    image.extend(block)
                    file_hash.update(block)
        except FileNotFoundError as exc:
            raise OTAError(
                MISSING_FIRMWARE_ERROR.format(filename=self._filename)
            ) from exc
        except OSError as exc:
            raise OTAError(
                READ_FIRMWARE_ERROR.format(filename=self._filename, error=exc)
            ) from exc
        size = len(image)
        if size == 0:
            raise OTAError(EMPTY_FIRMWARE_ERROR.format(filename=self._filename))
        self._file_bytes = bytes(image)
        self._size = size
        self._file_hash = file_hash
        return size, file_hash

    def _read_line(
        self,
        deadline: float | None = None,
        stage: str = DEFAULT_RESPONSE_STAGE,
        budget_seconds: float | None = None,
        read_timeout: float | None = None,
    ) -> str:
        """Read one newline-terminated response line within an optional budget.

        Parameters
        ----------
        deadline : float | None, optional
            Monotonic time by which the full line must arrive. Each blocking
            read is clamped to the per-read allowance, or to the remaining
            budget alone when no allowance is given; the caller restores the
            transfer timeout after the phase. ``None`` keeps the per-read
            socket timeout without a phase budget.
        stage : str, optional
            Human-readable phase label used in bound-violation errors.
        budget_seconds : float | None, optional
            The configured phase budget, reported in the timeout error.
        read_timeout : float | None, optional
            Per-read allowance for one blocking read. ``None`` clamps the
            read to the remaining phase budget alone, so the read waits out
            a silent peer for as long as the phase has left.

        Returns
        -------
        str
            The stripped response line.

        Raises
        ------
        OTAError
            When the line exceeds the response cap, is not valid UTF-8, or
            the phase budget expires. Budget expiry is observed two ways:
            before and after each read, and through a read that
            blocks past its clamp when the clamp is the remaining budget
            (no per-read allowance, or a remaining budget no larger than
            the allowance). Both describe a stalled peer rather than an
            ordinary socket fault, so they stay non-retryable. A timeout
            that fires after the full per-read allowance with budget
            remaining propagates as the underlying ``socket.timeout`` and
            stays retryable.
        """
        sock = self._socket
        if sock is None:
            raise ConnectionError("Socket not connected")

        line = b""
        while not line.endswith(b"\n"):
            clamp_is_budget = False
            if deadline is not None:
                remaining = deadline - _monotonic_time()
                if remaining <= 0:
                    raise _phase_timeout_error(stage, budget_seconds)
                if read_timeout is None:
                    clamp_is_budget = True
                    clamp = remaining
                else:
                    clamp_is_budget = remaining <= read_timeout
                    clamp = min(read_timeout, remaining)
                sock.settimeout(clamp)
            try:
                char = sock.recv(1)
            except socket.timeout as exc:
                if clamp_is_budget or (
                    deadline is not None and _monotonic_time() >= deadline
                ):
                    raise _phase_timeout_error(stage, budget_seconds) from exc
                raise

            # A relative socket timeout cannot enforce an absolute deadline
            # if the caller is descheduled between calculating it and recv().
            if deadline is not None and _monotonic_time() >= deadline:
                raise _phase_timeout_error(stage, budget_seconds)

            if not char:
                raise ConnectionError("Connection closed while waiting for response")

            line += char
            if len(line) >= OTA_MAX_RESPONSE_LINE_BYTES and not line.endswith(b"\n"):
                raise OTAError(
                    OTA_RESPONSE_LINE_LIMIT_ERROR.format(
                        limit=OTA_MAX_RESPONSE_LINE_BYTES,
                        stage=stage,
                    )
                )

        try:
            return line.decode("utf-8").strip()
        except UnicodeDecodeError as exc:
            raise OTAError(
                OTA_RESPONSE_ENCODING_ERROR.format(stage=stage, error=exc)
            ) from exc

    def _restore_transfer_timeout(self) -> None:
        """Restore the per-read transfer timeout after a bounded response phase."""
        if self._socket:
            self._socket.settimeout(OTA_SOCKET_TIMEOUT_SECONDS)

    def hashBytes(self) -> bytes:
        """Return the hash as bytes."""
        return self._file_hash.digest()

    # COMPAT_STABLE_SHIM: historical snake_case alias.
    def hash_bytes(self) -> bytes:
        """Compatibility alias for hashBytes()."""
        return self.hashBytes()

    def hashHex(self) -> str:
        """Return the hash as a hex string."""
        return self._file_hash.hexdigest()

    # COMPAT_STABLE_SHIM: historical snake_case alias.
    def hash_hex(self) -> str:
        """Compatibility alias for hashHex()."""
        return self.hashHex()

    def update(
        self, progress_callback: Callable[[int, int], None] | None = None
    ) -> None:
        """Perform the OTA update.

        Parameters
        ----------
        progress_callback : Callable[[int, int], None] | None, optional
            Callback invoked with ``(bytes_sent, total_bytes)`` during transfer.
            When not provided, progress is logged at INFO in coarse increments.

        Notes
        -----
        The ready and completion response phases are each bounded by
        ``OTA_READY_PHASE_TIMEOUT_SECONDS`` and
        ``OTA_VERIFY_PHASE_TIMEOUT_SECONDS``. Before the device reports
        ERASING, each ready-phase read is also bounded by the per-read
        transfer timeout, so a device that never answers the start command
        fails retryably; the silent erase wait that follows ERASING is
        bounded by the ready-phase budget alone. Exhausted budgets —
        observed before or after reads or through a read that blocks past its
        budget clamp — over-cap response lines, and non-UTF-8 responses
        raise the non-retryable ``OTAError``. A read that times out after
        the full per-read allowance during the initial handshake raises
        the retryable ``OTATransportError``. Once the final write starts,
        a transport error leaves the device state uncertain and must
        not trigger an automatic retry.
        """
        firmware_image = memoryview(self._file_bytes)
        size = self._size
        file_hash = self._file_hash
        if size == 0:
            raise OTAError(EMPTY_FIRMWARE_ERROR.format(filename=self._filename))

        if OTA_PROGRESS_LOG_PERCENT_STEP <= 0:
            raise ValueError("OTA_PROGRESS_LOG_PERCENT_STEP must be > 0")
        next_progress_log_percent = OTA_PROGRESS_LOG_PERCENT_STEP

        logger.info(
            "Starting OTA update with %s (%d bytes, hash %s)",
            self._filename,
            size,
            file_hash.hexdigest(),
        )

        final_write_started = False
        transport_stage = "connect"
        try:
            self._socket = socket.create_connection(
                (self._hostname, self._port),
                timeout=OTA_SOCKET_TIMEOUT_SECONDS,
            )
            logger.debug("Connected to %s:%d", self._hostname, self._port)

            # Send start command
            transport_stage = "send OTA start command"
            self._socket.sendall(f"OTA {size} {file_hash.hexdigest()}\n".encode())

            # Wait for OK from the device. Before ERASING, each read keeps
            # the per-read transfer timeout so a device that never answers
            # fails retryably; the erase wait after ERASING is bounded by
            # the ready budget alone because the device blocks silently
            # for the whole erase.
            transport_stage = "wait for OTA ready response"
            ready_deadline = _monotonic_time() + OTA_READY_PHASE_TIMEOUT_SECONDS
            erasing_seen = False
            while True:
                response = self._read_line(
                    deadline=ready_deadline,
                    stage=transport_stage,
                    budget_seconds=OTA_READY_PHASE_TIMEOUT_SECONDS,
                    read_timeout=None if erasing_seen else OTA_SOCKET_TIMEOUT_SECONDS,
                )
                if response == "OK":
                    break

                if response == "ERASING":
                    erasing_seen = True
                    logger.info("Device is erasing flash...")
                elif response.startswith("ERR "):
                    raise OTAError(f"Device reported error: {response}")
                else:
                    logger.warning("Unexpected response: %s", response)
            self._restore_transfer_timeout()

            sent_bytes = 0
            for offset in range(0, size, OTA_CHUNK_SIZE_BYTES):
                transport_stage = "send firmware chunk"
                chunk = firmware_image[offset : offset + OTA_CHUNK_SIZE_BYTES]
                # sendall cannot report how many bytes reached the peer on error.
                final_write_started = offset + len(chunk) == size
                self._socket.sendall(chunk)
                sent_bytes += len(chunk)

                if progress_callback is not None:
                    progress_callback(sent_bytes, size)
                else:
                    progress_percent = sent_bytes / size * 100
                    if (
                        sent_bytes == size
                        or progress_percent >= next_progress_log_percent
                    ):
                        logger.info(
                            "OTA progress: %.1f%% (%d/%d bytes)",
                            progress_percent,
                            sent_bytes,
                            size,
                        )
                        while next_progress_log_percent <= progress_percent:
                            next_progress_log_percent += OTA_PROGRESS_LOG_PERCENT_STEP

            # Wait for OK from device. The device ACKs every received chunk,
            # so this loop first drains an ACK backlog and then reads the
            # verification result; each read keeps the per-read transfer
            # timeout while the phase as a whole is bounded by the
            # verification budget.
            transport_stage = "wait for OTA completion response"
            logger.info("Firmware sent, waiting for verification...")
            verify_deadline = _monotonic_time() + OTA_VERIFY_PHASE_TIMEOUT_SECONDS
            while True:
                response = self._read_line(
                    deadline=verify_deadline,
                    stage=transport_stage,
                    budget_seconds=OTA_VERIFY_PHASE_TIMEOUT_SECONDS,
                    read_timeout=OTA_SOCKET_TIMEOUT_SECONDS,
                )
                if response == "OK":
                    logger.info("OTA update completed successfully!")
                    break

                if response.startswith("ERR "):
                    raise OTAError(f"OTA update failed: {response}")
                elif response != "ACK":
                    logger.warning("Unexpected final response: %s", response)
            self._restore_transfer_timeout()
        except OSError as exc:
            message = OTA_TRANSPORT_ERROR.format(
                endpoint=_format_endpoint(self._hostname, self._port),
                stage=transport_stage,
                error=exc,
            )
            if final_write_started:
                raise OTAError(
                    f"{message}. Firmware may have been received, check the device before retrying."
                ) from exc
            raise OTATransportError(message) from exc
        finally:
            if self._socket:
                self._socket.close()
                self._socket = None
