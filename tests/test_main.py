# tests/test_main.py
import pytest
from fastapi.testclient import TestClient

# We need to import our app from main
from main import app

client = TestClient(app)

def test_read_main():
    """
    Tests that the root endpoint ("/") is accessible without authentication.
    """
    response = client.get("/")
    assert response.status_code == 200
    # Check for a more specific element in the home page template
    assert 'Personal Learning App' in response.text


def test_csrf_cookie_is_renewed_with_the_same_token():
    """Set only once, the cookie expired under an active user and the page
    that was open got a 403 on every save."""
    from main import REFRESH_COOKIE_MAX_AGE
    visitor = TestClient(app)
    token = visitor.get("/").cookies["csrf_token"]
    again = visitor.get("/auth")
    assert again.cookies["csrf_token"] == token
    assert f"Max-Age={REFRESH_COOKIE_MAX_AGE};" in again.headers["set-cookie"]

@pytest.mark.parametrize("path", ["/", "/auth", "/auth/reset"])
def test_plain_pages_skip_markdown_bundles(path):
    response = client.get(path)
    assert response.status_code == 200
    assert "npm/marked@" not in response.text
    assert "npm/dompurify@" not in response.text
    assert "window.fetchJson" in response.text


def test_non_utf8_cookie_is_readable():
    """Called directly: TestClient re-encodes headers as UTF-8, so a request
    through it can never carry the byte that used to raise."""
    from middleware import _cookie_value
    scope = {"headers": [(b"cookie", b"legacy=caf\xe9; csrf_token=abc")]}
    assert _cookie_value(scope, "csrf_token") == "abc"


def test_non_ascii_csrf_token_is_rejected_not_a_crash():
    response = TestClient(app).post("/logout", headers={
        "Cookie": b"csrf_token=caf\xe9", "X-CSRF-Token": b"th\xe9",
    })
    assert response.status_code == 403
