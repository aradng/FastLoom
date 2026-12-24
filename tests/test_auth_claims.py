from typing import Annotated

import httpx
import pytest
from fastapi import Depends, FastAPI, WebSocket
from fastapi.testclient import TestClient

from fastloom.auth.depends import OptionalJWTAuth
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


def test_jwt_auth_supports_websockets(monkeypatch) -> None:
    settings = IAMSettings(
        OIDC_URL="https://auth.example.com/.well-known/openid-configuration",
        IAM_SIDECAR_URL="http://iam.local",
        INTROSPECT=True,
        ACL=True,
    )
    seen: list[tuple[str, dict[str, object]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = "/" + request.url.path.lstrip("/")
        seen.append(
            (path, httpx.Response(200, content=request.content).json())
        )
        return httpx.Response(
            200, json={"active": True} if path == "/introspect" else True
        )

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda *a, **kw: real_client(
            *a, transport=httpx.MockTransport(handler), **kw
        ),
    )

    auth = OptionalJWTAuth(settings)
    app = FastAPI()

    @app.websocket("/ws")
    async def ws_route(
        ws: WebSocket,
        claims: Annotated[UserClaims | None, Depends(auth.get_claims)],
    ) -> None:
        await ws.accept()
        await ws.send_json(
            {"username": claims.username if claims is not None else None}
        )
        await ws.close()

    token = generate_token(UserClaims.model_validate(CLAIMS).model_dump_json())
    with TestClient(app).websocket_connect(
        "/ws", headers={"Authorization": f"Bearer {token}"}
    ) as ws:
        assert ws.receive_json() == {"username": "bob"}

    assert [path for path, _ in seen] == ["/introspect", "/acl"]
    assert seen[1][1]["method"] == "GET"
    assert seen[1][1]["endpoint"] == "/ws"
