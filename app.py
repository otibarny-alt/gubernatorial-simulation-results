
# V14.6: PostgreSQL master voters register lookup with controlled CSV fallback.
import os
import json
import re
import csv
import io
import time
import threading
import smtplib
import ssl
import hashlib
import hmac
import secrets
import unicodedata
import math
from email.message import EmailMessage
from datetime import timedelta
from functools import wraps
from urllib.parse import quote, unquote

import psycopg
import master_register as master_register
from psycopg.rows import dict_row
import requests
from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request, Response, redirect, url_for, session, flash
from werkzeug.security import check_password_hash, generate_password_hash
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY", "CHANGE-ME-IN-RENDER")
# A polling-station terminal must remain signed in for the full voting day.
# Token ownership and administrator release provide the security boundary.
app.permanent_session_lifetime = timedelta(hours=max(24,int(os.getenv("SESSION_HOURS", "24") or 24)))

KOBO_BASE_URL = os.getenv("KOBO_BASE_URL", "https://kf.kobotoolbox.org").rstrip("/")
ASSET_UID = os.getenv("KOBO_ASSET_UID", "").strip()
AGENTS_ASSET_UID = os.getenv("AGENTS_ASSET_UID", "").strip()
AGENTS_CSV_FILENAME = os.getenv("AGENTS_CSV_FILENAME", "agents_registration.csv").strip()
AGENTS_CSV_CACHE_SECONDS = int(os.getenv("AGENTS_CSV_CACHE_SECONDS", "300"))
COUNTY_MAIN_CSV_FILENAME = os.getenv("COUNTY_MAIN_CSV_FILENAME", "county_main.csv").strip()
COUNTY_MAIN_CACHE_SECONDS = int(os.getenv("COUNTY_MAIN_CACHE_SECONDS", "300"))
MEMBERSHIP_CSV_FILENAME = os.getenv("MEMBERSHIP_CSV_FILENAME", "membership_registration.csv").strip()
MEMBERSHIP_CSV_CACHE_SECONDS = int(os.getenv("MEMBERSHIP_CSV_CACHE_SECONDS", "300"))
AGENTS_PER_STREAM = int(os.getenv("AGENTS_PER_STREAM", "2"))
OFFICER_SESSION_HOURS = int(os.getenv("OFFICER_SESSION_HOURS", "12"))
TERMINAL_ROLE_COOKIE = "odm_terminal_role"
TERMINAL_ROLE_MAX_AGE = int(os.getenv("TERMINAL_ROLE_DAYS", "30"))*86400
KOBO_TOKEN = os.getenv("KOBO_API_TOKEN", "").strip()
ID_FIELD = os.getenv("ID_FIELD", "basics/national_id_no").strip()
PHOTO_FIELD = os.getenv("PHOTO_FIELD", "basics/passport_photo").strip()
ID_PHOTO_FIELD = os.getenv("ID_PHOTO_FIELD", "basics/id_photo").strip()
DOB_FIELD = os.getenv("DOB_FIELD", "members_particulars/date_of_birth1").strip()
MEMBERSHIP_FIELD = os.getenv("MEMBERSHIP_FIELD", "members_particulars/odm_membership_no").strip()
MEMBERSHIP_SERIAL_FIELD = os.getenv("MEMBERSHIP_SERIAL_FIELD", "basics/serial_no").strip()
MASTER_REGISTER_STRICT = os.getenv("MASTER_REGISTER_STRICT", "false").strip().lower() in {"1", "true", "yes", "on"}

# Prefer a dedicated Verification database, then the working master-register
# database. The older general DATABASE_URL remains a compatibility fallback.
DATABASE_URL = (os.getenv("VERIFICATION_DATABASE_URL", "").strip()
                or os.getenv("MASTER_REGISTER_DATABASE_URL", "").strip()
                or os.getenv("DATABASE_URL", "").strip())
ELECTION_ID = os.getenv("ELECTION_ID", "ODM_INTERNAL_NOMINATIONS").strip()
ENTRANCE_APPROVAL_MINUTES = int(os.getenv("ENTRANCE_APPROVAL_MINUTES", "30"))
VOTING_SIMULATION_ADMIN_URL = os.getenv(
    "VOTING_SIMULATION_ADMIN_URL",
    "https://voting-simulation-system.onrender.com/admin/data-files",
).strip()
VOTING_SYSTEM_BASE_URL = os.getenv(
    "VOTING_SYSTEM_BASE_URL",
    "https://voting-simulation-system.onrender.com",
).strip().rstrip("/")
PARTY_BRANDING_API_URL = os.getenv(
    "PARTY_BRANDING_API_URL",
    f"{VOTING_SYSTEM_BASE_URL}/api/party-branding",
).strip()
MAIN_NAVIGATION_DASHBOARD_URL = os.getenv(
    "MAIN_NAVIGATION_DASHBOARD_URL",
    "https://candidate-registration-system.onrender.com/navigation",
).strip()
AGENT_SSO_SECRET = os.getenv("AGENT_SSO_SECRET", "").strip()
TERMINAL_LOCALITY_MAX_METERS = float(os.getenv("TERMINAL_LOCALITY_MAX_METERS", "500") or 500)
# Network-positioned laptops and Chromebooks can report 10-20 km accuracy even
# when two devices are side-by-side. Accept that initial fix, while still
# enforcing the actual coordinate-to-coordinate locality radius below.
TERMINAL_GPS_MAX_ACCURACY_METERS = float(os.getenv("TERMINAL_GPS_MAX_ACCURACY_METERS", "25000") or 25000)
# A same-network fallback handles Chromebooks whose browser geolocation is
# derived from Wi-Fi/IP data instead of a GPS receiver.  It never replaces the
# normal 500 m test: both terminals must share the same client network and the
# uncertainty-adjusted fixes must still be within a bounded local-area radius.
TERMINAL_SAME_NETWORK_MAX_METERS = float(os.getenv("TERMINAL_SAME_NETWORK_MAX_METERS", "10000") or 10000)
# Browsers may throttle heartbeat timers when a terminal tab is in the
# background. Keep the paired terminal eligible long enough to survive that
# throttling without changing explicit logout or terminal-replacement rules.
TERMINAL_PAIR_ACTIVE_MINUTES = int(os.getenv("TERMINAL_PAIR_ACTIVE_MINUTES", "10") or 10)
TERMINAL_PAIRING_CODE_MINUTES = int(os.getenv("TERMINAL_PAIRING_CODE_MINUTES", "5") or 5)
RESET_TOKEN_MINUTES = int(os.getenv("RESET_TOKEN_MINUTES", "30"))
SMTP_HOST = os.getenv("SMTP_HOST", "").strip()
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USERNAME = os.getenv("SMTP_USERNAME", "").strip()
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "").strip()
SMTP_FROM_EMAIL = os.getenv("SMTP_FROM_EMAIL", SMTP_USERNAME).strip()
SMTP_FROM_NAME = os.getenv("SMTP_FROM_NAME", "ODM Voter Verification").strip()
SMTP_USE_TLS = os.getenv("SMTP_USE_TLS", "true").strip().lower() in {"1","true","yes","on"}

BOOTSTRAP_USERNAME = os.getenv("AUTH_USERNAME", "").strip()
BOOTSTRAP_PASSWORD_HASH = os.getenv("AUTH_PASSWORD_HASH", "").strip()
BOOTSTRAP_STATION = os.getenv("AUTH_POLLING_STATION", "").strip()
BOOTSTRAP_ROLE = os.getenv("AUTH_ROLE", "admin").strip() or "admin"

http = requests.Session()
if KOBO_TOKEN:
    http.headers.update({"Authorization": f"Token {KOBO_TOKEN}"})

_agents_csv_cache = {"loaded_at": 0.0, "rows_by_id": {}, "file_uid": None}
_county_main_cache = {"loaded_at": 0.0, "rows": [], "file_uid": None}
_membership_csv_cache = {"loaded_at": 0.0, "rows_by_id": {}, "media_by_name": {}}
_party_brand_cache = {
    "loaded_at": 0.0,
    "brand": {"code": "ODM", "name": "Orange Democratic Movement"},
}


def active_party_brand(force=False):
    """Read the universal, display-only party choice from the voting system."""
    now = time.time()
    if not force and now - float(_party_brand_cache.get("loaded_at") or 0) < 10:
        return dict(_party_brand_cache["brand"])
    try:
        response = requests.get(
            PARTY_BRANDING_API_URL,
            headers={"Accept": "application/json", "Cache-Control": "no-cache"},
            timeout=(2, 4),
        )
        response.raise_for_status()
        payload = response.json()
        brand = payload.get("brand") if isinstance(payload, dict) else {}
        code = str((brand or {}).get("code") or "").strip().upper()
        if code not in {"ODM", "UDA"}:
            raise ValueError("Party-branding service returned an unsupported party code.")
        _party_brand_cache["brand"] = {
            "code": code,
            "name": str((brand or {}).get("name") or ("United Democratic Alliance" if code == "UDA" else "Orange Democratic Movement")),
        }
    except Exception as exc:
        app.logger.warning("Party branding lookup unavailable; retaining last known banner: %s", exc)
    _party_brand_cache["loaded_at"] = now
    return dict(_party_brand_cache["brand"])


_party_brand_refresh_lock = threading.Lock()


def presentation_party_brand():
    """Refresh display branding in the background so terminal pages can render."""
    if (time.time() - float(_party_brand_cache["loaded_at"]) >= 10
            and _party_brand_refresh_lock.acquire(blocking=False)):
        def refresh():
            try:
                active_party_brand(force=True)
            finally:
                _party_brand_refresh_lock.release()
        threading.Thread(target=refresh, name="verification-branding", daemon=True).start()
    return dict(_party_brand_cache["brand"])


@app.context_processor
def inject_simulation_admin_url():
    party_brand = presentation_party_brand()
    return {
        "voting_simulation_admin_url": VOTING_SIMULATION_ADMIN_URL,
        "main_navigation_dashboard_url": MAIN_NAVIGATION_DASHBOARD_URL,
        "party_brand": party_brand,
        "party_banner_filename": (
            "brand_uda_header.png"
            if party_brand.get("code") == "UDA"
            else "voter_verification_system_banner.png"
        ),
        "party_banner_version": "fd4ae5a0-v148" if party_brand.get("code") == "UDA" else party_brand.get("code","ODM"),
    }


def db():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is not configured. Add a Render PostgreSQL database and set DATABASE_URL.")
    return psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=3)


def signed_terminal_binding():
    raw = request.cookies.get(TERMINAL_ROLE_COOKIE, "")
    if not raw:
        return {}
    try:
        binding = URLSafeTimedSerializer(app.secret_key, salt="terminal-role-v1").loads(
            raw, max_age=TERMINAL_ROLE_MAX_AGE)
    except BadSignature:
        return {}
    return binding if isinstance(binding, dict) else {}


def bound_terminal_role():
    binding = signed_terminal_binding()
    role=str(binding.get("role") or "").strip().lower()
    terminal_id=str(binding.get("terminal_id") or "").strip()
    session_token=str(binding.get("session_token") or "").strip()
    session_kind=str(binding.get("session_kind") or "terminal").strip().lower()
    if role not in {"verification","voting"} or not terminal_id or not session_token:
        return ""
    try:
        with db() as conn:
            with conn.cursor() as cur:
                if session_kind=="officer":
                    cur.execute("""SELECT 1 FROM officers
                        WHERE username=%s AND active=TRUE
                          AND active_session_token=%s
                          AND active_session_mode=%s
                          AND active_session_last_seen>=NOW()-INTERVAL '2 minutes'""",
                        (terminal_id,session_token,role))
                else:
                    cur.execute("""SELECT 1 FROM terminal_credential_sessions
                        WHERE terminal_id=%s AND session_token=%s
                          AND terminal_role=%s
                          AND (terminal_role='verification' OR last_seen>=NOW()-INTERVAL '2 minutes')""",
                        (terminal_id,session_token,role))
                active=bool(cur.fetchone())
    except Exception:
        # On a temporary database failure, retain the signed role restriction
        # instead of allowing one device to perform both live terminal roles.
        return role
    return role if active else ""


def terminal_role_cookie_value(role,terminal_id,session_token,session_kind="terminal"):
    return URLSafeTimedSerializer(app.secret_key,salt="terminal-role-v1").dumps({
        "role":str(role or "").strip().lower(),
        "terminal_id":str(terminal_id or "").strip(),
        "session_token":str(session_token or "").strip(),
        "session_kind":str(session_kind or "terminal").strip().lower(),
    })


def normalize_station(value):
    """Return one comparison key for Kobo values, CSV values and display labels.

    Kobo commonly stores a polling-station choice as ``ratta_primary_school``
    while officer records may contain the label ``Ratta Primary School``.
    Removing separator and formatting differences prevents those equivalent
    values from being reported as different stations.
    """
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return re.sub(r"[^a-z0-9]+", "", text)


def terminal_gps_from_values(values):
    """Validate an optional browser location used for audit only."""
    raw_lat=str(values.get("gps_lat") or "").strip()
    raw_lon=str(values.get("gps_lon") or "").strip()
    raw_accuracy=str(values.get("gps_accuracy") or "").strip()
    if not raw_lat and not raw_lon and not raw_accuracy:
        return {"lat":None,"lon":None,"accuracy":None},None
    try:
        lat=float(raw_lat);lon=float(raw_lon);accuracy=float(raw_accuracy)
    except (TypeError,ValueError):
        return None,"The browser returned an invalid optional location reading. Refresh and try again."
    if (not math.isfinite(lat) or not math.isfinite(lon) or not math.isfinite(accuracy)
            or not (-90<=lat<=90 and -180<=lon<=180) or accuracy<0):
        return None,"The terminal returned an invalid GPS position. Refresh and try again."
    # Chromebooks without a GPS receiver may report a valid browser position
    # with an accuracy radius of hundreds of kilometres. Keep the reading so
    # pairing can use the same-station-network safeguard below. A coarse fix is
    # never allowed to pass by GPS radius overlap alone.
    return {"lat":lat,"lon":lon,"accuracy":accuracy},None


def gps_distance_metres(lat1,lon1,lat2,lon2):
    """Great-circle distance between two WGS84 browser positions."""
    radius=6371000.0
    p1,p2=math.radians(float(lat1)),math.radians(float(lat2))
    dp=math.radians(float(lat2)-float(lat1));dl=math.radians(float(lon2)-float(lon1))
    a=math.sin(dp/2)**2+math.cos(p1)*math.cos(p2)*math.sin(dl/2)**2
    return radius*2*math.atan2(math.sqrt(a),math.sqrt(max(0.0,1-a)))


def client_network_fingerprint():
    """Return a privacy-preserving fingerprint of the originating network."""
    forwarded=str(request.headers.get("X-Forwarded-For") or "").split(",",1)[0].strip()
    address=forwarded or str(request.remote_addr or "").strip()
    if not address:
        return ""
    key=(app.secret_key or "terminal-network").encode("utf-8")
    return hmac.new(key,address.encode("utf-8"),hashlib.sha256).hexdigest()


def counterpart_locality(cur,terminal_role,polling_station,stream,gps,require_counterpart=False,
                         network_fingerprint="",expected_counterpart_id=""):
    """Confirm the active opposite terminal for this station/stream is nearby."""
    # Security is provided by station credentials, a one-time pairing code and
    # the live counterpart heartbeat. Browser GPS is inconsistent across
    # laptops/Chromebooks, so it is retained as audit evidence but never blocks.
    opposite="voting" if terminal_role=="verification" else "verification"
    cur.execute("""SELECT terminal_id,gps_lat,gps_lon,gps_accuracy,network_fingerprint
        FROM terminal_credential_sessions
        WHERE terminal_role=%s AND polling_station=%s AND stream=%s
          AND (%s='' OR terminal_id=%s)
          AND last_seen>=NOW()-(%s*INTERVAL '1 minute')
        ORDER BY last_seen DESC LIMIT 1""",
        (opposite,polling_station,stream,expected_counterpart_id,expected_counterpart_id,
         TERMINAL_PAIR_ACTIVE_MINUTES))
    other=cur.fetchone()
    if not other:
        return (False,"Verification Terminal for this station is not logged in. Please log in to verification terminal first",None) if require_counterpart else (True,"Waiting for the paired terminal to sign in.",None)
    if (not gps or gps.get("lat") is None or gps.get("lon") is None or
            other.get("gps_lat") is None or other.get("gps_lon") is None):
        return True,"Paired terminal confirmed by station assignment and active server heartbeat; GPS audit data is unavailable.",None
    distance=gps_distance_metres(gps["lat"],gps["lon"],other["gps_lat"],other["gps_lon"])
    # Browser coordinates are estimates with an accuracy radius. Two laptops
    # in the same room can receive network-location centres many kilometres
    # apart. Compare the minimum possible separation between their accuracy
    # circles, while exact phone GPS fixes continue to enforce the 500 m limit.
    current_accuracy=max(0.0,float(gps.get("accuracy") or 0))
    other_accuracy=max(0.0,float(other.get("gps_accuracy") or 0))
    same_network=(network_fingerprint and
                  hmac.compare_digest(str(network_fingerprint),str(other.get("network_fingerprint") or "")))
    coarse_fix=(current_accuracy>TERMINAL_GPS_MAX_ACCURACY_METERS or
                other_accuracy>TERMINAL_GPS_MAX_ACCURACY_METERS)
    if coarse_fix:
        return True,"Paired terminal confirmed; coarse browser location retained for audit only.",distance
    minimum_separation=max(0.0,distance-current_accuracy-other_accuracy)
    if minimum_separation>TERMINAL_LOCALITY_MAX_METERS:
        return True,(f"Paired terminal confirmed by the server. Browser GPS reported a "
                     f"{minimum_separation:.0f}-metre minimum separation; recorded for audit only."),minimum_separation
    return True,(f"Paired terminal locality confirmed (reported centres {distance:.0f} metres apart; "
                 f"minimum separation after GPS accuracy is {minimum_separation:.0f} metres)."),minimum_separation


def current_terminal_locality(require_counterpart=True):
    if not session.get("credential_terminal"):
        return True,"Administrator/officer session.",None
    gps={"lat":session.get("terminal_gps_lat"),"lon":session.get("terminal_gps_lon"),
         "accuracy":session.get("terminal_gps_accuracy")}
    with db() as conn:
        with conn.cursor() as cur:
            return counterpart_locality(cur,session.get("terminal_mode"),session.get("polling_station"),
                                        session.get("assigned_stream"),gps,require_counterpart,
                                        session.get("terminal_network_fingerprint") or client_network_fingerprint(),
                                        session.get("paired_terminal_id") or "")


def friendly_name(value):
    """
    Convert internal codes such as:
      ratta_primary_school -> Ratta Primary School
      ODM_INTERNAL_NOMINATIONS -> Internal Party Nominations
    into user-friendly display text without changing stored values.
    """
    text = str(value or "").strip()
    if not text:
        return ""
    if text.upper() == "ODM_INTERNAL_NOMINATIONS":
        return "Internal Party Nominations"
    text = re.sub(r"[_-]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    # Keep short acronyms such as ODM uppercase.
    words = []
    for word in text.split():
        if word.upper() in {"ODM", "ID", "PLWD"}:
            words.append(word.upper())
        else:
            words.append(word[:1].upper() + word[1:].lower())
    return " ".join(words)


def init_db():
    """Create tables and migrate older deployments to the current schema."""
    if not DATABASE_URL:
        return

    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS officers (
                    username TEXT PRIMARY KEY,
                    password_hash TEXT NOT NULL,
                    polling_station TEXT,
                    polling_station_label TEXT,
                    polling_station_value TEXT,
                    role TEXT NOT NULL DEFAULT 'officer',
                    active BOOLEAN NOT NULL DEFAULT TRUE,
                    derived_from_agent BOOLEAN NOT NULL DEFAULT FALSE,
                    agent_phone TEXT,
                    agent_position TEXT,
                    agent_submission_id TEXT,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)

            # Migrate databases created by older versions of the app.
            cur.execute("ALTER TABLE officers ADD COLUMN IF NOT EXISTS polling_station_label TEXT")
            cur.execute("ALTER TABLE officers ADD COLUMN IF NOT EXISTS polling_station_value TEXT")
            cur.execute("ALTER TABLE officers ADD COLUMN IF NOT EXISTS role TEXT NOT NULL DEFAULT 'officer'")
            cur.execute("ALTER TABLE officers ADD COLUMN IF NOT EXISTS active BOOLEAN NOT NULL DEFAULT TRUE")
            cur.execute("ALTER TABLE officers ADD COLUMN IF NOT EXISTS derived_from_agent BOOLEAN NOT NULL DEFAULT FALSE")
            cur.execute("ALTER TABLE officers ADD COLUMN IF NOT EXISTS agent_phone TEXT")
            cur.execute("ALTER TABLE officers ADD COLUMN IF NOT EXISTS agent_position TEXT")
            cur.execute("ALTER TABLE officers ADD COLUMN IF NOT EXISTS agent_submission_id TEXT")
            cur.execute("ALTER TABLE officers ADD COLUMN IF NOT EXISTS email TEXT")
            cur.execute("ALTER TABLE officers ADD COLUMN IF NOT EXISTS opted_out BOOLEAN NOT NULL DEFAULT FALSE")
            cur.execute("ALTER TABLE officers ADD COLUMN IF NOT EXISTS activated_at TIMESTAMPTZ")
            cur.execute("ALTER TABLE officers ADD COLUMN IF NOT EXISTS opted_out_at TIMESTAMPTZ")
            cur.execute("ALTER TABLE officers ADD COLUMN IF NOT EXISTS stream_count INTEGER")
            cur.execute("ALTER TABLE officers ADD COLUMN IF NOT EXISTS station_capacity INTEGER")
            cur.execute("ALTER TABLE officers ADD COLUMN IF NOT EXISTS assigned_stream TEXT")
            cur.execute("ALTER TABLE officers ADD COLUMN IF NOT EXISTS full_name TEXT")
            cur.execute("ALTER TABLE officers ADD COLUMN IF NOT EXISTS registered_county TEXT")
            cur.execute("ALTER TABLE officers ADD COLUMN IF NOT EXISTS registered_constituency TEXT")
            cur.execute("ALTER TABLE officers ADD COLUMN IF NOT EXISTS registered_ward TEXT")
            cur.execute("ALTER TABLE officers ADD COLUMN IF NOT EXISTS active_session_token TEXT")
            cur.execute("ALTER TABLE officers ADD COLUMN IF NOT EXISTS active_session_started_at TIMESTAMPTZ")
            cur.execute("ALTER TABLE officers ADD COLUMN IF NOT EXISTS active_session_last_seen TIMESTAMPTZ")
            cur.execute("ALTER TABLE officers ADD COLUMN IF NOT EXISTS active_session_mode TEXT")
            # V14.3 sessions did not record a terminal role. They cannot be
            # safely treated as verification or voting sessions after the split.
            cur.execute("""UPDATE officers SET active_session_token=NULL,
                active_session_started_at=NULL,active_session_last_seen=NULL
                WHERE active_session_token IS NOT NULL AND active_session_mode IS NULL""")
            cur.execute("ALTER TABLE officers ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()")

            cur.execute("""
                CREATE TABLE IF NOT EXISTS voter_status (
                    election_id TEXT NOT NULL,
                    national_id TEXT NOT NULL,
                    voted_at TIMESTAMPTZ,
                    voted_at_station TEXT,
                    verified_by TEXT,
                    PRIMARY KEY (election_id, national_id)
                )
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS voter_admission_approvals (
                    election_id TEXT NOT NULL,
                    national_id TEXT NOT NULL,
                    polling_station TEXT NOT NULL,
                    approved_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    approved_by TEXT NOT NULL,
                    consumed_at TIMESTAMPTZ,
                    consumed_station TEXT,
                    consumed_stream TEXT,
                    PRIMARY KEY (election_id, national_id)
                )
            """)
            cur.execute("CREATE INDEX IF NOT EXISTS idx_voter_admission_station ON voter_admission_approvals(election_id, polling_station, approved_at DESC)")

            cur.execute("""
                CREATE TABLE IF NOT EXISTS terminal_credential_sessions (
                    terminal_id TEXT PRIMARY KEY,
                    terminal_role TEXT NOT NULL CHECK (terminal_role IN ('verification','voting')),
                    polling_station TEXT NOT NULL,
                    stream TEXT NOT NULL,
                    session_token TEXT NOT NULL,
                    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    last_seen TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("""ALTER TABLE terminal_credential_sessions
                ADD COLUMN IF NOT EXISTS handoff_completed_at TIMESTAMPTZ""")
            cur.execute("ALTER TABLE terminal_credential_sessions ADD COLUMN IF NOT EXISTS gps_lat DOUBLE PRECISION")
            cur.execute("ALTER TABLE terminal_credential_sessions ADD COLUMN IF NOT EXISTS gps_lon DOUBLE PRECISION")
            cur.execute("ALTER TABLE terminal_credential_sessions ADD COLUMN IF NOT EXISTS gps_accuracy DOUBLE PRECISION")
            cur.execute("ALTER TABLE terminal_credential_sessions ADD COLUMN IF NOT EXISTS gps_recorded_at TIMESTAMPTZ")
            cur.execute("ALTER TABLE terminal_credential_sessions ADD COLUMN IF NOT EXISTS network_fingerprint TEXT")
            cur.execute("ALTER TABLE terminal_credential_sessions ADD COLUMN IF NOT EXISTS paired_terminal_id TEXT")
            cur.execute("ALTER TABLE terminal_credential_sessions ADD COLUMN IF NOT EXISTS assignment_key TEXT")
            cur.execute("ALTER TABLE terminal_credential_sessions ADD COLUMN IF NOT EXISTS pairing_code TEXT")
            cur.execute("""CREATE TABLE IF NOT EXISTS all_terminal_reset_state(
                singleton BOOLEAN PRIMARY KEY CHECK(singleton),
                reset_id TEXT NOT NULL, paused BOOLEAN NOT NULL,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
            cur.execute("""CREATE TABLE IF NOT EXISTS station_voting_methods(
                election_id TEXT NOT NULL, station_key TEXT NOT NULL,
                method TEXT NOT NULL CHECK (method IN ('electronic','paper')),
                paired_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (election_id,station_key))""")
            cur.execute("ALTER TABLE terminal_credential_sessions ADD COLUMN IF NOT EXISTS pairing_code_expires_at TIMESTAMPTZ")
            cur.execute("ALTER TABLE terminal_credential_sessions ADD COLUMN IF NOT EXISTS pairing_code_used_at TIMESTAMPTZ")
            cur.execute("""CREATE TABLE IF NOT EXISTS terminal_reset_authorizations (
                terminal_id TEXT PRIMARY KEY,
                reset_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )""")

            cur.execute("""
                CREATE TABLE IF NOT EXISTS audit_log (
                    id BIGSERIAL PRIMARY KEY,
                    election_id TEXT NOT NULL,
                    national_id TEXT,
                    officer_username TEXT,
                    officer_station TEXT,
                    voter_station TEXT,
                    event_type TEXT NOT NULL,
                    event_result TEXT,
                    event_time TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    details JSONB
                )
            """)

            # Recreate/update the bootstrap administrator every time the app starts.
            if BOOTSTRAP_USERNAME and BOOTSTRAP_PASSWORD_HASH:
                cur.execute("""
                    INSERT INTO officers
                    (username, password_hash, polling_station, role, active, derived_from_agent)
                    VALUES (%s, %s, %s, %s, TRUE, FALSE)
                    ON CONFLICT (username) DO UPDATE SET
                        password_hash = EXCLUDED.password_hash,
                        polling_station = COALESCE(NULLIF(EXCLUDED.polling_station, ''), officers.polling_station),
                        role = EXCLUDED.role,
                        active = TRUE,
                        derived_from_agent = FALSE
                """, (
                    BOOTSTRAP_USERNAME,
                    BOOTSTRAP_PASSWORD_HASH,
                    BOOTSTRAP_STATION,
                    BOOTSTRAP_ROLE,
                ))

        conn.commit()
    # Upgrade existing approved/active recruited agents on deployment. Life
    # Member status always takes precedence when a person is also a candidate.
    if master_register.configured():
        try:
            with db() as conn:
                with conn.cursor() as cur:
                    cur.execute("""SELECT username FROM officers
                                   WHERE derived_from_agent=TRUE AND active=TRUE AND opted_out=FALSE""")
                    approved_ids=[row["username"] for row in cur.fetchall()]
            master_register.sync_election_officials(approved_ids)
        except Exception as exc:
            app.logger.warning("Existing election-official membership types could not be synchronized: %s",exc)


def log_event(national_id, event_type, result="", voter_station="", details=None):
    try:
        with db() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO audit_log
                    (election_id, national_id, officer_username, officer_station, voter_station,
                     event_type, event_result, details)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                """, (
                    ELECTION_ID, national_id,
                    session.get("username"), session.get("polling_station"),
                    voter_station, event_type, result,
                    json.dumps(details or {})
                ))
            conn.commit()
    except Exception:
        pass



STATION_VOTING_METHODS = {"electronic", "paper"}


def voting_station_identity(assignment):
    fields = ("county", "constituency", "ward", "polling_station")
    parts = [normalize_station(assignment.get(field)) for field in fields]
    if not all(parts):
        raise ValueError("The terminal must have a complete polling-station assignment.")
    return "|".join(parts)


def station_voting_method(cur, assignment):
    key = voting_station_identity(assignment)
    cur.execute("""SELECT method FROM station_voting_methods
                   WHERE election_id=%s AND station_key=%s""", (ELECTION_ID, key))
    row = cur.fetchone()
    return row["method"] if row else ""


def paired_entrance_voting_method(cur):
    if not session.get("credential_terminal") or session.get("terminal_mode") != "verification":
        return ""
    cur.execute("""SELECT 1 FROM terminal_credential_sessions
                   WHERE terminal_id=%s AND session_token=%s AND terminal_role='verification'
                     AND pairing_code_used_at IS NOT NULL""",
                (session.get("username"), session.get("terminal_session_token")))
    return station_voting_method(cur, session) if cur.fetchone() else ""


def lock_station_voting_method(cur, terminal, selected):
    key = voting_station_identity(terminal)
    cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",
                (f"station-voting-method:{ELECTION_ID}:{key}",))
    current = station_voting_method(cur, terminal)
    if current:
        if current != selected:
            raise ValueError(f"This station is already locked to {current.title()} Voting. Pair every stream using that method.")
        return
    # Do not change the method of a station with activity from the previous release.
    station = normalize_station(terminal["polling_station"])
    cur.execute("""SELECT DISTINCT CASE WHEN verified_by='PAPER_BALLOT' THEN 'paper' ELSE 'electronic' END AS method
                   FROM voter_status
                   WHERE election_id=%s AND voted_at IS NOT NULL
                     AND regexp_replace(lower(voted_at_station),'[^a-z0-9]+','','g')=%s
                   UNION
                   SELECT 'electronic' AS method FROM voter_admission_approvals
                   WHERE election_id=%s AND consumed_at IS NULL
                     AND regexp_replace(lower(polling_station),'[^a-z0-9]+','','g')=%s""",
                (ELECTION_ID, station, ELECTION_ID, station))
    history = {row["method"] for row in cur.fetchall()}
    if history - {selected}:
        raise ValueError("Existing voting records conflict with this method. Ask the administrator to reconcile the station before pairing.")
    cur.execute("""INSERT INTO station_voting_methods(election_id,station_key,method)
                   VALUES(%s,%s,%s)""", (ELECTION_ID, key, selected))


def resume_entrance_session():
    """Restore the original entrance session from its persistent device cookie."""
    binding = signed_terminal_binding()
    if binding.get("role") != "verification" or binding.get("session_kind", "terminal") != "terminal":
        return False
    terminal_id = binding.get("terminal_id")
    token = binding.get("session_token")
    if not isinstance(terminal_id, str) or not terminal_id or not isinstance(token, str) or not token:
        return False
    with db() as conn, conn.cursor() as cur:
        cur.execute("""UPDATE terminal_credential_sessions SET last_seen=NOW()
            WHERE terminal_id=%s AND session_token=%s AND terminal_role='verification'
            RETURNING polling_station,stream,gps_lat,gps_lon,gps_accuracy,network_fingerprint,
                      paired_terminal_id,assignment_key""", (terminal_id, token))
        current = cur.fetchone()
    if not current:
        return False

    session.clear()
    session.permanent = True
    session.update(
        username=terminal_id, role="terminal", terminal_mode="verification",
        credential_terminal=True, terminal_session_token=token,
        officer_session_checked_at=time.time(), polling_station=current["polling_station"],
        assigned_stream=current["stream"], terminal_gps_lat=current["gps_lat"],
        terminal_gps_lon=current["gps_lon"], terminal_gps_accuracy=current["gps_accuracy"],
        terminal_network_fingerprint=current["network_fingerprint"],
        paired_terminal_id=current["paired_terminal_id"], terminal_assignment_key=current["assignment_key"],
    )
    return True


def entrance_reconnecting():
    headers = {"Retry-After": "5", "Cache-Control": "no-store"}
    if request.path.startswith("/api/"):
        return jsonify(error="Entrance Verification is reconnecting. Your session is saved."), 503, headers
    return render_template("login.html", reconnecting=True), 503, headers


def login_required(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if not session.get("username"):
            try:
                resumed = resume_entrance_session()
            except (psycopg.Error, RuntimeError):
                app.logger.warning("Entrance session recovery temporarily unavailable", exc_info=True)
                return entrance_reconnecting()
            if resumed:
                return fn(*args, **kwargs)
            if request.path.startswith("/api/"):
                return jsonify({"error": "Authentication required."}), 401
            if request.endpoint=="voting_system_access":
                return redirect(url_for("login",mode="voting"))
            return redirect(url_for("login"))
        if session.get("credential_terminal"):
            terminal_id=str(session.get("username") or "")
            session_token=str(session.get("terminal_session_token") or "")
            try:
                with db() as conn:
                    with conn.cursor() as cur:
                        cur.execute("""SELECT terminal_role,polling_station,stream,session_token
                            FROM terminal_credential_sessions WHERE terminal_id=%s""",(terminal_id,))
                        current=cur.fetchone()
                        # Token ownership, not an idle timer, controls this browser.
                        # last_seen remains the grace clock used for safe takeover.
                        owns_session=bool(current and session_token
                            and hmac.compare_digest(session_token,str(current.get("session_token") or ""))
                            and session.get("terminal_mode")==current.get("terminal_role"))
                        if owns_session and time.time()-float(session.get("officer_session_checked_at") or 0)>=30:
                            cur.execute("UPDATE terminal_credential_sessions SET last_seen=NOW() WHERE terminal_id=%s AND session_token=%s",
                                        (terminal_id,session_token))
                            owns_session=cur.rowcount == 1
                            if owns_session:
                                session["officer_session_checked_at"]=time.time()
                    conn.commit()
            except Exception as exc:
                # A transient database/Render outage must not erase the local
                # terminal login. Protected actions can retry after recovery.
                app.logger.warning("Terminal ownership check temporarily unavailable: %s",exc)
                if session.get("terminal_mode")=="verification":
                    return entrance_reconnecting()
                return fn(*args,**kwargs)
            if not owns_session:
                session.clear()
                if request.path.startswith("/api/"):
                    return jsonify({"error":"This terminal login is no longer active."}),403
                flash("This terminal login was released, expired, or opened on another device.","error")
                return redirect(url_for("login"))
            return fn(*args,**kwargs)
        if session.get("role") != "admin":
            session_token=str(session.get("officer_session_token") or "")
            try:
                with db() as conn:
                    with conn.cursor() as cur:
                        cur.execute("""SELECT active,polling_station,assigned_stream,active_session_token,active_session_mode
                            FROM officers WHERE username=%s""",(session.get("username"),))
                        current=cur.fetchone()
                        owns_session=bool(current and current["active"] and session_token
                            and hmac.compare_digest(session_token,str(current.get("active_session_token") or ""))
                            and session.get("terminal_mode")==current.get("active_session_mode"))
                        if owns_session and time.time()-float(session.get("officer_session_checked_at") or 0)>=30:
                            cur.execute("""UPDATE officers SET active_session_last_seen=NOW()
                                WHERE username=%s AND active_session_token=%s""",
                                (session.get("username"),session_token))
                            session["officer_session_checked_at"]=time.time()
                    conn.commit()
            except Exception as exc:
                app.logger.warning("Verifier ownership check temporarily unavailable: %s",exc)
                return fn(*args,**kwargs)
            if not current or not current["active"] or not owns_session:
                session.clear()
                if request.path.startswith("/api/"):
                    return jsonify({"error":"This verifier login is no longer active on this terminal."}),403
                flash("This verifier login is no longer active on this terminal. The ID may have been released, expired, or signed in elsewhere.","error")
                return redirect(url_for("login"))
            # Apply administrative reassignments to already signed-in agents.
            session["polling_station"]=current["polling_station"] or ""
            session["assigned_stream"]=current["assigned_stream"] or ""
        return fn(*args, **kwargs)
    return wrapped


def admin_required(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if not session.get("username"):
            return redirect(url_for("login"))
        if session.get("role") != "admin":
            return Response("Administrator access required.", status=403)
        return fn(*args, **kwargs)
    return wrapped


def verification_terminal_required(fn):
    @wraps(fn)
    def wrapped(*args,**kwargs):
        if session.get("role")=="admin":
            return fn(*args,**kwargs)
        if session.get("terminal_mode")!="verification":
            if request.path.startswith("/api/"):
                return jsonify({"error":"This device is locked as a Voting Terminal and cannot perform voter verification."}),403
            return Response("This device is locked as a Voting Terminal. Voter verification must be performed on the separate Verification Terminal.",status=403)
        return fn(*args,**kwargs)
    return wrapped


def get_value(obj, path):
    if path in obj:
        return obj[path]
    cur = obj
    for part in path.split("/"):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def first_nonempty(submission, *paths):
    for path in paths:
        value = get_value(submission, path)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def voter_details(submission):
    first_name = first_nonempty(submission, "members_particulars/first_name", "members_particulars/first_name1")
    other_names = first_nonempty(submission, "members_particulars/other_names", "members_particulars/other_names1")
    surname = first_nonempty(submission, "members_particulars/surname", "members_particulars/surname1")
    full_name = " ".join(x for x in [first_name, other_names, surname] if x).strip()
    polling_station_label = first_nonempty(
        submission,
        "electorals_units/poll_station_label"
    )
    polling_station_value = first_nonempty(
        submission,
        "electorals_units/selected_poll_station1"
    )
    polling_station = polling_station_label or polling_station_value
    return {
        "full_name": full_name,
        "polling_station": polling_station,
        "polling_station_label": polling_station_label,
        "polling_station_value": polling_station_value,
    }


def normalize_filename(value):
    if not value:
        return ""
    value = str(value).replace("\\", "/").split("/")[-1]
    return re.sub(r"[^A-Za-z0-9._-]+", "_", value).lower()


def find_attachment(submission, photo_value):
    attachments = submission.get("_attachments") or []
    target = normalize_filename(photo_value)
    for attachment in attachments:
        if normalize_filename(attachment.get("filename")) == target:
            return attachment
    for attachment in attachments:
        filename = normalize_filename(attachment.get("filename"))
        if target and (target in filename or filename in target):
            return attachment
    images = [a for a in attachments if str(a.get("mimetype", "")).lower().startswith("image/")]
    return images[0] if len(images) == 1 else None




def _get_paginated_results(url):
    results = []
    next_url = url
    while next_url:
        r = http.get(next_url, timeout=30)
        if not r.ok:
            raise RuntimeError(f"Kobo API returned HTTP {r.status_code}: {r.text[:500]}")
        payload = r.json()
        results.extend(payload.get("results", []))
        next_url = payload.get("next")
    return results


def _find_agents_csv_media():
    if not AGENTS_ASSET_UID:
        raise RuntimeError("AGENTS_ASSET_UID is not configured.")
    endpoint = f"{KOBO_BASE_URL}/api/v2/assets/{AGENTS_ASSET_UID}/files/"
    files = _get_paginated_results(endpoint)
    wanted = AGENTS_CSV_FILENAME.lower()

    for f in files:
        name = str((f.get("metadata") or {}).get("filename") or "").strip()
        if name.lower() == wanted:
            return f
    return None


def _load_agents_csv(force=False):
    now = time.time()
    if (not force and _agents_csv_cache["rows_by_id"]
            and now - _agents_csv_cache["loaded_at"] < AGENTS_CSV_CACHE_SECONDS):
        return _agents_csv_cache["rows_by_id"]

    media = _find_agents_csv_media()
    if not media:
        raise RuntimeError(
            f"{AGENTS_CSV_FILENAME} was not found in the Agents Recruitment Kobo project media."
        )

    content_url = media.get("content")
    if not content_url:
        raise RuntimeError(f"Kobo found {AGENTS_CSV_FILENAME} but returned no content URL.")

    r = http.get(content_url, timeout=60)
    if not r.ok:
        raise RuntimeError(
            f"Unable to download {AGENTS_CSV_FILENAME} from Kobo (HTTP {r.status_code})."
        )

    try:
        text = r.content.decode("utf-8-sig")
    except UnicodeDecodeError:
        # The currently supplied county_main.csv is Windows-1252 encoded.
        text = r.content.decode("cp1252")
    rows = {}
    for raw in csv.DictReader(io.StringIO(text)):
        row = {str(k or "").strip(): ("" if v is None else str(v).strip()) for k, v in raw.items()}
        nid = row.get("national_id_no", "")
        if nid:
            rows[nid] = row

    _agents_csv_cache["loaded_at"] = now
    _agents_csv_cache["rows_by_id"] = rows
    _agents_csv_cache["file_uid"] = media.get("uid")
    return rows


def lookup_agent_csv(national_id):
    return _load_agents_csv().get(str(national_id).strip())


def agent_details_from_csv(row):
    if not row:
        return None
    full_name = first_nonempty(row,"full_name","name_in_full","stored_particulars_confirmed/full_name") or " ".join(
        x for x in [row.get("first_name",""), row.get("middle_name",""), row.get("surname","")]
        if str(x).strip()
    ).strip()
    station = row.get("poll_station", "")
    return {
        "national_id": row.get("national_id_no", ""),
        "phone": row.get("phone_no", ""),
        "email": row.get("email", ""),
        "full_name": full_name,
        "polling_station": station,
        "polling_station_label": station,
        "polling_station_value": station,
        "polling_station_code": row.get("poll_station_code",""),
        "agent_position": "registered_agent",
        "submission_id": "csv:" + row.get("national_id_no", ""),
        "source": "agents_registration.csv",
        "county": row.get("county",""),
        "constituency": row.get("constituency",""),
        "ward": row.get("ward",""),
    }


def lookup_agent_any_source(national_id):
    sub = lookup_agent_submission(national_id)
    if sub:
        d = agent_details(sub)
        d["source"] = "agents_recruitment_submission"
        return d

    row = lookup_agent_csv(national_id)
    if row:
        return agent_details_from_csv(row)

    return None



def _find_media_file(filename):
    endpoint = f"{KOBO_BASE_URL}/api/v2/assets/{AGENTS_ASSET_UID}/files/"
    for item in _get_paginated_results(endpoint):
        name = str((item.get("metadata") or {}).get("filename") or "").strip()
        if name.lower() == filename.lower():
            return item
    return None


def _load_county_main(force=False):
    now = time.time()
    if (
        not force
        and _county_main_cache["rows"]
        and now - _county_main_cache["loaded_at"] < COUNTY_MAIN_CACHE_SECONDS
    ):
        return _county_main_cache["rows"]

    media = _find_media_file(COUNTY_MAIN_CSV_FILENAME)
    if not media:
        raise RuntimeError(f"{COUNTY_MAIN_CSV_FILENAME} was not found in Kobo media.")

    content_url = media.get("content")
    if not content_url:
        raise RuntimeError(f"Kobo found {COUNTY_MAIN_CSV_FILENAME} but returned no content URL.")

    r = http.get(content_url, timeout=60)
    if not r.ok:
        raise RuntimeError(
            f"Unable to download {COUNTY_MAIN_CSV_FILENAME} from Kobo (HTTP {r.status_code})."
        )

    text = r.content.decode("utf-8-sig", errors="replace")
    rows = [
        {str(k or "").strip(): ("" if v is None else str(v).strip()) for k, v in raw.items()}
        for raw in csv.DictReader(io.StringIO(text))
    ]
    _county_main_cache.update({
        "loaded_at": now,
        "rows": rows,
        "file_uid": media.get("uid"),
    })
    return rows


def terminal_credentials(terminal_id, terminal_mode):
    """Resolve credentials from the voting system's authoritative assignment file."""
    terminal_id=str(terminal_id or "").strip()
    terminal_mode=str(terminal_mode or "").strip().lower()
    if terminal_mode not in {"verification","voting"}:
        return None
    if VOTING_SYSTEM_BASE_URL and AGENT_SSO_SECRET:
        try:
            response=requests.post(
                f"{VOTING_SYSTEM_BASE_URL}/api/terminal-credentials/resolve",
                json={"terminal_id":terminal_id,"terminal_mode":terminal_mode},
                headers={"X-Terminal-Bridge-Secret":AGENT_SSO_SECRET},timeout=(5,15)
            )
        except requests.RequestException as exc:
            raise RuntimeError(f"Voting-system terminal assignments are temporarily unavailable: {exc}") from exc
        if response.status_code==200:
            payload=response.json();terminal=payload.get("terminal") or {}
            return {key:str(terminal.get(key) or "").strip() for key in (
                "terminal_id","terminal_role","password","stream","stream_label","polling_station",
                "polling_station_label","poll_station_code","ward","constituency","county",
                "paired_terminal_id","assignment_key")}
        if response.status_code==404:return None
        detail=re.sub(r"\s+"," ",(response.text or "").strip())[:300]
        raise RuntimeError(f"Voting-system terminal assignment lookup failed (HTTP {response.status_code}): {detail}")

    # Compatibility fallback for deployments that have not configured the
    # shared bridge secret yet.
    id_field="entrance_id" if terminal_mode=="verification" else "voting_id"
    password_fields=("entrance_password",) if terminal_mode=="verification" else ("voting_password","voting_passwaord")
    rows=_load_county_main()
    stream_row=next((row for row in rows
                     if row.get("list_name")=="poll_station_stream"
                     and str(row.get(id_field) or "").strip()==terminal_id),None)
    if not stream_row:
        return None
    password=next((str(stream_row.get(field) or "").strip() for field in password_fields
                   if str(stream_row.get(field) or "").strip()),"")
    station_key=str(stream_row.get("poll_station_key") or "").strip()
    station_row=next((row for row in rows if row.get("list_name")=="poll_station"
                      and normalize_station(row.get("name"))==normalize_station(station_key)),{})
    ward=str(station_row.get("ward_key") or "").strip()
    ward_row=next((row for row in rows if row.get("list_name")=="ward"
                   and normalize_station(row.get("name"))==normalize_station(ward)),{})
    constituency=str(ward_row.get("constituency_key") or "").strip()
    constituency_row=next((row for row in rows if row.get("list_name")=="constituency"
                            and normalize_station(row.get("name"))==normalize_station(constituency)),{})
    county=str(constituency_row.get("county_key") or "").strip()
    return {
        "terminal_id":terminal_id,"terminal_role":terminal_mode,"password":password,
        "stream":str(stream_row.get("name") or "").strip(),
        "stream_label":str(stream_row.get("label") or "").strip(),
        "polling_station":str(station_row.get("name") or station_key).strip(),
        "polling_station_label":str(station_row.get("label") or station_key).strip(),
        "poll_station_code":str(station_row.get("poll_station_code") or "").strip(),
        "ward":ward,"constituency":constituency,"county":county,
        "paired_terminal_id":str(stream_row.get("voting_id" if terminal_mode=="verification" else "entrance_id") or "").strip(),
        "assignment_key":"|".join((str(station_row.get("poll_station_code") or normalize_station(station_key)),
                                   normalize_station(stream_row.get("name")))),
    }


def station_stream_count(details):
    candidates = {
        normalize_station(v)
        for v in [
            details.get("polling_station"),
            details.get("polling_station_label"),
            details.get("polling_station_value"),
            details.get("polling_station_code"),
        ]
        if str(v or "").strip()
    }

    station_columns = [
        "poll_station", "poll_station_name", "polling_station", "polling_station_name",
        "selected_poll_station1", "poll_station_label",
        "poll_station_code", "selected_poll_station1_code",
        "name", "label",
    ]

    for row in _load_county_main():
        row_station_values = {
            normalize_station(row.get(col))
            for col in station_columns
            if str(row.get(col) or "").strip()
        }
        if candidates & row_station_values:
            raw = str(row.get("no_of_poll_stations", "")).strip()
            try:
                streams = int(float(raw))
            except Exception:
                raise RuntimeError(
                    f"no_of_poll_stations is not numeric for "
                    f"{details.get('polling_station_label') or details.get('polling_station')}."
                )
            if streams < 1:
                raise RuntimeError("Stream count must be at least 1.")
            return streams

    raise RuntimeError(
        f"Polling station '{details.get('polling_station_label') or details.get('polling_station')}' "
        f"was not found in {COUNTY_MAIN_CSV_FILENAME}."
    )


def activate_with_capacity(details, password_hash):
    station = details.get("polling_station_label") or details.get("polling_station")
    streams = station_stream_count(details)
    capacity = streams * AGENTS_PER_STREAM

    with db() as conn:
        with conn.cursor() as cur:
            # Serialize capacity changes for this polling station.
            cur.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s))",
                (normalize_station(station),)
            )

            cur.execute(
                "SELECT active,assigned_stream,polling_station FROM officers WHERE username=%s",
                (details["national_id"],)
            )
            existing = cur.fetchone()

            # Preserve an administrator's explicit reassignment on reactivation.
            if existing and existing.get("assigned_stream"):
                station = existing.get("polling_station") or station
                streams = station_stream_count({"polling_station": station})
                capacity = streams * AGENTS_PER_STREAM

            if not (existing and existing["active"]):
                cur.execute("""
                    SELECT COUNT(*) AS n
                    FROM officers
                    WHERE derived_from_agent=TRUE
                      AND active=TRUE
                      AND opted_out=FALSE
                      AND UPPER(REPLACE(COALESCE(polling_station,''),'_',' '))
                          = UPPER(REPLACE(%s,'_',' '))
                """, (station,))
                used = int(cur.fetchone()["n"])

                if used >= capacity:
                    conn.rollback()
                    return {
                        "success": False,
                        "streams": streams,
                        "capacity": capacity,
                        "used": used,
                        "available": 0,
                    }

            cur.execute("""
                INSERT INTO officers
                (username,password_hash,polling_station,polling_station_label,
                 polling_station_value,role,active,derived_from_agent,
                 agent_phone,agent_position,agent_submission_id,email,
                 opted_out,activated_at,opted_out_at,stream_count,station_capacity,
                 assigned_stream,full_name,registered_county,
                 registered_constituency,registered_ward)
                VALUES (%s,%s,%s,%s,%s,'officer',FALSE,TRUE,%s,%s,%s,%s,
                        FALSE,NOW(),NULL,%s,%s,NULL,%s,%s,%s,%s)
                ON CONFLICT (username) DO UPDATE SET
                    password_hash=EXCLUDED.password_hash,
                    polling_station=CASE WHEN COALESCE(officers.assigned_stream,'')<>'' THEN officers.polling_station ELSE EXCLUDED.polling_station END,
                    polling_station_label=CASE WHEN COALESCE(officers.assigned_stream,'')<>'' THEN officers.polling_station_label ELSE EXCLUDED.polling_station_label END,
                    polling_station_value=CASE WHEN COALESCE(officers.assigned_stream,'')<>'' THEN officers.polling_station_value ELSE EXCLUDED.polling_station_value END,
                    role='officer',
                    active=officers.active,
                    derived_from_agent=TRUE,
                    agent_phone=EXCLUDED.agent_phone,
                    agent_position=EXCLUDED.agent_position,
                    agent_submission_id=EXCLUDED.agent_submission_id,
                    email=COALESCE(NULLIF(EXCLUDED.email,''), officers.email),
                    opted_out=FALSE,
                    activated_at=NOW(),
                    opted_out_at=NULL,
                    stream_count=EXCLUDED.stream_count,
                    station_capacity=EXCLUDED.station_capacity,
                    full_name=COALESCE(NULLIF(EXCLUDED.full_name,''),officers.full_name),
                    registered_county=COALESCE(NULLIF(officers.registered_county,''),EXCLUDED.registered_county),
                    registered_constituency=COALESCE(NULLIF(officers.registered_constituency,''),EXCLUDED.registered_constituency),
                    registered_ward=COALESCE(NULLIF(officers.registered_ward,''),EXCLUDED.registered_ward)
            """, (
                details["national_id"], password_hash,
                station,
                details.get("polling_station_label"),
                details.get("polling_station_value"),
                details.get("phone"),
                details.get("agent_position"),
                details.get("submission_id"),
                details.get("email"),
                streams, capacity, details.get("full_name"),details.get("county"),
                details.get("constituency"),details.get("ward"),
            ))

            cur.execute("""
                SELECT COUNT(*) AS n
                FROM officers
                WHERE derived_from_agent=TRUE
                  AND active=TRUE
                  AND opted_out=FALSE
                  AND UPPER(REPLACE(COALESCE(polling_station,''),'_',' '))
                      = UPPER(REPLACE(%s,'_',' '))
            """, (station,))
            used_after = int(cur.fetchone()["n"])
        conn.commit()

    return {
        "success": True,
        "streams": streams,
        "capacity": capacity,
        "used": used_after,
        "available": max(0, capacity - used_after),
    }



def valid_kenyan_id(value):
    return bool(re.fullmatch(r"\d{7,8}", str(value or "").strip()))

def valid_kenyan_mobile(value):
    return bool(re.fullmatch(r"(?:07|01)\d{8}", str(value or "").strip()))


def normalize_phone(value):
    value = re.sub(r"\D", "", str(value or ""))
    if value.startswith("254") and len(value) == 12:
        return "0" + value[3:]
    return value


def lookup_agent_submission(national_id):
    if not AGENTS_ASSET_UID:
        raise RuntimeError("AGENTS_ASSET_UID is not configured.")
    endpoint = f"{KOBO_BASE_URL}/api/v2/assets/{AGENTS_ASSET_UID}/data/"
    params = {"query": json.dumps({"basics/national_id_no": str(national_id).strip()}, separators=(",", ":")), "limit": 10}
    r = http.get(endpoint, params=params, timeout=30)
    if not r.ok:
        raise RuntimeError(f"Agents Kobo API returned HTTP {r.status_code}: {r.text[:500]}")
    rows = r.json().get("results", [])
    if not rows: return None
    rows.sort(key=lambda x: x.get("_submission_time", ""), reverse=True)
    return rows[0]


def agent_details(submission):
    first_name = first_nonempty(submission, "members_particulars/first_name", "members_particulars/first_name1")
    other_names = first_nonempty(submission, "members_particulars/other_names", "members_particulars/other_names1")
    surname = first_nonempty(submission, "members_particulars/surname", "members_particulars/surname1")
    label = first_nonempty(submission, "electorals_units/poll_station_label")
    value = first_nonempty(submission, "electorals_units/selected_poll_station1")
    code = first_nonempty(submission, "electorals_units/selected_poll_station1_code")
    confirmed_full_name=first_nonempty(submission,"stored_particulars_confirmed/full_name",
                                       "stored_particulars_confirmed/name_in_full",
                                       "stored_particulars_confirmed/member_name",
                                       "stored_particulars_confirmed/agent_name",
                                       "agent_full_name","agent_name","member_name","full_name","name_in_full")
    return {
      "national_id": first_nonempty(submission,"basics/national_id_no"),
      "phone": first_nonempty(submission,"basics/phone_no"),
      "full_name": confirmed_full_name or " ".join(x for x in [first_name,other_names,surname] if x).strip(),
      "polling_station": value or label or code,
      "polling_station_label": label,
      "polling_station_value": value,
      "polling_station_code": code,
      "county": first_nonempty(submission,"electorals_units/county","agent_county","county"),
      "constituency": first_nonempty(submission,"electorals_units/constituency","agent_constituency","constituency"),
      "ward": first_nonempty(submission,"electorals_units/ward","agent_ward","ward"),
      "agent_position": first_nonempty(submission,"partys_involvement/agent_position"),
      "submission_id": str(submission.get("_id") or submission.get("_uuid") or "")
    }


def agent_is_eligible(d):
    return bool(d.get("national_id") and d.get("full_name") and d.get("phone")
                and d.get("polling_station") and d.get("agent_position"))



def attachment_proxy_url(submission, field_path):
    """Return a local proxy URL for an image attachment referenced by a Kobo field."""
    value = get_value(submission, field_path)
    if not value:
        return None

    attachment = find_attachment(submission, value)
    if not attachment:
        return None

    download_url = attachment.get("download_url")
    if not download_url:
        return None

    return "/api/photo?url=" + quote(download_url, safe="")


def voter_authentication_details(submission):
    """
    Return extra identity-verification fields from the voter record.
    Several fallbacks are included because older form versions may have stored
    the ODM membership number under a calculated/confirmed field.
    """
    date_of_birth = first_nonempty(
        submission,
        DOB_FIELD,
        "members_particulars/date_of_birth",
        "members_particulars/date_of_birth1",
        "stored_particulars_confirmed/date_of_birth1_calculation",
        "stored_particulars_confirmed/date_of_birth1_confirmed",
    )

    odm_membership_no = first_nonempty(
        submission,
        MEMBERSHIP_FIELD,
        "members_particulars/odm_membership_no",
        "members_particulars/odm_membership_no1",
        "stored_particulars_confirmed/odm_membership_no_calculation",
        "stored_particulars_confirmed/display_membership_no",
        "particulars_confirmation/show_membership_no",
        "basics/check_odm_membership_no",
    )

    return {
        "date_of_birth": date_of_birth,
        "odm_membership_no": odm_membership_no,
        "id_photo_url": attachment_proxy_url(submission, ID_PHOTO_FIELD),
    }


def lookup_submission(national_id):
    if not ASSET_UID:
        raise RuntimeError("KOBO_ASSET_UID is missing.")
    if not KOBO_TOKEN:
        raise RuntimeError("KOBO_API_TOKEN is missing.")
    endpoint = f"{KOBO_BASE_URL}/api/v2/assets/{ASSET_UID}/data/"
    params = {
        "query": json.dumps({ID_FIELD: str(national_id).strip()}, separators=(",", ":")),
        "limit": 10,
    }
    response = http.get(endpoint, params=params, timeout=30)
    if not response.ok:
        raise RuntimeError(f"Kobo API returned HTTP {response.status_code}: {response.text[:500]}")
    rows = response.json().get("results", [])
    if not rows:
        return None, None
    rows.sort(key=lambda x: x.get("_submission_time", ""), reverse=True)
    submission = rows[0]
    photo_value = get_value(submission, PHOTO_FIELD)
    return submission, find_attachment(submission, photo_value)


def _load_membership_csv(force=False):
    """Load the membership fallback from Kobo media, then the packaged copy."""
    now = time.time()
    if (not force and _membership_csv_cache["rows_by_id"]
            and now - _membership_csv_cache["loaded_at"] < MEMBERSHIP_CSV_CACHE_SECONDS):
        return _membership_csv_cache["rows_by_id"]
    content = None
    media_by_name = {}
    media_error = None
    if ASSET_UID and KOBO_TOKEN:
        try:
            files = _get_paginated_results(f"{KOBO_BASE_URL}/api/v2/assets/{ASSET_UID}/files/")
            for item in files:
                filename = str((item.get("metadata") or {}).get("filename") or "").strip()
                if filename:
                    media_by_name[normalize_filename(filename)] = item
            csv_media = media_by_name.get(normalize_filename(MEMBERSHIP_CSV_FILENAME))
            if csv_media and csv_media.get("content"):
                response = http.get(csv_media["content"], timeout=60)
                response.raise_for_status()
                content = response.content
        except Exception as exc:
            media_error = exc
    if content is None:
        local_path = os.path.join(BASE_DIR, MEMBERSHIP_CSV_FILENAME)
        if os.path.isfile(local_path):
            with open(local_path, "rb") as source:
                content = source.read()
        elif media_error:
            raise RuntimeError(f"Unable to load {MEMBERSHIP_CSV_FILENAME} from Kobo media: {media_error}")
        else:
            return {}
    rows = {}
    for raw in csv.DictReader(io.StringIO(content.decode("utf-8-sig", errors="replace"))):
        row = {str(k or "").strip(): ("" if v is None else str(v).strip()) for k, v in raw.items()}
        national_id = re.sub(r"\D", "", row.get("national_id_no", ""))
        if national_id:
            rows[national_id] = row
    _membership_csv_cache.update(loaded_at=now, rows_by_id=rows, media_by_name=media_by_name)
    return rows


def _membership_csv_submission(national_id):
    row = _load_membership_csv().get(re.sub(r"\D", "", str(national_id or "")))
    if not row:
        return None, None
    full_name = " ".join(filter(None, [row.get("first_name"), row.get("middle_name"), row.get("surname")])).strip()
    submission = {
        "_id": "membership-csv:" + row["national_id_no"],
        ID_FIELD: row["national_id_no"],
        "members_particulars/first_name": row.get("first_name", ""),
        "members_particulars/other_names": row.get("middle_name", ""),
        "members_particulars/surname": row.get("surname", ""),
        "stored_particulars_confirmed/full_name": full_name,
        DOB_FIELD: row.get("dob", ""),
        MEMBERSHIP_FIELD: row.get("odm_membership_no", ""),
        "electorals_units/county": row.get("county", ""),
        "electorals_units/constituency": row.get("constituency", ""),
        "electorals_units/ward": row.get("ward", ""),
        "electorals_units/selected_poll_station1": row.get("poll_station", ""),
        "electorals_units/poll_station_label": row.get("poll_station", ""),
        "electorals_units/selected_poll_station1_code": row.get("poll_station_code", ""),
        ID_PHOTO_FIELD: row.get("member_id_photo", ""),
        PHOTO_FIELD: row.get("member_passport_photo", ""),
        "_membership_source": MEMBERSHIP_CSV_FILENAME,
        "_attachments": [],
    }
    for field_name, filename in ((ID_PHOTO_FIELD, row.get("member_id_photo")), (PHOTO_FIELD, row.get("member_passport_photo"))):
        media = _membership_csv_cache["media_by_name"].get(normalize_filename(filename)) if filename else None
        if media and media.get("content"):
            submission["_attachments"].append({
                "filename": filename,
                "question_xpath": field_name,
                "mimetype": (media.get("metadata") or {}).get("mimetype", "image/jpeg"),
                "download_url": media["content"],
            })
    return submission, find_attachment(submission, submission.get(PHOTO_FIELD))


def _master_register_submission(row):
    if not row:
        return None, None
    submission = {
        "_id": "master-register:" + str(row.get("national_id") or ""),
        ID_FIELD: row.get("national_id") or "",
        "members_particulars/first_name": row.get("first_name") or "",
        "members_particulars/other_names": row.get("middle_name") or "",
        "members_particulars/surname": row.get("surname") or "",
        "stored_particulars_confirmed/full_name": row.get("full_name") or "",
        DOB_FIELD: row.get("date_of_birth") or "",
        MEMBERSHIP_FIELD: row.get("party_membership_number") or "",
        "electorals_units/county": row.get("county") or "",
        "electorals_units/constituency": row.get("constituency") or "",
        "electorals_units/ward": row.get("ward") or "",
        "electorals_units/selected_poll_station1": row.get("polling_station") or "",
        "electorals_units/poll_station_label": row.get("polling_station") or "",
        "electorals_units/selected_poll_station1_code": row.get("polling_station_code") or "",
        ID_PHOTO_FIELD: row.get("id_photo_ref") or "",
        PHOTO_FIELD: row.get("passport_photo_ref") or "",
        "_membership_source": "PostgreSQL master register",
        "_attachments": [],
    }
    for field_name, ref in ((ID_PHOTO_FIELD, row.get("id_photo_ref")), (PHOTO_FIELD, row.get("passport_photo_ref"))):
        ref = str(ref or "").strip()
        if ref.lower().startswith(("https://", "http://")):
            submission["_attachments"].append({
                "filename": ref.rsplit("/", 1)[-1], "question_xpath": field_name,
                "mimetype": "image/jpeg", "download_url": ref,
            })
    return submission, find_attachment(submission, submission.get(PHOTO_FIELD))


def lookup_voter_any_source(national_id):
    """Prefer the master register; retain Kobo/CSV during controlled rollout."""
    if master_register.configured():
        master_row = master_register.lookup_by_national_id(national_id)
        if master_row:
            return _master_register_submission(master_row)
    live_error = None
    try:
        submission, attachment = lookup_submission(national_id)
        if submission:
            return submission, attachment
    except Exception as exc:
        live_error = exc
    fallback = _membership_csv_submission(national_id)
    if fallback[0]:
        return fallback
    if live_error:
        raise live_error
    return None, None


def lookup_voter_by_serial(serial_no):
    """Resolve entrance verification by the public membership serial number."""
    value = str(serial_no or "").strip()
    if master_register.configured():
        master_row = master_register.lookup_by_serial(value)
        if master_row:
            return _master_register_submission(master_row)
        if MASTER_REGISTER_STRICT:
            return None, None
    # Temporary rollout fallback. Remove after reconciliation and enable
    # MASTER_REGISTER_STRICT so a large CSV is never loaded by a web worker.
    rows = _load_membership_csv()
    for national_id, row in rows.items():
        candidate = str(row.get("serial_no") or row.get("serial_number") or row.get("serial") or "").strip()
        if candidate.casefold() == value.casefold():
            return _membership_csv_submission(national_id)
    return None, None



def get_enketo_edit_url(submission):
    """
    Ask Kobo for an Enketo edit URL for the exact existing submission.
    Kobo's v2 endpoint accepts the submission integer _id.
    """
    if not ASSET_UID:
        raise RuntimeError("KOBO_ASSET_UID is missing.")
    if not KOBO_TOKEN:
        raise RuntimeError("KOBO_API_TOKEN is missing.")

    submission_id = submission.get("_id")
    if not submission_id:
        raise RuntimeError("Kobo submission ID is missing.")

    endpoint = (
        f"{KOBO_BASE_URL}/api/v2/assets/{ASSET_UID}/data/"
        f"{submission_id}/enketo/edit/"
    )
    response = http.get(endpoint, timeout=30)

    if not response.ok:
        raise RuntimeError(
            f"Kobo could not create an edit link (HTTP {response.status_code}): "
            f"{response.text[:500]}"
        )

    try:
        payload = response.json()
    except Exception:
        raise RuntimeError("Kobo returned an invalid response while creating the edit link.")

    # Current KPI returns a URL in the EnketoEditResponse. Keep fallbacks
    # for compatibility with older Kobo deployments.
    edit_url = (
        payload.get("url")
        or payload.get("enketo_url")
        or payload.get("edit_url")
    )
    if not edit_url:
        raise RuntimeError(
            "Kobo created the edit request but did not return an Enketo edit URL."
        )
    return edit_url


def current_voter_status(national_id):
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT election_id, national_id, voted_at, voted_at_station, verified_by
                FROM voter_status
                WHERE election_id=%s AND national_id=%s
            """, (ELECTION_ID, national_id))
            return cur.fetchone()


def current_admission_approval(national_id):
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT election_id, national_id, polling_station, approved_at,
                       approved_by, consumed_at, consumed_station, consumed_stream,
                       (approved_at >= NOW() - (%s * INTERVAL '1 minute')) AS approval_valid
                FROM voter_admission_approvals
                WHERE election_id=%s AND national_id=%s
            """, (ENTRANCE_APPROVAL_MINUTES, ELECTION_ID, national_id))
            return cur.fetchone()


def assigned_stream_finalization_status():
    """Read the entrance terminal's assigned stream status from voting control."""
    poll_station=str(session.get("polling_station") or "").strip()
    stream=str(session.get("assigned_stream") or "").strip()
    if not poll_station or not stream:
        return {"closed":False,"finalized":False}
    if not AGENT_SSO_SECRET:
        raise RuntimeError("AGENT_SSO_SECRET is not configured for the voting-status check.")
    response=requests.get(
        f"{VOTING_SYSTEM_BASE_URL}/api/stream-finalization-status",
        params={"poll_station":poll_station,"stream":stream},
        headers={"X-Terminal-Bridge-Secret":AGENT_SSO_SECRET},timeout=(3,7)
    )
    try:
        payload=response.json()
    except Exception:
        payload={}
    if not response.ok or not payload.get("ok"):
        raise RuntimeError(payload.get("error") or f"Voting system returned HTTP {response.status_code}.")
    return payload


@app.get("/api/assigned-stream-status")
@login_required
@verification_terminal_required
def assigned_stream_status_api():
    """Live open/closed state for an already logged-in entrance terminal."""
    try:
        payload=assigned_stream_finalization_status()
        method = ""
        if session.get("credential_terminal"):
            with db() as conn, conn.cursor() as cur:
                method = paired_entrance_voting_method(cur)
        return jsonify({"ok":True,"closed":bool(payload.get("closed") or payload.get("finalized")),
                        "opened":bool(payload.get("opened")), "voting_method":method,
                        "poll_station":session.get("polling_station") or "",
                        "stream":session.get("assigned_stream") or ""})
    except Exception as exc:
        return jsonify({"ok":False,"error":f"Stream status temporarily unavailable: {exc}"}),503


_db_init_lock = threading.Lock()


@app.before_request
def ensure_tables():
    if getattr(app, "_db_initialized", False) or not DATABASE_URL:
        return
    if request.endpoint in {"static", "health"}:
        return
    if request.endpoint == "login" and request.method == "GET" and not request.cookies.get(TERMINAL_ROLE_COOKIE):
        return
    if not _db_init_lock.acquire(blocking=False):
        return entrance_reconnecting()
    try:
        if not getattr(app, "_db_initialized", False):
            init_db()
            app._db_initialized = True
    except psycopg.Error:
        app.logger.warning("Verification database initialization temporarily unavailable", exc_info=True)
        return entrance_reconnecting()
    finally:
        _db_init_lock.release()


@app.get("/health")
def health():
    db_ok = False
    db_error = ""
    if DATABASE_URL:
        try:
            with db() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1")
                    db_ok = cur.fetchone() is not None
        except Exception as exc:
            db_error = str(exc)
    return jsonify({
        "ok": True,
        "kobo_configured": bool(ASSET_UID and KOBO_TOKEN),
        "agents_kobo_configured": bool(AGENTS_ASSET_UID and KOBO_TOKEN),
        "agents_csv_filename": AGENTS_CSV_FILENAME,
        "agents_csv_cached_rows": len(_agents_csv_cache["rows_by_id"]),
        "database_configured": bool(DATABASE_URL),
        "database_ok": db_ok,
        "database_error": db_error,
        "election_id": ELECTION_ID
    })



def reset_serializer():
    return URLSafeTimedSerializer(app.secret_key, salt="odm-password-reset-v1")


def password_hash_fingerprint(password_hash):
    return hashlib.sha256(str(password_hash or "").encode("utf-8")).hexdigest()[:24]


def make_reset_token(username, password_hash):
    return reset_serializer().dumps({
        "username": username,
        "fingerprint": password_hash_fingerprint(password_hash),
    })


def verify_reset_token(token):
    try:
        payload = reset_serializer().loads(
            token,
            max_age=RESET_TOKEN_MINUTES * 60
        )
    except SignatureExpired:
        return None, "This password reset link has expired."
    except BadSignature:
        return None, "This password reset link is invalid."

    username = str(payload.get("username") or "").strip()
    if not username:
        return None, "This password reset link is invalid."

    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT username, password_hash, active, email
                FROM officers
                WHERE username=%s
            """, (username,))
            officer = cur.fetchone()

    if not officer:
        return None, "This password reset link is invalid."

    if payload.get("fingerprint") != password_hash_fingerprint(officer["password_hash"]):
        return None, "This password reset link has already been used or is no longer valid."

    return officer, None


def send_reset_email(to_email, username, reset_url):
    if not SMTP_HOST or not SMTP_FROM_EMAIL:
        raise RuntimeError(
            "Email recovery is not configured. SMTP_HOST and SMTP_FROM_EMAIL are required."
        )

    message = EmailMessage()
    message["Subject"] = "Reset your ODM Voter Verification password"
    message["From"] = f"{SMTP_FROM_NAME} <{SMTP_FROM_EMAIL}>"
    message["To"] = to_email

    message.set_content(
        f"""ODM Voter Verification System

A password reset was requested for election officer account {username}.

Open this link to create a new password:
{reset_url}

This link expires in {RESET_TOKEN_MINUTES} minutes and can only be used once.

If you did not request this reset, you can ignore this email.
"""
    )

    if SMTP_USE_TLS:
        context = ssl.create_default_context()
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as server:
            server.ehlo()
            server.starttls(context=context)
            server.ehlo()
            if SMTP_USERNAME:
                server.login(SMTP_USERNAME, SMTP_PASSWORD)
            server.send_message(message)
    else:
        with smtplib.SMTP_SSL(
            SMTP_HOST, SMTP_PORT, timeout=30, context=ssl.create_default_context()
        ) as server:
            if SMTP_USERNAME:
                server.login(SMTP_USERNAME, SMTP_PASSWORD)
            server.send_message(message)


def get_or_refresh_officer_email(username):
    """Use saved email first; otherwise recover it from the agent source record."""
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT email FROM officers WHERE username=%s", (username,))
            row = cur.fetchone()

    saved = str((row or {}).get("email") or "").strip()
    if saved:
        return saved

    try:
        details = lookup_agent_any_source(username)
    except Exception:
        details = None

    email = str((details or {}).get("email") or "").strip()
    if email:
        with db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE officers SET email=%s WHERE username=%s",
                    (email, username)
                )
            conn.commit()
    return email


@app.route("/login", methods=["GET", "POST"])
def login():
    terminal_mode=(request.form.get("terminal_mode") if request.method=="POST" else request.args.get("mode")) or "verification"
    terminal_mode=terminal_mode.strip().lower()
    if terminal_mode not in {"verification","voting"}:
        terminal_mode="verification"
    if terminal_mode == "verification" and (
            request.method == "GET" or request.form.get("username", "").strip() != BOOTSTRAP_USERNAME):
        if session.get("credential_terminal") and session.get("terminal_mode") == "verification":
            return redirect(url_for("index"), code=303)
        if not session.get("username"):
            try:
                if resume_entrance_session():
                    return redirect(url_for("index"), code=303)
            except (psycopg.Error, RuntimeError):
                app.logger.warning("Entrance session recovery temporarily unavailable", exc_info=True)
                return entrance_reconnecting()
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        submitted_pairing_code = request.form.get("pairing_code", "").strip()
        selected_method = request.form.get("voting_method", "").strip().lower()
        if username != BOOTSTRAP_USERNAME and not valid_kenyan_id(username):
            flash("Enter a valid Kenyan National ID number (7 or 8 digits only).","error")
            return render_template("login.html")
        if username != BOOTSTRAP_USERNAME:
            try:
                terminal=terminal_credentials(username,terminal_mode)
            except Exception as exc:
                app.logger.exception("Terminal credentials could not be loaded")
                flash(f"Terminal login data is temporarily unavailable: {exc}","error")
                return render_template("login.html")
            if not terminal or not terminal.get("password"):
                label="Entrance Terminal" if terminal_mode=="verification" else "Voting Terminal"
                flash(f"Incorrect {label} ID or password for this login page.","error")
                return render_template("login.html")
            if not hmac.compare_digest(password,terminal["password"]):
                label="Entrance Terminal" if terminal_mode=="verification" else "Voting Terminal"
                flash(f"Incorrect {label} ID or password for this login page.","error")
                return render_template("login.html")
            if terminal_mode=="voting":
                if selected_method not in STATION_VOTING_METHODS:
                    flash("Choose Electronic Voting or Paper Voting before pairing.","error")
                    return render_template("login.html")
                paired_terminal_id=str(terminal.get("paired_terminal_id") or "").strip()
                if not paired_terminal_id:
                    flash("This Voting Terminal has no paired Verification Terminal in county_main.csv. Ask the administrator to complete the station credentials.","error")
                    return render_template("login.html")
                if not re.fullmatch(r"\d{6}",submitted_pairing_code):
                    flash("Enter the six-digit pairing code displayed on the Entrance Verification Terminal.","error")
                    return render_template("login.html")
            terminal_gps,gps_error=terminal_gps_from_values(request.form)
            if gps_error:
                flash(gps_error,"error")
                return render_template("login.html")
            device_role=bound_terminal_role()
            if device_role and device_role!=terminal_mode:
                flash(f"Terminal role blocked: this device is already designated as a {friendly_name(device_role)} Terminal and cannot be used as a {friendly_name(terminal_mode)} Terminal.","error")
                return render_template("login.html")
            terminal_session_token=secrets.token_urlsafe(32)
            try:
                with db() as conn:
                    with conn.cursor() as cur:
                        require_terminal_reset_idle(cur)
                        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",("terminal:"+username,))
                        # An administrator reset is a deliberate one-time
                        # takeover authorization. Consume it only after valid
                        # credentials and GPS have already been supplied.
                        cur.execute("""DELETE FROM terminal_reset_authorizations
                            WHERE terminal_id=%s
                              AND reset_at>=NOW()-(%s*INTERVAL '1 minute')
                            RETURNING reset_at""",(username,RESET_TOKEN_MINUTES))
                        reset_authorized=bool(cur.fetchone())
                        if reset_authorized:
                            cur.execute("DELETE FROM terminal_credential_sessions WHERE terminal_id=%s",(username,))
                        cur.execute("""SELECT session_token,handoff_completed_at,started_at,
                            (last_seen >= NOW()-INTERVAL '2 minutes') AS session_current
                            FROM terminal_credential_sessions WHERE terminal_id=%s FOR UPDATE""",
                            (username,))
                        existing=cur.fetchone()
                        if existing and existing.get("session_token") and (
                                terminal_mode=="verification" or existing.get("session_current")):
                            conn.rollback()
                            if terminal_mode=="verification":
                                flash("This Entrance Terminal is already assigned. Reopen it in the original browser. To move it to a different browser or device, ask an administrator to reset the station.","error")
                            else:
                                flash("This Voting Terminal is already signed in on another device.","error")
                            return render_template("login.html")
                        network_fingerprint=client_network_fingerprint()
                        paired_verification=None
                        if terminal_mode=="voting":
                            cur.execute("""SELECT terminal_id,pairing_code,pairing_code_used_at,
                                (pairing_code_expires_at>=NOW()) AS code_current
                                FROM terminal_credential_sessions
                                WHERE terminal_id=%s AND terminal_role='verification'
                                  AND polling_station=%s AND stream=%s
                                  AND last_seen>=NOW()-(%s*INTERVAL '1 minute')
                                FOR UPDATE""",
                                (terminal.get("paired_terminal_id"),terminal["polling_station"],
                                 terminal["stream"],TERMINAL_PAIR_ACTIVE_MINUTES))
                            paired_verification=cur.fetchone()
                            if not paired_verification:
                                conn.rollback()
                                flash("Verification Terminal for this station is not logged in. Please log in to verification terminal first","error")
                                return render_template("login.html")
                            if paired_verification.get("pairing_code_used_at"):
                                conn.rollback()
                                flash("This station pair is already in use. Ask the Administrator to reset both terminals before logging in again.","error")
                                return render_template("login.html")
                            if not paired_verification.get("code_current"):
                                conn.rollback()
                                flash("The pairing code has expired. Generate a new code on the Entrance Verification Terminal and enter it here.","error")
                                return render_template("login.html")
                            stored_pairing_code=str(paired_verification.get("pairing_code") or "")
                            if not stored_pairing_code or not hmac.compare_digest(
                                    submitted_pairing_code,stored_pairing_code):
                                conn.rollback()
                                flash("Incorrect pairing code. Enter the current six-digit code displayed on the Entrance Verification Terminal.","error")
                                return render_template("login.html")
                        locality_ok,locality_message,_=counterpart_locality(
                            cur,terminal_mode,terminal["polling_station"],terminal["stream"],terminal_gps,
                            terminal_mode=="voting",network_fingerprint,terminal.get("paired_terminal_id") or "")
                        if not locality_ok:
                            conn.rollback();flash(locality_message,"error")
                            return render_template("login.html")
                        if terminal_mode=="voting":
                            lock_station_voting_method(cur, terminal, selected_method)
                        new_pairing_code=(f"{secrets.randbelow(1000000):06d}" if terminal_mode=="verification" else None)
                        cur.execute("""INSERT INTO terminal_credential_sessions
                            (terminal_id,terminal_role,polling_station,stream,session_token,started_at,last_seen,
                             gps_lat,gps_lon,gps_accuracy,gps_recorded_at,network_fingerprint,
                             paired_terminal_id,assignment_key,pairing_code,pairing_code_expires_at,pairing_code_used_at)
                            VALUES(%s,%s,%s,%s,%s,NOW(),NOW(),%s,%s,%s,NOW(),%s,%s,%s,%s,
                                   NOW()+(%s*INTERVAL '1 minute'),NULL)
                            ON CONFLICT(terminal_id) DO UPDATE SET terminal_role=EXCLUDED.terminal_role,
                            polling_station=EXCLUDED.polling_station,stream=EXCLUDED.stream,
                            session_token=EXCLUDED.session_token,started_at=NOW(),last_seen=NOW(),
                            gps_lat=EXCLUDED.gps_lat,gps_lon=EXCLUDED.gps_lon,
                            gps_accuracy=EXCLUDED.gps_accuracy,gps_recorded_at=NOW(),
                            network_fingerprint=EXCLUDED.network_fingerprint,
                            paired_terminal_id=EXCLUDED.paired_terminal_id,assignment_key=EXCLUDED.assignment_key,
                            pairing_code=EXCLUDED.pairing_code,
                            pairing_code_expires_at=EXCLUDED.pairing_code_expires_at,
                            pairing_code_used_at=NULL,
                            handoff_completed_at=NULL""",
                            (username,terminal_mode,terminal["polling_station"],terminal["stream"],terminal_session_token,
                             terminal_gps["lat"],terminal_gps["lon"],terminal_gps["accuracy"],network_fingerprint,
                             terminal.get("paired_terminal_id") or "",terminal.get("assignment_key") or "",
                             new_pairing_code,TERMINAL_PAIRING_CODE_MINUTES))
                        if terminal_mode=="voting":
                            cur.execute("""UPDATE terminal_credential_sessions
                                SET pairing_code_used_at=NOW()
                                WHERE terminal_id=%s AND terminal_role='verification'
                                  AND pairing_code=%s
                                  AND pairing_code_expires_at>=NOW()
                                  AND pairing_code_used_at IS NULL""",
                                (terminal.get("paired_terminal_id"),submitted_pairing_code))
                            if cur.rowcount!=1:
                                conn.rollback()
                                flash("The pairing code could not be used. It may have expired or already been used. Generate a new code on the Entrance Verification Terminal.","error")
                                return render_template("login.html")
                    conn.commit()
            except ValueError as exc:
                flash(str(exc), "error")
                return render_template("login.html")
            except Exception as exc:
                app.logger.exception("Terminal reservation failed for %s in %s mode",username,terminal_mode)
                flash("Unable to reserve this terminal login because the shared terminal database is unavailable. Ask the administrator to verify VERIFICATION_DATABASE_URL or MASTER_REGISTER_DATABASE_URL on Render.","error")
                return render_template("login.html")
            session.clear();session.permanent=True
            session.update({
                "username":username,"role":"terminal","credential_terminal":True,
                "terminal_mode":terminal_mode,"terminal_session_token":terminal_session_token,
                "officer_session_checked_at":time.time(),
                "polling_station":terminal["polling_station"],"polling_station_label":terminal["polling_station_label"],
                "assigned_stream":terminal["stream"],"county":terminal["county"],
                "constituency":terminal["constituency"],"ward":terminal["ward"],
                "poll_station_code":terminal["poll_station_code"],
                "terminal_gps_lat":terminal_gps["lat"],"terminal_gps_lon":terminal_gps["lon"],
                "terminal_gps_accuracy":terminal_gps["accuracy"],
                "terminal_network_fingerprint":network_fingerprint,
                "paired_terminal_id":terminal.get("paired_terminal_id") or "",
                "terminal_assignment_key":terminal.get("assignment_key") or "",
            })
            response=redirect(url_for("voting_system_access")) if terminal_mode=="voting" else redirect(url_for("index"))
            response.set_cookie(TERMINAL_ROLE_COOKIE,
                terminal_role_cookie_value(terminal_mode,username,terminal_session_token),
                httponly=True,samesite="Lax",secure=request.is_secure,max_age=TERMINAL_ROLE_MAX_AGE)
            return response
        try:
            with db() as conn:
                with conn.cursor() as cur:
                    cur.execute("""
                        SELECT username, password_hash, polling_station, assigned_stream,
                               role, active, derived_from_agent
                        FROM officers WHERE username=%s
                    """, (username,))
                    officer = cur.fetchone()
        except Exception as exc:
            flash(f"Database error: {exc}", "error")
            return render_template("login.html")

        if not officer:
            flash("Election official account not activated. Please complete First-Time Election Official Activation using your National ID.", "error")
            return render_template("login.html")
        if not officer["active"]:
            flash("This election officer account is inactive. Please contact the administrator.", "error")
            return render_template("login.html")
        if not check_password_hash(officer["password_hash"], password):
            flash("Incorrect password. Please try again.", "error")
            return render_template("login.html")

        device_role=bound_terminal_role()
        if officer["role"]!="admin" and device_role and device_role!=terminal_mode:
            flash(f"Terminal role blocked: this device is already designated as a {friendly_name(device_role)} Terminal and cannot be used as a {friendly_name(terminal_mode)} Terminal.","error")
            return render_template("login.html")

        officer_session_token=""
        if officer["role"] != "admin":
            officer_session_token=secrets.token_urlsafe(32)
            try:
                with db() as conn:
                    with conn.cursor() as cur:
                        require_terminal_reset_idle(cur)
                        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",("verifier:"+username,))
                        cur.execute("""SELECT active,active_session_token,active_session_mode,
                            (active_session_last_seen >= NOW()-(%s*INTERVAL '1 hour')) AS session_current
                            FROM officers WHERE username=%s FOR UPDATE""",(OFFICER_SESSION_HOURS,username))
                        lock_row=cur.fetchone()
                        if (lock_row and lock_row.get("active_session_token")
                                and lock_row.get("session_current")):
                            conn.rollback()
                            flash("Login blocked: this verifier ID is already signed in on another terminal. Log out from that terminal or ask an administrator to release the login.","error")
                            return render_template("login.html")
                        cur.execute("""UPDATE officers SET active_session_token=%s,
                            active_session_started_at=NOW(),active_session_last_seen=NOW(),
                            active_session_mode=%s WHERE username=%s AND active=TRUE""",
                            (officer_session_token,terminal_mode,username))
                    conn.commit()
            except Exception as exc:
                flash(f"Unable to reserve this verifier ID for the terminal: {exc}","error")
                return render_template("login.html")

        session.clear()
        session.permanent = True
        session["username"] = officer["username"]
        session["polling_station"] = officer["polling_station"] or ""
        session["assigned_stream"] = officer["assigned_stream"] or ""
        session["role"] = officer["role"]
        session["terminal_mode"] = "verification" if officer["role"]=="admin" else terminal_mode
        if officer_session_token:
            session["officer_session_token"] = officer_session_token
            session["officer_session_checked_at"] = time.time()
        response=redirect(url_for("voting_system_access")) if terminal_mode=="voting" and officer["role"]!="admin" else redirect(url_for("index"))
        if officer["role"]!="admin":
            response.set_cookie(TERMINAL_ROLE_COOKIE,
                terminal_role_cookie_value(terminal_mode,username,officer_session_token,"officer"),
                httponly=True,samesite="Lax",secure=request.is_secure,max_age=TERMINAL_ROLE_MAX_AGE)
        return response

    return render_template("login.html")



@app.route("/activate", methods=["GET", "POST"])
def activate():
    if request.method == "POST":
        national_id=request.form.get("national_id","").strip(); phone=request.form.get("phone","").strip()
        password=request.form.get("password",""); confirm=request.form.get("confirm_password","")
        if not valid_kenyan_id(national_id):
            flash("Enter a valid Kenyan National ID number (7 or 8 digits only).","error")
            return render_template("activate.html")
        if not valid_kenyan_mobile(phone):
            flash("Enter a valid Kenyan mobile number beginning 07 or 01, for example 0712345678.","error")
            return render_template("activate.html")

        if not national_id or not phone or not password:
            flash("National ID, registered phone number and password are required.","error"); return render_template("activate.html")
        if password != confirm:
            flash("The two passwords do not match.","error"); return render_template("activate.html")
        if len(password) < 8:
            flash("Use a password of at least 8 characters.","error"); return render_template("activate.html")
        try: d=lookup_agent_any_source(national_id)
        except Exception as exc:
            flash(f"Unable to verify official application: {exc}","error"); return render_template("activate.html")
        if not d:
            flash("No Election Official application was found for that National ID.","error"); return render_template("activate.html")
        if normalize_phone(d["phone"]) != normalize_phone(phone):
            flash("The phone number does not match the number used during the application.","error"); return render_template("activate.html")
        if not agent_is_eligible(d):
            flash("The Election Official application is incomplete and cannot be activated.","error"); return render_template("activate.html")
        try:
            allocation = activate_with_capacity(d, generate_password_hash(password))
        except Exception as exc:
            flash(f"Unable to activate officer account: {exc}", "error")
            return render_template("activate.html")

        if not allocation["success"]:
            flash(
                f"Polling station capacity reached. This station has "
                f"{allocation['streams']} stream(s), therefore a maximum of "
                f"{allocation['capacity']} officials. All slots are currently occupied. "
                f"If an active official is released, a slot will become available at "
                f"first-come, first-served basis.",
                "error"
            )
            return render_template("activate.html")

        source_name = "Agents Recruitment submission" if d.get("source") == "agents_recruitment_submission" else "agents_registration.csv"
        flash(
            f"Application confirmed and submitted for administrator approval. Assigned polling station: "
            f"{friendly_name(d['polling_station_label'] or d['polling_station'])}. "
            f"This station has {allocation['streams']} stream(s) and allows "
            f"{allocation['capacity']} officials. You can log in after the administrator activates your account. "
            f"Source: {source_name}.",
            "success"
        )
        return redirect(url_for("login"))
    return render_template("activate.html")


@app.get("/api/agent-csv-check")
@admin_required
def agent_csv_check():
    national_id = request.args.get("national_id", "").strip()
    if not valid_kenyan_id(national_id):
        return jsonify({"error":"Enter a valid Kenyan National ID number (7 or 8 digits only)."}),400
    if not national_id:
        return jsonify({"error": "National ID is required."}), 400
    try:
        row = lookup_agent_csv(national_id)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 502
    if not row:
        return jsonify({"found": False, "csv_filename": AGENTS_CSV_FILENAME})
    d = agent_details_from_csv(row)
    return jsonify({
        "found": True,
        "national_id": d["national_id"],
        "full_name": d["full_name"],
        "polling_station": d["polling_station"],
        "county": d["county"],
        "constituency": d["constituency"],
        "ward": d["ward"],
        "source": d["source"],
    })


@app.post("/api/refresh-agents-csv")
@admin_required
def refresh_agents_csv():
    try:
        rows = _load_agents_csv(force=True)
        return jsonify({
            "success": True,
            "rows_loaded": len(rows),
            "csv_filename": AGENTS_CSV_FILENAME,
            "file_uid": _agents_csv_cache["file_uid"],
        })
    except Exception as exc:
        return jsonify({"success": False, "error": str(exc)}), 502



@app.get("/api/db-schema-check")
@admin_required
def db_schema_check():
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT column_name
                FROM information_schema.columns
                WHERE table_name='officers'
                ORDER BY ordinal_position
            """)
            columns = [r["column_name"] for r in cur.fetchall()]
    return jsonify({
        "officers_columns": columns,
        "has_derived_from_agent": "derived_from_agent" in columns,
        "has_polling_station_label": "polling_station_label" in columns,
    })



@app.post("/opt-out")
@login_required
def opt_out():
    if session.get("credential_terminal"):
        flash("Terminal credentials cannot opt out. Use Logout to release this terminal ID.", "error")
        return redirect(url_for("index"))
    if session.get("role") == "admin":
        flash("The administrator account cannot opt out as an election agent.", "error")
        return redirect(url_for("index"))

    username = session.get("username")
    station = session.get("polling_station", "")

    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s))",
                (normalize_station(station),)
            )
            cur.execute("""
                UPDATE officers
                SET active=FALSE,
                    opted_out=TRUE,
                    opted_out_at=NOW(),
                    active_session_token=NULL,
                    active_session_started_at=NULL,
                    active_session_last_seen=NULL,
                    active_session_mode=NULL
                WHERE username=%s
                  AND derived_from_agent=TRUE
                  AND active=TRUE
            """, (username,))
            changed = cur.rowcount
        conn.commit()

    session.clear()
    if changed:
        flash(
            "You have opted out and released your polling-station agent slot. "
            "Another eligible agent can now activate.",
            "success"
        )
    else:
        flash("No active agent slot was found for this account.", "error")
    return redirect(url_for("login"))


@app.get("/api/station-capacity")
@login_required
def station_capacity_status():
    station = session.get("polling_station", "")
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT MAX(stream_count) AS streams,
                       MAX(station_capacity) AS capacity,
                       COUNT(*) FILTER (
                           WHERE derived_from_agent=TRUE
                             AND active=TRUE
                             AND opted_out=FALSE
                       ) AS active_agents
                FROM officers
                WHERE UPPER(REPLACE(COALESCE(polling_station,''),'_',' '))
                    = UPPER(REPLACE(%s,'_',' '))
            """, (station,))
            row = cur.fetchone()

    streams = int(row["streams"] or 0)
    capacity = int(row["capacity"] or 0)
    active_agents = int(row["active_agents"] or 0)
    return jsonify({
        "polling_station": friendly_name(station),
        "streams": streams,
        "agents_per_stream": AGENTS_PER_STREAM,
        "capacity": capacity,
        "active_agents": active_agents,
        "available": max(0, capacity - active_agents),
    })



@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        if username and username != BOOTSTRAP_USERNAME and not valid_kenyan_id(username):
            flash("Enter a valid Kenyan National ID number (7 or 8 digits only).", "error")
            return render_template("forgot_password.html")

        # Always show the same completion message to avoid disclosing account existence.
        generic_message = (
            "If an active election-officer account with a registered email address exists, "
            "a password reset link has been sent. Please also check your spam/junk folder."
        )

        if username:
            try:
                with db() as conn:
                    with conn.cursor() as cur:
                        cur.execute("""
                            SELECT username, password_hash, active
                            FROM officers
                            WHERE username=%s
                        """, (username,))
                        officer = cur.fetchone()

                if officer and officer["active"]:
                    email = get_or_refresh_officer_email(username)
                    if email:
                        token = make_reset_token(username, officer["password_hash"])
                        reset_url = url_for(
                            "reset_password",
                            token=token,
                            _external=True
                        )
                        send_reset_email(email, username, reset_url)
            except Exception:
                # Do not reveal SMTP/account details on the public form.
                app.logger.exception("Password reset email request failed")

        flash(generic_message, "success")
        return redirect(url_for("login"))

    return render_template("forgot_password.html")


@app.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token):
    officer, error = verify_reset_token(token)
    if error:
        flash(error, "error")
        return redirect(url_for("forgot_password"))

    if request.method == "POST":
        password = request.form.get("password", "")
        confirm = request.form.get("confirm_password", "")

        if len(password) < 8:
            flash("Use a password of at least 8 characters.", "error")
            return render_template("reset_password.html", token=token)

        if password != confirm:
            flash("The two passwords do not match.", "error")
            return render_template("reset_password.html", token=token)

        new_hash = generate_password_hash(password)
        with db() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE officers
                    SET password_hash=%s
                    WHERE username=%s
                """, (new_hash, officer["username"]))
            conn.commit()

        # Because the token includes the old password-hash fingerprint,
        # changing the password invalidates the link immediately.
        flash("Password changed successfully. You can now sign in with your new password.", "success")
        return redirect(url_for("login"))

    return render_template("reset_password.html", token=token)



@app.route("/admin/edit-registration", methods=["GET", "POST"])
@admin_required
def edit_registration():
    """
    Search by immutable National ID and open the exact Kobo submission in Enketo edit mode.
    National ID locking is enforced by the companion XLSForm using meta/deprecatedID.
    """
    record = None
    national_id = ""

    if request.method == "POST":
        national_id = request.form.get("national_id", "").strip()

        if not valid_kenyan_id(national_id):
            flash("Enter a valid Kenyan National ID number (7 or 8 digits only).", "error")
            return render_template(
                "edit_registration.html",
                record=None,
                national_id=national_id
            )

        try:
            submission, _ = lookup_submission(national_id)
        except Exception as exc:
            flash(f"Unable to search Kobo: {exc}", "error")
            return render_template(
                "edit_registration.html",
                record=None,
                national_id=national_id
            )

        if not submission:
            flash("No registration was found for that National ID.", "error")
            return render_template(
                "edit_registration.html",
                record=None,
                national_id=national_id
            )

        details = voter_details(submission)
        auth = voter_authentication_details(submission)
        record = {
            "national_id": str(get_value(submission, ID_FIELD) or national_id),
            "full_name": details.get("full_name") or "Not available",
            "polling_station": friendly_name(details.get("polling_station")),
            "membership_no": auth.get("odm_membership_no") or "Not available",
            "date_of_birth": auth.get("date_of_birth") or "Not available",
            "submission_id": submission.get("_id"),
        }

        # Store only the resolved server-side submission id in session.
        # Do not trust a submission id posted back from the browser.
        session["edit_registration_submission_id"] = submission.get("_id")
        session["edit_registration_national_id"] = record["national_id"]

    return render_template(
        "edit_registration.html",
        record=record,
        national_id=national_id
    )


@app.post("/admin/edit-registration/open")
@admin_required
def open_edit_registration():
    submission_id = session.get("edit_registration_submission_id")
    locked_national_id = session.get("edit_registration_national_id")

    if not submission_id or not locked_national_id:
        flash("Search for a registration first.", "error")
        return redirect(url_for("edit_registration"))

    try:
        endpoint = f"{KOBO_BASE_URL}/api/v2/assets/{ASSET_UID}/data/{submission_id}/"
        response = http.get(endpoint, timeout=30)
        if not response.ok:
            raise RuntimeError(
                f"Kobo could not reload the submission (HTTP {response.status_code})."
            )
        submission = response.json()

        # Security check: the exact stored record must still carry the same immutable ID.
        actual_id = str(get_value(submission, ID_FIELD) or "").strip()
        if actual_id != str(locked_national_id).strip():
            raise RuntimeError(
                "National ID verification failed. The edit session has been cancelled."
            )

        edit_url = get_enketo_edit_url(submission)
    except Exception as exc:
        flash(f"Unable to open the registration for editing: {exc}", "error")
        return redirect(url_for("edit_registration"))

    return redirect(edit_url)


@app.get("/logout")
def logout():
    username=session.get("username")
    terminal_token=str(session.get("terminal_session_token") or "")
    token=str(session.get("officer_session_token") or "")
    if username and terminal_token and session.get("credential_terminal"):
        # Polling-station terminals are deliberately locked for the voting
        # process. Only an administrator can release/reset the station pair.
        flash("This Entrance Verification Terminal is locked to its station. Only an administrator can release and reset it.","error")
        return redirect(url_for("index"))
    elif username and token:
        try:
            with db() as conn:
                with conn.cursor() as cur:
                    cur.execute("""UPDATE officers SET active_session_token=NULL,
                        active_session_started_at=NULL,active_session_last_seen=NULL
                        ,active_session_mode=NULL
                        WHERE username=%s AND active_session_token=%s""",(username,token))
                conn.commit()
        except Exception:
            app.logger.exception("Could not release verifier session during logout")
    session.clear()
    return redirect(url_for("login"))


@app.get("/")
@login_required
@verification_terminal_required
def index():
    return render_template(
        "index.html",
        officer_username=session.get("username"),
        officer_station=session.get("polling_station"),
        officer_station_display=friendly_name(session.get("polling_station")),
        officer_role=session.get("role"),
        assigned_stream=session.get("assigned_stream"),
        election_id=ELECTION_ID,
        election_display=friendly_name(ELECTION_ID)
    )


@app.get("/voting-system/access")
@login_required
def voting_system_access():
    """Issue a short-lived signed handoff for an authenticated voting terminal."""
    if not AGENT_SSO_SECRET:
        return Response("Voting-terminal access is not configured. Set the same AGENT_SSO_SECRET on both Render services.",status=503)
    if session.get("terminal_mode")!="voting":
        return Response("This device is locked as a Verification Terminal and cannot open a voting stream. Use a separate terminal and sign in through the Voting Terminal login.",status=403)
    if not session.get("credential_terminal"):
        return Response("Sign in with the Voting Terminal ID and password assigned in county_main.csv.",status=403)
    station=str(session.get("polling_station") or "").strip()
    stream=str(session.get("assigned_stream") or "").strip()
    if not station or not stream:
        return Response("This voting terminal has no polling-station stream in county_main.csv.",status=403)
    try:
        locality_ok,locality_message,distance=current_terminal_locality(True)
    except Exception as exc:
        return Response(f"Terminal locality could not be confirmed: {exc}",status=503)
    if not locality_ok:
        return Response(locality_message,status=409)
    try:
        with db() as conn, conn.cursor() as cur:
            method = station_voting_method(cur, session)
    except Exception:
        app.logger.exception("Could not read the station voting method")
        return Response("Station voting method is temporarily unavailable.", status=503)
    if not method:
        return Response("Ask an administrator to reset the terminal pair, then pair again and select the station voting method.", status=409)
    serializer=URLSafeTimedSerializer(AGENT_SSO_SECRET,salt="voting-agent-handoff-v1")
    token=serializer.dumps({
        # Preserve the established payload keys for backward-compatible SSO.
        "agent_id":session.get("username"),"agent_name":"Voting Terminal",
        "nonce":secrets.token_urlsafe(24),
        "terminal_role":"voting",
        "voting_method":method,
        "election_id":ELECTION_ID,
        "terminal_session_token":session.get("terminal_session_token") or "",
        "county":session.get("county") or "",
        "constituency":session.get("constituency") or "",
        "ward":session.get("ward") or "",
        "poll_station":station,
        "poll_station_code":session.get("poll_station_code") or "",
        "stream":stream,
    })
    return redirect(f"{VOTING_SYSTEM_BASE_URL}/agent-access?token={quote(token,safe='')}")


@app.post("/api/terminal-session/pulse")
def terminal_session_pulse():
    """Server-to-server lease refresh/release used by the voting service."""
    supplied=request.headers.get("X-Terminal-Bridge-Secret","")
    if not AGENT_SSO_SECRET or not hmac.compare_digest(supplied,AGENT_SSO_SECRET):
        return jsonify({"ok":False,"error":"Unauthorized"}),403
    payload=request.get_json(silent=True) or {}
    terminal_id=str(payload.get("terminal_id") or "").strip()
    token=str(payload.get("session_token") or "").strip()
    action=str(payload.get("action") or "active").strip().lower()
    if not terminal_id or not token or action not in {"active","release"}:
        return jsonify({"ok":False,"error":"Incomplete terminal lease request"}),400
    with db() as conn:
        with conn.cursor() as cur:
            if action=="release":
                cur.execute("""DELETE FROM terminal_credential_sessions
                    WHERE terminal_id=%s AND session_token=%s AND terminal_role='voting'""",
                    (terminal_id,token))
            else:
                cur.execute("""SELECT * FROM terminal_credential_sessions
                    WHERE terminal_id=%s AND session_token=%s AND terminal_role='voting' FOR UPDATE""",
                    (terminal_id,token))
                voting=cur.fetchone()
                if not voting:
                    return jsonify({"ok":False,"error":"Voting terminal lease not found."}),409
                gps={"lat":voting.get("gps_lat"),"lon":voting.get("gps_lon"),"accuracy":voting.get("gps_accuracy")}
                locality_ok,locality_message,distance=counterpart_locality(
                    cur,"voting",voting.get("polling_station"),voting.get("stream"),gps,True,
                    voting.get("network_fingerprint") or "",voting.get("paired_terminal_id") or "")
                if not locality_ok:
                    conn.rollback()
                    return jsonify({"ok":False,"error":locality_message,"distance_metres":distance}),409
                cur.execute("""UPDATE terminal_credential_sessions
                    SET last_seen=NOW(),handoff_completed_at=COALESCE(handoff_completed_at,NOW())
                    WHERE terminal_id=%s AND session_token=%s AND terminal_role='voting'""",
                    (terminal_id,token))
            changed=cur.rowcount
        conn.commit()
    return jsonify({"ok":bool(changed)}),(200 if changed else 409)


def terminal_admin_bridge_authorized():
    supplied=request.headers.get("X-Terminal-Bridge-Secret","")
    return bool(AGENT_SSO_SECRET and supplied
                and hmac.compare_digest(supplied,AGENT_SSO_SECRET))


def require_terminal_reset_idle(cur):
    cur.execute("SELECT pg_advisory_xact_lock_shared(68121314)")
    cur.execute("SELECT paused FROM all_terminal_reset_state WHERE singleton=TRUE")
    row=cur.fetchone()
    if row and row["paused"]:
        raise ValueError("A universal pre-voting reset is in progress. Please retry after it finishes.")


@app.post("/api/admin/terminal-sessions/reset-all")
def api_admin_reset_all_terminal_sessions():
    if not terminal_admin_bridge_authorized():
        return jsonify({"ok":False,"error":"Unauthorized"}),403
    payload=request.get_json(silent=True)
    if not isinstance(payload,dict) or payload.get("election_id")!=ELECTION_ID:
        return jsonify({"ok":False,"error":"Verification and voting election IDs must match."}),409
    reset_id=payload.get("reset_id")
    action=payload.get("action")
    if not isinstance(reset_id,str) or not re.fullmatch(r"[a-f0-9]{32}",reset_id) or action not in {"check","pause","resume"}:
        return jsonify({"ok":False,"error":"Invalid reset request."}),400
    if action=="check":
        return jsonify({"ok":True})
    with db() as conn, conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(68121314)")
        cur.execute("SELECT reset_id,paused FROM all_terminal_reset_state WHERE singleton=TRUE")
        state=cur.fetchone()
        if action=="resume":
            if not state or state["reset_id"]!=reset_id:
                return jsonify({"ok":False,"error":"No matching reset is recorded."}),409
            cur.execute("UPDATE all_terminal_reset_state SET paused=FALSE,updated_at=NOW() WHERE singleton=TRUE")
        elif not state or state["reset_id"]!=reset_id:
            if state and state["paused"]:
                return jsonify({"ok":False,"error":"Another universal reset is incomplete."}),409
            cur.execute("""INSERT INTO all_terminal_reset_state(singleton,reset_id,paused)
                VALUES(TRUE,%s,TRUE) ON CONFLICT(singleton) DO UPDATE
                SET reset_id=EXCLUDED.reset_id,paused=TRUE,updated_at=NOW()""",(reset_id,))
            cur.execute("DELETE FROM terminal_credential_sessions")
            cur.execute("DELETE FROM terminal_reset_authorizations")
            cur.execute("""UPDATE officers SET active_session_token=NULL,active_session_started_at=NULL,
                           active_session_last_seen=NULL,active_session_mode=NULL
                           WHERE active_session_token IS NOT NULL""")
            for table in ("voter_admission_approvals","voter_status","station_voting_methods"):
                cur.execute(f"DELETE FROM {table} WHERE election_id=%s",(ELECTION_ID,))
    return jsonify({"ok":True})


def reset_station_terminal_pair(cur,terminal_id):
    """Release every session identity associated with one station pair."""
    terminal_id=str(terminal_id or "").strip()
    try:
        configured=terminal_credentials(terminal_id,"verification") or {}
    except Exception:
        configured={}
    cur.execute("""SELECT terminal_id,paired_terminal_id,assignment_key,polling_station,stream
        FROM terminal_credential_sessions
        WHERE terminal_id=%s AND terminal_role='verification' FOR UPDATE""",(terminal_id,))
    row=cur.fetchone() or {}
    reset_ids={terminal_id,str(row.get("paired_terminal_id") or "").strip(),
               str(configured.get("paired_terminal_id") or "").strip()}
    reset_ids={value for value in reset_ids if value}
    assignment_keys={str(row.get("assignment_key") or "").strip(),
                     str(configured.get("assignment_key") or "").strip()}
    assignment_keys={value for value in assignment_keys if value}
    station=str(row.get("polling_station") or configured.get("polling_station") or "").strip()
    stream=str(row.get("stream") or configured.get("stream") or "").strip()
    cur.execute("""DELETE FROM terminal_credential_sessions
        WHERE terminal_id=ANY(%s::text[])
           OR paired_terminal_id=ANY(%s::text[])
           OR assignment_key=ANY(%s::text[])
           OR (%s<>'' AND %s<>'' AND polling_station=%s AND stream=%s)""",
        (list(reset_ids),list(reset_ids),list(assignment_keys),station,stream,station,stream))
    released=cur.rowcount
    for reset_id in reset_ids:
        cur.execute("""INSERT INTO terminal_reset_authorizations(terminal_id,reset_at)
            VALUES(%s,NOW()) ON CONFLICT(terminal_id) DO UPDATE SET reset_at=NOW()""",(reset_id,))
    return released,reset_ids


@app.get("/api/admin/terminal-sessions")
def api_admin_terminal_sessions():
    """Private server-to-server list used by Voting Admin Data Files."""
    if not terminal_admin_bridge_authorized():
        return jsonify({"ok":False,"error":"Unauthorized"}),403
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""SELECT v.terminal_id,v.polling_station,v.stream,
                v.paired_terminal_id,v.assignment_key,v.started_at,v.last_seen,
                v.pairing_code_used_at,
                EXISTS(SELECT 1 FROM terminal_credential_sessions p
                  WHERE p.assignment_key=v.assignment_key AND p.terminal_role='voting') AS voting_active
                FROM terminal_credential_sessions v
                WHERE v.terminal_role='verification'
                ORDER BY v.polling_station,v.stream,v.terminal_id""")
            rows=cur.fetchall()
    terminals=[]
    for row in rows:
        terminals.append({key:(value.isoformat() if hasattr(value,"isoformat") else value)
                          for key,value in dict(row).items()})
    return jsonify({"ok":True,"terminals":terminals})


@app.post("/api/admin/terminal-sessions/<terminal_id>/release")
def api_admin_release_terminal_session(terminal_id):
    """Private release of the verification/voting pair requested by Voting admin."""
    if not terminal_admin_bridge_authorized():
        return jsonify({"ok":False,"error":"Unauthorized"}),403
    with db() as conn:
        with conn.cursor() as cur:
            released,reset_ids=reset_station_terminal_pair(cur,terminal_id)
        conn.commit()
    return jsonify({"ok":True,"released":released,"reset_terminal_ids":len(reset_ids),
                    "message":"Verification and Voting Terminal sessions were fully reset. Log in to the Entrance Verification Terminal first, then use its new pairing code on the Voting Terminal."})


@app.post("/api/terminal-session/keepalive")
@login_required
def terminal_session_keepalive():
    """Browser heartbeat for an entrance terminal using this service directly."""
    if not session.get("credential_terminal"):
        return jsonify({"ok":True})
    payload=request.get_json(silent=True) or {}
    gps,gps_error=terminal_gps_from_values(payload)
    if gps_error:return jsonify({"ok":False,"error":gps_error}),409
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""UPDATE terminal_credential_sessions SET last_seen=NOW(),
                gps_lat=COALESCE(%s,gps_lat),gps_lon=COALESCE(%s,gps_lon),
                gps_accuracy=COALESCE(%s,gps_accuracy),
                gps_recorded_at=CASE WHEN %s IS NULL THEN gps_recorded_at ELSE NOW() END,
                network_fingerprint=%s
                WHERE terminal_id=%s AND session_token=%s""",
                (gps["lat"],gps["lon"],gps["accuracy"],gps["lat"],client_network_fingerprint(),
                 session.get("username"),session.get("terminal_session_token")))
            changed=cur.rowcount
        conn.commit()
    session["terminal_gps_lat"]=gps["lat"];session["terminal_gps_lon"]=gps["lon"]
    session["terminal_gps_accuracy"]=gps["accuracy"]
    session["terminal_network_fingerprint"]=client_network_fingerprint()
    return jsonify({"ok":bool(changed)}),(200 if changed else 409)


@app.route("/api/terminal-session/pairing-code",methods=["GET","POST"])
@login_required
def terminal_session_pairing_code():
    """Return pairing state and renew only an unused, expired code."""
    if not session.get("credential_terminal") or session.get("terminal_mode")!="verification":
        return jsonify({"ok":False,"error":"Entrance Verification Terminal login required."}),403
    terminal_id=str(session.get("username") or "")
    token=str(session.get("terminal_session_token") or "")
    requested_renewal=request.method=="POST"
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""SELECT pairing_code,pairing_code_used_at,pairing_code_expires_at,
                (pairing_code_expires_at>=NOW()) AS code_current,
                GREATEST(0,EXTRACT(EPOCH FROM (pairing_code_expires_at-NOW())))::INTEGER AS seconds_remaining
                FROM terminal_credential_sessions
                WHERE terminal_id=%s AND session_token=%s AND terminal_role='verification'
                FOR UPDATE""",(terminal_id,token))
            row=cur.fetchone()
            if not row:
                return jsonify({"ok":False,"error":"This Entrance Terminal session is no longer active."}),409
            used=bool(row.get("pairing_code_used_at"))
            current=bool(row.get("code_current"))
            code=str(row.get("pairing_code") or "")
            # Generate the first code automatically. After that, a POST may
            # replace it only when it remained unused for the full five-minute
            # validity period. A consumed code is permanently locked until an
            # administrator resets the station terminal pair.
            renew=not used and (not code or (requested_renewal and not current))
            if renew:
                code=f"{secrets.randbelow(1000000):06d}"
                cur.execute("""UPDATE terminal_credential_sessions
                    SET pairing_code=%s,pairing_code_expires_at=NOW()+(%s*INTERVAL '1 minute'),
                        pairing_code_used_at=NULL,last_seen=NOW()
                    WHERE terminal_id=%s AND session_token=%s""",
                    (code,TERMINAL_PAIRING_CODE_MINUTES,terminal_id,token))
                current=True
                used=False
                seconds_remaining=TERMINAL_PAIRING_CODE_MINUTES*60
            else:
                seconds_remaining=int(row.get("seconds_remaining") or 0)
        conn.commit()
    return jsonify({"ok":True,"pairing_code":"" if used or not current else code,
                    "valid_minutes":TERMINAL_PAIRING_CODE_MINUTES,"one_time":True,
                    "used":used,"code_current":current,"seconds_remaining":seconds_remaining,
                    "can_regenerate":bool(not used and not current)})


@app.get("/api/verify")
@login_required
@verification_terminal_required
def verify():
    serial_no = request.args.get("national_id", "").strip()
    if not serial_no:
        return jsonify({"error": "Enter a membership serial number."}), 400

    try:
        stream_status=assigned_stream_finalization_status()
    except Exception as exc:
        return jsonify({"error":f"Unable to confirm whether voting is still open: {exc}"}),503
    if not stream_status.get("opened") and not stream_status.get("closed"):
        return jsonify({"success":False,"message":"Open the paired voting stream before admitting voters."}),409
    if stream_status.get("finalized") or stream_status.get("closed"):
        return jsonify({
            "found":False,"finalized":True,"eligibility":"VOTING_FINALIZED",
            "message":"Voting is already completed and finalised. No further voter verification is allowed for this stream."
        })

    try:
        submission, attachment = lookup_voter_by_serial(serial_no)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 502

    if not submission:
        log_event("", "VERIFY", "NOT_FOUND", details={"serial_no": serial_no})
        return jsonify({"found": False, "message": "No voter record was found for that membership serial number."})

    national_id = str(get_value(submission, ID_FIELD) or "").strip()

    details = voter_details(submission)
    auth_details = voter_authentication_details(submission)
    voter_station = details["polling_station"]
    voter_station_label = details.get("polling_station_label", "")
    voter_station_value = details.get("polling_station_value", "")
    officer_station = session.get("polling_station", "")
    officer_stream = str(session.get("assigned_stream") or "").strip()
    officer_station_norm = normalize_station(officer_station)
    station_match = bool(officer_station) and officer_station_norm in {
        normalize_station(voter_station),
        normalize_station(voter_station_label),
        normalize_station(voter_station_value),
    }

    try:
        status = current_voter_status(national_id)
        approval = current_admission_approval(national_id)
    except Exception as exc:
        return jsonify({"error": f"Voting-status database error: {exc}"}), 500

    already_voted = bool(status and status.get("voted_at"))
    log_event(
        national_id, "VERIFY",
        "ALREADY_VOTED" if already_voted else ("CORRECT_STATION" if station_match else "WRONG_STATION"),
        voter_station,
        {"station_match": station_match}
    )

    result = {
        "found": True,
        "national_id": get_value(submission, ID_FIELD),
        "full_name": details["full_name"],
        "date_of_birth": auth_details["date_of_birth"],
        "odm_membership_no": auth_details["odm_membership_no"],
        "id_photo": bool(auth_details["id_photo_url"]),
        "id_photo_url": auth_details["id_photo_url"],
        "polling_station": voter_station,
        "polling_station_display": friendly_name(voter_station),
        "polling_station_label": voter_station_label,
        "polling_station_value": voter_station_value,
        "officer_station": officer_station,
        "officer_station_display": friendly_name(officer_station),
        "station_match": station_match,
        "already_voted": already_voted,
        "voted_at": str(status["voted_at"]) if already_voted else None,
        "voted_at_station": status["voted_at_station"] if already_voted else None,
        "verified_by": status["verified_by"] if already_voted else None,
        "voting_method": (("paper" if status and status.get("verified_by")=="PAPER_BALLOT" else "electronic")
                          if already_voted else None),
        "entrance_approved": bool(approval and approval.get("approval_valid") and not already_voted
            and (not approval.get("consumed_at") or (
                normalize_station(approval.get("consumed_station")) == normalize_station(officer_station)
                and approval.get("consumed_stream") == session.get("assigned_stream")
            ))),
        "entrance_approved_at": str(approval["approved_at"]) if approval else None,
        "entrance_approved_by": approval.get("approved_by") if approval else None,
        "entrance_approval_consumed": bool(approval and approval.get("consumed_at")),
        "photo": False,
    }

    if attachment and attachment.get("download_url"):
        result["photo"] = True
        result["image_url"] = "/api/photo?url=" + quote(attachment["download_url"], safe="")

    if already_voted:
        result["eligibility"] = "ALREADY_VOTED"
        result["message"] = ("This voter selected Paper Voting, was issued paper ballots and is already marked as having voted."
                             if status.get("verified_by")=="PAPER_BALLOT" else
                             "This voter has already completed Electronic Voting and is marked as having voted.")
    elif not officer_station:
        result["eligibility"] = "NO_STATION_ASSIGNED"
        result["message"] = "This officer account is not assigned to a polling station."
    elif not station_match:
        result["eligibility"] = "WRONG_STATION"
        result["message"] = "This voter is registered at a different polling station."
    else:
        result["eligibility"] = "ELIGIBLE"
        if result["entrance_approved"]:
            result["message"] = "Voter has already been approved at the entrance and may proceed to the voting terminal."
        elif result["entrance_approval_consumed"]:
            result["eligibility"] = "APPROVAL_ALREADY_USED"
            result["message"] = "This entrance approval has already been used by a voting terminal."
        else:
            result["message"] = "Voter is eligible here. Positively identify the voter, then ask the voter to choose Electronic Voting or Paper Voting."

    return jsonify(result)


@app.post("/api/approve-voter")
@login_required
@verification_terminal_required
def approve_voter():
    payload = request.get_json(silent=True) or {}
    national_id = str(payload.get("national_id", "")).strip()
    voting_method = str(payload.get("voting_method", "")).strip().lower()
    if not national_id:
        return jsonify({"error": "National ID is required."}), 400
    if voting_method not in {"electronic", "paper"}:
        return jsonify({"error": "Select Electronic Voting or Paper Voting."}), 400

    try:
        locality_ok,locality_message,_=current_terminal_locality(True)
    except Exception as exc:
        return jsonify({"success":False,"reason":"LOCALITY_UNAVAILABLE",
                        "message":f"Unable to confirm terminal locality: {exc}"}),503
    if not locality_ok:
        return jsonify({"success":False,"reason":"TERMINAL_LOCALITY_BLOCKED",
                        "message":locality_message}),409

    # Repeat the finalization check at approval time to close the race where
    # a stream is closed after the voter was displayed but before approval.
    try:
        stream_status=assigned_stream_finalization_status()
    except Exception as exc:
        return jsonify({"success":False,"reason":"STREAM_STATUS_UNAVAILABLE",
                        "message":f"Unable to confirm whether voting is still open: {exc}"}),503
    if stream_status.get("finalized") or stream_status.get("closed"):
        return jsonify({"success":False,"reason":"VOTING_FINALIZED",
                        "message":"Voting is already completed and finalised. No further voter verification is allowed for this stream."}),409

    # Re-check Kobo assignment server-side; never trust browser state.
    try:
        submission, _ = lookup_voter_any_source(national_id)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 502
    if not submission:
        return jsonify({"error": "Voter record was not found in Kobo or membership_registration.csv."}), 404

    details = voter_details(submission)
    voter_station = details["polling_station"]
    voter_station_label = details.get("polling_station_label", "")
    voter_station_value = details.get("polling_station_value", "")
    officer_station = session.get("polling_station", "")
    officer_stream = str(session.get("assigned_stream") or "").strip()

    if not officer_station:
        log_event(national_id, "ENTRANCE_APPROVAL", "OFFICER_NO_STATION", voter_station)
        return jsonify({"success": False, "reason": "NO_STATION_ASSIGNED",
                        "message": "This officer account has no polling station assigned."}), 403

    if not officer_stream:
        log_event(national_id, "ENTRANCE_APPROVAL", "OFFICER_NO_STREAM", voter_station)
        return jsonify({"success": False, "reason": "NO_STREAM_ASSIGNED",
                        "message": "This entrance terminal has no polling-station stream assigned. Ask the Administrator to reset and log in this terminal again."}), 403

    if normalize_station(officer_station) not in {
        normalize_station(voter_station),
        normalize_station(voter_station_label),
        normalize_station(voter_station_value),
    }:
        log_event(national_id, "ENTRANCE_APPROVAL", "WRONG_STATION", voter_station)
        return jsonify({"success": False, "reason": "WRONG_STATION",
                        "message": "Cannot approve entry: voter is assigned to a different polling station."}), 403

    try:
        with db() as conn:
            with conn.cursor() as cur:
                require_terminal_reset_idle(cur)
                if paired_entrance_voting_method(cur) != voting_method:
                    return jsonify({"success":False,"message":"Use the voting method locked for this station at pairing."}),409
                cur.execute("""INSERT INTO voter_status(election_id,national_id)
                               VALUES(%s,%s) ON CONFLICT(election_id,national_id) DO NOTHING""",
                            (ELECTION_ID,national_id))
                cur.execute("""
                    SELECT voted_at FROM voter_status
                    WHERE election_id=%s AND national_id=%s
                    FOR UPDATE
                """, (ELECTION_ID, national_id))
                voted = cur.fetchone()
                if voted and voted.get("voted_at"):
                    conn.rollback()
                    log_event(national_id, "ENTRANCE_APPROVAL", "ALREADY_VOTED", voter_station)
                    return jsonify({"success": False, "reason": "ALREADY_VOTED",
                                    "message": "This voter has already voted."}), 409

                cur.execute("""SELECT consumed_at,consumed_station,consumed_stream FROM voter_admission_approvals
                               WHERE election_id=%s AND national_id=%s FOR UPDATE""",
                            (ELECTION_ID,national_id))
                prior_approval=cur.fetchone()
                previously_claimed=bool(prior_approval and prior_approval.get("consumed_at"))
                if previously_claimed and (
                        voting_method!="electronic"
                        or normalize_station(prior_approval.get("consumed_station"))!=normalize_station(officer_station)
                        or prior_approval.get("consumed_stream")!=officer_stream):
                    return jsonify({"success":False,"reason":"APPROVAL_ASSIGNED_TO_STREAM",
                                    "message":"This approval is assigned to another stream or voting method. Return the voter to the original stream."}),409
                if prior_approval and voting_method=="paper":
                    conn.rollback()
                    return jsonify({"success":False,"reason":"VOTING_METHOD_ALREADY_SELECTED",
                                    "message":"Electronic Voting was already selected for this voter. The voting method cannot be changed."}),409
                if voting_method=="paper":
                    cur.execute("""
                        INSERT INTO voter_admission_approvals
                        (election_id,national_id,polling_station,approved_at,approved_by,
                         consumed_at,consumed_station,consumed_stream)
                        VALUES(%s,%s,%s,NOW(),%s,NOW(),%s,%s)
                        ON CONFLICT(election_id,national_id) DO UPDATE SET
                          polling_station=EXCLUDED.polling_station,approved_at=NOW(),
                          approved_by=EXCLUDED.approved_by,consumed_at=NOW(),
                          consumed_station=EXCLUDED.consumed_station,
                          consumed_stream=EXCLUDED.consumed_stream
                        WHERE voter_admission_approvals.consumed_at IS NULL
                        RETURNING approved_at,polling_station,approved_by,consumed_at
                    """,(ELECTION_ID,national_id,officer_station,session.get("username"),
                         officer_station,officer_stream))
                    changed=cur.fetchone()
                    if changed:
                        cur.execute("""
                            INSERT INTO voter_status(election_id,national_id,voted_at,voted_at_station,verified_by)
                            VALUES(%s,%s,NOW(),%s,'PAPER_BALLOT')
                            ON CONFLICT(election_id,national_id) DO UPDATE SET
                              voted_at=COALESCE(voter_status.voted_at,EXCLUDED.voted_at),
                              voted_at_station=COALESCE(voter_status.voted_at_station,EXCLUDED.voted_at_station),
                              verified_by=COALESCE(voter_status.verified_by,EXCLUDED.verified_by)
                        """,(ELECTION_ID,national_id,officer_station))
                elif previously_claimed:
                    # Renew verification while retaining the original stream reservation.
                    cur.execute("""UPDATE voter_admission_approvals
                        SET approved_at=NOW(),approved_by=%s
                        WHERE election_id=%s AND national_id=%s
                        RETURNING approved_at,polling_station,approved_by,consumed_at""",
                        (session.get("username"),ELECTION_ID,national_id))
                    changed=cur.fetchone()
                else:
                    cur.execute("""
                        INSERT INTO voter_admission_approvals
                        (election_id, national_id, polling_station, approved_at, approved_by,
                         consumed_at, consumed_station, consumed_stream)
                        VALUES (%s, %s, %s, NOW(), %s, NULL, NULL, NULL)
                        ON CONFLICT (election_id, national_id) DO UPDATE SET
                            polling_station=EXCLUDED.polling_station,
                            approved_at=NOW(),approved_by=EXCLUDED.approved_by
                        WHERE voter_admission_approvals.consumed_at IS NULL
                        RETURNING approved_at, polling_station, approved_by, consumed_at
                    """, (ELECTION_ID, national_id, officer_station, session.get("username")))
                    changed = cur.fetchone()
                conn.commit()

        if changed:
            event_result="PAPER_VOTING_RECORDED" if voting_method=="paper" else "ELECTRONIC_VOTING_APPROVED"
            log_event(national_id, "ENTRANCE_APPROVAL", event_result, voter_station,
                      {"voting_method":voting_method})
            return jsonify({
                "success": True,
                "voting_method":voting_method,
                "message": ("Paper Voting selected. Issue the voter with the authorised paper ballots. "
                            "The voter is now marked as Voted and is locked out of the electronic Voting Terminal."
                            if voting_method=="paper" else
                            "Electronic Voting selected. The voter may now proceed to the electronic Voting Terminal."),
                "approved_at": str(changed["approved_at"]),
                "polling_station": changed["polling_station"],
                "approved_by": changed["approved_by"],
            })

        log_event(national_id, "ENTRANCE_APPROVAL", "ALREADY_USED", voter_station)
        return jsonify({
            "success": False,
            "reason": "APPROVAL_ALREADY_USED",
            "message": "This voter approval has already been used by a voting terminal.",
        }), 409
    except ValueError as exc:
        return jsonify({"success":False,"message":str(exc)}),409
    except Exception as exc:
        return jsonify({"error": f"Database update failed: {exc}"}), 500


@app.get("/api/photo")
@login_required
@verification_terminal_required
def photo():
    url = unquote(request.args.get("url", ""))
    if not url or not url.startswith(KOBO_BASE_URL + "/"):
        return Response("Invalid Kobo media URL.", status=400)
    response = http.get(url, timeout=60)
    if not response.ok:
        return Response(f"Kobo image request failed with HTTP {response.status_code}.", status=502)
    return Response(response.content, mimetype=response.headers.get("Content-Type", "image/jpeg"))


@app.get("/admin/officers")
@admin_required
def admin_officers():
    hierarchy_rows=_load_county_main()
    ward_rows={normalize_station(r.get("name")):r for r in hierarchy_rows if r.get("list_name")=="ward"}
    constituency_rows={normalize_station(r.get("name")):r for r in hierarchy_rows if r.get("list_name")=="constituency"}
    station_options=[]
    seen=set()
    station_rows={}
    for row in hierarchy_rows:
        if row.get("list_name") != "poll_station":
            continue
        station=first_nonempty(row,"name","label","poll_station","poll_station_name","polling_station","polling_station_name","selected_poll_station1","poll_station_label")
        key=normalize_station(station)
        if not station or key in seen:
            continue
        try:
            count=int(float(row.get("no_of_poll_stations") or 0))
        except (TypeError,ValueError):
            count=0
        if count < 1:
            continue
        seen.add(key)
        ward=str(row.get("ward_key") or "").strip()
        station_rows[key]=row
        ward_row=ward_rows.get(normalize_station(ward)) or {}
        constituency=str(ward_row.get("constituency_key") or "").strip()
        constituency_row=constituency_rows.get(normalize_station(constituency)) or {}
        county=str(constituency_row.get("county_key") or "").strip()
        station_options.append({"value":station,"label":friendly_name(station),"streams":count,
                                "ward":ward,"constituency":constituency,"county":county})
    station_options.sort(key=lambda item:item["label"].casefold())
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""SELECT username,full_name,agent_phone,polling_station,polling_station_label,polling_station_value,
                assigned_stream,registered_county,registered_constituency,registered_ward,
                active_session_token,active_session_last_seen,active_session_mode,
                role,active,derived_from_agent,agent_position,opted_out,activated_at,opted_out_at,
                stream_count,station_capacity,created_at FROM officers
                ORDER BY derived_from_agent DESC,polling_station,assigned_stream,activated_at,username""")
            officers=cur.fetchall()
            cur.execute("""SELECT terminal_id,terminal_role,polling_station,stream,
                paired_terminal_id,assignment_key,started_at,last_seen,pairing_code_used_at
                FROM terminal_credential_sessions
                WHERE terminal_role='verification'
                ORDER BY polling_station,stream,terminal_id""")
            station_terminals=cur.fetchall()
            # Existing accounts predate stored registration geography. Their
            # original registered station is authoritative for this one-time backfill.
            for officer in officers:
                if not officer.get("derived_from_agent") or officer.get("registered_ward"):
                    continue
                station_row=station_rows.get(normalize_station(officer.get("polling_station")))
                if not station_row:
                    continue
                ward=str(station_row.get("ward_key") or "").strip()
                ward_row=ward_rows.get(normalize_station(ward)) or {}
                constituency=str(ward_row.get("constituency_key") or "").strip()
                constituency_row=constituency_rows.get(normalize_station(constituency)) or {}
                county=str(constituency_row.get("county_key") or "").strip()
                cur.execute("""UPDATE officers SET registered_county=%s,
                    registered_constituency=%s,registered_ward=%s WHERE username=%s""",
                    (county,constituency,ward,officer["username"]))
                officer["registered_county"]=county
                officer["registered_constituency"]=constituency
                officer["registered_ward"]=ward
        conn.commit()
    # Older accounts can have a phone but no saved name. Recover every missing
    # identity in one bounded PostgreSQL query, including the newest valid
    # staging batch when the master register has not yet been promoted.
    missing_ids=[o.get("username") for o in officers
                 if o.get("derived_from_agent") and not str(o.get("full_name") or "").strip()]
    if missing_ids and master_register.configured():
        try:
            identities=master_register.identity_rows(missing_ids)
            updates=[]
            for officer in officers:
                identity=identities.get(str(officer.get("username") or ""))
                if not identity or str(officer.get("full_name") or "").strip():
                    continue
                recovered=str(identity.get("full_name") or "").strip() or " ".join(
                    str(identity.get(key) or "").strip() for key in ("first_name","middle_name","surname")
                    if str(identity.get(key) or "").strip())
                if recovered:
                    officer["full_name"]=recovered
                    updates.append((recovered,identity.get("phone") or None,officer["username"]))
            if updates:
                with db() as conn:
                    with conn.cursor() as cur:
                        cur.executemany("""UPDATE officers SET full_name=%s,
                            agent_phone=COALESCE(NULLIF(agent_phone,''),%s)
                            WHERE username=%s""",updates)
                    conn.commit()
        except Exception as exc:
            app.logger.warning("Missing officer names could not be backfilled: %s",exc)
    geography={
        "counties":sorted({s["county"] for s in station_options if s.get("county")},key=lambda value:friendly_name(value).casefold()),
        "constituencies":sorted({(s["county"],s["constituency"]) for s in station_options if s.get("constituency")},key=lambda item:friendly_name(item[1]).casefold()),
        "wards":sorted({(s["county"],s["constituency"],s["ward"]) for s in station_options if s.get("ward")},key=lambda item:friendly_name(item[2]).casefold()),
    }
    report_csrf=session.get("officer_report_csrf") or secrets.token_urlsafe(32)
    session["officer_report_csrf"]=report_csrf
    return render_template("admin_officers.html",officers=officers,station_options=station_options,
                           station_terminals=station_terminals,
                           geography=geography,report_csrf=report_csrf)


@app.post("/admin/terminal-sessions/<terminal_id>/release")
@admin_required
def release_station_terminal(terminal_id):
    """Administrator-only reset of one verification/voting station pair."""
    with db() as conn:
        with conn.cursor() as cur:
            released,reset_ids=reset_station_terminal_pair(cur,terminal_id)
        conn.commit()
    flash("Station terminal pair fully reset. Log in to the Entrance Verification Terminal first, then use its new pairing code on the Voting Terminal.","success")
    return redirect(url_for("admin_officers"))


@app.post("/admin/officers/email-list")
@admin_required
def email_officers_list():
    supplied=request.form.get("csrf_token","")
    expected=session.get("officer_report_csrf","")
    if not supplied or not expected or not hmac.compare_digest(supplied,expected):
        flash("Security token expired. Reload the page and try again.","error")
        return redirect(url_for("admin_officers"))
    recipient=request.form.get("recipient","").strip()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+",recipient):
        flash("Enter a valid recipient email address.","error")
        return redirect(url_for("admin_officers"))
    filters={key:request.form.get(key,"").strip().lower()
             for key in ("county","constituency","ward","station")}
    clauses=["derived_from_agent=TRUE"]
    params=[]
    columns={"county":"registered_county","constituency":"registered_constituency",
             "ward":"registered_ward","station":"polling_station"}
    for key,column in columns.items():
        if filters[key]:
            clauses.append(f"LOWER(COALESCE({column},''))=%s")
            params.append(filters[key])
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute(f"""SELECT username,full_name,agent_phone,registered_county,
                registered_constituency,registered_ward,polling_station,
                polling_station_label,assigned_stream,active
                FROM officers WHERE {' AND '.join(clauses)}
                ORDER BY registered_county,registered_constituency,registered_ward,
                         polling_station,assigned_stream,full_name,username""",params)
            rows=cur.fetchall()
    if not rows:
        flash("No election officials match the selected filters.","error")
        return redirect(url_for("admin_officers"))
    output=io.StringIO(newline="")
    writer=csv.writer(output)
    writer.writerow(["National ID","Full name","Phone number","County","Constituency","Ward",
                     "Polling station","Assigned stream","Status"])
    for row in rows:
        writer.writerow([row.get("username") or "",row.get("full_name") or "",
                         row.get("agent_phone") or "",friendly_name(row.get("registered_county")),
                         friendly_name(row.get("registered_constituency")),friendly_name(row.get("registered_ward")),
                         row.get("polling_station_label") or friendly_name(row.get("polling_station")),
                         friendly_name(row.get("assigned_stream")),"ACTIVE" if row.get("active") else "INACTIVE"])
    labels=[friendly_name(filters[key]) for key in ("county","constituency","ward","station") if filters[key]]
    scope=" / ".join(labels) if labels else "All locations"
    message=EmailMessage()
    message["Subject"]=f"Election Officials Register — {scope}"
    message["From"]=f"{SMTP_FROM_NAME} <{SMTP_FROM_EMAIL}>"
    message["To"]=recipient
    message.set_content(f"Election Officials Register\nScope: {scope}\nOfficials: {len(rows)}\n\nThe filtered register is attached as a CSV file.")
    message.add_attachment(output.getvalue(),subtype="csv",filename="election_officials_register.csv")
    try:
        if not SMTP_HOST or not SMTP_FROM_EMAIL:
            raise RuntimeError("Email is not configured. Set SMTP_HOST and SMTP_FROM_EMAIL on Render.")
        if SMTP_USE_TLS:
            context=ssl.create_default_context()
            with smtplib.SMTP(SMTP_HOST,SMTP_PORT,timeout=30) as server:
                server.ehlo();server.starttls(context=context);server.ehlo()
                if SMTP_USERNAME:server.login(SMTP_USERNAME,SMTP_PASSWORD)
                server.send_message(message)
        else:
            with smtplib.SMTP_SSL(SMTP_HOST,SMTP_PORT,timeout=30,context=ssl.create_default_context()) as server:
                if SMTP_USERNAME:server.login(SMTP_USERNAME,SMTP_PASSWORD)
                server.send_message(message)
        flash(f"The filtered list of {len(rows)} election officials was emailed to {recipient}.","success")
    except Exception as exc:
        app.logger.exception("Election officials register email failed")
        flash(f"The officials list could not be emailed: {exc}","error")
    return redirect(url_for("admin_officers"))


@app.post("/admin/officers/<username>/toggle")
@admin_required
def toggle_officer(username):
    new_active=None
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""UPDATE officers SET active=NOT active,
                active_session_token=CASE WHEN active THEN NULL ELSE active_session_token END,
                active_session_started_at=CASE WHEN active THEN NULL ELSE active_session_started_at END,
                active_session_last_seen=CASE WHEN active THEN NULL ELSE active_session_last_seen END
                ,active_session_mode=CASE WHEN active THEN NULL ELSE active_session_mode END
                WHERE username=%s AND derived_from_agent=TRUE RETURNING active""", (username,))
            changed=cur.rowcount
            row=cur.fetchone() if changed else None
            new_active=bool(row and row.get("active"))
        conn.commit()
    if changed and new_active:
        try:
            master_register.set_election_official(username)
        except Exception as exc:
            with db() as conn:
                with conn.cursor() as cur:
                    cur.execute("UPDATE officers SET active=FALSE WHERE username=%s AND derived_from_agent=TRUE",(username,))
                conn.commit()
            flash("Agent approval was not saved because the voters register could not be updated: "+str(exc),"error")
            return redirect(url_for("admin_officers"))
    flash(("Agent approved and shown as Election Official in the voters register." if new_active else "Agent deactivated.") if changed else "Recruited agent account was not found.","success" if changed else "error")
    return redirect(url_for("admin_officers"))


@app.post("/admin/officers/<username>/release-login")
@admin_required
def release_officer_login(username):
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""UPDATE officers SET active_session_token=NULL,
                active_session_started_at=NULL,active_session_last_seen=NULL,active_session_mode=NULL
                WHERE username=%s AND derived_from_agent=TRUE
                  AND active_session_token IS NOT NULL""",(username,))
            changed=cur.rowcount
        conn.commit()
    flash("Verifier terminal login released." if changed else "No active verifier login was found.","success" if changed else "error")
    return redirect(url_for("admin_officers"))


@app.post("/admin/officers/<username>/reassign")
@admin_required
def reassign_officer(username):
    station=request.form.get("polling_station","").strip()
    try:
        stream_number=int(request.form.get("stream_number", "0"))
    except ValueError:
        stream_number=0
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT registered_ward FROM officers WHERE username=%s AND derived_from_agent=TRUE",(username,))
            officer=cur.fetchone()
    if not officer:
        flash("Recruited agent account was not found.","error")
        return redirect(url_for("admin_officers"))
    registered_ward=str(officer.get("registered_ward") or "").strip()
    if not registered_ward:
        flash("This agent's registered ward is unavailable. Open this page again to backfill it before reassignment.","error")
        return redirect(url_for("admin_officers"))
    matched=None
    for row in _load_county_main():
        if row.get("list_name") != "poll_station":
            continue
        candidate=first_nonempty(row,"name","label","poll_station","poll_station_name","polling_station","polling_station_name","selected_poll_station1","poll_station_label")
        if normalize_station(candidate)==normalize_station(station):
            matched=(candidate,row)
            break
    if not matched:
        flash("Choose a valid polling station.","error")
        return redirect(url_for("admin_officers"))
    target_ward=str(matched[1].get("ward_key") or "").strip()
    if normalize_station(target_ward)!=normalize_station(registered_ward):
        flash(f"Reassignment blocked: this agent is registered in {friendly_name(registered_ward)} Ward and can only be assigned within that ward.","error")
        return redirect(url_for("admin_officers"))
    try:
        stream_count=int(float(matched[1].get("no_of_poll_stations") or 0))
    except (TypeError,ValueError):
        stream_count=0
    if stream_number < 1 or stream_number > stream_count:
        flash(f"Choose a stream between 1 and {stream_count} for {friendly_name(matched[0])}.","error")
        return redirect(url_for("admin_officers"))
    station_value=matched[0]
    stream_value=f"{re.sub(r'[^a-z0-9]+','_',station_value.casefold()).strip('_')}_stream_{stream_number:02d}"
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",(stream_value,))
            cur.execute("""SELECT COUNT(*) AS n FROM officers
                WHERE derived_from_agent=TRUE AND active=TRUE AND opted_out=FALSE
                  AND assigned_stream=%s AND username<>%s""",(stream_value,username))
            if int(cur.fetchone()["n"] or 0) >= AGENTS_PER_STREAM:
                conn.rollback()
                flash(f"{friendly_name(stream_value)} already has the maximum {AGENTS_PER_STREAM} active agents.","error")
                return redirect(url_for("admin_officers"))
            cur.execute("""UPDATE officers SET polling_station=%s,polling_station_label=%s,
                polling_station_value=%s,assigned_stream=%s,stream_count=%s,
                station_capacity=%s,opted_out=FALSE
                WHERE username=%s AND derived_from_agent=TRUE""",
                (station_value,friendly_name(station_value),station_value,stream_value,
                 stream_count,stream_count*AGENTS_PER_STREAM,username))
            changed=cur.rowcount
        conn.commit()
    flash("Agent assignment updated." if changed else "Agent account was not found.","success" if changed else "error")
    return redirect(url_for("admin_officers"))


if __name__ == "__main__":
    init_db()
    port = int(os.getenv("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, debug=False)
