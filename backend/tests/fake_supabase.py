"""A stand-in for Supabase that answers from memory, for tests without a database."""

import time
import uuid

import httpx2
import jwt
from cryptography.hazmat.primitives.asymmetric import ec

ISSUER = "https://supabase.example.test/auth/v1"


def make_key(kid="key-1"):
    private = ec.generate_private_key(ec.SECP256R1())
    public = jwt.algorithms.ECAlgorithm.to_jwk(private.public_key(), as_dict=True)
    return private, {**public, "kid": kid, "alg": "ES256", "use": "sig"}


class FakeSupabase:
    def __init__(self):
        self.key, jwk = make_key()
        self.jwks = [jwk]
        self.requests: list[httpx2.Request] = []
        # Path to a response, or to a function that takes the request.
        self.answers = {}

    def transport(self):
        return httpx2.MockTransport(self._answer)

    async def _answer(self, request):
        self.requests.append(request)
        if request.url.path == "/auth/v1/.well-known/jwks.json" and self.jwks is not None:
            return httpx2.Response(200, json={"keys": self.jwks})
        answer = self.answers.get(request.url.path, httpx2.Response(500))
        if callable(answer):
            answer = answer(request)
        return await answer if hasattr(answer, "__await__") else answer

    def paths(self):
        return [request.url.path for request in self.requests]

    def token(self, *, key=None, kid="key-1", algorithm="ES256", **changes):
        claims = {
            "sub": str(uuid.uuid4()),
            "iss": ISSUER,
            "aud": "authenticated",
            "role": "authenticated",
            "exp": time.time() + 60,
            **changes,
        }
        claims = {name: value for name, value in claims.items() if value is not None}
        return jwt.encode(claims, key or self.key, algorithm=algorithm, headers={"kid": kid})
