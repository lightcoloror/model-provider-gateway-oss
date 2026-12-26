"""Unified 7-capability multimodal executor routed through `capability_router`.

Supports:
  - `host_agent` -> emits RC=11 pause-and-submit handoff packet (`host_handoff`).
  - `local` -> returns explicit `delegate_local` target without silently running weights.
  - `online_api` -> executes through reviewed protocols with zero retries, zero silent
    fallback, explicit authorization gate, atomic ledger reservation, and secret redaction.
"""

from __future__ import annotations

import base64
import json
import math
import os
import re
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import jsonschema

from .audit import assert_secretless
from .canonical import sha256_file, sha256_json
from .capability_router import (
    EXIT_AWAITING_HOST_AGENT,
    CapabilityRoutingStore,
    resolve_capability_route,
)
from .host_handoff import prepare_host_handoff, sniff_multimodal_mime
from .ledger import ReservationError, finalize_execution, reserve_execution
from .secrets import SecretStore, resolve_secret_ref
from .universal_catalog import UNIVERSAL_CAPABILITIES, UniversalProfileStore

CAPABILITY_RESULT_SCHEMA_V2 = "model_provider_gateway.capability_execution_result.v2"
# https://help.aliyun.com/zh/model-studio/text-to-image-api-reference#图片输出存储域名
_DASHSCOPE_RESULT_REGIONS = {
    "bj": "beijing",
    "cd": "chengdu",
    "gz": "guangzhou",
    "hy": "heyuan",
    "hz": "hangzhou",
    "sh": "shanghai",
    "sz": "shenzhen",
    "wlcb": "wulanchabu",
    "wlcb-acdr-1": "wulanchabu-acdr-1",
    "zjk": "zhangjiakou",
}
# Qwen image output also uses these buckets on public regional and accelerated OSS endpoints.
# https://help.aliyun.com/zh/model-studio/qwen-image-edit-api
_DASHSCOPE_IMAGE_BUCKETS = {
    "0484", "2522", "31d9", "35f9", "5496", "5859", "64e9",
    "66f3", "7c2c", "7e0f", "7f1f", "a717", "c72b", "cc75",
}
_DASHSCOPE_RESULT_HOSTS = {
    f"dashscope-result-{bucket}.oss-cn-{region}.aliyuncs.com"
    for bucket, region in _DASHSCOPE_RESULT_REGIONS.items()
} | {
    f"dashscope-{bucket}.oss-{endpoint}.aliyuncs.com"
    for endpoint in {"accelerate", *(f"cn-{region}" for region in _DASHSCOPE_RESULT_REGIONS.values())}
    for bucket in _DASHSCOPE_IMAGE_BUCKETS
}
_MAX_GENERATED_IMAGE_BYTES = 32 * 1024 * 1024


class MissingCosyVoiceDependency(RuntimeError):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _cosyvoice_audio(url: str, secret: str, model: str, voice: str, fmt: str, text: str, timeout: int) -> bytes:
    try:
        from websockets.sync.client import connect
    except ImportError:
        raise MissingCosyVoiceDependency from None

    task_id = uuid.uuid4().hex
    deadline = time.monotonic() + timeout
    audio = bytearray()
    with connect(
        url, additional_headers={"Authorization": f"Bearer {secret}"},
        proxy=None, open_timeout=timeout, close_timeout=1,
    ) as socket:
        def send(action: str, payload: dict[str, Any]) -> None:
            socket.send(json.dumps({
                "header": {"action": action, "task_id": task_id, "streaming": "duplex"},
                "payload": payload,
            }, ensure_ascii=False))

        send("run-task", {
            "task_group": "audio", "task": "tts", "function": "SpeechSynthesizer", "model": model,
            "parameters": {"text_type": "PlainText", "voice": voice, "format": fmt, "sample_rate": 24000},
            "input": {},
        })
        started = False
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("CosyVoice task timed out")
            frame = socket.recv(timeout=remaining)
            if isinstance(frame, bytes):
                if not started:
                    raise ValueError("CosyVoice returned audio before task start")
                audio.extend(frame)
                continue
            header = json.loads(frame)["header"]
            if header.get("task_id") != task_id:
                raise ValueError("CosyVoice returned a mismatched task")
            event = header["event"]
            if event == "task-failed":
                raise ValueError("CosyVoice synthesis failed")
            if event == "task-started" and not started:
                started = True
                send("continue-task", {"input": {"text": text}})
                send("finish-task", {"input": {}})
            elif event == "task-finished":
                if not audio:
                    raise ValueError("CosyVoice returned no audio")
                return bytes(audio)


def _schema(name: str) -> dict[str, Any]:
    package = resources.files("model_provider_gateway.schemas")
    return json.loads(package.joinpath(name).read_text(encoding="utf-8"))


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f"{path.stem}-", suffix=".tmp", dir=path.parent)
    os.close(fd)
    temp = Path(temp_name)
    try:
        temp.write_bytes(data)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _encode_multipart(
    fields: dict[str, str],
    files: dict[str, tuple[str, bytes, str]],
) -> tuple[bytes, str]:
    boundary = f"----MpgMultipart{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        )
    for field_name, (filename, content, content_type) in files.items():
        chunks.append(
            (
                f'--{boundary}\r\n'
                f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'
                f"Content-Type: {content_type}\r\n\r\n"
            ).encode()
        )
        chunks.append(content)
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def _usage_from_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {"status": "unknown", "prompt_tokens": None, "completion_tokens": None, "total_tokens": None}
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return {"status": "unknown", "prompt_tokens": None, "completion_tokens": None, "total_tokens": None}
    prompt_tokens = usage.get("prompt_tokens")
    if prompt_tokens is None:
        prompt_tokens = usage.get("input_tokens")
    completion_tokens = usage.get("completion_tokens")
    if completion_tokens is None:
        completion_tokens = usage.get("output_tokens")
    total_tokens = usage.get("total_tokens")
    if total_tokens is None and isinstance(prompt_tokens, int) and isinstance(completion_tokens, int):
        total_tokens = prompt_tokens + completion_tokens
    return {
        "status": "reported",
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
    }


def _extract_responses_text(payload: dict[str, Any]) -> str:
    output_text = payload.get("output_text")
    if isinstance(output_text, str) and output_text:
        return output_text
    output_items = payload.get("output")
    if isinstance(output_items, list):
        parts: list[str] = []
        for item in output_items:
            if not isinstance(item, dict):
                continue
            for block in item.get("content") or []:
                if (
                    isinstance(block, dict)
                    and block.get("type") in {"output_text", "text"}
                    and isinstance(block.get("text"), str)
                ):
                    parts.append(block["text"])
        if parts:
            return "\n".join(parts)
    choices = payload.get("choices")
    if isinstance(choices, list) and choices:
        content = choices[0]["message"]["content"]
        return content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
    return ""


class _ImageStageError(RuntimeError):
    def __init__(self, stage: str, metadata: dict[str, Any], cause: Exception):
        self.metadata = {**metadata, "failed_stage": stage}
        kind, retryable, message = _normalize_error(cause)
        if stage == "validation" and isinstance(cause, ValueError):
            kind, retryable, message = "invalid_image", False, "invalid or oversized PNG"
        self.normalized = kind, retryable, f"DashScope {stage}: {message}"
        super().__init__(self.normalized[2])


def _http_status(obj: Any) -> int | None:
    for value in (
        getattr(obj, "status", None),
        getattr(obj, "code", None),
        getattr(obj, "status_code", None),
        getattr(getattr(obj, "response", None), "status_code", None),
    ):
        if isinstance(value, int) and 100 <= value <= 599:
            return int(value)
    return None


@contextmanager
def _image_stage(metadata: dict[str, Any], stage: str) -> Iterator[dict[str, Any]]:
    metrics: dict[str, Any] = {}
    metadata.setdefault("image_stages", {})[stage] = metrics
    started = time.perf_counter()
    try:
        yield metrics
    except Exception as exc:
        status = _http_status(exc)
        if status is not None:
            metrics["http_status"] = status
        raise _ImageStageError(stage, metadata, exc) from None
    finally:
        metrics["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 3)


def _normalize_error(exc: Exception) -> tuple[str, bool, str]:
    if isinstance(exc, _ImageStageError):
        return exc.normalized
    if isinstance(exc, MissingCosyVoiceDependency):
        return "dependency_missing", False, "install model-provider-gateway[cosyvoice] for CosyVoice TTS"
    status = _http_status(exc)
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if (
        isinstance(reason, TimeoutError)
        or "timeout" in type(reason).__name__.lower()
        or (isinstance(reason, str) and reason.strip().lower() in {"timeout", "timed out", "connection timed out"})
        or status == 408
    ):
        return "timeout", True, "provider request timed out"
    if status == 429:
        return "rate_limited", True, "provider rate limit"
    if isinstance(status, int) and status >= 500:
        return "provider_server_error", True, "provider server error"
    if isinstance(status, int) and status >= 400:
        return "provider_client_error", False, "provider rejected the request"
    return "transport_error", False, "provider transport failed"


def _resolve_universal_secret(auth_ref: str, secret_store: SecretStore | None) -> str | None:
    kind, sep, name = auth_ref.partition(":")
    if not sep or not name:
        return None
    if kind == "keyring" and secret_store is not None:
        try:
            return secret_store.get(name)
        except (RuntimeError, ValueError):
            return None
    if kind == "file":
        path = Path(name)
        if not path.is_file():
            return None
        return path.read_text(encoding="utf-8-sig").strip()
    return resolve_secret_ref(auth_ref)


def _artifact_record(path: Path) -> dict[str, Any]:
    return {
        "path": str(path.resolve()),
        "sha256": sha256_file(path),
        "bytes": path.stat().st_size,
        "mime_type": sniff_multimodal_mime(path),
    }


@dataclass
class MultimodalHttpTransport:
    """Zero-retry, direct-protocol HTTP transport for all 7 capabilities."""

    _base_url_override: str | None = None
    _websocket_url_override: str | None = None
    _synthetic_key: str | None = field(default=None, repr=False)
    mode: str = "provider"
    poll_interval_seconds: float = 1.0
    max_poll_attempts: int = 120

    @classmethod
    def loopback_stub(cls, base_url: str, *, websocket_url: str | None = None) -> MultimodalHttpTransport:
        for address in (base_url, websocket_url):
            if address is None:
                continue
            parsed = urlparse(address)
            if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "::1", "localhost"}:
                raise ValueError("loopback stub requires a loopback HTTP endpoint")
        return cls(
            _base_url_override=f"{base_url.rstrip('/')}/v1",
            _websocket_url_override=websocket_url,
            _synthetic_key="synthetic-loopback-only",
            mode="loopback_stub",
            poll_interval_seconds=0.01,
            max_poll_attempts=20,
        )

    def _build_url(self, profile: dict[str, Any], path_override: str | None = None) -> str:
        base = (self._base_url_override or str(profile["base_url"])).rstrip("/")
        path = str(path_override if path_override is not None else profile["endpoint_path"])
        if not path.startswith("/"):
            path = f"/{path}"
        if self._base_url_override and path.startswith(("/v1/", "/api/", "/api-ws/")):
            base = base.removesuffix("/v1")
        return f"{base}{path}"

    def _headers(self, profile: dict[str, Any], secret: str, content_type: str | None) -> dict[str, str]:
        headers: dict[str, str] = {}
        if content_type:
            headers["Content-Type"] = content_type
        protocol = str(profile["protocol"])
        if protocol == "messages":
            options = dict(profile.get("provider_options") or {})
            headers["x-api-key"] = secret
            headers["anthropic-version"] = str(options.get("anthropic_version") or "2023-06-01")
        elif protocol == "assemblyai_async":
            headers["Authorization"] = secret
        elif protocol == "gemini_image" and self.mode == "provider":
            headers["x-goog-api-key"] = secret
        else:
            headers["Authorization"] = f"Bearer {secret}"
        return headers

    def _post_raw(self, url: str, data: bytes, headers: dict[str, str], timeout: int) -> tuple[bytes, str]:
        request = urllib.request.Request(url, data=data, headers=headers, method="POST")
        with urllib.request.urlopen(request, timeout=timeout) as response:
            resp_bytes = response.read()
            resp_ct = str(response.headers.get("Content-Type") or "")
            return resp_bytes, resp_ct

    def _get_raw(self, url: str, headers: dict[str, str], timeout: int) -> tuple[bytes, str]:
        request = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(request, timeout=timeout) as response:
            resp_bytes = response.read()
            resp_ct = str(response.headers.get("Content-Type") or "")
            return resp_bytes, resp_ct

    def _native_json(
        self, url: str, body: dict[str, Any], secret: str, timeout: int, *, metrics: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        request = urllib.request.Request(
            url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Authorization": f"Bearer {secret}", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=timeout) as response:
            if metrics is not None:
                metrics["http_status"] = _http_status(response)
            payload = json.load(response)
        if not isinstance(payload, dict) or payload.get("error") or payload.get("code"):
            raise ValueError("native provider rejected the request")
        return payload

    def _dashscope_image_bytes(
        self, image_url: str, timeout: int, *, metadata: dict[str, Any] | None = None,
    ) -> bytes:
        with (_image_stage(metadata, "oss_download") if metadata is not None else nullcontext()) as metrics:
            try:
                parsed = urlparse(image_url)
            except ValueError:
                if metrics is not None:
                    metrics["blocked_host"] = None
                raise ValueError("DashScope returned an unreviewed image destination") from None
            hostname = parsed.hostname
            if self.mode == "loopback_stub":
                mock = urlparse(self._base_url_override or "")
                allowed = parsed.scheme == mock.scheme and parsed.netloc == mock.netloc
            else:
                allowed = (
                    parsed.scheme == "https"
                    and hostname in _DASHSCOPE_RESULT_HOSTS
                    and parsed.netloc.lower() in {hostname, f"{hostname}:443"}
                )
            if not allowed:
                if metrics is not None:
                    metrics["blocked_host"] = None
                    if parsed.scheme and hostname and re.fullmatch(r"[a-z0-9.:-]{1,253}", hostname):
                        display_host = f"[{hostname}]" if ":" in hostname else hostname
                        metrics["blocked_host"] = f"{parsed.scheme}://{display_host}"
                raise ValueError("DashScope returned an unreviewed image destination")
            with urllib.request.build_opener(_NoRedirect()).open(image_url, timeout=timeout) as response:
                if metrics is not None:
                    metrics["http_status"] = _http_status(response)
                raw = response.read(_MAX_GENERATED_IMAGE_BYTES + 1)
        with (_image_stage(metadata, "validation") if metadata is not None else nullcontext()):
            if not raw.startswith(b"\x89PNG\r\n\x1a\n") or len(raw) > _MAX_GENERATED_IMAGE_BYTES:
                raise ValueError("DashScope returned an invalid or oversized PNG")
        return raw

    def _execute_native(
        self, profile: dict[str, Any], url: str, secret: str, instruction: str, artifacts: list[Path],
        output_dir: Path, request_id: str,
    ) -> dict[str, Any]:
        protocol = profile["protocol"]
        model = profile["model"]
        timeout = profile["timeout_seconds"]
        options = profile["provider_options"]
        payload: dict[str, Any] = {}
        metadata: dict[str, Any] = {}
        output_text = None
        output_artifacts = []
        if protocol == "dashscope_asr":
            if len(artifacts) != 1:
                raise ValueError("DashScope ASR requires exactly one audio artifact")
            audio = artifacts[0]
            mime = sniff_multimodal_mime(audio)
            if not mime.startswith("audio/"):
                raise ValueError("DashScope ASR requires an audio MIME type")
            encoded = base64.b64encode(audio.read_bytes()).decode("ascii")
            messages = []
            if instruction:
                messages.append({"role": "system", "content": instruction})
            messages.append({"role": "user", "content": [
                {"type": "input_audio", "input_audio": {"data": f"data:{mime};base64,{encoded}"}},
            ]})
            body = {"model": model, "messages": messages, "stream": False}
            payload = self._native_json(url, body, secret, timeout)
            choice = payload["choices"][0]
            output_text = choice["message"]["content"]
            if not isinstance(output_text, str):
                raise ValueError("DashScope ASR returned an invalid transcript")
            metadata["finish_reason"] = choice.get("finish_reason")
        elif protocol == "dashscope_image":
            with _image_stage(metadata, "generation") as metrics:
                content = []
                for artifact in artifacts:
                    mime = sniff_multimodal_mime(artifact)
                    if not mime.startswith("image/"):
                        raise ValueError("DashScope image references must be images")
                    encoded = base64.b64encode(artifact.read_bytes()).decode("ascii")
                    content.append({"image": f"data:{mime};base64,{encoded}"})
                content.append({"text": instruction})
                body = {
                    "model": model,
                    "input": {"messages": [{"role": "user", "content": content}]},
                    "parameters": {"n": 1, "prompt_extend": False},
                }
                # Synchronous generation may take longer than the subsequent OSS GET.
                payload = self._native_json(url, body, secret, max(60, timeout), metrics=metrics)
                image_url = next((
                    block["image"]
                    for choice in payload.get("output", {}).get("choices", [])
                    for block in choice.get("message", {}).get("content", [])
                    if isinstance(block, dict) and isinstance(block.get("image"), str) and block["image"]
                ), None)
                if not image_url:
                    raise ValueError("DashScope response contained no image URL")
            raw = self._dashscope_image_bytes(image_url, timeout, metadata=metadata)
            out_path = output_dir / f"{request_id}.png"
            _atomic_write_bytes(out_path, raw)
            output_artifacts.append(_artifact_record(out_path))
        else:
            if artifacts:
                raise ValueError("native TTS takes text as its instruction")
            voice = str(options["voice"])
            fmt = str(options["response_format"])
            if fmt not in {"mp3", "wav"}:
                raise ValueError("native TTS supports wav and mp3")
            if protocol == "dashscope_cosyvoice":
                if self._websocket_url_override:
                    url = f"{self._websocket_url_override.rstrip('/')}{profile['endpoint_path']}"
                scheme, _, endpoint = url.partition("://")
                socket_scheme = "ws" if scheme == "http" else "wss"
                raw = _cosyvoice_audio(f"{socket_scheme}://{endpoint}", secret, model, voice, fmt, instruction, timeout)
            else:
                body = {
                    "model": model, "text": instruction, "stream": False, "output_format": "hex",
                    "voice_setting": {"voice_id": voice},
                    "audio_setting": {"format": fmt, "sample_rate": 32000},
                }
                payload = self._native_json(url, body, secret, timeout)
                if payload.get("base_resp", {}).get("status_code") != 0:
                    raise ValueError("MiniMax synthesis failed")
                raw = bytes.fromhex(payload["data"]["audio"])
            if not raw or (fmt == "wav" and not (raw.startswith(b"RIFF") and raw[8:12] == b"WAVE")):
                raise ValueError("native TTS returned invalid audio")
            out_path = output_dir / f"{request_id}.{fmt}"
            _atomic_write_bytes(out_path, raw)
            output_artifacts.append(_artifact_record(out_path))
            metadata = {"voice": voice, "response_format": fmt}
        return {
            "output_text": output_text,
            "output_artifacts": output_artifacts,
            "usage": _usage_from_payload(payload),
            "estimated_cost_usd": None,
            "metadata": metadata,
        }

    def execute(
        self,
        *,
        profile: dict[str, Any],
        capability: str,
        instruction: str,
        artifacts: list[Path],
        output_dir: Path,
        request_id: str,
        secret: str,
    ) -> dict[str, Any]:
        protocol = str(profile["protocol"])
        timeout = int(profile["timeout_seconds"])
        model = str(profile["model"] or profile["deployment"])
        options = dict(profile.get("provider_options") or {})
        active_secret = self._synthetic_key if self._base_url_override else secret
        url = self._build_url(profile)

        if protocol in {"dashscope_asr", "dashscope_cosyvoice", "dashscope_image", "minimax_tts"}:
            return self._execute_native(
                profile, url, active_secret or "", instruction, artifacts, output_dir, request_id,
            )

        if protocol == "chat_completions":
            if capability in {"vision", "ocr"} and artifacts:
                content: list[dict[str, Any]] = [{"type": "text", "text": instruction}]
                for art in artifacts:
                    mime = sniff_multimodal_mime(art)
                    encoded = base64.b64encode(art.read_bytes()).decode("ascii")
                    content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}})
                messages: list[dict[str, Any]] = [{"role": "user", "content": content}]
            else:
                sections = [instruction]
                for art in artifacts:
                    sections.append(art.read_text(encoding="utf-8-sig"))
                messages = [{"role": "user", "content": "\n\n".join(sections)}]
            body = {"model": model, "messages": messages, "stream": False}
            raw, _ = self._post_raw(
                url,
                json.dumps(body, ensure_ascii=False).encode("utf-8"),
                self._headers(profile, active_secret or "", "application/json"),
                timeout,
            )
            payload = json.loads(raw)
            text = payload["choices"][0]["message"]["content"]
            return {
                "output_text": text if isinstance(text, str) else json.dumps(text, ensure_ascii=False),
                "output_artifacts": [],
                "usage": _usage_from_payload(payload),
                "estimated_cost_usd": None,
                "metadata": {"finish_reason": payload["choices"][0].get("finish_reason")},
            }

        if protocol == "responses":
            if capability in {"vision", "ocr"} and artifacts:
                resp_content: list[dict[str, Any]] = [{"type": "input_text", "text": instruction}]
                for art in artifacts:
                    mime = sniff_multimodal_mime(art)
                    encoded = base64.b64encode(art.read_bytes()).decode("ascii")
                    resp_content.append(
                        {"type": "input_image", "image_url": f"data:{mime};base64,{encoded}"}
                    )
                input_payload: Any = [{"role": "user", "content": resp_content}]
            else:
                sections = [instruction]
                for art in artifacts:
                    sections.append(art.read_text(encoding="utf-8-sig"))
                input_payload = "\n\n".join(sections)
            body = {"model": model, "input": input_payload}
            raw, _ = self._post_raw(
                url,
                json.dumps(body, ensure_ascii=False).encode("utf-8"),
                self._headers(profile, active_secret or "", "application/json"),
                timeout,
            )
            payload = json.loads(raw)
            return {
                "output_text": _extract_responses_text(payload),
                "output_artifacts": [],
                "usage": _usage_from_payload(payload),
                "estimated_cost_usd": None,
                "metadata": {"response_id": payload.get("id"), "status": payload.get("status")},
            }

        if protocol == "messages":
            max_tokens = int(options.get("max_tokens") or 1024)
            if capability in {"vision", "ocr"} and artifacts:
                msg_content: list[dict[str, Any]] = []
                for art in artifacts:
                    mime = sniff_multimodal_mime(art)
                    encoded = base64.b64encode(art.read_bytes()).decode("ascii")
                    msg_content.append(
                        {
                            "type": "image",
                            "source": {"type": "base64", "media_type": mime, "data": encoded},
                        }
                    )
                msg_content.append({"type": "text", "text": instruction})
                messages = [{"role": "user", "content": msg_content}]
            else:
                sections = [instruction]
                for art in artifacts:
                    sections.append(art.read_text(encoding="utf-8-sig"))
                messages = [{"role": "user", "content": "\n\n".join(sections)}]
            body = {"model": model, "max_tokens": max_tokens, "messages": messages}
            raw, _ = self._post_raw(
                url,
                json.dumps(body, ensure_ascii=False).encode("utf-8"),
                self._headers(profile, active_secret or "", "application/json"),
                timeout,
            )
            payload = json.loads(raw)
            text_parts = [
                block["text"]
                for block in (payload.get("content") or [])
                if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
            ]
            return {
                "output_text": "\n".join(text_parts),
                "output_artifacts": [],
                "usage": _usage_from_payload(payload),
                "estimated_cost_usd": None,
                "metadata": {"stop_reason": payload.get("stop_reason"), "message_id": payload.get("id")},
            }

        if protocol == "ocr":
            if not artifacts:
                raise ValueError("ocr execution requires at least one image or PDF artifact")
            art = artifacts[0]
            mime = sniff_multimodal_mime(art)
            encoded = base64.b64encode(art.read_bytes()).decode("ascii")
            body = {
                "model": model,
                "document": {"type": "document_url", "document_url": f"data:{mime};base64,{encoded}"},
            }
            raw, _ = self._post_raw(
                url,
                json.dumps(body, ensure_ascii=False).encode("utf-8"),
                self._headers(profile, active_secret or "", "application/json"),
                timeout,
            )
            payload = json.loads(raw)
            pages = payload.get("pages") or []
            markdown = "\n\n".join(str(p.get("markdown") or "") for p in pages if isinstance(p, dict)).strip()
            return {
                "output_text": markdown,
                "output_artifacts": [],
                "usage": _usage_from_payload(payload),
                "estimated_cost_usd": None,
                "metadata": {"page_count": len(pages)},
            }

        if protocol == "audio_transcriptions":
            if not artifacts:
                raise ValueError("asr execution requires an audio artifact")
            art = artifacts[0]
            mime = sniff_multimodal_mime(art)
            fields = {"model": model}
            if instruction:
                fields["prompt"] = instruction
            data, content_type = _encode_multipart(fields, {"file": (art.name, art.read_bytes(), mime)})
            raw, _ = self._post_raw(
                url,
                data,
                self._headers(profile, active_secret or "", content_type),
                timeout,
            )
            payload = json.loads(raw)
            return {
                "output_text": str(payload.get("text") or ""),
                "output_artifacts": [],
                "usage": _usage_from_payload(payload),
                "estimated_cost_usd": None,
                "metadata": {},
            }

        if protocol == "assemblyai_async":
            if not artifacts:
                raise ValueError("asr execution requires an audio artifact")
            art = artifacts[0]
            sniff_multimodal_mime(art)
            upload_url_endpoint = self._build_url(profile, "/upload")
            up_raw, _ = self._post_raw(
                upload_url_endpoint,
                art.read_bytes(),
                self._headers(profile, active_secret or "", "application/octet-stream"),
                timeout,
            )
            up_payload = json.loads(up_raw)
            upload_url = str(up_payload.get("upload_url") or "")
            if not upload_url:
                raise ValueError("assemblyai upload response missing upload_url")

            job_body: dict[str, Any] = {"audio_url": upload_url, "speech_models": [model]}
            if options.get("language_code") is not None:
                job_body["language_code"] = str(options["language_code"])
            if options.get("speaker_labels") is not None:
                job_body["speaker_labels"] = bool(options["speaker_labels"])

            tx_raw, _ = self._post_raw(
                url,
                json.dumps(job_body, ensure_ascii=False).encode("utf-8"),
                self._headers(profile, active_secret or "", "application/json"),
                timeout,
            )
            tx_payload = json.loads(tx_raw)
            transcript_id = str(tx_payload.get("id") or "")
            if not transcript_id:
                raise ValueError("assemblyai submit response missing transcript id")

            poll_path = f"{str(profile['endpoint_path']).rstrip('/')}/{transcript_id}"
            poll_endpoint = self._build_url(profile, poll_path)
            poll_headers = self._headers(profile, active_secret or "", None)
            deadline = time.monotonic() + timeout
            for attempt in range(1, max(1, int(self.max_poll_attempts)) + 1):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("assemblyai transcription polling timed out")
                p_raw, _ = self._get_raw(poll_endpoint, poll_headers, max(1, int(remaining)))
                p_data = json.loads(p_raw)
                state = str(p_data.get("status") or "").lower()
                if state == "completed":
                    return {
                        "output_text": str(p_data.get("text") or "").strip(),
                        "output_artifacts": [],
                        "usage": _usage_from_payload(p_data),
                        "estimated_cost_usd": None,
                        "metadata": {
                            "transcript_id": transcript_id,
                            "audio_duration": p_data.get("audio_duration"),
                            "poll_attempts": attempt,
                        },
                    }
                if state == "error":
                    raise ValueError(f"assemblyai transcription error: {p_data.get('error') or 'unknown'}")
                if attempt < max(1, int(self.max_poll_attempts)) and self.poll_interval_seconds > 0:
                    sleep_for = min(float(self.poll_interval_seconds), max(0.0, deadline - time.monotonic()))
                    if sleep_for > 0:
                        time.sleep(sleep_for)
            raise TimeoutError("assemblyai transcription polling timed out")

        if protocol == "audio_speech":
            voice = str(options.get("voice") or "alloy")
            resp_fmt = str(options.get("response_format") or "wav")
            ext = ".mp3" if resp_fmt == "mp3" else ".wav"
            body = {"model": model, "input": instruction, "voice": voice, "response_format": resp_fmt}
            raw, _ = self._post_raw(
                url,
                json.dumps(body, ensure_ascii=False).encode("utf-8"),
                self._headers(profile, active_secret or "", "application/json"),
                timeout,
            )
            out_path = output_dir / f"{request_id}{ext}"
            _atomic_write_bytes(out_path, raw)
            return {
                "output_text": None,
                "output_artifacts": [_artifact_record(out_path)],
                "usage": {"status": "unknown", "prompt_tokens": None, "completion_tokens": None, "total_tokens": None},
                "estimated_cost_usd": None,
                "metadata": {"voice": voice, "response_format": resp_fmt},
            }

        if protocol == "embeddings":
            texts = [instruction] if not artifacts else [art.read_text(encoding="utf-8-sig") for art in artifacts]
            body = {"model": model, "input": texts if len(texts) > 1 else texts[0]}
            raw, _ = self._post_raw(
                url,
                json.dumps(body, ensure_ascii=False).encode("utf-8"),
                self._headers(profile, active_secret or "", "application/json"),
                timeout,
            )
            payload = json.loads(raw)
            data_rows = payload.get("data") or []
            vectors = [row.get("embedding") for row in data_rows if isinstance(row, dict)]
            dim = len(vectors[0]) if vectors and isinstance(vectors[0], list) else 0
            out_path = output_dir / f"{request_id}.embeddings.json"
            _atomic_write_bytes(
                out_path,
                json.dumps({"model": model, "dimensions": dim, "vectors": vectors}, ensure_ascii=False).encode("utf-8"),
            )
            return {
                "output_text": None,
                "output_artifacts": [_artifact_record(out_path)],
                "usage": _usage_from_payload(payload),
                "estimated_cost_usd": None,
                "metadata": {"vector_count": len(vectors), "dimensions": dim},
            }

        if protocol == "image_generations":
            body = {"model": model, "prompt": instruction, "n": 1}
            raw, _ = self._post_raw(
                url,
                json.dumps(body, ensure_ascii=False).encode("utf-8"),
                self._headers(profile, active_secret or "", "application/json"),
                timeout,
            )
            payload = json.loads(raw)
            b64_data = str(payload["data"][0]["b64_json"])
            out_path = output_dir / f"{request_id}.png"
            _atomic_write_bytes(out_path, base64.b64decode(b64_data))
            return {
                "output_text": None,
                "output_artifacts": [_artifact_record(out_path)],
                "usage": _usage_from_payload(payload),
                "estimated_cost_usd": None,
                "metadata": {},
            }

        if protocol == "gemini_image":
            parts: list[dict[str, Any]] = [{"text": instruction}]
            for art in artifacts:
                mime = sniff_multimodal_mime(art)
                parts.append(
                    {
                        "inlineData": {
                            "mimeType": mime,
                            "data": base64.b64encode(art.read_bytes()).decode("ascii"),
                        }
                    }
                )
            body = {"contents": [{"role": "user", "parts": parts}]}
            raw, _ = self._post_raw(
                url,
                json.dumps(body, ensure_ascii=False).encode("utf-8"),
                self._headers(profile, active_secret or "", "application/json"),
                timeout,
            )
            payload = json.loads(raw)
            inline_b64 = None
            for cand in payload.get("candidates") or []:
                for part in (cand.get("content") or {}).get("parts") or []:
                    inline = part.get("inlineData") or part.get("inline_data")
                    if isinstance(inline, dict) and inline.get("data"):
                        inline_b64 = str(inline["data"])
                        break
                if inline_b64:
                    break
            if not inline_b64:
                raise ValueError("gemini_image response contained no inline image data")
            out_path = output_dir / f"{request_id}.png"
            _atomic_write_bytes(out_path, base64.b64decode(inline_b64))
            return {
                "output_text": None,
                "output_artifacts": [_artifact_record(out_path)],
                "usage": _usage_from_payload(payload),
                "estimated_cost_usd": None,
                "metadata": {},
            }

        raise ValueError(f"unsupported multimodal protocol: {protocol}")


def _build_envelope(
    *,
    ok: bool,
    status: str,
    exit_code: int,
    dispatch_target: str | None,
    request_id: str | None,
    consumer_id: str,
    task: str,
    capability: str,
    provider_id: str | None = None,
    preset_id: str | None = None,
    model: str | None = None,
    protocol: str | None = None,
    latency_ms: int = 0,
    usage: dict[str, Any] | None = None,
    cost: dict[str, Any] | None = None,
    error_class: str | None = None,
    error_message: str | None = None,
    retryable: bool = False,
    output_text: str | None = None,
    output_artifacts: list[dict[str, Any]] | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "schema": CAPABILITY_RESULT_SCHEMA_V2,
        "ok": ok,
        "status": status,
        "exit_code": exit_code,
        "dispatch_target": dispatch_target,
        "request_id": request_id,
        "consumer_id": consumer_id,
        "task": task,
        "capability": capability,
        "provider_id": provider_id,
        "preset_id": preset_id,
        "model": model,
        "protocol": protocol,
        "latency_ms": latency_ms,
        "usage": usage or {"status": "unknown", "prompt_tokens": None, "completion_tokens": None, "total_tokens": None},
        "cost": cost or {"status": "unknown", "estimated_usd": None, "reserved_ceiling_usd": None},
        "error_class": error_class,
        "error_message": error_message,
        "retryable": retryable,
        "output_text": output_text,
        "output_artifacts": output_artifacts or [],
        "metadata": metadata or {},
        "redacted_audit": {
            "input_content_logged": False,
            "secret_logged": False,
            "automatic_fallback_used": False,
            "automatic_retry_used": False,
        },
    }
    jsonschema.validate(result, _schema("capability-execution-result.v2.schema.json"))
    assert_secretless(result)
    return result


def execute_capability_via_router(
    *,
    capability: str,
    consumer_id: str,
    task: str,
    instruction: str,
    artifacts: Iterable[str | Path] = (),
    output_dir: str | Path,
    state_dir: Path | None = None,
    routing_store: CapabilityRoutingStore | None = None,
    profile_store: UniversalProfileStore | None = None,
    secret_store: SecretStore | None = None,
    data_type: str = "public_input",
    privacy_tier: str = "public",
    biometric_data: bool = False,
    host_agent_available: bool = True,
    strict_local: bool = False,
    allow_cloud_override: bool = False,
    override_mode: str | None = None,
    authorized: bool = False,
    max_cost_usd: float | None = None,
    request_id: str | None = None,
    expected_output_schema: dict[str, Any] | None = None,
    transport: MultimodalHttpTransport | None = None,
    ledger_path: str | Path | None = None,
) -> dict[str, Any]:
    if capability not in UNIVERSAL_CAPABILITIES:
        raise ValueError(f"unsupported capability: {capability}")
    out_dir = Path(output_dir).expanduser().resolve()
    artifact_paths = [Path(p).expanduser().resolve() for p in artifacts]
    req_id = request_id or f"mpg-{capability}-{uuid.uuid4().hex[:12]}"

    r_store = routing_store or CapabilityRoutingStore(state_dir)
    p_store = profile_store or UniversalProfileStore(r_store.state_dir)
    s_store = secret_store
    if s_store is None:
        try:
            from .secrets import KeyringSecretStore

            s_store = KeyringSecretStore()
        except Exception:
            s_store = None

    decision = resolve_capability_route(
        capability,
        routing_store=r_store,
        profile_store=p_store,
        secret_store=s_store,
        data_type=data_type,
        privacy_tier=privacy_tier,
        biometric_data=biometric_data,
        host_agent_available=host_agent_available,
        strict_local=strict_local,
        allow_cloud_override=allow_cloud_override,
        override_mode=override_mode,
        authorized=authorized,
        max_cost_usd=max_cost_usd,
    )
    target = decision.get("dispatch_target")

    def build_result(*, metadata: dict[str, Any] | None = None, **fields: Any) -> dict[str, Any]:
        result_metadata = dict(metadata or {})
        if decision.get("local_first_recommended"):
            result_metadata["local_first_recommended"] = True
            result_metadata["privacy_advisory"] = decision["privacy_advisory"]
        return _build_envelope(metadata=result_metadata, **fields)

    if decision["status"] != "ready":
        return build_result(
            ok=False,
            status=decision["status"],
            exit_code=int(decision.get("exit_code", 2)),
            dispatch_target=None,
            request_id=req_id,
            consumer_id=consumer_id,
            task=task,
            capability=capability,
            provider_id=decision.get("provider_id"),
            preset_id=decision.get("preset_id"),
            error_class=decision.get("reason") or "routing_blocked",
            error_message=decision.get("detail") or decision.get("reason") or "routing blocked",
            metadata={"recommended_providers": decision.get("recommended_providers", [])},
        )

    if target == "host_agent":
        handoff = prepare_host_handoff(
            consumer_id=consumer_id,
            task=task,
            capability=capability,
            instruction=instruction,
            input_artifacts=artifact_paths,
            output_dir=out_dir,
            expected_output_schema=expected_output_schema,
            privacy_tier=decision["privacy_tier"],
            allow_cloud_override=decision["cloud_override_active"],
        )
        host_meta: dict[str, Any] = {
            "handoff_id": handoff["handoff_id"],
            "packet_path": handoff["packet_path"],
            "packet_sha256": handoff["packet_sha256"],
        }
        if decision["cloud_override_active"]:
            host_meta["cloud_override_used"] = True
        return build_result(
            ok=False,
            status="awaiting_host_agent",
            exit_code=EXIT_AWAITING_HOST_AGENT,
            dispatch_target="host_agent",
            request_id=req_id,
            consumer_id=consumer_id,
            task=task,
            capability=capability,
            metadata=host_meta,
        )

    if target == "local":
        return build_result(
            ok=True,
            status="delegate_local",
            exit_code=0,
            dispatch_target="local",
            request_id=req_id,
            consumer_id=consumer_id,
            task=task,
            capability=capability,
            metadata={"local_adapter_id": decision.get("local_adapter_id")},
        )

    # online_api path
    profile = decision["profile"]
    limits = decision["limits"]
    if not authorized:
        return build_result(
            ok=False,
            status="blocked",
            exit_code=2,
            dispatch_target="online_api",
            request_id=req_id,
            consumer_id=consumer_id,
            task=task,
            capability=capability,
            provider_id=profile["provider_id"],
            preset_id=profile["provenance"]["preset_id"],
            model=profile["model"],
            protocol=profile["protocol"],
            error_class="authorization_required",
            error_message="saving a provider key does not authorize remote calls; pass authorized=True explicitly",
        )

    ceiling = float(max_cost_usd if max_cost_usd is not None else limits["max_cost_usd_per_call"])
    if not math.isfinite(ceiling) or ceiling <= 0:
        return build_result(
            ok=False,
            status="blocked",
            exit_code=2,
            dispatch_target="online_api",
            request_id=req_id,
            consumer_id=consumer_id,
            task=task,
            capability=capability,
            provider_id=profile["provider_id"],
            preset_id=profile["provenance"]["preset_id"],
            model=profile["model"],
            protocol=profile["protocol"],
            error_class="invalid_cost_ceiling",
            error_message="online execution requires a finite, positive max_cost_usd ceiling",
        )
    slot_cap = float(limits["max_cost_usd_per_call"])
    if slot_cap > 0 and ceiling > slot_cap + 1e-12:
        return build_result(
            ok=False,
            status="blocked",
            exit_code=2,
            dispatch_target="online_api",
            request_id=req_id,
            consumer_id=consumer_id,
            task=task,
            capability=capability,
            provider_id=profile["provider_id"],
            preset_id=profile["provenance"]["preset_id"],
            model=profile["model"],
            protocol=profile["protocol"],
            error_class="cost_limit_exceeded",
            error_message="max_cost_usd exceeds the configured slot max_cost_usd_per_call",
        )

    secret = _resolve_universal_secret(profile["auth_ref"], s_store)
    if not secret:
        return build_result(
            ok=False,
            status="needs_configuration",
            exit_code=2,
            dispatch_target=None,
            request_id=req_id,
            consumer_id=consumer_id,
            task=task,
            capability=capability,
            provider_id=profile["provider_id"],
            preset_id=profile["provenance"]["preset_id"],
            error_class="credential_missing",
            error_message="stored credential is missing for selected provider",
        )

    effective_ledger = Path(ledger_path) if ledger_path is not None else (out_dir / "router-ledger.json")
    scope_hash = sha256_json(
        {
            "consumer_id": consumer_id,
            "capability": capability,
            "data_type": data_type,
            "routing_revision": decision["routing_revision"],
        }
    )
    configured_budget = limits["daily_budget_usd"]
    daily_budget = float(configured_budget) if configured_budget is not None else ceiling
    try:
        if daily_budget == 0:
            raise ReservationError("daily budget is zero")
        reserve_execution(
            effective_ledger,
            request_id=req_id,
            consent_hash=scope_hash,
            max_calls=max(1, int(profile["cost_limits"]["max_calls"])),
            max_cost_usd=daily_budget,
            estimated_cost_usd=ceiling,
        )
    except ReservationError as exc:
        err_cls = "request_replay" if "replay" in str(exc) else "cost_limit_exceeded"
        return build_result(
            ok=False,
            status="blocked",
            exit_code=2,
            dispatch_target="online_api",
            request_id=req_id,
            consumer_id=consumer_id,
            task=task,
            capability=capability,
            provider_id=profile["provider_id"],
            preset_id=profile["provenance"]["preset_id"],
            model=profile["model"],
            protocol=profile["protocol"],
            error_class=err_cls,
            error_message=str(exc),
        )

    active_transport = transport or MultimodalHttpTransport()
    started = time.perf_counter()
    try:
        response = active_transport.execute(
            profile=profile,
            capability=capability,
            instruction=instruction,
            artifacts=artifact_paths,
            output_dir=out_dir,
            request_id=req_id,
            secret=secret,
        )
        out_text = response.get("output_text")
        if isinstance(out_text, str):
            out_text = out_text.replace(secret, "[REDACTED]")
        actual_cost = response.get("estimated_cost_usd")
        cost_exceeded = actual_cost is not None and float(actual_cost) > ceiling
        online_meta = dict(response.get("metadata") or {})
        if decision.get("cloud_override_active"):
            online_meta["cloud_override_used"] = True
        result = build_result(
            ok=not cost_exceeded,
            status="failed" if cost_exceeded else "completed",
            exit_code=2 if cost_exceeded else 0,
            dispatch_target="online_api",
            request_id=req_id,
            consumer_id=consumer_id,
            task=task,
            capability=capability,
            provider_id=profile["provider_id"],
            preset_id=profile["provenance"]["preset_id"],
            model=profile["model"],
            protocol=profile["protocol"],
            latency_ms=round((time.perf_counter() - started) * 1000),
            usage=response.get("usage"),
            cost={
                "status": "reported" if actual_cost is not None else "unknown",
                "estimated_usd": actual_cost,
                "reserved_ceiling_usd": ceiling,
            },
            error_class="cost_limit_exceeded" if cost_exceeded else None,
            error_message="reported provider cost exceeded ceiling" if cost_exceeded else None,
            output_text=None if cost_exceeded else out_text,
            output_artifacts=[] if cost_exceeded else list(response.get("output_artifacts") or []),
            metadata=online_meta,
        )
    except Exception as exc:
        err_cls, retryable, message = _normalize_error(exc)
        result = build_result(
            ok=False,
            status="failed",
            exit_code=2,
            dispatch_target="online_api",
            request_id=req_id,
            consumer_id=consumer_id,
            task=task,
            capability=capability,
            provider_id=profile["provider_id"],
            preset_id=profile["provenance"]["preset_id"],
            model=profile["model"],
            protocol=profile["protocol"],
            latency_ms=round((time.perf_counter() - started) * 1000),
            cost={"status": "unknown", "estimated_usd": None, "reserved_ceiling_usd": ceiling},
            error_class=err_cls,
            error_message=message,
            retryable=retryable,
            metadata=exc.metadata if isinstance(exc, _ImageStageError) else None,
        )

    finalize_execution(
        effective_ledger,
        request_id=req_id,
        status=result["status"],
        result=result,
    )
    return result


__all__ = [
    "CAPABILITY_RESULT_SCHEMA_V2",
    "MultimodalHttpTransport",
    "execute_capability_via_router",
]
