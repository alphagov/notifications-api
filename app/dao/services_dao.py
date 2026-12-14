from collections import defaultdict
from datetime import date, datetime, timedelta
from uuid import UUID

from dateutil.relativedelta import relativedelta
from flask import current_app
from sqlalchemy import Float, cast
from sqlalchemy.orm import Session, joinedload, scoped_session
from sqlalchemy.sql.expression import and_, asc, case, func

from app import db
from app.constants import (
    CROWN_ORGANISATION_TYPES,
    EMAIL_TYPE,
    INTERNATIONAL_LETTERS,
    INTERNATIONAL_SMS_TYPE,
    KEY_TYPE_TEST,
    LETTER_TYPE,
    MANAGE_SETTINGS,
    NHS_ORGANISATION_TYPES,
    NON_CROWN_ORGANISATION_TYPES,
    NOTIFICATION_PERMANENT_FAILURE,
    ORG_TYPE_NHS_NOTIFY,
    REMINDER_OBJECT_USER,
    SMS_TYPE,
)
from app.dao.dao_utils import VersionOptions, autocommit, version_class
from app.dao.date_util import get_current_financial_year
from app.dao.email_branding_dao import dao_get_email_branding_by_name
from app.dao.letter_branding_dao import dao_get_letter_branding_by_name
from app.dao.organisation_dao import dao_get_organisation_by_email_address
from app.dao.reminders_dao import get_quarter_start
from app.dao.service_sms_sender_dao import insert_service_sms_sender
from app.dao.service_user_dao import dao_get_service_user
from app.dao.template_folder_dao import dao_get_valid_template_folders_by_id
from app.models import (
    AnnualBilling,
    ApiKey,
    ApiKeyUsage,
    FactBilling,
    FactNotificationStatus,
    InboundNumber,
    InboundSms,
    InboundSmsHistory,
    InvitedUser,
    Job,
    Notification,
    NotificationHistory,
    Organisation,
    Permission,
    Reminder,
    Service,
    ServiceCallbackApi,
    ServiceContactList,
    ServiceDataRetention,
    ServiceEmailReplyTo,
    ServiceJoinRequest,
    ServiceLetterContact,
    ServicePermission,
    ServiceSmsSender,
    Template,
    TemplateFolder,
    TemplateHistory,
    TemplateRedacted,
    UnsubscribeRequest,
    UnsubscribeRequestHistory,
    UnsubscribeRequestReport,
    User,
    VerifyCode,
)
from app.utils import (
    email_address_is_nhs,
    escape_special_characters,
    get_archived_db_column_value,
    get_london_midnight_in_utc,
    retryable_query,
)

DEFAULT_SERVICE_PERMISSIONS = [
    SMS_TYPE,
    EMAIL_TYPE,
    LETTER_TYPE,
    INTERNATIONAL_SMS_TYPE,
    INTERNATIONAL_LETTERS,
]


def dao_fetch_all_services(only_active=False):
    query = Service.query.order_by(asc(Service.created_at)).options(joinedload(Service.users))

    if only_active:
        query = query.filter(Service.active)

    return query.all()


def get_services_by_partial_name(service_name):
    service_name = escape_special_characters(service_name)
    return Service.query.filter(Service.name.ilike(f"%{service_name}%")).all()


def dao_count_live_services():
    return Service.query.filter_by(
        active=True,
        restricted=False,
        count_as_live=True,
    ).count()


@retryable_query()
def dao_fetch_live_services_data(session: Session | scoped_session = db.session):
    year_start_date, year_end_date = get_current_financial_year()

    most_recent_annual_billing = (
        session.query(
            AnnualBilling.service_id.label("service_id"),
            AnnualBilling.free_sms_fragment_limit.label("free_sms_fragment_limit"),
            AnnualBilling.financial_year_start.label("financial_year_start"),
        )
        .distinct(AnnualBilling.service_id)
        .order_by(AnnualBilling.service_id, AnnualBilling.financial_year_start.desc())
        .subquery()
    )

    data = (
        session.query(
            Service.id.label("service_id"),
            Service.name.label("service_name"),  # type: ignore[attr-defined]
            Organisation.name.label("organisation_name"),
            Organisation.organisation_type.label("organisation_type"),
            Service.consent_to_research.label("consent_to_research"),
            User.name.label("contact_name"),
            User.email_address.label("contact_email"),
            User.mobile_number.label("contact_mobile"),
            Service.go_live_at.label("live_date"),
            Service.volume_sms.label("sms_volume_intent"),
            Service.volume_email.label("email_volume_intent"),
            Service.volume_letter.label("letter_volume_intent"),
            func.sum(case((FactBilling.notification_type == "email", FactBilling.notifications_sent), else_=0)).label(
                "email_totals"
            ),
            func.sum(case((FactBilling.notification_type == "sms", FactBilling.notifications_sent), else_=0)).label(
                "sms_totals"
            ),
            func.sum(case((FactBilling.notification_type == "letter", FactBilling.notifications_sent), else_=0)).label(
                "letter_totals"
            ),
            most_recent_annual_billing.c.free_sms_fragment_limit,
        )
        .join(most_recent_annual_billing, Service.id == most_recent_annual_billing.c.service_id)
        .outerjoin(Organisation, Organisation.id == Service.organisation_id)
        .outerjoin(User, User.id == Service.go_live_user_id)
        .outerjoin(
            FactBilling,
            and_(
                FactBilling.service_id == Service.id,
                FactBilling.bst_date >= year_start_date,
                FactBilling.bst_date <= year_end_date,
            ),
        )
        .filter(Service.count_as_live.is_(True), Service.active.is_(True), Service.restricted.is_(False))
        .group_by(
            Service.id,
            Organisation.name,
            Organisation.organisation_type,
            Service.name,
            Service.consent_to_research,
            User.name,
            User.email_address,
            User.mobile_number,
            Service.go_live_at,
            Service.volume_sms,
            Service.volume_email,
            Service.volume_letter,
            most_recent_annual_billing.c.free_sms_fragment_limit,
        )
        .order_by(asc(Service.go_live_at))
        .all()
    )

    return [row._asdict() for row in data]


@retryable_query()
def dao_fetch_service_by_id(
    service_id, only_active=False, with_users=True, session: Session | scoped_session = db.session
):
    query = session.query(Service).filter_by(id=service_id)

    if with_users:
        query = query.options(joinedload(Service.users))

    if only_active:
        query = query.filter(Service.active)

    return query.one()


def dao_fetch_service_by_inbound_number(number):
    inbound_number = InboundNumber.query.filter(InboundNumber.number == number, InboundNumber.active).first()

    if not inbound_number:
        return None

    return Service.query.filter(Service.id == inbound_number.service_id).first()


def dao_fetch_service_by_id_with_api_keys(service_id, only_active=False):
    query = Service.query.filter_by(id=service_id).options(joinedload(Service.api_keys))

    if only_active:
        query = query.filter(Service.active)

    return query.one()


def dao_fetch_all_services_by_user(user_id, only_active=False):
    query = (
        Service.query.filter(Service.users.any(id=user_id))
        .order_by(asc(Service.created_at))
        .options(joinedload(Service.users))
    )

    if only_active:
        query = query.filter(Service.active)

    return query.all()


def dao_fetch_all_services_created_by_user(user_id):
    query = Service.query.filter_by(created_by_id=user_id).order_by(asc(Service.created_at))

    return query.all()


@autocommit
@version_class(
    VersionOptions(ApiKey, must_write_history=False),
    VersionOptions(Service),
    VersionOptions(Template, history_class=TemplateHistory, must_write_history=False),
)
def dao_archive_service(service_id):
    # have to eager load templates and api keys so that we don't flush when we loop through them
    # to ensure that db.session still contains the models when it comes to creating history objects
    service = (
        Service.query.options(
            joinedload(Service.templates).joinedload(Template.template_redacted),
            joinedload(Service.api_keys),
        )
        .filter(Service.id == service_id)
        .one()
    )

    service.active = False
    service.name = get_archived_db_column_value(service.name)

    for template in service.templates:
        if not template.archived:
            template.archived = True

    for api_key in service.api_keys:
        if not api_key.expiry_date:
            api_key.expiry_date = datetime.utcnow()


def dao_fetch_service_by_id_and_user(service_id, user_id):
    return (
        Service.query.filter(Service.users.any(id=user_id), Service.id == service_id)
        .options(joinedload(Service.users))
        .one()
    )


@autocommit
@version_class(Service)
def dao_create_service(  # noqa: C901
    service,
    user,
    service_permissions=None,
):
    if not user:
        raise ValueError("Can't create a service without a user")

    if service_permissions is None:
        service_permissions = DEFAULT_SERVICE_PERMISSIONS

    organisation = dao_get_organisation_by_email_address(user.email_address)

    from app.dao.permissions_dao import permission_dao

    service.users.append(user)
    permission_dao.add_default_service_permissions_for_user(user, service)
    service.active = True

    for permission in service_permissions:
        service_permission = ServicePermission(service_id=service.id, permission=permission)
        service.permissions.append(service_permission)

    # do we just add the default - or will we get a value from FE?
    insert_service_sms_sender(service, current_app.config["FROM_NUMBER"])

    if organisation:
        service.organisation_id = organisation.id
        service.organisation_type = organisation.organisation_type

        if organisation.email_branding:
            service.email_branding = organisation.email_branding

        if organisation.letter_branding:
            service.letter_branding = organisation.letter_branding

    elif service.organisation_type in NHS_ORGANISATION_TYPES or email_address_is_nhs(user.email_address):
        service.email_branding = dao_get_email_branding_by_name("NHS")
        service.letter_branding = dao_get_letter_branding_by_name("NHS")

    if service.organisation_type == ORG_TYPE_NHS_NOTIFY:
        service.organisation_id = current_app.config["NHS_NOTIFY_ORG_ID"]

    if organisation:
        service.crown = organisation.crown
    elif service.organisation_type in CROWN_ORGANISATION_TYPES:
        service.crown = True
    elif service.organisation_type in NON_CROWN_ORGANISATION_TYPES:
        service.crown = False
    service.count_as_live = not user.platform_admin

    db.session.add(service)


@autocommit
@version_class(Service)
def dao_update_service(service):
    db.session.add(service)


def dao_add_user_to_service(service, user, permissions=None, folder_permissions=None):
    permissions = permissions or []
    folder_permissions = folder_permissions or []

    try:
        from app.dao.permissions_dao import permission_dao

        if user not in service.users:
            service.users.append(user)

        permission_dao.set_user_service_permission(user, service, permissions, _commit=False)
        db.session.add(service)

        service_user = dao_get_service_user(user.id, service.id)
        valid_template_folders = dao_get_valid_template_folders_by_id(folder_permissions)
        service_user.folders = valid_template_folders
        db.session.add(service_user)

    except Exception as e:
        db.session.rollback()
        raise e
    else:
        db.session.commit()


def dao_remove_user_from_service(service, user):
    try:
        from app.dao.permissions_dao import permission_dao

        permission_dao.remove_user_service_permissions(user, service)

        service_user = dao_get_service_user(user.id, service.id)
        db.session.delete(service_user)
    except Exception as e:
        db.session.rollback()
        raise e
    else:
        db.session.commit()


def delete_service_and_all_associated_db_objects(service):
    """
    To be used with functional test services only! This irrevocably deletes data, use with extreme caution!
    """

    def _delete(query):
        query.delete(synchronize_session=False)

    subq = db.session.query(Template.id).filter_by(service=service).subquery()
    _delete(TemplateRedacted.query.filter(TemplateRedacted.template_id.in_(subq)))

    _delete(InboundSms.query.filter_by(service=service))
    _delete(InboundSmsHistory.query.filter_by(service=service))
    _delete(ServiceCallbackApi.query.filter_by(service=service))

    _delete(UnsubscribeRequest.query.filter_by(service_id=service.id))
    _delete(UnsubscribeRequestReport.query.filter_by(service_id=service.id))
    _delete(UnsubscribeRequestHistory.query.filter_by(service_id=service.id))

    service_join_requests = ServiceJoinRequest.query.filter_by(service_id=service.id)
    for service_join_request in service_join_requests:
        service_join_request.contacted_service_users = []
    _delete(service_join_requests)
    _delete(ServiceSmsSender.query.filter_by(service=service))
    _delete(InboundNumber.query.filter_by(service=service))
    _delete(ServiceEmailReplyTo.query.filter_by(service=service))
    _delete(ServiceContactList.query.filter_by(service=service))
    _delete(InvitedUser.query.filter_by(service=service))
    _delete(Permission.query.filter_by(service=service))
    _delete(NotificationHistory.query.filter_by(service=service))
    _delete(Notification.query.filter_by(service=service))
    _delete(Job.query.filter_by(service=service))
    _delete(ServiceDataRetention.query.filter_by(service=service))

    templates = Template.query.filter_by(service=service)
    for template in templates:
        template.folder = None
        # Deleting TemplateHistory by Template could be inefficient
        # DB connection timeout when filtering and deleting by Service
        _delete(TemplateHistory.query.filter_by(id=template.id))
    _delete(templates)

    template_folders = TemplateFolder.query.filter_by(service=service)
    for template_folder in template_folders:
        template_folder.users = []
    _delete(template_folders)

    _delete(ServiceLetterContact.query.filter_by(service=service))
    _delete(ServicePermission.query.filter_by(service_id=service.id))
    _delete(ApiKeyUsage.query.filter_by(service_id=service.id))
    _delete(ApiKey.query.filter_by(service=service))
    _delete(ApiKey.get_history_model().query.filter_by(service_id=service.id))
    _delete(AnnualBilling.query.filter_by(service_id=service.id))

    verify_codes = VerifyCode.query.join(User).filter(User.id.in_([x.id for x in service.users]))
    list(map(db.session.delete, verify_codes))
    users = list(service.users)
    for user in users:
        user.organisations = []
        service.users.remove(user)

    service.letter_branding = None
    service.email_branding = None
    _delete(Service.get_history_model().query.filter_by(id=service.id))
    _delete(Service.query.filter_by(id=service.id))

    db.session.commit()


def dao_fetch_todays_stats_for_service(service_id):
    today = date.today()
    start_date = get_london_midnight_in_utc(today)

    return (
        db.session.query(
            Notification.notification_type, Notification.status, func.count(Notification.id).label("count")
        )
        .filter(
            Notification.service_id == service_id,
            Notification.key_type != KEY_TYPE_TEST,
            Notification.created_at >= start_date,
        )
        .group_by(
            Notification.notification_type,
            Notification.status,
        )
        .all()
    )


def dao_fetch_todays_stats_for_all_services(include_from_test_key=True, only_active=True):
    today = date.today()
    start_date = get_london_midnight_in_utc(today)
    end_date = get_london_midnight_in_utc(today + timedelta(days=1))

    subquery = (
        db.session.query(
            Notification.notification_type,
            Notification.status,
            Notification.service_id,
            func.count(Notification.id).label("count"),
        )
        .filter(Notification.created_at >= start_date, Notification.created_at < end_date)
        .group_by(Notification.notification_type, Notification.status, Notification.service_id)
    )

    if not include_from_test_key:
        subquery = subquery.filter(Notification.key_type != KEY_TYPE_TEST)

    subquery = subquery.subquery()

    query = (
        db.session.query(
            Service.id.label("service_id"),
            Service.name,
            Service.restricted,
            Service.active,
            Service.created_at,
            subquery.c.notification_type,
            subquery.c.status,
            subquery.c.count,
        )
        .outerjoin(subquery, subquery.c.service_id == Service.id)
        .order_by(Service.id)
    )

    if only_active:
        query = query.filter(Service.active)

    return query.all()


def dao_fetch_active_users_for_service(service_id):
    query = User.query.filter(User.services.any(id=service_id), User.state == "active")

    return query.all()


def dao_fetch_active_users_with_manage_settings_for_service(service_id):
    return (
        User.query.join(Permission, Permission.user_id == User.id)
        .filter(
            User.state == "active",
            Permission.service_id == service_id,
            Permission.permission == MANAGE_SETTINGS,
        )
        .all()
    )


def dao_fetch_users_to_prompt_to_review_manage_settings(
    now: datetime, template_id: UUID | str, limit: int | None = None
) -> dict[User, list[str]]:
    """
    Returns active users with the manage settings permission, mapped to the names of the services they
    should be prompted to review. A service qualifies if it is live, active, has sent non-test notifications
    in the last year and either has a single active user with the permission, or none of the active users
    with the permission have signed in during the last 9 months.

    Users already sent `template_id` as a reminder this calendar quarter are excluded, and at most `limit`
    users (ordered by email address) are returned.
    """

    # Services that have sent non-test notifications in the last year
    sending_service_ids = (
        db.session.query(FactNotificationStatus.service_id)
        .filter(
            FactNotificationStatus.bst_date >= now.date() - timedelta(days=365),
            FactNotificationStatus.key_type != KEY_TYPE_TEST,
        )
        .distinct()
    )

    # Services that are live, active, and not restricted
    # and have the manage settings permission for active users
    services_needing_review = (
        db.session.query(Permission.service_id)
        .join(User, User.id == Permission.user_id)
        .join(Service, Service.id == Permission.service_id)
        .filter(
            Permission.permission == MANAGE_SETTINGS,
            User.state == "active",
            Service.active,
            Service.restricted.is_(False),
            Service.id.in_(sending_service_ids),
        )
        .group_by(Permission.service_id)
        .having(
            (func.count(func.distinct(User.id)) == 1)
            | (func.max(User.logged_in_at).is_(None))
            | (func.max(User.logged_in_at) < now - relativedelta(months=9))
        )
    )

    # Users who have already been sent this template as a reminder in the current quarter
    users_already_reminded = db.session.query(Reminder.object_id).filter(
        Reminder.object_type == REMINDER_OBJECT_USER,
        Reminder.template_id == template_id,
        Reminder.sent_at >= get_quarter_start(now),
    )

    users_to_prompt = (
        db.session.query(User.id)
        .join(Permission, Permission.user_id == User.id)
        .filter(
            Permission.permission == MANAGE_SETTINGS,
            User.state == "active",
            Permission.service_id.in_(services_needing_review),
            User.id.not_in(users_already_reminded),
        )
        .group_by(User.id, User.email_address)
        .order_by(User.email_address)
    )
    if limit is not None:
        users_to_prompt = users_to_prompt.limit(limit)

    # Fetch those users with the services needing review
    rows = (
        db.session.query(User, Service.name)
        .join(Permission, Permission.user_id == User.id)
        .join(Service, Service.id == Permission.service_id)
        .filter(
            Permission.permission == MANAGE_SETTINGS,
            Permission.service_id.in_(services_needing_review),
            User.id.in_(users_to_prompt.subquery()),
        )
        .order_by(User.email_address, Service.name)
        .distinct()
        .all()
    )

    # Prepare a dictionary mapping users to the services they need to review
    # Example:
    # {
    #     <User object>: ["Service 1", "Service 2"],
    #     <User object>: ["Service 3"],
    # }
    services_by_user = defaultdict(list)
    for user, service_name in rows:
        services_by_user[user].append(service_name)

    return services_by_user


@retryable_query()
def dao_find_services_sending_to_tv_numbers(
    start_date: datetime, end_date: datetime, threshold: int = 500, session: Session | scoped_session = db.session
):
    return (
        session.query(
            Notification.service_id.label("service_id"), func.count(Notification.id).label("notification_count")
        )
        .filter(
            Notification.service_id == Service.id,
            Notification.created_at >= start_date,
            Notification.created_at <= end_date,
            Notification.key_type != KEY_TYPE_TEST,
            Notification.notification_type == SMS_TYPE,
            func.substr(Notification.normalised_to, 3, 7) == "7700900",
            Service.restricted == False,  # noqa
            Service.active == True,  # noqa
        )
        .group_by(
            Notification.service_id,
        )
        .having(func.count(Notification.id) > threshold)
        .all()
    )


@retryable_query()
def dao_find_services_with_high_failure_rates(
    start_date: datetime, end_date: datetime, threshold: int = 10000, session: Session | scoped_session = db.session
):
    subquery = (
        session.query(func.count(Notification.id).label("total_count"), Notification.service_id.label("service_id"))
        .filter(
            Notification.service_id == Service.id,
            Notification.created_at >= start_date,
            Notification.created_at <= end_date,
            Notification.key_type != KEY_TYPE_TEST,
            Notification.notification_type == SMS_TYPE,
            Service.restricted == False,  # noqa
            Service.active == True,  # noqa
        )
        .group_by(
            Notification.service_id,
        )
        .having(func.count(Notification.id) >= threshold)
    )

    subquery = subquery.subquery()

    query = (
        session.query(
            Notification.service_id.label("service_id"),
            func.count(Notification.id).label("permanent_failure_count"),
            subquery.c.total_count.label("total_count"),
            (cast(func.count(Notification.id), Float) / cast(subquery.c.total_count, Float)).label(
                "permanent_failure_rate"
            ),
        )
        .join(subquery, subquery.c.service_id == Notification.service_id)
        .filter(
            Notification.service_id == Service.id,
            Notification.created_at >= start_date,
            Notification.created_at <= end_date,
            Notification.key_type != KEY_TYPE_TEST,
            Notification.notification_type == SMS_TYPE,
            Notification.status == NOTIFICATION_PERMANENT_FAILURE,
            Service.restricted == False,  # noqa
            Service.active == True,  # noqa
        )
        .group_by(Notification.service_id, subquery.c.total_count)
        .having(cast(func.count(Notification.id), Float) / cast(subquery.c.total_count, Float) >= 0.25)
    )

    return query.all()


def get_live_services_with_organisation():
    query = (
        db.session.query(
            Service.id.label("service_id"),
            Service.name.label("service_name"),
            Organisation.id.label("organisation_id"),
            Organisation.name.label("organisation_name"),
        )
        .outerjoin(Service.organisation)
        .filter(Service.count_as_live.is_(True), Service.active.is_(True), Service.restricted.is_(False))
        .order_by(Organisation.name, Service.name)
    )

    return query.all()


@retryable_query()
def fetch_billing_details_for_all_services(session: Session | scoped_session = db.session):
    return (
        session.query(
            Service.id.label("service_id"),
            func.coalesce(Service.purchase_order_number, Organisation.purchase_order_number).label(
                "purchase_order_number"
            ),
            func.coalesce(Service.billing_contact_names, Organisation.billing_contact_names).label(
                "billing_contact_names"
            ),
            func.coalesce(Service.billing_contact_email_addresses, Organisation.billing_contact_email_addresses).label(
                "billing_contact_email_addresses"
            ),
            func.coalesce(Service.billing_reference, Organisation.billing_reference).label("billing_reference"),
        )
        .outerjoin(Service.organisation)
        .all()
    )
