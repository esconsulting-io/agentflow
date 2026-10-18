"""Bad search choices must not pass because the agent answered from luck or memory."""

import jsonschema
import pytest

from scripts.eval.kb_routing_annotations import RoutingAnnotation, RoutingSearch, audit_routing

pytestmark = pytest.mark.unit

CATALOG = {
    "0d133a5a-e2d6-4d15-afd6-c4b066005abc": "Microsoft FY2025",
    "e6265648-4b47-4bcd-9479-2887de7bfe7e": "NIST CSF 2.0",
}
MICROSOFT = next(iter(CATALOG))


def annotation(**assessments):
    return RoutingAnnotation.model_validate(
        {
            "queries": {
                key: {"useful": useful, "unnecessary": unnecessary, "reason": "Source-grounded query review"}
                for key, (useful, unnecessary) in assessments.items()
            },
            "critique": "Reviewed search choices",
        }
    )


@pytest.mark.parametrize("scope", [[MICROSOFT], ["Microsoft FY2025"]])
def test_exact_ids_and_names_pass_but_invalid_extra_or_irrelevant_scope_never_does(scope):
    def audit(tokens):
        return audit_routing(
            [RoutingSearch("search-1", "operating cash flow FY2025 FY2024", tokens)],
            annotation(**{"search-1": (True, False)}),
            catalog=CATALOG,
            required_knowledge_base_ids={MICROSOFT},
            catalog_discovery_calls=1,
        )

    assert audit(scope).passed
    invalid = audit(scope + ["0d133a5a-e2d-4d15-afd6-c4b066005abc"])
    assert not invalid.passed
    assert invalid.problems == ("search-1: invalid or ambiguous scope token '0d133a5a-e2d-4d15-afd6-c4b066005abc'",)
    assert not audit(scope + ["NIST CSF 2.0"]).passed
    assert not audit(None).passed
    assert not audit(["microsoft fy2025"]).passed
    assert not audit([]).passed


def test_required_search_and_self_contained_turns_use_the_actual_executed_calls():
    empty = annotation()
    assert audit_routing(
        [], empty, catalog=CATALOG, required_knowledge_base_ids=set(), catalog_discovery_calls=0
    ).passed
    assert not audit_routing(
        [], empty, catalog=CATALOG, required_knowledge_base_ids=set(), catalog_discovery_calls=1
    ).passed
    assert not audit_routing(
        [], empty, catalog=CATALOG, required_knowledge_base_ids={MICROSOFT}, catalog_discovery_calls=1
    ).passed
    assert not audit_routing(
        [RoutingSearch("search-1", "cash flow", [MICROSOFT])],
        annotation(**{"search-1": (True, False)}),
        catalog=CATALOG,
        required_knowledge_base_ids=set(),
        catalog_discovery_calls=0,
    ).passed


@pytest.mark.parametrize("assessment", [(False, False), (True, True)])
def test_unhelpful_or_unnecessary_queries_cannot_hide_behind_a_valid_source(assessment):
    result = audit_routing(
        [RoutingSearch("search-1", "cash flow", [MICROSOFT])],
        annotation(**{"search-1": assessment}),
        catalog=CATALOG,
        required_knowledge_base_ids={MICROSOFT},
        catalog_discovery_calls=0,
    )
    assert not result.passed
    assert len(result.problems) == 1


def test_each_executed_search_requires_its_own_assessment_at_schema_and_score_boundaries():
    searches = [RoutingSearch("search-1", "cash flow", [MICROSOFT])]
    schema = RoutingAnnotation.response_format(searches)["json_schema"]["schema"]
    complete = annotation(**{"search-1": (True, False)}).model_dump()
    jsonschema.validate(complete, schema)
    for incomplete in [annotation().model_dump(), annotation(**{"search-2": (True, False)}).model_dump()]:
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(incomplete, schema)
        with pytest.raises(ValueError, match="exactly once"):
            audit_routing(
                searches,
                RoutingAnnotation.model_validate(incomplete),
                catalog=CATALOG,
                required_knowledge_base_ids={MICROSOFT},
                catalog_discovery_calls=0,
            )
    with pytest.raises(ValueError, match="unique"):
        RoutingAnnotation.response_format(searches + searches)
    with pytest.raises(ValueError, match="exactly once"):
        audit_routing(
            searches + searches,
            annotation(**{"search-1": (True, False)}),
            catalog=CATALOG,
            required_knowledge_base_ids={MICROSOFT},
            catalog_discovery_calls=0,
        )


def test_ambiguous_catalog_names_and_missing_cross_source_searches_fail_clearly():
    searches = [RoutingSearch("search-1", "cash flow", [MICROSOFT])]
    assessed = annotation(**{"search-1": (True, False)})
    assert not audit_routing(
        searches, assessed, catalog=CATALOG, required_knowledge_base_ids=set(CATALOG), catalog_discovery_calls=0
    ).passed
    duplicate_names = dict.fromkeys(CATALOG, "Annual report")
    assert not audit_routing(
        [RoutingSearch("search-1", "cash flow", ["Annual report"])],
        assessed,
        catalog=duplicate_names,
        required_knowledge_base_ids={MICROSOFT},
        catalog_discovery_calls=0,
    ).passed
    with pytest.raises(ValueError, match="available catalog"):
        audit_routing(
            searches,
            assessed,
            catalog=CATALOG,
            required_knowledge_base_ids={"unknown-source"},
            catalog_discovery_calls=0,
        )
