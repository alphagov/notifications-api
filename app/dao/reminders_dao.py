from datetime import datetime
from uuid import UUID

from app import db
from app.dao.dao_utils import autocommit
from app.models import Reminder, ReminderToUserToNotification


def get_quarter_start(now: datetime) -> datetime:
    """Midnight on the first day of the calendar quarter (Jan/Apr/Jul/Oct) containing `now`."""
    return datetime(now.year, 3 * ((now.month - 1) // 3) + 1, 1)


@autocommit
def dao_create_reminder(
    object_type: str,
    object_id: UUID,
    template_id: UUID,
    sent_at: datetime | None = None,
) -> Reminder:
    reminder = Reminder(
        object_type=object_type,
        object_id=object_id,
        template_id=template_id,
        sent_at=sent_at or datetime.utcnow(),
    )
    db.session.add(reminder)
    return reminder


@autocommit
def dao_create_reminder_to_user_to_notification(
    reminder_id: UUID, user_id: UUID, notification_id: UUID
) -> ReminderToUserToNotification:
    link = ReminderToUserToNotification(reminder_id=reminder_id, user_id=user_id, notification_id=notification_id)
    db.session.add(link)
    return link
