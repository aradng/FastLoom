from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from opentelemetry import trace

from fastloom.constants import RABBIT_SCHEMA_URL
from fastloom.meta import SelfSustaining
from fastloom.settings.base import MonitoringSettings, ProjectSettings
from fastloom.signals.rabbit.middlewares import (
    RabbitPayloadTelemetryMiddleware,
)
from fastloom.signals.rabbit.settings import RabbitmqSettings
from fastloom.utils import exponential_backoff

if TYPE_CHECKING:
    from aio_pika.robust_channel import RobustChannel
    from aio_pika.robust_connection import RobustConnection
    from faststream import ExceptionMiddleware
    from faststream.rabbit import (
        RabbitExchange,
        RabbitMessage,
        RabbitQueue,
    )
    from faststream.rabbit.fastapi import RabbitRouter
    from faststream.rabbit.publisher.usecase import RabbitPublisher
    from faststream.rabbit.schemas.queue import (
        ClassicQueueArgs,
        QuorumQueueArgs,
        StreamQueueArgs,
    )

logger = logging.getLogger(__name__)


def get_rabbit_router(settings: RabbitmqSettings) -> RabbitRouter:
    # deferred: see docs/signals.md#ordering
    from faststream.rabbit.fastapi import RabbitRouter

    return RabbitRouter(
        settings.RABBIT_URI,
        schema_url=(
            f"{settings.API_PREFIX}{RABBIT_SCHEMA_URL}"
            if isinstance(settings, ProjectSettings)
            else RABBIT_SCHEMA_URL
        ),
        middlewares=(
            RabbitPayloadTelemetryMiddleware(
                tracer_provider=trace.get_tracer_provider()
            ),
        ),
    )


class RabbitSubscriptable(MonitoringSettings, RabbitmqSettings): ...


class RabbitSubscriber(SelfSustaining):
    """A class to encapsulate the common logic for RabbitMQ subscribers"""

    router: RabbitRouter
    exchange: RabbitExchange
    exc_middleware: ExceptionMiddleware
    _settings: RabbitSubscriptable
    _base_delay: int
    _max_delay: int
    _queue_prefix: str

    _topology_connection: RobustConnection | None = None
    _topology_channel: RobustChannel | None = None
    _topology_lock = asyncio.Lock()

    def __init__(
        self,
        settings: RabbitSubscriptable,
        base_delay: int = 5,
        max_delay: int = 3600 * 24,
        exceptions: list[type[Exception]] | None = None,
    ):
        """
        :param settings: settings object with
        RABBIT_URI, ENVIRONMENT, PROJECT_NAME
        :param base_delay: base delay for retrying messages
        :param max_delay: max delay for retrying messages
        :param exceptions: list of exceptions to retry

        creates a RabbitMQ router, exchange, and exception middleware \n
        example usage:
            ```
            rabbit_subscriber = RabbitSubscriber(settings)
            app.include_router(rabbit_subscriber.router)

            @rabbit_subscriber.subscriber("routing_key", with_backoff=True)
            async def handler(message: StreamMessage[IncomingMessage]): ...
            ```
        """
        from faststream import ExceptionMiddleware
        from faststream.rabbit import ExchangeType, RabbitExchange

        super().__init__()
        self._settings = settings
        if exceptions is None:
            exceptions = [Exception]
        self.router = get_rabbit_router(self._settings)
        self.exchange = RabbitExchange(
            name="amq.topic", type=ExchangeType.TOPIC, durable=True
        )
        self.exc_middleware = ExceptionMiddleware(
            handlers={exc: self._exc_handler for exc in exceptions}
        )
        self.router.broker.add_middleware(self.exc_middleware)
        self._base_delay = base_delay
        self._max_delay = max_delay
        self._queue_prefix = (
            f"{self._settings.ENVIRONMENT}_{self._settings.PROJECT_NAME}"
        )

    @classmethod
    def _get_queue_name(cls, name: str) -> str:
        return f"{cls._queue_prefix}.{name}"

    @classmethod
    def _dlx_suffix(
        cls,
    ) -> str:
        return f".{cls._settings.PROJECT_NAME}"

    @classmethod
    def _get_dlx_name(
        cls,
        routing_key: str,
    ) -> str:
        return f"{cls._get_queue_name(routing_key)}{cls._dlx_suffix()}"

    @classmethod
    def _sanitize_routing_key(cls, routing_key: str) -> str:
        return routing_key.replace("*", "__all__")

    @classmethod
    async def _get_topology_channel(cls) -> RobustChannel:
        import aio_pika

        async with cls._topology_lock:
            if (
                cls._topology_connection is None
                or cls._topology_connection.is_closed
            ):
                cls._topology_connection = await aio_pika.connect_robust(
                    cls._settings.RABBIT_URI, loop=asyncio.get_event_loop()
                )
                cls._topology_channel = None
                logging.warning("new topology connection established")

            if (
                cls._topology_channel is None
                or cls._topology_channel.is_closed
            ):
                cls._topology_channel = (
                    await cls._topology_connection.channel()
                )
                logging.warning("new topology channel established")

            return cls._topology_channel

    @classmethod
    async def _reset_topology_channel(cls) -> None:
        async with cls._topology_lock:
            if cls._topology_channel and not cls._topology_channel.is_closed:
                await cls._topology_channel.close()

            cls._topology_channel = None

    @classmethod
    def _get_queue(
        cls,
        name: str,
        durable: bool,
        auto_delete: bool,
        queue_arguments: QuorumQueueArgs
        | ClassicQueueArgs
        | StreamQueueArgs
        | None = None,
    ) -> RabbitQueue:
        """
        :param name: name of the queue
        :param durable: whether the queue is durable
        :param auto_delete: whether the queue is auto-deleted
        :return: RabbitQueue
        """
        from faststream.rabbit import RabbitQueue

        return RabbitQueue(
            name=cls._get_queue_name(cls._sanitize_routing_key(name)),
            routing_key=name,
            durable=durable,
            auto_delete=auto_delete,
            arguments=queue_arguments,
        )

    @classmethod
    async def _get_dlx_queue(
        cls,
        routing_key: str,
        delay: int,
        fallback: bool = False,
    ) -> RabbitQueue:
        """
        :param routing_key: routing key for the queue
        :param delay: delay in seconds
        :param fallback: whether this is a fallback queue
        :return: RabbitQueue

        creates a dead letter queue with specified delay
        and binds it to the exchange
        """
        from faststream.rabbit import RabbitQueue
        from faststream.rabbit.schemas.queue import ClassicQueueArgs

        suffix = ".fallback" if fallback else ""
        queue_name = (
            f"{cls._get_dlx_name(cls._sanitize_routing_key(routing_key))}"
            f".{delay}{suffix}"
        )
        dlx_routing_key = f"{routing_key}{cls._dlx_suffix()}.{delay}{suffix}"
        queue = RabbitQueue(
            name=queue_name,
            routing_key=dlx_routing_key,
            durable=True,
            arguments=ClassicQueueArgs(
                {
                    "x-dead-letter-exchange": cls.exchange.name,
                    "x-dead-letter-routing-key": (
                        f"{routing_key}{cls._dlx_suffix()}"
                    ),
                    "x-message-ttl": delay * 1000,
                    "x-expires": delay * 2000,
                }
            ),
        )

        channel = await cls._get_topology_channel()
        robust_queue = await channel.declare_queue(
            queue.name,
            durable=queue.durable,
            arguments=queue.arguments,
            auto_delete=False,
        )
        dlx_exchange = await cls.router.broker.declare_exchange(cls.exchange)
        await robust_queue.bind(
            dlx_exchange,
            routing_key=dlx_routing_key,
        )

        return queue

    @classmethod
    async def _get_ensured_dlx_queue(
        cls, routing_key: str, delay: int
    ) -> RabbitQueue:
        return await cls._get_dlx_queue(routing_key, delay)

    @classmethod
    async def _exc_handler(
        cls,
        exc: Exception,
        message: RabbitMessage,
    ):
        from aio_pika import Message

        attempt = message.headers.get("x-delivery-count", 0) + 1
        message.headers["x-delivery-count"] = attempt
        if message.raw_message.routing_key is None:
            raise exc
        if (routing_key := message.raw_message.routing_key).endswith(
            cls._dlx_suffix()
        ) and attempt > 1:
            routing_key = routing_key[: -len(cls._dlx_suffix())]

        delay = int(
            exponential_backoff(
                attempt, cls._base_delay, cls._max_delay, jitter=False
            )
        )
        queue = await cls._get_ensured_dlx_queue(routing_key, delay)

        # per-message expiration only takes effect when <= the queue's own
        # x-message-ttl (RabbitMQ applies whichever is lower) - a positive
        # jitter draw is silently clamped back down to `delay` by the queue
        # itself, so only the negative half of the range actually shows up.
        await cls.router.broker.publish(
            Message(
                body=message.body,
                headers=message.headers,
                expiration=exponential_backoff(
                    attempt, cls._base_delay, cls._max_delay
                ),
            ),
            queue=queue,
            exchange=cls.exchange,
            persist=True,
        )
        # re-raise for observability in sentry/otel
        raise exc

    @classmethod
    def _get_subscriber(
        cls,
        routing_key: str,
        durable: bool,
        auto_delete: bool,
        queue_arguments: QuorumQueueArgs
        | ClassicQueueArgs
        | StreamQueueArgs
        | None = None,
        **kwargs,
    ):
        return cls.router.subscriber(
            queue=cls._get_queue(
                routing_key,
                durable=durable,
                auto_delete=auto_delete,
                queue_arguments=queue_arguments,
            ),
            exchange=cls.exchange,
            **kwargs,
        )

    @classmethod
    def subscriber(
        cls,
        routing_key: str,
        retry_backoff: bool = False,
        durable: bool = True,
        auto_delete: bool = False,
        queue_arguments: QuorumQueueArgs
        | ClassicQueueArgs
        | StreamQueueArgs
        | None = None,
        **kwargs,
    ):
        """
        :param routing_key: routing key for the queue
        :param retry_backoff: whether to retry with backoff
        :param kwargs: additional faststream subscriber arguments
        :return: custom decorator for the subscriber
        """
        if retry_backoff and (auto_delete or not durable):
            raise ValueError(
                "retry_backoff requires durable queues and auto_delete=False"
            )

        def _inner(func):
            decorators = [
                cls._get_subscriber(
                    routing_key,
                    durable=durable,
                    auto_delete=auto_delete,
                    queue_arguments=queue_arguments,
                    **kwargs,
                )
            ]
            if retry_backoff:
                decorators.append(
                    cls._get_subscriber(
                        f"{routing_key}{cls._dlx_suffix()}",
                        durable=durable,
                        auto_delete=auto_delete,
                        **kwargs,
                    )
                )
            for decorator in decorators:
                func = decorator(func)

            return func

        return _inner

    @classmethod
    def publisher(
        cls,
        routing_key: str,
        persist: bool = True,
        schema: Any | None = None,
        **kwargs,
    ):
        """
        :param routing_key: routing key
        :param schema : pydantic schema
        :param kwargs: additional faststream subscriber arguments
        :return: persistent publisher
        """
        return cls.router.publisher(
            routing_key=routing_key,
            exchange=cls.exchange,
            schema=schema,
            persist=persist,
            **kwargs,
        )

    @classmethod
    def multi_subscriber(
        cls,
        routing_keys: list[str],
        retry_backoff: bool = False,
        durable: bool = True,
        auto_delete: bool = False,
        **kwargs,
    ):
        """
        :param routing_keys: list of routing keys for the subscribers
        :param retry_backoff: whether to retry with backoff
        :param kwargs: additional faststream subscriber arguments
        """

        def _inner(func):
            for routing_key in routing_keys:
                func = cls.subscriber(
                    routing_key,
                    retry_backoff=retry_backoff,
                    durable=durable,
                    auto_delete=auto_delete,
                    **kwargs,
                )(func)
            return func

        return _inner

    @classmethod
    def multi_publisher(
        cls,
        routing_keys: dict[str, str],
        persist: bool = True,
        schema: type | None = None,
        **kwargs,
    ) -> dict[str, RabbitPublisher]:
        """
        :param routing_keys: list of routing keys for the publishers
        :param schema: publish schema for the publishers
        :param kwargs: additional arguments for the faststream publishers
        """
        return {
            key: cls.router.publisher(
                exchange=cls.exchange,
                routing_key=routing_key,
                persist=persist,
                schema=schema,
                **kwargs,
            )
            for key, routing_key in routing_keys.items()
        }
