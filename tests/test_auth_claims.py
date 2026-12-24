import json
from typing import Annotated

import httpx2
import pytest
from fastapi import Depends, FastAPI, WebSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from fastloom.auth.depends import JWTAuth, OptionalJWTAuth
from fastloom.auth.schemas import UserClaims
from fastloom.auth.settings import IAMSettings
from fastloom.test.utils import generate_token, token_to_header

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


def test_jwt_auth_supports_websockets_and_http_methods(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = IAMSettings(
        OIDC_URL="https://auth.example.com/.well-known/openid-configuration",
        IAM_SIDECAR_URL="http://iam.local",
        INTROSPECT=True,
        ACL=True,
    )
    seen: list[tuple[str, dict[str, str]]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        path = "/" + request.url.path.lstrip("/")
        seen.append((path, json.loads(request.content)))
        return httpx2.Response(
            200, json={"active": True} if path == "/introspect" else True
        )

    real_client = httpx2.AsyncClient
    monkeypatch.setattr(
        httpx2,
        "AsyncClient",
        lambda *a, **kw: real_client(
            *a, transport=httpx2.MockTransport(handler), **kw
        ),
    )

    optional_auth = OptionalJWTAuth(settings)
    required_auth = JWTAuth(settings)
    app = FastAPI()

    @app.websocket("/ws-optional")
    async def ws_optional(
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

    @app.websocket("/ws-required")
    async def ws_required(
        ws: WebSocket,
        claims: Annotated[UserClaims, Depends(required_auth.get_claims)],
    ) -> None:
        await ws.accept()
        await ws.send_json({"username": claims.username})
        await ws.close()

    @app.post("/items")
    async def create_item(
        claims: Annotated[UserClaims, Depends(required_auth.get_claims)],
    ) -> dict[str, str]:
        return {"username": claims.username}

    token = generate_token(UserClaims.model_validate(CLAIMS).model_dump_json())
    client = TestClient(app)

    with client.websocket_connect("/ws-optional") as ws:
        assert ws.receive_json() == {"username": None}
    assert seen == []

    with client.websocket_connect(
        "/ws-optional", headers=token_to_header(token)
    ) as ws:
        assert ws.receive_json() == {"username": "bob"}
    assert [path for path, _ in seen] == ["/introspect", "/acl"]
    assert seen[1][1]["method"] == "GET"
    assert seen[1][1]["endpoint"] == "/ws-optional"

    seen.clear()
    with client.websocket_connect(
        "/ws-required", headers=token_to_header(token)
    ) as ws:
        assert ws.receive_json() == {"username": "bob"}
    assert [path for path, _ in seen] == ["/introspect", "/acl"]
    assert seen[1][1]["endpoint"] == "/ws-required"

    with (
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect("/ws-required"),
    ):
        pass

    seen.clear()
    response = client.post("/items", headers=token_to_header(token))
    assert response.status_code == 200
    assert response.json() == {"username": "bob"}
    assert [path for path, _ in seen] == ["/introspect", "/acl"]
    assert seen[1][1]["method"] == "POST"
    assert seen[1][1]["endpoint"] == "/items"
