"""Use synthetic replies only. Text hints must never become authoritative policy signals."""
import pytest

from cgimg.http_turn_evidence import TURN_VALUES, turn_evidence, valid_notice_fingerprint


@pytest.mark.parametrize(("text", "hint"), [
    ("图片可能不符合内容政策，请重试。", "policy"),
    ("You have reached the image generation limit.", "quota"),
    ("Too many requests, try again later.", "rate_limit"),
    ("服务器繁忙", "busy"),
    ("Connection timed out.", "timeout"),
    ("private-user@example.test", "unknown"),
])
def test_notice_yields_a_hint_and_a_fingerprint_only(text, hint):
    evidence = turn_evidence({"content": {"content_type": "multimodal_text", "parts": [text]}}, {})
    assert valid_notice_fingerprint(evidence.pop("notice_fingerprint"))
    assert evidence == {"notice_hint": hint}
    assert hint in TURN_VALUES["notice_hint"]


def test_structured_evidence_uses_only_known_symbols_and_falls_back_to_error_message():
    reply = {"error": {"code": "private-unknown-code", "type": ["private"]},
             "metadata": {"error": {"code": "quota_exhausted", "type": "rate_limit_error",
                                    "message": "Quota exhausted for private-user"}}}
    evidence = turn_evidence(reply, {})
    assert valid_notice_fingerprint(evidence.pop("notice_fingerprint"))
    assert evidence == {"turn_code": "quota_exhausted", "turn_type": "rate_limit_error", "notice_hint": "quota"}
    del reply["metadata"]
    assert turn_evidence(reply, {}) == {"turn_code": "other", "turn_type": "other", "notice_hint": "empty"}
    assert turn_evidence({"metadata": {"error_code": "server_error", "error_type": {}}}, {}) == {
        "turn_code": "server_error", "turn_type": "other", "notice_hint": "empty"}
    evidence = turn_evidence({"error": "Server busy, private details"}, {})
    assert valid_notice_fingerprint(evidence.pop("notice_fingerprint"))
    assert evidence == {"turn_code": "other", "notice_hint": "busy"}


def test_echo_and_tool_inputs_have_no_fingerprint():
    user = {"content": {"parts": ["Write the words ", "Content policy"]}}
    assert turn_evidence({"content": "content   POLICY"}, user) == {"notice_hint": "echo"}
    assert turn_evidence({"content": "You said: Write the words Content policy."}, user) == {"notice_hint": "echo"}
    assert turn_evidence({"content": "private text", "recipient": "image_gen.text2im"}, user) == {"notice_hint": "empty"}


def test_signature_ignores_variable_numbers_and_literal_words():
    first = turn_evidence({"content": "Busy now, wait 2 minutes. Adam"}, {})
    second = turn_evidence({"content": "BUSY now, wait 100 minutes. Vera"}, {})
    assert first == second
    assert first != turn_evidence({"content": "Busy now."}, {})
    for malformed in (None, {}, "0123456789abcdef0", "0123456789abcdef\n", "z" * 16):
        assert not valid_notice_fingerprint(malformed)
