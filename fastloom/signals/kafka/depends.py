from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from types import UnionType
from typing import (
    TYPE_CHECKING,
    Any,
    Literal,
    NamedTuple,
    Union,
    get_args,
    get_origin,
)

from fastloom.constants import KAFKA_SCHEMA_URL
from fastloom.extras import FASTSTREAM_INSTALLED
from fastloom.meta import BoundSingleton
from fastloom.observability.settings import ObservabilitySettings
from fastloom.signals.kafka.schemas import (
    KafkaSaslMechanism,
    KafkaSaslSecurityConfig,
    KafkaSecurityConfig,
)
from fastloom.signals.kafka.settings import (
    KafkaSettings,
    KafkaSubscriptable,
)
from fastloom.utils import exponential_backoff

if TYPE_CHECKING:
    from faststream._internal.types import BrokerMiddleware
    from faststream.confluent.fastapi import KafkaRouter
    from faststream.confluent.message import KafkaMessage
    from faststream.confluent.parser import AsyncConfluentParser
    from faststream.middlewares import AckPolicy

if TYPE_CHECKING or FASTSTREAM_INSTALLED:
    from faststream.security import (
        BaseSecurity,
        SASLPlaintext,
        SASLScram256,
        SASLScram512,
    )

    _SASL_CLASSES: dict[
        KafkaSaslMechanism,
        type[SASLPlaintext | SASLScram256 | SASLScram512],
    ] = {
        KafkaSaslMechanism.PLAIN: SASLPlaintext,
        KafkaSaslMechanism.SCRAM_SHA_256: SASLScram256,
        KafkaSaslMechanism.SCRAM_SHA_512: SASLScram512,
    }

logger = logging.getLogger(__name__)


class Tombstone:
    """Sentinel marking a message body as a genuine null value - not a byte
    pattern (`b"null"`, `b""`), so it can never collide with real content."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "TOMBSTONE"

    def __bool__(self) -> bool:
        return False

    def __len__(self) -> int:
        return 0

    @classmethod
    def __get_pydantic_core_schema__(cls, source_type: Any, handler: Any):
        from pydantic_core import core_schema

        return core_schema.is_instance_schema(cls)

    @classmethod
    def __get_pydantic_json_schema__(cls, schema: Any, handler: Any):
        return {"const": "TOMBSTONE"}


TOMBSTONE = Tombstone()


def _telemetry_enabled(settings: KafkaSettings) -> bool:
    return isinstance(settings, ObservabilitySettings) and bool(
        settings.OTEL_ENABLED
    )


def _build_kafka_security(
    config: KafkaSecurityConfig | None,
) -> BaseSecurity | None:
    if config is None:
        return None
    if isinstance(config, KafkaSaslSecurityConfig):
        return _SASL_CLASSES[config.mechanism](
            username=config.username,
            password=config.password,
            use_ssl=config.use_ssl,
        )
    return BaseSecurity(use_ssl=True)


def get_kafka_router(
    settings: KafkaSettings,
    middlewares: Sequence[BrokerMiddleware[Any, Any]] = (),
    *,
    allow_auto_create_topics: bool,
    acks: Literal[0, 1, -1, "all"],
    enable_idempotence: bool,
) -> KafkaRouter:
    if enable_idempotence:
        acks = "all"

    # deferred: see docs/signals.md#ordering
    from faststream.confluent.fastapi import KafkaRouter
    from faststream.confluent.opentelemetry import KafkaTelemetryMiddleware
    from faststream.confluent.parser import AsyncConfluentParser

    _patch_tombstone_consumption(AsyncConfluentParser)

    return KafkaRouter(
        settings.KAFKA_URI,
        schema_url=KAFKA_SCHEMA_URL,
        acks=acks,
        enable_idempotence=enable_idempotence,
        allow_auto_create_topics=allow_auto_create_topics,
        security=_build_kafka_security(settings.KAFKA_SECURITY),
        middlewares=(
            (KafkaTelemetryMiddleware(), *middlewares)
            if _telemetry_enabled(settings)
            else tuple(middlewares)
        ),
    )


def _patch_tombstone_consumption(
    parser_cls: type[AsyncConfluentParser],
) -> None:
    # NOTE: a real Kafka tombstone decodes to b"" in FastStream 0.7.9
    # (parse_message()'s own `or b""`), so a typed Optional[Model] body param
    # crash-loops. The upstream fixes (ag2ai/faststream#3384-#3390) are merged
    # on main but not yet in a PyPI release. Tags the body with a sentinel at
    # parse time; decode_message collapses it to None unless the handler opts
    # into Model | Tombstone - see _patch_fastapi_body_wrapping.
    if getattr(parser_cls, "_fastloom_tombstone_consumption", False):
        return

    original_parse_message = parser_cls.parse_message
    original_decode_message = parser_cls.decode_message

    async def parse_message(self: AsyncConfluentParser, message: Any):
        parsed = await original_parse_message(self, message)
        if message.value() is None:
            parsed.body = TOMBSTONE
        return parsed

    async def decode_message(self: AsyncConfluentParser, msg: Any):
        if msg.body is TOMBSTONE:
            return None
        return await original_decode_message(self, msg)

    parser_cls.parse_message = parse_message  # ty: ignore[invalid-assignment]
    parser_cls.decode_message = (  # ty: ignore[invalid-assignment]
        decode_message
    )
    parser_cls._fastloom_tombstone_consumption = (  # ty: ignore[missing-attribute]
        True
    )

    _patch_fastapi_body_wrapping()


def _accepts_tombstone(annotation: Any) -> bool:
    """Whether a handler's declared body type opts into the raw sentinel."""
    if annotation is Tombstone:
        return True

    if get_origin(annotation) in (Union, UnionType):
        return any(_accepts_tombstone(arg) for arg in get_args(annotation))

    return False


_fastapi_route_patched = False


def _patch_fastapi_body_wrapping() -> None:
    global _fastapi_route_patched
    if _fastapi_route_patched:
        return
    _fastapi_route_patched = True

    import inspect
    from itertools import dropwhile

    import faststream._internal.fastapi.route as route

    def build_faststream_to_fastapi_parser(
        *,
        dependent: Any,
        fastapi_config: Any,
        context: Any,
        response_field: Any,
        response_model_include: Any,
        response_model_exclude: Any,
        response_model_by_alias: Any,
        response_model_exclude_unset: Any,
        response_model_exclude_defaults: Any,
        response_model_exclude_none: Any,
    ) -> Any:
        assert dependent.call

        consume = route.make_fastapi_execution(
            dependent=dependent,
            fastapi_config=fastapi_config,
            response_field=response_field,
            response_model_include=response_model_include,
            response_model_exclude=response_model_exclude,
            response_model_by_alias=response_model_by_alias,
            response_model_exclude_unset=response_model_exclude_unset,
            response_model_exclude_defaults=response_model_exclude_defaults,
            response_model_exclude_none=response_model_exclude_none,
        )

        dependencies_names = tuple(i.name for i in dependent.dependencies)
        call_params = inspect.signature(dependent.call).parameters
        first_arg = next(
            dropwhile(lambda i: i in dependencies_names, call_params),
            None,
        )
        first_arg_accepts_tombstone = (
            first_arg is not None
            and _accepts_tombstone(call_params[first_arg].annotation)
        )

        async def parsed_consumer(message: Any) -> Any:
            if first_arg_accepts_tombstone and message.body is TOMBSTONE:
                body: Any = TOMBSTONE
            else:
                body = await message.decode()

            fastapi_body: dict[str, Any] | list[Any] | None | Tombstone
            if first_arg is not None:
                if isinstance(body, dict):
                    path = fastapi_body = body or {}
                elif (
                    isinstance(body, list) or body is None or body is TOMBSTONE
                ):
                    fastapi_body, path = body, {}
                else:
                    path = fastapi_body = {first_arg: body}

                stream_message = route.StreamMessage(
                    body=fastapi_body,
                    headers={"context__": context, **message.headers},
                    path={**path, **message.path},
                )
            else:
                stream_message = route.StreamMessage(
                    body={},
                    headers={"context__": context},
                    path={},
                )

            return await consume(stream_message, message)

        return parsed_consumer

    route.build_faststream_to_fastapi_parser = (  # ty: ignore[invalid-assignment]
        build_faststream_to_fastapi_parser
    )


class _MessageKey(NamedTuple):
    topic: str
    partition: int
    offset: int

    @property
    def partition_key(self) -> tuple[str, int]:
        return self.topic, self.partition


class _RetryState(NamedTuple):
    offset: int
    attempt: int


class KafkaSubscriber(BoundSingleton):
    """Owns the shared FastStream KafkaRouter singleton."""

    router: KafkaRouter
    _base_delay: int
    _max_delay: int
    _exceptions: tuple[type[Exception], ...]
    _retry_state: dict[tuple[str, int], _RetryState]

    def __init__(
        self,
        settings: KafkaSubscriptable,
        base_delay: int = 5,
        max_delay: int = 240,
        exceptions: list[type[Exception]] | None = None,
        ack_policy: AckPolicy | None = None,
        allow_auto_create_topics: bool = True,
        acks: Literal[0, 1, -1, "all"] = 1,
        enable_idempotence: bool = False,
    ):
        """See docs/signals.md#kafka for the retry/backoff, ack_policy, and
        producer-durability semantics of these params."""
        from faststream import BaseMiddleware
        from faststream.middlewares import AckPolicy

        super().__init__()
        self._base_delay = base_delay
        self._max_delay = max_delay
        self._exceptions = tuple(exceptions or [Exception])
        self._retry_state = {}
        subscriber = self

        class _RetryMiddleware(BaseMiddleware):
            async def consume_scope(self, call_next, msg):
                key = subscriber._locate(msg)
                if key is None:
                    return await call_next(msg)

                try:
                    result = await call_next(msg)
                except subscriber._exceptions:
                    if msg.is_manual:
                        await subscriber._backoff(key)
                    raise
                else:
                    subscriber._clear_retry_state(key)
                    return result

        self.router = get_kafka_router(
            settings,
            middlewares=[_RetryMiddleware],
            allow_auto_create_topics=allow_auto_create_topics,
            acks=acks,
            enable_idempotence=enable_idempotence,
        )
        # broker.config.ack_policy is a read-only composition of every
        # subscriber's own config - this is the one underlying dataclass
        # it actually reads from, so setting it here becomes the default
        # for any subscriber that doesn't pass its own ack_policy=.
        self.router.broker.config.broker_config.ack_policy = (
            ack_policy if ack_policy is not None else AckPolicy.NACK_ON_ERROR
        )

    @staticmethod
    def _locate(message: KafkaMessage) -> _MessageKey | None:
        raw = message.raw_message
        # batch messages are a tuple against a real broker but a list
        # against FastStream's own confluent test/mock broker - a single
        # confluent_kafka.Message is never a Sequence, so this only ever
        # takes the batch branch.
        first = raw[0] if isinstance(raw, Sequence) else raw
        topic, partition, offset = (
            first.topic(),
            first.partition(),
            first.offset(),
        )
        if topic is None or partition is None or offset is None:
            return None
        return _MessageKey(topic, partition, offset)

    def _clear_retry_state(self, key: _MessageKey) -> None:
        partition_key = key.partition_key
        last = self._retry_state.get(partition_key)
        if last is not None and last.offset == key.offset:
            del self._retry_state[partition_key]

    async def _backoff(self, key: _MessageKey) -> None:
        partition_key = key.partition_key
        last = self._retry_state.get(partition_key)
        attempt = (
            last.attempt + 1
            if last is not None and last.offset == key.offset
            else 1
        )
        self._retry_state[partition_key] = _RetryState(key.offset, attempt)

        delay = exponential_backoff(attempt, self._base_delay, self._max_delay)
        logger.warning(
            "kafka consumer error, retrying %s[%s]@%s in %.2fs (attempt %s)",
            key.topic,
            key.partition,
            key.offset,
            delay,
            attempt,
        )
        await asyncio.sleep(delay)
