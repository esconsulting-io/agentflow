"""Run every example from the first guide against the wheel built by the package job."""

import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from markdown_it import MarkdownIt

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    guide = (ROOT / "docs/guides/extensions/first-extension.mdx").read_text(encoding="utf-8")
    blocks = []
    for token in MarkdownIt().parse(guide):
        if token.type not in {"fence", "code_block"}:
            continue
        if token.info.strip() != "bash":
            raise ValueError(f"Put examples inside executable Bash blocks at {token.map}")
        blocks.append(token.content)
    if not blocks:
        raise ValueError("The extension guide has no runnable examples")

    # Preserve the reader's shell state across steps. Only the wheel travels into the empty directory.
    (wheel,) = (ROOT / "dist").glob("agentflow_backend-*.whl")
    env = {key: value for key, value in os.environ.items() if key not in {"PYTHONPATH", "VIRTUAL_ENV", "DATABASE_URL"}}
    with TemporaryDirectory() as directory:
        shutil.copy(wheel, directory)
        subprocess.run(
            ["bash", "-euo", "pipefail"],
            input="\n".join(blocks),
            text=True,
            check=True,
            cwd=directory,
            env=env,
        )


if __name__ == "__main__":
    main()
