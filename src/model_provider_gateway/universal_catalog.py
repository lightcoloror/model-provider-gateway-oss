"""Universal 7-capability provider catalog, v2 profiles, and provider-level key reuse.

Additive v2 layer built on top of `catalog.py`. Does NOT modify v1 catalog statuses,
`_SEMANTIC_BASELINE`, or any existing v1/v2 consumer compatibility contracts.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import jsonschema

from .audit import assert_secretless
from .canonical import sha256_json, without_keys
from .catalog import _PROVIDERS as _V1_PROVIDERS
from .onboarding import PROFILE_ID, ProfileStore, default_state_dir
from .secrets import SecretStore

UNIVERSAL_CATALOG_SCHEMA = "model_provider_gateway.universal_catalog.v2"
UNIVERSAL_PROFILE_SCHEMA = "model_provider_gateway.provider_profile.v2"
UNIVERSAL_PROFILE_STORE_SCHEMA = "model_provider_gateway.universal_profile_store.v2"
UNIVERSAL_CAPABILITIES = ("text", "vision", "asr", "ocr", "tts", "embedding", "image_gen")
UNIVERSAL_PROTOCOLS = (
    "responses",
    "chat_completions",
    "messages",
    "audio_transcriptions",
    "assemblyai_async",
    "audio_speech",
    "ocr",
    "embeddings",
    "image_generations",
    "gemini_image",
    "dashscope_asr",
    "dashscope_cosyvoice",
    "dashscope_image",
    "minimax_tts",
)
AUTH_REF_V2 = re.compile(r"^(env|keyring|dpapi|file):[A-Za-z0-9_.:/\\-]+$")
_DEFAULT_ENDPOINT_BY_PROTOCOL = {
    "responses": "/responses",
    "chat_completions": "/chat/completions",
    "messages": "/v1/messages",
    "audio_transcriptions": "/audio/transcriptions",
    "assemblyai_async": "/transcript",
    "audio_speech": "/audio/speech",
    "ocr": "/ocr",
    "embeddings": "/embeddings",
    "image_generations": "/images/generations",
    "gemini_image": "/models/{model}:generateContent",
    "dashscope_asr": "/chat/completions",
    "dashscope_cosyvoice": "/api-ws/v1/inference",
    "dashscope_image": "/api/v1/services/aigc/multimodal-generation/generation",
    "minimax_tts": "/t2a_v2",
}

_LEGACY_MULTIMODAL_ROUTES = {
    "dashscope-qwen3-asr-flash": ("audio_transcriptions", "/audio/transcriptions"),
    "dashscope-cosyvoice-v2": ("audio_speech", "/audio/speech"),
    "dashscope-qwen-image-2-0-pro": ("image_generations", "/images/generations"),
    "minimax-speech-02-hd": ("audio_speech", "/audio/speech"),
}


def _preset_base_url(base_url: str, protocol: str) -> str:
    if protocol in {"dashscope_cosyvoice", "dashscope_image"}:
        return base_url.removesuffix("/compatible-mode/v1")
    return base_url


def _preset(
    preset_id: str,
    model: str,
    capabilities: tuple[str, ...],
    *,
    protocol: str = "chat_completions",
    endpoint_path: str | None = None,
    provider_options: dict[str, Any] | None = None,
    evidence: str,
) -> dict[str, Any]:
    path = endpoint_path or _DEFAULT_ENDPOINT_BY_PROTOCOL[protocol].format(model=model)
    return {
        "preset_id": preset_id,
        "model": model,
        "capabilities": list(capabilities),
        "protocol": protocol,
        "endpoint_path": path,
        "provider_options": dict(provider_options or {}),
        "review_status": "reviewed",
        "evidence": evidence,
    }


def _schema(name: str) -> dict[str, Any]:
    package = resources.files("model_provider_gateway.schemas")
    return json.loads(package.joinpath(name).read_text(encoding="utf-8"))


# Build universal catalog from v1 definitions + multimodal presets + minimax + 3 minimal-fields clouds.
def _build_universal_providers() -> dict[str, dict[str, Any]]:
    providers: dict[str, dict[str, Any]] = {}
    for pid, v1 in _V1_PROVIDERS.items():
        entry = deepcopy(v1)
        models: list[dict[str, Any]] = []
        for m in entry.get("models", []):
            proto = str(m.get("protocol") or "chat_completions")
            ep = _DEFAULT_ENDPOINT_BY_PROTOCOL.get(proto, "/chat/completions").format(model=m["model"])
            # Upgrade Gemini 3.6 Flash in v2 catalog to also serve ocr via vision chat/completions.
            caps = list(m["capabilities"])
            if pid == "gemini" and m["preset_id"] == "gemini-3-6-flash" and "ocr" not in caps:
                caps.append("ocr")
            if pid == "siliconflow" and m["preset_id"] == "siliconflow-glm-4-5v" and "ocr" not in caps:
                caps.append("ocr")
            models.append(
                {
                    **deepcopy(m),
                    "capabilities": caps,
                    "endpoint_path": ep,
                }
            )
        entry["models"] = models
        providers[pid] = entry

    # Extra multimodal presets for existing key-only providers (preserving all v1 preset IDs).
    extra_models: dict[str, list[dict[str, Any]]] = {
        "openai": [
            _preset(
                "openai-gpt-4o-transcribe",
                "gpt-4o-transcribe",
                ("asr",),
                protocol="audio_transcriptions",
                endpoint_path="/audio/transcriptions",
                evidence="OpenAI audio transcriptions API reviewed for v2 universal catalog",
            ),
            _preset(
                "openai-gpt-4o-mini-tts",
                "gpt-4o-mini-tts",
                ("tts",),
                protocol="audio_speech",
                endpoint_path="/audio/speech",
                provider_options={"voice": "alloy", "response_format": "wav"},
                evidence="OpenAI audio speech API reviewed for v2 universal catalog",
            ),
            _preset(
                "openai-text-embedding-3-small",
                "text-embedding-3-small",
                ("embedding",),
                protocol="embeddings",
                endpoint_path="/embeddings",
                evidence="OpenAI embeddings API reviewed for v2 universal catalog",
            ),
            _preset(
                "openai-gpt-image-1",
                "gpt-image-1",
                ("image_gen",),
                protocol="image_generations",
                endpoint_path="/images/generations",
                evidence="OpenAI image generations API reviewed for v2 universal catalog",
            ),
        ],
        "gemini": [
            _preset(
                "gemini-embedding-001",
                "gemini-embedding-001",
                ("embedding",),
                protocol="embeddings",
                endpoint_path="/embeddings",
                evidence="Google Gemini embeddings API reviewed for v2 universal catalog",
            ),
            _preset(
                "gemini-nano-banana-3",
                "gemini-nano-banana-3",
                ("image_gen",),
                protocol="gemini_image",
                endpoint_path="/models/gemini-nano-banana-3:generateContent",
                evidence="SMCS cover-image-providers.v1 nano_banana_3 preset",
            ),
        ],
        "dashscope": [
            _preset(
                "dashscope-qwen-vl-ocr-latest",
                "qwen-vl-ocr-latest",
                ("ocr",),
                protocol="chat_completions",
                endpoint_path="/chat/completions",
                evidence="Alibaba Bailian DashScope compatible-mode OCR preset",
            ),
            _preset(
                "dashscope-qwen3-asr-flash",
                "qwen3-asr-flash",
                ("asr",),
                protocol="dashscope_asr",
                evidence="Alibaba Bailian DashScope short-chunk ASR preset (key-only)",
            ),
            _preset(
                "dashscope-cosyvoice-v2",
                "cosyvoice-v2",
                ("tts",),
                protocol="dashscope_cosyvoice",
                provider_options={"voice": "longxiaochun_v2", "response_format": "wav"},
                evidence="Alibaba Bailian DashScope CosyVoice TTS preset",
            ),
            _preset(
                "dashscope-text-embedding-v4",
                "text-embedding-v4",
                ("embedding",),
                protocol="embeddings",
                endpoint_path="/embeddings",
                evidence="Alibaba Bailian DashScope compatible-mode embeddings preset",
            ),
            _preset(
                "dashscope-qwen-image-2-0-pro",
                "qwen-image-2.0-pro",
                ("image_gen",),
                protocol="dashscope_image",
                evidence="SMCS cover-image-providers.v1 dashscope_qwen_image preset",
            ),
            _preset(
                "dashscope-qwen-image-2-1-turbo",
                "qwen-image-2.1-turbo",
                ("image_gen",),
                protocol="dashscope_image",
                evidence="Alibaba Model Studio Qwen-Image synchronous DashScope API reference",
            ),
        ],
        "siliconflow": [
            _preset(
                "siliconflow-sensevoice-small",
                "FunAudioLLM/SenseVoiceSmall",
                ("asr",),
                protocol="audio_transcriptions",
                endpoint_path="/audio/transcriptions",
                evidence="SiliconFlow OpenAI-compatible audio transcriptions preset",
            ),
            _preset(
                "siliconflow-cosyvoice2-0-5b",
                "FunAudioLLM/CosyVoice2-0.5B",
                ("tts",),
                protocol="audio_speech",
                endpoint_path="/audio/speech",
                provider_options={"voice": "alex", "response_format": "wav"},
                evidence="SiliconFlow OpenAI-compatible speech preset",
            ),
            _preset(
                "siliconflow-bge-m3",
                "BAAI/bge-m3",
                ("embedding",),
                protocol="embeddings",
                endpoint_path="/embeddings",
                evidence="SiliconFlow OpenAI-compatible embeddings preset",
            ),
            _preset(
                "siliconflow-kolors",
                "Kwai-Kolors/Kolors",
                ("image_gen",),
                protocol="image_generations",
                endpoint_path="/images/generations",
                evidence="SiliconFlow OpenAI-compatible image generations preset",
            ),
        ],
        "ark": [
            _preset(
                "ark-doubao-1-5-vision-pro",
                "doubao-1-5-vision-pro-32k-250115",
                ("vision", "ocr"),
                protocol="chat_completions",
                endpoint_path="/chat/completions",
                evidence="Volcengine Ark compatible-mode vision preset",
            ),
            _preset(
                "ark-doubao-embedding-text",
                "doubao-embedding-text-240715",
                ("embedding",),
                protocol="embeddings",
                endpoint_path="/embeddings",
                evidence="Volcengine Ark compatible-mode embeddings preset",
            ),
            _preset(
                "ark-doubao-seedream-3-0",
                "doubao-seedream-3-0-t2i-250415",
                ("image_gen",),
                protocol="image_generations",
                endpoint_path="/images/generations",
                evidence="Volcengine Ark Seedream image generation preset",
            ),
        ],
        "mistral": [
            _preset(
                "mistral-embed",
                "mistral-embed",
                ("embedding",),
                protocol="embeddings",
                endpoint_path="/embeddings",
                evidence="Mistral embeddings API preset",
            ),
        ],
        "zhipu": [
            _preset(
                "zhipu-glm-4-5v",
                "glm-4.5v",
                ("vision", "ocr"),
                protocol="chat_completions",
                endpoint_path="/chat/completions",
                evidence="Zhipu BigModel vision preset",
            ),
            _preset(
                "zhipu-embedding-3",
                "embedding-3",
                ("embedding",),
                protocol="embeddings",
                endpoint_path="/embeddings",
                evidence="Zhipu BigModel embeddings preset",
            ),
            _preset(
                "zhipu-cogview-4",
                "cogview-4",
                ("image_gen",),
                protocol="image_generations",
                endpoint_path="/images/generations",
                evidence="Zhipu BigModel CogView image generation preset",
            ),
        ],
    }
    for pid, added in extra_models.items():
        existing_ids = {m["preset_id"] for m in providers[pid]["models"]}
        for item in added:
            if item["preset_id"] not in existing_ids:
                providers[pid]["models"].append(item)
                existing_ids.add(item["preset_id"])

    # Add MiniMax (key-only China official provider for text + TTS).
    providers["minimax"] = {
        "label": "MiniMax 官方 API",
        "litellm_provider": "openai",
        "base_url": "https://api.minimaxi.com/v1",
        "destination": "api.minimaxi.com",
        "auth_env": "MINIMAX_API_KEY",
        "protocols": ["chat_completions", "minimax_tts"],
        "models": [
            _preset(
                "minimax-m1",
                "MiniMax-M1",
                ("text",),
                protocol="chat_completions",
                endpoint_path="/chat/completions",
                evidence="MiniMax OpenAI-compatible text API preset",
            ),
            _preset(
                "minimax-speech-02-hd",
                "speech-02-hd",
                ("tts",),
                protocol="minimax_tts",
                provider_options={"voice": "male-qn-qingse", "response_format": "wav"},
                evidence="MiniMax speech TTS API preset",
            ),
        ],
        "group_id": "china_official",
        "group_label": "国内官方",
        "search_terms": ["MiniMax", "海螺", "语音合成", "TTS"],
        "setup_mode": "api_key_only",
        "onboarding_status": "ready",
        "required_fields": [],
        "optional_fields": [],
        "advanced_fields_locked": True,
        "evidence_sources": [
            {"project": "LiteLLM", "version": "1.81.7", "role": "provider_protocol_adapter"},
            {"project": "Cherry Studio provider-registry", "role": "provider_endpoint_reference"},
        ],
    }

    # Add AssemblyAI (key-only international official provider for ASR).
    providers["assemblyai"] = {
        "label": "AssemblyAI 官方 API",
        "litellm_provider": "assemblyai",
        "base_url": "https://api.assemblyai.com/v2",
        "destination": "api.assemblyai.com",
        "auth_env": "ASSEMBLYAI_API_KEY",
        "protocols": ["assemblyai_async"],
        "models": [
            _preset(
                "assemblyai-universal-2",
                "universal-2",
                ("asr",),
                protocol="assemblyai_async",
                endpoint_path="/transcript",
                evidence="AssemblyAI Universal-2 ASR single-key preset",
            ),
        ],
        "group_id": "international_official",
        "group_label": "国际官方",
        "search_terms": ["AssemblyAI", "Universal-2", "语音转写", "ASR"],
        "setup_mode": "api_key_only",
        "onboarding_status": "ready",
        "required_fields": [],
        "optional_fields": [],
        "advanced_fields_locked": True,
        "evidence_sources": [
            {"project": "LiteLLM", "version": "1.81.7", "role": "provider_protocol_adapter"},
        ],
    }

    # Upgrade the 3 minimal-fields cloud platforms to executable in v2 with strict field validation.
    providers["azure-openai"].update(
        {
            "setup_mode": "minimal_fields",
            "onboarding_status": "ready",
            "protocols": [
                "chat_completions",
                "audio_transcriptions",
                "audio_speech",
                "embeddings",
                "image_generations",
            ],
            "required_fields": [
                {
                    "field_id": "resource_name",
                    "label": "Azure Resource Name",
                    "input_type": "text",
                    "placeholder": "my-openai-resource",
                    "pattern": r"^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$",
                    "help": "只填资源名，自动生成 https://<resource>.openai.azure.com/openai/deployments/<deployment>",
                },
                {
                    "field_id": "deployment_name",
                    "label": "Deployment Name",
                    "input_type": "text",
                    "placeholder": "gpt-4o",
                    "pattern": r"^[A-Za-z0-9._-]{1,64}$",
                    "help": "Azure OpenAI 控制台中的部署名称。",
                },
            ],
            "optional_fields": [
                {
                    "field_id": "api_version",
                    "label": "API Version（可选）",
                    "input_type": "text",
                    "default": "2024-10-21",
                    "placeholder": "2024-10-21",
                    "pattern": r"^\d{4}-\d{2}-\d{2}(-preview)?$",
                    "help": "留空默认使用 2024-10-21。",
                }
            ],
            "models": [
                _preset(
                    "azure-openai-chat",
                    "azure-deployment",
                    ("text", "vision"),
                    protocol="chat_completions",
                    endpoint_path="/chat/completions",
                    evidence="Azure OpenAI deployment endpoint contract",
                ),
                _preset(
                    "azure-openai-asr",
                    "azure-deployment",
                    ("asr",),
                    protocol="audio_transcriptions",
                    endpoint_path="/audio/transcriptions",
                    evidence="Azure OpenAI audio transcriptions contract",
                ),
                _preset(
                    "azure-openai-tts",
                    "azure-deployment",
                    ("tts",),
                    protocol="audio_speech",
                    endpoint_path="/audio/speech",
                    evidence="Azure OpenAI audio speech contract",
                ),
                _preset(
                    "azure-openai-embedding",
                    "azure-deployment",
                    ("embedding",),
                    protocol="embeddings",
                    endpoint_path="/embeddings",
                    evidence="Azure OpenAI embeddings contract",
                ),
                _preset(
                    "azure-openai-image",
                    "azure-deployment",
                    ("image_gen",),
                    protocol="image_generations",
                    endpoint_path="/images/generations",
                    evidence="Azure OpenAI image generations contract",
                ),
            ],
            "note": "仅需填 Resource Name、Deployment Name 与 API Key；api_version 留空默认 2024-10-21。",
        }
    )

    providers["vertex-ai"].update(
        {
            "setup_mode": "minimal_fields",
            "onboarding_status": "ready",
            "protocols": ["chat_completions", "embeddings"],
            "required_fields": [
                {
                    "field_id": "project_id",
                    "label": "GCP Project ID",
                    "input_type": "text",
                    "placeholder": "my-gcp-project",
                    "pattern": r"^[a-z][a-z0-9-]{4,30}$",
                    "help": "只填 GCP 项目 ID，自动构造 Vertex OpenAPI 端点。",
                },
            ],
            "optional_fields": [
                {
                    "field_id": "location",
                    "label": "Location（可选）",
                    "input_type": "text",
                    "default": "us-central1",
                    "placeholder": "us-central1",
                    "pattern": r"^[a-z]+-[a-z0-9]+$",
                    "help": "留空默认 us-central1。",
                }
            ],
            "models": [
                _preset(
                    "vertex-gemini-2-5-flash",
                    "google/gemini-2.5-flash",
                    ("text", "vision", "ocr"),
                    protocol="chat_completions",
                    endpoint_path="/chat/completions",
                    evidence="Google Vertex AI OpenAI-compatible endpoint contract",
                ),
                _preset(
                    "vertex-text-embedding-005",
                    "text-embedding-005",
                    ("embedding",),
                    protocol="embeddings",
                    endpoint_path="/embeddings",
                    evidence="Google Vertex AI embeddings contract",
                ),
            ],
            "note": "仅需填 GCP Project ID 与凭据（API Key 或 ADC env:/file: 引用）；Location 留空默认 us-central1。",
        }
    )

    providers["aws-bedrock"].update(
        {
            "setup_mode": "minimal_fields",
            "onboarding_status": "ready",
            "protocols": ["chat_completions", "embeddings"],
            "required_fields": [
                {
                    "field_id": "region",
                    "label": "AWS Region",
                    "input_type": "text",
                    "default": "us-east-1",
                    "placeholder": "us-east-1",
                    "pattern": r"^[a-z]{2}-[a-z]+-\d$",
                    "help": "留空默认 us-east-1。",
                },
                {
                    "field_id": "model_id",
                    "label": "Bedrock Model ID",
                    "input_type": "text",
                    "default": "anthropic.claude-3-7-sonnet-20250219-v1:0",
                    "placeholder": "anthropic.claude-3-7-sonnet-20250219-v1:0",
                    "pattern": r"^[A-Za-z0-9._:-]{3,128}$",
                    "help": "留空默认 anthropic.claude-3-7-sonnet-20250219-v1:0。",
                },
            ],
            "optional_fields": [],
            "models": [
                _preset(
                    "bedrock-claude-sonnet",
                    "anthropic.claude-3-7-sonnet-20250219-v1:0",
                    ("text", "vision"),
                    protocol="chat_completions",
                    endpoint_path="/chat/completions",
                    evidence="AWS Bedrock runtime endpoint contract",
                ),
                _preset(
                    "bedrock-titan-embed",
                    "amazon.titan-embed-text-v2:0",
                    ("embedding",),
                    protocol="embeddings",
                    endpoint_path="/embeddings",
                    evidence="AWS Bedrock Titan embeddings contract",
                ),
            ],
            "note": "仅需填最小区域与模型 ID（含安全默认值）及凭据引用，禁止任意 URL。",
        }
    )

    # Recompute 7-capability status and ensure protocols list covers all preset protocols.
    for _pid, entry in providers.items():
        reviewed = {cap for m in entry["models"] for cap in m["capabilities"]}
        entry["capability_status"] = {
            cap: ("reviewed" if cap in reviewed else "blocked") for cap in UNIVERSAL_CAPABILITIES
        }
        entry["protocols"] = list(
            dict.fromkeys([*entry.get("protocols", []), *(m["protocol"] for m in entry["models"])])
        )
        entry.setdefault("required_fields", [])
        entry.setdefault("optional_fields", [])
        entry.setdefault("advanced_fields_locked", True)
        entry.setdefault("setup_mode", "api_key_only")
        entry.setdefault("onboarding_status", "ready")

    return providers


_UNIVERSAL_PROVIDERS = _build_universal_providers()


def universal_provider_ids() -> tuple[str, ...]:
    return tuple(sorted(_UNIVERSAL_PROVIDERS))


def universal_catalog_list() -> list[dict[str, Any]]:
    rows = []
    for provider_id, row in sorted(_UNIVERSAL_PROVIDERS.items()):
        rows.append(
            {
                "provider_id": provider_id,
                "label": row["label"],
                "destination": row["destination"],
                "preset_count": len(row["models"]),
                "status": "reviewed" if row["onboarding_status"] == "ready" else "blocked",
                "group_id": row["group_id"],
                "group_label": row["group_label"],
                "setup_mode": row["setup_mode"],
                "onboarding_status": row["onboarding_status"],
                "capabilities": [cap for cap, st in row["capability_status"].items() if st == "reviewed"],
            }
        )
    return rows


def universal_catalog_show(provider_id: str) -> dict[str, Any]:
    try:
        row = deepcopy(_UNIVERSAL_PROVIDERS[provider_id])
    except KeyError as exc:
        raise ValueError(f"unknown provider_id: {provider_id}") from exc
    return {"schema": UNIVERSAL_CATALOG_SCHEMA, "provider_id": provider_id, **row}


def find_universal_preset(preset_id: str) -> tuple[str, dict[str, Any], dict[str, Any]]:
    for provider_id, provider in _UNIVERSAL_PROVIDERS.items():
        for model in provider["models"]:
            if model["preset_id"] == preset_id:
                return provider_id, deepcopy(provider), deepcopy(model)
    raise ValueError(f"unknown or unreviewed universal preset: {preset_id}")


def presets_for_capability(capability: str) -> list[dict[str, Any]]:
    if capability not in UNIVERSAL_CAPABILITIES:
        raise ValueError(f"unsupported capability: {capability}")
    results: list[dict[str, Any]] = []
    for provider_id, provider in sorted(_UNIVERSAL_PROVIDERS.items()):
        for model in provider["models"]:
            if capability in model["capabilities"]:
                results.append(
                    {
                        "provider_id": provider_id,
                        "provider_label": provider["label"],
                        "setup_mode": provider["setup_mode"],
                        "auth_env": provider["auth_env"],
                        "preset_id": model["preset_id"],
                        "model": model["model"],
                        "protocol": model["protocol"],
                        "endpoint_path": model["endpoint_path"],
                        "capabilities": list(model["capabilities"]),
                    }
                )
    return results


def universal_onboarding_catalog(*, secret_store: SecretStore | None = None) -> dict[str, Any]:
    providers = []
    for summary in universal_catalog_list():
        provider = universal_catalog_show(summary["provider_id"])
        models = [
            {
                "preset_id": model["preset_id"],
                "model": model["model"],
                "capabilities": model["capabilities"],
                "protocol": model["protocol"],
                "endpoint_path": model["endpoint_path"],
                "recommended": index == 0,
                "review_status": model["review_status"],
            }
            for index, model in enumerate(provider["models"])
        ]
        credential_ready = False
        if secret_store is not None:
            try:
                credential_ready = bool(secret_store.get(provider_secret_name(summary["provider_id"])))
            except (RuntimeError, ValueError):
                credential_ready = False
        if not credential_ready:
            credential_ready = bool(os.environ.get(provider["auth_env"], "").strip())
        providers.append(
            {
                "provider_id": summary["provider_id"],
                "label": provider["label"],
                "base_url": provider["base_url"],
                "destination": provider["destination"],
                "auth_env": provider["auth_env"],
                "protocols": provider["protocols"],
                "models": models,
                "recommended_preset_id": models[0]["preset_id"] if models else None,
                "setup_mode": provider["setup_mode"],
                "onboarding_status": provider["onboarding_status"],
                "required_fields": provider["required_fields"],
                "optional_fields": provider["optional_fields"],
                "advanced_fields_locked": provider["advanced_fields_locked"],
                "group_id": provider["group_id"],
                "group_label": provider["group_label"],
                "search_terms": provider["search_terms"],
                "capability_status": provider["capability_status"],
                "credential_ready": credential_ready,
                "evidence_sources": provider["evidence_sources"],
                "note": provider.get("note", ""),
            }
        )
    return {
        "schema": UNIVERSAL_CATALOG_SCHEMA,
        "api_schema": "model_provider_gateway.http.v2",
        "capabilities": list(UNIVERSAL_CAPABILITIES),
        "providers": providers,
        "safety": {
            "secret_storage": "system_keyring",
            "profile_contains_secret": False,
            "saving_authorizes_provider_call": False,
            "arbitrary_base_url_allowed": False,
            "silent_fallback_allowed": False,
        },
    }


def provider_secret_name(provider_id: str) -> str:
    if provider_id not in _UNIVERSAL_PROVIDERS:
        raise ValueError(f"unknown provider_id: {provider_id}")
    return f"provider/{provider_id}"


def normalize_provider_field(row: dict[str, Any], raw: Any, *, required: bool) -> str | None:
    fid = row["field_id"]
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        if isinstance(raw, str) and "default" in row:
            return str(row["default"]).strip()
        if required:
            raise ValueError(f"provider fields are required: {fid}")
        return None
    value = str(raw).strip()
    if fid in {"workspace_host", "resource_name", "project_id", "location", "region", "api_version"}:
        value = value.lower()
    pattern = row.get("pattern")
    if pattern and not re.fullmatch(pattern, value):
        raise ValueError(f"invalid value for provider field: {fid}")
    return value


def resolve_universal_provider_fields(provider_id: str, fields: dict[str, Any] | None = None) -> dict[str, Any]:
    """Validate strictly reviewed minimal fields and derive HTTPS base_url & destination."""
    provider = universal_catalog_show(provider_id)
    if fields is not None and not isinstance(fields, dict):
        raise ValueError("provider_fields must be an object")
    supplied = dict(fields or {})
    all_specs = list(provider["required_fields"]) + list(provider["optional_fields"])
    permitted = {row["field_id"]: row for row in all_specs}
    unknown = sorted(set(supplied) - set(permitted))
    if unknown:
        raise ValueError(f"provider fields are not reviewed: {', '.join(unknown)}")
    if provider["onboarding_status"] != "ready":
        raise ValueError(f"provider onboarding is not executable: {provider['onboarding_status']}")

    normalized: dict[str, str] = {}
    for row in all_specs:
        fid = row["field_id"]
        if fid not in supplied and "default" in row:
            normalized[fid] = str(row["default"]).strip()
            continue
        value = normalize_provider_field(row, supplied.get(fid), required=row in provider["required_fields"])
        if value is not None:
            normalized[fid] = value

    base_url = provider["base_url"]
    destination = provider["destination"]

    if provider_id == "dashscope":
        overlay = provider.get("local_overlay")
        if overlay and overlay["field_id"] in normalized:
            host = normalized[overlay["field_id"]]
            if not re.fullmatch(overlay["allowed_pattern"], host):
                raise ValueError("workspace_host is outside the reviewed Alibaba Cloud MaaS hostname scope")
            base_url = f"https://{host}{overlay['base_url_suffix']}"
            destination = host
    elif provider_id == "azure-openai":
        resource_name = normalized["resource_name"]
        deployment_name = normalized["deployment_name"]
        base_url = f"https://{resource_name}.openai.azure.com/openai/deployments/{deployment_name}"
        destination = f"{resource_name}.openai.azure.com"
    elif provider_id == "vertex-ai":
        project_id = normalized["project_id"]
        location = normalized.get("location", "us-central1")
        base_url = (
            f"https://{location}-aiplatform.googleapis.com/v1/projects/{project_id}"
            f"/locations/{location}/endpoints/openapi"
        )
        destination = f"{location}-aiplatform.googleapis.com"
    elif provider_id == "aws-bedrock":
        region = normalized.get("region", "us-east-1")
        base_url = f"https://bedrock-runtime.{region}.amazonaws.com"
        destination = f"bedrock-runtime.{region}.amazonaws.com"

    parsed = urlparse(base_url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("resolved base_url must be a credential-free HTTPS URL")
    return {"provider_fields": normalized, "base_url": base_url, "destination": destination}


def _universal_revision_payload(profile: dict[str, Any]) -> dict[str, Any]:
    return without_keys(profile, "route_revision", "last_verified")


def universal_profile_revision(profile: dict[str, Any]) -> str:
    return sha256_json(_universal_revision_payload(profile))


def build_universal_profile(
    preset_id: str,
    auth_ref: str,
    *,
    profile_id: str | None = None,
    capabilities: list[str] | None = None,
    provider_fields: dict[str, Any] | None = None,
    timeout_seconds: int = 120,
    max_attempts: int = 1,
    max_calls: int = 100,
    max_cost_usd: float = 10.0,
    last_verified: str | None = None,
) -> dict[str, Any]:
    provider_id, provider, preset = find_universal_preset(preset_id)
    resolved = resolve_universal_provider_fields(provider_id, provider_fields)
    chosen_model = preset["model"]
    if provider_id == "aws-bedrock" and resolved["provider_fields"].get("model_id"):
        chosen_model = resolved["provider_fields"]["model_id"]
    elif provider_id == "azure-openai" and resolved["provider_fields"].get("deployment_name"):
        chosen_model = resolved["provider_fields"]["deployment_name"]
    chosen_capabilities = list(capabilities or preset["capabilities"])
    provider_options = deepcopy(preset["provider_options"])
    if provider_id == "azure-openai" and resolved["provider_fields"].get("api_version"):
        provider_options["api_version"] = resolved["provider_fields"]["api_version"]

    result: dict[str, Any] = {
        "schema": UNIVERSAL_PROFILE_SCHEMA,
        "profile_id": profile_id or preset_id,
        "provider_id": provider_id,
        "setup_mode": provider["setup_mode"],
        "protocol": preset["protocol"],
        "base_url": _preset_base_url(resolved["base_url"], preset["protocol"]),
        "endpoint_path": preset["endpoint_path"],
        "auth_ref": auth_ref,
        "model": chosen_model,
        "deployment": resolved["provider_fields"].get("deployment_name") if provider_id == "azure-openai" else None,
        "capabilities": chosen_capabilities,
        "allowed_destinations": [resolved["destination"]],
        "provider_fields": resolved["provider_fields"],
        "timeout_seconds": timeout_seconds,
        "retry_policy": {
            "max_attempts": max_attempts,
            "backoff_seconds": 0.0,
            "retry_statuses": [429, 500, 502, 503, 504] if max_attempts > 1 else [],
        },
        "cost_limits": {"max_calls": max_calls, "max_cost_usd": max_cost_usd},
        "fallback_pool": [],
        "provider_options": provider_options,
        "provenance": {
            "preset_id": preset_id,
            "preset_evidence": preset["evidence"],
            "catalog_schema": UNIVERSAL_CATALOG_SCHEMA,
        },
        "last_verified": last_verified or datetime.now(UTC).isoformat(),
        "advanced": False,
    }
    result["route_revision"] = universal_profile_revision(result)
    validate_universal_profile(result)
    return result


def validate_universal_profile(profile: dict[str, Any], *, allow_advanced: bool = False) -> dict[str, Any]:
    jsonschema.validate(profile, _schema("provider-profile.v2.schema.json"))
    if profile.get("advanced") and not allow_advanced:
        raise ValueError("advanced provider profiles are disabled")
    auth_ref = str(profile["auth_ref"])
    if not AUTH_REF_V2.fullmatch(auth_ref):
        raise ValueError("auth_ref must use env:, keyring:, dpapi:, or file: without a secret value")
    parsed = urlparse(str(profile["base_url"]))
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("base_url must be a credential-free HTTPS URL")
    preset_id = str(profile["provenance"]["preset_id"])
    provider_id, provider, preset = find_universal_preset(preset_id)
    resolved = resolve_universal_provider_fields(provider_id, profile.get("provider_fields"))
    expected_model = preset["model"]
    if provider_id == "aws-bedrock" and resolved["provider_fields"].get("model_id"):
        expected_model = resolved["provider_fields"]["model_id"]
    elif provider_id == "azure-openai" and resolved["provider_fields"].get("deployment_name"):
        expected_model = resolved["provider_fields"]["deployment_name"]
    expected = {
        "provider_id": provider_id,
        "setup_mode": provider["setup_mode"],
        "base_url": _preset_base_url(resolved["base_url"], preset["protocol"]),
        "endpoint_path": preset["endpoint_path"],
        "protocol": preset["protocol"],
        "model": expected_model,
    }
    for key, value in expected.items():
        if profile.get(key) != value:
            raise ValueError(f"universal profile {key} drifted from reviewed preset")
    caps = set(profile["capabilities"])
    if not caps or not caps <= set(UNIVERSAL_CAPABILITIES):
        raise ValueError("universal profile capabilities are empty or unsupported")
    if not caps <= set(preset["capabilities"]):
        raise ValueError("universal preset does not support requested capabilities")
    if profile["allowed_destinations"] != [resolved["destination"]]:
        raise ValueError("allowed_destinations must exactly match the reviewed preset")
    if profile["route_revision"] != universal_profile_revision(profile):
        raise ValueError("route_revision does not match universal profile content")
    assert_secretless(profile)
    return profile


def redact_universal_profile(profile: dict[str, Any], *, credential_ready: bool = True) -> dict[str, Any]:
    validate_universal_profile(profile)
    return {
        "profile_id": profile["profile_id"],
        "provider_id": profile["provider_id"],
        "preset_id": profile["provenance"]["preset_id"],
        "setup_mode": profile["setup_mode"],
        "protocol": profile["protocol"],
        "endpoint_path": profile["endpoint_path"],
        "model": profile["model"],
        "capabilities": list(profile["capabilities"]),
        "base_url": profile["base_url"],
        "auth_ready": bool(credential_ready),
        "auth_storage": profile["auth_ref"].partition(":")[0],
        "route_revision": profile["route_revision"],
        "last_verified": profile["last_verified"],
        "provider_fields": dict(profile.get("provider_fields") or {}),
    }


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


def _upgrade_multimodal_profile(profile: dict[str, Any]) -> dict[str, Any]:
    preset_id = (profile.get("provenance") or {}).get("preset_id")
    legacy_route = _LEGACY_MULTIMODAL_ROUTES.get(preset_id)
    if legacy_route == (profile.get("protocol"), profile.get("endpoint_path")):
        jsonschema.validate(profile, _schema("provider-profile.v2.schema.json"))
        assert_secretless(profile)
        provider_id, _, preset = find_universal_preset(preset_id)
        resolved = resolve_universal_provider_fields(provider_id, profile["provider_fields"])
        if profile["base_url"] != resolved["base_url"] or profile["route_revision"] != universal_profile_revision(
            profile
        ):
            raise ValueError("legacy multimodal profile route drifted")
        options = dict(profile["provider_options"])
        if preset_id == "dashscope-cosyvoice-v2" and options.get("voice") == "longxiaochun":
            options["voice"] = "longxiaochun_v2"
        profile = {
            **profile,
            "protocol": preset["protocol"],
            "endpoint_path": preset["endpoint_path"],
            "base_url": _preset_base_url(resolved["base_url"], preset["protocol"]),
            "provider_options": options,
        }
        profile["route_revision"] = universal_profile_revision(profile)
    return validate_universal_profile(profile)


@dataclass
class UniversalProfileStore:
    state_dir: Path | None = None

    def __post_init__(self) -> None:
        self.state_dir = Path(self.state_dir or default_state_dir())
        self.path = self.state_dir / "universal-profiles.json"

    def _document(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"schema": UNIVERSAL_PROFILE_STORE_SCHEMA, "profiles": []}
        document = json.loads(self.path.read_text(encoding="utf-8-sig"))
        if document.get("schema") != UNIVERSAL_PROFILE_STORE_SCHEMA or not isinstance(
            document.get("profiles"), list
        ):
            raise ValueError("universal profile store schema is invalid")
        document["profiles"] = [_upgrade_multimodal_profile(profile) for profile in document["profiles"]]
        return document

    def list_profiles(self) -> list[dict[str, Any]]:
        return list(self._document()["profiles"])

    def list_legacy_profiles_readonly(self) -> list[dict[str, Any]]:
        legacy_store = ProfileStore(self.state_dir)
        if not legacy_store.path.exists():
            return []
        try:
            return legacy_store.list_profiles()
        except (OSError, ValueError, json.JSONDecodeError):
            return []

    def get_profile(self, profile_id: str) -> dict[str, Any] | None:
        for profile in self.list_profiles():
            if profile["profile_id"] == profile_id:
                return profile
        return None

    def find_for_provider_capability(
        self,
        provider_id: str,
        capability: str,
        *,
        preset_id: str | None = None,
    ) -> dict[str, Any] | None:
        matches = [
            p
            for p in self.list_profiles()
            if p["provider_id"] == provider_id
            and capability in p["capabilities"]
            and (preset_id is None or p["provenance"]["preset_id"] == preset_id)
        ]
        return matches[0] if matches else None

    def save(self, profile: dict[str, Any]) -> dict[str, Any]:
        validate_universal_profile(profile)
        document = self._document()
        profiles = [row for row in document["profiles"] if row["profile_id"] != profile["profile_id"]]
        profiles.append(profile)
        document["profiles"] = sorted(profiles, key=lambda row: row["profile_id"])
        document["updated_at"] = datetime.now(UTC).replace(microsecond=0).isoformat()
        _atomic_write_json(self.path, document)
        return profile


def _check_secret_available(auth_ref: str, secret_store: SecretStore | None) -> bool:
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


@dataclass
class UniversalOnboardingService:
    profile_store: UniversalProfileStore
    secret_store: SecretStore

    @classmethod
    def system_default(cls, state_dir: Path | None = None) -> UniversalOnboardingService:
        from .secrets import KeyringSecretStore

        return cls(UniversalProfileStore(state_dir), KeyringSecretStore())

    def onboard_provider(
        self,
        provider_id: str,
        *,
        api_key: str | None = None,
        preset_id: str | None = None,
        profile_id: str | None = None,
        provider_fields: dict[str, Any] | None = None,
        reuse_existing_secret: bool = True,
        auth_ref_override: str | None = None,
    ) -> dict[str, Any]:
        provider = universal_catalog_show(provider_id)
        if provider["onboarding_status"] != "ready":
            raise ValueError(f"provider onboarding is not executable: {provider['onboarding_status']}")
        if not provider["models"]:
            raise ValueError("provider has no reviewed executable model preset")
        # Validate fields strictly BEFORE writing any secret!
        resolve_universal_provider_fields(provider_id, provider_fields)

        selected_preset = preset_id or provider["models"][0]["preset_id"]
        preset_provider_id, _, _ = find_universal_preset(selected_preset)
        if preset_provider_id != provider_id:
            raise ValueError("preset_id does not belong to provider_id")
        selected_profile_id = profile_id or selected_preset
        if not PROFILE_ID.fullmatch(selected_profile_id):
            raise ValueError("profile_id must be 1-64 letters, digits, dots, underscores, or dashes")

        key_reused = False
        if auth_ref_override:
            if not AUTH_REF_V2.fullmatch(auth_ref_override):
                raise ValueError("auth_ref must use env:, keyring:, dpapi:, or file: without a secret value")
            auth_ref = auth_ref_override
            secret_stored = _check_secret_available(auth_ref, self.secret_store)
        else:
            s_name = provider_secret_name(provider_id)
            cleaned = (api_key or "").strip()
            if cleaned:
                profile = build_universal_profile(
                    selected_preset,
                    f"keyring:{s_name}",
                    profile_id=selected_profile_id,
                    provider_fields=provider_fields,
                    last_verified=datetime.now(UTC).replace(microsecond=0).isoformat(),
                )
                self.secret_store.set(s_name, cleaned)
                auth_ref = f"keyring:{s_name}"
                secret_stored = True
            elif reuse_existing_secret and self.secret_store.get(s_name):
                auth_ref = f"keyring:{s_name}"
                key_reused = True
                secret_stored = True
                profile = build_universal_profile(
                    selected_preset,
                    auth_ref,
                    profile_id=selected_profile_id,
                    provider_fields=provider_fields,
                    last_verified=datetime.now(UTC).replace(microsecond=0).isoformat(),
                )
            else:
                raise ValueError("api_key is required (no existing stored credential for this provider)")

        if auth_ref_override:
            profile = build_universal_profile(
                selected_preset,
                auth_ref,
                profile_id=selected_profile_id,
                provider_fields=provider_fields,
                last_verified=datetime.now(UTC).replace(microsecond=0).isoformat(),
            )

        self.profile_store.save(profile)
        return {
            "schema": UNIVERSAL_CATALOG_SCHEMA,
            "status": "saved_not_authorized_for_provider_call",
            "profile": redact_universal_profile(profile, credential_ready=secret_stored),
            "credential_ready": secret_stored,
            "key_reused": key_reused,
            "secret_echoed": False,
        }


def upgrade_legacy_profile(legacy: dict[str, Any]) -> dict[str, Any] | None:
    """Convert a v1 profile into a v2 view in-memory when its preset exists in v2."""
    try:
        preset_id = str(legacy.get("provenance", {}).get("preset_id") or "")
        if not preset_id:
            return None
        return build_universal_profile(
            preset_id,
            str(legacy["auth_ref"]),
            profile_id=str(legacy["profile_id"]),
            capabilities=list(legacy["capabilities"]),
            provider_fields=dict(legacy.get("provider_fields") or {}),
            timeout_seconds=int(legacy.get("timeout_seconds", 120)),
            max_attempts=int(legacy.get("retry_policy", {}).get("max_attempts", 1)),
            max_calls=int(legacy.get("cost_limits", {}).get("max_calls", 100)),
            max_cost_usd=float(legacy.get("cost_limits", {}).get("max_cost_usd", 10.0)),
            last_verified=str(legacy.get("last_verified") or datetime.now(UTC).isoformat()),
        )
    except (KeyError, TypeError, ValueError):
        return None


__all__ = [
    "AUTH_REF_V2",
    "UNIVERSAL_CAPABILITIES",
    "UNIVERSAL_CATALOG_SCHEMA",
    "UNIVERSAL_PROFILE_SCHEMA",
    "UNIVERSAL_PROFILE_STORE_SCHEMA",
    "UNIVERSAL_PROTOCOLS",
    "UniversalOnboardingService",
    "UniversalProfileStore",
    "build_universal_profile",
    "find_universal_preset",
    "presets_for_capability",
    "provider_secret_name",
    "redact_universal_profile",
    "resolve_universal_provider_fields",
    "universal_catalog_list",
    "universal_catalog_show",
    "universal_onboarding_catalog",
    "universal_profile_revision",
    "universal_provider_ids",
    "upgrade_legacy_profile",
    "validate_universal_profile",
]
