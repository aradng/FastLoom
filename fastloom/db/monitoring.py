from bson import json_util
from opentelemetry.trace import Span
from pymongo import monitoring


def response_hook(span: Span, event: monitoring.CommandSucceededEvent) -> None:
    if span and span.is_recording():
        span.set_attribute(
            "db.mongodb.server_reply",
            json_util.dumps(event.reply, default=str),
        )
