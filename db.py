"""SQLite data access layer for MetroPod.

All database operations are isolated here so SQLite (metropod.db) can be
swapped for PostgreSQL/Supabase in production without changing API or frontend logic.
"""

from __future__ import annotations

import math
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from typing import Any, Iterator

DEFAULT_DB_PATH = os.path.join(os.path.dirname(__file__), "metropod.db")
DEFAULT_POD_TTL_SECONDS = 300

SEED_ROUTES = [
    ("Sector 52 Metro", "Surajpur", 30, 5),
    ("Sector 52 Metro", "Pari Chowk", 40, 5),
    ("Sector 52 Metro", "Noida City Centre", 25, 5),
    ("Sector 52 Metro", "Botanical Garden", 35, 5),
    ("Sector 52 Metro", "Gaur City Mall", 20, 5),
]


class ConflictError(Exception):
    """Raised when an atomic state transition fails due to a concurrent claim."""


def get_db_path() -> str:
    return os.environ.get("METROPOD_DB_PATH", DEFAULT_DB_PATH)


def get_pod_ttl_seconds() -> int:
    return int(os.environ.get("METROPOD_POD_TTL_SECONDS", str(DEFAULT_POD_TTL_SECONDS)))


@contextmanager
def get_connection(immediate: bool = False) -> Iterator[sqlite3.Connection]:
    """Yield a configured SQLite connection.

    When immediate=True, acquires a reserved write lock at transaction start
    via BEGIN IMMEDIATE to serialize concurrent pod joins and driver accepts.
    """
    conn = sqlite3.connect(
        get_db_path(),
        timeout=10.0,
        isolation_level=None,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    try:
        if immediate:
            conn.execute("BEGIN IMMEDIATE;")
        yield conn
        if immediate and conn.in_transaction:
            conn.execute("COMMIT;")
    except Exception:
        if immediate and conn.in_transaction:
            try:
                conn.execute("ROLLBACK;")
            except sqlite3.Error:
                pass
        raise
    finally:
        conn.close()


def init_db() -> None:
    """Create tables if missing and seed initial metro routes."""
    with get_connection(immediate=False) as conn:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS routes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                from_location TEXT NOT NULL,
                to_location TEXT NOT NULL,
                standard_seat_fare INTEGER NOT NULL,
                capacity INTEGER NOT NULL DEFAULT 5
            );

            CREATE TABLE IF NOT EXISTS drivers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                phone TEXT NOT NULL,
                auto_number TEXT NOT NULL,
                zone TEXT NOT NULL DEFAULT 'Sector 52 Metro',
                is_online INTEGER NOT NULL DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS rides (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                route_id INTEGER NOT NULL REFERENCES routes(id),
                capacity INTEGER NOT NULL DEFAULT 5,
                current_count INTEGER NOT NULL DEFAULT 0,
                standard_fare_per_seat INTEGER NOT NULL,
                driver_quoted_fare_per_seat INTEGER,
                status TEXT NOT NULL DEFAULT 'WAITING'
                    CHECK (status IN ('WAITING', 'DISPATCHED', 'ASSIGNED', 'STARTED', 'COMPLETED', 'EXPIRED')),
                driver_id INTEGER REFERENCES drivers(id),
                expires_at INTEGER,
                is_early_dispatch INTEGER NOT NULL DEFAULT 0,
                boarding_pin TEXT
            );

            CREATE TABLE IF NOT EXISTS ride_passengers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ride_id INTEGER NOT NULL REFERENCES rides(id),
                passenger_name TEXT NOT NULL,
                passenger_phone TEXT,
                session_token TEXT
            );

            CREATE TABLE IF NOT EXISTS passenger_penalties (
                session_token TEXT PRIMARY KEY,
                pending_penalty INTEGER NOT NULL DEFAULT 0,
                leave_count INTEGER NOT NULL DEFAULT 0,
                last_left_at INTEGER
            );

            CREATE TABLE IF NOT EXISTS pod_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ride_id INTEGER NOT NULL REFERENCES rides(id),
                sender_role TEXT NOT NULL CHECK (sender_role IN ('passenger', 'driver')),
                sender_name TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
            """
        )

        # Safe migrations for pre-existing local databases
        ride_cols = {r["name"] for r in conn.execute("PRAGMA table_info(rides);").fetchall()}
        if "expires_at" not in ride_cols:
            conn.execute("ALTER TABLE rides ADD COLUMN expires_at INTEGER;")
        if "is_early_dispatch" not in ride_cols:
            conn.execute("ALTER TABLE rides ADD COLUMN is_early_dispatch INTEGER NOT NULL DEFAULT 0;")
        if "boarding_pin" not in ride_cols:
            conn.execute("ALTER TABLE rides ADD COLUMN boarding_pin TEXT;")

        rides_sql_row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'rides';"
        ).fetchone()
        rides_sql = rides_sql_row["sql"] if rides_sql_row else ""
        if "'STARTED'" not in rides_sql or "'EXPIRED'" not in rides_sql:
            conn.execute("PRAGMA foreign_keys = OFF;")
            conn.execute("BEGIN IMMEDIATE;")
            conn.executescript(
                """
                CREATE TABLE rides_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    route_id INTEGER NOT NULL REFERENCES routes(id),
                    capacity INTEGER NOT NULL DEFAULT 5,
                    current_count INTEGER NOT NULL DEFAULT 0,
                    standard_fare_per_seat INTEGER NOT NULL,
                    driver_quoted_fare_per_seat INTEGER,
                    status TEXT NOT NULL DEFAULT 'WAITING'
                        CHECK (status IN ('WAITING', 'DISPATCHED', 'ASSIGNED', 'STARTED', 'COMPLETED', 'EXPIRED')),
                    driver_id INTEGER REFERENCES drivers(id),
                    expires_at INTEGER,
                    is_early_dispatch INTEGER NOT NULL DEFAULT 0,
                    boarding_pin TEXT
                );
                INSERT INTO rides_new (
                    id, route_id, capacity, current_count, standard_fare_per_seat,
                    driver_quoted_fare_per_seat, status, driver_id, expires_at,
                    is_early_dispatch, boarding_pin
                )
                SELECT
                    id, route_id, capacity, current_count, standard_fare_per_seat,
                    driver_quoted_fare_per_seat, status, driver_id, expires_at,
                    is_early_dispatch, boarding_pin
                FROM rides;
                DROP TABLE rides;
                ALTER TABLE rides_new RENAME TO rides;
                """
            )
            conn.execute("PRAGMA foreign_keys = ON;")

        pax_cols = {r["name"] for r in conn.execute("PRAGMA table_info(ride_passengers);").fetchall()}
        if "session_token" not in pax_cols:
            conn.execute("ALTER TABLE ride_passengers ADD COLUMN session_token TEXT;")

        existing = conn.execute("SELECT COUNT(*) AS cnt FROM routes;").fetchone()["cnt"]
        if existing == 0:
            conn.executemany(
                """
                INSERT INTO routes (from_location, to_location, standard_seat_fare, capacity)
                VALUES (?, ?, ?, ?);
                """,
                SEED_ROUTES,
            )


def list_routes() -> list[dict[str, Any]]:
    """Return all active routes along with current open WAITING pod occupancy."""
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT
                rt.id,
                rt.from_location,
                rt.to_location,
                rt.standard_seat_fare,
                rt.capacity,
                COALESCE(w.current_count, 0) AS waiting_count,
                w.id AS waiting_ride_id
            FROM routes rt
            LEFT JOIN rides w
                ON w.id = (
                    SELECT r2.id
                    FROM rides r2
                    WHERE r2.route_id = rt.id
                      AND r2.status = 'WAITING'
                      AND r2.current_count < r2.capacity
                    ORDER BY r2.id ASC
                    LIMIT 1
                )
            ORDER BY rt.id ASC;
            """
        ).fetchall()
        return [dict(r) for r in rows]


def _build_ride_payload(conn: sqlite3.Connection, ride_id: int) -> dict[str, Any]:
    """Build a PII-safe ride snapshot for passenger and REST responses."""
    row = conn.execute(
        """
        SELECT
            r.id AS ride_id,
            r.route_id,
            rt.from_location,
            rt.to_location,
            r.capacity,
            r.current_count,
            r.standard_fare_per_seat,
            r.driver_quoted_fare_per_seat,
            r.status,
            r.driver_id,
            r.expires_at,
            r.is_early_dispatch,
            r.boarding_pin,
            d.name AS driver_name,
            d.phone AS driver_phone,
            d.auto_number AS auto_number,
            d.zone AS driver_zone
        FROM rides r
        JOIN routes rt ON rt.id = r.route_id
        LEFT JOIN drivers d ON d.id = r.driver_id
        WHERE r.id = ?;
        """,
        (ride_id,),
    ).fetchone()
    if row is None:
        raise LookupError(f"Ride {ride_id} not found")

    # FR-S2: Only expose passenger_name, never passenger_phone or private IDs.
    passengers = conn.execute(
        """
        SELECT passenger_name
        FROM ride_passengers
        WHERE ride_id = ?
        ORDER BY id ASC;
        """,
        (ride_id,),
    ).fetchall()

    messages = conn.execute(
        """
        SELECT id, sender_role, sender_name, message, created_at
        FROM pod_messages
        WHERE ride_id = ?
        ORDER BY id ASC
        LIMIT 50;
        """,
        (ride_id,),
    ).fetchall()

    confirmed_fare = (
        row["driver_quoted_fare_per_seat"]
        if row["driver_quoted_fare_per_seat"] is not None
        else row["standard_fare_per_seat"]
    )
    early_dispatch_fare = (
        math.ceil((row["standard_fare_per_seat"] * row["capacity"]) / row["current_count"])
        if row["status"] == "WAITING" and 3 <= row["current_count"] < row["capacity"]
        else None
    )

    payload: dict[str, Any] = {
        "ride_id": row["ride_id"],
        "route_id": row["route_id"],
        "from_location": row["from_location"],
        "to_location": row["to_location"],
        "capacity": row["capacity"],
        "current_count": row["current_count"],
        "standard_fare_per_seat": row["standard_fare_per_seat"],
        "driver_quoted_fare_per_seat": row["driver_quoted_fare_per_seat"],
        "confirmed_fare_per_seat": confirmed_fare,
        "early_dispatch_fare": early_dispatch_fare,
        "is_early_dispatch": bool(row["is_early_dispatch"]),
        "boarding_pin": row["boarding_pin"],
        "expires_at": row["expires_at"],
        "status": row["status"],
        "passengers": [p["passenger_name"] for p in passengers],
        "messages": [dict(m) for m in messages],
        "driver": None,
    }
    if row["driver_id"] is not None:
        payload["driver"] = {
            "id": row["driver_id"],
            "name": row["driver_name"],
            "phone": row["driver_phone"],
            "auto_number": row["auto_number"],
            "zone": row["driver_zone"],
        }
    return payload


def get_ride_state(ride_id: int) -> dict[str, Any]:
    """Fetch current PII-safe state for a ride."""
    with get_connection() as conn:
        return _build_ride_payload(conn, ride_id)


def leave_pod(
    ride_id: int,
    passenger_name: str,
    session_token: str | None = None,
) -> dict[str, Any]:
    """Atomically remove a passenger from a WAITING pod before dispatch."""
    clean_name = passenger_name.strip()
    clean_token = session_token.strip() if session_token else None
    if not clean_name and not clean_token:
        raise ValueError("Passenger name or session token is required")

    with get_connection(immediate=True) as conn:
        ride = conn.execute(
            "SELECT id, status, current_count FROM rides WHERE id = ?;",
            (ride_id,),
        ).fetchone()
        if ride is None:
            raise LookupError(f"Ride {ride_id} not found")
        if ride["status"] != "WAITING":
            raise ConflictError("Cannot leave pod after it has been dispatched")

        passenger = None
        if clean_token:
            passenger = conn.execute(
                """
                SELECT id FROM ride_passengers
                WHERE ride_id = ? AND session_token = ?
                ORDER BY id DESC
                LIMIT 1;
                """,
                (ride_id, clean_token),
            ).fetchone()
        if passenger is None and clean_name:
            passenger = conn.execute(
                """
                SELECT id FROM ride_passengers
                WHERE ride_id = ? AND passenger_name = ?
                ORDER BY id DESC
                LIMIT 1;
                """,
                (ride_id, clean_name),
            ).fetchone()
        if passenger is None:
            raise LookupError("Passenger not found in this pod")

        conn.execute("DELETE FROM ride_passengers WHERE id = ?;", (passenger["id"],))
        new_count = max(0, ride["current_count"] - 1)
        conn.execute(
            "UPDATE rides SET current_count = ? WHERE id = ?;",
            (new_count, ride_id),
        )

        # Leaving when co-passengers are already waiting incurs a ₹10 cancellation fee
        penalty_applied = 10 if ride["current_count"] >= 2 and clean_token else 0
        total_pending_penalty = 0
        if clean_token:
            if penalty_applied > 0:
                conn.execute(
                    """
                    INSERT INTO passenger_penalties (session_token, pending_penalty, leave_count, last_left_at)
                    VALUES (?, ?, 1, ?)
                    ON CONFLICT(session_token) DO UPDATE SET
                        pending_penalty = pending_penalty + excluded.pending_penalty,
                        leave_count = leave_count + 1,
                        last_left_at = excluded.last_left_at;
                    """,
                    (clean_token, penalty_applied, int(time.time())),
                )
            pen_row = conn.execute(
                "SELECT pending_penalty FROM passenger_penalties WHERE session_token = ?;",
                (clean_token,),
            ).fetchone()
            total_pending_penalty = pen_row["pending_penalty"] if pen_row else 0

        payload = _build_ride_payload(conn, ride_id)
        payload["penalty_applied"] = penalty_applied
        payload["total_pending_penalty"] = total_pending_penalty
        return payload


def dispatch_early(ride_id: int) -> dict[str, Any]:
    """Atomically dispatch a 3/5 or 4/5 WAITING pod early with split fare per seat."""
    with get_connection(immediate=True) as conn:
        ride = conn.execute(
            """
            SELECT id, status, current_count, capacity, standard_fare_per_seat
            FROM rides
            WHERE id = ?;
            """,
            (ride_id,),
        ).fetchone()
        if ride is None:
            raise LookupError(f"Ride {ride_id} not found")
        if ride["status"] != "WAITING":
            raise ConflictError("Pod is no longer waiting")
        if ride["current_count"] < 3:
            raise ConflictError("At least 3 passengers are required to dispatch early")
        if ride["current_count"] >= ride["capacity"]:
            raise ConflictError("Pod is already full")

        total_standard = ride["standard_fare_per_seat"] * ride["capacity"]
        split_fare = math.ceil(total_standard / ride["current_count"])

        conn.execute(
            """
            UPDATE rides
            SET status = 'DISPATCHED',
                capacity = ?,
                standard_fare_per_seat = ?,
                is_early_dispatch = 1
            WHERE id = ? AND status = 'WAITING';
            """,
            (ride["current_count"], split_fare, ride_id),
        )
        return _build_ride_payload(conn, ride_id)


def expire_stale_pods() -> list[dict[str, Any]]:
    """Expire WAITING pods whose TTL has elapsed and return their updated payloads."""
    now = int(time.time())
    with get_connection(immediate=True) as conn:
        stale_rows = conn.execute(
            """
            SELECT id FROM rides
            WHERE status = 'WAITING'
              AND expires_at IS NOT NULL
              AND expires_at <= ?;
            """,
            (now,),
        ).fetchall()
        if not stale_rows:
            return []

        expired_ids = [r["id"] for r in stale_rows]
        placeholders = ",".join("?" for _ in expired_ids)
        conn.execute(
            f"UPDATE rides SET status = 'EXPIRED' WHERE id IN ({placeholders});",
            expired_ids,
        )
        return [_build_ride_payload(conn, rid) for rid in expired_ids]


def set_driver_online(driver_id: int, is_online: bool) -> dict[str, Any]:
    """Toggle a driver's online availability."""
    with get_connection(immediate=True) as conn:
        cur = conn.execute(
            "UPDATE drivers SET is_online = ? WHERE id = ?;",
            (1 if is_online else 0, driver_id),
        )
        if cur.rowcount == 0:
            raise LookupError(f"Driver {driver_id} not found")
        row = conn.execute(
            "SELECT id, name, phone, auto_number, zone, is_online FROM drivers WHERE id = ?;",
            (driver_id,),
        ).fetchone()
        return dict(row)


def get_driver_dashboard(driver_id: int) -> dict[str, Any]:
    """Return driver's completed trip stats and any currently assigned active ride."""
    with get_connection() as conn:
        drv = conn.execute(
            "SELECT id, name, phone, auto_number, zone, is_online FROM drivers WHERE id = ?;",
            (driver_id,),
        ).fetchone()
        if drv is None:
            raise LookupError(f"Driver {driver_id} not found")

        stats = conn.execute(
            """
            SELECT
                COUNT(*) AS completed_trips,
                COALESCE(SUM(COALESCE(driver_quoted_fare_per_seat, standard_fare_per_seat) * capacity), 0) AS total_earnings
            FROM rides
            WHERE driver_id = ? AND status = 'COMPLETED';
            """,
            (driver_id,),
        ).fetchone()

        active = conn.execute(
            """
            SELECT id FROM rides
            WHERE driver_id = ? AND status IN ('ASSIGNED', 'STARTED')
            ORDER BY id DESC
            LIMIT 1;
            """,
            (driver_id,),
        ).fetchone()

        return {
            "driver": dict(drv),
            "completed_trips": stats["completed_trips"],
            "total_earnings": stats["total_earnings"],
            "active_ride": _build_ride_payload(conn, active["id"]) if active else None,
        }


def _clear_ride_penalties(conn: sqlite3.Connection, ride_id: int) -> None:
    tokens = conn.execute(
        "SELECT session_token FROM ride_passengers WHERE ride_id = ? AND session_token IS NOT NULL;",
        (ride_id,),
    ).fetchall()
    for t in tokens:
        conn.execute(
            "UPDATE passenger_penalties SET pending_penalty = 0 WHERE session_token = ?;",
            (t["session_token"],),
        )


def start_ride(ride_id: int, driver_id: int) -> dict[str, Any]:
    """Atomically transition an ASSIGNED ride to STARTED once passengers board."""
    with get_connection(immediate=True) as conn:
        ride = conn.execute(
            "SELECT id, status, driver_id FROM rides WHERE id = ?;",
            (ride_id,),
        ).fetchone()
        if ride is None:
            raise LookupError(f"Ride {ride_id} not found")
        if ride["driver_id"] != driver_id:
            raise ConflictError("Only the assigned driver can start this ride")
        if ride["status"] != "ASSIGNED":
            raise ConflictError("Ride must be in ASSIGNED state to start")

        conn.execute(
            "UPDATE rides SET status = 'STARTED' WHERE id = ? AND status = 'ASSIGNED';",
            (ride_id,),
        )
        _clear_ride_penalties(conn, ride_id)
        return _build_ride_payload(conn, ride_id)


def complete_ride(ride_id: int, driver_id: int) -> dict[str, Any]:
    """Atomically mark an ASSIGNED or STARTED ride as COMPLETED."""
    with get_connection(immediate=True) as conn:
        ride = conn.execute(
            "SELECT id, status, driver_id FROM rides WHERE id = ?;",
            (ride_id,),
        ).fetchone()
        if ride is None:
            raise LookupError(f"Ride {ride_id} not found")
        if ride["driver_id"] != driver_id:
            raise ConflictError("Only the assigned driver can complete this ride")
        if ride["status"] not in ("ASSIGNED", "STARTED"):
            raise ConflictError("Ride is not currently active")

        conn.execute(
            "UPDATE rides SET status = 'COMPLETED' WHERE id = ? AND status IN ('ASSIGNED', 'STARTED');",
            (ride_id,),
        )
        _clear_ride_penalties(conn, ride_id)
        return _build_ride_payload(conn, ride_id)


def add_pod_message(
    ride_id: int,
    sender_role: str,
    sender_name: str,
    message: str,
) -> dict[str, Any]:
    """Persist a chat message for an active pod (no PII exposed)."""
    if sender_role not in ("passenger", "driver"):
        raise ValueError("Invalid sender role")
    clean_name = sender_name.strip()[:80]
    clean_msg = message.strip()[:240]
    if not clean_name or not clean_msg:
        raise ValueError("Sender name and message are required")

    now = int(time.time())
    with get_connection(immediate=True) as conn:
        ride = conn.execute("SELECT id, status FROM rides WHERE id = ?;", (ride_id,)).fetchone()
        if ride is None:
            raise LookupError(f"Ride {ride_id} not found")
        if ride["status"] in ("EXPIRED", "COMPLETED"):
            raise ConflictError("Chat is closed for finished or expired pods")

        cur = conn.execute(
            """
            INSERT INTO pod_messages (ride_id, sender_role, sender_name, message, created_at)
            VALUES (?, ?, ?, ?, ?);
            """,
            (ride_id, sender_role, clean_name, clean_msg, now),
        )
        return {
            "id": cur.lastrowid,
            "ride_id": ride_id,
            "sender_role": sender_role,
            "sender_name": clean_name,
            "message": clean_msg,
            "created_at": now,
        }


def get_station_stats() -> dict[str, int]:
    """Return live stand metrics for the landing page."""
    with get_connection() as conn:
        ride_counts = conn.execute(
            """
            SELECT
                SUM(CASE WHEN status = 'WAITING' THEN 1 ELSE 0 END) AS waiting_pods,
                SUM(CASE WHEN status = 'DISPATCHED' THEN 1 ELSE 0 END) AS dispatched_pods,
                SUM(CASE WHEN status = 'ASSIGNED' THEN 1 ELSE 0 END) AS assigned_pods,
                SUM(CASE WHEN status = 'COMPLETED' THEN 1 ELSE 0 END) AS completed_rides
            FROM rides;
            """
        ).fetchone()
        drivers_row = conn.execute(
            "SELECT COUNT(*) AS online_drivers FROM drivers WHERE is_online = 1;"
        ).fetchone()

        return {
            "waiting_pods": ride_counts["waiting_pods"] or 0,
            "dispatched_pods": ride_counts["dispatched_pods"] or 0,
            "assigned_pods": ride_counts["assigned_pods"] or 0,
            "completed_rides": ride_counts["completed_rides"] or 0,
            "online_drivers": drivers_row["online_drivers"] or 0,
        }


def join_pod(
    route_id: int,
    passenger_name: str,
    passenger_phone: str | None = None,
    session_token: str | None = None,
) -> tuple[dict[str, Any], bool]:
    """Atomically add a passenger to an open WAITING pod or create a new one.

    Prevents duplicate seat grabs for the same session_token in active pods.
    Returns (ride_payload, just_dispatched).
    """
    clean_name = passenger_name.strip()
    if not clean_name:
        raise ValueError("Passenger name is required")
    clean_phone = passenger_phone.strip() if passenger_phone else None
    clean_token = session_token.strip() if session_token else None
    now = int(time.time())

    with get_connection(immediate=True) as conn:
        # Lazily expire any stale WAITING pods before matching
        conn.execute(
            """
            UPDATE rides
            SET status = 'EXPIRED'
            WHERE status = 'WAITING'
              AND expires_at IS NOT NULL
              AND expires_at <= ?;
            """,
            (now,),
        )

        if clean_token:
            existing_seat = conn.execute(
                """
                SELECT rp.ride_id
                FROM ride_passengers rp
                JOIN rides r ON r.id = rp.ride_id
                WHERE rp.session_token = ?
                  AND r.status IN ('WAITING', 'DISPATCHED', 'ASSIGNED', 'STARTED')
                LIMIT 1;
                """,
                (clean_token,),
            ).fetchone()
            if existing_seat is not None:
                raise ConflictError(
                    f"You already have an active seat in Pod #{existing_seat['ride_id']}"
                )

        route = conn.execute(
            """
            SELECT id, standard_seat_fare, capacity
            FROM routes
            WHERE id = ?;
            """,
            (route_id,),
        ).fetchone()
        if route is None:
            raise LookupError(f"Route {route_id} not found")

        open_ride = conn.execute(
            """
            SELECT id, current_count, capacity
            FROM rides
            WHERE route_id = ?
              AND status = 'WAITING'
              AND current_count < capacity
            ORDER BY id ASC
            LIMIT 1;
            """,
            (route_id,),
        ).fetchone()

        if open_ride is None:
            expires_at = now + get_pod_ttl_seconds()
            cur = conn.execute(
                """
                INSERT INTO rides (
                    route_id, capacity, current_count, standard_fare_per_seat, status, expires_at
                )
                VALUES (?, ?, 0, ?, 'WAITING', ?);
                """,
                (route_id, route["capacity"], route["standard_seat_fare"], expires_at),
            )
            ride_id = cur.lastrowid
            current_count = 0
            capacity = route["capacity"]
        else:
            ride_id = open_ride["id"]
            current_count = open_ride["current_count"]
            capacity = open_ride["capacity"]

        conn.execute(
            """
            INSERT INTO ride_passengers (ride_id, passenger_name, passenger_phone, session_token)
            VALUES (?, ?, ?, ?);
            """,
            (ride_id, clean_name, clean_phone, clean_token),
        )

        new_count = current_count + 1
        just_dispatched = new_count >= capacity
        new_status = "DISPATCHED" if just_dispatched else "WAITING"

        conn.execute(
            """
            UPDATE rides
            SET current_count = ?, status = ?
            WHERE id = ?;
            """,
            (new_count, new_status, ride_id),
        )

        payload = _build_ride_payload(conn, ride_id)
        penalty_due = 0
        if clean_token:
            pen_row = conn.execute(
                "SELECT pending_penalty FROM passenger_penalties WHERE session_token = ?;",
                (clean_token,),
            ).fetchone()
            if pen_row is not None:
                penalty_due = pen_row["pending_penalty"]
        payload["penalty_due"] = penalty_due
        return payload, just_dispatched


def list_dispatched_rides() -> list[dict[str, Any]]:
    """Return all pods currently waiting for a driver (status = 'DISPATCHED')."""
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT
                r.id AS ride_id,
                r.route_id,
                rt.from_location,
                rt.to_location,
                r.capacity,
                r.current_count,
                r.standard_fare_per_seat,
                (r.standard_fare_per_seat * r.capacity) AS total_standard_fare,
                r.status
            FROM rides r
            JOIN routes rt ON rt.id = r.route_id
            WHERE r.status = 'DISPATCHED'
            ORDER BY r.id ASC;
            """
        ).fetchall()
        return [dict(r) for r in rows]


def upsert_driver(
    name: str,
    phone: str,
    auto_number: str,
    zone: str = "Sector 52 Metro",
    is_online: int = 1,
) -> dict[str, Any]:
    """Create or update a driver profile by phone + auto_number."""
    clean_name = name.strip()
    clean_phone = phone.strip()
    clean_auto = auto_number.strip().upper()
    clean_zone = zone.strip() or "Sector 52 Metro"
    if not clean_name or not clean_phone or not clean_auto:
        raise ValueError("Driver name, phone, and auto number are required")

    with get_connection(immediate=True) as conn:
        existing = conn.execute(
            """
            SELECT id FROM drivers
            WHERE phone = ? AND auto_number = ?
            LIMIT 1;
            """,
            (clean_phone, clean_auto),
        ).fetchone()

        if existing is not None:
            driver_id = existing["id"]
            conn.execute(
                """
                UPDATE drivers
                SET name = ?, zone = ?, is_online = ?
                WHERE id = ?;
                """,
                (clean_name, clean_zone, is_online, driver_id),
            )
        else:
            cur = conn.execute(
                """
                INSERT INTO drivers (name, phone, auto_number, zone, is_online)
                VALUES (?, ?, ?, ?, ?);
                """,
                (clean_name, clean_phone, clean_auto, clean_zone, is_online),
            )
            driver_id = cur.lastrowid

        row = conn.execute(
            "SELECT id, name, phone, auto_number, zone, is_online FROM drivers WHERE id = ?;",
            (driver_id,),
        ).fetchone()
        return dict(row)


def accept_ride(
    ride_id: int,
    driver_id: int | None = None,
    driver_name: str | None = None,
    driver_phone: str | None = None,
    auto_number: str | None = None,
    zone: str = "Sector 52 Metro",
    custom_fare_per_seat: int | None = None,
) -> dict[str, Any]:
    """Atomically assign a driver to a DISPATCHED pod.

    Raises ConflictError if the pod was already claimed by another driver.
    """
    if custom_fare_per_seat is not None and custom_fare_per_seat <= 0:
        raise ValueError("Custom fare per seat must be positive")

    with get_connection(immediate=True) as conn:
        resolved_driver_id = driver_id
        if resolved_driver_id is not None:
            drv = conn.execute(
                "SELECT id FROM drivers WHERE id = ?;",
                (resolved_driver_id,),
            ).fetchone()
            if drv is None:
                resolved_driver_id = None

        if resolved_driver_id is None:
            if not (driver_name and driver_phone and auto_number):
                raise ValueError("Driver profile (name, phone, auto_number) is required")
            clean_auto = auto_number.strip().upper()
            existing = conn.execute(
                "SELECT id FROM drivers WHERE phone = ? AND auto_number = ? LIMIT 1;",
                (driver_phone.strip(), clean_auto),
            ).fetchone()
            if existing is not None:
                resolved_driver_id = existing["id"]
                conn.execute(
                    "UPDATE drivers SET name = ?, zone = ?, is_online = 1 WHERE id = ?;",
                    (driver_name.strip(), zone.strip() or "Sector 52 Metro", resolved_driver_id),
                )
            else:
                cur = conn.execute(
                    """
                    INSERT INTO drivers (name, phone, auto_number, zone, is_online)
                    VALUES (?, ?, ?, ?, 1);
                    """,
                    (
                        driver_name.strip(),
                        driver_phone.strip(),
                        clean_auto,
                        zone.strip() or "Sector 52 Metro",
                    ),
                )
                resolved_driver_id = cur.lastrowid

        ride = conn.execute(
            "SELECT id, status FROM rides WHERE id = ?;",
            (ride_id,),
        ).fetchone()
        if ride is None:
            raise LookupError(f"Ride {ride_id} not found")
        if ride["status"] != "DISPATCHED":
            raise ConflictError("Ride already accepted by another driver")

        boarding_pin = str(secrets.randbelow(9000) + 1000)
        cur = conn.execute(
            """
            UPDATE rides
            SET status = 'ASSIGNED',
                driver_id = ?,
                driver_quoted_fare_per_seat = ?,
                boarding_pin = ?
            WHERE id = ? AND status = 'DISPATCHED';
            """,
            (resolved_driver_id, custom_fare_per_seat, boarding_pin, ride_id),
        )
        if cur.rowcount != 1:
            raise ConflictError("Ride already accepted by another driver")

        return _build_ride_payload(conn, ride_id)


def leave_pod(
    ride_id: int,
    passenger_name: str,
    session_token: str | None = None,
) -> dict[str, Any]:
    """Atomically remove a passenger from a WAITING pod before dispatch."""
    clean_name = passenger_name.strip()
    clean_token = session_token.strip() if session_token else None
    if not clean_name and not clean_token:
        raise ValueError("Passenger name or session token is required")

    with get_connection(immediate=True) as conn:
        ride = conn.execute(
            "SELECT id, status, current_count FROM rides WHERE id = ?;",
            (ride_id,),
        ).fetchone()
        if ride is None:
            raise LookupError(f"Ride {ride_id} not found")
        if ride["status"] != "WAITING":
            raise ConflictError("Cannot leave pod after it has been dispatched")

        passenger = None
        if clean_token:
            passenger = conn.execute(
                """
                SELECT id FROM ride_passengers
                WHERE ride_id = ? AND session_token = ?
                ORDER BY id DESC
                LIMIT 1;
                """,
                (ride_id, clean_token),
            ).fetchone()
        if passenger is None and clean_name:
            passenger = conn.execute(
                """
                SELECT id FROM ride_passengers
                WHERE ride_id = ? AND passenger_name = ?
                ORDER BY id DESC
                LIMIT 1;
                """,
                (ride_id, clean_name),
            ).fetchone()
        if passenger is None:
            raise LookupError("Passenger not found in this pod")

        conn.execute("DELETE FROM ride_passengers WHERE id = ?;", (passenger["id"],))
        new_count = max(0, ride["current_count"] - 1)
        conn.execute(
            "UPDATE rides SET current_count = ? WHERE id = ?;",
            (new_count, ride_id),
        )

        # Leaving when co-passengers are already waiting incurs a ₹10 cancellation fee
        penalty_applied = 10 if ride["current_count"] >= 2 and clean_token else 0
        total_pending_penalty = 0
        if clean_token:
            if penalty_applied > 0:
                conn.execute(
                    """
                    INSERT INTO passenger_penalties (session_token, pending_penalty, leave_count, last_left_at)
                    VALUES (?, ?, 1, ?)
                    ON CONFLICT(session_token) DO UPDATE SET
                        pending_penalty = pending_penalty + excluded.pending_penalty,
                        leave_count = leave_count + 1,
                        last_left_at = excluded.last_left_at;
                    """,
                    (clean_token, penalty_applied, int(time.time())),
                )
            pen_row = conn.execute(
                "SELECT pending_penalty FROM passenger_penalties WHERE session_token = ?;",
                (clean_token,),
            ).fetchone()
            total_pending_penalty = pen_row["pending_penalty"] if pen_row else 0

        payload = _build_ride_payload(conn, ride_id)
        payload["penalty_applied"] = penalty_applied
        payload["total_pending_penalty"] = total_pending_penalty
        return payload


def dispatch_early(ride_id: int) -> dict[str, Any]:
    """Atomically dispatch a 3/5 or 4/5 WAITING pod early with split fare per seat."""
    with get_connection(immediate=True) as conn:
        ride = conn.execute(
            """
            SELECT id, status, current_count, capacity, standard_fare_per_seat
            FROM rides
            WHERE id = ?;
            """,
            (ride_id,),
        ).fetchone()
        if ride is None:
            raise LookupError(f"Ride {ride_id} not found")
        if ride["status"] != "WAITING":
            raise ConflictError("Pod is no longer waiting")
        if ride["current_count"] < 3:
            raise ConflictError("At least 3 passengers are required to dispatch early")
        if ride["current_count"] >= ride["capacity"]:
            raise ConflictError("Pod is already full")

        total_standard = ride["standard_fare_per_seat"] * ride["capacity"]
        split_fare = math.ceil(total_standard / ride["current_count"])

        conn.execute(
            """
            UPDATE rides
            SET status = 'DISPATCHED',
                capacity = ?,
                standard_fare_per_seat = ?,
                is_early_dispatch = 1
            WHERE id = ? AND status = 'WAITING';
            """,
            (ride["current_count"], split_fare, ride_id),
        )
        return _build_ride_payload(conn, ride_id)


def expire_stale_pods() -> list[dict[str, Any]]:
    """Expire WAITING pods whose TTL has elapsed and return their updated payloads."""
    now = int(time.time())
    with get_connection(immediate=True) as conn:
        stale_rows = conn.execute(
            """
            SELECT id FROM rides
            WHERE status = 'WAITING'
              AND expires_at IS NOT NULL
              AND expires_at <= ?;
            """,
            (now,),
        ).fetchall()
        if not stale_rows:
            return []

        expired_ids = [r["id"] for r in stale_rows]
        placeholders = ",".join("?" for _ in expired_ids)
        conn.execute(
            f"UPDATE rides SET status = 'EXPIRED' WHERE id IN ({placeholders});",
            expired_ids,
        )
        return [_build_ride_payload(conn, rid) for rid in expired_ids]


def set_driver_online(driver_id: int, is_online: bool) -> dict[str, Any]:
    """Toggle a driver's online availability."""
    with get_connection(immediate=True) as conn:
        cur = conn.execute(
            "UPDATE drivers SET is_online = ? WHERE id = ?;",
            (1 if is_online else 0, driver_id),
        )
        if cur.rowcount == 0:
            raise LookupError(f"Driver {driver_id} not found")
        row = conn.execute(
            "SELECT id, name, phone, auto_number, zone, is_online FROM drivers WHERE id = ?;",
            (driver_id,),
        ).fetchone()
        return dict(row)


def get_driver_dashboard(driver_id: int) -> dict[str, Any]:
    """Return driver's completed trip stats and any currently assigned active ride."""
    with get_connection() as conn:
        drv = conn.execute(
            "SELECT id, name, phone, auto_number, zone, is_online FROM drivers WHERE id = ?;",
            (driver_id,),
        ).fetchone()
        if drv is None:
            raise LookupError(f"Driver {driver_id} not found")

        stats = conn.execute(
            """
            SELECT
                COUNT(*) AS completed_trips,
                COALESCE(SUM(COALESCE(driver_quoted_fare_per_seat, standard_fare_per_seat) * capacity), 0) AS total_earnings
            FROM rides
            WHERE driver_id = ? AND status = 'COMPLETED';
            """,
            (driver_id,),
        ).fetchone()

        active = conn.execute(
            """
            SELECT id FROM rides
            WHERE driver_id = ? AND status IN ('ASSIGNED', 'STARTED')
            ORDER BY id DESC
            LIMIT 1;
            """,
            (driver_id,),
        ).fetchone()

        return {
            "driver": dict(drv),
            "completed_trips": stats["completed_trips"],
            "total_earnings": stats["total_earnings"],
            "active_ride": _build_ride_payload(conn, active["id"]) if active else None,
        }


def _clear_ride_penalties(conn: sqlite3.Connection, ride_id: int) -> None:
    tokens = conn.execute(
        "SELECT session_token FROM ride_passengers WHERE ride_id = ? AND session_token IS NOT NULL;",
        (ride_id,),
    ).fetchall()
    for t in tokens:
        conn.execute(
            "UPDATE passenger_penalties SET pending_penalty = 0 WHERE session_token = ?;",
            (t["session_token"],),
        )


def start_ride(ride_id: int, driver_id: int) -> dict[str, Any]:
    """Atomically transition an ASSIGNED ride to STARTED once passengers board."""
    with get_connection(immediate=True) as conn:
        ride = conn.execute(
            "SELECT id, status, driver_id FROM rides WHERE id = ?;",
            (ride_id,),
        ).fetchone()
        if ride is None:
            raise LookupError(f"Ride {ride_id} not found")
        if ride["driver_id"] != driver_id:
            raise ConflictError("Only the assigned driver can start this ride")
        if ride["status"] != "ASSIGNED":
            raise ConflictError("Ride must be in ASSIGNED state to start")

        conn.execute(
            "UPDATE rides SET status = 'STARTED' WHERE id = ? AND status = 'ASSIGNED';",
            (ride_id,),
        )
        _clear_ride_penalties(conn, ride_id)
        return _build_ride_payload(conn, ride_id)


def complete_ride(ride_id: int, driver_id: int) -> dict[str, Any]:
    """Atomically mark an ASSIGNED or STARTED ride as COMPLETED."""
    with get_connection(immediate=True) as conn:
        ride = conn.execute(
            "SELECT id, status, driver_id FROM rides WHERE id = ?;",
            (ride_id,),
        ).fetchone()
        if ride is None:
            raise LookupError(f"Ride {ride_id} not found")
        if ride["driver_id"] != driver_id:
            raise ConflictError("Only the assigned driver can complete this ride")
        if ride["status"] not in ("ASSIGNED", "STARTED"):
            raise ConflictError("Ride is not currently active")

        conn.execute(
            "UPDATE rides SET status = 'COMPLETED' WHERE id = ? AND status IN ('ASSIGNED', 'STARTED');",
            (ride_id,),
        )
        _clear_ride_penalties(conn, ride_id)
        return _build_ride_payload(conn, ride_id)


def add_pod_message(
    ride_id: int,
    sender_role: str,
    sender_name: str,
    message: str,
) -> dict[str, Any]:
    """Persist a chat message for an active pod (no PII exposed)."""
    if sender_role not in ("passenger", "driver"):
        raise ValueError("Invalid sender role")
    clean_name = sender_name.strip()[:80]
    clean_msg = message.strip()[:240]
    if not clean_name or not clean_msg:
        raise ValueError("Sender name and message are required")

    now = int(time.time())
    with get_connection(immediate=True) as conn:
        ride = conn.execute("SELECT id, status FROM rides WHERE id = ?;", (ride_id,)).fetchone()
        if ride is None:
            raise LookupError(f"Ride {ride_id} not found")
        if ride["status"] in ("EXPIRED", "COMPLETED"):
            raise ConflictError("Chat is closed for finished or expired pods")

        cur = conn.execute(
            """
            INSERT INTO pod_messages (ride_id, sender_role, sender_name, message, created_at)
            VALUES (?, ?, ?, ?, ?);
            """,
            (ride_id, sender_role, clean_name, clean_msg, now),
        )
        return {
            "id": cur.lastrowid,
            "ride_id": ride_id,
            "sender_role": sender_role,
            "sender_name": clean_name,
            "message": clean_msg,
            "created_at": now,
        }


def get_station_stats() -> dict[str, int]:
    """Return live stand metrics for the landing page."""
    with get_connection() as conn:
        ride_counts = conn.execute(
            """
            SELECT
                SUM(CASE WHEN status = 'WAITING' THEN 1 ELSE 0 END) AS waiting_pods,
                SUM(CASE WHEN status = 'DISPATCHED' THEN 1 ELSE 0 END) AS dispatched_pods,
                SUM(CASE WHEN status = 'ASSIGNED' THEN 1 ELSE 0 END) AS assigned_pods,
                SUM(CASE WHEN status = 'COMPLETED' THEN 1 ELSE 0 END) AS completed_rides
            FROM rides;
            """
        ).fetchone()
        drivers_row = conn.execute(
            "SELECT COUNT(*) AS online_drivers FROM drivers WHERE is_online = 1;"
        ).fetchone()

        return {
            "waiting_pods": ride_counts["waiting_pods"] or 0,
            "dispatched_pods": ride_counts["dispatched_pods"] or 0,
            "assigned_pods": ride_counts["assigned_pods"] or 0,
            "completed_rides": ride_counts["completed_rides"] or 0,
            "online_drivers": drivers_row["online_drivers"] or 0,
        }


def respond_to_custom_fare(ride_id: int, approve: bool) -> dict[str, Any]:
    """Handle passenger approval or decline of a custom driver fare (Phase 1.1)."""
    with get_connection(immediate=True) as conn:
        ride = conn.execute(
            "SELECT id, status, standard_fare_per_seat, driver_quoted_fare_per_seat FROM rides WHERE id = ?;",
            (ride_id,),
        ).fetchone()
        if ride is None:
            raise LookupError(f"Ride {ride_id} not found")
        if ride["status"] != "ASSIGNED":
            raise ConflictError("Ride is not in ASSIGNED state")

        if not approve:
            # Re-open pod to DISPATCHED so another driver can accept at standard/new fare
            conn.execute(
                """
                UPDATE rides
                SET status = 'DISPATCHED',
                    driver_id = NULL,
                    driver_quoted_fare_per_seat = NULL
                WHERE id = ?;
                """,
                (ride_id,),
            )

        return _build_ride_payload(conn, ride_id)


def leave_pod(
    ride_id: int,
    passenger_name: str,
    session_token: str | None = None,
) -> dict[str, Any]:
    """Atomically remove a passenger from a WAITING pod before dispatch."""
    clean_name = passenger_name.strip()
    clean_token = session_token.strip() if session_token else None
    if not clean_name and not clean_token:
        raise ValueError("Passenger name or session token is required")

    with get_connection(immediate=True) as conn:
        ride = conn.execute(
            "SELECT id, status, current_count FROM rides WHERE id = ?;",
            (ride_id,),
        ).fetchone()
        if ride is None:
            raise LookupError(f"Ride {ride_id} not found")
        if ride["status"] != "WAITING":
            raise ConflictError("Cannot leave pod after it has been dispatched")

        passenger = None
        if clean_token:
            passenger = conn.execute(
                """
                SELECT id FROM ride_passengers
                WHERE ride_id = ? AND session_token = ?
                ORDER BY id DESC
                LIMIT 1;
                """,
                (ride_id, clean_token),
            ).fetchone()
        if passenger is None and clean_name:
            passenger = conn.execute(
                """
                SELECT id FROM ride_passengers
                WHERE ride_id = ? AND passenger_name = ?
                ORDER BY id DESC
                LIMIT 1;
                """,
                (ride_id, clean_name),
            ).fetchone()
        if passenger is None:
            raise LookupError("Passenger not found in this pod")

        conn.execute("DELETE FROM ride_passengers WHERE id = ?;", (passenger["id"],))
        new_count = max(0, ride["current_count"] - 1)
        conn.execute(
            "UPDATE rides SET current_count = ? WHERE id = ?;",
            (new_count, ride_id),
        )

        # Leaving when co-passengers are already waiting incurs a ₹10 cancellation fee
        penalty_applied = 10 if ride["current_count"] >= 2 and clean_token else 0
        total_pending_penalty = 0
        if clean_token:
            if penalty_applied > 0:
                conn.execute(
                    """
                    INSERT INTO passenger_penalties (session_token, pending_penalty, leave_count, last_left_at)
                    VALUES (?, ?, 1, ?)
                    ON CONFLICT(session_token) DO UPDATE SET
                        pending_penalty = pending_penalty + excluded.pending_penalty,
                        leave_count = leave_count + 1,
                        last_left_at = excluded.last_left_at;
                    """,
                    (clean_token, penalty_applied, int(time.time())),
                )
            pen_row = conn.execute(
                "SELECT pending_penalty FROM passenger_penalties WHERE session_token = ?;",
                (clean_token,),
            ).fetchone()
            total_pending_penalty = pen_row["pending_penalty"] if pen_row else 0

        payload = _build_ride_payload(conn, ride_id)
        payload["penalty_applied"] = penalty_applied
        payload["total_pending_penalty"] = total_pending_penalty
        return payload


def dispatch_early(ride_id: int) -> dict[str, Any]:
    """Atomically dispatch a 3/5 or 4/5 WAITING pod early with split fare per seat."""
    with get_connection(immediate=True) as conn:
        ride = conn.execute(
            """
            SELECT id, status, current_count, capacity, standard_fare_per_seat
            FROM rides
            WHERE id = ?;
            """,
            (ride_id,),
        ).fetchone()
        if ride is None:
            raise LookupError(f"Ride {ride_id} not found")
        if ride["status"] != "WAITING":
            raise ConflictError("Pod is no longer waiting")
        if ride["current_count"] < 3:
            raise ConflictError("At least 3 passengers are required to dispatch early")
        if ride["current_count"] >= ride["capacity"]:
            raise ConflictError("Pod is already full")

        total_standard = ride["standard_fare_per_seat"] * ride["capacity"]
        split_fare = math.ceil(total_standard / ride["current_count"])

        conn.execute(
            """
            UPDATE rides
            SET status = 'DISPATCHED',
                capacity = ?,
                standard_fare_per_seat = ?,
                is_early_dispatch = 1
            WHERE id = ? AND status = 'WAITING';
            """,
            (ride["current_count"], split_fare, ride_id),
        )
        return _build_ride_payload(conn, ride_id)


def expire_stale_pods() -> list[dict[str, Any]]:
    """Expire WAITING pods whose TTL has elapsed and return their updated payloads."""
    now = int(time.time())
    with get_connection(immediate=True) as conn:
        stale_rows = conn.execute(
            """
            SELECT id FROM rides
            WHERE status = 'WAITING'
              AND expires_at IS NOT NULL
              AND expires_at <= ?;
            """,
            (now,),
        ).fetchall()
        if not stale_rows:
            return []

        expired_ids = [r["id"] for r in stale_rows]
        placeholders = ",".join("?" for _ in expired_ids)
        conn.execute(
            f"UPDATE rides SET status = 'EXPIRED' WHERE id IN ({placeholders});",
            expired_ids,
        )
        return [_build_ride_payload(conn, rid) for rid in expired_ids]


def set_driver_online(driver_id: int, is_online: bool) -> dict[str, Any]:
    """Toggle a driver's online availability."""
    with get_connection(immediate=True) as conn:
        cur = conn.execute(
            "UPDATE drivers SET is_online = ? WHERE id = ?;",
            (1 if is_online else 0, driver_id),
        )
        if cur.rowcount == 0:
            raise LookupError(f"Driver {driver_id} not found")
        row = conn.execute(
            "SELECT id, name, phone, auto_number, zone, is_online FROM drivers WHERE id = ?;",
            (driver_id,),
        ).fetchone()
        return dict(row)


def get_driver_dashboard(driver_id: int) -> dict[str, Any]:
    """Return driver's completed trip stats and any currently assigned active ride."""
    with get_connection() as conn:
        drv = conn.execute(
            "SELECT id, name, phone, auto_number, zone, is_online FROM drivers WHERE id = ?;",
            (driver_id,),
        ).fetchone()
        if drv is None:
            raise LookupError(f"Driver {driver_id} not found")

        stats = conn.execute(
            """
            SELECT
                COUNT(*) AS completed_trips,
                COALESCE(SUM(COALESCE(driver_quoted_fare_per_seat, standard_fare_per_seat) * capacity), 0) AS total_earnings
            FROM rides
            WHERE driver_id = ? AND status = 'COMPLETED';
            """,
            (driver_id,),
        ).fetchone()

        active = conn.execute(
            """
            SELECT id FROM rides
            WHERE driver_id = ? AND status IN ('ASSIGNED', 'STARTED')
            ORDER BY id DESC
            LIMIT 1;
            """,
            (driver_id,),
        ).fetchone()

        return {
            "driver": dict(drv),
            "completed_trips": stats["completed_trips"],
            "total_earnings": stats["total_earnings"],
            "active_ride": _build_ride_payload(conn, active["id"]) if active else None,
        }


def _clear_ride_penalties(conn: sqlite3.Connection, ride_id: int) -> None:
    tokens = conn.execute(
        "SELECT session_token FROM ride_passengers WHERE ride_id = ? AND session_token IS NOT NULL;",
        (ride_id,),
    ).fetchall()
    for t in tokens:
        conn.execute(
            "UPDATE passenger_penalties SET pending_penalty = 0 WHERE session_token = ?;",
            (t["session_token"],),
        )


def start_ride(ride_id: int, driver_id: int) -> dict[str, Any]:
    """Atomically transition an ASSIGNED ride to STARTED once passengers board."""
    with get_connection(immediate=True) as conn:
        ride = conn.execute(
            "SELECT id, status, driver_id FROM rides WHERE id = ?;",
            (ride_id,),
        ).fetchone()
        if ride is None:
            raise LookupError(f"Ride {ride_id} not found")
        if ride["driver_id"] != driver_id:
            raise ConflictError("Only the assigned driver can start this ride")
        if ride["status"] != "ASSIGNED":
            raise ConflictError("Ride must be in ASSIGNED state to start")

        conn.execute(
            "UPDATE rides SET status = 'STARTED' WHERE id = ? AND status = 'ASSIGNED';",
            (ride_id,),
        )
        _clear_ride_penalties(conn, ride_id)
        return _build_ride_payload(conn, ride_id)


def complete_ride(ride_id: int, driver_id: int) -> dict[str, Any]:
    """Atomically mark an ASSIGNED or STARTED ride as COMPLETED."""
    with get_connection(immediate=True) as conn:
        ride = conn.execute(
            "SELECT id, status, driver_id FROM rides WHERE id = ?;",
            (ride_id,),
        ).fetchone()
        if ride is None:
            raise LookupError(f"Ride {ride_id} not found")
        if ride["driver_id"] != driver_id:
            raise ConflictError("Only the assigned driver can complete this ride")
        if ride["status"] not in ("ASSIGNED", "STARTED"):
            raise ConflictError("Ride is not currently active")

        conn.execute(
            "UPDATE rides SET status = 'COMPLETED' WHERE id = ? AND status IN ('ASSIGNED', 'STARTED');",
            (ride_id,),
        )
        _clear_ride_penalties(conn, ride_id)
        return _build_ride_payload(conn, ride_id)


def add_pod_message(
    ride_id: int,
    sender_role: str,
    sender_name: str,
    message: str,
) -> dict[str, Any]:
    """Persist a chat message for an active pod (no PII exposed)."""
    if sender_role not in ("passenger", "driver"):
        raise ValueError("Invalid sender role")
    clean_name = sender_name.strip()[:80]
    clean_msg = message.strip()[:240]
    if not clean_name or not clean_msg:
        raise ValueError("Sender name and message are required")

    now = int(time.time())
    with get_connection(immediate=True) as conn:
        ride = conn.execute("SELECT id, status FROM rides WHERE id = ?;", (ride_id,)).fetchone()
        if ride is None:
            raise LookupError(f"Ride {ride_id} not found")
        if ride["status"] in ("EXPIRED", "COMPLETED"):
            raise ConflictError("Chat is closed for finished or expired pods")

        cur = conn.execute(
            """
            INSERT INTO pod_messages (ride_id, sender_role, sender_name, message, created_at)
            VALUES (?, ?, ?, ?, ?);
            """,
            (ride_id, sender_role, clean_name, clean_msg, now),
        )
        return {
            "id": cur.lastrowid,
            "ride_id": ride_id,
            "sender_role": sender_role,
            "sender_name": clean_name,
            "message": clean_msg,
            "created_at": now,
        }


def get_station_stats() -> dict[str, int]:
    """Return live stand metrics for the landing page."""
    with get_connection() as conn:
        ride_counts = conn.execute(
            """
            SELECT
                SUM(CASE WHEN status = 'WAITING' THEN 1 ELSE 0 END) AS waiting_pods,
                SUM(CASE WHEN status = 'DISPATCHED' THEN 1 ELSE 0 END) AS dispatched_pods,
                SUM(CASE WHEN status = 'ASSIGNED' THEN 1 ELSE 0 END) AS assigned_pods,
                SUM(CASE WHEN status = 'COMPLETED' THEN 1 ELSE 0 END) AS completed_rides
            FROM rides;
            """
        ).fetchone()
        drivers_row = conn.execute(
            "SELECT COUNT(*) AS online_drivers FROM drivers WHERE is_online = 1;"
        ).fetchone()

        return {
            "waiting_pods": ride_counts["waiting_pods"] or 0,
            "dispatched_pods": ride_counts["dispatched_pods"] or 0,
            "assigned_pods": ride_counts["assigned_pods"] or 0,
            "completed_rides": ride_counts["completed_rides"] or 0,
            "online_drivers": drivers_row["online_drivers"] or 0,
        }
