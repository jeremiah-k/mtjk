# Add a contact to a remote Client Base

Get a contact URL for the node you want to add. Use
`target.addContactAndFavorite(url, timeout=30)` where `target` is the
remote admin `Node` that should remember and relay for that contact. The URL
must carry the contact's public key.

The method waits for the target's acknowledgment of the import before sending
the favorite command. An import failure raises a request error. If import was
acknowledged and favoriting fails, the returned result carries
`import_request_id` and `favorite_error`. Inspect `favoriteConfirmed` for
the acknowledgment of the second step.

Acknowledgments are correlated by request and source number, not proof of
persisted configuration. Explicitly invalid recipient proofs are ignored;
legacy firmware without a verified proof remains supported.
