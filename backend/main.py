"""HTTP and WebSocket server for WaveTwin 3D.

    python backend/main.py                                    from the repository root
    uvicorn --app-dir backend --factory main:create_app       the same, through uvicorn

Bound to 127.0.0.1:8080. Commands are HTTP POSTs under ``/api/v1`` and
telemetry is on ``/ws/v1``; see ARCHITECTURE.md section 5. There is no control
lease yet: every local client may send every command.
"""

from __future__ import annotations

import asyncio
import ctypes
import json
import logging
import math
import sys
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from concurrent.futures import Future
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from functools import partial
from pathlib import Path
from typing import Any
from uuid import uuid4

import anyio
from drivers import (
    DriverError,
    FaultKind,
    MotionDriver,
    NotCommissionedError,
    TwinCatAdsDriver,
    VirtualDriver,
    require_commissioned,
)
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from paddle_setup import router as setup_router
from physics import (
    Basin,
    LimitViolation,
    PaddleTrajectory,
    SeaState,
    WaveSynthesizer,
    load_basin,
    parse_wave_data,
)
from physics.basin import DEFAULT_CONFIG_PATH
from schemas import Body, SeaStateModel
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from storage import Database, StorageError
from storage_api import Storage, live_calibration, ok, open_storage, router, shadow_calibration
from supervisor import CommandError, Mode, Supervisor
from telemetry import Client, Hub, message

log = logging.getLogger(__name__)

VERSION = "0.1.0"
HOST, PORT = "127.0.0.1", 8080
SUBPROTOCOL = "wavetwin.v1"
_ROOT = Path(__file__).resolve().parents[1]
FRONTEND_DIST = _ROOT / "frontend" / "dist"
DATABASE = _ROOT / "data" / "wavetwin.sqlite3"
RECORDINGS = _ROOT / "recordings"

# Trajectories are large (about 250 MB for 600 s and 256 paddles), so keep few.
_KEPT_PREFLIGHTS = 2
_HTTP_STATUS = {
    "INVALID_MESSAGE": 422,
    "INVALID_STATE": 409,
    "LIMIT_EXCEEDED": 422,
    "NOT_COMMISSIONED": 403,
    "SAFETY_OPEN": 409,
    "HARDWARE_UNAVAILABLE": 503,
    "INTERNAL": 500,
    "REPLAY_ACTIVE": 409,
    "NOT_FOUND": 404,
    "ALREADY_EXISTS": 409,
    "UNREADABLE": 422,
    "DISK_FULL": 507,
    "STORAGE_ERROR": 500,
}
_LOCAL_HOSTS = ("127.0.0.1", "localhost", "[::1]")
_CSP = (
    "default-src 'self'; connect-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; worker-src 'self' blob:"
)

DriverFactory = Callable[[Basin, dict[str, Any]], MotionDriver]


# --- Requests --------------------------------------------------------------


class ApplyModel(Body):
    preflight_id: str


class RampModel(Body):
    ramp_s: float | None = None


class ModeSetModel(Body):
    mode: Mode


class AwaModel(Body):
    enabled: bool


class InjectModel(Body):
    paddle_id: int
    kind: FaultKind = FaultKind.DRIVE_FAULT


class ClearModel(Body):
    paddle_id: int | None = None


# --- Sea states ------------------------------------------------------------


@dataclass
class SeaStates:
    """Runs preflights one at a time, off the event loop, and keeps the last few."""

    synthesizer: WaveSynthesizer
    supervisor: Supervisor
    database: Database
    _results: OrderedDict[str, PaddleTrajectory | LimitViolation] = field(
        default_factory=OrderedDict
    )
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def preflight(self, body: SeaStateModel) -> dict[str, Any]:
        """Synthesise the whole record and check every limit. Moves nothing."""
        try:
            sea = SeaState.from_dict(body.model_dump())
            async with self._lock:
                synthesizer = self.synthesizer
                result, preview = await asyncio.to_thread(self._synthesize, synthesizer, sea)
        except (ValueError, NotImplementedError) as error:
            raise CommandError("INVALID_MESSAGE", str(error)) from error
        if synthesizer is not self.synthesizer:
            raise CommandError(
                "INVALID_STATE", "the paddle limits changed during the check: run it again"
            )
        preflight_id = uuid4().hex
        self._results[preflight_id] = result
        while len(self._results) > _KEPT_PREFLIGHTS:
            self._results.popitem(last=False)
        peaks, record = result.report.peaks, result.record
        answer = {
            "preflight_id": preflight_id,
            "accepted": result.accepted,
            "max_scale": result.report.max_scale,
            "peaks": result.report.to_dict()["peaks"],
            "notes": list(result.report.notes),
            "metrics": {
                "calculated_hs_m": record.calculated_hs_m,
                "peak_period_s": record.peak_period_s,
                "sample_count": len(record.time),
                "dt_s": 1.0 / record.sample_rate_hz,
                "peak_angle_deg": math.degrees(peaks["angle"].value),
                "peak_velocity_deg_s": math.degrees(peaks["velocity"].value),
            },
            **preview,
        }
        if isinstance(result, LimitViolation):
            answer["rejection"] = _rejection(result)
        return answer

    def _synthesize(
        self, synthesizer: WaveSynthesizer, sea: SeaState
    ) -> tuple[PaddleTrajectory | LimitViolation, dict[str, Any]]:
        data = None
        if sea.dataset_id is not None:
            stored = self.database.dataset(sea.dataset_id)
            data = parse_wave_data(
                stored.kind,  # type: ignore[arg-type]
                stored.csv,
                synthesizer.basin.depth,
            )
        result = synthesizer.synthesize(sea, data)
        return result, result.record.preview()

    async def export_csv(self, preflight_id: str | None) -> str:
        """The record of a passed preflight; of the newest one without an id."""
        if preflight_id is None:
            preflight_id = next(reversed(self._results), "")
        result = self._results.get(preflight_id)
        if result is None:
            raise CommandError("NOT_FOUND", "no such preflight: run the preflight check again")
        if isinstance(result, LimitViolation):
            raise CommandError("LIMIT_EXCEEDED", result.message, _rejection(result))
        return await asyncio.to_thread(result.record.to_csv)

    def set_basin(self, basin: Basin) -> None:
        """Forget every result that was checked against the old limits."""
        self.synthesizer = WaveSynthesizer(basin)
        self._results.clear()

    async def apply(self, preflight_id: str) -> dict[str, Any]:
        result = self._results.get(preflight_id)
        if result is None:
            raise CommandError("INVALID_MESSAGE", "unknown or expired preflight_id")
        if isinstance(result, LimitViolation):
            raise CommandError("LIMIT_EXCEEDED", result.message, _rejection(result))
        return await _run(self.supervisor, lambda: self.supervisor.apply_sea_state(result))


def _rejection(violation: LimitViolation) -> dict[str, Any]:
    """Why the sea state was refused, and the wave height factor that would pass."""
    body = SeaStateModel(**asdict(violation.suggested_sea_state()))
    return {
        "code": violation.code,
        "message": violation.message,
        "violated": list(violation.report.violated),
        "safe_scale_factor": violation.suggested_scale,
        "suggested_sea_state": body.model_dump(),
    }


async def _run(supervisor: Supervisor, command: Callable[[], Any]) -> dict[str, Any]:
    future: Future[Any] = supervisor.submit(command)
    result: dict[str, Any] = await asyncio.wrap_future(future)
    return result


# --- Request guard ---------------------------------------------------------


class LocalOnly:
    """Accepts only requests addressed to this PC and made by its own pages.

    Without this, any web site open in a browser on the control PC could send
    commands to 127.0.0.1.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        host, origin = headers.get("host", ""), headers.get("origin")
        name = host if host.endswith("]") else host.rsplit(":", 1)[0]
        allowed = name in _LOCAL_HOSTS and origin in (None, f"http://{host}")
        if scope["type"] == "websocket":
            if allowed:
                await self.app(scope, receive, send)
            else:
                await receive()
                await send({"type": "websocket.close", "code": 1008})
            return
        if not allowed:
            refusal = _error("INVALID_MESSAGE", "request from another origin", status=403)
            await refusal(scope, receive, send)
            return

        async def send_with_policy(event: Message) -> None:
            if event["type"] == "http.response.start":
                MutableHeaders(scope=event)["Content-Security-Policy"] = _CSP
            await send(event)

        await self.app(scope, receive, send_with_policy)


def _error(
    code: str, text: str, details: dict[str, Any] | None = None, status: int | None = None
) -> JSONResponse:
    body = {"ok": False, "error": {"code": code, "message": text, "details": details or {}}}
    return JSONResponse(body, status_code=status or _HTTP_STATUS[code])


# --- Application -----------------------------------------------------------


class _PowerThrottling(ctypes.Structure):
    _fields_ = [(n, ctypes.c_ulong) for n in ("version", "control_mask", "state_mask")]


def _disable_power_throttling() -> None:
    """Keep Windows from slowing this process down when it has no visible window.

    On hybrid CPUs such a process runs on efficiency cores at a low clock. That
    halves the control loop's rate, and simulated time and telemetry with it.
    """
    if sys.platform != "win32":
        return
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    execution_speed, process_power_throttling = 1, 4
    setting = _PowerThrottling(1, execution_speed, 0)
    if not kernel32.SetProcessInformation(
        ctypes.c_void_p(kernel32.GetCurrentProcess()),
        process_power_throttling,
        ctypes.byref(setting),
        ctypes.c_ulong(ctypes.sizeof(setting)),
    ):
        log.warning("power throttling stays on: error %d", ctypes.get_last_error())


def create_app(
    config_path: str | Path = DEFAULT_CONFIG_PATH,
    live_driver: DriverFactory = TwinCatAdsDriver,
    frontend: Path = FRONTEND_DIST,
    database: Path = DATABASE,
    recordings: Path = RECORDINGS,
) -> FastAPI:
    basin = load_basin(config_path)
    config = json.loads(Path(config_path).read_text(encoding="utf-8"))
    hub = Hub()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        _disable_power_throttling()
        loop = asyncio.get_running_loop()
        storage: Storage | None = None

        def on_frame(frame: bytes) -> None:
            if storage is not None:
                storage.library.put_frame(frame)
            _post(loop, hub.publish_frame, frame)

        def on_event(kind: str, data: dict[str, Any]) -> None:
            if storage is not None:
                storage.library.put_event(kind, data)
            _post(loop, hub.publish_event, kind, data)

        store = Database(database)
        supervisor = Supervisor(
            basin, config, on_frame, on_event, calibration=shadow_calibration(store, basin)
        )
        storage = open_storage(
            basin, config, supervisor, store, recordings, hub, partial(_post, loop)
        )
        app.state.supervisor = supervisor
        app.state.storage = storage
        app.state.sea_states = SeaStates(WaveSynthesizer(basin), supervisor, store)
        supervisor.start()
        try:
            yield
        finally:
            await storage.player.close()
            await asyncio.to_thread(supervisor.shutdown)
            await asyncio.to_thread(storage.library.close)
            store.close()

    # The interactive docs pages load scripts from a CDN, so they are off.
    app = FastAPI(
        title="WaveTwin 3D", version=VERSION, lifespan=lifespan, docs_url=None, redoc_url=None
    )
    app.add_middleware(LocalOnly)
    _add_error_handlers(app)

    def supervisor() -> Supervisor:
        return app.state.supervisor  # type: ignore[no-any-return]

    async def run(command: Callable[[], Any]) -> dict[str, Any]:
        return ok(await _run(supervisor(), command))

    @app.get("/api/v1/status")
    async def status() -> dict[str, Any]:
        return await run(supervisor().status)

    @app.get("/api/v1/paddles/{paddle_id}")
    async def paddle(paddle_id: int) -> dict[str, Any]:
        return await run(lambda: supervisor().paddle(paddle_id))

    @app.post("/api/v1/sea-state/preflight")
    async def preflight(body: SeaStateModel) -> dict[str, Any]:
        """An over-limit sea state is a normal answer: ``accepted`` is false and
        ``rejection`` holds the reason and ``safe_scale_factor``."""
        return ok(await app.state.sea_states.preflight(body))

    @app.get("/api/v1/preflight/export.csv")
    async def export_preflight(preflight_id: str | None = None) -> Response:
        """Elevation and flap command as a file. Refused for a sea state over a limit."""
        text = await app.state.sea_states.export_csv(preflight_id)
        return Response(
            text,
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="wavetwin_preflight.csv"'},
        )

    @app.post("/api/v1/sea-state/apply")
    async def apply(body: ApplyModel) -> dict[str, Any]:
        return ok(await app.state.sea_states.apply(body.preflight_id))

    @app.post("/api/v1/mode")
    async def set_mode(body: ModeSetModel) -> dict[str, Any]:
        control = supervisor()
        # Paddle setup may have replaced the ones that the server started with.
        basin, config = app.state.storage.basin, app.state.storage.config
        if body.mode == "live":
            require_commissioned(config)
        await _run(control, control.check_mode_change)
        if body.mode == control.mode:
            return await run(control.status)
        factory = live_driver if body.mode == "live" else VirtualDriver
        driver = factory(basin, config)
        tables = live_calibration if body.mode == "live" else shadow_calibration
        driver.calibrate(await asyncio.to_thread(tables, app.state.storage.database, basin))
        # Connecting can take seconds, so it runs outside both loops.
        await asyncio.to_thread(driver.connect)
        try:
            return await run(lambda: control.set_driver(body.mode, driver))
        except BaseException:
            await asyncio.to_thread(driver.close)
            raise

    @app.post("/api/v1/awa")
    async def set_awa(body: AwaModel) -> dict[str, Any]:
        return await run(lambda: supervisor().set_awa(body.enabled))

    @app.post("/api/v1/motion/arm")
    async def arm() -> dict[str, Any]:
        return await run(supervisor().arm)

    @app.post("/api/v1/motion/disarm")
    async def disarm() -> dict[str, Any]:
        return await run(supervisor().disarm)

    @app.post("/api/v1/motion/start")
    async def start(body: RampModel | None = None) -> dict[str, Any]:
        ramp = body.ramp_s if body else None
        return await run(lambda: supervisor().start_motion(ramp))

    @app.post("/api/v1/motion/soft-stop")
    async def soft_stop(body: RampModel | None = None) -> dict[str, Any]:
        ramp = body.ramp_s if body else None
        return await run(lambda: supervisor().soft_stop(ramp))

    @app.post("/api/v1/motion/quick-stop")
    async def quick_stop() -> dict[str, Any]:
        """Not an emergency stop: see ARCHITECTURE.md section 7."""
        return await run(supervisor().quick_stop)

    @app.post("/api/v1/motion/reset")
    async def reset() -> dict[str, Any]:
        """Ends in IDLE with the drives off. Arm and start are separate commands."""
        return await run(supervisor().reset)

    @app.post("/api/v1/heartbeat")
    async def heartbeat() -> dict[str, Any]:
        """In live mode, waves ramp down if this stops arriving."""
        supervisor().heartbeat()
        return ok({})

    @app.post("/api/v1/faults/inject")
    async def inject(body: InjectModel) -> dict[str, Any]:
        return await run(lambda: supervisor().inject_fault(body.paddle_id, body.kind))

    @app.post("/api/v1/faults/clear")
    async def clear(body: ClearModel | None = None) -> dict[str, Any]:
        paddle_id = body.paddle_id if body else None
        return await run(lambda: supervisor().clear_faults(paddle_id))

    @app.websocket("/ws/v1")
    async def telemetry(socket: WebSocket) -> None:
        offered = socket.scope.get("subprotocols", [])
        await socket.accept(subprotocol=SUBPROTOCOL if SUBPROTOCOL in offered else None)
        client = hub.add()
        try:
            # Registered first, so no event can fall between the snapshot and the stream.
            hello = await _run(supervisor(), supervisor().hello)
            storage: Storage = app.state.storage
            data = {
                "server_version": VERSION,
                **hello,
                "recording": storage.library.recording,
                "replay": storage.player.details(),
            }
            client.put_message(message("hello", data), first=True)
            await storage.player.resend()
            await _serve(socket, client, supervisor())
        finally:
            hub.remove(client)

    app.include_router(router(lambda: app.state.storage))
    app.include_router(
        setup_router(
            Path(config_path),
            lambda: app.state.storage,
            lambda changed: app.state.sea_states.set_basin(changed),
        )
    )
    if frontend.is_dir():
        app.mount("/", StaticFiles(directory=frontend, html=True), name="frontend")
    return app


def _post(loop: asyncio.AbstractEventLoop, call: Callable[..., None], *args: Any) -> None:
    try:
        loop.call_soon_threadsafe(call, *args)
    except RuntimeError:
        log.debug("the event loop has closed")


async def _serve(socket: WebSocket, client: Client, supervisor: Supervisor) -> None:
    """Send the stream and answer messages until either side ends."""
    async with anyio.create_task_group() as tasks:

        async def send() -> None:
            try:
                while (item := await client.get()) is not None:
                    if isinstance(item, bytes):
                        await socket.send_bytes(item)
                    else:
                        await socket.send_text(item)
                await socket.close(code=1013)
            except (WebSocketDisconnect, RuntimeError):
                log.debug("a telemetry client left while being sent to")
            tasks.cancel_scope.cancel()

        tasks.start_soon(send)
        while (event := await socket.receive())["type"] != "websocket.disconnect":
            client.put_message(_answer(event.get("text"), supervisor))
        tasks.cancel_scope.cancel()


def _answer(text: str | None, supervisor: Supervisor) -> str:
    """Only ``heartbeat`` works here so far; other commands use HTTP."""
    message_id = None
    try:
        data = json.loads(text or "")
        if isinstance(data.get("id"), str):
            message_id = data["id"]
        if data.get("v") == 1 and data.get("type") == "heartbeat":
            supervisor.heartbeat()
            return message("reply", {"ok": True, "result": {}}, message_id)
    except (ValueError, AttributeError):
        pass
    error = {
        "code": "INVALID_MESSAGE",
        "message": "only heartbeat is accepted here; send commands to /api/v1",
        "details": {},
    }
    return message("reply", {"ok": False, "error": error}, message_id)


def _add_error_handlers(app: FastAPI) -> None:
    def handle(kind: type[Exception], make: Callable[[Any], JSONResponse]) -> None:
        async def handler(request: Request, error: Any) -> JSONResponse:
            return make(error)

        app.add_exception_handler(kind, handler)

    handle(CommandError, lambda e: _error(e.code, str(e), e.details))
    handle(NotCommissionedError, lambda e: _error("NOT_COMMISSIONED", str(e)))
    handle(StorageError, lambda e: _error(e.code, str(e)))
    handle(DriverError, lambda e: _error("HARDWARE_UNAVAILABLE", str(e)))
    handle(ValueError, lambda e: _error("INVALID_MESSAGE", str(e)))
    handle(
        RequestValidationError,
        lambda e: _error(
            "INVALID_MESSAGE",
            "the request body is not valid",
            {
                "errors": [
                    {"field": ".".join(map(str, i["loc"][1:])), "message": i["msg"]}
                    for i in e.errors()
                ]
            },
        ),
    )


if __name__ == "__main__":
    import uvicorn

    logging.basicConfig(level=logging.INFO)
    # Everything stays on this PC, so compressing it would only cost time.
    uvicorn.run(create_app(), host=HOST, port=PORT, ws_per_message_deflate=False)
