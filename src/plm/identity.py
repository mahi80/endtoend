"""Who is calling. In the cloud: the load balancer signs people in (OIDC) and signs a header we verify. Locally: demo users."""
from __future__ import annotations

import hmac
import json
import os
from functools import lru_cache

import httpx
import jwt

from .config import cfg

DEMO = {
    "asha": {"role": "support_engineer", "groups": ["plm-support"]},
    "ravi": {"role": "support_lead", "groups": ["plm-support", "plm-support-restricted"]},
    "neha": {"role": "viewer", "groups": ["plm-support"]},
}


class NotSignedIn(Exception):
    pass


@lru_cache(32)
def _alb_key(region: str, kid: str) -> str:
    if not kid.replace("-", "").isalnum():
        raise NotSignedIn("bad key id")
    r = httpx.get(f"https://public-keys.auth.elb.{region}.amazonaws.com/{kid}", timeout=5)
    r.raise_for_status()
    return r.text


def from_alb(token: str) -> dict:
    h = jwt.get_unverified_header(token)
    if h.get("signer") != os.environ["ALB_ARN"]:  # otherwise any load balancer in AWS could sign for us
        raise NotSignedIn("token was not signed by our load balancer")
    try:
        c = jwt.decode(token, _alb_key(cfg().platform.region, h["kid"]), algorithms=["ES256"], options={"verify_aud": False})
    except jwt.PyJWTError as e:
        raise NotSignedIn(str(e)) from e
    return _from_claims(c)


@lru_cache
def _jwks(issuer: str) -> jwt.PyJWKClient:
    return jwt.PyJWKClient(f"{issuer}/.well-known/jwks.json", cache_keys=True)


def from_id_token(token: str) -> dict:
    """AgentCore: the caller is an AWS principal, and passes the signed-in person's Cognito ID token along."""
    iss = os.environ["COGNITO_ISSUER"]
    try:
        c = jwt.decode(token, _jwks(iss).get_signing_key_from_jwt(token).key, algorithms=["RS256"], audience=os.environ["COGNITO_CLIENT_ID"], issuer=iss)
    except jwt.PyJWTError as e:
        raise NotSignedIn(str(e)) from e
    if c.get("token_use") != "id":
        raise NotSignedIn("send the ID token, not the access token")
    return _from_claims(c)


def _from_claims(c: dict) -> dict:
    roles = [r for r in ("support_lead", "support_engineer", "viewer") if r in str(c.get("custom:plm_role", "")).split(",")]
    if not roles or not c.get("custom:tenant"):
        raise NotSignedIn("your account has no PLM role or tenant")
    return {"id": c.get("email") or c["sub"], "role": roles[0], "tenant": c["custom:tenant"], "groups": [g for g in str(c.get("custom:plm_groups", "")).split(",") if g], "type": "human"}


def eval_user(token: str | None, name: str | None) -> dict | None:
    """The DeepEval gate has its own tenant, so it never touches real memory or tickets."""
    ev = os.getenv("EVAL_TOKEN")
    if ev and token and hmac.compare_digest(ev.encode(), token.encode()) and name in DEMO:
        return {"id": name, "tenant": "eval", "type": "human", **DEMO[name]}
    return None


def person(headers, cookies) -> dict:
    if cfg().platform.mode == "cloud":
        if e := eval_user(headers.get("x-eval-token"), headers.get("x-user")):
            return e
        if not (t := headers.get("x-amzn-oidc-data")):
            raise NotSignedIn("sign in first")
        return from_alb(t)
    name = headers.get("x-user") or cookies.get("user") or "asha"
    if name not in DEMO:
        raise NotSignedIn(f"unknown demo user '{name}'")
    return {"id": name, "tenant": "demo", "type": "human", **DEMO[name]}


def agent(headers) -> dict:
    """Other agents use a bearer token. They are type 'agent', so they can never approve anything."""
    raw = os.getenv("A2A_CLIENTS")
    if not raw and cfg().platform.mode != "cloud":
        raw = json.dumps({"dev-agent-token": {"id": "agent:demo", "tenant": "demo", "role": "support_engineer", "groups": ["plm-support"]}})
    given = (headers.get("authorization") or "").removeprefix("Bearer ").encode()
    for tok, who in json.loads(raw or "{}").items():
        if given and hmac.compare_digest(given, tok.encode()):
            return {**who, "type": "agent"}
    raise NotSignedIn("unknown agent")
