from __future__ import annotations

import os
import shutil
import signal
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

import fastloom.launcher.main as launcher_main
from fastloom.cache.lifehooks import RedisHandler
from fastloom.launcher.settings import LauncherSettings
from fastloom.launcher.utils import (
    configure_reload_hooks,
    reload_app,
    reload_marker_path,
)
from fastloom.tenant.handler import init_settings_endpoints
from fastloom.tenant.settings import Configs
from fastloom.vault.lifehooks import VaultHandler


@pytest.fixture(autouse=True)
def _clean_reload_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("FASTLOOM_GRANIAN_PID", raising=False)
    monkeypatch.delenv("FASTLOOM_RELOAD_DIR", raising=False)
    monkeypatch.delenv("FASTLOOM_RELOAD_GEN", raising=False)
    yield
    if reload_dir := os.environ.get("FASTLOOM_RELOAD_DIR"):
        shutil.rmtree(reload_dir, ignore_errors=True)


def test_launcher_respawn_settings_validation() -> None:
    defaults = LauncherSettings()
    assert defaults.RESPAWN_INTERVAL == 3.5
    assert defaults.WORKERS_LIFETIME is None
    assert defaults.WORKERS_KILL_TIMEOUT is None

    boundaries = LauncherSettings(
        WORKERS_LIFETIME=60, RESPAWN_INTERVAL=0.0, WORKERS_KILL_TIMEOUT=1
    )
    assert boundaries.WORKERS_LIFETIME == 60
    assert boundaries.RESPAWN_INTERVAL == 0.0
    assert boundaries.WORKERS_KILL_TIMEOUT == 1

    with pytest.raises(ValidationError):
        LauncherSettings(WORKERS_LIFETIME=59)
    with pytest.raises(ValidationError):
        LauncherSettings(RESPAWN_INTERVAL=-1.0)
    with pytest.raises(ValidationError):
        LauncherSettings(WORKERS_KILL_TIMEOUT=0)


def test_reload_app_gating_dedup_errors_and_concurrency(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    ppid = os.getppid()
    with patch("fastloom.launcher.utils.os.kill") as mock_kill:
        assert reload_app() is False
        mock_kill.assert_not_called()

        monkeypatch.setenv("FASTLOOM_GRANIAN_PID", "not-a-pid")
        monkeypatch.setenv("FASTLOOM_RELOAD_DIR", str(tmp_path))
        assert reload_app() is False
        mock_kill.assert_not_called()

        monkeypatch.setenv("FASTLOOM_GRANIAN_PID", str(ppid + 999))
        assert reload_app() is False
        mock_kill.assert_not_called()

        # Unset FASTLOOM_RELOAD_GEN defaults to generation 0
        monkeypatch.setenv("FASTLOOM_GRANIAN_PID", str(ppid))
        assert reload_app() is True
        mock_kill.assert_called_once_with(ppid, signal.SIGHUP)
        assert reload_marker_path(tmp_path, 0).exists()

        # Duplicate in same generation is suppressed
        assert reload_app() is False
        mock_kill.assert_called_once_with(ppid, signal.SIGHUP)

        # Next generation races cleanly across N concurrent callers
        monkeypatch.setenv("FASTLOOM_RELOAD_GEN", "1")
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: reload_app(), range(8)))
        assert results.count(True) == 1
        assert results.count(False) == 7
        assert mock_kill.call_count == 2

        # Non-FileExistsError OSError logs and refuses to send SIGHUP
        monkeypatch.setenv("FASTLOOM_RELOAD_GEN", "2")
        with (
            patch(
                "fastloom.launcher.utils.os.open",
                side_effect=PermissionError("read-only"),
            ),
            caplog.at_level("WARNING"),
        ):
            assert reload_app() is False
        assert "skipping SIGHUP" in caplog.text
        assert mock_kill.call_count == 2

        # If os.kill fails, marker is unlinked so retry is not wedged
        mock_kill.side_effect = ProcessLookupError("gone")
        with pytest.raises(ProcessLookupError):
            reload_app()
        assert not reload_marker_path(tmp_path, 2).exists()


def test_configure_reload_hooks_and_main_forwarding(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    on_reload_cbs: list = []
    on_shutdown_cbs: list = []

    class _FakeServer:
        def on_reload(self, fn):
            on_reload_cbs.append(fn)
            return fn

        def on_shutdown(self, fn):
            on_shutdown_cbs.append(fn)
            return fn

    server = _FakeServer()
    reload_dir = configure_reload_hooks(server, 12345)
    assert reload_dir.exists()
    assert os.environ["FASTLOOM_GRANIAN_PID"] == "12345"
    assert os.environ["FASTLOOM_RELOAD_DIR"] == str(reload_dir)
    assert os.environ["FASTLOOM_RELOAD_GEN"] == "0"

    reload_marker_path(reload_dir, 0).touch()
    on_reload_cbs[0]()
    assert os.environ["FASTLOOM_RELOAD_GEN"] == "1"
    # Gen 0 marker stays alive while gen 0 workers finish rolling
    assert reload_marker_path(reload_dir, 0).exists()

    reload_marker_path(reload_dir, 1).touch()
    on_reload_cbs[0]()
    assert os.environ["FASTLOOM_RELOAD_GEN"] == "2"
    assert not reload_marker_path(reload_dir, 0).exists()
    assert reload_marker_path(reload_dir, 1).exists()

    on_shutdown_cbs[0]()
    assert not reload_dir.exists()

    # main() reads only LauncherSettings from tenants.yaml (never binding
    # Configs, VaultHandler, or RedisHandler in the Granian master process),
    # forwards respawn settings, and warns when DEBUG + WORKERS_LIFETIME.
    (tmp_path / "tenants.yaml").write_text(
        "\n".join(
            [
                "default:",
                "  DEBUG: true",
                "  WORKERS_LIFETIME: 1800",
                "  RESPAWN_INTERVAL: 5.0",
                "  WORKERS_KILL_TIMEOUT: 15",
                "  VAULT_ADDR: http://vault-proxy:8200",
                "  REDIS_URL: redis://redis:6379/0",
                "  REDIS_VAULT: redis-role",
                "  SECRET_VAL: vault://app/prod#secret",
            ]
        )
    )
    monkeypatch.chdir(tmp_path)
    granian_cls = MagicMock()
    monkeypatch.setattr(launcher_main, "Granian", granian_cls)

    with (
        Configs.unbound(),
        VaultHandler.unbound(),
        RedisHandler.unbound(),
        caplog.at_level("WARNING"),
    ):
        launcher_main.main()
        assert Configs._self is None
        assert VaultHandler._self is None
        assert RedisHandler._self is None
    assert "WORKERS_LIFETIME is ignored" in caplog.text
    assert granian_cls.call_args.kwargs["workers_lifetime"] == 1800
    assert granian_cls.call_args.kwargs["respawn_interval"] == 5.0
    assert granian_cls.call_args.kwargs["workers_kill_timeout"] == 15


def test_reload_endpoint_calls_reload_app(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ppid = os.getppid()
    monkeypatch.setenv("FASTLOOM_GRANIAN_PID", str(ppid))
    monkeypatch.setenv("FASTLOOM_RELOAD_DIR", str(tmp_path))
    app = FastAPI()
    init_settings_endpoints(app, MagicMock())
    with (
        patch("fastloom.launcher.utils.os.kill") as mock_kill,
        TestClient(app) as client,
    ):
        assert client.get("/reload").status_code == 200
        assert client.get("/reload").status_code == 200
    mock_kill.assert_called_once_with(ppid, signal.SIGHUP)
