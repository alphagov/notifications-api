import uuid
from datetime import datetime, timedelta

from sqlalchemy import func, or_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, scoped_session

from app import db
from app.dao.dao_utils import autocommit, version_class
from app.models import ApiKey, ApiKeyUsage
from app.utils import retryable_query


@autocommit
@version_class(ApiKey)
def save_model_api_key(api_key):
    api_key.secret = uuid.uuid4()
    db.session.add(api_key)


@autocommit
@version_class(ApiKey)
def expire_api_key(service_id, api_key_id, created_by_id=None):
    api_key = ApiKey.query.filter_by(id=api_key_id, service_id=service_id).one()
    api_key.expiry_date = datetime.utcnow()
    if created_by_id is not None:
        api_key.created_by_id = created_by_id
    db.session.add(api_key)


def get_model_api_keys(service_id):
    seven_days_ago = datetime.utcnow() - timedelta(days=7)
    return ApiKey.query.filter(
        or_(ApiKey.expiry_date == None, func.date(ApiKey.expiry_date) > seven_days_ago),  # noqa
        ApiKey.service_id == service_id,
    ).all()


def get_unsigned_secrets(service_id):
    """
    This method can only be exposed to the Authentication of the api calls.
    """
    api_keys = ApiKey.query.filter_by(service_id=service_id, expiry_date=None).all()
    keys = [x.secret for x in api_keys]
    return keys


def get_unsigned_secret(key_id):
    """
    This method can only be exposed to the Authentication of the api calls.
    """
    api_key = ApiKey.query.filter_by(id=key_id, expiry_date=None).one()
    return api_key.secret


@autocommit
def create_api_key_hourly_usage_record_dao(service_id, api_key_id, endpoint, usage_hour):
    statement = (
        insert(ApiKeyUsage)
        .values(
            service_id=service_id,
            api_key_id=api_key_id,
            endpoint=endpoint,
            usage_hour=usage_hour,
        )
        .on_conflict_do_nothing(index_elements=["service_id", "api_key_id", "endpoint", "usage_hour"])
    )
    db.session.execute(statement)


@retryable_query()
def get_last_used_for_api_keys(api_key_id, service_id, session: Session | scoped_session = db.session):
    return (
        session.query(ApiKeyUsage)
        .filter(ApiKeyUsage.api_key_id == api_key_id, ApiKeyUsage.service_id == service_id)
        .order_by(ApiKeyUsage.usage_hour.desc())
    ).first()
