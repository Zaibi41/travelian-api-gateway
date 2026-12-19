"""Real RSA-signed Cognito-shaped tokens with a local key and mocked JWKS HTTP; no real tokens or network."""

import io
import json
import time
from unittest.mock import Mock

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from app.core.authentication import get_verifier
from app.core.config import settings
from app.core.integration_security import machine_verifier

ISSUER = "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_TESTPOOL"
HUMAN_CLIENT = "humanclient123"
PARTNER = "partnerclient1"
FLIGHTS, HOTELS, GROUPS = "test-api/flights", "test-api/hotels", "test-api/groups"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def configure(monkeypatch) -> None:
    monkeypatch.setattr(settings, "cognito_issuer", ISSUER)
    monkeypatch.setattr(settings, "cognito_app_client_id", HUMAN_CLIENT)
    monkeypatch.setattr(settings, "cognito_agency_claim", None)
    monkeypatch.setattr(settings, "integration_flight_search_scope", FLIGHTS)
    monkeypatch.setattr(settings, "integration_hotel_search_scope", HOTELS)
    monkeypatch.setattr(settings, "integration_search_scope", GROUPS)
    keyset = {"keys": [dict(json.loads(RSAAlgorithm.to_jwk(KEY.public_key())), kid="k", alg="RS256", use="sig")]}
    opener = Mock()
    opener.open.side_effect = lambda request, timeout: io.BytesIO(json.dumps(keyset).encode())
    monkeypatch.setattr("urllib.request.build_opener", lambda *a: opener)
    monkeypatch.setattr("urllib.request.urlopen", lambda request, timeout=None, context=None: opener.open(request, timeout))
    get_verifier.cache_clear()
    machine_verifier.cache_clear()


def _sign(claims: dict) -> str:
    now = int(time.time())
    return jwt.encode({"iss": ISSUER, "iat": now, "exp": now + 600, "token_use": "access", **claims}, KEY,
                      algorithm="RS256", headers={"kid": "k"})


def machine(client_id: str = PARTNER, *scopes: str) -> dict:
    scope = " ".join(scopes or (FLIGHTS, HOTELS, GROUPS))
    return {"Authorization": "Bearer " + _sign({"sub": client_id, "client_id": client_id, "scope": scope})}


def human(sub: str) -> dict:
    return {"Authorization": "Bearer " + _sign({"sub": sub, "client_id": HUMAN_CLIENT})}
