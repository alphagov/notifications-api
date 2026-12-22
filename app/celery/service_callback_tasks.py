import logging
from contextvars import ContextVar
from datetime import datetime

import requests
from flask import current_app
from notifications_utils.json import RelaxedContainerJSONEncoder as RCJSONEncoder
from notifications_utils.local_vars import LazyLocalGetter
from werkzeug.local import LocalProxy

from app import memo_resetters, notify_celery, signing
from app.config import QueueNames
from app.constants import ServiceCallbackTypes
from app.dao.inbound_sms_dao import dao_get_inbound_sms_by_id
from app.dao.returned_letters_dao import fetch_returned_letter_callback_data_dao
from app.dao.service_callback_api_dao import get_service_callback_api_by_callback_type
from app.metrics.service_callback import record_service_callback_forward_duration
from app.utils import DATETIME_FORMAT

# thread-local copies of persistent requests.Session
_requests_session_context_var: ContextVar[requests.Session] = ContextVar("service_callback_requests_session")
get_requests_session: LazyLocalGetter[requests.Session] = LazyLocalGetter(
    _requests_session_context_var,
    lambda: requests.Session(),
)
memo_resetters.append(lambda: get_requests_session.clear())
requests_session = LocalProxy(get_requests_session)


@notify_celery.task(bind=True, name="send-returned-letter", max_retries=5, retry_backoff=60, retry_backoff_max=300)
def send_returned_letter_to_service(self, encoded_returned_letter):
    returned_letter = signing.decode(encoded_returned_letter)

    data = {
        "notification_id": returned_letter["notification_id"],
        "reference": returned_letter["reference"],
        "date_sent": returned_letter["created_at"],
        "sent_by": returned_letter["email_address"],
        "template_name": returned_letter["template_name"],
        "template_id": returned_letter["template_id"],
        "template_version": returned_letter["template_version"],
        "spreadsheet_file_name": returned_letter["original_file_name"],
        "spreadsheet_row_number": returned_letter["job_row_number"],
        "upload_letter_file_name": returned_letter["upload_letter_file_name"],
    }

    _send_data_to_service_callback_api(
        self,
        data,
        returned_letter["service_callback_api_url"],
        returned_letter["service_callback_api_bearer_token"],
        data["notification_id"],
        {"notification_id": data["notification_id"]},
    )


@notify_celery.task(
    bind=True,
    name="send-delivery-status",
    max_retries=5,
    retry_backoff=60,
    retry_backoff_max=300,
    early_log_level=logging.DEBUG,
)
def send_delivery_status_to_service(
    self, notification_id, encoded_status_update, *, receipt_iso_timestamp: str | None = None
):
    status_update = signing.decode(encoded_status_update)

    data = {
        "id": str(notification_id),
        "reference": status_update["notification_client_reference"],
        "to": status_update["notification_to"],
        "status": status_update["notification_status"],
        "created_at": status_update["notification_created_at"],
        "completed_at": status_update["notification_updated_at"],
        "sent_at": status_update["notification_sent_at"],
        "notification_type": status_update["notification_type"],
        "template_id": status_update["template_id"],
        "template_version": status_update["template_version"],
    }

    start_dt = datetime.utcnow()

    try:
        _send_data_to_service_callback_api(
            self,
            data,
            status_update["service_callback_api_url"],
            status_update["service_callback_api_bearer_token"],
            data["id"],
            {"notification_id": data["id"]},
        )
    finally:
        if receipt_iso_timestamp:
            record_service_callback_forward_duration(
                (start_dt - datetime.fromisoformat(receipt_iso_timestamp)).total_seconds(),
                str(ServiceCallbackTypes.delivery_status),
                self.request.retries,
                status_update["notification_type"],
            )


@notify_celery.task(bind=True, name="send-complaint", max_retries=5, retry_backoff=60, retry_backoff_max=300)
def send_complaint_to_service(self, complaint_data):
    complaint = signing.decode(complaint_data)

    data = {
        "notification_id": complaint["notification_id"],
        "complaint_id": complaint["complaint_id"],
        "reference": complaint["reference"],
        "to": complaint["to"],
        "complaint_date": complaint["complaint_date"],
    }

    _send_data_to_service_callback_api(
        self,
        data,
        complaint["service_callback_api_url"],
        complaint["service_callback_api_bearer_token"],
        data["notification_id"],
        {"notification_id": data["notification_id"], "complaint_id": data["complaint_id"]},
    )


@notify_celery.task(bind=True, name="send-inbound-sms", max_retries=5, retry_backoff=60, retry_backoff_max=300)
def send_inbound_sms_to_service(self, inbound_sms_id, service_id):
    inbound_api = get_service_callback_api_by_callback_type(service_id, str(ServiceCallbackTypes.inbound_sms))

    if not inbound_api:
        # No API data has been set for this service
        return

    inbound_sms = dao_get_inbound_sms_by_id(service_id=service_id, inbound_id=inbound_sms_id)
    data = {
        "id": str(inbound_sms.id),
        # TODO: should we be validating and formatting the phone number here?
        "source_number": inbound_sms.user_number,
        "destination_number": inbound_sms.notify_number,
        "message": inbound_sms.content,
        "date_received": inbound_sms.provider_date.strftime(DATETIME_FORMAT),
    }

    start_dt = datetime.utcnow()

    try:
        _send_data_to_service_callback_api(
            self, data, inbound_api.url, inbound_api.bearer_token, data["id"], {"inbound_sms_id": data["id"]}
        )
    finally:
        record_service_callback_forward_duration(
            (start_dt - inbound_sms.created_at).total_seconds(),
            str(ServiceCallbackTypes.inbound_sms),
            self.request.retries,
        )


def _send_data_to_service_callback_api(self, data, service_callback_url, token, id_display, log_extra):
    log_extra = {
        "celery_task": self.name,
        "service_callback_url": service_callback_url,
        **log_extra,
    }
    try:
        response = requests_session.request(
            method="POST",
            url=service_callback_url,
            data=RCJSONEncoder().encode(data),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
            timeout=5,
        )
        current_app.logger.info(
            "%s sending %s to %s, response %s",
            self.name,
            id_display,
            service_callback_url,
            response.status_code,
            extra={
                "status_code": response.status_code,
                **log_extra,
            },
        )
        response.raise_for_status()
    except requests.RequestException as e:
        current_app.logger.warning(
            "%s request failed for id: %s and url: %s. exception: %s",
            self.name,
            id_display,
            service_callback_url,
            e,
            extra=log_extra,
        )
        if not isinstance(e, requests.HTTPError) or e.response.status_code >= 500 or e.response.status_code == 429:
            try:
                self.retry_with_backoff(queue=QueueNames.CALLBACKS_RETRY)
            except self.MaxRetriesExceededError as e:
                current_app.logger.warning(
                    "Retry: %s has retried the max num of times for callback url %s and id: %s",
                    self.name,
                    service_callback_url,
                    id_display,
                    extra=log_extra,
                )
        else:
            current_app.logger.warning(
                "%s callback is not being retried for id: %s and url: %s. exception: %s",
                self.name,
                id_display,
                service_callback_url,
                e,
                extra=log_extra,
            )


def create_delivery_status_callback_data(notification, service_callback_api):
    data = {
        "notification_id": str(notification.id),
        "notification_client_reference": notification.client_reference,
        "notification_to": notification.to,
        "notification_status": notification.status,
        "notification_created_at": notification.created_at.strftime(DATETIME_FORMAT),
        "notification_updated_at": (
            notification.updated_at.strftime(DATETIME_FORMAT) if notification.updated_at else None
        ),
        "notification_sent_at": notification.sent_at.strftime(DATETIME_FORMAT) if notification.sent_at else None,
        "notification_type": notification.notification_type,
        "service_callback_api_url": service_callback_api.url,
        "service_callback_api_bearer_token": service_callback_api.bearer_token,
        "template_id": str(notification.template_id),
        "template_version": notification.template_version,
    }
    return signing.encode(data)


def create_complaint_callback_data(complaint, notification, service_callback_api, recipient):
    data = {
        "complaint_id": str(complaint.id),
        "notification_id": str(notification.id),
        "reference": notification.client_reference,
        "to": recipient,
        "complaint_date": complaint.complaint_date.strftime(DATETIME_FORMAT),
        "service_callback_api_url": service_callback_api.url,
        "service_callback_api_bearer_token": service_callback_api.bearer_token,
    }
    return signing.encode(data)


def create_returned_letter_callback_data(notification_id, service_id, service_callback_api):
    returned_letter_data = fetch_returned_letter_callback_data_dao(notification_id, service_id)
    # The data mirrors that which is included in the returned letter report
    data = {
        "notification_id": str(returned_letter_data["notification_id"]),
        "reference": returned_letter_data["client_reference"] if returned_letter_data["api_key_id"] else None,
        "created_at": returned_letter_data["created_at"].strftime(DATETIME_FORMAT),
        "email_address": returned_letter_data["email_address"] or "API",
        # it doesn't make sense to show hidden/precompiled templates
        "template_name": returned_letter_data["template_name"] if not returned_letter_data["hidden"] else None,
        "template_id": str(returned_letter_data["template_id"] if not returned_letter_data["hidden"] else None),
        "template_version": returned_letter_data["template_version"] if not returned_letter_data["hidden"] else None,
        "original_file_name": returned_letter_data["original_file_name"],
        "job_row_number": returned_letter_data["job_row_number"],
        "upload_letter_file_name": returned_letter_data["client_reference"]
        if returned_letter_data["hidden"] and not returned_letter_data["api_key_id"]
        else None,
        "service_callback_api_url": service_callback_api.url,
        "service_callback_api_bearer_token": service_callback_api.bearer_token,
    }
    return signing.encode(data)
