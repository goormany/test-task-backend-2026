"""Measure the legacy full sync against a synthetic, pre-populated PostgreSQL schema."""

import argparse
from collections import Counter
import hashlib
import json
import logging
import os
import platform
import resource
from time import perf_counter
from typing import NamedTuple
from unittest.mock import patch

from flask import Flask
from sqlalchemy import create_engine, event, insert, text

import main
from amocrm import Customer, Lead
from models import AbstractCustomer, db


class CRMRecord(NamedTuple):
    id: int
    name: str
    custom_fields_values: dict
    payload: str
    contacts: tuple = ()
    companies: tuple = ()

    def get_field(self, name):
        return self.custom_fields_values.get(name, {}).get("value")

    def as_dict(self):
        return {"id": self.id, "name": self.name, "fixture_payload": self.payload}


def record(entity_type, crm_id, group_id, payload_bytes, revision):
    name = f"{entity_type}-{crm_id}-{revision}"
    payload = hashlib.shake_128(name.encode()).hexdigest((payload_bytes + 1) // 2)
    return CRMRecord(
        crm_id, name, {"Логин": {"value": f"login-{group_id}"}},
        payload[:payload_bytes],
    )


def legacy_json(item):
    return {
        "general": {"id": item.id, "login": item.get_field("Логин"), "name": item.name},
        "api_value": item.as_dict(),
    }


def seed(conn, customers, leads, payload_bytes):
    rows = []
    for group in range(1, customers + 1):
        customer = record("customer", group, group, payload_bytes, "old")
        rows.append({
            "amo_customers": [legacy_json(customer)],
            "amo_leads": [
                legacy_json(record("lead", lead, group, payload_bytes, "old"))
                for lead in range(group, leads + 1, customers)
            ],
        })
        if len(rows) == 250:
            conn.execute(insert(AbstractCustomer.__table__), rows)
            rows.clear()
    if rows:
        conn.execute(insert(AbstractCustomer.__table__), rows)
    stale_id = customers + 1
    stale = record("customer", stale_id, stale_id, payload_bytes, "old")
    conn.execute(insert(AbstractCustomer.__table__), [{"amo_customers": [legacy_json(stale)]}])


def verify(conn, customers, leads):
    groups = conn.scalar(text("SELECT count(*) FROM abstract_customer"))
    if groups != customers:
        raise RuntimeError(f"Expected {customers} groups after cleanup, got {groups}")
    for column, expected in (("amo_customers", customers), ("amo_leads", leads)):
        total, unique_ids, fresh = conn.execute(text(f"""
            SELECT count(*), count(DISTINCT item #>> '{{general,id}}'),
                   count(*) FILTER (WHERE item #>> '{{api_value,name}}' LIKE '%-new')
            FROM abstract_customer
            CROSS JOIN LATERAL jsonb_array_elements({column}) AS item
        """)).one()
        if (total, unique_ids, fresh) != (expected, expected, expected):
            raise RuntimeError(f"{column}: expected {expected} unique fresh rows, "
                               f"got total={total}, unique={unique_ids}, fresh={fresh}")


class SyncErrors(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.ERROR)
        self.count = 0

    def emit(self, record):
        self.count += 1


def measure(engine, args):
    def crm_fixture(entity_type, **kwargs):
        if entity_type is Customer:
            for crm_id in range(1, args.customers + 1):
                yield record("customer", crm_id, crm_id, args.payload_bytes, "new")
        elif entity_type is Lead:
            for crm_id in range(1, args.leads + 1):
                group = (crm_id - 1) % args.customers + 1
                yield record("lead", crm_id, group, args.payload_bytes, "new")
        else:
            raise ValueError(f"Unexpected CRM type: {entity_type}")

    counts = Counter()

    def count_sql(conn, cursor, statement, parameters, context, executemany):
        counts[statement.split(None, 1)[0].upper()] += 1

    def count_commit(conn):
        counts["COMMIT"] += 1

    events = [("before_cursor_execute", count_sql), ("commit", count_commit)]
    errors = SyncErrors()
    main.logger.addHandler(errors)
    for name, callback in events:
        event.listen(engine, name, callback)

    try:
        with patch.object(main, "amocrm_get", crm_fixture):
            rss_before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            started = perf_counter()
            main.collect_leads_customers(is_full=True)
            seconds = perf_counter() - started
            rss_after = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    finally:
        for name, callback in events:
            event.remove(engine, name, callback)
        main.logger.removeHandler(errors)

    if errors.count:
        raise RuntimeError(f"Sync logged {errors.count} errors")

    commits = counts.pop("COMMIT", 0)
    return {
        "elapsed_seconds": round(seconds, 3),
        "sql_executions": sum(counts.values()),
        "sql_by_verb": dict(counts),
        "connection_commits": commits,
        "process_peak_rss_before_mib": round(rss_before / 1024, 2),
        "process_peak_rss_after_mib": round(rss_after / 1024, 2),
    }


def run(args, url):
    # schema = f"sync_bench_{uuid4().hex}"
    schema = "public"
    app = Flask(__name__)
    app.config["SQLALCHEMY_DATABASE_URI"] = url
    db.init_app(app)
    admin = create_engine(url)

    with admin.begin() as conn:
        conn.execute(text(f"DROP SCHEMA IF EXISTS {schema}"))
        conn.execute(text(f"CREATE SCHEMA {schema}"))
        server_version = conn.scalar(text("SHOW server_version"))
    try:
        with app.app_context():
            engine = db.engine

            @event.listens_for(engine, "connect")
            def set_search_path(connection, _):
                cursor = connection.cursor()
                try:
                    cursor.execute(f"SET search_path TO {schema}")
                    connection.commit()
                finally:
                    cursor.close()

            try:
                db.metadata.create_all(
                    bind=db.engine,
                    tables=[AbstractCustomer.__table__],
                )
                with engine.begin() as conn:
                    seed(conn, args.customers, args.leads, args.payload_bytes)
                    conn.execute(text("ANALYZE abstract_customer"))
                metrics = measure(engine, args)
                db.session.remove()
                with engine.connect() as conn:
                    verify(conn, args.customers, args.leads)
            finally:
                db.session.remove()
                engine.dispose()
    finally:
        # with admin.begin() as conn:
        #     conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        admin.dispose()

    return {
        "scenario": "legacy_warm_full",
        "customers": args.customers,
        "leads": args.leads,
        "fixture_payload_bytes": args.payload_bytes,
        "postgresql": server_version,
        "python": platform.python_version(),
        **metrics,
    }


def main_cli():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--customers", type=int, default=200)
    parser.add_argument("--leads", type=int, default=500)
    parser.add_argument("--payload-bytes", type=int, default=1024)
    args = parser.parse_args()
    if args.customers < 1 or args.leads < 0 or args.payload_bytes < 0:
        parser.error("customers must be positive, leads and payload bytes non-negative")
    url = os.environ.get("SYNC_BENCH_DATABASE_URL", "")
    if not url.startswith("postgresql+pg8000://"):
        parser.error("set SYNC_BENCH_DATABASE_URL to a PostgreSQL benchmark database "
                     "using the postgresql+pg8000 driver")
    if platform.system() != "Linux":
        parser.error("the RSS measurement requires Linux")
    print(json.dumps(run(args, url), ensure_ascii=False))


if __name__ == "__main__":
    main_cli()
