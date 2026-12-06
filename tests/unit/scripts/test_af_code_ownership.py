"""Each AF### diagnostic code is emitted by exactly one check script (rulebook LAYER-1, roadmap A5)."""

from collections import defaultdict
from pathlib import Path
import re

_SCRIPTS = Path(__file__).resolve().parents[3] / "scripts"
_CODE = re.compile(r"\bAF\d{3}\b")


def test_each_af_code_is_owned_by_one_script() -> None:
    owners: dict[str, set[str]] = defaultdict(set)
    for script in sorted(_SCRIPTS.glob("*.py")):
        for code in _CODE.findall(script.read_text(encoding="utf-8")):
            owners[code].add(script.name)

    assert owners, "no AF### codes found under scripts/"
    shared = {code: sorted(names) for code, names in owners.items() if len(names) > 1}
    assert shared == {}, f"AF codes emitted by more than one script; give each a new number: {shared}"
