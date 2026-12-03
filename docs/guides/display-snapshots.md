# Capture the local radio's display

Call `interface.requestDisplaySnapshot(timeout=10)` on an active PhoneAPI
connection whose device metadata reports a display. The call waits for the
radio's acknowledgment and a complete image. It raises a request error if the
radio refuses the operation or the response is incomplete when the timeout
expires.

The call returns a `meshtastic.display.DisplaySnapshot` carrying `width`,
`height`, `format`, `pixels`, and `palette`. Monochrome images
use vertical pages with the least-significant bit first. RGB565 images use
tightly packed little-endian rows assembled from the device's rectangles.
Some monochrome streams carry an optional RGB565 palette for color rendering;
`palette` is `None` when the stream carries none.
The client keeps palette data for the connection, including palettes received
during a capture that timed out.

Only one snapshot can be in progress per connection. The image comes from the
directly connected radio. Frame and palette messages do not carry the admin
request ID; if display mirroring is active, the snapshot may use an already
streaming complete image rather than a newly captured frame. RGB565 coverage
is assembled from consecutive rectangle updates, not a firmware-guaranteed
atomic panel read. A missing palette does not invalidate the pixel data.
