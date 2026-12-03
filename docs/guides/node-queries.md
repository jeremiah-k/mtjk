# Cached node queries

## Python API

`MeshInterface.queryNodes()` returns detached node records with the same filters
and sorting as the node table, without printing or sending radio requests:

```python
result = interface.queryNodes(
    includeSelf=False,
    roleFilter=["client"],
    hwModelFilter=["rak"],
    sortField="last_seen",
    limit=20,
)
for node in result.nodes:
    print(node["num"], node.get("user", {}).get("longName"))
print(result.returned, result.matched, result.total)
```

The records are copies, including nested dictionaries and protobufs. Changes to
one result cannot change the client cache, and receive updates cannot change a
captured result. A zero limit returns every match. Filters accept alternatives
within each field and combine role and hardware filters with AND. Unknown sort
fields and invalid query options raise `ValueError`.

For machine-readable command output, use `mtjk --nodes --json`, optionally with
`--role`, `--hwmodel`, `--sort`, and `--limit`. It emits one document containing
`schema_version: 1`, `captured_at` (Unix seconds), `total` (after self selection),
`matched` (before limiting), `returned`, `truncated`, and `nodes`. Node keys retain
the cache's camelCase spelling; measurements and timestamps remain numeric.
`result.toDict()` produces the same document in Python. Bytes use `base64:` plus
Base64, protobuf values use protobuf JSON conventions, and non-finite numbers
become null. Internal fields (`raw`, `decoded`, `payload`,
`adminSessionPassKey`, and protobuf `sessionPasskey`/`session_passkey`) are omitted recursively
from JSON, including inside list-wrapped observations and `lastReceived`;
receive metadata remains available. `--info` uses the same exclusion policy.
The detached Python records retain their full cached contents, including the
operational `adminSessionPassKey` used for administrative requests. The cached
`lastReceived` admin packet redacts the session passkey in its decoded mapping
and protobuf copies, including their serialized payloads. Unsupported legacy
objects are replaced with a redaction marker and undecodable admin payload
bytes are omitted from the cache. Original receive and response
callbacks still receive the unmodified packet. Treat full Python records and
raw callbacks as sensitive. Other actions
and table-only `--show-fields` cannot be combined with
`--nodes --json`.

## At-a-glance summary

`mtjk --summary` prints a compact view of the local node instead of the raw
JSON dumps used by `--info`: identity, firmware, bootloader, BLE address, and
display panel (as reported by firmware), LoRa radio settings and airtime,
including transparent mode when it is enabled, a mesh overview with the most
recently heard nodes, and the active channel list. It is a read-only local
action; like `--info`, it is not supported for remote destinations.
`MeshInterface.showSummary()` returns the same text from Python.

## Reception observations and position fixes

Node queries hold onto the latest reported reception time, SNR and hop limit
when later packets omit those observations. A packet with an older reception
time can deliver telemetry without replacing a more recent link observation.
When an explicit RSSI identifies a reception, default-valued SNR and hop limit
are interpreted as zero rather than carried forward from a different packet.

For a position fix with zero coordinates or altitude, pass a typed
`meshtastic.protobuf.mesh_pb2.Position` to `MeshInterface.sendPositionFix()`.
The method also accepts fixes with fields such as `sats_in_view` and `PDOP`.
`sendPosition()` continues to treat zero-valued coordinate and altitude
arguments as omissions.

When reception timestamps tie, a packet without RSSI can fill missing link
fields. Known observations take precedence.
