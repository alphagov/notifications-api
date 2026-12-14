import uuid
from datetime import datetime

import pytest

from app.constants import REMINDER_OBJECT_USER
from app.dao.reminders_dao import (
    dao_create_reminder,
    dao_create_reminder_to_user_to_notification,
    get_quarter_start,
)
from app.models import Reminder, ReminderToUserToNotification


@pytest.mark.parametrize(
    "now, expected",
    [
        (datetime(2027, 1, 1, 0, 0), datetime(2027, 1, 1)),
        (datetime(2027, 3, 31, 23, 59), datetime(2027, 1, 1)),
        (datetime(2027, 4, 1), datetime(2027, 4, 1)),
        (datetime(2027, 8, 15, 12), datetime(2027, 7, 1)),
        (datetime(2027, 12, 31), datetime(2027, 10, 1)),
    ],
)
def test_get_quarter_start(now, expected):
    assert get_quarter_start(now) == expected


def test_dao_create_reminder_and_link(notify_db_session, sample_email_template, sample_user):
    reminder = dao_create_reminder(REMINDER_OBJECT_USER, sample_user.id, sample_email_template.id)
    notification_id = uuid.uuid4()
    dao_create_reminder_to_user_to_notification(reminder.id, sample_user.id, notification_id)

    saved = Reminder.query.one()
    assert (saved.object_type, saved.object_id, saved.template_id) == (
        REMINDER_OBJECT_USER,
        sample_user.id,
        sample_email_template.id,
    )
    assert saved.sent_at is not None
    link = ReminderToUserToNotification.query.one()
    assert (link.reminder_id, link.user_id, link.notification_id) == (reminder.id, sample_user.id, notification_id)
