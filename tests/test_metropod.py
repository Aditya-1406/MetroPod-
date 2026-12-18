"""End-to-end and concurrency tests for MetroPod."""

from __future__ import annotations

import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import db
from main import app


@pytest.fixture()
def client(tmp_path, monkeypatch):
    test_db = str(tmp_path / "test_metropod.db")
    monkeypatch.setenv("METROPOD_DB_PATH", test_db)
    with TestClient(app) as c:
        yield c


def test_routes_seeded(client: TestClient):
    res = client.get("/api/routes")
    assert res.status_code == 200
    routes = res.json()
    assert len(routes) >= 5
    assert routes[0]["from_location"] == "Sector 52 Metro"
    assert routes[0]["capacity"] == 5
    assert routes[0]["standard_seat_fare"] > 0


def test_pages_served(client: TestClient):
    assert client.get("/").status_code == 200
    assert client.get("/passenger").status_code == 200
    assert client.get("/driver").status_code == 200


def test_pod_lifecycle_websockets_and_pii_protection(client: TestClient):
    routes = client.get("/api/routes").json()
    route_id = routes[0]["id"]

    # First passenger joins -> creates WAITING pod 1/5
    r1 = client.post(
        "/api/passenger/join",
        json={"route_id": route_id, "passenger_name": "Alice", "passenger_phone": "9999900001"},
    )
    assert r1.status_code == 200
    p1 = r1.json()
    ride_id = p1["ride_id"]
    assert p1["status"] == "WAITING"
    assert p1["current_count"] == 1
    assert p1["passengers"] == ["Alice"]
    assert "9999900001" not in str(p1)

    with (
        client.websocket_connect(f"/ws/ride/{ride_id}") as p_ws,
        client.websocket_connect("/ws/driver") as d_ws,
    ):
        init_msg = p_ws.receive_json()
        assert init_msg["event"] == "RIDE_UPDATE"
        assert init_msg["data"]["current_count"] == 1

        # Passengers 2..4 join
        for idx, name in enumerate(["Bob", "Cara", "Dev"], start=2):
            res = client.post(
                "/api/passenger/join",
                json={
                    "route_id": route_id,
                    "passenger_name": name,
                    "passenger_phone": f"999990000{idx}",
                },
            )
            assert res.status_code == 200
            ws_msg = p_ws.receive_json()
            assert ws_msg["event"] == "RIDE_UPDATE"
            assert ws_msg["data"]["current_count"] == idx
            assert ws_msg["data"]["status"] == "WAITING"
            # FR-S2: No phone numbers leaked in broadcast
            assert "999990000" not in str(ws_msg)

        # 5th passenger joins -> DISPATCHED + NEW_POD_READY to driver
        r5 = client.post(
            "/api/passenger/join",
            json={"route_id": route_id, "passenger_name": "Esha", "passenger_phone": "9999900005"},
        )
        assert r5.status_code == 200
        assert r5.json()["status"] == "DISPATCHED"

        p_dispatch_msg = p_ws.receive_json()
        assert p_dispatch_msg["event"] == "RIDE_UPDATE"
        assert p_dispatch_msg["data"]["status"] == "DISPATCHED"
        assert p_dispatch_msg["data"]["current_count"] == 5

        d_alert = d_ws.receive_json()
        assert d_alert["event"] == "NEW_POD_READY"
        assert d_alert["data"]["ride_id"] == ride_id
        assert d_alert["data"]["total_standard_fare"] == routes[0]["standard_seat_fare"] * 5

        # 6th passenger creates a fresh pod instead of overflowing pod #1
        r6 = client.post(
            "/api/passenger/join",
            json={"route_id": route_id, "passenger_name": "Farhan"},
        )
        assert r6.status_code == 200
        assert r6.json()["ride_id"] != ride_id
        assert r6.json()["current_count"] == 1

        # Driver 1 accepts -> 200 OK, DRIVER_ASSIGNED to passenger, POD_CLAIMED to drivers
        acc1 = client.post(
            "/api/driver/accept",
            json={
                "ride_id": ride_id,
                "driver_name": "Ramesh",
                "driver_phone": "9811111111",
                "auto_number": "UP16 AT 4821",
                "zone": "Sector 52 Metro",
            },
        )
        assert acc1.status_code == 200
        assigned_data = acc1.json()
        assert assigned_data["status"] == "ASSIGNED"
        assert assigned_data["driver"]["auto_number"] == "UP16 AT 4821"
        assert assigned_data["confirmed_fare_per_seat"] == routes[0]["standard_seat_fare"]

        p_assigned = p_ws.receive_json()
        assert p_assigned["event"] == "DRIVER_ASSIGNED"
        assert p_assigned["data"]["driver"]["auto_number"] == "UP16 AT 4821"

        d_claimed = d_ws.receive_json()
        assert d_claimed["event"] == "POD_CLAIMED"
        assert d_claimed["data"]["ride_id"] == ride_id

        # Driver 2 attempts to accept same pod -> 409 Conflict
        acc2 = client.post(
            "/api/driver/accept",
            json={
                "ride_id": ride_id,
                "driver_name": "Suresh",
                "driver_phone": "9822222222",
                "auto_number": "UP16 AT 9999",
            },
        )
        assert acc2.status_code == 409
        assert acc2.json()["detail"] == "Ride already accepted by another driver"


def test_custom_fare_quote_and_decline_requeues(client: TestClient):
    routes = client.get("/api/routes").json()
    route_id = routes[0]["id"]

    ride_id = None
    for i in range(5):
        res = client.post(
            "/api/passenger/join",
            json={"route_id": route_id, "passenger_name": f"P{i+1}"},
        )
        ride_id = res.json()["ride_id"]

    # Driver quotes ₹45 instead of standard ₹30
    acc = client.post(
        "/api/driver/accept",
        json={
            "ride_id": ride_id,
            "driver_name": "Vikram",
            "driver_phone": "9833333333",
            "auto_number": "UP16 BT 1234",
            "custom_fare_per_seat": 45,
        },
    )
    assert acc.status_code == 200
    assert acc.json()["confirmed_fare_per_seat"] == 45

    # Passenger declines -> ride goes back to DISPATCHED
    dec = client.post(
        "/api/passenger/fare-response",
        json={"ride_id": ride_id, "approve": False},
    )
    assert dec.status_code == 200
    assert dec.json()["status"] == "DISPATCHED"
    assert dec.json()["driver"] is None

    dispatched = client.get("/api/rides/dispatched").json()
    assert any(r["ride_id"] == ride_id for r in dispatched)


def test_concurrent_driver_accept_atomic(tmp_path, monkeypatch):
    test_db = str(tmp_path / "concurrent.db")
    monkeypatch.setenv("METROPOD_DB_PATH", test_db)
    db.init_db()
    routes = db.list_routes()
    route_id = routes[0]["id"]

    ride_id = None
    for i in range(5):
        payload, _ = db.join_pod(route_id, f"User{i}")
        ride_id = payload["ride_id"]

    def try_accept(idx: int) -> str:
        try:
            db.accept_ride(
                ride_id=ride_id,
                driver_name=f"Driver{idx}",
                driver_phone=f"980000000{idx}",
                auto_number=f"UP16 AT 100{idx}",
            )
            return "WON"
        except db.ConflictError:
            return "CONFLICT"

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(try_accept, range(8)))

    assert results.count("WON") == 1
    assert results.count("CONFLICT") == 7


def test_leave_pod_complete_ride_dashboard_and_stats(client: TestClient):
    routes = client.get("/api/routes").json()
    route_id = routes[0]["id"]
    fare = routes[0]["standard_seat_fare"]

    # Join 2 passengers, then 1 leaves -> waiting_count goes 0 -> 2 -> 1
    p1 = client.post("/api/passenger/join", json={"route_id": route_id, "passenger_name": "Neha"}).json()
    ride_id = p1["ride_id"]
    client.post("/api/passenger/join", json={"route_id": route_id, "passenger_name": "Karan"})

    routes_mid = client.get("/api/routes").json()
    assert routes_mid[0]["waiting_count"] == 2

    leave_res = client.post("/api/passenger/leave", json={"ride_id": ride_id, "passenger_name": "Karan"})
    assert leave_res.status_code == 200
    assert leave_res.json()["current_count"] == 1
    assert leave_res.json()["passengers"] == ["Neha"]

    # Fill remaining 4 seats to dispatch
    for name in ["P2", "P3", "P4", "P5"]:
        client.post("/api/passenger/join", json={"route_id": route_id, "passenger_name": name})

    # Leaving after dispatch is rejected with 409
    late_leave = client.post("/api/passenger/leave", json={"ride_id": ride_id, "passenger_name": "Neha"})
    assert late_leave.status_code == 409

    # Register driver, accept, and complete ride while passenger WS listens
    drv = client.post(
        "/api/driver/register",
        json={
            "name": "Mahesh",
            "phone": "9810010010",
            "auto_number": "UP16 AT 7777",
            "zone": "Sector 52 Metro",
        },
    ).json()

    with client.websocket_connect(f"/ws/ride/{ride_id}") as p_ws:
        p_ws.receive_json()  # initial RIDE_UPDATE (DISPATCHED)

        acc = client.post("/api/driver/accept", json={"ride_id": ride_id, "driver_id": drv["id"]})
        assert acc.status_code == 200
        assert p_ws.receive_json()["event"] == "DRIVER_ASSIGNED"

        comp = client.post("/api/driver/complete", json={"ride_id": ride_id, "driver_id": drv["id"]})
        assert comp.status_code == 200
        assert comp.json()["status"] == "COMPLETED"
        assert p_ws.receive_json()["event"] == "RIDE_COMPLETED"

    dash = client.get(f"/api/driver/{drv['id']}/dashboard").json()
    assert dash["completed_trips"] == 1
    assert dash["total_earnings"] == fare * 5
    assert dash["active_ride"] is None

    # Toggle driver offline and verify stats
    client.post("/api/driver/status", json={"driver_id": drv["id"], "is_online": False})
    stats = client.get("/api/stats").json()
    assert stats["completed_rides"] == 1
    assert stats["online_drivers"] == 0


def test_session_token_prevents_duplicate_seat_grabs(client: TestClient):
    routes = client.get("/api/routes").json()
    route_id = routes[0]["id"]
    token = "sess-user-123"

    r1 = client.post(
        "/api/passenger/join",
        json={"route_id": route_id, "passenger_name": "Riya", "session_token": token},
    )
    assert r1.status_code == 200
    ride_id = r1.json()["ride_id"]
    assert token not in str(r1.json())

    # Duplicate join with same session_token -> 409 Conflict
    dup = client.post(
        "/api/passenger/join",
        json={"route_id": route_id, "passenger_name": "Riya", "session_token": token},
    )
    assert dup.status_code == 409

    # Leaving frees the session token to join again
    leave = client.post(
        "/api/passenger/leave",
        json={"ride_id": ride_id, "passenger_name": "Riya", "session_token": token},
    )
    assert leave.status_code == 200
    r2 = client.post(
        "/api/passenger/join",
        json={"route_id": route_id, "passenger_name": "Riya", "session_token": token},
    )
    assert r2.status_code == 200


def test_dispatch_early_split_fare_and_driver_alert(client: TestClient):
    routes = client.get("/api/routes").json()
    route = routes[0]  # Sector 52 Metro -> Surajpur, ₹30/seat, 5 seats (total ₹150)

    # 2/5 cannot dispatch early
    r1 = client.post("/api/passenger/join", json={"route_id": route["id"], "passenger_name": "A"})
    ride_id = r1.json()["ride_id"]
    client.post("/api/passenger/join", json={"route_id": route["id"], "passenger_name": "B"})
    too_early = client.post("/api/passenger/dispatch-early", json={"ride_id": ride_id})
    assert too_early.status_code == 409

    # 3rd passenger joins -> early_dispatch_fare = ceil(150 / 3) = 50
    r3 = client.post("/api/passenger/join", json={"route_id": route["id"], "passenger_name": "C"})
    assert r3.json()["early_dispatch_fare"] == 50

    with client.websocket_connect("/ws/driver") as d_ws:
        early = client.post("/api/passenger/dispatch-early", json={"ride_id": ride_id})
        assert early.status_code == 200
        data = early.json()
        assert data["status"] == "DISPATCHED"
        assert data["is_early_dispatch"] is True
        assert data["capacity"] == 3
        assert data["standard_fare_per_seat"] == 50

        d_alert = d_ws.receive_json()
        assert d_alert["event"] == "NEW_POD_READY"
        assert d_alert["data"]["ride_id"] == ride_id
        assert d_alert["data"]["is_early_dispatch"] is True
        assert d_alert["data"]["total_standard_fare"] == 150


def test_pod_ttl_auto_expiry(tmp_path, monkeypatch):
    test_db = str(tmp_path / "ttl_metropod.db")
    monkeypatch.setenv("METROPOD_DB_PATH", test_db)
    monkeypatch.setenv("METROPOD_POD_TTL_SECONDS", "1")
    monkeypatch.setenv("METROPOD_TTL_SWEEP_SECONDS", "0.2")

    with TestClient(app) as c:
        routes = c.get("/api/routes").json()
        route_id = routes[0]["id"]

        r1 = c.post("/api/passenger/join", json={"route_id": route_id, "passenger_name": "Solo"})
        ride_id = r1.json()["ride_id"]
        assert r1.json()["expires_at"] is not None

        with c.websocket_connect(f"/ws/ride/{ride_id}") as p_ws:
            init_msg = p_ws.receive_json()
            assert init_msg["event"] == "RIDE_UPDATE"

            time.sleep(1.4)
            expired_msg = p_ws.receive_json()
            assert expired_msg["event"] == "POD_EXPIRED"
            assert expired_msg["data"]["status"] == "EXPIRED"

        # New join creates a fresh pod instead of reusing expired pod
        r2 = c.post("/api/passenger/join", json={"route_id": route_id, "passenger_name": "Next"})
        assert r2.status_code == 200
        assert r2.json()["ride_id"] != ride_id
        assert r2.json()["status"] == "WAITING"


def test_leave_penalty_start_ride_pin_and_chat(client: TestClient):
    routes = client.get("/api/routes").json()
    route_id = routes[0]["id"]
    token_leaver = "sess-leaver-1"

    # Solo passenger leaving incurs 0 penalty
    solo = client.post(
        "/api/passenger/join",
        json={"route_id": route_id, "passenger_name": "Solo", "session_token": token_leaver},
    ).json()
    solo_leave = client.post(
        "/api/passenger/leave",
        json={"ride_id": solo["ride_id"], "passenger_name": "Solo", "session_token": token_leaver},
    ).json()
    assert solo_leave["penalty_applied"] == 0

    # Join a pod with another passenger already waiting, then leave -> ₹10 penalty
    client.post("/api/passenger/join", json={"route_id": route_id, "passenger_name": "First"})
    p2 = client.post(
        "/api/passenger/join",
        json={"route_id": route_id, "passenger_name": "Leaver", "session_token": token_leaver},
    ).json()
    pen_leave = client.post(
        "/api/passenger/leave",
        json={"ride_id": p2["ride_id"], "passenger_name": "Leaver", "session_token": token_leaver},
    ).json()
    assert pen_leave["penalty_applied"] == 10
    assert pen_leave["total_pending_penalty"] == 10

    # Re-joining shows penalty_due == 10
    rejoin = client.post(
        "/api/passenger/join",
        json={"route_id": route_id, "passenger_name": "Leaver", "session_token": token_leaver},
    ).json()
    assert rejoin["penalty_due"] == 10
    ride_id = rejoin["ride_id"]

    for name in ["P3", "P4", "P5"]:
        client.post("/api/passenger/join", json={"route_id": route_id, "passenger_name": name})

    drv = client.post(
        "/api/driver/register",
        json={"name": "Raju", "phone": "9812345678", "auto_number": "UP16 AT 5555"},
    ).json()

    with client.websocket_connect(f"/ws/ride/{ride_id}") as p_ws:
        p_ws.receive_json()  # initial DISPATCHED

        acc = client.post("/api/driver/accept", json={"ride_id": ride_id, "driver_id": drv["id"]})
        assert acc.status_code == 200
        pin = acc.json()["boarding_pin"]
        assert pin is not None and len(pin) == 4 and pin.isdigit()
        assert p_ws.receive_json()["event"] == "DRIVER_ASSIGNED"

        # Driver asks where missing passenger is; passenger replies
        c1 = client.post(
            f"/api/rides/{ride_id}/chat",
            json={"sender_role": "driver", "sender_name": "Raju", "message": "Parked at Gate 1"},
        )
        assert c1.status_code == 200
        ws_chat1 = p_ws.receive_json()
        assert ws_chat1["event"] == "CHAT_MESSAGE"
        assert ws_chat1["data"]["message"] == "Parked at Gate 1"

        # Start trip -> STARTED, then Complete -> COMPLETED
        st = client.post("/api/driver/start", json={"ride_id": ride_id, "driver_id": drv["id"]})
        assert st.status_code == 200
        assert st.json()["status"] == "STARTED"
        assert p_ws.receive_json()["event"] == "RIDE_STARTED"

        comp = client.post("/api/driver/complete", json={"ride_id": ride_id, "driver_id": drv["id"]})
        assert comp.status_code == 200
        assert comp.json()["status"] == "COMPLETED"
        assert p_ws.receive_json()["event"] == "RIDE_COMPLETED"


def test_security_headers_present(client: TestClient):
    res = client.get("/api/routes")
    assert res.headers.get("x-content-type-options") == "nosniff"
    assert res.headers.get("x-frame-options") == "DENY"
