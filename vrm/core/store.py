"""SQLite persistence: cases, collected documents, the per-case timeline, config versions and deliveries."""
from __future__ import annotations

import json
import secrets
import sqlite3
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS cases (
    customer_id      TEXT PRIMARY KEY,   -- channel address: tg:<chat> | wa:<phone> | em:<email> | urid:<URID> (unbound)
    channel          TEXT NOT NULL,
    display_name     TEXT,
    full_name        TEXT,
    product_id       TEXT,
    state            TEXT NOT NULL,      -- conversation: consent | choose_product | ask_name | ask_profile | collecting | done
    stage            TEXT NOT NULL,      -- business: new | collecting | needs_rm | ready | delivered | complete | closed
    rm_reasons       TEXT NOT NULL DEFAULT '[]',
    created_at       TEXT NOT NULL,
    last_customer_at TEXT NOT NULL,
    last_nudge_at    TEXT,
    nudge_count      INTEGER NOT NULL DEFAULT 0,
    completed_at     TEXT,
    form_data        TEXT,                -- application form values (JSON), via A2UI form
    form_submitted_at TEXT,
    origin           TEXT,                -- who started the case: NULL = the customer messaged first, 'crm' = outreach
    crm_id           TEXT,                -- the CRM record that started it (e.g. EspoCRM Lead id)
    voice_attempt_id TEXT,                -- the outbound voice call awaiting its result (Sarvam attempt_id)
    urid             TEXT,                -- unique reference id: a correlation id, never an access credential
    config_version   TEXT,                -- the client configuration version this case is pinned to
    profile          TEXT,                -- applicant facts that decide requirements (JSON), e.g. employment_type
    consent_at       TEXT,
    opted_out_at     TEXT,                -- set: no nudges, calls or outreach until the customer opts back in
    delivered_at     TEXT,
    phone            TEXT,                -- the customer's phone (digits with country code), for calls
    application_no   TEXT,                -- the lender's loan application number, when the CRM sends one
    email            TEXT,                -- the customer's email: where the chat link and reminders go
    last_address     TEXT,                -- the channel address the customer last wrote from
    whatsapp         TEXT                 -- the WhatsApp number the customer confirmed (e.g. on a call)
);
CREATE TABLE IF NOT EXISTS documents (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id    TEXT NOT NULL,
    requirement_id TEXT,
    status         TEXT NOT NULL,        -- accepted | rejected | flagged | partial
    doc_type       TEXT,
    data           TEXT NOT NULL,        -- extracted fields (JSON)
    reasons        TEXT NOT NULL,        -- validation messages (JSON list)
    created_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id TEXT NOT NULL,
    direction   TEXT NOT NULL,           -- in | out | system
    kind        TEXT NOT NULL,           -- text | file | nudge | validation | escalation | delivery | consent ...
    text        TEXT,
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS case_addresses (  -- one application, many channels: other addresses of the same case
    address     TEXT PRIMARY KEY,        -- e.g. tg:12345 or wc:<session>
    case_id     TEXT NOT NULL,           -- the case's customer_id
    linked_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS config_versions (
    version     TEXT PRIMARY KEY,
    content     TEXT NOT NULL,           -- the YAML exactly as loaded
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS seen_events (  -- webhook de-duplication across restarts
    key         TEXT PRIMARY KEY,
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS policy_drafts (  -- policy PDF -> generated configuration, awaiting approval
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    filename        TEXT NOT NULL,
    sha256          TEXT NOT NULL,
    pages           TEXT NOT NULL,       -- extracted text per page (JSON list), for source checks
    status          TEXT NOT NULL,       -- extracting | draft | failed | published
    extraction      TEXT,                -- the model's structured reading (JSON)
    config_yaml     TEXT,                -- the generated configuration (editable by the reviewer)
    edited          INTEGER NOT NULL DEFAULT 0,
    resolutions     TEXT NOT NULL DEFAULT '{}',  -- issue key -> {note, by, at}
    error           TEXT,
    uploaded_by     TEXT,
    approved_by     TEXT,
    approval_note   TEXT,
    published_version TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_specs (  -- agents designed with the copilot (Markdown specs, config/agents/)
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    kind        TEXT NOT NULL,           -- chat | voice
    source      TEXT NOT NULL,           -- "active" or "draft:<id>"
    answers     TEXT NOT NULL,           -- the interview (JSON)
    markdown    TEXT NOT NULL,
    path        TEXT,
    created_by  TEXT,
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS telegram_contacts (  -- numbers customers shared with the bot (their own, checked by Telegram)
    phone       TEXT PRIMARY KEY,        -- digits with country code, like cases.phone
    address     TEXT NOT NULL,           -- tg:<chat id>
    name        TEXT,
    shared_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS users (  -- console accounts: RMs, approvers, admins
    username            TEXT PRIMARY KEY,
    name                TEXT NOT NULL,
    role                TEXT NOT NULL,       -- admin | rm
    password_hash       TEXT NOT NULL,       -- scrypt, per-user salt (vrm/console/accounts.py)
    disabled            INTEGER NOT NULL DEFAULT 0,
    created_at          TEXT NOT NULL,
    password_changed_at TEXT
);
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS deliveries (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    urid            TEXT NOT NULL,
    customer_id     TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    status          TEXT NOT NULL,       -- pending | unknown | acknowledged | failed
    attempts        INTEGER NOT NULL DEFAULT 0,
    ack_id          TEXT,
    last_error      TEXT,
    payload         TEXT NOT NULL,       -- the package exactly as sent (JSON)
    next_attempt_at TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
"""
URID_ALPHABET = "ABCDEFGHJKMNPQRSTVWXYZ23456789"  # no 0/O, 1/I/L, U: safe to read out on a call


@dataclass
class Case:
    customer_id: str
    channel: str
    display_name: str | None
    full_name: str | None
    product_id: str | None
    state: str
    stage: str
    rm_reasons: list[str]
    created_at: datetime
    last_customer_at: datetime
    last_nudge_at: datetime | None
    nudge_count: int
    completed_at: datetime | None
    form_data: dict | None = None
    form_submitted_at: datetime | None = None
    origin: str | None = None
    crm_id: str | None = None
    voice_attempt_id: str | None = None
    urid: str | None = None
    config_version: str | None = None
    profile: dict = field(default_factory=dict)
    consent_at: datetime | None = None
    opted_out_at: datetime | None = None
    delivered_at: datetime | None = None
    phone: str | None = None
    application_no: str | None = None
    email: str | None = None
    last_address: str | None = None
    whatsapp: str | None = None
    rm_handler: str | None = None        # the RM talking with the customer directly (the Virtual RM is paused)
    crm_status: str | None = None        # the Virtual RM status last written to the CRM record

    @property
    def customer_has_replied(self) -> bool:
        """False for an outreach case until the customer's first message (_touch moves last_customer_at)."""
        return self.origin != "crm" or self.last_customer_at > self.created_at

    @property
    def bound(self) -> bool:
        """False while a case created by the CRM or case API waits for the customer to open their link."""
        return not self.customer_id.startswith("urid:")


@dataclass
class StoredDocument:
    id: int
    requirement_id: str | None
    status: str
    doc_type: str | None
    data: dict
    reasons: list[str] = field(default_factory=list)


def _dt(v: str | None) -> datetime | None:
    return datetime.fromisoformat(v) if v else None


class _Rows:
    """A statement's result, read in full while the connection was held: rows, lastrowid and rowcount."""

    def __init__(self, cursor: sqlite3.Cursor):
        self.rows, self.lastrowid, self.rowcount = cursor.fetchall(), cursor.lastrowid, cursor.rowcount

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self) -> list:
        return list(self.rows)

    def __iter__(self):
        return iter(self.rows)


class LockedConnection:
    """One SQLite connection shared by the event loop and FastAPI's worker threads (sync routes run there).

    sqlite3 objects must not be used by two threads at once ("bad parameter or other API misuse"), so every call
    holds a lock and a query's rows are read before it is released. `with db:` holds it for the whole transaction.
    """

    def __init__(self, conn: sqlite3.Connection):
        self._conn, self._lock = conn, threading.RLock()

    def execute(self, sql: str, params=()) -> _Rows:
        with self._lock:
            return _Rows(self._conn.execute(sql, params))

    def executescript(self, script: str) -> None:
        with self._lock:
            self._conn.executescript(script)

    def commit(self) -> None:
        with self._lock:
            self._conn.commit()

    def __enter__(self):
        self._lock.acquire()
        self._conn.__enter__()
        return self

    def __exit__(self, *exc):
        try:
            return self._conn.__exit__(*exc)
        finally:
            self._lock.release()


class Store:
    def __init__(self, path: str | Path = "vrm.db"):
        conn = sqlite3.connect(str(path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        self.db = LockedConnection(conn)
        self.db.executescript(SCHEMA)
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(cases)")}
        for col in ("form_data", "form_submitted_at", "origin", "crm_id", "voice_attempt_id", "urid",
                    "config_version", "profile", "consent_at", "opted_out_at", "delivered_at", "phone", "application_no", "email", "last_address", "whatsapp", "rm_handler",
                    "crm_status"):  # migrate older dbs
            if col not in cols:
                self.db.execute(f"ALTER TABLE cases ADD COLUMN {col} TEXT")
        for row in self.db.execute("SELECT customer_id, created_at FROM cases WHERE urid IS NULL").fetchall():
            self.db.execute("UPDATE cases SET urid=? WHERE customer_id=?",
                            (self.new_urid(datetime.fromisoformat(row["created_at"])), row["customer_id"]))
        self.db.execute("CREATE UNIQUE INDEX IF NOT EXISTS cases_urid ON cases(urid)")
        if "editors" not in {r[1] for r in self.db.execute("PRAGMA table_info(policy_drafts)")}:  # migrate older dbs
            self.db.execute("ALTER TABLE policy_drafts ADD COLUMN editors TEXT NOT NULL DEFAULT '[]'")
        self.db.commit()

    # ---- cases -------------------------------------------------------------
    def new_urid(self, now: datetime) -> str:
        while True:
            urid = f"VRM{now:%y%m%d}-" + "".join(secrets.choice(URID_ALPHABET) for _ in range(6))
            if not self.db.execute("SELECT 1 FROM cases WHERE urid=?", (urid,)).fetchone():
                return urid

    # ---- one application, many channels ------------------------------------
    def case_id(self, address: str) -> str:
        """The case an address belongs to: its own, or the one it was linked to from another channel."""
        if self.db.execute("SELECT 1 FROM cases WHERE customer_id=?", (address,)).fetchone():
            return address
        row = self.db.execute("SELECT case_id FROM case_addresses WHERE address=?", (address,)).fetchone()
        return row["case_id"] if row else address

    def link_address(self, address: str, case_id: str, now: datetime) -> None:
        self.db.execute("INSERT OR REPLACE INTO case_addresses (address, case_id, linked_at) VALUES (?,?,?)",
                        (address, case_id, now.isoformat()))
        self.db.commit()

    def unlink_address(self, address: str) -> None:
        self.db.execute("DELETE FROM case_addresses WHERE address=?", (address,))
        self.db.commit()

    def addresses(self, case_id: str) -> list[str]:
        """Every channel address of a case: its own first, then the linked ones in the order they joined."""
        rows = self.db.execute("SELECT address FROM case_addresses WHERE case_id=? ORDER BY linked_at, address",
                               (case_id,))
        return [case_id] + [r["address"] for r in rows]

    def get_case(self, customer_id: str) -> Case | None:
        row = self.db.execute("SELECT * FROM cases WHERE customer_id=?", (self.case_id(customer_id),)).fetchone()
        return self._case(row) if row else None

    def get_case_by_urid(self, urid: str) -> Case | None:
        row = self.db.execute("SELECT * FROM cases WHERE urid=?", (urid,)).fetchone()
        return self._case(row) if row else None

    def open_case_for_loan(self, application_no: str) -> Case | None:
        """The open case for a loan application number: one loan, one conversation."""
        row = self.db.execute("SELECT * FROM cases WHERE application_no=? AND stage NOT IN ('closed', 'delivered') "
                              "ORDER BY created_at DESC LIMIT 1", (application_no,)).fetchone()
        return self._case(row) if row else None

    def open_case_for_crm(self, crm_id: str) -> Case | None:
        row = self.db.execute("SELECT * FROM cases WHERE crm_id=? AND stage NOT IN ('closed', 'delivered') "
                              "ORDER BY created_at DESC LIMIT 1", (crm_id,)).fetchone()
        return self._case(row) if row else None

    def create_case(self, customer_id: str, channel: str, display_name: str | None, now: datetime, *,
                    origin: str | None = None, crm_id: str | None = None, config_version: str | None = None,
                    profile: dict | None = None, urid: str | None = None, phone: str | None = None,
                    application_no: str | None = None, email: str | None = None) -> Case:
        self.db.execute("DELETE FROM case_addresses WHERE address=?", (customer_id,))  # the address gets its own case
        self.db.execute("DELETE FROM documents WHERE customer_id=?", (customer_id,))
        self.db.execute("DELETE FROM cases WHERE customer_id=?", (customer_id,))
        self.db.execute(
            "INSERT OR REPLACE INTO cases (customer_id, channel, display_name, state, stage, created_at,"
            " last_customer_at, origin, crm_id, urid, config_version, profile, phone, application_no, email)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (customer_id, channel, display_name, "choose_product", "new", now.isoformat(), now.isoformat(),
             origin, crm_id, urid or self.new_urid(now), config_version, json.dumps(profile or {}), phone,
             application_no, email),
        )
        self.db.commit()
        return self.get_case(customer_id)

    def rekey(self, old_id: str, new_id: str, channel: str) -> None:
        """Move a case (and its documents, timeline and deliveries) to a new channel address."""
        with self.db:
            for table in ("documents", "events", "deliveries"):
                self.db.execute(f"UPDATE {table} SET customer_id=? WHERE customer_id=?", (new_id, old_id))
            self.db.execute("UPDATE cases SET customer_id=?, channel=? WHERE customer_id=?", (new_id, channel, old_id))
            self.db.execute("DELETE FROM case_addresses WHERE address=?", (new_id,))
            self.db.execute("UPDATE case_addresses SET case_id=? WHERE case_id=?", (new_id, old_id))

    def update_case(self, customer_id: str, **fields) -> None:
        for key in ("rm_reasons", "form_data", "profile"):
            if key in fields:
                fields[key] = json.dumps(fields[key])
        for k, v in list(fields.items()):
            if isinstance(v, datetime):
                fields[k] = v.isoformat()
        cols = ", ".join(f"{k}=?" for k in fields)
        self.db.execute(f"UPDATE cases SET {cols} WHERE customer_id=?", (*fields.values(), self.case_id(customer_id)))
        self.db.commit()

    def cases_for_crm(self, skip_statuses: tuple[str, ...] = ()) -> list[Case]:
        """Cases created from a CRM record, except those whose CRM status is one of skip_statuses."""
        marks = ",".join("?" * len(skip_statuses)) or "NULL"
        return [self._case(r) for r in self.db.execute(
            f"SELECT * FROM cases WHERE crm_id IS NOT NULL AND COALESCE(crm_status, '') NOT IN ({marks}) "
            "ORDER BY created_at", skip_statuses)]

    def claim_voice_attempt(self, customer_id: str, attempt: str) -> bool:
        """Clear the pending call attempt only if it is exactly `attempt`, in one statement: of two callers presenting
        the same attempt, only one gets True."""
        with self.db:
            done = self.db.execute("UPDATE cases SET voice_attempt_id=NULL WHERE customer_id=? AND voice_attempt_id=?",
                                   (customer_id, attempt))
        return done.rowcount == 1

    def all_cases(self) -> list[Case]:
        return [self._case(r) for r in self.db.execute("SELECT * FROM cases ORDER BY created_at")]

    @staticmethod
    def _case(r: sqlite3.Row) -> Case:
        return Case(
            customer_id=r["customer_id"], channel=r["channel"], display_name=r["display_name"],
            full_name=r["full_name"], product_id=r["product_id"], state=r["state"], stage=r["stage"],
            rm_reasons=json.loads(r["rm_reasons"]), created_at=_dt(r["created_at"]),
            last_customer_at=_dt(r["last_customer_at"]), last_nudge_at=_dt(r["last_nudge_at"]),
            nudge_count=r["nudge_count"], completed_at=_dt(r["completed_at"]),
            form_data=json.loads(r["form_data"]) if r["form_data"] else None,
            form_submitted_at=_dt(r["form_submitted_at"]),
            origin=r["origin"], crm_id=r["crm_id"], voice_attempt_id=r["voice_attempt_id"],
            urid=r["urid"], config_version=r["config_version"],
            profile=json.loads(r["profile"]) if r["profile"] else {},
            consent_at=_dt(r["consent_at"]), opted_out_at=_dt(r["opted_out_at"]), delivered_at=_dt(r["delivered_at"]),
            phone=r["phone"], application_no=r["application_no"], email=r["email"],
            last_address=r["last_address"], whatsapp=r["whatsapp"],
            rm_handler=r["rm_handler"], crm_status=r["crm_status"],
        )

    # ---- documents ---------------------------------------------------------
    def add_document(self, customer_id: str, requirement_id: str | None, status: str, doc_type: str | None,
                     data: dict, reasons: list[str], now: datetime) -> None:
        customer_id = self.case_id(customer_id)
        self.db.execute(
            "INSERT INTO documents (customer_id, requirement_id, status, doc_type, data, reasons, created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (customer_id, requirement_id, status, doc_type, json.dumps(data), json.dumps(reasons), now.isoformat()),
        )
        self.db.commit()

    def documents(self, customer_id: str) -> list[StoredDocument]:
        rows = self.db.execute("SELECT * FROM documents WHERE customer_id=? ORDER BY id", (self.case_id(customer_id),))
        return [StoredDocument(r["id"], r["requirement_id"], r["status"], r["doc_type"],
                               json.loads(r["data"]), json.loads(r["reasons"])) for r in rows]

    # ---- timeline ----------------------------------------------------------
    def log(self, customer_id: str, direction: str, kind: str, text: str, now: datetime) -> None:
        customer_id = self.case_id(customer_id)
        self.db.execute("INSERT INTO events (customer_id, direction, kind, text, created_at) VALUES (?,?,?,?,?)",
                        (customer_id, direction, kind, text, now.isoformat()))
        self.db.commit()

    def timeline(self, customer_id: str) -> list[sqlite3.Row]:
        return list(self.db.execute("SELECT * FROM events WHERE customer_id=? ORDER BY id", (self.case_id(customer_id),)))

    # ---- config versions ----------------------------------------------------
    def save_config_version(self, version: str, content: str, now: datetime) -> None:
        self.db.execute("INSERT OR IGNORE INTO config_versions (version, content, created_at) VALUES (?,?,?)",
                        (version, content, now.isoformat()))
        self.db.commit()

    def config_content(self, version: str) -> str | None:
        row = self.db.execute("SELECT content FROM config_versions WHERE version=?", (version,)).fetchone()
        return row["content"] if row else None

    # ---- agents designed in the builder ---------------------------------------------
    def add_agent_spec(self, name: str, kind: str, source: str, answers: dict, markdown: str, created_by: str | None,
                       now: datetime) -> int:
        cur = self.db.execute("INSERT INTO agent_specs (name, kind, source, answers, markdown, created_by, created_at)"
                              " VALUES (?,?,?,?,?,?,?)",
                              (name, kind, source, json.dumps(answers), markdown, created_by, now.isoformat()))
        self.db.commit()
        return cur.lastrowid

    def set_agent_spec_path(self, spec_id: int, path: str) -> None:
        self.db.execute("UPDATE agent_specs SET path=? WHERE id=?", (path, spec_id))
        self.db.commit()

    def agent_spec(self, spec_id: int) -> dict | None:
        row = self.db.execute("SELECT * FROM agent_specs WHERE id=?", (spec_id,)).fetchone()
        return dict(row) | {"answers": json.loads(row["answers"])} if row else None

    def agent_specs(self) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT id, name, kind, source, path, created_by, created_at FROM agent_specs ORDER BY id DESC")]

    # ---- Telegram: phone number -> chat ------------------------------------------
    def save_telegram_contact(self, phone: str, address: str, name: str | None, now: datetime) -> None:
        self.db.execute("INSERT OR REPLACE INTO telegram_contacts (phone, address, name, shared_at) VALUES (?,?,?,?)",
                        (phone, address, name, now.isoformat()))
        self.db.commit()

    def telegram_address_for(self, phone: str) -> str | None:
        row = self.db.execute("SELECT address FROM telegram_contacts WHERE phone=?", (phone,)).fetchone()
        return row["address"] if row else None

    def telegram_phone_for(self, address: str) -> str | None:
        row = self.db.execute("SELECT phone FROM telegram_contacts WHERE address=?", (address,)).fetchone()
        return row["phone"] if row else None

    def open_cases_for_phone(self, phone: str) -> list[Case]:
        rows = self.db.execute("SELECT * FROM cases WHERE phone=? AND stage NOT IN ('closed', 'delivered', 'complete')"
                               " ORDER BY created_at DESC", (phone,))
        return [self._case(r) for r in rows]

    # ---- console accounts ----------------------------------------------------
    def add_user(self, username: str, name: str, role: str, password_hash: str, created_at: str) -> None:
        self.db.execute("INSERT INTO users (username, name, role, password_hash, created_at) VALUES (?,?,?,?,?)",
                        (username, name, role, password_hash, created_at))
        self.db.commit()

    def get_user(self, username: str):
        return self.db.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()

    def users(self) -> list:
        return list(self.db.execute("SELECT * FROM users ORDER BY created_at, username"))

    def user_count(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM users").fetchone()[0]

    def update_user(self, username: str, **fields) -> None:
        cols = ", ".join(f"{k}=?" for k in fields)
        self.db.execute(f"UPDATE users SET {cols} WHERE username=?", (*fields.values(), username))
        self.db.commit()

    # ---- settings ----------------------------------------------------------
    def setting(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def set_setting(self, key: str, value: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?,?)", (key, value))
        self.db.commit()

    # ---- policy drafts ------------------------------------------------------
    def create_policy_draft(self, filename: str, sha256: str, pages: list[str], uploaded_by: str | None,
                            now: datetime) -> int:
        cur = self.db.execute(
            "INSERT INTO policy_drafts (filename, sha256, pages, status, uploaded_by, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (filename, sha256, json.dumps(pages), "extracting", uploaded_by, now.isoformat(), now.isoformat()))
        self.db.commit()
        return cur.lastrowid

    def policy_draft(self, draft_id: int) -> dict | None:
        row = self.db.execute("SELECT * FROM policy_drafts WHERE id=?", (draft_id,)).fetchone()
        if not row:
            return None
        d = dict(row)
        d["pages"] = json.loads(d["pages"])
        d["extraction"] = json.loads(d["extraction"]) if d["extraction"] else None
        d["resolutions"] = json.loads(d["resolutions"])
        d["editors"] = json.loads(d.get("editors") or "[]")  # everyone who edited it: none of them may approve it
        return d

    def policy_drafts(self) -> list[dict]:
        rows = self.db.execute("SELECT id, filename, status, uploaded_by, approved_by, published_version, created_at, "
                               "updated_at FROM policy_drafts ORDER BY id DESC")
        return [dict(r) for r in rows]

    def update_policy_draft(self, draft_id: int, now: datetime, **fields) -> None:
        for key in ("extraction", "resolutions", "editors"):
            if key in fields:
                fields[key] = json.dumps(fields[key])
        fields["updated_at"] = now.isoformat()
        cols = ", ".join(f"{k}=?" for k in fields)
        self.db.execute(f"UPDATE policy_drafts SET {cols} WHERE id=?", (*fields.values(), draft_id))
        self.db.commit()

    # ---- webhook de-duplication --------------------------------------------
    def first_time(self, key: str, now: datetime) -> bool:
        """True the first time a key is seen; False for every repeat (e.g. a redelivered webhook)."""
        cur = self.db.execute("INSERT OR IGNORE INTO seen_events (key, created_at) VALUES (?,?)", (key, now.isoformat()))
        self.db.commit()
        return cur.rowcount == 1

    # ---- deliveries ---------------------------------------------------------
    def create_delivery(self, urid: str, customer_id: str, key: str, payload: dict, now: datetime) -> sqlite3.Row:
        self.db.execute(
            "INSERT OR IGNORE INTO deliveries (urid, customer_id, idempotency_key, status, payload, next_attempt_at,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (urid, customer_id, key, "pending", json.dumps(payload), now.isoformat(), now.isoformat(), now.isoformat()))
        self.db.commit()
        return self.delivery(key)

    def delivery(self, key: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM deliveries WHERE idempotency_key=?", (key,)).fetchone()

    def latest_delivery(self, urid: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM deliveries WHERE urid=? ORDER BY id DESC LIMIT 1", (urid,)).fetchone()

    def update_delivery(self, key: str, now: datetime, **fields) -> None:
        fields["updated_at"] = now.isoformat()
        for k, v in list(fields.items()):
            if isinstance(v, datetime):
                fields[k] = v.isoformat()
        cols = ", ".join(f"{k}=?" for k in fields)
        self.db.execute(f"UPDATE deliveries SET {cols} WHERE idempotency_key=?", (*fields.values(), key))
        self.db.commit()

    def due_deliveries(self, now: datetime) -> list[sqlite3.Row]:
        return list(self.db.execute("SELECT * FROM deliveries WHERE status IN ('pending', 'unknown') "
                                    "AND next_attempt_at <= ? ORDER BY id", (now.isoformat(),)))
