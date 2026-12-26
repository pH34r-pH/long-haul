import json
import shutil
import subprocess

import pytest

from long_haul.bridge import t3_provider


def _node(tmp_path, **changes):
    for name in ("llama-server", "model.gguf", "pi"):
        (tmp_path / name).write_text("x", encoding="utf-8")
    values = {
        "server": str(tmp_path / "llama-server"),
        "model": str(tmp_path / "model.gguf"),
        "pi": str(tmp_path / "pi"),
        "alias": "small",
        "label": "Small model",
    }
    return t3_provider.ModelNode(**values | changes)


def test_register_adds_one_provider_and_keeps_the_rest(tmp_path):
    settings = tmp_path / "settings.json"
    original = {
        "idleCompaction": "off",
        "providerInstances": {"other": {"driver": "codex"}},
    }
    settings.write_text(json.dumps(original), encoding="utf-8")
    state = tmp_path / "state"

    t3_provider.register(_node(tmp_path, gpu=1), state, settings)
    key = (state / "model.key").read_text("ascii").strip()
    t3_provider.register(_node(tmp_path, gpu=1), state, settings)

    saved = json.loads(settings.read_text("utf-8"))
    assert saved["idleCompaction"] == "off"
    assert saved["providerInstances"]["other"] == {"driver": "codex"}
    instance = saved["providerInstances"][t3_provider.INSTANCE_ID]
    assert instance["driver"] == "pi"
    assert key not in settings.read_text("utf-8")
    models = json.loads((state / "pi-agent" / "models.json").read_text("utf-8"))
    assert models["providers"][t3_provider.PI_PROVIDER]["apiKey"] == key
    assert (state / "model.key").read_text("ascii").strip() == key

    t3_provider.set_instance(settings, None)
    assert json.loads(settings.read_text("utf-8")) == original


def test_model_server_listens_only_on_loopback_and_needs_a_key(tmp_path):
    command = t3_provider.server_command(_node(tmp_path), tmp_path / "model.key")

    assert command[command.index("--host") + 1] == "127.0.0.1"
    assert command[command.index("--api-key-file") + 1] == str(tmp_path / "model.key")
    assert "--no-webui" in command


def test_register_refuses_missing_files_without_touching_t3(tmp_path):
    settings = tmp_path / "settings.json"
    node = _node(tmp_path, model=str(tmp_path / "absent.gguf"))

    with pytest.raises(ValueError, match="absent"):
        t3_provider.register(node, tmp_path / "state", settings)
    assert not settings.exists()


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node")
def test_tool_schemas_lose_only_the_limits_llama_server_rejects(tmp_path):
    state = tmp_path / "state"
    t3_provider.register(_node(tmp_path), state, tmp_path / "settings.json")
    extension = state / "pi-agent" / "extensions" / "long-haul-schema.js"
    module = tmp_path / "extension.mjs"
    module.write_text(extension.read_text("utf-8"), encoding="utf-8")
    properties = {
        "pattern": {"type": "string", "pattern": r"^\S$", "maxLength": 120000},
    }
    payload = {"tools": [{"parameters": {"type": "object", "properties": properties}}]}
    script = (
        f"import register from {json.dumps(module.as_uri())};"
        "let hook; register({ on: (_, handler) => { hook = handler; } });"
        f"console.log(JSON.stringify(hook({{ payload: {json.dumps(payload)} }})));"
    )

    done = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=True,
    )

    schema = json.loads(done.stdout)["tools"][0]["parameters"]
    assert schema["properties"] == {"pattern": {"type": "string"}}
