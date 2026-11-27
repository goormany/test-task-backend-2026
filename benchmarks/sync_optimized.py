"""Measure the optimized full sync against a synthetic, pre-populated PostgreSQL schema."""

import platform

from sqlalchemy import insert, text

import main
from benchmarks.common import benchmark_database, legacy_json, main_cli, measure, record
from models import CRMCustomer, CRMLead


def seed(conn, customers, leads, payload_bytes):
    group_ids = conn.execute(text(
        "INSERT INTO abstract_customer (created_at) "
        "SELECT now() FROM generate_series(1, :size) RETURNING id"
    ), {"size": customers + 1}).scalars().all()

    def entity_row(kind, crm_id, group_number):
        item = record(kind, crm_id, group_number, payload_bytes, "old")
        return {
            "id": item.id,
            "abstract_customer_id": group_ids[group_number - 1],
            "login": item.get_field("Логин"),
            "name": item.name,
            "payload": main.make_payload(legacy_json(item)),
        }

    for model, rows in (
        (CRMCustomer, (entity_row("customer", crm_id, crm_id) for crm_id in range(1, customers + 2))),
        (CRMLead, (entity_row("lead", crm_id, (crm_id - 1) % customers + 1)
                   for crm_id in range(1, leads + 1))),
    ):
        for batch in main.batches(rows):
            conn.execute(insert(model.__table__).values(batch))


def verify(conn, customers, leads):
    groups = conn.scalar(text("SELECT count(*) FROM abstract_customer"))
    if groups != customers:
        raise RuntimeError(f"Expected {customers} groups after cleanup, got {groups}")
    for table, expected in (("crm_customer", customers), ("crm_lead", leads)):
        total, fresh = conn.execute(text(f"""
            SELECT count(*) AS total, count(*) FILTER (WHERE name LIKE '%-new') AS fresh
            FROM {table}
        """)).one()
        if (total, fresh) != (expected, expected):
            raise RuntimeError(f"{table}: expected {expected} fresh rows, got {total=} and {fresh=}")

    unmatched = conn.scalar(text("""
        SELECT count(*)
        FROM crm_lead AS lead
        WHERE NOT EXISTS (
            SELECT 1 FROM crm_customer AS customer
            WHERE customer.abstract_customer_id = lead.abstract_customer_id
              AND customer.login = lead.login
        )
    """))
    if unmatched:
        raise RuntimeError(f"{unmatched} leads are assigned to the wrong group")


def run(args, url):
    with benchmark_database(url) as (engine, server_version):
        with engine.begin() as conn:
            seed(conn, args.customers, args.leads, args.payload_bytes)
            conn.execute(text("ANALYZE abstract_customer, crm_customer, crm_lead"))
        metrics = measure(engine, args, main)
        with engine.connect() as conn:
            verify(conn, args.customers, args.leads)

    return {
        "scenario": "optimized_warm_full",
        "customers": args.customers,
        "leads": args.leads,
        "fixture_payload_bytes": args.payload_bytes,
        "postgresql": server_version,
        "python": platform.python_version(),
        **metrics,
    }


if __name__ == "__main__":
    main_cli(run, __doc__)
