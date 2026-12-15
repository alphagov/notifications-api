from sqlalchemy import func

from app import db
from app.constants import NOTIFICATION_DELIVERED, SMS_TYPE
from app.models import Notification


def dao_get_latest_delivered_sms_receipts_by_provider(providers):
    rows = (
        db.session.query(
            Notification.sent_by,
            func.max(Notification.updated_at).label("latest_receipt_at"),
        )
        .filter(
            Notification.notification_type == SMS_TYPE,
            Notification.status == NOTIFICATION_DELIVERED,
            Notification.sent_by.in_(providers),
        )
        .group_by(Notification.sent_by)
        .all()
    )
    return dict(rows)
