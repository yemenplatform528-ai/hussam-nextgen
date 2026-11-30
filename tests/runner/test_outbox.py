from __future__ import annotations

import json
import os
import re
import uuid
from contextlib import contextmanager

import psycopg
import pytest
from psycopg import sql
from sqlalchemy import inspect, select
from sqlalchemy.orm import Session

from app.core.governance.outbox import DomainEvent
from app.core.governance.outbox_repository import OutboxRepository
from app.core.models.core import Tenant
from app.core.models.governance import OutboxEvent
from app.runner.outbox import PostgresOutboxRelay
from app.runner.postgres import PostgresQueue

APP_DB_URL = os.getenv("DATABASE_URL")
RUNNER_DB_URL = os.getenv("RUNNER_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    not APP_DB_URL or not RUNNER_DB_URL,
    reason="disposable application and Runner PostgreSQL are not configured",
)


@pytest.fixture
def app_engine():
    from sqlalchemy import create_engine

    engine = create_engine(APP_DB_URL)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def db():
    connection = psycopg.connect(RUNNER_DB_URL)
    try:
        yield connection
    finally:
        connection.close()


class RoleScopedConnection:
    """Run each relay transaction under a real non-owner, non-bypass PostgreSQL role."""

    def __init__(self, connection, role_name: str):
        self.connection = connection
        self.role_name = role_name

    @contextmanager
    def transaction(self):
        with self.connection.transaction():
            self.connection.execute(
                sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(self.role_name))
            )
            yield self

    def execute(self, query, params=None):
        return self.connection.execute(query, params)


@pytest.fixture
def relay_connection(db):
    role = f"runner_outbox_relay_{uuid.uuid4().hex}"
    role_identifier = sql.Identifier(role)
    with db.transaction():
        db.execute(
            sql.SQL(
                "CREATE ROLE {} NOLOGIN NOSUPERUSER NOBYPASSRLS "
                "NOCREATEDB NOCREATEROLE"
            ).format(role_identifier)
        )
        db.execute(
            sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(role_identifier)
        )
        db.execute(
            sql.SQL("GRANT SELECT ON TABLE public.outbox_events TO {}").format(
                role_identifier
            )
        )
        db.execute(
            sql.SQL(
                "GRANT UPDATE (published) ON TABLE public.outbox_events TO {}"
            ).format(role_identifier)
        )
        db.execute(
            sql.SQL("GRANT USAGE ON SCHEMA hussam_runner_v1 TO {}").format(
                role_identifier
            )
        )
        db.execute(
            sql.SQL(
                "GRANT SELECT,INSERT ON TABLE hussam_runner_v1.tasks TO {}"
            ).format(role_identifier)
        )
        db.execute(
            sql.SQL(
                "GRANT INSERT ON TABLE hussam_runner_v1.audit_events TO {}"
            ).format(role_identifier)
        )
        db.execute(
            sql.SQL(
                "GRANT USAGE,SELECT ON SEQUENCE "
                "hussam_runner_v1.audit_events_id_seq TO {}"
            ).format(role_identifier)
        )
        flags = db.execute(
            "SELECT rolsuper,rolbypassrls,rolcreatedb,rolcreaterole,rolcanlogin "
            "FROM pg_roles WHERE rolname=%s",
            (role,),
        ).fetchone()
        assert flags == (False, False, False, False, False)

    try:
        yield RoleScopedConnection(db, role)
    finally:
        with db.transaction():
            db.execute(
                sql.SQL("DROP OWNED BY {}").format(role_identifier)
            )
            db.execute(
                sql.SQL("DROP ROLE {}").format(role_identifier)
            )


def append_application_event(
    engine, *, tenant_id: int, event_id: str, event_type: str, payload: dict
):
    with Session(engine) as session:
        with session.begin():
            if session.get(Tenant, tenant_id) is None:
                session.add(
                    Tenant(
                        id=tenant_id,
                        name=f"Runner integration tenant {tenant_id}",
                        status="active",
                    )
                )
                session.flush()
            return OutboxRepository(session).append(
                DomainEvent(
                    event_type=event_type,
                    aggregate_type="runner_integration",
                    aggregate_id=event_id,
                    tenant_id=tenant_id,
                    payload=payload,
                    event_id=event_id,
                )
            )


def event_published(connection, event_id: str) -> bool:
    with connection.transaction():
        return connection.execute(
            "SELECT published FROM public.outbox_events WHERE event_id=%s",
            (event_id,),
        ).fetchone()[0]


def task_counts(connection, tenant_id: int, event_id: str) -> tuple[int, int]:
    with connection.transaction():
        connection.execute(
            "SELECT set_config('app.tenant_id', %s, true)", (str(tenant_id),)
        )
        task_count = connection.execute(
            """SELECT count(*) FROM hussam_runner_v1.tasks
               WHERE tenant_id=%s AND idempotency_key=%s""",
            (tenant_id, f"outbox:{event_id}"),
        ).fetchone()[0]
        audit_count = connection.execute(
            """SELECT count(*) FROM hussam_runner_v1.audit_events
               WHERE tenant_id=%s AND safe_metadata->>'event_id'=%s""",
            (tenant_id, event_id),
        ).fetchone()[0]
        return task_count, audit_count


def test_migrations_create_the_real_application_outbox_contract(app_engine):
    inspector = inspect(app_engine)
    columns = {column["name"] for column in inspector.get_columns("outbox_events")}
    assert {
        "id",
        "event_id",
        "tenant_id",
        "event_type",
        "aggregate_type",
        "aggregate_id",
        "payload",
        "published",
    }.issubset(columns)

    foreign_keys = inspector.get_foreign_keys("outbox_events")
    assert any(
        foreign_key["constrained_columns"] == ["tenant_id"]
        and foreign_key["referred_table"] == "tenants"
        and foreign_key["referred_columns"] == ["id"]
        for foreign_key in foreign_keys
    )

    unique_columns = {
        tuple(constraint.get("column_names") or ())
        for constraint in inspector.get_unique_constraints("outbox_events")
    }
    unique_columns.update(
        tuple(index.get("column_names") or ())
        for index in inspector.get_indexes("outbox_events")
        if index.get("unique")
    )
    assert ("event_id",) in unique_columns


def test_relay_uses_real_application_schema_and_accepts_only_matching_idempotency(
    app_engine, db, relay_connection
):
    tenant_id = uuid.uuid4().int % 2_000_000_000 + 1
    event_id = uuid.uuid4().hex
    event_type = "order.created"
    payload = {"amount": 5}
    append_application_event(
        app_engine,
        tenant_id=tenant_id,
        event_id=event_id,
        event_type=event_type,
        payload=payload,
    )

    expected_task_payload = {
        "event_id": event_id,
        "event_type": event_type,
        "aggregate_type": "runner_integration",
        "aggregate_id": event_id,
        "data": payload,
    }
    # Pre-existing identical task is a valid idempotent replay, not a key collision.
    PostgresQueue(db).enqueue(
        tenant_id=tenant_id,
        task_type="handle_order_created",
        payload=expected_task_payload,
        idempotency_key=f"outbox:{event_id}",
    )

    relay = PostgresOutboxRelay(
        relay_connection,
        event_handlers={event_type: "handle_order_created"},
    )
    assert relay.relay_once(tenant_id=tenant_id) == 1
    assert relay.relay_once(tenant_id=tenant_id) == 0

    with db.transaction():
        db.execute(
            "SELECT set_config('app.tenant_id', %s, true)", (str(tenant_id),)
        )
        task = db.execute(
            """SELECT task_type,handler_version,payload
               FROM hussam_runner_v1.tasks
               WHERE tenant_id=%s AND idempotency_key=%s""",
            (tenant_id, f"outbox:{event_id}"),
        ).fetchone()
    assert event_published(db, event_id) is True
    assert task is not None
    assert task[0] == "handle_order_created"
    assert task[1] == "1"
    assert task[2] == expected_task_payload
    assert task_counts(db, tenant_id, event_id) == (1, 1)


def test_relay_role_is_non_owner_non_bypass_and_runner_rls_hides_other_tenants(
    db, relay_connection
):
    tenant_a = uuid.uuid4().int % 2_000_000_000 + 1
    tenant_b = tenant_a + 1
    PostgresQueue(db).enqueue(
        tenant_id=tenant_a,
        task_type="visible",
        payload={},
        idempotency_key=f"visible:{uuid.uuid4().hex}",
    )
    PostgresQueue(db).enqueue(
        tenant_id=tenant_b,
        task_type="hidden",
        payload={},
        idempotency_key=f"hidden:{uuid.uuid4().hex}",
    )

    with relay_connection.transaction():
        role_flags = relay_connection.execute(
            "SELECT rolsuper,rolbypassrls FROM pg_roles WHERE rolname=current_user"
        ).fetchone()
        assert role_flags == (False, False)
        relay_connection.execute(
            "SELECT set_config('app.tenant_id', %s, true)", (str(tenant_a),)
        )
        visible = relay_connection.execute(
            "SELECT task_type FROM hussam_runner_v1.tasks ORDER BY task_type"
        ).fetchall()
    assert visible == [("visible",)]


def test_relay_is_tenant_scoped(app_engine, db, relay_connection):
    tenant_a = uuid.uuid4().int % 2_000_000_000 + 1
    tenant_b = tenant_a + 1
    event_a = uuid.uuid4().hex
    event_b = uuid.uuid4().hex
    append_application_event(
        app_engine,
        tenant_id=tenant_a,
        event_id=event_a,
        event_type="order.created",
        payload={"tenant": "a"},
    )
    append_application_event(
        app_engine,
        tenant_id=tenant_b,
        event_id=event_b,
        event_type="order.created",
        payload={"tenant": "b"},
    )

    relay = PostgresOutboxRelay(
        relay_connection,
        event_handlers={"order.created": "handle_order_created"},
    )
    assert relay.relay_once(tenant_id=tenant_a) == 1
    assert event_published(db, event_a) is True
    assert event_published(db, event_b) is False
    assert relay.relay_once(tenant_id=tenant_b) == 1
    assert event_published(db, event_b) is True


def test_existing_outbox_idempotency_key_with_different_payload_fails_closed(
    app_engine, db, relay_connection
):
    tenant_id = uuid.uuid4().int % 2_000_000_000 + 1
    event_id = uuid.uuid4().hex
    append_application_event(
        app_engine,
        tenant_id=tenant_id,
        event_id=event_id,
        event_type="order.created",
        payload={"amount": 5},
    )
    queue = PostgresQueue(db)
    conflicting_task_id = queue.enqueue(
        tenant_id=tenant_id,
        task_type="different_handler",
        payload={"different": True},
        idempotency_key=f"outbox:{event_id}",
    )

    relay = PostgresOutboxRelay(
        relay_connection,
        event_handlers={"order.created": "handle_order_created"},
    )
    with pytest.raises(RuntimeError, match="different task contract"):
        relay.relay_once(tenant_id=tenant_id)

    assert event_published(db, event_id) is False
    assert task_counts(db, tenant_id, event_id) == (1, 0)

    with db.transaction():
        db.execute(
            "SELECT set_config('app.tenant_id', %s, true)", (str(tenant_id),)
        )
        db.execute(
            "DELETE FROM hussam_runner_v1.tasks WHERE id=%s AND tenant_id=%s",
            (conflicting_task_id, tenant_id),
        )
    assert PostgresOutboxRelay(
        relay_connection,
        event_handlers={"order.created": "handle_order_created"},
    ).relay_once(tenant_id=tenant_id) == 1
    assert event_published(db, event_id) is True


def test_relay_transaction_rolls_back_queue_insert_when_publish_mark_raises(
    app_engine, db, relay_connection
):
    tenant_id = uuid.uuid4().int % 2_000_000_000 + 1
    event_id = uuid.uuid4().hex
    append_application_event(
        app_engine,
        tenant_id=tenant_id,
        event_id=event_id,
        event_type="order.created",
        payload={"amount": 5},
    )

    class FailOnPublishUpdate:
        def __init__(self, connection):
            self.connection = connection

        def transaction(self):
            return self.connection.transaction()

        def execute(self, query, params=None):
            if re.search(
                r"update\s+outbox_events\s+set\s+published\s*=\s*true",
                str(query),
                flags=re.IGNORECASE,
            ):
                raise RuntimeError("forced isolated rollback probe")
            return self.connection.execute(query, params)

    failing_relay = PostgresOutboxRelay(
        FailOnPublishUpdate(relay_connection),
        event_handlers={"order.created": "handle_order_created"},
    )
    with pytest.raises(RuntimeError, match="forced isolated rollback probe"):
        failing_relay.relay_once(tenant_id=tenant_id)

    assert event_published(db, event_id) is False
    assert task_counts(db, tenant_id, event_id) == (0, 0)
    assert PostgresOutboxRelay(
        relay_connection,
        event_handlers={"order.created": "handle_order_created"},
    ).relay_once(tenant_id=tenant_id) == 1


def test_relay_transaction_rolls_back_when_source_update_returns_zero_rows(
    app_engine, db, relay_connection
):
    tenant_id = uuid.uuid4().int % 2_000_000_000 + 1
    event_id = uuid.uuid4().hex
    append_application_event(
        app_engine,
        tenant_id=tenant_id,
        event_id=event_id,
        event_type="order.created",
        payload={"amount": 5},
    )

    with db.transaction():
        db.execute(
            """CREATE OR REPLACE FUNCTION public.runner_test_skip_outbox_publish()
               RETURNS trigger LANGUAGE plpgsql AS $$
               BEGIN
                   IF NEW.published IS TRUE THEN
                       RETURN NULL;
                   END IF;
                   RETURN NEW;
               END;
               $$"""
        )
        db.execute(
            """CREATE TRIGGER runner_test_skip_outbox_publish
               BEFORE UPDATE OF published ON public.outbox_events
               FOR EACH ROW
               WHEN (OLD.published IS FALSE AND NEW.published IS TRUE)
               EXECUTE FUNCTION public.runner_test_skip_outbox_publish()"""
        )

    try:
        relay = PostgresOutboxRelay(
            relay_connection,
            event_handlers={"order.created": "handle_order_created"},
        )
        with pytest.raises(RuntimeError, match="source event was not marked published"):
            relay.relay_once(tenant_id=tenant_id)
    finally:
        with db.transaction():
            db.execute(
                "DROP TRIGGER IF EXISTS runner_test_skip_outbox_publish "
                "ON public.outbox_events"
            )
            db.execute(
                "DROP FUNCTION IF EXISTS public.runner_test_skip_outbox_publish()"
            )

    assert event_published(db, event_id) is False
    assert task_counts(db, tenant_id, event_id) == (0, 0)
    assert PostgresOutboxRelay(
        relay_connection,
        event_handlers={"order.created": "handle_order_created"},
    ).relay_once(tenant_id=tenant_id) == 1


def test_unhandled_and_oversized_events_remain_unpublished(app_engine, db, relay_connection):
    tenant_id = uuid.uuid4().int % 2_000_000_000 + 1
    unknown_event = uuid.uuid4().hex
    oversized_event = uuid.uuid4().hex
    append_application_event(
        app_engine,
        tenant_id=tenant_id,
        event_id=unknown_event,
        event_type="operator.review.required",
        payload={"reason": "unknown event type"},
    )
    append_application_event(
        app_engine,
        tenant_id=tenant_id,
        event_id=oversized_event,
        event_type="order.created",
        payload={"lines": ["x" * 1200 for _ in range(100)]},
    )

    relay = PostgresOutboxRelay(
        relay_connection,
        event_handlers={"order.created": "handle_order_created"},
    )
    assert relay.relay_once(tenant_id=tenant_id) == 0
    assert event_published(db, unknown_event) is False
    assert event_published(db, oversized_event) is False
    assert task_counts(db, tenant_id, oversized_event) == (0, 0)


def test_application_outbox_append_is_transactional(app_engine):
    tenant_id = uuid.uuid4().int % 2_000_000_000 + 1
    event_id = uuid.uuid4().hex

    class RollbackProbe(Exception):
        pass

    with Session(app_engine) as session:
        with pytest.raises(RollbackProbe):
            with session.begin():
                session.add(
                    Tenant(
                        id=tenant_id,
                        name=f"Runner rollback tenant {tenant_id}",
                        status="active",
                    )
                )
                session.flush()
                OutboxRepository(session).append(
                    DomainEvent(
                        event_type="order.created",
                        aggregate_type="runner_integration",
                        aggregate_id=event_id,
                        tenant_id=tenant_id,
                        payload={"amount": 5},
                        event_id=event_id,
                    )
                )
                raise RollbackProbe()

    with Session(app_engine) as session:
        assert session.scalar(
            select(OutboxEvent).where(OutboxEvent.event_id == event_id)
        ) is None
