"""Pi agent files shared by the provider and the earlier single-model bridge (standard library only)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

# llama-server compiles tool schemas into a grammar and rejects some regular expressions and large
# bounds in them. The tools still check their own arguments, so the model is not told those limits.
SCHEMA_EXTENSION = """const BOUNDS = ["pattern", "minLength", "maxLength", "minItems", "maxItems"];

// A property that happens to share a keyword's name has an object as its value and is kept.
const relax = (node) => {
  if (Array.isArray(node)) return node.map(relax);
  if (node === null || typeof node !== "object") return node;
  const kept = Object.entries(node).filter(([key, value]) => !BOUNDS.includes(key) || typeof value === "object");
  return Object.fromEntries(kept.map(([key, value]) => [key, relax(value)]));
};

export default function (pi) {
  pi.on("before_provider_request", (event) => {
    if (!Array.isArray(event.payload?.tools)) return undefined;
    return { ...event.payload, tools: relax(event.payload.tools) };
  });
}
"""


def write_json(path: Path, value: Any) -> None:
    """Write JSON atomically: a partial file, then a rename over the target."""
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".partial")
    partial.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    partial.replace(path)
