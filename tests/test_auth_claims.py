from contextlib import asynccontextmanager
from typing import Annotated
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import Depends, FastAPI, WebSocket
from fastapi.testclient import TestClient

from fastloom.auth.depends import JWTAuth, OptionalJWTAuth
from fastloom.auth.schemas import UserClaims
from fastloom.auth.settings import IAMSettings
from fastloom.test.utils import generate_token

CLAIMS = {
    "iss": "https://auth.example.com/realms/default",
    "sub": "3965aa71-e809-410d-9939-900b1ef7efdd",
    "preferred_username": "bob",
    "name": "Bob Key",
    "given_name": "Bob",
    "family_name": "Key",
    "email": "bob@example.com",
    "email_verified": True,
    "scope": "profile email curve:read",
}


@pytest.mark.parametrize(("extra", "sid"), [({}, None), ({"sid": "s1"}, "s1")])
def test_user_claims_sid_is_optional(
    extra: dict[str, str], sid: str | None
) -> None:
    assert UserClaims.model_validate({**CLAIMS, **extra}).sid == sid


def test_jwt_auth_supports_websockets_and_lifespan_client() -> None:
    settings = IAMSettings(
        OIDC_URL="https://auth.example.com/.well-known/openid-configuration",
        IAM_SIDECAR_URL="http://iam.local",
        INTROSPECT=True,
        ACL=True,
    )
    auth = JWTAuth(settings)
    optional_auth = OptionalJWTAuth(settings)
    seen_requests: list[tuple[str, dict[str, object]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = httpx.Response(200, content=request.content).json()
        path = "/" + request.url.path.lstrip("/")
        seen_requests.append((path, body))
        if path == "/introspect":
            return httpx.Response(200, json={"active": True})
        return httpx.Response(200, json=True)

    shared_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        async with shared_client:
            yield {"iam_client": shared_client}

    app = FastAPI(lifespan=lifespan)

    @app.get("/me")
    async def me(
        claims: Annotated[UserClaims, Depends(auth.get_claims)],
    ) -> dict[str, str]:
        return {"username": claims.username}

    @app.websocket("/ws")
    async def ws_route(
        ws: WebSocket,
        claims: Annotated[
            UserClaims | None, Depends(optional_auth.get_claims)
        ],
    ) -> None:
        await ws.accept()
        await ws.send_json(
            {"username": claims.username if claims is not None else None}
        )
        await ws.close()

    token = generate_token(UserClaims.model_validate(CLAIMS).model_dump_json())

    with TestClient(app) as client:
        response = client.get(
            "/me", headers={"Authorization": f"Bearer {token}"}
        )
        assert response.status_code == 200
        assert response.json() == {"username": "bob"}

        with client.websocket_connect(
            "/ws", headers={"Authorization": f"Bearer {token}"}
        ) as ws:
            assert ws.receive_json() == {"username": "bob"}

    assert [path for path, _ in seen_requests] == [
        "/introspect",
        "/acl",
        "/introspect",
        "/acl",
    ]
    assert seen_requests[1][1]["method"] == "GET"
    assert seen_requests[3][1]["method"] == "GET"
    assert seen_requests[3][1]["endpoint"] == "/ws"


def test_jwt_auth_falls_back_without_lifespan_state(monkeypatch) -> None:
    settings = IAMSettings(
        OIDC_URL="https://auth.example.com/.well-known/openid-configuration",
        IAM_SIDECAR_URL="http://iam.local",
        INTROSPECT=True,
    )
    auth = JWTAuth(settings)
    introspect = AsyncMock(return_value=None)
    monkeypatch.setattr(auth, "_introspect", introspect)

    app = FastAPI()

    @app.get("/me")
    async def me(
        claims: Annotated[UserClaims, Depends(auth.get_claims)],
    ) -> dict[str, str]:
        return {"username": claims.username}

    token = generate_token(UserClaims.model_validate(CLAIMS).model_dump_json())
    response = TestClient(app).get(
        "/me", headers={"Authorization": f"Bearer {token}"}
    )
    assert response.status_code == 200
    introspect.assert_awaited_once_with(token)
