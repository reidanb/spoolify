"""Spoolify's confidential OpenID Connect client for Beachill Authentik."""

import base64
from dataclasses import dataclass
import hashlib
import hmac
import json
import os
import secrets
from urllib.parse import urlencode, urlsplit

import httpx
from itsdangerous import BadData, URLSafeTimedSerializer
import jwt

from auth import _secret_key

BASE_URL = "https://auth.beachill.net/application/o"
ISSUER = f"{BASE_URL}/spoolify/"
CALLBACK_PATH = "/auth/authentik/callback"
FLOW_COOKIE = "spoolify_authentik"
FLOW_MAX_AGE = 600


class SignInError(ValueError):
    """The Authentik response could not be accepted."""


SIGN_IN_ERRORS = (ValueError, httpx.HTTPError, jwt.PyJWTError)


@dataclass(frozen=True)
class Config:
    client_id: str
    client_secret: str
    redirect_uri: str
    accounts: dict[str, str]


def config() -> Config | None:
    client_id = os.environ.get("SPOOLIFY_AUTHENTIK_CLIENT_ID", "").strip()
    if not client_id:
        return None
    client_secret = os.environ.get("SPOOLIFY_AUTHENTIK_CLIENT_SECRET", "").strip()
    origin = os.environ.get("SPOOLIFY_AUTHENTIK_ORIGIN", "").strip().rstrip("/")
    try:
        url = urlsplit(origin)
        accounts = json.loads(os.environ.get("SPOOLIFY_AUTHENTIK_ACCOUNTS", "{}"))
        if (
            not client_secret or url.scheme != "https" or not url.hostname or url.username is not None
            or url.path or "?" in origin or "#" in origin or any(char.isspace() for char in origin)
            or not isinstance(accounts, dict) or not accounts
            or not all(subject and isinstance(user, str) and user for subject, user in accounts.items())
        ):
            raise ValueError
    except ValueError as exc:
        raise RuntimeError("Invalid Spoolify Authentik configuration") from exc
    return Config(client_id, client_secret, origin + CALLBACK_PATH, accounts)


def _flow_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(_secret_key(), salt="authentik-flow.v1")


def begin(settings: Config) -> tuple[str, str]:
    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    params = urlencode({
        "client_id": settings.client_id,
        "redirect_uri": settings.redirect_uri,
        "response_type": "code",
        "scope": "openid",
        "state": state,
        "nonce": nonce,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })
    return f"{BASE_URL}/authorize/?{params}", _flow_serializer().dumps((state, nonce, verifier))


def complete(settings: Config, flow: str, state: str, code: str) -> str:
    try:
        expected_state, nonce, verifier = _flow_serializer().loads(flow, max_age=FLOW_MAX_AGE)
    except BadData as exc:
        raise SignInError from exc
    if not state or not hmac.compare_digest(state.encode(), expected_state.encode()) or not code:
        raise SignInError

    with httpx.Client(timeout=10) as client:
        token = client.post(f"{BASE_URL}/token/", data={
            "grant_type": "authorization_code",
            "client_id": settings.client_id,
            "client_secret": settings.client_secret,
            "redirect_uri": settings.redirect_uri,
            "code": code,
            "code_verifier": verifier,
        })
        token.raise_for_status()
        token_payload = token.json()
        id_token = token_payload.get("id_token") if isinstance(token_payload, dict) else None
        if not isinstance(id_token, str):
            raise SignInError
        kid = jwt.get_unverified_header(id_token).get("kid")
        if not isinstance(kid, str) or not kid:
            raise SignInError
        keys = client.get(f"{ISSUER}jwks/")
        keys.raise_for_status()
        jwks = keys.json()
        if not isinstance(jwks, dict):
            raise SignInError
        matching = [key for key in jwt.PyJWKSet.from_dict(jwks).keys if key.key_id == kid and key.public_key_use in (None, "sig")]
        if len(matching) != 1 or matching[0].key_type != "RSA":
            raise SignInError
        claims = jwt.decode(
            id_token, matching[0].key, algorithms=["RS256"], issuer=ISSUER, audience=settings.client_id,
            options={"require": ["iss", "aud", "sub", "exp", "iat", "nonce"]}, leeway=30,
        )

    if claims["nonce"] != nonce or claims.get("azp", settings.client_id) != settings.client_id:
        raise SignInError
    if isinstance(claims["aud"], list) and len(claims["aud"]) > 1 and "azp" not in claims:
        raise SignInError
    username = settings.accounts.get(claims["sub"])
    if username is None:
        raise SignInError
    return username
