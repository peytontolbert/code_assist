from __future__ import annotations

import pytest

from code_assist.agents.openai_compat_common import extract_chat_completions_content, extract_first_json_object


def test_extract_first_json_object_parses_embedded_json() -> None:
    s = "some preface\n\n{ \"a\": 1, \"b\": {\"c\": 2} }\n\ntrailing text"
    obj = extract_first_json_object(s)
    assert obj["a"] == 1
    assert obj["b"]["c"] == 2


def test_extract_first_json_object_rejects_non_object() -> None:
    with pytest.raises(ValueError):
        extract_first_json_object(" [1,2,3] ")


def test_extract_chat_completions_content_handles_error_payload() -> None:
    resp = {"error": {"message": "bad key", "type": "invalid_request_error", "code": "invalid_api_key"}}
    with pytest.raises(RuntimeError) as e:
        extract_chat_completions_content(resp)
    assert "bad key" in str(e.value)
    assert "invalid_api_key" in str(e.value)


def test_extract_chat_completions_content_reads_message_content() -> None:
    resp = {"choices": [{"message": {"content": "{\"ok\": true}"}}]}
    assert extract_chat_completions_content(resp) == "{\"ok\": true}"


def test_extract_chat_completions_content_rejects_missing_choices() -> None:
    with pytest.raises(ValueError):
        extract_chat_completions_content({})


