"""Mesh Interface class."""

# pylint: disable=C0302,R0801

import base64
import collections
import logging
import random
import sys
import threading
import time
import traceback
from types import MappingProxyType, TracebackType
from typing import IO, Any, Callable, ClassVar, Mapping, Sequence, TypeAlias, cast

try:
    import print_color  # type: ignore[import-untyped]
except ImportError:
    print_color = None

from pubsub import pub

import meshtastic.node
from meshtastic import _deadline, delivery
from meshtastic._core_constants import (
    BROADCAST_ADDR,
    DECODE_ERROR_KEY,
    LAST_DISCONNECT_SOURCE_TYPE_ERROR,
    NODELESS_WANT_CONFIG_ID,
)
from meshtastic._deadline import (
    _current_deadline,
    _DeadlineExpired,
    _operation_deadline,
    _remaining_timeout,
)
from meshtastic._interface_errors import _CONNECTION_WAIT_TIMEOUT_MSG
from meshtastic._interface_errors import MeshInterfaceError as _MeshInterfaceError
from meshtastic._publishing import publishing_thread as publishingThread
from meshtastic._response_types import ResponseHandler
from meshtastic.admin_response import _routing_rejection_reason
from meshtastic.cancellation import _cancellable_init, _check_cancelled
from meshtastic.display import DisplaySnapshot, _assemble_palette, _DisplayCapture
from meshtastic.errors import RequestRejectedError, RequestTimeoutError
from meshtastic.mesh_interface_runtime.connection_fence import (
    _connection_fence_begin,
    _connection_fence_end,
)
from meshtastic.mesh_interface_runtime.flows import (
    DEFAULT_TELEMETRY_TYPE,
    TelemetryType,
    _send_position_message,
)
from meshtastic.mesh_interface_runtime.node_view import NodeView
from meshtastic.mesh_interface_runtime.ports import (
    _NodeViewPort,
    _ReceivePipelinePort,
    _SendPipelinePort,
)
from meshtastic.mesh_interface_runtime.queue_send import (
    QUEUE_WAIT_TIMEOUT_SECONDS,
    QueueWaitError,
    _QueueSendRuntime,
)
from meshtastic.mesh_interface_runtime.receive_pipeline import (
    ReceivePipeline,
    _FromRadioContext,
    _PacketRuntimeContext,
    _PublicationIntent,
)
from meshtastic.mesh_interface_runtime.request_wait import (
    RETIRED_WAIT_REQUEST_ID_TTL_SECONDS,
    WAIT_ATTR_NAK,
    _RequestWaitRuntime,
)
from meshtastic.mesh_interface_runtime.send_pipeline import (
    PayloadData,
    SendPipeline,
)
from meshtastic.mesh_interface_runtime.send_pipeline import (
    extract_request_id_from_packet as _pipeline_extract_request_id_from_packet,
)
from meshtastic.mesh_interface_runtime.send_pipeline import (
    extract_request_id_from_sent_packet as _pipeline_extract_request_id_from_sent_packet,
)
from meshtastic.nodes import NodeQueryResult
from meshtastic.protobuf import (
    admin_pb2,
    channel_pb2,
    config_pb2,
    mesh_pb2,
    module_config_pb2,
    portnums_pb2,
)
from meshtastic.region_presets import RegionPresetInfo
from meshtastic.traceroute import TraceRouteResult
from meshtastic.util import (
    Acknowledgment,
    Timeout,
)

logger = logging.getLogger(__name__)

HEARTBEAT_INTERVAL_SECONDS = 300
CLOSE_HEARTBEAT_DRAIN_TIMEOUT_SECONDS = 15.0
"""Upper bound on how long close() waits for an in-flight heartbeat send.

A heartbeat frame is written by the transport in a single bounded call: serial
writes use SERIAL_WRITE_TIMEOUT (3.0s) and TCP writes use a select-guarded
WRITE_PROGRESS_TIMEOUT_SECONDS (10.0s) window per send. Fifteen seconds sits
comfortably above the largest transport write bound, so a healthy transport
always drains in flight and the wait only trips when the transport is wedged.
"""
CONNECT_WAIT_POLL_SECONDS = 0.2

PACKET_ID_MASK = 0xFFFFFFFF
PACKET_ID_COUNTER_MASK = 0x3FF
PACKET_ID_RANDOM_MAX = 0x3FFFFF
PACKET_ID_RANDOM_SHIFT_BITS = 10

QUEUE_WAIT_DELAY_SECONDS = 0.5

UNKNOWN_SNR_QUARTER_DB = -128
MISSING_NODE_NUM_ERROR_TEMPLATE = "NodeId {destination_id} has no numeric 'num' in DB"
NODE_NOT_FOUND_IN_DB_ERROR_TEMPLATE = "NodeId {destination_id} not found in DB"
NODE_NOT_FOUND_DB_UNAVAILABLE_ERROR_TEMPLATE = (
    "NodeId {destination_id} not found and node DB is unavailable"
)
HEX_NODE_ID_TAIL_CHARS = frozenset("0123456789abcdefABCDEF")
NO_RESPONSE_FIRMWARE_ERROR: str = (
    "No response from node. At least firmware 2.1.22 is required on the destination node."
)

JSONValue: TypeAlias = (
    None | bool | int | float | str | list["JSONValue"] | dict[str, "JSONValue"]
)


# Module-level cached predicates for _select_from_radio_branch to avoid
# recreating lambdas on every call. Each predicate follows the signature
# Callable[[mesh_pb2.FromRadio, _FromRadioContext], bool].
def _fr_has_my_info(fr: mesh_pb2.FromRadio, _ctx: Any) -> bool:
    return fr.HasField("my_info")


def _fr_has_metadata(fr: mesh_pb2.FromRadio, _ctx: Any) -> bool:
    return fr.HasField("metadata")


def _fr_has_node_info(fr: mesh_pb2.FromRadio, _ctx: Any) -> bool:
    return fr.HasField("node_info")


def _fr_is_config_complete_id(fr: mesh_pb2.FromRadio, ctx: Any) -> bool:
    return fr.config_complete_id != 0 and fr.config_complete_id == ctx.config_id


def _fr_has_channel(fr: mesh_pb2.FromRadio, _ctx: Any) -> bool:
    return fr.HasField("channel")


def _fr_has_packet(fr: mesh_pb2.FromRadio, _ctx: Any) -> bool:
    return fr.HasField("packet")


def _fr_has_log_record(fr: mesh_pb2.FromRadio, _ctx: Any) -> bool:
    return fr.HasField("log_record")


def _fr_has_queue_status(fr: mesh_pb2.FromRadio, _ctx: Any) -> bool:
    return fr.HasField("queueStatus")


def _fr_has_client_notification(fr: mesh_pb2.FromRadio, _ctx: Any) -> bool:
    return fr.HasField("clientNotification")


def _fr_has_mqtt_client_proxy_message(fr: mesh_pb2.FromRadio, _ctx: Any) -> bool:
    return fr.HasField("mqttClientProxyMessage")


def _fr_has_xmodem_packet(fr: mesh_pb2.FromRadio, _ctx: Any) -> bool:
    return fr.HasField("xmodemPacket")


def _fr_is_rebooted(fr: mesh_pb2.FromRadio, _ctx: Any) -> bool:
    return fr.HasField("rebooted") and fr.rebooted


def _fr_has_config_or_module_config(fr: mesh_pb2.FromRadio, _ctx: Any) -> bool:
    return fr.HasField("config") or fr.HasField("moduleConfig")


# Exported references for _select_from_radio_branch
_FR_HAS_MY_INFO = _fr_has_my_info
_FR_HAS_METADATA = _fr_has_metadata
_FR_HAS_NODE_INFO = _fr_has_node_info
_FR_IS_CONFIG_COMPLETE_ID = _fr_is_config_complete_id
_FR_HAS_CHANNEL = _fr_has_channel
_FR_HAS_PACKET = _fr_has_packet
_FR_HAS_LOG_RECORD = _fr_has_log_record
_FR_HAS_QUEUE_STATUS = _fr_has_queue_status
_FR_HAS_CLIENT_NOTIFICATION = _fr_has_client_notification
_FR_HAS_MQTT_CLIENT_PROXY_MESSAGE = _fr_has_mqtt_client_proxy_message
_FR_HAS_XMODEM_PACKET = _fr_has_xmodem_packet
_FR_IS_REBOOTED = _fr_is_rebooted
_FR_HAS_CONFIG_OR_MODULE_CONFIG = _fr_has_config_or_module_config


def _normalize_json_serializable(value: object) -> JSONValue:
    """Recursively normalize common non-JSON-native values into JSON-safe forms."""
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "base64:" + base64.b64encode(bytes(value)).decode("ascii")
    if isinstance(value, dict):
        return {
            str(key): _normalize_json_serializable(inner_value)
            for key, inner_value in value.items()
        }
    if isinstance(value, (list, tuple, set)):
        return [_normalize_json_serializable(item) for item in value]
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


def _format_missing_node_num_error(destination_id: int | str) -> str:
    """Return a consistent error message for nodes missing numeric IDs."""
    return MISSING_NODE_NUM_ERROR_TEMPLATE.format(destination_id=destination_id)


def _format_node_not_found_in_db_error(destination_id: int | str) -> str:
    """Return a consistent error for node IDs missing from an available node DB."""
    return NODE_NOT_FOUND_IN_DB_ERROR_TEMPLATE.format(destination_id=destination_id)


def _format_node_db_unavailable_error(destination_id: int | str) -> str:
    """Return a consistent error for node IDs when node DB is unavailable."""
    return NODE_NOT_FOUND_DB_UNAVAILABLE_ERROR_TEMPLATE.format(
        destination_id=destination_id
    )


def _extract_hex_node_id_body(destination_id: str) -> str | None:
    """Return an 8-hex node-id body when ``destination_id`` matches supported forms."""
    candidate = destination_id
    if destination_id.startswith("!"):
        candidate = destination_id[1:]
    elif destination_id.startswith(("0x", "0X")):
        candidate = destination_id[2:]
    if len(candidate) != 8:
        return None
    if not all(ch in HEX_NODE_ID_TAIL_CHARS for ch in candidate):
        return None
    return candidate


def _logger_has_visible_info_handler(target_logger: logging.Logger) -> bool:
    """Return True when INFO logs are visibly emitted to stdout."""
    if target_logger.disabled:
        return False
    if target_logger.getEffectiveLevel() > logging.INFO:
        return False

    logger_to_check: logging.Logger | None = target_logger
    while logger_to_check:
        for handler in logger_to_check.handlers:
            if handler.level > logging.INFO:
                continue
            stream = getattr(handler, "stream", None)
            if stream is sys.stdout:
                return True
            console = getattr(handler, "console", None)
            console_file = getattr(console, "file", None)
            if console_file is sys.stdout:
                return True
        logger_to_check = logger_to_check.parent
    return False


def _emit_response_summary(message: str) -> None:
    """Emit short response summaries with legacy stdout fallback semantics."""
    logger.info("%s", message)
    if not _logger_has_visible_info_handler(logger):
        print(message)


class MeshInterface:  # pylint: disable=R0902
    """Interface class for meshtastic devices.

    Properties:

    isConnected
    nodes
    debugOut
    """

    _queue_wait_timeout_seconds: ClassVar[float] = QUEUE_WAIT_TIMEOUT_SECONDS

    @property
    def _last_disconnect_source(self) -> str | None:
        """Return the latest transport disconnect source, if known."""
        value = self.__dict__.get("_last_disconnect_source")
        return value if isinstance(value, str) else None

    @_last_disconnect_source.setter
    def _last_disconnect_source(self, value: str | None) -> None:
        if value is not None and not isinstance(value, str):
            raise TypeError(
                LAST_DISCONNECT_SOURCE_TYPE_ERROR.format(type_name=type(value).__name__)
            )
        self.__dict__["_last_disconnect_source"] = value

    # Optional instance-only overrides used by bounded reconnect probes.
    _connect_wait_timeout_seconds: float
    _suppress_connect_failure_logging: bool

    MeshInterfaceError = _MeshInterfaceError
    """Historical nested exception alias preserved for public compatibility."""

    @_cancellable_init
    def __init__(
        self,
        debugOut: IO[str] | Callable[[str], Any] | None = None,
        noProto: bool = False,
        noNodes: bool = False,
        timeout: float = 300.0,
        *,
        cancelEvent: threading.Event | None = None,
    ) -> None:
        """Initialize the MeshInterface and configure runtime options.

        Parameters
        ----------
        debugOut : IO[str] | Callable[[str], Any] | None
            Destination for human-readable log lines; if provided the
            interface will publish device logs to this output. (Default value = None)
        noProto : bool
            If True, disable running the meshtastic protocol layer over the link
            (operate as a dumb serial client). (Default value = False)
        noNodes : bool
            If True, instruct the device not to send its node database on startup;
            only other configuration will be requested. (Default value = False)
        timeout : float
            Default timeout in seconds for operations that wait for replies.
        cancelEvent : threading.Event | None
            Optional caller-owned event. Setting it cancels construction and
            releases partial resources. It is not retained by a connected interface.

        """
        _check_cancelled(cancelEvent)
        self.debugOut = debugOut
        self.nodes: dict[str, dict[str, Any]] | None = None
        self.isConnected: threading.Event = threading.Event()
        self.noProto: bool = noProto
        self.localNode: meshtastic.node.Node = meshtastic.node.Node(
            self, -1, timeout=timeout, noProto=noProto
        )  # We fixup nodenum later
        self.myInfo: mesh_pb2.MyNodeInfo | None = None  # We don't have device info yet
        self.metadata: mesh_pb2.DeviceMetadata | None = (
            None  # We don't have device metadata yet
        )
        self.regionPresetMap: mesh_pb2.LoRaRegionPresetMap | None = None
        self.regionPresets: Mapping[int, RegionPresetInfo] = MappingProxyType({})
        self.lockdownStatus: mesh_pb2.LockdownStatus | None = None
        # ------------------------------------------------------------------
        # Locking contract for MeshInterface shared state.
        #
        # Shared mutable state is intentionally split by concern:
        # - _response_handlers_lock: responseHandlers map + response wait errors
        #   + _response_wait_acks + _active_wait_request_ids
        #   + _retired_wait_request_ids
        # - _heartbeat_lock: _closing, heartbeatTimer, _heartbeat_inflight,
        #   _heartbeat_session, _connection_generation, isConnected,
        #   _bootstrap_decode_error_count
        # - _packet_id_lock: currentPacketId generation
        # - _queue_lock: queue + queueStatus
        # - _node_db_lock: nodes/nodesByNum/_localChannels plus myInfo/metadata
        #   and local config/module config copies that are updated from RX thread.
        #
        # Deadlock-avoidance rule:
        # - Do not hold more than one MeshInterface lock at a time.
        # - If a future change must nest locks, establish and document a single
        #   global order in this block before introducing nested acquisition.
        #
        # Current implementation follows the no-nesting rule by acquiring one
        # lock, copying/snapshotting needed state, and doing I/O/callbacks after
        # releasing the lock.
        # ------------------------------------------------------------------
        # responseHandlers is shared by _add_response_handler (sendData path) and
        # _handle_packet_from_radio (receive thread). Use this lock to serialize
        # responseHandlers access across those call sites.
        self._response_handlers_lock = threading.RLock()
        self.responseHandlers: dict[int, ResponseHandler] = (
            {}
        )  # A map from request ID to the handler
        self._response_wait_errors: dict[tuple[str, int], str] = {}
        self._response_wait_acks: set[tuple[str, int]] = set()
        self._active_wait_request_ids: dict[str, set[int]] = {}
        self._retired_wait_request_ids: dict[str, dict[int, float]] = {}
        self.failure: BaseException | None = (
            None  # If we've encountered a fatal exception it will be kept here
        )
        self._bootstrap_decode_error_count = 0
        self._timeout: Timeout = Timeout(maxSecs=timeout)
        self._acknowledgment: Acknowledgment = Acknowledgment()
        self.heartbeatTimer: threading.Timer | None = None
        self._heartbeat_lock = threading.RLock()
        # Track heartbeat sends that have passed the _closing gate but have not
        # finished I/O yet. close() waits on this to avoid post-close sends.
        self._heartbeat_inflight = 0
        # Identity token for the active heartbeat schedule. Claimed when a
        # connected session marks itself connected and retired when that
        # session ends, so a callback waiting to start can never adopt a
        # session it does not belong to. Deliberately independent of the
        # transport generation: bare generation bumps happen without a
        # session transition (for example an automatic TCP reconnect keeps
        # the same connected session alive).
        self._heartbeat_session = 0
        # Monotonic connection-lifetime counter. Bumped when close() begins and
        # when a reconnect starts binding a new transport, so a heartbeat send
        # fenced to an older generation can never write into a replacement
        # transport. Guarded by _heartbeat_lock alongside the in-flight
        # accounting it fences.
        self._connection_generation = 0
        self._heartbeat_idle_condition = threading.Condition(self._heartbeat_lock)
        self._packet_id_lock = threading.Lock()
        self._delivery_runtime = delivery._DeliveryRuntime()
        self._queue_lock = threading.RLock()
        self._display_capture_lock = threading.Lock()
        self._display_capture: _DisplayCapture | None = None
        self._display_palette: mesh_pb2.DisplayPalette | None = None
        # Guard node DB plus configuration state updated by the receive thread:
        # nodes/nodesByNum/_localChannels and myInfo/metadata/configId/localNode config copies.
        self._node_db_lock = threading.RLock()
        self._closing = False
        self.currentPacketId: int = random.randint(0, PACKET_ID_MASK)
        self.nodesByNum: dict[int, dict[str, Any]] | None = None
        self.noNodes: bool = noNodes
        self.configId: int | None = NODELESS_WANT_CONFIG_ID if noNodes else None
        self.gotResponse: bool = False  # used in gpio read
        self.mask: int | None = None  # legacy GPIO mask fallback (remote_hardware)
        self.queueStatus: mesh_pb2.QueueStatus | None = None
        self.queue: collections.OrderedDict[int, mesh_pb2.ToRadio | bool] = (
            collections.OrderedDict()
        )
        self._localChannels: list[channel_pb2.Channel] = []
        self._request_wait_runtime = _RequestWaitRuntime(
            lock=self._response_handlers_lock,
            get_response_handlers=lambda: self.responseHandlers,
            get_wait_errors=lambda: self._response_wait_errors,
            get_wait_acks=lambda: self._response_wait_acks,
            get_active_wait_request_ids=lambda: self._active_wait_request_ids,
            get_retired_wait_request_ids=lambda: self._retired_wait_request_ids,
            get_acknowledgment=lambda: self._acknowledgment,
            get_timeout=lambda: self._timeout,
            retired_wait_ttl_seconds=RETIRED_WAIT_REQUEST_ID_TTL_SECONDS,
        )
        self._queue_send_runtime = _QueueSendRuntime(
            lock=self._queue_lock,
            get_queue=lambda: self.queue,
            get_queue_status=lambda: self.queueStatus,
            set_queue_status=self._set_queue_status,
            queue_wait_delay_seconds=QUEUE_WAIT_DELAY_SECONDS,
            queue_wait_timeout_seconds=self._queue_wait_timeout_seconds,
            abort_wait=self._queue_wait_abort_reason,
            uses_tx_queue_capacity=self._packet_uses_tx_queue_capacity,
        )
        self._from_radio_dispatch_map_cache: (
            dict[str, Callable[[_FromRadioContext], list[_PublicationIntent]]] | None
        ) = None
        self._receive_pipeline = ReceivePipeline(_ReceivePipelinePort(self))
        self._send_pipeline = SendPipeline(_SendPipelinePort(self))
        self._node_view = NodeView(_NodeViewPort(self))

        # We could have just not passed in debugOut to MeshInterface, and instead told consumers to subscribe to
        # the meshtastic.log.line publish instead.  Alas though changing that now would be a breaking API change
        # for any external consumers of the library.
        if debugOut:
            pub.subscribe(MeshInterface._print_log_line, "meshtastic.log.line")

    def _packet_uses_tx_queue_capacity(self, to_radio: mesh_pb2.ToRadio) -> bool:
        """Return whether ``to_radio`` consumes firmware RF TX-queue capacity.

        Firmware loopback-delivers packets addressed to the local node without
        enqueueing them for RF transmission. QueueStatus therefore describes an
        unrelated resource for those packets and must not block their delivery.
        Until the local node number is known, retain the conservative historical
        behavior and treat packets as RF-queue consumers.
        """
        if not to_radio.HasField("packet"):
            return True
        # Read myInfo without _node_db_lock on purpose. Queue classification can
        # run while _queue_lock is held, and the lock contract forbids nested
        # MeshInterface lock acquisition. One attribute snapshot is sufficient.
        my_info = self.myInfo
        if my_info is None:
            return True
        return to_radio.packet.to != my_info.my_node_num

    def _queue_wait_abort_reason(self) -> str | None:
        """Return why a blocked TX-queue wait can no longer make progress."""
        if self.failure is not None:
            return f"interface failure: {self.failure}"
        if self._closing:
            return "interface is closing"
        disconnect_source = self._last_disconnect_source
        if disconnect_source and not self.isConnected.is_set():
            return f"interface disconnected ({disconnect_source})"
        return None

    def _set_queue_status(self, queue_status: mesh_pb2.QueueStatus | None) -> None:
        """Set the queueStatus attribute directly."""
        self.queueStatus = queue_status

    def getRegionPresetInfo(self, region: int | str | None) -> RegionPresetInfo | None:
        """Return firmware-declared compatibility data for ``region``, if present.

        ``region`` may be the protobuf enum integer, its stringified form, or
        ``None``/a malformed value; anything non-convertible yields ``None``.
        """
        if region is None:
            return None
        try:
            region_id = int(region)
        except (TypeError, ValueError):
            return None
        with self._node_db_lock:
            return self.regionPresets.get(region_id)

    def get_region_preset_info(
        self, region: int | str | None
    ) -> RegionPresetInfo | None:
        """Snake-case alias for :meth:`getRegionPresetInfo`."""
        return self.getRegionPresetInfo(region)

    def getAllowedModemPresets(self, region: int) -> tuple[int, ...] | None:
        """Return legal modem presets or ``None`` when firmware supplied no constraint."""
        info = self.getRegionPresetInfo(region)
        return None if info is None else info.presets

    def get_allowed_modem_presets(self, region: int) -> tuple[int, ...] | None:
        """Snake-case alias for :meth:`getAllowedModemPresets`."""
        return self.getAllowedModemPresets(region)

    @staticmethod
    def _print_log_line(line: str, interface: Any) -> None:
        """Print one device log line to the configured debug output sink."""
        if print_color is not None and interface.debugOut == sys.stdout:
            if "DEBUG" in line:
                print_color.print(line, color=cast(Any, "cyan"))
            elif "INFO" in line:
                print_color.print(line, color="white")
            elif "WARN" in line:
                print_color.print(line, color="yellow")
            elif "ERR" in line:
                print_color.print(line, color="red")
            else:
                print_color.print(line)
        elif callable(interface.debugOut):
            interface.debugOut(line)
        elif hasattr(interface.debugOut, "write"):
            interface.debugOut.write(line + "\n")

    def _handle_log_line(self, line: str) -> None:
        """Publish a device log line after stripping a trailing newline."""
        if line.endswith("\n"):
            line = line[:-1]
        pub.sendMessage("meshtastic.log.line", line=line, interface=self)

    def _handle_log_record(self, record: mesh_pb2.LogRecord) -> None:
        """Handle a protobuf log record by forwarding its message text."""
        self._handle_log_line(record.message)

    def _prepare_for_connect(self) -> None:
        """Reset connection-lifecycle state so a new connect attempt can succeed.

        Called by transport connect implementations (e.g. StreamInterface.connect)
        before starting a fresh reader/handshake cycle.  Resets flags that were
        set by a previous close() so that the new attempt is not treated as a
        no-op or early-return path.
        """
        with self._heartbeat_lock:
            self._closing = False
            self._bootstrap_decode_error_count = 0

    def _bump_connection_generation(self) -> None:
        """Open a new connection lifetime by invalidating fenced sends.

        Called from transport connect implementations before any code that can
        bind a replacement transport, so a heartbeat send marked in flight in a
        previous lifetime can never pass the connection fence after a
        replacement transport exists. Taking only _heartbeat_lock keeps the
        no-nested-MeshInterface-locks contract intact; callers may hold the
        transport connect lock, which is ordered before _heartbeat_lock
        everywhere (nothing takes the connect lock while holding
        _heartbeat_lock).

        A transport can bind its first socket before the base constructor
        creates the heartbeat lock (``TCPInterface`` calls ``myConnect()``
        before ``StreamInterface.__init__``). That initial lifetime has no
        heartbeat to invalidate, so the bump is a no-op when the lock does not
        exist yet.
        """
        heartbeat_lock = getattr(self, "_heartbeat_lock", None)
        if heartbeat_lock is None:
            return
        with heartbeat_lock:
            self._connection_generation = getattr(self, "_connection_generation", 0) + 1

    def _record_bootstrap_decode_error(self) -> int:
        """Record one malformed protocol frame observed before connection completes."""
        with self._heartbeat_lock:
            if self.isConnected.is_set():
                return 0
            self._bootstrap_decode_error_count += 1
            return self._bootstrap_decode_error_count

    def _bootstrap_decode_error_count_snapshot(self) -> int:
        """Return the current bootstrap decode-error count under the lifecycle lock."""
        with self._heartbeat_lock:
            return self._bootstrap_decode_error_count

    def close(self) -> None:
        """Shut down the interface and send a disconnect to the radio.

        Marks the interface as closing, cancels any scheduled heartbeat timer,
        then waits up to CLOSE_HEARTBEAT_DRAIN_TIMEOUT_SECONDS for any
        in-flight heartbeat send to finish. On timeout the transport write is
        presumed wedged: a warning is logged, the disconnect message is skipped
        (a second unsynchronized write could interleave bytes with the stuck
        heartbeat write), and the remaining teardown still runs so resources
        are released. A healthy transport drains well within the bound and the
        disconnect message is emitted as usual.
        """
        # Handle case where __init__ returned early before parent initialization
        heartbeat_lock = getattr(self, "_heartbeat_lock", None)
        heartbeat_idle_condition = getattr(self, "_heartbeat_idle_condition", None)
        heartbeat_drained = True
        if heartbeat_lock is not None:
            with heartbeat_lock:
                if self._closing:
                    return
                self._closing = True
                # Begin a new (closed) connection lifetime: any heartbeat send
                # still parked in the previous lifetime is fenced off from the
                # transports bound from here on, including a replacement
                # transport bound by a later reconnect.
                retired_generation = self._connection_generation
                self._connection_generation += 1
                # A cancelled timer may already be runnable. Retire its
                # schedule even if a later connect clears the closing flag.
                self._heartbeat_session += 1
                timer = self.heartbeatTimer
                self.heartbeatTimer = None
            if hasattr(self, "_delivery_runtime"):
                self._delivery_runtime._disconnect(retired_generation)
            if timer:
                timer.cancel()
            # Extra complexity is intentional: a callback can pass the _closing
            # check and begin sendHeartbeat() just before close() starts. Wait
            # until any such in-flight send completes so close() provides a
            # strong "no heartbeat after close returns" guarantee. The wait is
            # bounded because the guarantee cannot hold for a transport whose
            # writes never return, and close() must stay able to release
            # resources (including the CLI's signal teardown path).
            if isinstance(heartbeat_idle_condition, threading.Condition):
                with heartbeat_lock:
                    heartbeat_drained = heartbeat_idle_condition.wait_for(
                        lambda: self._heartbeat_inflight == 0,
                        timeout=CLOSE_HEARTBEAT_DRAIN_TIMEOUT_SECONDS,
                    )
            if not heartbeat_drained:
                logger.warning(
                    "close() timed out after %.1fs waiting for an in-flight "
                    "heartbeat send to finish; skipping the disconnect frame "
                    "because the transport write appears wedged.",
                    CLOSE_HEARTBEAT_DRAIN_TIMEOUT_SECONDS,
                )
            elif not self.noProto:
                try:
                    self._send_disconnect()
                except (OSError, MeshInterface.MeshInterfaceError):
                    logger.debug(
                        "Failed to send disconnect during close(); continuing shutdown.",
                        exc_info=True,
                    )
                except TypeError:
                    is_finalizing = getattr(sys, "is_finalizing", None)
                    if not (callable(is_finalizing) and is_finalizing()):
                        raise
                    logger.debug(
                        "Failed to send disconnect during interpreter finalization; continuing shutdown.",
                        exc_info=True,
                    )
        if hasattr(self, "_display_capture_lock"):
            self._cancel_display_capture()
        request_wait_runtime = getattr(self, "_request_wait_runtime", None)
        if request_wait_runtime is not None:
            request_wait_runtime.clear_response_handlers()

        # debugOut is caller-owned (often shared via outer context managers);
        # do not close it here. Only clear our reference on shutdown.
        if hasattr(self, "debugOut"):
            self.debugOut = None

    def __enter__(self) -> "MeshInterface":
        """Enter a context for use with the with statement and return this MeshInterface instance.

        Returns
        -------
        'MeshInterface'
            This MeshInterface instance.
        """
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        """Handle context-manager exit: log any exception information and close the interface.

        If an exception occurred within the with-block (exc_type is not None),
        any exception raised by close() is logged and suppressed so the original
        exception propagates. If no with-block exception occurred, close() exceptions
        are allowed to propagate normally.

        Parameters
        ----------
        exc_type : type[BaseException] | None
            The exception class if an exception was raised, otherwise None.
        exc_value : BaseException | None
            The exception instance if one was raised, otherwise None.
        trace : TracebackType | None
            The traceback object for the exception if present, otherwise None.
        """
        if exc_type is not None and exc_value is not None:
            if isinstance(exc_value, (SystemExit, KeyboardInterrupt)):
                logger.debug("Exiting (%s: %s)", exc_type.__name__, exc_value)
            else:
                logger.error(
                    "An exception of type %s with value %s has occurred",
                    exc_type,
                    exc_value,
                )
                if trace is not None:
                    logger.error("Traceback:\n%s", "".join(traceback.format_tb(trace)))
        try:
            self.close()
        except Exception:
            if exc_type is not None:
                logger.warning(
                    "close() failed while unwinding an existing exception.",
                    exc_info=True,
                )
            else:
                raise

    def showInfo(self, file: IO[str] | None = None) -> str:
        """Return a human-readable JSON summary of the mesh interface.

        Delegates to self.node_view.showInfo().
        """
        return self._node_view.show_info(file)

    def queryNodes(
        self,
        *,
        includeSelf: bool = True,
        roleFilter: Sequence[str] | None = None,
        hwModelFilter: Sequence[str] | None = None,
        sortField: str | None = None,
        sortDirection: str | None = None,
        limit: int = 0,
    ) -> NodeQueryResult:
        """Return detached cached node records without printing or radio I/O.

        Filters are case-insensitive substrings: alternatives within one filter
        combine with OR and the two filters combine with AND. Sorting accepts
        the same aliases and dotted paths as showNodes; numeric values default
        descending and text ascending, with missing values last. The default
        sort is newest lastHeard first. A zero limit returns every match.

        Raises
        ------
        ValueError
            If the limit, filters, sort field, or direction are invalid.

        Returns
        -------
        NodeQueryResult
            Copied records with counts and capture time. No receive-thread
            updates or caller edits can change the other side's records.
        """
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 0:
            raise ValueError("limit must be a non-negative integer")
        if not isinstance(includeSelf, bool):
            raise ValueError("includeSelf must be a boolean")
        if sortDirection not in (None, "asc", "desc"):
            raise ValueError("sortDirection must be 'asc' or 'desc'")
        if sortField is not None and (
            not isinstance(sortField, str) or not sortField.strip()
        ):
            raise ValueError("sortField must be a non-empty field path or alias")
        for name, patterns in (
            ("roleFilter", roleFilter),
            ("hwModelFilter", hwModelFilter),
        ):
            if patterns is not None and (
                not isinstance(patterns, Sequence)
                or isinstance(patterns, str)
                or not all(isinstance(pattern, str) for pattern in patterns)
            ):
                raise ValueError(f"{name} must be a sequence of strings")
        return self._node_view._query_nodes(
            include_self=includeSelf,
            role_filter=list(roleFilter) if roleFilter is not None else None,
            hw_model_filter=list(hwModelFilter) if hwModelFilter is not None else None,
            sort_field=sortField,
            sort_direction=sortDirection,
            limit=limit,
            validate_sort=True,
        )

    def showNodes(
        self,
        includeSelf: bool = True,
        showFields: list[str] | None = None,
        *,
        roleFilter: list[str] | None = None,
        hwModelFilter: list[str] | None = None,
        sortField: str | None = None,
        sortDirection: str | None = None,
        limit: int = 0,
    ) -> str:
        """Produce a formatted table summarizing known mesh nodes.

        Delegates to self.node_view.showNodes().
        """
        return self._node_view.show_nodes(
            includeSelf,
            showFields,
            roleFilter=roleFilter,
            hwModelFilter=hwModelFilter,
            sortField=sortField,
            sortDirection=sortDirection,
            limit=limit,
        )

    def showSummary(self) -> str:
        """Produce a compact at-a-glance summary of the local node and mesh.

        Renders the local node identity, radio settings, recent mesh activity,
        and active channels as sectioned tables instead of the raw JSON dumps
        used by ``showInfo``.

        Delegates to self.node_view.show_summary().
        """
        return self._node_view.show_summary()

    def getNode(
        self,
        nodeId: str,
        requestChannels: bool = True,
        requestChannelAttempts: int = 3,
        timeout: float = 300.0,
    ) -> meshtastic.node.Node:
        """Get the Node object for the given node identifier.

        Delegates to self.node_view.getNode().
        """
        return self._node_view.get_node(
            nodeId, requestChannels, requestChannelAttempts, timeout
        )

    # pylint: disable=too-many-positional-arguments
    def sendText(
        self,
        text: str,
        destinationId: int | str = BROADCAST_ADDR,
        wantAck: bool = False,
        wantResponse: bool = False,
        onResponse: Callable[[dict[str, Any]], Any] | None = None,
        channelIndex: int = 0,
        portNum: portnums_pb2.PortNum.ValueType = portnums_pb2.PortNum.TEXT_MESSAGE_APP,
        replyId: int | None = None,
        hopLimit: int | None = None,
    ) -> mesh_pb2.MeshPacket:
        """Send UTF-8 text to a node (or broadcast) and return the transmitted MeshPacket.

        Parameters
        ----------
        text : str
            Message text to send; encoded as UTF-8 for transport.
        destinationId : int | str
            Target node as numeric node number or node ID string; use BROADCAST_ADDR
            to send to all nodes. (Default value = BROADCAST_ADDR)
        replyId : int | None
            If provided, marks this packet as a response to the given message ID. (Default value = None)
        wantAck : bool
            If True, request transport-level acknowledgment. (Default value = False)
        wantResponse : bool
            If True, request an application-level response. (Default value = False)
        onResponse : Callable[[dict[str, Any]], Any] | None
            Optional callback for the response. (Default value = None)
        channelIndex : int
            Channel index to send on. (Default value = 0)
        portNum : portnums_pb2.PortNum.ValueType
            Application port number for the text message. (Default value = portnums_pb2.PortNum.TEXT_MESSAGE_APP)
        hopLimit : int | None
            Optional hop limit override for the outgoing packet. (Default value = None)

        Returns
        -------
        mesh_pb2.MeshPacket
            The packet that was sent; its `id` field will be populated and can be used to track acknowledgments or naks.
        """
        return self._send_pipeline.send_text(
            text,
            destinationId=destinationId,
            wantAck=wantAck,
            wantResponse=wantResponse,
            onResponse=onResponse,
            channelIndex=channelIndex,
            portNum=portNum,
            replyId=replyId,
            hopLimit=hopLimit,
        )

    # pylint: disable=too-many-positional-arguments
    def sendAlert(
        self,
        text: str,
        destinationId: int | str = BROADCAST_ADDR,
        onResponse: Callable[[dict[str, Any]], Any] | None = None,
        channelIndex: int = 0,
        hopLimit: int | None = None,
    ) -> mesh_pb2.MeshPacket:
        """Send a high-priority alert text to a node, which may trigger special notifications on clients.

        Parameters
        ----------
        text : str
            Alert text to send.
        destinationId : int | str
            Node ID or node number to receive the alert (defaults to broadcast).
        onResponse : Callable[[dict[str, Any]], Any] | None
            Optional callback invoked if a response is received for this message. (Default value = None)
        channelIndex : int
            Channel index to use when sending. (Default value = 0)
        hopLimit : int | None
            Optional hop limit override for the outgoing packet. (Default value = None)

        Returns
        -------
        mesh_pb2.MeshPacket
            The sent mesh packet with its `id` populated.
        """
        return self._send_pipeline.send_alert(
            text,
            destinationId=destinationId,
            onResponse=onResponse,
            channelIndex=channelIndex,
            hopLimit=hopLimit,
        )

    def sendMqttClientProxyMessage(self, topic: str, data: bytes) -> None:
        """Send an MQTT client-proxy message through the radio.

        Parameters
        ----------
        topic : str
            MQTT topic to forward.
        data : bytes
            MQTT payload to forward.
        """
        self._send_pipeline.send_mqtt_client_proxy_message(topic, data)

    def sendData(  # pylint: disable=R0913,too-many-positional-arguments
        self,
        data: "PayloadData",
        destinationId: int | str = BROADCAST_ADDR,
        portNum: portnums_pb2.PortNum.ValueType = portnums_pb2.PortNum.PRIVATE_APP,
        wantAck: bool = False,
        wantResponse: bool = False,
        onResponse: Callable[[dict[str, Any]], Any] | None = None,
        onResponseAckPermitted: bool = False,
        channelIndex: int = 0,
        hopLimit: int | None = None,
        pkiEncrypted: bool = False,
        publicKey: bytes | None = None,
        priority: mesh_pb2.MeshPacket.Priority.ValueType = mesh_pb2.MeshPacket.Priority.RELIABLE,
        replyId: int | None = None,
    ) -> mesh_pb2.MeshPacket:
        """Send a payload to a mesh node.

        Parameters
        ----------
        data : Any
            Payload to send; protobuf messages are serialized to bytes.
        destinationId : int | str
            Destination node identifier (node id string, numeric node number,
            `BROADCAST_ADDR`, or `LOCAL_ADDR`).
        portNum : portnums_pb2.PortNum.ValueType
            Application port number for the payload.
        wantAck : bool
            Request link-layer ACK for this packet.
        wantResponse : bool
            Register a response handler for this packet.
        onResponse : Callable[[dict[str, Any]], Any] | None
            Optional callback invoked for matching responses.
        onResponseAckPermitted : bool
            Whether ACK-only responses should trigger `onResponse`.
        channelIndex : int
            Channel index used to transmit the packet.
        hopLimit : int | None
            Optional hop-limit override for the packet.
        pkiEncrypted : bool
            Whether to request PKI encryption for this payload.
        publicKey : bytes | None
            Optional destination public key used for PKI encryption.
        priority : mesh_pb2.MeshPacket.Priority.ValueType
            Mesh packet priority for retransmission behavior.
        replyId : int | None
            Optional mesh packet id to set in `reply_id`.

        Returns
        -------
        mesh_pb2.MeshPacket
            The packet object that was enqueued for transmission.

        Notes
        -----
        Request-scoped wait/error bookkeeping is intentionally implemented in
        `_send_data_with_wait()` and is not part of the public `sendData()`
        contract.
        """
        return self._send_pipeline.send_data(
            data,
            destinationId=destinationId,
            portNum=portNum,
            wantAck=wantAck,
            wantResponse=wantResponse,
            onResponse=onResponse,
            onResponseAckPermitted=onResponseAckPermitted,
            channelIndex=channelIndex,
            hopLimit=hopLimit,
            pkiEncrypted=pkiEncrypted,
            publicKey=publicKey,
            priority=priority,
            replyId=replyId,
        )

    def sendDataWithOutcome(
        self,
        data: PayloadData,
        destinationId: int | str = BROADCAST_ADDR,
        portNum: portnums_pb2.PortNum.ValueType = portnums_pb2.PortNum.PRIVATE_APP,
        *,
        timeout: float = 30.0,
        channelIndex: int = 0,
        hopLimit: int | None = None,
    ) -> delivery.DeliveryOutcome:
        """Send a reliable mesh packet and report its queue and routing observations.

        Directed sends wait for the destination, even when a relay is heard.
        Broadcasts can report a relay observation. A timeout may retain an
        observed queue result or relay ACK. Device replies and configuration
        readback remain separate application operations.
        """
        if self.noProto:
            raise self.MeshInterfaceError("A protocol connection is required")
        with _deadline._operation_deadline(timeout) as deadline:
            self._wait_connected()
            with self._heartbeat_lock:
                generation = self._connection_generation
                connected = self.isConnected.is_set() and not self._closing
            with self._node_db_lock:
                origin = self.localNode.nodeNum
            pending = self._delivery_runtime._begin(origin, deadline, generation)
            if (
                not connected
                or not self.isConnected.is_set()
                or generation != self._connection_generation
            ):
                raise self.MeshInterfaceError(
                    "Connection lost before packet submission"
                )
            return self._send_pipeline._send_for_outcome(
                pending,
                data,
                destinationId,
                portNum,
                timeout=timeout,
                channel_index=channelIndex,
                hop_limit=hopLimit,
            )

    def sendTextWithOutcome(
        self,
        text: str,
        destinationId: int | str = BROADCAST_ADDR,
        *,
        timeout: float = 30.0,
        channelIndex: int = 0,
        hopLimit: int | None = None,
    ) -> delivery.DeliveryOutcome:
        """Send UTF-8 text and report queue, relay, and destination feedback."""
        return self.sendDataWithOutcome(
            text.encode("utf-8"),
            destinationId,
            portnums_pb2.PortNum.TEXT_MESSAGE_APP,
            timeout=timeout,
            channelIndex=channelIndex,
            hopLimit=hopLimit,
        )

    # pylint: disable=too-many-arguments,too-many-positional-arguments
    def _send_data_with_wait(
        self,
        data: "PayloadData",
        destinationId: int | str = BROADCAST_ADDR,
        portNum: portnums_pb2.PortNum.ValueType = portnums_pb2.PortNum.PRIVATE_APP,
        *,
        wantAck: bool = False,
        wantResponse: bool = False,
        onResponse: Callable[[dict[str, Any]], Any] | None = None,
        onResponseAckPermitted: bool = False,
        responseMatcher: Callable[[dict[str, Any]], bool] | None = None,
        responseFeedbackMatcher: Callable[[dict[str, Any]], bool] | None = None,
        channelIndex: int = 0,
        hopLimit: int | None = None,
        pkiEncrypted: bool = False,
        publicKey: bytes | None = None,
        priority: mesh_pb2.MeshPacket.Priority.ValueType = mesh_pb2.MeshPacket.Priority.RELIABLE,
        replyId: int | None = None,
        response_wait_attr: str | None = None,
    ) -> mesh_pb2.MeshPacket:
        """Send payload data while optionally pre-registering scoped wait bookkeeping."""
        return self._send_pipeline._send_data_with_wait(
            data,
            destinationId=destinationId,
            portNum=portNum,
            wantAck=wantAck,
            wantResponse=wantResponse,
            onResponse=onResponse,
            onResponseAckPermitted=onResponseAckPermitted,
            responseMatcher=responseMatcher,
            responseFeedbackMatcher=responseFeedbackMatcher,
            channelIndex=channelIndex,
            hopLimit=hopLimit,
            pkiEncrypted=pkiEncrypted,
            publicKey=publicKey,
            priority=priority,
            replyId=replyId,
            response_wait_attr=response_wait_attr,
        )

    def _add_response_handler(
        self,
        requestId: int,
        callback: Callable[[dict[str, Any]], Any],
        ackPermitted: bool = False,
        matcher: Callable[[dict[str, Any]], bool] | None = None,
    ) -> None:
        """Register a response callback for a specific request identifier."""
        self._send_pipeline._add_response_handler(
            requestId,
            callback,
            ackPermitted=ackPermitted,
            matcher=matcher,
        )

    # pylint: disable=too-many-positional-arguments
    def _send_packet(
        self,
        meshPacket: mesh_pb2.MeshPacket,
        destinationId: int | str = BROADCAST_ADDR,
        wantAck: bool = False,
        hopLimit: int | None = None,
        pkiEncrypted: bool | None = False,
        publicKey: bytes | None = None,
    ) -> mesh_pb2.MeshPacket:
        """Send a MeshPacket to a specific node or broadcast."""
        return self._send_pipeline._send_packet(
            meshPacket=meshPacket,
            destinationId=destinationId,
            wantAck=wantAck,
            hopLimit=hopLimit,
            pkiEncrypted=pkiEncrypted,
            publicKey=publicKey,
        )

    # pylint: disable=too-many-positional-arguments
    def _sendPacket(
        self,
        meshPacket: mesh_pb2.MeshPacket,
        destinationId: int | str = BROADCAST_ADDR,
        wantAck: bool = False,
        hopLimit: int | None = None,
        pkiEncrypted: bool | None = False,
        publicKey: bytes | None = None,
    ) -> mesh_pb2.MeshPacket:
        """COMPAT_STABLE_SHIM: Alias for `_send_packet`."""
        return self._send_packet(
            meshPacket=meshPacket,
            destinationId=destinationId,
            wantAck=wantAck,
            hopLimit=hopLimit,
            pkiEncrypted=pkiEncrypted,
            publicKey=publicKey,
        )

    # pylint: disable=too-many-positional-arguments
    def sendPosition(
        self,
        latitude: float = 0.0,
        longitude: float = 0.0,
        altitude: int = 0,
        destinationId: int | str = BROADCAST_ADDR,
        wantAck: bool = False,
        wantResponse: bool = False,
        channelIndex: int = 0,
        hopLimit: int | None = None,
    ) -> mesh_pb2.MeshPacket:
        """Send the device's position to a specific node or to broadcast.

        Parameters
        ----------
        latitude : float
            Latitude in degrees; if 0.0 the latitude field is omitted. (Default value = 0.0)
        longitude : float
            Longitude in degrees; if 0.0 the longitude field is omitted. (Default value = 0.0)
        altitude : int
            Altitude in meters; if 0 the altitude field is omitted. (Default value = 0)
        destinationId : int | str
            Destination address or node ID; defaults to broadcast.
        wantAck : bool
            Request an acknowledgment from the recipient. (Default value = False)
        wantResponse : bool
            If True, blocks until a position response is received. (Default value = False)
        channelIndex : int
            Channel index to send the packet on. (Default value = 0)
        hopLimit : int | None
            Optional hop limit override for the outgoing packet. (Default value = None)

        Returns
        -------
        mesh_pb2.MeshPacket
            The sent packet with its `id` populated.
        """
        return self._send_pipeline.send_position(
            latitude=latitude,
            longitude=longitude,
            altitude=altitude,
            destinationId=destinationId,
            wantAck=wantAck,
            wantResponse=wantResponse,
            channelIndex=channelIndex,
            hopLimit=hopLimit,
        )

    def sendPositionFix(
        self,
        position: mesh_pb2.Position,
        destinationId: int | str = BROADCAST_ADDR,
        *,
        wantAck: bool = False,
        wantResponse: bool = False,
        channelIndex: int = 0,
        hopLimit: int | None = None,
    ) -> mesh_pb2.MeshPacket:
        """Send a Position protobuf with its explicitly present fields.

        Use a Position fix when zero coordinates or altitude are meaningful or
        when the fix includes fields such as satellites in view and PDOP.
        With wantResponse enabled, wait for the correlated position reply.

        Parameters
        ----------
        position : mesh_pb2.Position
            Position fix, including explicitly present zero-valued fields.
        destinationId : int | str
            Target node or broadcast address.
        wantAck : bool
            Request a routing acknowledgment.
        wantResponse : bool
            Request and wait for a position reply.
        channelIndex : int
            Channel used for transmission.
        hopLimit : int | None
            Optional hop limit override.

        Returns
        -------
        mesh_pb2.MeshPacket
            Packet sent to the radio.
        """
        return _send_position_message(
            self,
            position,
            destinationId,
            wantAck=wantAck,
            wantResponse=wantResponse,
            channelIndex=channelIndex,
            hopLimit=hopLimit,
        )

    # These thin wrappers intentionally mirror SendPipeline helper methods to
    # preserve historical MeshInterface compatibility entrypoints.
    @staticmethod
    def _extract_request_id_from_packet(packet: dict[str, Any]) -> int | None:
        """Return decoded requestId as an int when present and valid."""
        return _pipeline_extract_request_id_from_packet(packet)

    @staticmethod
    def _extract_request_id_from_sent_packet(packet: object) -> int | None:
        """Return sent packet id when present and positive."""
        return _pipeline_extract_request_id_from_sent_packet(packet)

    def _clear_wait_error(
        self,
        acknowledgment_attr: str,
        request_id: int | None = None,
        *,
        clear_scoped: bool = True,
    ) -> None:
        """Clear wait error state for an attribute and optional request id."""
        self._send_pipeline._clear_wait_error(
            acknowledgment_attr,
            request_id=request_id,
            clear_scoped=clear_scoped,
        )

    def _prune_retired_wait_request_ids_locked(
        self, acknowledgment_attr: str
    ) -> dict[int, float]:
        """Prune expired retired request ids for a wait attribute.

        Notes
        -----
        Must be called while holding `_response_handlers_lock`.
        """
        return self._send_pipeline._prune_retired_wait_request_ids_locked(
            acknowledgment_attr
        )

    def _set_wait_error(
        self,
        acknowledgment_attr: str,
        message: str,
        *,
        request_id: int | None = None,
    ) -> None:
        """Record a wait error and wake the matching waiter."""
        self._send_pipeline._set_wait_error(
            acknowledgment_attr,
            message,
            request_id=request_id,
        )

    def _mark_wait_acknowledged(
        self, acknowledgment_attr: str, *, request_id: int | None = None
    ) -> None:
        """Set acknowledgment flag for the matching request scope."""
        self._send_pipeline._mark_wait_acknowledged(
            acknowledgment_attr,
            request_id=request_id,
        )

    def _raise_wait_error_if_present(
        self, acknowledgment_attr: str, request_id: int | None = None
    ) -> None:
        """Raise and clear any pending wait error for the given wait scope."""
        self._send_pipeline._raise_wait_error_if_present(
            acknowledgment_attr,
            request_id=request_id,
        )

    def _retire_wait_request(
        self, acknowledgment_attr: str, request_id: int | None = None
    ) -> None:
        """Retire response handler and wait bookkeeping for a completed wait."""
        self._send_pipeline._retire_wait_request(
            acknowledgment_attr,
            request_id=request_id,
        )

    def _has_active_wait_request(
        self, acknowledgment_attr: str, request_id: int
    ) -> bool:
        """Return whether one request is active in the given wait scope."""
        return self._send_pipeline._has_active_wait_request(
            acknowledgment_attr, request_id
        )

    def _wait_for_request_ack(
        self,
        acknowledgment_attr: str,
        request_id: int,
        *,
        timeout_seconds: float,
    ) -> bool:
        """Wait for a request-scoped acknowledgment flag.

        Parameters
        ----------
        acknowledgment_attr : str
            Acknowledgment attribute namespace (for example, "receivedTelemetry").
        request_id : int
            Packet request id that must acknowledge before timeout.
        timeout_seconds : float
            Maximum seconds to wait.

        Returns
        -------
        bool
            `True` when the scoped acknowledgment was observed before timeout,
            otherwise `False`.
        """
        return self._send_pipeline._wait_for_request_ack(
            acknowledgment_attr,
            request_id,
            timeout_seconds=timeout_seconds,
        )

    def _record_routing_wait_error(
        self,
        *,
        acknowledgment_attr: str,
        routing_error_reason: str | None,
        request_id: int | None = None,
    ) -> None:
        """Record non-success routing responses into shared wait state."""
        self._send_pipeline._record_routing_wait_error(
            acknowledgment_attr=acknowledgment_attr,
            routing_error_reason=routing_error_reason,
            request_id=request_id,
        )

    def onResponsePosition(self, p: dict[str, Any]) -> None:
        """Process a position response packet and emit a concise human-readable summary.

        Marks the interface's position acknowledgment as received, parses the Position
        protobuf from the packet payload, and emits latitude/longitude (degrees),
        altitude (meters) when present, and precision information. When INFO logging
        is configured, the summary is logged; otherwise it is printed to stdout for
        backward compatibility. Routing replies are recorded into shared wait
        state so waiters can surface routing failures consistently.

        Parameters
        ----------
        p : dict[str, Any]
            Decoded packet dictionary expected to contain at minimum
            `decoded["portnum"]` and `decoded["payload"]`. For routing error checks
            the nested `decoded["routing"]["errorReason"]` may be present.

        """
        self._send_pipeline.on_response_position(p)

    def sendTraceRoute(
        self, dest: int | str, hopLimit: int, channelIndex: int = 0
    ) -> None:
        """Initiate a traceroute request toward a destination node and wait for responses.

        Sends a RouteDiscovery to the specified destination using the given channel and waits for
        traceroute responses; the waiting period is extended based on the current node count up to
        the provided hopLimit.

        Parameters
        ----------
        dest : int | str
            Destination node (numeric node number, node ID string, or broadcast/local constants).
        hopLimit : int
            Maximum number of hops to probe for the traceroute.
        channelIndex : int
            Channel index to use for transmission. (Default value = 0)

        Raises
        ------
        MeshInterfaceError
            If waiting for traceroute responses times out or the operation fails.
        """
        self._send_pipeline.send_trace_route(dest, hopLimit, channelIndex=channelIndex)

    def requestTraceRoute(
        self, dest: int | str, hopLimit: int, channelIndex: int = 0
    ) -> TraceRouteResult:
        """Run a traceroute and return a structured result without CLI output.

        Parameters
        ----------
        dest : int | str
            Destination node (numeric node number or node ID string).
        hopLimit : int
            Maximum number of hops to probe.
        channelIndex : int
            Channel index to use for transmission. (Default value = 0)

        Returns
        -------
        TraceRouteResult
            Ordered outbound and, when available, return routes with per-link SNR.

        Raises
        ------
        MeshInterfaceError
            If the request fails, times out, or returns an invalid payload.
        """
        return self._send_pipeline.request_trace_route(
            dest, hopLimit, channelIndex=channelIndex
        )

    def onResponseTraceRoute(self, p: dict[str, Any]) -> None:
        """Emit human-readable traceroute results from a RouteDiscovery payload.

        Parameters
        ----------
        p : dict[str, Any]
            The traceroute response packet.
        """
        self._send_pipeline.on_response_trace_route(p)

    # pylint: disable=too-many-positional-arguments
    def sendTelemetry(
        self,
        destinationId: int | str = BROADCAST_ADDR,
        wantResponse: bool = False,
        channelIndex: int = 0,
        telemetryType: TelemetryType | str = DEFAULT_TELEMETRY_TYPE,
        hopLimit: int | None = None,
    ) -> None:
        """Send a telemetry message to a node or broadcast and optionally wait for a telemetry response.

        Parameters
        ----------
        destinationId : int | str
            Numeric node id, node id string, or the broadcast address to receive the telemetry. (Default value = BROADCAST_ADDR)
        wantResponse : bool
            If true, register a telemetry response handler and wait for the corresponding response. (Default value = False)
        channelIndex : int
            Channel index to use for the outgoing packet. (Default value = 0)
        telemetryType : str
            Telemetry payload to send. Supported values: "environment_metrics", "air_quality_metrics",
            "power_metrics", "local_stats", and "device_metrics". When "device_metrics" is selected and local device
            metrics are available, the payload is populated from the local node's cached device metrics. (Default value = 'device_metrics')
        hopLimit : int | None
            Optional hop limit override for the outgoing packet. (Default value = None)
        """
        self._send_pipeline.send_telemetry(
            destinationId=destinationId,
            wantResponse=wantResponse,
            channelIndex=channelIndex,
            telemetryType=telemetryType,
            hopLimit=hopLimit,
        )

    def onResponseTelemetry(self, p: dict[str, Any]) -> None:
        """Handle an incoming telemetry response: mark telemetry as received and emit human-readable telemetry values.

        Parameters
        ----------
        p : dict[str, Any]
            Decoded packet dictionary produced by _handle_packet_from_radio.
        """
        self._send_pipeline.on_response_telemetry(p)

    def onResponseWaypoint(self, p: dict[str, Any]) -> None:
        """Handle a waypoint response or routing error contained in a received packet.

        Parameters
        ----------
        p : dict[str, Any]
            Packet dictionary containing a 'decoded' mapping.
        """
        self._send_pipeline.on_response_waypoint(p)

    def sendWaypoint(  # pylint: disable=R0913,too-many-positional-arguments
        self,
        name: str,
        description: str,
        icon: int | str,
        expire: int,
        waypoint_id: int | None = None,
        latitude: float = 0.0,
        longitude: float = 0.0,
        destinationId: int | str = BROADCAST_ADDR,
        wantAck: bool = True,
        wantResponse: bool = False,
        channelIndex: int = 0,
        hopLimit: int | None = None,
    ) -> mesh_pb2.MeshPacket:
        """Send a waypoint to a node or broadcast.

        Parameters
        ----------
        name : str
            Human-readable waypoint name.
        description : str
            Text description for the waypoint.
        icon : int | str
            Icon identifier (will be converted to an integer).
        expire : int
            Expiration time for the waypoint, in seconds.
        waypoint_id : int | None
            Waypoint identifier to use; if None a pseudo-random id is generated. (Default value = None)
        latitude : float
            Latitude in decimal degrees; included only when not 0.0. (Default value = 0.0)
        longitude : float
            Longitude in decimal degrees; included only when not 0.0. (Default value = 0.0)
        destinationId : int | str
            Destination node id or special address (broadcast/local). (Default value = BROADCAST_ADDR)
        wantAck : bool
            If True, request an acknowledgement for the sent packet. (Default value = True)
        wantResponse : bool
            If True, wait for and process a waypoint response before returning. (Default value = False)
        channelIndex : int
            Channel index to send the waypoint on. (Default value = 0)
        hopLimit : int | None
            Optional hop limit override for the outgoing packet. (Default value = None)

        Returns
        -------
        mesh_pb2.MeshPacket
            The MeshPacket that was sent; its `id` is populated for tracking.
        """
        return self._send_pipeline.send_waypoint(
            name=name,
            description=description,
            icon=icon,
            expire=expire,
            waypoint_id=waypoint_id,
            latitude=latitude,
            longitude=longitude,
            destinationId=destinationId,
            wantAck=wantAck,
            wantResponse=wantResponse,
            channelIndex=channelIndex,
            hopLimit=hopLimit,
        )

    # pylint: disable=too-many-positional-arguments
    def deleteWaypoint(
        self,
        waypoint_id: int,
        destinationId: int | str = BROADCAST_ADDR,
        wantAck: bool = True,
        wantResponse: bool = False,
        channelIndex: int = 0,
        hopLimit: int | None = None,
    ) -> mesh_pb2.MeshPacket:
        """Delete a waypoint by sending a Waypoint message with expire=0 to a destination.

        Parameters
        ----------
        waypoint_id : int
            The waypoint's identifier to delete (the waypoint id, not a packet id).
        destinationId : int | str
            Destination node numeric id or address string; defaults to broadcast.
        wantAck : bool
            Request an acknowledgement for the transmitted packet when True. (Default value = True)
        wantResponse : bool
            If True, wait for and process a waypoint response before returning. (Default value = False)
        channelIndex : int
            Channel index to send the packet on. (Default value = 0)
        hopLimit : int | None
            Optional hop limit override for the outgoing packet. (Default value = None)

        Returns
        -------
        mesh_pb2.MeshPacket
            The MeshPacket that was sent; its `id` field is populated and can be used to track acknowledgements.
        """
        return self._send_pipeline.delete_waypoint(
            waypoint_id=waypoint_id,
            destinationId=destinationId,
            wantAck=wantAck,
            wantResponse=wantResponse,
            channelIndex=channelIndex,
            hopLimit=hopLimit,
        )

    def waitForConfig(self) -> None:
        """Block until the radio configuration and the local node's configuration are available.

        Raises
        ------
        MeshInterface.MeshInterfaceError
            If the configuration is not received before the interface timeout.
        """
        self._send_pipeline.wait_for_config()

    def _wait_for_ack_nak(self, request_id: int) -> None:
        """Wait for the ACK/NAK correlated to one internal request id."""
        self._send_pipeline._wait_for_ack_nak(request_id)

    def waitForAckNak(self) -> None:
        """Wait until an acknowledgement (ACK) or negative acknowledgement (NAK) is received or the wait times out.

        Raises
        ------
        MeshInterface.MeshInterfaceError
            If waiting times out before an ACK/NAK is received.
        """
        self._send_pipeline.wait_for_ack_nak()

    def waitForTraceRoute(
        self, waitFactor: float, request_id: int | None = None
    ) -> None:
        """Wait for trace route completion using the configured timeout.

        Delegates to self._send_pipeline.wait_for_trace_route().

        Parameters
        ----------
        waitFactor : float
            Multiplier applied to the base trace-route timeout to extend the wait period.
        request_id : int | None
            Optional request id used to scope wait/error handling to a specific
            traceroute request.

        Raises
        ------
        MeshInterface.MeshInterfaceError
            If the wait times out before a traceroute response is received.
        """
        self._send_pipeline.wait_for_trace_route(waitFactor, request_id=request_id)

    def waitForTelemetry(self, request_id: int | None = None) -> None:
        """Wait for a telemetry response or until the configured timeout elapses.

        Delegates to self._send_pipeline.wait_for_telemetry().

        Parameters
        ----------
        request_id : int | None
            Optional request id used to scope wait/error handling to a specific
            telemetry request.

        Raises
        ------
        MeshInterface.MeshInterfaceError
            If a telemetry response is not received before the configured timeout.
        """
        self._send_pipeline.wait_for_telemetry(request_id=request_id)

    def waitForPosition(self, request_id: int | None = None) -> None:
        """Block until a position acknowledgment is received.

        Delegates to self._send_pipeline.wait_for_position().

        Parameters
        ----------
        request_id : int | None
            Optional request id used to scope wait/error handling to a specific
            position request.

        Raises
        ------
        MeshInterface.MeshInterfaceError
            If waiting for the position times out.
        """
        self._send_pipeline.wait_for_position(request_id=request_id)

    def waitForWaypoint(self, request_id: int | None = None) -> None:
        """Block until a waypoint acknowledgment is received.

        Delegates to self._send_pipeline.wait_for_waypoint().

        Parameters
        ----------
        request_id : int | None
            Optional request id used to scope wait/error handling to a specific
            waypoint request.

        Raises
        ------
        MeshInterface.MeshInterfaceError
            If the wait times out before a waypoint acknowledgment is received.
        """
        self._send_pipeline.wait_for_waypoint(request_id=request_id)

    def getMyNodeInfo(self) -> dict[str, Any] | None:
        """Get the stored node-info dictionary for the local node.

        Delegates to self.node_view.getMyNodeInfo().
        """
        return self._node_view.get_my_node_info()

    def getMyUser(self) -> dict[str, Any] | None:
        """Get the user information for the local node.

        Delegates to self.node_view.getMyUser().
        """
        return self._node_view.get_my_user()

    def getLongName(self) -> str | None:
        """Get the local user's configured long name.

        Delegates to self.node_view.getLongName().
        """
        return self._node_view.get_long_name()

    def getShortName(self) -> str | None:
        """Get the local node user's short name.

        Delegates to self.node_view.getShortName().
        """
        return self._node_view.get_short_name()

    def getPublicKey(self) -> bytes | None:
        """Return the local node's public key if available.

        Delegates to self.node_view.getPublicKey().
        """
        return self._node_view.get_public_key()

    def getCannedMessage(self) -> str | None:
        """Retrieve the canned (predefined) message configured for the local node.

        Delegates to self.node_view.getCannedMessage().
        """
        return self._node_view.get_canned_message()

    def getRingtone(self) -> str | None:
        """Get the local node's ringtone name or identifier.

        Delegates to self.node_view.getRingtone().
        """
        return self._node_view.get_ringtone()

    def _connection_timeout_override(
        self, attribute_name: str, default: float | None = None
    ) -> float | None:
        """Return a non-negative numeric connection timeout override, if configured."""
        value = getattr(self, attribute_name, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return default
        return max(0.0, float(value))

    def _connect_failure_log_level(self) -> int:
        """Return the log level for expected versus ordinary connection failures."""
        if getattr(self, "_suppress_connect_failure_logging", False):
            return logging.DEBUG
        return logging.ERROR

    def _connection_wait_timeout_message(self) -> str:
        """Return the error message for an incomplete connection handshake."""
        return _CONNECTION_WAIT_TIMEOUT_MSG

    def _wait_connected(self, timeout: float = 30.0) -> None:
        """Wait until the interface is marked connected or the timeout elapses.

        Parameters
        ----------
        timeout : float
            Maximum seconds to wait for the connection. (Default value = 30.0)

        Raises
        ------
        MeshInterface.MeshInterfaceError
            If waiting timed out.
        Exception
            Re-raises a stored fatal exception if one occurred during connection.
        """
        _check_cancelled()
        if not self.noProto:
            deadline = time.monotonic() + _remaining_timeout(timeout)
            abort_check = getattr(self, "_connect_wait_should_abort", None)
            connected = False
            while time.monotonic() < deadline:
                _check_cancelled()
                remaining = deadline - time.monotonic()
                if self.isConnected.wait(min(CONNECT_WAIT_POLL_SECONDS, remaining)):
                    connected = True
                    break
                if self.failure is not None:
                    raise self.failure
                if callable(abort_check):
                    abort_reason = abort_check()  # pylint: disable=not-callable
                    if abort_reason:
                        logger.warning(
                            "Connection wait aborted: %s (isConnected=%s, failure=%r, last_disconnect_source=%s)",
                            abort_reason,
                            self.isConnected.is_set(),
                            self.failure,
                            self._last_disconnect_source or "unknown",
                        )
                        raise MeshInterface.MeshInterfaceError(abort_reason)
            _check_cancelled()
            if not connected:
                if self.failure is not None:
                    raise self.failure
                if callable(abort_check):
                    abort_reason = abort_check()  # pylint: disable=not-callable
                    if abort_reason:
                        abort_reason_str = str(abort_reason)
                        logger.warning(
                            "Connection wait timed out but abort reason detected: %s (isConnected=%s, failure=%r, last_disconnect_source=%s)",
                            abort_reason_str,
                            self.isConnected.is_set(),
                            self.failure,
                            self._last_disconnect_source or "unknown",
                        )
                        raise MeshInterface.MeshInterfaceError(abort_reason_str)
                _remaining_timeout(timeout)
                message = self._connection_wait_timeout_message()
                logger.log(
                    self._connect_failure_log_level(),
                    "%s (isConnected=%s, failure=%r, last_disconnect_source=%s)",
                    message,
                    self.isConnected.is_set(),
                    self.failure,
                    self._last_disconnect_source or "unknown",
                )
                raise MeshInterface.MeshInterfaceError(message)

        # If we failed while connecting, raise the connection to the client
        if self.failure is not None:
            raise self.failure

    def _generate_packet_id(self) -> int:
        """Generate a new 32-bit packet identifier combining a 10-bit monotonic counter with randomized upper bits.

        Returns
        -------
        packet_id : int
            New packet id where the low 10 bits are a monotonic counter and the remaining bits are randomized.

        Raises
        ------
        MeshInterface.MeshInterfaceError
            If `currentPacketId` is None and a packet id cannot be generated.
        """
        with self._packet_id_lock:
            if self.currentPacketId is None:
                raise MeshInterface.MeshInterfaceError(
                    "Not connected yet, can not generate packet"
                )
            next_packet_id = (self.currentPacketId + 1) & PACKET_ID_MASK
            next_packet_id = (
                next_packet_id & PACKET_ID_COUNTER_MASK
            )  # Keep only low 10-bit counter (clear upper 22 bits)
            random_part = (
                random.randint(0, PACKET_ID_RANDOM_MAX)
                << PACKET_ID_RANDOM_SHIFT_BITS  # noqa: S311
            ) & PACKET_ID_MASK  # generate number with 10 zeros at end
            self.currentPacketId = next_packet_id | random_part  # combine
            return self.currentPacketId

    # COMPAT_STABLE_SHIM: historical private camelCase helper used by external integrations.
    def _generatePacketId(self) -> int:
        """Backward-compatible alias for `_generate_packet_id`."""
        return self._generate_packet_id()

    def _disconnected(self) -> None:
        """Mark the interface as disconnected and publish meshtastic.connection.lost once per connection.

        Clears the internal connected flag, retires the heartbeat schedule of
        the ended connected session (its pending callbacks can then neither
        reschedule nor send), and publishes a lost-connection notification
        only if the interface was previously connected. This keeps
        shutdown/retry paths from publishing duplicate "lost" events.
        """
        retired_generation = None
        detached_timer: threading.Timer | None = None
        with self._heartbeat_lock:
            was_connected = self.isConnected.is_set()
            self.isConnected.clear()
            if was_connected:
                retired_generation = self._connection_generation
                self._connection_generation += 1
                # The connected session ends here: retire its heartbeat
                # schedule and detach the active timer so it cannot fire into
                # the next session.
                self._heartbeat_session += 1
                detached_timer = self.heartbeatTimer
                self.heartbeatTimer = None
        if detached_timer is not None:
            # Cancellation joins nothing and takes no interface locks; keep it
            # outside the heartbeat lock, like close() does for its timer.
            detached_timer.cancel()
        if retired_generation is not None:
            self._delivery_runtime._disconnect(retired_generation)
        if was_connected:
            self._cancel_display_capture()
            publishingThread.queueWork(
                lambda: pub.sendMessage("meshtastic.connection.lost", interface=self)
            )

    def requestDisplaySnapshot(self, *, timeout: float = 10.0) -> DisplaySnapshot:
        """Fetch one complete framebuffer from the connected local radio.

        The radio must advertise a display in its metadata. Only one capture
        can run on a connection at a time. The timeout covers submission and
        reception, including every chunk of the framebuffer.
        """
        with _operation_deadline(timeout):
            return self._request_display_snapshot(timeout)

    def _request_display_snapshot(self, timeout: float) -> DisplaySnapshot:
        if self.noProto:
            raise self.MeshInterfaceError("A protocol connection is required")
        self._wait_connected()
        with self._node_db_lock:
            metadata = self.metadata
            node_num = self.localNode.nodeNum
            has_display = metadata is not None and metadata.HasField("display")
        if not has_display:
            raise self.MeshInterfaceError(
                "The connected radio did not report a display"
            )
        channel = self.localNode._get_admin_channel_index()
        with self._display_capture_lock:
            if self._display_capture is not None:
                raise self.MeshInterfaceError(
                    "A display snapshot is already in progress"
                )
            capture = _DisplayCapture(deadline=_current_deadline())
            self._display_capture = capture
        operation = "get_display_frame_request"

        def on_feedback(packet: dict[str, Any]) -> None:
            decoded = packet["decoded"]
            rejection = _routing_rejection_reason(decoded)
            with self._display_capture_lock:
                if capture.done.is_set() or capture._expired():
                    return
                if rejection is None:
                    capture.acknowledged = True
                    if capture.result is not None:
                        capture.done.set()
                else:
                    capture.error = RequestRejectedError(
                        rejection,
                        nodeNum=node_num,
                        requestId=self._extract_request_id_from_packet(packet),
                        operation=operation,
                    )
                    capture.done.set()

        def matches_feedback(packet: dict[str, Any]) -> bool:
            decoded = packet.get("decoded")
            if not isinstance(decoded, dict):
                return False
            routing = decoded.get("routing")
            source = packet.get("from")
            if (
                not isinstance(routing, dict)
                or DECODE_ERROR_KEY in routing
                or not isinstance(source, int)
                or isinstance(source, bool)
                or source != node_num
            ):
                return False
            reason = routing.get("errorReason")
            return (
                _routing_rejection_reason(decoded) is not None
                or reason is None
                or reason == "NONE"
                or (
                    isinstance(reason, int)
                    and not isinstance(reason, bool)
                    and reason == 0
                )
            )

        request: mesh_pb2.MeshPacket | None = None
        try:
            request = self._send_data_with_wait(
                admin_pb2.AdminMessage(get_display_frame_request=True),
                node_num,
                portNum=portnums_pb2.PortNum.ADMIN_APP,
                wantAck=True,
                onResponse=on_feedback,
                onResponseAckPermitted=True,
                responseMatcher=lambda _packet: False,
                responseFeedbackMatcher=matches_feedback,
                channelIndex=channel,
            )
            if capture.done.is_set() or capture.done.wait(_remaining_timeout(timeout)):
                if capture.error is not None:
                    raise capture.error
                if capture.result is not None:
                    return capture.result
            raise _DeadlineExpired("Display snapshot incomplete")
        except _DeadlineExpired as exc:
            raise RequestTimeoutError(
                "Timed out waiting for a complete display snapshot",
                nodeNum=node_num,
                requestId=request.id if request is not None else None,
                operation=operation,
            ) from exc
        finally:
            if request is not None:
                self._request_wait_runtime.retire_wait_request(
                    WAIT_ATTR_NAK, request_id=request.id
                )
            with self._display_capture_lock:
                self._display_capture = None

    def _cancel_display_capture(self) -> None:
        with self._display_capture_lock:
            self._display_palette = None
            capture = self._display_capture
            if capture is not None:
                if not capture.done.is_set():
                    capture.error = self.MeshInterfaceError(
                        "Connection closed during display capture"
                    )
                    capture.done.set()

    def _receive_display_chunk(
        self, chunk: mesh_pb2.DisplayFrame | mesh_pb2.DisplayPalette
    ) -> None:
        with self._display_capture_lock:
            if not self.isConnected.is_set() or self._closing:
                return
            if isinstance(chunk, mesh_pb2.DisplayPalette):
                self._display_palette = _assemble_palette(self._display_palette, chunk)
                return
            capture = self._display_capture
            if (
                capture is not None
                and capture.result is None
                and not capture.done.is_set()
                and not capture._expired()
            ):
                capture._feed_frame(chunk, self._display_palette)

    def sendHeartbeat(self) -> None:
        """Send a heartbeat message to the radio to indicate the interface is alive."""
        p = mesh_pb2.ToRadio()
        p.heartbeat.CopyFrom(mesh_pb2.Heartbeat())
        self._send_to_radio(p)

    def _start_heartbeat(self, schedule: int | None = None) -> None:
        """Start a recurring daemon timer that sends a heartbeat to the radio every 300 seconds.

        Schedules and runs the first heartbeat immediately and then re-schedules a daemon
        threading.Timer to invoke subsequent heartbeats at a fixed 300-second interval. The
        schedule belongs to one connected session: `schedule` carries the session token
        claimed by _connected() (or a freshly claimed one for a direct start), and the
        scheduler respects shutdown by checking self._closing and uses self._heartbeat_lock
        to avoid scheduling or storing timers after shutdown begins. Heartbeat sends are
        tracked as in-flight so close() can wait for quiescence and guarantee no post-close
        sends. Each send also captures the connection generation in the same critical
        section and fences its transport write with it, so a send parked past close() and a
        reconnect cannot write into the replacement transport. The actual call to
        self.sendHeartbeat() is still performed outside the lock.

        Parameters
        ----------
        schedule : int | None
            Session token of the connected session claiming this schedule. When None,
            a direct start claims its own schedule and its callbacks retire at the
            next session transition.
        """
        with self._heartbeat_lock:
            if schedule is None:
                self._heartbeat_session += 1
                schedule = self._heartbeat_session

        def callback() -> None:
            """Schedule the next heartbeat and emit one for the captured session.

            Schedules a daemon timer to re-run this callback after a fixed interval and then calls
            self.sendHeartbeat(). If self._closing is set, or the captured schedule was
            retired before this callback could start, no timer is scheduled, the active
            timer of a successor session is left untouched, and no heartbeat is sent.
            """
            interval = HEARTBEAT_INTERVAL_SECONDS
            logger.debug("Sending heartbeat, interval %s seconds", interval)
            with self._heartbeat_lock:
                # Keep timer update/start in one critical section for simpler
                # state reasoning while still honoring shutdown and session
                # ownership.
                if self._closing or schedule != self._heartbeat_session:
                    return
                self.heartbeatTimer = None
                timer = threading.Timer(interval, callback)
                # Heartbeat maintenance should never prevent process shutdown.
                timer.daemon = True
                self.heartbeatTimer = timer
                timer.start()
                # Mark this send as in-flight before releasing the lock so
                # close() cannot miss it when establishing shutdown quiescence.
                self._heartbeat_inflight += 1
                # Capture the connection lifetime atomically with the in-flight
                # marking: the transport write fences itself against this
                # generation, so a send parked past close() and a reconnect can
                # never write into the replacement transport.
                fence_generation = self._connection_generation
            # sendHeartbeat() is intentionally outside the lock to avoid
            # holding the lock during I/O. close() handles timer cancellation.
            # The fence context marks this thread's send as belonging to the
            # captured lifetime for the duration of the transport write.
            _connection_fence_begin(fence_generation)
            try:
                self.sendHeartbeat()
            finally:
                _connection_fence_end()
                with self._heartbeat_lock:
                    self._heartbeat_inflight -= 1
                    if self._heartbeat_inflight == 0:
                        self._heartbeat_idle_condition.notify_all()

        callback()  # run our periodic callback now, it will make another timer if necessary

    def _connected(self) -> None:
        """Mark the interface as connected, start the heartbeat timer, and publish a connection-established event.

        If the interface is shutting down, do nothing. Otherwise set the
        internal connected event, claim and start the heartbeat schedule of
        this connected session, and enqueue a
        "meshtastic.connection.established" publication when the session is
        still the active one.
        """
        start_heartbeat = False
        session: int | None = None
        with self._heartbeat_lock:
            if self._closing:
                logger.debug("Skipping _connected(): interface is closing")
                return
            # (because I'm lazy) _connected might be called when remote Node
            # objects complete their config reads, don't generate redundant isConnected
            # for the local interface
            if not self.isConnected.is_set():
                self.isConnected.set()
                start_heartbeat = True
                # Claim the heartbeat schedule while still holding the lock, so
                # a disconnect arriving before the initial scheduling already
                # retires this session's callbacks.
                self._heartbeat_session += 1
                session = self._heartbeat_session
        if start_heartbeat:
            self._start_heartbeat(session)
        # Recheck session ownership after the initial send: a disconnect can
        # end the session between marking connected and this publication, so
        # the established event must not outlive the session it belongs to.
        with self._heartbeat_lock:
            should_publish = (
                session is not None
                and not self._closing
                and session == self._heartbeat_session
            )
        if should_publish:
            publishingThread.queueWork(
                lambda: pub.sendMessage(
                    "meshtastic.connection.established", interface=self
                )
            )

    def _start_config(self) -> None:
        """Initialize internal node/config state and request the radio's configuration.

        Resets local state used during configuration (myInfo, nodes, nodesByNum, and local channel list),
        allocates a new non-conflicting configId when appropriate, and sends a ToRadio message
        requesting configuration using the chosen configId.
        """
        with self._node_db_lock:
            self.myInfo = None
            self.nodes = {}  # nodes keyed by ID
            self.nodesByNum = {}  # nodes keyed by nodenum
            self._localChannels = (
                []
            )  # empty until we start getting channels pushed from the device (during config)
            config_id = self.configId
            if config_id is None or not self.noNodes:
                # Keep config_complete_id zero reserved as an unset sentinel.
                config_id = random.randint(1, PACKET_ID_MASK)
                if config_id == NODELESS_WANT_CONFIG_ID:
                    config_id = config_id + 1
                self.configId = config_id

        startConfig = mesh_pb2.ToRadio()
        startConfig.want_config_id = config_id
        self._send_to_radio(startConfig)

    def _send_disconnect(self) -> None:
        """Notify the radio device that this interface is disconnecting."""
        m = mesh_pb2.ToRadio()
        m.disconnect = True
        self._send_to_radio(m)

    def _queue_has_free_space(self) -> bool:
        # We never got queueStatus, maybe the firmware is old
        """Indicate whether the cached transmit queue has free slots.

        Returns
        -------
        bool
            `True` if at least one free slot is available or the queue status is unknown, `False` otherwise.
        """
        return self._queue_send_runtime._has_free_space()

    def _queue_claim(self) -> None:
        """Decrement the cached transmit-queue free-slot counter when a packet is claimed.

        Does nothing if queue status information is not available.
        """
        self._queue_send_runtime._claim()

    def _queue_pop_for_send(self) -> tuple[int, mesh_pb2.ToRadio | bool] | None:
        """Atomically pop the next queued packet if TX queue state permits sending.

        Returns
        -------
        tuple[int, mesh_pb2.ToRadio | bool] | None
            The popped queue entry `(packet_id, payload)` when available and sendable,
            otherwise `None`.
        """
        return self._queue_send_runtime._pop_for_send()

    def _send_to_radio(self, toRadio: mesh_pb2.ToRadio) -> None:
        """Queue and transmit a ToRadio protobuf to the radio device.

        If the ToRadio has a MeshPacket in its `packet` field, that packet is enqueued and will be
        transmitted when TX queue space is available; otherwise the message is sent immediately.
        The method respects the interface's `noProto` setting (no transmission when disabled),
        may block while waiting for TX queue space, and preserves/requeues packets that remain unacknowledged.

        Parameters
        ----------
        toRadio : mesh_pb2.ToRadio
            The ToRadio protobuf to send; if it contains a `packet` field
            the contained MeshPacket will be queued for transmission.
        """
        if self.noProto:
            logger.warning(
                "Not sending packet because protocol use is disabled by noProto"
            )
            return

        try:
            managed_send = self._delivery_runtime._managed_send(
                toRadio, self._send_to_radio_impl, lambda: self._connection_generation
            )
            if managed_send is None:
                self._queue_send_runtime._send_to_radio(
                    toRadio, send_impl=self._send_to_radio_impl, sleep_fn=time.sleep
                )
            else:
                self._queue_send_runtime._send_to_radio(
                    toRadio,
                    send_impl=self._send_to_radio_impl,
                    sleep_fn=time.sleep,
                    managed_send=managed_send,
                )
        except QueueWaitError as exc:
            raise MeshInterface.MeshInterfaceError(str(exc)) from exc

    def _send_to_radio_impl(self, toRadio: mesh_pb2.ToRadio) -> None:
        """Transport hook that delivers a ToRadio protobuf to the radio device.

        Subclasses must override this method to perform the actual transmission; the base
        implementation logs an error when invoked.

        Parameters
        ----------
        toRadio : mesh_pb2.ToRadio
            Protobuf describing the action or packet to send to the radio.
        """
        logger.error(
            "Subclass must provide ToRadio transport for %s",
            toRadio.WhichOneof("payload_variant"),
        )

    def _handle_config_complete(self) -> None:
        """Finalize initial configuration by applying collected local channels and marking the interface as connected.

        Sets the local node's channels from the internally collected
        _localChannels and invokes _connected() to signal that configuration is
        complete and normal packet handling may begin.
        """
        # This is no longer necessary because the current protocol statemachine has already proactively sent us the locally visible channels
        # self.localNode.requestChannels()
        with self._node_db_lock:
            local_channels = list(self._localChannels)
        self.localNode.setChannels(local_channels)

        # the following should only be called after we have settings and channels
        self._connected()  # Tell everyone else we are ready to go

    def _handle_queue_status_from_radio(
        self, queueStatus: mesh_pb2.QueueStatus
    ) -> None:
        """Update internal transmit-queue state from a received QueueStatus message.

        Sets self.queueStatus and logs the reported free/total slots and packet id.
        If queueStatus.res is falsy, removes the entry for queueStatus.mesh_packet_id from
        self.queue; if no entry exists and mesh_packet_id is nonzero, records a False
        marker for that id to indicate an unexpected reply was observed.

        Parameters
        ----------
        queueStatus : mesh_pb2.QueueStatus
            An object (protobuf-like) with attributes `free`, `maxlen`,
            `res`, and `mesh_packet_id` describing the radio's transmit-queue state.
        """
        self._queue_send_runtime._handle_queue_status_from_radio(queueStatus)

    def _record_queue_status(self, queueStatus: mesh_pb2.QueueStatus) -> None:
        """Persist latest radio TX queue status under queue ownership."""
        self._queue_send_runtime._record_queue_status(queueStatus)

    def _correlate_queue_status_reply(self, queueStatus: mesh_pb2.QueueStatus) -> None:
        """Correlate queue reply IDs with local pending queue entries."""
        self._queue_send_runtime._correlate_queue_status_reply(queueStatus)
        # logger.warn("queue: " + " ".join(f'{k:08x}' for k in self.queue))

    def _handle_from_radio(self, fromRadioBytes: bytes) -> None:
        """Handle a raw FromRadio payload."""
        self._receive_pipeline._handle_from_radio(fromRadioBytes)

    def _parse_from_radio_bytes(self, from_radio_bytes: bytes) -> mesh_pb2.FromRadio:
        """Parse raw FromRadio bytes into protobuf form."""
        return self._receive_pipeline._parse_from_radio_bytes(from_radio_bytes)

    def _normalize_from_radio_message(
        self, from_radio: mesh_pb2.FromRadio
    ) -> _FromRadioContext:
        """Normalize parsed FromRadio data for dispatch and mutation handlers."""
        return self._receive_pipeline._normalize_from_radio_message(from_radio)

    def _dispatch_from_radio_message(
        self, context: _FromRadioContext
    ) -> list[_PublicationIntent]:
        """Dispatch normalized FromRadio payloads to dedicated branch handlers."""
        return self._receive_pipeline._dispatch_from_radio_message(context)

    def _select_from_radio_branch(self, context: _FromRadioContext) -> str | None:
        """Select the active FromRadio branch using the historical precedence order."""
        return self._receive_pipeline._select_from_radio_branch(context)

    def _from_radio_dispatch_map(
        self,
    ) -> dict[str, Callable[[_FromRadioContext], list[_PublicationIntent]]]:
        """Return branch handlers for FromRadio dispatch."""
        return self._receive_pipeline._from_radio_dispatch_map()

    def _handle_from_radio_my_info(
        self, context: _FromRadioContext
    ) -> list[_PublicationIntent]:
        """Apply my_info updates to interface state."""
        return self._receive_pipeline._handle_from_radio_my_info(context)

    def _handle_from_radio_metadata(
        self, context: _FromRadioContext
    ) -> list[_PublicationIntent]:
        """Apply metadata updates to interface state."""
        return self._receive_pipeline._handle_from_radio_metadata(context)

    def _handle_from_radio_node_info(
        self, context: _FromRadioContext
    ) -> list[_PublicationIntent]:
        """Apply node_info updates and emit node-updated publication intents."""
        return self._receive_pipeline._handle_from_radio_node_info(context)

    def _handle_from_radio_config_complete_id(
        self, context: _FromRadioContext
    ) -> list[_PublicationIntent]:
        """Handle config-complete correlation and startup completion."""
        return self._receive_pipeline._handle_from_radio_config_complete_id(context)

    def _handle_from_radio_channel(
        self, context: _FromRadioContext
    ) -> list[_PublicationIntent]:
        """Handle incoming channel updates."""
        return self._receive_pipeline._handle_from_radio_channel(context)

    def _handle_from_radio_packet(
        self, context: _FromRadioContext
    ) -> list[_PublicationIntent]:
        """Handle incoming mesh packets and return publication intents."""
        return self._receive_pipeline._handle_from_radio_packet(context)

    def _handle_from_radio_log_record(
        self, context: _FromRadioContext
    ) -> list[_PublicationIntent]:
        """Handle incoming log records."""
        return self._receive_pipeline._handle_from_radio_log_record(context)

    def _handle_from_radio_queue_status(
        self, context: _FromRadioContext
    ) -> list[_PublicationIntent]:
        """Handle inbound queue status updates/correlation."""
        return self._receive_pipeline._handle_from_radio_queue_status(context)

    def _handle_from_radio_client_notification(
        self, context: _FromRadioContext
    ) -> list[_PublicationIntent]:
        """Build publication intent for client notifications."""
        return self._receive_pipeline._handle_from_radio_client_notification(context)

    def _handle_from_radio_mqtt_client_proxy_message(
        self, context: _FromRadioContext
    ) -> list[_PublicationIntent]:
        """Build publication intent for MQTT client proxy messages."""
        return self._receive_pipeline._handle_from_radio_mqtt_client_proxy_message(
            context
        )

    def _handle_from_radio_xmodem_packet(
        self, context: _FromRadioContext
    ) -> list[_PublicationIntent]:
        """Build publication intent for inbound XMODEM payloads."""
        return self._receive_pipeline._handle_from_radio_xmodem_packet(context)

    def _handle_from_radio_rebooted(
        self, _context: _FromRadioContext
    ) -> list[_PublicationIntent]:
        """Handle reboot notifications by disconnecting and restarting config flow."""
        return self._receive_pipeline._handle_from_radio_rebooted(_context)

    def _handle_from_radio_config_update(
        self, context: _FromRadioContext
    ) -> list[_PublicationIntent]:
        """Apply localConfig/moduleConfig updates from inbound FromRadio payloads."""
        return self._receive_pipeline._handle_from_radio_config_update(context)

    def _apply_config_from_radio(self, from_radio: mesh_pb2.FromRadio) -> None:
        """Copy the active config/moduleConfig submessage into local cached config."""
        self._receive_pipeline._apply_config_from_radio(from_radio)

    def _apply_local_config_from_radio(self, config: config_pb2.Config) -> bool:
        """Apply all present localConfig fields from inbound config payload."""
        return self._receive_pipeline._apply_local_config_from_radio(config)

    def _apply_module_config_from_radio(
        self, module_config: module_config_pb2.ModuleConfig
    ) -> bool:
        """Apply all present moduleConfig fields from inbound moduleConfig payload."""
        return self._receive_pipeline._apply_module_config_from_radio(module_config)

    def _publication_intent(self, topic: str, **payload: Any) -> _PublicationIntent:
        """Create a publication intent for deferred emission."""
        return self._receive_pipeline._publication_intent(topic, **payload)

    def _emit_publication_intents(self, intents: list[_PublicationIntent]) -> None:
        """Emit queued publication intents in a dedicated publication phase."""
        self._receive_pipeline._emit_publication_intents(intents)

    def _queue_publication(self, topic: str, **payload: Any) -> None:
        """Queue a pubsub emission for the publishing thread."""
        self._receive_pipeline._queue_publication(topic, **payload)

    def _fixup_position(self, position: dict[str, Any]) -> dict[str, Any]:
        """Convert integer micro-degree coordinates in a position dict to floating-point degrees.

        If present, 'latitudeI' and 'longitudeI' are converted to 'latitude' and 'longitude'
        by multiplying by 1e-7 (micro-degrees -> degrees) and stored back into the same dict.

        Parameters
        ----------
        position : dict[str, Any]
            Position dictionary that may contain integer keys 'latitudeI' and 'longitudeI'.

        Returns
        -------
        dict[str, Any]
            The same position dictionary with 'latitude' and/or 'longitude' set to float degrees when corresponding integer fields were present.
        """
        return self._receive_pipeline._fixup_position(position)

    def _node_num_to_id(self, num: int, isDest: bool = True) -> str | None:
        """Map a mesh numeric node number to its node ID string or a broadcast/unknown literal.

        If num equals the broadcast numeric constant, returns BROADCAST_ADDR when isDest is True
        or the string "Unknown" when isDest is False. Otherwise looks up and returns the stored
        user ID for that node number.

        Parameters
        ----------
        isDest : bool
            When True treat the broadcast number as a destination (return
            BROADCAST_ADDR); when False treat it as an unknown source (return "Unknown"). (Default value = True)
        num : int
            Numeric node identifier.

        Returns
        -------
        str | None
            The node ID string, BROADCAST_ADDR for broadcast destinations, "Unknown" for
            broadcast sources, or `None` if the node number is not present in the local node map.
        """
        return self._receive_pipeline._node_num_to_id(num, isDest=isDest)

    def _get_or_create_by_num(self, nodeNum: int) -> dict[str, Any]:
        """Retrieve the node record for a numeric node ID, creating a minimal placeholder if none exists.

        Parameters
        ----------
        nodeNum : int
            Numeric node identifier.

        Returns
        -------
        dict[str, Any]
            The node info dictionary stored in self.nodesByNum for the given nodeNum.

        Raises
        ------
        MeshInterface.MeshInterfaceError
            If nodeNum is the broadcast node number or if the node database has not been initialized.
        """
        return self._receive_pipeline._get_or_create_by_num(nodeNum)

    def _node_id_for_num_suffix(self, suffix: int) -> str | None:
        """Return the first node ID whose node number ends with ``suffix``.

        The node view computes the match under the node database lock, so
        callers receive an answer derived from a consistent snapshot of the
        node database even while the receive path inserts node records.

        Parameters
        ----------
        suffix : int
            Low 16 bits of a node number to match against.

        Returns
        -------
        str | None
            The matching node ID string, or ``None`` when no node matches.
        """
        return self._node_view._node_id_for_num_suffix(suffix)

    def _handle_channel(self, channel: channel_pb2.Channel) -> None:
        """Record a received local channel descriptor for later configuration.

        Parameters
        ----------
        channel : channel_pb2.Channel
            Channel descriptor to append to the internal _localChannels list.
        """
        self._receive_pipeline._handle_channel(channel)

    def _handle_packet_from_radio(
        self,
        meshPacket: mesh_pb2.MeshPacket,
        hack: bool = False,
        *,
        emit_publication: bool = True,
    ) -> list[_PublicationIntent]:
        """Process incoming MeshPacket with explicit normalize/classify/mutate/publish phases.

        The `hack` flag bypasses the normal rejection of packets with from==0; this
        compatibility path exists for tests and legacy call paths.
        """
        return self._receive_pipeline._handle_packet_from_radio(
            meshPacket,
            allow_zero_source=hack,
            emit_publication=emit_publication,
        )

    def _normalize_packet_from_radio(
        self,
        meshPacket: mesh_pb2.MeshPacket,
        *,
        hack: bool,
    ) -> dict[str, Any] | None:
        """Convert protobuf packet into runtime dict and enforce legacy defaults."""
        return self._receive_pipeline._normalize_packet_from_radio(
            meshPacket,
            allow_zero_source=hack,
        )

    def _enrich_packet_identity(self, packet_dict: dict[str, Any]) -> None:
        """Populate fromId/toId fields from known node-number mappings."""
        self._receive_pipeline._enrich_packet_identity(packet_dict)

    def _classify_packet_runtime(
        self,
        packet_context: _PacketRuntimeContext,
        mesh_packet: mesh_pb2.MeshPacket,
    ) -> None:
        """Classify packet topic and decoded payload view."""
        self._receive_pipeline._classify_packet_runtime(packet_context, mesh_packet)

    def _apply_packet_runtime_mutations(
        self,
        packet_context: _PacketRuntimeContext,
        mesh_packet: mesh_pb2.MeshPacket,
    ) -> None:
        """Decode known payloads and run protocol-specific onReceive handlers."""
        self._receive_pipeline._apply_packet_runtime_mutations(
            packet_context,
            mesh_packet,
        )

    def _invoke_packet_on_receive(self, packet_context: _PacketRuntimeContext) -> None:
        """Run protocol onReceive callback if one was selected during mutation."""
        self._receive_pipeline._invoke_packet_on_receive(packet_context)

    def _decode_packet_payload_with_handler(
        self,
        packet_context: _PacketRuntimeContext,
        mesh_packet: mesh_pb2.MeshPacket,
        handler: Any,
    ) -> None:
        """Decode decoded.payload using a protocol handler protobuf factory when available."""
        self._receive_pipeline._decode_packet_payload_with_handler(
            packet_context,
            mesh_packet,
            handler,
        )

    def _correlate_packet_response_handler(
        self, packet_context: _PacketRuntimeContext
    ) -> None:
        """Correlate requestId responses with registered response handlers."""
        self._receive_pipeline._correlate_packet_response_handler(packet_context)
