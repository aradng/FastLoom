import json
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

from bson import Decimal128, MaxKey, MinKey, Regex, encode
from bson.raw_bson import RawBSONDocument

from fastloom.db.monitoring import response_hook


def _capture(reply: Any) -> Any:
    span = MagicMock()
    span.is_recording.return_value = True
    response_hook(
        span,
        SimpleNamespace(reply=reply),  # ty: ignore[invalid-argument-type]
    )
    span.set_attribute.assert_called_once()
    attr, serialized = span.set_attribute.call_args.args
    assert attr == "db.mongodb.server_reply"
    return json.loads(serialized)


def test_a_raw_write_reply_serializes() -> None:
    reply = RawBSONDocument(encode({"n": 1, "updatedExisting": True}))

    assert _capture(reply) == {"n": 1, "updatedExisting": True}


def test_bson_types_inside_a_raw_reply_still_convert() -> None:
    reply = RawBSONDocument(encode({"cost": Decimal128("0.0141")}))

    assert _capture(reply) == {"cost": {"$numberDecimal": "0.0141"}}


def test_a_decoded_decimal_serializes() -> None:
    assert _capture({"cost": Decimal("0.0141")}) == {"cost": "0.0141"}


def test_the_remaining_bson_scalars_serialize() -> None:
    reply = {"r": Regex("^a", "i"), "lo": MinKey(), "hi": MaxKey()}

    assert _capture(reply) == {
        "r": {"$regularExpression": {"pattern": "^a", "options": "i"}},
        "lo": {"$minKey": 1},
        "hi": {"$maxKey": 1},
    }
