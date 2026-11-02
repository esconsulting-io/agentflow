"""
Unit tests for artifact XML parsing.
"""

import json
from xml.sax.saxutils import escape

import pytest

from framework.streaming.artifact_parsers import parse_artifact_xml

pytestmark = [pytest.mark.mock_only, pytest.mark.unit]


@pytest.mark.timeout(2, func_only=True)
@pytest.mark.parametrize(
    "case",
    [
        "repeated",
        "distinct",
        "late-field",
        "after-complete",
        "cdata",
        "email-cdata",
        "attributes",
        "outer-attributes",
        "attribute-name",
    ],
)
def test_partial_xml_framing_handles_bounded_malformed_input_without_suffix_rescans(case: str) -> None:
    expected = {}
    artifact_type = "html_canvas"
    if case == "email-cdata":
        artifact_type = "draft_email"
        body = "<![CDATA[" * 32_000
        payload = "<draft_email>" + body
        expected = {"body": body}
    elif case == "after-complete":
        artifact_type = "draft_email"
        payload = "<draft_email><body>Hello agreed</body>" + "<body>" * 64_000
        expected = {"body": "Hello agreed"}
    elif case == "attribute-name":
        artifact_type = "draft_email"
        payload = "<draft_email " + "x" * 380_000 + ">Hello</draft_email>"
        expected = {"body": "Hello"}
    elif case == "outer-attributes":
        artifact_type = "draft_email"
        payload = '<draft_email subject="' * 16_000
    elif case == "attributes":
        payload = "<html_canvas>" + '<body data="' * 32_000
    elif case == "cdata":
        payload = "<html_canvas><body>" + "<![CDATA[" * 32_000
    else:
        fields = "".join(f"<field{index}>" for index in range(32_000)) if case == "distinct" else "<body>" * 64_000
        tail = "<title>Finished &amp; ready</title>" if case == "late-field" else ""
        if tail:
            expected = {"title": "Finished & ready"}
        payload = "<html_canvas>" + fields + tail + "</html_canvas>"
    # Each adversarial fragment fits below the HTML document's 512 KiB cap.
    assert len(payload.encode()) < 512 * 1024
    assert parse_artifact_xml(artifact_type, payload, partial=True) == expected


def test_parse_slack_history_json_with_angle_brackets_in_message_text() -> None:
    """Slack history JSON payloads should parse even when text includes '<...>'."""
    xml_content = (
        '<slack_channel_history id="art_123">'
        '{"conversation_id":"D010NNCG8TD","messages":['
        '{"ts":"1772209677.883789","thread_ts":null,"text":"<https://www.ambient.us/>",'
        '"user":"U01127N1XUP","subtype":null,"bot_id":null,'
        '"parent_user_id":"U0999999999","reply_count":2,"latest_reply":"1772209777.000001",'
        '"files":[{"id":"F123","title":"request.png"}],'
        '"attachments":[{"title":"Attachment title"}],'
        '"blocks":[{"type":"section","text":{"type":"mrkdwn","text":"Block text"}}]}],'
        '"has_more":false,"next_cursor":null}'
        "</slack_channel_history>"
    )

    parsed = parse_artifact_xml("slack_channel_history", xml_content)

    assert parsed["conversation_id"] == "D010NNCG8TD"
    assert isinstance(parsed["messages"], list)
    assert len(parsed["messages"]) == 1
    assert parsed["messages"][0]["text"] == "<https://www.ambient.us/>"
    assert parsed["messages"][0]["parent_user_id"] == "U0999999999"
    assert parsed["messages"][0]["reply_count"] == 2
    assert parsed["messages"][0]["latest_reply"] == "1772209777.000001"
    assert parsed["messages"][0]["files"][0]["id"] == "F123"
    assert parsed["messages"][0]["attachments"][0]["title"] == "Attachment title"
    assert parsed["messages"][0]["blocks"][0]["type"] == "section"
    assert parsed["has_more"] is False
    assert parsed["next_cursor"] is None


def test_parse_xml_field_based_artifact_remains_supported() -> None:
    """Field-based XML artifacts should still parse through the XML path."""
    xml_content = (
        "<draft_email><to>alex@example.com</to><subject>Test &amp; subject</subject>"
        "<body>Hello world</body></draft_email>"
    )

    parsed = parse_artifact_xml("draft_email", xml_content)

    assert parsed["to"] == "alex@example.com"
    assert parsed["subject"] == "Test & subject"
    assert parsed["body"] == "Hello world"


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize(
    "wire_body,body",
    [
        (
            "Hello &lt;review&gt; &amp; &quot;quoted&quot; &apos;ok&apos; &#38; &#x1F680;",
            "Hello <review> & \"quoted\" 'ok' & 🚀",
        ),
        ("Literal &amp;lt;review&amp;gt; &amp;#38; &#38;lt;", "Literal &lt;review&gt; &#38; &lt;"),
        ('Hello <review> & "quoted"', 'Hello <review> & "quoted"'),
        ('<p title="R&amp;D">A &lt;b&gt; &amp; B</p>', '<p title="R&amp;D">A &lt;b&gt; &amp; B</p>'),
        ("<![CDATA[<p>A &amp; B </body></draft_email></p>]]>", "<p>A &amp; B </body></draft_email></p>"),
        ("Plan &amp; <![CDATA[<review> &amp; literal]]> &#x1F680;", "Plan & <review> &amp; literal 🚀"),
    ],
    ids=["xml-references", "one-layer-only", "plain-text", "raw-html", "cdata-end-tag", "mixed-cdata"],
)
def test_email_xml_fields_decode_transport_text_without_rewriting_literal_content(
    partial: bool, wire_body: str, body: str
) -> None:
    parsed = parse_artifact_xml(
        "draft_email",
        "<draft_email><subject>Numbers 42 & 7</subject><body>" + wire_body + "</body></draft_email>",
        partial=partial,
    )

    assert parsed == {"subject": "Numbers 42 & 7", "body": body}


@pytest.mark.parametrize("partial", [False, True])
def test_xml_text_fields_never_expand_declared_entities_or_invalid_character_references(partial: bool) -> None:
    body = "&internal; &external; &nbsp; &#0; &#xD800; &#1114112; &#" + "9" * 5000 + ";"
    parsed = parse_artifact_xml(
        "draft_email",
        '<!DOCTYPE draft_email [<!ENTITY internal "expanded">'
        '<!ENTITY external SYSTEM "file:///must-not-read">]>'
        "<draft_email><subject>Unchanged</subject><body>" + body + "</body></draft_email>",
        partial=partial,
    )

    assert parsed == {"subject": "Unchanged", "body": body}


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize(
    "body", ['<p title="R&amp;D">&lt;review&gt;</p>', "<body data='", "<![CDATA[unclosed", "<!--unfinished"]
)
def test_email_json_values_bypass_xml_reference_decoding(partial: bool, body: str) -> None:
    payload = {"subject": "Literal &amp; text", "body": body}
    parsed = parse_artifact_xml(
        "draft_email", "<draft_email>" + json.dumps(payload) + "</draft_email>", partial=partial
    )

    assert parsed == payload


@pytest.mark.parametrize("quote", ['"', "'"])
def test_email_opening_attributes_and_plain_body_decode_one_xml_layer(quote: str) -> None:
    wire = (
        f"<draft_email subject={quote}Plan > next &amp; &amp;lt;review&amp;gt;{quote}>"
        "Hello &lt;review&gt; &amp; &amp;amp;</draft_email>"
    )

    assert parse_artifact_xml("draft_email", wire) == {
        "subject": "Plan > next & &lt;review&gt;",
        "body": "Hello <review> & &amp;",
    }


@pytest.mark.parametrize("kind", ["declaration", "comment"])
def test_xml_literal_metadata_does_not_manufacture_artifact_fields(kind: str) -> None:
    prefix = (
        '<!DOCTYPE draft_email [<!ENTITY ignored "<draft_email><subject>Fake</subject></draft_email>">]>'
        if kind == "declaration"
        else ""
    )
    wire = (
        prefix + "<draft_email><subject>Actual &amp; clean</subject>"
        "<!-- <subject>Commented fake</subject> -->"
        "<body>Hello</body></draft_email>"
    )

    assert parse_artifact_xml("draft_email", wire) == {"subject": "Actual & clean", "body": "Hello"}


@pytest.mark.parametrize("transport", ["raw", "escaped", "cdata"])
@pytest.mark.parametrize("script", [False, True])
def test_xml_html_transport_preserves_validation_boundary(transport: str, script: bool) -> None:
    from framework.artifacts.html_safety import HtmlValidationError, validate_html_canvas_document

    html = (
        '<section title="Literal </html> > R&amp;D">A &lt;B&gt;'
        + ("<script>bad()</script>" if script else "")
        + "</section>"
    )
    wire = escape(html) if transport == "escaped" else f"<![CDATA[{html}]]>" if transport == "cdata" else html

    parsed = parse_artifact_xml("html_canvas", "<html_canvas><html>" + wire + "</html></html_canvas>")

    assert parsed == {"html": html}
    if script:
        with pytest.raises(HtmlValidationError, match="Unsupported HTML tag <script>"):
            validate_html_canvas_document(parsed["html"])
    else:
        validated = validate_html_canvas_document(parsed["html"])
        assert validated.frame_count == 0
        assert validated.duration_seconds is None


def test_parse_declared_content_attributes_preserves_only_the_artifact_contract(monkeypatch) -> None:
    from framework.artifacts.defaults import ArtifactDefault

    monkeypatch.setattr(
        "framework.streaming.artifact_parsers.get_artifact_default",
        lambda artifact_type: (
            ArtifactDefault(
                name=artifact_type,
                description="test",
                body="",
                label=artifact_type,
                icon="article",
                content_attributes=frozenset({"start_date", "end_date", "view"}),
            )
            if artifact_type == "report"
            else None
        ),
    )
    xml_content = (
        '<report start_date="2026-05-18" end_date="2026-05-24" view="week" ref="cr_result">'
        '{"rows":[],"_cache_id":"cr_result"}'
        "</report>"
    )

    parsed = parse_artifact_xml("report", xml_content)

    assert parsed["rows"] == []
    assert parsed["_cache_id"] == "cr_result"
    assert parsed["start_date"] == "2026-05-18"
    assert parsed["end_date"] == "2026-05-24"
    assert parsed["view"] == "week"
    assert "ref" not in parsed


@pytest.mark.parametrize("transport", ["raw", "escaped", "cdata"])
def test_parse_xml_fields_with_attributes_preserves_raw_nested_text(transport: str) -> None:
    """Field extraction should support attributed tags and preserve nested XML-like text."""
    body = '    print("Café, Québec — 東京")  \n\nSummary with <cite>Source A</cite> and <mention>@team</mention>\n'
    wire = escape(body) if transport == "escaped" else f"<![CDATA[{body}]]>" if transport == "cdata" else body
    xml_content = (
        '<report id="art_report_123">'
        '<title lang="en">Weekly Update</title>'
        f'<content format="markdown">{wire}</content>'
        "</report>"
    )

    parsed = parse_artifact_xml("report", xml_content)

    assert parsed["title"] == "Weekly Update"
    assert parsed["content"] == body
    assert parse_artifact_xml("report", xml_content, partial=True) == parsed


def test_parse_xml_fields_keeps_numeric_and_boolean_like_values_as_strings() -> None:
    """Text field parser must not coerce scalar-looking strings to JSON types."""
    xml_content = (
        "<draft_slack_message>"
        "<thread_ts>1772209677.883789</thread_ts>"
        "<scheduled_at>2026-03-07T14:30:00-05:00</scheduled_at>"
        "<send_now>true</send_now>"
        "<cursor>null</cursor>"
        "</draft_slack_message>"
    )

    parsed = parse_artifact_xml("draft_slack_message", xml_content)

    assert parsed["thread_ts"] == "1772209677.883789"
    assert parsed["scheduled_at"] == "2026-03-07T14:30:00-05:00"
    assert parsed["send_now"] == "true"
    assert parsed["cursor"] == "null"


def test_parse_magazine_preserves_inner_html_document() -> None:
    xml_content = (
        "<magazine>"
        "<!DOCTYPE html><html><head><title>Renewal Room</title></head>"
        "<body><main><h1>Do not split me into XML fields</h1></main></body></html>"
        "</magazine>"
    )

    parsed = parse_artifact_xml("magazine", xml_content)

    assert parsed["title"] == "Renewal Room"
    assert parsed["html"].startswith("<!DOCTYPE html>")
    assert "<h1>Do not split me into XML fields</h1>" in parsed["html"]
    assert "raw_xml" not in parsed


def test_parse_magazine_uses_first_closing_tag() -> None:
    xml_content = (
        "<magazine>"
        "<!DOCTYPE html><html><head><title>Closing Tag Example</title></head>"
        "<body><main><p>Literal close follows: </magazine>"
        "<p>outside the artifact</p></main></body></html>"
        "</magazine>"
    )

    parsed = parse_artifact_xml("magazine", xml_content)

    assert parsed["title"] == "Closing Tag Example"
    assert "Literal close follows:" in parsed["html"]
    assert "outside the artifact" not in parsed["html"]


@pytest.mark.parametrize(
    "artifact_type,xml_content",
    [
        (
            "draft_email",
            "<draft_email><to>alex@example.com</to><subject>Test subject</subject>"
            "<body>Hello world</body></draft_email>",
        ),
        (
            "draft_slack_message",
            "<draft_slack_message><thread_ts>1772209677.883789</thread_ts>"
            "<priority>1</priority><send_now>true</send_now></draft_slack_message>",
        ),
        (
            "report",
            '<report id="art_report_123"><title lang="en">Weekly Update</title>'
            '<content format="markdown">Has <cite>Source A</cite> inline</content></report>',
        ),
        (
            "draft_plan",
            '<draft_plan>{"steps": [{"content": "Step one"}, {"content": "Step two"}], '
            '"priority": 1, "status": "draft"}</draft_plan>',
        ),
    ],
)
def test_partial_parser_matches_final_parser_at_complete_boundary(artifact_type: str, xml_content: str) -> None:
    """At a complete tag boundary the partial path must yield the SAME field
    shapes as the final path — same int-vs-string, last-wins, and inline-markup
    rules — so a field never changes shape when the artifact settles."""
    final = parse_artifact_xml(artifact_type, xml_content)
    partial = parse_artifact_xml(artifact_type, xml_content, partial=True)

    assert partial == final


def test_partial_parser_keeps_xml_fields_as_raw_strings_with_inline_markup() -> None:
    """Mid-stream XML fields must not coerce ``1`` to int, drop inline tags, or
    list-merge duplicate keys — the divergences that caused render flicker."""
    xml_content = (
        "<report><priority>1</priority><note>See <cite>Source A</cite></note>"
        "<status>draft</status><status>final</status>"
    )

    partial = parse_artifact_xml("report", xml_content, partial=True)

    # Numeric-looking field stays a string (not coerced to int 1).
    assert partial["priority"] == "1"
    # Inline markup survives instead of being stripped to plain text.
    assert partial["note"] == "See <cite>Source A</cite>"
    # Duplicate keys are last-wins, not merged into a list.
    assert partial["status"] == "final"


def test_partial_parser_tolerates_truncated_json_object() -> None:
    """An unterminated JSON body shapes to its largest complete prefix without
    raising, and that prefix matches what the completed object would contain."""
    truncated = '<draft_plan>{"status": "draft", "steps": [{"content": "Step one"}], "title": "Quart'

    partial = parse_artifact_xml("draft_plan", truncated, partial=True)

    assert partial["status"] == "draft"
    assert partial["steps"] == [{"content": "Step one"}]


def test_partial_magazine_yields_empty_until_complete() -> None:
    """A magazine is one complete HTML document — a mid-stream fragment has
    nothing renderable to settle, so the partial parse yields ``{}`` while the
    completed parse returns the full document."""
    complete = "<magazine><!DOCTYPE html><html><body><h1>Issue</h1></body></html></magazine>"
    partial_fragment = "<magazine><!DOCTYPE html><html><body><h1>Iss"

    assert parse_artifact_xml("magazine", partial_fragment, partial=True) == {}
    # The same in-flight fragment, once complete, parses to the full document.
    assert parse_artifact_xml("magazine", complete, partial=True) == {}
    assert parse_artifact_xml("magazine", complete)["html"].startswith("<!DOCTYPE html>")


def test_parse_draft_email_promotes_opening_tag_attrs_and_plain_text_body() -> None:
    xml_content = (
        '<draft_email to="john.carter@example.com" subject="Q2 review meeting next week">'
        "Hi John,\n\nLooking forward to our Q2 review next week.\n\nBest,\nAlex"
        "</draft_email>"
    )

    parsed = parse_artifact_xml("draft_email", xml_content)

    assert parsed["to"] == "john.carter@example.com"
    assert parsed["subject"] == "Q2 review meeting next week"
    assert "Hi John" in parsed["body"]
    assert "#text" not in parsed


def test_coalesce_draft_email_content_allows_blank_recipient() -> None:
    from framework.artifacts.authored_content import coalesce_draft_email_content
    from framework.artifacts.specs import normalize_artifact_content

    content = coalesce_draft_email_content(
        {
            "subject": "Tesla update for the team",
            "body": "Hi team,\n\nRecord Q2 deliveries.\n",
        }
    )
    normalized = normalize_artifact_content("draft_email", content)
    assert normalized["to"] == ""
    assert normalized["subject"] == "Tesla update for the team"


def test_parse_draft_email_keeps_cite_inside_body_and_longest_body() -> None:
    xml_content = (
        "<draft_email>"
        "<to>rebecca.martinez@adams-group.example</to>"
        "<subject>Re: Urgent: Please send the SSO configuration guide today</subject>"
        "<body>Hi Rebecca,\n\nConfirmed — I will send the latest SSO guide this afternoon.\n\nBest,\nAlex</body>"
        "<body>- Latest email context: Rebecca asked us to confirm. "
        '<cite type="email" id="em-adams-ops-001" subject="Urgent" from="rebecca.martinez@adams-group.example">'
        "</cite>\n- I left CC blank.</body>"
        "</draft_email>"
    )

    parsed = parse_artifact_xml("draft_email", xml_content)

    assert "parse_error" not in parsed
    assert "cite" not in parsed
    assert parsed["to"] == "rebecca.martinez@adams-group.example"
    assert "Hi Rebecca" in parsed["body"]
    assert "Confirmed" in parsed["body"]
    assert parsed["body"].count("Latest email context") == 0


def test_parse_draft_email_plain_text_body_without_child_fields() -> None:
    xml_content = "<draft_email>Hi John,\n\nThanks for your time.\n\nBest,\nAlex</draft_email>"

    parsed = parse_artifact_xml("draft_email", xml_content)

    assert parsed["body"] == "Hi John,\n\nThanks for your time.\n\nBest,\nAlex"


def test_partial_draft_email_plain_text_body_includes_opening_tag_attrs() -> None:
    xml_content = '<draft_email to="john.carter@example.com" subject="Q2 review">Hi John,\n\nPartial body'

    parsed = parse_artifact_xml("draft_email", xml_content, partial=True)

    assert parsed["to"] == "john.carter@example.com"
    assert parsed["subject"] == "Q2 review"
    assert parsed["body"] == "Hi John,\n\nPartial body"


def test_malformed_xml_raising_expat_error_is_caught_not_propagated() -> None:
    """Regression: a payload xmltodict can't tokenize must not crash the stream.

    ``xml.parsers.expat.ExpatError`` is not an ``OSError``/``ValueError``
    subclass, so before the except tuple included it this raised straight out
    of ``parse_artifact_xml`` and aborted the streaming response. The xmltodict
    fast/mid paths are skipped here (no JSON, no balanced ``<key>...</key>``
    pairs) so parsing reaches ``xmltodict.parse`` and the expat tokenizer.
    """
    xml_content = "<report><title>Broken & <unclosed></report>"

    parsed = parse_artifact_xml("report", xml_content)

    assert parsed["raw_xml"] == xml_content
    assert "parse_error" in parsed
    assert parsed["parse_error"]


@pytest.mark.parametrize(
    ("artifact_type", "xml_content", "key"),
    [
        (
            "draft_email",
            "<draft_email><to>john.carter@example.com</to><subject>Q2 review</subject>"
            "<body><![CDATA[\nHi John,\n\nSee you at the Q2 review.\n\nBest,\nAlex\n  ]]></body></draft_email>",
            "body",
        ),
        (
            "report",
            "<report><title><![CDATA[Q2 <Review> & Outlook]]></title><summary>Done</summary></report>",
            "title",
        ),
    ],
)
def test_parse_xml_fields_stores_the_text_inside_a_cdata_section(
    artifact_type: str, xml_content: str, key: str
) -> None:
    """Regression: art_531d0154b962 (openai/gpt-5.4, core eval run) stored a draft_email body as the literal
    ``<![CDATA[ ... ]]>`` string. The raw-text field path must unwrap the section the way expat does on the
    xmltodict path, for every artifact type."""
    parsed = parse_artifact_xml(artifact_type, xml_content)

    expected = {
        "body": "Hi John,\n\nSee you at the Q2 review.\n\nBest,\nAlex",
        "title": "Q2 <Review> & Outlook",
    }[key]
    assert parsed[key] == expected
    assert parse_artifact_xml(artifact_type, xml_content, partial=True)[key] == expected


def test_parse_xml_fields_rejects_a_cdata_section_that_does_not_close() -> None:
    xml_content = "<draft_email><to>a@example.com</to><subject>S</subject><body><![CDATA[Hi John</body></draft_email>"

    parsed = parse_artifact_xml("draft_email", xml_content)

    assert parsed["raw_xml"] == xml_content
    assert "CDATA" in parsed["parse_error"]
