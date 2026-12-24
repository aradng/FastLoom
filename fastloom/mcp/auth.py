from functools import lru_cache

import httpx2
from fastapi import FastAPI


class ForwardBearerAuth(httpx2.Auth):
    def auth_flow(self, request: httpx2.Request):
        from fastmcp.server.dependencies import get_http_headers

        forwarded = get_http_headers(include={"Authorization"})
        for k, v in forwarded.items():
            request.headers[k] = v
        yield request


@lru_cache
def get_mcp_client(app: FastAPI):
    return httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app),
        auth=ForwardBearerAuth(),
    )
