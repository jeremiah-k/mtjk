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

`DeliveryStatus` names why waiting ended, and what each ending permits a
caller to infer:

| Status | What you may infer | What you may not infer |
| --- | --- | --- |
| `RECIPIENT_ACK` | The destination radio acknowledged the packet. `recipient_ack_proof_status` qualifies it: `ACK_PROOF_VALID` means the radio carried and verified a proof against the destination's public key. | That the receiving application acted on the packet. `ACK_PROOF_ABSENT`, `ACK_PROOF_NO_KEY`, or no verdict at all means the radio acknowledged without a checked proof: delivery is claimed, not cryptographically confirmed. |
| `RELAY_ACK` | The mesh forwarded the packet: your radio heard at least one rebroadcast of its own packet, and the local firmware generated the implicit ACK. | That the destination received or acknowledged it. Broadcasts end here; a directed send records the same observation in `relay_ack_received` without ending the wait. |
| `ROUTING_REJECTED` | A radio that handled the packet refused it; `routing_error` carries the reason (for example `RATE_LIMIT_EXCEEDED`). This attempt is final. | Which radio refused it, or that the packet reached anything: only refusals your radio or the destination reported are recorded, and only a refusal the destination reports (for example `NO_RESPONSE` or `BAD_REQUEST`) shows the destination received the packet. A relay-reported refusal such as `GOT_NAK` is not correlated; the wait keeps running. |
| `QUEUE_REJECTED` | The firmware refused the packet; `queue_result` carries the nonzero result, and nothing was transmitted for it, so a resend cannot duplicate this packet. | Anything about the mesh: no other node saw this packet, and the result says nothing about other packets or later attempts. |
| `TIMED_OUT` | No terminal observation arrived by the deadline. | Whether the packet was transmitted, relayed, received, or acted on: it was handed to the radio before the wait ended and may still be on the air. |
| `CONNECTION_LOST` | The connection ended, or the delivery's connection was retired, before a terminal observation arrived. A failed transport socket ends its outstanding deliveries this way as soon as the failure is observed; feedback recorded before the loss stays final. | Whether the packet was submitted — a transport error during submission is ambiguous — or anything about delivery. |

The returned `DeliveryOutcome` carries `packet_id`, `destination`, `status`,
`queue_result`, `relay_ack_received`, `routing_error`, and
`recipient_ack_proof_status`.

The result keeps the packet ID, firmware queue result, and relay observation
even if waiting ends in a timeout. A zero queue result indicates that the
firmware reported no queue error. The client ignores routing feedback the
radio marks as having an invalid recipient proof. The result freezes at the
first terminal observation; feedback received later does not revise it.
Errors before submission still raise an exception. A managed packet waiting
for firmware queue space is not submitted; expiry or loss of its connection
prevents a later retry on a new connection.

## Reconciling instead of resending

Both ambiguous results can follow a side effect: a timed-out packet was
handed to the radio before the wait ended, and a packet caught by connection
loss may have been written when the transport failed. An absent ACK is not
evidence that nothing happened, and an automatic resend can duplicate a
delivery that is still in flight. Treat `TIMED_OUT` and `CONNECTION_LOST` as
unknown, not failed, and reconcile first:

- Read back the state you meant to change. A configuration write can be
  confirmed with `Node.writeConfig(section, verify=True)`; fresh reads are
  described in [configuration reads](configuration-reads.md).
- Ask the recipient. An application-level query with `wantResponse=True` is
  answered by the device itself instead of inferred from transport feedback.
- Correlate on the packet ID. Keep `outcome.packet_id` and match later
  traffic against it; acknowledgments and replies carry it as
  `decoded.requestId`. An identifier inside the payload works too when the
  peer can echo it.

`QUEUE_REJECTED` needs no reconciliation: nothing was transmitted, so an
immediate resend cannot duplicate anything. After a `ROUTING_REJECTED`
result, fix the reported reason before any deliberate retry. If an ambiguous
result still forces a resend, include an identifier the receiver can dedupe
on and assume the first copy may still arrive.

## Branching on the status

```python
import logging

from meshtastic.delivery import DeliveryStatus

log = logging.getLogger(__name__)


def deliver(interface, text, destination, attempts=2):
    """Send a directed message; resend only what provably never went out."""
    outcome = interface.sendTextWithOutcome(text, destination, timeout=30)

    match outcome.status:
        case DeliveryStatus.RECIPIENT_ACK:
            return True

        case DeliveryStatus.QUEUE_REJECTED:
            # Nothing was transmitted for this packet, so a retry cannot
            # duplicate it.
            if attempts > 1:
                return deliver(interface, text, destination, attempts - 1)
            return False

        case DeliveryStatus.ROUTING_REJECTED:
            # routing_error names the reason; the identical send ends the
            # same way until the cause is fixed.
            log.warning(
                "packet %x refused: %s",
                outcome.packet_id,
                outcome.routing_error,
            )
            return False

        case (
            DeliveryStatus.RELAY_ACK
            | DeliveryStatus.TIMED_OUT
            | DeliveryStatus.CONNECTION_LOST
        ):
            # No confirmation from the destination radio, and the packet may
            # already be in the mesh. Reconcile before resending.
            return confirmed_elsewhere(outcome)

    raise AssertionError(f"unhandled status: {outcome.status}")


def confirmed_elsewhere(outcome):
    """Resolve "unknown" from other evidence: read back the changed state,
    ask the recipient, or correlate traffic on the packet ID."""
```
