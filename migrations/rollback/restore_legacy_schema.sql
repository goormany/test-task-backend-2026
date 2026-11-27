-- Roll back both CRM migrations before the first sync on the new schema.
BEGIN;

LOCK TABLE public.abstract_customer IN ACCESS SHARE MODE;

DROP TABLE IF EXISTS
    public.crm_customer_contact,
    public.crm_customer_company,
    public.crm_lead_contact,
    public.crm_customer,
    public.crm_lead,
    public.crm_contact,
    public.crm_company
RESTRICT;

COMMIT;
