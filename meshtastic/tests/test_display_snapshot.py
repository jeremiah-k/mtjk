"""Complete local framebuffer snapshots through the PhoneAPI receive path."""

from collections.abc import Callable

import pytest

from meshtastic.errors import RequestRejectedError, RequestTimeoutError
from meshtastic.mesh_interface import MeshInterface
from meshtastic.protobuf import admin_pb2, mesh_pb2, portnums_pb2

pytestmark = pytest.mark.unit
_LOCAL_NODE = 42


@pytest.fixture
def display_interface() -> MeshInterface:
    iface = MeshInterface()
    iface.localNode.nodeNum = _LOCAL_NODE
    iface.myInfo = mesh_pb2.MyNodeInfo(my_node_num=_LOCAL_NODE)
    iface.metadata = mesh_pb2.DeviceMetadata(
        display=mesh_pb2.DisplayInfo(width=2, height=2)
    )
    iface.nodes, iface.nodesByNum = {}, {}
    iface.isConnected.set()
    return iface


def _receive(iface: MeshInterface, frame: mesh_pb2.FromRadio) -> None:
    iface._handle_from_radio(frame.SerializeToString())


def _response(
    iface: MeshInterface,
    feedback: mesh_pb2.Routing.Error.ValueType,
    deliver: Callable[[], None],
    *,
    frames_first: bool = False,
) -> Callable[[mesh_pb2.ToRadio], None]:
    def send(message: mesh_pb2.ToRadio) -> None:
        assert message.packet.to == _LOCAL_NODE
        assert message.packet.want_ack
        admin = admin_pb2.AdminMessage.FromString(message.packet.decoded.payload)
        assert admin.get_display_frame_request
        reply = mesh_pb2.MeshPacket(to=_LOCAL_NODE)
        setattr(reply, "from", _LOCAL_NODE)
        reply.decoded.request_id = message.packet.id
        reply.decoded.portnum = portnums_pb2.ROUTING_APP
        reply.decoded.payload = mesh_pb2.Routing(
            error_reason=feedback
        ).SerializeToString()
        if frames_first:
            deliver()
        _receive(iface, mesh_pb2.FromRadio(packet=reply))
        if not frames_first:
            deliver()

    return send


def test_display_snapshot_recovers_from_missing_chunks_and_attaches_palette(
    display_interface: MeshInterface, monkeypatch: pytest.MonkeyPatch
) -> None:
    def deliver() -> None:
        def frame(frame_id: int, offset: int, data: bytes) -> None:
            chunk = mesh_pb2.DisplayFrame(
                width=4,
                height=8,
                format=mesh_pb2.DisplayFrame.MONO_VLSB,
                frame_id=frame_id,
                offset=offset,
                total_size=4,
                palette_signature=19,
                data=data,
            )
            _receive(display_interface, mesh_pb2.FromRadio(display_frame=chunk))

        frame(1, 0, b"a")
        frame(1, 3, b"d")
        palette = mesh_pb2.DisplayPalette(
            signature=19,
            default_on_color=65535,
            region_total=2,
            regions=[mesh_pb2.DisplayPalette.ColorRegion(x=1)],
        )
        _receive(display_interface, mesh_pb2.FromRadio(display_palette=palette))
        frame(2, 0, b"ab")
        palette.region_offset = 1
        palette.regions[0].x = 2
        _receive(display_interface, mesh_pb2.FromRadio(display_palette=palette))
        frame(2, 2, b"cd")

    monkeypatch.setattr(
        display_interface,
        "_send_to_radio_impl",
        _response(display_interface, mesh_pb2.Routing.NONE, deliver),
    )
    result = display_interface.requestDisplaySnapshot(timeout=1)
    assert result.pixels == b"abcd"
    assert (result.width, result.height) == (4, 8)
    assert result.palette is not None
    assert [region.x for region in result.palette.regions] == [1, 2]


def test_display_snapshot_composes_rgb565_rectangles(
    display_interface: MeshInterface, monkeypatch: pytest.MonkeyPatch
) -> None:
    def deliver() -> None:
        for i, data in enumerate((b"abef", b"cdgh")):
            rect = mesh_pb2.DisplayFrame(
                width=2,
                height=2,
                format=mesh_pb2.DisplayFrame.RGB565,
                frame_id=i + 1,
                rect_x=i,
                rect_width=1,
                rect_height=2,
                total_size=4,
                data=data,
            )
            _receive(display_interface, mesh_pb2.FromRadio(display_frame=rect))

    monkeypatch.setattr(
        display_interface,
        "_send_to_radio_impl",
        _response(display_interface, mesh_pb2.Routing.NONE, deliver),
    )
    assert display_interface.requestDisplaySnapshot(timeout=1).pixels == b"abcdefgh"


def test_snapshot_retains_palette_for_subsequent_requests(
    display_interface: MeshInterface, monkeypatch: pytest.MonkeyPatch
) -> None:
    frame = mesh_pb2.DisplayFrame(
        width=1,
        height=8,
        format=mesh_pb2.DisplayFrame.MONO_VLSB,
        total_size=1,
        data=b"x",
        palette_signature=5,
    )
    palette = mesh_pb2.DisplayPalette(signature=5, default_on_color=123)

    def deliver() -> None:
        _receive(display_interface, mesh_pb2.FromRadio(display_frame=frame))

    def deliver_first() -> None:
        _receive(display_interface, mesh_pb2.FromRadio(display_palette=palette))
        deliver()

    monkeypatch.setattr(
        display_interface,
        "_send_to_radio_impl",
        _response(
            display_interface, mesh_pb2.Routing.NONE, deliver_first, frames_first=True
        ),
    )
    first = display_interface.requestDisplaySnapshot(timeout=1)
    assert first.palette == palette
    assert first.palette is not None
    first.palette.default_on_color = 999

    monkeypatch.setattr(
        display_interface,
        "_send_to_radio_impl",
        _response(display_interface, mesh_pb2.Routing.NONE, deliver),
    )
    second = display_interface.requestDisplaySnapshot(timeout=1)
    assert second.palette == palette


def test_display_snapshot_surfaces_local_refusal(
    display_interface: MeshInterface, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        display_interface,
        "_send_to_radio_impl",
        _response(display_interface, mesh_pb2.Routing.NOT_AUTHORIZED, lambda: None),
    )
    with pytest.raises(RequestRejectedError, match="NOT_AUTHORIZED"):
        display_interface.requestDisplaySnapshot(timeout=1)
    assert display_interface.responseHandlers == {}


def test_display_snapshot_has_a_bounded_wait(
    display_interface: MeshInterface, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        display_interface,
        "_send_to_radio_impl",
        _response(display_interface, mesh_pb2.Routing.NONE, lambda: None),
    )
    with pytest.raises(RequestTimeoutError):
        display_interface.requestDisplaySnapshot(timeout=0.05)
    assert display_interface.responseHandlers == {}


def test_mono_frame_rejects_rectangle_metadata() -> None:
    from meshtastic.display import _DisplayCapture

    capture = _DisplayCapture()
    capture._feed_frame(
        mesh_pb2.DisplayFrame(
            width=2,
            height=8,
            format=mesh_pb2.DisplayFrame.MONO_VLSB,
            rect_x=1,
            total_size=2,
            data=b"ab",
        )
    )
    assert capture.result is None


def test_abandoned_rectangle_invalidates_previous_coverage() -> None:
    from meshtastic.display import _DisplayCapture

    capture = _DisplayCapture()

    def feed(frame_id: int, x: int, data: bytes) -> None:
        capture._feed_frame(
            mesh_pb2.DisplayFrame(
                width=2,
                height=2,
                format=mesh_pb2.DisplayFrame.RGB565,
                frame_id=frame_id,
                rect_x=x,
                rect_width=1,
                rect_height=2,
                total_size=4,
                data=data,
            )
        )

    feed(1, 0, b"abcd")
    feed(2, 0, b"a")
    feed(2, 1, b"efgh")
    assert capture.result is None
    feed(3, 0, b"abcd")
    assert capture.result is not None
    assert capture.result.pixels == b"abefcdgh"


def test_completed_capture_cannot_cache_palette_after_disconnect(
    display_interface: MeshInterface, monkeypatch: pytest.MonkeyPatch
) -> None:
    def deliver() -> None:
        _receive(
            display_interface,
            mesh_pb2.FromRadio(
                display_palette=mesh_pb2.DisplayPalette(
                    signature=5, default_on_color=123
                )
            ),
        )
        _receive(
            display_interface,
            mesh_pb2.FromRadio(
                display_frame=mesh_pb2.DisplayFrame(
                    width=1,
                    height=8,
                    format=mesh_pb2.DisplayFrame.MONO_VLSB,
                    total_size=1,
                    data=b"x",
                    palette_signature=5,
                )
            ),
        )
        display_interface._disconnected()
        display_interface.isConnected.set()

    monkeypatch.setattr(
        display_interface,
        "_send_to_radio_impl",
        _response(display_interface, mesh_pb2.Routing.NONE, deliver),
    )
    result = display_interface.requestDisplaySnapshot(timeout=1)
    assert result.palette is not None
    assert display_interface._display_palette is None


@pytest.mark.parametrize("late", [False, True])
def test_display_completion_respects_capture_deadline(
    display_interface: MeshInterface, monkeypatch: pytest.MonkeyPatch, late: bool
) -> None:
    from types import SimpleNamespace

    from meshtastic import display

    clock = SimpleNamespace(monotonic=lambda: 0.0)
    monkeypatch.setattr(display, "time", clock)

    def deliver() -> None:
        if late:
            clock.monotonic = lambda: float("inf")
        _receive(
            display_interface,
            mesh_pb2.FromRadio(
                display_frame=mesh_pb2.DisplayFrame(
                    width=1,
                    height=8,
                    format=mesh_pb2.DisplayFrame.MONO_VLSB,
                    total_size=1,
                    data=b"x",
                )
            ),
        )
        clock.monotonic = lambda: float("inf")

    monkeypatch.setattr(
        display_interface,
        "_send_to_radio_impl",
        _response(display_interface, mesh_pb2.Routing.NONE, deliver),
    )
    if late:
        with pytest.raises(RequestTimeoutError):
            display_interface.requestDisplaySnapshot(timeout=0.05)
    else:
        assert display_interface.requestDisplaySnapshot(timeout=0.05).pixels == b"x"
    assert not display_interface.responseHandlers


def test_snapshot_reuses_palette_from_timed_out_capture(
    display_interface: MeshInterface, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The firmware sends a palette signature once per connection."""
    palette = mesh_pb2.DisplayPalette(signature=5, default_on_color=123)

    def send_palette_only(message: mesh_pb2.ToRadio) -> None:
        if message.HasField("packet"):
            _receive(display_interface, mesh_pb2.FromRadio(display_palette=palette))

    monkeypatch.setattr(display_interface, "_send_to_radio_impl", send_palette_only)
    with pytest.raises(RequestTimeoutError):
        display_interface.requestDisplaySnapshot(timeout=0.05)

    def deliver_frame() -> None:
        _receive(
            display_interface,
            mesh_pb2.FromRadio(
                display_frame=mesh_pb2.DisplayFrame(
                    width=1,
                    height=8,
                    format=mesh_pb2.DisplayFrame.MONO_VLSB,
                    total_size=1,
                    data=b"x",
                    palette_signature=palette.signature,
                )
            ),
        )

    monkeypatch.setattr(
        display_interface,
        "_send_to_radio_impl",
        _response(display_interface, mesh_pb2.Routing.NONE, deliver_frame),
    )
    assert display_interface.requestDisplaySnapshot(timeout=1).palette == palette
