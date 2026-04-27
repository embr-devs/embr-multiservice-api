"""Backend API for the multi-service sample.

Exposes 2 endpoints that the frontend calls:
  - POST /api/summarize  → calls Foundry to summarize the request body
  - GET  /api/stats      → returns a hit counter from Valkey

Also enforces a shared-secret API key (X-Service-Token) so that even though the
URL is public, only the partner frontend can call it. This is the cheapest
way to do service-to-service auth on Embr today; a real platform feature
would let us declare this in embr.yaml and have the ingress enforce it.
"""

from __future__ import annotations

import logging
import os
import time

import redis
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException
from openai import OpenAI
from pydantic import BaseModel

load_dotenv()
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = FastAPI(title="Embr × Foundry — Multi-service API")

SERVICE_TOKEN = os.environ.get("SERVICE_TOKEN", "")


def _redis() -> redis.Redis | None:
    url = os.environ.get("CACHE_URL") or os.environ.get("REDIS_URL")
    if not url:
        return None
    try:
        c = redis.Redis.from_url(url, socket_connect_timeout=2, socket_timeout=2)
        c.ping()
        return c
    except Exception as exc:  # noqa: BLE001
        logger.warning("redis unavailable: %s", exc)
        return None


def _openai() -> OpenAI:
    return OpenAI(
        base_url=os.environ["FOUNDRY_BASE_URL"],
        api_key=os.environ["FOUNDRY_API_KEY"],
    )


def require_service_token(x_service_token: str | None = Header(default=None)) -> None:
    if not SERVICE_TOKEN:
        raise HTTPException(status_code=503, detail="server misconfigured: SERVICE_TOKEN not set")
    if x_service_token != SERVICE_TOKEN:
        raise HTTPException(status_code=401, detail="invalid service token")


@app.get("/health")
def health():
    r = _redis()
    return {
        "status": "ok",
        "cache": "ok" if r else "unavailable",
        "service_token_configured": bool(SERVICE_TOKEN),
        "has_foundry": bool(os.environ.get("FOUNDRY_BASE_URL") and os.environ.get("FOUNDRY_API_KEY")),
    }


class SummarizeBody(BaseModel):
    text: str


@app.post("/api/summarize", dependencies=[Depends(require_service_token)])
def summarize(body: SummarizeBody):
    r = _redis()
    if r is not None:
        r.incr("counter:summarize")
        r.expire("counter:summarize", 86400)
    started = time.time()
    try:
        resp = _openai().responses.create(
            model=os.environ.get("FOUNDRY_MODEL_DEPLOYMENT", "gpt-4.1-mini"),
            instructions="Summarize the user's text in 1-2 sentences.",
            input=[{"role": "user", "content": body.text}],
        )
        return {
            "summary": resp.output_text or "",
            "duration_ms": int((time.time() - started) * 1000),
        }
    except Exception as exc:  # noqa: BLE001
        logger.exception("foundry call failed")
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/api/stats", dependencies=[Depends(require_service_token)])
def stats():
    r = _redis()
    if r is None:
        return {"summarize_count": None, "cache": "unavailable"}
    return {
        "summarize_count": int(r.get("counter:summarize") or 0),
        "cache": "ok",
    }
