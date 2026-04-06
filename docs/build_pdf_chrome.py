"""
Build a polished PDF from the MkDocs site using Chrome headless.

Navigates to each page in the running MkDocs dev server, prints it to PDF,
then merges all pages into a single document.

Prerequisites:
    - MkDocs dev server running at localhost:8001
    - Google Chrome installed
    - pip install pyppeteer pymupdf
"""

import asyncio
from pathlib import Path

DOCS_DIR = Path(__file__).parent
OUTPUT_PATH = DOCS_DIR / "AgentFlow-Documentation.pdf"

BASE_URL = "http://localhost:8001"

PAGES = [
    "/",
    "/quickstart/",
    "/architecture/",
    "/concepts/agents/",
    "/concepts/tools/",
    "/concepts/knowledge-bases/",
    "/concepts/artifacts/",
    "/concepts/streaming/",
    "/concepts/approvals/",
    "/concepts/conversations/",
    "/concepts/prompt-system/",
    "/concepts/context-blocks/",
    "/concepts/skills/",
    "/concepts/models/",
    "/concepts/personalization/",
    "/concepts/batch-processing/",
    "/concepts/activity/",
    "/sdk/overview/",
    "/sdk/agents/",
    "/sdk/tools/",
    "/sdk/knowledge-bases/",
    "/sdk/skills/",
    "/sdk/conversations/",
    "/api-reference/overview/",
]


async def print_pages_to_pdfs():
    from pyppeteer import launch

    print("Launching Chrome...")
    browser = await launch(
        headless=True,
        executablePath="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        args=["--no-sandbox", "--disable-gpu"],
    )

    page = await browser.newPage()
    await page.setViewport({"width": 1200, "height": 800})

    pdf_paths = []
    tmp_dir = DOCS_DIR / "_pdf_tmp"
    tmp_dir.mkdir(exist_ok=True)

    hide_nav_css = """
    .md-sidebar, .md-tabs, .md-header, .md-footer, .md-top,
    .md-source, .headerlink, .md-search {
        display: none !important;
    }
    .md-main__inner { margin-left: 0 !important; }
    .md-content { max-width: 100% !important; margin: 0 auto !important; padding: 0 1cm !important; }
    @page {
        margin: 2cm 1.5cm 2.5cm 1.5cm;
    }
    body { font-size: 11pt !important; }
    .md-typeset h1 { font-size: 24pt !important; margin-top: 0 !important; }
    .md-typeset h2 { font-size: 16pt !important; }
    .md-typeset h3 { font-size: 13pt !important; }
    pre { font-size: 8.5pt !important; }
    table { font-size: 9.5pt !important; }
    """

    for i, path in enumerate(PAGES):
        url = f"{BASE_URL}{path}"
        label = path.strip("/") or "introduction"
        print(f"  [{i + 1}/{len(PAGES)}] {label}...")

        await page.goto(url, {"waitUntil": "networkidle0", "timeout": 15000})
        await page.addStyleTag({"content": hide_nav_css})
        await asyncio.sleep(0.3)

        pdf_path = tmp_dir / f"{i:02d}_{label.replace('/', '_')}.pdf"
        await page.pdf(
            {
                "path": str(pdf_path),
                "format": "A4",
                "printBackground": True,
                "margin": {"top": "2cm", "bottom": "2.5cm", "left": "1.5cm", "right": "1.5cm"},
                "displayHeaderFooter": True,
                "headerTemplate": "<div></div>",
                "footerTemplate": """
                <div style="font-size:8pt; color:#999; width:100%; text-align:center; padding:0 1.5cm;">
                    <span>AgentFlow Documentation — ES Consulting, LLC</span>
                    <span style="float:right;">Page <span class="pageNumber"></span></span>
                </div>
            """,
            }
        )
        pdf_paths.append(pdf_path)

    await browser.close()
    return pdf_paths


def merge_pdfs(pdf_paths):
    import fitz

    print("Merging PDFs...")
    merged = fitz.open()

    cover = fitz.open()
    cover_page = cover.new_page(width=595, height=842)

    shape = cover_page.new_shape()
    rect = fitz.Rect(0, 0, 595, 842)
    shape.draw_rect(rect)
    shape.finish(color=None, fill=(0.102, 0.102, 0.102))
    shape.commit()

    green = (0.243, 0.812, 0.557)
    gray = (0.7, 0.7, 0.7)

    cover_page.insert_text(
        fitz.Point(595 / 2 - 120, 280),
        "AgentFlow",
        fontsize=42,
        fontname="helv",
        color=green,
    )
    cover_page.insert_text(
        fitz.Point(595 / 2 - 195, 330),
        "Enterprise Multi-Agent Orchestration Platform",
        fontsize=14,
        fontname="helv",
        color=gray,
    )
    cover_page.insert_text(
        fitz.Point(595 / 2 - 135, 365),
        "API Reference & Developer Documentation",
        fontsize=11,
        fontname="helv",
        color=gray,
    )
    cover_page.insert_text(
        fitz.Point(595 / 2 - 70, 480),
        "ES Consulting, LLC",
        fontsize=14,
        fontname="helv",
        color=green,
    )
    cover_page.insert_text(
        fitz.Point(595 / 2 - 48, 505),
        "esconsulting.io",
        fontsize=10,
        fontname="helv",
        color=gray,
    )

    cover.close()

    for pdf_path in pdf_paths:
        doc = fitz.open(str(pdf_path))
        merged.insert_pdf(doc)
        doc.close()

    merged.save(str(OUTPUT_PATH))
    total_pages = len(merged)
    merged.close()

    import shutil

    shutil.rmtree(DOCS_DIR / "_pdf_tmp", ignore_errors=True)

    size_mb = OUTPUT_PATH.stat().st_size / (1024 * 1024)
    print(f"\nDone: {OUTPUT_PATH.name} ({size_mb:.1f} MB, {total_pages} pages)")


async def main():
    print("Building AgentFlow PDF from live site...")
    pdf_paths = await print_pages_to_pdfs()
    merge_pdfs(pdf_paths)


if __name__ == "__main__":
    asyncio.run(main())
