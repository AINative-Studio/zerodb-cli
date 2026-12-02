"""Guards the built-in environment host list.

`zerodb env use staging` configured `https://staging-api.ainative.studio`, a
host that has never resolved:

    host staging-api.ainative.studio -> NXDOMAIN (3)
    curl                             -> 000 (connection failure)

Confirmed in the published wheel (`zerodb_cli-1.0.0-py3-none-any.whl`,
`commands/env.py:30`), so installed users were affected, not just the repo.

The failure mode is poor: selecting the environment succeeds, and every command
afterwards fails with a bare connection error that points at the network rather
than at the config.

There was no test covering ENVIRONMENTS at all, which is how this shipped. These
checks are offline and structural by default; the DNS/HTTP check is opt-in via
CHECK_ENV_HOSTS_LIVE=1 so the suite stays deterministic and network-free.
"""
from __future__ import annotations

import os
import socket
from urllib.parse import urlparse

import pytest

from commands.env import ENVIRONMENTS

# Hosts confirmed dead. These must never return to the config.
KNOWN_DEAD_HOSTS = {"staging-api.ainative.studio"}


def _host_of(url: str) -> str:
    return urlparse(url).hostname or ""


class TestEnvironmentsStructure:
    def test_expected_environments_exist(self):
        assert set(ENVIRONMENTS) >= {"local", "staging", "production"}

    def test_every_environment_has_an_api_url(self):
        for name, cfg in ENVIRONMENTS.items():
            assert cfg.get("api_url"), f"{name} has no api_url"
            assert _host_of(cfg["api_url"]), f"{name} api_url has no host"

    def test_no_known_dead_hosts(self):
        for name, cfg in ENVIRONMENTS.items():
            host = _host_of(cfg["api_url"])
            assert host not in KNOWN_DEAD_HOSTS, (
                f"environment {name!r} points at {host!r}, which does not "
                "resolve — `env use` would silently configure a dead host"
            )

    def test_remote_environments_use_https(self):
        for name, cfg in ENVIRONMENTS.items():
            if name == "local":
                continue
            assert cfg["api_url"].startswith("https://"), (
                f"{name} should use https, got {cfg['api_url']!r}"
            )

    def test_staging_and_production_are_distinct(self):
        """A staging entry pointing at production would be worse than a dead one."""
        assert (
            ENVIRONMENTS["staging"]["api_url"]
            != ENVIRONMENTS["production"]["api_url"]
        ), "staging and production resolve to the same host"


@pytest.mark.skipif(
    os.getenv("CHECK_ENV_HOSTS_LIVE") != "1",
    reason="set CHECK_ENV_HOSTS_LIVE=1 to resolve configured hosts over DNS",
)
class TestEnvironmentHostsResolve:
    def test_every_remote_host_resolves(self):
        unresolvable = []
        for name, cfg in ENVIRONMENTS.items():
            if name == "local":
                continue
            host = _host_of(cfg["api_url"])
            try:
                socket.getaddrinfo(host, 443)
            except socket.gaierror as exc:
                unresolvable.append(f"{name} -> {host} ({exc})")
        assert unresolvable == [], f"unresolvable hosts: {unresolvable}"
