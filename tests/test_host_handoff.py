from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta
from pathlib import Path

import jsonschema
import pytest

from model_provider_gateway.host_handoff import (
    EXIT_AWAITING_HOST_AGENT,
    prepare_host_handoff,
    submit_host_handoff,
)

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def test_text_handoff_prepare_and_submit_with_schema(tmp_path: Path) -> None:
    doc = tmp_path / "draft.txt"
    doc.write_text("synthetic note", encoding="utf-8")
    out_dir = tmp_path / "handoff"
    schema = {
        "type": "object",
        "required": ["summary"],
        "additionalProperties": False,
        "properties": {"summary": {"type": "string", "minLength": 1}},
    }

    prep = prepare_host_handoff(
        consumer_id="content_studio",
        task="rewrite",
        capability="text",
        instruction="Summarize draft",
        input_artifacts=[doc],
        output_dir=out_dir,
        expected_output_schema=schema,
        privacy_tier="synthetic",
    )
    assert prep["status"] == "awaiting_host_agent"
    assert prep["exit_code"] == EXIT_AWAITING_HOST_AGENT
    assert Path(prep["packet_path"]).is_file()

    with pytest.raises(jsonschema.ValidationError):
        submit_host_handoff(
            packet_path=prep["packet_path"],
            output_dir=out_dir,
            result_data={"wrong_key": 123},
        )

    sub = submit_host_handoff(
        packet_path=prep["packet_path"],
        output_dir=out_dir,
        result_data={"summary": "ok"},
        host_agent_id="antigravity",
    )
    assert sub["ok"] is True
    assert sub["status"] == "completed"
    assert sub["packet_sha256"] == prep["packet_sha256"]
    assert Path(sub["submission_path"]).is_file()


def test_image_gen_handoff_accepts_output_file_artifacts(tmp_path: Path) -> None:
    out_dir = tmp_path / "img_handoff"
    prep = prepare_host_handoff(
        consumer_id="smcs",
        task="cover_generate",
        capability="image_gen",
        instruction="Generate clean text-free cover",
        output_dir=out_dir,
        privacy_tier="public",
    )
    png = tmp_path / "cover.png"
    png.write_bytes(PNG_1X1)
    sub = submit_host_handoff(
        packet_path=prep["packet_path"],
        output_dir=out_dir,
        output_files=[png],
        host_agent_id="codex",
    )
    assert sub["ok"] is True
    assert sub["output_artifacts"][0]["mime_type"] == "image/png"


def test_handoff_blocks_sensitive_drift_and_expiry(tmp_path: Path) -> None:
    doc = tmp_path / "sample.txt"
    doc.write_text("original", encoding="utf-8")
    with pytest.raises(ValueError, match="sensitive"):
        prepare_host_handoff(
            consumer_id="vkp",
            task="text",
            capability="text",
            instruction="test",
            input_artifacts=[doc],
            output_dir=tmp_path / "blocked",
            privacy_tier="sensitive",
        )

    prep = prepare_host_handoff(
        consumer_id="vkp",
        task="text",
        capability="text",
        instruction="test",
        input_artifacts=[doc],
        output_dir=tmp_path / "ok",
    )
    with pytest.raises(ValueError, match="expired"):
        submit_host_handoff(
            packet_path=prep["packet_path"],
            output_dir=tmp_path / "ok",
            result_data={"summary": "late"},
            now=datetime.now(UTC) + timedelta(hours=2),
        )

    doc.write_text("tampered", encoding="utf-8")
    with pytest.raises(ValueError, match="drifted"):
        submit_host_handoff(
            packet_path=prep["packet_path"],
            output_dir=tmp_path / "ok",
            result_data={"summary": "bad"},
        )


def test_handoff_sensitive_explicit_cloud_override(tmp_path: Path) -> None:
    doc = tmp_path / "sample.txt"
    doc.write_text("explicit opt-in", encoding="utf-8")
    prep = prepare_host_handoff(
        consumer_id="vkp",
        task="text",
        capability="text",
        instruction="test override",
        input_artifacts=[doc],
        output_dir=tmp_path / "override",
        privacy_tier="sensitive",
        allow_cloud_override=True,
    )
    assert prep["status"] == "awaiting_host_agent"
    assert prep["exit_code"] == EXIT_AWAITING_HOST_AGENT
    assert prep["packet"]["privacy_tier"] == "sensitive"
    assert prep["packet"]["cloud_override_approved"] is True
    sub = submit_host_handoff(
        packet_path=prep["packet_path"],
        output_dir=tmp_path / "override",
        result_data={"summary": "ok"},
        host_agent_id="antigravity",
    )
    assert sub["ok"] is True
