"""Field cardinality answers shared by library and CLI descriptor callers.

Compatibility-facing aliases retain their historical ``field_desc`` keyword.
"""

from typing import Any


def _is_repeated_field(field_desc: Any) -> bool:
    """Return whether a protobuf field descriptor represents a repeated field.

    Prefer the runtime's ``is_repeated`` boolean when the descriptor carries
    it, answering ``False`` from a present ``False`` as well. Descriptors
    without that attribute (the upb runtime before protobuf 6.31) fall back
    to a ``label``/``LABEL_REPEATED`` comparison; ``label`` is only read once
    the boolean attribute is known to be absent.
    """
    is_repeated = getattr(field_desc, "is_repeated", None)
    if isinstance(is_repeated, bool):
        return is_repeated
    label = getattr(field_desc, "label", None)
    label_repeated = getattr(field_desc, "LABEL_REPEATED", None)
    return label is not None and label == label_repeated
