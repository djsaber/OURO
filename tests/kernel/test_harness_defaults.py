import pytest

from ouro.app.sessions.inputs import input_message
from ouro.kernel.session import QueuedInput


@pytest.mark.parametrize("source", ["plugin", "delegation"])
def test_framework_inputs_have_a_harness_role_and_keep_their_origin(source):
    item = QueuedInput({"text": "Continue", "semantic_tag": "progress"}, source=source)
    message = input_message(item)
    assert message.role == "harness"
    assert message.text == "Continue"
    assert message.input_id == item.input_id
    assert message.meta["session_input_source"] == source
    assert message.meta["semantic_tag"] == "progress"
