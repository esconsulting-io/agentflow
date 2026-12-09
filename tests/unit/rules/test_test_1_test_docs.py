"""TEST-1/test-docs: stale generated blocks and unresolved markers, paths and make targets are reported."""

from __future__ import annotations

from pathlib import Path

from rules.test_1_test_docs import CONTRIBUTING, CURSOR_RULE, DIRECTORIES, README, problems, regenerate, render_blocks

_PYPROJECT = """
[tool.pytest.ini_options]
markers = [
    "integration: several components",
    "live: needs a live server",
]
"""
_SHARDING = """
PARALLEL_TEST_ROOTS = frozenset({("tests", "component"), ("tests", "unit")})
SERIAL_MARKERS = frozenset({"integration"})
"""
_RUNNER = 'CI_TEST_MARK_EXPRESSION="${CI_TEST_MARK_EXPRESSION:-not live}"\n'
_MAKEFILE = "SHARDS := shard-0 shard-1\n\ntest: ## Run tests\n\t@true\n\n$(SHARDS): shard-%:\n\t@true\n"


def _block(name: str) -> str:
    return f"<!-- generated:{name} by scripts/gen_test_docs.py; do not edit -->\n<!-- /generated:{name} -->\n"


def _repo(root: Path) -> Path:
    (root / "scripts").mkdir()
    (root / "pyproject.toml").write_text(_PYPROJECT, encoding="utf-8")
    (root / "scripts" / "ci_test_sharding.py").write_text(_SHARDING, encoding="utf-8")
    (root / "scripts" / "run_ci_tests.sh").write_text(_RUNNER, encoding="utf-8")
    for named in ("gen_test_docs.py", "stack_e2e.sh"):  # named by the generated blocks
        (root / "scripts" / named).write_text("", encoding="utf-8")
    (root / "Makefile").write_text(_MAKEFILE, encoding="utf-8")
    for name in DIRECTORIES:
        (root / "tests" / name).mkdir(parents=True)
        (root / "tests" / name / "test_example.py").write_text("def test_x():\n    pass\n", encoding="utf-8")
    (root / ".cursor" / "rules").mkdir(parents=True)
    (root / README).write_text(f"# Tests\n\n{_block('test-directories')}\n{_block('test-markers')}", encoding="utf-8")
    (root / CURSOR_RULE).write_text(f"# Testing\n\n{_block('test-tree')}", encoding="utf-8")
    (root / CONTRIBUTING).write_text("Make sure to run `make test`.\n", encoding="utf-8")
    for path, blocks in render_blocks(root).items():
        (root / path).write_text(regenerate((root / path).read_text(encoding="utf-8"), blocks), encoding="utf-8")
    return root


def test_generated_docs_report_nothing(tmp_path: Path) -> None:
    repo = _repo(tmp_path)

    assert list(problems(repo)) == []
    readme = (repo / README).read_text(encoding="utf-8")
    assert "| `live` | needs a live server | deselected by default" in readme
    assert "| `integration` | several components | database-security shards only" in readme
    assert "| `tests/unit/` | pure Python behaviour; no services | unit shards; no services |" in readme
    assert "  unit/" in (repo / CURSOR_RULE).read_text(encoding="utf-8")


def test_a_new_marker_makes_the_readme_stale(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    pyproject = repo / "pyproject.toml"
    pyproject.write_text(_PYPROJECT.replace('    "live:', '    "slow: takes long",\n    "live:'), encoding="utf-8")

    assert list(problems(repo)) == [(README, 0, "generated block is stale: run `python scripts/gen_test_docs.py`")]


def test_a_new_directory_must_be_described(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "tests" / "smoke").mkdir()
    (repo / "tests" / "smoke" / "test_smoke.py").write_text("", encoding="utf-8")

    assert (
        README,
        0,
        "tests/smoke/ is not described: add it to DIRECTORIES in rules/test_1_test_docs.py",
    ) in list(problems(repo))


def test_unresolved_markers_paths_and_make_targets_are_reported(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / CONTRIBUTING).write_text(
        "\n".join(
            [
                "Make sure the suite passes; `make shard-1` runs one shard.",
                "```bash",
                'uv run pytest tests/unit -m "not live and not slow"',
                "make test",
                "make test-everything",
                "uv run pytest tests/knowledge tests/results/load",
                "```",
                "Mark it `@pytest.mark.smoke` or `@pytest.mark.parametrize`; see scripts/run_ci_tests.sh.",
            ]
        ),
        encoding="utf-8",
    )

    assert [(line, message) for path, line, message in problems(repo) if path == CONTRIBUTING] == [
        (3, "`-m` names marker `slow`, which pyproject.toml does not register"),
        (5, "`make test-everything` is not a Makefile target"),
        (6, "`tests/knowledge` does not exist"),
        (8, "`pytest.mark.smoke` is not a registered marker"),
    ]
