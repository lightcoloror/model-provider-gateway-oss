from __future__ import annotations

import base64
import json
import sys
from contextlib import nullcontext
from pathlib import Path

import pytest

from model_provider_gateway.capability_router import EXIT_AWAITING_HOST_AGENT, CapabilityRoutingStore
from model_provider_gateway.mock_server import _minimal_wav_bytes, mock_cosyvoice_server, mock_server
from model_provider_gateway.multimodal_execution import (
    MultimodalHttpTransport,
    _cosyvoice_audio,
    _normalize_error,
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
        ("text", "anthropic", "anthropic-claude-sonnet-5", "text"),
        ("vision", "anthropic", "anthropic-claude-sonnet-5", "image"),
        ("ocr", "mistral", "mistral-ocr-4-0", "image"),
        ("asr", "siliconflow", "siliconflow-sensevoice-small", "audio"),
        ("asr", "assemblyai", "assemblyai-universal-2", "audio"),
        ("asr", "dashscope", "dashscope-qwen3-asr-flash", "audio"),
        ("tts", "openai", "openai-gpt-4o-mini-tts", "text"),
        ("tts", "dashscope", "dashscope-cosyvoice-v2", "instruction"),
        ("tts", "minimax", "minimax-speech-02-hd", "instruction"),
        ("embedding", "siliconflow", "siliconflow-bge-m3", "text"),
        ("image_gen", "openai", "openai-gpt-image-1", "text"),
        ("image_gen", "gemini", "gemini-nano-banana-3", "text"),
        ("image_gen", "dashscope", "dashscope-qwen-image-2-0-pro", "image"),
        ("image_gen", "dashscope", "dashscope-qwen-image-2-1-turbo", "instruction"),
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
    elif kind == "text":
        p = tmp_path / "in.txt"
        p.write_text("synthetic content", encoding="utf-8")
        artifacts.append(p)

    websocket = mock_cosyvoice_server() if preset_id == "dashscope-cosyvoice-v2" else nullcontext()
    with mock_server() as base_url, websocket as websocket_url:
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
            transport=MultimodalHttpTransport.loopback_stub(base_url, websocket_url=websocket_url),
        )
    assert res["ok"] is True
    assert res["status"] == "completed"
    assert res["dispatch_target"] == "online_api"
    assert res["redacted_audit"]["automatic_fallback_used"] is False
    assert res["redacted_audit"]["automatic_retry_used"] is False
    assert "synthetic-never-leak-key" not in json.dumps(res)

    if capability in {"text", "vision", "ocr", "asr"}:
        assert res["output_text"]
        if preset_id == "dashscope-qwen3-asr-flash":
            assert res["output_text"] == "mock native transcript"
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
        if provider_id == "dashscope":
            assert Path(res["output_artifacts"][0]["path"]).read_bytes() == PNG_1X1


def test_cosyvoice_rejects_failed_task() -> None:
    with mock_cosyvoice_server(fail_task=True) as url, pytest.raises(ValueError, match="synthesis failed"):
        _cosyvoice_audio(
            url.replace("http:", "ws:", 1) + "/api-ws/v1/inference",
            "synthetic-loopback-only", "cosyvoice-v2", "longxiaochun_v2", "wav", "test", 3,
        )


def test_cosyvoice_dependency_failure_is_explicit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "websockets.sync.client", None)
    with pytest.raises(RuntimeError) as error:
        _cosyvoice_audio("ws://127.0.0.1:1", "synthetic", "cosyvoice-v2", "voice", "wav", "test", 1)
    assert _normalize_error(error.value)[0] == "dependency_missing"


@pytest.mark.parametrize("url", [
    "https://dashscope-result-sh.oss-cn-shanghai.aliyuncs.com.example.org/image.png",
    "https://dashscope-result-sh.oss-cn-shanghai.aliyuncs.com@127.0.0.1/image.png",
    "http://dashscope-result-sh.oss-cn-shanghai.aliyuncs.com/image.png",
    "https://dashscope-result-sh.oss-cn-shanghai.aliyuncs.com:444/image.png",
    "https://dashscope-result-sh.oss-cn-shanghai-internal.aliyuncs.com/image.png",
    "https://dashscope-a717.oss-cn-shanghai-internal.aliyuncs.com/image.png",
    "https://dashscope-dead.oss-accelerate.aliyuncs.com/image.png",
    "https://customer-bucket.oss-cn-shanghai.aliyuncs.com/image.png",
    "https://169.254.169.254/image.png",
    "https://[::1]/image.png",
    "https://[::1/image.png?private-marker",
])
def test_dashscope_image_rejects_unreviewed_downloads(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected_opener(*args: object) -> None:
        pytest.fail("unreviewed URL reached the HTTP opener")

    monkeypatch.setattr("urllib.request.build_opener", unexpected_opener)
    with pytest.raises(ValueError, match="unreviewed image destination"):
        MultimodalHttpTransport()._dashscope_image_bytes(url, 1)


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


@pytest.mark.parametrize(
    ("data_type", "daily_budget", "ceiling", "error_class"),
    [
        ("biometric_data", 1.0, 0.1, "privacy_requires_local"),
        ("public_input", 0.0, 0.1, "cost_limit_exceeded"),
        ("public_input", 0.0, 1e-13, "cost_limit_exceeded"),
        ("public_input", 0.05, 0.1, "cost_limit_exceeded"),
        ("public_input", 1.0, float("nan"), "invalid_cost_ceiling"),
        ("public_input", 1.0, float("inf"), "invalid_cost_ceiling"),
        ("public_input", 1.0, float("-inf"), "invalid_cost_ceiling"),
    ],
)
def test_public_privacy_and_budget_guards_block_before_transport(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    data_type: str,
    daily_budget: float,
    ceiling: float,
    error_class: str,
) -> None:
    routing = CapabilityRoutingStore(tmp_path)
    secrets = MemorySecrets()
    secrets.set("provider/openai", "synthetic-key")
    routing.bind_slot("text", mode="online_api", provider_id="openai", daily_budget_usd=daily_budget)
    ledger_path = tmp_path / "ledger.json"

    def unexpected_execute(*args: object, **kwargs: object) -> None:
        pytest.fail("A blocked request reached the online transport")

    monkeypatch.setattr(MultimodalHttpTransport, "execute", unexpected_execute)
    result = execute_capability_via_router(
        capability="text",
        consumer_id="content_studio",
        task="rewrite",
        instruction="synthetic input",
        output_dir=tmp_path / "out",
        routing_store=routing,
        secret_store=secrets,
        data_type=data_type,
        privacy_tier="public",
        authorized=True,
        max_cost_usd=ceiling,
        ledger_path=ledger_path,
    )

    assert result["status"] == "blocked"
    assert result["error_class"] == error_class
    assert not ledger_path.exists()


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
    assert blocked_default["metadata"]["local_first_recommended"] is True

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
        override_mode="online_api",
        authorized=False,
        max_cost_usd=0.2,
    )
    assert blocked_unauth["status"] == "blocked"
    assert blocked_unauth["error_class"] == "authorization_required"
    assert blocked_unauth["metadata"]["local_first_recommended"] is True

    host = execute_capability_via_router(
        capability="text",
        consumer_id="vkp",
        task="summary",
        instruction="hi",
        output_dir=tmp_path / "out_host",
        routing_store=r_store,
        profile_store=p_store,
        secret_store=secrets,
        biometric_data=True,
        allow_cloud_override=True,
    )
    assert host["exit_code"] == EXIT_AWAITING_HOST_AGENT
    assert host["metadata"]["local_first_recommended"] is True
    packet = json.loads(Path(host["metadata"]["packet_path"]).read_text(encoding="utf-8"))
    assert packet["privacy_tier"] == "sensitive"
    assert packet["cloud_override_approved"] is True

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
            override_mode="online_api",
            authorized=True,
            max_cost_usd=0.2,
            transport=MultimodalHttpTransport.loopback_stub(base_url),
        )
    assert ok["ok"] is True
    assert ok["status"] == "completed"
    assert ok["metadata"]["cloud_override_used"] is True
    assert ok["metadata"]["local_first_recommended"] is True


def test_native_protocol_edge_cases_and_async_errors(tmp_path: Path) -> None:
    # 1. OpenAI Responses API fallback when top-level output_text is omitted.
    oa_dir = tmp_path / "openai"
    oa_dir.mkdir()
    r_oa = CapabilityRoutingStore(oa_dir)
    p_oa = UniversalProfileStore(oa_dir)
    s_oa = MemorySecrets()
    UniversalOnboardingService(p_oa, s_oa).onboard_provider(
        "openai", preset_id="openai-gpt-5-6-luna", api_key="synthetic-oa-secret"
    )
    r_oa.bind_slot(
        "text",
        mode="online_api",
        provider_id="openai",
        preset_id="openai-gpt-5-6-luna",
        max_cost_usd_per_call=1.0,
        daily_budget_usd=5.0,
    )
    with mock_server(responses_omit_output_text=True) as base_url:
        res_oa = execute_capability_via_router(
            capability="text",
            consumer_id="content_studio",
            task="responses_fallback",
            instruction="hello",
            output_dir=oa_dir / "out",
            routing_store=r_oa,
            profile_store=p_oa,
            secret_store=s_oa,
            authorized=True,
            max_cost_usd=0.2,
            transport=MultimodalHttpTransport.loopback_stub(base_url),
        )
    assert res_oa["ok"] is True
    assert res_oa["output_text"] == "mock-responses-ok"
    assert res_oa["usage"] == {
        "status": "reported",
        "prompt_tokens": 4,
        "completion_tokens": 2,
        "total_tokens": 6,
    }
    assert "synthetic-oa-secret" not in json.dumps(res_oa)

    # 2. Anthropic Messages API usage normalization (input_tokens + output_tokens -> total_tokens).
    an_dir = tmp_path / "anthropic"
    an_dir.mkdir()
    r_an = CapabilityRoutingStore(an_dir)
    p_an = UniversalProfileStore(an_dir)
    s_an = MemorySecrets()
    UniversalOnboardingService(p_an, s_an).onboard_provider(
        "anthropic", preset_id="anthropic-claude-sonnet-5", api_key="synthetic-an-secret"
    )
    r_an.bind_slot(
        "text",
        mode="online_api",
        provider_id="anthropic",
        preset_id="anthropic-claude-sonnet-5",
        max_cost_usd_per_call=1.0,
        daily_budget_usd=5.0,
    )
    with mock_server() as base_url:
        res_an = execute_capability_via_router(
            capability="text",
            consumer_id="content_studio",
            task="anthropic_messages",
            instruction="hello",
            output_dir=an_dir / "out",
            routing_store=r_an,
            profile_store=p_an,
            secret_store=s_an,
            authorized=True,
            max_cost_usd=0.2,
            transport=MultimodalHttpTransport.loopback_stub(base_url),
        )
    assert res_an["ok"] is True
    assert res_an["output_text"] == "mock-anthropic-ok"
    assert res_an["usage"] == {
        "status": "reported",
        "prompt_tokens": 3,
        "completion_tokens": 2,
        "total_tokens": 5,
    }
    assert "synthetic-an-secret" not in json.dumps(res_an)

    # 3. AssemblyAI 3-step async success poll count and error fail-closed without retry.
    aa_dir = tmp_path / "assemblyai"
    aa_dir.mkdir()
    wav = aa_dir / "in.wav"
    wav.write_bytes(_minimal_wav_bytes())
    r_aa = CapabilityRoutingStore(aa_dir)
    p_aa = UniversalProfileStore(aa_dir)
    s_aa = MemorySecrets()
    UniversalOnboardingService(p_aa, s_aa).onboard_provider(
        "assemblyai", preset_id="assemblyai-universal-2", api_key="synthetic-aa-secret"
    )
    r_aa.bind_slot(
        "asr",
        mode="online_api",
        provider_id="assemblyai",
        preset_id="assemblyai-universal-2",
        max_cost_usd_per_call=1.0,
        daily_budget_usd=5.0,
    )
    with mock_server() as base_url:
        ok_aa = execute_capability_via_router(
            capability="asr",
            consumer_id="vkp",
            task="assemblyai_ok",
            instruction="",
            artifacts=[wav],
            output_dir=aa_dir / "out_ok",
            routing_store=r_aa,
            profile_store=p_aa,
            secret_store=s_aa,
            authorized=True,
            max_cost_usd=0.2,
            transport=MultimodalHttpTransport.loopback_stub(base_url),
        )
    assert ok_aa["ok"] is True
    assert ok_aa["output_text"] == "mock assemblyai transcript"
    assert ok_aa["metadata"]["poll_attempts"] == 2
    assert "synthetic-aa-secret" not in json.dumps(ok_aa)

    with mock_server(assemblyai_error=True) as base_url:
        err_aa = execute_capability_via_router(
            capability="asr",
            consumer_id="vkp",
            task="assemblyai_err",
            instruction="",
            artifacts=[wav],
            output_dir=aa_dir / "out_err",
            routing_store=r_aa,
            profile_store=p_aa,
            secret_store=s_aa,
            authorized=True,
            max_cost_usd=0.2,
            transport=MultimodalHttpTransport.loopback_stub(base_url),
        )
    assert err_aa["ok"] is False
    assert err_aa["status"] == "failed"
    assert err_aa["redacted_audit"]["automatic_retry_used"] is False
    assert "synthetic-aa-secret" not in json.dumps(err_aa)
