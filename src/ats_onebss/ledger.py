from __future__ import annotations

import sqlite3
import json
from dataclasses import replace
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from .models import Assignment, Ticket
from .ticket_region import sheet_count_status
from .text import assignment_cohort_key, normalize, ticket_identity, unaccent


class Ledger:
    def __init__(self, path: str | Path, initialize: bool = True):
        self.path = Path(path)
        if initialize:
            self._initialize()

    @contextmanager
    def connect(self, *, timeout: float = 5.0):
        connection = sqlite3.connect(self.path, timeout=timeout)
        try:
            yield connection
            connection.commit()
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self.connect() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS assignments (
                    ticket_key TEXT NOT NULL,
                    transaction_id TEXT NOT NULL,
                    subscriber_id TEXT NOT NULL,
                    service TEXT NOT NULL,
                    assignee TEXT NOT NULL,
                    points TEXT NOT NULL,
                    rule_row INTEGER NOT NULL,
                    onebss_saved INTEGER NOT NULL DEFAULT 0,
                    sheet_saved INTEGER NOT NULL DEFAULT 0,
                    api_saved INTEGER NOT NULL DEFAULT 1,
                    api_reassignment INTEGER NOT NULL DEFAULT 0,
                    api_previous_assignee TEXT NOT NULL DEFAULT '',
                    sms_clicked INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (ticket_key, assignee)
                );
                CREATE TABLE IF NOT EXISTS pending_ticket_routes (
                    ticket_key TEXT PRIMARY KEY,
                    transaction_id TEXT NOT NULL,
                    subscriber_id TEXT NOT NULL,
                    project_name TEXT NOT NULL,
                    assignee TEXT NOT NULL,
                    customer_name TEXT NOT NULL DEFAULT '',
                    subscriber_name TEXT NOT NULL DEFAULT '',
                    labor_address TEXT NOT NULL DEFAULT '',
                    labor_province TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS manual_ticket_overrides (
                    ticket_key TEXT PRIMARY KEY,
                    transaction_id TEXT NOT NULL,
                    subscriber_id TEXT NOT NULL,
                    assignee TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS ticket_queue (
                    ticket_key TEXT PRIMARY KEY,
                    transaction_id TEXT NOT NULL,
                    subscriber_id TEXT NOT NULL,
                    service TEXT NOT NULL,
                    subscriber_name TEXT NOT NULL DEFAULT '',
                    customer_name TEXT NOT NULL DEFAULT '',
                    labor_province TEXT NOT NULL DEFAULT '',
                    snapshot_json TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    read_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS app_controls (
                    control_key TEXT PRIMARY KEY,
                    control_value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS local_reassignments (
                    command_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ledger_key TEXT NOT NULL,
                    previous_assignee TEXT NOT NULL,
                    requested_assignee TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                """
            )
            columns = {row[1] for row in db.execute("PRAGMA table_info(assignments)")}
            if "sheet_timestamp" not in columns:
                db.execute(
                    "ALTER TABLE assignments ADD COLUMN sheet_timestamp TEXT NOT NULL DEFAULT ''"
                )
            if "api_saved" not in columns:
                # Do not enqueue historical assignments when API sync is first
                # enabled; only assignments staged by the new version opt in.
                db.execute(
                    "ALTER TABLE assignments ADD COLUMN api_saved INTEGER NOT NULL DEFAULT 1"
                )
            if "api_reassignment" not in columns:
                db.execute(
                    "ALTER TABLE assignments ADD COLUMN api_reassignment INTEGER NOT NULL DEFAULT 0"
                )
            if "api_previous_assignee" not in columns:
                db.execute(
                    "ALTER TABLE assignments ADD COLUMN api_previous_assignee TEXT NOT NULL DEFAULT ''"
                )
            if "project_name" not in columns:
                db.execute(
                    "ALTER TABLE assignments ADD COLUMN project_name TEXT NOT NULL DEFAULT ''"
                )
            for column in (
                "subscriber_name", "contract_type", "labor_address",
                "labor_province", "customer_name",
            ):
                if column not in columns:
                    db.execute(
                        f"ALTER TABLE assignments ADD COLUMN {column} "
                        "TEXT NOT NULL DEFAULT ''"
                    )
            if "original_assignee" not in columns:
                db.execute(
                    "ALTER TABLE assignments ADD COLUMN original_assignee TEXT NOT NULL DEFAULT ''"
                )
                db.execute(
                    "UPDATE assignments SET original_assignee = assignee WHERE original_assignee = ''"
                )
            if "dashboard_saved" not in columns:
                db.execute(
                    "ALTER TABLE assignments ADD COLUMN dashboard_saved INTEGER NOT NULL DEFAULT 0"
                )
            if "sheet_ordinal" not in columns:
                db.execute(
                    "ALTER TABLE assignments ADD COLUMN sheet_ordinal INTEGER NOT NULL DEFAULT 1"
                )
            if "sheet_existing" not in columns:
                db.execute(
                    "ALTER TABLE assignments ADD COLUMN sheet_existing INTEGER NOT NULL DEFAULT 0"
                )
            if "sheet_reassignment" not in columns:
                # Keep already-staged rows with the pre-existing replay behavior.
                db.execute(
                    "ALTER TABLE assignments ADD COLUMN sheet_reassignment INTEGER NOT NULL DEFAULT 1"
                )
            if "cohort_key" not in columns:
                db.execute(
                    "ALTER TABLE assignments ADD COLUMN cohort_key TEXT NOT NULL DEFAULT ''"
                )
            # Rebuild affinity keys from the current grouping dimensions. This
            # migrates older province-based keys without changing assignment
            # history; rows lacking an address cannot anchor an address cohort.
            history = db.execute(
                """
                SELECT rowid, customer_name, labor_address, service, assignee,
                       cohort_key
                FROM assignments
                """
            ).fetchall()
            for rowid, customer, address, service, assignee, old_key in history:
                if (
                    normalize(service) == normalize("Voice Brandname")
                    and normalize(assignee) == normalize("Lê Đức Tuấn")
                ):
                    cohort_key = ""
                else:
                    cohort_key = assignment_cohort_key(customer, address, service)
                if cohort_key != old_key:
                    db.execute(
                        "UPDATE assignments SET cohort_key = ? WHERE rowid = ?",
                        (cohort_key, rowid),
                    )
            # Older databases did not distinguish identical Sheet rows created
            # in the same minute. Rebuild stable ordinals so pending retries can
            # verify every occurrence instead of treating them as one row.
            rows = db.execute(
                """
                SELECT rowid, sheet_timestamp, transaction_id, subscriber_id,
                       service, assignee
                FROM assignments
                ORDER BY created_at, ticket_key, assignee
                """
            ).fetchall()
            occurrences: dict[tuple[str, str, str, str, str], int] = {}
            for rowid, stamp, transaction, subscriber, service, assignee in rows:
                identity = (stamp, transaction, subscriber, service, assignee)
                ordinal = occurrences.get(identity, 0) + 1
                occurrences[identity] = ordinal
                db.execute(
                    "UPDATE assignments SET sheet_ordinal = ? WHERE rowid = ?",
                    (ordinal, rowid),
                )

    def cohort_assignees(self) -> dict[str, str]:
        """Return the first successfully assigned employee for each cohort."""
        with self.connect() as db:
            rows = db.execute(
                """
                SELECT cohort_key, assignee
                FROM assignments
                WHERE onebss_saved = 1 AND cohort_key <> ''
                ORDER BY created_at, rowid
                """
            ).fetchall()
        result: dict[str, str] = {}
        for key, assignee in rows:
            result.setdefault(key, assignee)
        return result

    def scores(self, year: int | None = None, month: int | None = None) -> dict[str, Decimal]:
        with self.connect() as db:
            if year is None or month is None:
                rows = db.execute(
                    """SELECT assignee, points FROM assignments
                       WHERE onebss_saved = 1 AND sheet_existing = 0"""
                ).fetchall()
            else:
                sheet_pattern = f"__/{month:02d}/{year} %"
                created_month = f"{year}-{month:02d}"
                rows = db.execute(
                    """
                    SELECT assignee, points FROM assignments
                    WHERE onebss_saved = 1
                      AND sheet_existing = 0
                      AND (sheet_timestamp LIKE ? OR
                           (sheet_timestamp = '' AND substr(created_at, 1, 7) = ?))
                    """,
                    (sheet_pattern, created_month),
                ).fetchall()
        scores: dict[str, Decimal] = {}
        for name, points in rows:
            value = Decimal(points)
            if value == 0:
                continue
            scores[name] = scores.get(name, Decimal(0)) + value
        return scores

    def service_assignments(
        self, year: int, month: int,
    ) -> dict[str, dict[str, str]]:
        """Return latest local owner per service/ticket for this calendar month."""
        sheet_pattern = f"__/{month:02d}/{year} %"
        created_month = f"{year}-{month:02d}"
        with self.connect() as db:
            rows = db.execute(
                """
                SELECT transaction_id, subscriber_id, service, assignee,
                       created_at, sheet_timestamp
                FROM assignments
                WHERE onebss_saved = 1
                  AND (sheet_timestamp LIKE ? OR
                       (sheet_timestamp = '' AND substr(created_at, 1, 7) = ?))
                ORDER BY created_at, rowid
                """,
                (sheet_pattern, created_month),
            ).fetchall()
        latest: dict[str, dict[str, tuple[str, str]]] = {}
        for transaction, subscriber, service, assignee, created_at, _stamp in rows:
            service_key = normalize(service)
            identity = ticket_identity(transaction, subscriber)
            current = latest.setdefault(service_key, {}).get(identity)
            if current is None or created_at >= current[0]:
                latest[service_key][identity] = (created_at, assignee)
        return {
            service: {identity: value[1] for identity, value in tickets.items()}
            for service, tickets in latest.items()
        }

    def completed_keys(self) -> set[str]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT DISTINCT ticket_key FROM assignments WHERE onebss_saved = 1"
            ).fetchall()
        return {row[0] for row in rows}

    def remember_unassigned(
        self, tickets: list[Ticket], reasons: dict[str, str] | None = None,
        *, preserve_evaluated_reason: bool = False,
    ) -> None:
        """Persist the current OneBSS unassigned snapshot for the review tab."""
        import json

        reasons = reasons or {}
        now = datetime.now(timezone.utc).isoformat()
        with self.connect() as db:
            keys = [t.key for t in tickets]
            if keys:
                marks = ",".join("?" for _ in keys)
                db.execute(
                    f"DELETE FROM ticket_queue WHERE ticket_key NOT IN ({marks})",
                    keys,
                )
            else:
                db.execute("DELETE FROM ticket_queue")
            db.executemany(
                """INSERT INTO ticket_queue
                   (ticket_key, transaction_id, subscriber_id, service, subscriber_name,
                    customer_name, labor_province, snapshot_json, reason, read_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(ticket_key) DO UPDATE SET
                    service=excluded.service, subscriber_name=excluded.subscriber_name,
                    customer_name=excluded.customer_name, labor_province=excluded.labor_province,
                    snapshot_json=excluded.snapshot_json,
                    reason=CASE
                        WHEN ? = 1
                         AND ticket_queue.reason NOT LIKE 'Đang chờ %'
                         AND excluded.reason LIKE 'Đang chờ %'
                        THEN ticket_queue.reason
                        ELSE excluded.reason
                    END,
                    read_at=excluded.read_at""",
                [
                    (
                        ticket.key, ticket.transaction_id, ticket.subscriber_id,
                        ticket.service_type or ticket.service, ticket.subscriber_name,
                        ticket.customer_name, ticket.labor_province,
                        json.dumps(ticket.raw, ensure_ascii=False),
                        reasons.get(ticket.key) or "Đang chờ đánh giá quy tắc.", now,
                        int(preserve_evaluated_reason),
                    )
                    for ticket in tickets
                ],
            )

    def request_unassigned_read(self) -> bool:
        """Queue one manual refresh of the current OneBSS unassigned list."""
        with self.connect() as db:
            row = db.execute(
                "SELECT control_value FROM app_controls WHERE control_key='manual_unassigned_read'"
            ).fetchone()
            current = json.loads(row[0]) if row else {}
            if current.get("status") in {"queued", "reading"}:
                return False
            db.execute(
                """INSERT INTO app_controls (control_key, control_value)
                   VALUES ('manual_unassigned_read', ?)
                   ON CONFLICT(control_key) DO UPDATE SET control_value=excluded.control_value""",
                (json.dumps({"status": "queued", "requested_at": datetime.now(timezone.utc).isoformat()}),),
            )
        return True

    def claim_unassigned_read(self) -> bool:
        with self.connect(timeout=0.25) as db:
            row = db.execute(
                "SELECT control_value FROM app_controls WHERE control_key='manual_unassigned_read'"
            ).fetchone()
            if not row:
                return False
            state = json.loads(row[0])
            if state.get("status") != "queued":
                return False
            state.update(status="reading", started_at=datetime.now(timezone.utc).isoformat())
            # Poll without a write lock when idle. Claim only the exact request
            # read above so two workers cannot both claim the same request.
            claimed = db.execute(
                """UPDATE app_controls SET control_value=?
                   WHERE control_key='manual_unassigned_read' AND control_value=?""",
                (json.dumps(state), row[0]),
            ).rowcount
        return claimed == 1

    def finish_unassigned_read(
        self, *, count: int | None = None, error: str = ""
    ) -> None:
        with self.connect() as db:
            row = db.execute(
                "SELECT control_value FROM app_controls WHERE control_key='manual_unassigned_read'"
            ).fetchone()
            state = json.loads(row[0]) if row else {}
            state.update(
                status="error" if error else "done",
                finished_at=datetime.now(timezone.utc).isoformat(),
                count=count,
                error=error,
            )
            db.execute(
                """INSERT INTO app_controls (control_key, control_value)
                   VALUES ('manual_unassigned_read', ?)
                   ON CONFLICT(control_key) DO UPDATE SET control_value=excluded.control_value""",
                (json.dumps(state, ensure_ascii=False),),
            )

    def unassigned_read_status(self) -> dict[str, object]:
        if not self.path.is_file():
            return {}
        with self.connect() as db:
            try:
                row = db.execute(
                    "SELECT control_value FROM app_controls WHERE control_key='manual_unassigned_read'"
                ).fetchone()
            except sqlite3.OperationalError:
                return {}
        return json.loads(row[0]) if row else {}

    def recover_unassigned_read(self) -> None:
        """Retry an interrupted manual read after the worker restarts."""
        state = self.unassigned_read_status()
        if state.get("status") == "reading":
            state.update(status="queued", error="")
            with self.connect() as db:
                db.execute(
                    "UPDATE app_controls SET control_value=? WHERE control_key='manual_unassigned_read'",
                    (json.dumps(state, ensure_ascii=False),),
                )

    def remove_unassigned(self, ticket_key: str) -> None:
        with self.connect() as db:
            db.execute("DELETE FROM ticket_queue WHERE ticket_key = ?", (ticket_key,))

    def unassigned_rows(self) -> list[dict[str, str]]:
        if not self.path.is_file():
            return []
        with self.connect() as db:
            try:
                rows = db.execute("SELECT transaction_id,subscriber_id,service,subscriber_name,customer_name,labor_province,reason,read_at FROM ticket_queue ORDER BY read_at DESC").fetchall()
            except sqlite3.OperationalError:
                return []
        return [dict(zip(("transaction_id","subscriber_id","service","subscriber_name","customer_name","labor_province","reason","read_at"), row, strict=True)) for row in rows]

    def assigned_rows(self, day: str) -> list[dict[str, str]]:
        if not self.path.is_file():
            return []
        with self.connect() as db:
            sheet_day = datetime.strptime(day, "%Y-%m-%d").strftime("%d/%m/%Y")
            try:
                rows = db.execute(
                    """SELECT a.ticket_key, a.transaction_id, a.subscriber_id,
                              a.service, a.customer_name, a.subscriber_name,
                              a.assignee, a.created_at
                       FROM assignments a
                       WHERE a.onebss_saved = 1
                         AND (a.sheet_timestamp LIKE ? OR
                              (a.sheet_timestamp = '' AND substr(a.created_at,1,10) = ?))
                         AND a.rowid = (
                             SELECT MAX(b.rowid) FROM assignments b
                             WHERE b.ticket_key = a.ticket_key AND b.onebss_saved = 1
                         )
                       ORDER BY a.created_at DESC""",
                    (sheet_day + "%", day),
                ).fetchall()
            except sqlite3.OperationalError:
                return []
        keys = (
            "ledger_key", "transaction_id", "subscriber_id", "service",
            "customer_name", "subscriber_name", "assignee", "created_at",
        )
        return [dict(zip(keys, row, strict=True)) for row in rows]

    def find_assignments(self, transaction_id: str) -> list[dict[str, str]]:
        """Find the latest locally recorded assignment for an exact ticket code."""
        if not self.path.is_file():
            return []
        with self.connect() as db:
            try:
                rows = db.execute(
                    """SELECT a.ticket_key, a.transaction_id, a.subscriber_id,
                              a.service, a.customer_name, a.subscriber_name,
                              a.assignee, a.created_at
                       FROM assignments a
                       WHERE a.onebss_saved = 1
                         AND UPPER(TRIM(a.transaction_id)) = UPPER(TRIM(?))
                         AND a.rowid = (
                             SELECT MAX(b.rowid) FROM assignments b
                             WHERE b.ticket_key = a.ticket_key AND b.onebss_saved = 1
                         )
                       ORDER BY a.created_at DESC""",
                    (transaction_id.strip(),),
                ).fetchall()
            except sqlite3.OperationalError:
                return []
        keys = (
            "ledger_key", "transaction_id", "subscriber_id", "service",
            "customer_name", "subscriber_name", "assignee", "created_at",
        )
        return [dict(zip(keys, row, strict=True)) for row in rows]

    def search_assignments(self, query: str) -> list[dict[str, str]]:
        """Search current confirmed assignments by any user-visible ticket field."""
        needle = unaccent(query)
        if not needle or not self.path.is_file():
            return []
        with self.connect() as db:
            try:
                rows = db.execute(
                    """SELECT a.ticket_key, a.transaction_id, a.subscriber_id,
                              a.service, a.customer_name, a.subscriber_name,
                              a.assignee, a.created_at
                       FROM assignments a
                       WHERE a.onebss_saved = 1
                         AND a.rowid = (
                             SELECT MAX(b.rowid) FROM assignments b
                             WHERE b.ticket_key = a.ticket_key AND b.onebss_saved = 1
                         )
                       ORDER BY a.created_at DESC"""
                ).fetchall()
            except sqlite3.OperationalError:
                return []
        keys = (
            "ledger_key", "transaction_id", "subscriber_id", "service",
            "customer_name", "subscriber_name", "assignee", "created_at",
        )
        result = [dict(zip(keys, row, strict=True)) for row in rows]
        return [
            row for row in result
            if any(
                needle in unaccent(row.get(field) or "")
                for field in (
                    "transaction_id", "subscriber_id", "customer_name",
                    "subscriber_name", "service", "assignee",
                )
            )
        ]

    def set_dispatch_paused(self, paused: bool, *, source: str = "Điều khiển app") -> str | None:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """CREATE TABLE IF NOT EXISTS app_controls (
                    control_key TEXT PRIMARY KEY, control_value TEXT NOT NULL
                )"""
            )
            previous, _ = self._read_dispatch_pause(db)
            if previous == paused:
                return None
            timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
            message = (
                f"Trạng thái tạm dừng giao [{source}] {int(previous)} → "
                f"{int(paused)} lúc {timestamp}."
            )
            db.executemany(
                """INSERT INTO app_controls (control_key, control_value) VALUES (?, ?)
                   ON CONFLICT(control_key) DO UPDATE SET control_value=excluded.control_value""",
                (("dispatch_paused", str(int(paused))), ("dispatch_pause_last_change", message)),
            )
        return message

    @staticmethod
    def _read_dispatch_pause(db: sqlite3.Connection) -> tuple[bool, str | None]:
        try:
            controls = dict(db.execute(
                """SELECT control_key, control_value FROM app_controls
                   WHERE control_key IN ('dispatch_paused', 'dispatch_pause_last_change')"""
            ))
        except sqlite3.OperationalError as error:
            if str(error) != "no such table: app_controls":
                raise
            return False, None
        return controls.get("dispatch_paused") == "1", controls.get("dispatch_pause_last_change")

    def dispatch_pause_status(self) -> tuple[bool, str | None]:
        if not self.path.is_file():
            return False, None
        with self.connect() as db:
            return self._read_dispatch_pause(db)

    def dispatch_paused(self) -> bool:
        paused, _ = self.dispatch_pause_status()
        return paused

    def queue_reassignment(self, ledger_key: str, previous: str, requested: str) -> None:
        self.queue_reassignments([(ledger_key, previous)], requested)

    def queue_reassignments(
        self, changes: list[tuple[str, str]], requested: str,
    ) -> int:
        requested = requested.strip()
        if not requested:
            raise ValueError("Hãy chọn nhân sự nhận mới.")
        if not changes:
            return 0
        with self.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS local_reassignments (
                command_id INTEGER PRIMARY KEY AUTOINCREMENT, ledger_key TEXT NOT NULL,
                previous_assignee TEXT NOT NULL, requested_assignee TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued', error TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL)""")
            before = db.total_changes
            now = datetime.now(timezone.utc).isoformat()
            for ledger_key, previous in changes:
                db.execute(
                    """INSERT INTO local_reassignments
                       (ledger_key, previous_assignee, requested_assignee, created_at)
                       SELECT ?, ?, ?, ?
                       WHERE NOT EXISTS (
                           SELECT 1 FROM local_reassignments
                           WHERE ledger_key = ? AND previous_assignee = ?
                             AND requested_assignee = ?
                             AND status IN ('queued', 'processing')
                       )""",
                    (
                        ledger_key, previous, requested, now,
                        ledger_key, previous, requested,
                    ),
                )
            return db.total_changes - before

    def next_reassignment(self) -> dict[str, str] | None:
        with self.connect() as db:
            row = db.execute(
                """SELECT command_id, ledger_key, previous_assignee, requested_assignee
                   FROM local_reassignments WHERE status = 'queued'
                   ORDER BY command_id LIMIT 1"""
            ).fetchone()
            if not row:
                return None
            db.execute(
                "UPDATE local_reassignments SET status = 'processing' WHERE command_id = ?",
                (row[0],),
            )
        keys = ("command_id", "ledger_key", "previous_assignee", "requested_assignee")
        return dict(zip(keys, row, strict=True))

    def recover_local_reassignments(self) -> None:
        """Make interrupted commands retryable; browser and Sheet steps are idempotent."""
        with self.connect() as db:
            try:
                db.execute("UPDATE local_reassignments SET status='queued' WHERE status='processing'")
            except sqlite3.OperationalError:
                pass

    def finish_local_reassignment(self, command_id: int, error: str = "") -> None:
        with self.connect() as db:
            db.execute(
                "UPDATE local_reassignments SET status = ?, error = ? WHERE command_id = ?",
                ("failed" if error else "completed", error, command_id),
            )

    def stage(self, assignment: Assignment) -> Assignment:
        share = assignment.points_per_person
        now = datetime.now(timezone.utc).isoformat()
        sheet_timestamp = datetime.now().astimezone().strftime("%d/%m/%Y %H:%M")
        with self.connect() as db:
            # A failed browser action can leave staged rows behind. They are
            # not completed work and must not retain an obsolete assignee when
            # the planner is run again.
            db.execute(
                "DELETE FROM assignments WHERE (ticket_key = ? OR ticket_key LIKE ?) AND onebss_saved = 0",
                (assignment.ticket.key, f"{assignment.ticket.key}#%"),
            )
            stored_keys = [
                row[0] for row in db.execute(
                    "SELECT DISTINCT ticket_key FROM assignments WHERE ticket_key = ? OR ticket_key LIKE ?",
                    (assignment.ticket.key, f"{assignment.ticket.key}#%"),
                )
            ]
            occurrence = len(stored_keys) + 1
            ledger_key = (
                assignment.ticket.key if occurrence == 1
                else f"{assignment.ticket.key}#{occurrence}"
            )
            for assignee in assignment.assignees:
                sheet_ordinal = db.execute(
                    """
                    SELECT COUNT(*) + 1 FROM assignments
                    WHERE sheet_timestamp = ? AND transaction_id = ?
                      AND subscriber_id = ? AND service = ? AND assignee = ?
                    """,
                    (
                        sheet_timestamp,
                        assignment.ticket.transaction_id,
                        assignment.ticket.subscriber_id,
                        assignment.sheet_service or assignment.ticket.service_type or assignment.ticket.service,
                        assignee,
                    ),
                ).fetchone()[0]
                db.execute(
                    """
                    INSERT OR IGNORE INTO assignments
                    (ticket_key, transaction_id, subscriber_id, service, assignee, points,
                     rule_row, created_at, sheet_timestamp, project_name, original_assignee,
                     sheet_ordinal, sheet_existing, sheet_saved, api_saved, subscriber_name,
                     sheet_reassignment, contract_type, labor_address, labor_province, customer_name,
                     cohort_key)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ledger_key,
                        assignment.ticket.transaction_id,
                        assignment.ticket.subscriber_id,
                        assignment.sheet_service or assignment.ticket.service_type or assignment.ticket.service,
                        assignee,
                        str(share),
                        assignment.rule_row,
                        now,
                        sheet_timestamp,
                        assignment.project_name,
                        assignee,
                        sheet_ordinal,
                        int(assignment.sheet_existing),
                        int(not assignment.write_to_sheet),
                        int(not assignment.send_to_api),
                        assignment.ticket.subscriber_name,
                        int(
                            assignment.sheet_existing
                            if assignment.sheet_reassignment is None
                            else assignment.sheet_reassignment
                        ),
                        assignment.ticket.contract_type,
                        assignment.ticket.labor_address,
                        assignment.ticket.labor_province,
                        assignment.ticket.customer_name,
                        assignment.cohort_key,
                    ),
                )
        return replace(
            assignment, ledger_key=ledger_key, sheet_timestamp=sheet_timestamp
        )

    def project_rotation_owners(self) -> dict[str, str]:
        prefix = "project_rotation:"
        with self.connect() as db:
            return {
                key.removeprefix(prefix): owner
                for key, owner in db.execute(
                    "SELECT control_key, control_value FROM app_controls WHERE control_key GLOB ?",
                    (prefix + "*",),
                )
            }

    def mark(self, assignment: Assignment, field: str) -> None:
        if field not in {"onebss_saved", "sheet_saved", "sms_clicked", "dashboard_saved"}:
            raise ValueError(field)
        with self.connect() as db:
            changed = db.execute(
                f"UPDATE assignments SET {field} = 1 WHERE ticket_key = ? AND {field} = 0",
                (assignment.ledger_key or assignment.ticket.key,),
            ).rowcount
            if field == "onebss_saved":
                if changed and assignment.rotation_key:
                    db.execute(
                        """INSERT INTO app_controls (control_key, control_value) VALUES (?, ?)
                           ON CONFLICT(control_key) DO UPDATE SET control_value=excluded.control_value""",
                        (f"project_rotation:{assignment.rotation_key}", assignment.assignees[0]),
                    )
                db.execute(
                    "DELETE FROM pending_ticket_routes WHERE ticket_key = ?",
                    (assignment.ticket.key,),
                )
                db.execute(
                    "DELETE FROM manual_ticket_overrides WHERE ticket_key = ?",
                    (assignment.ticket.key,),
                )

    def discard_uncommitted(self, ledger_keys: list[str]) -> None:
        """Remove staged assignments when OneBSS rejected preflight before saving."""
        keys = tuple(dict.fromkeys(key for key in ledger_keys if key))
        if not keys:
            return
        placeholders = ",".join("?" for _ in keys)
        with self.connect() as db:
            db.execute(
                f"DELETE FROM assignments WHERE onebss_saved = 0 "
                f"AND ticket_key IN ({placeholders})",
                keys,
            )

    def remember_pending_project(
        self, ticket: Ticket, project_name: str, assignee: str
    ) -> None:
        """Persist project identity/routing while a project ticket is waiting."""
        with self.connect() as db:
            db.execute(
                """INSERT INTO pending_ticket_routes
                   (ticket_key, transaction_id, subscriber_id, project_name,
                    assignee, customer_name, subscriber_name, labor_address,
                    labor_province, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(ticket_key) DO UPDATE SET
                     project_name=excluded.project_name,
                     assignee=excluded.assignee,
                     customer_name=excluded.customer_name,
                     subscriber_name=excluded.subscriber_name,
                     labor_address=excluded.labor_address,
                     labor_province=excluded.labor_province,
                     updated_at=excluded.updated_at""",
                (
                    ticket.key, ticket.transaction_id, ticket.subscriber_id,
                    project_name, assignee, ticket.customer_name,
                    ticket.subscriber_name, ticket.labor_address,
                    ticket.labor_province,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )

    def pending_project_routes(self) -> dict[str, dict[str, str]]:
        with self.connect() as db:
            rows = db.execute(
                """SELECT ticket_key, transaction_id, subscriber_id, project_name,
                          assignee, customer_name, subscriber_name, labor_address,
                          labor_province
                   FROM pending_ticket_routes"""
            ).fetchall()
        keys = (
            "ticket_key", "transaction_id", "subscriber_id", "project_name",
            "assignee", "customer_name", "subscriber_name", "labor_address",
            "labor_province",
        )
        return {row[0]: dict(zip(keys, row, strict=True)) for row in rows}

    def set_manual_override(
        self, transaction_id: str, subscriber_id: str, assignee: str
    ) -> None:
        self.set_manual_overrides([(transaction_id, subscriber_id)], assignee)

    def set_manual_overrides(
        self, tickets: list[tuple[str, str]], assignee: str
    ) -> None:
        if not tickets:
            return
        now = datetime.now(timezone.utc).isoformat()
        with self.connect() as db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS manual_ticket_overrides (
                    ticket_key TEXT PRIMARY KEY,
                    transaction_id TEXT NOT NULL,
                    subscriber_id TEXT NOT NULL,
                    assignee TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )"""
            )
            db.executemany(
                """INSERT INTO manual_ticket_overrides
                   (ticket_key, transaction_id, subscriber_id, assignee, created_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(ticket_key) DO UPDATE SET
                     assignee=excluded.assignee, created_at=excluded.created_at""",
                [
                    (f"{transaction_id}|{subscriber_id}", transaction_id,
                     subscriber_id, assignee, now)
                    for transaction_id, subscriber_id in tickets
                ],
            )

    def manual_overrides(self) -> dict[str, str]:
        if not self.path.is_file():
            return {}
        with self.connect() as db:
            try:
                rows = db.execute(
                    "SELECT ticket_key, assignee FROM manual_ticket_overrides"
                ).fetchall()
            except sqlite3.OperationalError:
                return {}
        return dict(rows)

    def remove_manual_override(self, transaction_id: str, subscriber_id: str) -> None:
        with self.connect() as db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS manual_ticket_overrides (
                    ticket_key TEXT PRIMARY KEY,
                    transaction_id TEXT NOT NULL,
                    subscriber_id TEXT NOT NULL,
                    assignee TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )"""
            )
            db.execute(
                "DELETE FROM manual_ticket_overrides WHERE ticket_key = ?",
                (f"{transaction_id}|{subscriber_id}",),
            )

    def pending_sheet_rows(self) -> list[dict[str, str]]:
        with self.connect() as db:
            rows = db.execute(
                """
                SELECT ticket_key, transaction_id, subscriber_id, service, assignee, points,
                       sheet_timestamp, sheet_ordinal, subscriber_name, contract_type,
                       labor_address, labor_province, project_name,
                       CASE WHEN sheet_reassignment = 1 THEN 'Giao lại' ELSE '' END
                           AS reassignment
                FROM assignments
                WHERE onebss_saved = 1 AND sheet_saved = 0
                ORDER BY created_at, ticket_key, assignee
                """
            ).fetchall()
        keys = [
            "ticket_key", "transaction_id", "subscriber_id", "service", "assignee",
            "points", "sheet_timestamp", "sheet_ordinal", "subscriber_name",
            "contract_type", "labor_address", "labor_province", "project_name",
            "reassignment",
        ]
        records = [dict(zip(keys, row, strict=True)) for row in rows]
        for record in records:
            record["count_status"] = sheet_count_status(
                record["labor_address"], record["labor_province"]
            )
        return records

    def mark_sheet_keys(self, ticket_keys: set[str]) -> None:
        if not ticket_keys:
            return
        placeholders = ",".join("?" for _ in ticket_keys)
        with self.connect() as db:
            db.execute(
                f"UPDATE assignments SET sheet_saved = 1 WHERE ticket_key IN ({placeholders})",
                tuple(ticket_keys),
            )

    def pending_ingest_rows(self) -> list[dict[str, str]]:
        with self.connect() as db:
            rows = db.execute(
                """
                SELECT ticket_key, transaction_id, subscriber_id, service,
                       assignee, original_assignee, api_reassignment,
                       api_previous_assignee, sheet_timestamp, labor_province, project_name,
                       subscriber_name, contract_type, labor_address, rule_row
                FROM assignments
                WHERE onebss_saved = 1 AND api_saved = 0
                ORDER BY created_at, ticket_key, assignee
                """
            ).fetchall()
        keys = (
            "ticket_key", "transaction_id", "subscriber_id", "service",
            "assignee", "original_assignee", "api_reassignment",
            "api_previous_assignee", "sheet_timestamp", "labor_province", "project_name",
            "subscriber_name", "contract_type", "labor_address", "rule_row",
        )
        return [dict(zip(keys, row, strict=True)) for row in rows]

    def mark_ingest_keys(self, ticket_keys: set[str]) -> None:
        if not ticket_keys:
            return
        placeholders = ",".join("?" for _ in ticket_keys)
        with self.connect() as db:
            db.execute(
                f"UPDATE assignments SET api_saved = 1 WHERE ticket_key IN ({placeholders})",
                tuple(ticket_keys),
            )

    def pending_dashboard_rows(self) -> list[dict[str, str]]:
        with self.connect() as db:
            rows = db.execute(
                """
                SELECT ticket_key, transaction_id, subscriber_id, service,
                       original_assignee, assignee, points, project_name,
                       sheet_timestamp, sheet_saved
                FROM assignments
                WHERE onebss_saved = 1 AND dashboard_saved = 0
                ORDER BY created_at, ticket_key, assignee
                """
            ).fetchall()
        keys = [
            "ledger_key", "transaction_id", "subscriber_id", "service",
            "original_assignee", "current_assignee", "points", "project_name",
            "sheet_timestamp", "sheet_saved",
        ]
        return [dict(zip(keys, row, strict=True)) for row in rows]

    def mark_dashboard_keys(self, ticket_keys: set[str]) -> None:
        if not ticket_keys:
            return
        placeholders = ",".join("?" for _ in ticket_keys)
        with self.connect() as db:
            db.execute(
                f"UPDATE assignments SET dashboard_saved = 1 WHERE ticket_key IN ({placeholders})",
                tuple(ticket_keys),
            )

    def assignment_record(self, ledger_key: str, original_assignee: str) -> dict[str, str] | None:
        with self.connect() as db:
            row = db.execute(
                """
                SELECT ticket_key, transaction_id, subscriber_id, service,
                       original_assignee, assignee, points, project_name,
                       sheet_timestamp, sheet_saved
                FROM assignments
                WHERE ticket_key = ? AND original_assignee = ? AND onebss_saved = 1
                """,
                (ledger_key, original_assignee),
            ).fetchone()
        if not row:
            return None
        keys = [
            "ledger_key", "transaction_id", "subscriber_id", "service",
            "original_assignee", "current_assignee", "points", "project_name",
            "sheet_timestamp", "sheet_saved",
        ]
        return dict(zip(keys, row, strict=True))

    def current_assignment_record(
        self, ledger_key: str, current_assignee: str
    ) -> dict[str, str] | None:
        with self.connect() as db:
            row = db.execute(
                """SELECT ticket_key, transaction_id, subscriber_id, service,
                          original_assignee, assignee, points, project_name,
                          sheet_timestamp, sheet_saved
                   FROM assignments
                   WHERE ticket_key = ? AND assignee = ? AND onebss_saved = 1""",
                (ledger_key, current_assignee),
            ).fetchone()
        if not row:
            return None
        keys = (
            "ledger_key", "transaction_id", "subscriber_id", "service",
            "original_assignee", "current_assignee", "points", "project_name",
            "sheet_timestamp", "sheet_saved",
        )
        return dict(zip(keys, row, strict=True))

    def reassign(
        self, ledger_key: str, original_assignee: str, new_assignee: str,
        *, send_to_api: bool = False,
    ) -> None:
        with self.connect() as db:
            duplicate = db.execute(
                "SELECT 1 FROM assignments WHERE ticket_key = ? AND assignee = ?",
                (ledger_key, new_assignee),
            ).fetchone()
            current = db.execute(
                "SELECT assignee FROM assignments WHERE ticket_key = ? AND original_assignee = ?",
                (ledger_key, original_assignee),
            ).fetchone()
            if not current:
                raise RuntimeError("Không tìm thấy bản ghi phiếu trong sổ ATS-OneBSS")
            if current[0] == new_assignee:
                return
            if duplicate:
                raise RuntimeError("Người nhận mới đã tồn tại trong cùng lần giao phiếu")
            db.execute(
                """
                UPDATE assignments
                SET assignee = ?, sheet_saved = 1, dashboard_saved = 1,
                    api_saved = ?, api_reassignment = ?, api_previous_assignee = ?
                WHERE ticket_key = ? AND original_assignee = ?
                """,
                (
                    new_assignee, int(not send_to_api), int(send_to_api), current[0],
                    ledger_key, original_assignee,
                ),
            )
