"""Admin transport mechanics for ADMIN_APP sends."""

import logging
from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING, Any

from meshtastic._core_constants import DECODE_ERROR_KEY
from meshtastic.admin_response import (
    _routing_rejection_reason,
    contract_for_admin_request,
)
from meshtastic.protobuf import admin_pb2, mesh_pb2, portnums_pb2

if TYPE_CHECKING:
    from meshtastic.node import Node

logger = logging.getLogger(__name__)


def _reject_admin_write_data(_packet: dict[str, object]) -> bool:
    """Keep an ACK-only write pending when an unrelated payload arrives."""
    return False


def _matches_admin_write_feedback(
    packet: dict[str, object], *, destination: int, local_node_num: int | None
) -> bool:
    """Match a destination ACK or a rejection from the destination or local radio."""
    decoded = packet.get("decoded")
    source = packet.get("from")
    if (
        not isinstance(decoded, dict)
        or not isinstance(source, int)
        or isinstance(source, bool)
    ):
        return False
    routing = decoded.get("routing")
    admin = decoded.get("admin")
    if isinstance(admin, dict) and DECODE_ERROR_KEY in admin:
        return source == destination
    if not isinstance(routing, dict):
        return False
    # Keep legacy feedback compatible while honoring the radio's verdict.
    raw = packet.get("raw")
    if (
        isinstance(raw, mesh_pb2.MeshPacket)
        and raw.ack_proof_status == mesh_pb2.MeshPacket.ACK_PROOF_INVALID
    ):
        return False
    if DECODE_ERROR_KEY in routing or _routing_rejection_reason(decoded) is not None:
        return source in (destination, local_node_num)
    reason = routing.get("errorReason")
    return source == destination and (
        reason is None
        or reason == "NONE"
        or (isinstance(reason, int) and not isinstance(reason, bool) and reason == 0)
    )


class _NodeAdminTransportRuntime:
    """Owns admin transport mechanics for ADMIN_APP sends."""

    def __init__(self, node: "Node") -> None:
        self._node = node

    def _resolve_admin_index(self, admin_index: int | None) -> int:
        """Resolve None to auto-detected admin channel index; preserve explicit zero."""
        if admin_index is None:
            return self._node.iface.localNode._get_admin_channel_index()
        return admin_index

    def _send_admin(
        self,
        message: admin_pb2.AdminMessage,
        *,
        want_response: bool = False,
        on_response: Callable[[dict[str, Any]], Any] | None = None,
        admin_index: int | None = None,
        response_wait_attr: str | None = None,
    ) -> mesh_pb2.MeshPacket | None:
        """Send an AdminMessage via iface.sendData with preserved transport semantics.

        Parameters
        ----------
        message : admin_pb2.AdminMessage
            The admin message to send.
        want_response : bool, optional
            Whether to request a response from the device. Default is False.
        on_response : Callable[[dict[str, Any]], Any] | None, optional
            Callback invoked when response is received. Default is None.
        admin_index : int | None, optional
            Channel index for admin messages. None auto-detects. Default is None.
        response_wait_attr : str | None, optional
            Internal request-scoped wait attribute to register before the packet
            is sent. Default is None.

        Returns
        -------
        MeshPacket | None
            The sent packet, or None if the send was skipped (e.g., when noProto is enabled).
            Callers must check for None to avoid applying local state changes when the
            device was not actually updated.
        """
        if self._node.noProto:
            logger.warning(
                "Not sending packet because protocol use is disabled by noProto"
            )
            return None

        resolved_admin_index = self._resolve_admin_index(admin_index)
        logger.debug("adminIndex:%s", resolved_admin_index)

        node_info = self._node.iface._get_or_create_by_num(self._node.nodeNum)
        passkey = node_info.get("adminSessionPassKey")
        outbound_message = admin_pb2.AdminMessage()
        outbound_message.CopyFrom(message)
        if isinstance(passkey, bytes):
            outbound_message.session_passkey = passkey
        elif passkey is not None:
            logger.warning(
                "adminSessionPassKey expected bytes, got %s; ignoring",
                type(passkey).__name__,
            )

        response_matcher: Callable[[dict[str, object]], bool] | None = None
        response_feedback_matcher: Callable[[dict[str, object]], bool] | None = None
        if on_response is not None and want_response:
            local_node_num = getattr(self._node.iface.localNode, "nodeNum", None)
            contract = contract_for_admin_request(
                outbound_message,
                destination=self._node.nodeNum,
                local_node_num=(
                    local_node_num if isinstance(local_node_num, int) else None
                ),
            )
            if contract is not None:
                response_matcher = contract.matches
                response_feedback_matcher = contract.matches_feedback
        scoped_write = (
            not want_response
            and response_wait_attr is not None
            and on_response is not None
        )
        if scoped_write:
            local_node_num = getattr(self._node.iface.localNode, "nodeNum", None)
            response_matcher = _reject_admin_write_data
            response_feedback_matcher = partial(
                _matches_admin_write_feedback,
                destination=self._node.nodeNum,
                local_node_num=(
                    local_node_num if isinstance(local_node_num, int) else None
                ),
            )

        send_kwargs: dict[str, Any] = {
            "portNum": portnums_pb2.PortNum.ADMIN_APP,
            "wantAck": True,
            "wantResponse": want_response,
            "onResponse": on_response,
            "channelIndex": resolved_admin_index,
            "pkiEncrypted": True,
        }
        if response_wait_attr is not None or response_matcher is not None:
            if scoped_write:
                send_kwargs["onResponseAckPermitted"] = True
            send_kwargs["responseMatcher"] = response_matcher
            if response_feedback_matcher is not None:
                send_kwargs["responseFeedbackMatcher"] = response_feedback_matcher
            send_kwargs["response_wait_attr"] = response_wait_attr
            return self._node.iface._send_data_with_wait(
                outbound_message,
                self._node.nodeNum,
                **send_kwargs,
            )
        return self._node.iface.sendData(
            outbound_message,
            self._node.nodeNum,
            **send_kwargs,
        )
