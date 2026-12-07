from datetime import UTC

from flask import Blueprint, current_app, jsonify
from sqlalchemy import func

from app import db
from app.models import Notification

SMS_PROVIDERS = ("firetext", "mmg")

provider_receipts_blueprint = Blueprint(
    "provider-receipts",
    __name__,
)


def _format_utc(value):
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


@provider_receipts_blueprint.route(
    "/sms-provider-receipts",
    methods=["GET"],
)
def get_sms_provider_receipts():
    service_id = current_app.config["FUNCTIONAL_TESTS_SERVICE_ID"]
    if not service_id:
        raise RuntimeError("FUNCTIONAL_TESTS_SERVICE_ID must be configured")

    rows = (
        db.session.query(
            Notification.sent_by,
            func.max(Notification.updated_at).label("latest_receipt_at"),
        )
        .filter(
            Notification.service_id == service_id,
            Notification.notification_type == "sms",
            Notification.status == "delivered",
            Notification.sent_by.in_(SMS_PROVIDERS),
        )
        .group_by(Notification.sent_by)
        .all()
    )

    latest_by_provider = dict(rows)

    return jsonify({provider: _format_utc(latest_by_provider.get(provider)) for provider in SMS_PROVIDERS})
