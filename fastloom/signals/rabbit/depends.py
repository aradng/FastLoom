from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from typing import TYPE_CHECKING, Any, ClassVar

from opentelemetry import trace

from fastloom.constants import RABBIT_SCHEMA_URL
from fastloom.credentials import CredentialProvider, resolve_credentials
from fastloom.meta import BoundSingleton
from fastloom.settings.base import MonitoringSettings
from fastloom.signals.rabbit.middlewares import (
    RabbitPayloadTelemetryMiddleware,
)
from fastloom.signals.rabbit.settings import RabbitmqSettings
from fastloom.utils import exponential_backoff

if TYPE_CHECKING:
    from aio_pika.abc import (
        AbstractRobustChannel,
        AbstractRobustConnection,
    )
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
    from starlette.types import Lifespan

logger = logging.getLogger(__name__)


def _make_credential_connection_class(
    get_provider: Callable[[], Awaitable[CredentialProvider]],
) -> type[AbstractRobustConnection]:
    from aio_pika.exceptions import (
        CONNECTION_EXCEPTIONS,
        AMQPConnectionError,
        AuthenticationError,
        ProbableAuthenticationError,
    )
    from aio_pika.robust_connection import RobustConnection

    class _CredentialRobustConnection(RobustConnection):
        # NOTE: aio-pika calls this mangled hook on every connect/reconnect.
        # Non-CONNECTION_EXCEPTIONS errors bypass RobustConnection's fail_fast
        # handling and wedge broker.start() forever, so wrap them.
        async def _RobustConnection__connect_transport(self) -> None:
            try:
                provider = await get_provider()
                creds = await provider.get_credentials_async()
            except CONNECTION_EXCEPTIONS:
                raise
            except Exception as exc:
                raise AMQPConnectionError(
                    f"Failed to acquire RabbitMQ credentials: {exc}"
                ) from exc
            self.url = self.url.with_user(creds[0]).with_password(creds[1])
            try:
                await super()._RobustConnection__connect_transport()  # ty: ignore[missing-attribute]
            except (AuthenticationError, ProbableAuthenticationError):
                try:
                    refreshed = await provider.on_auth_error(*creds)
                except CONNECTION_EXCEPTIONS:
                    raise
                except Exception as exc:
                    raise AMQPConnectionError(
                        f"Failed to refresh RabbitMQ credentials: {exc}"
                    ) from exc
                if refreshed is None:
                    raise
                self.url = self.url.with_user(refreshed[0]).with_password(
                    refreshed[1]
                )
                await super()._RobustConnection__connect_transport()  # ty: ignore[missing-attribute]

    return _CredentialRobustConnection


def get_rabbit_router(
    settings: RabbitmqSettings,
    *,
    connection_class: type[AbstractRobustConnection] | None = None,
    lifespan: Lifespan[Any] | None = None,
) -> RabbitRouter:
    # deferred: see docs/signals.md#ordering
    from faststream.rabbit.fastapi import RabbitRouter

    router = RabbitRouter(
        settings.RABBIT_URI,
        schema_url=RABBIT_SCHEMA_URL,
        lifespan=lifespan,
        middlewares=(
            RabbitPayloadTelemetryMiddleware(
                tracer_provider=trace.get_tracer_provider()
            ),
        ),
    )
    if connection_class is not None:
        # NOTE: FastStream 0.7.x passes _connection_kwargs straight to
        # aio_pika.connect_robust without exposing connection_class in __init__
        router.broker._connection_kwargs["connection_class"] = connection_class
    return router


class RabbitSubscriptable(MonitoringSettings, RabbitmqSettings): ...


class RabbitSubscriber(BoundSingleton):
    """A class to encapsulate the common logic for RabbitMQ subscribers"""

    router: RabbitRouter
    exchange: RabbitExchange
    exc_middleware: ExceptionMiddleware
    _settings: RabbitSubscriptable
    _base_delay: int
    _max_delay: int
    _queue_prefix: str
    _credentials: CredentialProvider | None
    _owns_credentials: bool
    _credentials_lock: asyncio.Lock | None
    _credentials_lock_loop: asyncio.AbstractEventLoop | None
    _closed: bool
    _connection_class: type[AbstractRobustConnection] | None

    _topology_connection: ClassVar[AbstractRobustConnection | None] = None
    _topology_channel: ClassVar[AbstractRobustChannel | None] = None
    _topology_lock: ClassVar[asyncio.Lock | None] = None
    _topology_lock_loop: ClassVar[asyncio.AbstractEventLoop | None] = None

    def __init__(
        self,
        settings: RabbitSubscriptable,
        base_delay: int = 5,
        max_delay: int = 3600 * 24,
        exceptions: list[type[Exception]] | None = None,
        *,
        credentials: CredentialProvider | None = None,
    ) -> None:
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

        self._settings = settings
        self._credentials = credentials
        self._owns_credentials = (
            credentials is None and settings.RABBIT_VAULT is not None
        )
        self._credentials_lock = None
        self._credentials_lock_loop = None
        self._closed = False
        self._connection_class = None
        if exceptions is None:
            exceptions = [Exception]
        if credentials is not None or settings.RABBIT_VAULT is not None:
            self._connection_class = _make_credential_connection_class(
                self._get_credentials
            )
        self.router = get_rabbit_router(
            self._settings,
            connection_class=self._connection_class,
            lifespan=self._lifespan,
        )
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
        super().__init__()

    def _get_credentials_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if (
            self._credentials_lock is None
            or self._credentials_lock_loop is not loop
        ):
            self._credentials_lock = asyncio.Lock()
            self._credentials_lock_loop = loop
        return self._credentials_lock

    @classmethod
    def _get_topology_lock(cls) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if cls._topology_lock is None or cls._topology_lock_loop is not loop:
            cls._topology_lock = asyncio.Lock()
            cls._topology_lock_loop = loop
        return cls._topology_lock

    @asynccontextmanager
    async def _lifespan(self, _app: Any) -> AsyncGenerator[None, None]:
        self._closed = False
        try:
            yield
        finally:
            await self.close_resources()

    async def _get_credentials(self) -> CredentialProvider:
        from aio_pika.exceptions import AMQPConnectionError

        if self._closed:
            raise AMQPConnectionError("RabbitSubscriber is closed")
        if self._credentials is not None:
            return self._credentials
        async with self._get_credentials_lock():
            if self._closed:
                raise AMQPConnectionError("RabbitSubscriber is closed")
            if self._credentials is None:
                vault_cfg = self._settings.RABBIT_VAULT
                if vault_cfg is None:
                    raise AMQPConnectionError(
                        "RabbitMQ credentials are not configured"
                    )
                provider = await asyncio.to_thread(
                    lambda: resolve_credentials(vault_cfg, engine="rabbitmq")
                )
                if self._closed:
                    try:
                        await provider.close()
                    except Exception:
                        logger.warning(
                            "Failed to close discarded RabbitMQ credential "
                            "provider",
                            exc_info=True,
                        )
                    raise AMQPConnectionError("RabbitSubscriber is closed")
                self._credentials = provider
            return self._credentials

    async def close_resources(self) -> None:
        self._closed = True
        # NOTE: FastStream 0.7.x StreamRouter._wrap_lifespan sets
        # _lifespan_started=True and never resets it in broker.stop(), which
        # would skip _start_broker() on subsequent lifespan cycles.
        self.router._lifespan_started = False
        cls = type(self)
        async with cls._get_topology_lock():
            channel = cls._topology_channel
            cls._topology_channel = None
            if channel is not None and not channel.is_closed:
                with suppress(Exception):
                    await channel.close()
            connection = cls._topology_connection
            cls._topology_connection = None
            if connection is not None and not connection.is_closed:
                with suppress(Exception):
                    await connection.close()
        async with self._get_credentials_lock():
            provider = self._credentials
            owns = self._owns_credentials
            if owns and provider is not None:
                self._credentials = None
        if owns and provider is not None:
            try:
                await provider.close()
            except Exception:
                logger.warning(
                    "Failed to close RabbitMQ credential provider",
                    exc_info=True,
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
    async def _get_topology_channel(cls) -> AbstractRobustChannel:
        import aio_pika

        async with cls._get_topology_lock():
            if (
                cls._topology_connection is None
                or cls._topology_connection.is_closed
            ):
                cls._topology_connection = await aio_pika.connect_robust(
                    cls._settings.RABBIT_URI,
                    connection_class=(
                        cls._connection_class
                        if cls._connection_class is not None
                        else aio_pika.RobustConnection
                    ),
                )
                cls._topology_channel = None
                logging.warning("new topology connection established")

            channel = cls._topology_channel
            if channel is None or channel.is_closed:
                channel = await cls._topology_connection.channel()
                cls._topology_channel = channel
                logging.warning("new topology channel established")

            return channel

    @classmethod
    async def _reset_topology_channel(cls) -> None:
        async with cls._get_topology_lock():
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
            arguments=queue_arguments,  # ty: ignore[invalid-argument-type]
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
