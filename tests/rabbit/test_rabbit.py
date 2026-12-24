from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aio_pika
import pytest

from fastloom.signals.rabbit.depends import RabbitSubscriber
from fastloom.signals.rabbit.healthcheck import (
    RabbitConnectionError,
    check_rabbit_connection,
    get_healthcheck,
)
from fastloom.signals.rabbit.middlewares import (
    RabbitPayloadTelemetrySettingsProvider,
)


async def test_rabbit_healthcheck_passes_when_ping_returns_true() -> None:
    router = MagicMock()
    router.broker.ping = AsyncMock(return_value=True)

    await get_healthcheck(router)()
    router.broker.ping.assert_awaited_once_with(timeout=5)


async def test_rabbit_healthcheck_fails_when_ping_returns_false() -> None:
    router = MagicMock()
    router.broker.ping = AsyncMock(return_value=False)

    with pytest.raises(RabbitConnectionError, match="did not respond"):
        await check_rabbit_connection(router)


async def test_rabbit_healthcheck_wraps_ping_exception() -> None:
    router = MagicMock()
    router.broker.ping = AsyncMock(side_effect=RuntimeError("conn lost"))

    with pytest.raises(RabbitConnectionError, match="conn lost"):
        await check_rabbit_connection(router)


@pytest.mark.parametrize(
    ("raw_body", "expected"),
    [
        (b'{"ok": true}', '{"ok": true}'),
        (b"\x80\xff", "\ufffd\ufffd"),
    ],
)
def test_rabbit_telemetry_decodes_utf8_and_binary_bodies(
    raw_body: bytes,
    expected: str,
) -> None:
    provider = RabbitPayloadTelemetrySettingsProvider()
    msg = SimpleNamespace(
        body=raw_body,
        raw_message=SimpleNamespace(
            exchange="amq.topic",
            routing_key="events.test",
            delivery_tag=1,
        ),
        message_id="msg-1",
        correlation_id=None,
    )

    attrs = provider.get_consume_attrs_from_message(msg)  # type: ignore[arg-type]
    assert attrs["messaging.message.body"] == expected


async def test_topology_channel_connects_without_loop_kwarg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_channel = MagicMock(is_closed=False)
    fake_conn = MagicMock(is_closed=False)
    fake_conn.channel = AsyncMock(return_value=fake_channel)
    connect_mock = AsyncMock(return_value=fake_conn)
    monkeypatch.setattr(aio_pika, "connect_robust", connect_mock)

    saved_conn = RabbitSubscriber._topology_connection
    saved_channel = RabbitSubscriber._topology_channel
    saved_settings = getattr(RabbitSubscriber, "_settings", None)
    RabbitSubscriber._topology_connection = None
    RabbitSubscriber._topology_channel = None
    RabbitSubscriber._settings = SimpleNamespace(  # type: ignore[assignment]
        RABBIT_URI="amqp://guest:guest@localhost:5672/"
    )
    try:
        channel = await RabbitSubscriber._get_topology_channel()
        assert channel is fake_channel
        connect_mock.assert_awaited_once_with(
            "amqp://guest:guest@localhost:5672/"
        )
    finally:
        RabbitSubscriber._topology_connection = saved_conn
        RabbitSubscriber._topology_channel = saved_channel
        if saved_settings is None:
            delattr(RabbitSubscriber, "_settings")
        else:
            RabbitSubscriber._settings = saved_settings
