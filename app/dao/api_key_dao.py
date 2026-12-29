import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta

from sqlalchemy import func, or_
from sqlalchemy.dialects.postgresql import insert

from app import db
from app.dao.dao_utils import autocommit, version_class
from app.models import ApiKey, ApiKeyUsage


@autocommit
@version_class(ApiKey)
def save_model_api_key(api_key: ApiKey) -> None:
    api_key.secret = str(uuid.uuid4())
    db.session.add(api_key)


@autocommit
@version_class(ApiKey)
def expire_api_key(
    service_id: str | uuid.UUID, api_key_id: str | uuid.UUID, created_by_id: str | uuid.UUID | None = None
) -> None:
    api_key = ApiKey.query.filter_by(id=api_key_id, service_id=service_id).one()
    api_key.expiry_date = datetime.utcnow()
    if created_by_id is not None:
        api_key.created_by_id = created_by_id
    db.session.add(api_key)


def get_model_api_keys(service_id: str | uuid.UUID) -> Sequence[ApiKey]:
    seven_days_ago = datetime.utcnow() - timedelta(days=7)
    return ApiKey.query.filter(
        or_(ApiKey.expiry_date == None, func.date(ApiKey.expiry_date) > seven_days_ago),  # noqa
        ApiKey.service_id == service_id,
    ).all()


def get_unsigned_secrets(service_id: str | uuid.UUID) -> Sequence[str]:
    """
    This method can only be exposed to the Authentication of the api calls.
    """
    api_keys = ApiKey.query.filter_by(service_id=service_id, expiry_date=None).all()
    keys = [x.secret for x in api_keys]
    return keys


def get_unsigned_secret(key_id: str | uuid.UUID) -> str:
    """
    This method can only be exposed to the Authentication of the api calls.
    """
    api_key = ApiKey.query.filter_by(id=key_id, expiry_date=None).one()
    return api_key.secret


@autocommit
def create_api_key_hourly_usage_record_dao(
    service_id: str | uuid.UUID, api_key_id: str | uuid.UUID, endpoint: str, usage_hour: datetime
) -> None:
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
