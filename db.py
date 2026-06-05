"""SQLite layer for CozyMind bot."""
import hashlib
import json
import logging
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

DB_PATH = Path(__file__).parent / "cozymind.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    questionnaire_completed INTEGER DEFAULT 0,
    start_disclaimer_sent INTEGER DEFAULT 0,
    timezone TEXT DEFAULT 'Europe/Moscow',
    consent_health_data INTEGER DEFAULT 0,
    weekly_summary_enabled INTEGER DEFAULT 0,
    birth_date TEXT,
    gender TEXT,
    city TEXT,
    height_weight TEXT,
    chronic_conditions TEXT,
    family_mental_history TEXT,
    symptoms TEXT,
    symptoms_duration TEXT,
    symptoms_cause TEXT,
    examinations TEXT,
    diagnosis TEXT,
    substance_use TEXT,
    data_consent INTEGER,
    summary_30d_sent_at TIMESTAMP,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS anxiety_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    level INTEGER NOT NULL CHECK(level >= 1 AND level <= 10),
    logged_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES users(user_id)
);

CREATE INDEX IF NOT EXISTS idx_anxiety_user_time
    ON anxiety_logs(user_id, logged_at);

CREATE TABLE IF NOT EXISTS meds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    dose TEXT,
    start_date TEXT,
    effect TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES users(user_id)
);

CREATE INDEX IF NOT EXISTS idx_meds_user ON meds(user_id);

CREATE TABLE IF NOT EXISTS crises (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    group_chat_id INTEGER,
    group_message_id INTEGER,
    claimed_by_id INTEGER,
    claimed_by_name TEXT,
    claimed_at TIMESTAMP,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_crises_unclaimed
    ON crises(claimed_by_id) WHERE claimed_by_id IS NULL;

CREATE TABLE IF NOT EXISTS payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    invoice_id TEXT NOT NULL UNIQUE,
    offer_id TEXT NOT NULL,
    amount REAL,
    currency TEXT DEFAULT 'RUB',
    periodicity TEXT,
    status TEXT DEFAULT 'new',
    payment_url TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    paid_at TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES users(user_id)
);

CREATE INDEX IF NOT EXISTS idx_payments_user ON payments(user_id);
CREATE INDEX IF NOT EXISTS idx_payments_pending
    ON payments(status) WHERE status NOT IN ('completed', 'subscription-active', 'failed', 'cancelled');

CREATE TABLE IF NOT EXISTS therapy_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('user', 'assistant')),
    content TEXT NOT NULL,
    is_crisis INTEGER DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES users(user_id)
);

CREATE INDEX IF NOT EXISTS idx_therapy_user_time
    ON therapy_messages(user_id, created_at);

CREATE TABLE IF NOT EXISTS therapy_memories (
    user_id INTEGER PRIMARY KEY,
    memory_text TEXT,
    had_crisis INTEGER DEFAULT 0,
    last_crisis_at TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES users(user_id)
);

CREATE TABLE IF NOT EXISTS therapy_homeworks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    focus_key TEXT,
    task_text TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'suggested'
        CHECK(status IN ('suggested', 'active', 'done', 'dismissed', 'skipped')),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    saved_at TIMESTAMP,
    followup_sent_at TIMESTAMP,
    completed_at TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES users(user_id)
);

CREATE INDEX IF NOT EXISTS idx_therapy_homeworks_user_status
    ON therapy_homeworks(user_id, status, created_at DESC);

CREATE TABLE IF NOT EXISTS therapy_feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    assistant_message_id INTEGER NOT NULL,
    feedback TEXT NOT NULL
        CHECK(feedback IN ('helped', 'not_helped', 'rephrase')),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES users(user_id),
    UNIQUE(user_id, assistant_message_id)
);

CREATE INDEX IF NOT EXISTS idx_therapy_feedback_user_time
    ON therapy_feedback(user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS med_reminder_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    med_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    scheduled_for TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK(status IN ('pending', 'taken', 'skipped')),
    message_chat_id INTEGER,
    message_id INTEGER,
    sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    action_at TIMESTAMP,
    FOREIGN KEY (med_id) REFERENCES meds(id),
    FOREIGN KEY (user_id) REFERENCES users(user_id),
    UNIQUE(med_id, scheduled_for)
);

CREATE INDEX IF NOT EXISTS idx_med_reminders_user_time
    ON med_reminder_events(user_id, scheduled_for DESC);

CREATE INDEX IF NOT EXISTS idx_med_reminders_med_time
    ON med_reminder_events(med_id, scheduled_for DESC);

CREATE TABLE IF NOT EXISTS health_anxiety_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    date TEXT NOT NULL,
    anxiety_level INTEGER NOT NULL CHECK(anxiety_level >= 0 AND anxiety_level <= 10),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES users(user_id),
    UNIQUE(user_id, date)
);

CREATE INDEX IF NOT EXISTS idx_health_anxiety_user_date
    ON health_anxiety_logs(user_id, date DESC);

CREATE TABLE IF NOT EXISTS symptom_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    date TEXT NOT NULL,
    symptom_level INTEGER NOT NULL CHECK(symptom_level >= 0 AND symptom_level <= 10),
    symptom_text TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES users(user_id),
    UNIQUE(user_id, date)
);

CREATE INDEX IF NOT EXISTS idx_symptom_logs_user_date
    ON symptom_logs(user_id, date DESC);

CREATE TABLE IF NOT EXISTS health_medications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    medication_name TEXT NOT NULL,
    dosage TEXT NOT NULL,
    active INTEGER DEFAULT 1,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES users(user_id)
);

CREATE INDEX IF NOT EXISTS idx_health_medications_user_active
    ON health_medications(user_id, active, id);

CREATE TABLE IF NOT EXISTS health_medication_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    medication_id INTEGER NOT NULL,
    date TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('taken', 'missed')),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES users(user_id),
    FOREIGN KEY (medication_id) REFERENCES health_medications(id),
    UNIQUE(user_id, medication_id, date)
);

CREATE INDEX IF NOT EXISTS idx_health_medication_logs_user_date
    ON health_medication_logs(user_id, date DESC);

CREATE TABLE IF NOT EXISTS weekly_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    period_start TEXT NOT NULL,
    period_end TEXT NOT NULL,
    generated_by TEXT NOT NULL DEFAULT 'manual',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES users(user_id)
);

CREATE INDEX IF NOT EXISTS idx_weekly_reports_user_period
    ON weekly_reports(user_id, period_start, period_end, generated_by);

CREATE TABLE IF NOT EXISTS lava_webhook_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    contract_id TEXT,
    user_id INTEGER,
    payload TEXT,
    received_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(event_type, contract_id)
);

CREATE INDEX IF NOT EXISTS idx_webhook_events_lookup
    ON lava_webhook_events(event_type, contract_id);

CREATE TABLE IF NOT EXISTS books_chat_members (
    user_id INTEGER PRIMARY KEY,
    invite_link TEXT,
    approved_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    removed_at TIMESTAMP,
    removal_reason TEXT,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES users(user_id)
);

CREATE INDEX IF NOT EXISTS idx_books_chat_members_removed
    ON books_chat_members(removed_at, approved_at DESC);

CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    event_type TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT 'system',
    chat_id INTEGER,
    source_message_id INTEGER,
    payload_json TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    prev_hash TEXT,
    event_hash TEXT NOT NULL UNIQUE,
    created_at TIMESTAMP NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_events_user_time
    ON audit_events(user_id, created_at DESC, id DESC);

CREATE INDEX IF NOT EXISTS idx_audit_events_type_time
    ON audit_events(event_type, created_at DESC, id DESC);
"""

# Columns added after the initial schema. Listed here so init_db() can
# add them to existing databases (poor man's migration). Keyed by table name.
_LATER_COLUMNS = {
    "users": {
        "start_disclaimer_sent": "INTEGER DEFAULT 0",
        "timezone": "TEXT DEFAULT 'Europe/Moscow'",
        "consent_health_data": "INTEGER DEFAULT 0",
        "weekly_summary_enabled": "INTEGER DEFAULT 0",
        "substance_use": "TEXT",
        "summary_30d_sent_at": "TIMESTAMP",
        "subscription_until": "TEXT",
        "referrer_id": "INTEGER",  # who invited this user (set once, on signup)
        "referral_count": "INTEGER DEFAULT 0",  # successful (paid) referrals by this user
        "referral_bonus_paid": "INTEGER DEFAULT 0",  # has the referrer already received bonus for THIS user?
    },
    "meds": {
        "reminder_times": "TEXT",  # comma-separated HH:MM, e.g. "08:00,20:00"
    },
    "therapy_homeworks": {
        "followup_sent_at": "TIMESTAMP",
    },
}


def init_db() -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.executescript(SCHEMA)
        for table, cols in _LATER_COLUMNS.items():
            existing = {
                row[1]
                for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
            for col, col_type in cols.items():
                if col not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_type}")
        conn.commit()


def _canonical_json(payload: Any) -> str:
    return json.dumps(
        payload if payload is not None else {},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def build_audit_payload_hash(payload: Any) -> str:
    return _sha256_hex(_canonical_json(payload))


def log_audit_event(
    user_id: Optional[int],
    event_type: str,
    payload: Optional[dict[str, Any]] = None,
    *,
    actor: str = "system",
    chat_id: Optional[int] = None,
    source_message_id: Optional[int] = None,
) -> int:
    """Append a tamper-evident audit event.

    Events are chained through `prev_hash` + `event_hash` so later verification
    can detect silent edits or deletions.
    """
    created_at = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    payload_json = _canonical_json(payload or {})
    payload_hash = _sha256_hex(payload_json)
    safe_user_id = int(user_id) if user_id else None
    safe_chat_id = int(chat_id) if chat_id else None
    safe_message_id = int(source_message_id) if source_message_id else None

    try:
        with sqlite3.connect(DB_PATH) as conn:
            prev_row = conn.execute(
                "SELECT event_hash FROM audit_events ORDER BY id DESC LIMIT 1"
            ).fetchone()
            prev_hash = str(prev_row[0]) if prev_row and prev_row[0] else ""
            material = "|".join(
                [
                    prev_hash,
                    event_type,
                    actor,
                    str(safe_user_id or ""),
                    str(safe_chat_id or ""),
                    str(safe_message_id or ""),
                    created_at,
                    payload_hash,
                ]
            )
            event_hash = _sha256_hex(material)
            cur = conn.execute(
                """
                INSERT INTO audit_events (
                    user_id, event_type, actor, chat_id, source_message_id,
                    payload_json, payload_hash, prev_hash, event_hash, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    safe_user_id,
                    event_type,
                    actor,
                    safe_chat_id,
                    safe_message_id,
                    payload_json,
                    payload_hash,
                    prev_hash or None,
                    event_hash,
                    created_at,
                ),
            )
            conn.commit()
            return cur.lastrowid or 0
    except Exception as exc:
        logging.warning("audit log write failed for %s: %s", event_type, exc)
        return 0


def get_audit_events(
    user_id: Optional[int] = None,
    *,
    event_type: Optional[str] = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        sql = "SELECT * FROM audit_events"
        where: list[str] = []
        params: list[Any] = []
        if user_id is not None:
            where.append("user_id = ?")
            params.append(int(user_id))
        if event_type:
            where.append("event_type = ?")
            params.append(str(event_type))
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(int(limit))
        rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]


def verify_audit_chain() -> dict[str, Any]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT id, user_id, event_type, actor, chat_id, source_message_id,
                   payload_hash, prev_hash, event_hash, created_at
            FROM audit_events
            ORDER BY id ASC
            """
        ).fetchall()

    checked = 0
    previous_hash = ""
    first_broken_id: Optional[int] = None

    for row in rows:
        current_prev = str(row["prev_hash"] or "")
        if current_prev != previous_hash:
            first_broken_id = int(row["id"])
            break
        material = "|".join(
            [
                current_prev,
                str(row["event_type"]),
                str(row["actor"]),
                str(row["user_id"] or ""),
                str(row["chat_id"] or ""),
                str(row["source_message_id"] or ""),
                str(row["created_at"]),
                str(row["payload_hash"]),
            ]
        )
        expected = _sha256_hex(material)
        if expected != str(row["event_hash"]):
            first_broken_id = int(row["id"])
            break
        previous_hash = str(row["event_hash"])
        checked += 1

    return {
        "ok": first_broken_id is None,
        "checked": checked,
        "total": len(rows),
        "first_broken_id": first_broken_id,
        "last_hash": previous_hash or None,
    }


def upsert_user(user_id: int) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO users (user_id) VALUES (?)",
            (user_id,),
        )
        conn.commit()


def get_user(user_id: int) -> Optional[dict[str, Any]]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM users WHERE user_id = ?", (user_id,)
        ).fetchone()
        return dict(row) if row else None


def is_questionnaire_completed(user_id: int) -> bool:
    user = get_user(user_id)
    return bool(user and user.get("questionnaire_completed"))


def has_seen_start_disclaimer(user_id: int) -> bool:
    user = get_user(user_id)
    return bool(user and user.get("start_disclaimer_sent"))


def get_user_timezone(user_id: int) -> str:
    user = get_user(user_id)
    raw = (user or {}).get("timezone") or "Europe/Moscow"
    return str(raw)


def set_user_timezone(user_id: int, timezone: str) -> None:
    upsert_user(user_id)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE users SET timezone = ?, updated_at = CURRENT_TIMESTAMP WHERE user_id = ?",
            (timezone, user_id),
        )
        conn.commit()
    log_audit_event(
        user_id,
        "user_timezone_set",
        {"timezone": timezone},
        actor="user",
    )


def mark_start_disclaimer_sent(user_id: int) -> None:
    upsert_user(user_id)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE users SET start_disclaimer_sent = 1 WHERE user_id = ?",
            (user_id,),
        )
        conn.commit()


def count_users() -> int:
    with sqlite3.connect(DB_PATH) as conn:
        return conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]


def count_completed() -> int:
    with sqlite3.connect(DB_PATH) as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM users WHERE questionnaire_completed = 1"
        ).fetchone()[0]


def get_all_user_ids() -> list[int]:
    with sqlite3.connect(DB_PATH) as conn:
        return [row[0] for row in conn.execute("SELECT user_id FROM users").fetchall()]


def get_completed_user_ids() -> list[int]:
    with sqlite3.connect(DB_PATH) as conn:
        return [
            row[0]
            for row in conn.execute(
                "SELECT user_id FROM users WHERE questionnaire_completed = 1"
            ).fetchall()
        ]        


def mark_books_chat_member_joined(user_id: int, invite_link: str = "") -> None:
    upsert_user(user_id)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO books_chat_members (user_id, invite_link, approved_at, removed_at, removal_reason, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP, NULL, NULL, CURRENT_TIMESTAMP)
            ON CONFLICT(user_id) DO UPDATE SET
                invite_link = excluded.invite_link,
                approved_at = CURRENT_TIMESTAMP,
                removed_at = NULL,
                removal_reason = NULL,
                updated_at = CURRENT_TIMESTAMP
            """,
            (user_id, invite_link or ""),
        )
        conn.commit()


def mark_books_chat_member_removed(user_id: int, reason: str = "subscription_expired") -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            UPDATE books_chat_members
            SET removed_at = CURRENT_TIMESTAMP,
                removal_reason = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE user_id = ?
            """,
            (reason, user_id),
        )
        conn.commit()


def get_books_chat_members_to_remove() -> list[int]:
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            """
            SELECT b.user_id
            FROM books_chat_members b
            LEFT JOIN users u ON u.user_id = b.user_id
            WHERE b.removed_at IS NULL
              AND (
                    u.subscription_until IS NULL
                    OR datetime(u.subscription_until) <= datetime('now')
                  )
            ORDER BY b.approved_at ASC
            """
        ).fetchall()
    return [int(row[0]) for row in rows if row and row[0] is not None]


# ===== Anxiety tracking =====


def add_anxiety_log(user_id: int, level: int) -> None:
    upsert_user(user_id)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO anxiety_logs (user_id, level) VALUES (?, ?)",
            (user_id, level),
        )
        conn.commit()
    log_audit_event(
        user_id,
        "anxiety_logged",
        {"level": int(level)},
        actor="user",
    )


def get_first_anxiety_log_date(user_id: int) -> Optional[str]:
    """Returns ISO timestamp of user's first anxiety log, or None if no logs."""
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT MIN(logged_at) FROM anxiety_logs WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        return row[0] if row and row[0] else None


def get_anxiety_stats(user_id: int, days: int = 30) -> dict[str, Any]:
    """Returns avg, min, max, count for the past `days` days for user."""
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            f"""
            SELECT AVG(level), MIN(level), MAX(level), COUNT(*)
            FROM anxiety_logs
            WHERE user_id = ?
              AND logged_at >= datetime('now', '-{int(days)} days')
            """,
            (user_id,),
        ).fetchone()
        return {
            "avg": float(row[0]) if row[0] is not None else 0.0,
            "min": int(row[1]) if row[1] is not None else 0,
            "max": int(row[2]) if row[2] is not None else 0,
            "count": int(row[3]) if row[3] is not None else 0,
        }


def is_30d_summary_sent(user_id: int) -> bool:
    user = get_user(user_id)
    return bool(user and user.get("summary_30d_sent_at"))


def mark_30d_summary_sent(user_id: int) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE users SET summary_30d_sent_at = CURRENT_TIMESTAMP WHERE user_id = ?",
            (user_id,),
        )
        conn.commit()


def get_subscription_until(user_id: int) -> Optional[str]:
    user = get_user(user_id)
    return user.get("subscription_until") if user else None


def set_subscription_until(user_id: int, until_iso: Optional[str]) -> None:
    upsert_user(user_id)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE users SET subscription_until = ? WHERE user_id = ?",
            (until_iso, user_id),
        )
        conn.commit()


def is_subscribed(user_id: int) -> bool:
    """Returns True if user's subscription_until is in the future."""
    until = get_subscription_until(user_id)
    if not until:
        return False
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT datetime(?) > datetime('now')", (until,)
        ).fetchone()
        return bool(row and row[0])


def extend_subscription(user_id: int, days: int = 30) -> str:
    """Adds `days` to subscription_until (or starts from now if expired/empty).

    Returns new subscription_until ISO timestamp.
    """
    upsert_user(user_id)
    with sqlite3.connect(DB_PATH) as conn:
        # If subscription is still active, extend from current end date.
        # If expired or empty, start from now.
        row = conn.execute(
            """
            SELECT datetime(
                CASE
                    WHEN subscription_until IS NULL
                         OR datetime(subscription_until) < datetime('now')
                    THEN datetime('now', ? )
                    ELSE datetime(subscription_until, ?)
                END
            )
            FROM users WHERE user_id = ?
            """,
            (f"+{int(days)} days", f"+{int(days)} days", user_id),
        ).fetchone()
        new_until = row[0] if row else None
        if new_until:
            conn.execute(
                "UPDATE users SET subscription_until = ? WHERE user_id = ?",
                (new_until, user_id),
            )
        conn.commit()
    if new_until:
        log_audit_event(
            user_id,
            "subscription_extended",
            {
                "days": int(days),
                "subscription_until": new_until,
            },
            actor="system",
        )
    return new_until or ""


# ===== Meds =====

MED_FIELDS = {"name", "dose", "start_date", "effect", "reminder_times"}


def add_med(
    user_id: int,
    name: str,
    dose: str,
    start_date: str,
    effect: str,
    reminder_times: Optional[str] = None,
) -> int:
    upsert_user(user_id)
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            """
            INSERT INTO meds (user_id, name, dose, start_date, effect, reminder_times)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (user_id, name, dose, start_date, effect, reminder_times),
        )
        conn.commit()
        med_id = cur.lastrowid or 0
    log_audit_event(
        user_id,
        "med_created",
        {
            "med_id": med_id,
            "name": name,
            "dose": dose,
            "start_date": start_date,
            "reminder_times": reminder_times or "",
        },
        actor="user",
    )
    return med_id


def get_meds_for_time(hhmm: str) -> list[dict[str, Any]]:
    """Returns all meds whose reminder_times list contains the given HH:MM.

    Stored as comma-separated string. Wrap with commas for clean LIKE match.
    """
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT * FROM meds
            WHERE reminder_times IS NOT NULL
              AND reminder_times != ''
              AND ',' || reminder_times || ',' LIKE ?
            """,
            (f"%,{hhmm},%",),
        ).fetchall()
        return [dict(r) for r in rows]


def get_meds_with_reminders() -> list[dict[str, Any]]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT * FROM meds
            WHERE reminder_times IS NOT NULL
              AND reminder_times != ''
            ORDER BY user_id, id
            """
        ).fetchall()
        return [dict(r) for r in rows]


def get_meds(user_id: int) -> list[dict[str, Any]]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM meds WHERE user_id = ? ORDER BY id",
            (user_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_med(med_id: int) -> Optional[dict[str, Any]]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM meds WHERE id = ?", (med_id,)).fetchone()
        return dict(row) if row else None


def update_med_field(med_id: int, field: str, value: str) -> None:
    if field not in MED_FIELDS:
        raise ValueError(f"Unknown med field: {field}")
    med = get_med(med_id)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            f"UPDATE meds SET {field} = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (value, med_id),
        )
        conn.commit()
    log_audit_event(
        int((med or {}).get("user_id") or 0) or None,
        "med_updated",
        {
            "med_id": med_id,
            "field": field,
            "value": value,
        },
        actor="user",
    )


def delete_med(med_id: int) -> None:
    med = get_med(med_id)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM meds WHERE id = ?", (med_id,))
        conn.commit()
    if med:
        log_audit_event(
            int(med["user_id"]),
            "med_deleted",
            {
                "med_id": med_id,
                "name": med.get("name") or "",
                "dose": med.get("dose") or "",
            },
            actor="user",
        )


def create_med_reminder_event(
    med_id: int,
    user_id: int,
    scheduled_for: str,
) -> Optional[int]:
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO med_reminder_events (med_id, user_id, scheduled_for)
            VALUES (?, ?, ?)
            """,
            (med_id, user_id, scheduled_for),
        )
        conn.commit()
        if cur.rowcount <= 0:
            return None
        return cur.lastrowid or None


def set_med_reminder_message(
    event_id: int,
    chat_id: int,
    message_id: int,
) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            UPDATE med_reminder_events
            SET message_chat_id = ?, message_id = ?
            WHERE id = ?
            """,
            (chat_id, message_id, event_id),
        )
        conn.commit()


def get_med_reminder_event(event_id: int) -> Optional[dict[str, Any]]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM med_reminder_events WHERE id = ?",
            (event_id,),
        ).fetchone()
        return dict(row) if row else None


def mark_med_reminder_status(event_id: int, status: str) -> bool:
    if status not in {"taken", "skipped"}:
        raise ValueError(f"Unsupported reminder status: {status}")
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            """
            UPDATE med_reminder_events
            SET status = ?, action_at = CURRENT_TIMESTAMP
            WHERE id = ? AND status = 'pending'
            """,
            (status, event_id),
        )
        conn.commit()
        return cur.rowcount > 0


def get_recent_med_reminder_events(
    med_id: int,
    limit: int = 5,
) -> list[dict[str, Any]]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT * FROM med_reminder_events
            WHERE med_id = ?
            ORDER BY scheduled_for DESC, id DESC
            LIMIT ?
            """,
            (med_id, int(limit)),
        ).fetchall()
        return [dict(r) for r in rows]


# ===== Health diary =====


def has_health_consent(user_id: int) -> bool:
    user = get_user(user_id)
    return bool(user and user.get("consent_health_data"))


def set_health_consent(user_id: int, consent: bool) -> None:
    upsert_user(user_id)
    enabled = 1 if consent else 0
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            UPDATE users
            SET consent_health_data = ?,
                weekly_summary_enabled = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE user_id = ?
            """,
            (int(bool(consent)), enabled, user_id),
        )
        conn.commit()
    log_audit_event(
        user_id,
        "health_data_consent_updated",
        {"consent": bool(consent), "weekly_summary_enabled": bool(enabled)},
        actor="user",
    )


def set_weekly_summary_enabled(user_id: int, enabled: bool) -> None:
    upsert_user(user_id)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            UPDATE users
            SET weekly_summary_enabled = ?, updated_at = CURRENT_TIMESTAMP
            WHERE user_id = ?
            """,
            (int(bool(enabled)), user_id),
        )
        conn.commit()
    log_audit_event(
        user_id,
        "weekly_summary_preference_updated",
        {"enabled": bool(enabled)},
        actor="user",
    )


def get_health_weekly_summary_users() -> list[int]:
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            """
            SELECT user_id
            FROM users
            WHERE consent_health_data = 1
              AND weekly_summary_enabled = 1
            ORDER BY user_id
            """
        ).fetchall()
        return [int(row[0]) for row in rows if row and row[0] is not None]


def upsert_health_anxiety(user_id: int, date: str, anxiety_level: int) -> None:
    if not (0 <= int(anxiety_level) <= 10):
        raise ValueError("anxiety_level must be between 0 and 10")
    safe_date = str(date).strip()
    if not safe_date:
        raise ValueError("date is required")
    upsert_user(user_id)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO health_anxiety_logs (user_id, date, anxiety_level)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id, date) DO UPDATE SET
                anxiety_level = excluded.anxiety_level,
                updated_at = CURRENT_TIMESTAMP
            """,
            (user_id, safe_date, int(anxiety_level)),
        )
        conn.commit()
    log_audit_event(
        user_id,
        "health_anxiety_upserted",
        {"date": safe_date, "anxiety_level": int(anxiety_level)},
        actor="user",
    )


def upsert_symptom_log(
    user_id: int,
    date: str,
    symptom_level: int,
    symptom_text: str,
) -> None:
    if not (0 <= int(symptom_level) <= 10):
        raise ValueError("symptom_level must be between 0 and 10")
    safe_date = str(date).strip()
    safe_text = (symptom_text or "").strip()
    if not safe_date:
        raise ValueError("date is required")
    if not safe_text:
        raise ValueError("symptom_text is required")
    upsert_user(user_id)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO symptom_logs (user_id, date, symptom_level, symptom_text)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id, date) DO UPDATE SET
                symptom_level = excluded.symptom_level,
                symptom_text = excluded.symptom_text,
                updated_at = CURRENT_TIMESTAMP
            """,
            (user_id, safe_date, int(symptom_level), safe_text),
        )
        conn.commit()
    log_audit_event(
        user_id,
        "health_symptoms_upserted",
        {
            "date": safe_date,
            "symptom_level": int(symptom_level),
            "symptom_text_hash": _sha256_hex(safe_text),
            "symptom_text_length": len(safe_text),
        },
        actor="user",
    )


def add_health_medication(user_id: int, medication_name: str, dosage: str) -> int:
    safe_name = (medication_name or "").strip()
    safe_dosage = (dosage or "").strip()
    if not safe_name:
        raise ValueError("medication_name is required")
    if not safe_dosage:
        raise ValueError("dosage is required")
    upsert_user(user_id)
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            """
            INSERT INTO health_medications (user_id, medication_name, dosage, active)
            VALUES (?, ?, ?, 1)
            """,
            (user_id, safe_name, safe_dosage),
        )
        conn.commit()
        med_id = cur.lastrowid or 0
    log_audit_event(
        user_id,
        "health_medication_added",
        {
            "medication_id": med_id,
            "medication_name_hash": _sha256_hex(safe_name),
            "dosage_hash": _sha256_hex(safe_dosage),
        },
        actor="user",
    )
    return int(med_id)


def get_active_health_medications(user_id: int) -> list[dict[str, Any]]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT *
            FROM health_medications
            WHERE user_id = ? AND active = 1
            ORDER BY id ASC
            """,
            (user_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_health_medication(
    medication_id: int,
    user_id: Optional[int] = None,
) -> Optional[dict[str, Any]]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        if user_id is None:
            row = conn.execute(
                "SELECT * FROM health_medications WHERE id = ?",
                (medication_id,),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM health_medications WHERE id = ? AND user_id = ?",
                (medication_id, user_id),
            ).fetchone()
        return dict(row) if row else None


def upsert_health_medication_log(
    user_id: int,
    medication_id: int,
    date: str,
    status: str,
) -> bool:
    if status not in {"taken", "missed"}:
        raise ValueError("status must be taken or missed")
    safe_date = str(date).strip()
    if not safe_date:
        raise ValueError("date is required")
    med = get_health_medication(medication_id, user_id=user_id)
    if not med or not int(med.get("active") or 0):
        return False
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO health_medication_logs (user_id, medication_id, date, status)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id, medication_id, date) DO UPDATE SET
                status = excluded.status,
                updated_at = CURRENT_TIMESTAMP
            """,
            (user_id, medication_id, safe_date, status),
        )
        conn.commit()
    log_audit_event(
        user_id,
        "health_medication_log_upserted",
        {"medication_id": medication_id, "date": safe_date, "status": status},
        actor="user",
    )
    return True


def get_weekly_health_report_data(
    user_id: int,
    period_start: str,
    period_end: str,
) -> dict[str, list[dict[str, Any]]]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        anxiety = conn.execute(
            """
            SELECT date, anxiety_level, created_at, updated_at
            FROM health_anxiety_logs
            WHERE user_id = ? AND date BETWEEN ? AND ?
            ORDER BY date ASC
            """,
            (user_id, period_start, period_end),
        ).fetchall()
        symptoms = conn.execute(
            """
            SELECT date, symptom_level, symptom_text, created_at, updated_at
            FROM symptom_logs
            WHERE user_id = ? AND date BETWEEN ? AND ?
            ORDER BY date ASC
            """,
            (user_id, period_start, period_end),
        ).fetchall()
        medications = conn.execute(
            """
            SELECT id, medication_name, dosage, active, created_at, updated_at
            FROM health_medications
            WHERE user_id = ? AND active = 1
            ORDER BY id ASC
            """,
            (user_id,),
        ).fetchall()
        medication_logs = conn.execute(
            """
            SELECT
                l.id,
                l.medication_id,
                l.date,
                l.status,
                l.created_at,
                l.updated_at,
                COALESCE(m.medication_name, 'Препарат удалён') AS medication_name,
                COALESCE(m.dosage, '') AS dosage
            FROM health_medication_logs l
            LEFT JOIN health_medications m ON m.id = l.medication_id
            WHERE l.user_id = ? AND l.date BETWEEN ? AND ?
            ORDER BY l.date ASC, l.id ASC
            """,
            (user_id, period_start, period_end),
        ).fetchall()
    return {
        "anxiety": [dict(r) for r in anxiety],
        "symptoms": [dict(r) for r in symptoms],
        "medications": [dict(r) for r in medications],
        "medication_logs": [dict(r) for r in medication_logs],
    }


def has_weekly_report_sent(
    user_id: int,
    period_start: str,
    period_end: str,
    generated_by: str = "auto",
) -> bool:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            """
            SELECT 1
            FROM weekly_reports
            WHERE user_id = ?
              AND period_start = ?
              AND period_end = ?
              AND generated_by = ?
            LIMIT 1
            """,
            (user_id, period_start, period_end, generated_by),
        ).fetchone()
        return bool(row)


def record_weekly_report(
    user_id: int,
    period_start: str,
    period_end: str,
    generated_by: str = "manual",
) -> int:
    upsert_user(user_id)
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            """
            INSERT INTO weekly_reports (user_id, period_start, period_end, generated_by)
            VALUES (?, ?, ?, ?)
            """,
            (user_id, period_start, period_end, generated_by),
        )
        conn.commit()
        report_id = cur.lastrowid or 0
    log_audit_event(
        user_id,
        "weekly_health_report_recorded",
        {
            "report_id": report_id,
            "period_start": period_start,
            "period_end": period_end,
            "generated_by": generated_by,
        },
        actor="system",
    )
    return int(report_id)


def delete_health_diary_data(user_id: int) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM health_medication_logs WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM health_medications WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM symptom_logs WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM health_anxiety_logs WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM weekly_reports WHERE user_id = ?", (user_id,))
        conn.execute(
            """
            UPDATE users
            SET consent_health_data = 0,
                weekly_summary_enabled = 0,
                updated_at = CURRENT_TIMESTAMP
            WHERE user_id = ?
            """,
            (user_id,),
        )
        conn.commit()
    log_audit_event(
        user_id,
        "health_diary_data_deleted",
        {"consent_health_data": False, "weekly_summary_enabled": False},
        actor="user",
    )


# ===== Crises (claimable alerts) =====


def create_crisis(user_id: Optional[int], kind: str, payload: str) -> int:
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            "INSERT INTO crises (user_id, kind, payload) VALUES (?, ?, ?)",
            (user_id, kind, payload),
        )
        conn.commit()
        crisis_id = cur.lastrowid or 0
    log_audit_event(
        user_id,
        "crisis_record_created",
        {
            "crisis_id": crisis_id,
            "kind": kind,
            "payload_hash": _sha256_hex(payload),
            "payload_length": len(payload),
        },
        actor="system",
    )
    return crisis_id


def set_crisis_message(crisis_id: int, chat_id: int, message_id: int) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE crises SET group_chat_id = ?, group_message_id = ? WHERE id = ?",
            (chat_id, message_id, crisis_id),
        )
        conn.commit()


def get_crisis(crisis_id: int) -> Optional[dict[str, Any]]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM crises WHERE id = ?", (crisis_id,)).fetchone()
        return dict(row) if row else None


def claim_crisis(crisis_id: int, manager_id: int, manager_name: str) -> bool:
    """Atomic claim. Returns True if successfully claimed, False if already taken."""
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            """
            UPDATE crises
            SET claimed_by_id = ?,
                claimed_by_name = ?,
                claimed_at = CURRENT_TIMESTAMP
            WHERE id = ? AND claimed_by_id IS NULL
            """,
            (manager_id, manager_name, crisis_id),
        )
        conn.commit()
        success = cur.rowcount > 0
    if success:
        crisis = get_crisis(crisis_id)
        log_audit_event(
            int((crisis or {}).get("user_id") or 0) or None,
            "crisis_claimed",
            {
                "crisis_id": crisis_id,
                "manager_id": manager_id,
                "manager_name": manager_name,
            },
            actor="admin",
        )
    return success


def save_questionnaire(user_id: int, answers: dict[str, Any]) -> None:
    upsert_user(user_id)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            UPDATE users SET
                questionnaire_completed = 1,
                birth_date = ?,
                gender = ?,
                city = ?,
                height_weight = ?,
                chronic_conditions = ?,
                family_mental_history = ?,
                symptoms = ?,
                symptoms_duration = ?,
                symptoms_cause = ?,
                examinations = ?,
                diagnosis = ?,
                substance_use = ?,
                data_consent = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE user_id = ?
            """,
            (
                answers.get("birth_date"),
                answers.get("gender"),
                answers.get("city"),
                answers.get("height_weight"),
                answers.get("chronic_conditions"),
                answers.get("family_mental_history"),
                answers.get("symptoms"),
                answers.get("symptoms_duration"),
                answers.get("symptoms_cause"),
                answers.get("examinations"),
                answers.get("diagnosis"),
                answers.get("substance_use"),
                int(bool(answers.get("data_consent"))),
                user_id,
            ),
        )
        conn.commit()
    log_audit_event(
        user_id,
        "questionnaire_completed",
        {
            "answers_hash": build_audit_payload_hash(answers),
            "answered_fields": sorted(list(answers.keys())),
            "data_consent": bool(answers.get("data_consent")),
        },
        actor="user",
    )


# ===== Therapy chat (AI conversations) =====


def add_therapy_message(
    user_id: int, role: str, content: str, is_crisis: bool = False
) -> int:
    """Save a therapy chat message. role is 'user' or 'assistant'."""
    if role not in ("user", "assistant"):
        raise ValueError(f"Invalid role: {role}")
    upsert_user(user_id)
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            """
            INSERT INTO therapy_messages (user_id, role, content, is_crisis)
            VALUES (?, ?, ?, ?)
            """,
            (user_id, role, content, int(bool(is_crisis))),
        )
        conn.commit()
        message_id = cur.lastrowid or 0
    log_audit_event(
        user_id,
        "therapy_message_saved",
        {
            "therapy_message_id": message_id,
            "role": role,
            "is_crisis": bool(is_crisis),
            "content_hash": _sha256_hex(content),
            "content_length": len(content),
        },
        actor=role,
    )
    return message_id


def get_recent_therapy_messages(
    user_id: int, limit: int = 20
) -> list[dict[str, Any]]:
    """Return last `limit` messages chronologically (oldest first).

    Format suitable for OpenAI chat: [{"role": "user", "content": "..."}, ...]
    """
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT role, content FROM therapy_messages
            WHERE user_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (user_id, int(limit)),
        ).fetchall()
        rows = list(reversed(rows))
        return [{"role": r["role"], "content": r["content"]} for r in rows]


def clear_therapy_history(user_id: int) -> int:
    """Delete all therapy messages for a user. Returns number of rows deleted."""
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            "DELETE FROM therapy_messages WHERE user_id = ?", (user_id,)
        )
        conn.commit()
        return cur.rowcount


def count_therapy_messages(user_id: int) -> int:
    with sqlite3.connect(DB_PATH) as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM therapy_messages WHERE user_id = ?",
            (user_id,),
        ).fetchone()[0]


def get_therapy_memory(user_id: int) -> Optional[dict[str, Any]]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM therapy_memories WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        return dict(row) if row else None


def upsert_therapy_memory(
    user_id: int,
    memory_text: str,
    crisis_event: bool = False,
) -> None:
    upsert_user(user_id)
    crisis_ts = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S") if crisis_event else None
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO therapy_memories (
                user_id, memory_text, had_crisis, last_crisis_at, updated_at
            )
            VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(user_id) DO UPDATE SET
                memory_text = excluded.memory_text,
                had_crisis = CASE
                    WHEN therapy_memories.had_crisis = 1 OR excluded.had_crisis = 1
                    THEN 1 ELSE 0 END,
                last_crisis_at = COALESCE(
                    excluded.last_crisis_at,
                    therapy_memories.last_crisis_at
                ),
                updated_at = CURRENT_TIMESTAMP
            """,
            (user_id, memory_text, int(bool(crisis_event)), crisis_ts),
        )
        conn.commit()


def clear_therapy_memory(user_id: int) -> int:
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            "DELETE FROM therapy_memories WHERE user_id = ?",
            (user_id,),
        )
        conn.commit()
        return cur.rowcount


def create_therapy_homework(
    user_id: int,
    task_text: str,
    focus_key: str = "",
) -> int:
    upsert_user(user_id)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            UPDATE therapy_homeworks
            SET status = 'dismissed', updated_at = CURRENT_TIMESTAMP
            WHERE user_id = ? AND status = 'suggested'
            """,
            (user_id,),
        )
        cur = conn.execute(
            """
            INSERT INTO therapy_homeworks (user_id, focus_key, task_text)
            VALUES (?, ?, ?)
            """,
            (user_id, focus_key or None, task_text.strip()),
        )
        conn.commit()
        homework_id = cur.lastrowid or 0
    log_audit_event(
        user_id,
        "therapy_homework_suggested",
        {
            "homework_id": homework_id,
            "focus_key": focus_key or "",
            "task_hash": _sha256_hex(task_text.strip()),
            "task_length": len(task_text.strip()),
        },
        actor="assistant",
    )
    return homework_id


def get_therapy_homework(homework_id: int) -> Optional[dict[str, Any]]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM therapy_homeworks WHERE id = ?",
            (homework_id,),
        ).fetchone()
        return dict(row) if row else None


def get_active_therapy_homework(user_id: int) -> Optional[dict[str, Any]]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """
            SELECT * FROM therapy_homeworks
            WHERE user_id = ? AND status = 'active'
            ORDER BY id DESC
            LIMIT 1
            """,
            (user_id,),
        ).fetchone()
        return dict(row) if row else None


def get_pending_therapy_homework_followups() -> list[dict[str, Any]]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT * FROM therapy_homeworks
            WHERE status = 'active'
              AND saved_at IS NOT NULL
              AND followup_sent_at IS NULL
              AND datetime(saved_at) <= datetime('now', '-20 hours')
            ORDER BY saved_at ASC, id ASC
            """
        ).fetchall()
        return [dict(r) for r in rows]


def save_therapy_homework(homework_id: int) -> bool:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT user_id FROM therapy_homeworks WHERE id = ?",
            (homework_id,),
        ).fetchone()
        if not row:
            return False
        user_id = int(row[0])
        conn.execute(
            """
            UPDATE therapy_homeworks
            SET status = 'dismissed', updated_at = CURRENT_TIMESTAMP
            WHERE user_id = ? AND status = 'suggested' AND id != ?
            """,
            (user_id, homework_id),
        )
        conn.execute(
            """
            UPDATE therapy_homeworks
            SET status = 'dismissed', updated_at = CURRENT_TIMESTAMP
            WHERE user_id = ? AND status = 'active' AND id != ?
            """,
            (user_id, homework_id),
        )
        cur = conn.execute(
            """
            UPDATE therapy_homeworks
            SET status = 'active',
                saved_at = CURRENT_TIMESTAMP,
                followup_sent_at = NULL,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ? AND status = 'suggested'
            """,
            (homework_id,),
        )
        conn.commit()
        success = cur.rowcount > 0
    if success:
        homework = get_therapy_homework(homework_id)
        log_audit_event(
            int((homework or {}).get("user_id") or 0) or None,
            "therapy_homework_saved",
            {"homework_id": homework_id},
            actor="user",
        )
    return success


def mark_therapy_homework_followup_sent(homework_id: int) -> bool:
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            """
            UPDATE therapy_homeworks
            SET followup_sent_at = CURRENT_TIMESTAMP,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ? AND status = 'active' AND followup_sent_at IS NULL
            """,
            (homework_id,),
        )
        conn.commit()
        success = cur.rowcount > 0
    if success:
        homework = get_therapy_homework(homework_id)
        log_audit_event(
            int((homework or {}).get("user_id") or 0) or None,
            "therapy_homework_followup_sent",
            {"homework_id": homework_id},
            actor="system",
        )
    return success


def dismiss_therapy_homework(homework_id: int) -> bool:
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            """
            UPDATE therapy_homeworks
            SET status = 'dismissed', updated_at = CURRENT_TIMESTAMP
            WHERE id = ? AND status = 'suggested'
            """,
            (homework_id,),
        )
        conn.commit()
        success = cur.rowcount > 0
    if success:
        homework = get_therapy_homework(homework_id)
        log_audit_event(
            int((homework or {}).get("user_id") or 0) or None,
            "therapy_homework_dismissed",
            {"homework_id": homework_id},
            actor="user",
        )
    return success


def complete_therapy_homework(homework_id: int) -> bool:
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            """
            UPDATE therapy_homeworks
            SET status = 'done',
                completed_at = CURRENT_TIMESTAMP,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ? AND status = 'active'
            """,
            (homework_id,),
        )
        conn.commit()
        success = cur.rowcount > 0
    if success:
        homework = get_therapy_homework(homework_id)
        log_audit_event(
            int((homework or {}).get("user_id") or 0) or None,
            "therapy_homework_completed",
            {"homework_id": homework_id},
            actor="user",
        )
    return success


def skip_therapy_homework(homework_id: int) -> bool:
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            """
            UPDATE therapy_homeworks
            SET status = 'skipped', updated_at = CURRENT_TIMESTAMP
            WHERE id = ? AND status = 'active'
            """,
            (homework_id,),
        )
        conn.commit()
        success = cur.rowcount > 0
    if success:
        homework = get_therapy_homework(homework_id)
        log_audit_event(
            int((homework or {}).get("user_id") or 0) or None,
            "therapy_homework_skipped",
            {"homework_id": homework_id},
            actor="user",
        )
    return success


def save_therapy_feedback(
    user_id: int,
    assistant_message_id: int,
    feedback: str,
) -> None:
    if feedback not in {"helped", "not_helped", "rephrase"}:
        raise ValueError(f"Unsupported therapy feedback: {feedback}")
    upsert_user(user_id)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO therapy_feedback (user_id, assistant_message_id, feedback)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id, assistant_message_id) DO UPDATE SET
                feedback = excluded.feedback,
                updated_at = CURRENT_TIMESTAMP
            """,
            (user_id, assistant_message_id, feedback),
        )
        conn.commit()
    log_audit_event(
        user_id,
        "therapy_feedback_saved",
        {
            "assistant_message_id": assistant_message_id,
            "feedback": feedback,
        },
        actor="user",
    )


# ===== Referrals =====


def set_referrer_if_unset(user_id: int, referrer_id: int) -> bool:
    """Set referrer ONLY if not already set. Self-referral blocked.

    Returns True if referrer was just set, False otherwise (already had one,
    self-referral, or invalid input).
    """
    if user_id == referrer_id or referrer_id <= 0 or user_id <= 0:
        return False
    upsert_user(user_id)
    upsert_user(referrer_id)
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            """
            UPDATE users SET referrer_id = ?
            WHERE user_id = ? AND referrer_id IS NULL
            """,
            (referrer_id, user_id),
        )
        conn.commit()
        success = cur.rowcount > 0
    if success:
        log_audit_event(
            user_id,
            "referrer_captured",
            {"referrer_id": referrer_id},
            actor="system",
        )
    return success


def get_referrer_id(user_id: int) -> Optional[int]:
    user = get_user(user_id)
    if not user:
        return None
    rid = user.get("referrer_id")
    return int(rid) if rid else None


def is_referral_bonus_paid(user_id: int) -> bool:
    """Whether the referral bonus for THIS user has already been paid to their referrer."""
    user = get_user(user_id)
    return bool(user and user.get("referral_bonus_paid"))


def mark_referral_bonus_paid(user_id: int) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE users SET referral_bonus_paid = 1 WHERE user_id = ?",
            (user_id,),
        )
        conn.commit()
    log_audit_event(
        user_id,
        "referral_bonus_marked_paid",
        {},
        actor="system",
    )


def increment_referral_count(user_id: int) -> int:
    """Increment count of successful (paid) referrals. Returns new count."""
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE users SET referral_count = COALESCE(referral_count, 0) + 1 WHERE user_id = ?",
            (user_id,),
        )
        conn.commit()
    user = get_user(user_id)
    if not user:
        return 0
    new_count = int(user.get("referral_count") or 0)
    log_audit_event(
        user_id,
        "referral_count_incremented",
        {"referral_count": new_count},
        actor="system",
    )
    return new_count


def get_referral_stats(user_id: int, bonus_days_per_referral: int = 7) -> dict[str, int]:
    """Returns {'count': N, 'bonus_days_total': N*7} for the referral panel UI."""
    user = get_user(user_id)
    count = int(user.get("referral_count") or 0) if user else 0
    return {"count": count, "bonus_days_total": count * bonus_days_per_referral}


# ===== Payments (Lava Top) =====

PAID_STATUSES = {"completed", "subscription-active"}
TERMINAL_STATUSES = PAID_STATUSES | {"failed", "cancelled", "subscription-expired", "subscription-cancelled", "subscription-failed"}


def create_payment(
    user_id: int,
    invoice_id: str,
    offer_id: str,
    amount: float,
    currency: str = "RUB",
    periodicity: str = "MONTHLY",
    status: str = "new",
    payment_url: Optional[str] = None,
) -> int:
    upsert_user(user_id)
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute(
            """
            INSERT INTO payments
                (user_id, invoice_id, offer_id, amount, currency, periodicity, status, payment_url)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (user_id, invoice_id, offer_id, amount, currency, periodicity, status, payment_url),
        )
        conn.commit()
        payment_id = cur.lastrowid or 0
    log_audit_event(
        user_id,
        "payment_created",
        {
            "payment_id": payment_id,
            "invoice_id": invoice_id,
            "offer_id": offer_id,
            "amount": amount,
            "currency": currency,
            "periodicity": periodicity,
            "status": status,
            "has_payment_url": bool(payment_url),
        },
        actor="system",
    )
    return payment_id


def update_payment_status(invoice_id: str, status: str, mark_paid: bool = False) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        if mark_paid:
            conn.execute(
                """
                UPDATE payments
                SET status = ?, paid_at = COALESCE(paid_at, CURRENT_TIMESTAMP)
                WHERE invoice_id = ?
                """,
                (status, invoice_id),
            )
        else:
            conn.execute(
                "UPDATE payments SET status = ? WHERE invoice_id = ?",
                (status, invoice_id),
            )
        conn.commit()
    payment = get_payment_by_invoice(invoice_id)
    log_audit_event(
        int((payment or {}).get("user_id") or 0) or None,
        "payment_status_updated",
        {
            "invoice_id": invoice_id,
            "status": status,
            "mark_paid": bool(mark_paid),
        },
        actor="system",
    )


def get_payment_by_invoice(invoice_id: str) -> Optional[dict[str, Any]]:
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM payments WHERE invoice_id = ?", (invoice_id,)
        ).fetchone()
        return dict(row) if row else None


def get_pending_payments(max_age_hours: int = 48) -> list[dict[str, Any]]:
    """Returns unpaid invoices created within `max_age_hours` for background polling."""
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            f"""
            SELECT * FROM payments
            WHERE status NOT IN ('completed', 'subscription-active', 'failed', 'cancelled',
                                 'subscription-expired', 'subscription-cancelled', 'subscription-failed')
              AND created_at >= datetime('now', '-{int(max_age_hours)} hours')
            ORDER BY created_at DESC
            """
        ).fetchall()
        return [dict(r) for r in rows]


def get_user_pending_payment(user_id: int) -> Optional[dict[str, Any]]:
    """Returns most recent unpaid invoice for user (for 'Проверить оплату' UX)."""
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """
            SELECT * FROM payments
            WHERE user_id = ?
              AND status NOT IN ('completed', 'subscription-active', 'failed', 'cancelled',
                                 'subscription-expired', 'subscription-cancelled', 'subscription-failed')
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (user_id,),
        ).fetchone()
        return dict(row) if row else None


def save_webhook_event(
    event_type: str,
    contract_id: str,
    user_id: Optional[int],
    payload: Optional[str] = None,
) -> bool:
    """Persist a Lava webhook event for dedup + audit.

    Returns True if inserted, False if duplicate (event_type + contract_id pair seen before).
    """
    try:
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                """
                INSERT INTO lava_webhook_events (event_type, contract_id, user_id, payload)
                VALUES (?, ?, ?, ?)
                """,
                (event_type, contract_id, user_id, payload),
            )
            conn.commit()
        log_audit_event(
            user_id,
            "lava_webhook_received",
            {
                "event_type": event_type,
                "contract_id": contract_id,
                "payload_hash": _sha256_hex(payload or ""),
                "payload_length": len(payload or ""),
            },
            actor="system",
        )
        return True
    except sqlite3.IntegrityError:
        return False


def count_paid_users() -> int:
    """Number of unique users with at least one successful payment."""
    with sqlite3.connect(DB_PATH) as conn:
        return conn.execute(
            f"""
            SELECT COUNT(DISTINCT user_id) FROM payments
            WHERE status IN ({','.join('?' * len(PAID_STATUSES))})
            """,
            tuple(PAID_STATUSES),
        ).fetchone()[0]


def build_profile_summary(user_id: int) -> str:
    """Returns user data formatted for ChatGPT system prompt context.

    Used to personalize Cozy AI replies. Returns empty string if no data.
    """
    u = get_user(user_id)
    if not u or not u.get("questionnaire_completed"):
        return ""
    parts = [
        f"Дата рождения: {u.get('birth_date') or 'не указано'}",
        f"Пол: {u.get('gender') or 'не указано'}",
        f"Город: {u.get('city') or 'не указано'}",
        f"Рост/вес: {u.get('height_weight') or 'не указано'}",
        f"Хронические заболевания: {u.get('chronic_conditions') or 'нет / не указано'}",
        f"Психические заболевания у родственников: {u.get('family_mental_history') or 'не указано'}",
        f"Симптомы: {u.get('symptoms') or 'не указано'}",
        f"Длительность симптомов: {u.get('symptoms_duration') or 'не указано'}",
        f"Предполагаемая причина: {u.get('symptoms_cause') or 'не указано'}",
        f"Обследования: {u.get('examinations') or 'не указано'}",
        f"Диагноз: {u.get('diagnosis') or 'не указано'}",
        f"Употребление ПАВ: {u.get('substance_use') or 'не указано'}",
    ]
    return "\n".join(parts)
