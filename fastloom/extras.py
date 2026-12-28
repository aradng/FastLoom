from fastloom.launcher.utils import is_installed

FASTSTREAM_INSTALLED = is_installed("faststream")
AIO_PIKA_INSTALLED = is_installed("aio_pika")
CONFLUENT_KAFKA_INSTALLED = is_installed("confluent_kafka")
PYDANTIC_AI_INSTALLED = is_installed("pydantic_ai")
FASTMCP_INSTALLED = is_installed("fastmcp")
AREDIS_OM_INSTALLED = is_installed("aredis_om")
REDIS_FASTAPI_INSTALLED = is_installed("redis_fastapi")
REQUESTS_INSTALLED = is_installed("requests") and is_installed(
    "opentelemetry.instrumentation.requests"
)
CELERY_INSTALLED = is_installed("celery") and is_installed(
    "opentelemetry.instrumentation.celery"
)
ASYNCPG_INSTALLED = is_installed("asyncpg") and is_installed(
    "opentelemetry.instrumentation.asyncpg"
)
OPENAI_INSTALLED = is_installed("openai")
SQLALCHEMY_INSTALLED = is_installed("sqlalchemy")
POSTGRES_INSTALLED = SQLALCHEMY_INSTALLED and is_installed("asyncpg")
CLICKHOUSE_INSTALLED = SQLALCHEMY_INSTALLED and is_installed(
    "clickhouse_sqlalchemy"
)
OTEL_SQLALCHEMY_INSTALLED = is_installed(
    "opentelemetry.instrumentation.sqlalchemy"
)
