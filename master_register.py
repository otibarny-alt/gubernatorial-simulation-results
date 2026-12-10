import os
import re

import psycopg
from psycopg.rows import dict_row


MASTER_REGISTER_DATABASE_URL = os.getenv("MASTER_REGISTER_DATABASE_URL", "").strip()
_SCHEMA_READY = False


def configured():
    return bool(MASTER_REGISTER_DATABASE_URL)


def connect():
    if not configured():
        raise RuntimeError("MASTER_REGISTER_DATABASE_URL is not configured.")
    return psycopg.connect(MASTER_REGISTER_DATABASE_URL, row_factory=dict_row,
                           connect_timeout=2,
                           options="-c statement_timeout=4000 -c lock_timeout=2000")


def identity_rows(national_ids):
    """Return identity details from active voters or the newest valid stage."""
    ids=sorted({re.sub(r"\D","",str(value or "")) for value in national_ids if value})
    ids=[value for value in ids if value]
    if not configured() or not ids:
        return {}
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute("""SELECT DISTINCT ON (national_id)
                                  national_id,full_name,first_name,middle_name,surname,phone
                           FROM (
                             SELECT national_id,full_name,first_name,middle_name,surname,phone,
                                    0 AS source_priority,updated_at AS source_time
                             FROM master_voters
                             WHERE active AND national_id=ANY(%s)
                             UNION ALL
                             SELECT s.national_id,s.full_name,s.first_name,s.middle_name,s.surname,s.phone,
                                    1 AS source_priority,b.started_at AS source_time
                             FROM voter_register_stage s
                             JOIN voter_register_import_batches b ON b.batch_id=s.batch_id
                             WHERE s.national_id=ANY(%s)
                               AND COALESCE(s.validation_error,'')=''
                               AND b.status IN ('STAGED','PROMOTED')
                           ) candidates
                           ORDER BY national_id,source_priority,source_time DESC""",(ids,ids))
            return {row["national_id"]:row for row in cur.fetchall()}


def ensure_schema():
    global _SCHEMA_READY
    if not configured():
        return
    if _SCHEMA_READY:
        return
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute("""CREATE TABLE IF NOT EXISTS master_voters (
                national_id TEXT PRIMARY KEY, serial_no TEXT NOT NULL,
                party_membership_number TEXT, first_name TEXT, middle_name TEXT,
                surname TEXT, full_name TEXT, phone TEXT, gender TEXT,
                membership_type TEXT NOT NULL DEFAULT 'Ordinary Member',
                date_of_birth TEXT, county TEXT, constituency TEXT, ward TEXT,
                polling_station TEXT, polling_station_code TEXT,
                id_photo_ref TEXT, passport_photo_ref TEXT,
                source_submission_id TEXT, source_updated_at TEXT,
                import_batch_id UUID, active BOOLEAN NOT NULL DEFAULT TRUE,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
            cur.execute("ALTER TABLE master_voters ADD COLUMN IF NOT EXISTS membership_type TEXT NOT NULL DEFAULT 'Ordinary Member'")
            cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_master_voters_serial_ci ON master_voters (LOWER(serial_no))")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_master_voters_station ON master_voters (LOWER(polling_station)) WHERE active")
        conn.commit()
    _SCHEMA_READY = True


def set_election_official(national_id):
    """Mark an admin-approved agent without overwriting Life Member status."""
    value=re.sub(r"\D","",str(national_id or ""))
    if not value:
        raise ValueError("The election official has no valid National ID.")
    ensure_schema()
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute("""UPDATE master_voters
                           SET membership_type=CASE WHEN membership_type='Life Member'
                               THEN membership_type ELSE 'Election Official' END,
                               updated_at=NOW()
                           WHERE active AND national_id=%s""",(value,))
            if cur.rowcount!=1:
                raise ValueError("The election official National ID was not found in the active voters register.")
        conn.commit()


def sync_election_officials(national_ids):
    values=sorted({re.sub(r"\D","",str(value or "")) for value in national_ids})
    values=[value for value in values if value]
    if not values:
        return 0
    ensure_schema()
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute("""UPDATE master_voters
                           SET membership_type=CASE WHEN membership_type='Life Member'
                               THEN membership_type ELSE 'Election Official' END,
                               updated_at=NOW()
                           WHERE active AND national_id=ANY(%s)""",(values,))
            changed=cur.rowcount
        conn.commit()
    return changed


def lookup_by_national_id(national_id):
    value = re.sub(r"\D", "", str(national_id or ""))
    if not configured() or not value:
        return None
    ensure_schema()
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM master_voters WHERE active AND national_id=%s LIMIT 1", (value,))
            return cur.fetchone()


def lookup_by_serial(serial_no):
    value = str(serial_no or "").strip()
    if not configured() or not value:
        return None
    ensure_schema()
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM master_voters WHERE active AND LOWER(serial_no)=LOWER(%s) LIMIT 1", (value,))
            return cur.fetchone()
