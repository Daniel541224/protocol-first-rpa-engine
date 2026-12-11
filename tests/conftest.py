"""Shared pytest fixtures routing PooledHttpSession requests in-process to FastAPI."""

from __future__ import annotations

import io
from http.cookiejar import Cookie
from typing import Any
from urllib.parse import urlparse

import pytest
import requests
from fastapi.testclient import TestClient
from requests.adapters import BaseAdapter
from requests.structures import CaseInsensitiveDict

from protocol_rpa.config import (
    AuthSettings,
    EngineConfig,
    HttpSettings,
    PortalSettings,
    SchedulingSettings,
)
from protocol_rpa.http_client import PooledHttpSession
from protocol_rpa.mock_portals.app import MockPortalState, create_mock_app


class InProcessAsgiAdapter(BaseAdapter):
    """Requests transport adapter forwarding calls directly to an ASGI FastAPI app."""

    def __init__(self, app: Any) -> None:
        super().__init__()
        self._client = TestClient(app)

    def send(
        self,
        request: requests.PreparedRequest,
        stream: bool = False,
        timeout: float | tuple[float, float] | tuple[float, None] | None = None,
        verify: bool | str = True,
        cert: bytes | str | tuple[bytes | str, bytes | str] | None = None,
        proxies: Any = None,
    ) -> requests.Response:
        del stream, timeout, verify, cert, proxies
        assert request.url is not None
        parsed = urlparse(request.url)
        target_path = parsed.path or "/"
        if parsed.query:
            target_path = f"{target_path}?{parsed.query}"

        headers = {str(k): str(v) for k, v in request.headers.items()}
        body = request.body
        content: bytes | str | None = None
        if isinstance(body, (bytes, bytearray)):
            content = bytes(body)
        elif isinstance(body, str):
            content = body

        asgi_resp = self._client.request(
            method=request.method or "GET",
            url=f"http://{parsed.netloc}{target_path}",
            headers=headers,
            content=content,
            follow_redirects=False,
        )

        resp = requests.Response()
        resp.request = request
        resp.status_code = asgi_resp.status_code
        resp.reason = asgi_resp.reason_phrase
        resp.url = str(asgi_resp.url)
        resp.headers = CaseInsensitiveDict(asgi_resp.headers.multi_items())
        resp._content = asgi_resp.content
        resp.raw = io.BytesIO(asgi_resp.content)
        resp.encoding = asgi_resp.encoding or "utf-8"

        for cookie_name, cookie_value in asgi_resp.cookies.items():
            cookie_obj = Cookie(
                version=0,
                name=cookie_name,
                value=cookie_value,
                port=None,
                port_specified=False,
                domain=parsed.hostname or "127.0.0.1",
                domain_specified=False,
                domain_initial_dot=False,
                path="/",
                path_specified=True,
                secure=False,
                expires=None,
                discard=True,
                comment=None,
                comment_url=None,
                rest={},
            )
            resp.cookies.set_cookie(cookie_obj)
        return resp

    def close(self) -> None:
        self._client.close()


@pytest.fixture
def portal_state() -> MockPortalState:
    state = MockPortalState()
    state.seed_defaults()
    return state


@pytest.fixture
def mock_app(portal_state: MockPortalState) -> Any:
    return create_mock_app(portal_state)


@pytest.fixture
def asgi_session(mock_app: Any) -> PooledHttpSession:
    session = PooledHttpSession(
        HttpSettings(timeout_seconds=10.0, max_retries=0),
        base_url="http://127.0.0.1:8765",
    )
    adapter = InProcessAsgiAdapter(mock_app)
    session.mount("http://127.0.0.1:8765", adapter)
    return session


@pytest.fixture
def engine_config(tmp_path: Any) -> EngineConfig:
    base_url = "http://127.0.0.1:8765"
    return EngineConfig(
        http=HttpSettings(timeout_seconds=10.0, max_retries=0),
        auth=AuthSettings(
            username="demo_operator",
            password="demo_secret_pass",
            two_factor_mode="rest_otp",
            otp_endpoint=f"{base_url}/scheduling/api/otp/latest",
        ),
        portals=PortalSettings(
            scheduling_base_url=f"{base_url}/scheduling",
            dispatch_base_url=f"{base_url}/dispatch",
            campaigns_base_url=f"{base_url}/dialer",
        ),
        scheduling=SchedulingSettings(same_day_mode="off", history_retention_days=30),
        state_dir=tmp_path / "state",
        output_dir=tmp_path / "output",
    )
