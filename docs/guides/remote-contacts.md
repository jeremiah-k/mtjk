# Add a contact to a remote Client Base

Get a contact URL for the node you want to add. Use
`target.addContactAndFavorite(url, timeout=30)` where `target` is the
remote admin `Node` that should remember and relay for that contact. The URL
must carry the contact's public key. Set `manuallyVerified=True` after
independently verifying the key. The method derives the verification flag
from this argument.

The method waits for the target's acknowledgment of the import before sending
the favorite command. An import failure raises a request error. If import was
acknowledged and favoriting fails, the returned result carries
`import_request_id` and `favorite_error`. Inspect `favoriteAcknowledged` for
the acknowledgment of the second step.

`addContactAndFavorite()` returns a `meshtastic.contacts.RemoteContactResult`
carrying `contact_node_num`, `import_request_id`, `favorite_request_id`, and
`favorite_error`. `favorite_request_id` is `None` when the favorite command was
never sent. The `timeout` argument is a shared budget for admin session
preparation and both writes; it defaults to the admin response wait used by the
other remote admin writes.

The method matches acknowledgments by request and source number. Some firmware
can acknowledge a write even when the NodeDB rejects it, including a favorite
that exceeds the protected-node limit. Inspect the target's NodeDB when the
stored state matters. The client ignores feedback if the radio explicitly
reports an invalid recipient proof.
