import hashlib
import time
from base64 import urlsafe_b64encode
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

import auth
import authentik
from factories import DEFAULT_PASSWORD


@pytest.fixture
def browser(app, monkeypatch):
    monkeypatch.setenv("SPOOLIFY_AUTHENTIK_ORIGIN", "https://spoolify.test")
    monkeypatch.setenv("SPOOLIFY_AUTHENTIK_CLIENT_ID", "client")
    monkeypatch.setenv("SPOOLIFY_AUTHENTIK_CLIENT_SECRET", "test-secret")
    monkeypatch.setenv("SPOOLIFY_AUTHENTIK_ACCOUNTS", '{"linked-subject":"alice"}')
    assert auth.create_user("alice", DEFAULT_PASSWORD)
    with TestClient(app, base_url="https://spoolify.test", follow_redirects=False) as client:
        yield client


@pytest.mark.parametrize("failure", [None, "state", "nonce", "subject", "audience", "issuer", "signature", "expired"])
def test_authentik_sign_in(browser, monkeypatch, failure):
    page = browser.get("/login").text
    assert "Sign in with Beachill" in page
    assert 'href="/auth/authentik"' in page
    assert 'name="username"' not in page
    assert 'name="password"' not in page
    redirect = browser.get("/auth/authentik")
    assert redirect.status_code == 303
    url = urlsplit(redirect.headers["location"])
    params = {key: value[0] for key, value in parse_qs(url.query).items()}
    assert url.geturl().startswith(f"{authentik.BASE_URL}/authorize/?")
    assert params["redirect_uri"] == "https://spoolify.test/auth/authentik/callback"
    assert params["code_challenge_method"] == "S256"
    assert "client_secret" not in params

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    jwk.update(kid="signing-key", use="sig", alg="RS256")
    now = int(time.time())
    signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048) if failure == "signature" else key
    token = jwt.encode({
        "iss": "https://wrong.test/" if failure == "issuer" else authentik.ISSUER,
        "aud": "wrong-client" if failure == "audience" else "client",
        "sub": "unlinked-subject" if failure == "subject" else "linked-subject",
        "nonce": "wrong-nonce" if failure == "nonce" else params["nonce"],
        "iat": now - 120,
        "exp": now - 60 if failure == "expired" else now + 120,
    }, signing_key, algorithm="RS256", headers={"kid": "signing-key"})

    called = []

    def provider(request):
        called.append(str(request.url))
        if request.method == "POST":
            assert str(request.url) == f"{authentik.BASE_URL}/token/"
            fields = parse_qs(request.content.decode())
            assert fields["code"] == ["auth-code"]
            assert fields["client_secret"] == ["test-secret"]
            assert fields["redirect_uri"] == [params["redirect_uri"]]
            digest = hashlib.sha256(fields["code_verifier"][0].encode()).digest()
            assert urlsafe_b64encode(digest).rstrip(b"=").decode() == params["code_challenge"]
            return httpx.Response(200, json={"id_token": token})
        assert str(request.url) == f"{authentik.ISSUER}jwks/"
        return httpx.Response(200, json={"keys": [jwk]})

    client_class = httpx.Client

    def provider_client(**kwargs):
        return client_class(transport=httpx.MockTransport(provider), **kwargs)

    monkeypatch.setattr(authentik.httpx, "Client", provider_client)
    response = browser.get(authentik.CALLBACK_PATH, params={
        "code": "auth-code",
        "state": "wrong-state" if failure == "state" else params["state"],
    })
    assert authentik.FLOW_COOKIE not in browser.cookies
    if failure:
        assert response.status_code == 400
        assert browser.get("/auth/me").status_code == 401
        assert len(called) == (0 if failure == "state" else 2)
    else:
        assert response.status_code == 303
        assert response.headers["location"] == "/"
        assert "Secure" in response.headers.get_list("set-cookie")[0]
        assert browser.get("/auth/me").json() == {"username": "alice"}
        assert browser.post("/auth/logout").status_code == 302
        assert browser.get("/auth/me").status_code == 401


def test_authentik_is_opt_in(client):
    assert auth.create_user("alice", DEFAULT_PASSWORD)
    page = client.get("/login").text
    assert "Sign in with Beachill" not in page
    assert 'name="username"' in page
    assert 'name="password"' in page
    assert client.get("/auth/authentik").status_code == 404
    assert client.get(authentik.CALLBACK_PATH).status_code == 404
