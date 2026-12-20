"""Mention rules of group rooms, pinned to orca's behavior.

Cases marked "orca:" are ported from tmp/orca/src/shared/bots/bot-group-mentions.test.ts; the rest
pin the flowchart in docs/02 section 2 (botGroupAudience, botGroupReplyMentions,
blankMarkdownCode in tmp/orca/src/main/bots/bot-group-mention-handoffs.ts).
"""

from __future__ import annotations

import pytest

from pepo.contracts.mentions import (
    GroupMentionError,
    NamedBot,
    Room,
    blank_markdown_code,
    bot_group_audience,
    bot_group_reply_mentions,
    format_file_reference,
    mention_segments,
)
from pepo.contracts.status import GroupReplyMode

BOTS = [NamedBot("bot-alice", "Alice"), NamedBot("bot-bob", "Bob")]
# orca's fixture: both members, reply mode "bot" answered by Bob
ROOM = Room(("bot-alice", "bot-bob"), GroupReplyMode.BOT, "bot-bob")


def reply(text: str, speaker: str = "bot-bob", room: Room = ROOM, bots=BOTS):
    return bot_group_reply_mentions(blank_markdown_code(text), room, bots, speaker)


# ---------------------------------------------------------------- orca: file references


@pytest.mark.parametrize(
    "text",
    [
        "Check `@/src/app.ts` and ask @Alice to run `pnpm test`",
        'Look at "@/etc/hosts" and ask @Alice to check "status"',
        "Look at \u201c@~/notes.md\u201d and ask @Alice to check \u201cstatus\u201d",
        "Open @/a.ts` and ask @Alice to run `pnpm test`",
    ],
)
def test_orca_still_addresses_the_member_named_between_file_references(text):
    assert bot_group_audience(text, ROOM, BOTS) == ["bot-alice"]


@pytest.mark.parametrize(
    "path", ["/a/@Alice", "/a b/@Alice", '/a "b"/@Alice', "/a \"b\" 'c'/@Alice", "C:\\a b\\@Alice"]
)
def test_orca_keeps_the_file_reference_from_addressing_anyone(path):
    text = f'{format_file_reference(path)} `x` "y"'
    assert bot_group_audience(text, ROOM, BOTS) == ["bot-bob"]


@pytest.mark.parametrize("path", ["/a/@Alice/x.png", '/a "b"/@Alice', "C:\\a b\\@Alice"])
def test_orca_keeps_the_file_reference_masked_after_a_stray_quote(path):
    text = f'the 5" screen {format_file_reference(path)} more'
    assert bot_group_audience(text, ROOM, BOTS) == ["bot-bob"]
    assert reply(text) == []


@pytest.mark.parametrize(
    "lead",
    [
        'The 27" monitor flickers. @Alice can you check',
        'Use 2" margins. @Alice compare @"/a b.pdf" and',
    ],
)
def test_orca_addresses_a_member_after_a_stray_quote_and_before_a_quoted_path(lead):
    text = f"{lead} {format_file_reference('/Users/me/Desktop/Screen Shot 1.png')}"
    assert bot_group_audience(text, ROOM, BOTS) == ["bot-alice"]
    assert reply(text) == [("bot-alice", text.index("@Alice"))]


def test_orca_hands_a_reply_off_to_a_member_named_after_a_quoted_path():
    text = 'Look at "@/etc/hosts" and ask @Alice to check "status"'
    assert reply(text) == [("bot-alice", text.index("@Alice"))]


# ---------------------------------------------------------------- audience (flowchart B-G)


def test_leading_mentions_pick_the_audience_in_order():
    assert bot_group_audience("@Bob, @Alice: look", ROOM, BOTS) == ["bot-bob", "bot-alice"]


def test_a_later_member_mention_also_addresses_it():
    assert bot_group_audience("please look, @Alice", ROOM, BOTS) == ["bot-alice"]


def test_mentions_are_case_insensitive_and_end_at_punctuation():
    assert bot_group_audience("@alice. thanks", ROOM, BOTS) == ["bot-alice"]
    assert bot_group_audience("@BOB? there", ROOM, BOTS) == ["bot-bob"]


def test_unknown_leading_name_is_refused():
    with pytest.raises(GroupMentionError) as e:
        bot_group_audience("@Carol fix it", ROOM, BOTS)
    assert e.value.code == "groupMentionUnavailable"
    # a non-member bot is unknown too
    with pytest.raises(GroupMentionError):
        bot_group_audience("@Alice @Dan go", Room(("bot-alice",)), [*BOTS, NamedBot("d", "Dan")])


def test_unknown_name_past_the_leading_list_stays_plain_text():
    room = Room(("bot-alice", "bot-bob"), GroupReplyMode.MENTIONS)
    assert bot_group_audience("thanks @Carol for the idea", room, BOTS) == []
    assert bot_group_audience("@Alice ask @Carol", room, BOTS) == ["bot-alice"]


def test_ambiguous_name_is_refused():
    bots = [NamedBot("a1", "Sage"), NamedBot("a2", "Sage")]
    with pytest.raises(GroupMentionError) as e:
        bot_group_audience("@Sage hi", Room(("a1", "a2")), bots)
    assert e.value.code == "groupMentionAmbiguous"


def test_longest_member_name_wins():
    bots = [NamedBot("s", "Sage"), NamedBot("sb", "Sage Bot")]
    room = Room(("s", "sb"))
    assert bot_group_audience("@Sage Bot run it", room, bots) == ["sb"]
    assert bot_group_audience("@Sage run it", room, bots) == ["s"]


def test_everyone_reaches_every_member():
    room = Room(("bot-alice", "bot-bob"), GroupReplyMode.MENTIONS)
    assert bot_group_audience("@everyone standup", room, BOTS) == ["bot-alice", "bot-bob"]


def test_an_email_address_is_not_a_mention():
    room = Room(("bot-alice", "bot-bob"), GroupReplyMode.MENTIONS)
    assert bot_group_audience("mail bob@Alice.dev", room, BOTS) == []


@pytest.mark.parametrize(
    ("mode", "default", "expected"),
    [
        (GroupReplyMode.ALL, None, ["bot-alice", "bot-bob"]),
        (GroupReplyMode.BOT, "bot-bob", ["bot-bob"]),
        (GroupReplyMode.MENTIONS, "bot-bob", []),
    ],
)
def test_without_a_mention_the_reply_mode_decides(mode, default, expected):
    room = Room(("bot-alice", "bot-bob"), mode, default)
    assert bot_group_audience("what is new?", room, BOTS) == expected


def test_reply_mode_bot_whose_default_left_is_refused():
    room = Room(("bot-alice",), GroupReplyMode.BOT, "bot-bob")
    with pytest.raises(GroupMentionError) as e:
        bot_group_audience("hello", room, BOTS)
    assert e.value.code == "groupReplierNotMember"


def test_code_and_quotes_in_a_post_never_address():
    room = Room(("bot-alice", "bot-bob"), GroupReplyMode.MENTIONS)
    assert bot_group_audience("run `@Alice` now", room, BOTS) == []
    assert bot_group_audience('he said "@Alice is slow"', room, BOTS) == []
    assert bot_group_audience("```\n@Bob\n```", room, BOTS) == []
    assert bot_group_audience("> @Bob wrote this\n", room, BOTS) == []


# ---------------------------------------------------------------- hand-off parsing (flowchart K)


def test_reply_hands_off_to_each_named_member_once_in_order():
    text = "Done. @Alice please review, then @Bob ships. @Alice again"
    assert reply(text, speaker="bot-carl", room=Room(("bot-alice", "bot-bob", "bot-carl"))) == [
        ("bot-alice", text.index("@Alice")),
        ("bot-bob", text.index("@Bob")),
    ]


def test_reply_never_hands_off_to_its_speaker():
    text = "@Bob note to self, @Alice go"
    assert reply(text, speaker="bot-bob") == [("bot-alice", text.index("@Alice"))]


def test_reply_ignores_fenced_and_indented_code():
    text = "Here:\n```sh\npepo ask @Alice\n```\n~~~\n@Alice\n~~~\n\n    @Alice in code\n\nok"
    assert reply(text) == []


def test_reply_ignores_inline_code_and_block_quotes():
    assert reply("Use `@Alice` as the handle") == []
    assert reply("Use ``code ` @Alice`` here") == []
    assert reply("> @Alice said so\n> earlier\n\nnoted") == []


def test_reply_ignores_quoted_strings_and_quoted_room_history():
    assert reply('The owner wrote "ask @Alice"') == []
    assert reply("\u201c@Alice\u201d was mentioned") == []
    history = '<quoted_room_history>\n[{"text":"@Alice hi"}]\n</quoted_room_history>'
    assert reply(history + "\nall good") == []


def test_reply_mention_ends_at_any_non_word_character():
    assert reply("@Alice's turn") == [("bot-alice", 0)]
    assert reply("@Alicex is not her") == []


def test_reply_everyone_and_unknown_names_reach_no_one():
    assert reply("@everyone and @Carol") == []


def test_reply_mention_outside_code_still_counts():
    text = "Ran `make test` fine.\n\n```\nlog @Bob\n```\n@Alice over to you"
    assert reply(text, speaker="bot-bob") == [("bot-alice", text.index("@Alice"))]


def test_blanking_keeps_offsets():
    text = "a `@Bob` b\n```\n@Bob\n```\n@Alice"
    out = blank_markdown_code(text)
    assert len(out) == len(text) and out.count("\n") == text.count("\n")
    assert out.index("@Alice") == text.index("@Alice") and "@Bob" not in out


def test_mention_segments_for_display():
    assert mention_segments("@scout and @reviewer: go", ["scout", "reviewer"]) == [
        ("@scout", True),
        (" and ", False),
        ("@reviewer", True),
        (": go", False),
    ]
