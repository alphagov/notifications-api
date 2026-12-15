from flask import Blueprint, jsonify

from app.dao.notifications_dao_sms_provider_receipts import dao_get_latest_delivered_sms_receipts_by_provider

SMS_PROVIDERS = ("firetext", "mmg")

provider_receipts_blueprint = Blueprint(
    "provider-receipts",
    __name__,
)


@provider_receipts_blueprint.route(
    "/sms-provider-receipts",
    methods=["GET"],
)
def get_sms_provider_receipts():
    latest_by_provider = dao_get_latest_delivered_sms_receipts_by_provider(SMS_PROVIDERS)
    return jsonify({provider: latest_by_provider.get(provider) for provider in SMS_PROVIDERS})
