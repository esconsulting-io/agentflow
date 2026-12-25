"""Whole-repo rules without per-file fixtures: TEST-3/shared-fixture and ORG-2/services-files run over a tiny tree."""

from __future__ import annotations

from collections import Counter
from pathlib import Path

from rules import org_2_services_files, test_3_shared_fixture
from rules.engine.repo import Repo

FIXTURE = "import pytest\n\n\n@pytest.fixture\ndef {name}():\n    return 1\n"


def _write(root: Path, files: dict[str, str]) -> Repo:
    for path, text in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return Repo(root)


def test_shared_fixture_counts_each_module_of_a_name_defined_three_times(tmp_path: Path) -> None:
    repo = _write(
        tmp_path,
        {
            "tests/unit/a/test_a.py": FIXTURE.format(name="client"),
            "tests/unit/b/test_b.py": FIXTURE.format(name="client"),
            "tests/component/test_c.py": FIXTURE.format(name="client") + FIXTURE.format(name="only_twice"),
            "tests/unit/test_d.py": FIXTURE.format(name="only_twice"),
            "agentflow_core/not_a_test.py": FIXTURE.format(name="client"),
        },
    )

    findings = list(test_3_shared_fixture.run(repo))

    assert sorted(finding.path for finding in findings) == [
        "tests/component/test_c.py",
        "tests/unit/a/test_a.py",
        "tests/unit/b/test_b.py",
    ]
    assert {finding.message for finding in findings} == {"fixture 'client' is defined in 3 modules"}


def test_shared_fixture_recognises_pytest_asyncio_and_bare_fixture_decorators(tmp_path: Path) -> None:
    variants = [
        "import pytest_asyncio\n\n\n@pytest_asyncio.fixture\nasync def db():\n    return 1\n",
        "from pytest import fixture\n\n\n@fixture(scope='module')\ndef db():\n    return 1\n",
        "import pytest\n\n\n@pytest.fixture()\ndef db():\n    return 1\n",
    ]
    repo = _write(tmp_path, {f"tests/unit/test_{index}.py": text for index, text in enumerate(variants)})

    assert len(list(test_3_shared_fixture.run(repo))) == 3


def test_services_files_count_every_module_on_the_package_init(tmp_path: Path) -> None:
    repo = _write(
        tmp_path,
        {
            "agentflow_core/services/__init__.py": "",
            "agentflow_core/services/a_service.py": "",
            "agentflow_core/services/sub/b_service.py": "",
            "agentflow_core/services/notes.md": "",
            "agentflow_core/execution/c.py": "",
        },
    )

    findings = list(org_2_services_files.run(repo))

    assert org_2_services_files.RULE.mode == "block"
    assert Counter(finding.baseline_key for finding in findings) == {"agentflow_core/services/__init__.py": 3}
