import collections.abc
import copy
import inspect
import json
import textwrap
import uuid
from collections import namedtuple
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import celery
import pytest
import requests_mock
from flask import current_app, url_for
from kombu.serialization import dumps
from sqlalchemy.orm.session import make_transient

from app import db
from app.config import QueueNames
from app.constants import (
    ALL_TYPE,
    EMAIL_TYPE,
    KEY_TYPE_NORMAL,
    KEY_TYPE_TEAM,
    KEY_TYPE_TEST,
    LETTER_TYPE,
    NOTIFICATION_REQUEST_REPORT_FAILED,
    REPORT_REQUEST_IN_PROGRESS,
    REPORT_REQUEST_NOTIFICATIONS,
    SERVICE_PERMISSION_TYPES,
    SMS_TYPE,
)
from app.dao.api_key_dao import save_model_api_key
from app.dao.invited_user_dao import save_invited_user
from app.dao.jobs_dao import dao_create_job
from app.dao.notifications_dao import dao_create_notification
from app.dao.organisation_dao import dao_create_organisation
from app.dao.report_requests_dao import dao_create_report_request
from app.dao.services_dao import dao_add_user_to_service, dao_create_service
from app.dao.templates_dao import dao_create_template
from app.dao.users_dao import create_secret_code, create_user_code
from app.history_meta import create_history
from app.models import (
    ApiKey,
    InboundSmsHistory,
    InvitedUser,
    Job,
    Notification,
    NotificationHistory,
    Organisation,
    Permission,
    ProviderDetails,
    ProviderDetailsHistory,
    ReportRequest,
    Service,
    ServiceEmailReplyTo,
    ServiceGuestList,
    Template,
    TemplateHistory,
)
from tests import (
    create_admin_authorization_header,
    create_functional_tests_authorization_header,
    create_service_authorization_header,
)
from tests.app.db import (
    create_api_key,
    create_email_branding,
    create_inbound_number,
    create_invited_org_user,
    create_job,
    create_letter_branding,
    create_letter_rate,
    create_notification,
    create_rate,
    create_service,
    create_template,
    create_template_email_file,
    create_user,
)


@pytest.yield_fixture
def rmock():
    with requests_mock.mock() as rmock:
        yield rmock


@pytest.fixture(scope="function")
def service_factory(sample_user):
    class ServiceFactory:
        def get(self, service_name, user=None, template_type=None):
            if not user:
                user = sample_user

            service = create_service(
                service_name=service_name,
                service_permissions=None,
                user=user,
                check_if_service_exists=True,
            )
            if template_type == "email":
                create_template(
                    service,
                    template_name="Template Name",
                    template_type=template_type,
                    subject=service.email_sender_local_part,
                )
            else:
                create_template(
                    service,
                    template_name="Template Name",
                    template_type="sms",
                )
            return service

    return ServiceFactory()


@pytest.fixture(scope="function")
def sample_user(notify_db_session):
    return create_user(email="notify@digital.cabinet-office.gov.uk")


@pytest.fixture(scope="function")
def notify_user(notify_db_session):
    return create_user(
        email="notify-service-user@digital.cabinet-office.gov.uk", id_=current_app.config["NOTIFY_USER_ID"]
    )


def create_code(notify_db_session, code_type):
    code = create_secret_code()
    usr = create_user()
    return create_user_code(usr, code, code_type), code


@pytest.fixture(scope="function")
def sample_sms_code(notify_db_session):
    code, txt_code = create_code(notify_db_session, code_type="sms")
    code.txt_code = txt_code
    return code


@pytest.fixture(scope="function")
def sample_service(sample_user):
    service_name = "Sample service"

    data = {
        "name": service_name,
        "email_message_limit": 1000,
        "sms_message_limit": 1000,
        "letter_message_limit": 1000,
        "restricted": False,
        "created_by": sample_user,
        "crown": True,
    }
    service = Service.query.filter_by(name=service_name).first()
    if not service:
        service = Service(**data)
        dao_create_service(service, sample_user, service_permissions=None)
    else:
        if sample_user not in service.users:
            dao_add_user_to_service(service, sample_user)

    return service


@pytest.fixture(scope="function")
def sample_restricted_service(sample_user):
    service_name = "Trial service"

    data = {
        "name": service_name,
        "email_message_limit": 1000,
        "sms_message_limit": 1000,
        "letter_message_limit": 1000,
        "restricted": True,
        "created_by": sample_user,
        "crown": True,
    }
    service = Service.query.filter_by(name=service_name).first()
    if not service:
        service = Service(**data)
        dao_create_service(service, sample_user, service_permissions=None)
    else:
        if sample_user not in service.users:
            dao_add_user_to_service(service, sample_user)

    return service


@pytest.fixture(scope="function")
def sample_service_with_email_branding(sample_service):
    sample_service.email_branding = create_email_branding(id=uuid.uuid4())
    return sample_service


@pytest.fixture(scope="function", name="sample_service_full_permissions")
def _sample_service_full_permissions(notify_db_session):
    service = create_service(
        service_name="sample service full permissions",
        service_permissions=set(SERVICE_PERMISSION_TYPES),
        check_if_service_exists=True,
    )
    create_inbound_number("12345", service_id=service.id)
    return service


@pytest.fixture(scope="function")
def sample_template(sample_user):
    # This will be the same service as the one returned by the sample_service fixture as we look for a
    # service with the same name - "Sample service" - before creating a new one.
    service = create_service(service_permissions=[EMAIL_TYPE, SMS_TYPE], check_if_service_exists=True)

    data = {
        "name": "Template Name",
        "template_type": "sms",
        "content": "This is a template:\nwith a newline",
        "service": service,
        "created_by": sample_user,
        "archived": False,
        "hidden": False,
    }
    template = Template(**data)
    dao_create_template(template)

    return template


@pytest.fixture
def sample_sms_template(sample_template):
    return sample_template


@pytest.fixture(scope="function")
def sample_template_with_placeholders(sample_service):
    # deliberate space and title case in placeholder
    return create_template(sample_service, content="Hello (( Name))\nYour thing is due soon")


@pytest.fixture(scope="function")
def sample_sms_template_with_html(sample_service):
    # deliberate space and title case in placeholder
    return create_template(sample_service, content="Hello (( Name))\nHere is <em>some HTML</em> & entities")


@pytest.fixture(scope="function")
def sample_email_template(sample_user):
    template_id = "c8348bc6-e43c-465c-8468-1cd693366f4e"
    service = create_service(user=sample_user, service_permissions=[EMAIL_TYPE, SMS_TYPE], check_if_service_exists=True)
    data = {
        "id": template_id,
        "name": "Email Template Name",
        "template_type": EMAIL_TYPE,
        "has_unsubscribe_link": False,
        "content": "This is a template",
        "service": service,
        "created_by": sample_user,
        "subject": "Email Subject",
    }
    template = Template.query.get(template_id)
    if not template:
        template = Template(**data)
        dao_create_template(template)
    return template


@pytest.fixture
def sample_letter_template(sample_service_full_permissions):
    return create_template(sample_service_full_permissions, template_type=LETTER_TYPE, postage="second")


@pytest.fixture
def sample_trial_letter_template(sample_service_full_permissions):
    sample_service_full_permissions.restricted = True
    return create_template(sample_service_full_permissions, template_type=LETTER_TYPE)


@pytest.fixture(scope="function")
def sample_email_template_with_placeholders(sample_service):
    return create_template(
        sample_service,
        template_type=EMAIL_TYPE,
        subject="((name))",
        content="Hello ((name))\nThis is an email from GOV.UK",
    )


@pytest.fixture(scope="function")
def sample_email_template_with_distinct_placeholders(sample_service):
    return create_template(
        sample_service,
        template_type=EMAIL_TYPE,
        subject="Please confirm your registration",
        content="Hello ((First_Name))\nPlease confirm your registration on [Pigeons' Affair Bureau website](((link)))",
    )


@pytest.fixture(scope="function")
def sample_email_template_with_email_file_placeholders(sample_service):
    content = """
    Dear ((name)),

    Here is your invitation:
    ((invitation.pdf))

    And here is the form to bring to the appointment:
    ((form.pdf))
    """
    return create_template(
        sample_service,
        template_type=EMAIL_TYPE,
        subject="Your appointment invitation",
        content=content,
    )


@pytest.fixture(scope="function")
def sample_email_template_with_html(sample_service):
    return create_template(
        sample_service,
        template_type=EMAIL_TYPE,
        subject="((name)) <em>some HTML</em>",
        content="Hello ((name))\nThis is an email from GOV.UK with <em>some HTML</em>",
    )


@pytest.fixture(scope="function")
def sample_template_email_file_not_pending(sample_email_template):
    return create_template_email_file(
        template_id=sample_email_template.id, created_by_id=sample_email_template.created_by_id
    )


@pytest.fixture(scope="function")
def sample_template_email_file_pending(sample_email_template):
    return create_template_email_file(
        template_id=sample_email_template.id, created_by_id=sample_email_template.created_by_id, pending=True
    )


@pytest.fixture(scope="function")
def sample_email_template_with_template_email_files(sample_email_template_with_email_file_placeholders):
    template = sample_email_template_with_email_file_placeholders
    create_template_email_file(
        template_id=template.id,
        created_by_id=template.created_by_id,
        filename="invitation.pdf",
        validate_users_email=True,
        retention_period=26,
        pending=False,
    )

    create_template_email_file(
        template_id=template.id,
        created_by_id=template.created_by_id,
        filename="form.pdf",
        validate_users_email=True,
        retention_period=26,
        pending=False,
    )

    return template


@pytest.fixture(scope="function")
def sample_api_key(notify_db_session):
    service = create_service(check_if_service_exists=True)
    data = {"service": service, "name": uuid.uuid4(), "created_by": service.created_by, "key_type": KEY_TYPE_NORMAL}
    api_key = ApiKey(**data)
    save_model_api_key(api_key)
    return api_key


@pytest.fixture(scope="function")
def sample_test_api_key(sample_api_key):
    service = create_service(check_if_service_exists=True)

    return create_api_key(service, key_type=KEY_TYPE_TEST)


@pytest.fixture(scope="function")
def sample_team_api_key(sample_api_key):
    service = create_service(check_if_service_exists=True)

    return create_api_key(service, key_type=KEY_TYPE_TEAM)


@pytest.fixture(scope="function")
def sample_job(notify_db_session):
    service = create_service(check_if_service_exists=True)
    template = create_template(service=service)
    data = {
        "id": uuid.uuid4(),
        "service_id": service.id,
        "service": service,
        "template_id": template.id,
        "template_version": template.version,
        "original_file_name": "some.csv",
        "notification_count": 1,
        "created_at": datetime.utcnow(),
        "created_by": service.created_by,
        "job_status": "pending",
        "scheduled_for": None,
        "processing_started": None,
        "archived": False,
    }
    job = Job(**data)
    dao_create_job(job)
    return job


@pytest.fixture(scope="function")
def sample_job_with_placeholdered_template(
    sample_job,
    sample_template_with_placeholders,
):
    sample_job.template = sample_template_with_placeholders

    return sample_job


@pytest.fixture(scope="function")
def sample_scheduled_job(sample_template_with_placeholders):
    return create_job(
        sample_template_with_placeholders,
        job_status="scheduled",
        scheduled_for=(datetime.utcnow() + timedelta(minutes=60)).isoformat(),
    )


@pytest.fixture
def sample_letter_job(sample_letter_template):
    service = sample_letter_template.service
    data = {
        "id": uuid.uuid4(),
        "service_id": service.id,
        "service": service,
        "template_id": sample_letter_template.id,
        "template_version": sample_letter_template.version,
        "original_file_name": "some.csv",
        "notification_count": 1,
        "created_at": datetime.utcnow(),
        "created_by": service.created_by,
    }
    job = Job(**data)
    dao_create_job(job)
    return job


@pytest.fixture(scope="function")
def sample_notification_with_job(notify_db_session):
    service = create_service(check_if_service_exists=True)
    template = create_template(service=service)
    job = create_job(template=template)
    return create_notification(
        template=template,
        job=job,
        job_row_number=None,
        to_field=None,
        status="created",
        reference=None,
        created_at=None,
        sent_at=None,
        billable_units=1,
        personalisation=None,
        api_key=None,
        key_type=KEY_TYPE_NORMAL,
    )


@pytest.fixture(scope="function")
def sample_notification(notify_db_session):
    created_at = datetime.utcnow()
    service = create_service(check_if_service_exists=True)
    template = create_template(service=service)

    api_key = ApiKey.query.filter(ApiKey.service == template.service, ApiKey.key_type == KEY_TYPE_NORMAL).first()
    if not api_key:
        api_key = create_api_key(template.service, key_type=KEY_TYPE_NORMAL)

    notification_id = uuid.uuid4()
    to = "+447700900855"

    data = {
        "id": notification_id,
        "to": to,
        "job_id": None,
        "job": None,
        "service_id": service.id,
        "service": service,
        "template_id": template.id,
        "template_version": template.version,
        "status": "created",
        "reference": None,
        "created_at": created_at,
        "sent_at": None,
        "billable_units": 1,
        "personalisation": None,
        "notification_type": template.template_type,
        "api_key": api_key,
        "api_key_id": api_key and api_key.id,
        "key_type": api_key.key_type,
        "sent_by": None,
        "updated_at": None,
        "client_reference": None,
        "rate_multiplier": 1.0,
        "normalised_to": None,
        "postage": None,
    }

    notification = Notification(**data)
    dao_create_notification(notification)

    return notification


@pytest.fixture
def sample_letter_notification(sample_letter_template):
    address = {
        "address_line_1": "A1",
        "address_line_2": "A2",
        "address_line_3": "A3",
        "address_line_4": "A4",
        "address_line_5": "A5",
        "address_line_6": "A6",
        "postcode": "A_POST",
    }
    return create_notification(sample_letter_template, reference="foo", personalisation=address)


@pytest.fixture(scope="function")
def sample_email_notification(notify_db_session):
    created_at = datetime.utcnow()
    service = create_service(check_if_service_exists=True)
    template = create_template(service, template_type=EMAIL_TYPE)
    job = create_job(template)

    notification_id = uuid.uuid4()

    to = "foo@bar.com"

    data = {
        "id": notification_id,
        "to": to,
        "job_id": job.id,
        "job": job,
        "service_id": service.id,
        "service": service,
        "template_id": template.id,
        "template_version": template.version,
        "status": "created",
        "reference": None,
        "created_at": created_at,
        "billable_units": 0,
        "personalisation": None,
        "notification_type": template.template_type,
        "unsubscribe_link": None,
        "api_key_id": None,
        "key_type": KEY_TYPE_NORMAL,
        "job_row_number": 1,
    }
    notification = Notification(**data)
    dao_create_notification(notification)
    return notification


@pytest.fixture(scope="function")
def sample_notification_history(notify_db_session, sample_template):
    created_at = datetime.utcnow()
    sent_at = datetime.utcnow()
    notification_type = sample_template.template_type
    api_key = create_api_key(sample_template.service, key_type=KEY_TYPE_NORMAL)

    notification_history = NotificationHistory(
        id=uuid.uuid4(),
        service=sample_template.service,
        template_id=sample_template.id,
        template_version=sample_template.version,
        status="created",
        created_at=created_at,
        notification_type=notification_type,
        key_type=KEY_TYPE_NORMAL,
        api_key=api_key,
        api_key_id=api_key and api_key.id,
        sent_at=sent_at,
    )
    notify_db_session.add(notification_history)
    notify_db_session.commit()

    return notification_history


@pytest.fixture(scope="function")
def sample_invited_user(notify_db_session):
    service = create_service(check_if_service_exists=True)
    to_email_address = "invited_user@digital.gov.uk"

    from_user = service.users[0]

    data = {
        "service": service,
        "email_address": to_email_address,
        "from_user": from_user,
        "permissions": "send_messages,manage_service,manage_api_keys",
        "folder_permissions": ["folder_1_id", "folder_2_id"],
    }
    invited_user = InvitedUser(**data)
    save_invited_user(invited_user)
    return invited_user


@pytest.fixture(scope="function")
def sample_invited_org_user(sample_user, sample_organisation):
    return create_invited_org_user(sample_organisation, sample_user)


@pytest.fixture(scope="function")
def sample_user_service_permission(sample_user):
    service = create_service(user=sample_user, check_if_service_exists=True)
    permission = "manage_settings"

    data = {"user": sample_user, "service": service, "permission": permission}
    p_model = Permission.query.filter_by(user=sample_user, service=service, permission=permission).first()
    if not p_model:
        p_model = Permission(**data)
        db.session.add(p_model)
        db.session.commit()
    return p_model


@pytest.fixture(scope="function")
def fake_uuid():
    return "6ce466d0-fd6a-11e5-82f5-e0accb9d11a6"


@pytest.fixture(scope="function")
def mmg_provider():
    return ProviderDetails.query.filter_by(identifier="mmg").one()


@pytest.fixture(scope="function")
def sms_code_template(notify_service):
    return create_custom_template(
        service=notify_service,
        user=notify_service.users[0],
        template_config_name="SMS_CODE_TEMPLATE_ID",
        content="((verify_code))",
        template_type="sms",
    )


@pytest.fixture(scope="function")
def email_2fa_code_template(notify_service):
    return create_custom_template(
        service=notify_service,
        user=notify_service.users[0],
        template_config_name="EMAIL_2FA_TEMPLATE_ID",
        content=("Hi ((name)),To sign in to GOV.​UK Notify please open this link:((url))"),
        subject="Sign in to GOV.UK Notify",
        template_type="email",
    )


@pytest.fixture(scope="function")
def email_verification_template(notify_service):
    return create_custom_template(
        service=notify_service,
        user=notify_service.users[0],
        template_config_name="NEW_USER_EMAIL_VERIFICATION_TEMPLATE_ID",
        content="((user_name)) use ((url)) to complete registration",
        template_type="email",
    )


@pytest.fixture(scope="function")
def invitation_email_template(notify_service):
    content = ("((user_name)) is invited to Notify by ((service_name)) ((url)) to complete registration",)
    return create_custom_template(
        service=notify_service,
        user=notify_service.users[0],
        template_config_name="INVITATION_EMAIL_TEMPLATE_ID",
        content=content,
        subject="Invitation to ((service_name))",
        template_type="email",
    )


@pytest.fixture(scope="function")
def org_invite_email_template(notify_service):
    return create_custom_template(
        service=notify_service,
        user=notify_service.users[0],
        template_config_name="ORGANISATION_INVITATION_EMAIL_TEMPLATE_ID",
        content="((user_name)) ((organisation_name)) ((url))",
        subject="Invitation to ((organisation_name))",
        template_type="email",
    )


@pytest.fixture(scope="function")
def request_invite_email_template(notify_service):
    return create_custom_template(
        service=notify_service,
        user=notify_service.users[0],
        template_config_name="REQUEST_INVITE_TO_SERVICE_TEMPLATE_ID",
        content="((user_name)) ((organisation_name)) ((url))",
        subject="((requester_name)) wants to join your GOV.UK Notify service",
        template_type="email",
    )


@pytest.fixture(scope="function")
def receipt_for_request_invite_email_template(notify_service):
    return create_custom_template(
        service=notify_service,
        user=notify_service.users[0],
        template_config_name="RECEIPT_FOR_REQUEST_INVITE_TO_SERVICE_TEMPLATE_ID",
        content="((name)) ((requester_name)) ((service_name)) ((reason)) ((url)) ((requester_email))",
        subject="",
        template_type="email",
    )


@pytest.fixture(scope="function")
def password_reset_email_template(notify_service):
    return create_custom_template(
        service=notify_service,
        user=notify_service.users[0],
        template_config_name="PASSWORD_RESET_TEMPLATE_ID",
        content="((user_name)) you can reset password by clicking ((url))",
        subject="Reset your password",
        template_type="email",
    )


@pytest.fixture(scope="function")
def verify_reply_to_address_email_template(notify_service):
    return create_custom_template(
        service=notify_service,
        user=notify_service.users[0],
        template_config_name="REPLY_TO_EMAIL_ADDRESS_VERIFICATION_TEMPLATE_ID",
        content="Hi,This address has been provided as the reply-to email address so we are verifying if it's working",
        subject="Your GOV.UK Notify reply-to email address",
        template_type="email",
    )


@pytest.fixture(scope="function")
def team_member_email_edit_template(notify_service):
    return create_custom_template(
        service=notify_service,
        user=notify_service.users[0],
        template_config_name="TEAM_MEMBER_EDIT_EMAIL_TEMPLATE_ID",
        content="Hi ((name)) ((servicemanagername)) changed your email to ((email address))",
        subject="Your GOV.UK Notify email address has changed",
        template_type="email",
    )


@pytest.fixture(scope="function")
def team_member_mobile_edit_template(notify_service):
    return create_custom_template(
        service=notify_service,
        user=notify_service.users[0],
        template_config_name="TEAM_MEMBER_EDIT_MOBILE_TEMPLATE_ID",
        content="Your mobile number was changed by ((servicemanagername)).",
        template_type="sms",
    )


@pytest.fixture(scope="function")
def already_registered_template(notify_service):
    content = """Sign in here: ((signin_url)) If you’ve forgotten your password,
                          you can reset it here: ((forgot_password_url)) feedback:((feedback_url))"""
    return create_custom_template(
        service=notify_service,
        user=notify_service.users[0],
        template_config_name="ALREADY_REGISTERED_EMAIL_TEMPLATE_ID",
        content=content,
        template_type="email",
    )


@pytest.fixture(scope="function")
def change_email_confirmation_template(notify_service):
    content = """Hi ((name)),
              Click this link to confirm your new email address:
              ((url))
              If you didn’t try to change the email address for your GOV.UK Notify account, let us know here:
              ((feedback_url))"""
    template = create_custom_template(
        service=notify_service,
        user=notify_service.users[0],
        template_config_name="CHANGE_EMAIL_CONFIRMATION_TEMPLATE_ID",
        content=content,
        template_type="email",
    )
    return template


@pytest.fixture(scope="function")
def mou_signed_templates(notify_service):
    import importlib

    alembic_script = importlib.import_module("migrations.versions.0298_add_mou_signed_receipt")

    return {
        config_name: create_custom_template(
            notify_service,
            notify_service.users[0],
            config_name,
            "email",
            content="\n".join(
                next(x for x in alembic_script.templates if x["id"] == current_app.config[config_name])["content_lines"]
            ),
        )
        for config_name in [
            "MOU_SIGNER_RECEIPT_TEMPLATE_ID",
            "MOU_SIGNED_ON_BEHALF_SIGNER_RECEIPT_TEMPLATE_ID",
            "MOU_SIGNED_ON_BEHALF_ON_BEHALF_RECEIPT_TEMPLATE_ID",
        ]
    }


def create_custom_template(service, user, template_config_name, template_type, content="", subject=None):
    template = Template.query.get(current_app.config[template_config_name])
    if not template:
        data = {
            "id": current_app.config[template_config_name],
            "name": template_config_name,
            "template_type": template_type,
            "content": content,
            "service": service,
            "created_by": user,
            "subject": subject,
            "archived": False,
        }
        template = Template(**data)
        db.session.add(template)
        db.session.add(create_history(template, TemplateHistory))
        db.session.commit()
    return template


@pytest.fixture(scope="function")
def letter_volumes_email_template(notify_service):
    email_template_content = "\n".join(
        [
            "((total_volume)) letters (((total_sheets)) sheets) sent via Notify are coming in today''s batch. These include: ",  # noqa
            "",
            "((first_class_volume)) first class letters (((first_class_sheets)) sheets).",
            "((second_class_volume)) second class letters (((second_class_sheets)) sheets).",
            "((economy_mail_volume)) economy mail letters (((economy_mail_sheets)) sheets).",
            "((international_volume)) international letters (((international_sheets)) sheets).",
            "",
            "Thanks",
            "",
            "GOV.​UK Notify team",
            "https://www.gov.uk/notify",
        ]
    )

    return create_custom_template(
        service=notify_service,
        user=notify_service.users[0],
        template_config_name="LETTERS_VOLUME_EMAIL_TEMPLATE_ID",
        content=email_template_content,
        subject="Notify letter volume for ((date)): ((total_volume)) letters, ((total_sheets)) sheets",
        template_type="email",
    )


@pytest.fixture(scope="function")
def organisation_has_new_go_live_request_template(notify_service):
    template_content = textwrap.dedent(
        """\
        Hi ((name))

        ((requester_name)) has requested for ‘((service_name))’ to be made live.

        # To approve or reject this request

        Review this request at: ((make_service_live_link))

        # If you have any questions

        To ask ((requester_name)) about their service reply to this email orcontact them directly at
        ((requester_email_address))

        ***

        You are receiving this email because you are a team member of ((organisation_name)) on GOV.UK Notify.

        If you need help with this request or anything else, get in touch via our support page at ((support_page_link))

        Thanks,
        GOV.​UK Notify team

        https://www.gov.uk/notify
        """
    )

    return create_custom_template(
        service=notify_service,
        user=notify_service.users[0],
        template_config_name="GO_LIVE_NEW_REQUEST_FOR_ORG_APPROVERS_TEMPLATE_ID",
        content=template_content,
        subject="Request to go live: ((service_name))",
        template_type="email",
    )


@pytest.fixture(scope="function")
def organisation_has_new_go_live_request_requester_receipt_template(notify_service):
    template_content = textwrap.dedent(
        """\
        Hi ((name))

        You have sent a request to go live for a GOV.​UK Notify service called ‘((service_name))’.

        Your request was sent to the following members of ((organisation_name)):

        ((organisation_team_member_names))

        If you do not receive an update about your request in the next 2 working days,
        please reply to this email and let us know.

        Thanks

        GOV.​UK Notify team
        https://www.gov.uk/notify
        """
    )

    return create_custom_template(
        service=notify_service,
        user=notify_service.users[0],
        template_config_name="GO_LIVE_NEW_REQUEST_FOR_ORG_REQUESTER_TEMPLATE_ID",
        content=template_content,
        subject="Your request to go live",
        template_type="email",
    )


@pytest.fixture(scope="function")
def organisation_next_steps_for_go_live_request_template(notify_service):
    template_content = textwrap.dedent(
        """\
        ((body))
        """
    )

    return create_custom_template(
        service=notify_service,
        user=notify_service.users[0],
        template_config_name="GO_LIVE_REQUEST_NEXT_STEPS_FOR_ORG_USER_TEMPLATE_ID",
        content=template_content,
        subject="Request to go live: ((service_name))",
        template_type="email",
    )


@pytest.fixture(scope="function")
def organisation_reject_go_live_request_template(notify_service):
    template_content = textwrap.dedent(
        """\
        Hi ((name))

        # Your request to go live was rejected

        You sent a request to go live for a GOV.UK Notify service called ‘((service_name))’.

        ((organisation_team_member_name)) at ((organisation_name)) rejected the request for the following reason:

        ((reason))

        If you have any questions, you can email ((organisation_team_member_name)) at ((organisation_team_member_email))

        Thanks

        GOV.​UK Notify team
        https://www.gov.uk/notify
        """
    )

    return create_custom_template(
        service=notify_service,
        user=notify_service.users[0],
        template_config_name="GO_LIVE_REQUEST_REJECTED_BY_ORG_USER_TEMPLATE_ID",
        content=template_content,
        subject="Your request to go live has been rejected",
        template_type="email",
    )


@pytest.fixture(scope="function")
def user_research_email_for_new_users_template(notify_service):
    template_content = textwrap.dedent(
        """\
        Hi ((name))
        # How easy was it to start using GOV.UK Notify?

        Please take 30 seconds to let us know:

        https://surveys.publishing.service.gov.uk/s/notify-getting-started/

        If you want to, you can tell us more about your experiences so far – from creating an account to setting up your first service.

        We’ll read every piece of feedback we get, and your insights will help us to make GOV.UK Notify better for everyone.

        Kind regards
        GOV.UK Notify

        ---

        If you do not want to take part in user research, you can [unsubscribe from these emails](https://www.notifications.service.gov.uk/your-account/take-part-in-user-research).
        """  # noqa
    )

    return create_custom_template(
        service=notify_service,
        user=notify_service.users[0],
        template_config_name="USER_RESEARCH_EMAIL_FOR_NEW_USERS_TEMPLATE_ID",
        content=template_content,
        subject="How easy was it to start using GOV.UK Notify?",
        template_type="email",
    )


@pytest.fixture(scope="function")
def manage_settings_quarterly_review_template(notify_service):
    template_content = textwrap.dedent(
        """\
        Hi ((name))

        # It’s time to check your team members

        You have the ‘manage settings, team and usage’ permission for the following GOV.UK Notify service(s):

        ^ ((service names))

        This means you’re responsible for keeping your team members up to date.

        ## What you need to do

        1. Sign in to GOV.UK Notify before ((date)).
        1. Go to the ‘Team members’ page for each of your services.
        1. Remove any team members who should no longer have access to your service.
        1. Check and update the details for team members with the ‘manage settings’ permission.

        Team members with the ‘manage settings’ permission must sign in at least once every 12 months.

        ## If you do not sign in by ((date))

        We will send you a reminder email.

        If you do not keep your team members up to date:

        * your service(s) could become a security risk
        * your team members may lose access to their Notify account
        * you will be in breach of our [terms of use](https://www.notifications.service.gov.uk/terms-of-use)

        ## If you have left your service(s)

        Please ask a team member with the ‘manage settings’ permission to remove you.

        Kind regards

        GOV.​UK Notify
        https://www.gov.uk/notify

        ---

        We sent you this email because you have a GOV.​UK Notify account.

        You cannot unsubscribe from emails like this one.

        [Contact us](https://www.notifications.service.gov.uk/support) if you need to delete your account.
        """
    )

    return create_custom_template(
        service=notify_service,
        user=notify_service.users[0],
        template_config_name="MANAGE_SETTINGS_QUARTERLY_REVIEW_TEMPLATE_ID",
        content=template_content,
        subject="You need to sign in and check your team members",
        template_type="email",
    )


@pytest.fixture(scope="function")
def service_join_request_approved_template(notify_service):
    content = (
        """
             Hi ((requester_name))
            ((approver_name)) has approved your request to join the following GOV.UK Notify service:
            ^[((service_name))](((dashboard_url)))
            Sign in to GOV.UK Notify to get started.
            Thanks
            GOV.​UK Notify
            https://www.gov.uk/notify
        """,
    )
    return create_custom_template(
        service=notify_service,
        user=notify_service.users[0],
        template_config_name="SERVICE_JOIN_REQUEST_APPROVED_TEMPLATE_ID",
        content=content,
        subject="((approver_name)) has approved your request",
        template_type="email",
    )


@pytest.fixture
def managing_your_service_template(notify_service):
    content = """
        Hi ((name))

        This email contains important information about GOV.UK Notify:

        * keep it somewhere you can find it
        * do not share it outside your team

        # Managing your GOV.UK Notify service

        We sent you this email because you have the ‘manage settings, team and usage’ permission
        for the following service:

        ^((service name))

        ---

        Kind regards

        GOV.​UK Notify
        https://www.gov.uk/notify
    """
    return create_custom_template(
        service=notify_service,
        user=notify_service.users[0],
        template_config_name="MANAGING_YOUR_SERVICE_TEMPLATE_ID",
        content=content,
        subject="((approver_name)) has approved your request",
        template_type="email",
    )


@pytest.fixture
def notify_service(notify_db_session, sample_user):
    service = Service.query.get(current_app.config["NOTIFY_SERVICE_ID"])
    if not service:
        service = Service(
            id=current_app.config["NOTIFY_SERVICE_ID"],
            name="Notify Service",
            email_message_limit=1000,
            sms_message_limit=1000,
            letter_message_limit=1000,
            restricted=False,
            created_by=sample_user,
            prefix_sms=False,
        )
        dao_create_service(service=service, user=sample_user)

        data = {
            "service": service,
            "email_address": "notify@gov.uk",
            "is_default": True,
        }
        reply_to = ServiceEmailReplyTo(**data)

        notify_db_session.add(reply_to)
        notify_db_session.commit()

    return service


@pytest.fixture(scope="function")
def sample_service_guest_list(notify_db_session):
    service = create_service(check_if_service_exists=True)
    guest_list_user = ServiceGuestList.from_string(service.id, EMAIL_TYPE, "guest_list_user@digital.gov.uk")

    notify_db_session.add(guest_list_user)
    notify_db_session.commit()
    return guest_list_user


@pytest.fixture
def sample_inbound_numbers(sample_service):
    service = create_service(service_name="sample service 2", check_if_service_exists=True)
    inbound_numbers = []
    inbound_numbers.append(create_inbound_number(number="1", provider="mmg"))
    inbound_numbers.append(create_inbound_number(number="2", provider="mmg", active=False, service_id=service.id))
    inbound_numbers.append(create_inbound_number(number="3", provider="firetext", service_id=sample_service.id))
    return inbound_numbers


@pytest.fixture
def sample_inbound_sms_history(notify_db_session, sample_service):
    inbound_sms = InboundSmsHistory(
        id=uuid.uuid4(),
        created_at=datetime.utcnow(),
        service_id=sample_service.id,
        notify_number="3",
        provider_date=datetime.utcnow(),
        provider_reference="reference-id",
        provider="firetext",
    )
    notify_db_session.add(inbound_sms)
    notify_db_session.commit()
    return inbound_sms


@pytest.fixture
def sample_organisation(notify_db_session):
    org = Organisation(name="sample organisation")
    dao_create_organisation(org)
    return org


@pytest.fixture
def sms_rate(notify_db_session):
    return create_rate(start_date=datetime.now(UTC) - timedelta(days=1), value=0.0227, notification_type="sms")


@pytest.fixture
def letter_rate(notify_db_session):
    return create_letter_rate(
        start_date=datetime.now(UTC) - timedelta(days=1), rate=0.54, post_class="second", sheet_count=1
    )


@pytest.fixture
def nhs_email_branding(notify_db_session):
    # we wipe email_branding table in test db between the tests, so we have to recreate this branding
    # that is normally present on all environments and applied through migration
    nhs_email_branding_id = current_app.config["NHS_EMAIL_BRANDING_ID"]

    return create_email_branding(
        id=nhs_email_branding_id, logo="1ac6f483-3105-4c9e-9017-dd7fb2752c44-nhs-blue_x2.png", name="NHS"
    )


@pytest.fixture
def nhs_letter_branding(notify_db_session):
    # We wipe the letter_branding table between tests, so we have to recreate this branding
    # that is normally always present
    return create_letter_branding(
        id=current_app.config["NHS_LETTER_BRANDING_ID"],
        name="NHS",
        filename="nhs",
    )


@pytest.fixture
def restore_provider_details(notify_db_session):
    """
    We view ProviderDetails as a static in notify_db_session, since we don't modify it... except we do, we updated
    priority. This fixture is designed to be used in tests that will knowingly touch provider details, to restore them
    to previous state.

    Note: This doesn't technically require notify_db_session (only notify_db), but kept as a requirement to encourage
    good usage - if you're modifying ProviderDetails' state then it's good to clear down the rest of the DB too
    """
    existing_provider_details = ProviderDetails.query.all()
    existing_provider_details_history = ProviderDetailsHistory.query.all()
    # make transient removes the objects from the session - since we'll want to delete them later
    for epd in existing_provider_details:
        make_transient(epd)
    for epdh in existing_provider_details_history:
        make_transient(epdh)

    yield

    # also delete these as they depend on provider_details
    ProviderDetails.query.delete()
    ProviderDetailsHistory.query.delete()
    notify_db_session.commit()
    notify_db_session.add_all(existing_provider_details)
    notify_db_session.add_all(existing_provider_details_history)
    notify_db_session.commit()


@pytest.fixture
def admin_request(client):
    class AdminRequest:
        app = client.application

        @staticmethod
        def get(endpoint, _expected_status=200, **endpoint_kwargs):
            resp = client.get(
                url_for(endpoint, **(endpoint_kwargs or {})), headers=[create_admin_authorization_header()]
            )
            json_resp = resp.json
            assert resp.status_code == _expected_status
            return json_resp

        @staticmethod
        def post(endpoint, _data=None, _expected_status=200, **endpoint_kwargs):
            resp = client.post(
                url_for(endpoint, **(endpoint_kwargs or {})),
                data=json.dumps(_data),
                headers=[("Content-Type", "application/json"), create_admin_authorization_header()],
            )
            if resp.get_data():
                json_resp = resp.json
            else:
                json_resp = None
            assert resp.status_code == _expected_status
            return json_resp

        @staticmethod
        def delete(endpoint, _expected_status=204, **endpoint_kwargs):
            resp = client.delete(
                url_for(endpoint, **(endpoint_kwargs or {})), headers=[create_admin_authorization_header()]
            )
            if resp.get_data():
                json_resp = resp.json
            else:
                json_resp = None
            assert resp.status_code == _expected_status, json_resp
            return json_resp

    return AdminRequest


@pytest.fixture
def functional_tests_request(client):
    class FunctionalTestsRequest:
        app = client.application

        @staticmethod
        def put(endpoint, _data=None, _expected_status=200, **endpoint_kwargs):
            resp = client.put(
                url_for(endpoint, **(endpoint_kwargs or {})),
                data=json.dumps(_data),
                headers=[("Content-Type", "application/json"), create_functional_tests_authorization_header()],
            )
            if resp.get_data():
                json_resp = resp.json
            else:
                json_resp = None
            assert resp.status_code == _expected_status
            return json_resp

    return FunctionalTestsRequest


@pytest.fixture
def api_client_request(client, notify_user):
    """
    For v2 endpoints. Same as admin_request, except all functions take a required service_id and an optional
    _api_key_type field.
    """

    # save us having to convert UUIDs to strings in test data
    def uuid_convert(o):
        if isinstance(o, uuid.UUID):
            return str(o)
        return json.JSONEncoder().default(o)

    class ApiClientRequest:
        app = client.application

        @staticmethod
        def get(
            service_id,
            endpoint,
            _api_key_type="normal",
            _expected_status=200,
            _expected_content_type="application/json",
            **endpoint_kwargs,
        ):
            resp = client.get(
                url_for(endpoint, **(endpoint_kwargs or {})),
                headers=[create_service_authorization_header(service_id, _api_key_type)],
            )
            json_resp = resp.json
            assert resp.status_code == _expected_status
            assert resp.headers["Content-type"] == _expected_content_type
            return json_resp

        @staticmethod
        def post(service_id, endpoint, _api_key_type="normal", _data=None, _expected_status=201, **endpoint_kwargs):
            # note that _expected_status is 201 since this endpoint is primarily used for create endpoints
            resp = client.post(
                url_for(endpoint, **(endpoint_kwargs or {})),
                data=json.dumps(_data, default=uuid_convert),
                headers=[
                    ("Content-Type", "application/json"),
                    create_service_authorization_header(service_id, _api_key_type),
                ],
            )
            if resp.get_data():
                json_resp = resp.json
                assert resp.headers["Content-type"] == "application/json"
            else:
                json_resp = None
            assert resp.status_code == _expected_status
            return json_resp

    return ApiClientRequest


@pytest.fixture(scope="function")
def mock_onwards_request_headers(mocker):
    mock_gorh = mocker.patch("notifications_utils.request_helper.NotifyRequest.get_onwards_request_headers")
    mock_gorh.return_value = {"some-onwards": "request-headers"}
    return mock_gorh


def datetime_in_past(days=0, seconds=0):
    return datetime.now(UTC) - timedelta(days=days, seconds=seconds)


def merge_fields(dct, merge_dct):
    """recursively merges `merge_dct` into `dct`, allowing for the removal of fields by setting them to `None`"""
    for k, v in merge_dct.items():
        if v is None:
            # remove the field from `dct` if the value in `merge_dct` is `None`
            dct.pop(k, None)
        elif isinstance(v, collections.abc.Mapping):
            # recursively merge nested dictionaries
            dct[k] = merge_fields(dct.get(k, {}), v)
        else:
            # otherwise, update or add the field in `dct`
            dct[k] = v
    return dct


@pytest.fixture(scope="function")
def mock_dvla_callback_data():
    def _mock_dvla_callback_data(overrides=None):
        # default mock data structure
        data = {
            "specVersion": "1",
            "type": "uk.gov.dvla.osl.osldatadictionaryschemas.print.messages.v2.PrintJobStatus",
            "id": "<dvla internal messaging identifier>",
            "source": "dvla:resource:osl:print:print-hub-fulfilment:5.18.0",
            "time": "2021-04-01T00:00:00Z",
            "dataContentType": "application/json",
            "dataSchema": "https://osl-data-dictionary-schemas.engineering.dvla.gov.uk/print/messages/v2/print-job-status.json",
            "data": {
                "despatchProperties": [
                    {"key": "totalSheets", "value": "5"},
                    {"key": "postageClass", "value": "1ST"},
                    {"key": "mailingProduct", "value": "MM UNSORTED"},
                    {"key": "productionRunDate", "value": "2024-08-01 09:15:14.456"},
                    {"key": "osgBatchType", "value": "UNSORTED"},
                    {"key": "mailProvider", "value": "UKM"},
                    {"key": "osgAppName", "value": "SEL5"},
                    {"key": "cardChipId", "value": "null"},
                    {"key": "uci", "value": "null"},
                ],
                "jobId": "cfce9e7b-1534-4c07-a66d-3cf9172f7640",
                "jobType": "NOTIFY",
                "jobStatus": "DESPATCHED",
                "templateReference": "NOTIFY",
                "transitionDate": "2025-03-31T08:15:07Z",
            },
            "metadata": {
                "handler": {"urn": "dvla:resource:osl:print:print-hub-fulfilment:5.18.0"},
                "origin": {"urn": "dvla:resource:osg:dev:printhub:1.0.1"},
                "correlationId": "b5d9b2bd-6e8f-4275-bdd3-c8086fe09c52",
            },
        }

        # custom mock data structure
        if overrides:
            data = merge_fields(copy.deepcopy(data), overrides)

        return data

    return _mock_dvla_callback_data


@pytest.fixture
def mock_celery_task(mocker):
    def celery_mocker(celery_task: celery.local.PromiseProxy, assert_types=True) -> MagicMock:
        def _assert_types_match(
            args: tuple | list | None = None,
            kwargs: dict | None = None,
        ):
            """
            Checks all the args/kwargs provided match type hints if necessary by using the inspect module to introspect
            the params and extract annotations. Handles partial args and kwargs, parameters without type hints, etc
            """
            args = list(args or [])
            kwargs = kwargs or {}
            # get an iterator so we can loop through args in step with inspect
            args_iter = iter(args)

            # try and check types are correct
            for parameter_signature in inspect.signature(celery_task).parameters.values():
                # skip if there's no type hint
                if parameter_signature.annotation == inspect._empty:
                    continue

                # try and match with a provided arg - if there are no more args, then we must be calling with a kwarg
                # instead. if there's no kwarg, then we're just falling back on a provided default
                try:
                    param_value = next(args_iter)
                except StopIteration:
                    if parameter_signature.name in kwargs:
                        param_value = kwargs[parameter_signature.name]
                    else:
                        # skip this param if we're not calling it as an arg or a kwarg - must be relying on a default
                        # (the `celery_task.__header__` call would have failed if we needed to supply something)
                        continue

                assert isinstance(param_value, parameter_signature.annotation)

        def check_apply_async(
            args: tuple | list | None = None,
            kwargs: dict | None = None,
            queue=None,
            **options,
        ):
            assert queue in QueueNames.all_queues()
            # this'll raise an exception if the args/kwargs don't match the function definition
            celery_task.__header__(*(args or ()), **(kwargs or {}))

            if assert_types:
                _assert_types_match(args, kwargs)

            # make sure the values are all json serializable

            dumps(args, serializer="json")
            dumps(kwargs, serializer="json")

        mock_apply_async = MagicMock(side_effect=check_apply_async)

        return mocker.patch.object(celery_task, "apply_async", new=mock_apply_async)

    return celery_mocker


@pytest.fixture(scope="function")
def sample_report_request(sample_user, sample_service):
    sample_parameter = {"notification_type": ALL_TYPE, "notification_status": NOTIFICATION_REQUEST_REPORT_FAILED}

    report_request = ReportRequest(
        user_id=sample_user.id,
        service_id=sample_service.id,
        report_type=REPORT_REQUEST_NOTIFICATIONS,
        status=REPORT_REQUEST_IN_PROGRESS,
        parameter=sample_parameter,
    )
    dao_create_report_request(report_request)

    return report_request


@pytest.fixture(scope="function")
def mock_utils_s3_download(mocker):
    EmailFileFromS3 = namedtuple("EmailFileFromS3", ["read"])

    def utils_s3download(bucket_name, filename):
        from app.models import TemplateEmailFile

        if template_email_file := TemplateEmailFile.query.get(str(filename.split("/")[1])):
            return EmailFileFromS3(read=lambda: bytes(f"downloaded-from-s3-{template_email_file.filename}", "utf-8"))
        return EmailFileFromS3(read=lambda: bytes("sample_s3_file", "utf-8"))

    return mocker.patch(
        "app.utils.utils_s3download",
        side_effect=utils_s3download,
    )


@pytest.fixture(scope="function")
def mock_document_download_client_upload(mocker):
    def mock_link(*args, **kwargs):
        filename = kwargs["filename"]
        return f"documents.gov.uk/{filename}"

    return mocker.patch(
        "app.document_download_client.upload_document",
        side_effect=mock_link,
    )


@pytest.fixture(scope="function")
def mock__record_service_api_key_usage(mocker):
    return mocker.patch("app.v2.api_key_usage._record_service_api_key_usage")
