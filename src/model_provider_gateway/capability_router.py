"""Host-agent-first unified 7-capability router.

Routes each of the 7 capabilities (`text`, `vision`, `asr`, `ocr`, `tts`,
`embedding`, `image_gen`) to exactly one explicit mode:
  - `host_agent`: delegate to the calling AI Agent via RC=11 handoff packet.
  - `online_api`: dispatch to a configured reviewed provider preset.
  - `local`: delegate to a registered local owner adapter.

No silent fallback across modes, providers, or privacy tiers is ever performed.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path
from typing import Any

import jsonschema

from .canonical import sha256_json, without_keys
from .onboarding import default_state_dir
from .secrets import SecretStore
from .universal_catalog import (
    UNIVERSAL_CAPABILITIES,
    UniversalProfileStore,
    find_universal_preset,
    presets_for_capability,
    provider_secret_name,
    universal_catalog_show,
    upgrade_legacy_profile,
)

CAPABILITY_ROUTING_SCHEMA = "model_provider_gateway.capability_routing.v1"
ROUTING_MODES = ("host_agent", "online_api", "local")
PRIVACY_TIERS = ("public", "synthetic", "sensitive")
EXIT_AWAITING_HOST_AGENT = 11

_DEFAULT_LOCAL_ADAPTERS: dict[str, str | None] = {
    "text": "local-llm",
    "vision": "local-vlm",
    "asr": "vkp-asr",
    "ocr": "vkp-ocr",
    "tts": "mvp-tts",
    "embedding": "sentence-transformers-local",
    "image_gen": None,
}

HOST_AGENT_PRESETS: dict[str, dict[str, Any]] = {
    "antigravity": {
        "preset_id": "antigravity",
        "label": "Antigravity（宿主直替 4 项，仅补 3 项缺口）",
        "description": "宿主原生承担 text / vision / ocr / image_gen；asr / tts / embedding 按需配 Key。",
        "slot_modes": {
            "text": "host_agent",
            "vision": "host_agent",
            "ocr": "host_agent",
            "image_gen": "host_agent",
            "asr": "online_api",
            "tts": "online_api",
            "embedding": "online_api",
        },
    },
    "codex": {
        "preset_id": "codex",
        "label": "Codex（宿主直替 4 项，仅补 3 项缺口）",
        "description": "宿主原生承担 text / vision / ocr / image_gen；asr / tts / embedding 按需配 Key。",
        "slot_modes": {
            "text": "host_agent",
            "vision": "host_agent",
            "ocr": "host_agent",
            "image_gen": "host_agent",
            "asr": "online_api",
            "tts": "online_api",
            "embedding": "online_api",
        },
    },
    "claude_code": {
        "preset_id": "claude_code",
        "label": "Claude Code（宿主直替 3 项，补 4 项缺口）",
        "description": "宿主原生承担 text / vision / ocr；image_gen / asr / tts / embedding 按需配 Key。",
        "slot_modes": {
            "text": "host_agent",
            "vision": "host_agent",
            "ocr": "host_agent",
            "image_gen": "online_api",
            "asr": "online_api",
            "tts": "online_api",
            "embedding": "online_api",
        },
    },
    "cursor": {
        "preset_id": "cursor",
        "label": "Cursor（宿主直替 3 项，补 4 项缺口）",
        "description": "宿主原生承担 text / vision / ocr；image_gen / asr / tts / embedding 按需配 Key。",
        "slot_modes": {
            "text": "host_agent",
            "vision": "host_agent",
            "ocr": "host_agent",
            "image_gen": "online_api",
            "asr": "online_api",
            "tts": "online_api",
            "embedding": "online_api",
        },
    },
    "headless_online": {
        "preset_id": "headless_online",
        "label": "无宿主 / 纯在线 API（全 7 项走在线 Key）",
        "description": "适用于定时任务、批处理 CLI 或独立 Web 服务；每项下拉选供应商填 Key。",
        "slot_modes": {cap: "online_api" for cap in UNIVERSAL_CAPABILITIES},
    },
    "strict_local": {
        "preset_id": "strict_local",
        "label": "完全本地（高敏 / 隐私隔离）",
        "description": "全 7 项锁定本地 Owner 适配器，零字节外传。",
        "slot_modes": {cap: "local" for cap in UNIVERSAL_CAPABILITIES},
    },
}


def _schema(name: str) -> dict[str, Any]:
    package = resources.files("model_provider_gateway.schemas")
    return json.loads(package.joinpath(name).read_text(encoding="utf-8"))


def routing_revision(document: dict[str, Any]) -> str:
    return sha256_json(without_keys(document, "routing_revision", "updated_at"))


def _empty_slot(mode: str, capability: str) -> dict[str, Any]:
    return {
        "mode": mode,
        "provider_id": None,
        "preset_id": None,
        "profile_id": None,
        "local_adapter_id": _DEFAULT_LOCAL_ADAPTERS.get(capability) if mode == "local" else None,
        "max_cost_usd_per_call": 1.0 if mode == "online_api" else None,
        "daily_budget_usd": 5.0 if mode == "online_api" else None,
    }


def build_default_routing(preset_name: str = "antigravity") -> dict[str, Any]:
    if preset_name not in HOST_AGENT_PRESETS:
        raise ValueError(f"unknown host_agent_preset: {preset_name}")
    preset = HOST_AGENT_PRESETS[preset_name]
    document: dict[str, Any] = {
        "schema": CAPABILITY_ROUTING_SCHEMA,
        "host_agent_preset": preset_name,
        "slots": {cap: _empty_slot(preset["slot_modes"][cap], cap) for cap in UNIVERSAL_CAPABILITIES},
        "updated_at": datetime.now(UTC).replace(microsecond=0).isoformat(),
    }
    document["routing_revision"] = routing_revision(document)
    validate_routing_document(document)
    return document


def validate_routing_document(document: dict[str, Any]) -> dict[str, Any]:
    jsonschema.validate(document, _schema("capability-routing.v1.schema.json"))
    expected = routing_revision(document)
    if document.get("routing_revision") != expected:
        raise ValueError("capability routing_revision mismatch")
    return document


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f"{path.stem}-", suffix=".json", dir=path.parent)
    os.close(fd)
    temp = Path(temp_name)
    try:
        temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


@dataclass
class CapabilityRoutingStore:
    state_dir: Path | None = None

    def __post_init__(self) -> None:
        self.state_dir = Path(self.state_dir or default_state_dir())
        self.path = self.state_dir / "capability-routing.json"

    def load(self) -> dict[str, Any]:
        if not self.path.exists():
            return build_default_routing("antigravity")
        document = json.loads(self.path.read_text(encoding="utf-8-sig"))
        return validate_routing_document(document)

    def save(self, document: dict[str, Any]) -> dict[str, Any]:
        doc = deepcopy(document)
        doc["updated_at"] = datetime.now(UTC).replace(microsecond=0).isoformat()
        doc["routing_revision"] = routing_revision(doc)
        validate_routing_document(doc)
        _atomic_write_json(self.path, doc)
        return doc

    def apply_host_preset(
        self,
        preset_name: str,
        *,
        preserve_online_bindings: bool = True,
    ) -> dict[str, Any]:
        if preset_name not in HOST_AGENT_PRESETS:
            raise ValueError(f"unknown host_agent_preset: {preset_name}")
        current = self.load()
        preset = HOST_AGENT_PRESETS[preset_name]
        new_slots: dict[str, dict[str, Any]] = {}
        for cap in UNIVERSAL_CAPABILITIES:
            target_mode = preset["slot_modes"][cap]
            prev = current["slots"][cap]
            if preserve_online_bindings and prev.get("provider_id"):
                slot = {
                    "mode": target_mode,
                    "provider_id": prev.get("provider_id"),
                    "preset_id": prev.get("preset_id"),
                    "profile_id": prev.get("profile_id"),
                    "local_adapter_id": (
                        prev.get("local_adapter_id") or _DEFAULT_LOCAL_ADAPTERS.get(cap)
                        if target_mode == "local"
                        else prev.get("local_adapter_id")
                    ),
                    "max_cost_usd_per_call": (
                        prev.get("max_cost_usd_per_call")
                        if prev.get("max_cost_usd_per_call") is not None
                        else (1.0 if target_mode == "online_api" else None)
                    ),
                    "daily_budget_usd": (
                        prev.get("daily_budget_usd")
                        if prev.get("daily_budget_usd") is not None
                        else (5.0 if target_mode == "online_api" else None)
                    ),
                }
            else:
                slot = _empty_slot(target_mode, cap)
            new_slots[cap] = slot
        return self.save(
            {
                "schema": CAPABILITY_ROUTING_SCHEMA,
                "host_agent_preset": preset_name,
                "slots": new_slots,
                "updated_at": current["updated_at"],
                "routing_revision": current["routing_revision"],
            }
        )

    def bind_slot(
        self,
        capability: str,
        *,
        mode: str,
        provider_id: str | None = None,
        preset_id: str | None = None,
        profile_id: str | None = None,
        local_adapter_id: str | None = None,
        max_cost_usd_per_call: float | None = None,
        daily_budget_usd: float | None = None,
    ) -> dict[str, Any]:
        if capability not in UNIVERSAL_CAPABILITIES:
            raise ValueError(f"unsupported capability: {capability}")
        if mode not in ROUTING_MODES:
            raise ValueError(f"unsupported routing mode: {mode}")
        if max_cost_usd_per_call is not None and max_cost_usd_per_call < 0:
            raise ValueError("max_cost_usd_per_call must be non-negative")
        if daily_budget_usd is not None and daily_budget_usd < 0:
            raise ValueError("daily_budget_usd must be non-negative")

        doc = self.load()
        prev = doc["slots"][capability]
        chosen_provider = provider_id
        chosen_preset = preset_id
        chosen_profile = profile_id

        if mode == "online_api":
            if chosen_preset and not chosen_provider:
                chosen_provider, _, preset = find_universal_preset(chosen_preset)
                if capability not in preset["capabilities"]:
                    raise ValueError(f"preset {chosen_preset} does not support capability {capability}")
            elif chosen_provider:
                provider = universal_catalog_show(chosen_provider)
                if chosen_preset:
                    preset_pid, _, preset = find_universal_preset(chosen_preset)
                    if preset_pid != chosen_provider:
                        raise ValueError("preset_id does not belong to provider_id")
                    if capability not in preset["capabilities"]:
                        raise ValueError(f"preset {chosen_preset} does not support capability {capability}")
                else:
                    matching = [m for m in provider["models"] if capability in m["capabilities"]]
                    if not matching:
                        raise ValueError(
                            f"provider {chosen_provider} has no reviewed preset for capability {capability}"
                        )
                    chosen_preset = matching[0]["preset_id"]
            else:
                # Allow switching slot to online_api without provider yet (reports needs_configuration).
                chosen_provider = prev.get("provider_id")
                chosen_preset = prev.get("preset_id")
                chosen_profile = prev.get("profile_id")
                if chosen_preset:
                    try:
                        _, _, existing_preset = find_universal_preset(chosen_preset)
                        if capability not in existing_preset["capabilities"]:
                            chosen_preset = None
                            chosen_provider = None
                            chosen_profile = None
                    except ValueError:
                        chosen_preset = None
                        chosen_provider = None
                        chosen_profile = None

            slot = {
                "mode": "online_api",
                "provider_id": chosen_provider,
                "preset_id": chosen_preset,
                "profile_id": chosen_profile,
                "local_adapter_id": prev.get("local_adapter_id"),
                "max_cost_usd_per_call": (
                    float(max_cost_usd_per_call)
                    if max_cost_usd_per_call is not None
                    else (prev.get("max_cost_usd_per_call") if prev.get("max_cost_usd_per_call") is not None else 1.0)
                ),
                "daily_budget_usd": (
                    float(daily_budget_usd)
                    if daily_budget_usd is not None
                    else (prev.get("daily_budget_usd") if prev.get("daily_budget_usd") is not None else 5.0)
                ),
            }
        elif mode == "host_agent":
            slot = {
                "mode": "host_agent",
                "provider_id": prev.get("provider_id"),
                "preset_id": prev.get("preset_id"),
                "profile_id": prev.get("profile_id"),
                "local_adapter_id": prev.get("local_adapter_id"),
                "max_cost_usd_per_call": prev.get("max_cost_usd_per_call"),
                "daily_budget_usd": prev.get("daily_budget_usd"),
            }
        else:
            slot = {
                "mode": "local",
                "provider_id": prev.get("provider_id"),
                "preset_id": prev.get("preset_id"),
                "profile_id": prev.get("profile_id"),
                "local_adapter_id": (
                    local_adapter_id or prev.get("local_adapter_id") or _DEFAULT_LOCAL_ADAPTERS.get(capability)
                ),
                "max_cost_usd_per_call": prev.get("max_cost_usd_per_call"),
                "daily_budget_usd": prev.get("daily_budget_usd"),
            }

        doc["slots"][capability] = slot
        return self.save(doc)


def _check_auth_ready(auth_ref: str, secret_store: SecretStore | None) -> bool:
    kind, sep, name = auth_ref.partition(":")
    if not sep or not name:
        return False
    if kind == "keyring" and secret_store is not None:
        try:
            return bool(secret_store.get(name))
        except (RuntimeError, ValueError):
            return False
    if kind == "env":
        return bool(os.environ.get(name, "").strip())
    if kind == "file":
        return Path(name).is_file()
    return False


def _default_secret_store() -> SecretStore | None:
    try:
        from .secrets import KeyringSecretStore

        return KeyringSecretStore()
    except Exception:
        return None


def _resolve_profile_for_slot(
    slot: dict[str, Any],
    capability: str,
    profile_store: UniversalProfileStore,
) -> dict[str, Any] | None:
    profile_id = slot.get("profile_id")
    if profile_id:
        found = profile_store.get_profile(profile_id)
        if found and capability in found["capabilities"]:
            return found
    provider_id = slot.get("provider_id")
    preset_id = slot.get("preset_id")
    if provider_id:
        found = profile_store.find_for_provider_capability(provider_id, capability, preset_id=preset_id)
        if found:
            return found
        # Fallback read-only view of legacy v1 profiles saved in the same state_dir.
        for legacy in profile_store.list_legacy_profiles_readonly():
            if legacy.get("provider_id") == provider_id and capability in legacy.get("capabilities", []):
                upgraded = upgrade_legacy_profile(legacy)
                if upgraded is not None:
                    return upgraded
    return None


def _check_slot_credential_ready(
    *,
    provider_id: str,
    profile: dict[str, Any] | None,
    secret_store: SecretStore | None,
) -> tuple[bool, str | None]:
    if profile is not None and _check_auth_ready(profile["auth_ref"], secret_store):
        return True, profile["auth_ref"]
    p_secret = provider_secret_name(provider_id)
    if secret_store is not None:
        try:
            if secret_store.get(p_secret):
                return True, f"keyring:{p_secret}"
        except (RuntimeError, ValueError):
            pass
    provider = universal_catalog_show(provider_id)
    auth_env = provider["auth_env"]
    if os.environ.get(auth_env, "").strip():
        return True, f"env:{auth_env}"
    return False, None


def resolve_capability_route(
    capability: str,
    *,
    state_dir: Path | None = None,
    routing_store: CapabilityRoutingStore | None = None,
    profile_store: UniversalProfileStore | None = None,
    secret_store: SecretStore | None = None,
    privacy_tier: str = "public",
    biometric_data: bool = False,
    data_type: str = "public_input",
    host_agent_available: bool = True,
    strict_local: bool = False,
    allow_cloud_override: bool = False,
    override_mode: str | None = None,
    authorized: bool = False,
    max_cost_usd: float | None = None,
) -> dict[str, Any]:
    if capability not in UNIVERSAL_CAPABILITIES:
        raise ValueError(f"unsupported capability: {capability}")
    if privacy_tier not in PRIVACY_TIERS:
        raise ValueError(f"unsupported privacy_tier: {privacy_tier}")
    if override_mode is not None and override_mode not in ROUTING_MODES:
        raise ValueError(f"unsupported override_mode: {override_mode}")

    resolved_dir = Path(state_dir) if state_dir is not None else None
    r_store = routing_store or CapabilityRoutingStore(resolved_dir)
    p_store = profile_store or UniversalProfileStore(r_store.state_dir)
    s_store = secret_store if secret_store is not None else _default_secret_store()

    routing = r_store.load()
    slot = routing["slots"][capability]
    preset_name = routing["host_agent_preset"]
    effective_mode = override_mode or slot["mode"]
    if biometric_data or "biometric" in data_type.casefold():
        privacy_tier = "sensitive"
    sensitive = privacy_tier == "sensitive"
    cloud_override_active = allow_cloud_override and sensitive and not strict_local
    host_supports_capability = host_agent_available and (
        slot["mode"] == "host_agent" or HOST_AGENT_PRESETS[preset_name]["slot_modes"][capability] == "host_agent"
    )
    if cloud_override_active and override_mode is None and slot["mode"] != "local":
        effective_mode = "host_agent" if host_supports_capability else "online_api"

    base = {
        "schema": CAPABILITY_ROUTING_SCHEMA,
        "capability": capability,
        "host_agent_preset": preset_name,
        "effective_mode": effective_mode,
        "privacy_tier": privacy_tier,
        "allow_cloud_override": bool(allow_cloud_override),
        "cloud_override_active": bool(cloud_override_active),
        "routing_revision": routing["routing_revision"],
        "automatic_fallback_allowed": False,
    }
    if sensitive:
        base["local_first_recommended"] = True
        base["privacy_advisory"] = "Prefer local processing for sensitive or biometric data."

    if strict_local or (sensitive and not allow_cloud_override):
        if effective_mode == "local":
            return {
                **base,
                "status": "ready",
                "dispatch_target": "local",
                "exit_code": 0,
                "local_adapter_id": slot.get("local_adapter_id") or _DEFAULT_LOCAL_ADAPTERS.get(capability),
            }
        detail = (
            "strict_local forces local execution and cannot route to host_agent or online_api cloud models."
            if strict_local
            else (
                "Sensitive requests default to local. Pass allow_cloud_override=True "
                "(and authorized=True with a cost ceiling for online_api) to opt in to cloud routing."
            )
        )
        return {
            **base,
            "status": "blocked",
            "reason": "privacy_requires_local",
            "dispatch_target": None,
            "exit_code": 2,
            "detail": detail,
        }

    if effective_mode == "host_agent":
        if not host_agent_available:
            return {
                **base,
                "status": "blocked",
                "reason": "host_agent_unavailable_in_headless_mode",
                "dispatch_target": None,
                "exit_code": 2,
                "detail": "This slot is bound to host_agent, which is unavailable in headless mode.",
            }
        if sensitive and not host_supports_capability:
            return {
                **base,
                "status": "blocked",
                "reason": "host_agent_capability_unsupported",
                "dispatch_target": None,
                "exit_code": 2,
            }
        return {
            **base,
            "status": "ready",
            "dispatch_target": "host_agent",
            "exit_code": EXIT_AWAITING_HOST_AGENT,
        }

    if effective_mode == "local":
        return {
            **base,
            "status": "ready",
            "dispatch_target": "local",
            "exit_code": 0,
            "local_adapter_id": slot.get("local_adapter_id") or _DEFAULT_LOCAL_ADAPTERS.get(capability),
        }

    # online_api path
    reason = None
    if sensitive and not authorized:
        reason = "authorization_required"
        detail = "Sensitive online routing requires authorized=True."
    elif max_cost_usd is not None and not math.isfinite(max_cost_usd):
        reason = "invalid_cost_ceiling"
        detail = "Online routing requires a finite max_cost_usd."
    elif sensitive and (max_cost_usd is None or max_cost_usd <= 0):
        reason = "invalid_cost_ceiling"
        detail = "Sensitive online routing requires an explicit, positive max_cost_usd."
    if reason is not None:
        return {
            **base,
            "status": "blocked",
            "reason": reason,
            "dispatch_target": None,
            "exit_code": 2,
            "detail": detail,
        }

    provider_id = slot.get("provider_id")
    if not provider_id:
        recommended = presets_for_capability(capability)[:6]
        return {
            **base,
            "status": "needs_configuration",
            "reason": "slot_provider_not_bound",
            "dispatch_target": None,
            "exit_code": 2,
            "recommended_providers": recommended,
        }

    provider = universal_catalog_show(provider_id)
    profile = _resolve_profile_for_slot(slot, capability, p_store)
    preset_id = slot.get("preset_id") or (profile["provenance"]["preset_id"] if profile else None)
    if not preset_id:
        matching = [m for m in provider["models"] if capability in m["capabilities"]]
        preset_id = matching[0]["preset_id"] if matching else None

    cred_ready, _auth_ref = _check_slot_credential_ready(
        provider_id=provider_id,
        profile=profile,
        secret_store=s_store,
    )
    if not cred_ready:
        return {
            **base,
            "status": "needs_configuration",
            "reason": "credential_missing",
            "dispatch_target": None,
            "exit_code": 2,
            "provider_id": provider_id,
            "preset_id": preset_id,
            "auth_env": provider["auth_env"],
            "setup_mode": provider["setup_mode"],
        }

    configured_budget = slot.get("daily_budget_usd")
    daily_budget = float(configured_budget) if configured_budget is not None else 5.0
    if profile is None and preset_id:
        from .universal_catalog import build_universal_profile

        effective_ref = _auth_ref or f"keyring:{provider_secret_name(provider_id)}"
        profile = build_universal_profile(
            preset_id,
            effective_ref,
            profile_id=preset_id,
            provider_fields={},
            max_cost_usd=daily_budget,
        )

    return {
        **base,
        "status": "ready",
        "dispatch_target": "online_api",
        "exit_code": 0,
        "provider_id": provider_id,
        "preset_id": preset_id,
        "profile": profile,
        "limits": {
            "max_cost_usd_per_call": (
                float(slot["max_cost_usd_per_call"]) if slot.get("max_cost_usd_per_call") is not None else 1.0
            ),
            "daily_budget_usd": daily_budget,
        },
    }


def routing_status_summary(
    *,
    state_dir: Path | None = None,
    routing_store: CapabilityRoutingStore | None = None,
    profile_store: UniversalProfileStore | None = None,
    secret_store: SecretStore | None = None,
) -> dict[str, Any]:
    r_store = routing_store or CapabilityRoutingStore(state_dir)
    p_store = profile_store or UniversalProfileStore(r_store.state_dir)
    s_store = secret_store if secret_store is not None else _default_secret_store()
    doc = r_store.load()
    slots_out: dict[str, dict[str, Any]] = {}
    missing_slots: list[str] = []

    for cap in UNIVERSAL_CAPABILITIES:
        slot = doc["slots"][cap]
        resolved = resolve_capability_route(
            cap,
            routing_store=r_store,
            profile_store=p_store,
            secret_store=s_store,
            privacy_tier="public",
            host_agent_available=True,
        )
        if resolved["status"] != "ready":
            missing_slots.append(cap)
        slots_out[cap] = {
            **slot,
            "status": resolved["status"],
            "reason": resolved.get("reason"),
            "dispatch_target": resolved.get("dispatch_target"),
            "model": resolved["profile"]["model"] if resolved.get("profile") else None,
            "credential_ready": resolved["status"] == "ready" if slot["mode"] == "online_api" else None,
        }

    return {
        "schema": CAPABILITY_ROUTING_SCHEMA,
        "host_agent_preset": doc["host_agent_preset"],
        "routing_revision": doc["routing_revision"],
        "updated_at": doc["updated_at"],
        "slots": slots_out,
        "missing_slots": missing_slots,
        "host_agent_presets": list(HOST_AGENT_PRESETS.values()),
    }


__all__ = [
    "CAPABILITY_ROUTING_SCHEMA",
    "EXIT_AWAITING_HOST_AGENT",
    "HOST_AGENT_PRESETS",
    "PRIVACY_TIERS",
    "ROUTING_MODES",
    "CapabilityRoutingStore",
    "build_default_routing",
    "resolve_capability_route",
    "routing_revision",
    "routing_status_summary",
    "validate_routing_document",
]
