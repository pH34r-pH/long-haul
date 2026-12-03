"""Offer a model running on this fleet machine as a provider in the local T3 Code.

``llama-server`` serves one model on loopback behind a random key, the Pi coding agent talks to
it, and T3 Code lists Pi as the provider "Long Haul Fleet". The module uses the standard library
only, so a host can keep a copy and run it as a script.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

INSTANCE_ID = "long_haul_fleet"
DISPLAY_NAME = "Long Haul Fleet"
PI_PROVIDER = "long-haul-fleet"
_LOG_LIMIT = 5_000_000
# llama-server compiles tool schemas into a grammar and rejects some regular expressions and large
# bounds in them. The tools still check their own arguments, so the model is not told those limits.
_SCHEMA_EXTENSION = """const BOUNDS = ["pattern", "minLength", "maxLength", "minItems", "maxItems"];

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


@dataclass(frozen=True)
class ModelNode:
    server: str
    model: str
    alias: str
    label: str
    pi: str
    port: int = 8811
    context: int = 32768
    gpu: int | None = None
    idle_seconds: int = 900


def server_command(node: ModelNode, key_file: Path) -> list[str]:
    return [
        node.server, "--model", node.model, "--alias", node.alias,
        "--host", "127.0.0.1", "--port", str(node.port), "--api-key-file", str(key_file),
        "--ctx-size", str(node.context), "--parallel", "1", "--gpu-layers", "99",
        "--flash-attn", "on", "--cache-type-k", "q8_0", "--cache-type-v", "q8_0", "--jinja",
        "--no-webui", "--no-slots", "--sleep-idle-seconds", str(node.idle_seconds),
    ]  # fmt: skip


def pi_models(node: ModelNode, key: str) -> dict[str, Any]:
    model = {
        "id": node.alias,
        "name": node.label,
        "reasoning": True,
        # The chat template only switches thinking on or off.
        "thinkingLevelMap": {"minimal": None, "low": None, "medium": None},
        "contextWindow": node.context,
        "maxTokens": min(8192, node.context // 4),
        "input": ["text"],
    }
    provider = {
        "baseUrl": f"http://127.0.0.1:{node.port}/v1",
        "api": "openai-completions",
        "apiKey": key,
        "compat": {
            "supportsDeveloperRole": False,
            "supportsReasoningEffort": False,
            "thinkingFormat": "qwen-chat-template",
        },
        "models": [model],
    }
    return {"providers": {PI_PROVIDER: provider}}


def t3_instance(node: ModelNode, agent_dir: Path) -> dict[str, Any]:
    environment = {"PI_CODING_AGENT_DIR": str(agent_dir), "PI_OFFLINE": "1"}
    return {
        "driver": "pi",
        "displayName": DISPLAY_NAME,
        "enabled": True,
        "environment": [
            {"name": name, "value": value, "sensitive": False}
            for name, value in environment.items()
        ],
        # Settings and extensions found in a project are not loaded into the agent.
        "config": {
            "enabled": True,
            "binaryPath": node.pi,
            "launchArgs": "--no-approve",
        },
    }


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".partial")
    partial.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    partial.replace(path)


def set_instance(settings: Path, instance: dict[str, Any] | None) -> None:
    """Add, replace or (with None) remove our instance, keeping everything else T3 has saved."""
    current = (
        json.loads(settings.read_text(encoding="utf-8")) if settings.exists() else {}
    )
    if settings.exists():
        shutil.copy2(settings, settings.with_name(settings.name + ".before-long-haul"))
    instances = current.setdefault("providerInstances", {})
    if instance is None:
        instances.pop(INSTANCE_ID, None)
    else:
        instances[INSTANCE_ID] = instance
    _write_json(settings, current)


def register(node: ModelNode, state: Path, settings: Path) -> None:
    for path in (node.server, node.model, node.pi):
        if not Path(path).is_file():
            raise ValueError(f"{path} is not a file")
    state.mkdir(parents=True, exist_ok=True)
    key_file = state / "model.key"
    if not key_file.exists():
        key_file.touch(mode=0o600)
        key_file.write_text(secrets.token_urlsafe(32) + "\n", encoding="ascii")
    agent_dir = state / "pi-agent"
    _write_json(
        agent_dir / "models.json", pi_models(node, key_file.read_text("ascii").strip())
    )
    defaults = {
        "defaultProvider": PI_PROVIDER,
        "defaultModel": node.alias,
        "defaultThinkingLevel": "off",
    }
    _write_json(agent_dir / "settings.json", defaults)
    extension = agent_dir / "extensions" / "long-haul-schema.js"
    extension.parent.mkdir(exist_ok=True)
    extension.write_text(_SCHEMA_EXTENSION, encoding="utf-8")
    _write_json(state / "node.json", asdict(node))
    set_instance(settings, t3_instance(node, agent_dir))


def serve(state: Path, retry_seconds: float = 30.0) -> None:
    """Keep the model server running. It unloads the model from the GPU while idle."""
    node = ModelNode(**json.loads((state / "node.json").read_text(encoding="utf-8")))
    environment = dict(os.environ)
    if node.gpu is not None:
        environment["CUDA_VISIBLE_DEVICES"] = str(node.gpu)
    log = state / "model.log"
    while True:
        if log.exists() and log.stat().st_size > _LOG_LIMIT:
            log.replace(log.with_name("model.log.1"))
        with log.open("ab") as output:
            subprocess.run(
                server_command(node, state / "model.key"),
                env=environment,
                stdout=output,
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                check=False,
            )
        time.sleep(retry_seconds)


def _parser() -> argparse.ArgumentParser:
    home = Path.home()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--state", type=Path, default=home / ".long-haul" / "model")
    parser.add_argument(
        "--t3-settings", type=Path, default=home / ".t3" / "userdata" / "settings.json"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser(
        "register", help="configure the model and add the provider to T3"
    )
    add.add_argument("--server", required=True, help="path to llama-server")
    add.add_argument("--model", required=True, help="path to a GGUF model")
    add.add_argument("--pi", required=True, help="path to the Pi coding agent")
    add.add_argument("--alias", required=True, help="short model id")
    add.add_argument("--label", required=True, help="name shown in T3")
    add.add_argument("--port", type=int, default=8811)
    add.add_argument("--context", type=int, default=32768)
    add.add_argument(
        "--gpu", type=int, help="CUDA device index; all devices when omitted"
    )
    commands.add_parser("serve", help="run the model server")
    commands.add_parser("remove", help="take the provider out of T3")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "serve":
        serve(args.state)
    elif args.command == "remove":
        set_instance(args.t3_settings, None)
    else:
        fields = ("server", "model", "alias", "label", "pi", "port", "context", "gpu")
        register(
            ModelNode(**{name: getattr(args, name) for name in fields}),
            args.state,
            args.t3_settings,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
