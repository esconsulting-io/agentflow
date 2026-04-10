"""
Build a MkDocs Material site from the AgentFlow MDX documentation.

Converts MDX files to clean markdown (stripping Mintlify JSX components),
generates mkdocs.yml, and copies everything into a build directory.

Usage:
    python3 docs/build_site.py          # Build the site files
    cd docs/site && mkdocs serve        # Preview at http://localhost:8001
"""

import re
import shutil
from pathlib import Path

DOCS_DIR = Path(__file__).parent
SITE_DIR = DOCS_DIR / "site"
SITE_DOCS_DIR = SITE_DIR / "docs"

PAGE_ORDER = [
    (
        "Getting Started",
        [
            ("introduction.mdx", "index.md", "Introduction"),
            ("quickstart.mdx", "quickstart.md", "Quickstart"),
            ("architecture.mdx", "architecture.md", "Architecture"),
        ],
    ),
    (
        "Core Concepts",
        [
            ("concepts/agents.mdx", "concepts/agents.md", "Agents & Sub-Agents"),
            ("concepts/tools.mdx", "concepts/tools.md", "Tools & Composability"),
            ("concepts/knowledge-bases.mdx", "concepts/knowledge-bases.md", "Knowledge Bases"),
            ("concepts/artifacts.mdx", "concepts/artifacts.md", "Artifacts"),
            ("concepts/streaming.mdx", "concepts/streaming.md", "Streaming & Events"),
            ("concepts/approvals.mdx", "concepts/approvals.md", "Approvals"),
            ("concepts/conversations.mdx", "concepts/conversations.md", "Conversations & Memory"),
            ("concepts/prompt-system.mdx", "concepts/prompt-system.md", "Prompt System"),
            ("concepts/context-blocks.mdx", "concepts/context-blocks.md", "Context Blocks"),
            ("concepts/skills.mdx", "concepts/skills.md", "Skills & Playbooks"),
            ("concepts/models.mdx", "concepts/models.md", "Models & Providers"),
            ("concepts/personalization.mdx", "concepts/personalization.md", "Personalization"),
            ("concepts/batch-processing.mdx", "concepts/batch-processing.md", "Batch Processing"),
            ("concepts/activity.mdx", "concepts/activity.md", "Activity Timeline"),
        ],
    ),
    (
        "Python SDK",
        [
            ("sdk/overview.mdx", "sdk/overview.md", "SDK Overview"),
            ("sdk/agents.mdx", "sdk/agents.md", "Agents"),
            ("sdk/tools.mdx", "sdk/tools.md", "Tools"),
            ("sdk/knowledge-bases.mdx", "sdk/knowledge-bases.md", "Knowledge Bases"),
            ("sdk/artifacts.mdx", "sdk/artifacts.md", "Artifacts"),
            ("sdk/approvals.mdx", "sdk/approvals.md", "Approvals"),
            ("sdk/batches.mdx", "sdk/batches.md", "Batch Processing"),
            ("sdk/settings.mdx", "sdk/settings.md", "Settings & Memory"),
            ("sdk/skills.mdx", "sdk/skills.md", "Skills"),
            ("sdk/conversations.mdx", "sdk/conversations.md", "Conversations"),
        ],
    ),
    (
        "API Reference",
        [
            ("api-reference/overview.mdx", "api-reference/overview.md", "API Reference"),
        ],
    ),
]


def strip_frontmatter(text: str) -> str:
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) >= 3:
            return parts[2].strip()
    return text


def strip_mdx_components(text: str) -> str:
    text = re.sub(r"<CardGroup[^>]*>", "", text)
    text = text.replace("</CardGroup>", "")

    def replace_card(m):
        attrs = m.group(1)
        title_match = re.search(r'title="([^"]*)"', attrs)
        href_match = re.search(r'href="([^"]*)"', attrs)
        title = title_match.group(1) if title_match else ""
        href = href_match.group(1) if href_match else ""
        content = m.group(2).strip() if m.lastindex >= 2 else ""

        if href and content:
            return f"**[{title}]({href})** — {content}\n{{ .card }}\n"
        elif href:
            return f"**[{title}]({href})**\n{{ .card }}\n"
        elif content:
            return f"**{title}** — {content}\n{{ .card }}\n"
        return f"**{title}**\n{{ .card }}\n"

    text = re.sub(r"<Card\s+([^>]*)>(.*?)</Card>", replace_card, text, flags=re.DOTALL)
    text = re.sub(r"<Card\s+([^/]*)/>", "", text)

    text = re.sub(r"<Steps>", "", text)
    text = text.replace("</Steps>", "")

    def replace_step(m):
        attrs = m.group(1)
        title_match = re.search(r'title="([^"]*)"', attrs)
        title = title_match.group(1) if title_match else "Step"
        content = m.group(2).strip()
        return f"**{title}**\n\n{content}"

    text = re.sub(r"<Step\s+([^>]*)>(.*?)</Step>", replace_step, text, flags=re.DOTALL)

    text = re.sub(r"<[A-Z][a-zA-Z]*[^>]*/?>", "", text)
    text = re.sub(r"</[A-Z][a-zA-Z]*>", "", text)

    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def fix_internal_links(text: str) -> str:
    text = text.replace("](/concepts/", "](../concepts/")
    text = text.replace("](/sdk/", "](../sdk/")
    text = text.replace("](/api-reference/", "](../api-reference/")
    text = text.replace("](/quickstart", "](../quickstart")
    text = text.replace("](/architecture", "](../architecture")
    text = text.replace("](/introduction", "](../")
    return text


def generate_mkdocs_yml() -> str:
    nav_sections = []
    for section_name, pages in PAGE_ORDER:
        items = []
        for _, dest, title in pages:
            items.append(f"      - '{title}': {dest}")
        nav_sections.append(f"  - {section_name}:\n" + "\n".join(items))

    nav_yaml = "\n".join(nav_sections)

    return f"""site_name: AgentFlow Documentation
site_description: Enterprise Multi-Agent Orchestration Platform — API Reference & Developer Documentation
site_author: ES Consulting, LLC
site_url: https://docs.agentflow.ai

theme:
  name: material
  custom_dir: overrides
  palette:
    - media: "(prefers-color-scheme: light)"
      scheme: default
      primary: custom
      accent: custom
      toggle:
        icon: material/brightness-7
        name: Switch to dark mode
    - media: "(prefers-color-scheme: dark)"
      scheme: slate
      primary: custom
      accent: custom
      toggle:
        icon: material/brightness-4
        name: Switch to light mode
  font:
    text: Inter
    code: JetBrains Mono
  features:
    - navigation.instant
    - navigation.tracking
    - navigation.sections
    - navigation.expand
    - navigation.top
    - navigation.indexes
    - toc.follow
    - search.suggest
    - search.highlight
    - content.code.copy
    - content.tabs.link
  icon:
    repo: fontawesome/brands/github
  logo: assets/logo.png
  favicon: assets/logo.png

extra:
  social:
    - icon: fontawesome/solid/globe
      link: https://esconsulting.io

extra_css:
  - assets/custom.css

copyright: "&copy; ES Consulting, LLC &nbsp;|&nbsp; <a href='https://esconsulting.io'>esconsulting.io</a>"

markdown_extensions:
  - tables
  - fenced_code
  - codehilite:
      guess_lang: false
  - toc:
      permalink: true
  - admonition
  - pymdownx.details
  - pymdownx.superfences:
      custom_fences:
        - name: mermaid
          class: mermaid
          format: !!python/name:pymdownx.superfences.fence_code_format
  - pymdownx.highlight:
      anchor_linenums: true
      line_spans: __span
      pygments_lang_class: true
  - pymdownx.inlinehilite
  - pymdownx.tabbed:
      alternate_style: true
  - pymdownx.tasklist:
      custom_checkbox: true
  - attr_list
  - md_in_html

nav:
{nav_yaml}
"""


def main():
    if SITE_DIR.exists():
        shutil.rmtree(SITE_DIR)

    SITE_DOCS_DIR.mkdir(parents=True)
    (SITE_DOCS_DIR / "concepts").mkdir()
    (SITE_DOCS_DIR / "sdk").mkdir()
    (SITE_DOCS_DIR / "api-reference").mkdir()
    (SITE_DOCS_DIR / "assets").mkdir()

    # Prefer repository-local logos so docs builds are deterministic across machines.
    logo_light = DOCS_DIR / "logo" / "light.png"
    logo_dark = DOCS_DIR / "logo" / "dark.png"
    if logo_light.exists():
        shutil.copy2(logo_light, SITE_DOCS_DIR / "assets" / "logo.png")
        shutil.copy2(logo_light, SITE_DOCS_DIR / "assets" / "logo-full.png")
    if logo_dark.exists():
        shutil.copy2(logo_dark, SITE_DOCS_DIR / "assets" / "logo-dark.png")

    custom_css = DOCS_DIR / "site" / "docs" / "assets" / "custom.css"
    if not custom_css.exists():
        custom_css_src = DOCS_DIR / "brand" / "custom.css"
        if custom_css_src.exists():
            shutil.copy2(custom_css_src, custom_css)

    (SITE_DIR / "overrides" / "partials").mkdir(parents=True, exist_ok=True)

    print("Converting MDX files to Markdown...")
    for _, pages in PAGE_ORDER:
        for src_path, dest_path, _title in pages:
            full_src = DOCS_DIR / src_path
            if not full_src.exists():
                print(f"  Skipping {src_path} (not found)")
                continue

            raw = full_src.read_text(encoding="utf-8")
            content = strip_frontmatter(raw)
            content = strip_mdx_components(content)
            content = fix_internal_links(content)

            content = re.sub(r"\n\{ \.card \}\n", "\n", content)

            full_dest = SITE_DOCS_DIR / dest_path
            full_dest.write_text(content, encoding="utf-8")
            print(f"  {src_path} -> {dest_path}")

    print("Generating mkdocs.yml...")
    mkdocs_yml = generate_mkdocs_yml()
    (SITE_DIR / "mkdocs.yml").write_text(mkdocs_yml, encoding="utf-8")

    print(f"""
Done! Site files are in: docs/site/

To preview locally:
    cd {SITE_DIR}
    mkdocs serve -a localhost:8001

To build static HTML:
    cd {SITE_DIR}
    mkdocs build

The built site will be in docs/site/site/ — open index.html in any browser.
""")


if __name__ == "__main__":
    main()
