from __future__ import annotations

from pathlib import Path

import pytest

from model_provider_gateway.capability_router import (
    EXIT_AWAITING_HOST_AGENT,
    HOST_AGENT_PRESETS,
    CapabilityRoutingStore,
    resolve_capability_route,
    routing_status_summary,
)
from model_provider_gateway.universal_catalog import (
    UNIVERSAL_CAPABILITIES,
    UniversalOnboardingService,
    UniversalProfileStore,
)


class MemorySecrets:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    def get(self, name: str) -> str | None:
        return self.values.get(name)

    def set(self, name: str, value: str) -> None:
        self.values[name] = value


def test_all_six_host_presets_and_binding_preservation(tmp_path: Path) -> None:
    assert set(HOST_AGENT_PRESETS) == {
        "antigravity",
        "codex",
        "claude_code",
        "cursor",
        "headless_online",
        "strict_local",
    }
    r_store = CapabilityRoutingStore(tmp_path)
    p_store = UniversalProfileStore(tmp_path)
    secrets = MemorySecrets()
    svc = UniversalOnboardingService(p_store, secrets)

    svc.onboard_provider("siliconflow", preset_id="siliconflow-sensevoice-small", api_key="synthetic-sf")
    r_store.bind_slot("asr", mode="online_api", provider_id="siliconflow")

    for preset_name in ("codex", "claude_code", "cursor", "headless_online", "strict_local", "antigravity"):
        doc = r_store.apply_host_preset(preset_name, preserve_online_bindings=True)
        assert doc["host_agent_preset"] == preset_name
        assert set(doc["slots"]) == set(UNIVERSAL_CAPABILITIES)
        assert doc["slots"]["asr"]["provider_id"] == "siliconflow"
        assert doc["slots"]["asr"]["preset_id"] == "siliconflow-sensevoice-small"


def test_slot_bind_auto_selects_preset_and_rejects_mismatch(tmp_path: Path) -> None:
    r_store = CapabilityRoutingStore(tmp_path)
    doc = r_store.bind_slot("tts", mode="online_api", provider_id="minimax")
    assert doc["slots"]["tts"]["preset_id"] == "minimax-speech-02-hd"

    with pytest.raises(ValueError, match="no reviewed preset"):
        r_store.bind_slot("tts", mode="online_api", provider_id="deepseek")


def test_resolve_host_agent_and_headless_fail_closed(tmp_path: Path) -> None:
    r_store = CapabilityRoutingStore(tmp_path)
    p_store = UniversalProfileStore(tmp_path)
    secrets = MemorySecrets()
    r_store.apply_host_preset("antigravity")

    host = resolve_capability_route(
        "vision",
        routing_store=r_store,
        profile_store=p_store,
        secret_store=secrets,
        host_agent_available=True,
    )
    assert host["status"] == "ready"
    assert host["dispatch_target"] == "host_agent"
    assert host["exit_code"] == EXIT_AWAITING_HOST_AGENT

    headless = resolve_capability_route(
        "vision",
        routing_store=r_store,
        profile_store=p_store,
        secret_store=secrets,
        host_agent_available=False,
    )
    assert headless["status"] == "blocked"
    assert headless["reason"] == "host_agent_unavailable_in_headless_mode"
    assert headless["dispatch_target"] is None


def test_privacy_sensitive_and_strict_local_block_cloud_modes(tmp_path: Path) -> None:
    r_store = CapabilityRoutingStore(tmp_path)
    p_store = UniversalProfileStore(tmp_path)
    secrets = MemorySecrets()
    r_store.apply_host_preset("antigravity")

    for kwargs in ({"privacy_tier": "sensitive"}, {"strict_local": True}):
        res = resolve_capability_route(
            "text",
            routing_store=r_store,
            profile_store=p_store,
            secret_store=secrets,
            **kwargs,
        )
        assert res["status"] == "blocked"
        assert res["reason"] == "privacy_requires_local"

    r_store.apply_host_preset("strict_local")
    local_res = resolve_capability_route(
        "asr",
        routing_store=r_store,
        profile_store=p_store,
        secret_store=secrets,
        privacy_tier="sensitive",
        strict_local=True,
    )
    assert local_res["status"] == "ready"
    assert local_res["dispatch_target"] == "local"
    assert local_res["local_adapter_id"] == "vkp-asr"
    assert local_res["local_first_recommended"] is True


def test_online_missing_binding_or_key_reports_needs_configuration(tmp_path: Path) -> None:
    r_store = CapabilityRoutingStore(tmp_path)
    p_store = UniversalProfileStore(tmp_path)
    secrets = MemorySecrets()
    r_store.apply_host_preset("antigravity")

    unbound = resolve_capability_route(
        "asr",
        routing_store=r_store,
        profile_store=p_store,
        secret_store=secrets,
    )
    assert unbound["status"] == "needs_configuration"
    assert unbound["reason"] == "slot_provider_not_bound"
    assert unbound["recommended_providers"]

    r_store.bind_slot("asr", mode="online_api", provider_id="siliconflow")
    missing_key = resolve_capability_route(
        "asr",
        routing_store=r_store,
        profile_store=p_store,
        secret_store=secrets,
    )
    assert missing_key["status"] == "needs_configuration"
    assert missing_key["reason"] == "credential_missing"
    assert missing_key["auth_env"] == "SILICONFLOW_API_KEY"

    secrets.set("provider/siliconflow", "synthetic-sf-key")
    ready = resolve_capability_route(
        "asr",
        routing_store=r_store,
        profile_store=p_store,
        secret_store=secrets,
    )
    assert ready["status"] == "ready"
    assert ready["dispatch_target"] == "online_api"

    summary = routing_status_summary(routing_store=r_store, profile_store=p_store, secret_store=secrets)
    assert "asr" not in summary["missing_slots"]
    assert "tts" in summary["missing_slots"]
    assert "embedding" in summary["missing_slots"]


def test_sensitive_default_local_supports_explicit_allow_cloud_override(tmp_path: Path) -> None:
    r_store = CapabilityRoutingStore(tmp_path)
    p_store = UniversalProfileStore(tmp_path)
    secrets = MemorySecrets()
    r_store.apply_host_preset("antigravity")

    opt_in = resolve_capability_route(
        "text",
        routing_store=r_store,
        profile_store=p_store,
        secret_store=secrets,
        privacy_tier="sensitive",
        allow_cloud_override=True,
    )
    assert opt_in["status"] == "ready"
    assert opt_in["dispatch_target"] == "host_agent"
    assert opt_in["cloud_override_active"] is True

    strict_wins = resolve_capability_route(
        "text",
        routing_store=r_store,
        profile_store=p_store,
        secret_store=secrets,
        privacy_tier="sensitive",
        strict_local=True,
        allow_cloud_override=True,
    )
    assert strict_wins["status"] == "blocked"
    assert strict_wins["reason"] == "privacy_requires_local"
    assert strict_wins["cloud_override_active"] is False


def test_zero_daily_budget_is_preserved_in_generated_profile(tmp_path: Path) -> None:
    routing = CapabilityRoutingStore(tmp_path)
    secrets = MemorySecrets()
    secrets.set("provider/openai", "synthetic-key")
    routing.bind_slot("text", mode="online_api", provider_id="openai", daily_budget_usd=0)

    decision = resolve_capability_route("text", routing_store=routing, secret_store=secrets)

    assert decision["limits"]["daily_budget_usd"] == 0
    assert decision["profile"]["cost_limits"]["max_cost_usd"] == 0


@pytest.mark.parametrize(
    "privacy",
    [
        {"privacy_tier": "sensitive"},
        {"biometric_data": True},
        {"privacy_tier": "public", "data_type": "Biometric_Voice_Template"},
    ],
)
@pytest.mark.parametrize(
    ("capability", "options", "target", "reason"),
    [
        ("text", {"allow_cloud_override": False}, None, "privacy_requires_local"),
        ("text", {"strict_local": True, "override_mode": "online_api"}, None, "privacy_requires_local"),
        ("text", {"allow_cloud_override": False, "override_mode": "local"}, "local", None),
        ("text", {"override_mode": "local"}, "local", None),
        ("text", {}, "host_agent", None),
        ("text", {"authorized": False, "max_cost_usd": None}, "host_agent", None),
        ("text", {"host_agent_available": False}, "online_api", None),
        (
            "text",
            {"host_agent_available": False, "override_mode": "host_agent"},
            None,
            "host_agent_unavailable_in_headless_mode",
        ),
        ("text", {"override_mode": "online_api"}, "online_api", None),
        ("text", {"override_mode": "online_api", "authorized": False}, None, "authorization_required"),
        ("text", {"override_mode": "online_api", "max_cost_usd": None}, None, "invalid_cost_ceiling"),
        ("text", {"override_mode": "online_api", "max_cost_usd": 0}, None, "invalid_cost_ceiling"),
        ("text", {"override_mode": "online_api", "max_cost_usd": float("nan")}, None, "invalid_cost_ceiling"),
        ("asr", {}, "online_api", None),
        ("asr", {"override_mode": "host_agent"}, None, "host_agent_capability_unsupported"),
        ("asr", {"authorized": False}, None, "authorization_required"),
        ("asr", {"max_cost_usd": -1}, None, "invalid_cost_ceiling"),
        ("tts", {}, None, "slot_provider_not_bound"),
    ],
)
def test_sensitive_and_biometric_priority_matrix(
    tmp_path: Path, privacy: dict, capability: str, options: dict, target: str | None, reason: str | None
) -> None:
    r_store = CapabilityRoutingStore(tmp_path)
    p_store = UniversalProfileStore(tmp_path)
    secrets = MemorySecrets()
    service = UniversalOnboardingService(p_store, secrets)
    service.onboard_provider("openai", preset_id="openai-gpt-5-6-luna", api_key="synthetic-key")
    service.onboard_provider("siliconflow", preset_id="siliconflow-sensevoice-small", api_key="synthetic-sf")
    r_store.bind_slot("text", mode="online_api", provider_id="openai")
    r_store.bind_slot("asr", mode="online_api", provider_id="siliconflow")

    settings = {"allow_cloud_override": True, "authorized": True, "max_cost_usd": 0.25, **options}
    decision = resolve_capability_route(
        capability, routing_store=r_store, profile_store=p_store, secret_store=secrets, **privacy, **settings
    )
    assert decision["privacy_tier"] == "sensitive"
    assert decision["local_first_recommended"] is True
    assert "Prefer local" in decision["privacy_advisory"]
    assert decision["dispatch_target"] == target
    assert decision.get("reason") == reason
    assert decision["exit_code"] == (
        EXIT_AWAITING_HOST_AGENT if target == "host_agent" else (2 if target is None else 0)
    )
