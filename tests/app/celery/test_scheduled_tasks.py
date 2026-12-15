import uuid
from collections import deque, namedtuple
from datetime import datetime, timedelta
from unittest import mock
from unittest.mock import ANY, call

import dateutil
import pytest
from celery.exceptions import Retry
from freezegun import freeze_time
from notifications_utils.clients.zendesk.zendesk_client import (
    NotifySupportTicket,
    NotifySupportTicketAttachment,
    NotifySupportTicketComment,
    NotifySupportTicketStatus,
    NotifyTicketType,
)
from notifications_utils.testing.comparisons import RestrictedAny
from opentelemetry.metrics import Observation
from redis.exceptions import LockError

from app.celery import scheduled_tasks
from app.celery.letters_pdf_tasks import get_pdf_for_templated_letter
from app.celery.provider_tasks import deliver_email, deliver_sms
from app.celery.scheduled_tasks import (
    SMS_SLOW_DELIVERY_BANDS,
    _check_slow_text_message_delivery_reports_and_raise_error_if_needed,
    archive_pending_files,
    change_dvla_api_key,
    change_dvla_password,
    check_for_low_available_inbound_sms_numbers,
    check_for_missing_rows_in_completed_jobs,
    check_for_services_with_high_failure_rates_or_sending_to_tv_numbers,
    check_if_letters_in_technical_failure,
    check_if_letters_still_in_created,
    check_if_letters_still_pending_virus_check,
    check_if_letters_still_pending_virus_check_nightly,
    check_job_status,
    delete_invitations,
    delete_old_records_from_events_table,
    delete_verify_codes,
    generate_sms_delivery_stats,
    populate_annual_billing,
    process_notifications_replication_slot_changes,
    replay_created_notifications,
    run_populate_annual_billing,
    run_scheduled_jobs,
    scope_users_for_api_key_rotation_reminders_for_an_org,
    switch_current_sms_provider_on_slow_delivery,
    update_status_of_fully_processed_jobs,
    weekly_dwp_report,
    weekly_user_research_email,
    zendesk_new_email_branding_report,
)
from app.celery.tasks import process_incomplete_jobs, process_job, save_email
from app.clients.letter.dvla import (
    DvlaNonRetryableException,
    DvlaThrottlingException,
)
from app.config import Config, QueueNames, TaskNames
from app.constants import (
    JOB_STATUS_ERROR,
    JOB_STATUS_FINISHED,
    JOB_STATUS_FINISHED_ALL_NOTIFICATIONS_CREATED,
    JOB_STATUS_IN_PROGRESS,
    JOB_STATUS_PENDING,
    MANAGE_API_KEYS,
    MANAGE_SETTINGS,
    NOTIFICATION_DELIVERED,
    NOTIFICATION_PENDING_VIRUS_CHECK,
)
from app.dao.annual_billing_dao import set_default_free_allowance_for_service
from app.dao.jobs_dao import dao_get_job_by_id
from app.dao.notifications_dao import BandedSlowProviderDeliveryReport, SlowProviderDeliveryReport
from app.dao.services_dao import dao_add_user_to_service
from app.dao.template_email_files_dao import dao_get_template_email_file_by_id
from app.models import Event, InboundNumber, Notification, Permission
from tests.app import load_example_csv
from tests.app.db import (
    create_email_branding,
    create_job,
    create_api_key,
    create_notification,
    create_organisation,
    create_service,
    create_template,
    create_template_email_file,
    create_user,
)
from tests.conftest import _with_message_group_id, set_config, set_config_values


def test_should_call_delete_codes_on_delete_verify_codes_task(notify_db_session, mocker):
    mocker.patch("app.celery.scheduled_tasks.delete_codes_older_created_more_than_a_day_ago")
    delete_verify_codes()
    assert scheduled_tasks.delete_codes_older_created_more_than_a_day_ago.call_count == 1


def test_should_call_delete_invotations_on_delete_invitations_task(notify_db_session, mocker):
    mocker.patch("app.celery.scheduled_tasks.delete_invitations_created_more_than_two_days_ago")
    delete_invitations()
    assert scheduled_tasks.delete_invitations_created_more_than_two_days_ago.call_count == 1


def test_should_update_scheduled_jobs_and_put_on_queue(mock_celery_task, sample_template):
    mocked = mock_celery_task(process_job)

    one_minute_in_the_past = datetime.utcnow() - timedelta(minutes=1)
    job = create_job(sample_template, job_status="scheduled", scheduled_for=one_minute_in_the_past)

    run_scheduled_jobs()

    updated_job = dao_get_job_by_id(job.id)
    assert updated_job.job_status == "pending"
    mocked.assert_called_with(
        [str(job.id)],
        queue="job-tasks",
        MessageGroupId=str(job.service_id),
    )


@pytest.mark.parametrize("pending_expiry_exceeded", (True, False))
def test_archive_pending_files_only_scopes_stale_files(sample_email_template, pending_expiry_exceeded, caplog):
    pending_file = create_template_email_file(
        template_id=sample_email_template.id,
        created_by_id=sample_email_template.created_by_id,
        pending=True,
        created_at=datetime.fromisoformat("2016-01-01 01:00:00.000000"),
        version=0,
    )
    pending_file_already_archived = create_template_email_file(
        template_id=sample_email_template.id,
        created_by_id=sample_email_template.created_by_id,
        pending=True,
        created_at=datetime.fromisoformat("2016-01-01 01:00:00.000000"),
        version=0,
        archived_at=datetime.fromisoformat("2016-01-01 03:30:00.000000"),
    )
    live_file = create_template_email_file(
        template_id=sample_email_template.id,
        created_by_id=sample_email_template.created_by_id,
        pending=False,
        created_at=datetime.fromisoformat("2016-01-01 01:00:00.000000"),
        version=0,
    )
    with freeze_time("2016-01-02 01:00:01.00000" if pending_expiry_exceeded else "2016-01-02 00:00:00.00000"):
        archive_pending_files()
    service_id = str(sample_email_template.service_id)
    template_id = str(sample_email_template.id)
    expected_archived_file = dao_get_template_email_file_by_id(
        service_id=service_id,
        template_id=template_id,
        template_email_file_id=str(pending_file.id),
    )
    expected_pending_file_already_archived = dao_get_template_email_file_by_id(
        service_id=service_id,
        template_id=template_id,
        template_email_file_id=str(pending_file_already_archived.id),
    )
    expected_live_file = dao_get_template_email_file_by_id(
        service_id=service_id,
        template_id=template_id,
        template_email_file_id=str(live_file.id),
    )
    assert not expected_live_file.archived_at
    assert expected_pending_file_already_archived.archived_at == datetime.fromisoformat("2016-01-01 03:30:00.000000")
    assert len(caplog.messages) == 1
    if pending_expiry_exceeded:
        assert expected_archived_file.archived_at == datetime.fromisoformat("2016-01-02 01:00:01.00000")
        assert expected_archived_file.created_at == datetime.fromisoformat("2016-01-01 01:00:00.000000")
        assert "Archived 1 files created more than 24 hours ago that are still in pending" in caplog.messages
    else:
        assert not expected_archived_file.archived_at
        assert "Archived 0 files created more than 24 hours ago that are still in pending" in caplog.messages


def test_should_update_all_scheduled_jobs_and_put_on_queue(sample_template, mock_celery_task):
    mocked = mock_celery_task(process_job)

    one_minute_in_the_past = datetime.utcnow() - timedelta(minutes=1)
    ten_minutes_in_the_past = datetime.utcnow() - timedelta(minutes=10)
    twenty_minutes_in_the_past = datetime.utcnow() - timedelta(minutes=20)
    job_1 = create_job(sample_template, job_status="scheduled", scheduled_for=one_minute_in_the_past)
    job_2 = create_job(sample_template, job_status="scheduled", scheduled_for=ten_minutes_in_the_past)
    job_3 = create_job(sample_template, job_status="scheduled", scheduled_for=twenty_minutes_in_the_past)

    run_scheduled_jobs()

    assert dao_get_job_by_id(job_1.id).job_status == "pending"
    assert dao_get_job_by_id(job_2.id).job_status == "pending"
    assert dao_get_job_by_id(job_2.id).job_status == "pending"

    service_id = str(sample_template.service_id)
    mocked.assert_has_calls(
        [
            call([str(job_3.id)], queue="job-tasks", MessageGroupId=service_id),
            call([str(job_2.id)], queue="job-tasks", MessageGroupId=service_id),
            call([str(job_1.id)], queue="job-tasks", MessageGroupId=service_id),
        ]
    )


def _expand_get_banded_result(provider_name, sr_sn_tn_seq):
    return tuple(
        BandedSlowProviderDeliveryReport(
            provider=provider_name,
            slow_ratio=slow_ratio,
            slow_notifications=slow_notifications,
            total_notifications=total_notifications,
            sent_after_ago=sent_after_ago,
            delivered_within=delivered_within,
        )
        for (slow_ratio, slow_notifications, total_notifications), (delivered_within, sent_after_ago) in zip(
            sr_sn_tn_seq, sorted(SMS_SLOW_DELIVERY_BANDS.keys()), strict=True
        )
    )


_slow_provider_bands_a = (
    (0.6, 6, 10),
    (0.06, 6, 100),
    (0.8, 16, 20),
    (0.0, 0, 0),
    (0.5, 30, 60),
)
_slow_provider_bands_b = (
    (0.1, 2, 20),
    (0.4, 10, 25),
    (0.1, 600, 6_000),
    (1.0, 1, 1),
    (0.95, 9_500, 10_000),
)
_non_slow_provider_bands_a = (
    (0.1, 2, 20),
    (0.2, 5, 25),
    (0.05, 300, 6_000),
    (0.25, 1, 10),
    (0.0, 0, 10_000),
)
_non_slow_provider_bands_b = (
    (0.05, 6, 120),
    (0.06, 6, 100),
    (0.1, 16, 160),
    (0.0, 0, 0),
    (0.05, 3, 60),
)
_non_slow_provider_bands_c = (
    (0.1, 2, 20),
    (0.04, 1, 25),
    (0.1, 600, 6_000),
    (0.0, 0, 1_000),
    (0.15, 1_500, 10_000),
)


@pytest.mark.parametrize(
    "reports_dict,expected_metric_deque_contents,expected_reduce_priority_calls",
    (
        # this might be produced by e.g. an empty database
        (
            {},
            [],
            [],
        ),
        # one provider slow reduces its priority
        (
            {
                "firetext": _expand_get_banded_result(
                    "firetext",
                    _slow_provider_bands_a,
                ),
                "mmg": _expand_get_banded_result(
                    "mmg",
                    _non_slow_provider_bands_a,
                ),
            },
            [
                Observation(pytest.approx(0.392), {"provider.name": "firetext"}),  # type: ignore[arg-type]
                Observation(pytest.approx(0.12), {"provider.name": "mmg"}),  # type: ignore[arg-type]
            ],
            [call("firetext", time_threshold=timedelta(seconds=300))],
        ),
        # one provider slow reduces its priority (prove not reports-order sensitive)
        (
            {
                "firetext": reversed(
                    _expand_get_banded_result(
                        "firetext",
                        _slow_provider_bands_a,
                    )
                ),
                "mmg": _expand_get_banded_result(
                    "mmg",
                    _non_slow_provider_bands_a,
                ),
            },
            [
                Observation(pytest.approx(0.392), {"provider.name": "firetext"}),  # type: ignore[arg-type]
                Observation(pytest.approx(0.12), {"provider.name": "mmg"}),  # type: ignore[arg-type]
            ],
            [call("firetext", time_threshold=timedelta(seconds=300))],
        ),
        # both providers slow reduce nothing
        (
            {
                "firetext": _expand_get_banded_result(
                    "firetext",
                    _slow_provider_bands_a,
                ),
                "mmg": _expand_get_banded_result(
                    "mmg",
                    _slow_provider_bands_b,
                ),
            },
            [
                Observation(pytest.approx(0.392), {"provider.name": "firetext"}),  # type: ignore[arg-type]
                Observation(pytest.approx(0.51), {"provider.name": "mmg"}),  # type: ignore[arg-type]
            ],
            [],
        ),
        # neither provider slow reduce nothing
        (
            {
                "firetext": _expand_get_banded_result(
                    "firetext",
                    _non_slow_provider_bands_b,
                ),
                "mmg": _expand_get_banded_result(
                    "mmg",
                    _non_slow_provider_bands_c,
                ),
            },
            [
                Observation(pytest.approx(0.052), {"provider.name": "firetext"}),  # type: ignore[arg-type]
                Observation(pytest.approx(0.078), {"provider.name": "mmg"}),  # type: ignore[arg-type]
            ],
            [],
        ),
        # one of three providers slow reduces its priority
        (
            {
                "firetext": _expand_get_banded_result(
                    "firetext",
                    _non_slow_provider_bands_b,
                ),
                "mmg": _expand_get_banded_result(
                    "mmg",
                    _non_slow_provider_bands_c,
                ),
                "foo": _expand_get_banded_result(
                    "foo",
                    _slow_provider_bands_a,
                ),
            },
            [
                Observation(pytest.approx(0.052), {"provider.name": "firetext"}),  # type: ignore[arg-type]
                Observation(pytest.approx(0.078), {"provider.name": "mmg"}),  # type: ignore[arg-type]
                Observation(pytest.approx(0.392), {"provider.name": "foo"}),  # type: ignore[arg-type]
            ],
            [call("foo", time_threshold=timedelta(seconds=300))],
        ),
        # two of three providers slow reduces both
        (
            {
                "firetext": _expand_get_banded_result(
                    "firetext",
                    _slow_provider_bands_b,
                ),
                "mmg": _expand_get_banded_result(
                    "mmg",
                    _non_slow_provider_bands_c,
                ),
                "foo": _expand_get_banded_result(
                    "foo",
                    _slow_provider_bands_a,
                ),
            },
            [
                Observation(pytest.approx(0.51), {"provider.name": "firetext"}),  # type: ignore[arg-type]
                Observation(pytest.approx(0.078), {"provider.name": "mmg"}),  # type: ignore[arg-type]
                Observation(pytest.approx(0.392), {"provider.name": "foo"}),  # type: ignore[arg-type]
            ],
            [
                call("firetext", time_threshold=timedelta(seconds=300)),
                call("foo", time_threshold=timedelta(seconds=300)),
            ],
        ),
    ),
)
def test_switch_current_sms_provider_on_slow_delivery(
    reports_dict, expected_metric_deque_contents, expected_reduce_priority_calls, mocker
):
    mock_get_banded = mocker.patch(
        "app.celery.scheduled_tasks.get_banded_slow_text_message_delivery_reports_by_provider",
        return_value=reports_dict,
    )
    mock_reduce_priority = mocker.patch("app.celery.scheduled_tasks.dao_reduce_sms_provider_priority")

    mock_banded_not_delivered_within_weighted_metric_deque = deque()
    mocker.patch(
        "app.metrics.provider._sms_banded_not_delivered_within_weighted_next_observations_deque",
        new=mock_banded_not_delivered_within_weighted_metric_deque,
    )

    assert switch_current_sms_provider_on_slow_delivery() is None

    assert mock_get_banded.mock_calls

    assert tuple(mock_banded_not_delivered_within_weighted_metric_deque) == tuple(expected_metric_deque_contents)

    assert mock_reduce_priority.mock_calls == expected_reduce_priority_calls


def test_switch_current_sms_provider_on_slow_delivery_altered_weights(mocker):
    mock_get_banded = mocker.patch(
        "app.celery.scheduled_tasks.get_banded_slow_text_message_delivery_reports_by_provider",
        return_value={
            "firetext": _expand_get_banded_result(
                "firetext",
                _slow_provider_bands_a,
            ),
            "mmg": _expand_get_banded_result(
                "mmg",
                _non_slow_provider_bands_a,
            ),
        },
    )
    mock_reduce_priority = mocker.patch("app.celery.scheduled_tasks.dao_reduce_sms_provider_priority")

    mock_banded_not_delivered_within_weighted_metric_deque = deque()
    mocker.patch(
        "app.metrics.provider._sms_banded_not_delivered_within_weighted_next_observations_deque",
        new=mock_banded_not_delivered_within_weighted_metric_deque,
    )

    new_weights = SMS_SLOW_DELIVERY_BANDS.copy()
    new_weights[(timedelta(seconds=120), timedelta(seconds=240))] = 0.01
    new_weights[(timedelta(seconds=240), timedelta(seconds=480))] = 100.0
    mocker.patch("app.celery.scheduled_tasks.SMS_SLOW_DELIVERY_BANDS", new=new_weights)

    assert switch_current_sms_provider_on_slow_delivery() is None

    assert mock_get_banded.mock_calls

    assert tuple(mock_banded_not_delivered_within_weighted_metric_deque) == (
        Observation(pytest.approx(0.0113387), {"provider.name": "firetext"}),
        Observation(pytest.approx(0.2456121), {"provider.name": "mmg"}),
    )

    # surprise! opposite from what we would have got without altering the weights
    assert mock_reduce_priority.mock_calls == [
        call("mmg", time_threshold=timedelta(seconds=300)),
    ]


@pytest.mark.parametrize("scale_weights", (False, True))
def test_switch_current_sms_provider_on_slow_delivery_scaled_weights(scale_weights, mocker):
    mock_get_banded = mocker.patch(
        "app.celery.scheduled_tasks.get_banded_slow_text_message_delivery_reports_by_provider",
        return_value={
            "firetext": _expand_get_banded_result(
                "firetext",
                _slow_provider_bands_a,
            ),
            "mmg": _expand_get_banded_result(
                "mmg",
                _non_slow_provider_bands_a,
            ),
        },
    )
    mock_reduce_priority = mocker.patch("app.celery.scheduled_tasks.dao_reduce_sms_provider_priority")

    mock_banded_not_delivered_within_weighted_metric_deque = deque()
    mocker.patch(
        "app.metrics.provider._sms_banded_not_delivered_within_weighted_next_observations_deque",
        new=mock_banded_not_delivered_within_weighted_metric_deque,
    )

    if scale_weights:
        new_weights = {k: v * 10 for k, v in SMS_SLOW_DELIVERY_BANDS.items()}
        mocker.patch("app.celery.scheduled_tasks.SMS_SLOW_DELIVERY_BANDS", new=new_weights)

    assert switch_current_sms_provider_on_slow_delivery() is None

    assert mock_get_banded.mock_calls

    # same results whether we alter the weights or not because all were identically scaled
    assert tuple(mock_banded_not_delivered_within_weighted_metric_deque) == (
        Observation(pytest.approx(0.392), {"provider.name": "firetext"}),
        Observation(pytest.approx(0.12), {"provider.name": "mmg"}),
    )
    assert mock_reduce_priority.mock_calls == [
        call("firetext", time_threshold=timedelta(seconds=300)),
    ]


def _observation_key(obs):
    return tuple(sorted(str(x) for x in obs.attributes.items())) if obs.attributes else ()


@pytest.mark.parametrize(
    "slow_delivery_config_option, expect_check_slow_delivery",
    (
        (
            False,
            False,
        ),
        (
            True,
            True,
        ),
    ),
)
def test_generate_sms_delivery_stats(slow_delivery_config_option, expect_check_slow_delivery, notify_api, mocker):
    mock_undelivered_notification_age_metric_deque = deque()
    mocker.patch(
        "app.metrics.notification._undelivered_notification_age_next_observations_deque",
        new=mock_undelivered_notification_age_metric_deque,
    )
    mock_sms_not_delivered_within_metric_deque = deque()
    mocker.patch(
        "app.metrics.provider._sms_legacy_not_delivered_within_next_observations_deque",
        new=mock_sms_not_delivered_within_metric_deque,
    )
    mock_sms_banded_not_delivered_within_metric_deque = deque()
    mocker.patch(
        "app.metrics.provider._sms_banded_not_delivered_within_next_observations_deque",
        new=mock_sms_banded_not_delivered_within_metric_deque,
    )
    mock_sms_banded_not_delivered_within_absolute_metric_deque = deque()
    mocker.patch(
        "app.metrics.provider._sms_banded_not_delivered_within_absolute_next_observations_deque",
        new=mock_sms_banded_not_delivered_within_absolute_metric_deque,
    )
    mock_sms_banded_not_delivered_within_total_metric_deque = deque()
    mocker.patch(
        "app.metrics.provider._sms_banded_not_delivered_within_total_next_observations_deque",
        new=mock_sms_banded_not_delivered_within_total_metric_deque,
    )
    mock_priority_metric_deque = deque()
    mocker.patch("app.metrics.provider._priority_next_observations_deque", new=mock_priority_metric_deque)
    mock_updated_at_metric_deque = deque()
    mocker.patch("app.metrics.provider._updated_at_next_observations_deque", new=mock_updated_at_metric_deque)
    mock_info_metric_deque = deque()
    mocker.patch("app.metrics.provider._info_next_observations_deque", new=mock_info_metric_deque)

    mock_get_recent_undelivered_notification_ages = mocker.patch(
        "app.celery.scheduled_tasks.get_recent_undelivered_notification_ages",
        return_value={
            ("mmg", "sms", "normal"): tuple(range(3)),
            ("mmg", "sms", "test"): tuple(range(6, 3, -1)),
            ("firetext", "sms", "normal"): tuple(range(10, 13)),
            ("ses", "email", "normal"): tuple(range(20, 23)),
        },
    )
    # reduce the volume of args/output we need to mock
    mocker.patch(
        "app.celery.scheduled_tasks.UNDELIVERED_NOTIFICATION_AGE_HISTOGRAM_BUCKETS",
        [20, 30, 40],
    )

    slow_delivery_reports = [
        SlowProviderDeliveryReport(provider="mmg", slow_ratio=0.4, slow_notifications=40, total_notifications=100),
        SlowProviderDeliveryReport(provider="firetext", slow_ratio=0.8, slow_notifications=80, total_notifications=100),
    ]
    mock_get_slow_text_message_delivery_reports_by_provider = mocker.patch(
        "app.celery.scheduled_tasks.get_slow_text_message_delivery_reports_by_provider",
        return_value=slow_delivery_reports,
    )

    banded_slow_delivery_reports = {
        "mmg": (
            BandedSlowProviderDeliveryReport(
                provider="mmg",
                slow_ratio=0.4,
                slow_notifications=40,
                total_notifications=100,
                sent_after_ago=timedelta(seconds=120),
                delivered_within=timedelta(seconds=60),
            ),
            BandedSlowProviderDeliveryReport(
                provider="mmg",
                slow_ratio=0.45,
                slow_notifications=45,
                total_notifications=100,
                sent_after_ago=timedelta(seconds=240),
                delivered_within=timedelta(seconds=120),
            ),
        ),
        "firetext": (
            BandedSlowProviderDeliveryReport(
                provider="firetext",
                slow_ratio=0.8,
                slow_notifications=80,
                total_notifications=100,
                sent_after_ago=timedelta(seconds=120),
                delivered_within=timedelta(seconds=60),
            ),
            BandedSlowProviderDeliveryReport(
                provider="firetext",
                slow_ratio=0.85,
                slow_notifications=85,
                total_notifications=100,
                sent_after_ago=timedelta(seconds=240),
                delivered_within=timedelta(seconds=120),
            ),
        ),
    }
    mock_get_banded_slow_text_message_delivery_reports_by_provider = mocker.patch(
        "app.celery.scheduled_tasks.get_banded_slow_text_message_delivery_reports_by_provider",
        return_value=banded_slow_delivery_reports,
    )

    mock_check_slow_delivery = mocker.patch(
        "app.celery.scheduled_tasks._check_slow_text_message_delivery_reports_and_raise_error_if_needed"
    )

    with set_config(notify_api, "CHECK_SLOW_TEXT_MESSAGE_DELIVERY", slow_delivery_config_option):
        generate_sms_delivery_stats()

    assert mock_get_recent_undelivered_notification_ages.call_args_list == [
        call((timedelta(seconds=20), timedelta(seconds=30), timedelta(seconds=40)), session=mock.ANY)
    ]

    assert mock_get_slow_text_message_delivery_reports_by_provider.call_args_list == [
        call(created_within_minutes=15, delivered_within_minutes=1),
        call(created_within_minutes=15, delivered_within_minutes=5),
        call(created_within_minutes=15, delivered_within_minutes=10),
    ]

    assert mock_get_banded_slow_text_message_delivery_reports_by_provider.call_args_list == [
        call(
            (
                (timedelta(seconds=30), timedelta(seconds=60)),
                (timedelta(seconds=60), timedelta(seconds=120)),
                (timedelta(seconds=120), timedelta(seconds=240)),
                (timedelta(seconds=240), timedelta(seconds=480)),
                (timedelta(seconds=480), timedelta(seconds=960)),
            ),
            session=mock.ANY,
        )
    ]

    assert mock_check_slow_delivery.call_args_list == (
        [call(slow_delivery_reports)] if expect_check_slow_delivery else []
    )

    # normalizing order of following Observations using _observation_key

    assert sorted(mock_undelivered_notification_age_metric_deque, key=_observation_key) == sorted(
        (
            Observation(
                20,
                {
                    "key.type": "normal",
                    "notification.type": "email",
                    "provider.name": "ses",
                    "time_window.evaluation": 40.0,
                    "le": 20.0,
                },
            ),
            Observation(
                10,
                {
                    "key.type": "normal",
                    "notification.type": "sms",
                    "provider.name": "firetext",
                    "time_window.evaluation": 40.0,
                    "le": 20.0,
                },
            ),
            Observation(
                0,
                {
                    "key.type": "normal",
                    "notification.type": "sms",
                    "provider.name": "mmg",
                    "time_window.evaluation": 40.0,
                    "le": 20.0,
                },
            ),
            Observation(
                21,
                {
                    "key.type": "normal",
                    "notification.type": "email",
                    "provider.name": "ses",
                    "time_window.evaluation": 40.0,
                    "le": 30.0,
                },
            ),
            Observation(
                11,
                {
                    "key.type": "normal",
                    "notification.type": "sms",
                    "provider.name": "firetext",
                    "time_window.evaluation": 40.0,
                    "le": 30.0,
                },
            ),
            Observation(
                1,
                {
                    "key.type": "normal",
                    "notification.type": "sms",
                    "provider.name": "mmg",
                    "time_window.evaluation": 40.0,
                    "le": 30.0,
                },
            ),
            Observation(
                22,
                {
                    "key.type": "normal",
                    "notification.type": "email",
                    "provider.name": "ses",
                    "time_window.evaluation": 40.0,
                    "le": 40.0,
                },
            ),
            Observation(
                12,
                {
                    "key.type": "normal",
                    "notification.type": "sms",
                    "provider.name": "firetext",
                    "time_window.evaluation": 40.0,
                    "le": 40.0,
                },
            ),
            Observation(
                2,
                {
                    "key.type": "normal",
                    "notification.type": "sms",
                    "provider.name": "mmg",
                    "time_window.evaluation": 40.0,
                    "le": 40.0,
                },
            ),
            Observation(
                6,
                {
                    "key.type": "test",
                    "notification.type": "sms",
                    "provider.name": "mmg",
                    "time_window.evaluation": 40.0,
                    "le": 20.0,
                },
            ),
            Observation(
                5,
                {
                    "key.type": "test",
                    "notification.type": "sms",
                    "provider.name": "mmg",
                    "time_window.evaluation": 40.0,
                    "le": 30.0,
                },
            ),
            Observation(
                4,
                {
                    "key.type": "test",
                    "notification.type": "sms",
                    "provider.name": "mmg",
                    "time_window.evaluation": 40.0,
                    "le": 40.0,
                },
            ),
        ),
        key=_observation_key,
    )

    assert sorted(mock_sms_not_delivered_within_metric_deque, key=_observation_key) == sorted(
        (
            Observation(0.4, {"provider.name": "mmg", "time_window.evaluation": 900, "time_window.delivery": 60}),
            Observation(0.8, {"provider.name": "firetext", "time_window.evaluation": 900, "time_window.delivery": 60}),
            Observation(0.4, {"provider.name": "mmg", "time_window.evaluation": 900, "time_window.delivery": 300}),
            Observation(0.8, {"provider.name": "firetext", "time_window.evaluation": 900, "time_window.delivery": 300}),
            Observation(0.4, {"provider.name": "mmg", "time_window.evaluation": 900, "time_window.delivery": 600}),
            Observation(0.8, {"provider.name": "firetext", "time_window.evaluation": 900, "time_window.delivery": 600}),
        ),
        key=_observation_key,
    )

    assert sorted(mock_sms_banded_not_delivered_within_metric_deque, key=_observation_key) == sorted(
        (
            Observation(
                0.8,
                {
                    "provider.name": "firetext",
                    "time_window.evaluation": 60.0,
                    "time_window.delivery": 60.0,
                    "time_window.delay": 60.0,
                },
            ),
            Observation(
                0.85,
                {
                    "provider.name": "firetext",
                    "time_window.evaluation": 120.0,
                    "time_window.delivery": 120.0,
                    "time_window.delay": 120.0,
                },
            ),
            Observation(
                0.4,
                {
                    "provider.name": "mmg",
                    "time_window.evaluation": 60.0,
                    "time_window.delivery": 60.0,
                    "time_window.delay": 60.0,
                },
            ),
            Observation(
                0.45,
                {
                    "provider.name": "mmg",
                    "time_window.evaluation": 120.0,
                    "time_window.delivery": 120.0,
                    "time_window.delay": 120.0,
                },
            ),
        ),
        key=_observation_key,
    )

    assert sorted(mock_sms_banded_not_delivered_within_absolute_metric_deque, key=_observation_key) == sorted(
        (
            Observation(
                80,
                {
                    "provider.name": "firetext",
                    "time_window.evaluation": 60.0,
                    "time_window.delivery": 60.0,
                    "time_window.delay": 60.0,
                },
            ),
            Observation(
                85,
                {
                    "provider.name": "firetext",
                    "time_window.evaluation": 120.0,
                    "time_window.delivery": 120.0,
                    "time_window.delay": 120.0,
                },
            ),
            Observation(
                40,
                {
                    "provider.name": "mmg",
                    "time_window.evaluation": 60.0,
                    "time_window.delivery": 60.0,
                    "time_window.delay": 60.0,
                },
            ),
            Observation(
                45,
                {
                    "provider.name": "mmg",
                    "time_window.evaluation": 120.0,
                    "time_window.delivery": 120.0,
                    "time_window.delay": 120.0,
                },
            ),
        ),
        key=_observation_key,
    )

    assert sorted(mock_sms_banded_not_delivered_within_total_metric_deque, key=_observation_key) == sorted(
        (
            Observation(
                100,
                {
                    "provider.name": "firetext",
                    "time_window.evaluation": 60.0,
                    "time_window.delivery": 60.0,
                    "time_window.delay": 60.0,
                },
            ),
            Observation(
                100,
                {
                    "provider.name": "firetext",
                    "time_window.evaluation": 120.0,
                    "time_window.delivery": 120.0,
                    "time_window.delay": 120.0,
                },
            ),
            Observation(
                100,
                {
                    "provider.name": "mmg",
                    "time_window.evaluation": 60.0,
                    "time_window.delivery": 60.0,
                    "time_window.delay": 60.0,
                },
            ),
            Observation(
                100,
                {
                    "provider.name": "mmg",
                    "time_window.evaluation": 120.0,
                    "time_window.delivery": 120.0,
                    "time_window.delay": 120.0,
                },
            ),
        ),
        key=_observation_key,
    )

    assert sorted(mock_priority_metric_deque, key=_observation_key) == sorted(
        (
            Observation(0, {"provider.name": "firetext"}),
            Observation(100, {"provider.name": "mmg"}),
        ),
        key=_observation_key,
    )

    assert sorted(mock_updated_at_metric_deque, key=_observation_key) == sorted(
        (
            Observation(RestrictedAny(lambda x: x < datetime.utcnow().timestamp()), {"provider.name": "firetext"}),
            Observation(RestrictedAny(lambda x: x < datetime.utcnow().timestamp()), {"provider.name": "mmg"}),
        ),
        key=_observation_key,
    )

    assert sorted(mock_info_metric_deque, key=_observation_key) == sorted(
        (
            Observation(
                1,
                {
                    "provider.name": "firetext",
                    "provider.active": True,
                    "provider.supports_international": False,
                    "notification.type": "sms",
                },
            ),
            Observation(
                1,
                {
                    "provider.name": "mmg",
                    "provider.active": True,
                    "provider.supports_international": True,
                    "notification.type": "sms",
                },
            ),
        ),
        key=_observation_key,
    )


@pytest.mark.parametrize("consecutive_failures,should_log", ((1, False), (9, False), (10, True)))
def test_check_slow_text_message_delivery_reports_and_raise_error_if_needed(
    mocker, caplog, notify_api, consecutive_failures, should_log
):
    mock_incr = mocker.patch("app.celery.scheduled_tasks.redis_store.incr")
    mock_set = mocker.patch("app.celery.scheduled_tasks.redis_store.set")
    mock_incr.return_value = 1

    with set_config(notify_api, "REDIS_ENABLED", True):
        # Below 10% threshold, should not trigger logs and should set redis cache key to 0
        for _ in range(consecutive_failures):
            mock_incr.return_value = consecutive_failures
            mock_set.reset_mock()
            _check_slow_text_message_delivery_reports_and_raise_error_if_needed(
                [
                    SlowProviderDeliveryReport(
                        provider="mmg", slow_ratio=0.10, slow_notifications=10, total_notifications=100
                    ),
                    SlowProviderDeliveryReport(
                        provider="firetext", slow_ratio=0.09, slow_notifications=9, total_notifications=100
                    ),
                ]
            )
            assert (
                "Over 10% of text messages sent in the last 25 minutes have taken over 5 minutes to deliver."
                not in caplog.messages
            )
            assert mock_set.call_args_list == [mocker.call("slow-sms-delivery:number-of-times-over-threshold", 0)]

        # At 10%+, should increment redis and log an error when it's the fifth consecutive call.
        for _ in range(consecutive_failures):
            mock_incr.reset_mock()
            mock_incr.return_value = consecutive_failures
            _check_slow_text_message_delivery_reports_and_raise_error_if_needed(
                [
                    SlowProviderDeliveryReport(
                        provider="mmg", slow_ratio=0.10, slow_notifications=10, total_notifications=100
                    ),
                    SlowProviderDeliveryReport(
                        provider="firetext", slow_ratio=0.10, slow_notifications=10, total_notifications=100
                    ),
                ]
            )
            assert (
                "Over 10% of text messages sent in the last 25 minutes have taken over 5 minutes to deliver."
                in caplog.messages
            ) is should_log
            assert mock_incr.call_args_list == [mocker.call("slow-sms-delivery:number-of-times-over-threshold")]


def test_check_job_status_task_calls_process_incomplete_jobs(mock_celery_task, sample_template):
    mock_celery = mock_celery_task(process_incomplete_jobs)
    job = create_job(
        template=sample_template,
        notification_count=3,
        created_at=datetime.utcnow() - timedelta(minutes=31),
        processing_started=datetime.utcnow() - timedelta(minutes=31),
        job_status=JOB_STATUS_IN_PROGRESS,
    )
    create_notification(template=sample_template, job=job)
    check_job_status()

    mock_celery.assert_called_once_with([[str(job.id)]], queue=QueueNames.JOBS)


def test_check_job_status_task_calls_process_incomplete_jobs_when_scheduled_job_is_not_complete(
    mock_celery_task, sample_template
):
    mock_celery = mock_celery_task(process_incomplete_jobs)
    job = create_job(
        template=sample_template,
        notification_count=3,
        created_at=datetime.utcnow() - timedelta(hours=2),
        scheduled_for=datetime.utcnow() - timedelta(minutes=31),
        processing_started=datetime.utcnow() - timedelta(minutes=31),
        job_status=JOB_STATUS_IN_PROGRESS,
    )
    check_job_status()

    mock_celery.assert_called_once_with([[str(job.id)]], queue=QueueNames.JOBS)


def test_check_job_status_task_calls_process_incomplete_jobs_for_pending_scheduled_jobs(
    mock_celery_task, sample_template
):
    mock_celery = mock_celery_task(process_incomplete_jobs)
    job = create_job(
        template=sample_template,
        notification_count=3,
        created_at=datetime.utcnow() - timedelta(hours=2),
        scheduled_for=datetime.utcnow() - timedelta(minutes=31),
        job_status=JOB_STATUS_PENDING,
    )

    check_job_status()

    mock_celery.assert_called_once_with([[str(job.id)]], queue=QueueNames.JOBS)


def test_check_job_status_task_does_not_call_process_incomplete_jobs_for_non_scheduled_pending_jobs(
    mock_celery_task,
    sample_template,
):
    mock_celery = mock_celery_task(process_incomplete_jobs)
    create_job(
        template=sample_template,
        notification_count=3,
        created_at=datetime.utcnow() - timedelta(hours=2),
        job_status=JOB_STATUS_PENDING,
    )
    check_job_status()

    assert not mock_celery.called


def test_check_job_status_task_calls_process_incomplete_jobs_for_multiple_jobs(mock_celery_task, sample_template):
    mock_celery = mock_celery_task(process_incomplete_jobs)
    job = create_job(
        template=sample_template,
        notification_count=3,
        created_at=datetime.utcnow() - timedelta(hours=2),
        scheduled_for=datetime.utcnow() - timedelta(minutes=31),
        processing_started=datetime.utcnow() - timedelta(minutes=31),
        job_status=JOB_STATUS_IN_PROGRESS,
    )
    job_2 = create_job(
        template=sample_template,
        notification_count=3,
        created_at=datetime.utcnow() - timedelta(hours=2),
        scheduled_for=datetime.utcnow() - timedelta(minutes=31),
        processing_started=datetime.utcnow() - timedelta(minutes=31),
        job_status=JOB_STATUS_IN_PROGRESS,
    )
    check_job_status()

    mock_celery.assert_called_once_with([[str(job.id), str(job_2.id)]], queue=QueueNames.JOBS)


def test_check_job_status_task_only_sends_old_tasks(mock_celery_task, sample_template):
    mock_celery = mock_celery_task(process_incomplete_jobs)
    job = create_job(
        template=sample_template,
        notification_count=3,
        created_at=datetime.utcnow() - timedelta(hours=2),
        scheduled_for=datetime.utcnow() - timedelta(minutes=31),
        processing_started=datetime.utcnow() - timedelta(minutes=31),
        job_status=JOB_STATUS_IN_PROGRESS,
    )
    create_job(
        template=sample_template,
        notification_count=3,
        created_at=datetime.utcnow() - timedelta(minutes=31),
        processing_started=datetime.utcnow() - timedelta(minutes=29),
        job_status=JOB_STATUS_IN_PROGRESS,
    )
    create_job(
        template=sample_template,
        notification_count=3,
        created_at=datetime.utcnow() - timedelta(minutes=50),
        scheduled_for=datetime.utcnow() - timedelta(minutes=29),
        job_status=JOB_STATUS_PENDING,
    )
    check_job_status()

    # jobs 2 and 3 were created less than 30 minutes ago, so are not sent to Celery task
    mock_celery.assert_called_once_with([[str(job.id)]], queue=QueueNames.JOBS)


def test_check_job_status_task_sets_jobs_to_error(mock_celery_task, sample_template):
    mock_celery = mock_celery_task(process_incomplete_jobs)
    job = create_job(
        template=sample_template,
        notification_count=3,
        created_at=datetime.utcnow() - timedelta(hours=2),
        scheduled_for=datetime.utcnow() - timedelta(minutes=31),
        processing_started=datetime.utcnow() - timedelta(minutes=31),
        job_status=JOB_STATUS_IN_PROGRESS,
    )
    job_2 = create_job(
        template=sample_template,
        notification_count=3,
        created_at=datetime.utcnow() - timedelta(minutes=31),
        processing_started=datetime.utcnow() - timedelta(minutes=29),
        job_status=JOB_STATUS_IN_PROGRESS,
    )
    check_job_status()

    # job 2 not in celery task
    mock_celery.assert_called_once_with([[str(job.id)]], queue=QueueNames.JOBS)
    assert job.job_status == JOB_STATUS_ERROR
    assert job_2.job_status == JOB_STATUS_IN_PROGRESS


def test_replay_created_notifications(sample_service, mock_celery_task):
    with _with_message_group_id(deliver_email, str(sample_service.id)):
        email_delivery_queue = mock_celery_task(deliver_email)

    with _with_message_group_id(deliver_sms, str(sample_service.id)):
        sms_delivery_queue = mock_celery_task(deliver_sms)

    sms_template = create_template(service=sample_service, template_type="sms")
    email_template = create_template(service=sample_service, template_type="email")
    older_than = (60 * 60) + (60 * 15)  # 1 hour 15 minutes
    # notifications expected to be resent
    old_sms = create_notification(
        template=sms_template, created_at=datetime.utcnow() - timedelta(seconds=older_than), status="created"
    )
    old_email = create_notification(
        template=email_template, created_at=datetime.utcnow() - timedelta(seconds=older_than), status="created"
    )
    # notifications that are not to be resent
    create_notification(
        template=sms_template, created_at=datetime.utcnow() - timedelta(seconds=older_than), status="sending"
    )
    create_notification(
        template=email_template, created_at=datetime.utcnow() - timedelta(seconds=older_than), status="delivered"
    )
    create_notification(template=sms_template, created_at=datetime.utcnow(), status="created")
    create_notification(template=email_template, created_at=datetime.utcnow(), status="created")

    replay_created_notifications()
    email_delivery_queue.assert_called_once_with(
        [str(old_email.id)], queue="send-email-tasks", MessageGroupId=str(sample_service.id)
    )
    sms_delivery_queue.assert_called_once_with(
        [str(old_sms.id)], queue="send-sms-tasks", MessageGroupId=str(sample_service.id)
    )


def test_replay_created_notifications_get_pdf_for_templated_letter_tasks_for_letters_not_ready_to_send(
    sample_letter_template, mock_celery_task
):
    mock_task = mock_celery_task(get_pdf_for_templated_letter)
    create_notification(
        template=sample_letter_template, billable_units=0, created_at=datetime.utcnow() - timedelta(hours=4)
    )

    create_notification(
        template=sample_letter_template, billable_units=0, created_at=datetime.utcnow() - timedelta(minutes=20)
    )
    notification_1 = create_notification(
        template=sample_letter_template, billable_units=0, created_at=datetime.utcnow() - timedelta(hours=1, minutes=20)
    )
    notification_2 = create_notification(
        template=sample_letter_template, billable_units=0, created_at=datetime.utcnow() - timedelta(hours=5)
    )

    replay_created_notifications()

    service_id = str(sample_letter_template.service_id)
    calls = [
        call([str(notification_1.id)], queue=QueueNames.CREATE_LETTERS_PDF, MessageGroupId=service_id),
        call([str(notification_2.id)], queue=QueueNames.CREATE_LETTERS_PDF, MessageGroupId=service_id),
    ]
    mock_task.assert_has_calls(calls, any_order=True)


def test_check_job_status_task_does_not_raise_error(sample_template):
    create_job(
        template=sample_template,
        notification_count=3,
        created_at=datetime.utcnow() - timedelta(hours=2),
        scheduled_for=datetime.utcnow() - timedelta(minutes=31),
        processing_started=datetime.utcnow() - timedelta(minutes=31),
        job_status=JOB_STATUS_FINISHED,
    )
    create_job(
        template=sample_template,
        notification_count=3,
        created_at=datetime.utcnow() - timedelta(minutes=31),
        processing_started=datetime.utcnow() - timedelta(minutes=31),
        job_status=JOB_STATUS_FINISHED,
    )

    check_job_status()


@freeze_time("2019-05-30 14:00:00")
def test_check_if_letters_still_pending_virus_check_restarts_scan_for_stuck_letters(mocker, sample_letter_template):
    mock_file_exists = mocker.patch("app.aws.s3.file_exists", return_value=True)
    mock_create_ticket = mocker.spy(NotifySupportTicket, "__init__")
    mock_celery = mocker.patch("app.celery.scheduled_tasks.notify_celery.send_task")

    create_notification(
        template=sample_letter_template,
        status=NOTIFICATION_PENDING_VIRUS_CHECK,
        created_at=datetime.utcnow() - timedelta(minutes=15, seconds=1),
        reference="one",
    )
    create_notification(
        template=sample_letter_template,
        status=NOTIFICATION_PENDING_VIRUS_CHECK,
        created_at=datetime.utcnow() - timedelta(minutes=14, seconds=59),
        reference="still has time to send",
    )
    create_notification(
        template=sample_letter_template,
        status=NOTIFICATION_PENDING_VIRUS_CHECK,
        created_at=datetime.utcnow() - timedelta(minutes=30, seconds=1),
        reference="too old for us to bother with",
    )
    expected_filename = "NOTIFY.ONE.D.2.C.20190530134459.PDF"

    check_if_letters_still_pending_virus_check()

    mock_file_exists.assert_called_once_with("test-letters-scan", expected_filename)

    mock_celery.assert_called_once_with(
        name=TaskNames.SCAN_FILE,
        kwargs={"filename": expected_filename},
        queue=QueueNames.ANTIVIRUS,
        MessageGroupId=str(sample_letter_template.service_id),
    )

    assert mock_create_ticket.called is False


@freeze_time("2019-05-30 14:00:00")
def test_check_if_letters_still_pending_virus_check_raises_zendesk_if_files_cant_be_found(
    sample_letter_template, mocker
):
    mock_file_exists = mocker.patch("app.aws.s3.file_exists", return_value=False)
    mock_create_ticket = mocker.spy(NotifySupportTicket, "__init__")
    mock_celery = mocker.patch("app.celery.scheduled_tasks.notify_celery.send_task")
    mock_send_ticket_to_zendesk = mocker.patch(
        "app.celery.scheduled_tasks.zendesk_client.send_ticket_to_zendesk",
        autospec=True,
    )

    create_notification(
        template=sample_letter_template,
        status=NOTIFICATION_PENDING_VIRUS_CHECK,
        created_at=datetime.utcnow() - timedelta(seconds=600),
        reference="ignore as still has time",
    )
    create_notification(
        template=sample_letter_template,
        status=NOTIFICATION_DELIVERED,
        created_at=datetime.utcnow() - timedelta(seconds=1000),
        reference="ignore as status in delivered",
    )
    notification_1 = create_notification(
        template=sample_letter_template,
        status=NOTIFICATION_PENDING_VIRUS_CHECK,
        created_at=datetime.utcnow() - timedelta(seconds=901),
        reference="one",
    )
    notification_2 = create_notification(
        template=sample_letter_template,
        status=NOTIFICATION_PENDING_VIRUS_CHECK,
        created_at=datetime.utcnow() - timedelta(seconds=1000),
        reference="two",
    )

    check_if_letters_still_pending_virus_check()

    assert mock_file_exists.call_count == 2
    mock_file_exists.assert_has_calls(
        [
            call("test-letters-scan", "NOTIFY.ONE.D.2.C.20190530134459.PDF"),
            call("test-letters-scan", "NOTIFY.TWO.D.2.C.20190530134320.PDF"),
        ],
        any_order=True,
    )
    assert mock_celery.called is False

    mock_create_ticket.assert_called_once_with(
        ANY,
        subject="[test] Letters still pending virus check",
        message=ANY,
        ticket_type="task",
        notify_ticket_type=NotifyTicketType.TECHNICAL,
        notify_task_type="notify_task_letters_pending_scan",
    )
    ticket_message = mock_create_ticket.call_args.kwargs["message"]
    assert "2 precompiled letters have been pending-virus-check" in ticket_message
    assert f"{(str(notification_1.id), notification_1.reference)}" in ticket_message
    assert f"{(str(notification_2.id), notification_2.reference)}" in ticket_message
    assert "have reached the maximum number of retries" not in ticket_message
    assert "We couldn't find them in the scan bucket" in ticket_message
    mock_send_ticket_to_zendesk.assert_called_once()


@freeze_time("2026-05-30 14:00:00")
def test_check_if_letters_still_pending_virus_check_with_letters_both_missing_from_scan_bucket_and_in_it(
    sample_letter_template,
    mocker,
):
    mock_file_exists = mocker.patch("app.aws.s3.file_exists", side_effect=[False, True])
    mock_create_ticket = mocker.spy(NotifySupportTicket, "__init__")
    mock_celery = mocker.patch("app.celery.scheduled_tasks.notify_celery.send_task")
    mock_send_ticket_to_zendesk = mocker.patch(
        "app.celery.scheduled_tasks.zendesk_client.send_ticket_to_zendesk",
        autospec=True,
    )
    notification_1 = create_notification(
        template=sample_letter_template,
        status=NOTIFICATION_PENDING_VIRUS_CHECK,
        created_at=datetime.utcnow() - timedelta(seconds=901),
        reference="one",
    )
    notification_2 = create_notification(
        template=sample_letter_template,
        status=NOTIFICATION_PENDING_VIRUS_CHECK,
        created_at=datetime.utcnow() - timedelta(seconds=1000),
        reference="two",
    )

    check_if_letters_still_pending_virus_check()

    assert mock_file_exists.call_count == 2
    mock_file_exists.assert_has_calls(
        [
            call("test-letters-scan", "NOTIFY.ONE.D.2.C.20260530134459.PDF"),
            call("test-letters-scan", "NOTIFY.TWO.D.2.C.20260530134320.PDF"),
        ],
        any_order=True,
    )

    mock_celery.assert_called_once_with(
        name=TaskNames.SCAN_FILE,
        kwargs={"filename": "NOTIFY.ONE.D.2.C.20260530134459.PDF"},
        queue=QueueNames.ANTIVIRUS,
        MessageGroupId=str(sample_letter_template.service_id),
    )

    mock_create_ticket.assert_called_once_with(
        ANY,
        subject="[test] Letters still pending virus check",
        message=ANY,
        ticket_type="task",
        notify_ticket_type=NotifyTicketType.TECHNICAL,
        notify_task_type="notify_task_letters_pending_scan",
    )
    ticket_message = mock_create_ticket.call_args.kwargs["message"]
    assert "1 precompiled letters have been pending-virus-check" in ticket_message
    assert f"{(str(notification_1.id), notification_1.reference)}" not in ticket_message
    assert f"{(str(notification_2.id), notification_2.reference)}" in ticket_message
    assert "have reached the maximum number of retries" not in ticket_message
    assert "We couldn't find them in the scan bucket" in ticket_message

    mock_send_ticket_to_zendesk.assert_called_once()


def test_check_if_letters_still_pending_virus_check_nightly_raises_error_if_args_in_wrong_order():
    with pytest.raises(ValueError):
        check_if_letters_still_pending_virus_check_nightly(
            max_minutes_ago_to_check_only=500,
            max_minutes_ago_to_check_and_rescan=1000,
        )


@freeze_time("2026-05-30 14:00:00")
def test_check_if_letters_still_pending_virus_check_nightly_when_all_letters_can_be_processed(
    sample_letter_template,
    mocker,
):
    mock_file_exists = mocker.patch("app.aws.s3.file_exists", return_value=True)
    mock_create_ticket = mocker.spy(NotifySupportTicket, "__init__")
    mock_celery = mocker.patch("app.celery.scheduled_tasks.notify_celery.send_task")

    create_notification(
        template=sample_letter_template,
        status=NOTIFICATION_PENDING_VIRUS_CHECK,
        created_at=datetime.utcnow() - timedelta(minutes=15, seconds=1),
        reference="one",
    )
    create_notification(
        template=sample_letter_template,
        status=NOTIFICATION_PENDING_VIRUS_CHECK,
        created_at=datetime.utcnow() - timedelta(minutes=14, seconds=59),
        reference="still has time to send",
    )
    expected_filename = "NOTIFY.ONE.D.2.C.20260530134459.PDF"

    check_if_letters_still_pending_virus_check_nightly()

    mock_file_exists.assert_called_once_with("test-letters-scan", expected_filename)

    mock_celery.assert_called_once_with(
        name=TaskNames.SCAN_FILE,
        kwargs={"filename": expected_filename},
        queue=QueueNames.ANTIVIRUS,
        MessageGroupId=str(sample_letter_template.service_id),
    )
    assert mock_create_ticket.called is False


@freeze_time("2026-05-30 14:00:00")
def test_check_if_letters_still_pending_virus_check_nightly_alerts_on_old_letters_that_wont_be_retried(
    sample_letter_template,
    mocker,
):
    mock_file_exists = mocker.patch("app.aws.s3.file_exists", return_value=False)
    mock_create_ticket = mocker.spy(NotifySupportTicket, "__init__")
    mock_celery = mocker.patch("app.celery.scheduled_tasks.notify_celery.send_task")
    mock_send_ticket_to_zendesk = mocker.patch(
        "app.celery.scheduled_tasks.zendesk_client.send_ticket_to_zendesk",
        autospec=True,
    )

    create_notification(
        template=sample_letter_template,
        status=NOTIFICATION_DELIVERED,
        created_at=datetime.utcnow() - timedelta(days=4),
        reference="ignore as status in delivered",
    )
    notification_1 = create_notification(
        template=sample_letter_template,
        status=NOTIFICATION_PENDING_VIRUS_CHECK,
        created_at=datetime.utcnow() - timedelta(days=3, seconds=1),
        reference="one",
    )
    notification_2 = create_notification(
        template=sample_letter_template,
        status=NOTIFICATION_PENDING_VIRUS_CHECK,
        created_at=datetime.utcnow() - timedelta(days=5),
        reference="two",
    )

    check_if_letters_still_pending_virus_check_nightly()

    assert not mock_file_exists.called
    assert not mock_celery.called

    mock_create_ticket.assert_called_once_with(
        ANY,
        subject="[test] Letters still pending virus check",
        message=ANY,
        ticket_type="task",
        notify_ticket_type=NotifyTicketType.TECHNICAL,
        notify_task_type="notify_task_letters_pending_scan",
    )
    ticket_message = mock_create_ticket.call_args.kwargs["message"]
    assert "2 precompiled letters have been pending-virus-check" in ticket_message
    assert f"{(str(notification_1.id), notification_1.reference)}" in ticket_message
    assert f"{(str(notification_2.id), notification_2.reference)}" in ticket_message
    assert "have reached the maximum number of retries" in ticket_message
    assert "We couldn't find them in the scan bucket" not in ticket_message
    mock_send_ticket_to_zendesk.assert_called_once()


@freeze_time("2026-05-30 14:00:00")
def test_check_if_letters_still_pending_virus_check_nightly_warns_about_letters_not_in_scan_bucket(
    sample_letter_template,
    mocker,
):
    mock_file_exists = mocker.patch("app.aws.s3.file_exists", side_effect=[False, True])
    mock_create_ticket = mocker.spy(NotifySupportTicket, "__init__")
    mock_celery = mocker.patch("app.celery.scheduled_tasks.notify_celery.send_task")
    mock_send_ticket_to_zendesk = mocker.patch(
        "app.celery.scheduled_tasks.zendesk_client.send_ticket_to_zendesk",
        autospec=True,
    )
    notification_1 = create_notification(
        template=sample_letter_template,
        status=NOTIFICATION_PENDING_VIRUS_CHECK,
        created_at=datetime.utcnow() - timedelta(seconds=901),
        reference="one",
    )
    # notification_2 is returned first from dao function, so is the file not found
    notification_2 = create_notification(
        template=sample_letter_template,
        status=NOTIFICATION_PENDING_VIRUS_CHECK,
        created_at=datetime.utcnow() - timedelta(seconds=1000),
        reference="two",
    )

    check_if_letters_still_pending_virus_check_nightly()

    assert mock_file_exists.call_count == 2
    mock_file_exists.assert_has_calls(
        [
            call("test-letters-scan", "NOTIFY.ONE.D.2.C.20260530134459.PDF"),
            call("test-letters-scan", "NOTIFY.TWO.D.2.C.20260530134320.PDF"),
        ],
        any_order=True,
    )

    mock_celery.assert_called_once_with(
        name=TaskNames.SCAN_FILE,
        kwargs={"filename": "NOTIFY.ONE.D.2.C.20260530134459.PDF"},
        queue=QueueNames.ANTIVIRUS,
        MessageGroupId=str(sample_letter_template.service_id),
    )

    mock_create_ticket.assert_called_once_with(
        ANY,
        subject="[test] Letters still pending virus check",
        message=ANY,
        ticket_type="task",
        notify_ticket_type=NotifyTicketType.TECHNICAL,
        notify_task_type="notify_task_letters_pending_scan",
    )
    ticket_message = mock_create_ticket.call_args.kwargs["message"]
    assert "1 precompiled letters have been pending-virus-check" in ticket_message
    assert f"{(str(notification_1.id), notification_1.reference)}" not in ticket_message
    assert f"{(str(notification_2.id), notification_2.reference)}" in ticket_message
    assert "have reached the maximum number of retries" not in ticket_message
    assert "We couldn't find them in the scan bucket" in ticket_message

    mock_send_ticket_to_zendesk.assert_called_once()


@freeze_time("2026-05-30 14:00:00")
def test_check_if_letters_still_pending_virus_check_nightly_with_both_types_of_zendesk_warning(
    sample_letter_template,
    mocker,
):
    mock_file_exists = mocker.patch("app.aws.s3.file_exists", return_value=False)
    mock_create_ticket = mocker.spy(NotifySupportTicket, "__init__")
    mock_celery = mocker.patch("app.celery.scheduled_tasks.notify_celery.send_task")
    mock_send_ticket_to_zendesk = mocker.patch(
        "app.celery.scheduled_tasks.zendesk_client.send_ticket_to_zendesk",
        autospec=True,
    )
    # notification_1 is too old to be rescanned
    notification_1 = create_notification(
        template=sample_letter_template,
        status=NOTIFICATION_PENDING_VIRUS_CHECK,
        created_at=datetime.utcnow() - timedelta(days=4),
        reference="one",
    )
    # notification_2 cannot be found in the scan bucket
    notification_2 = create_notification(
        template=sample_letter_template,
        status=NOTIFICATION_PENDING_VIRUS_CHECK,
        created_at=datetime.utcnow() - timedelta(seconds=1000),
        reference="two",
    )

    check_if_letters_still_pending_virus_check_nightly()

    assert mock_file_exists.call_count == 1
    mock_file_exists.assert_has_calls(
        [
            call("test-letters-scan", "NOTIFY.TWO.D.2.C.20260530134320.PDF"),
        ],
    )

    assert mock_celery.called is False

    mock_create_ticket.assert_called_once_with(
        ANY,
        subject="[test] Letters still pending virus check",
        message=ANY,
        ticket_type="task",
        notify_ticket_type=NotifyTicketType.TECHNICAL,
        notify_task_type="notify_task_letters_pending_scan",
    )
    normalized_ticket_message = " ".join(mock_create_ticket.call_args.kwargs["message"].split())
    assert "1 precompiled letters have been pending-virus-check for over 15 minutes" in normalized_ticket_message
    assert "1 precompiled letters have been pending-virus-check for over 3 days" in normalized_ticket_message
    assert f"{(str(notification_1.id), notification_1.reference)}" in normalized_ticket_message
    assert f"{(str(notification_2.id), notification_2.reference)}" in normalized_ticket_message
    assert "have reached the maximum number of retries" in normalized_ticket_message
    assert "We couldn't find them in the scan bucket" in normalized_ticket_message

    mock_send_ticket_to_zendesk.assert_called_once()


@freeze_time("2019-05-30 14:00:00")
def test_check_if_letters_still_in_created_during_bst(sample_letter_template, caplog, mocker):
    mock_create_ticket = mocker.spy(NotifySupportTicket, "__init__")
    mock_send_ticket_to_zendesk = mocker.patch(
        "app.celery.scheduled_tasks.zendesk_client.send_ticket_to_zendesk",
        autospec=True,
    )

    with caplog.at_level("ERROR"):
        create_notification(template=sample_letter_template, created_at=datetime(2019, 5, 1, 12, 0))
        create_notification(template=sample_letter_template, created_at=datetime(2019, 5, 29, 16, 29))
        create_notification(template=sample_letter_template, created_at=datetime(2019, 5, 29, 16, 30))
        create_notification(template=sample_letter_template, created_at=datetime(2019, 5, 29, 17, 29))
        create_notification(
            template=sample_letter_template, status="delivered", created_at=datetime(2019, 5, 28, 10, 0)
        )
        create_notification(template=sample_letter_template, created_at=datetime(2019, 5, 30, 10, 0))

        check_if_letters_still_in_created()

    assert "2 letter notifications created before 17:30 yesterday still have 'created' status" in caplog.messages
    mock_create_ticket.assert_called_with(
        ANY,
        message=(
            "2 letters were created before 17.30 yesterday and still have 'created' status. "
            "Follow runbook to resolve: "
            "https://github.com/alphagov/notifications-manuals/wiki/Support-Runbook#deal-with-letters-still-in-created."
        ),
        subject="[test] Letters still in 'created' status",
        ticket_type="task",
        notify_ticket_type=NotifyTicketType.TECHNICAL,
        notify_task_type="notify_task_letters_created_status",
    )
    mock_send_ticket_to_zendesk.assert_called_once()


@freeze_time("2019-01-30 14:00:00")
def test_check_if_letters_still_in_created_during_utc(sample_letter_template, caplog, mocker):
    mock_create_ticket = mocker.spy(NotifySupportTicket, "__init__")
    mock_send_ticket_to_zendesk = mocker.patch(
        "app.celery.scheduled_tasks.zendesk_client.send_ticket_to_zendesk",
        autospec=True,
    )

    with caplog.at_level("ERROR"):
        create_notification(template=sample_letter_template, created_at=datetime(2018, 12, 1, 12, 0))
        create_notification(template=sample_letter_template, created_at=datetime(2019, 1, 29, 17, 29))
        create_notification(template=sample_letter_template, created_at=datetime(2019, 1, 29, 17, 30))
        create_notification(template=sample_letter_template, created_at=datetime(2019, 1, 29, 18, 29))
        create_notification(
            template=sample_letter_template, status="delivered", created_at=datetime(2019, 1, 29, 10, 0)
        )
        create_notification(template=sample_letter_template, created_at=datetime(2019, 1, 30, 10, 0))

        check_if_letters_still_in_created()

    assert "2 letter notifications created before 17:30 yesterday still have 'created' status" in caplog.messages
    mock_create_ticket.assert_called_once_with(
        ANY,
        message=(
            "2 letters were created before 17.30 yesterday and still have 'created' status. "
            "Follow runbook to resolve: "
            "https://github.com/alphagov/notifications-manuals/wiki/Support-Runbook#deal-with-letters-still-in-created."
        ),
        subject="[test] Letters still in 'created' status",
        ticket_type="task",
        notify_ticket_type=NotifyTicketType.TECHNICAL,
        notify_task_type="notify_task_letters_created_status",
    )
    mock_send_ticket_to_zendesk.assert_called_once()


def test_check_if_letters_in_technical_failure(sample_letter_template, caplog, mocker):
    mock_create_ticket = mocker.spy(NotifySupportTicket, "__init__")
    mock_send_ticket_to_zendesk = mocker.patch(
        "app.celery.scheduled_tasks.zendesk_client.send_ticket_to_zendesk",
        autospec=True,
    )

    with caplog.at_level("ERROR"):
        create_notification(
            template=sample_letter_template,
            status="technical-failure",
            created_at=datetime.utcnow() - timedelta(hours=6),
        )
        create_notification(
            template=sample_letter_template,
            status="technical-failure",
            created_at=datetime.utcnow() - timedelta(minutes=10),
        )
        create_notification(
            template=sample_letter_template,
            status="technical-failure",
            created_at=datetime.utcnow() - timedelta(days=2),
        )
        create_notification(
            template=sample_letter_template,
            status="technical-failure",
            created_at=datetime.utcnow() - timedelta(days=3),
        )
        create_notification(
            template=sample_letter_template,
            status="technical-failure",
            created_at=datetime.utcnow() - timedelta(days=4),
        )
        check_if_letters_in_technical_failure()

    assert "3 letter notifications have 'technical-failure' status" in caplog.messages
    mock_create_ticket.assert_called_once_with(
        ANY,
        message=(
            "3 letters have 'technical-failure' status. "
            "Follow runbook to resolve: "
            "https://github.com/alphagov/notifications-manuals/wiki/Support-Runbook#fixing-letters-in-technical-failure."
        ),
        subject="[test] Letters in 'technical-failure' status",
        ticket_type="task",
        notify_ticket_type=NotifyTicketType.TECHNICAL,
        notify_task_type="notify_task_letters_technical_failure_status",
    )
    mock_send_ticket_to_zendesk.assert_called_once()


@pytest.mark.parametrize(
    "offset",
    (
        timedelta(days=1),
        pytest.param(timedelta(hours=23, minutes=59), marks=pytest.mark.xfail),
        pytest.param(timedelta(minutes=20), marks=pytest.mark.xfail),
        timedelta(minutes=19),
    ),
)
def test_check_for_missing_rows_in_completed_jobs_ignores_old_and_new_jobs(
    mocker,
    sample_email_template,
    offset,
):
    mocker.patch(
        "app.celery.tasks.s3.get_job_and_metadata_from_s3",
        return_value=(load_example_csv("multiple_email"), {"sender_id": None}),
    )
    mocker.patch("app.signing.encode", return_value="something_encoded")
    get_id_task_args_kwargs_for_job_row = mocker.patch("app.celery.scheduled_tasks.get_id_task_args_kwargs_for_job_row")
    process_job_row = mocker.patch("app.celery.scheduled_tasks.process_job_row")

    job = create_job(
        template=sample_email_template,
        notification_count=5,
        job_status=JOB_STATUS_FINISHED,
        processing_finished=datetime.utcnow() - offset,
    )
    for i in range(4):
        create_notification(job=job, job_row_number=i)

    check_for_missing_rows_in_completed_jobs()

    assert get_id_task_args_kwargs_for_job_row.called is False
    assert process_job_row.called is False


@pytest.mark.parametrize("has_files", [True, False])
def test_check_for_missing_rows_in_completed_jobs(
    mocker, sample_email_template, sample_email_template_with_template_email_files, mock_celery_task, has_files
):
    job = create_job(
        template=sample_email_template_with_template_email_files if has_files else sample_email_template,
        notification_count=5,
        job_status=JOB_STATUS_FINISHED,
        processing_finished=datetime.utcnow() - timedelta(minutes=20),
    )
    for i in range(4):
        create_notification(job=job, job_row_number=i)

    mocker.patch(
        "app.celery.tasks.s3.get_job_and_metadata_from_s3",
        return_value=(load_example_csv("multiple_email"), {"sender_id": None}),
    )
    mock_encode = mocker.patch("app.signing.encode", return_value="something_encoded")
    mocker.patch("app.celery.tasks.create_uuid", return_value="some-uuid")
    mock_save_email = mock_celery_task(save_email)

    check_for_missing_rows_in_completed_jobs()

    assert mock_encode.mock_calls == [
        mock.call(
            {
                "template": str(job.template_id),
                "template_version": job.template_version,
                "job": str(job.id),
                "to": "test5@test.com",
                "row_number": 4,
                "personalisation": {"emailaddress": "test5@test.com"},
                "client_reference": None,
            }
        )
    ]
    assert mock_save_email.mock_calls == [
        mock.call(
            (str(job.service_id), "some-uuid", "something_encoded"),
            {},
            queue="database-tasks-documents" if has_files else "database-tasks",
            MessageGroupId=str(job.service_id),
        )
    ]


def test_check_for_missing_rows_in_completed_jobs_uses_sender_id(
    mocker, sample_email_template, fake_uuid, mock_celery_task
):
    job = create_job(
        template=sample_email_template,
        notification_count=5,
        job_status=JOB_STATUS_FINISHED,
        processing_finished=datetime.utcnow() - timedelta(minutes=20),
    )
    for i in range(4):
        create_notification(job=job, job_row_number=i)

    mocker.patch(
        "app.celery.tasks.s3.get_job_and_metadata_from_s3",
        return_value=(load_example_csv("multiple_email"), {"sender_id": fake_uuid}),
    )
    mock_encode = mocker.patch("app.signing.encode", return_value="something_encoded")
    mocker.patch("app.celery.tasks.create_uuid", return_value="some-uuid")
    mock_save_email = mock_celery_task(save_email)

    check_for_missing_rows_in_completed_jobs()

    assert mock_encode.mock_calls == [
        mock.call(
            {
                "template": str(job.template_id),
                "template_version": job.template_version,
                "job": str(job.id),
                "to": "test5@test.com",
                "row_number": 4,
                "personalisation": {"emailaddress": "test5@test.com"},
                "client_reference": None,
            }
        )
    ]
    assert mock_save_email.mock_calls == [
        mock.call(
            (str(job.service_id), "some-uuid", "something_encoded"),
            {"sender_id": fake_uuid},
            queue="database-tasks",
            MessageGroupId=str(job.service_id),
        )
    ]


def test_update_status_of_fully_processed_jobs(mocker, sample_email_template, mock_celery_task):
    job = create_job(
        template=sample_email_template,
        notification_count=5,
        job_status=JOB_STATUS_FINISHED,
        processing_finished=datetime.utcnow() - timedelta(minutes=3),
    )
    for i in range(5):
        create_notification(job=job, job_row_number=i)

    update_status_of_fully_processed_jobs()

    assert job.job_status == JOB_STATUS_FINISHED_ALL_NOTIFICATIONS_CREATED


MockServicesSendingToTVNumbers = namedtuple(
    "MockServicesSendingToTVNumbers",
    [
        "service_id",
        "notification_count",
    ],
)
MockServicesWithHighFailureRate = namedtuple(
    "MockServicesWithHighFailureRate",
    [
        "service_id",
        "permanent_failure_rate",
    ],
)


@pytest.mark.parametrize(
    "failure_rates, sms_to_tv_numbers, expected_logs, expected_message",
    [
        [
            [MockServicesWithHighFailureRate("123", 0.3), MockServicesWithHighFailureRate("456", 0.7)],
            [],
            [
                "Service 123 has had a high permanent-failure rate (0.3) for text messages in the last 24 hours",
                "Service 456 has had a high permanent-failure rate (0.7) for text messages in the last 24 hours",
            ],
            (
                "2 service(s) have had high permanent-failure rates for sms messages in last 24 hours:\n"
                f"service: {Config.ADMIN_BASE_URL}/services/123 failure rate: 0.3,\n"
                f"service: {Config.ADMIN_BASE_URL}/services/456 failure rate: 0.7,\n"
            ),
        ],
        [
            [],
            [MockServicesSendingToTVNumbers("123", 567)],
            ["Service 123 has sent 567 text messages to tv numbers in the last 24 hours"],
            (
                "1 service(s) have sent over 500 sms messages to tv numbers in last 24 hours:\n"
                f"service: {Config.ADMIN_BASE_URL}/services/123 count of sms to tv numbers: 567,\n"
            ),
        ],
        [
            [MockServicesWithHighFailureRate("123", 0.3)],
            [MockServicesSendingToTVNumbers("456", 567)],
            [
                "Service 123 has had a high permanent-failure rate (0.3) for text messages in the last 24 hours",
                "Service 456 has sent 567 text messages to tv numbers in the last 24 hours",
            ],
            (
                "1 service(s) have had high permanent-failure rates for sms messages in last 24 hours:\n"
                f"service: {Config.ADMIN_BASE_URL}/services/123 failure rate: 0.3,\n"
                "1 service(s) have sent over 500 sms messages to tv numbers in last 24 hours:\n"
                f"service: {Config.ADMIN_BASE_URL}/services/456 count of sms to tv numbers: 567,\n"
            ),
        ],
    ],
)
def test_check_for_services_with_high_failure_rates_or_sending_to_tv_numbers(
    notify_db_session, failure_rates, sms_to_tv_numbers, expected_logs, expected_message, caplog, mocker
):
    mock_create_ticket = mocker.spy(NotifySupportTicket, "__init__")
    mock_send_ticket_to_zendesk = mocker.patch(
        "app.celery.scheduled_tasks.zendesk_client.send_ticket_to_zendesk",
        autospec=True,
    )
    mock_failure_rates = mocker.patch(
        "app.celery.scheduled_tasks.dao_find_services_with_high_failure_rates", return_value=failure_rates
    )
    mock_sms_to_tv_numbers = mocker.patch(
        "app.celery.scheduled_tasks.dao_find_services_sending_to_tv_numbers", return_value=sms_to_tv_numbers
    )

    zendesk_actions = "\nYou can find instructions for this ticket in our manual:\nhttps://github.com/alphagov/notifications-manuals/wiki/Support-Runbook#deal-with-services-with-high-failure-rates-or-sending-sms-to-tv-numbers"

    with caplog.at_level("WARNING"):
        check_for_services_with_high_failure_rates_or_sending_to_tv_numbers()

    assert mock_failure_rates.called
    assert mock_sms_to_tv_numbers.called
    assert set(expected_logs) == set(caplog.messages)
    mock_create_ticket.assert_called_with(
        ANY,
        message=expected_message + zendesk_actions,
        subject="[test] High failure rates for sms spotted for services",
        ticket_type="task",
        notify_ticket_type=NotifyTicketType.TECHNICAL,
        notify_task_type="notify_task_high_failure",
    )
    mock_send_ticket_to_zendesk.assert_called_once()


def test_delete_old_records_from_events_table(notify_db_session):
    old_datetime, recent_datetime = datetime.utcnow() - timedelta(weeks=78), datetime.utcnow() - timedelta(weeks=50)
    old_event = Event(event_type="test_event", created_at=old_datetime, data={})
    recent_event = Event(event_type="test_event", created_at=recent_datetime, data={})

    notify_db_session.add(old_event)
    notify_db_session.add(recent_event)
    notify_db_session.commit()

    delete_old_records_from_events_table()

    events = Event.query.filter(Event.event_type == "test_event").all()
    assert len(events) == 1
    assert events[0].created_at == recent_datetime


@freeze_time("2022-11-01 00:30:00", tick=True)
def test_zendesk_new_email_branding_report(notify_db_session, notify_user, hostnames, mocker):
    org_1 = create_organisation(organisation_id=uuid.UUID("113d51e7-f204-44d0-99c6-020f3542a527"), name="org-1")
    org_2 = create_organisation(organisation_id=uuid.UUID("d6bc2309-9f79-4779-b864-46c2892db90e"), name="org-2")
    email_brand_1 = create_email_branding(
        id=uuid.UUID("bc5b45e0-af3c-4e3d-a14c-253a56b77480"), name="brand-1", created_by=notify_user.id
    )
    email_brand_2 = create_email_branding(
        id=uuid.UUID("c9c265b3-14ec-42f1-8ae9-4749ffc6f5b0"), name="brand-2", created_by=notify_user.id
    )
    create_email_branding(
        id=uuid.UUID("1b7deb1f-ff1f-4d00-a7a7-05b0b57a185e"), name="brand-3", created_by=notify_user.id
    )
    org_1.email_branding_pool = [email_brand_1, email_brand_2]
    org_2.email_branding_pool = [email_brand_2]
    org_2.email_branding = email_brand_1
    notify_db_session.commit()

    mock_send_ticket = mocker.patch("app.celery.scheduled_tasks.zendesk_client.send_ticket_to_zendesk")

    zendesk_new_email_branding_report()

    assert mock_send_ticket.call_count == 1

    ticket = mock_send_ticket.call_args_list[0][0][0]

    assert ticket.request_data == {
        "ticket": {
            "subject": "Review new email brandings",
            "comment": {
                "html_body": mocker.ANY,
                "public": True,
            },
            "group_id": 360000036529,
            "organization_id": 21891972,
            "ticket_form_id": 14226867890588,
            "priority": "normal",
            "tags": ["govuk_notify_support"],
            "type": "task",
            "custom_fields": [
                {"id": "14229641690396", "value": "notify_task_branding_review"},
                {"id": "360022943959", "value": None},
                {"id": "360022943979", "value": None},
                {"id": "1900000745014", "value": None},
                {"id": "15925693889308", "value": None},
                {"id": "1900000744994", "value": "notify_ticket_type_non_technical"},
            ],
        }
    }

    for expected_html_fragment in (
        "<h2>New email branding to review</h2>\n<p>Uploaded since Monday 31 October 2022:</p>",
        (
            "<p>"
            f'<a href="{hostnames.admin}/organisations/'
            '113d51e7-f204-44d0-99c6-020f3542a527/settings/email-branding">org-1</a> (no default):'
            "</p>"
            "<ul>"
            "<li>"
            f'<a href="{hostnames.admin}/email-branding/bc5b45e0-af3c-4e3d-a14c-253a56b77480">brand-1</a>'
            "</li>"
            "<li>"
            f'<a href="{hostnames.admin}/email-branding/c9c265b3-14ec-42f1-8ae9-4749ffc6f5b0">brand-2</a>'
            "</li>"
            "</ul>"
            "<hr>"
            "<p>"
            f'<a href="{hostnames.admin}/organisations/'
            'd6bc2309-9f79-4779-b864-46c2892db90e/settings/email-branding">org-2</a>:'
            "</p>"
            "<ul>"
            "<li>"
            f'<a href="{hostnames.admin}/email-branding/c9c265b3-14ec-42f1-8ae9-4749ffc6f5b0">brand-2</a>'
            "</li>"
            "</ul>"
        ),
        (
            "<p>These new brands are not associated with any organisation and do not need reviewing:</p>"
            "<ul>"
            "<li>"
            f'<a href="{hostnames.admin}/email-branding/1b7deb1f-ff1f-4d00-a7a7-05b0b57a185e">brand-3</a>'
            "</li>"
            "</ul>"
        ),
    ):
        assert expected_html_fragment in ticket.request_data["ticket"]["comment"]["html_body"]


@freeze_time("2022-11-01 00:30:00")
def test_zendesk_new_email_branding_report_for_unassigned_branding_only(
    notify_db_session, notify_user, hostnames, mocker
):
    create_organisation(organisation_id=uuid.UUID("113d51e7-f204-44d0-99c6-020f3542a527"), name="org-1")
    create_organisation(organisation_id=uuid.UUID("d6bc2309-9f79-4779-b864-46c2892db90e"), name="org-2")
    create_email_branding(
        id=uuid.UUID("bc5b45e0-af3c-4e3d-a14c-253a56b77480"), name="brand-1", created_by=notify_user.id
    )
    create_email_branding(
        id=uuid.UUID("c9c265b3-14ec-42f1-8ae9-4749ffc6f5b0"), name="brand-2", created_by=notify_user.id
    )
    create_email_branding(
        id=uuid.UUID("1b7deb1f-ff1f-4d00-a7a7-05b0b57a185e"), name="brand-3", created_by=notify_user.id
    )
    notify_db_session.commit()

    mock_send_ticket = mocker.patch("app.celery.scheduled_tasks.zendesk_client.send_ticket_to_zendesk")

    zendesk_new_email_branding_report()

    assert mock_send_ticket.call_args_list[0][0][0].request_data["ticket"]["comment"]["html_body"] == (
        "<p>These new brands are not associated with any organisation and do not need reviewing:</p>"
        "<ul>"
        "<li>"
        f'<a href="{hostnames.admin}/email-branding/bc5b45e0-af3c-4e3d-a14c-253a56b77480">brand-1</a>'
        "</li><li>"
        f'<a href="{hostnames.admin}/email-branding/c9c265b3-14ec-42f1-8ae9-4749ffc6f5b0">brand-2</a>'
        "</li><li>"
        f'<a href="{hostnames.admin}/email-branding/1b7deb1f-ff1f-4d00-a7a7-05b0b57a185e">brand-3</a>'
        "</li>"
        "</ul>"
    )


@pytest.mark.parametrize(
    "task_run_time, earliest_searched_timestamp, expected_last_day_string",
    (
        ("2023-03-24 00:30:00", "2023-03-23 00:00:00", "Thursday 23 March 2023"),
        ("2023-03-25 00:30:00", "2023-03-24 00:00:00", "Friday 24 March 2023"),
        ("2023-03-26 00:30:00", "2023-03-24 00:00:00", "Friday 24 March 2023"),  # Sunday morning, DST changeover
        ("2023-03-26 23:30:00", "2023-03-24 00:00:00", "Friday 24 March 2023"),  # Monday morning early AM
        ("2023-03-27 23:30:00", "2023-03-26 23:00:00", "Monday 27 March 2023"),
        ("2023-03-28 23:30:00", "2023-03-27 23:00:00", "Tuesday 28 March 2023"),
        ("2023-03-29 23:30:00", "2023-03-28 23:00:00", "Wednesday 29 March 2023"),
    ),
)
def test_zendesk_new_email_branding_report_calculates_last_weekday_correctly(
    notify_db_session, task_run_time, earliest_searched_timestamp, expected_last_day_string, notify_user, mocker
):
    org_1 = create_organisation()

    new_brand_ts = dateutil.parser.parse(earliest_searched_timestamp)
    old_brand_ts = new_brand_ts - timedelta(seconds=1)

    old_brand = create_email_branding(
        name="old brand",
        created_by=notify_user.id,
        created_at=old_brand_ts,
    )
    new_brand = create_email_branding(
        name="new brand",
        created_by=notify_user.id,
        created_at=new_brand_ts,
    )

    org_1.email_branding_pool = [old_brand, new_brand]
    notify_db_session.commit()

    mocker.patch("app.celery.scheduled_tasks.NotifySupportTicket", wraps=NotifySupportTicket)
    mock_send_ticket = mocker.patch("app.celery.scheduled_tasks.zendesk_client.send_ticket_to_zendesk")

    with freeze_time(task_run_time):
        zendesk_new_email_branding_report()

    message = mock_send_ticket.call_args_list[0][0][0].message
    assert expected_last_day_string in message
    assert "old brand" not in message
    assert "new brand" in message


def test_zendesk_new_email_branding_report_does_not_create_ticket_if_no_new_brands(notify_db_session, mocker):
    mock_send_ticket = mocker.patch("app.celery.scheduled_tasks.zendesk_client.send_ticket_to_zendesk")
    zendesk_new_email_branding_report()
    assert mock_send_ticket.call_args_list == []


@freeze_time("2022-11-01 00:30:00")
def test_zendesk_new_email_branding_report_does_not_report_on_brands_created_by_platform_admin(
    notify_db_session, mocker
):
    plain_user = create_user(email="plain@notify.works", platform_admin=False)
    platform_user = create_user(email="platform@notify.works", platform_admin=True)
    brand_1 = create_email_branding(name="brand-1", created_by=plain_user.id)
    brand_2 = create_email_branding(name="brand-2", created_by=plain_user.id)
    brand_3 = create_email_branding(name="brand-3", created_by=platform_user.id)
    notify_db_session.commit()

    mock_send_ticket = mocker.patch("app.celery.scheduled_tasks.zendesk_client.send_ticket_to_zendesk")

    zendesk_new_email_branding_report()

    # 1 brand was made by a platform admin - 2 were not. We should report on/link to those 2 brands.
    ticket_html = mock_send_ticket.call_args_list[0][0][0].request_data["ticket"]["comment"]["html_body"]
    assert ticket_html.count("<li><a href") == 2
    assert str(brand_1.id) in ticket_html
    assert str(brand_2.id) in ticket_html
    assert str(brand_3.id) not in ticket_html


def test_check_for_low_available_inbound_sms_numbers_logs_zendesk_ticket_if_too_few_numbers(
    notify_api, notify_db_session, mocker
):
    mocker.patch(
        "app.celery.scheduled_tasks.dao_get_available_inbound_numbers",
        return_value=[InboundNumber() for _ in range(5)],
    )
    mock_ticket = mocker.patch("app.celery.scheduled_tasks.NotifySupportTicket")
    mock_send_ticket = mocker.patch("app.celery.scheduled_tasks.zendesk_client.send_ticket_to_zendesk")

    with set_config(notify_api, "LOW_INBOUND_SMS_NUMBER_THRESHOLD", 10):
        check_for_low_available_inbound_sms_numbers()

    # Make sure we've built a NotifySupportTicket with the expected params, and passed that ticket to the zendesk client
    assert mock_ticket.call_args_list == [
        mocker.call(
            subject="Request more inbound SMS numbers",
            message=(
                "There are only 5 inbound SMS numbers currently available for services.\n\n"
                "Request more from our provider (MMG) and load them into the database.\n\n"
                "Follow the guidance here: "
                "https://github.com/alphagov/notifications-manuals/wiki/Support-Runbook#add-new-inbound-sms-numbers"
            ),
            ticket_type=mock_ticket.TYPE_TASK,
            notify_ticket_type=NotifyTicketType.TECHNICAL,
            notify_task_type="notify_task_request_inbound_SMS",
        )
    ]
    assert mock_send_ticket.call_args_list == [mocker.call(mock_ticket.return_value)]


def test_check_for_low_available_inbound_sms_numbers_does_not_proceed_if_enough_numbers(
    notify_api, notify_db_session, mocker
):
    mocker.patch(
        "app.celery.scheduled_tasks.dao_get_available_inbound_numbers",
        return_value=[InboundNumber() for _ in range(11)],
    )
    mock_send_ticket = mocker.patch("app.celery.scheduled_tasks.zendesk_client.send_ticket_to_zendesk")

    with set_config(notify_api, "LOW_INBOUND_SMS_NUMBER_THRESHOLD", 10):
        check_for_low_available_inbound_sms_numbers()

    assert mock_send_ticket.call_args_list == []


@freeze_time("2024-08-14T10:00:00")
def test_weekly_user_research_email(notify_api, user_research_email_for_new_users_template, notify_db_session, mocker):
    mock_send_email = mocker.patch("app.celery.scheduled_tasks.send_notification_to_queue")

    create_user(email="user1@gov.uk", take_part_in_research=True, created_at=datetime(2024, 7, 29, 12, 0))
    create_user(email="user2@gov.uk", take_part_in_research=True, created_at=datetime(2024, 8, 1, 14))
    create_user(email="user3@gov.uk", take_part_in_research=True, created_at=datetime(2024, 8, 4, 23, 59))

    # user does not receive email
    create_user(email="user4@gov.uk", take_part_in_research=True, created_at=datetime(2024, 8, 5))

    with set_config(notify_api, "WEEKLY_USER_RESEARCH_EMAIL_ENABLED", True):
        weekly_user_research_email()

    assert mock_send_email.call_args_list == [
        call(ANY, queue="notify-internal-tasks"),
        call(ANY, queue="notify-internal-tasks"),
        call(ANY, queue="notify-internal-tasks"),
    ]

    notifications = Notification.query.all()
    assert {email.to for email in notifications} == {"user1@gov.uk", "user2@gov.uk", "user3@gov.uk"}


@freeze_time("2024-08-14T10:00:00")
def test_weekly_user_research_email_skips_environments_with_setting_disabled(
    notify_api, user_research_email_for_new_users_template, notify_db_session, caplog, mocker
):
    mock_send_email = mocker.patch("app.celery.scheduled_tasks.send_notification_to_queue")

    create_user(email="user1@gov.uk", take_part_in_research=True, created_at=datetime(2024, 7, 29, 12, 0))
    create_user(email="user2@gov.uk", take_part_in_research=True, created_at=datetime(2024, 8, 1, 14))
    create_user(email="user3@gov.uk", take_part_in_research=True, created_at=datetime(2024, 8, 4, 23, 59))
    create_user(email="user4@gov.uk", take_part_in_research=True, created_at=datetime(2024, 8, 5))

    with set_config(notify_api, "WEEKLY_USER_RESEARCH_EMAIL_ENABLED", False):
        weekly_user_research_email()

    assert (
        "Not running weekly-user-research-email - configured not to send weekly user research email" in caplog.messages
    )
    assert not mock_send_email.called


class TestChangeDvlaPasswordTask:
    def test_calls_dvla_succesfully(self, mocker, notify_api):
        mock_change_password = mocker.patch("app.dvla_client.change_password")

        change_dvla_password()

        mock_change_password.assert_called_once_with()

    def test_silently_quits_if_lock_is_held(self, mocker, notify_api):
        mocker.patch("app.dvla_client.change_password", side_effect=LockError)

        # does not raise any exceptions
        change_dvla_password()

    def test_retries_if_dvla_throws_retryable_exception(self, mocker, notify_api):
        mocker.patch("app.dvla_client.change_password", side_effect=DvlaThrottlingException)

        with pytest.raises(Retry):
            change_dvla_password()

    def test_reraises_if_dvla_raises_non_retryable_exception(self, mocker, notify_api):
        mocker.patch("app.dvla_client.change_password", side_effect=DvlaNonRetryableException)

        with pytest.raises(DvlaNonRetryableException):
            change_dvla_password()


class TestChangeDvlaApiKeyTask:
    def test_calls_dvla_succesfully(self, mocker, notify_api):
        mock_change_api_key = mocker.patch("app.dvla_client.change_api_key")

        change_dvla_api_key()

        mock_change_api_key.assert_called_once_with()

    def test_silently_quits_if_lock_is_held(self, mocker):
        mocker.patch("app.dvla_client.change_api_key", side_effect=LockError)

        # does not raise any exceptions
        change_dvla_api_key()

    def test_retries_if_dvla_throws_retryable_exception(self, mocker):
        mocker.patch("app.dvla_client.change_api_key", side_effect=DvlaThrottlingException)

        with pytest.raises(Retry):
            change_dvla_api_key()

    def test_reraises_if_dvla_raises_non_retryable_exception(self, mocker):
        mocker.patch("app.dvla_client.change_api_key", side_effect=DvlaNonRetryableException)

        with pytest.raises(DvlaNonRetryableException):
            change_dvla_api_key()


class TestWeeklyDWPReport:
    @pytest.fixture(scope="function")
    def mock_zendesk_update_ticket(self, notify_api, mocker):
        yield mocker.patch("app.celery.scheduled_tasks.zendesk_client.update_ticket")

    @pytest.fixture(scope="function")
    def mock_env_with_zendesk_alerts_enabled(self, notify_api, mocker):
        with set_config(notify_api, "SEND_ZENDESK_ALERTS_ENABLED", True):
            yield notify_api

    @pytest.mark.parametrize(
        "environment, send_zendesk_alerts_enabled, should_run",
        (
            ("example-env-1", False, False),
            ("example-env-2", True, True),
        ),
    )
    def test_skips_environments_with_zendesk_alerts_disabled(
        self,
        notify_api,
        notify_db_session,
        mock_zendesk_update_ticket,
        caplog,
        environment,
        send_zendesk_alerts_enabled,
        should_run,
    ):
        with set_config_values(
            notify_api, {"NOTIFY_ENVIRONMENT": environment, "SEND_ZENDESK_ALERTS_ENABLED": send_zendesk_alerts_enabled}
        ):
            weekly_dwp_report()

        assert (
            "Not running weekly-dwp-report - configured not to send zendesk alerts" in caplog.messages
        ) != should_run

        # 'Successful' runs for this test still don't get to the zendesk_update_ticket call because of other checks.
        assert mock_zendesk_update_ticket.call_args_list == []

    @pytest.mark.parametrize(
        "report_config",
        [
            {"weekly-dwp-report": {}},
            {"weekly-dwp-report": {"query": {}, "ticket_id": 123456}},
            {"weekly-dwp-report": {"query": {"report.csv": "select 1"}, "ticket_id": None}},
            {"weekly-dwp-report": {"query": {"report.csv": "select 1"}, "ticket_id": 0}},
        ],
    )
    def test_requires_zendesk_reporting_config(
        self, mock_env_with_zendesk_alerts_enabled, notify_db_session, mock_zendesk_update_ticket, caplog, report_config
    ):
        with set_config(mock_env_with_zendesk_alerts_enabled, "ZENDESK_REPORTING", report_config):
            weekly_dwp_report()

        assert "Skipping DWP report run - invalid configuration." in caplog.messages
        assert mock_zendesk_update_ticket.call_args_list == []

    @freeze_time("2022-01-01T09:00:00")
    def test_successful_run(
        self, mock_env_with_zendesk_alerts_enabled, notify_db_session, mock_zendesk_update_ticket, mocker
    ):
        with set_config(
            mock_env_with_zendesk_alerts_enabled,
            "ZENDESK_REPORTING",
            {
                "weekly-dwp-report": {
                    "query": {
                        "some-data.csv": "select 1 as result, 'something else' as text, 'quote,text' as comma",
                    },
                    "ticket_id": 123456,
                }
            },
        ):
            weekly_dwp_report()

        assert mock_zendesk_update_ticket.call_args_list == [
            mocker.call(
                123456,
                status=NotifySupportTicketStatus.PENDING,
                comment=NotifySupportTicketComment(
                    body="Please find attached your weekly report.",
                    attachments=[
                        NotifySupportTicketAttachment(
                            filename="some-data.csv", filedata=mocker.ANY, content_type="text/csv"
                        ),
                    ],
                    public=True,
                ),
                due_at=datetime(2022, 1, 8, 12, 10, 0),
            )
        ]
        csv_file = mock_zendesk_update_ticket.call_args_list[0][1]["comment"].attachments[0].filedata
        assert csv_file.read() == 'result,text,comma\r\n1,something else,"quote,text"\r\n'


def test_populate_annual_billing_missing_services_only(mocker, sample_service):
    mock_set = mocker.patch(
        "app.celery.scheduled_tasks.set_default_free_allowance_for_service",
        side_effect=set_default_free_allowance_for_service,
    )

    # No AnnualBilling, should get created
    populate_annual_billing(2023, True)
    assert mock_set.call_args_list == [mocker.call(sample_service, 2023)]

    # AnnualBilling exists and we are only processing missing services, nothing should happen
    mock_set.reset_mock()
    populate_annual_billing(2023, True)
    assert mock_set.call_args_list == []

    # AnnualBilling exists but we are re-processing all services, should get re-evaluated
    mock_set.reset_mock()
    populate_annual_billing(2023, False)
    assert mock_set.call_args_list == [mocker.call(sample_service, 2023)]


@freeze_time("2022-03-01")
def test_run_populate_annual_billing_uses_correct_year(mocker, notify_api):
    populate_annual_billing = mocker.patch("app.celery.scheduled_tasks.populate_annual_billing")

    run_populate_annual_billing()

    populate_annual_billing.assert_called_once_with(year=2021, missing_services_only=True)


def test_should_process_notifications_replication_slot_changes_task(notify_db_session, mocker):
    mocker.patch("app.celery.scheduled_tasks.dao_process_notifications_replication_slot_changes")

    process_notifications_replication_slot_changes()

    scheduled_tasks.dao_process_notifications_replication_slot_changes.assert_called_once_with()


def test_scope_users_for_api_key_rotation_reminders_for_an_org(notify_db_session):
    # org 1 - in scope
    orgsanisation_1 = create_organisation(name="Organisation 1")
    # service 1
    service_1 = create_service(service_name="Service 1", organisation=orgsanisation_1)
    # user 1 with permission
    user_1 = create_user()
    dao_add_user_to_service(
        service_1,
        user_1,
        permissions=[Permission(service_id=service_1.id, user_id=user_1.id, permission=MANAGE_API_KEYS)],
    )
    # user 2 without permission
    user_2 = create_user()
    dao_add_user_to_service(
        service_1,
        user_2,
        permissions=[Permission(service_id=service_1.id, user_id=user_2.id, permission=MANAGE_SETTINGS)],
    )
    # key 1 - outdated
    with freeze_time("2025-04-13 16:10:00"):
        key_1 = create_api_key(service=service_1, key_name="key 1 - outdated")
    # key 2 - fresh
    with freeze_time("2026-04-13 16:10:00"):
        key_2 = create_api_key(service=service_1, key_name="key 2 - fresh")
    # key 3 - outdated
    with freeze_time("2025-12-13 16:10:00"):
        key_3 = create_api_key(service=service_1, key_name="key 3 - outdated")

    # service 2
    service_2 = create_service(service_name="Service 2", organisation=orgsanisation_1)
    # user 1 with permission
    dao_add_user_to_service(
        service_2,
        user_1,
        permissions=[Permission(service_id=service_2.id, user_id=user_1.id, permission=MANAGE_API_KEYS)],
    )
    # user 3 with permission
    user_3 = create_user()
    dao_add_user_to_service(
        service_2,
        user_3,
        permissions=[Permission(service_id=service_2.id, user_id=user_3.id, permission=MANAGE_API_KEYS)],
    )
    # key 4 - outdated
    with freeze_time("2025-04-13 16:10:00"):
        key_4 = create_api_key(service=service_2, key_name="key 4 - outdated")

    # service 3
    service_3 = create_service(service_name="Service 3", organisation=orgsanisation_1)
    # user 1 with permissions
    dao_add_user_to_service(
        service_3,
        user_1,
        permissions=[Permission(service_id=service_3.id, user_id=user_1.id, permission=MANAGE_API_KEYS)],
    )
    # no api keys

    # service 4 - edge case
    service_4 = create_service(service_name="Service 4", organisation=orgsanisation_1)
    # user 4 - no permission
    user_4 = create_user()
    dao_add_user_to_service(
        service_4,
        user_4,
        permissions=[Permission(service_id=service_4.id, user_id=user_4.id, permission=MANAGE_SETTINGS)],
    )
    # outdated key - 5
    with freeze_time("2025-04-13 16:10:00"):
        key_5 = create_api_key(service=service_4, key_name="key 5 - outdated")

    # org 2 - out of scope
    orgsanisation_2 = create_organisation(name="Organisation 2")
    # service 5
    service_5 = create_service(service_name="Service 5", organisation=orgsanisation_2)
    # user 5 with permission
    user_5 = create_user()
    dao_add_user_to_service(
        service_5,
        user_5,
        permissions=[Permission(service_id=service_5.id, user_id=user_5.id, permission=MANAGE_API_KEYS)],
    )
    # key 6 - outdated
    with freeze_time("2025-04-12 16:10:00"):
        key_6 = create_api_key(service=service_5, key_name="key 6 - outdated")

    assert set(scope_users_for_api_key_rotation_reminders_for_an_org(organisation_id=orgsanisation_1.id)) == set(
        [
            {
                "user_id": user_1.id,
                "user_email": user_1.email_address,
                "user_name": user_1.name,
                "services_with_unrotated_keys": [
                    {
                        "service_id": service_1.id,
                        "service_name": service_1.name,
                        "unrotated_keys": [
                            {
                                "key_id": key_1.id,
                                "key_name": key_1.name,
                                "created_at": key_1.created_at,
                                "last_used": key_1.last_used(),
                            },
                            {
                                "key_id": key_3.id,
                                "key_name": key_3.name,
                                "created_at": key_3.created_at,
                                "last_used": key_3.last_used(),
                            },
                        ],
                    },
                    {
                        "service_id": service_2.id,
                        "service_name": service_2.name,
                        "unrotated_keys": [
                            {
                                "key_id": key_4.id,
                                "key_name": key_4.name,
                                "created_at": key_4.created_at,
                                "last_used": key_4.last_used(),
                            },
                        ],
                    },
                ],
            },
            {
                "user_id": user_3.id,
                "user_email": user_3.email_address,
                "user_name": user_3.name,
                "services_with_unrotated_keys": [
                    {
                        "service_id": service_2.id,
                        "service_name": service_2.name,
                        "unrotated_keys": [
                            {
                                "key_id": key_4.id,
                                "key_name": key_4.name,
                                "created_at": key_4.created_at,
                                "last_used": key_4.last_used(),
                            },
                        ],
                    }
                ],
            },
        ]
    )
