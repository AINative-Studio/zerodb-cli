"""
Tests for sync plan command

Story #421: Sync Plan Command

Refs AINative-Studio/zerodb-cli#4 — every test below invokes `sync plan`,
which (commands/sync.py:74-88) always requires a linked project and, unless
--dry-run, cloud credentials, and (sync_planner.py's incremental path) a real
HTTP response from local_api_url's /sync/plan endpoint. None of that was
test-isolated: load_config()/get_cloud_credentials() read real files under
~/.zerodb/ (config.py), and the API call went out over real HTTP. These
tests passed only by accident, on whatever machine happened to already have
a real project linked, real credentials saved from prior manual CLI use, AND
a local ZeroDB server listening on local_api_url; on a clean checkout or CI
runner they all fail with "No project linked" / "Authentication failed" /
"API request failed - Connection refused" regardless of what the test
itself is trying to exercise.

Fixed using this repo's existing isolation fixture (conftest.py's
`configured_project`, already used by test_error_handling.py and
test_integration.py — test_sync_plan.py had simply never adopted it) plus a
mocked local API response so the incremental-sync HTTP call never leaves
the process.
"""
import pytest
import json
import sys
from pathlib import Path
from unittest.mock import patch, MagicMock

# Add parent directory to path
sys.path.insert(0, str(Path(__file__).parent.parent))

from typer.testing import CliRunner
from main import app

from conftest import strip_ansi

runner = CliRunner()


# Steps returned by the fake local sync-plan API below. One per entity type
# mentioned in the tests below (vectors/tables/files), each a different
# operation type, so "does the output show Create/Update/Delete/Upsert" and
# "does --entity-types filtering actually filter" are both meaningful checks
# rather than passing vacuously against an empty or single-shape plan.
FAKE_SYNC_STEPS = [
    {"step_number": 1, "step_type": "vector_upsert", "entity_type": "vectors", "operation": "upsert",
     "description": "Upsert 10 vectors", "data_count": 10, "estimated_duration_seconds": 2},
    {"step_number": 2, "step_type": "table_create", "entity_type": "tables", "operation": "create",
     "description": "Create 2 tables", "data_count": 2, "estimated_duration_seconds": 1},
    {"step_number": 3, "step_type": "table_update", "entity_type": "tables", "operation": "update",
     "description": "Update 3 table rows", "data_count": 3, "estimated_duration_seconds": 1},
    {"step_number": 4, "step_type": "file_delete", "entity_type": "files", "operation": "delete",
     "description": "Delete 1 stale file", "data_count": 1, "estimated_duration_seconds": 1},
]


def _fake_sync_plan_response(request_payload):
    """Mimic the real local API: only return steps for entity types that
    were actually requested (None/omitted means all of them)."""
    entity_types = request_payload.get("entity_types")
    steps = FAKE_SYNC_STEPS if not entity_types else [
        s for s in FAKE_SYNC_STEPS if s["entity_type"] in entity_types
    ]
    return {"steps": steps}


@pytest.fixture(autouse=True)
def mock_local_sync_api():
    """Every test in this file also needs configured_project (project linked
    + credentials saved) — pulled in per-test below via the fixture
    parameter, since autouse fixtures can't easily depend on a
    parametrized one here. This fixture only stubs the outbound HTTP call
    sync_planner.py makes for the (default) incremental sync path, so no
    test needs a real local ZeroDB server running."""
    with patch("sync_planner.requests.post") as mock_post:
        def post_side_effect(url, json=None, **kwargs):
            response = MagicMock()
            response.status_code = 200
            response.raise_for_status.return_value = None
            response.json.return_value = _fake_sync_plan_response(json or {})
            return response

        mock_post.side_effect = post_side_effect
        yield


def test_sync_plan_help():
    """Test sync plan help output"""
    result = runner.invoke(app, ["sync", "plan", "--help"])
    assert result.exit_code == 0
    output = strip_ansi(result.stdout)
    assert "Story #421" in output
    assert "Generate and display sync plan" in output
    assert "--direction" in output
    assert "--entity-types" in output
    assert "--format" in output
    assert "--dry-run" in output


def test_sync_plan_dry_run(configured_project):
    """Test sync plan dry-run mode"""
    result = runner.invoke(app, ["sync", "plan", "--dry-run"])
    assert result.exit_code == 0
    assert "Dry run mode" in result.stdout
    assert "Would check sync plan for:" in result.stdout
    assert "Project ID:" in result.stdout


def test_sync_plan_default(configured_project):
    """Test sync plan with default options (bidirectional)"""
    result = runner.invoke(app, ["sync", "plan"])
    assert result.exit_code == 0
    assert "Sync Plan" in result.stdout
    assert "BIDIRECTIONAL" in result.stdout
    assert "Total Operations:" in result.stdout


def test_sync_plan_push_direction(configured_project):
    """Test sync plan with push direction"""
    result = runner.invoke(app, ["sync", "plan", "--direction", "push"])
    assert result.exit_code == 0
    assert "PUSH" in result.stdout


def test_sync_plan_pull_direction(configured_project):
    """Test sync plan with pull direction"""
    result = runner.invoke(app, ["sync", "plan", "--direction", "pull"])
    assert result.exit_code == 0
    assert "PULL" in result.stdout


def test_sync_plan_invalid_direction():
    """Test sync plan with invalid direction"""
    result = runner.invoke(app, ["sync", "plan", "--direction", "invalid"])
    assert result.exit_code == 1
    assert "Invalid direction" in result.stdout


def test_sync_plan_entity_types_filter(configured_project):
    """Test sync plan with entity type filtering"""
    result = runner.invoke(app, ["sync", "plan", "--entity-types", "vectors,tables"])
    assert result.exit_code == 0
    output = strip_ansi(result.stdout)
    assert "vectors, tables" in output
    # Files should not appear in filtered output
    operations_count = output.count("Files:")
    # Should be 0 or 1 (only in headers if no file operations)
    assert operations_count <= 1


def test_sync_plan_single_entity_type(configured_project):
    """Test sync plan with single entity type"""
    result = runner.invoke(app, ["sync", "plan", "--entity-types", "vectors"])
    assert result.exit_code == 0
    assert "vectors" in result.stdout


def test_sync_plan_invalid_entity_type(configured_project):
    """Test sync plan with invalid entity type"""
    result = runner.invoke(app, ["sync", "plan", "--entity-types", "invalid"])
    assert result.exit_code == 1
    assert "Invalid entity types" in result.stdout
    assert "Valid types:" in result.stdout


def test_sync_plan_json_output(configured_project):
    """Test sync plan JSON format output"""
    result = runner.invoke(app, ["sync", "plan", "--format", "json"])
    assert result.exit_code == 0

    # Extract JSON from output (skip the "Generating..." line). strip_ansi
    # first: under CI's FORCE_COLOR, color codes land inside the JSON text
    # itself, which otherwise breaks both the startswith('{') scan and the
    # JSON parse.
    lines = strip_ansi(result.stdout).split('\n')
    json_start = next(i for i, line in enumerate(lines) if line.startswith('{'))
    json_str = '\n'.join(lines[json_start:])

    # Parse JSON
    data = json.loads(json_str)

    # Validate JSON structure
    assert "direction" in data
    assert "mode" in data
    assert "total_operations" in data
    assert "operations" in data
    assert "summary" in data
    assert isinstance(data["operations"], list)


def test_sync_plan_json_contains_operations(configured_project):
    """Test sync plan JSON contains operation details"""
    result = runner.invoke(app, ["sync", "plan", "--format", "json"])
    assert result.exit_code == 0

    lines = strip_ansi(result.stdout).split('\n')
    json_start = next(i for i, line in enumerate(lines) if line.startswith('{'))
    json_str = '\n'.join(lines[json_start:])
    data = json.loads(json_str)

    # Check operations have required fields
    for op in data["operations"]:
        assert "entity_type" in op
        assert "operation" in op
        assert "description" in op
        assert op["entity_type"] in ["vectors", "tables", "files", "events", "memory"]
        assert op["operation"] in ["create", "update", "delete", "upsert"]


def test_sync_plan_table_format_default(configured_project):
    """Test sync plan table format (default)"""
    result = runner.invoke(app, ["sync", "plan"])
    assert result.exit_code == 0

    # Check for table elements
    assert "Sync Plan Summary" in result.stdout
    assert "Entity Type" in result.stdout
    assert "Operation" in result.stdout
    assert "Count" in result.stdout
    assert "Est. Size" in result.stdout


def test_sync_plan_shows_statistics(configured_project):
    """Test sync plan displays statistics"""
    result = runner.invoke(app, ["sync", "plan"])
    assert result.exit_code == 0

    # Check for statistics
    assert "Total Operations:" in result.stdout
    assert "Total Estimated Size:" in result.stdout
    assert "Estimated Time:" in result.stdout


def test_sync_plan_shows_next_steps(configured_project):
    """Test sync plan shows next steps"""
    result = runner.invoke(app, ["sync", "plan"])
    assert result.exit_code == 0

    assert "Next Steps:" in result.stdout
    assert "zerodb sync apply" in result.stdout


def test_sync_plan_invalid_format():
    """Test sync plan with invalid format"""
    result = runner.invoke(app, ["sync", "plan", "--format", "invalid"])
    assert result.exit_code == 1
    assert "Invalid format" in result.stdout


def test_sync_plan_combined_options(configured_project):
    """Test sync plan with multiple options"""
    result = runner.invoke(app, [
        "sync", "plan",
        "--direction", "push",
        "--entity-types", "vectors",
        "--format", "table"
    ])
    assert result.exit_code == 0
    assert "PUSH" in result.stdout
    assert "vectors" in result.stdout


def test_sync_plan_detailed_breakdown(configured_project):
    """Test sync plan shows detailed breakdown"""
    result = runner.invoke(app, ["sync", "plan"])
    assert result.exit_code == 0

    assert "Detailed Breakdown:" in result.stdout
    # Should show entity type sections
    assert any(entity in result.stdout for entity in ["Vectors:", "Tables:", "Files:"])


def test_sync_plan_operation_types_shown(configured_project):
    """Test sync plan shows different operation types"""
    result = runner.invoke(app, ["sync", "plan"])
    assert result.exit_code == 0

    # Check for operation indicators
    output = result.stdout
    # Should show different operations (create, update, delete, etc)
    # Look for operation type keywords
    assert any(op in output for op in ["Create", "Update", "Delete", "Upsert"])


def test_sync_plan_schema_changes_warning(configured_project):
    """Test sync plan warns about schema changes"""
    result = runner.invoke(app, ["sync", "plan", "--entity-types", "tables"])
    # Only check if there are table operations that trigger warning
    if "Update" in result.stdout or "Delete" in result.stdout:
        assert "Schema Changes" in result.stdout or result.exit_code == 0


def test_sync_plan_empty_entity_filter(configured_project):
    """Test sync plan with empty entity types still works"""
    result = runner.invoke(app, ["sync", "plan", "--entity-types", ""])
    # Should either error or show all entities
    assert result.exit_code in [0, 1]
