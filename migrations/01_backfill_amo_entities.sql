-- Backfill the CRM tables defined in models.py from the legacy JSONB arrays.
BEGIN;
SET LOCAL search_path TO public;

LOCK TABLE public.abstract_customer IN SHARE MODE;

CREATE FUNCTION pg_temp.array_or_empty(value jsonb)
RETURNS jsonb
LANGUAGE sql
IMMUTABLE
AS $$
    SELECT CASE WHEN jsonb_typeof(value) = 'array' THEN value ELSE '[]'::jsonb END
$$;

CREATE TEMP TABLE crm_backfill_source ON COMMIT DROP AS
SELECT source.kind, a.id AS group_id, entry.item, entry.position,
       entry.item #>> '{general,id}' AS source_id,
       NULLIF(entry.item #>> '{general,login}', '') AS login,
       entry.item #>> '{general,name}' AS name
FROM public.abstract_customer AS a
CROSS JOIN LATERAL (
    VALUES ('customer', a.amo_customers), ('lead', a.amo_leads),
           ('contact', a.amo_contacts), ('company', a.amo_companies)
) AS source(kind, items)
CROSS JOIN LATERAL jsonb_array_elements(pg_temp.array_or_empty(source.items))
    WITH ORDINALITY AS entry(item, position);

DO $$
DECLARE
    invalid_id record;
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM crm_backfill_source WHERE kind <> 'customer' OR login IS NOT NULL
    ) THEN
        RAISE EXCEPTION 'No transferable CRM records in %.public.abstract_customer', current_database()
            USING HINT = 'Check the four legacy JSONB arrays and customer logins.';
    END IF;

    SELECT kind, group_id, position, source_id INTO invalid_id
    FROM crm_backfill_source
    WHERE (kind <> 'customer' OR login IS NOT NULL)
      AND (source_id IS NULL OR source_id !~ '^[0-9]+$'
           OR length(ltrim(source_id, '0')) > 19
           OR (length(ltrim(source_id, '0')) = 19
               AND ltrim(source_id, '0') COLLATE "C" > '9223372036854775807'))
    LIMIT 1;

    IF FOUND THEN
        RAISE EXCEPTION 'Invalid CRM ID (%) for % at group %, array position %',
            invalid_id.source_id, invalid_id.kind, invalid_id.group_id, invalid_id.position;
    END IF;
END
$$;

CREATE TEMP TABLE crm_backfill_entities ON COMMIT DROP AS
SELECT kind, group_id, item, position, source_id::bigint AS id, login, name
FROM crm_backfill_source
WHERE kind <> 'customer' OR login IS NOT NULL;

DO $$
DECLARE
    duplicate_id record;
BEGIN
    SELECT kind, id, array_agg(group_id ORDER BY group_id) AS groups INTO duplicate_id
    FROM crm_backfill_entities
    WHERE kind IN ('customer', 'lead')
    GROUP BY kind, id
    HAVING count(*) > 1
    LIMIT 1;

    IF FOUND THEN
        RAISE EXCEPTION 'Duplicate CRM % ID % in groups %',
            duplicate_id.kind, duplicate_id.id, duplicate_id.groups;
    END IF;
END
$$;

CREATE TABLE IF NOT EXISTS crm_customer (
    id bigserial CONSTRAINT pk_crm_customer PRIMARY KEY,
    abstract_customer_id bigint NOT NULL
        CONSTRAINT fk_crm_customer_abstract_customer_id_abstract_customer REFERENCES public.abstract_customer(id),
    login text NOT NULL,
    name text,
    payload jsonb NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_crm_customer_abstract_customer_id ON crm_customer(abstract_customer_id);
CREATE INDEX IF NOT EXISTS ix_crm_customer_login ON crm_customer(login);
CREATE INDEX IF NOT EXISTS ix_crm_customer_name ON crm_customer(name);

CREATE TABLE IF NOT EXISTS crm_lead (
    id bigserial CONSTRAINT pk_crm_lead PRIMARY KEY,
    abstract_customer_id bigint NOT NULL
        CONSTRAINT fk_crm_lead_abstract_customer_id_abstract_customer REFERENCES public.abstract_customer(id),
    login text,
    name text,
    payload jsonb NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_crm_lead_abstract_customer_id ON crm_lead(abstract_customer_id);
CREATE INDEX IF NOT EXISTS ix_crm_lead_login ON crm_lead(login);
CREATE INDEX IF NOT EXISTS ix_crm_lead_name ON crm_lead(name);

CREATE TABLE IF NOT EXISTS crm_contact (
    id bigserial CONSTRAINT pk_crm_contact PRIMARY KEY,
    name text,
    payload jsonb NOT NULL
);

CREATE TABLE IF NOT EXISTS crm_company (
    id bigserial CONSTRAINT pk_crm_company PRIMARY KEY,
    name text,
    payload jsonb NOT NULL
);

CREATE TABLE IF NOT EXISTS crm_customer_contact (
    customer_id bigint CONSTRAINT fk_crm_customer_contact_customer_id_crm_customer
        REFERENCES crm_customer(id) ON DELETE CASCADE,
    contact_id bigint CONSTRAINT fk_crm_customer_contact_contact_id_crm_contact
        REFERENCES crm_contact(id) ON DELETE CASCADE,
    CONSTRAINT pk_crm_customer_contact PRIMARY KEY (customer_id, contact_id)
);

CREATE TABLE IF NOT EXISTS crm_customer_company (
    customer_id bigint CONSTRAINT fk_crm_customer_company_customer_id_crm_customer
        REFERENCES crm_customer(id) ON DELETE CASCADE,
    company_id bigint CONSTRAINT fk_crm_customer_company_company_id_crm_company
        REFERENCES crm_company(id) ON DELETE CASCADE,
    CONSTRAINT pk_crm_customer_company PRIMARY KEY (customer_id, company_id)
);

CREATE TABLE IF NOT EXISTS crm_lead_contact (
    lead_id bigint CONSTRAINT fk_crm_lead_contact_lead_id_crm_lead
        REFERENCES crm_lead(id) ON DELETE CASCADE,
    contact_id bigint CONSTRAINT fk_crm_lead_contact_contact_id_crm_contact
        REFERENCES crm_contact(id) ON DELETE CASCADE,
    CONSTRAINT pk_crm_lead_contact PRIMARY KEY (lead_id, contact_id)
);

LOCK TABLE crm_company, crm_contact, crm_customer, crm_lead,
    crm_customer_company, crm_customer_contact, crm_lead_contact IN SHARE ROW EXCLUSIVE MODE;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM crm_company UNION ALL SELECT 1 FROM crm_contact
        UNION ALL SELECT 1 FROM crm_customer UNION ALL SELECT 1 FROM crm_lead
        UNION ALL SELECT 1 FROM crm_customer_company UNION ALL SELECT 1 FROM crm_customer_contact
        UNION ALL SELECT 1 FROM crm_lead_contact
    ) THEN
        RAISE EXCEPTION 'Backfill requires empty public.crm_* target tables';
    END IF;
END
$$;

INSERT INTO crm_customer(id, abstract_customer_id, login, name, payload)
SELECT id, group_id, login, name, item FROM crm_backfill_entities WHERE kind = 'customer';

INSERT INTO crm_lead(id, abstract_customer_id, login, name, payload)
SELECT id, group_id, login, name, item FROM crm_backfill_entities WHERE kind = 'lead';

-- Nested entities have global CRM IDs. Keep the first legacy copy by group and array position.
INSERT INTO crm_contact(id, name, payload)
SELECT DISTINCT ON (id) id, name, item
FROM crm_backfill_entities WHERE kind = 'contact'
ORDER BY id, group_id, position;

INSERT INTO crm_company(id, name, payload)
SELECT DISTINCT ON (id) id, name, item
FROM crm_backfill_entities WHERE kind = 'company'
ORDER BY id, group_id, position;

CREATE TEMP TABLE crm_backfill_links ON COMMIT DROP AS
SELECT DISTINCT owner.kind, owner.id AS owner_id, relation.kind AS related_kind,
       (entry.ref ->> 'id')::bigint AS related_id
FROM crm_backfill_entities AS owner
CROSS JOIN (VALUES ('contacts', 'contact'), ('companies', 'company')) AS relation(json_key, kind)
CROSS JOIN LATERAL jsonb_array_elements(
    pg_temp.array_or_empty(owner.item -> 'api_value' -> '_embedded' -> relation.json_key)
) AS entry(ref)
WHERE (owner.kind = 'customer' OR (owner.kind = 'lead' AND relation.kind = 'contact'))
  AND entry.ref ->> 'id' ~ '^[0-9]+$';

INSERT INTO crm_customer_contact(customer_id, contact_id)
SELECT link.owner_id, contact.id
FROM crm_backfill_links AS link JOIN crm_contact AS contact ON contact.id = link.related_id
WHERE link.kind = 'customer' AND link.related_kind = 'contact';

INSERT INTO crm_customer_company(customer_id, company_id)
SELECT link.owner_id, company.id
FROM crm_backfill_links AS link JOIN crm_company AS company ON company.id = link.related_id
WHERE link.kind = 'customer' AND link.related_kind = 'company';

INSERT INTO crm_lead_contact(lead_id, contact_id)
SELECT link.owner_id, contact.id
FROM crm_backfill_links AS link JOIN crm_contact AS contact ON contact.id = link.related_id
WHERE link.kind = 'lead' AND link.related_kind = 'contact';

DROP FUNCTION pg_temp.array_or_empty(jsonb);

SELECT
    (SELECT count(*) FROM crm_customer) AS customers,
    (SELECT count(*) FROM crm_lead) AS leads,
    (SELECT count(*) FROM crm_contact) AS contacts,
    (SELECT count(*) FROM crm_company) AS companies,
    (SELECT count(*) FROM crm_customer_contact) AS customer_contacts,
    (SELECT count(*) FROM crm_customer_company) AS customer_companies,
    (SELECT count(*) FROM crm_lead_contact) AS lead_contacts,
    (SELECT count(*) FROM crm_backfill_source WHERE kind = 'customer' AND login IS NULL)
        AS customers_without_login,
    (SELECT count(*) FROM crm_backfill_links)
        - (SELECT count(*) FROM crm_customer_contact)
        - (SELECT count(*) FROM crm_customer_company)
        - (SELECT count(*) FROM crm_lead_contact) AS links_with_missing_target;

COMMIT;
