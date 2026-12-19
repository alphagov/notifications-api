import uuid
from collections.abc import Container, Sequence
from datetime import date, datetime, timedelta
from secrets import SystemRandom
from typing import cast

from flask import current_app
from notifications_utils.user import GOVERNMENT_EMAIL_DOMAIN_NAMES, email_address_ends_with
from sqlalchemy import func
from sqlalchemy.orm import joinedload, selectinload
from sqlalchemy.orm.exc import NoResultFound

from app import db, redis_store
from app.constants import (
    EMAIL_AUTH_TYPE,
    MANAGE_SETTINGS,
    NOTIFY_FEATURES_AND_IMPROVEMENTS_SERVICE_ID,
    NOTIFY_RESEARCH_SERVICE_ID,
)
from app.dao.dao_utils import autocommit
from app.dao.organisation_dao import dao_get_organisation_domains, dao_remove_user_from_organisation
from app.dao.organisation_user_permissions_dao import organisation_user_permissions_dao
from app.dao.permissions_dao import permission_dao
from app.dao.service_user_dao import dao_get_service_users_by_user_id
from app.dao.services_dao import dao_remove_user_from_service
from app.errors import InvalidRequest
from app.models import ApiKey, Organisation, Service, User, VerifyCode
from app.utils import escape_special_characters, get_archived_db_column_value


def _remove_values_for_keys_if_present(dict, keys) -> None:
    for key in keys:
        dict.pop(key, None)


def create_secret_code() -> str:
    return "".join(get_non_repeating_random_digits(5))


def get_non_repeating_random_digits(length: int) -> Sequence[str]:
    output: list[str | None] = [None] * length
    for index in range(length):
        while output[index] in {None, output[index - 1]}:
            output[index] = str(SystemRandom().randrange(10))
    return cast(Sequence[str], output)


def save_user_attribute(usr: User, update_dict: dict | None = None) -> None:
    db.session.query(User).filter_by(id=usr.id).update(update_dict or {})
    db.session.commit()


def save_model_user(
    user: User, update_dict: dict | None = None, password: str | None = None, validated_email_access: bool = False
):
    if password:
        user.password = password
        user.password_changed_at = datetime.utcnow()
    if validated_email_access:
        user.email_access_validated_at = datetime.utcnow()
    if update_dict:
        _remove_values_for_keys_if_present(update_dict, ["id", "password_changed_at"])
        db.session.query(User).filter_by(id=user.id).update(update_dict or {})
    else:
        db.session.add(user)
    db.session.commit()


def create_user_code(user: User, code: str, code_type: str) -> VerifyCode:
    verify_code = VerifyCode(code_type=code_type, expiry_datetime=datetime.utcnow() + timedelta(minutes=30), user=user)
    verify_code.code = code
    db.session.add(verify_code)
    db.session.commit()
    return verify_code


def get_user_code(user: User, code: str, code_type: str) -> VerifyCode | None:
    # Get the most recent codes to try and reduce the
    # time searching for the correct code.
    codes = VerifyCode.query.filter_by(user=user, code_type=code_type).order_by(VerifyCode.created_at.desc())
    return next((x for x in codes if x.check_code(code)), None)


def delete_codes_older_created_more_than_a_day_ago() -> int:
    deleted = (
        db.session.query(VerifyCode).filter(VerifyCode.created_at < datetime.utcnow() - timedelta(hours=24)).delete()
    )
    db.session.commit()
    return deleted


def use_user_code(id: str | uuid.UUID) -> None:
    verify_code = VerifyCode.query.get(id)
    verify_code.code_used = True
    db.session.add(verify_code)
    db.session.commit()


def delete_user_and_all_associated_db_objects(user: User) -> None:
    # if the user has created api keys, we need to delete them. this will fail if the api key is still linked
    # to notifications in the database - if you encounter foreign key violations here you'll need to make sure
    # delete_service_and_all_associated_db_objects was run for the correct services that the user might have
    # created api keys for
    for api_key in ApiKey.query.filter_by(created_by=user):
        db.session.delete(api_key)

    organisation_user_permissions_dao.remove_user_organisation_permissions_by_user(user)
    user.organisations = []
    for service in user.services:
        dao_remove_user_from_service(user=user, service=service)
    db.session.delete(user)
    db.session.commit()


def delete_user_verify_codes(user: User) -> None:
    VerifyCode.query.filter_by(user=user).delete()
    db.session.commit()


def count_user_verify_codes(user: User) -> int:
    query = VerifyCode.query.filter(
        VerifyCode.user == user, VerifyCode.expiry_datetime > datetime.utcnow(), VerifyCode.code_used.is_(False)
    )
    return query.count()


def get_user_by_id(user_id: str | uuid.UUID) -> User:
    return User.query.filter_by(id=user_id).one()


def get_user_by_email(email: str) -> User:
    return User.query.filter(func.lower(User.email_address) == func.lower(email)).one()


def get_users_by_partial_email(email: str) -> Sequence[User]:
    email = escape_special_characters(email)
    return User.query.filter(User.email_address.ilike(f"%{email}%")).all()


def increment_failed_login_count(user: User) -> None:
    user.failed_login_count += 1
    db.session.add(user)
    db.session.commit()


def reset_failed_login_count(user: User) -> None:
    if user.failed_login_count > 0:
        user.failed_login_count = 0
        db.session.add(user)
        db.session.commit()


def update_user_password(user: User, password: str) -> None:
    # reset failed login count - they've just reset their password so should be fine
    user.password = password
    user.password_changed_at = datetime.utcnow()
    db.session.add(user)
    db.session.commit()


def get_user_and_accounts(user_id: str | uuid.UUID) -> User:
    return (
        User.query.filter(User.id == user_id)
        .options(
            # eagerly load the user's services and organisations, and also the org's other services
            # (though only enough information to determine their liveness)
            selectinload(User.services),
            joinedload(User.organisations)
            .selectinload(Organisation.services)
            .load_only(Service.active, Service.restricted, raiseload=True),
        )
        .one()
    )


@autocommit
def dao_archive_user(user: User) -> None:
    if not user_can_be_archived(user):
        msg = "User cannot be removed from a service"
        raise InvalidRequest(msg, 400)

    permission_dao.remove_user_service_permissions_for_all_services(user)

    service_users = dao_get_service_users_by_user_id(user.id)
    for service_user in service_users:
        db.session.delete(service_user)

    for organisation in user.organisations:
        dao_remove_user_from_organisation(user=user, organisation=organisation)

    user.auth_type = EMAIL_AUTH_TYPE
    user.name = "Archived user"
    user.email_address = get_archived_db_column_value(f"{user.id}@{current_app.config['NOTIFY_EMAIL_DOMAIN']}")
    user.mobile_number = None
    user.password = str(uuid.uuid4())
    user.platform_admin = False

    # Changing the current_session_id signs the user out
    user.current_session_id = "00000000-0000-0000-0000-000000000000"
    user.state = "inactive"

    db.session.add(user)


def _count_gov_users_with_manage_settings(service: Service) -> int:
    organisation_domains = dao_get_organisation_domains()
    active_government_users = [
        u for u in service.users if u.state == "active" and is_gov_user(u.email_address, organisation_domains)
    ]

    return sum(MANAGE_SETTINGS in u.get_permissions(service_id=service.id) for u in active_government_users)


def _min_gov_users_with_manage_settings(service: Service) -> int:
    return 1 if service.restricted and not service.has_active_go_live_request else 2


def _can_remove_gov_user_with_manage_settings(service: Service) -> bool:
    """
    Returns False if removing a single user with a government email address and
    `manage_settings` permission would leave the service with too few such users.
    """
    return _count_gov_users_with_manage_settings(service) - 1 >= _min_gov_users_with_manage_settings(service)


def users_permissions_can_be_changed(user: User, service: Service, new_permissions: Container[str]) -> bool:
    current_permissions = user.get_permissions(service_id=service.id)

    had_permission = MANAGE_SETTINGS in current_permissions
    will_have_permission = MANAGE_SETTINGS in new_permissions

    # If we're not removing the permission, it's always safe
    if not had_permission or will_have_permission:
        return True

    # If the user is not a government user, it's always safe
    if not is_gov_user(user.email_address, dao_get_organisation_domains()):
        return True

    return _can_remove_gov_user_with_manage_settings(service)


def user_can_be_removed_from_service(
    user: User, service: Service, organisation_domains: Sequence[str] | None = None
) -> bool:
    if not organisation_domains:
        organisation_domains = dao_get_organisation_domains()
    active_users = [u for u in service.users if u.state == "active"]

    # Must always leave at least one active user
    if len(active_users) == 1:
        return False

    # Removing users without the `manage_settings` permission is always safe
    if MANAGE_SETTINGS not in user.get_permissions(service_id=service.id):
        return True

    # Removing users who are not government users is always safe
    if not is_gov_user(user.email_address, organisation_domains):
        return True

    return _can_remove_gov_user_with_manage_settings(service)


def user_can_be_archived(user: User) -> bool:
    organisation_domains = dao_get_organisation_domains()
    return all(
        user_can_be_removed_from_service(user, service, organisation_domains)
        for service in user.services
        if service.active
    )


def get_users_for_research(start_date: date, end_date: date) -> list[User]:
    """
    Returns active users who have consented to take part in user research and who
    were created on or after the start but before the end date.
    """
    return User.query.filter(
        User.state == "active",
        User.take_part_in_research == True,  # noqa
        User.created_at >= start_date,
        User.created_at < end_date,
    ).all()


def get_users_list(
    logged_in_start: datetime | None = None,
    logged_in_end: datetime | None = None,
    created_start: datetime | None = None,
    created_end: datetime | None = None,
    take_part_in_research: bool | None = None,
    state: str | None = "active",
) -> list[User]:
    filters = []

    if state is not None:
        filters.append(User.state == state)

    if logged_in_start:
        filters.append(User.logged_in_at >= logged_in_start)
    if logged_in_end:
        filters.append(User.logged_in_at <= logged_in_end)

    if created_start:
        filters.append(User.created_at >= created_start)
    if created_end:
        filters.append(User.created_at <= created_end)

    if take_part_in_research is not None:
        filters.append(User.take_part_in_research == take_part_in_research)

    return User.query.filter(*filters).all()


def unsubscribe_user_from_notify_services(service_id: str | uuid.UUID, email_address: str) -> bool | None:
    try:
        attribute_to_update = {
            NOTIFY_RESEARCH_SERVICE_ID: "take_part_in_research",
            NOTIFY_FEATURES_AND_IMPROVEMENTS_SERVICE_ID: "receives_new_features_email",
        }[str(service_id)]
    except KeyError:
        return None

    try:
        user = get_user_by_email(email_address)
    except NoResultFound:
        return None

    setattr(user, attribute_to_update, False)
    db.session.add(user)
    db.session.commit()

    redis_store.delete(f"user-{user.id}")

    return True


def is_gov_user(email_address: str, organisation_domains: Sequence[str]) -> bool:
    return email_address_ends_with(email_address, GOVERNMENT_EMAIL_DOMAIN_NAMES) or email_address_ends_with(
        email_address, organisation_domains
    )
