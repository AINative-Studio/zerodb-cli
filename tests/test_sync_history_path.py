"""Refs #11: the sync history file must follow config.CONFIG_DIR at call
time, so config-isolation fixtures (and any runtime CONFIG_DIR change)
keep writes out of the real ~/.zerodb directory."""
from pathlib import Path
from unittest.mock import patch

import config
import commands.sync_enhanced as sync_enhanced


def test_history_path_follows_config_dir_patched_after_import(tmp_path):
    fake_dir = tmp_path / ".zerodb"
    with patch.object(config, "CONFIG_DIR", fake_dir):
        assert sync_enhanced._history_file() == fake_dir / "sync_history.json"


def test_no_import_time_history_constant():
    assert not hasattr(sync_enhanced, "SYNC_HISTORY_FILE")
