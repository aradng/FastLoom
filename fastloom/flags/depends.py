from collections.abc import Callable

from fastapi import HTTPException

from fastloom.flags.lifehooks import UnleashHandler


def require_feature(
    feature: str,
    *,
    status_code: int = 404,
    detail: str = "Feature not enabled",
) -> Callable[[], None]:
    def _check() -> None:
        if not UnleashHandler.is_enabled(feature):
            raise HTTPException(status_code=status_code, detail=detail)

    return _check
