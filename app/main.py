"""URL shortener minimale: FastAPI + PostgreSQL (persistenza) + Redis (cache e contatore click).

Tutta la configurazione arriva da variabili d'ambiente, così è pronta per essere containerizzata.
"""

import os
import secrets
import string
from contextlib import asynccontextmanager

import psycopg
import redis
from fastapi import FastAPI, HTTPException
from fastapi.responses import RedirectResponse
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, HttpUrl

# --- Configurazione (da variabili d'ambiente) -------------------------------
DATABASE_URL = os.environ.get(
    "DATABASE_URL", "postgresql://shortener:shortener@localhost:5432/shortener"
)
REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
BASE_URL = os.environ.get("BASE_URL", "http://localhost:8000").rstrip("/")
CODE_LENGTH = int(os.environ.get("CODE_LENGTH", "6"))
CACHE_TTL_SECONDS = int(os.environ.get("CACHE_TTL_SECONDS", "3600"))

ALPHABET = string.ascii_letters + string.digits

pool: ConnectionPool | None = None
cache: redis.Redis | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global pool, cache
    pool = ConnectionPool(DATABASE_URL, min_size=1, max_size=10, open=True)
    cache = redis.Redis.from_url(REDIS_URL, decode_responses=True)

    # Crea la tabella al primo avvio
    with pool.connection() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS links (
                code        VARCHAR(16) PRIMARY KEY,
                url         TEXT        NOT NULL,
                created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
    yield
    pool.close()
    cache.close()


app = FastAPI(title="URL Shortener", lifespan=lifespan)


# --- Modelli ---------------------------------------------------------------
class ShortenRequest(BaseModel):
    url: HttpUrl


class ShortenResponse(BaseModel):
    code: str
    short_url: str
    url: str


class StatsResponse(BaseModel):
    code: str
    url: str
    clicks: int
    created_at: str


# --- Helper ----------------------------------------------------------------
def generate_code() -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(CODE_LENGTH))


def lookup_url(code: str) -> str | None:
    """Cerca prima in Redis, poi in Postgres (e popola la cache)."""
    cached = cache.get(f"link:{code}")
    if cached:
        return cached

    with pool.connection() as conn:
        row = conn.execute("SELECT url FROM links WHERE code = %s", (code,)).fetchone()
    if row is None:
        return None

    cache.set(f"link:{code}", row[0], ex=CACHE_TTL_SECONDS)
    return row[0]


# --- Endpoint --------------------------------------------------------------
@app.get("/health")
def health():
    """Utile per l'HEALTHCHECK di Docker: verifica DB e Redis."""
    try:
        with pool.connection() as conn:
            conn.execute("SELECT 1")
        cache.ping()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"unhealthy: {exc}")
    return {"status": "ok"}


@app.post("/shorten", response_model=ShortenResponse, status_code=201)
def shorten(body: ShortenRequest):
    url = str(body.url)
    for _ in range(5):  # riprova in caso (raro) di collisione del codice
        code = generate_code()
        try:
            with pool.connection() as conn:
                conn.execute(
                    "INSERT INTO links (code, url) VALUES (%s, %s)", (code, url)
                )
            break
        except psycopg.errors.UniqueViolation:
            continue
    else:
        raise HTTPException(status_code=500, detail="Impossibile generare un codice unico")

    return ShortenResponse(code=code, short_url=f"{BASE_URL}/{code}", url=url)


@app.get("/stats/{code}", response_model=StatsResponse)
def stats(code: str):
    with pool.connection() as conn:
        row = conn.execute(
            "SELECT url, created_at FROM links WHERE code = %s", (code,)
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Link non trovato")

    clicks = int(cache.get(f"clicks:{code}") or 0)
    return StatsResponse(
        code=code, url=row[0], clicks=clicks, created_at=row[1].isoformat()
    )


@app.get("/{code}")
def redirect(code: str):
    url = lookup_url(code)
    if url is None:
        raise HTTPException(status_code=404, detail="Link non trovato")
    cache.incr(f"clicks:{code}")
    return RedirectResponse(url, status_code=302)