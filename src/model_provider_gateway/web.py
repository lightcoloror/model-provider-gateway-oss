"""Loopback-only provider onboarding console."""

import secrets
from importlib import resources
from pathlib import Path
from typing import Any

from .capability_router import (
    CapabilityRoutingStore,
    routing_status_summary,
)
from .mock_server import mock_server, mock_smoke
from .multimodal_execution import MultimodalHttpTransport, execute_capability_via_router
from .onboarding import OnboardingService, onboarding_catalog, redact_profile
from .runtime import DEFAULT_UI_HOST, DEFAULT_UI_PORT, HTTP_API_SCHEMA, proxy_plan
from .universal_catalog import (
    UNIVERSAL_CAPABILITIES,
    UniversalOnboardingService,
    UniversalProfileStore,
    build_universal_profile,
    find_universal_preset,
    provider_secret_name,
    redact_universal_profile,
    universal_onboarding_catalog,
)


def _service_secret_ready(service: OnboardingService, auth_ref: str) -> bool:
    kind, separator, name = auth_ref.partition(":")
    if not separator or not name:
        return False
    if kind == "keyring":
        try:
            return bool(service.secret_store.get(name))
        except RuntimeError:
            return False
    if kind == "env":
        from .secrets import EnvironmentSecretStore

        return bool(EnvironmentSecretStore().get(name))
    return False


def _asset(name: str) -> str:
    package = resources.files("model_provider_gateway.static")
    return package.joinpath(name).read_text(encoding="utf-8")


def create_app(
    *,
    state_dir: Path | None = None,
    service: OnboardingService | None = None,
    universal_service: UniversalOnboardingService | None = None,
    routing_store: CapabilityRoutingStore | None = None,
):
    try:
        from fastapi import FastAPI, Header, HTTPException, Request
        from fastapi.responses import HTMLResponse, Response
    except ImportError as exc:
        raise RuntimeError("UI support is not installed; install model-provider-gateway[ui]") from exc

    selected_service = service or OnboardingService.system_default(state_dir)
    effective_state_dir = state_dir or selected_service.profile_store.state_dir
    selected_universal_service = universal_service or UniversalOnboardingService(
        UniversalProfileStore(effective_state_dir),
        selected_service.secret_store,
    )
    selected_routing_store = routing_store or CapabilityRoutingStore(effective_state_dir)
    csrf_token = secrets.token_urlsafe(24)
    app = FastAPI(
        title="Model Provider Gateway",
        version="1",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    @app.get("/", response_class=HTMLResponse)
    def home() -> str:
        return _asset("index.html")

    @app.get("/assets/app.js")
    def javascript() -> Response:
        return Response(_asset("app.js"), media_type="application/javascript")

    @app.get("/assets/styles.css")
    def stylesheet() -> Response:
        return Response(_asset("styles.css"), media_type="text/css")

    @app.get("/healthz")
    def health() -> dict[str, Any]:
        return {
            "ok": True,
            "status": "control_ui_ready",
            "service": "model-provider-gateway-provider-console",
            "api_schema": HTTP_API_SCHEMA,
            "provider_call_performed": False,
            "proxy_started": False,
        }

    @app.get("/api/v1/bootstrap")
    def bootstrap() -> dict[str, Any]:
        profiles = []
        for profile in selected_service.profile_store.list_profiles():
            row = redact_profile(profile)
            row["auth_ready"] = _service_secret_ready(selected_service, profile["auth_ref"])
            profiles.append(row)
        return {
            "schema": HTTP_API_SCHEMA,
            "csrf_token": csrf_token,
            "catalog": onboarding_catalog(),
            "profiles": profiles,
            "runtime": {
                "ui": "control_ui_ready",
                "proxy": "stopped_by_design",
                "provider_call_performed": False,
            },
        }

    def require_write_token(request: Request, supplied: str | None) -> None:
        if supplied != csrf_token:
            raise HTTPException(status_code=403, detail="write token rejected")
        fetch_site = request.headers.get("sec-fetch-site")
        if fetch_site and fetch_site not in {"same-origin", "same-site", "none"}:
            raise HTTPException(status_code=403, detail="cross-site write rejected")

    @app.post("/api/v1/profiles")
    async def save_profile(request: Request, x_mpg_csrf: str | None = Header(default=None)) -> dict[str, Any]:
        require_write_token(request, x_mpg_csrf)
        payload = await request.json()
        try:
            return selected_service.onboard(
                provider_id=str(payload.get("provider_id") or ""),
                preset_id=str(payload["preset_id"]) if payload.get("preset_id") else None,
                profile_id=str(payload["profile_id"]) if payload.get("profile_id") else None,
                api_key=str(payload.get("api_key") or ""),
                provider_fields=dict(payload.get("provider_fields") or {}),
            )
        except (OSError, RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

    @app.get("/api/v1/proxy-plan")
    def runtime_plan() -> dict[str, Any]:
        try:
            return proxy_plan(selected_service.profile_store)
        except (OSError, RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

    @app.post("/api/v1/mock-smoke")
    def local_smoke(request: Request, x_mpg_csrf: str | None = Header(default=None)) -> dict[str, Any]:
        require_write_token(request, x_mpg_csrf)
        result = mock_smoke(timeout_seconds=1.0)
        return {
            "schema": HTTP_API_SCHEMA,
            "ok": result["ok"],
            "status": result["status"],
            "mode": "loopback_mock",
            "provider_call_performed": False,
        }

    def _v2_profiles() -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for profile in selected_universal_service.profile_store.list_profiles():
            ready = _service_secret_ready(selected_service, profile["auth_ref"])
            rows.append(redact_universal_profile(profile, credential_ready=ready))
        seen = {row["profile_id"] for row in rows}
        for legacy in selected_service.profile_store.list_profiles():
            if legacy["profile_id"] in seen:
                continue
            row = redact_profile(legacy)
            row["auth_ready"] = _service_secret_ready(selected_service, legacy["auth_ref"])
            row["preset_id"] = legacy.get("provenance", {}).get("preset_id")
            row["protocol"] = legacy.get("protocol")
            row["setup_mode"] = "api_key_only"
            rows.append(row)
        return rows

    def _v2_routing_payload() -> dict[str, Any]:
        return {
            "schema": "model_provider_gateway.http.v2",
            "csrf_token": csrf_token,
            "routing": routing_status_summary(
                routing_store=selected_routing_store,
                profile_store=selected_universal_service.profile_store,
                secret_store=selected_service.secret_store,
            ),
            "universal_catalog": universal_onboarding_catalog(
                secret_store=selected_service.secret_store,
            ),
            "profiles": _v2_profiles(),
            "runtime": {
                "ui": "control_ui_ready",
                "proxy": "stopped_by_design",
                "provider_call_performed": False,
            },
        }

    @app.get("/api/v2/routing")
    def v2_routing() -> dict[str, Any]:
        return _v2_routing_payload()

    @app.post("/api/v2/routing/host-preset")
    async def v2_apply_host_preset(
        request: Request,
        x_mpg_csrf: str | None = Header(default=None),
    ) -> dict[str, Any]:
        require_write_token(request, x_mpg_csrf)
        payload = await request.json()
        preset_name = str(payload.get("host_agent_preset") or "")
        preserve = bool(payload.get("preserve_online_bindings", True))
        try:
            selected_routing_store.apply_host_preset(preset_name, preserve_online_bindings=preserve)
        except (OSError, RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        return _v2_routing_payload()

    @app.post("/api/v2/routing/bind")
    async def v2_bind_slot(
        request: Request,
        x_mpg_csrf: str | None = Header(default=None),
    ) -> dict[str, Any]:
        require_write_token(request, x_mpg_csrf)
        payload = await request.json()
        try:
            selected_routing_store.bind_slot(
                str(payload.get("capability") or ""),
                mode=str(payload.get("mode") or ""),
                provider_id=str(payload["provider_id"]) if payload.get("provider_id") else None,
                preset_id=str(payload["preset_id"]) if payload.get("preset_id") else None,
                profile_id=str(payload["profile_id"]) if payload.get("profile_id") else None,
                local_adapter_id=str(payload["local_adapter_id"]) if payload.get("local_adapter_id") else None,
                max_cost_usd_per_call=(
                    float(payload["max_cost_usd_per_call"])
                    if payload.get("max_cost_usd_per_call") is not None
                    else None
                ),
                daily_budget_usd=(
                    float(payload["daily_budget_usd"])
                    if payload.get("daily_budget_usd") is not None
                    else None
                ),
            )
        except (OSError, RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        return _v2_routing_payload()

    @app.post("/api/v2/profiles")
    async def v2_save_profile(
        request: Request,
        x_mpg_csrf: str | None = Header(default=None),
    ) -> dict[str, Any]:
        require_write_token(request, x_mpg_csrf)
        payload = await request.json()
        raw_bind = payload.get("bind_capabilities") or []
        try:
            if not isinstance(raw_bind, list):
                raise ValueError("bind_capabilities must be a list")
            result = selected_universal_service.onboard_provider(
                str(payload.get("provider_id") or ""),
                api_key=str(payload["api_key"]) if payload.get("api_key") is not None else None,
                preset_id=str(payload["preset_id"]) if payload.get("preset_id") else None,
                profile_id=str(payload["profile_id"]) if payload.get("profile_id") else None,
                provider_fields=dict(payload.get("provider_fields") or {}),
                reuse_existing_secret=bool(payload.get("reuse_existing_secret", True)),
                auth_ref_override=str(payload["auth_ref_override"]) if payload.get("auth_ref_override") else None,
            )
            saved_profile = result["profile"]
            bound_capabilities: list[str] = []
            for cap in raw_bind:
                cap_str = str(cap)
                if cap_str in saved_profile["capabilities"]:
                    selected_routing_store.bind_slot(
                        cap_str,
                        mode="online_api",
                        provider_id=saved_profile["provider_id"],
                        preset_id=saved_profile["preset_id"],
                        profile_id=saved_profile["profile_id"],
                    )
                    bound_capabilities.append(cap_str)
            return {
                **result,
                "bound_capabilities": bound_capabilities,
                "routing": routing_status_summary(
                    routing_store=selected_routing_store,
                    profile_store=selected_universal_service.profile_store,
                    secret_store=selected_service.secret_store,
                ),
            }
        except (OSError, RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

    @app.post("/api/v2/mock-smoke")
    async def v2_mock_smoke(
        request: Request,
        x_mpg_csrf: str | None = Header(default=None),
    ) -> dict[str, Any]:
        import tempfile

        require_write_token(request, x_mpg_csrf)
        payload = await request.json() if (await request.body()) else {}
        capability = str(payload.get("capability") or "text")
        mode = str(payload.get("mode") or "online_api")
        if capability not in UNIVERSAL_CAPABILITIES:
            raise HTTPException(status_code=422, detail=f"unsupported capability: {capability}")
        if mode not in {"host_agent", "online_api"}:
            raise HTTPException(status_code=422, detail=f"unsupported mock smoke mode: {mode}")

        default_presets = {
            "text": "openai-gpt-5-6-luna",
            "vision": "openai-gpt-5-6-luna",
            "asr": "openai-gpt-4o-transcribe",
            "ocr": "mistral-ocr-4-0",
            "tts": "openai-gpt-4o-mini-tts",
            "embedding": "openai-text-embedding-3-small",
            "image_gen": "openai-gpt-image-1",
        }
        with tempfile.TemporaryDirectory(prefix="mpg-v2-smoke-") as tmp_dir:
            tmp_path = Path(tmp_dir)
            r_store = CapabilityRoutingStore(tmp_path)
            p_store = UniversalProfileStore(tmp_path)

            class _TempSecrets:
                def get(self, name: str) -> str | None:
                    return "synthetic-loopback-only" if name.startswith("provider/") else None

                def set(self, name: str, value: str) -> None:
                    return None

            temp_secrets = _TempSecrets()
            artifacts: list[Path] = []
            if capability in {"vision", "ocr"}:
                img = tmp_path / "sample.png"
                import base64

                img.write_bytes(
                    base64.b64decode(
                        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
                    )
                )
                artifacts.append(img)
            elif capability == "asr":
                from .mock_server import _minimal_wav_bytes

                wav = tmp_path / "sample.wav"
                wav.write_bytes(_minimal_wav_bytes())
                artifacts.append(wav)
            else:
                txt = tmp_path / "sample.txt"
                txt.write_text("synthetic loopback smoke", encoding="utf-8")
                artifacts.append(txt)

            if mode == "host_agent":
                r_store.bind_slot(capability, mode="host_agent")
                result = execute_capability_via_router(
                    capability=capability,
                    consumer_id="content_studio",
                    task="mock_smoke",
                    instruction="Return synthetic-only smoke result.",
                    artifacts=artifacts,
                    output_dir=tmp_path / "out",
                    routing_store=r_store,
                    profile_store=p_store,
                    secret_store=temp_secrets,
                    privacy_tier="synthetic",
                )
                return {
                    "schema": "model_provider_gateway.http.v2",
                    "ok": result["status"] == "awaiting_host_agent",
                    "status": result["status"],
                    "exit_code": result["exit_code"],
                    "mode": "host_agent_mock",
                    "provider_call_performed": False,
                }

            preset_id = default_presets[capability]
            provider_id, _, _ = find_universal_preset(preset_id)
            prof = build_universal_profile(
                preset_id,
                f"keyring:{provider_secret_name(provider_id)}",
                profile_id=preset_id,
                timeout_seconds=5,
                max_calls=1,
                max_cost_usd=1.0,
            )
            p_store.save(prof)
            r_store.bind_slot(
                capability,
                mode="online_api",
                provider_id=provider_id,
                preset_id=preset_id,
                profile_id=prof["profile_id"],
                max_cost_usd_per_call=1.0,
                daily_budget_usd=1.0,
            )
            with mock_server() as base_url:
                result = execute_capability_via_router(
                    capability=capability,
                    consumer_id="content_studio",
                    task="mock_smoke",
                    instruction="Synthetic loopback smoke.",
                    artifacts=artifacts,
                    output_dir=tmp_path / "out",
                    routing_store=r_store,
                    profile_store=p_store,
                    secret_store=temp_secrets,
                    privacy_tier="synthetic",
                    authorized=True,
                    max_cost_usd=0.1,
                    transport=MultimodalHttpTransport.loopback_stub(base_url),
                )
            return {
                "schema": "model_provider_gateway.http.v2",
                "ok": result["ok"],
                "status": result["status"],
                "exit_code": result["exit_code"],
                "capability": capability,
                "mode": "loopback_mock",
                "provider_call_performed": False,
            }

    return app


def serve_ui(*, host: str = DEFAULT_UI_HOST, port: int = DEFAULT_UI_PORT, state_dir: Path | None = None) -> None:
    if host not in {"127.0.0.1", "::1", "localhost"}:
        raise ValueError("provider console must bind to a loopback host")
    try:
        import uvicorn
    except ImportError as exc:
        raise RuntimeError("UI support is not installed; install model-provider-gateway[ui]") from exc
    uvicorn.run(create_app(state_dir=state_dir), host=host, port=port, log_level="warning")
