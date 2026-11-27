import logging
from itertools import islice

from sqlalchemy import BigInteger, and_, bindparam, column, delete, func, or_, select, text, update, values
from sqlalchemy.dialects.postgresql import ARRAY, insert

from abstract_customer import get_customer_json, get_lead_json
from amocrm import COMPANIES, CONTACTS, Customer, Lead, amocrm_get
from models import (
    AbstractCustomer,
    CRMCompany,
    CRMContact,
    CRMCustomer,
    CRMCustomerCompany,
    CRMCustomerContact,
    CRMLead,
    CRMLeadContact,
    db,
)

logger = logging.getLogger(__name__)
BATCH_SIZE = 500
SYNC_LOCK_ID = 684167250101


def load_match_keys(model, connection=None):
    executor = db.session if connection is None else connection
    rows = executor.execute(select(model.id, model.login, model.abstract_customer_id))
    by_id = {}
    ids_by_login = {}

    for crm_id, login, group_id in rows:
        by_id[crm_id] = (group_id, login)
        if login:
            ids_by_login.setdefault(login, set()).add(crm_id)

    return by_id, ids_by_login


def resolve_group(group_id, redirects):
    while group_id in redirects:
        target = redirects[group_id]
        if target in redirects:
            redirects[group_id] = redirects[target]
        group_id = target
    return group_id


def find_group_by_id(crm_id, by_id, redirects):
    match = by_id.get(crm_id)
    if match is None:
        return None

    group_id, _ = match
    return resolve_group(group_id, redirects)


def find_group_by_login(login, by_id, ids_by_login, redirects):
    if not login:
        return None

    matching_ids = ids_by_login.get(login, ())
    if len(matching_ids) != 1:
        return None

    crm_id = next(iter(matching_ids))
    return find_group_by_id(crm_id, by_id, redirects)


def remember_match(index, crm_id, group_id, login):
    by_id, ids_by_login = index
    previous = by_id.get(crm_id)
    if previous is not None:
        _, old_login = previous
        if old_login and old_login != login:
            old_ids = ids_by_login[old_login]
            old_ids.remove(crm_id)
            if not old_ids:
                del ids_by_login[old_login]

    by_id[crm_id] = (group_id, login)
    if login:
        ids_by_login.setdefault(login, set()).add(crm_id)


def batches(items):
    iterator = iter(items)
    while batch := list(islice(iterator, BATCH_SIZE)):
        yield batch


def make_payload(legacy_payload):
    general = {
        key: value for key, value in legacy_payload["general"].items()
        if key not in {"id", "login", "name"}
    }
    api_value = {
        key: value for key, value in legacy_payload["api_value"].items()
        if key not in {"id", "login", "name"}
    }
    custom_fields = api_value.get("custom_fields_values")
    if isinstance(custom_fields, dict) and isinstance(custom_fields.get("Логин"), dict):
        api_value["custom_fields_values"] = {
            **custom_fields,
            "Логин": {
                key: value for key, value in custom_fields["Логин"].items()
                if key != "value"
            },
        }
    return {"general": general, "api_value": api_value}


def collect_batch(records, *, is_full, is_customer, own_index, other_index, redirects):
    rows = {}
    contacts = {}
    companies = {}
    for record in records:
        if not is_full and record.status_id == (111349 if is_customer else 143):
            continue

        login = record.get_field("Логин") or None
        if is_customer and login is None:
            continue

        group_id = find_group_by_id(record.id, own_index[0], redirects)
        if group_id is None or not is_customer:
            other_group = find_group_by_login(login, *other_index, redirects)
            if group_id is None:
                group_id = other_group
            elif other_group is not None and other_group != group_id:
                # The existing deal's group wins.
                redirects[other_group] = group_id

        if group_id is None:
            # Reserve a distinct group locally; insert all new groups for the batch in one query.
            group_id = object()
        remember_match(own_index, record.id, group_id, login)

        legacy_payload = get_customer_json(record) if is_customer else get_lead_json(record)
        payload = make_payload(legacy_payload)
        embedded = payload["api_value"].get("_embedded") or {}
        contacts[record.id] = embedded.get(CONTACTS, getattr(record, CONTACTS, ())) or ()
        if is_customer:
            companies[record.id] = embedded.get(COMPANIES, getattr(record, COMPANIES, ())) or ()

        rows[record.id] = {
            "id": record.id,
            "abstract_customer_id": group_id,
            "login": login,
            "name": record.name,
            "payload": payload,
        }
    return rows, contacts, companies


def insert_groups(connection, rows, redirects):
    groups = {resolve_group(row["abstract_customer_id"], redirects) for row in rows}
    new_groups = [group_id for group_id in groups if not isinstance(group_id, int)]
    if new_groups:
        ids = connection.execute(
            text(
                "INSERT INTO abstract_customer (created_at) "
                "SELECT now() FROM generate_series(1, :size) RETURNING id"
            ),
            {"size": len(new_groups)},
        ).scalars()
        redirects.update(zip(new_groups, ids))

    for row in rows:
        row["abstract_customer_id"] = resolve_group(row["abstract_customer_id"], redirects)


def upsert_entities(connection, model, rows, redirects):
    insert_groups(connection, rows, redirects)
    table = model.__table__
    statement = insert(table).values(rows)
    connection.execute(statement.on_conflict_do_update(
        index_elements=[table.c.id],
        set_={
            field: statement.excluded[field]
            for field in ("abstract_customer_id", "login", "name", "payload")
        },
    ))


def replace_links(connection, entity, link, owner_key, entity_key, refs_by_owner):
    if not refs_by_owner:
        return

    entities = {}
    links = set()
    for owner_id, refs in refs_by_owner.items():
        for ref in refs:
            crm_id = int(ref["id"])
            links.add((owner_id, crm_id))
            if crm_id in entities and ref.get("name") is None:
                continue
            entities[crm_id] = {
                "id": crm_id,
                "name": ref.get("name"),
                "payload": {key: value for key, value in ref.items() if key not in {"id", "name"}},
            }

    # Embedded references can contain only IDs. Keep details already migrated for those IDs.
    for batch in batches(entities.values()):
        entity_table = entity.__table__
        statement = insert(entity_table).values(batch)
        connection.execute(statement.on_conflict_do_update(
            index_elements=[entity_table.c.id],
            set_={"name": statement.excluded.name},
            where=statement.excluded.name.is_not(None)
            & entity_table.c.name.is_distinct_from(statement.excluded.name),
        ))

    table = link.__table__
    connection.execute(delete(table).where(table.c[owner_key].in_(list(refs_by_owner))))
    for batch in batches(links):
        connection.execute(insert(table).values([
            {owner_key: owner_id, entity_key: crm_id} for owner_id, crm_id in batch
        ]))


def merge_groups(connection, redirects):
    moves = [
        (group_id, resolve_group(redirects[group_id], redirects))
        for group_id in list(redirects)
        if isinstance(group_id, int)
    ]
    for batch in batches(moves):
        targets = values(
            column("source_id", BigInteger), column("target_id", BigInteger), name="group_moves",
        ).data(batch)
        for model in (CRMCustomer, CRMLead):
            table = model.__table__
            connection.execute(update(table).where(
                table.c.abstract_customer_id == targets.c.source_id,
            ).values(abstract_customer_id=targets.c.target_id))

        groups = AbstractCustomer.__table__
        connection.execute(delete(groups).where(groups.c.id.in_([source for source, _ in batch])))


def is_marked_for_deletion(name):
    # Match the Cyrillic marker even when PostgreSQL runs with the C locale.
    return func.translate(name, "УДАЛИТЬ", "удалить").contains("удалить")


def delete_missing(connection, model, seen_ids):
    table = model.__table__
    exported = (
        func.unnest(bindparam("seen_ids", type_=ARRAY(BigInteger)))
        .table_valued("id")
        .render_derived(name="exported")
    )
    was_exported = select(1).select_from(exported).where(exported.c.id == table.c.id).exists()
    connection.execute(
        delete(table).where(or_(~was_exported, is_marked_for_deletion(table.c.name))),
        {"seen_ids": list(seen_ids)},
    )


def clean_full_sync(connection, seen_customers, seen_leads):
    delete_missing(connection, CRMCustomer, seen_customers)
    delete_missing(connection, CRMLead, seen_leads)

    contacts = CRMContact.__table__
    companies = CRMCompany.__table__
    groups = AbstractCustomer.__table__
    has_customer = select(CRMCustomerContact.contact_id).where(
        CRMCustomerContact.contact_id == contacts.c.id,
    ).exists()
    has_lead = select(CRMLeadContact.contact_id).where(
        CRMLeadContact.contact_id == contacts.c.id,
    ).exists()
    connection.execute(delete(contacts).where(or_(
        is_marked_for_deletion(contacts.c.name),
        and_(~has_customer, ~has_lead),
    )))
    connection.execute(delete(companies).where(or_(
        is_marked_for_deletion(companies.c.name),
        ~select(CRMCustomerCompany.company_id).where(CRMCustomerCompany.company_id == companies.c.id).exists(),
    )))
    connection.execute(delete(groups).where(
        ~select(CRMCustomer.id).where(CRMCustomer.abstract_customer_id == groups.c.id).exists(),
        ~select(CRMLead.id).where(CRMLead.abstract_customer_id == groups.c.id).exists(),
    ))


def collect_leads_customers(is_full=True):
    """Sync CRM groups, entities and relationships in a single transaction."""
    with db.engine.begin() as connection:
        connection.execute(select(func.pg_advisory_xact_lock(SYNC_LOCK_ID)))
        customer_index = load_match_keys(CRMCustomer, connection)
        lead_index = load_match_keys(CRMLead, connection)
        redirects = {}
        seen_customers = set()
        seen_leads = set()

        for batch in batches(amocrm_get(Customer, _with=f"{COMPANIES},{CONTACTS}")):
            rows, contacts, companies = collect_batch(
                batch, is_full=is_full, is_customer=True, own_index=customer_index,
                other_index=lead_index, redirects=redirects,
            )
            if rows:
                upsert_entities(connection, CRMCustomer, list(rows.values()), redirects)
                replace_links(connection, CRMContact, CRMCustomerContact, "customer_id", "contact_id", contacts)
                replace_links(connection, CRMCompany, CRMCustomerCompany, "customer_id", "company_id", companies)
                seen_customers.update(rows)

        for batch in batches(amocrm_get(Lead, _with=CONTACTS)):
            rows, contacts, _ = collect_batch(
                batch, is_full=is_full, is_customer=False, own_index=lead_index,
                other_index=customer_index, redirects=redirects,
            )
            if rows:
                upsert_entities(connection, CRMLead, list(rows.values()), redirects)
                replace_links(connection, CRMContact, CRMLeadContact, "lead_id", "contact_id", contacts)
                seen_leads.update(rows)

        merge_groups(connection, redirects)
        if is_full:
            clean_full_sync(connection, seen_customers, seen_leads)

    logger.info("CRM sync completed: %s customers, %s leads", len(seen_customers), len(seen_leads))
