"""Desktop backend: /api/plugins/sabbath/* for desktop/plugin.js."""

from __future__ import annotations

import sys
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException
from hermes_sdk.services import DashboardServices

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sabbath_core as core  # noqa: E402
from sabbath_store import Store, doctor  # noqa: E402


def _view(store: Store) -> dict:
    with store.locked_state() as s:
        v = core.public_view(s)
        v["doctor"] = doctor(s)
        v["jobs"] = [] if v["rest"] else store.runnable_jobs()
        return v


class Backend:
    """Handlers are plain functions, so file locks and deliveries run off the server's event loop."""

    def build_router(self, services: DashboardServices) -> APIRouter:
        router = APIRouter()

        def store() -> Store:  # per request: the profile it acts for
            return Store(services.services)

        @router.get("/state")
        def state():
            return _view(store())

        @router.post("/keep")
        def keep(body: dict):
            st = store()
            with st.locked_state() as s:
                s["keeping"] = bool(body.get("keeping"))
                core._log(s, time.time(), "Weekly rest on." if s["keeping"] else "Weekly rest off.")
            st.notify_desktop()
            return _view(st)

        @router.post("/begin")
        def begin(body: dict):
            kind = "try" if body.get("try") else "now"
            seconds = core.TRY_SECONDS if kind == "try" else float(body.get("hours") or 24) * 3600
            return {"message": store().begin_now(max(60.0, min(72 * 3600.0, seconds)), kind=kind)}

        @router.post("/end")
        def end():
            return {"message": store().end_now()}

        @router.post("/ox")
        def ox(body: dict):
            st = store()
            with st.locked_state() as s:
                msg = core.ox(s, time.time(), body.get("why", ""))
            st.notify_desktop()
            return {"message": msg}

        @router.post("/set-aside")
        def set_aside(body: dict):
            st = store()
            try:
                with st.locked_state() as s:
                    item = core.set_aside(s, body.get("item", ""), time.time())
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
            st.notify_desktop()
            return item

        return router


dashboard_backend = Backend()
