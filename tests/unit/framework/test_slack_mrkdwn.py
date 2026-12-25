import pytest

from agentflow_core.slack.mrkdwn import (
    SlackBroadMentionBlockedError,
    SlackMention,
    apply_slack_broad_mention_policy,
    escape_slack_broad_mentions,
    parse_slack_mrkdwn_mentions,
    render_slack_mention,
)


def test_parse_slack_mrkdwn_mentions_extracts_supported_tags() -> None:
    mentions = parse_slack_mrkdwn_mentions(
        "Hi <@U123|Dana> in <#C123|proj-team> via <!subteam^S123|@sre>. Link: <https://example.com|x>"
    )

    assert mentions == [
        SlackMention(kind="user", id="U123", label="Dana", raw="<@U123|Dana>", start=3, end=15),
        SlackMention(kind="channel", id="C123", label="proj-team", raw="<#C123|proj-team>", start=19, end=36),
        SlackMention(kind="usergroup", id="S123", label="@sre", raw="<!subteam^S123|@sre>", start=41, end=61),
    ]


def test_render_slack_mentions_for_supported_kinds() -> None:
    assert render_slack_mention(SlackMention(kind="user", id="U123")) == "<@U123>"
    assert render_slack_mention(SlackMention(kind="channel", id="C123", label="general")) == "<#C123|general>"
    assert render_slack_mention({"kind": "usergroup", "id": "S123", "label": "@sre"}) == "<!subteam^S123|@sre>"
    assert render_slack_mention(SlackMention(kind="special", id="date", label="tomorrow")) == "<!date|tomorrow>"


def test_broad_slack_mentions_are_blocked_by_default() -> None:
    with pytest.raises(SlackBroadMentionBlockedError, match="<!here>"):
        parse_slack_mrkdwn_mentions("Please check <!here>")

    with pytest.raises(SlackBroadMentionBlockedError, match="<!channel>"):
        render_slack_mention(SlackMention(kind="special", id="channel"))


def test_broad_slack_mentions_can_be_parsed_and_rendered_when_explicitly_allowed() -> None:
    mentions = parse_slack_mrkdwn_mentions("<!here> <!channel> <!everyone>", allow_broad_mentions=True)

    assert [mention.id for mention in mentions] == ["here", "channel", "everyone"]
    assert (
        render_slack_mention(
            SlackMention(kind="special", id="everyone"),
            allow_broad_mentions=True,
        )
        == "<!everyone>"
    )


def test_escape_slack_broad_mentions_preserves_normal_mrkdwn() -> None:
    text = "Ping <!here> and <!channel|all> but keep <@U123> and <https://example.com|link>"

    assert escape_slack_broad_mentions(text) == (
        "Ping &lt;!here&gt; and &lt;!channel|all&gt; but keep <@U123> and <https://example.com|link>"
    )
    assert apply_slack_broad_mention_policy(text, policy="allow") == text
