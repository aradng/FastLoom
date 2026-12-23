from collections.abc import Callable, Coroutine
from functools import lru_cache
from typing import Annotated, Any

import httpx
from fastapi import Depends, HTTPException
from fastapi.security import OAuth2, OpenIdConnect
from fastapi.security.utils import get_authorization_scheme_param
from jose.jwt import get_unverified_claims
from starlette.requests import HTTPConnection

from fastloom.auth import Claims
from fastloom.auth.schemas import UserClaims
from fastloom.auth.settings import IAMSettings, IntrospectionResponse


@lru_cache
def get_iam_client() -> httpx.AsyncClient:
    return httpx.AsyncClient()


async def close_iam_client() -> None:
    if get_iam_client.cache_info().currsize:
        await get_iam_client().aclose()
        get_iam_client.cache_clear()


class OptionalJWTAuth:
    settings: IAMSettings
    _security_scheme: OAuth2 | OpenIdConnect | None = None

    def __init__(self, settings: IAMSettings):
        self.settings = settings

        if self.settings.oidc_enabled:
            assert self.settings.OIDC_URL is not None
            self._security_scheme = OpenIdConnect(
                openIdConnectUrl=self.settings.OIDC_URL,
                scheme_name="OIDC",
                auto_error=False,
            )
        elif self.settings.oauth2_enabled:
            self._security_scheme = OAuth2(
                flows=self.settings.flows, auto_error=False
            )

    async def _introspect(
        self, token: Annotated[str, Depends(_security_scheme)]
    ):
        response: httpx.Response = await get_iam_client().post(
            f"{self.settings.IAM_SIDECAR_URL}/introspect",
            json=dict(token=token),
        )
        if response.status_code != 200:
            raise HTTPException(status_code=403, detail=response.text)
        data = IntrospectionResponse.model_validate(response.json())
        if not data.active:
            raise HTTPException(status_code=403, detail="Inactive token")

    @staticmethod
    def _transform_bearer(token: str) -> str:
        scheme, credentials = get_authorization_scheme_param(token)
        return credentials if scheme.lower() == "bearer" else token

    async def _acl(
        self,
        connection: HTTPConnection,
        token: Annotated[str, Depends(_security_scheme)],
    ) -> None:
        response: httpx.Response = await get_iam_client().post(
            url=f"{self.settings.IAM_SIDECAR_URL}/acl",
            json={
                "token": token,
                "endpoint": connection.url.path,
                "method": connection.scope.get("method", "GET"),
            },
        )

        if response.status_code != 200:
            raise HTTPException(status_code=403, detail=response.text)
        if not response.json():
            raise HTTPException(status_code=403)

    @classmethod
    def _parse_token(cls, token: str) -> UserClaims:
        return UserClaims.model_validate(get_unverified_claims(token))

    async def _validate_token(
        self, token: str, connection: HTTPConnection
    ) -> UserClaims:
        token = self._transform_bearer(token)
        if self.settings.INTROSPECT:
            await self._introspect(token)
        if self.settings.ACL:
            await self._acl(connection, token)
        claims = self._parse_token(token)
        Claims.set(claims)
        return claims

    @property
    def get_token(
        self,
    ) -> Callable[..., Coroutine[Any, Any, str | None]]:
        async def _inner(
            token: Annotated[str | None, Depends(self._security_scheme)],
        ) -> str | None:
            if token is None:
                return None
            return self._transform_bearer(token)

        return _inner

    @property
    def get_claims(
        self,
    ) -> Callable[..., Coroutine[Any, Any, UserClaims | None]]:
        async def _inner(
            connection: HTTPConnection,
            token: Annotated[str | None, Depends(self._security_scheme)],
        ) -> UserClaims | None:
            if token is None:
                return None

            return await self._validate_token(token, connection)

        return _inner


class JWTAuth(OptionalJWTAuth):
    def __init__(self, settings: IAMSettings):
        super().__init__(settings)
        if self._security_scheme is not None:
            self._security_scheme.auto_error = True

    @property
    def get_claims(self) -> Callable[..., Coroutine[Any, Any, UserClaims]]:
        async def _inner(
            connection: HTTPConnection,
            token: Annotated[str, Depends(self._security_scheme)],
        ) -> UserClaims:
            return await self._validate_token(token, connection)

        return _inner

    @property
    def get_token(
        self,
    ) -> Callable[..., Coroutine[Any, Any, str]]:
        async def _inner(
            token: Annotated[str, Depends(self._security_scheme)],
        ) -> str:
            return self._transform_bearer(token)

        return _inner
