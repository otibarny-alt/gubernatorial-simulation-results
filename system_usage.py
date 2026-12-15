"""Record authenticated usage sessions in a shared PostgreSQL database."""
import os
import secrets
import time
from datetime import timedelta
from threading import Lock

import psycopg
from flask import g, request, session

IDLE_MINUTES = 30
HEARTBEAT_SECONDS = 30
SESSION_KEY = "_system_usage_sessions"

SERVICES = (
    ("voters_registration", "Voters Registration"),
    ("aspirants_registration", "Aspirants Registration"),
    ("agent_assignment", "Aspirants Agent Assignment"),
    ("registered_aspirants", "View Registered Aspirants"),
    ("polling_center", "Voters/Polling Center Lookup"),
    ("serial_lookup", "ID to Serial Number Lookup"),
    ("entrance", "Entrance Verification Terminal"),
    ("voting", "Voting Terminal"),
    ("licences", "Terminals License"),
    ("governor", "Gubernatorial Results Dashboard"),
    ("senator", "Senatorial Results Dashboard"),
    ("woman_rep", "Women Representative Results Dashboard"),
    ("mna", "MNA Results Dashboard"),
    ("mca", "MCA Results Dashboard"),
    ("admin_files", "Admin Data Files"),
)
PUBLIC_SERVICES = {"polling_center", "licences"}
_schema_lock = Lock()
_schema_ready = False


def connect():
    url = os.getenv("USAGE_DATABASE_URL", "").strip()
    if not url:
        raise RuntimeError("USAGE_DATABASE_URL is required for usage tracking.")
    if url.startswith("postgresql+psycopg://"):
        url = url.replace("postgresql+psycopg://", "postgresql://", 1)
    return psycopg.connect(url, connect_timeout=2, options="-c statement_timeout=3000")


def ensure_schema(conn):
    global _schema_ready
    if _schema_ready:
        return
    with _schema_lock:
        if _schema_ready:
            return
        conn.execute("SELECT pg_advisory_xact_lock(73410820061)")
        conn.execute("""CREATE TABLE IF NOT EXISTS system_usage_sources(
            service TEXT PRIMARY KEY, connected_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS system_usage_sessions(
            service TEXT NOT NULL, session_id TEXT NOT NULL,
            started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), ended_at TIMESTAMPTZ,
            PRIMARY KEY(service,session_id)
        )""")
        conn.commit()
        _schema_ready = True


def update_sessions(conn, previous, current, active, now):
    for service, old in previous.items():
        if service not in active or current.get(service) != old:
            conn.execute("""UPDATE system_usage_sessions SET ended_at=NOW()
                WHERE service=%s AND session_id=%s AND ended_at IS NULL""", (service, old[0]))
    updated = {}
    for service in active:
        old = current.get(service)
        if old and now - old[1] < HEARTBEAT_SECONDS:
            updated[service] = old
            continue
        sid = old[0] if old else None
        renewed = sid and conn.execute("""UPDATE system_usage_sessions SET seen_at=NOW()
            WHERE service=%s AND session_id=%s AND ended_at IS NULL
              AND seen_at > NOW() - %s RETURNING session_id""",
            (service, sid, timedelta(minutes=IDLE_MINUTES))).fetchone()
        if not renewed:
            sid = secrets.token_urlsafe(24)
            conn.execute("INSERT INTO system_usage_sessions(service,session_id) VALUES(%s,%s)", (service,sid))
        updated[service] = [sid, now]
    return updated


def install_usage_tracking(app, service_keys, active_services):
    """Observe successful auth transitions without changing app authentication."""
    keys = frozenset(service_keys)
    registered = False
    retry_after = 0.0

    @app.before_request
    def capture_usage_session():
        if request.endpoint and request.endpoint != "static":
            g.usage_session_before = dict(session.get(SESSION_KEY) or {})

    @app.after_request
    def record_usage_session(response):
        nonlocal registered, retry_after
        if not hasattr(g, "usage_session_before") or not os.getenv("USAGE_DATABASE_URL"):
            return response
        now = time.time()
        if now < retry_after:
            return response
        previous = g.usage_session_before
        current = dict(session.get(SESSION_KEY) or {})
        try:
            active = keys.intersection(active_services(response))
            # A rejected login cannot create a usage session.
            if response.status_code >= 400:
                active &= current.keys()
            if registered and previous == current and active == current.keys() and all(
                now - record[1] < HEARTBEAT_SECONDS for record in current.values()
            ):
                return response
            with connect() as conn:
                ensure_schema(conn)
                if not registered:
                    with conn.cursor() as cur:
                        cur.executemany("INSERT INTO system_usage_sources(service) VALUES(%s) ON CONFLICT DO NOTHING",
                                        [(key,) for key in sorted(keys)])
                updated = update_sessions(conn, previous, current, active, now)
            registered = True
            if updated != current:
                if updated:
                    session[SESSION_KEY] = updated
                else:
                    session.pop(SESSION_KEY,None)
        except Exception:
            retry_after = now + 30
            app.logger.warning("Usage tracking database temporarily unavailable", exc_info=True)
        return response


def usage_summary():
    with connect() as conn:
        ensure_schema(conn)
        registered = {row[0] for row in conn.execute("SELECT service FROM system_usage_sources")}
        totals = {row[0]: row[1:] for row in conn.execute("""SELECT service,
            COUNT(*) FILTER (WHERE ended_at IS NULL AND seen_at > NOW() - %s),
            MIN(started_at), MAX(started_at),
            COUNT(*) FILTER (WHERE ended_at IS NOT NULL OR seen_at <= NOW() - %s)
            FROM system_usage_sessions GROUP BY service""",
            (timedelta(minutes=IDLE_MINUTES), timedelta(minutes=IDLE_MINUTES)))}
    return [(label, "Public access" if key in PUBLIC_SERVICES else "Connected" if key in registered else "Awaiting connection",
             totals.get(key,(0,None,None,0)) if key in registered else (None,None,None,None))
            for key,label in SERVICES]
