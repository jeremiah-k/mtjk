"""Outcomes for remote NodeDB contact operations."""

from dataclasses import dataclass

from meshtastic.errors import RequestError

__all__ = ["RemoteContactResult"]


@dataclass(frozen=True, slots=True)
class RemoteContactResult:
    """A confirmed contact import and the outcome of setting its favorite flag."""

    contact_node_num: int
    import_request_id: int
    favorite_request_id: int | None
    favorite_error: RequestError | None = None

    @property
    def favoriteConfirmed(self) -> bool:
        """Return whether the destination acknowledged the favorite command."""
        return self.favorite_error is None and self.favorite_request_id is not None
