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
