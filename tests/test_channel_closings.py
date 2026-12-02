from anti_repeat import analyze_repetition, build_pattern_scopes


EARLIER = "Dinner is on the table. Try not to waste it on another idle whim."
DRAFT = "The kite actually flies! Don't waste it on another IDLE WHIM…"


def test_new_opening_and_topic_do_not_hide_a_repeated_channel_closing():
    scopes = build_pattern_scopes("scaramouche", channel_messages=["What now?", EARLIER])
    result = analyze_repetition(DRAFT, [EARLIER], pattern_scopes=scopes)
    assert result.repetitive and result.rejected_for_text_similarity


def test_closing_guard_only_considers_last_six_replies_in_this_channel():
    scopes = build_pattern_scopes(
        "scaramouche", channel_messages=["Something else."] * 6 + [EARLIER],
        user_messages=[EARLIER], global_messages=[EARLIER],
    )
    assert not analyze_repetition(DRAFT, [EARLIER], pattern_scopes=scopes).repetitive


def test_common_short_ending_and_reused_words_in_middle_are_allowed():
    scopes = build_pattern_scopes("scaramouche", channel_messages=[EARLIER])
    for draft in [
        "Seems like a strange whim.",
        "I'd call that another idle whim, except your kite actually flies.",
    ]:
        assert not analyze_repetition(draft, [EARLIER], pattern_scopes=scopes).repetitive


def test_factual_and_serious_replies_may_reuse_a_closing():
    scopes = build_pattern_scopes("scaramouche", channel_messages=[EARLIER])
    for mode in ({"factual_mode": True}, {"serious_mode": True}):
        assert not analyze_repetition(DRAFT, [EARLIER], pattern_scopes=scopes, **mode).repetitive
