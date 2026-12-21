import uuid
from datetime import date, datetime, timedelta

import pytest
from freezegun import freeze_time
from sqlalchemy.exc import DataError
from sqlalchemy.orm.exc import NoResultFound

from app import db
from app.constants import EMAIL_AUTH_TYPE, OrganisationUserPermissionTypes
from app.dao.date_util import parse_date_range
from app.dao.organisation_dao import dao_get_organisation_domains
from app.dao.organisation_user_permissions_dao import organisation_user_permissions_dao
from app.dao.service_user_dao import (
    dao_get_service_user,
    dao_update_service_user,
)
from app.dao.services_dao import dao_add_user_to_service
from app.dao.users_dao import (
    count_user_verify_codes,
    create_secret_code,
    create_user_code,
    dao_archive_user,
    delete_codes_older_created_more_than_a_day_ago,
    delete_user_and_all_associated_db_objects,
    get_user_by_email,
    get_user_by_id,
    get_users_for_research,
    get_users_list,
    increment_failed_login_count,
    is_gov_user,
    reset_failed_login_count,
    save_model_user,
    save_user_attribute,
    update_user_password,
    user_can_be_archived,
    user_can_be_removed_from_service,
    users_permissions_can_be_changed,
)
from app.errors import InvalidRequest
from app.models import OrganisationUserPermissions, Permission, User, VerifyCode
from tests.app.db import (
    create_organisation,
    create_permissions,
    create_service,
    create_template_folder,
    create_user,
)


@freeze_time("2020-01-28T12:00:00")
@pytest.mark.parametrize(
    "phone_number",
    [
        "+447700900986",
        "+1-800-555-5555",
    ],
)
@pytest.mark.parametrize(
    "password",
    (
        "password",
        "10b ❤️" * 10,  # Heart emoji is 6 bytes when UTF-8 encoded
    ),
)
def test_create_user(notify_db_session, phone_number, password):
    email = "notify@digital.cabinet-office.gov.uk"
    data = {"name": "Test User", "email_address": email, "password": "password", "mobile_number": phone_number}
    user = User(**data)
    save_model_user(user, password=password, validated_email_access=True)
    assert User.query.count() == 1
    user_query = User.query.first()
    assert user_query.email_address == email
    assert user_query.id == user.id
    assert user_query.mobile_number == phone_number
    assert user_query.email_access_validated_at == datetime.utcnow()
    assert not user_query.platform_admin
    assert user_query.check_password(password) is True


def test_get_user(notify_db_session):
    email = "1@test.com"
    user = create_user(email=email)
    assert get_user_by_id(user_id=user.id).email_address == email


def test_get_user_not_exists(notify_db_session, fake_uuid):
    with pytest.raises(NoResultFound):
        get_user_by_id(user_id=fake_uuid)


def test_get_user_invalid_id(notify_db_session):
    with pytest.raises(DataError):
        get_user_by_id(user_id="blah")


def test_delete_user_and_all_associated_db_objects(notify_db_session, sample_service, sample_organisation):
    # note: doesn't delete verify codes or services that user created, need to do that separately first
    id_to_delete = uuid.uuid4()
    user = create_user(id_=id_to_delete, name="to delete")
    user.services = [sample_service]
    user.organisations = [sample_organisation]

    dao_add_user_to_service(
        sample_service, user, permissions=[Permission(service=sample_service, user=user, permission="manage_users")]
    )

    assert User.query.count() == 2

    delete_user_and_all_associated_db_objects(user)

    assert User.query.count() == 1
    assert not User.query.get(id_to_delete)


def test_increment_failed_login_should_increment_failed_logins(sample_user):
    assert sample_user.failed_login_count == 0
    increment_failed_login_count(sample_user)
    assert sample_user.failed_login_count == 1


def test_reset_failed_login_should_set_failed_logins_to_0(sample_user):
    increment_failed_login_count(sample_user)
    assert sample_user.failed_login_count == 1
    reset_failed_login_count(sample_user)
    assert sample_user.failed_login_count == 0


def test_get_user_by_email(sample_user):
    user_from_db = get_user_by_email(sample_user.email_address)
    assert sample_user == user_from_db


def test_get_user_by_email_is_case_insensitive(sample_user):
    email = sample_user.email_address
    user_from_db = get_user_by_email(email.upper())
    assert sample_user == user_from_db


def test_should_delete_all_verification_codes_more_than_one_day_old(sample_user):
    make_verify_code(sample_user, age=timedelta(hours=24), code="54321")
    make_verify_code(sample_user, age=timedelta(hours=24), code="54321")
    assert VerifyCode.query.count() == 2
    delete_codes_older_created_more_than_a_day_ago()
    assert VerifyCode.query.count() == 0


def test_should_not_delete_verification_codes_less_than_one_day_old(sample_user):
    make_verify_code(sample_user, age=timedelta(hours=23, minutes=59, seconds=59), code="12345")
    make_verify_code(sample_user, age=timedelta(hours=24), code="54321")

    assert VerifyCode.query.count() == 2
    delete_codes_older_created_more_than_a_day_ago()
    assert VerifyCode.query.one()._code == "12345"


def make_verify_code(user, age=None, expiry_age=None, code="12335", code_used=False):
    verify_code = VerifyCode(
        code_type="sms",
        _code=code,
        created_at=datetime.utcnow() - (age or timedelta(hours=0)),
        expiry_datetime=datetime.utcnow() - (expiry_age or timedelta(0)),
        user=user,
        code_used=code_used,
    )
    db.session.add(verify_code)
    db.session.commit()


@pytest.mark.parametrize(
    "user_attribute, user_value",
    [("name", "New User"), ("email_address", "newuser@mail.com"), ("mobile_number", "+4407700900460")],
)
def test_update_user_attribute(client, sample_user, user_attribute, user_value):
    assert getattr(sample_user, user_attribute) != user_value
    update_dict = {user_attribute: user_value}
    save_user_attribute(sample_user, update_dict)
    assert getattr(sample_user, user_attribute) == user_value


@freeze_time("2020-01-24T12:00:00")
def test_update_user_password(notify_api, notify_db_session, sample_user):
    sample_user.password_changed_at = datetime.utcnow() - timedelta(days=1)
    password = "newpassword"
    assert not sample_user.check_password(password)
    update_user_password(sample_user, password)
    assert sample_user.check_password(password)
    assert sample_user.password_changed_at == datetime.utcnow()


def test_update_user_password_expires_active_verify_codes(sample_user):
    create_user_code(sample_user, "11111", "sms")
    create_user_code(sample_user, "22222", "email")

    # Before updating the password, there should be 2 active verify codes for the user
    assert count_user_verify_codes(sample_user) == 2

    update_user_password(sample_user, "newpassword")

    # After updating the password, all active verify codes for the user should be expired
    assert count_user_verify_codes(sample_user) == 0


@freeze_time("2020-01-24T12:00:00")
def test_update_user_password_expires_existing_active_codes_without_changing_expired_codes(sample_user):
    password_reset_at = datetime.utcnow()  # The time is frozen at 2020-01-24T12:00:00
    expired_verify_code_expiry = password_reset_at - timedelta(minutes=1)

    # Create an expired verify code
    make_verify_code(sample_user, expiry_age=timedelta(minutes=1))
    expired_verify_code = VerifyCode.query.one()
    active_verify_codes = [
        create_user_code(sample_user, "11111", "sms"),
        create_user_code(sample_user, "22222", "email"),
    ]

    # Update the user's password, which should expire all active verify codes
    update_user_password(sample_user, "newpassword")
    db.session.refresh(expired_verify_code)

    assert expired_verify_code.expiry_datetime == expired_verify_code_expiry
    assert all(verify_code.expiry_datetime == password_reset_at for verify_code in active_verify_codes)


def test_count_user_verify_codes(sample_user):
    with freeze_time(datetime.utcnow() + timedelta(hours=1)):
        make_verify_code(sample_user, code_used=True)
        make_verify_code(sample_user, expiry_age=timedelta(hours=2))
        [make_verify_code(sample_user) for i in range(5)]

    assert count_user_verify_codes(sample_user) == 5


def test_create_secret_code_different_subsequent_codes():
    code1 = create_secret_code()
    code2 = create_secret_code()
    assert code1 != code2


def test_create_secret_code_returns_5_digits():
    code = create_secret_code()
    assert len(str(code)) == 5


def test_create_secret_code_never_repeats_consecutive_digits(mocker):
    mocker.patch(
        "app.dao.users_dao.SystemRandom.randrange",
        side_effect=[
            1,
            1,
            1,
            2,
            3,
            4,
            4,
            1,  # Repeated allowed if not consecutive
            9,
            9,  # Not called because we have 5 digits now
        ],
    )
    assert create_secret_code() == "12341"


@freeze_time("2018-07-07 12:00:00")
def test_dao_archive_user(sample_user, sample_organisation, fake_uuid):
    sample_user.current_session_id = fake_uuid
    sample_user.platform_admin = True

    # create 2 services for sample_user to be a member of (each with another 2 active users)
    service_1 = create_service(service_name="Service 1")
    service_1_user_a = create_user(email="1a@gov.uk")
    service_1_user_b = create_user(email="1b@gov.uk")
    service_1.users = [sample_user, service_1_user_a, service_1_user_b]
    create_permissions(sample_user, service_1, "manage_settings")
    create_permissions(service_1_user_a, service_1, "manage_settings", "view_activity")
    create_permissions(service_1_user_b, service_1, "manage_settings", "view_activity")

    service_2 = create_service(service_name="Service 2")
    service_2_user_a = create_user(email="2a@gov.uk")
    service_2_user_b = create_user(email="2b@gov.uk")
    service_2.users = [sample_user, service_2_user_a, service_2_user_b]
    create_permissions(sample_user, service_2, "view_activity")
    create_permissions(service_2_user_a, service_2, "manage_settings")
    create_permissions(service_2_user_b, service_2, "manage_settings")

    # make sample_user an org member with permissions
    sample_organisation.users = [sample_user]
    new_permissions = [
        OrganisationUserPermissions(
            user=sample_user,
            organisation=sample_organisation,
            permission=OrganisationUserPermissionTypes.can_make_services_live.value,
        )
    ]
    organisation_user_permissions_dao.set_user_organisation_permission(
        sample_user,
        sample_organisation,
        new_permissions,
        _commit=True,
    )

    # give sample_user folder permissions for a service_1 folder
    folder = create_template_folder(service_1)
    service_user = dao_get_service_user(sample_user.id, service_1.id)
    service_user.folders = [folder]
    dao_update_service_user(service_user)

    dao_archive_user(sample_user)

    assert sample_user.get_permissions() == {}
    assert sample_user.services == []
    assert sample_user.organisations == []
    assert sample_user.auth_type == EMAIL_AUTH_TYPE
    assert sample_user.name == "Archived user"
    assert sample_user.email_address == f"_archived_2018-07-07-12:00:00_{sample_user.id}@test.notify.com"
    assert sample_user.mobile_number is None
    assert sample_user.current_session_id == uuid.UUID("00000000-0000-0000-0000-000000000000")
    assert sample_user.state == "inactive"
    assert not sample_user.check_password("password")
    assert not sample_user.platform_admin
    assert sample_user.get_organisation_permissions() == {}


@pytest.mark.parametrize(
    "new_permissions",
    [
        ["manage_settings"],
        ["view_activity"],
        ["send_messages", "manage_settings", "manage_api_keys"],
    ],
)
def test_users_permissions_can_be_changed_when_user_does_not_have_manage_settings_originally(
    sample_service,
    notify_db_session,
    new_permissions,
):
    user = create_user()
    create_permissions(user, sample_service, "view_activity")

    sample_service.users = [user]
    notify_db_session.commit()

    assert users_permissions_can_be_changed(user, sample_service, new_permissions) is True


def test_users_permissions_can_be_changed_when_user_is_keeping_manage_settings_permission(
    sample_service,
    notify_db_session,
):
    user = create_user()
    create_permissions(user, sample_service, "manage_settings")

    sample_service.users = [user]
    notify_db_session.commit()

    assert (
        users_permissions_can_be_changed(user, sample_service, ["send_messages", "manage_settings", "manage_api_keys"])
        is True
    )


def test_users_permissions_can_be_changed_when_user_is_not_a_government_user(
    sample_service,
    notify_db_session,
):
    user = create_user(email="user@example.com")
    create_permissions(user, sample_service, "manage_settings")

    sample_service.users = [user]
    notify_db_session.commit()

    assert users_permissions_can_be_changed(user, sample_service, ["send_messages", "manage_api_keys"]) is True


@pytest.mark.parametrize(
    "num_admin_gov_users, num_admin_non_gov_users, num_non_admin_users, permissions_can_be_changed",
    [
        (1, 0, 1, False),
        (1, 0, 5, False),
        (1, 3, 1, False),
        (1, 3, 5, False),
        (2, 1, 0, False),
        (2, 1, 10, False),
        (3, 1, 2, True),
        (6, 1, 0, True),
    ],
)
def test_users_permissions_can_be_changed_when_removing_manage_settings_from_user_of_live_service(
    sample_service,
    notify_db_session,
    num_admin_gov_users,
    num_admin_non_gov_users,
    num_non_admin_users,
    permissions_can_be_changed,
):
    admin_gov_users = [create_user() for i in range(num_admin_gov_users)]
    for user in admin_gov_users:
        create_permissions(user, sample_service, "manage_settings")

    admin_non_gov_users = [create_user(email=f"{i}@example.com") for i in range(num_admin_non_gov_users)]
    for user in admin_non_gov_users:
        create_permissions(user, sample_service, "manage_settings")

    non_admin_users = [create_user() for i in range(num_non_admin_users)]
    for user in non_admin_users:
        create_permissions(user, sample_service, "view_activity")

    sample_service.users = [*admin_gov_users, *admin_non_gov_users, *non_admin_users]
    notify_db_session.commit()

    assert (
        users_permissions_can_be_changed(
            admin_gov_users[0],
            sample_service,
            ["manage_templates", "manage_api_keys"],
        )
        is permissions_can_be_changed
    )


@pytest.mark.parametrize(
    "num_admin_gov_users,num_admin_non_gov_users,num_non_admin_users,has_go_live_request,permissions_can_be_changed",
    [
        (1, 1, 3, True, False),
        (1, 1, 3, False, False),
        (2, 0, 0, True, False),
        (2, 0, 0, False, True),
        (2, 1, 0, True, False),
        (2, 1, 0, False, True),
        (2, 3, 4, True, False),
        (2, 3, 4, False, True),
        (3, 2, 2, True, True),
        (3, 2, 2, False, True),
    ],
)
def test_users_permissions_can_be_changed_when_removing_manage_settings_from_user_of_trial_mode_service(
    sample_service,
    notify_db_session,
    num_admin_gov_users,
    num_admin_non_gov_users,
    num_non_admin_users,
    has_go_live_request,
    permissions_can_be_changed,
):
    admin_gov_users = [create_user() for i in range(num_admin_gov_users)]
    for user in admin_gov_users:
        create_permissions(user, sample_service, "manage_settings")

    admin_non_gov_users = [create_user(email=f"{i}@example.com") for i in range(num_admin_non_gov_users)]
    for user in admin_non_gov_users:
        create_permissions(user, sample_service, "manage_settings")

    non_admin_users = [create_user() for i in range(num_non_admin_users)]
    for user in non_admin_users:
        create_permissions(user, sample_service, "view_activity")

    sample_service.users = [*admin_gov_users, *admin_non_gov_users, *non_admin_users]
    sample_service.restricted = True
    sample_service.has_active_go_live_request = has_go_live_request
    notify_db_session.commit()

    assert (
        users_permissions_can_be_changed(
            admin_gov_users[0],
            sample_service,
            ["manage_templates", "manage_api_keys"],
        )
        is permissions_can_be_changed
    )


@pytest.mark.parametrize("user_permission", ["manage_settings", "view_activity"])
def test_user_can_be_removed_from_service_is_false_if_service_has_one_active_user(
    sample_service,
    notify_db_session,
    user_permission,
):
    active_user = create_user()
    create_permissions(active_user, sample_service, user_permission)
    pending_user = create_user(state="pending")
    create_permissions(pending_user, sample_service, user_permission)
    inactive_user = create_user(state="inactive")
    create_permissions(inactive_user, sample_service, user_permission)

    sample_service.users = [active_user]
    notify_db_session.commit()

    assert user_can_be_removed_from_service(user=active_user, service=sample_service) is False


@pytest.mark.parametrize("service_in_trial_mode", [True, False])
@pytest.mark.parametrize(
    "num_admin_gov_users, num_non_admin_users",
    [
        (1, 1),
        (1, 3),
        (2, 1),
        (4, 1),
        (4, 5),
    ],
)
def test_user_can_be_removed_from_service_when_user_does_not_have_manage_settings(
    sample_service,
    notify_db_session,
    service_in_trial_mode,
    num_admin_gov_users,
    num_non_admin_users,
):
    admin_gov_users = [create_user() for i in range(num_admin_gov_users)]
    for user in admin_gov_users:
        create_permissions(user, sample_service, "manage_settings")

    non_admin_users = [create_user() for i in range(num_non_admin_users)]
    for user in non_admin_users:
        create_permissions(user, sample_service, "view_activity")

    sample_service.users = [*admin_gov_users, *non_admin_users]
    sample_service.restricted = service_in_trial_mode
    notify_db_session.commit()

    assert user_can_be_removed_from_service(user=non_admin_users[0], service=sample_service) is True


@pytest.mark.parametrize("service_in_trial_mode", [True, False])
@pytest.mark.parametrize(
    "num_admin_gov_users, num_non_admin_users",
    [
        (0, 1),
        (1, 0),
        (1, 1),
        (1, 3),
        (2, 1),
        (4, 1),
        (4, 5),
    ],
)
def test_user_can_be_removed_from_service_when_user_is_not_a_government_user(
    sample_service,
    notify_db_session,
    service_in_trial_mode,
    num_admin_gov_users,
    num_non_admin_users,
):
    admin_gov_users = [create_user() for i in range(num_admin_gov_users)]
    for user in admin_gov_users:
        create_permissions(user, sample_service, "manage_settings")

    non_admin_users = [create_user() for i in range(num_non_admin_users)]
    for user in non_admin_users:
        create_permissions(user, sample_service, "view_activity")

    admin_non_gov_user = create_user(email="user@example.com")
    create_permissions(admin_non_gov_user, sample_service, "manage_settings")

    sample_service.users = [*admin_gov_users, *non_admin_users, admin_non_gov_user]
    sample_service.restricted = service_in_trial_mode
    notify_db_session.commit()

    assert user_can_be_removed_from_service(user=admin_non_gov_user, service=sample_service) is True


@pytest.mark.parametrize(
    "num_admin_gov_users, num_admin_non_gov_users, num_non_admin_users, has_go_live_request, can_be_removed",
    [
        (1, 0, 3, True, False),
        (1, 1, 3, True, False),
        (1, 0, 3, False, False),
        (1, 1, 3, False, False),
        (2, 0, 0, True, False),
        (2, 1, 0, True, False),
        (2, 1, 0, False, True),
        (2, 0, 4, True, False),
        (2, 1, 4, True, False),
        (2, 1, 4, False, True),
        (3, 1, 2, True, True),
        (3, 1, 2, False, True),
    ],
)
def test_user_can_be_removed_from_service_when_service_is_trial_mode_and_user_is_gov_user_with_manage_settings(
    sample_service,
    notify_db_session,
    num_admin_gov_users,
    num_admin_non_gov_users,
    num_non_admin_users,
    has_go_live_request,
    can_be_removed,
):
    admin_gov_users = [create_user() for i in range(num_admin_gov_users)]
    for user in admin_gov_users:
        create_permissions(user, sample_service, "manage_settings")

    admin_non_gov_users = [create_user(email=f"{i}@example.com") for i in range(num_admin_non_gov_users)]
    for user in admin_non_gov_users:
        create_permissions(user, sample_service, "manage_settings")

    non_admin_users = [create_user() for i in range(num_non_admin_users)]
    for user in non_admin_users:
        create_permissions(user, sample_service, "view_activity")

    sample_service.users = [*admin_gov_users, *admin_non_gov_users, *non_admin_users]
    sample_service.restricted = True
    sample_service.has_active_go_live_request = has_go_live_request
    notify_db_session.commit()

    assert user_can_be_removed_from_service(user=admin_gov_users[0], service=sample_service) is can_be_removed


@pytest.mark.parametrize(
    "num_admin_gov_users, num_admin_non_gov_users, num_non_admin_users, can_be_removed",
    [
        (1, 0, 1, False),
        (1, 1, 1, False),
        (1, 0, 5, False),
        (1, 1, 5, False),
        (2, 0, 0, False),
        (2, 1, 0, False),
        (2, 0, 10, False),
        (2, 1, 10, False),
        (3, 1, 2, True),
        (6, 1, 0, True),
    ],
)
def test_user_can_be_removed_from_service_when_service_is_live_and_user_is_gov_user_with_manage_settings(
    sample_service,
    notify_db_session,
    num_admin_gov_users,
    num_admin_non_gov_users,
    num_non_admin_users,
    can_be_removed,
):
    admin_gov_users = [create_user() for i in range(num_admin_gov_users)]
    for user in admin_gov_users:
        create_permissions(user, sample_service, "manage_settings")

    admin_non_gov_users = [create_user(email=f"{i}@example.com") for i in range(num_admin_non_gov_users)]
    for user in admin_non_gov_users:
        create_permissions(user, sample_service, "manage_settings")

    non_admin_users = [create_user() for i in range(num_non_admin_users)]
    for user in non_admin_users:
        create_permissions(user, sample_service, "view_activity")

    sample_service.users = [*admin_gov_users, *admin_non_gov_users, *non_admin_users]
    notify_db_session.commit()

    assert user_can_be_removed_from_service(user=admin_gov_users[0], service=sample_service) is can_be_removed


def test_user_can_be_archived_if_they_do_not_belong_to_any_services(sample_user):
    assert sample_user.services == []
    assert user_can_be_archived(sample_user)


def test_user_can_be_archived_if_they_do_not_belong_to_any_active_services(sample_user, sample_service):
    sample_user.services = [sample_service]
    sample_service.active = False

    assert len(sample_user.services) == 1
    assert user_can_be_archived(sample_user)


def test_user_can_be_archived_if_the_other_service_members_are_gov_users_with_the_manage_settings_permission(
    sample_service,
):
    user_1 = create_user()
    user_2 = create_user()
    user_3 = create_user()

    sample_service.users = [user_1, user_2, user_3]

    create_permissions(user_1, sample_service, "manage_settings")
    create_permissions(user_2, sample_service, "manage_settings", "view_activity")
    create_permissions(user_3, sample_service, "manage_settings", "send_emails", "send_letters", "send_texts")

    assert len(sample_service.users) == 3
    assert user_can_be_archived(user_1)


def test_dao_archive_user_raises_error_if_user_cannot_be_archived(sample_user, mocker):
    mocker.patch("app.dao.users_dao.user_can_be_archived", return_value=False)

    with pytest.raises(InvalidRequest):
        dao_archive_user(sample_user.id)


def test_user_cannot_be_archived_if_they_belong_to_a_service_with_no_other_active_users(sample_service):
    active_user = create_user(email="1@gov.uk")
    pending_user = create_user(email="2@gov.uk", state="pending")
    inactive_user = create_user(email="3@gov.uk", state="inactive")

    sample_service.users = [active_user, pending_user, inactive_user]

    assert len(sample_service.users) == 3
    assert not user_can_be_archived(active_user)


def test_user_cannot_be_archived_if_the_other_service_members_do_not_have_the_manage_setting_permission(
    sample_service,
):
    active_user = create_user(email="1@gov.uk")
    pending_user = create_user(email="2@gov.uk")
    inactive_user = create_user(email="3@gov.uk")

    sample_service.users = [active_user, pending_user, inactive_user]

    create_permissions(active_user, sample_service, "manage_settings")
    create_permissions(pending_user, sample_service, "view_activity")
    create_permissions(inactive_user, sample_service, "send_emails", "send_letters", "send_texts")

    assert len(sample_service.users) == 3
    assert not user_can_be_archived(active_user)


def test_user_cannot_be_archived_if_there_are_not_enough_gov_users(sample_service, notify_db_session):
    gov_user = create_user(email="1@gov.uk")
    another_gov_user = create_user(email="2@gov.com")
    non_gov_user = create_user(email="3@gexample.com")

    sample_service.users = [gov_user, another_gov_user, non_gov_user]

    create_permissions(gov_user, sample_service, "manage_settings")
    create_permissions(another_gov_user, sample_service, "manage_settings")
    create_permissions(non_gov_user, sample_service, "manage_settings")
    notify_db_session.commit()

    assert len(sample_service.users) == 3
    assert not user_can_be_archived(gov_user)


def test_user_cannot_be_archived_unless_they_can_be_removed_from_every_service(sample_service, notify_db_session):
    user_to_archive = create_user(email="1@gov.uk")
    user_two = create_user(email="2@gov.uk")
    user_three = create_user(email="3@gov.uk")

    sample_service.users = [user_to_archive, user_two, user_three]

    create_permissions(user_to_archive, sample_service, "manage_settings")
    create_permissions(user_two, sample_service, "manage_settings", "view_activity")
    create_permissions(user_three, sample_service, "manage_settings", "send_emails", "send_letters", "send_texts")

    service_two = create_service(user_to_archive, "service two")
    service_two.users = [user_to_archive, user_two]
    create_permissions(user_two, service_two, "manage_settings", "view_activity")

    notify_db_session.commit()

    # user belongs to both services with "manage_settings" but is only allowed to be removed from one of
    # the services, the other doesn't have enough team members, so can't be archived
    assert len(sample_service.users) == 3
    assert len(service_two.users) == 2

    assert not user_can_be_archived(user_to_archive)


def test_get_users_for_research(notify_db_session):
    # users that don't get returned from function
    create_user(state="active", take_part_in_research=True, created_at=datetime(2024, 6, 30, 23, 59))
    create_user(state="active", take_part_in_research=True, created_at=datetime(2024, 8, 14))
    create_user(state="active", take_part_in_research=False, created_at=datetime(2024, 8, 1))
    create_user(state="inactive", take_part_in_research=True, created_at=datetime(2024, 8, 1))
    create_user(state="pending", take_part_in_research=True, created_at=datetime(2024, 8, 1))

    # users that do get returned from function
    returned_user_1 = create_user(state="active", take_part_in_research=True, created_at=datetime(2024, 8, 1))
    returned_user_2 = create_user(state="active", take_part_in_research=True, created_at=datetime(2024, 8, 5, 14))
    returned_user_3 = create_user(state="active", take_part_in_research=True, created_at=datetime(2024, 8, 13, 23, 59))

    users = get_users_for_research(date(2024, 7, 31), date(2024, 8, 14))

    assert len(users) == 3
    assert returned_user_1 in users
    assert returned_user_2 in users
    assert returned_user_3 in users


@pytest.mark.parametrize(
    "state, expected_count",
    [
        ("active", 2),  # Should return only active users
        ("pending", 1),  # Should return only pending users
        ("inactive", 1),  # Should return only pending users
        (None, 4),  # Should return all users regardless of state
    ],
)
def test_get_users_list_active_filter(notify_db_session, state, expected_count):
    create_user(state="active")
    create_user(state="inactive")
    create_user(state="pending")
    create_user(state="active")

    users = get_users_list(state=state)
    assert len(users) == expected_count


@pytest.mark.parametrize(
    "take_part_in_research, expected_count",
    [
        (True, 2),  # Should return only users opted into research
        (False, 1),  # Should return only users who didn't opt in
        (None, 3),  # Should return all users regardless of research opt-in
    ],
)
def test_get_users_list_research_filter(notify_db_session, take_part_in_research, expected_count):
    create_user(take_part_in_research=True)
    create_user(take_part_in_research=True)
    create_user(take_part_in_research=False)

    users = get_users_list(take_part_in_research=take_part_in_research)
    assert len(users) == expected_count


@pytest.mark.parametrize(
    "logged_in_start, logged_in_end, expected_count",
    [
        (
            parse_date_range("2024-08-01"),
            parse_date_range("2024-08-10", is_end=True),
            3,
        ),  # Users logged in within range
        (
            parse_date_range("2024-08-05"),
            parse_date_range("2024-08-05", is_end=True),
            1,
        ),  # Only users logged in on 8-5-2024
        (
            parse_date_range("2024-09-01"),
            parse_date_range("2024-09-10", is_end=True),
            0,
        ),  # No matching users
        (
            parse_date_range("2024-08-10"),
            parse_date_range("2024-08-10", is_end=True),
            1,
        ),  # Ensure inclusion of exact date
    ],
)
def test_get_users_list_logged_in_filter(notify_db_session, logged_in_start, logged_in_end, expected_count):
    create_user(logged_in_at=datetime(2024, 8, 1))
    create_user(logged_in_at=datetime(2024, 8, 5))
    create_user(logged_in_at=datetime(2024, 8, 10, 23, 59, 59))  # Edge case: logged in at the last second

    users = get_users_list(logged_in_start=logged_in_start, logged_in_end=logged_in_end)
    assert len(users) == expected_count


@pytest.mark.parametrize(
    "created_start, created_end, logged_in_start, logged_in_end, expected_count",
    [
        (
            date(2024, 8, 1),
            date(2024, 8, 10),
            None,
            None,
            3,
        ),  # Only created date fields
        (
            None,
            None,
            datetime(2024, 8, 1),
            datetime(2024, 8, 10),
            3,
        ),  # Only logged in fields
        (
            date(2024, 8, 1),
            date(2024, 8, 10),
            datetime(2024, 8, 5),
            datetime(2024, 8, 5),
            1,
        ),  # Both fields
        (date(2024, 9, 1), date(2024, 9, 10), None, None, 0),  # No matching users
    ],
)
def test_get_users_list_multiple_filters(
    notify_db_session,
    created_start,
    created_end,
    logged_in_start,
    logged_in_end,
    expected_count,
):
    create_user(
        state="active",
        created_at=datetime(2024, 8, 1),
        logged_in_at=datetime(2024, 8, 1),
    )
    create_user(
        state="active",
        created_at=datetime(2024, 8, 5),
        logged_in_at=datetime(2024, 8, 5),
    )
    create_user(
        state="active",
        created_at=datetime(2024, 8, 10),
        logged_in_at=datetime(2024, 8, 10),
    )

    users = get_users_list(
        created_start=created_start,
        created_end=created_end,
        logged_in_start=logged_in_start,
        logged_in_end=logged_in_end,
    )

    assert len(users) == expected_count


@pytest.mark.parametrize(
    "email_address",
    [
        "user@gov.uk",  # email address not belonging to an org
        "user@other.com",  # email address linked to an org
    ],
)
def test_is_gov_user(notify_db_session, email_address):
    create_organisation(domains=["other.com"])

    assert is_gov_user(email_address, dao_get_organisation_domains()) is True
