from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    GetCoreSchemaHandler,
    StringConstraints,
)
from pydantic_core import core_schema

from fastloom.types import HostPort


def _reject_blank_password(value: str) -> str:
    if not value.strip():
        raise ValueError("Password must not be blank")
    return value


class KafkaSaslMechanism(StrEnum):
    PLAIN = "PLAIN"
    SCRAM_SHA_256 = "SCRAM-SHA-256"
    SCRAM_SHA_512 = "SCRAM-SHA-512"


class KafkaSaslSecurityConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1)
    ]
    password: Annotated[str, AfterValidator(_reject_blank_password)] = Field(
        min_length=1, repr=False
    )
    mechanism: KafkaSaslMechanism = KafkaSaslMechanism.SCRAM_SHA_512
    use_ssl: bool = False


class KafkaSslSecurityConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    use_ssl: Literal[True]


type KafkaSecurityConfig = KafkaSaslSecurityConfig | KafkaSslSecurityConfig


class KafkaBootstrapServers(str):
    """KAFKA_URI: bare `host:port[,host:port]`, or a single `kafka://` DSN.
    Always stores/serializes as the bare form librdkafka wants."""

    @classmethod
    def __get_pydantic_core_schema__(
        cls, source: Any, handler: GetCoreSchemaHandler
    ) -> core_schema.CoreSchema:
        def validate(v: str) -> "KafkaBootstrapServers":
            v = v.removeprefix("kafka://")
            servers = [str(HostPort.model_validate(s)) for s in v.split(",")]
            return cls(",".join(servers))

        return core_schema.no_info_after_validator_function(
            validate,
            core_schema.str_schema(),
            serialization=core_schema.plain_serializer_function_ser_schema(
                str, return_schema=core_schema.str_schema()
            ),
        )

    @property
    def servers(self) -> list[str]:
        return self.split(",")
