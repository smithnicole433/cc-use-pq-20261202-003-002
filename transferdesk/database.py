"""为名册、派遣与交接证据提供一致的读写事务。"""

from contextlib import contextmanager
from pathlib import Path
import sqlite3

from .contract import Fault

SCHEMA_VERSION = 2
SCHEMA = """
CREATE TABLE employers(
    code TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('facility','carrier','household')),
    region TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1))
);
CREATE TABLE workers(
    code TEXT PRIMARY KEY,
    employer TEXT NOT NULL REFERENCES employers(code),
    role TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1)),
    epoch INTEGER NOT NULL DEFAULT 1,
    display TEXT NOT NULL
);
CREATE INDEX worker_employer_idx ON workers(employer,code);
CREATE TABLE worker_certificates(
    code TEXT PRIMARY KEY,
    worker TEXT NOT NULL REFERENCES workers(code),
    start INTEGER NOT NULL,
    finish INTEGER NOT NULL CHECK(finish > start),
    revoked INTEGER,
    issued_at INTEGER NOT NULL
);
CREATE INDEX worker_cert_lookup ON worker_certificates(worker,start,finish);
CREATE TABLE badges(
    code TEXT PRIMARY KEY,
    worker TEXT NOT NULL REFERENCES workers(code),
    issued_at INTEGER NOT NULL,
    valid_until INTEGER NOT NULL CHECK(valid_until > issued_at),
    withdrawn INTEGER,
    person_epoch INTEGER NOT NULL
);
CREATE INDEX badge_worker_idx ON badges(worker,withdrawn);
CREATE TABLE challenges(
    nonce TEXT PRIMARY KEY,
    badge TEXT NOT NULL REFERENCES badges(code),
    certificate TEXT NOT NULL REFERENCES worker_certificates(code),
    person_epoch INTEGER NOT NULL,
    issued_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('open','used','invalid')),
    purpose TEXT NOT NULL,
    command_digest TEXT NOT NULL
);
CREATE INDEX challenges_badge_idx ON challenges(badge,state,expires_at);
CREATE TABLE vehicles(
    code TEXT PRIMARY KEY,
    carrier TEXT NOT NULL REFERENCES employers(code),
    label TEXT NOT NULL,
    capabilities TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1)),
    epoch INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX vehicle_carrier_idx ON vehicles(carrier,enabled);
CREATE TABLE vehicle_certificates(
    code TEXT PRIMARY KEY,
    vehicle TEXT NOT NULL REFERENCES vehicles(code),
    start INTEGER NOT NULL,
    finish INTEGER NOT NULL CHECK(finish > start),
    revoked INTEGER,
    issued_at INTEGER NOT NULL
);
CREATE INDEX veh_cert_lookup ON vehicle_certificates(vehicle,start,finish);
CREATE TABLE trips(
    code TEXT PRIMARY KEY,
    sender TEXT NOT NULL REFERENCES employers(code),
    destination TEXT NOT NULL REFERENCES employers(code),
    receiver TEXT NOT NULL REFERENCES workers(code),
    patient_alias TEXT NOT NULL,
    carrier TEXT NOT NULL REFERENCES employers(code),
    window_start INTEGER NOT NULL,
    window_end INTEGER NOT NULL CHECK(window_end > window_start),
    equipment TEXT NOT NULL,
    stage TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    current_plan TEXT REFERENCES plans(code),
    custody_org TEXT NOT NULL REFERENCES employers(code),
    custody_worker TEXT REFERENCES workers(code),
    suspended INTEGER NOT NULL DEFAULT 0 CHECK(suspended IN (0,1)),
    suspend_reason TEXT,
    created_at INTEGER NOT NULL,
    changed_at INTEGER NOT NULL
);
CREATE INDEX trip_sender_idx ON trips(sender,code);
CREATE INDEX trip_destination_idx ON trips(destination,code);
CREATE INDEX trip_carrier_idx ON trips(carrier,stage,code);
CREATE TABLE plans(
    code TEXT PRIMARY KEY,
    trip TEXT NOT NULL REFERENCES trips(code),
    dispatcher TEXT NOT NULL REFERENCES workers(code),
    driver TEXT NOT NULL REFERENCES workers(code),
    driver_certificate TEXT NOT NULL REFERENCES worker_certificates(code),
    driver_epoch INTEGER NOT NULL,
    escort TEXT NOT NULL REFERENCES workers(code),
    escort_certificate TEXT NOT NULL REFERENCES worker_certificates(code),
    escort_epoch INTEGER NOT NULL,
    vehicle TEXT NOT NULL REFERENCES vehicles(code),
    vehicle_certificate TEXT NOT NULL REFERENCES vehicle_certificates(code),
    vehicle_epoch INTEGER NOT NULL,
    issued_at INTEGER NOT NULL,
    closed_at INTEGER,
    close_reason TEXT
);
CREATE INDEX plans_busy_driver ON plans(driver,closed_at);
CREATE INDEX plans_busy_escort ON plans(escort,closed_at);
CREATE INDEX plans_busy_vehicle ON plans(vehicle,closed_at);
CREATE INDEX plans_trip_idx ON plans(trip,issued_at);
CREATE TABLE acknowledgments(
    plan TEXT NOT NULL REFERENCES plans(code),
    worker TEXT NOT NULL REFERENCES workers(code),
    certificate TEXT NOT NULL REFERENCES worker_certificates(code),
    badge TEXT NOT NULL REFERENCES badges(code),
    affirmed_at INTEGER NOT NULL,
    PRIMARY KEY(plan,worker)
);
CREATE TABLE ceremonies(
    code TEXT PRIMARY KEY,
    trip TEXT NOT NULL REFERENCES trips(code),
    plan TEXT NOT NULL REFERENCES plans(code),
    stage TEXT NOT NULL CHECK(stage IN ('pickup','arrival')),
    trip_version INTEGER NOT NULL,
    starter TEXT NOT NULL REFERENCES workers(code),
    starter_org TEXT NOT NULL REFERENCES employers(code),
    starter_epoch INTEGER NOT NULL,
    starter_badge TEXT NOT NULL REFERENCES badges(code),
    starter_certificate TEXT NOT NULL REFERENCES worker_certificates(code),
    counterpart TEXT NOT NULL REFERENCES workers(code),
    started_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('open','completed','void')),
    changed_at INTEGER NOT NULL,
    reason TEXT
);
CREATE UNIQUE INDEX ceremony_one_open ON ceremonies(trip) WHERE state='open';
CREATE TABLE receiver_changes(
    code TEXT PRIMARY KEY,
    trip TEXT NOT NULL REFERENCES trips(code),
    proposer TEXT NOT NULL REFERENCES workers(code),
    candidate TEXT NOT NULL REFERENCES workers(code),
    planner TEXT REFERENCES workers(code),
    state TEXT NOT NULL CHECK(state IN ('proposed','confirmed','accepted','withdrawn','expired')),
    proposed_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    confirmed_at INTEGER,
    decided_at INTEGER
);
CREATE UNIQUE INDEX receiver_change_one_open ON receiver_changes(trip) WHERE state IN ('proposed','confirmed');
CREATE INDEX receiver_change_proposer_idx ON receiver_changes(proposer,code);
CREATE INDEX receiver_change_candidate_idx ON receiver_changes(candidate,code);
CREATE TABLE custody_receipts(
    seq INTEGER PRIMARY KEY,
    ceremony TEXT NOT NULL UNIQUE REFERENCES ceremonies(code),
    trip TEXT NOT NULL REFERENCES trips(code),
    plan TEXT NOT NULL REFERENCES plans(code),
    stage TEXT NOT NULL,
    first_worker TEXT NOT NULL REFERENCES workers(code),
    first_badge TEXT NOT NULL REFERENCES badges(code),
    first_certificate TEXT NOT NULL REFERENCES worker_certificates(code),
    second_worker TEXT NOT NULL REFERENCES workers(code),
    second_badge TEXT NOT NULL REFERENCES badges(code),
    second_certificate TEXT NOT NULL REFERENCES worker_certificates(code),
    sender TEXT NOT NULL REFERENCES employers(code),
    destination TEXT NOT NULL REFERENCES employers(code),
    carrier TEXT NOT NULL REFERENCES employers(code),
    from_employer TEXT NOT NULL REFERENCES employers(code),
    to_employer TEXT NOT NULL REFERENCES employers(code),
    old_version INTEGER NOT NULL,
    new_version INTEGER NOT NULL,
    transferred_at INTEGER NOT NULL,
    UNIQUE(trip,stage)
);
CREATE INDEX custody_receipt_trip_idx ON custody_receipts(trip,seq);
CREATE TABLE events(
    seq INTEGER PRIMARY KEY,
    at INTEGER NOT NULL,
    action TEXT NOT NULL,
    actor TEXT NOT NULL,
    trip TEXT REFERENCES trips(code),
    subject TEXT NOT NULL,
    facts TEXT NOT NULL,
    audiences TEXT NOT NULL,
    prev TEXT NOT NULL,
    checksum TEXT NOT NULL UNIQUE
);
CREATE TABLE event_access(
    employer TEXT NOT NULL REFERENCES employers(code),
    seq INTEGER NOT NULL REFERENCES events(seq),
    PRIMARY KEY(employer,seq)
);
CREATE TRIGGER receipt_immutable_update BEFORE UPDATE ON custody_receipts
BEGIN SELECT RAISE(ABORT,'immutable'); END;
CREATE TRIGGER receipt_immutable_delete BEFORE DELETE ON custody_receipts
BEGIN SELECT RAISE(ABORT,'immutable'); END;
CREATE TRIGGER event_immutable_update BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT,'immutable'); END;
CREATE TRIGGER event_immutable_delete BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT,'immutable'); END;
CREATE TABLE actions(
    worker TEXT NOT NULL REFERENCES workers(code),
    identifier TEXT NOT NULL,
    digest TEXT NOT NULL,
    result TEXT NOT NULL,
    decided_at INTEGER NOT NULL,
    PRIMARY KEY(worker,identifier)
);
"""

MIGRATIONS = {
    1: """
CREATE TABLE receiver_changes(
    code TEXT PRIMARY KEY,
    trip TEXT NOT NULL REFERENCES trips(code),
    proposer TEXT NOT NULL REFERENCES workers(code),
    candidate TEXT NOT NULL REFERENCES workers(code),
    planner TEXT REFERENCES workers(code),
    state TEXT NOT NULL CHECK(state IN ('proposed','confirmed','accepted','withdrawn','expired')),
    proposed_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    confirmed_at INTEGER,
    decided_at INTEGER
);
CREATE UNIQUE INDEX receiver_change_one_open ON receiver_changes(trip) WHERE state IN ('proposed','confirmed');
CREATE INDEX receiver_change_proposer_idx ON receiver_changes(proposer,code);
CREATE INDEX receiver_change_candidate_idx ON receiver_changes(candidate,code);
""",
}


def apply_script(cx, script):
    statement = ""
    for line in script.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            cx.execute(statement)
            statement = ""
    if statement.strip():
        raise RuntimeError("数据库结构有未结束的语句")


class Database:
    """公开操作按事务确定真实的资格和交接顺序。"""

    def __init__(self, path, timeout=4):
        self.path = Path(path).resolve()
        self.timeout = timeout

    def connect(self, create=False):
        mode = "rwc" if create else "rw"
        cx = sqlite3.connect(
            f"{self.path.as_uri()}?mode={mode}", uri=True, timeout=self.timeout, isolation_level=None,
        )
        cx.row_factory = sqlite3.Row
        cx.execute("PRAGMA foreign_keys = ON")
        cx.execute("PRAGMA trusted_schema = OFF")
        return cx

    def initialize(self):
        cx = self.connect(create=True)
        try:
            cx.execute("PRAGMA journal_mode = WAL")
            cx.execute("BEGIN IMMEDIATE")
            version = cx.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                apply_script(cx, SCHEMA)
            elif version in MIGRATIONS:
                for step in range(version, SCHEMA_VERSION):
                    apply_script(cx, MIGRATIONS[step])
            elif version != SCHEMA_VERSION:
                raise RuntimeError("无法打开未知数据库版本")
            cx.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            cx.commit()
        finally:
            cx.close()

    @contextmanager
    def transaction(self, *, write=False):
        cx = self.connect()
        try:
            if cx.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                raise RuntimeError("数据库尚未初始化或版本不兼容")
            if not write:
                cx.execute("PRAGMA query_only = ON")
            cx.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield cx
            cx.commit()
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", 0) & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise Fault("storage_busy", "数据暂时忙，请稍后使用相同操作编号重试", 503) from exc
            raise
        finally:
            cx.close()
