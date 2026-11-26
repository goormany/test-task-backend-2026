-- Run after 01_backfill_amo_entities.sql.
BEGIN;

CREATE FUNCTION pg_temp.remove_crm_payload_duplicates(payload jsonb, has_login boolean)
RETURNS jsonb
LANGUAGE plpgsql
IMMUTABLE
AS $$
BEGIN
    IF jsonb_typeof(payload -> 'general') = 'object' THEN
        payload := payload #- '{general,id}' #- '{general,name}';
        IF has_login THEN
            payload := payload #- '{general,login}';
        END IF;
    END IF;

    IF jsonb_typeof(payload -> 'api_value') = 'object' THEN
        payload := payload #- '{api_value,id}' #- '{api_value,name}';
        IF has_login THEN
            payload := payload #- '{api_value,login}';
            IF jsonb_typeof(payload #> '{api_value,custom_fields_values,Логин}') = 'object' THEN
                payload := payload #- '{api_value,custom_fields_values,Логин,value}';
            END IF;
        END IF;
    END IF;

    RETURN payload;
END
$$;

UPDATE public.crm_customer
SET payload = pg_temp.remove_crm_payload_duplicates(payload, true)
WHERE payload IS DISTINCT FROM pg_temp.remove_crm_payload_duplicates(payload, true);

UPDATE public.crm_lead
SET payload = pg_temp.remove_crm_payload_duplicates(payload, true)
WHERE payload IS DISTINCT FROM pg_temp.remove_crm_payload_duplicates(payload, true);

UPDATE public.crm_contact
SET payload = pg_temp.remove_crm_payload_duplicates(payload, false)
WHERE payload IS DISTINCT FROM pg_temp.remove_crm_payload_duplicates(payload, false);

UPDATE public.crm_company
SET payload = pg_temp.remove_crm_payload_duplicates(payload, false)
WHERE payload IS DISTINCT FROM pg_temp.remove_crm_payload_duplicates(payload, false);

DROP FUNCTION pg_temp.remove_crm_payload_duplicates(jsonb, boolean);

COMMIT;
