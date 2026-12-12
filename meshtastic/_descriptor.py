"""Field cardinality answers shared by library and CLI descriptor callers.

The function keeps the historical public-style spelling ``is_repeated_field``
because ``meshtastic.cli.config_io`` re-exports that name.
"""

from typing import Any


def is_repeated_field(field: Any) -> bool:
    """Return whether a protobuf field descriptor represents a repeated field.

    Prefer the runtime's ``is_repeated`` boolean when the descriptor carries
    it, answering ``False`` from a present ``False`` as well. Descriptors
    without that attribute (the upb runtime before protobuf 6.31) fall back
    to a ``label``/``LABEL_REPEATED`` comparison; ``label`` is only read once
    the boolean attribute is known to be absent.
    """
    is_repeated = getattr(field, "is_repeated", None)
    if isinstance(is_repeated, bool):
        return is_repeated
    label = getattr(field, "label", None)
    label_repeated = getattr(field, "LABEL_REPEATED", None)
    return label is not None and label == label_repeated
