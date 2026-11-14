from __future__ import annotations

import json

from pydantic import JsonValue, ValidationError
import pytest

from framework.artifacts import normalize_artifact_content
from framework.artifacts.custom_renderer import (
    CustomArtifactAuthoringContext,
    CustomArtifactDefinition,
    enum_bound_data_keys,
    validate_custom_artifact_component_data,
    validate_custom_artifact_runtime_data,
)
from framework.artifacts.legacy_custom_renderer import validate_legacy_custom_artifact_content

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_audio_definition_and_runtime_preserve_downloadable_attachment_references() -> None:
    from framework.attachments.artifact_refs import collect_file_ids_from_artifact_content

    source = '@surface media catalog=basic\n@root\n<Audio id="clip" label="{{/label}}" file="{{/recording}}" />'
    example = {"label": "Café, Québec & 東京", "recording": {"file_id": "ad2cdfea-52c1-4c08-9d4c-dbfb0b446a6c"}}
    definition = CustomArtifactDefinition.model_validate(
        {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": example}
    )
    assert definition.example_data == example
    runtime = {"label": "Revised recording", "recording": {"file_id": "2b92f7cf-89c3-4884-a771-d5b35cb7fca7"}}
    validate_custom_artifact_runtime_data(example, runtime, mdx_source=source)
    assert collect_file_ids_from_artifact_content(runtime) == {"2b92f7cf-89c3-4884-a771-d5b35cb7fca7"}


def test_uploaded_image_preserves_authorized_reference_and_exact_alt_on_revision() -> None:
    from framework.attachments.artifact_refs import collect_file_ids_from_artifact_content

    source = '@surface image catalog=basic\n@root\n<Image id="evidence" file="{{ /photo }}" alt="{{ /alt }}" />'
    example = {"photo": {"file_id": "ad2cdfea-52c1-4c08-9d4c-dbfb0b446a6c"}, "alt": "Café, Québec & 東京"}
    definition = CustomArtifactDefinition.model_validate(
        {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": example}
    )
    assert definition.example_data == example
    revised = {"photo": {"file_id": "2b92f7cf-89c3-4884-a771-d5b35cb7fca7"}, "alt": ""}
    validate_custom_artifact_runtime_data(example, revised, mdx_source=source)
    assert collect_file_ids_from_artifact_content(revised) == {"2b92f7cf-89c3-4884-a771-d5b35cb7fca7"}


@pytest.mark.parametrize(
    ("attributes", "data", "message"),
    [
        (
            'src="/photo.png" file="{{/photo}}" alt="Photo"',
            {"photo": {"file_id": "ad2cdfea-52c1-4c08-9d4c-dbfb0b446a6c"}},
            "exactly one",
        ),
        ('file="{{/photo}}"', {"photo": {"file_id": "ad2cdfea-52c1-4c08-9d4c-dbfb0b446a6c"}}, "requires alt"),
        ('file="{{/photo}}" alt="Photo"', {"photo": {"file_id": "invalid"}}, "canonical UUID"),
        (
            'file="{{/photo}}" alt="Photo"',
            {"photo": {"file_id": "ad2cdfea-52c1-4c08-9d4c-dbfb0b446a6c", "url": "x"}},
            "exactly file_id",
        ),
        ('file="photo" alt="Photo"', {}, "must bind"),
    ],
)
def test_uploaded_image_rejects_ambiguous_or_unusable_sources_before_persistence(
    attributes: str, data: dict[str, JsonValue], message: str
) -> None:
    source = f'@surface image catalog=basic\n@root\n<Image id="photo" {attributes} />'
    with pytest.raises(ValueError, match=message):
        CustomArtifactDefinition.model_validate(
            {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": data}
        )
    with pytest.raises(ValueError, match=message):
        validate_custom_artifact_component_data(source, data)


@pytest.mark.parametrize(
    ("attributes", "data", "message"),
    [
        ('label="Recording" file="{{/clip}}"', {"clip": "https://example.com/audio.mp3"}, "exactly file_id"),
        ('label="Recording" file="{{/clip}}"', {"clip": {"file_id": "not-a-file"}}, "canonical UUID"),
        ('label="Recording" file="{{/clip}}"', {"clip": {"file_id": 42}}, "nonempty string"),
        (
            'label="Recording" file="{{/clip}}"',
            {"clip": {"file_id": "AD2CDFEA-52C1-4C08-9D4C-DBFB0B446A6C"}},
            "canonical UUID",
        ),
        (
            'label="Recording" file="{{/clip}}"',
            {"clip": {"file_id": "ad2cdfea-52c1-4c08-9d4c-dbfb0b446a6c", "url": "https://example.com"}},
            "exactly file_id",
        ),
        ('label="Recording" file="attachment"', {}, "must bind"),
        ('label=" " file="{{/clip}}"', {}, "nonempty string"),
        ('label="Recording" autoplay="true" file="{{/clip}}"', {}, "unsupported attributes: autoplay"),
    ],
)
def test_audio_rejects_invalid_authored_media_before_persistence(
    attributes: str, data: dict[str, JsonValue], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        validate_custom_artifact_component_data(
            f'@surface media catalog=basic\n@root\n<Audio id="clip" {attributes} />', data
        )


@pytest.mark.parametrize("child", ["Unrendered text", '<Text id="nested">Hidden content</Text>'])
def test_audio_rejects_children_instead_of_silently_losing_authored_content(child: str) -> None:
    with pytest.raises(ValueError, match="Audio cannot contain child components or text"):
        CustomArtifactDefinition.model_validate(
            {
                "mdx": {
                    "source": (
                        "@surface media catalog=basic\n@root\n"
                        f'<Audio id="clip" label="Recording" file="{{{{/clip}}}}">{child}</Audio>'
                    ),
                    "catalog_id": "basic",
                },
                "example_data": {},
            }
        )


_VIDEO_FILE = "ad2cdfea-52c1-4c08-9d4c-dbfb0b446a6c"
_CAPTION_EN = {
    "file_id": "2b92f7cf-89c3-4884-a771-d5b35cb7fca7",
    "language": "en-US",
    "label": "English",
    "default": True,
}
_CAPTION_JA = {"file_id": "eb12717c-d14e-4da3-91a6-805cd3b5c17a", "language": "ja", "label": "日本語"}
_VIDEO_SOURCE = (
    "@surface media catalog=basic\n@root\n"
    '<Video id="review" label="Café, Québec & 東京" file="{{/clip}}" captions="{{/captions}}" />'
)


def test_video_caption_datasets_accept_empty_and_multiple_tracks_and_retain_authorizable_refs() -> None:
    from framework.attachments.artifact_refs import collect_file_ids_from_artifact_content

    example = {"clip": {"file_id": _VIDEO_FILE}, "captions": []}
    definition = CustomArtifactDefinition.model_validate(
        {"mdx": {"source": _VIDEO_SOURCE, "catalog_id": "basic"}, "example_data": example}
    )
    assert definition.example_data == example
    content = {**example, "captions": [_CAPTION_EN, _CAPTION_JA]}
    validate_custom_artifact_runtime_data(example, content, mdx_source=_VIDEO_SOURCE)
    assert collect_file_ids_from_artifact_content(content) == {
        _VIDEO_FILE,
        _CAPTION_EN["file_id"],
        _CAPTION_JA["file_id"],
    }
    validate_custom_artifact_runtime_data(content, example, mdx_source=_VIDEO_SOURCE)
    validate_custom_artifact_component_data(
        _VIDEO_SOURCE.replace(' captions="{{/captions}}"', ""), {"clip": {"file_id": _VIDEO_FILE}}
    )


@pytest.mark.parametrize(
    ("tracks", "message"),
    [
        ({}, "array of at most 8"),
        ([_CAPTION_EN] * 9, "array of at most 8"),
        ([{"file_id": _CAPTION_EN["file_id"], "language": "en"}], "require file_id, language, label"),
        ([{**_CAPTION_EN, "src": "https://example.com/captions.vtt"}], "require file_id, language, label"),
        ([{**_CAPTION_EN, "file_id": "not-a-file"}], "canonical UUID"),
        ([{**_CAPTION_EN, "label": " "}], "nonempty string"),
        ([{**_CAPTION_EN, "language": "en_US"}], "hyphenated subtags"),
        ([{**_CAPTION_EN, "default": "false"}], "default must be a boolean"),
        ([_CAPTION_EN, {**_CAPTION_JA, "default": True}], "at most one default"),
        ([_CAPTION_EN, {**_CAPTION_JA, "file_id": _CAPTION_EN["file_id"]}], "must be unique"),
        ([_CAPTION_EN, {**_CAPTION_JA, "label": "English"}], "must be unique"),
    ],
)
def test_video_rejects_ambiguous_or_malformed_caption_contracts(tracks: JsonValue, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        validate_custom_artifact_component_data(_VIDEO_SOURCE, {"clip": {"file_id": _VIDEO_FILE}, "captions": tracks})


def test_video_cannot_hide_content_in_children() -> None:
    for child in ["Lost transcript", '<Text id="hidden">Lost transcript</Text>']:
        with pytest.raises(ValueError, match="Video cannot contain child components or text"):
            validate_custom_artifact_component_data(
                _VIDEO_SOURCE.replace(" />", f">{child}</Video>"), {"clip": {"file_id": _VIDEO_FILE}, "captions": []}
            )


@pytest.mark.parametrize("empty_example", [False, True])
def test_timeline_definition_and_runtime_accept_explicit_ordered_events(empty_example: bool) -> None:
    source = '@surface migration catalog=basic\n@root\n<Timeline id="events" label="{{/label}}" rows="{{/events}}" />'
    event = {
        "id": "review",
        "title": "Regional review",
        "date": "Before 18 Oct",
        "status": "needs review",
        "tone": "warning",
    }
    simple = {"id": "launch", "title": "Launch", "description": "Owner: operations"}
    example = {"label": "Migration milestones", "events": [] if empty_example else [event, simple]}
    definition = CustomArtifactDefinition.model_validate(
        {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": example}
    )
    assert definition.example_data == example
    for events in ([simple, event], []):
        validate_custom_artifact_runtime_data(
            example, {"label": "Updated milestones", "events": events}, mdx_source=source
        )
    with pytest.raises(ValueError, match="binding must resolve to an array"):
        validate_custom_artifact_runtime_data(example, {**example, "events": json.dumps([event])}, mdx_source=source)
    with pytest.raises(ValidationError, match="binding must resolve to an array"):
        CustomArtifactDefinition.model_validate(
            {
                "mdx": {"source": source, "catalog_id": "basic"},
                "example_data": {**example, "events": json.dumps([event])},
            }
        )
    for content, message in [
        ({"label": 1, "events": []}, "must be a string"),
        ({"label": "Review", "events": [{**event, "href": "https://example.com"}]}, "unsupported fields"),
        ({"events": []}, "missing: label"),
    ]:
        with pytest.raises(ValueError, match=message):
            validate_custom_artifact_runtime_data(example, content, mdx_source=source)


@pytest.mark.parametrize(
    ("events", "message"),
    [
        (None, "binding must resolve to an array"),
        ([{"title": "Missing identity"}], "require id and title"),
        ([{"id": 1, "title": "Numeric identity"}], "nonempty string"),
        ([{"id": "review", "title": " "}], "nonempty string"),
        ([{"id": "review", "title": "Review"}, {"id": "review", "title": "Duplicate"}], "identities must be unique"),
        ([{"id": "review", "title": "Review", "date": None}], "nonempty string"),
        ([{"id": "review", "title": "Review", "description": 42}], "nonempty string"),
        ([{"id": "review", "title": "Review", "status": False}], "nonempty string"),
        ([{"id": "review", "title": "Review", "tone": "critical"}], "tone requires status"),
        ([{"id": "review", "title": "Review", "status": "Ready", "tone": "Positive"}], "tone must be neutral"),
        ([{"id": "review", "title": "Review", "status": "Ready", "tone": None}], "nonempty string"),
        ([{"id": "review", "title": "Review", "href": "https://example.com"}], "unsupported fields"),
        ([{"id": str(index), "title": "Review"} for index in range(101)], "more than 100"),
    ],
)
def test_timeline_rejects_invalid_event_contracts(events: JsonValue, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        validate_custom_artifact_component_data(
            '@surface migration catalog=basic\n@root\n<Timeline id="events" label="Milestones" rows="{{/events}}" />',
            {"events": events},
        )


def test_progress_and_status_validate_supplied_ratios_and_explicit_tones() -> None:
    source = (
        '@surface delivery catalog=basic\n@root\n<Column id="root">'
        '<Status id="state" label="{{/state}}" tone="{{/tone}}"></Status>'
        '<Progress id="completion" label="{{/label}}" value="{{/completion}}" tone="{{/tone}}" />'
        '<Progress id="empty" label="Not started" value="0" />'
        '<Progress id="full" label="Complete" value="1" /></Column>'
    )
    example = {"state": "needs review", "tone": "warning", "label": "Migration readiness", "completion": 0.68}
    definition = CustomArtifactDefinition.model_validate(
        {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": example}
    )
    assert definition.example_data == example
    validate_custom_artifact_component_data(
        source, {"state": "ready", "tone": "positive", "label": "Migration readiness", "completion": 1}
    )


@pytest.mark.parametrize(
    ("component", "data", "message"),
    [
        ('<Progress id="p" label="Ready" value="{{/value}}" />', {"value": -0.01}, "ratio between 0 and 1"),
        ('<Progress id="p" label="Ready" value="{{/value}}" />', {"value": 1.01}, "ratio between 0 and 1"),
        ('<Progress id="p" label="Ready" value="{{/value}}" />', {"value": "0.68"}, "finite number"),
        ('<Progress id="p" label="Ready" value="{{/value}}" />', {"value": True}, "finite number"),
        ('<Progress id="p" label="Ready" value="{{/value}}" />', {"value": None}, "finite number"),
        ('<Progress id="p" label="Ready" value="true" />', {}, "finite number"),
        ('<Progress id="p" label="Ready" value="0.68" max="100" />', {}, "unsupported attributes: max"),
        ('<Progress id="p" label="Ready" value="0.68" tone="Positive" />', {}, "tone must be neutral"),
        ('<Status id="s" label="{{/label}}" />', {"label": 42}, "nonempty string"),
        ('<Status id="s" label=" " />', {}, "nonempty string"),
        ('<Status id="s" label="Review" tone="{{/tone}}" />', {"tone": None}, "nonempty string"),
        ('<Status id="s" label="Review" tone="unknown" />', {}, "tone must be neutral"),
        ('<Status id="s" label="Review">Dropped text</Status>', {}, "cannot contain child components or text"),
        (
            '<Timeline id="t" label="Review" rows="[]">Dropped text</Timeline>',
            {},
            "cannot contain child components or text",
        ),
        (
            '<Timeline id="t" label="Review" rows="[]"><Text id="hidden">Dropped</Text></Timeline>',
            {},
            "cannot contain child components or text",
        ),
        (
            '<Progress id="p" label="Ready" value="0.68"><Text id="text">Dropped</Text></Progress>',
            {},
            "cannot contain child components or text",
        ),
    ],
)
def test_indicators_reject_invalid_values_and_content_they_cannot_render(
    component: str, data: dict[str, JsonValue], message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        CustomArtifactDefinition.model_validate(
            {
                "mdx": {"source": f"@surface delivery catalog=basic\n@root\n{component}", "catalog_id": "basic"},
                "example_data": data,
            }
        )


@pytest.mark.parametrize(("container", "item"), [("Tabs", "Tab"), ("Steps", "Step")])
def test_panel_navigation_validates_bound_labels(container: str, item: str) -> None:
    source = (
        '@surface views catalog=basic\n@root\n<Tabs id="views" label="{{/label}}" initial="accounts">'
        '<Tab id="summary" title="Overview"><Text id="intro">Overview text</Text></Tab>'
        '<Tab id="accounts" title="{{/account_title}}"><Text id="detail">Account detail</Text></Tab></Tabs>'
    )
    source = source.replace("Tabs", container).replace("Tab", item)
    definition = CustomArtifactDefinition.model_validate(
        {
            "mdx": {"source": source, "catalog_id": "basic"},
            "example_data": {"label": "Portfolio views", "account_title": "Accounts"},
        }
    )
    assert definition.mdx.source == source
    validate_custom_artifact_component_data(source, {"label": "Current views", "account_title": "Customers"})
    with pytest.raises(ValueError, match=f"{item}.title must be a nonempty string"):
        validate_custom_artifact_component_data(source, {"label": "Current views", "account_title": 42})


@pytest.mark.parametrize(
    ("tree", "message"),
    [
        ('<Tab id="one" title="One"><Text id="text">Body</Text></Tab>', "direct child of Tabs"),
        ('<Tabs id="views" label="Views"><Text id="text">Body</Text></Tabs>', "only direct Tab children"),
        ('<Tabs id="views" label="Views" />', "requires child components"),
        ('<Tabs id="views" label="Views"><Tab id="one" title="One" /></Tabs>', "requires child components"),
        (
            '<Tabs id="views" label="Views" initial="text"><Tab id="one" title="One">'
            '<Text id="text">Body</Text></Tab></Tabs>',
            "initial must name one of its direct Tab children",
        ),
        (
            '<Tabs id="views" label="Views"><Tab id="one" title="One">Dropped text'
            '<Text id="text">Body</Text></Tab></Tabs>',
            "text must be inside a content component",
        ),
        ('<Text id="text">Body</Text>Dropped trailing text', "text must be inside a content component"),
        (
            '<Tabs id="views" label="Views"><Tab id="one" title=" "><Text id="text">Body</Text></Tab></Tabs>',
            "nonempty string",
        ),
    ],
)
def test_definition_rejects_tab_layouts_that_lose_content_or_break_navigation(tree: str, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        CustomArtifactDefinition.model_validate(
            {
                "mdx": {"source": f"@surface views catalog=basic\n@root\n{tree}", "catalog_id": "basic"},
                "example_data": {},
            }
        )


@pytest.mark.parametrize(
    ("tree", "message"),
    [
        ('<Step id="one" title="One"><Text id="text">Body</Text></Step>', "direct child of Steps"),
        ('<Steps id="guide" label="Guide"><Text id="text">Body</Text></Steps>', "only direct Step children"),
        ('<Steps id="guide" label="Guide"><Step id="one" title="One" /></Steps>', "requires child components"),
        (
            '<Steps id="guide" label="Guide" initial="text"><Step id="one" title="One">'
            '<Text id="text">Body</Text></Step></Steps>',
            "initial must name one of its direct Step children",
        ),
        (
            '<Form id="form" title="Questions"><Steps id="guide" label="Guide">'
            '<Step id="one" title="One"><Text id="text">Body</Text></Step></Steps></Form>',
            "Steps cannot be nested inside Tabs, Steps, or Form",
        ),
        (
            '<Steps id="guide" label="Guide"><Step id="one" title="One">'
            '<Tabs id="tabs" label="Views"><Tab id="tab" title="View"><Text id="text">Body</Text>'
            "</Tab></Tabs></Step></Steps>",
            "Tabs cannot be nested inside Steps",
        ),
    ],
)
def test_steps_reject_unreachable_content_and_conflicting_navigation(tree: str, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        CustomArtifactDefinition.model_validate(
            {
                "mdx": {"source": f"@surface guide catalog=basic\n@root\n{tree}", "catalog_id": "basic"},
                "example_data": {},
            }
        )


@pytest.mark.parametrize("component", ["BarChart", "LineChart", "DonutChart"])
def test_native_chart_definition_and_runtime_enforce_structured_bounded_rows(component: str) -> None:
    source = f'@surface charts catalog=basic\n@root\n<{component} id="chart" rows="{{{{/rows}}}}" />'
    example = {"rows": [{"label": "September, 2026", "value": 68}]}
    definition = CustomArtifactDefinition.model_validate(
        {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": example}
    )
    assert definition.example_data == example
    runtime = {"rows": [{"label": "October, 2026", "value": 72}, {"label": "November, 2026", "value": 81}]}
    validate_custom_artifact_runtime_data(definition.example_data, runtime, mdx_source=source)
    with pytest.raises(ValueError, match="finite number"):
        validate_custom_artifact_component_data(source, {"rows": [{"label": "November, 2026", "value": "81"}]})
    bounded = {"rows": [{"label": str(index), "value": 1} for index in range(2000)]}
    validate_custom_artifact_component_data(source, bounded)
    bounded["rows"].append({"label": "overflow", "value": 1})
    with pytest.raises(ValueError, match=f"{component}.rows cannot contain more than 2000 rows"):
        validate_custom_artifact_component_data(source, bounded)
    with pytest.raises(ValidationError, match=f"{component}.rows cannot contain more than 2000 rows"):
        CustomArtifactDefinition.model_validate(
            {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": bounded}
        )


@pytest.mark.parametrize("values", [[], [0, 0], [-1, 2], [1e308, 1e308]])
def test_donut_rejects_values_that_cannot_represent_a_share(values: list[float]) -> None:
    with pytest.raises(ValueError, match="nonnegative values and a positive finite total"):
        validate_custom_artifact_component_data(
            '@surface share catalog=basic\n@root\n<DonutChart id="chart" rows="{{/rows}}" />',
            {"rows": [{"label": str(index), "value": value} for index, value in enumerate(values)]},
        )


def test_dashboard_definition_and_runtime_values_share_component_contracts() -> None:
    source = """@surface dashboard catalog=basic
@root
<Column id="root">
  <Grid id="metrics" columns="2">
    <Metric id="adoption" label="Adoption" value="{{/adoption}}" format="percent" />
    <Metric id="revenue" label="Revenue" value="{{/revenue}}" format="currency" currency="USD" />
  </Grid>
  <Table id="accounts"
    columns='[{"key":"name","label":"Account"},{"key":"adoption","label":"Adoption","format":"percent"}]'
    rows="{{/accounts}}" searchable="true" />
  <Accordion id="method" title="Methodology"><Markdown id="notes">{{/notes}}</Markdown></Accordion>
  <Link id="source" label="Source" href="{{/url}}" />
</Column>"""
    example = {
        "adoption": 0.68,
        "revenue": 120000,
        "accounts": [{"id": "one", "name": "Northstar", "adoption": 0.68}],
        "notes": "Synthetic data.",
        "url": "https://example.com/report",
    }
    definition = CustomArtifactDefinition.model_validate(
        {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": example}
    )
    runtime = {**example, "accounts": example["accounts"] + [{"id": "two", "name": "Atlas", "adoption": 0.72}]}
    validate_custom_artifact_runtime_data(definition.example_data, runtime, mdx_source=source)
    # Same-shaped values can still violate the component's identity or URL contract.
    for data, message in (
        ({**runtime, "accounts": example["accounts"] * 2}, "identities must be unique"),
        ({**runtime, "url": "javascript:alert(1)"}, "HTTPS"),
        ({**runtime, "adoption": "68%"}, "finite number"),
    ):
        with pytest.raises(ValueError, match=message):
            validate_custom_artifact_component_data(source, data)


@pytest.mark.parametrize(
    ("component", "message"),
    [
        ('<Grid id="root" columns="5" />', "Grid.columns"),
        ('<Metric id="root" label="Revenue" value="42" format="currency" />', "requires currency"),
        ('<Metric id="root" label="Revenue" value="42" format="currency" currency="BTC" />', "ISO 4217"),
        ('<Metric id="root" label="Revenue" value="42" format="number" currency="USD" />', "only allowed with"),
        (
            '<Table id="root" columns=\'[{"key":"v","label":"V","format":"currency","currency":"RMB"}]\' rows="[]" />',
            "ISO 4217",
        ),
        (
            '<Threshold id="root" label="Budget" rows="[]" min="0" max="10" step="1" initial="5" '
            'format="currency" currency="ABC" />',
            "ISO 4217",
        ),
        ('<Accordion id="root" title="Notes" open="yes" />', "Accordion.open"),
        (
            '<Table id="root" columns=\'[{"key":"name","label":"Account"}]\' rows="[]" searchable="yes" />',
            "Table.searchable",
        ),
        ('<Link id="root" label="Source" href="https:example.com" />', "HTTPS"),
        ('<Button id="root" label="Run" action="run_tool" value="x" />', "Button.value requires action=copy"),
        ('<Button id="root" action="copy" value="x" />', "Button.label"),
        ('<Button id="root" label="Copy" action="copy" />', "Button.value"),
        ('<Button id="root" label="Copy" value="x" />', "requires action"),
        ('<Button id="root" label="Copy" action="copy" value="x" variant="danger" />', "Button.variant"),
        ('<Button id="root" label="Copy" action="copy" value="x" onclick="run" />', "unsupported attributes"),
        ('<Button id="root" label="Copy" action="copy" value="x">Hidden</Button>', "cannot contain"),
        (
            '<Button id="root" label="Copy" action="copy" value="x"><Text id="hidden">Hidden</Text></Button>',
            "cannot contain",
        ),
        ('<BarChart id="root" rows=\'[{"label":"September, 2026","value":"68"}]\' />', "finite number"),
    ],
)
def test_definition_rejects_invalid_component_values(component: str, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        CustomArtifactDefinition.model_validate(
            {
                "mdx": {"source": f"@surface dashboard catalog=basic\n@root\n{component}", "catalog_id": "basic"},
                "example_data": {},
            }
        )


@pytest.mark.parametrize("in_map_details", [False, True])
def test_copy_button_preserves_exact_text_and_rejects_non_string_runtime_values(in_map_details) -> None:
    prefix = "point." if in_map_details else ""
    body = f'<Button id="copy" label="{{{{/{prefix}label}}}}" action="copy" value="{{{{/{prefix}text}}}}" />'
    if in_map_details:
        body = '<Map id="locations" markers="{{/places}}">' + body + "</Map>"
    source = "@surface copy-review catalog=basic\n@root\n" + body

    def payload(details):
        return {"places": [{"lat": 45.5, "lng": -73.6, "details": details}]} if in_map_details else details

    data = {"label": "Copy summary", "text": "  Café, Québec — 東京\n\nReview only.\n"}
    example = payload(data)
    definition = CustomArtifactDefinition.model_validate(
        {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": example}
    )
    assert definition.example_data == example
    validate_custom_artifact_component_data(source, payload({**data, "text": ""}))
    with pytest.raises(ValueError, match="Button.value must be a string"):
        validate_custom_artifact_component_data(source, payload({**data, "text": 42}))


def _source(*, interpolation: str = "/health") -> str:
    return (
        "@surface account-snapshot catalog=basic\n\n"
        "@root\n"
        '<Column id="root">\n'
        f'  <Text id="health">{{{{{interpolation}}}}}</Text>\n'
        "</Column>"
    )


def test_definition_accepts_strict_basic_catalog_document() -> None:
    definition = CustomArtifactDefinition.model_validate(
        {
            "mdx": {"source": _source(), "catalog_id": "basic"},
            "example_data": {"health": "healthy"},
        }
    )

    assert definition.example_data == {"health": "healthy"}


def test_threshold_definition_preserves_values_and_rejects_invalid_slider_contracts() -> None:
    source = (
        '@surface scenario catalog=basic\n@root\n<Threshold id="target" label="Adoption target" '
        'rows="{{/rows}}" min="0" max="1" step="0.01" initial="0.6" format="percent" />'
    )
    example = {"rows": [{"label": "Northstar", "value": 0.68}]}
    definition = CustomArtifactDefinition.model_validate(
        {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": example}
    )
    runtime = {"rows": [{"label": "Northstar", "value": 0.68}, {"label": "Atlas", "value": 0.82}]}
    validate_custom_artifact_component_data(source, runtime)
    assert definition.example_data == example
    for replacement, message in (
        ('step="0"', "range requires"),
        ('step="1e-20"', "numeric precision"),
        ('initial="1.1"', "within the range"),
        ('initial="0.605"', "align to step"),
        ('max="0.995"', "align to step"),
        ('min="true"', "finite number"),
    ):
        attribute = replacement.split("=", 1)[0]
        malformed = source.replace(
            next(part for part in source.split() if part.startswith(f"{attribute}=")), replacement
        )
        with pytest.raises(ValueError, match=message):
            validate_custom_artifact_component_data(malformed, runtime)
    with pytest.raises(ValueError, match="finite number"):
        validate_custom_artifact_component_data(source, {"rows": [{"label": "Northstar", "value": "68%"}]})


def test_definition_accepts_typed_map_marker_example_data() -> None:
    marker = {"lat": 37.8, "lng": -122.4, "label": "San Francisco"}
    source = (
        "@surface store-locations catalog=basic\n\n"
        "@root\n"
        '<Column id="root">\n'
        '  <Map id="map" markers="{{/places}}" />\n'
        "</Column>"
    )

    definition = CustomArtifactDefinition.model_validate(
        {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": {"places": [marker]}}
    )

    assert definition.example_data == {"places": [marker]}


def test_definition_rejects_catalog_id_outside_mdx() -> None:
    with pytest.raises(ValidationError, match="catalog_id"):
        CustomArtifactDefinition.model_validate(
            {
                "mdx": {"source": _source()},
                "catalog_id": "basic",
                "example_data": {"health": "healthy"},
            }
        )


def test_authoring_context_defaults_to_available() -> None:
    context = CustomArtifactAuthoringContext(label="Renewal", description="Show renewal health.")
    assert context.model_dump() == {
        "label": "Renewal",
        "description": "Show renewal health.",
        "available": True,
    }


def test_definition_accepts_trailing_newline_from_multiline_json_source() -> None:
    definition = CustomArtifactDefinition.model_validate(
        {
            "mdx": {"source": f"{_source()}\n", "catalog_id": "basic"},
            "example_data": {"health": "healthy"},
        }
    )

    assert definition.mdx.source.endswith("\n")


def test_definition_allows_literal_angle_brackets_in_text() -> None:
    source = _source().replace("{{/health}}", "A > B and x < 3")

    definition = CustomArtifactDefinition.model_validate(
        {
            "mdx": {"source": source, "catalog_id": "basic"},
            "example_data": {"health": "healthy"},
        }
    )

    assert "A > B and x < 3" in definition.mdx.source


def test_definition_allows_explicit_null_example_value() -> None:
    definition = CustomArtifactDefinition.model_validate(
        {
            "mdx": {"source": _source(), "catalog_id": "basic"},
            "example_data": {"health": None},
        }
    )

    assert definition.example_data == {"health": None}


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ('@root\n<Text id="root">hello</Text>', "directives"),
        (_source().replace("@surface account-snapshot", "@surface"), "surface"),
        (_source().replace("catalog=basic", "catalog=unknown"), "only catalog=basic"),
        (_source().replace("Text", "Script"), "not in the basic catalog"),
        (_source().replace('id="health"', 'id="root"'), "duplicated"),
        (_source(interpolation="/missing"), "missing example data"),
        (_source().replace("@root", "@root basic"), "@root must not declare arguments"),
    ],
)
def test_definition_rejects_malformed_or_unresolvable_source(source: str, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        CustomArtifactDefinition.model_validate(
            {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": {"health": "healthy"}}
        )


def test_definition_rejects_noncanonical_interpolation_paths() -> None:
    for interpolation in ("health", "/health/extra"):
        with pytest.raises(ValidationError, match="missing example data"):
            CustomArtifactDefinition.model_validate(
                {
                    "mdx": {"source": _source(interpolation=interpolation), "catalog_id": "basic"},
                    "example_data": {"health": "healthy"},
                }
            )


def test_definition_rejects_unsupported_components() -> None:
    source = _source().replace(
        '  <Text id="health">{{/health}}</Text>',
        '  <Marker id="marker" />',
    )
    with pytest.raises(ValidationError, match="not in the basic catalog"):
        CustomArtifactDefinition.model_validate(
            {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": {"health": "healthy"}}
        )


def test_definition_rejects_unknown_contract_fields() -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        CustomArtifactDefinition.model_validate(
            {
                "mdx": {"source": _source(), "catalog_id": "basic"},
                "example_data": {"health": "healthy"},
                "renderer": "client-owned",
            }
        )


@pytest.mark.parametrize(
    ("example_data", "message"),
    [
        ({"health": "ok", "items": []}, "at least one example item"),
        ({"health": "ok", "items": ["one", 2]}, r"example_data.items\[1\] must be a string"),
        ({"health": "ok", "items": [{"id": "one"}, {"id": "two", "extra": True}]}, "unknown: extra"),
        ({"health": "ok", "items": [{"score": 1}, {"score": True}]}, "must be a finite number"),
        ({"health": "ok", "items": [{"value": None}, {"value": "text"}]}, "must be null"),
        ({"health": "ok", "items": [{"values": [1]}, {"values": [2, "wrong"]}]}, "must be a finite number"),
        ({"health": "ok", "score": float("inf")}, "must be a finite number"),
        ({"health": "ok", "items": ["é" * 17000, "é" * 17000]}, "cannot exceed 65536 bytes"),
    ],
)
def test_definition_rejects_ambiguous_non_finite_or_oversized_examples(example_data: dict, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        CustomArtifactDefinition.model_validate(
            {"mdx": {"source": _source(), "catalog_id": "basic"}, "example_data": example_data}
        )


@pytest.mark.parametrize("bound_columns", [False, True])
def test_definition_retains_multi_row_examples_and_allows_different_runtime_row_counts(bound_columns) -> None:
    source = (
        '@surface regional-readiness catalog=basic\n@root\n<Column id="root">'
        '<BarChart id="chart" rows="{{/rows}}" label_key="region" '
        'series=\'[{"key":"cases","label":"Reviewed cases"}]\' />'
        '<Table id="table" columns=\'[{"key":"region","label":"Region"},'
        '{"key":"cases","label":"Reviewed cases","format":"number"}]\' rows="{{/rows}}" />'
        "</Column>"
    )
    columns = [{"key": "region", "label": "Region"}, {"key": "cases", "label": "Reviewed cases", "format": "number"}]
    if bound_columns:
        source = source.replace(
            'columns=\'[{"key":"region","label":"Region"},'
            '{"key":"cases","label":"Reviewed cases","format":"number"}]\'',
            'columns="{{/columns}}"',
        ).replace("@root\n", "@data\n" + json.dumps({"columns": columns}) + "\n@root\n")
        for invalid in ([], [{"key": "region", "label": "Region", "unknown": True}], json.dumps(columns)):
            bad_source = source.replace(json.dumps({"columns": columns}), json.dumps({"columns": invalid}))
            with pytest.raises(ValueError, match="Table.column"):
                validate_custom_artifact_component_data(bad_source, {"rows": []})
    examples = {
        "rows": [
            {"region": "Café, Québec", "cases": 37},
            {"id": "tokyo", "region": "東京", "cases": 75},
            {"region": "Lagos", "cases": 100},
        ],
    }
    definition = CustomArtifactDefinition.model_validate(
        {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": examples}
    )
    assert definition.example_data == examples
    for runtime in (
        {"rows": []},
        {"rows": [{"region": "Sydney", "cases": 68}]},
    ):
        validate_custom_artifact_runtime_data(definition.example_data, runtime, mdx_source=source)
    for invalid_rows in ([{"region": "Supplied", "cases": 1, "id": identity}] for identity in (None, "", 42)):
        with pytest.raises(ValueError, match="Table row id must be a nonempty string"):
            validate_custom_artifact_component_data(source, {"rows": invalid_rows})
    with pytest.raises(ValueError, match="Table row identities must be unique"):
        validate_custom_artifact_component_data(
            source, {"rows": [{"region": region, "cases": 1, "id": "same"} for region in ("First", "Second")]}
        )
    with pytest.raises(ValueError, match="finite number"):
        validate_custom_artifact_runtime_data(
            definition.example_data,
            {"rows": [{"id": "wrong", "region": "Wrong", "cases": True}]},
            mdx_source=source,
        )


def test_later_example_rows_can_have_empty_nested_arrays_with_a_declared_item_shape() -> None:
    example = {"health": "healthy", "items": [{"tags": ["north"]}, {"tags": []}, {"tags": ["east", "west"]}]}
    definition = CustomArtifactDefinition.model_validate(
        {"mdx": {"source": _source(), "catalog_id": "basic"}, "example_data": example}
    )
    assert definition.example_data == example
    validate_custom_artifact_runtime_data(example, {"health": "ready", "items": [{"tags": []}]}, mdx_source=_source())


def test_definition_rejects_constant_keys_shadowing_runtime_payload() -> None:
    source = _source().replace("@root\n", '@data\n{"health":"healthy"}\n\n@root\n')

    with pytest.raises(ValidationError, match="constants cannot shadow payload keys"):
        CustomArtifactDefinition.model_validate(
            {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": {"health": "healthy"}}
        )


def test_runtime_data_requires_exact_recursive_shape_and_types() -> None:
    example = {"health": "healthy", "score": 1, "tags": ["renewal"], "metadata": {"active": True}}

    validate_custom_artifact_runtime_data(
        example,
        {"health": "at-risk", "score": 2.5, "tags": ["priority"], "metadata": {"active": False}},
        mdx_source=_source(),
    )
    with pytest.raises(ValueError, match="unknown: extra"):
        validate_custom_artifact_runtime_data(example, {**example, "extra": "no"}, mdx_source=_source())
    with pytest.raises(ValueError, match="score must be a finite number"):
        validate_custom_artifact_runtime_data(example, {**example, "score": True}, mdx_source=_source())


def test_legacy_runtime_validation_remains_available() -> None:
    render_spec = {
        "version": 1,
        "sections": [
            {
                "key": "summary",
                "title": "Summary",
                "fields": [
                    {"key": "title", "label": "Title", "kind": "text"},
                    {"key": "amount", "label": "Amount", "kind": "currency", "currency": "USD"},
                ],
            }
        ],
    }

    validate_legacy_custom_artifact_content(render_spec, {"title": "Renewal", "amount": 42})
    with pytest.raises(ValueError, match="exactly match"):
        validate_legacy_custom_artifact_content(render_spec, {"title": "Renewal"})


def test_draft_content_contract_rejects_legacy_renderer_shape() -> None:
    content = {
        "render_spec": {
            "version": 1,
            "sections": [
                {
                    "key": "summary",
                    "title": "Summary",
                    "fields": [{"key": "title", "label": "Title", "kind": "text"}],
                }
            ],
        },
        "example_content": {"title": "Renewal"},
    }

    with pytest.raises(ValidationError):
        CustomArtifactDefinition.model_validate(content)
    with pytest.raises(ValueError):
        normalize_artifact_content("draft_artifact_renderer", content)


def test_draft_summarizer_preserves_legacy_field_count() -> None:
    from framework.artifacts.summarizers import get_summarizer

    summarize = get_summarizer("draft_artifact_renderer")
    summary = summarize(
        {
            "render_spec": {
                "version": 1,
                "sections": [
                    {
                        "key": "summary",
                        "title": "Summary",
                        "fields": [
                            {"key": "title", "label": "Title", "kind": "text"},
                            {"key": "amount", "label": "Amount", "kind": "number"},
                        ],
                    }
                ],
            },
            "example_content": {"title": "Renewal", "amount": 42},
        }
    )

    assert summary["subtitle"] == "2 fields"


def test_connected_filters_and_metric_aggregates_validate_definition_and_runtime_without_mutating_data() -> None:
    source = (
        "@surface filters catalog=basic\n@root\n"
        '<Filter id="region" label="Region" rows="{{/rows}}" field="region" kind="select">'
        '<Filter id="search" label="Search" rows="{{/rows}}" field="name" kind="search">'
        '<Filter id="active" label="Active only" rows="{{/rows}}" field="active" kind="checkbox">'
        '<Filter id="minimum" label="Minimum" rows="{{/rows}}" field="amount" kind="minimum" '
        'min="0" max="100" step="10">'
        '<Metric id="count" label="Count" rows="{{/rows}}" aggregate="count" />'
        '<Metric id="sum" label="Sum" rows="{{/rows}}" aggregate="sum" field="amount" />'
        "</Filter></Filter></Filter></Filter>"
    )
    row = {"id": "one", "region": "North", "name": "Café, North", "active": True, "amount": 40}
    example = {"rows": [row]}
    definition = CustomArtifactDefinition.model_validate(
        {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": example}
    )
    assert definition.example_data == example
    for rows in ([], [row, {**row, "id": "two", "active": False, "amount": 80}]):
        validate_custom_artifact_component_data(source, {"rows": rows})
    assert example == {"rows": [row]}


@pytest.mark.parametrize(
    ("component", "rows", "message"),
    [
        ('<Filter id="f" label="Region" rows="{{/rows}}" field="region" kind="select" />', [], "requires child"),
        (
            '<Filter id="f" label="Region" rows="[]" field="region" kind="select"><Text id="t">Result</Text></Filter>',
            [],
            "whole data binding",
        ),
        (
            '<Filter id="f" label="Region" rows="{{/rows}}" field="region" kind="select">'
            '<Text id="t">Result</Text></Filter>',
            [{"region": 42}],
            "must contain strings",
        ),
        (
            '<Filter id="f" label="Active" rows="{{/rows}}" field="active" kind="checkbox">'
            '<Text id="t">Result</Text></Filter>',
            [{"active": "true"}],
            "must contain booleans",
        ),
        (
            '<Filter id="f" label="Minimum" rows="{{/rows}}" field="value" kind="minimum" min="0" max="100" step="0">'
            '<Text id="t">Result</Text></Filter>',
            [{"value": 42}],
            "range requires",
        ),
        (
            '<Filter id="f" label="Minimum" rows="{{/rows}}" field="value" kind="minimum" min="0" max="100" step="30">'
            '<Text id="t">Result</Text></Filter>',
            [{"value": 42}],
            "align to step",
        ),
        (
            '<Metric id="m" label="Total" rows="{{/rows}}" aggregate="sum" field="value" />',
            [{"value": "42"}],
            "finite number",
        ),
        (
            '<Metric id="m" label="Total" rows="{{/rows}}" aggregate="sum" field="value" />',
            [{"value": True}],
            "finite number",
        ),
        (
            '<Metric id="m" label="Total" rows="{{/rows}}" aggregate="sum" field="value" />',
            [{"other": 42}],
            "missing field value",
        ),
        (
            '<Metric id="m" label="Total" rows="{{/rows}}" aggregate="sum" field="value" />',
            [{"value": 1e308}, {"value": 1e308}],
            "magnitude must remain finite",
        ),
        ('<Metric id="m" label="Total" rows="{{/rows}}" aggregate="count" value="42" />', [], "either value or"),
        (
            '<Metric id="m" label="Total" rows="{{/rows}}" aggregate="count" field="value" />',
            [],
            "count does not accept field",
        ),
    ],
)
def test_connected_filters_reject_unusable_controls_and_misleading_aggregates(
    component: str, rows: JsonValue, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        validate_custom_artifact_component_data(f"@surface filters catalog=basic\n@root\n{component}", {"rows": rows})


@pytest.mark.parametrize("name", ["BarChart", "LineChart", "ScatterChart", "HeatmapChart"])
def test_multi_series_charts_preserve_numeric_fields_and_validate_runtime_rows(name: str) -> None:
    source = (
        f'@surface series catalog=basic\n@root\n<{name} id="chart" rows="{{{{/rows}}}}" '
        'series=\'[{"key":"actual","label":"Actual"},{"key":"target","label":"Target"}]\' />'
    )
    label: JsonValue = 0.25 if name == "ScatterChart" else "September, 2026"
    row = {"label": label, "actual": 0.123456789, "target": -0.25}
    definition = CustomArtifactDefinition.model_validate(
        {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": {"rows": [row]}}
    )
    assert definition.example_data == {"rows": [row]}
    validate_custom_artifact_component_data(source, {"rows": []})
    second_label: JsonValue = 0.5 if name == "ScatterChart" else "October, 2026"
    validate_custom_artifact_component_data(source, {"rows": [row, {**row, "label": second_label, "actual": 42}]})
    with pytest.raises(ValueError, match="finite number"):
        validate_custom_artifact_component_data(source, {"rows": [{**row, "target": "42"}]})
    with pytest.raises(ValueError, match="missing series target"):
        validate_custom_artifact_component_data(source, {"rows": [{"label": label, "actual": 42}]})


@pytest.mark.parametrize(
    ("metadata", "message"),
    [
        ('[{"key":"value","label":"Actual"},{"key":"value","label":"Target"}]', "must be unique"),
        ('[{"key":"actual","label":"Data"},{"key":"target","label":"Data"}]', "must be unique"),
        ('[{"key":"label","label":"Label"}]', "separate from label_key"),
        ('[{"key":"value","label":"Actual","color":"red"}]', "exactly key and label"),
        ("[]", "between 1 and 8"),
        ('[{"key":"value","label":"Data"}]'.replace("value", ""), "nonempty string"),
    ],
)
def test_chart_series_reject_ambiguous_or_unbounded_metadata(metadata: str, message: str) -> None:
    source = f'@surface chart catalog=basic\n@root\n<BarChart id="chart" rows="{{{{/rows}}}}" series=\'{metadata}\' />'
    with pytest.raises(ValueError, match=message):
        validate_custom_artifact_component_data(source, {"rows": []})


@pytest.mark.parametrize(
    ("component", "attribute", "row"),
    [
        ("Map", "markers", {"lat": 0, "lng": 0}),
        ("Kanban", "rows", {"id": "one", "title": "Review", "column": "todo"}),
        (
            "Calendar",
            "rows",
            {"id": "one", "title": "Review", "start": "2026-10-15T09:00:00Z", "end": "2026-10-15T10:00:00Z"},
        ),
    ],
)
def test_bound_component_arrays_require_array_data_and_accept_literal_attributes(
    component: str, attribute: str, row: dict
) -> None:
    label = ' label="Schedule"' if component != "Map" else ""
    columns = ' columns=\'[{"id":"todo","title":"To do"}]\'' if component == "Kanban" else ""
    source = (
        f"@surface bound-array catalog=basic\n@root\n"
        f"<{component} id=\"root\"{label}{columns} {attribute}='{{{{/rows}}}}' />"
    )
    validate_custom_artifact_component_data(source, {"rows": [row]})
    with pytest.raises(ValueError, match="binding must resolve to an array"):
        validate_custom_artifact_component_data(source, {"rows": json.dumps([row])})
    literal = source.replace("{{/rows}}", json.dumps([row]))
    CustomArtifactDefinition.model_validate({"mdx": {"source": literal, "catalog_id": "basic"}, "example_data": {}})


@pytest.mark.parametrize("fit", ["contain", "cover"])
def test_image_fit_preserves_supplied_source_alt_and_explicit_mode(fit: str) -> None:
    source = (
        '@surface image-fit catalog=basic\n@root\n<Image id="figure" src="{{/src}}" alt="{{/alt}}" fit="{{/fit}}" />'
    )
    data = {"src": "/figure.png", "alt": "Release diagram, 東京" if fit == "contain" else "", "fit": fit}
    definition = CustomArtifactDefinition.model_validate(
        {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": data}
    )
    assert definition.example_data == data
    validate_custom_artifact_runtime_data(data, data, mdx_source=source)


@pytest.mark.parametrize("fit", ["fill", "Contain", " contain", "", 1, True, None])
def test_image_rejects_invalid_fit_at_definition_and_runtime_boundaries(fit: object) -> None:
    source = '@surface image-fit catalog=basic\n@root\n<Image id="figure" src="/figure.png" fit="{{/fit}}" />'
    with pytest.raises(ValueError, match="Image.fit"):
        CustomArtifactDefinition.model_validate(
            {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": {"fit": fit}}
        )
    with pytest.raises(ValueError, match="Image.fit" if isinstance(fit, str) else "data.fit"):
        validate_custom_artifact_runtime_data({"fit": "contain"}, {"fit": fit}, mdx_source=source)


@pytest.mark.parametrize(("key", "value"), [("src", ""), ("src", None), ("alt", None), ("alt", True)])
def test_image_does_not_coerce_missing_or_nonstring_content(key: str, value: JsonValue) -> None:
    source = '@surface image-content catalog=basic\n@root\n<Image id="image" src="{{/src}}" alt="{{/alt}}" />'
    data = {"src": "/figure.png", "alt": "Figure", key: value}
    with pytest.raises(ValueError, match=f"Image.{key}"):
        CustomArtifactDefinition.model_validate(
            {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": data}
        )
    with pytest.raises(ValueError, match=f"Image.{key}"):
        validate_custom_artifact_component_data(source, data)


@pytest.mark.parametrize(
    "node",
    [
        '<Image id="figure" fit="contain" />',
        '<Image id="figure" src="/figure.png" width="400" />',
        '<Image id="figure" src="/figure.png">Dropped caption</Image>',
        '<Image id="figure" src="/figure.png"><Text id="caption">Dropped caption</Text></Image>',
    ],
)
def test_image_rejects_missing_source_and_unsupported_or_discarded_content(node: str) -> None:
    with pytest.raises(ValueError):
        CustomArtifactDefinition.model_validate(
            {
                "mdx": {"source": f"@surface image-fit catalog=basic\n@root\n{node}", "catalog_id": "basic"},
                "example_data": {},
            }
        )


@pytest.mark.parametrize("component", ["Document", "File"])
def test_document_file_definitions_preserve_references_and_validate_revisions(component: str) -> None:
    from framework.artifacts.custom_renderer import a2mdx_asset_references

    source = (
        f'@surface document catalog=basic\n@root\n<{component} id="file" label="{{{{/label}}}}" file="{{{{/file}}}}" />'
    )
    example = {"label": "Café, Québec & 東京", "file": {"file_id": "11111111-1111-4111-8111-111111111111"}}
    definition = CustomArtifactDefinition.model_validate(
        {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": example}
    )
    assert definition.example_data == example
    references = a2mdx_asset_references(source, example)
    assert [(ref.component, ref.file_id, ref.path) for ref in references] == [
        (component, example["file"]["file_id"], ("file", "file_id"))
    ]
    for revised, message in [
        ({**example, "label": " "}, f"{component}.label"),
        ({**example, "file": {"file_id": "invented"}}, "canonical UUID"),
        ({**example, "file": {**example["file"], "url": "https://example.com"}}, "keys must match example_data"),
    ]:
        with pytest.raises(ValueError, match=message):
            validate_custom_artifact_runtime_data(example, revised, mdx_source=source)
    with pytest.raises(ValueError, match="cannot contain"):
        validate_custom_artifact_component_data(source.replace(" />", ">Hidden text</" + component + ">"), example)


@pytest.mark.parametrize(
    ("component", "rows"),
    [
        ('<Table id="table" rows="{{/rows}}" columns=\'[{"key":"id","label":"ID"}]\' />', [{"id": "one"}]),
        ('<Metric id="count" label="Count" rows="{{/rows}}" aggregate="count" />', [{"id": "one"}]),
        (
            '<Filter id="filter" label="Region" rows="{{/rows}}" field="region" kind="select">'
            '<Text id="result">Result</Text></Filter>',
            [{"region": "North"}],
        ),
        ('<LineChart id="line" rows="{{/rows}}" />', [{"label": "Mon", "value": 1}]),
        (
            '<ScatterChart id="scatter" rows="{{/rows}}" series=\'[{"key":"value","label":"Value"}]\' />',
            [{"label": 1, "value": 2}],
        ),
    ],
)
def test_row_bindings_require_arrays_instead_of_json_encoded_strings(component, rows):
    source = f"@surface rows catalog=basic\n@root\n{component}"
    CustomArtifactDefinition.model_validate(
        {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": {"rows": rows}}
    )
    with pytest.raises(ValueError, match="rows binding must resolve to an array"):
        CustomArtifactDefinition.model_validate(
            {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": {"rows": json.dumps(rows)}}
        )


@pytest.mark.parametrize("name", ["ScatterChart", "BubbleChart"])
def test_grouped_point_charts_preserve_independent_observations_and_validate_log_axes(name: str) -> None:
    source = (
        f'@surface points catalog=basic\n@root\n<{name} id="points" rows="{{{{/rows}}}}" '
        'label_key="x" group_key="team" x_scale="log" y_scale="log" '
        'series=\'[{"key":"y","label":"Cycle time"}]\' ' + ('size_key="size" ' if name == "BubbleChart" else "") + "/>"
    )
    rows: list[JsonValue] = [
        {"x": 1, "y": 0.1, "team": "API", "size": 25},
        {"x": 1000, "y": 10, "team": "SPA", "size": 100},
        {"x": 10, "y": 2, "team": "API", "size": 50},
    ]
    definition = CustomArtifactDefinition.model_validate(
        {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": {"rows": rows}}
    )
    assert definition.example_data == {"rows": rows}
    for field, bad, message in [("x", 0, "logarithmic x"), ("y", -1, "logarithmic y"), ("team", "", "group value")]:
        with pytest.raises(ValueError, match=message):
            validate_custom_artifact_component_data(source, {"rows": [{**rows[0], field: bad}]})
    with pytest.raises(ValueError, match="more than 8 groups"):
        validate_custom_artifact_component_data(source, {"rows": [{**rows[0], "team": str(i)} for i in range(9)]})
    if name == "BubbleChart":
        with pytest.raises(ValueError, match="requires attributes: size_key"):
            CustomArtifactDefinition.model_validate(
                {
                    "mdx": {"source": source.replace('size_key="size" ', ""), "catalog_id": "basic"},
                    "example_data": {"rows": rows},
                }
            )
        for bad in [0, -1, "25"]:
            with pytest.raises(ValueError, match="bubble size"):
                validate_custom_artifact_component_data(source, {"rows": [{**rows[0], "size": bad}]})


def test_annotated_heatmap_accepts_ratios_but_rejects_ambiguous_formats() -> None:
    source = (
        '@surface heat catalog=basic\n@root\n<HeatmapChart id="heat" rows="{{/rows}}" '
        'show_values="true" value_format="percent" series=\'[{"key":"share","label":"Share"}]\' />'
    )
    validate_custom_artifact_component_data(source, {"rows": [{"label": "Apr", "share": 0.25}]})
    for old, new, message in [("percent", "percentage", "value_format"), ("true", "yes", "show_values")]:
        with pytest.raises(ValueError, match=message):
            validate_custom_artifact_component_data(
                source.replace(old, new), {"rows": [{"label": "Apr", "share": 0.25}]}
            )


def test_waterfall_and_beeswarm_components_bind_rows_and_keep_their_metadata_literal() -> None:
    waterfall = (
        '@surface bridge catalog=basic\n@root\n<WaterfallChart id="bridge" rows="{{/rows}}" label_key="step" '
        'value_key="change" baseline="1200" baseline_label="Opening balance" total_label="Closing balance" />'
    )
    steps: list[JsonValue] = [{"step": "New accounts", "change": 180}, {"step": "Cancellations", "change": -90}]
    beeswarm = (
        '@surface spread catalog=basic\n@root\n<BeeswarmChart id="spread" rows="{{/rows}}" label_key="team" '
        'value_key="days" color_key="share" color_low_label="Low" color_high_label="High" />'
    )
    points: list[JsonValue] = [{"team": "North", "days": 4, "share": 0.25}, {"team": "South", "days": 9, "share": 1}]
    for source, rows in ((waterfall, steps), (beeswarm, points)):
        definition = CustomArtifactDefinition.model_validate(
            {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": {"rows": rows}}
        )
        assert definition.example_data == {"rows": rows}
    for source, rows, message in [
        (waterfall, [steps[0], steps[0]], "repeats step value 'New accounts'"),
        (waterfall, [], "between 1 and 30 rows"),
        (
            waterfall.replace('baseline="1200"', 'baseline="{{/start}}"'),
            steps,
            "baseline must be a literal finite number",
        ),
        (
            waterfall.replace('label_key="step"', 'label_key="{{/key}}"'),
            steps,
            "label_key must be a literal column name",
        ),
        (waterfall.replace(" />", ' total="1290" />'), steps, "WaterfallChart has no total attribute"),
        (beeswarm, [{"team": "North", "days": 4, "share": 2}], "share values must be numbers from 0 to 1, or null"),
        (beeswarm.replace('color_low_label="Low"', 'color_low_label="{{/low}}"'), points, "must be literal text"),
    ]:
        with pytest.raises(ValueError, match=message):
            validate_custom_artifact_component_data(source, {"rows": rows, "start": 1200, "key": "step", "low": "Low"})


def test_definition_rejects_one_key_bound_to_conflicting_attribute_enums() -> None:
    source = (
        "@surface account-snapshot catalog=basic\n\n"
        "@root\n"
        '<Column id="root" gap="{{/health}}">\n'
        '  <Text id="health" tone="{{/health}}">ok</Text>\n'
        "</Column>"
    )

    with pytest.raises(ValidationError, match="bound to attributes with no common allowed values"):
        CustomArtifactDefinition.model_validate(
            {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": {"health": "warning"}}
        )


def test_definition_accepts_one_key_bound_to_the_same_attribute_twice() -> None:
    source = (
        "@surface account-snapshot catalog=basic\n\n"
        "@root\n"
        '<Column id="root">\n'
        '  <Text id="first" tone="{{/health}}">ok</Text>\n'
        '  <Text id="second" tone="{{/health}}">ok</Text>\n'
        "</Column>"
    )

    definition = CustomArtifactDefinition.model_validate(
        {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": {"health": "warning"}}
    )

    assert enum_bound_data_keys(definition.mdx.source) == {
        "health": ("neutral", "positive", "warning", "critical", "info")
    }


def test_shared_enum_binding_uses_the_intersection_of_allowed_values() -> None:
    source = (
        "@surface centered catalog=basic\n@root\n"
        '<Row id="row" align="{{/alignment}}" justify="{{/alignment}}">'
        '<Text id="text">Centered</Text></Row>'
    )
    definition = CustomArtifactDefinition.model_validate(
        {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": {"alignment": "center"}}
    )
    assert enum_bound_data_keys(definition.mdx.source) == {"alignment": ("start", "center", "end")}


@pytest.mark.timeout(2)
@pytest.mark.parametrize("entry", ["component_value", "core_component_value", "definition"])
def test_unterminated_binding_cannot_exhaust_the_validation_worker(entry):
    # This source is within the 64 KiB authoring limit. It must remain literal
    # text without polynomial backtracking while searching for a closing delimiter.
    value = "{{" + " " * 20000
    if entry == "component_value":
        from framework.artifacts.a2mdx_components import resolve_component_value

        assert resolve_component_value(value, {}) == value
    elif entry == "core_component_value":
        validate_custom_artifact_component_data(
            f'@surface text catalog=basic\n@root\n<Icon id="icon" name="info" label="{value}" />', {}
        )
    else:
        validate_custom_artifact_component_data(
            f'@surface text catalog=basic\n@root\n<Text id="text">{value}</Text>', {}
        )


@pytest.mark.timeout(2)
@pytest.mark.parametrize(
    "root,message",
    [
        ("<" + " " * 50000 + "!", "@root must contain one JSX-like component tree"),
        ('<Text id="text" ' + "a" * 50000 + "/>", "attributes must use quoted string values"),
    ],
    ids=["unterminated-tag", "unquoted-attribute"],
)
def test_malformed_component_tags_cannot_exhaust_validation_worker(root, message):
    with pytest.raises(ValueError, match=message):
        validate_custom_artifact_component_data(f"@surface text catalog=basic\n@root\n{root}", {})


def test_bindings_preserve_literal_braces_in_existing_data_keys():
    from framework.artifacts.a2mdx_components import resolve_component_value

    data = {"external{{id": "record"}
    assert resolve_component_value("{{ /external{{id }}", data) == "record"
    assert resolve_component_value("Reference: {{ /external{{id }}", data) == "Reference: record"
    validate_custom_artifact_component_data(
        '@surface text catalog=basic\n@root\n<Text id="text">{{ /external{{id }}</Text>', data
    )


def _core_tag_fixtures() -> dict:
    import json
    from pathlib import Path

    return json.loads((Path(__file__).parents[2] / "fixtures" / "a2mdx_core_tags.json").read_text())


def test_core_tags_accept_full_catalog_and_literal_template_code() -> None:
    fixture = _core_tag_fixtures()
    definition = CustomArtifactDefinition.model_validate(
        {"mdx": {"source": fixture["source"], "catalog_id": "basic"}, "example_data": fixture["exampleData"]}
    )
    assert definition.example_data == fixture["exampleData"]


@pytest.mark.parametrize(
    "case",
    _core_tag_fixtures()["invalidStructure"] + _core_tag_fixtures()["invalidData"],
    ids=lambda case: case["name"],
)
def test_core_tags_reject_invalid_structure_and_values(case: dict) -> None:
    source = "@surface contract\n@root\n" + case["root"]
    with pytest.raises(ValidationError, match="(?i)" + case["error"]):
        CustomArtifactDefinition.model_validate(
            {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": case["data"]}
        )


def test_core_tag_runtime_validation_checks_dynamic_choice_membership() -> None:
    source = '@surface runtime\n@root\n<Dropdown id="pick" bind="/pick" label="Pick" options="{{/options}}" />'
    example = {"pick": "a", "options": [{"label": "A", "value": "a"}]}
    validate_custom_artifact_runtime_data(example, example, mdx_source=source)
    with pytest.raises(ValueError, match="option"):
        validate_custom_artifact_runtime_data(example, {**example, "pick": "missing"}, mdx_source=source)


def test_core_tag_runtime_validation_rejects_a_loading_container_hiding_bound_controls() -> None:
    source = (
        '@surface runtime\n@root\n<Empty id="parent" loading="{{/loading}}">'
        '<Toggle id="notify" bind="/notify" label="Notify" /></Empty>'
    )
    example = {"loading": False, "notify": False}
    validate_custom_artifact_runtime_data(example, example, mdx_source=source)
    with pytest.raises(ValueError, match="binding.*render"):
        validate_custom_artifact_runtime_data(example, {**example, "loading": True}, mdx_source=source)


@pytest.mark.parametrize(
    ("component", "message"),
    [
        ('<Link id="root" label="{{/}}" href="https://example.com" />', "missing data: /"),
        ('<Text id="root">{{/}}</Text>', "missing example data: /"),
    ],
)
def test_root_data_path_names_no_key(component: str, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        CustomArtifactDefinition.model_validate(
            {
                "mdx": {"source": f"@surface root-path catalog=basic\n@root\n{component}", "catalog_id": "basic"},
                "example_data": {"": "Source"},
            }
        )
