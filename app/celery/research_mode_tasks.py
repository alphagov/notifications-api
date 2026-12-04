import uuid
from collections.abc import Mapping
from contextvars import ContextVar
from datetime import datetime
from typing import Any
from urllib.parse import urljoin

import requests
from flask import current_app, jsonify
from notifications_utils.json import RelaxedContainerJSONEncoder as RCJSONEncoder
from notifications_utils.local_vars import LazyLocalGetter
from notifications_utils.timezones import local_timezone
from werkzeug.local import LocalProxy

from app import memo_resetters, notify_celery, signing
from app.celery.process_ses_receipts_tasks import process_ses_results
from app.config import QueueNames
from app.constants import SMS_TYPE
from app.utils import add_authentication_to_url

# thread-local copies of persistent requests.Session
_requests_session_context_var: ContextVar[requests.Session] = ContextVar("research_mode_requests_session")
get_requests_session: LazyLocalGetter[requests.Session] = LazyLocalGetter(
    _requests_session_context_var,
    lambda: requests.Session(),
)
memo_resetters.append(lambda: get_requests_session.clear())
requests_session = LocalProxy(get_requests_session)

temp_fail = "7700900003"
perm_fail = "7700900002"
delivered = "7700900001"

delivered_email = "delivered@simulator.notify"
perm_fail_email = "perm-fail@simulator.notify"
temp_fail_email = "temp-fail@simulator.notify"


def send_sms_response(provider: str, reference: str, to: str) -> None:
    if provider == "mmg":
        body = mmg_callback(reference, to)
        headers = {"Content-type": "application/json"}
        basic_auth_credentials = current_app.config["RESEARCH_MODE_SELF_CALLBACK_MMG_BASIC_AUTH_CREDENTIALS"]
    else:
        headers = {"Content-type": "application/x-www-form-urlencoded"}
        body = firetext_callback(reference, to)
        basic_auth_credentials = current_app.config["RESEARCH_MODE_SELF_CALLBACK_FIRETEXT_BASIC_AUTH_CREDENTIALS"]
        # to simulate getting a temporary_failure from firetext
        # we need to send a pending status updated then a permanent-failure
        if body["status"] == "2":  # pending status
            make_request(SMS_TYPE, provider, body, headers, basic_auth_credentials=basic_auth_credentials)
            # 1 is a declined status for firetext, will result in a temp-failure
            body = {
                "mobile": to,
                "status": "1",
                "detailed_status_code": "102",
                "time": datetime.now(local_timezone).replace(tzinfo=None).isoformat(" ", timespec="seconds"),
                "reference": reference,
            }

    make_request(SMS_TYPE, provider, body, headers, basic_auth_credentials=basic_auth_credentials)


def send_email_response(reference, to, service_id):
    if to == perm_fail_email:
        body = ses_hard_bounce_callback(reference)
    elif to == temp_fail_email:
        body = ses_soft_bounce_callback(reference)
    else:
        body = ses_notification_callback(reference)

    process_ses_results.apply_async(
        [body],
        queue=QueueNames.RESEARCH_MODE,
        MessageGroupId=str(service_id),
    )


def send_letter_response(notification_id: uuid.UUID, billable_units: int, postage: str):
    signed_notification_id = signing.encode(str(notification_id))
    api_call = (
        f"{current_app.config['API_HOST_NAME_INTERNAL']}/notifications/letter/status?token={signed_notification_id}"
    )

    headers = {"Content-type": "application/json"}
    data = _create_fake_letter_callback_data(notification_id, billable_units, postage)

    try:
        response = requests_session.request(  # type: ignore[attr-defined]
            "POST", api_call, headers=headers, data=RCJSONEncoder().encode(data), timeout=30
        )
        response.raise_for_status()
    except requests.HTTPError as e:
        current_app.logger.error(
            "API POST request on %s failed with status %s",
            api_call,
            e.response.status_code,
            extra={"url": api_call, "status_code": e.response.status_code},
        )
        raise e
    finally:
        current_app.logger.info(
            "Mocked letter callback request for notification %s finished",
            notification_id,
            extra={"notification_id": notification_id},
        )

    return jsonify(result="success"), 200


def _create_fake_letter_callback_data(notification_id: uuid.UUID, billable_units: int, postage: str):
    if postage == "first":
        postage = "1ST"
        mailing_product = "UNCODED"
    elif postage == "second":
        postage = "2ND"
        mailing_product = "MM"
    elif postage == "economy":
        postage = "2ND"
        mailing_product = "UNSORTEDE"
    elif postage == "europe":
        postage = "INTERNATIONAL"
        mailing_product = "SMALL UKM INT EU"
    else:
        postage = "INTERNATIONAL"
        mailing_product = "SMALL UKM INT ROW"

    return {
        "id": "1234",
        "source": "dvla:resource:osl:print:print-hub-fulfilment:5.18.0",
        "specVersion": "1",
        "type": "uk.gov.dvla.osl.osldatadictionaryschemas.print.messages.v2.PrintJobStatus",
        "time": "2024-04-01T00:00:00Z",
        "dataContentType": "application/json",
        "dataSchema": "https://osl-data-dictionary-schemas.engineering.dvla.gov.uk/print/messages/v2/print-job-status.json",
        "data": {
            "despatchProperties": [
                {"key": "totalSheets", "value": str(billable_units)},
                {"key": "postageClass", "value": postage},
                {"key": "mailingProduct", "value": mailing_product},
                {"key": "productionRunDate", "value": datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")},
            ],
            "jobId": str(notification_id),
            "jobType": "NOTIFY",
            "jobStatus": "DESPATCHED",
            "templateReference": "NOTIFY",
            "transitionDate": datetime.now().strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
        "metadata": {
            "handler": {"urn": "dvla:resource:osl:print:print-hub-fulfilment:5.18.0"},
            "origin": {"urn": "dvla:resource:osg:dev:printhub:1.0.1"},
            "correlationId": "b5d9b2bd-6e8f-4275-bdd3-c8086fe09c52",
        },
    }


def make_request(
    notification_type: str,
    provider: str,
    data: Mapping[str, Any],
    headers: Mapping[str, str],
    basic_auth_credentials: tuple[str, str] | None = None,
):
    base_url = current_app.config["API_HOST_NAME_INTERNAL"]
    if basic_auth_credentials is not None:
        base_url = add_authentication_to_url(
            current_app.config["API_HOST_NAME_INTERNAL"],
            *basic_auth_credentials,
        )
    final_url = urljoin(base_url, f"/notifications/{notification_type}/{provider}")

    try:
        response = requests_session.request(  # type: ignore[attr-defined]
            "POST",
            final_url,
            headers={
                "User-agent": "notifications-research-mode",
                **headers,
            },
            data=data,
            timeout=60,
        )
        response.raise_for_status()
    except requests.HTTPError as e:
        current_app.logger.error(
            "API POST request on %s failed with status %s",
            final_url,
            e.response.status_code,
            extra={"url": final_url, "status_code": e.response.status_code},
        )
        raise e
    finally:
        current_app.logger.info("Mocked provider callback request finished")
    return response.json()


def mmg_callback(notification_id, to):
    """
    status: 3 - delivered
    status: 4 - expired (temp failure)
    status: 5 - rejected (perm failure)
    """

    if to.strip().endswith(temp_fail):
        status = "4"
    elif to.strip().endswith(perm_fail):
        status = "5"
    else:
        status = "3"

    return RCJSONEncoder().encode(
        {
            "reference": "mmg_reference",
            "CID": str(notification_id),
            "MSISDN": to,
            "status": status,
            "deliverytime": datetime.now(local_timezone).replace(tzinfo=None).isoformat(" ", timespec="seconds"),
        }
    )


def firetext_callback(notification_id, to):
    """
    status: 0 - delivered
    status: 1 - perm failure
    """
    if to.strip().endswith(perm_fail):
        status = "1"
    elif to.strip().endswith(temp_fail):
        status = "2"
    else:
        status = "0"
    return {
        "mobile": to,
        "status": status,
        "time": datetime.now(local_timezone).replace(tzinfo=None).isoformat(" ", timespec="seconds"),
        "reference": notification_id,
    }


@notify_celery.task(bind=True, name="create-fake-letter-callback", max_retries=3, default_retry_delay=60)
def create_fake_letter_callback(self, notification_id: uuid.UUID, billable_units: int, postage: str):
    try:
        send_letter_response(notification_id, billable_units, postage)
    except requests.HTTPError:
        try:
            self.retry()
        except self.MaxRetriesExceededError:
            current_app.logger.warning(
                "Fake letter callback could not be created for notification %s",
                notification_id,
                extra={"notification_id": notification_id},
            )


def ses_notification_callback(reference):
    uniform_timestamp = datetime.utcnow().isoformat() + "Z"
    ses_message_body = {
        "delivery": {
            "processingTimeMillis": 2003,
            "recipients": ["success@simulator.amazonses.com"],
            "remoteMtaIp": "123.123.123.123",
            "reportingMTA": "a7-32.smtp-out.eu-west-2.amazonses.com",
            "smtpResponse": "250 2.6.0 Message received",
            "timestamp": uniform_timestamp,
        },
        "mail": {
            "commonHeaders": {
                "from": ["TEST <TEST@notify.works>"],
                "subject": "lambda test",
                "to": ["success@simulator.amazonses.com"],
            },
            "destination": ["success@simulator.amazonses.com"],
            "headers": [
                {"name": "From", "value": "TEST <TEST@notify.works>"},
                {"name": "To", "value": "success@simulator.amazonses.com"},
                {"name": "Subject", "value": "lambda test"},
                {"name": "MIME-Version", "value": "1.0"},
                {
                    "name": "Content-Type",
                    "value": 'multipart/alternative; boundary="----=_Part_617203_1627511946.1510920841645"',
                },
            ],
            "headersTruncated": False,
            "messageId": reference,
            "sendingAccountId": "12341234",
            "source": '"TEST" <TEST@notify.works>',
            "sourceArn": "arn:aws:ses:eu-west-2:12341234:identity/notify.works",
            "sourceIp": "0.0.0.1",
            "timestamp": uniform_timestamp,
        },
        "notificationType": "Delivery",
    }

    return {
        "Type": "Notification",
        "MessageId": "8e83c020-1234-1234-1234-92a8ee9baa0a",
        "TopicArn": "arn:aws:sns:eu-west-2:12341234:ses_notifications",
        "Subject": None,
        "Message": RCJSONEncoder().encode(ses_message_body),
        "Timestamp": uniform_timestamp,
        "SignatureVersion": "1",
        "Signature": "[REDACTED]",
        "SigningCertUrl": "https://sns.eu-west-2.amazonaws.com/SimpleNotificationService-[REDACTED].pem",
        "UnsubscribeUrl": "https://sns.eu-west-2.amazonaws.com/?Action=Unsubscribe&SubscriptionArn=[REACTED]",
        "MessageAttributes": {},
    }


def ses_hard_bounce_callback(reference):
    return _ses_bounce_callback(reference, "Permanent")


def ses_soft_bounce_callback(reference):
    return _ses_bounce_callback(reference, "Temporary")


def _ses_bounce_callback(reference, bounce_type):
    uniform_timestamp = datetime.utcnow().isoformat() + "Z"
    ses_message_body = {
        "bounce": {
            "bounceSubType": "General",
            "bounceType": bounce_type,
            "bouncedRecipients": [
                {
                    "action": "failed",
                    "diagnosticCode": "smtp; 550 5.1.1 user unknown",
                    "emailAddress": "bounce@simulator.amazonses.com",
                    "status": "5.1.1",
                }
            ],
            "feedbackId": "0102015fc9e676fb-12341234-1234-1234-1234-9301e86a4fa8-000000",
            "remoteMtaIp": "123.123.123.123",
            "reportingMTA": "dsn; a7-31.smtp-out.eu-west-2.amazonses.com",
            "timestamp": uniform_timestamp,
        },
        "mail": {
            "commonHeaders": {
                "from": ["TEST <TEST@notify.works>"],
                "subject": "ses callback test",
                "to": ["bounce@simulator.amazonses.com"],
            },
            "destination": ["bounce@simulator.amazonses.com"],
            "headers": [
                {"name": "From", "value": "TEST <TEST@notify.works>"},
                {"name": "To", "value": "bounce@simulator.amazonses.com"},
                {"name": "Subject", "value": "lambda test"},
                {"name": "MIME-Version", "value": "1.0"},
                {
                    "name": "Content-Type",
                    "value": 'multipart/alternative; boundary="----=_Part_596529_2039165601.1510920843367"',
                },
            ],
            "headersTruncated": False,
            "messageId": reference,
            "sendingAccountId": "12341234",
            "source": '"TEST" <TEST@notify.works>',
            "sourceArn": "arn:aws:ses:eu-west-2:12341234:identity/notify.works",
            "sourceIp": "0.0.0.1",
            "timestamp": uniform_timestamp,
        },
        "notificationType": "Bounce",
    }
    return {
        "Type": "Notification",
        "MessageId": "36e67c28-1234-1234-1234-2ea0172aa4a7",
        "TopicArn": "arn:aws:sns:eu-west-2:12341234:ses_notifications",
        "Subject": None,
        "Message": RCJSONEncoder().encode(ses_message_body),
        "Timestamp": uniform_timestamp,
        "SignatureVersion": "1",
        "Signature": "[REDACTED]",
        "SigningCertUrl": "https://sns.eu-west-2.amazonaws.com/SimpleNotificationService-[REDACTED]].pem",
        "UnsubscribeUrl": "https://sns.eu-west-2.amazonaws.com/?Action=Unsubscribe&SubscriptionArn=[REDACTED]]",
        "MessageAttributes": {},
    }
