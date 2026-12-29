import importlib
import sys

import pytest

_AFFECTED_PREFIXES = (
    "aio_pika",
    "aredis_om",
    "beanie",
    "bson",
    "confluent_kafka",
    "faststream",
    "hvac",
    "pymongo",
    "UnleashClient",
    "redis",
    "redis_fastapi",
    "fastloom.extras",
    "fastloom.credentials",
    "fastloom.signals",
    "fastloom.vault",
    "fastloom.cache",
    "fastloom.flags",
    "fastloom.db",
    "fastloom.file",
    "fastloom.tenant.depends",
    "fastloom.tenant.settings",
    "fastloom.tenant.utils",
    "fastloom.mcp.lifehooks",
    "fastloom.launcher",
)

_MODULES = (
    "fastloom.credentials",
    "fastloom.signals.rabbit.settings",
    "fastloom.signals.rabbit.depends",
    "fastloom.signals.rabbit.middlewares",
    "fastloom.signals.rabbit.healthcheck",
    "fastloom.signals.kafka.schemas",
    "fastloom.signals.kafka.settings",
    "fastloom.signals.kafka.depends",
    "fastloom.signals.kafka.healthcheck",
    "fastloom.vault.settings",
    "fastloom.vault.schemas",
    "fastloom.vault.lifehooks",
    "fastloom.vault.utils",
    "fastloom.vault.db",
    "fastloom.cache.settings",
    "fastloom.cache.credentials",
    "fastloom.cache.lifehooks",
    "fastloom.cache.healthcheck",
    "fastloom.cache.http",
    "fastloom.flags.settings",
    "fastloom.flags.lifehooks",
    "fastloom.flags.schemas",
    "fastloom.db.settings",
    "fastloom.db.lifehooks",
    "fastloom.db.healthcheck",
    "fastloom.db.transactions",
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
    "no-mongo": ("beanie", "bson", "pymongo"),
    "no-vault": ("hvac",),
    "no-unleash": ("UnleashClient",),
    "no-redis": ("redis", "aredis_om"),
    "no-redis-fastapi": ("redis_fastapi",),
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
        for name, mod in saved.items():
            parent_name, sep, attr = name.rpartition(".")
            if sep and (parent := sys.modules.get(parent_name)) is not None:
                setattr(parent, attr, mod)


@pytest.mark.parametrize(
    "missing", _MISSING.values(), ids=_MISSING.keys(), indirect=True
)
def test_importable_when_optional_dep_missing(missing):
    for module_name in _MODULES:
        importlib.import_module(module_name)
