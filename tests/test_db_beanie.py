from types import ModuleType
from unittest.mock import AsyncMock

import beanie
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
from beanie.odm.utils.init import Initializer

from fastloom.db.lifehooks import get_models, init_db
from fastloom.db.schemas import CreatedUpdatedAtSchema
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


class _TimestampedDoc(CreatedUpdatedAtSchema, Document):
    name: str


class _PlainDoc(Document):
    name: str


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
        assert expected_hook in [action.__name__ for action in actions]
    finally:
        ActionRegistry.clean_actions(model)


@pytest.mark.parametrize("event", [Insert, Replace, SaveChanges, Update])
def test_created_updated_at_registers_before_event_hook(
    event: EventTypes,
) -> None:
    try:
        Initializer.init_actions(_TimestampedDoc)
        actions = ActionRegistry.get_action_list(
            _TimestampedDoc, event, ActionDirections.BEFORE
        )
        assert "update_updated_at" in [action.__name__ for action in actions]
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
