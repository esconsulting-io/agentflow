"""Generate an independent Python package from Core's bundled templates."""

import argparse
from importlib.metadata import PackageNotFoundError, version
import json
import os
from pathlib import Path
import re
import subprocess
import tomllib
from uuid import UUID, uuid4

from dotenv import dotenv_values, set_key
from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape

from agentflow_core.core_paths import REPO_ROOT
from agentflow_core.ui_icon_contract import UI_ICON_KEYS


def configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("name", help="Lowercase project name, e.g. acme or acme-desk")
    parser.add_argument("--display-name", help="Agent display name")
    parser.add_argument("--icon", choices=sorted(UI_ICON_KEYS), help="Agent icon (default: chat)")
    parser.add_argument(
        "--agent-id", help="Keep an existing agent's UUID, e.g. when regenerating (default: a new random UUID)"
    )
    parser.add_argument("--no-input", action="store_true", help="Accept defaults for unanswered prompts")
    parser.add_argument("--skill", action="store_true", help="Include a formal greeting skill")
    parser.add_argument("--artifact", action="store_true", help="Include a greeting card artifact")
    parser.add_argument("--kb", action="store_true", help="Include a website knowledge base template")
    parser.add_argument(
        "--git", action="store_true", help="Initialize a local Git repository and make the first commit"
    )
    parser.add_argument("--link", action="store_true", help="Add the extension to Core's .env.local")
    parser.add_argument(
        "--core-path", type=Path, help="Core checkout for uv and --link (auto-detected in source installs)"
    )


def _answer(value: str | None, prompt: str, default: str, no_input: bool) -> str:
    if value is not None:
        return value
    if no_input:
        return default
    try:
        return input(f"{prompt} [{default}]: ") or default
    except EOFError:
        raise ValueError("Use --no-input to accept defaults without prompts") from None


def _is_uuid(value: str) -> bool:
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def _checkout(path: Path | None) -> Path | None:
    root = path.resolve() if path is not None else REPO_ROOT
    if (root / "agentflow_core/cli.py").is_file() and (root / "pyproject.toml").is_file():
        with (root / "pyproject.toml").open("rb") as stream:
            if tomllib.load(stream).get("project", {}).get("name") == "agentflow-backend":
                return root
    if path is not None:
        raise ValueError("--core-path must point to an AgentFlow Core checkout")
    return None


def _link(path: Path, module: str, target: Path) -> None:
    if path.is_symlink():
        raise ValueError(f"Refusing to edit symlink {path}")
    current = dotenv_values(path, interpolate=False)
    for key, item, separator in (
        ("AGENTFLOW_EXTENSION_MODULES", module, ","),
        ("PYTHONPATH", str(target), os.pathsep),
    ):
        previous = current.get(key)
        if previous and item in previous.split(separator):
            continue
        value = f"{previous}{separator}{item}" if previous else item
        set_key(path, key, value)
    print(f"Linked {module} in {path}")


def create(args: argparse.Namespace) -> None:
    name = args.name
    if not re.fullmatch(r"[a-z][a-z0-9]*(-[a-z0-9]+)*", name) or len(name) > 48:
        raise ValueError("Use up to 48 lowercase letters, digits and single hyphens, starting with a letter")
    target = Path.cwd() / f"{name}-extension"
    if target.is_symlink() or (target.exists() and (not target.is_dir() or any(target.iterdir()))):
        raise ValueError(f"Refusing to overwrite {target}. Choose a new or empty directory")
    if any(char in str(target) for char in (os.pathsep, "\n", "\r", "${")):
        raise ValueError("Choose a directory that can be represented in PYTHONPATH")
    if args.agent_id is not None and not _is_uuid(args.agent_id):
        raise ValueError("Use a lowercase hyphenated UUID for --agent-id")
    core = _checkout(args.core_path)
    if args.link and core is None:
        raise ValueError("--link needs a Core checkout. Specify --core-path")
    display = _answer(args.display_name, "Agent display name", name.replace("-", " ").title(), args.no_input)
    if not display.isprintable() or not display.strip() or display != display.strip():
        raise ValueError("Use a printable, non-empty display name without surrounding spaces")
    icon = _answer(args.icon, "Agent icon (see --help for keys)", "chat", args.no_input)
    if icon not in UI_ICON_KEYS:
        raise ValueError("Unknown icon. See --help for valid keys")

    package = _render(args, target, core, display, icon)
    module = f"{package}.extension"
    print(f"Created {target}")
    if args.git:
        for command in (["init"], ["add", "."], ["commit", "-m", f"Create {name} extension"]):
            subprocess.run(["git", *command], cwd=target, check=True)
        print(f"To publish from {target.name}, run: gh repo create {target.name} --private --source=. --push")
    if args.link and core is not None:
        _link(core / ".env.local", module, target)
    else:
        print("Add these lines to Core's .env.local:")
        print(f"AGENTFLOW_EXTENSION_MODULES={module}")
        print(f"PYTHONPATH={json.dumps(str(target), ensure_ascii=False)}")


def _render(args: argparse.Namespace, target: Path, core: Path | None, display: str, icon: str) -> str:
    slug = args.name.replace("-", "_")
    package = f"{slug}_extension"
    templates = Environment(
        loader=FileSystemLoader(Path(__file__).parent / "templates"),
        autoescape=select_autoescape(),
        undefined=StrictUndefined,
        keep_trailing_newline=True,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    try:
        core_version = version("agentflow-backend")
    except PackageNotFoundError:
        # Source-only environments (including make test-changed) use --no-install-project.
        with (REPO_ROOT / "pyproject.toml").open("rb") as stream:
            core_version = tomllib.load(stream)["project"]["version"]
    context = {
        "name": args.name,
        "skill": args.skill,
        "artifact": args.artifact,
        "kb": args.kb,
        "slug": slug,
        "package": package,
        "agent": args.name.title().replace("-", "") + "Agent",
        "agent_id": args.agent_id or str(uuid4()),
        "label": json.dumps(display, ensure_ascii=False),
        "icon": icon,
        "core_version": core_version,
        "core_path": json.dumps(os.path.relpath(core, target), ensure_ascii=False) if core else None,
    }
    files = {
        "pyproject.toml": "pyproject.toml",
        "README.md": "README.md",
        ".gitignore": "gitignore",
        ".env.local.example": "env.local.example",
        ".github/workflows/check.yml": "check.yml",
        "Dockerfile": "Dockerfile",
        "tests/test_extension.py": "test_extension.py",
        f"{package}/__init__.py": "__init__.py",
        f"{package}/agents.py": "agents.py",
        f"{package}/tools.py": "tools.py",
        f"{package}/extension.py": "extension.py",
        f"{package}/content/prompts/static/{slug}_role/PROMPT.md": "PROMPT.md",
    }
    if args.skill:
        files[f"{package}/content/skills/{args.name}-greeting/SKILL.md"] = "SKILL.md"
    if args.artifact:
        for filename in ("ARTIFACT.py", "VIEW.a2mdx", "EXAMPLE.json"):
            files[f"{package}/content/artifacts/{slug}_card/{filename}"] = filename
    if args.kb:
        files[f"{package}/content/knowledge_bases/{slug}_docs/KB.yaml"] = "KB.yaml"
    for relative, template in files.items():
        output = target / relative
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("x", encoding="utf-8") as stream:
            stream.write(templates.get_template(template + ".j2").render(context))
    return package
