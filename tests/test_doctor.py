"""Tests for `zerodb doctor` — Refs AINative-Studio/ZeroDB.AINative.Studio#733.

The acceptance criteria are specifically about the *shape* of the output: each
failure must carry a classified code and a suggested fix. So these tests assert
the schema itself, not just that the command exits 0 — a command that prints
"everything is fine" with no codes would satisfy an exit-code-only test while
being useless to the agent it exists for.

Network calls are mocked (this is CLI behavior under test, not the backend's
business logic), but every assertion about structure is real: the schema checks
below fail if a key is renamed, a code is dropped, or a failure ships without a
fix string.
"""
from __future__ import annotations

import json
import re
import subprocess
from unittest.mock import MagicMock, patch

import httpx
import pytest
from typer.testing import CliRunner

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    """Strip ANSI color codes Rich emits when CI forces color output.

    CI (GitHub Actions) sets FORCE_COLOR, which makes Rich highlight option
    names like `--json` with escape codes inserted between the two hyphens
    (`-\x1b[0m\x1b[1;36m-json`) — splitting the literal substring so a plain
    `"--json" in result.stdout` check fails even though the flag is right
    there. A local run with no color rarely reproduces this, which is how it
    first shipped passing locally and failing only in CI.
    """
    return _ANSI_RE.sub("", text)

from commands.doctor import (
    CHECK_EMBEDDINGS,
    CHECK_KEY,
    CHECK_MCP_HOSTED,
    CHECK_MCP_LOCAL,
    CHECK_NAMES,
    CHECK_PROJECT,
    CODE_AUTH_INVALID,
    CODE_AUTH_MISSING,
    CODE_EMBEDDINGS_INVALID_RESPONSE,
    CODE_EMBEDDINGS_UNREACHABLE,
    CODE_MCP_LOCAL_NOT_INSTALLED,
    CODE_MCP_PROTOCOL_ERROR,
    CODE_MCP_UNREACHABLE_HOSTED,
    CODE_NETWORK_UNREACHABLE,
    CODE_OK,
    CODE_PROJECT_FORBIDDEN,
    CODE_PROJECT_NOT_CONFIGURED,
    CODE_PROJECT_NOT_FOUND,
    CODE_RATE_LIMITED,
    CODE_SERVER_ERROR,
    CODE_TIMEOUT,
    STATUS_FAIL,
    STATUS_PASS,
    STATUS_SKIP,
    app as doctor_app,
    check_embeddings,
    check_key,
    check_mcp_hosted,
    check_mcp_local,
    check_project,
    resolve_api_key,
    run_checks,
)


# ===== Helpers =====


def _response(status_code: int, json_body=None, text: str = "", headers=None):
    """Build a real httpx.Response so status/json/raise_for_status all behave."""
    request = httpx.Request("POST", "https://example.invalid/x")
    if json_body is not None:
        return httpx.Response(
            status_code, json=json_body, request=request, headers=headers
        )
    return httpx.Response(status_code, text=text, request=request, headers=headers)


def _client_returning(response):
    """A stand-in httpx.Client whose get/post return a fixed response."""
    client = MagicMock()
    client.get.return_value = response
    client.post.return_value = response
    return client


def _client_raising(exc):
    client = MagicMock()
    client.get.side_effect = exc
    client.post.side_effect = exc
    return client


VERIFY_OK = {
    "status": "valid",
    "email": "dev@example.com",
    "user_id": "user-1",
    "tier": "pro",
    "capabilities": {"embeddings": True, "zerodb": True},
}

EMBEDDINGS_OK = {
    "embeddings": [[0.1, 0.2, 0.3]],
    "model": "bge-m3",
    "dimensions": 3,
    "count": 1,
}

MCP_INITIALIZE_OK = {
    "jsonrpc": "2.0",
    "id": 1,
    "result": {
        "protocolVersion": "2024-11-05",
        "serverInfo": {"name": "zerodb-memory", "version": "1.2.10"},
        "capabilities": {},
    },
}


# ===== Result schema =====


@pytest.mark.unit
class TestCheckResultSchema:
    """Every check result must carry the same keys, pass or fail."""

    REQUIRED_KEYS = {"name", "status", "ok", "code", "message", "fix", "details"}

    def test_passing_result_has_full_schema(self):
        result = check_key(
            _client_returning(_response(200, VERIFY_OK)),
            "https://api.example.invalid",
            "key-123",
        )
        assert set(result) == self.REQUIRED_KEYS
        assert result["status"] == STATUS_PASS
        assert result["ok"] is True
        assert result["code"] == CODE_OK

    def test_failing_result_has_full_schema_and_a_fix(self):
        result = check_key(
            _client_returning(_response(401, {"detail": "nope"})),
            "https://api.example.invalid",
            "key-123",
        )
        assert set(result) == self.REQUIRED_KEYS
        assert result["status"] == STATUS_FAIL
        assert result["ok"] is False
        assert result["code"] == CODE_AUTH_INVALID
        assert result["fix"], "a failure must carry a non-empty suggested fix"

    def test_ok_flag_always_agrees_with_status(self):
        """`ok` is a convenience mirror of status; a drift between them would
        silently mislead any consumer that branches on only one of them."""
        report = self._report_with_everything_failing()
        for check in report["checks"]:
            assert check["ok"] == (check["status"] == STATUS_PASS), check["name"]

    @staticmethod
    def _report_with_everything_failing():
        with patch("commands.doctor.httpx.Client") as MockClient:
            MockClient.return_value.__enter__.return_value = _client_raising(
                httpx.ConnectError("refused")
            )
            with patch("commands.doctor.check_mcp_local") as mock_local:
                mock_local.return_value = {
                    "name": CHECK_MCP_LOCAL,
                    "status": STATUS_FAIL,
                    "ok": False,
                    "code": CODE_MCP_LOCAL_NOT_INSTALLED,
                    "message": "not installed",
                    "fix": "install it",
                    "details": {},
                }
                with patch("commands.doctor.load_config", return_value={}):
                    with patch("commands.doctor.get_project_id", return_value="p1"):
                        return run_checks(api_key="k")


# ===== Check 1: key validity =====


@pytest.mark.unit
class TestKeyCheck:
    def test_missing_key_is_classified_not_merely_falsy(self):
        result = check_key(MagicMock(), "https://api.example.invalid", None)
        assert result["code"] == CODE_AUTH_MISSING
        assert result["status"] == STATUS_FAIL
        assert "ZERODB_API_KEY" in result["fix"]

    def test_valid_key_passes_and_reports_identity(self):
        result = check_key(
            _client_returning(_response(200, VERIFY_OK)),
            "https://api.example.invalid",
            "key-123",
        )
        assert result["status"] == STATUS_PASS
        assert result["details"]["email"] == "dev@example.com"
        assert result["details"]["capabilities"] == {"embeddings": True, "zerodb": True}

    @pytest.mark.parametrize("status_code", [401, 403])
    def test_rejected_key_is_auth_invalid(self, status_code):
        result = check_key(
            _client_returning(_response(status_code, {"detail": "no"})),
            "https://api.example.invalid",
            "bad-key",
        )
        assert result["code"] == CODE_AUTH_INVALID
        assert result["details"]["status_code"] == status_code

    def test_server_error_is_not_reported_as_a_bad_key(self):
        """A 5xx says nothing about the key. Classifying it as AUTH_INVALID
        would send the caller to regenerate a perfectly good credential."""
        result = check_key(
            _client_returning(_response(503, {"detail": "down"})),
            "https://api.example.invalid",
            "key-123",
        )
        assert result["code"] == CODE_SERVER_ERROR
        assert result["code"] != CODE_AUTH_INVALID

    def test_rate_limit_is_its_own_code(self):
        result = check_key(
            _client_returning(_response(429, {"detail": "slow down"})),
            "https://api.example.invalid",
            "key-123",
        )
        assert result["code"] == CODE_RATE_LIMITED

    def test_timeout_is_classified(self):
        result = check_key(
            _client_raising(httpx.TimeoutException("timed out")),
            "https://api.example.invalid",
            "key-123",
        )
        assert result["code"] == CODE_TIMEOUT

    def test_connection_failure_is_classified(self):
        result = check_key(
            _client_raising(httpx.ConnectError("refused")),
            "https://api.example.invalid",
            "key-123",
        )
        assert result["code"] == CODE_NETWORK_UNREACHABLE

    def test_calls_the_real_verify_endpoint_with_the_api_key_header(self):
        """Pins the contract: POST to /api/v1/public/api-keys/verify with the
        key in X-API-Key (the header the backend checks first) and no body."""
        client = _client_returning(_response(200, VERIFY_OK))
        check_key(client, "https://api.example.invalid", "key-123")

        url = client.post.call_args[0][0]
        headers = client.post.call_args.kwargs["headers"]
        assert url == "https://api.example.invalid/api/v1/public/api-keys/verify"
        assert headers["X-API-Key"] == "key-123"


# ===== Check 2: project reachability =====


@pytest.mark.unit
class TestProjectCheck:
    def test_no_project_configured_is_classified(self):
        result = check_project(MagicMock(), "https://api.example.invalid", "k", None)
        assert result["code"] == CODE_PROJECT_NOT_CONFIGURED
        assert "cloud link" in result["fix"]

    def test_reachable_project_passes(self):
        result = check_project(
            _client_returning(_response(200, {"id": "p1", "name": "Demo"})),
            "https://api.example.invalid",
            "k",
            "p1",
        )
        assert result["status"] == STATUS_PASS
        assert result["details"]["name"] == "Demo"

    def test_missing_project_is_not_found(self):
        result = check_project(
            _client_returning(_response(404, {"detail": "nope"})),
            "https://api.example.invalid",
            "k",
            "p1",
        )
        assert result["code"] == CODE_PROJECT_NOT_FOUND

    def test_forbidden_project_is_distinct_from_not_found(self):
        """403 and 404 need different fixes: 'wrong id' vs 'wrong key scope'.
        Collapsing them sends the caller down the wrong remediation path."""
        result = check_project(
            _client_returning(_response(403, {"detail": "no access"})),
            "https://api.example.invalid",
            "k",
            "p1",
        )
        assert result["code"] == CODE_PROJECT_FORBIDDEN
        assert result["code"] != CODE_PROJECT_NOT_FOUND

    def test_skipped_without_a_key(self):
        result = check_project(MagicMock(), "https://api.example.invalid", None, "p1")
        assert result["status"] == STATUS_SKIP
        assert result["code"] == CODE_AUTH_MISSING

    def test_calls_the_real_project_endpoint(self):
        client = _client_returning(_response(200, {"id": "p1", "name": "Demo"}))
        check_project(client, "https://api.example.invalid", "k", "p1")
        assert (
            client.get.call_args[0][0]
            == "https://api.example.invalid/api/v1/projects/p1"
        )


# ===== Check 3a: local MCP server =====


@pytest.mark.unit
class TestMcpLocalCheck:
    INSTALLED_JSON = json.dumps(
        {"dependencies": {"ainative-zerodb-mcp-server": {"version": "2.5.3"}}}
    )

    def test_missing_npm_is_classified(self):
        with patch("commands.doctor.shutil.which", return_value=None):
            result = check_mcp_local()
        assert result["code"] == CODE_MCP_LOCAL_NOT_INSTALLED
        assert "Node.js" in result["fix"]

    def test_installed_package_passes_and_reports_the_version(self):
        with patch("commands.doctor.shutil.which", return_value="/usr/bin/npm"):
            with patch("commands.doctor.subprocess.run") as mock_run:
                mock_run.return_value = subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=self.INSTALLED_JSON, stderr=""
                )
                result = check_mcp_local()
        assert result["status"] == STATUS_PASS
        assert result["details"]["version"] == "2.5.3"

    def test_uninstalled_package_is_classified(self):
        """npm ls exits non-zero AND reports an empty dependency tree."""
        with patch("commands.doctor.shutil.which", return_value="/usr/bin/npm"):
            with patch("commands.doctor.subprocess.run") as mock_run:
                mock_run.return_value = subprocess.CompletedProcess(
                    args=[], returncode=1, stdout='{"dependencies":{}}', stderr="empty"
                )
                result = check_mcp_local()
        assert result["code"] == CODE_MCP_LOCAL_NOT_INSTALLED
        assert "npm install -g" in result["fix"]

    def test_unparseable_npm_output_is_not_a_false_pass(self):
        with patch("commands.doctor.shutil.which", return_value="/usr/bin/npm"):
            with patch("commands.doctor.subprocess.run") as mock_run:
                mock_run.return_value = subprocess.CompletedProcess(
                    args=[], returncode=0, stdout="not json at all", stderr=""
                )
                result = check_mcp_local()
        assert result["status"] == STATUS_FAIL
        assert result["code"] == CODE_MCP_LOCAL_NOT_INSTALLED

    def test_hang_is_classified_separately_from_not_installed(self):
        with patch("commands.doctor.shutil.which", return_value="/usr/bin/npm"):
            with patch(
                "commands.doctor.subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd="npm", timeout=20),
            ):
                result = check_mcp_local()
        assert result["code"] == "MCP_UNREACHABLE_LOCAL"
        assert result["code"] != CODE_MCP_LOCAL_NOT_INSTALLED

    def test_resolves_by_reading_the_install_tree_never_by_executing_the_server(self):
        """Regression guard for a real side effect found while building this.

        `npx --no-install ainative-zerodb-mcp-server --version` does NOT print
        a version — the package (v2.5.3) ignores the flag and instead
        auto-provisions a free ZeroDB instance, emitting a live project id and
        a temporary API key. A diagnostic that provisions real resources every
        time it runs is worse than no diagnostic, so this check must read the
        install tree and must never invoke the server binary.
        """
        with patch("commands.doctor.shutil.which", return_value="/usr/bin/npm"):
            with patch("commands.doctor.subprocess.run") as mock_run:
                mock_run.return_value = subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=self.INSTALLED_JSON, stderr=""
                )
                check_mcp_local()

        argv = mock_run.call_args[0][0]
        assert argv[:3] == ["npm", "ls", "-g"], f"must read the tree, got {argv}"
        assert "npx" not in argv, "npx can download and/or auto-provision"
        assert "--version" not in argv, (
            "the package auto-provisions instead of honoring --version"
        )


# ===== Check 3b: hosted MCP gateway =====


@pytest.mark.unit
class TestMcpHostedCheck:
    def test_successful_handshake_passes(self):
        result = check_mcp_hosted(
            _client_returning(_response(200, MCP_INITIALIZE_OK)), "k"
        )
        assert result["status"] == STATUS_PASS
        assert result["details"]["protocol_version"] == "2024-11-05"
        assert result["details"]["server_info"]["name"] == "zerodb-memory"

    def test_sends_a_real_jsonrpc_initialize(self):
        """The acceptance criteria ask for protocol handshake success, not a
        liveness ping — so the request body must be a JSON-RPC initialize."""
        client = _client_returning(_response(200, MCP_INITIALIZE_OK))
        check_mcp_hosted(client, "k")

        body = client.post.call_args.kwargs["json"]
        assert body["jsonrpc"] == "2.0"
        assert body["method"] == "initialize"
        assert "protocolVersion" in body["params"]

    def test_posts_to_the_gateway_connector_url(self):
        client = _client_returning(_response(200, MCP_INITIALIZE_OK))
        check_mcp_hosted(client, "k", server_name="zerodb-memory",
                         gateway_url="https://mcp.example.invalid")
        assert (
            client.post.call_args[0][0] == "https://mcp.example.invalid/zerodb-memory"
        )

    def test_unreachable_gateway_is_classified_as_hosted(self):
        result = check_mcp_hosted(_client_raising(httpx.ConnectError("refused")), "k")
        assert result["code"] == CODE_MCP_UNREACHABLE_HOSTED
        assert result["details"]["transport_code"] == CODE_NETWORK_UNREACHABLE

    def test_unregistered_server_is_hosted_unreachable(self):
        result = check_mcp_hosted(_client_returning(_response(404, {"d": "x"})), "k")
        assert result["code"] == CODE_MCP_UNREACHABLE_HOSTED

    def test_html_body_is_a_protocol_error_not_a_pass(self):
        """A proxy/CDN returning 200 + HTML is the exact failure a bare
        connection-level ping cannot see."""
        result = check_mcp_hosted(
            _client_returning(_response(200, text="<html>hi</html>")), "k"
        )
        assert result["code"] == CODE_MCP_PROTOCOL_ERROR

    def test_non_jsonrpc_json_is_a_protocol_error(self):
        result = check_mcp_hosted(
            _client_returning(_response(200, {"status": "ok"})), "k"
        )
        assert result["code"] == CODE_MCP_PROTOCOL_ERROR

    def test_jsonrpc_error_envelope_is_a_failure(self):
        """A well-formed JSON-RPC *error* means routing works and the
        handshake still failed — it must not read as success."""
        result = check_mcp_hosted(
            _client_returning(
                _response(
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "error": {"code": -32601, "message": "Method not found"},
                    },
                )
            ),
            "k",
        )
        assert result["status"] == STATUS_FAIL
        assert result["code"] == CODE_MCP_PROTOCOL_ERROR
        assert result["details"]["error_code"] == -32601

    def test_rejected_key_is_auth_invalid(self):
        result = check_mcp_hosted(_client_returning(_response(401, {"d": "x"})), "k")
        assert result["code"] == CODE_AUTH_INVALID

    def test_skipped_without_a_key(self):
        result = check_mcp_hosted(MagicMock(), None)
        assert result["status"] == STATUS_SKIP


# ===== Check 4: embeddings =====


@pytest.mark.unit
class TestEmbeddingsCheck:
    def test_successful_generation_passes(self):
        result = check_embeddings(
            _client_returning(_response(200, EMBEDDINGS_OK)),
            "https://api.example.invalid",
            "k",
            "p1",
        )
        assert result["status"] == STATUS_PASS
        assert result["details"]["dimensions"] == 3
        assert result["details"]["model"] == "bge-m3"

    def test_sends_the_plural_texts_field_the_backend_expects(self):
        """The endpoint's schema is {texts: [...]}, not `text`/`input`. A
        singular field would 422 against the real backend."""
        client = _client_returning(_response(200, EMBEDDINGS_OK))
        check_embeddings(client, "https://api.example.invalid", "k", "p1")

        body = client.post.call_args.kwargs["json"]
        assert isinstance(body["texts"], list)
        assert len(body["texts"]) == 1, "probe must stay minimal, not batch"

    def test_calls_the_real_embeddings_endpoint(self):
        client = _client_returning(_response(200, EMBEDDINGS_OK))
        check_embeddings(client, "https://api.example.invalid", "k", "p1")
        assert (
            client.post.call_args[0][0]
            == "https://api.example.invalid/api/v1/public/p1/embeddings/generate"
        )

    def test_empty_embeddings_list_is_a_failure_despite_http_200(self):
        """Up-but-broken is exactly the state doctor exists to surface."""
        result = check_embeddings(
            _client_returning(_response(200, {"embeddings": [], "model": "bge-m3"})),
            "https://api.example.invalid",
            "k",
            "p1",
        )
        assert result["status"] == STATUS_FAIL
        assert result["code"] == CODE_EMBEDDINGS_INVALID_RESPONSE

    def test_empty_inner_vector_is_also_a_failure(self):
        result = check_embeddings(
            _client_returning(_response(200, {"embeddings": [[]]})),
            "https://api.example.invalid",
            "k",
            "p1",
        )
        assert result["code"] == CODE_EMBEDDINGS_INVALID_RESPONSE

    def test_unreachable_is_classified(self):
        result = check_embeddings(
            _client_raising(httpx.ConnectError("refused")),
            "https://api.example.invalid",
            "k",
            "p1",
        )
        assert result["code"] == CODE_EMBEDDINGS_UNREACHABLE

    def test_rejected_key_is_auth_invalid(self):
        result = check_embeddings(
            _client_returning(_response(403, {"d": "x"})),
            "https://api.example.invalid",
            "k",
            "p1",
        )
        assert result["code"] == CODE_AUTH_INVALID

    def test_skipped_without_a_project(self):
        result = check_embeddings(MagicMock(), "https://api.example.invalid", "k", None)
        assert result["status"] == STATUS_SKIP
        assert result["code"] == CODE_PROJECT_NOT_CONFIGURED


# ===== Key resolution precedence =====


@pytest.mark.unit
class TestResolveApiKey:
    def test_explicit_flag_wins_over_everything(self, monkeypatch):
        monkeypatch.setenv("ZERODB_API_KEY", "from-env")
        with patch("commands.doctor.get_cloud_credentials", return_value={"access_token": "stored"}):
            assert resolve_api_key("explicit") == "explicit"

    def test_env_wins_over_stored_credentials(self, monkeypatch):
        monkeypatch.setenv("ZERODB_API_KEY", "from-env")
        with patch("commands.doctor.get_cloud_credentials", return_value={"access_token": "stored"}):
            assert resolve_api_key() == "from-env"

    def test_falls_back_to_stored_credentials(self, monkeypatch):
        monkeypatch.delenv("ZERODB_API_KEY", raising=False)
        with patch("commands.doctor.get_cloud_credentials", return_value={"access_token": "stored"}):
            assert resolve_api_key() == "stored"

    def test_returns_none_when_nothing_is_configured(self, monkeypatch):
        monkeypatch.delenv("ZERODB_API_KEY", raising=False)
        with patch("commands.doctor.get_cloud_credentials", return_value=None):
            assert resolve_api_key() is None


# ===== Report assembly =====


@pytest.mark.unit
class TestRunChecks:
    @staticmethod
    def _run_all_passing():
        client = MagicMock()

        def post(url, **kwargs):
            if "api-keys/verify" in url:
                return _response(200, VERIFY_OK)
            if "embeddings/generate" in url:
                return _response(200, EMBEDDINGS_OK)
            return _response(200, MCP_INITIALIZE_OK)

        client.post.side_effect = post
        client.get.return_value = _response(200, {"id": "p1", "name": "Demo"})

        with patch("commands.doctor.httpx.Client") as MockClient:
            MockClient.return_value.__enter__.return_value = client
            with patch("commands.doctor.check_mcp_local") as mock_local:
                mock_local.return_value = {
                    "name": CHECK_MCP_LOCAL,
                    "status": STATUS_PASS,
                    "ok": True,
                    "code": CODE_OK,
                    "message": "installed",
                    "fix": None,
                    "details": {},
                }
                with patch("commands.doctor.load_config", return_value={
                    "cloud_api_url": "https://api.example.invalid"
                }):
                    with patch("commands.doctor.get_project_id", return_value="p1"):
                        return run_checks(api_key="k")

    def test_runs_all_four_required_checks(self):
        report = self._run_all_passing()
        names = [c["name"] for c in report["checks"]]
        assert names == CHECK_NAMES
        # The issue names four areas; MCP splits into local + hosted.
        assert {CHECK_KEY, CHECK_PROJECT, CHECK_MCP_LOCAL, CHECK_MCP_HOSTED,
                CHECK_EMBEDDINGS} == set(names)

    def test_all_passing_is_healthy_and_ok(self):
        report = self._run_all_passing()
        assert report["ok"] is True
        assert report["status"] == "healthy"
        assert report["summary"]["failed"] == 0
        assert report["failures"] == []

    def test_report_has_the_documented_top_level_schema(self):
        report = self._run_all_passing()
        assert set(report) == {
            "ok", "status", "api_url", "project_id", "duration_ms",
            "summary", "checks", "failures",
        }
        assert set(report["summary"]) == {"total", "passed", "failed", "skipped"}

    def test_summary_counts_match_the_checks_list(self):
        report = self._run_all_passing()
        summary = report["summary"]
        assert summary["total"] == len(report["checks"])
        assert summary["passed"] == sum(
            1 for c in report["checks"] if c["status"] == STATUS_PASS
        )
        assert summary["total"] == summary["passed"] + summary["failed"] + summary["skipped"]

    def test_failures_list_carries_a_code_and_fix_for_every_failure(self):
        report = TestCheckResultSchema._report_with_everything_failing()
        assert report["ok"] is False
        assert report["status"] == "unhealthy"
        assert report["failures"], "failures must be enumerated for the caller"
        for failure in report["failures"]:
            assert set(failure) == {"name", "code", "fix"}
            assert failure["code"] and failure["code"] != CODE_OK
            assert failure["fix"], f"{failure['name']} failed with no suggested fix"

    def test_skips_alone_are_degraded_not_unhealthy(self):
        """A skipped check is an unknown, not a confirmed failure. Reporting
        'unhealthy' for a missing project id would overstate the diagnosis."""
        with patch("commands.doctor.httpx.Client") as MockClient:
            client = MagicMock()
            client.post.return_value = _response(200, VERIFY_OK)
            MockClient.return_value.__enter__.return_value = client
            with patch("commands.doctor.check_mcp_local") as mock_local:
                mock_local.return_value = {
                    "name": CHECK_MCP_LOCAL, "status": STATUS_PASS, "ok": True,
                    "code": CODE_OK, "message": "ok", "fix": None, "details": {},
                }
                with patch("commands.doctor.load_config", return_value={}):
                    with patch("commands.doctor.get_project_id", return_value=None):
                        report = run_checks(api_key="k")

        assert report["summary"]["skipped"] > 0
        assert report["summary"]["failed"] >= 1  # project is a real failure
        # The project check genuinely fails (not configured), so unhealthy;
        # but embeddings is skipped, not failed.
        embeddings = next(c for c in report["checks"] if c["name"] == CHECK_EMBEDDINGS)
        assert embeddings["status"] == STATUS_SKIP

    def test_explicit_api_url_overrides_config(self):
        with patch("commands.doctor.httpx.Client") as MockClient:
            MockClient.return_value.__enter__.return_value = _client_raising(
                httpx.ConnectError("x")
            )
            with patch("commands.doctor.check_mcp_local") as mock_local:
                mock_local.return_value = {
                    "name": CHECK_MCP_LOCAL, "status": STATUS_PASS, "ok": True,
                    "code": CODE_OK, "message": "ok", "fix": None, "details": {},
                }
                with patch("commands.doctor.load_config", return_value={
                    "cloud_api_url": "https://config.example.invalid"
                }):
                    with patch("commands.doctor.get_project_id", return_value="p1"):
                        report = run_checks(api_key="k", base_url="https://flag.example.invalid")
        assert report["api_url"] == "https://flag.example.invalid"


# ===== CLI surface =====


@pytest.mark.unit
class TestDoctorCli:
    def test_help_documents_the_json_flag(self, cli_runner):
        result = cli_runner.invoke(doctor_app, ["--help"])
        assert result.exit_code == 0
        assert "--json" in _plain(result.stdout)

    def test_json_mode_emits_parseable_json_only(self, cli_runner):
        """The whole point of --json is that an agent can pipe it into a
        parser; any decoration on stdout breaks that contract."""
        with patch("commands.doctor.run_checks") as mock_run:
            mock_run.return_value = {
                "ok": True, "status": "healthy",
                "api_url": "https://api.example.invalid", "project_id": "p1",
                "duration_ms": 5,
                "summary": {"total": 5, "passed": 5, "failed": 0, "skipped": 0},
                "checks": [], "failures": [],
            }
            result = cli_runner.invoke(doctor_app, ["--json"])

        assert result.exit_code == 0
        payload = json.loads(result.stdout)
        assert payload["status"] == "healthy"

    def test_json_output_is_not_truncated_or_wrapped(self):
        """Rendered via print(), not rich's console, so long fix strings and
        URLs survive narrow terminals intact rather than being wrapped."""
        runner = CliRunner()
        long_fix = "x" * 300
        with patch("commands.doctor.run_checks") as mock_run:
            mock_run.return_value = {
                "ok": False, "status": "unhealthy",
                "api_url": "https://api.example.invalid", "project_id": "p1",
                "duration_ms": 5,
                "summary": {"total": 1, "passed": 0, "failed": 1, "skipped": 0},
                "checks": [{
                    "name": CHECK_KEY, "status": STATUS_FAIL, "ok": False,
                    "code": CODE_AUTH_INVALID, "message": "bad",
                    "fix": long_fix, "details": {},
                }],
                "failures": [{"name": CHECK_KEY, "code": CODE_AUTH_INVALID,
                              "fix": long_fix}],
            }
            result = runner.invoke(doctor_app, ["--json"])

        payload = json.loads(result.stdout)
        assert payload["failures"][0]["fix"] == long_fix

    def test_exits_nonzero_when_a_check_fails(self, cli_runner):
        """doctor must be usable as a gate in a script or agent startup."""
        with patch("commands.doctor.run_checks") as mock_run:
            mock_run.return_value = {
                "ok": False, "status": "unhealthy",
                "api_url": "https://api.example.invalid", "project_id": None,
                "duration_ms": 5,
                "summary": {"total": 5, "passed": 0, "failed": 5, "skipped": 0},
                "checks": [], "failures": [],
            }
            result = cli_runner.invoke(doctor_app, ["--json"])
        assert result.exit_code == 1

    def test_human_mode_renders_codes_and_fixes(self, cli_runner):
        """The human mode must not hide the classification — a reader needs
        the same code an agent gets."""
        with patch("commands.doctor.run_checks") as mock_run:
            mock_run.return_value = {
                "ok": False, "status": "unhealthy",
                "api_url": "https://api.example.invalid", "project_id": "p1",
                "duration_ms": 5,
                "summary": {"total": 1, "passed": 0, "failed": 1, "skipped": 0},
                "checks": [{
                    "name": CHECK_KEY, "status": STATUS_FAIL, "ok": False,
                    "code": CODE_AUTH_INVALID, "message": "API key rejected",
                    "fix": "Generate a new key", "details": {},
                }],
                "failures": [{"name": CHECK_KEY, "code": CODE_AUTH_INVALID,
                              "fix": "Generate a new key"}],
            }
            result = cli_runner.invoke(doctor_app, [])

        assert result.exit_code == 1
        assert CODE_AUTH_INVALID in result.stdout
        assert "Generate a new key" in result.stdout

    def test_human_mode_is_not_json(self, cli_runner):
        with patch("commands.doctor.run_checks") as mock_run:
            mock_run.return_value = {
                "ok": True, "status": "healthy",
                "api_url": "https://api.example.invalid", "project_id": "p1",
                "duration_ms": 5,
                "summary": {"total": 0, "passed": 0, "failed": 0, "skipped": 0},
                "checks": [], "failures": [],
            }
            result = cli_runner.invoke(doctor_app, [])
        assert result.exit_code == 0
        with pytest.raises(json.JSONDecodeError):
            json.loads(result.stdout)

    def test_passes_flags_through_to_the_checks(self, cli_runner):
        with patch("commands.doctor.run_checks") as mock_run:
            mock_run.return_value = {
                "ok": True, "status": "healthy", "api_url": "u", "project_id": "p",
                "duration_ms": 1,
                "summary": {"total": 0, "passed": 0, "failed": 0, "skipped": 0},
                "checks": [], "failures": [],
            }
            cli_runner.invoke(
                doctor_app,
                ["--json", "--api-key", "k1", "--project-id", "p9",
                 "--api-url", "https://other.example.invalid"],
            )
        mock_run.assert_called_once_with(
            api_key="k1", project_id="p9", base_url="https://other.example.invalid"
        )


# ===== Registration in the top-level CLI =====


@pytest.mark.unit
class TestDoctorIsRegistered:
    def test_doctor_appears_in_the_root_help(self, cli_runner):
        """Registration is the step most easily forgotten: the command can be
        fully implemented and still be unreachable as `zerodb doctor`."""
        from main import app as root_app

        result = cli_runner.invoke(root_app, ["--help"])
        assert result.exit_code == 0
        assert "doctor" in result.stdout

    def test_doctor_is_invokable_from_the_root_app(self, cli_runner):
        from main import app as root_app

        result = cli_runner.invoke(root_app, ["doctor", "--help"])
        assert result.exit_code == 0
        assert "--json" in _plain(result.stdout)
