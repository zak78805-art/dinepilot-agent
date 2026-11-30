from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from app.api import routes
from app.api.routes import router as agent_router
from app.clients.http_pool import (
    close_shared_backend_client,
    close_shared_llm_client,
    open_shared_backend_client,
    open_shared_llm_client,
)
from app.config import get_settings
from app.observability.context import TraceIdMiddleware


_draining = False


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    global _draining
    _draining = False
    settings = get_settings()
    open_shared_backend_client(
        base_url=settings.sky_backend_base_url,
        timeout_seconds=getattr(settings, 'backend_http_timeout_seconds', 10.0),
        max_connections=getattr(settings, 'backend_http_max_connections', 50),
        max_keepalive_connections=getattr(settings, 'backend_http_max_keepalive', 20),
    )
    open_shared_llm_client(
        timeout_seconds=getattr(settings, 'llm_http_timeout_seconds', 60.0),
        max_connections=getattr(settings, 'llm_http_max_connections', 50),
        max_keepalive_connections=getattr(settings, 'llm_http_max_keepalive', 20),
    )
    try:
        yield
    finally:
        _draining = True
        for agent_svc in (getattr(routes, 'merchant_agent', None), getattr(routes, 'customer_agent', None)):
            shutdown_fn = getattr(agent_svc, 'shutdown', None)
            if callable(shutdown_fn):
                await shutdown_fn()
            else:
                manager = getattr(agent_svc, 'review_manager', None)
                if manager is not None:
                    await manager.shutdown()
        await close_shared_llm_client()
        await close_shared_backend_client()


app = FastAPI(
    title="DinePilot Agent",
    description="餐饮双端生产级 AI Agent 服务",
    version="0.2.0",
    lifespan=_lifespan,
)
app.add_middleware(TraceIdMiddleware)
app.include_router(agent_router)


@app.get("/health", tags=["system"])
@app.get("/healthz", tags=["system"])
async def health() -> dict[str, str]:
    return {"status": "ok", "service": "sky-agent"}


@app.get("/readyz", tags=["system"])
async def readiness():
    """Kubernetes readiness probe: fails closed during graceful drain or Redis outage."""
    checks: dict[str, str | bool] = {"draining": _draining, "redis": "not_configured"}
    if _draining:
        return JSONResponse(status_code=503, content={"status": "draining", "checks": checks})

    state_store = getattr(routes.merchant_agent, 'state_store', None)
    if state_store is not None:
        ok = await state_store.ping()
        checks["redis"] = "ok" if ok else "down"
        if not ok:
            return JSONResponse(status_code=503, content={"status": "not_ready", "checks": checks})

    return {"status": "ready", "checks": checks}
