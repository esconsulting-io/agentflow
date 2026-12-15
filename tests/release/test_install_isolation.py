"""Workflow steps that install a built release ignore the checkout's uv settings.

These steps run in the workflow's checkout, which can be newer than the commit they install. Without UV_NO_CONFIG, uv
applies that checkout's `[tool.uv] constraint-dependencies` to the release's own pinned requirements, and a CVE floor
added after an rc was cut makes its stable cut unresolvable (Release cut stable v0.10.0rc8, run 48849965602).

For the same reason, workflows that can build a commit other than their checkout run the installed-runtime check from
that commit: the checkout's copy can import modules the older build lacks (Release cut stable v0.10.0rc18, run
49433783648).
"""

from pathlib import Path
import re
import unittest

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
# The release package job runs these tests with the standard library only, so steps are split on `- name:` lines.
STEP = re.compile(r"^(\s*)- name: (.+)$", re.MULTILINE)


def install_steps() -> list[tuple[str, str]]:
    steps = []
    for path in sorted(WORKFLOWS.glob("*.yml")):
        text = path.read_text()
        starts = list(STEP.finditer(text))
        if not starts:
            continue
        ends = [match.start() for match in starts[1:]] + [len(text)]
        for start, end in zip(starts, ends, strict=True):
            block = text[start.start() : end]
            # A step that exports the requirements from this same checkout installs what it locked; leave it be.
            if "uv pip install" in block and "core-requirements" in block and "uv export" not in block:
                steps.append((f"{path.name}: {start.group(2)}", block))
    return steps


class InstallIsolationTest(unittest.TestCase):
    def test_every_release_install_step_ignores_the_checkout_uv_config(self):
        steps = install_steps()
        self.assertGreaterEqual(len(steps), 4)
        for name, block in steps:
            with self.subTest(step=name):
                self.assertRegex(block, r"\n\s+env:\n(\s+\w+: .*\n)*\s+UV_NO_CONFIG: '1'\n")

    def test_runtime_checks_of_another_commit_come_from_that_commit(self):
        # Release cut builds a stable from its rc's commit; Preview build builds any commit it is given.
        for name in ("release-cut.yml", "preview-build.yml"):
            with self.subTest(workflow=name):
                text = (WORKFLOWS / name).read_text()
                self.assertNotIn("$GITHUB_WORKSPACE/tests/package_runtime.py", text)
                self.assertRegex(text, r'git -C "\$GITHUB_WORKSPACE" show "\$\w+:tests/package_runtime.py"')


if __name__ == "__main__":
    unittest.main()
