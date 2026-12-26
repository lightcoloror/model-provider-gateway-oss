"""Ephemeral loopback-only OpenAI-compatible stub used by tests and CLI smoke."""

from __future__ import annotations

import base64
import json
import struct
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

_MOCK_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _minimal_wav_bytes() -> bytes:
    """Return a valid 1-sample silent 16kHz mono PCM WAV payload."""
    sample_rate = 16000
    num_channels = 1
    bits_per_sample = 16
    data = b"\x00\x00"
    byte_rate = sample_rate * num_channels * bits_per_sample // 8
    block_align = num_channels * bits_per_sample // 8
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + len(data),
        b"WAVE",
        b"fmt ",
        16,
        1,
        num_channels,
        sample_rate,
        byte_rate,
        block_align,
        bits_per_sample,
        b"data",
        len(data),
    )
    return header + data


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return

    def do_GET(self) -> None:
        if self.path == "/mock-dashscope-result.png" and not self.headers.get("Authorization"):
            self._bytes(200, base64.b64decode(_MOCK_PNG_B64), "image/png")
            return
        if self.path == "/health":
            self._json(200, {"ok": True, "status": "ready"})
            return
        if self.path.startswith("/v1/transcript/"):
            server_status = int(getattr(self.server, "response_status", 200))
            if server_status == 429:
                self._json(429, {"error": {"type": "rate_limit", "message": "synthetic 429"}})
                return
            if server_status >= 500:
                self._json(server_status, {"error": {"type": "server_error", "message": "synthetic 5xx"}})
                return
            if 400 <= server_status < 500:
                self._json(server_status, {"error": {"type": "client_error", "message": "synthetic 4xx"}})
                return
            auth = self.headers.get("Authorization") or ""
            if not auth or auth.startswith("Bearer "):
                self._json(401, {"error": {"type": "auth_error", "message": "raw Authorization header required"}})
                return
            tid = self.path.removeprefix("/v1/transcript/")
            jobs: dict[str, dict[str, int]] = getattr(self.server, "assemblyai_jobs", {})
            job = jobs.get(tid)
            if job is None:
                self._json(404, {"error": {"type": "not_found"}})
                return
            job["polls"] += 1
            if job["polls"] == 1:
                self._json(200, {"id": tid, "status": "processing"})
                return
            if getattr(self.server, "assemblyai_error", False):
                self._json(200, {"id": tid, "status": "error", "error": "synthetic assemblyai error"})
                return
            self._json(
                200,
                {
                    "id": tid,
                    "status": "completed",
                    "text": "mock assemblyai transcript",
                    "audio_duration": 1.2,
                },
            )
            return
        self._json(404, {"error": {"type": "not_found"}})

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length > 0 else b""
        content_type = (self.headers.get("Content-Type") or "").lower()
        body: dict[str, Any] = {}
        if "multipart/form-data" not in content_type and raw:
            stripped = raw.lstrip()
            if "application/json" in content_type or stripped.startswith(b"{"):
                with suppress(json.JSONDecodeError, UnicodeDecodeError):
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        body = parsed
        server_status = int(getattr(self.server, "response_status", 200))
        server_delay = float(getattr(self.server, "response_delay_seconds", 0.0))
        trigger = str(body.get("mock_trigger") or "")
        if trigger == "429" or server_status == 429:
            self._json(429, {"error": {"type": "rate_limit", "message": "synthetic 429"}})
            return
        if trigger == "500" or server_status >= 500:
            self._json(
                server_status if server_status >= 500 else 500,
                {"error": {"type": "server_error", "message": "synthetic 5xx"}},
            )
            return
        if 400 <= server_status < 500:
            self._json(server_status, {"error": {"type": "client_error", "message": "synthetic 4xx"}})
            return
        if trigger == "timeout":
            server_delay = max(server_delay, 0.25)
        if server_delay:
            time.sleep(server_delay)
        if self.path == "/v1/chat/completions":
            if body.get("model") == "qwen3-asr-flash":
                message = (body.get("messages") or [{}])[-1]
                parts = message.get("content") or []
                item = parts[0] if isinstance(parts, list) and len(parts) == 1 else {}
                audio_url = (item.get("input_audio") or {}).get("data", "")
                if (
                    message.get("role") != "user" or item.get("type") != "input_audio"
                    or not audio_url.startswith("data:audio/") or body.get("stream") is not False
                ):
                    self._json(400, {"error": {"type": "invalid_input_audio"}})
                    return
                self._json(200, {"choices": [{"message": {"content": "mock native transcript"},
                                              "finish_reason": "stop"}]})
                return
            messages = body.get("messages") or []
            user_content = messages[0].get("content") if messages else ""
            is_vision = isinstance(user_content, list) and any(
                item.get("type") == "image_url" for item in user_content if isinstance(item, dict)
            )
            self._json(
                200,
                {
                    "id": "mock-chat-1",
                    "object": "chat.completion",
                    "model": body.get("model", "mock-model"),
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": "mock-vision-ok" if is_vision else "mock-ok",
                            },
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                },
            )
            return
        if self.path == "/v1/responses":
            auth = self.headers.get("Authorization") or ""
            if not auth.startswith("Bearer "):
                self._json(401, {"error": {"type": "auth_error", "message": "Bearer token required"}})
                return
            if "input" not in body:
                self._json(400, {"error": {"type": "invalid_request", "message": "input is required"}})
                return
            raw_input = body.get("input")
            is_vision = isinstance(raw_input, list) and any(
                isinstance(block, dict) and block.get("type") == "input_image"
                for msg in raw_input
                if isinstance(msg, dict) and isinstance(msg.get("content"), list)
                for block in msg["content"]
            )
            text = "mock-vision-ok" if is_vision else "mock-responses-ok"
            resp_payload: dict[str, Any] = {
                "id": "resp_mock_1",
                "object": "response",
                "status": "completed",
                "model": body.get("model", "mock-model"),
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": text}],
                    }
                ],
                "usage": {"input_tokens": 4, "output_tokens": 2, "total_tokens": 6},
            }
            if not getattr(self.server, "responses_omit_output_text", False):
                resp_payload["output_text"] = text
            self._json(200, resp_payload)
            return
        if self.path == "/v1/messages":
            if (
                not self.headers.get("x-api-key")
                or not self.headers.get("anthropic-version")
                or self.headers.get("Authorization")
            ):
                self._json(
                    401,
                    {
                        "error": {
                            "type": "auth_error",
                            "message": "x-api-key and anthropic-version required without Authorization",
                        }
                    },
                )
                return
            max_tokens = body.get("max_tokens")
            if not isinstance(max_tokens, int) or max_tokens <= 0:
                self._json(400, {"error": {"type": "invalid_request", "message": "positive max_tokens required"}})
                return
            messages = body.get("messages") or []
            user_content = messages[0].get("content") if messages else ""
            is_vision = isinstance(user_content, list) and any(
                isinstance(item, dict) and item.get("type") == "image" for item in user_content
            )
            text = "mock-vision-ok" if is_vision else "mock-anthropic-ok"
            self._json(
                200,
                {
                    "id": "msg_mock_1",
                    "type": "message",
                    "role": "assistant",
                    "model": body.get("model", "mock-model"),
                    "content": [{"type": "text", "text": text}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 3, "output_tokens": 2},
                },
            )
            return
        if self.path == "/v1/upload":
            auth = self.headers.get("Authorization") or ""
            if not auth or auth.startswith("Bearer "):
                self._json(401, {"error": {"type": "auth_error", "message": "raw Authorization header required"}})
                return
            if not raw:
                self._json(400, {"error": {"type": "invalid_request", "message": "empty upload body"}})
                return
            self._json(200, {"upload_url": f"http://127.0.0.1:{self.server.server_port}/v1/uploaded/mock-audio-1"})
            return
        if self.path == "/v1/transcript":
            auth = self.headers.get("Authorization") or ""
            if not auth or auth.startswith("Bearer "):
                self._json(401, {"error": {"type": "auth_error", "message": "raw Authorization header required"}})
                return
            if not body.get("audio_url"):
                self._json(400, {"error": {"type": "invalid_request", "message": "audio_url is required"}})
                return
            jobs = getattr(self.server, "assemblyai_jobs", {})
            jobs["mock-aai-1"] = {"polls": 0}
            self.server.assemblyai_jobs = jobs  # type: ignore[attr-defined]
            self._json(200, {"id": "mock-aai-1", "status": "queued"})
            return
        if self.path == "/v1/audio/transcriptions":
            self._json(200, {"text": "mock transcript", "model": body.get("model", "mock-asr")})
            return
        if self.path == "/v1/ocr":
            self._json(
                200,
                {
                    "pages": [{"index": 0, "markdown": "mock-ocr-ok"}],
                    "model": body.get("model", "mock-ocr"),
                },
            )
            return
        if self.path == "/v1/audio/speech":
            self._bytes(200, _minimal_wav_bytes(), "audio/wav")
            return
        if self.path == "/v1/t2a_v2":
            if (
                body.get("model") != "speech-02-hd" or not body.get("text")
                or body.get("stream") is not False or body.get("output_format") != "hex"
                or (body.get("voice_setting") or {}).get("voice_id") != "male-qn-qingse"
                or (body.get("audio_setting") or {}).get("format") != "wav"
            ):
                self._json(400, {"error": {"type": "invalid_minimax_speech_request"}})
                return
            self._json(200, {"base_resp": {"status_code": 0}, "data": {"audio": _minimal_wav_bytes().hex()}})
            return
        if self.path == "/api/v1/services/aigc/multimodal-generation/generation":
            messages = (body.get("input") or {}).get("messages") or [{}]
            parts = messages[0].get("content") or [{}]
            if not parts[-1].get("text") or (body.get("parameters") or {}).get("n") != 1:
                self._json(400, {"code": "InvalidParameter"})
                return
            image = f"http://127.0.0.1:{self.server.server_port}/mock-dashscope-result.png"
            self._json(200, {"output": {"choices": [
                {"message": {"content": [{"text": "mock description"}]}},
                {"message": {"content": [{"image": image}]}},
            ]}})
            return
        if self.path == "/v1/embeddings":
            self._json(
                200,
                {
                    "object": "list",
                    "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2, 0.3, 0.4]}],
                    "model": body.get("model", "mock-embedding"),
                    "usage": {"prompt_tokens": 2, "total_tokens": 2},
                },
            )
            return
        if self.path == "/v1/images/generations":
            self._json(200, {"data": [{"b64_json": _MOCK_PNG_B64}]})
            return
        if self.path.startswith("/v1/models/") and self.path.endswith(":generateContent"):
            self._json(
                200,
                {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {
                                        "inlineData": {
                                            "mimeType": "image/png",
                                            "data": _MOCK_PNG_B64,
                                        }
                                    }
                                ]
                            }
                        }
                    ]
                },
            )
            return
        self._json(404, {"error": {"type": "not_found"}})

    def _json(self, status: int, value: dict[str, Any]) -> None:
        payload = json.dumps(value).encode("utf-8")
        self._bytes(status, payload, "application/json")

    def _bytes(self, status: int, payload: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        with suppress(BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            self.wfile.write(payload)


@contextmanager
def mock_cosyvoice_server(*, fail_task: bool = False) -> Iterator[str]:
    from websockets.sync.server import serve

    def handle(socket: Any) -> None:
        assert socket.request.path == "/api-ws/v1/inference"
        assert socket.request.headers["Authorization"] == "Bearer synthetic-loopback-only"
        start = json.loads(socket.recv(timeout=2))
        task_id = start["header"]["task_id"]
        assert start["header"]["action"] == "run-task"
        assert start["payload"]["model"] == "cosyvoice-v2"
        assert start["payload"]["parameters"]["voice"] == "longxiaochun_v2"

        def event(name: str) -> None:
            socket.send(json.dumps({"header": {"task_id": task_id, "event": name}}))

        if fail_task:
            event("task-failed")
            return
        event("task-started")
        text = json.loads(socket.recv(timeout=2))
        finish = json.loads(socket.recv(timeout=2))
        assert text["header"] == {"task_id": task_id, "action": "continue-task", "streaming": "duplex"}
        assert text["payload"]["input"]["text"]
        assert finish["header"] == {"task_id": task_id, "action": "finish-task", "streaming": "duplex"}
        wav = _minimal_wav_bytes()
        socket.send(wav[:20])
        event("result-generated")
        socket.send(wav[20:])
        event("task-finished")

    with serve(handle, "127.0.0.1", 0) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.socket.getsockname()[1]}"
        finally:
            server.shutdown()
            thread.join(timeout=2)


@contextmanager
def mock_server(
    *,
    status: int = 200,
    delay_seconds: float = 0.0,
    assemblyai_error: bool = False,
    responses_omit_output_text: bool = False,
) -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.response_status = status  # type: ignore[attr-defined]
    server.response_delay_seconds = delay_seconds  # type: ignore[attr-defined]
    server.assemblyai_jobs = {}  # type: ignore[attr-defined]
    server.assemblyai_error = assemblyai_error  # type: ignore[attr-defined]
    server.responses_omit_output_text = responses_omit_output_text  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def mock_smoke(*, trigger: str = "", timeout_seconds: float = 1.0) -> dict[str, Any]:
    with mock_server() as base_url:
        body = {
            "model": "mock-model",
            "messages": [{"role": "user", "content": "ping"}],
            "mock_trigger": trigger,
        }
        request = urllib.request.Request(
            f"{base_url}/v1/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
                payload = json.loads(response.read())
                return {"ok": True, "status": response.status, "content": payload["choices"][0]["message"]["content"]}
        except urllib.error.HTTPError as exc:
            payload = json.loads(exc.read())
            return {"ok": False, "status": exc.code, "error": payload["error"]["type"]}
        except TimeoutError:
            return {"ok": False, "status": "timeout", "error": "timeout"}
