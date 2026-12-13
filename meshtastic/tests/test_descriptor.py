"""Contract for the shared field-cardinality helper across protobuf runtimes."""

from types import SimpleNamespace

import pytest
from google.protobuf.descriptor import FieldDescriptor

from meshtastic._descriptor import _is_repeated_field
from meshtastic.protobuf import config_pb2, localonly_pb2, module_config_pb2


class _RaisingLabelDescriptor:
    """Fake descriptor whose ``label`` access fails loudly when touched."""

    is_repeated = False

    @property
    def label(self) -> int:
        raise AssertionError("label must not be read while is_repeated exists")


@pytest.mark.unit
def test_boolean_true_answers_repeated() -> None:
    """A present ``is_repeated`` boolean answers directly."""
    assert _is_repeated_field(SimpleNamespace(is_repeated=True)) is True


@pytest.mark.unit
def test_boolean_false_answers_without_reading_label() -> None:
    """``is_repeated`` False answers False even when ``label`` access would raise."""
    assert _is_repeated_field(_RaisingLabelDescriptor()) is False


@pytest.mark.unit
def test_label_fallback_answers_repeated() -> None:
    """Without ``is_repeated``, a ``LABEL_REPEATED`` label answers True."""
    descriptor = SimpleNamespace(
        label=FieldDescriptor.LABEL_REPEATED,
        LABEL_REPEATED=FieldDescriptor.LABEL_REPEATED,
    )
    assert _is_repeated_field(descriptor) is True


@pytest.mark.unit
def test_label_fallback_answers_non_repeated() -> None:
    """Without ``is_repeated``, a singular label answers False."""
    descriptor = SimpleNamespace(
        label=FieldDescriptor.LABEL_OPTIONAL,
        LABEL_REPEATED=FieldDescriptor.LABEL_REPEATED,
    )
    assert _is_repeated_field(descriptor) is False


@pytest.mark.unit
def test_missing_attributes_answer_non_repeated() -> None:
    """A descriptor carrying neither attribute answers False."""
    assert _is_repeated_field(SimpleNamespace()) is False


@pytest.mark.unit
def test_missing_repeated_constant_answers_non_repeated() -> None:
    """A present label without ``LABEL_REPEATED`` cannot prove repetition."""
    descriptor = SimpleNamespace(label=FieldDescriptor.LABEL_OPTIONAL)
    assert _is_repeated_field(descriptor) is False


@pytest.mark.unit
def test_real_descriptors_answer_declared_cardinality() -> None:
    """Shipped descriptors answer their declared cardinality on this runtime."""
    lora_config = config_pb2.Config.DESCRIPTOR.fields_by_name["lora"].message_type
    assert lora_config is not None
    lora_prefs = localonly_pb2.LocalConfig.DESCRIPTOR.fields_by_name[
        "lora"
    ].message_type
    assert lora_prefs is not None
    remote_hardware = module_config_pb2.ModuleConfig.DESCRIPTOR.fields_by_name[
        "remote_hardware"
    ].message_type
    assert remote_hardware is not None

    scalar = lora_config.fields_by_name["hop_limit"]
    repeated_scalar = lora_prefs.fields_by_name["ignore_incoming"]
    repeated_message = remote_hardware.fields_by_name["available_pins"]

    assert _is_repeated_field(scalar) is False
    assert _is_repeated_field(repeated_scalar) is True
    assert _is_repeated_field(repeated_message) is True
