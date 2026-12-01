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

The result keeps the packet ID, firmware queue result, and relay observation
even if waiting ends in a timeout. A zero queue result indicates that the
firmware reported no queue error. A directed send can receive a relay ACK
while waiting for the destination. A broadcast can return a relay ACK when
the local radio hears a rebroadcast. For a recipient ACK,
`recipient_ack_proof_status` reports the radio's verification verdict. A claimed
recipient ACK with an absent, invalid or unchecked proof is not cryptographic
confirmation of delivery. The result freezes at the first terminal observation;
feedback received later does not revise it. A timeout is not cancellation of a
packet already accepted for transmission. Errors before submission still raise
an exception.
To confirm a particular stored configuration, use
`Node.writeConfig(section, verify=True)` to read back the applied values.
