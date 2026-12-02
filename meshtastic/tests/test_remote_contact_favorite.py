"""Confirmed remote contact import and favorite writes."""

import base64
from collections.abc import Iterator

import pytest

from meshtastic.errors import RequestError, RequestRejectedError
from meshtastic.mesh_interface import MeshInterface
from meshtastic.node import Node
from meshtastic.protobuf import admin_pb2, mesh_pb2, portnums_pb2

pytestmark = pytest.mark.unit
_LOCAL = 42
_REMOTE = 43
_CONTACT = 44
_TEST_SESSION_KEY = b"test-key"


def _contact_url(number: int = _CONTACT, key: bytes = bytes(range(32))) -> str:
    contact = admin_pb2.SharedContact(
        node_num=number, should_ignore=True, manually_verified=True
    )
    contact.user.id = f"!{number:08x}"
    contact.user.public_key = key
    token = base64.urlsafe_b64encode(contact.SerializeToString()).decode("ascii")
    return f"https://example.invalid/contact#{token}"


@pytest.fixture
def remote_node(monkeypatch: pytest.MonkeyPatch) -> Iterator[Node]:
    with MeshInterface() as iface:
        iface.localNode.nodeNum = _LOCAL
        iface.myInfo = mesh_pb2.MyNodeInfo(my_node_num=_LOCAL)
        iface.nodes = {}
        iface.nodesByNum = {
            _REMOTE: {"num": _REMOTE, "adminSessionPassKey": _TEST_SESSION_KEY}
        }
        iface.isConnected.set()
        node = Node(iface, _REMOTE)
        monkeypatch.setattr(node, "ensureSessionKey", lambda: None)
        monkeypatch.setattr(iface, "_send_to_radio_impl", lambda _message: None)
        yield node


def _install_replies(
    node: Node,
    monkeypatch: pytest.MonkeyPatch,
    *,
    add_error: mesh_pb2.Routing.Error.ValueType = mesh_pb2.Routing.NONE,
    favorite_error: mesh_pb2.Routing.Error.ValueType = mesh_pb2.Routing.NONE,
) -> list[admin_pb2.AdminMessage]:
    iface = node.iface
    sent: list[admin_pb2.AdminMessage] = []

    def feedback(
        request_id: int, source: int, error: mesh_pb2.Routing.Error.ValueType
    ) -> None:
        reply = mesh_pb2.MeshPacket(to=_LOCAL)
        setattr(reply, "from", source)
        reply.decoded.request_id = request_id
        reply.decoded.portnum = portnums_pb2.ROUTING_APP
        reply.decoded.payload = mesh_pb2.Routing(error_reason=error).SerializeToString()
        iface._handle_from_radio(mesh_pb2.FromRadio(packet=reply).SerializeToString())

    def send(message: mesh_pb2.ToRadio) -> None:
        if not message.HasField("packet"):
            return
        assert message.packet.to == _REMOTE
        admin = admin_pb2.AdminMessage.FromString(message.packet.decoded.payload)
        assert admin.session_passkey == _TEST_SESSION_KEY
        sent.append(admin)
        request_id = message.packet.id
        feedback(request_id, _LOCAL, mesh_pb2.Routing.NONE)
        assert request_id in iface.responseHandlers
        error = add_error if admin.HasField("add_contact") else favorite_error
        feedback(request_id, _REMOTE, error)

    monkeypatch.setattr(iface, "_send_to_radio_impl", send)
    return sent


@pytest.mark.parametrize("manually_verified", [False, True])
def test_remote_contact_import_and_favorite_are_separately_confirmed(
    remote_node: Node, monkeypatch: pytest.MonkeyPatch, manually_verified: bool
) -> None:
    sent = _install_replies(remote_node, monkeypatch)
    result = remote_node.addContactAndFavorite(
        _contact_url(), timeout=1, manuallyVerified=manually_verified
    )
    assert result.contact_node_num == _CONTACT
    assert result.favoriteAcknowledged
    assert result.import_request_id != result.favorite_request_id
    assert len(sent) == 2
    assert sent[0].add_contact.node_num == _CONTACT
    assert not sent[0].add_contact.should_ignore
    assert sent[0].add_contact.manually_verified is manually_verified
    assert sent[1].set_favorite_node == _CONTACT


def test_remote_contact_refused_import_never_sends_favorite(
    remote_node: Node, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = _install_replies(
        remote_node, monkeypatch, add_error=mesh_pb2.Routing.NOT_AUTHORIZED
    )
    with pytest.raises(RequestRejectedError, match="NOT_AUTHORIZED"):
        remote_node.addContactAndFavorite(_contact_url(), timeout=1)
    assert len(sent) == 1


def test_remote_contact_reports_partial_outcome_when_favorite_is_refused(
    remote_node: Node, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = _install_replies(
        remote_node, monkeypatch, favorite_error=mesh_pb2.Routing.ADMIN_BAD_SESSION_KEY
    )
    result = remote_node.addContactAndFavorite(_contact_url(), timeout=1)
    assert not result.favoriteAcknowledged
    assert isinstance(result.favorite_error, RequestRejectedError)
    assert result.favorite_error.reason == "ADMIN_BAD_SESSION_KEY"
    assert result.favorite_request_id == result.favorite_error.requestId
    assert len(sent) == 2


@pytest.mark.parametrize(
    ("node_num", "key", "message"),
    [(_REMOTE, bytes(range(32)), "itself"), (_CONTACT, b"", "public key")],
)
def test_remote_contact_validates_before_transmission(
    remote_node: Node, node_num: int, key: bytes, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        remote_node.addContactAndFavorite(_contact_url(node_num, key), timeout=1)


def test_missing_remote_session_key_refuses_import(
    remote_node: Node, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = _install_replies(remote_node, monkeypatch)
    assert remote_node.iface.nodesByNum is not None
    remote_node.iface.nodesByNum[_REMOTE].pop("adminSessionPassKey")
    with pytest.raises(RequestError, match="session key is unavailable"):
        remote_node.addContactAndFavorite(_contact_url(), timeout=1)
    assert sent == []


def test_connection_change_after_import_returns_partial_outcome(
    remote_node: Node, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = remote_node._contact_runtime

    def send(message: admin_pb2.AdminMessage, generation: int, timeout: float) -> int:
        assert message.HasField("add_contact")
        # Reboot on the same stream, then complete a new configuration.
        remote_node.iface._handle_from_radio(
            mesh_pb2.FromRadio(rebooted=True).SerializeToString()
        )
        remote_node.iface.isConnected.set()
        return 17

    # A real second send must fail its generation check before transmitting.
    original = runtime._send_confirmed_contact_write

    def first_then_real(
        message: admin_pb2.AdminMessage, generation: int, timeout: float
    ) -> int:
        if message.HasField("add_contact"):
            return send(message, generation, timeout)
        return original(message, generation, timeout)

    monkeypatch.setattr(runtime, "_send_confirmed_contact_write", first_then_real)
    result = remote_node.addContactAndFavorite(_contact_url(), timeout=1)
    assert result.import_request_id == 17
    assert not result.favoriteAcknowledged
    assert isinstance(result.favorite_error, RequestError)
    assert "Connection changed" in str(result.favorite_error)


def test_invalid_proof_cannot_confirm_import(
    remote_node: Node, monkeypatch: pytest.MonkeyPatch
) -> None:
    iface = remote_node.iface
    sent: list[int] = []

    def send(message: mesh_pb2.ToRadio) -> None:
        if not message.HasField("packet"):
            return
        sent.append(message.packet.id)
        reply = mesh_pb2.MeshPacket(
            to=_LOCAL, ack_proof_status=mesh_pb2.MeshPacket.ACK_PROOF_INVALID
        )
        setattr(reply, "from", _REMOTE)
        reply.decoded.request_id = message.packet.id
        reply.decoded.portnum = portnums_pb2.ROUTING_APP
        reply.decoded.payload = mesh_pb2.Routing().SerializeToString()
        iface._handle_from_radio(mesh_pb2.FromRadio(packet=reply).SerializeToString())

    monkeypatch.setattr(iface, "_send_to_radio_impl", send)
    with pytest.raises(RequestError, match="Timed out"):
        remote_node.addContactAndFavorite(_contact_url(), timeout=0.05)
    assert len(sent) == 1
    assert not iface.responseHandlers
