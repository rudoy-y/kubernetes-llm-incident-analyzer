import asyncio
import logging
import os
import time

from fastapi import FastAPI, HTTPException, Response
from prometheus_client import (
    Counter,
    Histogram,
    generate_latest,
    CONTENT_TYPE_LATEST,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("thesis-demo")

app = FastAPI(title="Thesis Demo API")

REQUESTS = Counter(
    "thesis_http_requests_total",
    "Total HTTP requests",
    ["endpoint", "status"],
)

LATENCY = Histogram(
    "thesis_http_request_duration_seconds",
    "HTTP request duration",
    ["endpoint"],
)

READY = True
MEMORY_BLOCKS = []


def record(endpoint, status, started):
    REQUESTS.labels(endpoint, str(status)).inc()
    LATENCY.labels(endpoint).observe(
        time.monotonic() - started
    )


@app.get("/")
def root():
    return {"service": "thesis-demo", "status": "running"}


@app.get("/health")
def health():
    return {"status": "healthy"}


@app.get("/ready")
def ready():
    if not READY:
        raise HTTPException(status_code=503, detail="Not ready")
    return {"status": "ready"}


@app.get("/metrics")
def metrics():
    return Response(
        generate_latest(),
        media_type=CONTENT_TYPE_LATEST,
    )


@app.get("/work")
async def work():
    started = time.monotonic()
    await asyncio.sleep(0.05)
    record("/work", 200, started)
    return {"result": "success"}


@app.get("/fault/error")
def fault_error():
    started = time.monotonic()
    logger.error("Simulated application error: database query failed")
    record("/fault/error", 500, started)
    raise HTTPException(
        status_code=500,
        detail="Simulated database error",
    )


@app.get("/fault/slow")
async def fault_slow(seconds: float = 3):
    seconds = max(0, min(seconds, 10))
    started = time.monotonic()
    logger.warning("Simulated dependency latency: %s seconds", seconds)
    await asyncio.sleep(seconds)
    record("/fault/slow", 200, started)
    return {"delay_seconds": seconds}


@app.get("/fault/cpu")
def fault_cpu(seconds: float = 5):
    seconds = max(0, min(seconds, 15))
    started = time.monotonic()
    deadline = started + seconds
    while time.monotonic() < deadline:
        pass
    record("/fault/cpu", 200, started)
    return {"cpu_load_seconds": seconds}


@app.get("/fault/memory")
def fault_memory(mb: int = 50):
    mb = max(1, min(mb, 100))
    MEMORY_BLOCKS.append(bytearray(mb * 1024 * 1024))
    logger.warning("Allocated %s MiB; blocks=%s", mb, len(MEMORY_BLOCKS))
    return {"allocated_mb": mb, "blocks": len(MEMORY_BLOCKS)}


@app.get("/fault/memory/reset")
def reset_memory():
    MEMORY_BLOCKS.clear()
    return {"status": "memory released"}


@app.get("/fault/readiness/off")
def readiness_off():
    global READY
    READY = False
    logger.error("Simulated readiness failure")
    return {"ready": False}


@app.get("/fault/readiness/on")
def readiness_on():
    global READY
    READY = True
    return {"ready": True}


@app.get("/fault/crash")
def fault_crash():
    logger.critical("Simulated fatal application crash")
    os._exit(1)

