"""
Build a polished PDF from the AgentFlow MDX documentation.

Merges all doc pages in reading order, strips Mintlify-specific JSX components,
and renders to PDF using fpdf2 with markdown support.
"""

import re
from pathlib import Path

from fpdf import FPDF
from fpdf.enums import XPos, YPos

DOCS_DIR = Path(__file__).parent

PAGE_ORDER = [
    (
        "Getting Started",
        [
            "introduction.mdx",
            "quickstart.mdx",
            "architecture.mdx",
        ],
    ),
    (
        "Core Concepts",
        [
            "concepts/agents.mdx",
            "concepts/tools.mdx",
            "concepts/knowledge-bases.mdx",
            "concepts/artifacts.mdx",
            "concepts/streaming.mdx",
            "concepts/approvals.mdx",
            "concepts/conversations.mdx",
            "concepts/prompt-system.mdx",
            "concepts/context-blocks.mdx",
            "concepts/skills.mdx",
            "concepts/models.mdx",
            "concepts/personalization.mdx",
            "concepts/batch-processing.mdx",
            "concepts/activity.mdx",
        ],
    ),
    (
        "Python SDK",
        [
            "sdk/overview.mdx",
            "sdk/agents.mdx",
            "sdk/tools.mdx",
            "sdk/knowledge-bases.mdx",
            "sdk/skills.mdx",
            "sdk/conversations.mdx",
        ],
    ),
    (
        "API Reference",
        [
            "api-reference/overview.mdx",
        ],
    ),
]

BRAND_BLUE = (6, 125, 255)
DARK_TEXT = (26, 26, 46)
GRAY_TEXT = (120, 120, 130)
CODE_BG = (30, 30, 46)
CODE_FG = (205, 214, 244)
LIGHT_BG = (244, 246, 249)
TABLE_HEADER_BG = (240, 244, 255)
TABLE_BORDER = (208, 216, 232)
TABLE_ALT_BG = (250, 251, 253)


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
        title = title_match.group(1) if title_match else ""
        content = m.group(2).strip() if m.lastindex >= 2 else ""
        if content:
            return f"- **{title}** — {content}"
        return f"- **{title}**"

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


class AgentFlowPDF(FPDF):
    def __init__(self):
        super().__init__(orientation="P", unit="mm", format="A4")
        self.set_auto_page_break(auto=True, margin=22)
        self._setup_fonts()
        self.section_title = ""

    def _setup_fonts(self):
        self.add_font("Inter", "", "/System/Library/Fonts/Helvetica.ttc", uni=True)
        self.add_font("Inter", "B", "/System/Library/Fonts/HelveticaNeue.ttc", uni=True)
        self.add_font("Mono", "", "/System/Library/Fonts/Menlo.ttc", uni=True)

    def header(self):
        if self.page_no() <= 1:
            return
        self.set_font("Inter", "", 7)
        self.set_text_color(*GRAY_TEXT)
        self.cell(0, 6, "AgentFlow Documentation — ES Consulting, LLC", new_x=XPos.RIGHT, new_y=YPos.TOP, align="L")
        self.cell(0, 6, self.section_title, new_x=XPos.LMARGIN, new_y=YPos.NEXT, align="R")
        self.set_draw_color(*TABLE_BORDER)
        self.line(self.l_margin, self.get_y() + 1, self.w - self.r_margin, self.get_y() + 1)
        self.ln(4)

    def footer(self):
        if self.page_no() <= 1:
            return
        self.set_y(-15)
        self.set_font("Inter", "", 7)
        self.set_text_color(*GRAY_TEXT)
        self.cell(0, 8, f"Page {self.page_no()}", align="C")

    def cover_page(self):
        self.add_page()
        self.ln(60)
        self.set_font("Inter", "B", 36)
        self.set_text_color(*BRAND_BLUE)
        self.cell(0, 18, "AgentFlow", new_x=XPos.LMARGIN, new_y=YPos.NEXT, align="C")
        self.ln(4)
        self.set_font("Inter", "", 16)
        self.set_text_color(*GRAY_TEXT)
        self.cell(
            0, 10, "Enterprise Multi-Agent Orchestration Platform", new_x=XPos.LMARGIN, new_y=YPos.NEXT, align="C"
        )
        self.ln(8)
        self.set_font("Inter", "", 12)
        self.cell(0, 8, "API Reference & Developer Documentation", new_x=XPos.LMARGIN, new_y=YPos.NEXT, align="C")
        self.ln(40)
        self.set_font("Inter", "B", 14)
        self.set_text_color(*BRAND_BLUE)
        self.cell(0, 10, "ES Consulting, LLC", new_x=XPos.LMARGIN, new_y=YPos.NEXT, align="C")
        self.ln(4)
        self.set_font("Inter", "", 9)
        self.set_text_color(*GRAY_TEXT)
        self.cell(0, 6, "agentflow.ai", new_x=XPos.LMARGIN, new_y=YPos.NEXT, align="C")

    def toc_page(self, sections):
        self.add_page()
        self.set_font("Inter", "B", 22)
        self.set_text_color(*BRAND_BLUE)
        self.cell(0, 14, "Table of Contents", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        self.ln(6)

        for section_name, pages in sections:
            self.set_font("Inter", "B", 12)
            self.set_text_color(*DARK_TEXT)
            self.cell(0, 8, section_name, new_x=XPos.LMARGIN, new_y=YPos.NEXT)
            self.ln(1)

            for page_path in pages:
                full_path = DOCS_DIR / page_path
                if not full_path.exists():
                    continue
                raw = full_path.read_text(encoding="utf-8")
                content = strip_frontmatter(raw)
                title_match = re.search(r"^#\s+(.+)$", content, re.MULTILINE)
                title = title_match.group(1).strip() if title_match else Path(page_path).stem.replace("-", " ").title()

                self.set_font("Inter", "", 10)
                self.set_text_color(*GRAY_TEXT)
                self.cell(6, 6, "•")
                self.set_text_color(*DARK_TEXT)
                self.cell(0, 6, title, new_x=XPos.LMARGIN, new_y=YPos.NEXT)

            self.ln(3)

    def render_markdown(self, md_text: str):
        lines = md_text.split("\n")
        i = 0
        in_code_block = False
        code_buffer = []
        in_table = False
        table_rows = []

        while i < len(lines):
            line = lines[i]

            if line.startswith("```"):
                if in_code_block:
                    self._render_code_block("\n".join(code_buffer))
                    code_buffer = []
                    in_code_block = False
                else:
                    if in_table:
                        self._render_table(table_rows)
                        table_rows = []
                        in_table = False
                    in_code_block = True
                i += 1
                continue

            if in_code_block:
                code_buffer.append(line)
                i += 1
                continue

            if "|" in line and line.strip().startswith("|"):
                if not in_table:
                    in_table = True
                    table_rows = []
                sep_line = line.strip()
                if re.match(r"^\|[\s\-:|]+\|$", sep_line):
                    i += 1
                    continue
                cells = [c.strip() for c in line.strip().strip("|").split("|")]
                table_rows.append(cells)
                i += 1
                continue
            elif in_table:
                self._render_table(table_rows)
                table_rows = []
                in_table = False

            stripped = line.strip()

            if not stripped:
                self.ln(3)
                i += 1
                continue

            if stripped.startswith("# "):
                self._render_h1(stripped[2:])
            elif stripped.startswith("## "):
                self._render_h2(stripped[3:])
            elif stripped.startswith("### "):
                self._render_h3(stripped[4:])
            elif stripped.startswith("#### "):
                self._render_h4(stripped[5:])
            elif stripped.startswith("---"):
                self.ln(2)
                self.set_draw_color(*TABLE_BORDER)
                self.line(self.l_margin, self.get_y(), self.w - self.r_margin, self.get_y())
                self.ln(4)
            elif stripped.startswith("- ") or stripped.startswith("* "):
                self._render_list_item(stripped[2:], indent=0)
            elif re.match(r"^\d+\.\s", stripped):
                text = re.sub(r"^\d+\.\s+", "", stripped)
                self._render_list_item(text, indent=0, ordered=True)
            else:
                self._render_paragraph(stripped)

            i += 1

        if in_table and table_rows:
            self._render_table(table_rows)
        if in_code_block and code_buffer:
            self._render_code_block("\n".join(code_buffer))

    def _render_h1(self, text):
        self.ln(6)
        self.set_font("Inter", "B", 20)
        self.set_text_color(*BRAND_BLUE)
        self.cell(0, 12, self._clean(text), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        self.set_draw_color(*BRAND_BLUE)
        self.set_line_width(0.5)
        self.line(self.l_margin, self.get_y(), self.w - self.r_margin, self.get_y())
        self.set_line_width(0.2)
        self.ln(4)

    def _render_h2(self, text):
        self.ln(5)
        self.set_font("Inter", "B", 14)
        self.set_text_color(*DARK_TEXT)
        self.cell(0, 10, self._clean(text), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        self.ln(2)

    def _render_h3(self, text):
        self.ln(4)
        self.set_font("Inter", "B", 11.5)
        self.set_text_color(51, 51, 51)
        self.cell(0, 8, self._clean(text), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        self.ln(1)

    def _render_h4(self, text):
        self.ln(3)
        self.set_font("Inter", "B", 10.5)
        self.set_text_color(85, 85, 85)
        self.cell(0, 7, self._clean(text), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        self.ln(1)

    def _render_paragraph(self, text):
        self.set_font("Inter", "", 10)
        self.set_text_color(*DARK_TEXT)
        usable_w = self.w - self.l_margin - self.r_margin
        self.multi_cell(usable_w, 5.5, self._clean(text))
        self.ln(1)

    def _render_list_item(self, text, indent=0, ordered=False):
        self.set_font("Inter", "", 10)
        self.set_text_color(*DARK_TEXT)
        x_start = self.l_margin + 4 + (indent * 6)
        self.set_x(x_start)
        bullet = "•  " if not ordered else "›  "
        usable_w = self.w - x_start - self.r_margin
        self.multi_cell(usable_w, 5.5, bullet + self._clean(text))
        self.ln(0.5)

    def _render_code_block(self, code):
        self.ln(2)
        self.set_fill_color(*CODE_BG)
        self.set_text_color(*CODE_FG)
        self.set_font("Mono", "", 7.5)

        usable_w = self.w - self.l_margin - self.r_margin
        x = self.l_margin
        y = self.get_y()

        code_lines = code.split("\n")
        line_h = 4.2
        block_h = len(code_lines) * line_h + 8

        if y + block_h > self.h - 25:
            self.add_page()
            y = self.get_y()

        self.set_xy(x, y)
        self.rect(x, y, usable_w, block_h, style="F")

        self.set_xy(x + 4, y + 4)
        for code_line in code_lines:
            self.set_x(x + 4)
            safe_line = code_line.replace("\t", "    ")
            self.cell(usable_w - 8, line_h, safe_line, new_x=XPos.LMARGIN, new_y=YPos.NEXT)

        self.set_y(y + block_h + 2)
        self.set_text_color(*DARK_TEXT)
        self.ln(1)

    def _render_table(self, rows):
        if not rows:
            return

        self.ln(2)
        usable_w = self.w - self.l_margin - self.r_margin
        num_cols = max(len(r) for r in rows)
        if num_cols == 0:
            return

        col_w = usable_w / num_cols

        for row_idx, row in enumerate(rows):
            while len(row) < num_cols:
                row.append("")

            if row_idx == 0:
                self.set_fill_color(*TABLE_HEADER_BG)
                self.set_font("Inter", "B", 8.5)
                self.set_text_color(*DARK_TEXT)
            else:
                if row_idx % 2 == 0:
                    self.set_fill_color(*TABLE_ALT_BG)
                else:
                    self.set_fill_color(255, 255, 255)
                self.set_font("Inter", "", 8.5)
                self.set_text_color(*DARK_TEXT)

            row_h = 6.5
            for cell_text in row:
                clean = self._clean(cell_text)
                needed_lines = max(1, len(clean) // int(col_w / 2.2) + 1)
                row_h = max(row_h, needed_lines * 5 + 2)

            y_before = self.get_y()
            if y_before + row_h > self.h - 22:
                self.add_page()
                y_before = self.get_y()

            for col_idx, cell_text in enumerate(row):
                x = self.l_margin + col_idx * col_w
                self.set_xy(x, y_before)
                self.rect(x, y_before, col_w, row_h, style="F")
                self.set_draw_color(*TABLE_BORDER)
                self.rect(x, y_before, col_w, row_h, style="D")
                self.set_xy(x + 1.5, y_before + 1)
                self.multi_cell(col_w - 3, 4.5, self._clean(cell_text))

            self.set_y(y_before + row_h)

        self.ln(3)

    def _clean(self, text):
        text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
        text = re.sub(r"`([^`]+)`", r"\1", text)
        text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
        text = re.sub(r"_(.+?)_", r"\1", text)
        return text.strip()


def main():
    print("Building AgentFlow PDF...")
    pdf = AgentFlowPDF()
    pdf.cover_page()
    pdf.toc_page(PAGE_ORDER)

    for section_name, pages in PAGE_ORDER:
        for _page_idx, page_path in enumerate(pages):
            full_path = DOCS_DIR / page_path
            if not full_path.exists():
                print(f"  Skipping {page_path} (not found)")
                continue

            print(f"  Processing {page_path}...")
            raw = full_path.read_text(encoding="utf-8")
            content = strip_frontmatter(raw)
            content = strip_mdx_components(content)

            pdf.section_title = section_name
            pdf.add_page()
            pdf.render_markdown(content)

    output_path = DOCS_DIR / "AgentFlow-Documentation.pdf"
    pdf.output(str(output_path))
    size_mb = output_path.stat().st_size / (1024 * 1024)
    print(f"\nDone: {output_path.name} ({size_mb:.1f} MB)")


if __name__ == "__main__":
    main()
