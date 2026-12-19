"""The bytecode the xdist controller prepares is the bytecode each worker's pytest would have written."""

from pathlib import Path
from types import SimpleNamespace

from _pytest.assertion import rewrite
import pytest

from tests.fixtures.compiled_tests import compile_selected_tests


def test_workers_find_the_bytecode_of_every_selected_test_module(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    modules = [tmp_path / "nested" / f"test_{number}.py" for number in range(100)]
    modules[0].parent.mkdir()
    for number, module in enumerate(modules):
        module.write_text(f"def test_sum():\n    total = {number} + 1\n    assert total == {number}, 'sum'\n")
    broken = tmp_path / "test_broken.py"
    broken.write_text("def test_sum(:\n")
    (tmp_path / "helper.py").write_text("VALUE = 1\n")
    edited = modules[7]
    config = SimpleNamespace(
        args=[str(tmp_path)],
        getini=request.config.getini,
        invocation_params=SimpleNamespace(dir=tmp_path),
    )

    compile_selected_tests(config, workers=2)

    for module in modules:
        bytecode = rewrite.get_cache_dir(module) / f"{module.stem}{rewrite.PYC_TAIL}"
        assert rewrite._read_pyc(module, bytecode) == rewrite._rewrite_test(module, request.config)[1]
    written = {path.name.partition(".")[0] for path in rewrite.get_cache_dir(edited).glob(f"*{rewrite.PYC_TAIL}")}
    assert written == {module.stem for module in modules}

    # A worker never uses bytecode of an earlier version of the module.
    edited.write_text("def test_sum():\n    assert False\n")
    assert rewrite._read_pyc(edited, rewrite.get_cache_dir(edited) / f"{edited.stem}{rewrite.PYC_TAIL}") is None
