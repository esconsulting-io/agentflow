"""
NQ-Open Corpus Builder

Fetches Wikipedia pages for a subset of NQ-Open questions by searching
page titles from the question text and saving plaintext extracts.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path

import requests

WIKI_API = "https://en.wikipedia.org/w/api.php"
REST_PLAIN_API = "https://en.wikipedia.org/api/rest_v1/page/plain/{title}"

HEADERS = {"User-Agent": "SynclyAgent/1.0 (contact: support@syncly.local)"}


@dataclass
class FetchedArticle:
    title: str
    url: str
    text: str


def _wiki_search(query: str) -> str | None:
    params = {
        "action": "query",
        "list": "search",
        "srsearch": query,
        "utf8": 1,
        "format": "json",
    }
    r = requests.get(WIKI_API, params=params, headers=HEADERS, timeout=20)
    r.raise_for_status()
    items = r.json().get("query", {}).get("search", [])
    if not items:
        # Fallback: use opensearch API
        try:
            r2 = requests.get(
                WIKI_API,
                params={
                    "action": "opensearch",
                    "search": query,
                    "limit": 1,
                    "namespace": 0,
                    "format": "json",
                },
                headers=HEADERS,
                timeout=20,
            )
            r2.raise_for_status()
            data = r2.json()
            titles = data[1] if isinstance(data, list) and len(data) > 1 else []
            if titles:
                return titles[0]
        except Exception:
            return None
    return items[0]["title"]


def _wiki_fetch_extract(title: str) -> FetchedArticle | None:
    params = {
        "action": "query",
        "prop": "extracts",
        "explaintext": 1,
        "redirects": 1,
        "titles": title,
        "format": "json",
    }
    r = requests.get(WIKI_API, params=params, headers=HEADERS, timeout=20)
    r.raise_for_status()
    pages = r.json().get("query", {}).get("pages", {})
    if not pages:
        return None
    page = next(iter(pages.values()))
    extract = page.get("extract", "")
    resolved_title = page.get("title", title)
    if not extract:
        # Fallback to REST plain endpoint for full text
        try:
            url = REST_PLAIN_API.format(title=resolved_title.replace(" ", "_"))
            r2 = requests.get(url, headers=HEADERS, timeout=20)
            if r2.status_code == 200:
                text = r2.text.strip()
                if text:
                    return FetchedArticle(
                        title=resolved_title,
                        url=f"https://en.wikipedia.org/wiki/{resolved_title.replace(' ', '_')}",
                        text=text,
                    )
        except Exception:
            return None
    url = f"https://en.wikipedia.org/wiki/{resolved_title.replace(' ', '_')}"
    return FetchedArticle(title=resolved_title, url=url, text=extract)


def ensure_corpus_for_questions(
    dataset_file: str,
    out_dir: str,
    max_questions: int,
    delay_between: float = 0.5,
) -> list[Path]:
    """
    Ensure we have at least one Wikipedia page per question in the dataset.
    Returns list of written .txt paths.
    """
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)

    # Read questions
    questions: list[str] = []
    with open(dataset_file, encoding="utf-8") as f:
        for i, line in enumerate(f):
            if max_questions and i >= max_questions:
                break
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            q = (obj.get("question") or "").strip()
            if q:
                questions.append(q)

    written: list[Path] = []
    for i, q in enumerate(questions, 1):
        try:
            title = _wiki_search(q)
            if not title:
                # Fallback: try using a likely answer as title when available
                # Heuristic: answers often appear in the question JSON alongside question
                # We attempt a few common entity-like tokens from the question
                candidates = []
                # Simple proper-noun heuristic: capitalized words
                for token in q.split():
                    if token and token[0].isupper() and token.isalpha():
                        candidates.append(token)
                for cand in candidates[:3]:
                    t2 = _wiki_search(cand)
                    if t2:
                        title = t2
                        break
                if not title:
                    continue
            article = _wiki_fetch_extract(title)
            if not article:
                continue
            fn = out / f"{article.title.replace(' ', '_')}.txt"
            if fn.exists():
                written.append(fn)
                continue
            content = (
                f"Title: {article.title}\n"
                f"URL: {article.url}\n"
                f"Word Count: {len(article.text.split())}\n\n"
                f"{article.text}\n"
            )
            fn.write_text(content, encoding="utf-8")
            written.append(fn)
            time.sleep(delay_between)
        except Exception:
            # Best-effort; skip failures
            continue

    return written
