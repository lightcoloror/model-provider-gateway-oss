"""Unified host-agent pause-and-submit handoff protocol (RC=11).

Reuses the VKP `AWAITING_HOST_AGENT` pattern so any calling AI Agent
(Antigravity, Codex, Claude Code, Cursor) can directly satisfy capabilities
without configuring extra provider API keys.
"""

from __future__ import annotations

import json
import mimetypes
import os
import tempfile
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from importlib import resources
from pathlib import Path
from typing import Any

import jsonschema

from .audit import assert_secretless
from .canonical import sha256_file, sha256_json, without_keys
from .capability_router import EXIT_AWAITING_HOST_AGENT
from .universal_catalog import UNIVERSAL_CAPABILITIES

HANDOFF_PACKET_SCHEMA = "model_provider_gateway.host_handoff_packet.v1"
HANDOFF_SUBMISSION_SCHEMA = "model_provider_gateway.host_handoff_submission.v1"

_TEXT_MIMES = {"application/json", "text/markdown", "text/plain"}


def _schema(name: str) -> dict[str, Any]:
    package = resources.files("model_provider_gateway.schemas")
    return json.loads(package.joinpath(name).read_text(encoding="utf-8"))


def _utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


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


def sniff_multimodal_mime(path: Path) -> str:
    """Sniff MIME type by magic bytes for text, image, PDF, and audio artifacts."""
    with path.open("rb") as handle:
        head = handle.read(32)
    if not head:
        raise ValueError(f"empty artifact is forbidden: {path.name}")
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "image/webp"
    if head.startswith(b"RIFF") and head[8:12] == b"WAVE":
        return "audio/wav"
    if head.startswith(b"%PDF-"):
        return "application/pdf"
    if head.startswith(b"ID3") or (len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0):
        return "audio/mpeg"
    if head.startswith(b"fLaC"):
        return "audio/flac"
    if head.startswith(b"OggS"):
        return "audio/ogg"
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return "audio/webm"
    if len(head) >= 8 and head[4:8] == b"ftyp":
        return "audio/mp4"
    if b"\x00" not in head:
        try:
            path.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError:
            pass
        else:
            guessed = mimetypes.guess_type(path.name)[0]
            return guessed if guessed in _TEXT_MIMES else "text/plain"
    raise ValueError(f"unsupported artifact MIME type: {path.name}")


def _describe_artifact(item: str | Path) -> dict[str, Any]:
    path = Path(item).expanduser().resolve()
    if not path.is_file():
        raise ValueError(f"artifact does not exist: {path}")
    size = path.stat().st_size
    if size < 1:
        raise ValueError(f"artifact is empty: {path.name}")
    return {
        "path": str(path),
        "sha256": sha256_file(path),
        "bytes": size,
        "mime_type": sniff_multimodal_mime(path),
    }


def _packet_digest(packet: dict[str, Any]) -> str:
    return sha256_json(without_keys(packet, "packet_sha256"))


def _submission_digest(submission: dict[str, Any]) -> str:
    return sha256_json(without_keys(submission, "submission_sha256"))


def prepare_host_handoff(
    *,
    consumer_id: str,
    task: str,
    capability: str,
    instruction: str,
    input_artifacts: Iterable[str | Path] = (),
    output_dir: str | Path,
    expected_output_schema: dict[str, Any] | None = None,
    privacy_tier: str = "public",
    allow_cloud_override: bool = False,
    ttl_seconds: int = 3600,
    handoff_id: str | None = None,
) -> dict[str, Any]:
    if capability not in UNIVERSAL_CAPABILITIES:
        raise ValueError(f"unsupported capability: {capability}")
    if privacy_tier not in {"public", "synthetic", "sensitive"}:
        raise ValueError(f"unsupported privacy_tier: {privacy_tier}")
    if privacy_tier == "sensitive" and not allow_cloud_override:
        raise ValueError(
            "sensitive inputs default to local; pass allow_cloud_override=True to opt in to cloud host_agent handoff"
        )
    if not instruction or not instruction.strip():
        raise ValueError("instruction must not be empty")
    if ttl_seconds < 1 or ttl_seconds > 86400 * 7:
        raise ValueError("ttl_seconds must be between 1 and 604800")
    if expected_output_schema is not None:
        jsonschema.Draft202012Validator.check_schema(expected_output_schema)

    artifacts = [_describe_artifact(p) for p in input_artifacts]
    now = datetime.now(UTC).replace(microsecond=0)
    packet: dict[str, Any] = {
        "schema": HANDOFF_PACKET_SCHEMA,
        "handoff_id": handoff_id or f"handoff-{uuid.uuid4().hex[:16]}",
        "consumer_id": consumer_id,
        "task": task,
        "capability": capability,
        "privacy_tier": privacy_tier,
        "instruction": instruction.strip(),
        "artifacts": artifacts,
        "expected_output_schema": expected_output_schema,
        "issued_at": now.isoformat(),
        "expires_at": (now + timedelta(seconds=ttl_seconds)).isoformat(),
    }
    if privacy_tier == "sensitive" and allow_cloud_override:
        packet["cloud_override_approved"] = True
    packet["packet_sha256"] = _packet_digest(packet)
    jsonschema.validate(packet, _schema("host-handoff-packet.v1.schema.json"))
    assert_secretless(packet)

    out_dir = Path(output_dir).expanduser().resolve()
    packet_path = out_dir / "host-handoff-packet.json"
    _atomic_write_json(packet_path, packet)
    return {
        "schema": HANDOFF_PACKET_SCHEMA,
        "status": "awaiting_host_agent",
        "exit_code": EXIT_AWAITING_HOST_AGENT,
        "handoff_id": packet["handoff_id"],
        "packet_path": str(packet_path),
        "packet_sha256": packet["packet_sha256"],
        "packet": packet,
    }


def submit_host_handoff(
    *,
    packet_path: str | Path,
    output_dir: str | Path,
    result_data: Any = None,
    output_files: Iterable[str | Path] = (),
    host_agent_id: str = "host_agent",
    verify_inputs: bool = True,
    now: datetime | None = None,
) -> dict[str, Any]:
    pkt_path = Path(packet_path).expanduser().resolve()
    packet = json.loads(pkt_path.read_text(encoding="utf-8-sig"))
    jsonschema.validate(packet, _schema("host-handoff-packet.v1.schema.json"))
    if packet["packet_sha256"] != _packet_digest(packet):
        raise ValueError("handoff packet_sha256 mismatch")
    current = now or datetime.now(UTC)
    if _utc(packet["expires_at"]) <= current:
        raise ValueError("handoff packet expired")

    if verify_inputs:
        for item in packet["artifacts"]:
            art_path = Path(item["path"])
            if (
                not art_path.is_file()
                or art_path.stat().st_size != int(item["bytes"])
                or sha256_file(art_path) != item["sha256"]
            ):
                raise ValueError(f"handoff input artifact drifted: {art_path.name}")

    expected_schema = packet.get("expected_output_schema")
    if expected_schema is not None:
        jsonschema.validate(result_data, expected_schema)

    output_artifacts = [_describe_artifact(p) for p in output_files]
    if result_data is None and not output_artifacts:
        raise ValueError("handoff submission requires result_data or output_files")

    submission: dict[str, Any] = {
        "schema": HANDOFF_SUBMISSION_SCHEMA,
        "status": "completed",
        "ok": True,
        "handoff_id": packet["handoff_id"],
        "packet_sha256": packet["packet_sha256"],
        "consumer_id": packet["consumer_id"],
        "task": packet["task"],
        "capability": packet["capability"],
        "host_agent_id": host_agent_id,
        "submitted_at": datetime.now(UTC).replace(microsecond=0).isoformat(),
        "result_data": result_data,
        "output_artifacts": output_artifacts,
    }
    submission["submission_sha256"] = _submission_digest(submission)
    jsonschema.validate(submission, _schema("host-handoff-submission.v1.schema.json"))
    assert_secretless(submission)

    out_dir = Path(output_dir).expanduser().resolve()
    submission_path = out_dir / "host-handoff-submission.json"
    _atomic_write_json(submission_path, submission)
    return {
        **submission,
        "submission_path": str(submission_path),
    }


__all__ = [
    "EXIT_AWAITING_HOST_AGENT",
    "HANDOFF_PACKET_SCHEMA",
    "HANDOFF_SUBMISSION_SCHEMA",
    "prepare_host_handoff",
    "sniff_multimodal_mime",
    "submit_host_handoff",
]
