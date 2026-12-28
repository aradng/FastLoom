import importlib
import sys

import pytest

_AFFECTED_PREFIXES = (
    "aio_pika",
    "confluent_kafka",
    "faststream",
    "hvac",
    "UnleashClient",
    "fastloom.extras",
    "fastloom.signals",
    "fastloom.vault",
    "fastloom.flags",
    "fastloom.db.sql",
    "fastloom.tenant.depends",
    "fastloom.tenant.settings",
    "fastloom.tenant.utils",
    "fastloom.mcp.lifehooks",
    "fastloom.launcher",
)

_MODULES = (
    "fastloom.signals.rabbit.depends",
    "fastloom.signals.rabbit.middlewares",
    "fastloom.signals.rabbit.healthcheck",
    "fastloom.signals.kafka.depends",
    "fastloom.signals.kafka.healthcheck",
    "fastloom.vault.settings",
    "fastloom.vault.schemas",
    "fastloom.vault.lifehooks",
    "fastloom.vault.utils",
    "fastloom.vault.db",
    "fastloom.flags.settings",
    "fastloom.flags.lifehooks",
    "fastloom.flags.depends",
    "fastloom.flags.schema",
    "fastloom.db.sql.manager",
    "fastloom.db.signals",
    "fastloom.file.signals",
    "fastloom.tenant.depends",
    "fastloom.tenant.settings",
    "fastloom.tenant.utils",
    "fastloom.launcher.schemas",
    "fastloom.launcher.main",
)

_MISSING = {
    "kafka-only": ("aio_pika",),
    "rabbit-only": ("confluent_kafka",),
    "no-broker": ("faststream",),
    "no-vault": ("hvac",),
    "no-unleash": ("UnleashClient",),
}


def _drop_affected_modules():
    for name in list(sys.modules):
        if name.startswith(_AFFECTED_PREFIXES):
            del sys.modules[name]


@pytest.fixture
def missing(request):
    """`sys.modules[name] = None` fakes "not installed" for import/find_spec"""
    saved = {
        name: mod
        for name, mod in sys.modules.items()
        if name.startswith(_AFFECTED_PREFIXES)
    }
    _drop_affected_modules()
    for name in request.param:
        sys.modules[name] = None  # ty: ignore[invalid-assignment]
    try:
        yield
    finally:
        _drop_affected_modules()
        sys.modules.update(saved)


@pytest.mark.parametrize(
    "missing", _MISSING.values(), ids=_MISSING.keys(), indirect=True
)
@pytest.mark.parametrize("module_name", _MODULES)
def test_importable_when_optional_dep_missing(missing, module_name):
    importlib.import_module(module_name)
