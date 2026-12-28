import logging
from collections.abc import Mapping

from fastloom.logging.lifehooks import setup_logging
from fastloom.logging.settings import LoggingSettings
from fastloom.logging.utils import EndpointFilter


def _record(
    args: tuple[object, ...] | Mapping[str, object] | None,
) -> logging.LogRecord:
    return logging.LogRecord(
        name="granian.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="%(path)s",
        args=args,
        exc_info=None,
    )


def test_endpoint_filter_handles_granian_mapping_and_tuple_args():
    flt = EndpointFilter((r"/api/\w+/healthcheck$", r"/healthcheck$"))

    assert not flt.filter(_record({"path": "/healthcheck", "status": 200}))
    assert not flt.filter(
        _record({"path": "/api/demo/healthcheck", "status": 200})
    )
    assert flt.filter(_record({"path": "/api/demo/items", "status": 200}))
    assert not flt.filter(_record(("127.0.0.1", "GET", "/healthcheck", "1.1")))
    assert flt.filter(_record(("127.0.0.1", "GET", "/api/demo/items", "1.1")))


def test_setup_logging_attaches_endpoint_filter_to_granian_access():
    access_logger = logging.getLogger("granian.access")
    before = list(access_logger.filters)
    try:
        access_logger.filters.clear()
        setup_logging(LoggingSettings(ENVIRONMENT="test", PROJECT_NAME="demo"))
        assert any(
            isinstance(f, EndpointFilter) for f in access_logger.filters
        )
    finally:
        access_logger.filters[:] = before
