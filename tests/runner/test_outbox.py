from __future__ import annotations

import os
import re
import uuid

import psycopg
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.governance.outbox import DomainEvent
from app.core.governance.outbox_repository import OutboxRepository
from app.core.models.core import Tenant
from app.core.models.governance import OutboxEvent
from app.runner.outbox import PostgresOutboxRelay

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


def append_application_event(engine, *, tenant_id: int, event_id: str,
                             event_type: str, payload: dict):
    with Session(engine) as session:
        with session.begin():
            session.add(Tenant(
                id=tenant_id,
                name=f"Runner integration tenant {tenant_id}",
                status="active",
            ))
            session.flush()
            return OutboxRepository(session).append(DomainEvent(
                event_type=event_type,
                aggregate_type="runner_integration",
                aggregate_id=event_id,
                tenant_id=tenant_id,
                payload=payload,
                event_id=event_id,
            ))


def test_relay_uses_real_application_outbox_schema_and_is_idempotent(app_engine, db):
    tenant_id = uuid.uuid4().int % 2_000_000_000 + 1
    event_id = uuid.uuid4().hex
    append_application_event(
        app_engine, tenant_id=tenant_id, event_id=event_id,
        event_type="order.created", payload={"amount": 5},
    )

    relay = PostgresOutboxRelay(db, event_handlers={"order.created": "handle_order_created"})
    assert relay.relay_once(tenant_id=tenant_id) == 1
    assert relay.relay_once(tenant_id=tenant_id) == 0

    with db.transaction():
        db.execute("SELECT set_config('app.tenant_id', %s, true)", (str(tenant_id),))
        task = db.execute(
            """SELECT task_type,payload::text FROM hussam_runner_v1.tasks
               WHERE tenant_id=%s AND idempotency_key=%s""",
            (tenant_id, f"outbox:{event_id}"),
        ).fetchone()
        published = db.execute(
            "SELECT published FROM outbox_events WHERE event_id=%s", (event_id,)
        ).fetchone()[0]
    assert published is True
    assert task is not None and task[0] == "handle_order_created"
    assert event_id in task[1]


def test_relay_is_tenant_scoped(app_engine, db):
    tenant_a = uuid.uuid4().int % 2_000_000_000 + 1
    tenant_b = tenant_a + 1
    event_a = uuid.uuid4().hex
    event_b = uuid.uuid4().hex
    append_application_event(
        app_engine, tenant_id=tenant_a, event_id=event_a,
        event_type="order.created", payload={"tenant": "a"},
    )
    append_application_event(
        app_engine, tenant_id=tenant_b, event_id=event_b,
        event_type="order.created", payload={"tenant": "b"},
    )

    relay = PostgresOutboxRelay(db, event_handlers={"order.created": "handle_order_created"})
    assert relay.relay_once(tenant_id=tenant_a) == 1
    with db.transaction():
        published_a = db.execute(
            "SELECT published FROM outbox_events WHERE event_id=%s", (event_a,)
        ).fetchone()[0]
        published_b = db.execute(
            "SELECT published FROM outbox_events WHERE event_id=%s", (event_b,)
        ).fetchone()[0]
    assert published_a is True
    assert published_b is False
    assert relay.relay_once(tenant_id=tenant_b) == 1


def test_relay_transaction_rolls_back_queue_insert_when_publish_mark_fails(app_engine, db):
    tenant_id = uuid.uuid4().int % 2_000_000_000 + 1
    event_id = uuid.uuid4().hex
    append_application_event(
        app_engine, tenant_id=tenant_id, event_id=event_id,
        event_type="order.created", payload={"amount": 5},
    )

    class FailOnPublishUpdate:
        def __init__(self, connection):
            self.connection = connection

        def transaction(self):
            return self.connection.transaction()

        def execute(self, query, params=None):
            if re.search(r"update\s+outbox_events\s+set\s+published\s*=\s*true",
                         str(query), flags=re.IGNORECASE):
                raise RuntimeError("forced isolated rollback probe")
            return self.connection.execute(query, params)

    failing_relay = PostgresOutboxRelay(
        FailOnPublishUpdate(db), event_handlers={"order.created": "handle_order_created"}
    )
    with pytest.raises(RuntimeError, match="forced isolated rollback probe"):
        failing_relay.relay_once(tenant_id=tenant_id)

    with db.transaction():
        db.execute("SELECT set_config('app.tenant_id', %s, true)", (str(tenant_id),))
        published = db.execute(
            "SELECT published FROM outbox_events WHERE event_id=%s", (event_id,)
        ).fetchone()[0]
        task_count = db.execute(
            """SELECT count(*) FROM hussam_runner_v1.tasks
               WHERE tenant_id=%s AND idempotency_key=%s""",
            (tenant_id, f"outbox:{event_id}"),
        ).fetchone()[0]
    assert published is False
    assert task_count == 0

    relay = PostgresOutboxRelay(db, event_handlers={"order.created": "handle_order_created"})
    assert relay.relay_once(tenant_id=tenant_id) == 1


def test_application_outbox_append_is_transactional(app_engine):
    tenant_id = uuid.uuid4().int % 2_000_000_000 + 1
    event_id = uuid.uuid4().hex

    class RollbackProbe(Exception):
        pass

    with Session(app_engine) as session:
        with pytest.raises(RollbackProbe):
            with session.begin():
                session.add(Tenant(
                    id=tenant_id,
                    name=f"Runner rollback tenant {tenant_id}",
                    status="active",
                ))
                session.flush()
                OutboxRepository(session).append(DomainEvent(
                    event_type="order.created",
                    aggregate_type="runner_integration",
                    aggregate_id=event_id,
                    tenant_id=tenant_id,
                    payload={"amount": 5},
                    event_id=event_id,
                ))
                raise RollbackProbe()

    with Session(app_engine) as session:
        assert session.scalar(
            select(OutboxEvent).where(OutboxEvent.event_id == event_id)
        ) is None
