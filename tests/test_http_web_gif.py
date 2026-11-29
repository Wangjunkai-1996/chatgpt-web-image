"""Replay the ChatGPT frontend's GIF shape without accounts or upstream calls."""
import copy
import json
from pathlib import Path

import pytest

from cgimg.http_web_gif import gif_asset_ids, use_gif_results
from services.openai_backend_api import OpenAIBackendAPI
from services.protocol import conversation


def message(*, nested=False, scheme="file-service", role="tool", progress=100):
    asset = {"content_type": "image_asset_pointer", "asset_pointer": f"{scheme}://gif-original",
             "mime_type": "image/gif", "height": 100,
             "metadata": {"watermarked_asset_pointer": "file-service://watermark",
                          "generation": {"height": progress,
                                         "animation": {"rows": 2, "columns": 2, "frame_count": 4},
                                         "spritesheet": {"asset_pointer": "file-service://preview",
                                                         "mime_type": "image/png"},
                                         "gif_speed_variants": {"0.5": "file-service://slow"}}}}
    part = {"content_type": "image_asset_pointer", "image_asset_pointer": asset} if nested else asset
    return {"author": {"role": role}, "create_time": 1,
            "content": {"content_type": "multimodal_text", "parts": [part]},
            "metadata": {"async_task_type": "image_gen"}}


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("scheme,expected", [("file-service", (["gif-original"], [])),
                                            ("sediment", ([], ["gif-original"]))])
def test_only_original_gif_pointer_is_selected(nested, scheme, expected):
    item = message(nested=nested, scheme=scheme)
    before = copy.deepcopy(item)
    assert gif_asset_ids(item) == expected
    assert item == before


def test_outer_pointer_wins_for_nested_asset():
    item = message(nested=True)
    item["content"]["parts"][0]["asset_pointer"] = "sediment://outer-original"
    assert gif_asset_ids(item) == ([], ["outer-original"])


@pytest.mark.parametrize("role", ["user", "system", "developer"])
def test_uploaded_or_non_output_images_are_excluded(role):
    assert gif_asset_ids(message(role=role)) == ([], [])


def test_assistant_gif_output_is_supported():
    assert gif_asset_ids(message(role="assistant")) == (["gif-original"], [])


def test_unfinished_status_is_not_accepted_even_at_full_height():
    item = message()
    item["status"] = "in_progress"
    assert gif_asset_ids(item) == ([], [])
    item["status"] = "finished_successfully"
    assert gif_asset_ids(item) == (["gif-original"], [])


def test_static_preview_and_unsupported_pointer_are_excluded():
    item = message()
    asset = item["content"]["parts"][0]
    asset["mime_type"] = "image/png"
    assert gif_asset_ids(item) == ([], [])
    asset["mime_type"] = "image/gif"
    asset["asset_pointer"] = "https://unverified.invalid/image.gif"
    assert gif_asset_ids(item) == ([], [])


def test_incomplete_generation_is_excluded_until_frontend_marks_complete():
    item = message(progress=48)
    asset = item["content"]["parts"][0]
    assert gif_asset_ids(item) == ([], [])
    del asset["metadata"]["generation"]["height"]
    item["metadata"]["image_gen_paragen_metadata"] = {}
    assert gif_asset_ids(item) == ([], [])
    asset["metadata"]["generation"]["height"] = 100
    assert gif_asset_ids(item) == (["gif-original"], [])


@pytest.mark.parametrize("value", [None, [], {}, {"author": "tool"}, {"content": []}])
def test_invalid_shape_has_no_assets(value):
    assert gif_asset_ids(value) == ([], [])


@pytest.mark.parametrize("nested_event", [False, True])
def test_sse_keeps_conversation_metadata_and_only_complete_gif(nested_event):
    event = {"message": message(), "conversation_id": "conversation-test"}
    if nested_event:
        event = {"v": event}
    state = conversation.ConversationState()
    with use_gif_results():
        conversation.update_conversation_state(state, json.dumps(event), event)
        assert state.conversation_id == "conversation-test"
        assert state.file_ids == ["gif-original"]
        patch = {"o": "patch", "v": [{"p": "/message/content/parts/0/asset_pointer",
                                         "v": "file-service://untyped-preview"}]}
        conversation.update_conversation_state(state, json.dumps(patch), patch)
        assert state.file_ids == ["gif-original"]
        metadata = {"type": "server_ste_metadata", "metadata": {"tool_invoked": True,
                                                                   "turn_use_case": "image gen"}}
        conversation.update_conversation_state(state, json.dumps(metadata), metadata)
        assert state.tool_invoked is True
        assert state.turn_use_case == "image gen"


def test_poll_recovers_final_gif_after_untyped_sse_patch():
    state = conversation.ConversationState()
    patch = {"o": "patch", "v": [{"v": "file-service://preview"}]}
    backend = OpenAIBackendAPI.__new__(OpenAIBackendAPI)
    data = {"mapping": {"user": {"message": message(role="user")},
                        "partial": {"message": message(progress=48)},
                        "final": {"message": message(nested=True, scheme="sediment")}}}
    with use_gif_results():
        conversation.update_conversation_state(state, json.dumps(patch), patch)
        assert state.file_ids == []
        records = backend._extract_image_tool_records(data)
    assert records == [{"message_id": "final", "create_time": 1,
                        "file_ids": [], "sediment_ids": ["gif-original"]}]


def test_messages_response_accepts_random_tool_name_and_excludes_sprite():
    item = message(scheme="sediment")
    item.update(id="message-id", status="finished_successfully")
    item["author"]["name"] = "t2uay3k.sj1i4kz"
    item["metadata"] = {}
    backend = OpenAIBackendAPI.__new__(OpenAIBackendAPI)
    with use_gif_results():
        records = backend._extract_image_tool_records({"messages": [item]})
    assert records == [{"message_id": "message-id", "create_time": 1,
                        "file_ids": [], "sediment_ids": ["gif-original"]}]


@pytest.mark.parametrize("tool_name", ["t2uay3k.sj1i4kz", "random-new-tool.alias"])
def test_real_web_gif_result_selects_original_for_sse_and_poll(tool_name):
    item = json.loads((Path(__file__).parent / "fixtures/web_gif_result.json").read_text())
    item["author"]["name"] = tool_name
    expected = ["file_00000000000000000000000000000000"]
    state = conversation.ConversationState()
    event = {"message": item}
    backend = OpenAIBackendAPI.__new__(OpenAIBackendAPI)
    with use_gif_results():
        conversation.update_conversation_state(state, json.dumps(event), event)
        mapping = backend._extract_image_tool_records({"mapping": {"0": {"message": item}}})
        messages = backend._extract_image_tool_records({"messages": [item]})
    assert state.file_ids == []
    assert state.sediment_ids == expected
    assert mapping == messages
    assert messages[0]["sediment_ids"] == expected


def test_incomplete_gif_with_text_keeps_polling_context_without_ste_metadata():
    state = conversation.ConversationState(text="Working on your animation")
    event = {"message": message(progress=48)}
    with use_gif_results():
        conversation.update_conversation_state(state, json.dumps(event), event)
    assert state.file_ids == []
    assert state.sediment_ids == []
    assert state.turn_use_case == "image gen"


def test_hooks_restore_after_failure_and_leave_static_requests_unchanged():
    update = conversation.update_conversation_state
    extract = OpenAIBackendAPI._extract_image_tool_records
    item = message()
    item["content"]["parts"][0]["mime_type"] = "image/png"
    event = {"message": item}
    with pytest.raises(RuntimeError, match="fixture error"):
        with use_gif_results():
            state = conversation.ConversationState()
            conversation.update_conversation_state(state, json.dumps(event), event)
            assert state.file_ids == []
            raise RuntimeError("fixture error")
    assert conversation.update_conversation_state is update
    assert OpenAIBackendAPI._extract_image_tool_records is extract
    state = conversation.ConversationState()
    conversation.update_conversation_state(state, json.dumps(event), event)
    assert "gif-original" in state.file_ids
