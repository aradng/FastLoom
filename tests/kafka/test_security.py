from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from pydantic import BaseModel, ValidationError

from fastloom.settings.general import BaseGeneralSettings
from fastloom.signals.kafka.depends import KafkaSubscriber
from fastloom.signals.kafka.schemas import (
    KafkaSaslMechanism,
    KafkaSaslSecurityConfig,
    KafkaSslSecurityConfig,
)
from fastloom.signals.kafka.settings import (
    KafkaSettings,
    KafkaSubscriptable,
)
from fastloom.tenant.settings import Configs
from fastloom.vault.lifehooks import VaultHandler
from fastloom.vault.settings import VaultSettings
from tests.vault_helpers import clear_vault_env


@pytest.mark.parametrize(
    "raw",
    [
        {},
        {"use_ssl": False},
        {"mechanism": "PLAIN"},
        {"mechanism": "SCRAM-SHA-256", "use_ssl": True},
        {"username": "svc"},
        {"password": "pw"},
        {"username": "", "password": "pw"},
        {"username": "   ", "password": "pw"},
        {"username": "svc", "password": ""},
        {"username": "svc", "password": "   "},
        {"username": "svc", "password": "pw", "mechanism": "GSSAPI"},
        {"unknown": 1},
        {"use_ssl": True, "extra": 1},
    ],
)
def test_kafka_security_rejects_invalid_and_downgrade_configs(
    raw: dict[str, Any],
) -> None:
    with pytest.raises(ValidationError):
        KafkaSettings.model_validate(
            {"KAFKA_URI": "kafka:9092", "KAFKA_SECURITY": raw}
        )


def test_kafka_security_normalization_and_redaction() -> None:
    settings = KafkaSettings.model_validate(
        {
            "KAFKA_URI": "kafka:9092",
            "KAFKA_SECURITY": {
                "username": "  svc-user  ",
                "password": " secret-value ",
                "use_ssl": True,
            },
        }
    )
    assert isinstance(settings.KAFKA_SECURITY, KafkaSaslSecurityConfig)
    assert settings.KAFKA_SECURITY.username == "svc-user"
    assert settings.KAFKA_SECURITY.password == " secret-value "
    assert (
        settings.KAFKA_SECURITY.mechanism is KafkaSaslMechanism.SCRAM_SHA_512
    )
    assert "secret-value" not in repr(settings.KAFKA_SECURITY)

    ssl_only = KafkaSettings.model_validate(
        {"KAFKA_URI": "kafka:9093", "KAFKA_SECURITY": {"use_ssl": True}}
    )
    assert KafkaSslSecurityConfig(use_ssl=True) == ssl_only.KAFKA_SECURITY


@pytest.mark.parametrize(
    ("raw_security", "expected_protocol", "expected_mech", "has_creds"),
    [
        (None, None, None, False),
        ({"use_ssl": True}, "ssl", None, False),
        (
            {
                "username": "svc",
                "password": "pw",
                "mechanism": "PLAIN",
                "use_ssl": False,
            },
            "sasl_plaintext",
            "PLAIN",
            True,
        ),
        (
            {
                "username": "svc",
                "password": "pw",
                "mechanism": "PLAIN",
                "use_ssl": True,
            },
            "sasl_ssl",
            "PLAIN",
            True,
        ),
        (
            {
                "username": "svc",
                "password": "pw",
                "mechanism": "SCRAM-SHA-256",
                "use_ssl": False,
            },
            "sasl_plaintext",
            "SCRAM-SHA-256",
            True,
        ),
        (
            {
                "username": "svc",
                "password": "pw",
                "mechanism": "SCRAM-SHA-256",
                "use_ssl": True,
            },
            "sasl_ssl",
            "SCRAM-SHA-256",
            True,
        ),
        (
            {
                "username": "svc",
                "password": "pw",
                "mechanism": "SCRAM-SHA-512",
                "use_ssl": False,
            },
            "sasl_plaintext",
            "SCRAM-SHA-512",
            True,
        ),
        (
            {
                "username": "svc",
                "password": "pw",
                "mechanism": "SCRAM-SHA-512",
                "use_ssl": True,
            },
            "sasl_ssl",
            "SCRAM-SHA-512",
            True,
        ),
    ],
)
def test_kafka_subscriber_wires_security_matrix(
    raw_security: dict[str, Any] | None,
    expected_protocol: str | None,
    expected_mech: str | None,
    has_creds: bool,
) -> None:
    settings = KafkaSubscriptable.model_validate(
        {
            "ENVIRONMENT": "test",
            "PROJECT_NAME": "demo",
            "KAFKA_URI": "kafka:9092",
            "KAFKA_SECURITY": raw_security,
        }
    )
    with KafkaSubscriber.unbound():
        sub = KafkaSubscriber(settings)
        conn_cfg = (
            sub.router.broker.config.broker_config.connection_config.config
        )
        assert conn_cfg.get("security.protocol") == expected_protocol
        assert conn_cfg.get("sasl.mechanism") == expected_mech
        if has_creds:
            assert conn_cfg["sasl.username"] == "svc"
            assert conn_cfg["sasl.password"] == "pw"
        else:
            assert "sasl.username" not in conn_cfg
            assert "sasl.password" not in conn_cfg


def test_kafka_security_resolves_vault_kv_refs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clear_vault_env(monkeypatch)

    class ServiceSettings(
        BaseGeneralSettings, KafkaSubscriptable, VaultSettings
    ):
        pass

    tenants_file = tmp_path / "tenants.yaml"
    tenants_file.write_text(
        "\n".join(
            [
                "default:",
                "  ENVIRONMENT: prod",
                "  PROJECT_NAME: demo",
                "  VAULT_ADDR: http://vault-proxy:8200",
                "  KAFKA_URI: kafka:9093",
                "  KAFKA_SECURITY:",
                "    username: vault://demo/kafka#username",
                "    password: vault://demo/kafka#password",
                "    mechanism: SCRAM-SHA-512",
                "    use_ssl: true",
            ]
        )
    )

    monkeypatch.chdir(tmp_path)
    with (
        Configs.unbound(),
        VaultHandler.unbound(),
        KafkaSubscriber.unbound(),
        patch("fastloom.vault.lifehooks.hvac.Client") as mock_cls,
    ):
        client = mock_cls.return_value
        client.secrets.kv.v2.read_secret_version.return_value = {
            "data": {
                "data": {
                    "username": "kafka-svc",
                    "password": "kafka-secret",
                }
            }
        }
        configs = Configs(ServiceSettings, BaseModel)
        general = configs.general
        assert isinstance(general.KAFKA_SECURITY, KafkaSaslSecurityConfig)
        assert general.KAFKA_SECURITY.username == "kafka-svc"
        assert general.KAFKA_SECURITY.password == "kafka-secret"

        sub = KafkaSubscriber(general)
        conn_cfg = (
            sub.router.broker.config.broker_config.connection_config.config
        )
        assert conn_cfg["security.protocol"] == "sasl_ssl"
        assert conn_cfg["sasl.mechanism"] == "SCRAM-SHA-512"
        assert conn_cfg["sasl.username"] == "kafka-svc"
        assert conn_cfg["sasl.password"] == "kafka-secret"
