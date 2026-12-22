import asyncio

import pytest
from conftest import AUTH, TOKEN
from fastapi import FastAPI
from fastapi.testclient import TestClient

from compose_control.guard import MAX_BODY, ApiGuard

BEARER = (b"authorization", f"Bearer {TOKEN}".encode())


async def never_receive():
    raise AssertionError("the body was read")


def call(app, receive, *headers, path="/api/services", method="POST"):
    """Runs one raw request. Returns the status and the headers."""
    sent = []

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": list(headers),
        "client": ("127.0.0.1", 1),
        "server": ("127.0.0.1", 9700),
    }
    asyncio.run(app(scope, receive, send))
    return sent[0]["status"], dict(sent[0]["headers"])


@pytest.fixture
def body_app():
    """A small app that reads a body; compose-control has no such route."""
    app = FastAPI()
    app.add_middleware(ApiGuard, token=TOKEN)

    @app.post("/echo")
    def echo(data: list[int]):
        return data

    return app


@pytest.mark.parametrize(
    "value",
    [
        None,
        b"Bearer",
        b"Bearer ",
        b"Bearer nope",
        b"Bearer \xff\xe9",
        f"Basic {TOKEN}".encode(),
        TOKEN.encode(),
        f"Bearer {TOKEN}x".encode(),
        f"Bearer  {TOKEN}".encode(),
        f"Bearer {TOKEN[:-1]}".encode(),
    ],
)
def test_wrong_credentials_are_refused_before_the_body_is_read(body_app, value):
    headers = [(b"authorization", value)] if value is not None else []
    status, answer = call(body_app, never_receive, *headers, path="/echo")
    assert status == 401
    assert answer[b"connection"] == b"close"
    assert answer[b"www-authenticate"] == b"Bearer"


def test_scheme_is_case_insensitive(client):
    for scheme in ("bearer", "BEARER"):
        assert client.get("/api/services", headers={"Authorization": f"{scheme} {TOKEN}"}).status_code == 200


def test_every_route_needs_the_token(make_app):
    app = make_app()
    client = TestClient(app)
    operations = [(method, path) for path, item in app.openapi()["paths"].items() for method in item]
    assert len(operations) == 12
    for method, path in operations:
        answer = client.request(method, path)
        if path == "/healthz":
            assert answer.json() == {"ok": True}
        else:
            assert (answer.status_code, answer.json()) == (401, {"detail": "invalid token"}), path


@pytest.mark.parametrize("path", ["/", "/healthz/", "/healthz/x", "//healthz", "/nope", "/docs", "/openapi.json"])
def test_unknown_paths_need_the_token_too(client, path):
    assert client.get(path, headers={"Authorization": "x"}).status_code == 401


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect", "/healthz/"])
def test_no_documentation_pages(client, path):
    assert client.get(path).status_code == 404


def test_routes_check_the_token_without_the_guard(make_app):
    """The second check, in case the middleware is removed or misses a path."""
    app = make_app()
    app.user_middleware.clear()
    client = TestClient(app)
    assert client.get("/api/services").status_code == 401
    assert client.get("/api/services", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.get("/api/services", headers=AUTH).status_code == 200


def test_large_content_length_is_refused_before_the_body_is_read(body_app):
    length = (b"content-length", str(MAX_BODY + 1).encode())
    status, answer = call(body_app, never_receive, BEARER, length, path="/echo")
    assert (status, answer[b"connection"]) == (413, b"close")


def test_large_body_without_a_length_is_cut_off(body_app):
    chunks = 0

    async def receive():
        nonlocal chunks
        chunks += 1
        return {"type": "http.request", "body": b" " * 1024, "more_body": chunks < 1000}

    status, answer = call(body_app, receive, BEARER, path="/echo")
    assert (status, answer[b"connection"]) == (413, b"close")
    assert chunks == MAX_BODY // 1024 + 1


def test_a_body_of_exactly_the_limit_is_accepted(body_app):
    body = b"[1" + b" " * (MAX_BODY - 3) + b"]"
    answer = TestClient(body_app).post("/echo", content=body, headers={**AUTH, "Content-Type": "application/json"})
    assert (answer.status_code, answer.json()) == (200, [1])


def test_other_connection_types_are_dropped(make_app):
    async def unexpected(*_):
        raise AssertionError("the app was called")

    guard = ApiGuard(unexpected, TOKEN)
    asyncio.run(guard({"type": "websocket", "path": "/healthz", "headers": [BEARER]}, unexpected, unexpected))
