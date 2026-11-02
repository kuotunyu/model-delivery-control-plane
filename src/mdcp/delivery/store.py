"""Single-controller durable state machine. All mutations lock the singleton row.

Only local SQL executes under the lock; artifact validation happens in control.
Observation IDs, rather than mutable route revisions, bind terminal evidence.
"""

import logging
import os
from contextlib import contextmanager
from datetime import UTC, datetime
from time import perf_counter
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from mdcp.delivery.manifest import digest

LOGGER = logging.getLogger("uvicorn.error")


class Conflict(ValueError):
    pass


class Store:
    def __init__(self, dsn: str, schema: str, stable: dict, window: float, minimum: int):
        if not 0.05 <= window <= 60 or not 1 <= minimum <= 10000:
            raise ValueError("policy outside bounded local limits")
        self.dsn, self.schema = dsn, schema
        self.policy = {
            "window_seconds": window,
            "min_samples": minimum,
            "candidate_error_tolerance": 0,
            "lease_seconds": 2,
            "request_timeout_seconds": 1,
            "canary_percent": 10,
        }
        self.source = stable["source_sha256"]
        with self.connection("initialize") as conn:
            conn.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(schema)))
            conn.execute(sql.SQL("SET LOCAL search_path TO {}").format(sql.Identifier(schema)))
            conn.execute("""CREATE TABLE IF NOT EXISTS deployment (
                id integer PRIMARY KEY CHECK (id = 1), body jsonb NOT NULL);
                CREATE TABLE IF NOT EXISTS commands (
                key text PRIMARY KEY, digest text NOT NULL, status integer NOT NULL,
                response jsonb NOT NULL);
                CREATE TABLE IF NOT EXISTS audit (
                id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                at timestamptz NOT NULL DEFAULT clock_timestamp(),
                action text NOT NULL, detail jsonb NOT NULL);
                CREATE TABLE IF NOT EXISTS admissions (
                event_id text PRIMARY KEY, digest text NOT NULL, body jsonb NOT NULL,
                observation_id text, admitted_at timestamptz NOT NULL DEFAULT clock_timestamp(),
                outcome jsonb, terminal_at timestamptz);
                CREATE INDEX IF NOT EXISTS admissions_observation_idx
                ON admissions(observation_id) WHERE observation_id IS NOT NULL;
                CREATE TABLE IF NOT EXISTS rejected_admissions (
                id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                observation_id text NOT NULL, body jsonb NOT NULL)""")
            initial = {
                "revision": 1,
                "phase": "PRODUCTION",
                "stable": stable["release_id"],
                "candidate": None,
                "rollback_target": None,
                "registry": {stable["release_id"]: stable},
                "source_sha256": self.source,
                "policy": self.policy,
                "policy_sha256": digest(self.policy),
                "observation_id": None,
                "started_at": None,
                "evidence": {"verdict": "UNKNOWN"},
            }
            conn.execute(
                "INSERT INTO deployment VALUES (1, %s) ON CONFLICT DO NOTHING", (Jsonb(initial),)
            )
            state = self.lock(conn)
            if state["source_sha256"] != self.source or state["policy"] != self.policy:
                raise ValueError("durable source/policy drift; use an explicit new lab schema")
            if state["phase"] in {"SHADOW", "CANARY"}:
                self.transition(conn, state, "PAUSED", "restart_pause")

    @contextmanager
    def connection(self, operation="internal"):
        started = perf_counter()
        connected = setup = queried = started
        error = "none"
        try:
            with psycopg.connect(
                self.dsn,
                connect_timeout=3,
                row_factory=dict_row,
                options="-c statement_timeout=5000 -c lock_timeout=3000",
            ) as conn:
                connected = perf_counter()
                conn.execute(
                    sql.SQL("SET LOCAL search_path TO {}").format(sql.Identifier(self.schema))
                )
                setup = perf_counter()
                try:
                    yield conn
                finally:
                    queried = perf_counter()
        except BaseException as exc:
            error = type(exc).__name__
            raise
        finally:
            ended = perf_counter()
            if os.getenv("MDCP_DELIVERY_DIAGNOSTICS") == "1":
                LOGGER.info(
                    "delivery_db operation=%s connect_ms=%.3f setup_ms=%.3f query_ms=%.3f "
                    "commit_close_ms=%.3f total_ms=%.3f error=%s",
                    operation,
                    (connected - started) * 1000 if connected != started else -1,
                    (setup - connected) * 1000 if setup != started else -1,
                    (queried - setup) * 1000 if queried != started else -1,
                    (ended - queried) * 1000 if queried != started else -1,
                    (ended - started) * 1000,
                    error,
                )

    @staticmethod
    def lock(conn):
        return conn.execute("SELECT body FROM deployment WHERE id=1 FOR UPDATE").fetchone()["body"]

    @staticmethod
    def audit(conn, action, detail):
        conn.execute("INSERT INTO audit(action,detail) VALUES (%s,%s)", (action, Jsonb(detail)))

    @staticmethod
    def save(conn, state):
        conn.execute("UPDATE deployment SET body=%s WHERE id=1", (Jsonb(state),))

    def transition(self, conn, state, phase, action, gate=None):
        state["phase"] = phase
        state["revision"] += 1
        self.audit(
            conn,
            action,
            {
                "revision": state["revision"],
                "phase": phase,
                "observation_id": state["observation_id"],
                **({"gate": gate} if gate is not None else {}),
            },
        )
        self.save(conn, state)

    def state(self):
        with self.connection("state") as conn:
            return conn.execute("SELECT body FROM deployment WHERE id=1").fetchone()["body"]

    def evidence(self, conn, state):
        observation = state["observation_id"]
        rows = conn.execute(
            "SELECT body,outcome FROM admissions WHERE observation_id=%s", (observation,)
        ).fetchall()
        offered = len(rows)
        drops = sum(row["body"]["kind"] == "shadow_dropped" for row in rows)
        pending = sum(
            row["outcome"] is None and row["body"]["kind"] != "shadow_dropped" for row in rows
        )
        incomplete = sum(
            row["outcome"] is not None and row["outcome"]["outcome"] == "lease_expired"
            for row in rows
        )
        failures = sum(
            row["outcome"] is not None
            and row["outcome"]["outcome"] not in {"success", "lease_expired"}
            for row in rows
        )
        successes = sum(
            row["outcome"] is not None and row["outcome"]["outcome"] == "success" for row in rows
        )
        rejected = conn.execute(
            "SELECT count(*) AS n FROM rejected_admissions WHERE observation_id=%s", (observation,)
        ).fetchone()["n"]
        elapsed = (datetime.now(UTC) - datetime.fromisoformat(state["started_at"])).total_seconds()
        complete = elapsed >= self.policy["window_seconds"]
        verdict = (
            "FAIL"
            if failures
            else (
                "PASS"
                if complete
                and successes >= self.policy["min_samples"]
                and not (pending or drops or rejected or incomplete)
                else "UNKNOWN"
            )
        )
        return {
            "verdict": verdict,
            "offered": offered,
            "admitted": offered - drops,
            "successes": successes,
            "failures": failures,
            "pending": pending,
            "dropped": drops,
            "rejected": rejected,
            "incomplete": incomplete,
            "elapsed_seconds": elapsed,
            "window_complete": complete,
            "observation_id": observation,
            "policy_sha256": state["policy_sha256"],
        }

    def evaluate(self, conn, state):
        if state["phase"] not in {"SHADOW", "CANARY"}:
            return
        state["evidence"] = self.evidence(conn, state)
        if state["evidence"]["verdict"] == "FAIL":
            self.transition(conn, state, "ROLLED_BACK", "evidence_fail")
        elif state["evidence"]["window_complete"] and state["evidence"]["verdict"] == "UNKNOWN":
            self.transition(conn, state, "PAUSED", "evidence_unknown")
        else:
            self.save(conn, state)

    def tick(self):
        with self.connection("tick") as conn:
            state = self.lock(conn)
            self.evaluate(conn, state)

    def command(self, payload, invalid=None):
        body = payload.model_dump(mode="json")
        body_digest = digest(body)
        with self.connection("command") as conn:
            state = self.lock(conn)
            existing = conn.execute(
                "SELECT * FROM commands WHERE key=%s", (payload.key,)
            ).fetchone()
            if existing:
                if existing["digest"] != body_digest:
                    raise Conflict("command key reused with changed payload")
                return existing["status"], existing["response"]
            if state["revision"] != payload.expected_revision:
                raise Conflict("stale expected_revision")
            action = payload.action
            if invalid:
                response, status = {"detail": invalid}, 422
                self.audit(conn, "rejected_manifest", {"digest": body_digest, "reason": invalid})
            else:
                if action != "submit" and payload.release is not None:
                    raise Conflict("release only accepted for submit")
                if action == "submit":
                    if payload.release is None or payload.release.role != "candidate":
                        raise Conflict("submit requires candidate manifest")
                    if state["phase"] not in {"PRODUCTION", "ROLLED_BACK", "PAUSED", "SUBMITTED"}:
                        raise Conflict("cannot replace active observation")
                    release = payload.release.model_dump()
                    if release["release_id"] == state["stable"]:
                        raise Conflict("release is already production")
                    state["registry"][release["release_id"]] = release
                    state["candidate"] = release["release_id"]
                    state["observation_id"], state["started_at"] = None, None
                    state["evidence"] = {"verdict": "UNKNOWN"}
                    self.transition(conn, state, "SUBMITTED", action)
                elif action in {"shadow", "canary"}:
                    gate = None
                    if action == "shadow":
                        if state["phase"] != "SUBMITTED":
                            raise Conflict("shadow requires submitted candidate")
                    else:
                        if state["phase"] != "SHADOW":
                            raise Conflict("canary requires shadow")
                        gate = self.evidence(conn, state)
                        if gate["verdict"] != "PASS":
                            raise Conflict("shadow window has not passed")
                    state["observation_id"] = uuid4().hex
                    state["started_at"] = datetime.now(UTC).isoformat()
                    state["evidence"] = {"verdict": "UNKNOWN"}
                    self.transition(conn, state, action.upper(), action, gate=gate)
                elif action == "promote":
                    if state["phase"] != "CANARY":
                        raise Conflict("complete passing canary window required")
                    gate = self.evidence(conn, state)
                    if gate["verdict"] != "PASS":
                        raise Conflict("complete passing canary window required")
                    state["evidence"] = gate
                    state["rollback_target"] = state["stable"]
                    state["stable"], state["candidate"] = state["candidate"], None
                    self.transition(conn, state, "PRODUCTION", action, gate=gate)
                elif action == "rollback":
                    if state["rollback_target"]:
                        state["candidate"] = state["stable"]
                        state["stable"] = state["rollback_target"]
                        state["rollback_target"] = None
                    self.transition(conn, state, "ROLLED_BACK", action)
                elif action == "evaluate":
                    self.evaluate(conn, state)
                response, status = state, 200
            conn.execute(
                "INSERT INTO commands VALUES (%s,%s,%s,%s)",
                (payload.key, body_digest, status, Jsonb(response)),
            )
            return status, response

    def admit(self, payload):
        body = payload.model_dump(mode="json")
        body_digest = digest(body)
        # Rejections must commit evidence, so return a result instead of raising in transaction.
        with self.connection("admission") as conn:
            state = self.lock(conn)
            existing = conn.execute(
                "SELECT digest FROM admissions WHERE event_id=%s", (payload.event_id,)
            ).fetchone()
            if existing:
                if existing["digest"] != body_digest:
                    raise Conflict("admission identity conflict")
                return True
            active = state["phase"] in {"SHADOW", "CANARY"}
            valid = payload.revision == state["revision"]
            if payload.kind == "stable":
                valid &= payload.release_id == state["stable"]
            else:
                expected = (
                    {"shadow", "shadow_dropped"} if state["phase"] == "SHADOW" else {"candidate"}
                )
                valid &= (
                    active and payload.kind in expected and payload.release_id == state["candidate"]
                )
            if not valid:
                if active and payload.revision == state["revision"] and payload.kind != "stable":
                    conn.execute(
                        "INSERT INTO rejected_admissions(observation_id,body) VALUES (%s,%s)",
                        (state["observation_id"], Jsonb(body)),
                    )
                self.audit(conn, "rejected_admission", body)
                return False
            observation = (
                state["observation_id"]
                if payload.kind != "stable" or state["rollback_target"]
                else None
            )
            conn.execute(
                "INSERT INTO admissions(event_id,digest,body,observation_id) VALUES (%s,%s,%s,%s)",
                (payload.event_id, body_digest, Jsonb(body), observation),
            )
            if observation:
                state["evidence"] = self.evidence(conn, state)
                self.save(conn, state)
            return True

    def outcome(self, payload):
        body = payload.model_dump(mode="json")
        with self.connection("outcome") as conn:
            state = self.lock(conn)
            event = conn.execute(
                "SELECT * FROM admissions WHERE event_id=%s", (payload.event_id,)
            ).fetchone()
            if not event or event["body"]["kind"] == "shadow_dropped":
                raise Conflict("outcome requires actual admission")
            if event["outcome"] is not None:
                if event["outcome"] != body:
                    raise Conflict("terminal outcome is immutable")
                return state
            conn.execute(
                "UPDATE admissions SET outcome=%s,terminal_at=clock_timestamp() WHERE event_id=%s",
                (Jsonb(body), payload.event_id),
            )
            observing = (
                state["phase"] in {"SHADOW", "CANARY", "PAUSED"}
                and event["body"]["release_id"] == state["candidate"]
            )
            promoted = (
                state["rollback_target"] is not None
                and event["body"]["release_id"] == state["stable"]
            )
            current_observation = (
                event["observation_id"] is not None
                and event["observation_id"] == state["observation_id"]
            )
            if current_observation:
                state["evidence"] = self.evidence(conn, state)
            if (observing or promoted) and current_observation:
                if payload.outcome == "lease_expired":
                    self.transition(conn, state, "PAUSED", "lease_expired")
                elif payload.outcome != "success":
                    if promoted:
                        state["candidate"] = state["stable"]
                        state["stable"] = state["rollback_target"]
                        state["rollback_target"] = None
                    self.transition(conn, state, "ROLLED_BACK", "candidate_failure")
                else:
                    self.save(conn, state)
            elif current_observation:
                self.save(conn, state)
            return state
