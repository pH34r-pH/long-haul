"""The isolated Pi agent folder T3 runs for the Long Haul provider.

T3 discovers the provider's models from Pi, so one Pi provider entry that lists every configured
model makes all of them selectable in T3 under one provider. Pi talks to the local gateway, which
starts the server for whichever model a request names.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .config import ProviderConfig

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


def compaction_for(context: int) -> dict[str, int]:
    """Pi compacts when the conversation exceeds `contextWindow - reserveTokens`.

    Pi's defaults (16,384 reserved, 20,000 kept) assume a frontier-sized window and would compact on
    every turn of an 8K model, so both are scaled to the serving context.
    """
    return {
        "reserveTokens": min(16_384, max(1_024, context // 4)),
        "keepRecentTokens": min(20_000, max(1_024, context // 3)),
    }


def models_json(config: ProviderConfig, gateway_key: str) -> dict[str, Any]:
    models = []
    for entry in config.models:
        model: dict[str, Any] = {
            "id": entry.id,
            "name": entry.label,
            "input": ["text"],
            "reasoning": entry.reasoning,
            "contextWindow": entry.context,
            "maxTokens": entry.max_output,
            "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
        }
        if entry.reasoning:
            # The Qwen chat templates switch thinking on or off; there are no intermediate levels.
            model["thinkingLevelMap"] = {"minimal": None, "low": None, "medium": None}
        models.append(model)
    provider = {
        "baseUrl": f"http://127.0.0.1:{config.port}/v1",
        "api": "openai-completions",
        "apiKey": gateway_key,
        "compat": {
            "supportsDeveloperRole": False,
            "supportsReasoningEffort": False,
            "maxTokensField": "max_tokens",
        },
        "models": models,
    }
    return {"providers": {config.provider_id: provider}}


def settings_json(config: ProviderConfig) -> dict[str, Any]:
    default = config.model(config.default_model)
    assert default is not None
    return {
        "defaultProvider": config.provider_id,
        "defaultModel": config.default_model,
        "defaultThinkingLevel": "off",
        "compaction": {
            "enabled": True,
            **compaction_for(default.context),
            "modelOverrides": {
                f"{config.provider_id}/{entry.id}": compaction_for(entry.context) for entry in config.models
            },
        },
    }


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".partial")
    partial.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    partial.replace(path)


def write_agent_dir(agent_dir: Path, config: ProviderConfig, gateway_key: str) -> list[Path]:
    """(Re)write the generated files; Pi's own state (sessions, auth) in the folder is kept."""
    written = [agent_dir / "models.json", agent_dir / "settings.json", agent_dir / "extensions" / "long-haul-schema.js"]
    _write_json(written[0], models_json(config, gateway_key))
    _write_json(written[1], settings_json(config))
    written[2].parent.mkdir(parents=True, exist_ok=True)
    written[2].write_text(SCHEMA_EXTENSION, encoding="utf-8")
    return written
