"""MetroPod FastAPI application and WebSocket hub."""

from __future__ import annotations

import asyncio
import os
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import db

BASE_DIR = os.path.dirname(__file__)
STATIC_DIR = os.path.join(BASE_DIR, "static")


class ConnectionManager:
    """Manages active WebSocket connections for ride rooms and driver feeds."""

    def __init__(self) -> None:
        self.ride_rooms: dict[int, set[WebSocket]] = defaultdict(set)
        self.drivers: set[WebSocket] = set()

    async def connect_ride(self, ride_id: int, websocket: WebSocket) -> None:
        await websocket.accept()
        self.ride_rooms[ride_id].add(websocket)

    def disconnect_ride(self, ride_id: int, websocket: WebSocket) -> None:
        room = self.ride_rooms.get(ride_id)
        if room:
            room.discard(websocket)
            if not room:
                self.ride_rooms.pop(ride_id, None)

    async def connect_driver(self, websocket: WebSocket) -> None:
        await websocket.accept()
        self.drivers.add(websocket)

    def disconnect_driver(self, websocket: WebSocket) -> None:
        self.drivers.discard(websocket)

    async def broadcast_ride(self, ride_id: int, message: dict[str, Any]) -> None:
        room = list(self.ride_rooms.get(ride_id, ()))
        stale: list[WebSocket] = []
        for ws in room:
            try:
                await ws.send_json(message)
            except Exception:
                stale.append(ws)
        for ws in stale:
            self.disconnect_ride(ride_id, ws)

    async def broadcast_drivers(self, message: dict[str, Any]) -> None:
        clients = list(self.drivers)
        stale: list[WebSocket] = []
        for ws in clients:
            try:
                await ws.send_json(message)
            except Exception:
                stale.append(ws)
        for ws in stale:
            self.disconnect_driver(ws)


manager = ConnectionManager()


async def _pod_ttl_sweeper() -> None:
    interval = float(os.environ.get("METROPOD_TTL_SWEEP_SECONDS", "5"))
    while True:
        await asyncio.sleep(interval)
        try:
            expired = db.expire_stale_pods()
            for payload in expired:
                await manager.broadcast_ride(
                    payload["ride_id"],
                    {"event": "POD_EXPIRED", "data": payload},
                )
        except Exception:
            pass


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    sweeper = asyncio.create_task(_pod_ttl_sweeper())
    try:
        yield
    finally:
        sweeper.cancel()
        try:
            await sweeper
        except asyncio.CancelledError:
            pass


app = FastAPI(title="MetroPod", version="1.0.0", lifespan=lifespan)

_rate_buckets: dict[str, deque[float]] = defaultdict(deque)


def _check_rate_limit(key: str, max_requests: int = 40, window_seconds: int = 60) -> None:
    now = time.monotonic()
    bucket = _rate_buckets[key]
    cutoff = now - window_seconds
    while bucket and bucket[0] < cutoff:
        bucket.popleft()
    if len(bucket) >= max_requests:
        raise HTTPException(status_code=429, detail="Too many requests, please slow down")
    bucket.append(now)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    return response


if os.path.isdir(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


# --- Request Schemas ---


class JoinPodRequest(BaseModel):
    route_id: int
    passenger_name: str = Field(..., min_length=1, max_length=80)
    passenger_phone: str | None = Field(default=None, max_length=20)
    session_token: str | None = Field(default=None, max_length=128)


class DriverRegisterRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    phone: str = Field(..., min_length=5, max_length=20)
    auto_number: str = Field(..., min_length=3, max_length=24)
    zone: str = Field(default="Sector 52 Metro", max_length=80)


class DriverAcceptRequest(BaseModel):
    ride_id: int
    driver_id: int | None = None
    driver_name: str | None = None
    driver_phone: str | None = None
    auto_number: str | None = None
    zone: str = "Sector 52 Metro"
    custom_fare_per_seat: int | None = Field(default=None, gt=0)


class CustomFareResponseRequest(BaseModel):
    ride_id: int
    approve: bool


class LeavePodRequest(BaseModel):
    ride_id: int
    passenger_name: str = Field(..., min_length=1, max_length=80)
    session_token: str | None = Field(default=None, max_length=128)


class DispatchEarlyRequest(BaseModel):
    ride_id: int


class DriverStatusRequest(BaseModel):
    driver_id: int
    is_online: bool


class DriverCompleteRequest(BaseModel):
    ride_id: int
    driver_id: int


class DriverStartRequest(BaseModel):
    ride_id: int
    driver_id: int


class PodChatRequest(BaseModel):
    sender_role: str = Field(..., pattern="^(passenger|driver)$")
    sender_name: str = Field(..., min_length=1, max_length=80)
    message: str = Field(..., min_length=1, max_length=240)


# --- Page Routes ---


@app.get("/", include_in_schema=False)
async def root_page() -> FileResponse:
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


@app.get("/passenger", include_in_schema=False)
async def passenger_page() -> FileResponse:
    return FileResponse(os.path.join(STATIC_DIR, "passenger.html"))


@app.get("/driver", include_in_schema=False)
async def driver_page() -> FileResponse:
    return FileResponse(os.path.join(STATIC_DIR, "driver.html"))


# --- REST API ---


@app.get("/api/routes")
async def get_routes() -> list[dict[str, Any]]:
    return db.list_routes()


@app.get("/api/stats")
async def get_stats() -> dict[str, int]:
    return db.get_station_stats()


@app.get("/api/rides/dispatched")
async def get_dispatched_rides() -> list[dict[str, Any]]:
    return db.list_dispatched_rides()


@app.get("/api/rides/{ride_id}")
async def get_ride(ride_id: int) -> dict[str, Any]:
    try:
        return db.get_ride_state(ride_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/passenger/join")
async def passenger_join(body: JoinPodRequest, request: Request) -> dict[str, Any]:
    client_ip = request.client.host if request.client else "local"
    _check_rate_limit(f"join:{body.session_token or client_ip}", max_requests=30, window_seconds=60)
    try:
        ride_payload, just_dispatched = db.join_pod(
            route_id=body.route_id,
            passenger_name=body.passenger_name,
            passenger_phone=body.passenger_phone,
            session_token=body.session_token,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except db.ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    ride_id = ride_payload["ride_id"]
    await manager.broadcast_ride(
        ride_id,
        {
            "event": "RIDE_UPDATE",
            "data": ride_payload,
        },
    )

    if just_dispatched:
        driver_card = {
            "ride_id": ride_payload["ride_id"],
            "route_id": ride_payload["route_id"],
            "from_location": ride_payload["from_location"],
            "to_location": ride_payload["to_location"],
            "capacity": ride_payload["capacity"],
            "current_count": ride_payload["current_count"],
            "standard_fare_per_seat": ride_payload["standard_fare_per_seat"],
            "total_standard_fare": (
                ride_payload["standard_fare_per_seat"] * ride_payload["capacity"]
            ),
            "status": ride_payload["status"],
        }
        await manager.broadcast_drivers(
            {
                "event": "NEW_POD_READY",
                "data": driver_card,
            }
        )

    return ride_payload


@app.post("/api/driver/register")
async def driver_register(body: DriverRegisterRequest) -> dict[str, Any]:
    try:
        return db.upsert_driver(
            name=body.name,
            phone=body.phone,
            auto_number=body.auto_number,
            zone=body.zone,
            is_online=1,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/driver/accept")
async def driver_accept(body: DriverAcceptRequest) -> dict[str, Any]:
    try:
        ride_payload = db.accept_ride(
            ride_id=body.ride_id,
            driver_id=body.driver_id,
            driver_name=body.driver_name,
            driver_phone=body.driver_phone,
            auto_number=body.auto_number,
            zone=body.zone,
            custom_fare_per_seat=body.custom_fare_per_seat,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except db.ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    ride_id = ride_payload["ride_id"]
    await manager.broadcast_ride(
        ride_id,
        {
            "event": "DRIVER_ASSIGNED",
            "data": ride_payload,
        },
    )
    await manager.broadcast_drivers(
        {
            "event": "POD_CLAIMED",
            "data": {"ride_id": ride_id},
        }
    )
    return ride_payload


@app.post("/api/passenger/fare-response")
async def passenger_fare_response(body: CustomFareResponseRequest) -> dict[str, Any]:
    try:
        ride_payload = db.respond_to_custom_fare(body.ride_id, body.approve)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except db.ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    ride_id = ride_payload["ride_id"]
    if body.approve:
        await manager.broadcast_ride(
            ride_id,
            {
                "event": "FARE_APPROVED",
                "data": ride_payload,
            },
        )
    else:
        await manager.broadcast_ride(
            ride_id,
            {
                "event": "RIDE_UPDATE",
                "data": ride_payload,
            },
        )
        await manager.broadcast_drivers(
            {
                "event": "NEW_POD_READY",
                "data": {
                    "ride_id": ride_payload["ride_id"],
                    "route_id": ride_payload["route_id"],
                    "from_location": ride_payload["from_location"],
                    "to_location": ride_payload["to_location"],
                    "capacity": ride_payload["capacity"],
                    "current_count": ride_payload["current_count"],
                    "standard_fare_per_seat": ride_payload["standard_fare_per_seat"],
                    "total_standard_fare": (
                        ride_payload["standard_fare_per_seat"] * ride_payload["capacity"]
                    ),
                    "status": ride_payload["status"],
                },
            }
        )
    return ride_payload


@app.post("/api/passenger/leave")
async def passenger_leave(body: LeavePodRequest) -> dict[str, Any]:
    try:
        ride_payload = db.leave_pod(
            body.ride_id,
            body.passenger_name,
            session_token=body.session_token,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except db.ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    await manager.broadcast_ride(
        ride_payload["ride_id"],
        {"event": "RIDE_UPDATE", "data": ride_payload},
    )
    return ride_payload


@app.post("/api/passenger/dispatch-early")
async def passenger_dispatch_early(body: DispatchEarlyRequest) -> dict[str, Any]:
    try:
        ride_payload = db.dispatch_early(body.ride_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except db.ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    ride_id = ride_payload["ride_id"]
    await manager.broadcast_ride(
        ride_id,
        {"event": "RIDE_UPDATE", "data": ride_payload},
    )
    await manager.broadcast_drivers(
        {
            "event": "NEW_POD_READY",
            "data": {
                "ride_id": ride_payload["ride_id"],
                "route_id": ride_payload["route_id"],
                "from_location": ride_payload["from_location"],
                "to_location": ride_payload["to_location"],
                "capacity": ride_payload["capacity"],
                "current_count": ride_payload["current_count"],
                "standard_fare_per_seat": ride_payload["standard_fare_per_seat"],
                "total_standard_fare": (
                    ride_payload["standard_fare_per_seat"] * ride_payload["capacity"]
                ),
                "is_early_dispatch": ride_payload["is_early_dispatch"],
                "status": ride_payload["status"],
            },
        }
    )
    return ride_payload


@app.post("/api/driver/status")
async def driver_status(body: DriverStatusRequest) -> dict[str, Any]:
    try:
        return db.set_driver_online(body.driver_id, body.is_online)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/driver/{driver_id}/dashboard")
async def driver_dashboard(driver_id: int) -> dict[str, Any]:
    try:
        return db.get_driver_dashboard(driver_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/driver/start")
async def driver_start(body: DriverStartRequest) -> dict[str, Any]:
    try:
        ride_payload = db.start_ride(body.ride_id, body.driver_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except db.ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    await manager.broadcast_ride(
        ride_payload["ride_id"],
        {"event": "RIDE_STARTED", "data": ride_payload},
    )
    return ride_payload


@app.post("/api/driver/complete")
async def driver_complete(body: DriverCompleteRequest) -> dict[str, Any]:
    try:
        ride_payload = db.complete_ride(body.ride_id, body.driver_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except db.ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    await manager.broadcast_ride(
        ride_payload["ride_id"],
        {"event": "RIDE_COMPLETED", "data": ride_payload},
    )
    return ride_payload


@app.post("/api/rides/{ride_id}/chat")
async def post_ride_chat(ride_id: int, body: PodChatRequest, request: Request) -> dict[str, Any]:
    client_ip = request.client.host if request.client else "local"
    _check_rate_limit(f"chat:{ride_id}:{client_ip}", max_requests=30, window_seconds=60)
    try:
        msg = db.add_pod_message(
            ride_id=ride_id,
            sender_role=body.sender_role,
            sender_name=body.sender_name,
            message=body.message,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except db.ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    await manager.broadcast_ride(
        ride_id,
        {"event": "CHAT_MESSAGE", "data": msg},
    )
    return msg


# --- WebSocket Channels ---


@app.websocket("/ws/ride/{ride_id}")
async def ws_ride(websocket: WebSocket, ride_id: int) -> None:
    await manager.connect_ride(ride_id, websocket)
    try:
        try:
            initial_state = db.get_ride_state(ride_id)
            if initial_state["status"] == "ASSIGNED":
                event_name = "DRIVER_ASSIGNED"
            elif initial_state["status"] == "STARTED":
                event_name = "RIDE_STARTED"
            elif initial_state["status"] == "COMPLETED":
                event_name = "RIDE_COMPLETED"
            elif initial_state["status"] == "EXPIRED":
                event_name = "POD_EXPIRED"
            else:
                event_name = "RIDE_UPDATE"
            await websocket.send_json({"event": event_name, "data": initial_state})
        except LookupError:
            await websocket.send_json(
                {"event": "ERROR", "data": {"detail": f"Ride {ride_id} not found"}}
            )

        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect_ride(ride_id, websocket)


@app.websocket("/ws/driver")
async def ws_driver(websocket: WebSocket) -> None:
    await manager.connect_driver(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect_driver(websocket)
