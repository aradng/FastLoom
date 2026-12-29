from __future__ import annotations

from pydantic import BaseModel

from fastloom.settings.base import MonitoringSettings
from fastloom.signals.kafka.schemas import (
    KafkaBootstrapServers,
    KafkaSecurityConfig,
)


class KafkaSettings(BaseModel):
    KAFKA_URI: KafkaBootstrapServers
    KAFKA_SECURITY: KafkaSecurityConfig | None = None


class KafkaSubscriptable(MonitoringSettings, KafkaSettings): ...
