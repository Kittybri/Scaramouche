import pytest

from response_context import RawRelationshipState, derive_response_state


def length_hint(message, *, is_dm=False, serious=False, normal_chat=True):
    # This depth and roll would give even a three-word joke a long, dramatic reply.
    return derive_response_state(
        bot_name="Scaramouche", message=message, display_name="Kit",
        is_dm=is_dm, serious=serious, normal_chat=normal_chat, user={"rp_depth": "high"},
        raw=RawRelationshipState(), history=[], prior_last_active=None, random_value=.99,
    ).response_length_hint


def test_group_banter_overrides_long_roleplay_roll():
    hint = length_hint("eating yo mom")
    assert "One or two short sentences" in hint
    assert "dramatic" not in hint


def test_group_question_and_requested_story_can_get_more_detail():
    assert "genuine question that needs more detail" in length_hint("Why did you leave Inazuma?")
    assert "requests a story" in length_hint("Tell us a story about Inazuma.")


@pytest.mark.parametrize("options", [{"is_dm": True}, {"normal_chat": False}])
def test_private_chat_and_specialized_replies_keep_roleplay_depth(options):
    assert length_hint("hello", **options) == "Longer, dramatic."


def test_serious_reply_keeps_room_to_help():
    assert "do not force brevity" in length_hint("I feel unsafe", serious=True)
