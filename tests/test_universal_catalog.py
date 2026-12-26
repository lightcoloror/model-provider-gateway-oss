from __future__ import annotations

import json
from pathlib import Path

import pytest

from model_provider_gateway.audit import assert_secretless
from model_provider_gateway.universal_catalog import (
    UNIVERSAL_CAPABILITIES,
    UniversalOnboardingService,
    UniversalProfileStore,
    build_universal_profile,
    presets_for_capability,
    universal_catalog_list,
    universal_catalog_show,
    universal_onboarding_catalog,
    universal_profile_revision,
    validate_universal_profile,
)


@pytest.mark.parametrize(("preset", "legacy_protocol", "legacy_path", "protocol", "url"), [
    ("dashscope-qwen3-asr-flash", "audio_transcriptions", "/audio/transcriptions", "dashscope_asr",
     "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"),
    ("dashscope-cosyvoice-v2", "audio_speech", "/audio/speech", "dashscope_cosyvoice",
     "https://dashscope.aliyuncs.com/api-ws/v1/inference"),
    ("dashscope-qwen-image-2-0-pro", "image_generations", "/images/generations", "dashscope_image",
     "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation"),
    ("minimax-speech-02-hd", "audio_speech", "/audio/speech", "minimax_tts",
     "https://api.minimaxi.com/v1/t2a_v2"),
])
def test_native_preset_routes_and_legacy_store_upgrade(
    tmp_path: Path, preset: str, legacy_protocol: str, legacy_path: str, protocol: str, url: str,
) -> None:
    profile = build_universal_profile(preset, "env:SYNTHETIC_PROVIDER_KEY", max_calls=7)
    assert profile["protocol"] == protocol
    assert profile["base_url"] + profile["endpoint_path"] == url
    legacy = {
        **profile, "protocol": legacy_protocol, "endpoint_path": legacy_path,
        "provider_options": dict(profile["provider_options"]),
    }
    if protocol in {"dashscope_cosyvoice", "dashscope_image"}:
        legacy["base_url"] += "/compatible-mode/v1"
    if protocol == "dashscope_cosyvoice":
        legacy["provider_options"]["voice"] = "longxiaochun"
    legacy["route_revision"] = universal_profile_revision(legacy)
    store = UniversalProfileStore(tmp_path)
    store.path.write_text(json.dumps({
        "schema": "model_provider_gateway.universal_profile_store.v2", "profiles": [legacy],
    }), encoding="utf-8")
    assert store.get_profile(preset) == profile
    assert json.loads(store.path.read_text(encoding="utf-8"))["profiles"] == [legacy]


class MemorySecrets:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    def get(self, name: str) -> str | None:
        return self.values.get(name)

    def set(self, name: str, value: str) -> None:
        self.values[name] = value


def test_universal_catalog_counts_and_unique_presets() -> None:
    rows = universal_catalog_list()
    assert len(rows) == 23
    assert sum(r["setup_mode"] == "api_key_only" for r in rows) == 20
    assert sum(r["setup_mode"] == "minimal_fields" for r in rows) == 3
    assert all(r["onboarding_status"] == "ready" for r in rows)

    assemblyai = universal_catalog_show("assemblyai")
    assert assemblyai["auth_env"] == "ASSEMBLYAI_API_KEY"
    assert assemblyai["capability_status"]["asr"] == "reviewed"
    assert assemblyai["models"][0]["protocol"] == "assemblyai_async"
    assert assemblyai["models"][0]["endpoint_path"] == "/transcript"

    openai_entry = universal_catalog_show("openai")
    assert openai_entry["models"][0]["endpoint_path"] == "/responses"

    anthropic_entry = universal_catalog_show("anthropic")
    assert anthropic_entry["models"][0]["endpoint_path"] == "/v1/messages"

    preset_ids: list[str] = []
    for row in rows:
        provider = universal_catalog_show(row["provider_id"])
        assert set(provider["capability_status"]) == set(UNIVERSAL_CAPABILITIES)
        assert provider["models"]
        preset_ids.extend(m["preset_id"] for m in provider["models"])
    assert len(preset_ids) == len(set(preset_ids))

    for cap in UNIVERSAL_CAPABILITIES:
        assert presets_for_capability(cap), f"missing presets for {cap}"


def test_every_key_only_provider_builds_valid_v2_profile() -> None:
    for row in universal_catalog_list():
        if row["setup_mode"] != "api_key_only":
            continue
        provider = universal_catalog_show(row["provider_id"])
        profile = build_universal_profile(
            provider["models"][0]["preset_id"],
            f"env:{provider['auth_env']}",
            last_verified="2026-12-25T00:00:00+00:00",
        )
        assert validate_universal_profile(profile) == profile
        assert_secretless(profile)


def test_minimal_fields_cloud_platforms_validate_strictly() -> None:
    azure = build_universal_profile(
        "azure-openai-chat",
        "keyring:provider/azure-openai",
        provider_fields={"resource_name": "my-azure-res", "deployment_name": "gpt-4o"},
        last_verified="2026-12-25T00:00:00+00:00",
    )
    assert azure["base_url"] == "https://my-azure-res.openai.azure.com/openai/deployments/gpt-4o"
    assert azure["allowed_destinations"] == ["my-azure-res.openai.azure.com"]
    assert azure["provider_options"]["api_version"] == "2024-10-21"

    vertex = build_universal_profile(
        "vertex-gemini-2-5-flash",
        "env:VERTEX_ACCESS_CRED",
        provider_fields={"project_id": "my-gcp-project"},
        last_verified="2026-12-25T00:00:00+00:00",
    )
    assert (
        vertex["base_url"]
        == "https://us-central1-aiplatform.googleapis.com/v1/projects/my-gcp-project/locations/us-central1/endpoints/openapi"
    )

    bedrock = build_universal_profile(
        "bedrock-claude-sonnet",
        "env:AWS_CRED_REF",
        provider_fields={},
        last_verified="2026-12-25T00:00:00+00:00",
    )
    assert bedrock["base_url"] == "https://bedrock-runtime.us-east-1.amazonaws.com"
    assert bedrock["model"] == "anthropic.claude-3-7-sonnet-20250219-v1:0"


@pytest.mark.parametrize(
    ("preset_id", "fields"),
    [
        ("azure-openai-chat", {}),
        ("azure-openai-chat", {"resource_name": "https://evil.example", "deployment_name": "gpt-4o"}),
        ("azure-openai-chat", {"resource_name": "my-azure-res", "deployment_name": "gpt-4o", "api_version": "bad"}),
        ("vertex-gemini-2-5-flash", {}),
        ("vertex-gemini-2-5-flash", {"project_id": "my-gcp-project", "location": "evil.example/path"}),
        ("bedrock-claude-sonnet", {"region": "https://evil.example"}),
        ("dashscope-qwen3-6-flash", {"workspace_host": "ws-x.cn-shanghai.maas.aliyuncs.com"}),
        ("dashscope-qwen3-6-flash", {"base_url": "https://evil.example/v1"}),
    ],
)
def test_invalid_minimal_or_arbitrary_fields_are_rejected(preset_id: str, fields: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        build_universal_profile(preset_id, "keyring:provider/test", provider_fields=fields)


def test_provider_key_reuse_across_capabilities_without_echoing_secret(tmp_path: Path) -> None:
    secrets = MemorySecrets()
    store = UniversalProfileStore(tmp_path)
    svc = UniversalOnboardingService(store, secrets)

    first = svc.onboard_provider(
        "dashscope",
        preset_id="dashscope-qwen3-6-flash",
        api_key="synthetic-key-value-1",
    )
    assert first["credential_ready"] is True
    assert first["key_reused"] is False
    assert first["secret_echoed"] is False
    assert secrets.values["provider/dashscope"] == "synthetic-key-value-1"

    second = svc.onboard_provider(
        "dashscope",
        preset_id="dashscope-qwen3-asr-flash",
        api_key=None,
        reuse_existing_secret=True,
    )
    assert second["credential_ready"] is True
    assert second["key_reused"] is True
    assert second["profile"]["auth_storage"] == "keyring"
    assert "synthetic-key-value-1" not in json.dumps(first)
    assert "synthetic-key-value-1" not in json.dumps(second)
    assert "synthetic-key-value-1" not in (tmp_path / "universal-profiles.json").read_text(encoding="utf-8")

    catalog = universal_onboarding_catalog(secret_store=secrets)
    ds = next(p for p in catalog["providers"] if p["provider_id"] == "dashscope")
    assert ds["credential_ready"] is True


def test_invalid_fields_fail_before_storing_secret(tmp_path: Path) -> None:
    secrets = MemorySecrets()
    svc = UniversalOnboardingService(UniversalProfileStore(tmp_path), secrets)
    with pytest.raises(ValueError):
        svc.onboard_provider(
            "azure-openai",
            preset_id="azure-openai-chat",
            api_key="synthetic-key-never-store",
            provider_fields={"resource_name": "BAD://HOST", "deployment_name": "gpt-4o"},
        )
    assert secrets.values == {}
