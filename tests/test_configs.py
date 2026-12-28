import subprocess
import sys
from pathlib import Path
from typing import ClassVar

import pytest
from pydantic import BaseModel

from fastloom.cache.lifehooks import RedisHandler
from fastloom.meta import BoundSingleton
from fastloom.settings.base import FastAPISettings
from fastloom.settings.general import BaseGeneralSettings
from fastloom.signals.kafka.depends import KafkaSubscriber
from fastloom.signals.rabbit.depends import RabbitSubscriber
from fastloom.tenant.settings import Configs
from fastloom.test.fixtures.settings import override_fields, patched_settings
from fastloom.vault.lifehooks import VaultHandler


class _ServiceSettings(BaseGeneralSettings):
    ENVIRONMENT: str = "test"
    FEATURE_FLAG: bool = False


class _TenantSettings(BaseModel):
    THEME: str = "light"


@pytest.fixture(autouse=True)
def _clean_configs():
    with Configs.unbound():
        yield


def test_singletons_use_no_custom_metaclass() -> None:
    for cls in (
        Configs,
        RedisHandler,
        KafkaSubscriber,
        RabbitSubscriber,
        VaultHandler,
    ):
        assert type(cls) is type


def test_vault_handler_enabled_defaults_false_when_unbound() -> None:
    with VaultHandler.unbound():
        assert VaultHandler.enabled is False
        with pytest.raises(AttributeError, match="not bound"):
            _ = VaultHandler.client


def test_redis_handler_enabled_defaults_false_when_unbound() -> None:
    with RedisHandler.unbound():
        assert RedisHandler.enabled is False
        with pytest.raises(AttributeError, match="not bound"):
            _ = RedisHandler.redis


def test_bound_singleton_auto_wraps_annotations() -> None:
    class AutoService(BoundSingleton):
        enabled: bool = False
        url: str
        shared: ClassVar[int] = 7

        def __init__(self, url: str) -> None:
            super().__init__()
            self.enabled = True
            self.url = url

    assert AutoService.enabled is False
    assert AutoService.shared == 7
    with pytest.raises(AttributeError, match="not bound"):
        _ = AutoService.url

    AutoService("redis://local")
    assert AutoService.enabled is True
    assert AutoService.url == "redis://local"
    assert AutoService.shared == 7


def test_bound_context_manager_restores_previous() -> None:
    class Scoped(BoundSingleton):
        label: str

        def __init__(self, label: str) -> None:
            super().__init__()
            self.label = label

    with Scoped.unbound():
        Scoped("inner")
        assert Scoped.label == "inner"
    with pytest.raises(AttributeError, match="not bound"):
        _ = Scoped.label

    outer = Scoped("outer")
    override = Scoped.__new__(Scoped)
    override.label = "override"
    with Scoped.bound(override):
        assert Scoped.label == "override"
    assert Scoped.self is outer
    assert Scoped.label == "outer"


def test_handle_is_lazy_and_reads_bound_singleton() -> None:
    tc = Configs.handle(_ServiceSettings, _TenantSettings)
    assert isinstance(tc, Configs)

    with pytest.raises(AttributeError, match="not bound"):
        _ = tc.general

    with patched_settings(
        _ServiceSettings(PROJECT_NAME="demo", FEATURE_FLAG=True),
        {"acme": _TenantSettings(THEME="dark")},
    ):
        Configs(_ServiceSettings, _TenantSettings)
        assert tc.general.PROJECT_NAME == "demo"
        assert tc.general.FEATURE_FLAG is True
        assert tc.documents_enabled is False
        assert tc.cache_enabled is False

        with override_fields(FEATURE_FLAG=False):
            assert tc.general.FEATURE_FLAG is False
        assert tc.general.FEATURE_FLAG is True


async def test_handle_tenant_lookup_and_direct_call() -> None:
    tc = Configs.handle(_ServiceSettings, _TenantSettings)

    with patched_settings(
        _ServiceSettings(PROJECT_NAME="demo"),
        {"acme": _TenantSettings(THEME="dark")},
    ):
        tc()
        tenant = await tc.get("acme")
        assert tenant.THEME == "dark"
        assert (await tc["acme"]).THEME == "dark"


def test_class_alias_and_subscript_remain_compatible() -> None:
    tc: type[Configs[_ServiceSettings, _TenantSettings]] = Configs

    with patched_settings(_ServiceSettings(PROJECT_NAME="compat")):
        tc(_ServiceSettings, _TenantSettings)
        assert tc.general.PROJECT_NAME == "compat"
        assert tc.self.general.PROJECT_NAME == "compat"
        assert Configs[FastAPISettings].general.PROJECT_NAME == "compat"


def test_handle_and_class_alias_type_check_with_ty(tmp_path: Path) -> None:
    source = tmp_path / "use_configs.py"
    source.write_text(
        "from pydantic import BaseModel\n"
        "from fastloom.settings.base import FastAPISettings\n"
        "from fastloom.tenant.settings import Configs\n"
        "class S(FastAPISettings):\n"
        "    FLAG: bool = True\n"
        "class T(BaseModel):\n"
        "    THEME: str = 'light'\n"
        "TC_HANDLE = Configs.handle(S, T)\n"
        "TC_CLASS: type[Configs[S, T]] = Configs\n"
        "def ok() -> tuple[bool, str, str]:\n"
        "    return (\n"
        "        TC_HANDLE.general.FLAG,\n"
        "        TC_CLASS.general.PROJECT_NAME,\n"
        "        Configs[FastAPISettings].general.API_PREFIX,\n"
        "    )\n"
        "def bad() -> int:\n"
        "    return TC_HANDLE.general.PROJECT_NAME\n"
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "ty",
            "check",
            "--python",
            sys.prefix,
            "--output-format",
            "concise",
            str(source),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    out = result.stdout + result.stderr
    assert result.returncode == 1, out
    assert out.count("error[") == 1, out
    assert "expected `int`, found `str`" in out
