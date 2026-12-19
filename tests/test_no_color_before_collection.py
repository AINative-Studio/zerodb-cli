"""Test output must be plain text even when CI sets FORCE_COLOR.

Refs #9. NO_COLOR only removes colors; Rich still emits bold/style escape
codes when FORCE_COLOR makes it treat CliRunner's output as a terminal. That
split "1.1.0" into "1.\\x1b[1m1.0" and broke a plain-text assertion on
`zerodb version`. The test session therefore clears FORCE_COLOR before
collection, so no module-level Console is built in forced-terminal mode.
"""
import os

from typer.testing import CliRunner


def test_force_color_is_cleared_for_the_session():
    assert "FORCE_COLOR" not in os.environ


def test_version_output_has_no_escape_codes():
    from main import app

    result = CliRunner().invoke(app, ["version"])
    assert result.exit_code == 0
    assert "\x1b[" not in result.output
