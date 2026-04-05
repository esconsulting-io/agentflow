"""Shared parsing utilities for the eval pipeline."""

from __future__ import annotations

import os
import re


def parse_scored_tsv(path: str) -> list[dict]:
    """Parse a scored TSV file into a list of row dicts."""
    rows = []
    with open(path, encoding="utf-8") as f:
        header = f.readline().strip().split("\t")
        for line in f:
            values = line.strip().split("\t")
            if len(values) >= len(header):
                rows.append(dict(zip(header, values, strict=False)))
    return rows


def parse_run_log(log_path: str) -> dict[str, dict]:
    """Parse run.log into a dict keyed by eval_id_tN with full entry data."""
    entries: dict[str, dict] = {}
    if not os.path.exists(log_path):
        return entries

    with open(log_path, encoding="utf-8") as f:
        content = f.read()

    blocks = re.split(r"^--- (\S+) ---$", content, flags=re.MULTILINE)
    i = 1
    while i < len(blocks) - 1:
        entry_id = blocks[i].strip()
        body = blocks[i + 1].strip()
        entry: dict[str, str] = {}
        for line in body.split("\n"):
            if line.startswith("---"):
                break
            if ": " in line:
                k, v = line.split(": ", 1)
                entry[k.strip()] = v.strip()
        entries[entry_id] = entry
        i += 2

    return entries
