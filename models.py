from enum import Enum

from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import Column, func, MetaData
from sqlalchemy.dialects.postgresql import JSONB

naming_convention = {
    "ix": 'ix_%(column_0_label)s',
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(column_0_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s"
}
db = SQLAlchemy(metadata=MetaData(naming_convention=naming_convention))


class AbcCustomerEntities(Enum):
    AmoCustomer = 'amo_customers'
    AmoLead = 'amo_leads'
    AmoCompany = 'amo_companies'
    AmoContact = 'amo_contacts'
    SendMethods = 'send_methods'


class CRMCustomer(db.Model):
    __tablename__  = "crm_customer"

    id = Column(db.BigInteger, primary_key=True)
    abstract_customer_id = Column(
        db.BigInteger,
        db.ForeignKey("abstract_customer.id"),
        nullable=False,
        index=True
    )
    login = Column(db.Text, nullable=False, index=True)
    name = Column(db.Text, index=True)
    payload = Column(JSONB, nullable=False)

class CRMLead(db.Model):
    __tablename__ = "crm_lead"

    id = Column(db.BigInteger, primary_key=True)
    abstract_customer_id = Column(
        db.BigInteger,
        db.ForeignKey("abstract_customer.id"),
        nullable=False,
        index=True
    )
    login = Column(db.Text, index=True)
    name = Column(db.Text, index=True)
    payload = Column(JSONB, nullable=False)


class CRMCompany(db.Model):
    __tablename__ = "crm_company"

    id = Column(db.BigInteger, primary_key=True)
    name = Column(db.Text)
    payload = Column(JSONB, nullable=False)


class CRMContact(db.Model):
    __tablename__ = "crm_contact"

    id = Column(db.BigInteger, primary_key=True)
    name = Column(db.Text)
    payload = Column(JSONB, nullable=False)


class CRMCustomerCompany(db.Model):
    __tablename__ = "crm_customer_company"
    
    customer_id = Column(
        db.BigInteger,
        db.ForeignKey(
            "crm_customer.id",
            ondelete="CASCADE"
        ),
        primary_key=True
    )
    company_id = Column(
        db.BigInteger,
        db.ForeignKey(
            "crm_company.id",
            ondelete="CASCADE"
        ),
        primary_key=True
    )


class CRMCustomerContact(db.Model):
    __tablename__ = "crm_customer_contact"
    
    customer_id = Column(
        db.BigInteger,
        db.ForeignKey(
            "crm_customer.id",
            ondelete="CASCADE"
        ),
        primary_key=True
    )
    contact_id = Column(
        db.BigInteger,
        db.ForeignKey(
            "crm_contact.id",
            ondelete="CASCADE"
        ),
        primary_key=True
    )

class CRMLeadContact(db.Model):
    __tablename__ = "crm_lead_contact"
    
    lead_id = Column(
        db.BigInteger,
        db.ForeignKey(
            "crm_lead.id",
            ondelete="CASCADE"
        ),
        primary_key= True
    )
    contact_id = Column(
        db.BigInteger,
        db.ForeignKey(
            "crm_contact.id",
            ondelete="CASCADE"
        ),
        primary_key=True
    )


class AbstractCustomer(db.Model):
    """
    "default" "general" : {
        "id": int
    }

    "amo_customers": [
        {
            "general": {
                "login": str,
                "billing_type": str,
                "is_robot": bool,
                "is_nds": bool,
                "system": str,
                "host": str,
                "name": str
            },
            "api_value": {}
        }
    ]

    "amo_leads": [
        {
            "general": {
                "login": Optional[str],
                "name": str
            }
            "api_value": {}
        }
    ]

    "amo_companies": [
        {
            "general": {
                "id": int,
                "inn": Optional[str],
                "name": str
            }
            "api_value": {}
        }
    ]

    "amo_contacts": [
        {
            "general": {
                "id": int,
                "phone": Optional[str],
                "name": str
            }
            "api_value": {}
        }
    ]

    "send_methods": [
        {
            "type": str (mail,sms,wtsp),
            "value": str,
            "desc": str,
        }
    ]
    """
    __tablename__ = "abstract_customer"
    id = Column(db.BigInteger(), nullable=False, primary_key=True)
    amo_customers = Column(JSONB)
    amo_leads = Column(JSONB)
    amo_companies = Column(JSONB)
    amo_contacts = Column(JSONB)
    send_methods = Column(JSONB)
    created_at = Column(db.DateTime, server_default=func.now())
    updated_at = Column(db.DateTime, onupdate=func.now())
