"""Contact URL serialization, validation, and import runtime for :class:`Node`."""

from __future__ import annotations

import base64
import binascii
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import google.protobuf.message

from meshtastic._core_constants import DECODE_ERROR_KEY
from meshtastic._deadline import (
    _current_deadline,
    _operation_deadline,
    _remaining_timeout,
)
from meshtastic._interface_errors import MeshInterfaceError
from meshtastic.admin_response import _routing_rejection_reason
from meshtastic.contacts import RemoteContactResult
from meshtastic.errors import RequestError, RequestRejectedError, RequestTimeoutError
from meshtastic.node_runtime.admin_wait import (
    WAIT_ATTR_NAK,
    _send_admin_with_ack_scope,
    _wait_for_admin_ack,
)
from meshtastic.node_runtime.ports import _NodePort
from meshtastic.protobuf import admin_pb2, config_pb2, mesh_pb2, portnums_pb2
from meshtastic.util import toNodeNum

if TYPE_CHECKING:
    from meshtastic.node import Node


MAX_CONTACT_URL_PAYLOAD = 4096


def _decode_node_bytes_field(value: str | bytes) -> bytes:
    """Decode a NodeDB byte field stored as base64 text or raw bytes.

    Parameters
    ----------
    value : str | bytes
        NodeDB field value to decode.

    Returns
    -------
    bytes
        Raw field bytes.

    Notes
    -----
    Only base64 syntax is validated here. Firmware remains responsible for
    enforcing nanopb field-size limits when imported contact data is applied.
    """
    if isinstance(value, bytes):
        return value
    return base64.b64decode(value, validate=True)


class _NodeContactRuntime:
    """Own contact URL generation, validation, and admin import orchestration."""

    def __init__(self, node: "Node", port: _NodePort | None = None) -> None:
        """Initialize the runtime with its facade and collaborator port.

        Parameters
        ----------
        node : Node
            The facade whose public state the runtime reads.
        port : _NodePort | None
            Narrow port over the facade's internals; derived from ``node``
            when omitted.
        """
        self._node = node
        self._port = port if port is not None else _NodePort(node)

    def _read_user_snapshot(self, node_num: int) -> dict[str, Any] | None:
        """Return a detached user mapping from the NodeDB under its lock."""

        def _snapshot() -> dict[str, Any] | None:
            nodes_by_num = self._node.iface.nodesByNum
            node = nodes_by_num.get(node_num) if nodes_by_num else None
            if not isinstance(node, dict):
                return None
            user = node.get("user")
            if not isinstance(user, dict):
                return None
            return dict(user)

        return self._port.execute_with_node_db_lock(_snapshot)

    def get_contact_url(
        self,
        node_id: int | str,
        *,
        should_ignore: bool = False,
        manually_verified: bool = False,
        decode_bytes_field: Callable[[str | bytes], bytes] = _decode_node_bytes_field,
    ) -> str:
        """Build a shareable contact URL from the current NodeDB snapshot."""
        node_num = toNodeNum(node_id)
        if node_num == 0 or node_num >= 0xFFFFFFFF:
            self._port.raise_interface_error(
                f"Invalid node number for contact: {node_num}"
            )

        user = self._read_user_snapshot(node_num)
        if not user:
            self._port.raise_interface_error(f"Node {node_id} not found in NodeDB")

        user_id = user.get("id")
        if not isinstance(user_id, str) or not user_id:
            self._port.raise_interface_error(
                f"Node {node_id} has no usable user ID in NodeDB"
            )

        contact = admin_pb2.SharedContact()
        contact.node_num = node_num
        contact.user.id = user_id

        if user.get("macaddr"):
            try:
                contact.user.macaddr = decode_bytes_field(user["macaddr"])
            except (binascii.Error, ValueError) as exc:
                self._port.raise_interface_error(
                    f"Invalid macaddr in NodeDB for {node_id}: {exc}"
                )
        if user.get("longName"):
            contact.user.long_name = user["longName"]
        if user.get("shortName"):
            contact.user.short_name = user["shortName"]
        if user.get("hwModel") and user["hwModel"] != "UNSET":
            hw_model = user["hwModel"]
            # Unknown enum names from newer firmware are intentionally omitted so
            # core contact fields remain forward compatible.
            if isinstance(hw_model, str):
                try:
                    contact.user.hw_model = mesh_pb2.HardwareModel.Value(hw_model)
                except ValueError:
                    pass
            elif isinstance(hw_model, int):
                contact.user.hw_model = hw_model  # type: ignore[assignment]
        if user.get("role"):
            role = user["role"]
            if isinstance(role, str):
                try:
                    contact.user.role = config_pb2.Config.DeviceConfig.Role.Value(role)
                except ValueError:
                    pass
            elif isinstance(role, int):
                contact.user.role = role  # type: ignore[assignment]
        if user.get("publicKey"):
            try:
                contact.user.public_key = decode_bytes_field(user["publicKey"])
            except (binascii.Error, ValueError) as exc:
                self._port.raise_interface_error(
                    f"Invalid publicKey in NodeDB for {node_id}: {exc}"
                )
        if user.get("isLicensed"):
            contact.user.is_licensed = user["isLicensed"]
        if user.get("isUnmessagable") is not None:
            contact.user.is_unmessagable = user["isUnmessagable"]
        if should_ignore:
            contact.should_ignore = True
        if manually_verified:
            contact.manually_verified = True

        encoded = base64.urlsafe_b64encode(contact.SerializeToString()).decode("ascii")
        return f"https://meshtastic.org/v/#{encoded.rstrip('=')}"

    def _decode_contact(
        self, url: str, *, max_payload: int = MAX_CONTACT_URL_PAYLOAD
    ) -> admin_pb2.SharedContact:
        """Decode and validate the SharedContact payload carried by ``url``."""
        fragment = urlparse(url).fragment
        if not fragment:
            self._port.raise_interface_error(f"Invalid URL '{url}'")

        max_encoded_fragment = (max_payload // 3 + 1) * 4 + 4
        if len(fragment) > max_encoded_fragment:
            self._port.raise_interface_error(
                f"Contact URL fragment too large ({len(fragment)} chars)"
            )

        encoded = fragment
        missing_padding = len(encoded) % 4
        if missing_padding:
            encoded += "=" * (4 - missing_padding)

        try:
            decoded = base64.b64decode(encoded, altchars=b"-_", validate=True)
        except (binascii.Error, ValueError) as exc:
            self._port.raise_interface_error(f"Failed to decode contact URL: {exc}")

        if len(decoded) > max_payload:
            self._port.raise_interface_error(
                f"Contact URL payload too large ({len(decoded)} bytes, "
                f"max {max_payload})"
            )

        try:
            contact = admin_pb2.SharedContact()
            contact.ParseFromString(decoded)
        except google.protobuf.message.DecodeError as exc:
            self._port.raise_interface_error(f"Failed to parse contact URL: {exc}")

        if contact.node_num == 0 or contact.node_num >= 0xFFFFFFFF:
            self._port.raise_interface_error(
                f"Invalid node number in contact: {contact.node_num}"
            )
        if not contact.HasField("user"):
            self._port.raise_interface_error("Contact URL contains no user data")
        if not contact.user.id:
            self._port.raise_interface_error("Contact URL contains no user ID")
        return contact

    def add_contact_url(
        self, url: str, *, max_payload: int = MAX_CONTACT_URL_PAYLOAD
    ) -> mesh_pb2.MeshPacket | None:
        """Decode ``url`` and send its contact through the existing admin path."""
        contact = self._decode_contact(url, max_payload=max_payload)
        self._node.ensureSessionKey()

        message = admin_pb2.AdminMessage()
        message.add_contact.CopyFrom(contact)

        on_response = (
            self._node.onAckNak if self._node != self._node.iface.localNode else None
        )
        request = _send_admin_with_ack_scope(
            self._node,
            message,
            scope_ack=on_response is not None,
            onResponse=on_response,
        )
        if on_response is not None and request is not None:
            _wait_for_admin_ack(self._node, request)
        return request

    def add_and_favorite(
        self, url: str, *, timeout: float, manually_verified: bool
    ) -> RemoteContactResult:
        """Import a contact, then separately confirm the favorite command."""
        contact = self._decode_contact(url, max_payload=MAX_CONTACT_URL_PAYLOAD)
        node = self._node
        iface = node.iface
        if node.noProto or iface.noProto or node.nodeNum == iface.localNode.nodeNum:
            raise ValueError("A connected remote admin target is required")
        if contact.node_num == node.nodeNum:
            raise ValueError("A remote node cannot add itself as a contact")
        if len(contact.user.public_key) != 32 or not any(contact.user.public_key):
            raise ValueError("A contact with a valid public key is required")

        with _operation_deadline(timeout):
            iface._wait_connected()
            generation = iface._connection_generation
            node.ensureSessionKey()

            add = admin_pb2.AdminMessage()
            add.add_contact.CopyFrom(contact)
            # Favoriting an ignored contact would produce incompatible state.
            add.add_contact.should_ignore = False
            add.add_contact.manually_verified = manually_verified
            imported = self._send_confirmed_contact_write(add, generation, timeout)
            try:
                favorited = self._send_confirmed_contact_write(
                    admin_pb2.AdminMessage(set_favorite_node=contact.node_num),
                    generation,
                    timeout,
                )
            except RequestError as error:
                return RemoteContactResult(
                    contact.node_num, imported, error.requestId, error
                )
        return RemoteContactResult(contact.node_num, imported, favorited)

    def _send_confirmed_contact_write(
        self, message: admin_pb2.AdminMessage, generation: int, timeout: float
    ) -> int:
        node = self._node
        iface = node.iface
        node_num = node.nodeNum
        local_node_num = iface.localNode.nodeNum
        operation = message.WhichOneof("payload_variant") or ""
        request_id: int | None = None
        received = threading.Event()
        response_error: RequestRejectedError | None = None
        deadline = _current_deadline()

        def session_is_current() -> bool:
            return (
                iface._connection_generation == generation
                and iface.isConnected.is_set()
                and not iface._closing
            )

        def require_session() -> None:
            if not session_is_current():
                raise RequestError(
                    "Connection changed during remote contact operation",
                    nodeNum=node_num,
                    requestId=request_id,
                    operation=operation,
                )

        def matches_feedback(packet: dict[str, Any]) -> bool:
            decoded = packet.get("decoded")
            if not isinstance(decoded, dict):
                return False
            routing = decoded.get("routing")
            if not isinstance(routing, dict) or DECODE_ERROR_KEY in routing:
                return False
            source = packet.get("from")
            if not isinstance(source, int) or isinstance(source, bool):
                return False
            raw = packet.get("raw")
            if (
                isinstance(raw, mesh_pb2.MeshPacket)
                and raw.ack_proof_status == mesh_pb2.MeshPacket.ACK_PROOF_INVALID
            ):
                return False
            if _routing_rejection_reason(decoded) is not None:
                return source in (node_num, local_node_num)
            reason = routing.get("errorReason")
            return source == node_num and (
                reason is None
                or reason == "NONE"
                or (
                    isinstance(reason, int)
                    and not isinstance(reason, bool)
                    and reason == 0
                )
            )

        def on_feedback(packet: dict[str, Any]) -> None:
            nonlocal response_error
            if not session_is_current() or (
                deadline is not None and time.monotonic() >= deadline
            ):
                return
            reason = _routing_rejection_reason(packet["decoded"])
            if reason is not None:
                response_error = RequestRejectedError(
                    reason,
                    nodeNum=node_num,
                    requestId=iface._extract_request_id_from_packet(packet),
                    operation=operation,
                )
            received.set()

        try:
            require_session()
            with iface._node_db_lock:
                node_record = (iface.nodesByNum or {}).get(node_num, {})
                session_key = node_record.get("adminSessionPassKey")
            if not isinstance(session_key, bytes) or not session_key:
                raise RequestError(
                    "Remote admin session key is unavailable",
                    nodeNum=node_num,
                    requestId=request_id,
                    operation=operation,
                )
            message.session_passkey = session_key
            require_session()
            request = iface._send_data_with_wait(
                message,
                node_num,
                portNum=portnums_pb2.PortNum.ADMIN_APP,
                wantAck=True,
                onResponse=on_feedback,
                onResponseAckPermitted=True,
                responseMatcher=lambda _packet: False,
                responseFeedbackMatcher=matches_feedback,
                channelIndex=iface.localNode._get_admin_channel_index(),
                pkiEncrypted=True,
            )
            request_id = request.id
            while not received.is_set():
                require_session()
                received.wait(min(0.1, _remaining_timeout(timeout)))
            if response_error is not None:
                raise response_error
            return request_id
        except RequestError:
            raise
        except TimeoutError as exc:
            raise RequestTimeoutError(
                "Timed out waiting for the destination to acknowledge the contact operation",
                nodeNum=node_num,
                requestId=request_id,
                operation=operation,
            ) from exc
        except (MeshInterfaceError, OSError) as exc:
            raise RequestError(
                str(exc),
                nodeNum=node_num,
                requestId=request_id,
                operation=operation,
            ) from exc
        finally:
            if request_id is not None:
                iface._retire_wait_request(WAIT_ATTR_NAK, request_id=request_id)
