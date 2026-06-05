-- CozyMind public database schema
-- Generated from the local development database without user data.

CREATE TABLE users (
    user_id INTEGER PRIMARY KEY,
    questionnaire_completed INTEGER DEFAULT 0,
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
    data_consent INTEGER,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
, substance_use TEXT, summary_30d_sent_at TIMESTAMP, subscription_until TEXT, referrer_id INTEGER, referral_count INTEGER DEFAULT 0, referral_bonus_paid INTEGER DEFAULT 0, start_disclaimer_sent INTEGER DEFAULT 0, timezone TEXT DEFAULT 'Europe/Moscow', consent_health_data INTEGER DEFAULT 0, weekly_summary_enabled INTEGER DEFAULT 0);

CREATE TABLE anxiety_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    level INTEGER NOT NULL CHECK(level >= 1 AND level <= 10),
    logged_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES users(user_id)
);

CREATE TABLE meds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    dose TEXT,
    start_date TEXT,
    effect TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, reminder_times TEXT,
    FOREIGN KEY (user_id) REFERENCES users(user_id)
);

CREATE TABLE crises (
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

CREATE TABLE payments (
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

CREATE TABLE lava_webhook_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    contract_id TEXT,
    user_id INTEGER,
    payload TEXT,
    received_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(event_type, contract_id)
);

CREATE TABLE therapy_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('user', 'assistant')),
    content TEXT NOT NULL,
    is_crisis INTEGER DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES users(user_id)
);

CREATE TABLE therapy_memories (
    user_id INTEGER PRIMARY KEY,
    memory_text TEXT,
    had_crisis INTEGER DEFAULT 0,
    last_crisis_at TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES users(user_id)
);

CREATE TABLE med_reminder_events (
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

CREATE TABLE therapy_homeworks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    focus_key TEXT,
    task_text TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'suggested'
        CHECK(status IN ('suggested', 'active', 'done', 'dismissed', 'skipped')),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    saved_at TIMESTAMP,
    completed_at TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, followup_sent_at TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES users(user_id)
);

CREATE TABLE therapy_feedback (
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

CREATE TABLE audit_events (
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

CREATE TABLE books_chat_members (
    user_id INTEGER PRIMARY KEY,
    invite_link TEXT,
    approved_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    removed_at TIMESTAMP,
    removal_reason TEXT,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES users(user_id)
);

CREATE TABLE health_anxiety_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    date TEXT NOT NULL,
    anxiety_level INTEGER NOT NULL CHECK(anxiety_level >= 0 AND anxiety_level <= 10),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES users(user_id),
    UNIQUE(user_id, date)
);

CREATE TABLE symptom_logs (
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

CREATE TABLE health_medications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    medication_name TEXT NOT NULL,
    dosage TEXT NOT NULL,
    active INTEGER DEFAULT 1,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES users(user_id)
);

CREATE TABLE health_medication_logs (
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

CREATE TABLE weekly_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    period_start TEXT NOT NULL,
    period_end TEXT NOT NULL,
    generated_by TEXT NOT NULL DEFAULT 'manual',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES users(user_id)
);