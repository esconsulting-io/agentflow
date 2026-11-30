"""Convert current semantic artifact definitions, retaining instances and definition history.

The emitter and preflight are frozen here, independent of future runtime code. An
unrepresentable row aborts the upgrade before any catalog write. Downgrade is
intentionally refused: authored definitions can change after this conversion.
"""

from datetime import date
import hashlib
import json
import math
import re

from alembic import op
import sqlalchemy as sa

revision = "0431_custom_artifact_a2mdx"
down_revision = "0430_foreground_continuation"
branch_labels = None
depends_on = None
backward_compatible = False

_FIELDS = (
    "name",
    "description",
    "body",
    "label",
    "icon",
    "default_status",
    "in_progress_status",
    "actions",
    "requires_review",
    "review_resolves_on",
    "supports_streaming",
    "display_mode",
    "summarizer_name",
    "render_spec",
    "example_content",
    "mdx_source",
    "example_data",
)
_CURRENCY_TEXT = (
    "ADP AED AFA AFN ALK ALL AMD ANG AOA AOK AON AOR ARA ARL ARM ARP ARS ATS AUD AWG "
    "AZM AZN BAD BAM BAN BBD BDT BEC BEF BEL BGL BGM BGN BGO BHD BIF BMD BND BOB BOL "
    "BOP BOV BRB BRC BRE BRL BRN BRR BRZ BSD BTN BUK BWP BYB BYN BYR BZD CAD CDF CHE "
    "CHF CHW CLE CLF CLP CNH CNX CNY COP COU CRC CSD CSK CUC CUP CVE CYP CZK DDM DEM "
    "DJF DKK DOP DZD ECS ECV EEK EGP ERN ESA ESB ESP ETB EUR FIM FJD FKP FRF GBP GEK "
    "GEL GHC GHS GIP GMD GNF GNS GQE GRD GTQ GWE GWP GYD HKD HNL HRD HRK HTG HUF IDR "
    "IEP ILP ILR ILS INR IQD IRR ISJ ISK ITL JMD JOD JPY KES KGS KHR KMF KPW KRH KRO "
    "KRW KWD KYD KZT LAK LBP LKR LRD LSL LTL LTT LUC LUF LUL LVL LVR LYD MAD MAF MCF "
    "MDC MDL MGA MGF MKD MKN MLF MMK MNT MOP MRO MRU MTL MTP MUR MVP MVR MWK MXN MXP "
    "MXV MYR MZE MZM MZN NAD NGN NIC NIO NLG NOK NPR NZD OMR PAB PEI PEN PES PGK PHP "
    "PKR PLN PLZ PTE PYG QAR RHD ROL RON RSD RUB RUR RWF SAR SBD SCR SDD SDG SDP SEK "
    "SGD SHP SIT SKK SLE SLL SOS SRD SRG SSP STD STN SUR SVC SYP SZL THB TJR TJS TMM "
    "TMT TND TOP TPE TRL TRY TTD TWD TZS UAH UAK UGS UGX USD USN USS UYI UYP UYU UYW "
    "UZS VEB VED VEF VES VND VNN VUV WST XAF XAG XAU XBA XBB XBC XBD XCD XCG XDR XEU "
    "XFO XFU XOF XPD XPF XPT XRE XSU XTS XUA XXX YDD YER YUD YUM YUN YUR ZAL ZAR ZMK "
    "ZMW ZRN ZRZ ZWD ZWG ZWL ZWR "
)
_CURRENCIES = frozenset(_CURRENCY_TEXT.split())
_TONES = {"neutral", "positive", "warning", "critical", "info"}
_PRESENTATION_NOTE = (
    "\n\nThe catalog owns the A2MDX presentation. Emit only the existing JSON data contract, "
    "not rendering instructions."
)
_KINDS = {
    "text": set(),
    "list": set(),
    "number": {"decimal_places"},
    "currency": {"currency", "decimal_places"},
    "percentage": {"decimal_places"},
    "date": {"date_style"},
    "status": {"options"},
    "select": {"options", "required", "helper_text"},
}


def _text(value, maximum):
    if not isinstance(value, str) or not value.strip() or value != value.strip() or len(value) > maximum:
        raise ValueError("Invalid semantic renderer text")
    return value


def _key(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-z_][a-z0-9_]{0,63}", value):
        raise ValueError("Invalid semantic renderer key")
    return value


def _fields(spec):
    if (
        not isinstance(spec, dict)
        or set(spec) != {"version", "sections"}
        or type(spec["version"]) is not int
        or spec["version"] != 1
    ):
        raise ValueError("Expected semantic renderer version 1")
    sections = spec["sections"]
    if not isinstance(sections, list) or not 1 <= len(sections) <= 6:
        raise ValueError("Invalid semantic renderer sections")
    keys, section_keys, result = set(), set(), []
    for section in sections:
        if not isinstance(section, dict) or set(section) - {"key", "title", "description", "fields"}:
            raise ValueError("Invalid semantic renderer section")
        key = _key(section["key"])
        if key in section_keys:
            raise ValueError("Duplicate semantic section")
        section_keys.add(key)
        _text(section["title"], 100)
        if section.get("description") is not None:
            _text(section["description"], 240)
        fields = section["fields"]
        if not isinstance(fields, list) or not 1 <= len(fields) <= 12:
            raise ValueError("Invalid semantic renderer fields")
        for field in fields:
            if not isinstance(field, dict) or field.get("kind") not in _KINDS:
                raise ValueError("Unsupported semantic field")
            kind = field["kind"]
            if set(field) - ({"key", "label", "kind"} | _KINDS[kind]):
                raise ValueError("Unknown semantic field attributes")
            key = _key(field["key"])
            if key in keys:
                raise ValueError("Duplicate semantic field")
            keys.add(key)
            _text(field["label"], 100)
            if kind in {"number", "currency", "percentage"}:
                places = field.get("decimal_places", 0 if kind == "percentage" else 2)
                if type(places) is not int or not 0 <= places <= 4:
                    raise ValueError("Invalid semantic decimal precision")
            if kind == "currency" and field.get("currency") not in _CURRENCIES:
                raise ValueError("Invalid semantic currency")
            if kind == "date" and field.get("date_style", "medium") not in {"short", "medium", "long"}:
                raise ValueError("Invalid semantic date style")
            if kind == "select":
                if type(field.get("required", True)) is not bool:
                    raise ValueError("Invalid semantic selection requirement")
                if field.get("helper_text") is not None:
                    _text(field["helper_text"], 240)
            if kind in {"status", "select"}:
                options = field["options"]
                if not isinstance(options, list) or not 2 <= len(options) <= (12 if kind == "status" else 20):
                    raise ValueError("Invalid semantic options")
                values = set()
                for option in options:
                    if not isinstance(option, dict) or set(option) != (
                        {"value", "label", "tone"} if kind == "status" else {"value", "label"}
                    ):
                        raise ValueError("Invalid semantic option")
                    value = option["value"]
                    if (
                        not isinstance(value, str)
                        or len(value) > 64
                        or not re.fullmatch(r"[a-z0-9]+(?:_[a-z0-9]+)*", value)
                        or value in values
                    ):
                        raise ValueError("Invalid or duplicate semantic option value")
                    values.add(value)
                    _text(option["label"], 100)
                    if kind == "status" and option["tone"] not in _TONES:
                        raise ValueError("Invalid semantic status tone")
            result.append(field)
    if len(result) > 12:
        raise ValueError("Too many semantic fields")
    return result


def validate_content(fields, content):
    if not isinstance(content, dict) or set(content) != {field["key"] for field in fields}:
        raise ValueError("Semantic artifact keys differ from the definition")
    for field in fields:
        value, kind = content[field["key"]], field["kind"]
        if kind in {"number", "currency", "percentage"}:
            if type(value) not in {int, float} or not math.isfinite(value):
                raise ValueError("Invalid semantic numeric content")
            if kind == "percentage" and not 0 <= value <= 100:
                raise ValueError("Semantic percentage is outside 0 through 100")
        elif kind == "date":
            if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                raise ValueError("Invalid semantic date content")
            date.fromisoformat(value)
        elif kind in {"status", "select"}:
            if value is None and kind == "select" and not field.get("required", True):
                continue
            if not isinstance(value, str) or value not in {option["value"] for option in field["options"]}:
                raise ValueError("Invalid semantic selection content")
        elif kind == "list":
            if (
                not isinstance(value, list)
                or not value
                or any(not isinstance(item, str) or not item.strip() for item in value)
            ):
                raise ValueError("Invalid semantic list content")
        elif not isinstance(value, str) or not value.strip():
            raise ValueError("Invalid semantic text content")


def convert_definition(spec, example):
    fields = _fields(spec)
    validate_content(fields, example)
    if len(json.dumps(example, ensure_ascii=False, separators=(",", ":")).encode()) > 65536:
        raise ValueError("Semantic example exceeds the A2MDX 64KiB limit")
    constants, keys = {}, {field["key"] for field in fields}

    def constant(value):
        key = f"_display_{len(constants)}"
        while key in keys:
            key += "_"
        constants[key] = value
        return "{{/" + key + "}}"

    lines = ['<Column id="root" gap="lg">']
    for index, section in enumerate(spec["sections"]):
        lines.extend(
            [
                f'<Column id="section-{index}" gap="sm">',
                f'<Text id="heading-{index}" variant="h3">{constant(section["title"])}</Text>',
            ]
        )
        if section.get("description") is not None:
            lines.append(f'<Text id="description-{index}" variant="caption">{constant(section["description"])}</Text>')
        for field_index, field in enumerate(section["fields"]):
            key, kind = field["key"], field["kind"]
            label, value = constant(field["label"]), "{{/" + key + "}}"
            if kind in {"number", "currency", "percentage"}:
                if field_index == 0 or section["fields"][field_index - 1]["kind"] not in {
                    "number",
                    "currency",
                    "percentage",
                }:
                    lines.append(f'<Grid id="metrics-{index}-{field_index}" columns="auto" gap="md">')
                fmt = {"number": "number", "currency": "currency", "percentage": "percent"}[kind]
                places = field.get("decimal_places", 0 if kind == "percentage" else 2)
                extra = (
                    f' currency="{field["currency"]}"'
                    if kind == "currency"
                    else ' percent_scale="whole" min="0" max="100"'
                    if kind == "percentage"
                    else ""
                )
                lines.append(
                    f'<Metric id="value-{key}" label="{label}" value="{value}" format="{fmt}" '
                    f'decimal_places="{places}" locale="browser"{extra} />'
                )
                if field_index == len(section["fields"]) - 1 or section["fields"][field_index + 1]["kind"] not in {
                    "number",
                    "currency",
                    "percentage",
                }:
                    lines.append("</Grid>")
                continue
            if kind == "select":
                nullable = "false" if field.get("required", True) else "true"
                helper = (
                    f' description="{constant(field["helper_text"])}"' if field.get("helper_text") is not None else ""
                )
                lines.append(
                    f'<Dropdown id="value-{key}" bind="/{key}" label="{label}" '
                    f'options="{constant(field["options"])}" nullable="{nullable}" save="change"{helper} />'
                )
                continue
            lines.extend(
                [
                    f'<Field id="field-{key}" orientation="horizontal" labelWidth="compact">',
                    f'<Text id="label-{key}" variant="caption">{label}</Text>',
                ]
            )
            if kind == "date":
                lines.append(
                    f'<Text id="value-{key}" format="date" date_style="{field.get("date_style", "medium")}" '
                    f'value="{value}" />'
                )
            elif kind == "status":
                lines.append(f'<Status id="value-{key}" label="{value}" options="{constant(field["options"])}" />')
            elif kind == "list":
                lines.append(f'<List id="value-{key}" items="{value}" required="true" />')
            else:
                lines.append(f'<Text id="value-{key}" value="{value}" required="true" preserve_whitespace="true" />')
            lines.append("</Field>")
        lines.append("</Column>")
    lines.append("</Column>")
    source = (
        "@surface artifact catalog=basic\n@data\n"
        + json.dumps(constants, ensure_ascii=False, separators=(",", ":"))
        + "\n@root\n"
        + "\n".join(lines)
    )
    if len(source.encode()) > 65536:
        raise ValueError("Semantic renderer exceeds the A2MDX 64KiB limit")
    return source


def _catalog_rows(bind):
    after = None
    while True:
        query = "SELECT * FROM artifacts WHERE render_spec IS NOT NULL"
        if after is not None:
            query += " AND id>:after"
        rows = bind.execute(sa.text(query + " ORDER BY id LIMIT 100"), {"after": after}).mappings().all()
        if not rows:
            return
        yield from rows
        after = rows[-1]["id"]


def _write_batch(bind, batch):
    history, updates = [], []
    for row in batch:
        definition = {key: row[key] for key in _FIELDS}
        document = {
            "definition": definition,
            "sha256": hashlib.sha256(
                json.dumps(definition, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
            ).hexdigest(),
        }
        history.append({"id": row["id"], "revision": row["revision"], "document": json.dumps(document)})
        body = row["body"] + _PRESENTATION_NOTE
        updates.append(
            {
                "id": row["id"],
                "source": convert_definition(row["render_spec"], row["example_content"]),
                "example": json.dumps(row["example_content"]),
                "body": body,
            }
        )
    bind.execute(
        sa.text("""
        INSERT INTO artifact_definition_versions (artifact_type_id, revision, document)
        VALUES (:id, :revision, CAST(:document AS jsonb))
    """),
        history,
    )
    bind.execute(
        sa.text("""
        UPDATE artifacts SET render_spec=NULL, example_content=NULL, mdx_source=:source,
            example_data=CAST(:example AS jsonb), body=:body, revision=revision+1, updated_at=CURRENT_TIMESTAMP
        WHERE id=:id
    """),
        updates,
    )


def upgrade():
    bind = op.get_bind()
    bind.execute(
        sa.text("LOCK TABLE artifacts, artifact_instances, artifact_definition_versions IN SHARE ROW EXCLUSIVE MODE")
    )
    conflicting_history = bind.execute(
        sa.text("""
        SELECT artifact.id FROM artifacts AS artifact
        JOIN artifact_definition_versions AS version
          ON version.artifact_type_id=artifact.id AND version.revision=artifact.revision
        WHERE artifact.render_spec IS NOT NULL LIMIT 1
    """)
    ).scalar_one_or_none()
    if conflicting_history is not None:
        raise ValueError(f"Artifact type {conflicting_history} already archives its current revision")
    # Preflight both definitions and all instance contents before the first write.
    for row in _catalog_rows(bind):
        try:
            if row["mdx_source"] is not None or row["example_data"] is not None or row["supports_streaming"]:
                raise ValueError("Semantic renderer has conflicting runtime configuration")
            if not isinstance(row["body"], str) or not row["body"].strip():
                raise ValueError("Semantic renderer has no authored teaching body")
            if len(row["body"] + _PRESENTATION_NOTE) > 32000:
                raise ValueError("Converted teaching body exceeds the 32,000-character spec limit")
            convert_definition(row["render_spec"], row["example_content"])
        except (ValueError, KeyError, TypeError, OverflowError) as exc:
            raise ValueError(f"Artifact type {row['id']} cannot convert to A2MDX: {exc}") from exc
    instances = """
        SELECT instance.id, instance.content, artifact.id AS type_id, artifact.render_spec
        FROM artifact_instances AS instance JOIN artifacts AS artifact ON artifact.name=instance.artifact_type
        WHERE artifact.render_spec IS NOT NULL
    """
    previous_type, fields, after = None, [], None
    while True:
        query = instances
        if after is not None:
            query += " AND (artifact.id, instance.id)>(:type_id, :instance_id)"
        rows = bind.execute(
            sa.text(query + " ORDER BY artifact.id, instance.id LIMIT 100"),
            {"type_id": after[0], "instance_id": after[1]} if after is not None else {},
        ).all()
        if not rows:
            break
        for row in rows:
            if row.type_id != previous_type:
                previous_type, fields = row.type_id, _fields(row.render_spec)
            try:
                validate_content(fields, row.content)
            except (ValueError, TypeError, OverflowError) as exc:
                raise ValueError(f"Stored artifact {row.id} cannot retain its renderer") from exc
        after = rows[-1].type_id, rows[-1].id
    batch = []
    for row in _catalog_rows(bind):
        batch.append(row)
        if len(batch) == 100:
            _write_batch(bind, batch)
            batch = []
    if batch:
        _write_batch(bind, batch)
    op.create_check_constraint(
        "ck_artifacts_legacy_renderer_retired", "artifacts", "render_spec IS NULL AND example_content IS NULL"
    )


def downgrade():
    raise RuntimeError(
        "A2MDX conversion retains immutable pre-conversion definitions; "
        "automatic downgrade would overwrite later authored changes"
    )
