import os
from types import SimpleNamespace

import pytest
from sqlalchemy import insert, select

import main
from amocrm import Customer
from benchmarks.sync_optimized import benchmark_database
from models import (
    AbstractCustomer, CRMCompany, CRMContact, CRMCustomer, CRMCustomerCompany,
    CRMCustomerContact, CRMLead, CRMLeadContact,
)


def crm_record(crm_id, login, *, contacts=(), companies=(), status_id=None, name=None):
    fields = {"Логин": {"value": login}}
    return SimpleNamespace(
        id=crm_id,
        name=name if name is not None else f"entity {crm_id}",
        status_id=status_id,
        custom_fields_values=fields,
        get_field=lambda key: fields.get(key, {}).get("value"),
        as_dict=lambda: {
            "id": crm_id,
            "custom_fields_values": fields,
            "_embedded": {"contacts": contacts, "companies": companies},
        },
    )


def test_login_index_tracks_renames_and_merges():
    index = ({}, {})
    redirects = {}
    main.remember_match(index, 1, 10, "old")
    main.remember_match(index, 2, 20, "new")
    main.remember_match(index, 1, 10, "new")

    assert main.find_group_by_login("old", *index, redirects) is None
    assert main.find_group_by_login("new", *index, redirects) is None

    redirects[10] = 20
    assert main.find_group_by_login("new", *index, redirects) is None
    assert main.find_group_by_id(1, index[0], redirects) == 20


def test_payload_keeps_metadata_and_drops_column_values():
    record = crm_record(1, "company", contacts=[{"id": 31, "is_main": True}])
    payload = main.make_payload(main.get_customer_json(record))

    assert {"id", "login", "name"}.isdisjoint(payload["general"])
    assert "id" not in payload["api_value"]
    assert payload["api_value"]["custom_fields_values"]["Логин"] == {}
    assert payload["api_value"]["_embedded"]["contacts"] == [{"id": 31, "is_main": True}]
    assert record.custom_fields_values["Логин"]["value"] == "company"


@pytest.fixture
def postgres():
    url = os.environ.get("SYNC_BENCH_DATABASE_URL")
    if not url:
        pytest.skip("Set SYNC_BENCH_DATABASE_URL to a PostgreSQL test database")
    with benchmark_database(url) as (engine, _):
        yield engine


def make_groups(connection, count):
    table = AbstractCustomer.__table__
    return connection.execute(
        insert(table).values([{"send_methods": []} for _ in range(count)]).returning(table.c.id)
    ).scalars().all()


def seed_entity(connection, model, crm_id, group_id, login):
    connection.execute(insert(model.__table__).values(
        id=crm_id, abstract_customer_id=group_id, login=login, name="old name", payload={},
    ))


def test_full_sync_matches_groups_and_removes_stale_rows(postgres, monkeypatch):
    monkeypatch.setattr(main, "BATCH_SIZE", 2)
    with postgres.begin() as conn:
        source, target, fallback, duplicate_a, duplicate_b, stale = make_groups(conn, 6)
        seed_entity(conn, CRMCustomer, 1, source, "old-login")
        seed_entity(conn, CRMCustomer, 4, stale, "stale")
        seed_entity(conn, CRMLead, 101, target, "old-login")
        seed_entity(conn, CRMLead, 102, fallback, "fallback")
        seed_entity(conn, CRMLead, 103, duplicate_a, "duplicate")
        seed_entity(conn, CRMLead, 104, duplicate_b, "duplicate")
        conn.execute(insert(CRMContact.__table__).values(id=399, name="удалить", payload={}))
        conn.execute(insert(CRMCustomerContact.__table__).values(customer_id=4, contact_id=399))

    customers = [
        crm_record(1, "new-login", contacts=[{"id": 301}], companies=[{"id": 401}]),
        crm_record(2, "fallback"),
        crm_record(3, "duplicate"),
        crm_record(5, None),
    ]
    leads = [
        crm_record(101, "new-login", contacts=[{"id": 302}]),
        crm_record(102, "fallback"),
        crm_record(105, "new-login"),
        crm_record(106, None),
    ]
    monkeypatch.setattr(main, "amocrm_get", lambda kind, **_: iter(customers if kind is Customer else leads))

    main.collect_leads_customers()

    with postgres.connect() as conn:
        customers_by_id = dict(conn.execute(select(CRMCustomer.id, CRMCustomer.abstract_customer_id)).all())
        leads_by_id = dict(conn.execute(select(CRMLead.id, CRMLead.abstract_customer_id)).all())
        assert set(customers_by_id) == {1, 2, 3}
        assert set(leads_by_id) == {101, 102, 105, 106}
        assert customers_by_id[1] == leads_by_id[101] == leads_by_id[105] == target
        assert customers_by_id[2] == leads_by_id[102] == fallback
        assert customers_by_id[3] not in {duplicate_a, duplicate_b}
        assert set(conn.scalars(select(AbstractCustomer.id))) == {*customers_by_id.values(), *leads_by_id.values()}
        assert set(conn.scalars(select(CRMContact.id))) == {301, 302}
        assert set(conn.scalars(select(CRMCompany.id))) == {401}
        assert conn.execute(select(CRMCustomerContact.customer_id, CRMCustomerContact.contact_id)).one() == (1, 301)
        assert conn.execute(select(CRMCustomerCompany.customer_id, CRMCustomerCompany.company_id)).one() == (1, 401)
        assert conn.execute(select(CRMLeadContact.lead_id, CRMLeadContact.contact_id)).one() == (101, 302)


def test_failed_export_rolls_back_writes_and_partial_sync_skips_cleanup(postgres, monkeypatch):
    monkeypatch.setattr(main, "BATCH_SIZE", 1)
    with postgres.begin() as conn:
        first, stale = make_groups(conn, 2)
        seed_entity(conn, CRMCustomer, 1, first, "old-login")
        seed_entity(conn, CRMCustomer, 2, stale, "stale")

    def interrupted(kind, **_):
        if kind is Customer:
            yield crm_record(1, "new-login")
        else:
            yield crm_record(101, None)
            raise RuntimeError("CRM unavailable")

    monkeypatch.setattr(main, "amocrm_get", interrupted)
    with pytest.raises(RuntimeError, match="CRM unavailable"):
        main.collect_leads_customers()

    with postgres.connect() as conn:
        assert dict(conn.execute(select(CRMCustomer.id, CRMCustomer.login)).all()) == {1: "old-login", 2: "stale"}
        assert list(conn.scalars(select(CRMLead.id))) == []

    def partial(kind, **_):
        if kind is Customer:
            yield crm_record(1, "new-login")
            yield crm_record(3, "closed", status_id=111349)
        else:
            yield crm_record(101, None, status_id=143)

    monkeypatch.setattr(main, "amocrm_get", partial)
    main.collect_leads_customers(is_full=False)

    with postgres.connect() as conn:
        assert dict(conn.execute(select(CRMCustomer.id, CRMCustomer.login)).all()) == {1: "new-login", 2: "stale"}
        assert list(conn.scalars(select(CRMLead.id))) == []


def test_full_sync_deletes_marked_entities_present_in_export(postgres, monkeypatch):
    with postgres.begin() as conn:
        conn.execute(insert(CRMContact.__table__).values(id=301, name="УдАлИтЬ контакт", payload={}))
        conn.execute(insert(CRMCompany.__table__).values(id=401, name="Existing company", payload={}))

    customers = [
        crm_record(1, "keep", contacts=[{"id": 301}, {"id": 302}],
                   companies=[{"id": 401}, {"id": 401, "name": "Компания УДАЛИТЬ"}]),
        crm_record(2, "remove", name="Покупатель: удалить"),
    ]
    leads = [crm_record(101, "keep", name="УДАЛИТЬ сделку")]
    monkeypatch.setattr(main, "amocrm_get", lambda kind, **_: iter(customers if kind is Customer else leads))

    main.collect_leads_customers(is_full=False)
    with postgres.connect() as conn:
        assert set(conn.scalars(select(CRMCustomer.id))) == {1, 2}
        assert list(conn.scalars(select(CRMLead.id))) == [101]

    main.collect_leads_customers()
    with postgres.connect() as conn:
        assert list(conn.scalars(select(CRMCustomer.id))) == [1]
        assert list(conn.scalars(select(CRMLead.id))) == []
        assert list(conn.scalars(select(CRMContact.id))) == [302]
        assert list(conn.scalars(select(CRMCompany.id))) == []
        assert list(conn.scalars(select(CRMCustomerContact.contact_id))) == [302]
        assert list(conn.scalars(select(CRMCustomerCompany.company_id))) == []


def test_customer_does_not_match_two_deals_in_same_group():
    customers = ({}, {})
    leads = ({101: (10, "same"), 102: (10, "same")}, {"same": {101, 102}})
    rows, _, _ = main.collect_batch(
        [crm_record(1, "same")],
        is_full=True,
        is_customer=True,
        own_index=customers,
        other_index=leads,
        redirects={},
    )

    assert rows[1]["abstract_customer_id"] != 10


def test_unique_login_match_resolves_merged_group():
    index = ({101: (10, "same")}, {"same": {101}})
    assert main.find_group_by_login("same", *index, {10: 20}) == 20
    assert main.find_group_by_login("missing", *index, {}) is None
