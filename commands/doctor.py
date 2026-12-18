"""
Doctor Command - Single self-check for agents and humans

Refs AINative-Studio/ZeroDB.AINative.Studio#733

`zerodb doctor --json` runs four checks against a real deployment and reports
each failure with a classified code and a suggested fix, so an agent can act on
the result without parsing prose:

    key          configured API key actually authenticates
    project      configured project id resolves to an accessible project
    mcp_local    local stdio MCP server package is installed/runnable
    mcp_hosted   hosted MCP gateway completes a JSON-RPC initialize handshake
    embeddings   embeddings generation is reachable and returns a real vector

Endpoints used here were confirmed against the backend's own registration
chain rather than assumed:

    POST /api/v1/public/api-keys/verify
        app/api/v1/consolidated/api_keys.py (@router.post("/verify"))
        mounted via app/api/routers/public.py prefix="/api-keys" under
        /api/v1/public. Takes NO request body -- the key travels in the
        header -- and returns {status, email, user_id, capabilities, ...}.

    GET /api/v1/projects/{project_id}
        app/zerodb/api/project_router.py (@router.get("/{project_id}"))
        mounted at prefix="/projects" under /api/v1.

    POST /api/v1/public/{project_id}/embeddings/generate
        app/zerodb/api/embeddings.py (@router.post(".../generate")), whose
        router is mounted BOTH at prefix="/projects" and prefix="/public".
        Body is {texts: [...], model, normalize} -- `texts` plural, not
        `text`/`input` -- and the response carries `embeddings` + `dimensions`.

    POST https://mcp.ainative.studio/{server}
        The hosted gateway (APISIX route 142) rewrites a single-segment path
        to the backend's /v1/mcp/{server}/messages JSON-RPC handler, so a
        bare `initialize` POST to the connector URL exercises the real MCP
        protocol rather than merely proving the host is up.

Auth header: the backend reads `X-API-Key` FIRST and only then falls back to
`Authorization: Bearer ...` (app/core/unified_auth.py, app/api/deps.py agree on
this precedence), so checks send X-API-Key.
"""
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import typer
from rich.console import Console
from rich.table import Table

# Add parent directory to path for imports
sys.path.insert(0, str(Path(__file__).parent.parent))

try:
    from ..config import load_config, get_cloud_credentials, get_project_id
except ImportError:
    from config import load_config, get_cloud_credentials, get_project_id

app = typer.Typer(help="Diagnose CLI, project, MCP and embeddings connectivity")
console = Console()

# Hosted MCP gateway. mcp.ainative.studio/{server} is rewritten by APISIX to
# the backend's /v1/mcp/{server}/messages JSON-RPC handler.
MCP_GATEWAY_BASE_URL = os.getenv(
    "ZERODB_MCP_GATEWAY_URL", "https://mcp.ainative.studio"
)
# Only `zerodb-memory` is registered with the proxy service today
# (main.py registers ZeroDBMemoryMCPHandler); other connector names 404 at
# /v1/mcp/{server}/messages until they are registered server-side. Checking an
# unregistered name would report a backend build-out gap as a CLI/network
# fault, so the default is deliberately the one that exists.
MCP_HOSTED_SERVER = os.getenv("ZERODB_MCP_HOSTED_SERVER", "zerodb-memory")

# Local stdio MCP server, distributed on npm.
MCP_LOCAL_PACKAGE = "ainative-zerodb-mcp-server"

DEFAULT_CLOUD_API_URL = "https://api.ainative.studio"
CHECK_TIMEOUT = 15.0

# MCP protocol version advertised in the initialize handshake.
MCP_PROTOCOL_VERSION = "2024-11-05"

# The smallest possible embeddings call: one short string. Enough to prove the
# pipeline returns a real vector, cheap enough to run on every doctor
# invocation without being wasteful.
EMBEDDINGS_PROBE_TEXT = "ok"


# ===== Classified error codes =====
#
# A `doctor` result is only actionable if the caller can branch on it, so every
# failure carries one of these plus a suggested fix. Keep these stable: agents
# and scripts match on them.

CODE_OK = "OK"
CODE_AUTH_MISSING = "AUTH_MISSING"
CODE_AUTH_INVALID = "AUTH_INVALID"
CODE_PROJECT_NOT_CONFIGURED = "PROJECT_NOT_CONFIGURED"
CODE_PROJECT_NOT_FOUND = "PROJECT_NOT_FOUND"
CODE_PROJECT_FORBIDDEN = "PROJECT_FORBIDDEN"
CODE_MCP_LOCAL_NOT_INSTALLED = "MCP_LOCAL_NOT_INSTALLED"
CODE_MCP_UNREACHABLE_LOCAL = "MCP_UNREACHABLE_LOCAL"
CODE_MCP_UNREACHABLE_HOSTED = "MCP_UNREACHABLE_HOSTED"
CODE_MCP_PROTOCOL_ERROR = "MCP_PROTOCOL_ERROR"
CODE_EMBEDDINGS_UNREACHABLE = "EMBEDDINGS_UNREACHABLE"
CODE_EMBEDDINGS_INVALID_RESPONSE = "EMBEDDINGS_INVALID_RESPONSE"
CODE_RATE_LIMITED = "RATE_LIMITED"
CODE_NETWORK_UNREACHABLE = "NETWORK_UNREACHABLE"
CODE_TIMEOUT = "TIMEOUT"
CODE_SERVER_ERROR = "SERVER_ERROR"
CODE_UNKNOWN = "UNKNOWN"

STATUS_PASS = "pass"
STATUS_FAIL = "fail"
STATUS_SKIP = "skip"

CHECK_KEY = "key"
CHECK_PROJECT = "project"
CHECK_MCP_LOCAL = "mcp_local"
CHECK_MCP_HOSTED = "mcp_hosted"
CHECK_EMBEDDINGS = "embeddings"

# Order is the order checks run and the order they are reported.
CHECK_NAMES = [
    CHECK_KEY,
    CHECK_PROJECT,
    CHECK_MCP_LOCAL,
    CHECK_MCP_HOSTED,
    CHECK_EMBEDDINGS,
]


def _result(
    name: str,
    status: str,
    code: str,
    message: str,
    fix: Optional[str] = None,
    details: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Build one check result.

    Every result carries the same keys whether it passed or failed, so a
    consumer never has to probe for key existence. `fix` is null on success
    and a non-empty suggestion on failure.
    """
    return {
        "name": name,
        "status": status,
        "ok": status == STATUS_PASS,
        "code": code,
        "message": message,
        "fix": fix,
        "details": details or {},
    }


def resolve_api_key(explicit: Optional[str] = None) -> Optional[str]:
    """
    Resolve the API key to check.

    Precedence: explicit flag, then ZERODB_API_KEY, then the stored cloud
    credentials. The stored credential is an `access_token` (the CLI logs in
    with email/password), which the backend accepts on the same auth path as a
    raw API key, so it is a legitimate last resort rather than a fallback that
    silently checks nothing.
    """
    if explicit:
        return explicit

    env_key = os.getenv("ZERODB_API_KEY")
    if env_key:
        return env_key

    credentials = get_cloud_credentials() or {}
    token = credentials.get("access_token")
    return token or None


def _classify_http_error(exc: Exception) -> tuple:
    """
    Map a transport-level or HTTP-status failure onto a classified code.

    Returns (code, message). Kept separate from the per-check logic so every
    check classifies connection failures, timeouts and 5xx identically --
    otherwise the same network fault reports under a different code depending
    on which check happened to hit it first.
    """
    if isinstance(exc, httpx.TimeoutException):
        return CODE_TIMEOUT, f"Request timed out after {CHECK_TIMEOUT:g}s"
    if isinstance(exc, httpx.ConnectError):
        return CODE_NETWORK_UNREACHABLE, f"Could not connect: {exc}"
    if isinstance(exc, httpx.HTTPStatusError):
        status_code = exc.response.status_code
        if status_code == 429:
            return CODE_RATE_LIMITED, "Rate limited (HTTP 429)"
        if status_code >= 500:
            return CODE_SERVER_ERROR, f"Server error (HTTP {status_code})"
        return CODE_UNKNOWN, f"HTTP {status_code}"
    if isinstance(exc, httpx.RequestError):
        return CODE_NETWORK_UNREACHABLE, f"Request failed: {exc}"
    return CODE_UNKNOWN, str(exc)


def check_key(client: httpx.Client, base_url: str, api_key: Optional[str]) -> Dict[str, Any]:
    """
    Check 1: does the configured API key actually authenticate?

    Calls POST /api/v1/public/api-keys/verify, which takes no body -- the key
    travels in the X-API-Key header. A 401/403 here is the unambiguous
    "the key itself is wrong" signal; a 5xx is not, and is classified
    separately so a backend outage is never reported as a bad key.
    """
    if not api_key:
        return _result(
            CHECK_KEY,
            STATUS_FAIL,
            CODE_AUTH_MISSING,
            "No API key configured",
            fix=(
                "Set ZERODB_API_KEY, pass --api-key, or run "
                "'zerodb cloud login' to store credentials."
            ),
        )

    url = f"{base_url}/api/v1/public/api-keys/verify"
    try:
        response = client.post(url, headers={"X-API-Key": api_key})
        if response.status_code in (401, 403):
            return _result(
                CHECK_KEY,
                STATUS_FAIL,
                CODE_AUTH_INVALID,
                f"API key rejected (HTTP {response.status_code})",
                fix=(
                    "The key is expired, revoked or malformed. Generate a new "
                    "key at https://ainative.studio and set ZERODB_API_KEY. "
                    "If the key works elsewhere but not here, confirm the "
                    "account's plan still covers this endpoint."
                ),
                details={"status_code": response.status_code, "endpoint": url},
            )
        response.raise_for_status()
        payload = response.json()
        return _result(
            CHECK_KEY,
            STATUS_PASS,
            CODE_OK,
            "API key authenticates",
            details={
                "endpoint": url,
                "email": payload.get("email"),
                "user_id": payload.get("user_id"),
                "tier": payload.get("tier"),
                "capabilities": payload.get("capabilities", {}),
            },
        )
    except Exception as exc:  # noqa: BLE001 - classified below
        code, message = _classify_http_error(exc)
        return _result(
            CHECK_KEY,
            STATUS_FAIL,
            code,
            message,
            fix=_fix_for_transport(code, base_url),
            details={"endpoint": url},
        )


def _fix_for_transport(code: str, target: str) -> str:
    """Suggested fix for a transport-level failure, by classified code."""
    if code == CODE_TIMEOUT:
        return (
            f"{target} did not respond in time. Retry; if it persists check "
            "https://status.ainative.studio for an ongoing incident."
        )
    if code == CODE_NETWORK_UNREACHABLE:
        return (
            f"Could not reach {target}. Check network/DNS and that the "
            "configured environment is correct ('zerodb env current')."
        )
    if code == CODE_RATE_LIMITED:
        return (
            "Back off and retry. Respect the RateLimit-Reset / Retry-After "
            "response headers rather than retrying immediately."
        )
    if code == CODE_SERVER_ERROR:
        return (
            "The server returned 5xx, which is not a credential problem. "
            "Check https://status.ainative.studio, then retry."
        )
    return f"Unexpected failure contacting {target}. Re-run with --verbose."


def check_project(
    client: httpx.Client,
    base_url: str,
    api_key: Optional[str],
    project_id: Optional[str],
) -> Dict[str, Any]:
    """
    Check 2: does the configured project id resolve to an accessible project?

    404 and 403 are reported as distinct codes on purpose: "no such project"
    and "that project exists but this key may not touch it" need different
    fixes, and collapsing them sends the caller down the wrong path.
    """
    if not project_id:
        return _result(
            CHECK_PROJECT,
            STATUS_FAIL,
            CODE_PROJECT_NOT_CONFIGURED,
            "No project linked",
            fix=(
                "Run 'zerodb cloud link <project_id>' or pass "
                "--project-id to target a project."
            ),
        )

    if not api_key:
        return _result(
            CHECK_PROJECT,
            STATUS_SKIP,
            CODE_AUTH_MISSING,
            "Skipped: project reachability needs an API key",
            fix="Resolve the 'key' check first, then re-run.",
            details={"project_id": project_id},
        )

    url = f"{base_url}/api/v1/projects/{project_id}"
    try:
        response = client.get(url, headers={"X-API-Key": api_key})
        if response.status_code == 404:
            return _result(
                CHECK_PROJECT,
                STATUS_FAIL,
                CODE_PROJECT_NOT_FOUND,
                f"Project {project_id} not found",
                fix=(
                    "The linked project id does not exist on this "
                    "environment. Run 'zerodb inspect projects' to list "
                    "real ids, then 'zerodb cloud link <project_id>'. "
                    "Also confirm you are on the right environment "
                    "('zerodb env current')."
                ),
                details={"project_id": project_id, "status_code": 404, "endpoint": url},
            )
        if response.status_code == 403:
            return _result(
                CHECK_PROJECT,
                STATUS_FAIL,
                CODE_PROJECT_FORBIDDEN,
                f"Project {project_id} is not accessible with this key",
                fix=(
                    "The project exists but this key is scoped to a different "
                    "project or lacks access. Use a key issued for this "
                    "project, or link a project the key can reach."
                ),
                details={"project_id": project_id, "status_code": 403, "endpoint": url},
            )
        if response.status_code == 401:
            return _result(
                CHECK_PROJECT,
                STATUS_FAIL,
                CODE_AUTH_INVALID,
                "API key rejected while fetching project",
                fix="Resolve the 'key' check first, then re-run.",
                details={"project_id": project_id, "status_code": 401, "endpoint": url},
            )
        response.raise_for_status()
        payload = response.json()
        return _result(
            CHECK_PROJECT,
            STATUS_PASS,
            CODE_OK,
            f"Project {project_id} is reachable",
            details={
                "project_id": project_id,
                "name": payload.get("name"),
                "endpoint": url,
            },
        )
    except Exception as exc:  # noqa: BLE001 - classified below
        code, message = _classify_http_error(exc)
        return _result(
            CHECK_PROJECT,
            STATUS_FAIL,
            code,
            message,
            fix=_fix_for_transport(code, base_url),
            details={"project_id": project_id, "endpoint": url},
        )


def check_mcp_local() -> Dict[str, Any]:
    """
    Check 3a: is the local stdio MCP server package installed and runnable?

    The local server is an npm package launched over stdio, so "reachable"
    means "can be executed", not "answers HTTP". Two separate failures are
    distinguished: npm/npx missing entirely vs. present but unable to run the
    package -- they have different fixes.

    Resolution uses `npm ls -g <pkg> --depth=0 --json`, which only reads the
    global install tree. Two things it deliberately avoids:

      * `npx <pkg>` silently DOWNLOADS the package from the registry, turning
        a "not installed" check into an install and reporting success on a
        machine that has nothing installed.
      * Even `npx --no-install <pkg> --version` is unsafe here. Confirmed
        against the real package (v2.5.3): it ignores `--version` entirely and
        instead auto-provisions a free ZeroDB instance, printing
        "Auto-provisioned! Project: ..." and a temporary API key. A diagnostic
        must never create real resources as a side effect of being run, and a
        doctor command invoked in a loop would provision repeatedly.

    So the check reads the install tree rather than executing the server.
    """
    npm_path = shutil.which("npm")
    if not npm_path:
        return _result(
            CHECK_MCP_LOCAL,
            STATUS_FAIL,
            CODE_MCP_LOCAL_NOT_INSTALLED,
            "npm not found; cannot resolve the local MCP server",
            fix=(
                "Install Node.js (which provides npm/npx), then "
                f"'npm install -g {MCP_LOCAL_PACKAGE}'."
            ),
            details={"package": MCP_LOCAL_PACKAGE},
        )

    try:
        completed = subprocess.run(
            ["npm", "ls", "-g", MCP_LOCAL_PACKAGE, "--depth=0", "--json"],
            capture_output=True,
            text=True,
            timeout=20,
        )
    except FileNotFoundError:
        return _result(
            CHECK_MCP_LOCAL,
            STATUS_FAIL,
            CODE_MCP_LOCAL_NOT_INSTALLED,
            "npm disappeared between lookup and execution",
            fix=f"Reinstall Node.js, then 'npm install -g {MCP_LOCAL_PACKAGE}'.",
            details={"package": MCP_LOCAL_PACKAGE},
        )
    except subprocess.TimeoutExpired:
        return _result(
            CHECK_MCP_LOCAL,
            STATUS_FAIL,
            CODE_MCP_UNREACHABLE_LOCAL,
            "Resolving the local MCP server timed out after 20s",
            fix=(
                f"'npm ls -g {MCP_LOCAL_PACKAGE}' hung. Check the npm cache "
                "and global prefix, then retry."
            ),
            details={"package": MCP_LOCAL_PACKAGE},
        )

    # `npm ls` exits non-zero when the package is absent, but parse stdout
    # regardless: npm still emits valid JSON in both cases, and the version
    # is the thing worth reporting.
    version = None
    try:
        tree = json.loads(completed.stdout or "{}")
        version = (tree.get("dependencies", {}).get(MCP_LOCAL_PACKAGE, {}) or {}).get(
            "version"
        )
    except ValueError:
        version = None

    if not version:
        return _result(
            CHECK_MCP_LOCAL,
            STATUS_FAIL,
            CODE_MCP_LOCAL_NOT_INSTALLED,
            f"{MCP_LOCAL_PACKAGE} is not installed globally",
            fix=(
                f"Run 'npm install -g {MCP_LOCAL_PACKAGE}'. The CLI "
                "deliberately does not auto-install it, so this check "
                "reports what is actually on the machine."
            ),
            details={
                "package": MCP_LOCAL_PACKAGE,
                "exit_code": completed.returncode,
                "stderr": (completed.stderr or "").strip()[:500],
            },
        )

    return _result(
        CHECK_MCP_LOCAL,
        STATUS_PASS,
        CODE_OK,
        f"{MCP_LOCAL_PACKAGE} v{version} is installed",
        details={"package": MCP_LOCAL_PACKAGE, "version": version},
    )


def check_mcp_hosted(
    client: httpx.Client,
    api_key: Optional[str],
    server_name: str = MCP_HOSTED_SERVER,
    gateway_url: str = MCP_GATEWAY_BASE_URL,
) -> Dict[str, Any]:
    """
    Check 3b: does the hosted MCP gateway complete a real protocol handshake?

    Sends a JSON-RPC 2.0 `initialize` to https://mcp.ainative.studio/{server}.
    This is the actual MCP handshake, not a liveness ping: a gateway that is
    routing correctly but whose backend server is unregistered returns a
    well-formed JSON-RPC *error*, and a misconfigured gateway returns HTML or
    a non-JSON-RPC body. Both are real failures and both are invisible to a
    plain /health probe, so the check validates the envelope
    (jsonrpc=="2.0", and a `result` rather than an `error`).
    """
    url = f"{gateway_url.rstrip('/')}/{server_name}"

    if not api_key:
        return _result(
            CHECK_MCP_HOSTED,
            STATUS_SKIP,
            CODE_AUTH_MISSING,
            "Skipped: hosted MCP handshake needs an API key",
            fix="Resolve the 'key' check first, then re-run.",
            details={"endpoint": url, "server": server_name},
        )

    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "zerodb-cli-doctor", "version": "1.0.0"},
        },
    }

    try:
        response = client.post(
            url,
            json=payload,
            headers={
                "X-API-Key": api_key,
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            },
        )

        if response.status_code in (401, 403):
            return _result(
                CHECK_MCP_HOSTED,
                STATUS_FAIL,
                CODE_AUTH_INVALID,
                f"Hosted MCP gateway rejected the key (HTTP {response.status_code})",
                fix=(
                    "The gateway authenticates separately from the REST API. "
                    "Confirm the key is valid ('key' check) and that the "
                    "account is entitled to the hosted MCP gateway."
                ),
                details={"endpoint": url, "status_code": response.status_code},
            )
        if response.status_code == 404:
            return _result(
                CHECK_MCP_HOSTED,
                STATUS_FAIL,
                CODE_MCP_UNREACHABLE_HOSTED,
                f"Hosted MCP server '{server_name}' is not registered",
                fix=(
                    f"The gateway routed, but no MCP server named "
                    f"'{server_name}' is registered behind it. Set "
                    "ZERODB_MCP_HOSTED_SERVER to a registered connector."
                ),
                details={"endpoint": url, "status_code": 404},
            )
        response.raise_for_status()

        try:
            body = response.json()
        except ValueError:
            return _result(
                CHECK_MCP_HOSTED,
                STATUS_FAIL,
                CODE_MCP_PROTOCOL_ERROR,
                "Gateway responded with a non-JSON body",
                fix=(
                    "The host answered but did not speak JSON-RPC, which "
                    "usually means a proxy/CDN intercepted the request. "
                    "Verify the gateway URL resolves to the MCP gateway."
                ),
                details={
                    "endpoint": url,
                    "content_type": response.headers.get("content-type"),
                    "body_preview": response.text[:200],
                },
            )

        if body.get("jsonrpc") != "2.0":
            return _result(
                CHECK_MCP_HOSTED,
                STATUS_FAIL,
                CODE_MCP_PROTOCOL_ERROR,
                "Response is not a JSON-RPC 2.0 envelope",
                fix=(
                    "The endpoint answered with JSON but not the MCP "
                    "protocol. Confirm the gateway URL points at the MCP "
                    "gateway and not a generic REST route."
                ),
                details={"endpoint": url, "body_preview": str(body)[:200]},
            )

        if "error" in body:
            error = body.get("error") or {}
            return _result(
                CHECK_MCP_HOSTED,
                STATUS_FAIL,
                CODE_MCP_PROTOCOL_ERROR,
                f"initialize returned a JSON-RPC error: {error.get('message', 'unknown')}",
                fix=(
                    "The gateway is reachable and speaking JSON-RPC but "
                    "refused the handshake. Check the error code against the "
                    "MCP server's requirements (protocol version, auth scope)."
                ),
                details={
                    "endpoint": url,
                    "error_code": error.get("code"),
                    "error_message": error.get("message"),
                },
            )

        result = body.get("result") or {}
        return _result(
            CHECK_MCP_HOSTED,
            STATUS_PASS,
            CODE_OK,
            f"Hosted MCP '{server_name}' completed the initialize handshake",
            details={
                "endpoint": url,
                "server": server_name,
                "protocol_version": result.get("protocolVersion"),
                "server_info": result.get("serverInfo", {}),
            },
        )
    except Exception as exc:  # noqa: BLE001 - classified below
        code, message = _classify_http_error(exc)
        # Any transport failure against the gateway is reported under the
        # hosted-MCP code so the caller can branch on "hosted MCP is down"
        # without also parsing the transport code, while `details` keeps the
        # finer-grained cause.
        if code in (CODE_NETWORK_UNREACHABLE, CODE_TIMEOUT, CODE_SERVER_ERROR):
            return _result(
                CHECK_MCP_HOSTED,
                STATUS_FAIL,
                CODE_MCP_UNREACHABLE_HOSTED,
                f"Hosted MCP gateway unreachable: {message}",
                fix=_fix_for_transport(code, url),
                details={"endpoint": url, "transport_code": code},
            )
        return _result(
            CHECK_MCP_HOSTED,
            STATUS_FAIL,
            code,
            message,
            fix=_fix_for_transport(code, url),
            details={"endpoint": url},
        )


def check_embeddings(
    client: httpx.Client,
    base_url: str,
    api_key: Optional[str],
    project_id: Optional[str],
) -> Dict[str, Any]:
    """
    Check 4: is embeddings generation reachable and actually producing vectors?

    Embeds a single two-character string -- the smallest call that still
    proves the pipeline works end to end. The response is validated rather
    than merely accepted: a 200 carrying an empty `embeddings` list means the
    endpoint is up and the pipeline is broken, which is precisely the state a
    doctor command exists to surface.
    """
    if not project_id:
        return _result(
            CHECK_EMBEDDINGS,
            STATUS_SKIP,
            CODE_PROJECT_NOT_CONFIGURED,
            "Skipped: embeddings are project-scoped",
            fix="Run 'zerodb cloud link <project_id>' or pass --project-id.",
        )
    if not api_key:
        return _result(
            CHECK_EMBEDDINGS,
            STATUS_SKIP,
            CODE_AUTH_MISSING,
            "Skipped: embeddings generation needs an API key",
            fix="Resolve the 'key' check first, then re-run.",
            details={"project_id": project_id},
        )

    url = f"{base_url}/api/v1/public/{project_id}/embeddings/generate"
    try:
        response = client.post(
            url,
            headers={"X-API-Key": api_key},
            json={"texts": [EMBEDDINGS_PROBE_TEXT], "normalize": True},
        )
        if response.status_code in (401, 403):
            return _result(
                CHECK_EMBEDDINGS,
                STATUS_FAIL,
                CODE_AUTH_INVALID,
                f"Embeddings rejected the key (HTTP {response.status_code})",
                fix=(
                    "Confirm the key is valid ('key' check) and that the "
                    "plan includes embeddings -- the verify endpoint's "
                    "`capabilities.embeddings` field reports this directly."
                ),
                details={"status_code": response.status_code, "endpoint": url},
            )
        response.raise_for_status()
        payload = response.json()
        embeddings = payload.get("embeddings")

        if not embeddings or not isinstance(embeddings, list) or not embeddings[0]:
            return _result(
                CHECK_EMBEDDINGS,
                STATUS_FAIL,
                CODE_EMBEDDINGS_INVALID_RESPONSE,
                "Embeddings endpoint returned no vector",
                fix=(
                    "The endpoint answered 200 but produced no embedding, so "
                    "the model backend is likely down rather than the route. "
                    "Retry, then check https://status.ainative.studio."
                ),
                details={"endpoint": url, "response_keys": sorted(payload.keys())},
            )

        return _result(
            CHECK_EMBEDDINGS,
            STATUS_PASS,
            CODE_OK,
            "Embeddings generated successfully",
            details={
                "endpoint": url,
                "model": payload.get("model"),
                "dimensions": payload.get("dimensions") or len(embeddings[0]),
                "count": payload.get("count", len(embeddings)),
            },
        )
    except Exception as exc:  # noqa: BLE001 - classified below
        code, message = _classify_http_error(exc)
        if code in (CODE_NETWORK_UNREACHABLE, CODE_TIMEOUT, CODE_SERVER_ERROR):
            return _result(
                CHECK_EMBEDDINGS,
                STATUS_FAIL,
                CODE_EMBEDDINGS_UNREACHABLE,
                f"Embeddings unreachable: {message}",
                fix=_fix_for_transport(code, base_url),
                details={"endpoint": url, "transport_code": code},
            )
        return _result(
            CHECK_EMBEDDINGS,
            STATUS_FAIL,
            code,
            message,
            fix=_fix_for_transport(code, base_url),
            details={"endpoint": url},
        )


def run_checks(
    api_key: Optional[str] = None,
    project_id: Optional[str] = None,
    base_url: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Run every check and assemble the report.

    Separated from the Typer command so the diagnosis is callable as a library
    (and testable) without going through argument parsing or rendering.
    """
    config = load_config()
    resolved_base_url = (
        base_url
        or config.get("cloud_api_url")
        or DEFAULT_CLOUD_API_URL
    ).rstrip("/")
    resolved_key = resolve_api_key(api_key)
    resolved_project = project_id or get_project_id()

    started = time.time()
    checks: List[Dict[str, Any]] = []

    with httpx.Client(timeout=CHECK_TIMEOUT, follow_redirects=True) as client:
        checks.append(check_key(client, resolved_base_url, resolved_key))
        checks.append(
            check_project(client, resolved_base_url, resolved_key, resolved_project)
        )
        checks.append(check_mcp_local())
        checks.append(check_mcp_hosted(client, resolved_key))
        checks.append(
            check_embeddings(client, resolved_base_url, resolved_key, resolved_project)
        )

    failed = [c for c in checks if c["status"] == STATUS_FAIL]
    skipped = [c for c in checks if c["status"] == STATUS_SKIP]

    return {
        "ok": not failed,
        # "degraded" is distinct from "unhealthy": a skipped check is an
        # unknown, not a confirmed failure, and conflating the two would make
        # a missing API key look like broken infrastructure.
        "status": "healthy" if not failed and not skipped else (
            "degraded" if not failed else "unhealthy"
        ),
        "api_url": resolved_base_url,
        "project_id": resolved_project,
        "duration_ms": int((time.time() - started) * 1000),
        "summary": {
            "total": len(checks),
            "passed": sum(1 for c in checks if c["status"] == STATUS_PASS),
            "failed": len(failed),
            "skipped": len(skipped),
        },
        "checks": checks,
        "failures": [
            {"name": c["name"], "code": c["code"], "fix": c["fix"]} for c in failed
        ],
    }


def _render_human(report: Dict[str, Any]) -> None:
    """Render the report as a table, matching the style of `inspect health`."""
    status = report["status"]
    color = {"healthy": "green", "degraded": "yellow"}.get(status, "red")
    icon = {"healthy": "✅", "degraded": "⚠️"}.get(status, "❌")

    console.print(
        f"\n[bold]ZeroDB Doctor:[/bold] [{color}]{icon} {status.title()}[/{color}]"
    )
    console.print(f"[dim]API: {report['api_url']}  Project: {report['project_id']}[/dim]\n")

    table = Table()
    table.add_column("Check", style="cyan")
    table.add_column("Status", style="bold")
    table.add_column("Code", style="yellow")
    table.add_column("Detail", style="dim")

    for check in report["checks"]:
        if check["status"] == STATUS_PASS:
            mark = "[green]✅ pass[/green]"
        elif check["status"] == STATUS_SKIP:
            mark = "[yellow]⚠️ skip[/yellow]"
        else:
            mark = "[red]❌ fail[/red]"
        table.add_row(check["name"], mark, check["code"], check["message"])

    console.print(table)

    failures = [c for c in report["checks"] if c["status"] != STATUS_PASS]
    if failures:
        console.print("\n[bold]Suggested fixes:[/bold]")
        for check in failures:
            console.print(f"  [cyan]{check['name']}[/cyan] ([yellow]{check['code']}[/yellow])")
            console.print(f"    {check['fix']}")

    summary = report["summary"]
    console.print(
        f"\n[dim]{summary['passed']} passed, {summary['failed']} failed, "
        f"{summary['skipped']} skipped in {report['duration_ms']}ms[/dim]"
    )


@app.callback(invoke_without_command=True)
def doctor(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Output as JSON"),
    api_key: Optional[str] = typer.Option(
        None, "--api-key", help="API key to check (overrides ZERODB_API_KEY and stored credentials)"
    ),
    project_id: Optional[str] = typer.Option(
        None, "--project-id", "-p", help="Project ID to check"
    ),
    api_url: Optional[str] = typer.Option(
        None, "--api-url", help="Override the API base URL"
    ),
):
    """
    Run a single self-check across key, project, MCP and embeddings.

    Each failure carries a classified code and a suggested fix. Exits non-zero
    when any check fails, so it can gate a script or an agent's startup.

    Examples:
        zerodb doctor
        zerodb doctor --json
        zerodb doctor --json --project-id abc123
    """
    if ctx.invoked_subcommand is not None:
        return

    report = run_checks(api_key=api_key, project_id=project_id, base_url=api_url)

    if json_output:
        # print() rather than console.print_json(): rich wraps and colorizes
        # based on terminal width, and this output is meant to be piped into
        # jq or parsed by an agent.
        print(json.dumps(report, indent=2))
    else:
        _render_human(report)

    if not report["ok"]:
        raise typer.Exit(1)


if __name__ == "__main__":
    app()
