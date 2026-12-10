import logging
import time
from contextlib import asynccontextmanager

import numpy as np
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import JSONResponse, Response

from .config import MLFLOW_TRACKING_URI, MODEL_NAME, MODEL_STAGE, SKIP_MODEL_LOAD
from .model_registry import load_model, predict_proba
from .monitoring.drift import update_input_stats
from .monitoring.metrics import (
    INFERENCE_ERRORS,
    INFLIGHT,
    REQUEST_COUNT,
    REQUEST_LATENCY,
)

logger = logging.getLogger(__name__)

model = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global model
    if not SKIP_MODEL_LOAD:
        model = load_model(MODEL_NAME, MODEL_STAGE)
    yield


app = FastAPI(
    title="MLOps Factory Inference",
    version="1.0.0",
    lifespan=lifespan,
    responses={400: {"description": "Malformed request body"}},
)


@app.exception_handler(RequestValidationError)
async def validation_error_handler(
    _request: Request, exc: RequestValidationError
) -> JSONResponse:
    errors = [
        {key: value for key, value in error.items() if key not in {"ctx", "input"}}
        for error in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": errors})


class InferenceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    temperature: float = Field(..., allow_inf_nan=False, strict=True)
    vibration: float = Field(..., allow_inf_nan=False, strict=True)
    pressure: float = Field(..., allow_inf_nan=False, strict=True)
    rpm: float = Field(..., allow_inf_nan=False, strict=True)


class InferenceResponse(BaseModel):
    ok: bool
    defect_probability: float


class HealthResponse(BaseModel):
    status: str
    model_loaded: bool
    tracking_uri: str


@app.get("/healthz", response_model=HealthResponse)
def healthz() -> HealthResponse:
    return HealthResponse(
        status="ok",
        model_loaded=model is not None,
        tracking_uri=MLFLOW_TRACKING_URI,
    )


@app.get(
    "/metrics",
    response_model=None,
    response_class=Response,
    responses={
        200: {
            "content": {
                CONTENT_TYPE_LATEST.split(";")[0]: {"schema": {"type": "string"}}
            }
        }
    },
)
def metrics() -> Response:
    data = generate_latest()
    return Response(content=data, media_type=CONTENT_TYPE_LATEST)


@app.post("/infer", response_model=InferenceResponse)
def infer(req: InferenceRequest) -> InferenceResponse:
    start = time.time()
    INFLIGHT.inc()
    status = "200"
    try:
        x = np.array(
            [req.temperature, req.vibration, req.pressure, req.rpm], dtype=float
        ).reshape(1, -1)
        update_input_stats(x[0])
        p = float(predict_proba(model, x))
        if not np.isfinite(p) or not 0.0 <= p <= 1.0:
            raise ValueError("model returned an invalid probability")
        return InferenceResponse(ok=True, defect_probability=float(p))
    except Exception:
        INFERENCE_ERRORS.inc()
        status = "500"
        logger.exception("Inference failed")
        raise HTTPException(status_code=500, detail="Inference failed")
    finally:
        REQUEST_LATENCY.observe(time.time() - start)
        REQUEST_COUNT.labels(endpoint="/infer", method="POST", status=status).inc()
        INFLIGHT.dec()
