import pytest

from agentflow_core.scripts.cleanup_test_kbs import _looks_like_test_kb_name


@pytest.mark.parametrize(
    "name",
    [
        "TestKB_1779239560_b994db2b",
        "test_kb_e2e_18d0973f",
        "AcmeKB_8aeace8a",
        "scratch upload",
        "fixture knowledge base",
    ],
)
def test_cleanup_script_flags_test_kb_names(name: str) -> None:
    assert _looks_like_test_kb_name(name) is True


@pytest.mark.parametrize(
    "name",
    [
        "Production Operations Handbook",
        "Public Documentation",
        "Fabrikam Supply Chain Operations Playbook",
        None,
        "",
    ],
)
def test_cleanup_script_leaves_non_test_kb_names_unflagged(name: str | None) -> None:
    assert _looks_like_test_kb_name(name) is False
