from __future__ import annotations

import json
import warnings
from io import StringIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from model_provider_gateway import cli
from model_provider_gateway.capability_router import EXIT_AWAITING_HOST_AGENT
from model_provider_gateway.cli import main
from model_provider_gateway.onboarding import OnboardingService, ProfileStore
from model_provider_gateway.web import create_app


class MemorySecrets:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    def get(self, name: str) -> str | None:
        return self.values.get(name)

    def set(self, name: str, value: str) -> None:
        self.values[name] = value


class TerminalInput(StringIO):
    def isatty(self) -> bool:
        return True


def test_interactive_onboard_prompts_and_stores_hidden_key(tmp_path, monkeypatch, capsys) -> None:
    secrets = MemorySecrets()
    monkeypatch.setattr(cli, "KeyringSecretStore", lambda: secrets)
    monkeypatch.setattr("sys.stdin", TerminalInput("unknown\nazure-openai\nhttps://example.com\nMy-Resource\nGpt-4o\n\n"))

    def read_hidden(prompt, *, stream):
        assert "hidden" in prompt
        return "synthetic-hidden-value"

    monkeypatch.setattr(cli, "getpass", read_hidden)
    assert main(["router", "onboard", "--interactive", "--state-dir", str(tmp_path)]) == 0
    output = capsys.readouterr()
    assert "Choose a provider" in output.err
    assert "invalid value for provider field: resource_name" in output.err
    assert "default: 2024-10-21" in output.err
    assert "synthetic-hidden-value" not in output.out + output.err
    result = json.loads(output.out)
    assert result["profile"]["provider_fields"] == {
        "resource_name": "my-resource",
        "deployment_name": "Gpt-4o",
        "api_version": "2024-10-21",
    }
    assert secrets.values == {"provider/azure-openai": "synthetic-hidden-value"}
    assert all("synthetic-hidden-value" not in p.read_text(encoding="utf-8") for p in tmp_path.rglob("*.json"))


@pytest.mark.parametrize(
    "answers",
    ["openai\nsynthetic-piped-value\n", "azure-openai\ninvalid!\nsynthetic-piped-value\n"],
)
def test_interactive_onboard_with_piped_input(tmp_path, monkeypatch, capsys, answers) -> None:
    secrets = MemorySecrets()
    monkeypatch.setattr(cli, "KeyringSecretStore", lambda: secrets)
    stdin = StringIO(answers)
    monkeypatch.setattr("sys.stdin", stdin)
    code = main(["router", "onboard", "--interactive", "--api-key-stdin", "--state-dir", str(tmp_path)])
    output = capsys.readouterr()
    assert "synthetic-piped-value" not in output.out + output.err
    if answers.startswith("openai"):
        assert code == 0
        assert secrets.values == {"provider/openai": "synthetic-piped-value"}
    else:
        assert code == 2
        assert not secrets.values
        assert stdin.readline().strip() == "synthetic-piped-value"


def test_interactive_onboard_disallows_echo_fallback(tmp_path, monkeypatch, capsys) -> None:
    secrets = MemorySecrets()
    monkeypatch.setattr(cli, "KeyringSecretStore", lambda: secrets)
    monkeypatch.setattr("sys.stdin", TerminalInput())

    def unavailable(prompt, *, stream):
        warnings.warn("echo would be enabled", cli.GetPassWarning, stacklevel=2)
        pytest.fail("getpass must stop before reading input with echo")

    monkeypatch.setattr(cli, "getpass", unavailable)
    assert main(["router", "onboard", "openai", "--interactive", "--state-dir", str(tmp_path)]) == 2
    assert "hidden input is unavailable" in capsys.readouterr().out
    assert not secrets.values


def test_interactive_onboard_redacts_keyring_error(tmp_path, monkeypatch, capsys) -> None:
    class FailingBackend:
        def set_password(self, service, name, value):
            raise RuntimeError(f"write failed for {value}")

    monkeypatch.setattr(cli.KeyringSecretStore, "_module", lambda self: FailingBackend())
    monkeypatch.setattr("sys.stdin", StringIO("synthetic-backend-value\n"))
    args = ["router", "onboard", "openai", "--interactive", "--api-key-stdin", "--state-dir", str(tmp_path)]
    assert main(args) == 2
    output = capsys.readouterr()
    assert "could not save to the system keyring" in output.out
    assert "synthetic-backend-value" not in output.out + output.err


def test_v2_routing_ui_endpoints_and_key_reuse(tmp_path: Path) -> None:
    secrets = MemorySecrets()
    service = OnboardingService(ProfileStore(tmp_path), secrets)
    client = TestClient(create_app(state_dir=tmp_path, service=service))

    r = client.get("/api/v2/routing")
    assert r.status_code == 200
    data = r.json()
    csrf = data["csrf_token"]
    assert data["routing"]["host_agent_preset"] == "antigravity"
    assert len(data["universal_catalog"]["providers"]) == 23

    # CSRF check
    assert client.post("/api/v2/routing/host-preset", json={"host_agent_preset": "codex"}).status_code == 403

    # Switch host preset
    switched = client.post(
        "/api/v2/routing/host-preset",
        headers={"X-MPG-CSRF": csrf},
        json={"host_agent_preset": "claude_code"},
    )
    assert switched.status_code == 200
    assert switched.json()["routing"]["host_agent_preset"] == "claude_code"
    assert switched.json()["routing"]["slots"]["image_gen"]["mode"] == "online_api"

    # Save provider key once and auto-bind gap capability
    saved = client.post(
        "/api/v2/profiles",
        headers={"X-MPG-CSRF": csrf},
        json={
            "provider_id": "dashscope",
            "preset_id": "dashscope-qwen3-asr-flash",
            "api_key": "synthetic-secret-ds",
            "bind_capabilities": ["asr"],
        },
    )
    assert saved.status_code == 200
    assert "synthetic-secret-ds" not in saved.text
    assert saved.json()["bound_capabilities"] == ["asr"]
    assert saved.json()["routing"]["slots"]["asr"]["status"] == "ready"

    # Reuse stored key for another capability preset without supplying api_key
    reused = client.post(
        "/api/v2/profiles",
        headers={"X-MPG-CSRF": csrf},
        json={
            "provider_id": "dashscope",
            "preset_id": "dashscope-qwen-image-2-0-pro",
            "reuse_existing_secret": True,
            "bind_capabilities": ["image_gen"],
        },
    )
    assert reused.status_code == 200
    assert reused.json()["key_reused"] is True
    assert reused.json()["routing"]["slots"]["image_gen"]["status"] == "ready"

    # Minimal-fields Azure OpenAI onboarding
    azure = client.post(
        "/api/v2/profiles",
        headers={"X-MPG-CSRF": csrf},
        json={
            "provider_id": "azure-openai",
            "preset_id": "azure-openai-chat",
            "api_key": "synthetic-azure-key",
            "provider_fields": {"resource_name": "my-az-res", "deployment_name": "gpt-4o"},
        },
    )
    assert azure.status_code == 200
    assert "synthetic-azure-key" not in azure.text

    # Bind slot mode directly
    bound = client.post(
        "/api/v2/routing/bind",
        headers={"X-MPG-CSRF": csrf},
        json={"capability": "tts", "mode": "online_api", "provider_id": "minimax"},
    )
    assert bound.status_code == 200
    assert bound.json()["routing"]["slots"]["tts"]["preset_id"] == "minimax-speech-02-hd"

    # Offline mock smoke for ASR + host_agent
    smoke = client.post(
        "/api/v2/mock-smoke",
        headers={"X-MPG-CSRF": csrf},
        json={"capability": "asr", "mode": "online_api"},
    )
    assert smoke.status_code == 200
    assert smoke.json()["ok"] is True
    assert smoke.json()["provider_call_performed"] is False


def test_static_console_v2_elements_and_privacy(tmp_path: Path) -> None:
    service = OnboardingService(ProfileStore(tmp_path), MemorySecrets())
    client = TestClient(create_app(state_dir=tmp_path, service=service))
    html = client.get("/").text
    js = client.get("/assets/app.js").text
    assert "Content-Security-Policy" in html
    assert "host-agent-preset" in html
    assert "routing-body" in html
    assert 'value="image_gen"' in html
    assert "auto-bind-slots" in html
    assert "/api/v2/routing" in js
    assert "localStorage" not in js
    assert "sessionStorage" not in js


def test_cli_router_and_handoff_commands(tmp_path: Path, capsys) -> None:
    state_dir = str(tmp_path / "state")
    assert main(["router", "init-host", "antigravity", "--state-dir", state_dir]) == 0
    capsys.readouterr()

    assert main(["router", "status", "--state-dir", state_dir]) == 0
    status_doc = json.loads(capsys.readouterr().out)
    assert status_doc["host_agent_preset"] == "antigravity"
    assert status_doc["slots"]["text"]["mode"] == "host_agent"

    bind_rc = main(
        ["router", "bind", "asr", "--mode", "online_api", "--provider", "siliconflow", "--state-dir", state_dir]
    )
    assert bind_rc == 0
    capsys.readouterr()

    assert main(["router", "resolve", "vision", "--state-dir", state_dir]) == EXIT_AWAITING_HOST_AGENT
    capsys.readouterr()

    assert main(["router", "resolve", "vision", "--privacy-tier", "sensitive", "--state-dir", state_dir]) == 2
    assert json.loads(capsys.readouterr().out)["reason"] == "privacy_requires_local"

    assert (
        main(
            [
                "router",
                "resolve",
                "vision",
                "--biometric-data",
                "--allow-cloud-override",
                "--state-dir",
                state_dir,
            ]
        )
        == EXIT_AWAITING_HOST_AGENT
    )
    override_doc = json.loads(capsys.readouterr().out)
    assert override_doc["cloud_override_active"] is True
    assert override_doc["dispatch_target"] == "host_agent"
    assert override_doc["local_first_recommended"] is True

    assert main(["router", "mock-smoke", "--capability", "tts", "--mode", "online_api"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "completed"

    out_dir = tmp_path / "handoff_cli"
    assert (
        main(
            [
                "handoff",
                "prepare",
                "--consumer-id",
                "content_studio",
                "--task",
                "rewrite",
                "--capability",
                "text",
                "--instruction",
                "Summarize",
                "--output-dir",
                str(out_dir),
            ]
        )
        == EXIT_AWAITING_HOST_AGENT
    )
    prep = json.loads(capsys.readouterr().out)
    result_file = tmp_path / "result.json"
    result_file.write_text(json.dumps({"summary": "done"}), encoding="utf-8")
    assert (
        main(
            [
                "handoff",
                "submit",
                "--packet",
                prep["packet_path"],
                "--output-dir",
                str(out_dir),
                "--result-json",
                str(result_file),
                "--host-agent-id",
                "antigravity",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["status"] == "completed"
