import importlib
import sys
from types import FunctionType, ModuleType
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import beanie
import pymongo
import pytest
from beanie import (
    Delete,
    Document,
    Insert,
    Replace,
    Save,
    SaveChanges,
    UnionDoc,
    Update,
    View,
)
from beanie.odm.actions import ActionDirections, ActionRegistry, EventTypes
from beanie.odm.utils.init import Initializer, get_index_attributes

from fastloom.db.healthcheck import (
    MongoConnectionError,
    check_mongo_connection,
)
from fastloom.db.lifehooks import destroy_db, get_models, init_db
from fastloom.db.schemas import (
    BaseTenantSettingsDocument,
    CreatedUpdatedAtSchema,
)
from fastloom.db.signals import (
    SignalsAll,
    SignalsDelete,
    SignalsInsert,
    SignalsUpdate,
)
from fastloom.launcher.schemas import App


class _InsertedDoc(SignalsInsert):
    name: str


class _UpdatedDoc(SignalsUpdate):
    name: str


class _DeletedDoc(SignalsDelete):
    name: str


class _AllSignalsDoc(SignalsAll):
    name: str


class _CustomSettingsSignalDoc(SignalsAll):
    name: str

    class Settings:  # ty: ignore[incompatible-attribute-override]
        name = "custom_signals"


class _TimestampedDoc(CreatedUpdatedAtSchema, Document):
    name: str


class _PlainDoc(Document):
    name: str


class _NamedDoc(Document):
    name: str

    class Settings:
        name = "named_docs"


class _SampleView(View):
    name: str

    class Settings:
        source = _PlainDoc
        pipeline: list[dict[str, str]] = []


class _SampleUnion(UnionDoc):
    class Settings:
        name = "sample_union"


@pytest.mark.parametrize(
    ("model", "event", "expected_hook"),
    [
        (_InsertedDoc, Insert, "_publish_post_insert"),
        (_UpdatedDoc, Replace, "_publish_post_update"),
        (_UpdatedDoc, SaveChanges, "_publish_post_update"),
        (_UpdatedDoc, Update, "_publish_post_update"),
        (_UpdatedDoc, Save, "_publish_post_update"),
        (_DeletedDoc, Delete, "_publish_post_delete"),
        (_AllSignalsDoc, Insert, "_publish_post_insert"),
        (_AllSignalsDoc, Update, "_publish_post_update"),
        (_AllSignalsDoc, Delete, "_publish_post_delete"),
    ],
)
def test_signal_document_registers_underscore_after_event_hooks(
    model: type[Document],
    event: EventTypes,
    expected_hook: str,
) -> None:
    try:
        Initializer.init_actions(model)
        actions = ActionRegistry.get_action_list(
            model, event, ActionDirections.AFTER
        )
        assert expected_hook in [
            action.__name__
            for action in actions
            if isinstance(action, FunctionType)
        ]
    finally:
        ActionRegistry.clean_actions(model)


@pytest.mark.parametrize("model", [_AllSignalsDoc, _CustomSettingsSignalDoc])
def test_signal_document_enables_state_management_via_settings(
    model: type[Document],
) -> None:
    initializer = Initializer.__new__(Initializer)
    initializer.init_settings(model)
    settings = model.get_settings()
    assert settings.use_revision is True
    assert settings.use_state_management is True
    assert settings.state_management_save_previous is True


def test_tenant_settings_document_id_has_no_redundant_index() -> None:
    assert (
        get_index_attributes(BaseTenantSettingsDocument.model_fields["id"])
        is None
    )


@pytest.mark.parametrize("event", [Insert, Replace, SaveChanges, Update])
def test_created_updated_at_registers_before_event_hook(
    event: EventTypes,
) -> None:
    try:
        Initializer.init_actions(_TimestampedDoc)
        actions = ActionRegistry.get_action_list(
            _TimestampedDoc, event, ActionDirections.BEFORE
        )
        assert "update_updated_at" in [
            action.__name__
            for action in actions
            if isinstance(action, FunctionType)
        ]
    finally:
        ActionRegistry.clean_actions(_TimestampedDoc)


def test_get_models_and_app_discover_document_view_and_union_doc() -> None:
    mod = ModuleType("fake_models")
    mod.__dict__.update(
        {
            "Document": Document,
            "View": View,
            "UnionDoc": UnionDoc,
            "PlainDoc": _PlainDoc,
            "AllSignalsDoc": _AllSignalsDoc,
            "SampleView": _SampleView,
            "SampleUnion": _SampleUnion,
        }
    )

    discovered = get_models(mod)
    assert set(discovered) == {
        _PlainDoc,
        _AllSignalsDoc,
        _SampleView,
        _SampleUnion,
    }

    app = App(models_module=mod)
    assert app.models == discovered
    assert app.stream_models == [_AllSignalsDoc]


async def test_init_db_forwards_database_models_and_recreate_views(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    init_mock = AsyncMock()
    monkeypatch.setattr(beanie, "init_beanie", init_mock)

    await init_db(
        database_name="test_db",
        models=[_PlainDoc, _SampleView],
        mongo_uri="mongodb://localhost:27017",
    )

    init_mock.assert_awaited_once()
    assert init_mock.await_args is not None
    args, kwargs = init_mock.await_args
    assert args[0].name == "test_db"
    assert kwargs == {
        "document_models": [_PlainDoc, _SampleView],
        "recreate_views": True,
    }


def _fake_client() -> MagicMock:
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    client.admin.command = AsyncMock(return_value={"ok": 1})
    client.drop_database = AsyncMock()
    db = MagicMock()
    db.drop_collection = AsyncMock()
    client.__getitem__.return_value = db
    return client


async def test_check_mongo_connection_closes_client_on_success_and_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _fake_client()
    monkeypatch.setattr(pymongo, "AsyncMongoClient", lambda *a, **kw: client)

    await check_mongo_connection("mongodb://localhost:27017")
    client.admin.command.assert_awaited_once_with("ping")
    client.__aexit__.assert_awaited_once()

    failing = _fake_client()
    failing.admin.command = AsyncMock(side_effect=RuntimeError("boom"))
    monkeypatch.setattr(pymongo, "AsyncMongoClient", lambda *a, **kw: failing)

    with pytest.raises(MongoConnectionError, match="boom"):
        await check_mongo_connection("mongodb://localhost:27017")
    failing.__aexit__.assert_awaited_once()


async def test_destroy_db_drops_every_collection_and_closes_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    initializer = Initializer.__new__(Initializer)
    for model in (_PlainDoc, _NamedDoc):
        initializer.init_settings(model)
        if model.get_settings().name is None:
            model.get_settings().name = model.__name__

    client = _fake_client()
    monkeypatch.setattr(
        "fastloom.db.lifehooks.get_mongo_client",
        AsyncMock(return_value=client),
    )

    await destroy_db(
        "test_db", [_PlainDoc, _NamedDoc], "mongodb://localhost:27017"
    )
    dropped = [
        call.args[0]
        for call in client["test_db"].drop_collection.await_args_list
    ]
    assert dropped == ["_PlainDoc", "named_docs"]
    client.__aexit__.assert_awaited_once()

    drop_db_client = _fake_client()
    monkeypatch.setattr(
        "fastloom.db.lifehooks.get_mongo_client",
        AsyncMock(return_value=drop_db_client),
    )
    await destroy_db(
        "test_db",
        [_PlainDoc],
        "mongodb://localhost:27017",
        drop_database=True,
    )
    drop_db_client.drop_database.assert_awaited_once_with("test_db")
    drop_db_client.__aexit__.assert_awaited_once()


_OPTIONAL_MONGO_MODULES = (
    "fastloom.db.lifehooks",
    "fastloom.db.schemas",
    "fastloom.db.signals",
    "fastloom.file.models",
    "fastloom.file.signals",
    "fastloom.file.utils",
)


@pytest.mark.parametrize("module_name", _OPTIONAL_MONGO_MODULES)
def test_mongo_modules_importable_without_beanie_or_pymongo(
    module_name: str,
) -> None:
    prefixes = ("beanie", "pymongo", "fastloom.db", "fastloom.file")
    saved: dict[str, Any] = {
        name: mod
        for name, mod in sys.modules.items()
        if name.startswith(prefixes)
    }
    for name in list(sys.modules):
        if name.startswith(prefixes):
            del sys.modules[name]
    sys.modules["beanie"] = None  # ty: ignore[invalid-assignment]
    sys.modules["pymongo"] = None  # ty: ignore[invalid-assignment]
    try:
        importlib.import_module(module_name)
    finally:
        for name in list(sys.modules):
            if name.startswith(prefixes):
                del sys.modules[name]
        sys.modules.update(saved)
