import platform

from sqlalchemy import insert, text

from benchmarks import legacy_sync
from benchmarks.common import benchmark_database, legacy_json, main_cli, measure, record
from models import AbstractCustomer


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


def run(args, url):
    with benchmark_database(url, tables=[AbstractCustomer.__table__]) as (engine, server_version):
        with engine.begin() as conn:
            seed(conn, args.customers, args.leads, args.payload_bytes)
            conn.execute(text("ANALYZE abstract_customer"))
        metrics = measure(engine, args, legacy_sync)
        with engine.connect() as conn:
            verify(conn, args.customers, args.leads)

    return {
        "scenario": "legacy_warm_full",
        "customers": args.customers,
        "leads": args.leads,
        "fixture_payload_bytes": args.payload_bytes,
        "postgresql": server_version,
        "python": platform.python_version(),
        **metrics,
    }


if __name__ == "__main__":
    main_cli(run, __doc__)
