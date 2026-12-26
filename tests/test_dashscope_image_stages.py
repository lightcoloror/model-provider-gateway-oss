import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock, patch

from model_provider_gateway import multimodal_execution as mpg


class StubResponse(io.BytesIO):
    status = 200


class DashScopeStages(unittest.TestCase):
    def run_case(self, case, failure=None, kind=None, statuses=(200, 200), timeout=12):
        profile = dict(provider_id="dashscope", protocol="dashscope_image", provenance={"preset_id": "synthetic"},
                       model="synthetic", timeout_seconds=timeout, provider_options={}, auth_ref="stub",
                       cost_limits={"max_calls": 1}, base_url="https://example.invalid", endpoint_path="/image")
        route = dict(status="ready", dispatch_target="online_api", profile=profile, routing_revision=1,
                     limits={"max_cost_usd_per_call": 1, "daily_budget_usd": 1})
        url = "https://dashscope-result-sh.oss-cn-shanghai.aliyuncs.com/image.png?private-marker"
        if case == "accelerated":
            url = "https://dashscope-7c2c.oss-accelerate.aliyuncs.com/image.png?private-marker"
        elif case == "regional":
            url = "https://DashScope-A717.oss-cn-shanghai.aliyuncs.com:443/image.png?private-marker"
        elif case == "untrusted":
            url = (
                "https://private-user:private-password@example.invalid:8443/private-marker"
                "?Signature=private-signature&SecurityToken=private-token#private-fragment"
            )
        payload = {"output": {"choices": [{"message": {"content": [{"image": url}]}}]}}
        png = b"\x89PNG\r\n\x1a\nstub"
        generation = StubResponse(json.dumps(payload).encode())
        download = StubResponse(png)
        if case == "missing":
            generation = StubResponse(b"{}")
        elif case == "invalid":
            download = StubResponse(b"invalid")
        elif case == "oversized":
            download = StubResponse(png * 4)
        elif case == "wrapped":
            generation = urllib.error.URLError(TimeoutError("private-marker"))
        elif case == "string":
            generation = urllib.error.URLError("timed out")
        elif case == "read":
            download.read = Mock(side_effect=urllib.error.URLError(TimeoutError("private-marker")))
        elif case == "reject":
            generation = urllib.error.HTTPError(url, 429, "private-marker", {}, io.BytesIO())
        elif case == "denied":
            download = urllib.error.HTTPError(url, 403, "private-marker", {}, io.BytesIO())
        opener = Mock()
        opener.open.side_effect = [generation, download]
        output_dir = tempfile.TemporaryDirectory(prefix="mpg-image-stages-")
        self.addCleanup(output_dir.cleanup)
        out = Path(output_dir.name)
        with (
            patch.object(mpg, "resolve_capability_route", return_value=route),
            patch.object(mpg, "_resolve_universal_secret", return_value="synthetic-only"),
            patch.object(mpg, "reserve_execution"),
            patch.object(mpg, "finalize_execution") as finalize,
            patch.object(mpg, "_MAX_GENERATED_IMAGE_BYTES", 32),
            patch.object(mpg.urllib.request, "build_opener", return_value=opener),
            patch.object(mpg, "time") as clock,
            patch("socket.socket", side_effect=AssertionError("network forbidden")),
        ):
            clock.perf_counter.side_effect = [0, 1, 1.25, 2, 2.5, 3, 3.75, 4]
            result = mpg.execute_capability_via_router(
                capability="image_gen", task="stage-test", consumer_id="offline", instruction="test",
                output_dir=out, request_id="fixture", authorized=True,
                routing_store=object(), profile_store=object(), secret_store=object(),
            )
        finalize.assert_called_once()
        self.assertEqual(finalize.call_args.kwargs["result"], result)
        self.assertEqual(result["ok"], failure is None, result)
        self.assertEqual(result["error_class"], kind)
        self.assertEqual(result["retryable"], kind in ("timeout", "rate_limited"))
        self.assertEqual(result["metadata"].get("failed_stage"), failure)
        stages = result["metadata"]["image_stages"]
        expected = ["generation", "oss_download", "validation"]
        if failure:
            expected = expected[:expected.index(failure) + 1]
            self.assertIn(failure, result["error_message"])
            self.assertFalse(result["output_artifacts"])
            self.assertFalse((out / "fixture.png").exists())
        else:
            self.assertEqual((out / "fixture.png").read_bytes(), png)
        self.assertEqual(list(stages), expected)
        self.assertEqual([s["elapsed_ms"] for s in stages.values()], [250, 500, 750][:len(expected)])
        self.assertEqual(tuple(s.get("http_status") for s in list(stages.values())[:2]), statuses)
        expected_timeouts = [max(timeout, 60)]
        if case != "untrusted" and len(expected) > 1:
            expected_timeouts.append(timeout)
        self.assertEqual([c.kwargs["timeout"] for c in opener.open.call_args_list], expected_timeouts)
        if opener.open.call_count == 2:
            self.assertEqual(opener.open.call_args_list[1].args, (url,))
        if case == "untrusted":
            self.assertEqual(stages["oss_download"]["blocked_host"], "https://example.invalid")
        else:
            self.assertNotIn("blocked_host", stages.get("oss_download", {}))
        for marker in (
            "private-marker", "synthetic-only", "aliyuncs.com", "private-user", "private-password",
            "8443", "Signature", "SecurityToken", "private-signature", "private-token", "private-fragment",
        ):
            self.assertNotIn(marker, json.dumps(result))

    def test_success(self):
        self.run_case("normal")

    def test_accelerated_oss(self):
        self.run_case("accelerated")

    def test_regional_oss(self):
        self.run_case("regional")

    def test_preserve_long_timeout(self):
        self.run_case("long", timeout=120)

    def test_generation_timeout(self):
        self.run_case("wrapped", "generation", "timeout", (None,))

    def test_string_timeout(self):
        self.run_case("string", "generation", "timeout", (None,))

    def test_generation_http_error(self):
        self.run_case("reject", "generation", "rate_limited", (429,))

    def test_missing_url(self):
        self.run_case("missing", "generation", "transport_error", (200,))

    def test_oss_http_error(self):
        self.run_case("denied", "oss_download", "provider_client_error", (200, 403))

    def test_oss_read_timeout(self):
        self.run_case("read", "oss_download", "timeout")

    def test_untrusted_oss(self):
        self.run_case("untrusted", "oss_download", "transport_error", (200, None))

    def test_invalid_png(self):
        self.run_case("invalid", "validation", "invalid_image")

    def test_oversized_png(self):
        self.run_case("oversized", "validation", "invalid_image")
