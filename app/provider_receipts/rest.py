from datetime import UTC

from flask import Blueprint, jsonify

from app.dao.notifications_dao_sms_provider_receipts import dao_get_latest_delivered_sms_receipts_by_provider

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
    latest_by_provider = dao_get_latest_delivered_sms_receipts_by_provider(SMS_PROVIDERS)
    return jsonify({provider: _format_utc(latest_by_provider.get(provider)) for provider in SMS_PROVIDERS})
