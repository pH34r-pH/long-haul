"""Bounded passages from the caller's already admitted source selections."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Source:
    label: str
    text: str


def excerpt(doc: Source, key: str, start: int, end: int, lines: list[str]) -> tuple[Source, dict]:
    text = "".join(lines[start - 1:end])
    encoded = text.encode("utf-8")
    if len(encoded) > 16384:
        raise ValueError("inspect read exceeds byte budget")
    return Source(f"{doc.label} (entry {key}, lines {start}-{end})", text), {
        "id": key, "start": start, "end": end, "bytes": len(encoded),
        "sha256": hashlib.sha256(encoded).hexdigest(),
    }


def _words(text: str) -> set[str]:
    return set(re.findall(r"[\w-]{3,}", text.casefold())) - {
        "the", "and", "for", "from", "with", "only", "use", "this", "that", "set", "edit",
    }


_DEFINITION = re.compile(r"^[ \t]*(?:async[ \t]+)?(?:class|def)[ \t]+(\w+)\b", re.MULTILINE)


def _matches(lines: list[str], terms: set[str], python_query: str = "") -> list[tuple[int, set[str], bool]]:
    matches = []
    for start in range(0, len(lines), 10):
        text = "".join(lines[start:start + 10])
        hits = terms & _words(text)
        definition = False
        if python_query:
            for name in _DEFINITION.findall(text.casefold()):
                if name in terms or ("_" in name and f" {name.replace('_', ' ')} " in python_query):
                    hits.add(name)
                    definition = True
        if hits:
            matches.append((start, hits, definition))
    return sorted(matches, key=lambda item: (not item[2], -len(item[1])))


def _references(lines: list[str], terms: set[str]) -> set[str]:
    # Follow quoted identifiers on matching lines once. Never resolve paths or commands.
    return {name.casefold() for line in lines if terms & _words(line)
            for name in re.findall(r"""['"]([A-Za-z_][\w-]{2,63})['"]""", line)}


def select_passages(core: list[Source], sources: list[Source], query: str) -> tuple[list[Source], list[dict]]:
    """Prefer new term coverage over repeated matches in the same document."""
    terms = _words(query)
    documents = [doc.text.splitlines(keepends=True) for doc in sources]
    references = set()
    for source in core:
        references.update(_references(source.text.splitlines(), terms))
    for lines in documents:
        for start, _, _ in _matches(lines, terms)[:2]:
            references.update(_references(lines[start:start + 10], terms))
    candidates = []
    phrase = " " + " ".join(re.findall(r"\w+", query.casefold())) + " "
    for index, (doc, lines) in enumerate(zip(sources, documents)):
        python = doc.label.partition(":")[0].casefold().endswith(".py")
        matches = _matches(lines, terms | references, phrase if python else "")
        if not matches and 0 < len(lines) <= 10 and doc.label.casefold() in query.casefold():
            candidates.append((True, 0, index, 0))
        covered = set()
        for start, hits, definition in matches:
            if hits - covered:
                candidates.append((not definition, -len(hits), index, start))
                if covered:
                    break
                covered.update(hits)
    if not candidates:
        raise ValueError("guided requires matching admitted evidence")
    snippets, reads = [], []
    for _, _, index, start in sorted(candidates)[:8]:
        lines = documents[index]
        item, receipt = excerpt(sources[index], str(index + 1), start + 1, min(start + 10, len(lines)), lines)
        snippets.append(item)
        reads.append(receipt)
    return snippets, reads
