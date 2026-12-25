from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest

from model_provider_gateway.capability_router import EXIT_AWAITING_HOST_AGENT, CapabilityRoutingStore
from model_provider_gateway.mock_server import _minimal_wav_bytes, mock_server
from model_provider_gateway.multimodal_execution import (
    MultimodalHttpTransport,
    execute_capability_via_router,
)
from model_provider_gateway.universal_catalog import (
    UniversalOnboardingService,
    UniversalProfileStore,
)

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


class MemorySecrets:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    def get(self, name: str) -> str | None:
        return self.values.get(name)

    def set(self, name: str, value: str) -> None:
        self.values[name] = value


@pytest.mark.parametrize(
    ("capability", "provider_id", "preset_id", "kind"),
    [
        ("text", "openai", "openai-gpt-5-6-luna", "text"),
        ("vision", "openai", "openai-gpt-5-6-luna", "image"),
        ("ocr", "mistral", "mistral-ocr-4-0", "image"),
        ("asr", "siliconflow", "siliconflow-sensevoice-small", "audio"),
        ("tts", "openai", "openai-gpt-4o-mini-tts", "text"),
        ("embedding", "siliconflow", "siliconflow-bge-m3", "text"),
        ("image_gen", "openai", "openai-gpt-image-1", "text"),
        ("image_gen", "gemini", "gemini-nano-banana-3", "text"),
    ],
)
def test_all_seven_capabilities_execute_against_loopback(
    tmp_path: Path,
    capability: str,
    provider_id: str,
    preset_id: str,
    kind: str,
) -> None:
    r_store = CapabilityRoutingStore(tmp_path)
    p_store = UniversalProfileStore(tmp_path)
    secrets = MemorySecrets()
    svc = UniversalOnboardingService(p_store, secrets)
    svc.onboard_provider(provider_id, preset_id=preset_id, api_key="synthetic-never-leak-key")
    r_store.bind_slot(
        capability,
        mode="online_api",
        provider_id=provider_id,
        preset_id=preset_id,
        max_cost_usd_per_call=1.0,
        daily_budget_usd=5.0,
    )

    artifacts: list[Path] = []
    if kind == "image":
        p = tmp_path / "in.png"
        p.write_bytes(PNG_1X1)
        artifacts.append(p)
    elif kind == "audio":
        p = tmp_path / "in.wav"
        p.write_bytes(_minimal_wav_bytes())
        artifacts.append(p)
    else:
        p = tmp_path / "in.txt"
        p.write_text("synthetic content", encoding="utf-8")
        artifacts.append(p)

    with mock_server() as base_url:
        res = execute_capability_via_router(
            capability=capability,
            consumer_id="content_studio",
            task=f"test_{capability}",
            instruction="Run synthetic loopback test.",
            artifacts=artifacts,
            output_dir=tmp_path / "out",
            routing_store=r_store,
            profile_store=p_store,
            secret_store=secrets,
            privacy_tier="synthetic",
            authorized=True,
            max_cost_usd=0.2,
            transport=MultimodalHttpTransport.loopback_stub(base_url),
        )
    assert res["ok"] is True
    assert res["status"] == "completed"
    assert res["dispatch_target"] == "online_api"
    assert res["redacted_audit"]["automatic_fallback_used"] is False
    assert res["redacted_audit"]["automatic_retry_used"] is False
    assert "synthetic-never-leak-key" not in json.dumps(res)

    if capability in {"text", "vision", "ocr", "asr"}:
        assert res["output_text"]
    elif capability == "tts":
        assert res["output_artifacts"][0]["mime_type"] == "audio/wav"
        assert Path(res["output_artifacts"][0]["path"]).is_file()
    elif capability == "embedding":
        emb_path = Path(res["output_artifacts"][0]["path"])
        emb_doc = json.loads(emb_path.read_text(encoding="utf-8"))
        assert emb_doc["dimensions"] == 4
        assert len(emb_doc["vectors"]) == 1
    elif capability == "image_gen":
        assert res["output_artifacts"][0]["mime_type"] == "image/png"
        assert Path(res["output_artifacts"][0]["path"]).is_file()


def test_authorization_cost_replay_and_error_guards(tmp_path: Path) -> None:
    r_store = CapabilityRoutingStore(tmp_path)
    p_store = UniversalProfileStore(tmp_path)
    secrets = MemorySecrets()
    svc = UniversalOnboardingService(p_store, secrets)
    svc.onboard_provider("openai", preset_id="openai-gpt-5-6-luna", api_key="synthetic-key")
    r_store.bind_slot(
        "text",
        mode="online_api",
        provider_id="openai",
        preset_id="openai-gpt-5-6-luna",
        max_cost_usd_per_call=0.5,
        daily_budget_usd=1.0,
    )

    unauth = execute_capability_via_router(
        capability="text",
        consumer_id="content_studio",
        task="rewrite",
        instruction="hi",
        output_dir=tmp_path / "out",
        routing_store=r_store,
        profile_store=p_store,
        secret_store=secrets,
        authorized=False,
    )
    assert unauth["status"] == "blocked"
    assert unauth["error_class"] == "authorization_required"

    over_cap = execute_capability_via_router(
        capability="text",
        consumer_id="content_studio",
        task="rewrite",
        instruction="hi",
        output_dir=tmp_path / "out",
        routing_store=r_store,
        profile_store=p_store,
        secret_store=secrets,
        authorized=True,
        max_cost_usd=2.0,
    )
    assert over_cap["status"] == "blocked"
    assert over_cap["error_class"] == "cost_limit_exceeded"

    with mock_server() as base_url:
        first = execute_capability_via_router(
            capability="text",
            consumer_id="content_studio",
            task="rewrite",
            instruction="hi",
            output_dir=tmp_path / "out",
            routing_store=r_store,
            profile_store=p_store,
            secret_store=secrets,
            authorized=True,
            max_cost_usd=0.2,
            request_id="fixed-replay-id",
            transport=MultimodalHttpTransport.loopback_stub(base_url),
        )
        second = execute_capability_via_router(
            capability="text",
            consumer_id="content_studio",
            task="rewrite",
            instruction="hi",
            output_dir=tmp_path / "out",
            routing_store=r_store,
            profile_store=p_store,
            secret_store=secrets,
            authorized=True,
            max_cost_usd=0.2,
            request_id="fixed-replay-id",
            transport=MultimodalHttpTransport.loopback_stub(base_url),
        )
    assert first["status"] == "completed"
    assert second["status"] == "blocked"
    assert second["error_class"] == "request_replay"

    with mock_server(status=429) as base_url:
        limited = execute_capability_via_router(
            capability="text",
            consumer_id="content_studio",
            task="rewrite",
            instruction="hi",
            output_dir=tmp_path / "out",
            routing_store=r_store,
            profile_store=p_store,
            secret_store=secrets,
            authorized=True,
            max_cost_usd=0.1,
            transport=MultimodalHttpTransport.loopback_stub(base_url),
        )
    assert limited["status"] == "failed"
    assert limited["error_class"] == "rate_limited"
    assert limited["retryable"] is True


def test_host_agent_dispatch_returns_rc11(tmp_path: Path) -> None:
    r_store = CapabilityRoutingStore(tmp_path)
    p_store = UniversalProfileStore(tmp_path)
    r_store.apply_host_preset("antigravity")
    res = execute_capability_via_router(
        capability="vision",
        consumer_id="vkp",
        task="visual",
        instruction="Inspect image",
        output_dir=tmp_path / "handoff",
        routing_store=r_store,
        profile_store=p_store,
        secret_store=MemorySecrets(),
        privacy_tier="public",
    )
    assert res["status"] == "awaiting_host_agent"
    assert res["exit_code"] == EXIT_AWAITING_HOST_AGENT
    assert Path(res["metadata"]["packet_path"]).is_file()


def test_sensitive_online_execution_requires_override_and_authorization(tmp_path: Path) -> None:
    r_store = CapabilityRoutingStore(tmp_path)
    p_store = UniversalProfileStore(tmp_path)
    secrets = MemorySecrets()
    svc = UniversalOnboardingService(p_store, secrets)
    svc.onboard_provider("openai", preset_id="openai-gpt-5-6-luna", api_key="synthetic-key")
    r_store.bind_slot(
        "text",
        mode="online_api",
        provider_id="openai",
        preset_id="openai-gpt-5-6-luna",
        max_cost_usd_per_call=0.5,
        daily_budget_usd=1.0,
    )

    blocked_default = execute_capability_via_router(
        capability="text",
        consumer_id="vkp",
        task="summary",
        instruction="hi",
        output_dir=tmp_path / "out_default",
        routing_store=r_store,
        profile_store=p_store,
        secret_store=secrets,
        privacy_tier="sensitive",
        authorized=True,
        max_cost_usd=0.2,
    )
    assert blocked_default["status"] == "blocked"
    assert blocked_default["error_class"] == "privacy_requires_local"

    blocked_unauth = execute_capability_via_router(
        capability="text",
        consumer_id="vkp",
        task="summary",
        instruction="hi",
        output_dir=tmp_path / "out_unauth",
        routing_store=r_store,
        profile_store=p_store,
        secret_store=secrets,
        privacy_tier="sensitive",
        allow_cloud_override=True,
        authorized=False,
        max_cost_usd=0.2,
    )
    assert blocked_unauth["status"] == "blocked"
    assert blocked_unauth["error_class"] == "authorization_required"

    with mock_server() as base_url:
        ok = execute_capability_via_router(
            capability="text",
            consumer_id="vkp",
            task="summary",
            instruction="hi",
            output_dir=tmp_path / "out_ok",
            routing_store=r_store,
            profile_store=p_store,
            secret_store=secrets,
            privacy_tier="sensitive",
            allow_cloud_override=True,
            authorized=True,
            max_cost_usd=0.2,
            transport=MultimodalHttpTransport.loopback_stub(base_url),
        )
    assert ok["ok"] is True
    assert ok["status"] == "completed"
    assert ok["metadata"]["cloud_override_used"] is True
