"""Which tests ``make test-changed`` picks from a recorded test map (``scripts/local_tests/selection.py``)."""

from __future__ import annotations

import contextlib
import json
from pathlib import Path
import sqlite3
import subprocess
import time

import pytest

from scripts.local_tests import code_facts, selection, test_map

PRICES = "framework/prices.py"
OTHER = "tests/unit/test_other.py"
CART = "framework/cart.py"
FILES = {
    "framework/__init__.py": "",
    # Tracked Python that is not a module of the application, importing one that is.
    "rules/fixtures/bad/example.py": "import framework.cart\n",
    PRICES: (
        "from functools import lru_cache\n"
        "RATE = 2\n"
        "def total(count):\n    return count * RATE\n"
        "def label():\n    return 'price'\n"
        "@lru_cache\ndef table():\n    return [1]\n"
        "def first():\n    return table()[0]\n"
    ),
    CART: (
        "from framework.prices import total as price\n"
        "class Cart:\n"
        "    limit = 3\n"
        "    def cost(self):\n        return price(1)\n"
        "    def room(self):\n        return self.limit\n"
        "class SmallCart(Cart):\n"
        "    def size(self):\n        return 1\n"
    ),
    "framework/orders.py": "class Order:\n    __tablename__ = 'orders'\ndef load():\n    return Order\n",
    "migrations/versions/0001.py": "def upgrade():\n    run('ALTER TABLE orders ADD note text')\n",
    "framework/rates.json": "{}",
    "tests/unit/test_shop.py": "".join(
        f"def test_{name}():\n    pass\n"
        for name in ("total", "label", "table", "first", "cost", "room", "small", "load", "rates")
    ),
    "tests/unit/test_sql.py": "def test_sql():\n    run('SELECT 1 FROM orders')\n",
    OTHER: "def test_other():\n    pass\n",
}
SHOP = "tests/unit/test_shop.py::test_"
ENTERED = {
    "total": [(PRICES, "total")],
    "label": [(PRICES, "label")],
    # Only the first test to ask for the table enters the function that makes it.
    "table": [(PRICES, "table")],
    "first": [(PRICES, "first")],
    "cost": [(CART, "Cart.cost"), (PRICES, "total")],
    "room": [(CART, "Cart.room")],
    "small": [(CART, "SmallCart.size")],
    "load": [("framework/orders.py", "load")],
    "rates": [("framework/rates.json", "<file>")],
}


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A repository and, beside it, the map recorded from it."""
    root = tmp_path / "repository"
    for name, text in FILES.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    commit(root)
    tests = {f"{SHOP}{name}": entries for name, entries in ENTERED.items()}
    tests["tests/unit/test_sql.py::test_sql"] = []
    # Enough unrelated tests that no function above counts as shared by all.
    tests |= {f"tests/unit/test_other.py::test_other[{number}]": [] for number in range(20)}
    record(tmp_path, tests)
    test_map.build(tmp_path / "map.sqlite", tmp_path / "recordings", root)
    return root


def commit(root: Path) -> None:
    identity = ["-c", "user.name=tests", "-c", "user.email=tests@localhost"]
    for command in (["init", "-q"], ["add", "-A"], [*identity, "commit", "-qm", "files", "--allow-empty"]):
        subprocess.run(["git", "-C", str(root), *command], check=True)


def record(directory: Path, tests: dict[str, list[tuple[str, str]]], **extra: list[str]) -> None:
    entries = sorted({entry for entered in tests.values() for entry in entered})
    recording = {
        "entries": entries,
        "tests": {name: [entries.index(entry) for entry in entered] for name, entered in tests.items()},
        "collected": [*tests],
        "failed": [],
        **extra,
    }
    (directory / "recordings").mkdir(exist_ok=True)
    (directory / "recordings/1.json").write_text(json.dumps(recording))


def choose(root: Path, edits: dict[str, str | None], *, age_days: float = 0) -> selection.Choice:
    change = {}
    for name, text in edits.items():
        change[name] = (FILES.get(name), text)
        if text is None:
            (root / name).unlink()
        else:
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text)
    commit(root)
    return selection.choose(root.parent / "map.sqlite", change, time.time() + age_days * 86400, root)


def picked(choice: selection.Choice) -> set[str]:
    """The short names of the recorded tests that would run."""
    names = {f"{SHOP}{name}": name for name in ENTERED} | {"tests/unit/test_sql.py::test_sql": "sql"}
    return {
        short
        for name, short in names.items()
        if name.partition("::")[0] in choice.modules and name not in choice.deselect
    }


@pytest.mark.parametrize(
    ("path", "old", "new", "tests"),
    [
        pytest.param(PRICES, "'price'", "'cost'", {"label"}, id="function body"),
        pytest.param(PRICES, "RATE = 2", "RATE = 3", {"total", "cost"}, id="constant a function uses"),
        pytest.param(PRICES, "total(count)", "total(count, tax=0)", {"total", "cost"}, id="signature"),
        pytest.param(PRICES, "def total", "def sum_up", {"total", "cost"}, id="renamed function and its importer"),
        pytest.param(PRICES, "return [1]", "return [2]", {"table", "first"}, id="cached result used by a later test"),
        pytest.param(CART, "limit = 3", "limit = 4", {"room"}, id="class attribute"),
        pytest.param(CART, "def size", "def cost", {"small"}, id="method that becomes an override"),
        pytest.param("framework/rates.json", "{}", "[]", {"rates"}, id="file a test reads"),
        pytest.param("migrations/versions/0001.py", "note", "memo", {"load", "sql"}, id="table a migration changes"),
        pytest.param(PRICES, "def label", "# a comment\ndef label", set(), id="comment"),
    ],
)
def test_a_change_selects_the_tests_that_use_it(root: Path, path: str, old: str, new: str, tests: set[str]) -> None:
    assert old in FILES[path]
    assert picked(choose(root, {path: FILES[path].replace(old, new)})) == tests


def test_what_the_map_does_not_know_is_selected_by_imports(root: Path) -> None:
    edits = {
        "app/new.py": "VALUE = 1\n",
        "tests/unit/test_new.py": "from app.new import VALUE\ndef test_new():\n    pass\n",
        "tests/unit/test_sql.py": "import app.new\n" + FILES["tests/unit/test_sql.py"],
    }
    choice = choose(root, edits)
    assert (choice.modules, choice.deselect) == (["tests/unit/test_new.py", "tests/unit/test_sql.py"], set())


@pytest.mark.parametrize(
    ("old", "new"),
    [
        pytest.param("def test_other", "def test_names():\n    pass\ndef test_other", id="added"),
        pytest.param("def test_other():\n    pass", "def test_other():\n    scan()", id="changed body"),
        pytest.param("def test_other", "@parametrize(1)\ndef test_other", id="changed parameters"),
    ],
)
def test_a_test_newer_than_the_map_runs_for_any_edit(root: Path, old: str, new: str) -> None:
    # The edit is only a comment, and the test imports nothing. It may still read every source file.
    (root / OTHER).write_text(FILES[OTHER].replace(old, new))
    choice = choose(root, {PRICES: FILES[PRICES] + "# a comment\n"})
    recorded = {f"{OTHER}::test_other[{number}]" for number in range(20)}
    assert choice.modules == [OTHER]
    assert choice.deselect == (recorded if "test_names" in new else set())
    assert "1 test functions the map cannot judge, in 1 modules" in choice.explanation[-1]


def test_a_test_that_failed_while_recording_runs_for_any_edit(root: Path) -> None:
    names = [f"{SHOP}{name}" for name in ENTERED] + [f"{OTHER}::test_other[{n}]" for n in range(20)]
    record(root.parent, dict.fromkeys(names, []), failed=[f"{SHOP}room"])
    test_map.build(root.parent / "map.sqlite", root.parent / "recordings", root)
    choice = choose(root, {CART: FILES[CART].replace("return 1", "return 2")})
    assert choice.modules == ["tests/unit/test_shop.py"]
    assert choice.deselect == {f"{SHOP}{name}" for name in ENTERED if name != "room"}


def test_nothing_changed_selects_nothing(root: Path) -> None:
    (root / OTHER).write_text("def test_names():\n    pass\n")
    assert choose(root, {}).modules == []


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ({"collected": []}, "no test was recorded"),
        ({"collected": ["tests/unit/test_other.py::test_lost"]}, "1 of 1 tests were not recorded"),
        ({"failed": [f"tests/unit/test_other.py::test_other[{n}]" for n in range(51)]}, "51 tests failed"),
    ],
)
def test_a_map_is_not_built_from_a_broken_recording(root: Path, extra: dict[str, list[str]], message: str) -> None:
    record(root.parent, {"tests/unit/test_sql.py::test_sql": []}, **extra)
    with pytest.raises(SystemExit, match=message):
        test_map.build(root.parent / "map.sqlite", root.parent / "recordings", root)


def test_an_old_map_is_refused(root: Path) -> None:
    with pytest.raises(selection.Unusable, match="it is 8 days old"):
        choose(root, {}, age_days=8)


def test_a_map_of_other_code_is_refused(root: Path) -> None:
    with pytest.raises(selection.Unusable, match="of its 9 source files are the same in this checkout"):
        choose(root, {name: text + "\nEDITED = 1\n" for name, text in FILES.items() if name.endswith(".py")})


def test_a_map_whose_tests_all_look_changed_is_refused(root: Path) -> None:
    with contextlib.closing(sqlite3.connect(root.parent / "map.sqlite")) as database:
        database.execute("UPDATE recorded_test SET code = 'made by another Python'")
        database.commit()
    with pytest.raises(selection.Unusable, match="11 of its 11 tests look changed in this checkout"):
        choose(root, {PRICES: FILES[PRICES] + "# a comment\n"})


def test_digests_are_the_same_on_every_python() -> None:
    """CI runs this on 3.11 and test-map.yml on 3.12. The source holds what those two parse differently."""
    source = (
        "@mark(1)\nasync def test_it(a, *, b: int = 2) -> str:\n    return f'{a!r:>{b}} {b:{a}.{b}f}' 'end'\n"
        "class Shop(Base):\n    def cost(self):\n        return lambda: ['', f'']\n"
    )
    digests = {(code.owner, code.is_function): code.digest[:16] for code in code_facts.read(source).code}
    assert digests == {
        ("test_it", True): "42e232639b439f3f",
        ("test_it", False): "8d2bc970a306963f",
        ("Shop", False): "b4a8c248bd0fc073",
        ("Shop.cost", True): "4299edbfb7521eac",
        ("Shop.cost", False): "0ab8c27fee6189cb",
    }
