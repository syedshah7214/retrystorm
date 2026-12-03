"""RetryStorm HTTP API + dashboard.  Run: uvicorn retrystorm.api:app --port 8408"""

from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from . import __version__
from .sim import POLICIES, Fault, SimError, compare, from_config, run_custom

HERE = Path(__file__).resolve().parent
MAX_BODY = 200_000

app = FastAPI(
    title="RetryStorm", version=__version__, description="Retry, timeout and circuit-breaker storm simulator."
)


@app.middleware("http")
async def guard(request: Request, call_next):
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > MAX_BODY:
        return JSONResponse({"detail": "request is too large"}, status_code=413)
    response: Response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    if request.url.path == "/":
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; img-src 'self' data:"
        )
    return response


class FaultIn(BaseModel):
    tier: int = Field(default=-1, ge=-6, le=5)
    start_s: float = Field(default=60, ge=0, le=1800)
    duration_s: float = Field(default=30, ge=0, le=1800)
    capacity_factor: float = Field(default=0.35, ge=0, le=1)
    extra_ms: float = Field(default=0, ge=0, le=60_000)


class EdgeIn(BaseModel):
    timeout_ms: float = Field(default=1000, gt=0, le=120_000)
    retries: int = Field(default=3, ge=0, le=10)
    backoff_ms: float = Field(default=0, ge=0, le=60_000)
    jitter: bool = False
    budget_ratio: float | None = Field(default=None, ge=0, le=10)
    breaker: bool = False
    open_s: float = Field(default=5, gt=0, le=600)


class TierIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    capacity_rps: float = Field(gt=0, le=1_000_000)
    base_ms: float = Field(default=20, ge=0, le=60_000)
    max_queue_s: float = Field(default=2, gt=0, le=600)


class CompareIn(BaseModel):
    fault: FaultIn = Field(default_factory=FaultIn)
    client_rps: float = Field(default=300, gt=0, le=100_000)


class SimIn(CompareIn):
    edges: list[EdgeIn] = Field(min_length=1, max_length=6)
    tiers: list[TierIn] | None = Field(default=None, max_length=6)


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "version": __version__}


@app.get("/api/policies")
def policies() -> dict:
    return {k: {"label": v["label"], "help": v["help"]} for k, v in POLICIES.items()}


@app.post("/api/compare")
def compare_endpoint(body: CompareIn) -> dict:
    try:
        return compare(Fault(**body.fault.model_dump()), body.client_rps)
    except SimError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/api/simulate")
def simulate_endpoint(body: SimIn) -> dict:
    try:
        return run_custom(from_config(body.model_dump()))
    except SimError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(HERE / "static" / "index.html")
