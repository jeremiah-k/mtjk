"""Shared Node runtime constants and helpers."""

# Validation error messages for setOwner.
EMPTY_LONG_NAME_MSG: str = (
    "Long Name cannot be empty or contain only whitespace characters"
)
EMPTY_SHORT_NAME_MSG: str = (
    "Short Name cannot be empty or contain only whitespace characters"
)
# Maximum length for long_name (per protobuf definition in mesh.options).
MAX_LONG_NAME_LEN: int = 40
# Maximum length for owner short_name.
MAX_SHORT_NAME_LEN: int = 4
# Maximum text length for ringtone messages.
MAX_RINGTONE_LENGTH: int = 230
# Maximum UTF-8 byte length for an absolute delete-file path payload.
# The firmware protobuf field ``AdminMessage.delete_file_request`` carries
# nanopb ``max_size:201`` (201 = 200 user bytes + 1 NUL terminator).
MAX_DELETE_FILE_PATH_BYTES: int = 200
DELETE_FILE_PATH_TOO_LONG_MSG: str = (
    "Delete file path exceeds the firmware 200-byte UTF-8 limit "
    "(nanopb max_size:201 includes the NUL terminator)."
)
DELETE_FILE_PATH_INVALID_UTF8_MSG: str = "Delete file path must be valid UTF-8."
# Maximum text length for canned-message payloads.
MAX_CANNED_MESSAGE_LENGTH: int = 200
# Maximum number of channels a node can hold.
MAX_CHANNELS: int = 8
# Firmware nanopb limits for the AdminMessage.InputEvent fields. ``event_code``
# and ``kb_char`` are unsigned 8-bit; ``touch_x`` and ``touch_y`` are unsigned
# 16-bit. Out-of-range values must be rejected before protobuf assignment so
# firmware truncation cannot silently change the value sent to the device.
MAX_INPUT_EVENT_CODE: int = 0xFF
MAX_INPUT_KB_CHAR: int = 0xFF
MAX_INPUT_TOUCH_X: int = 0xFFFF
MAX_INPUT_TOUCH_Y: int = 0xFFFF
# Protobuf factory-reset fields are integer-typed; use the explicit sentinel
# value instead of boolean assignment to avoid firmware-side coercion issues.
FACTORY_RESET_REQUEST_VALUE: int = 1
# Extra wait used only when getMetadata() runs under redirected stdout for
# historical callers that parse printed metadata lines.
METADATA_STDOUT_COMPAT_WAIT_SECONDS: float = 1.0
NAMED_ADMIN_CHANNEL_NAME: str = "admin"
ERROR_REASON_NONE: str = "NONE"


def _is_named_admin_channel_name(channel_name: str) -> bool:
    """Return whether a channel name designates the special named admin channel."""
    return channel_name.lower() == NAMED_ADMIN_CHANNEL_NAME


def _delete_file_path_error(path: str) -> str | None:
    """Return a stable validation error for a delete-file path byte payload."""
    try:
        encoded = path.encode("utf-8")
    except UnicodeEncodeError:
        return DELETE_FILE_PATH_INVALID_UTF8_MSG
    if len(encoded) > MAX_DELETE_FILE_PATH_BYTES:
        return DELETE_FILE_PATH_TOO_LONG_MSG
    return None
