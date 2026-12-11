# Observe packet delivery

Use `sendTextWithOutcome()` for a message that needs a delivery result.
`sendDataWithOutcome()` provides the same result for a specified port and
payload.

```python
from meshtastic.delivery import DeliveryStatus

outcome = interface.sendTextWithOutcome("Status check", "!a1b2c3d4", timeout=20)
if outcome.status is DeliveryStatus.RECIPIENT_ACK:
    print("The destination radio acknowledged the packet.")
elif outcome.status is DeliveryStatus.ROUTING_REJECTED:
    print(outcome.routing_error)
```

`DeliveryStatus` names why waiting ended:

- `RECIPIENT_ACK` — the destination radio acknowledged the packet.
- `RELAY_ACK` — a broadcast send ended on a relay observation. A directed send
  records the same observation in `relay_ack_received` without ending the wait.
- `ROUTING_REJECTED` — the radio reported a routing error; `routing_error`
  carries the reason.
- `QUEUE_REJECTED` — the firmware reported a nonzero queue result;
  `queue_result` carries it.
- `TIMED_OUT` — the wait deadline expired with no terminal observation.
- `CONNECTION_LOST` — the connection ended, or the delivery's connection was
  retired, before a terminal observation arrived. A failed transport socket
  ends its outstanding deliveries this way as soon as the failure is observed;
  feedback recorded before the loss stays final.

The returned `DeliveryOutcome` carries `packet_id`, `destination`, `status`,
`queue_result`, `relay_ack_received`, `routing_error`, and
`recipient_ack_proof_status`.

The result keeps the packet ID, firmware queue result, and relay observation
even if waiting ends in a timeout. A zero queue result indicates that the
firmware reported no queue error. A directed send can receive a relay ACK
while waiting for the destination. A broadcast can return a relay ACK when
the local radio hears a rebroadcast. For a recipient ACK,
`recipient_ack_proof_status` reports the radio's verification verdict. A claimed
recipient ACK with an absent or unchecked proof is not cryptographic
confirmation of delivery. The client ignores routing feedback the radio marks
as having an invalid recipient proof. The result freezes at the first terminal observation;
feedback received later does not revise it. A timeout is not cancellation of a
packet already accepted for transmission. Errors before submission still raise
an exception. A managed packet waiting for firmware queue space is not
submitted; expiry or loss of its connection prevents a later retry on a new
connection. A transport error during a submission can be ambiguous; an
already observed terminal result is retained.
To confirm a particular stored configuration, use
`Node.writeConfig(section, verify=True)` to read back the applied values.
