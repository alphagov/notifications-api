import logging
import os
import pathlib
import re
import signal
from collections import deque
from contextlib import nullcontext
from functools import partial
from select import select
from unittest.mock import call

import pytest
from freezegun import freeze_time
from notifications_utils.testing.comparisons import AnyStringMatching

from app.dao.notifications_wal_changes_dao import LockNotAcquired, ProcessNotificationsReplicationSlotChangesResult
from app.db_streamer import db_streamer_loop
from tests.conftest import set_config


@pytest.fixture
def pipe_fds():
    read_fd, write_fd = os.pipe()
    os.set_blocking(read_fd, False)
    os.set_blocking(write_fd, False)

    yield read_fd, write_fd

    os.close(read_fd)
    os.close(write_fd)


@pytest.fixture
def healthcheck_path(notify_api, tmp_path):
    hc = tmp_path / "healthcheck" / "db_streamer.healthy"
    with set_config(notify_api, "DB_STREAMER_HEALTHCHECK_FILE", str(hc)):
        yield hc


@pytest.fixture
def frozen_time():
    # this just avoids the whole test body being indented an extra level
    with freeze_time("2025-06-07T08:09:10Z") as f:
        yield f


_approx1e5 = partial(pytest.approx, rel=1e-5)


def _make_select_wrapper(frozen_time):
    def select_wrapper(*args):
        args_list = list(args)

        original_timeout = None
        if len(args) > 3:
            original_timeout = args_list[3]
            args_list[3] = 0

        result = select(*args_list)

        if isinstance(original_timeout, float) and not any(result):
            # to return an empty result we must have waited the timeout time. simulate that.
            frozen_time.tick(original_timeout)

        return result

    return select_wrapper


def _common_test_body(
    inner_side_effect, caplog, app, healthcheck_path, pipe_fds, frozen_time, mocker, context_manager=None
):
    caplog.set_level(logging.DEBUG, logger="app.db_streamer")

    mock_manager = mocker.Mock()

    mock_manager.attach_mock(
        mocker.patch(
            "app.db_streamer.dao_process_notifications_replication_slot_changes",
            autospec=True,
            side_effect=inner_side_effect(pipe_fds[1], mock_manager),
        ),
        "inner",
    )
    mock_manager.attach_mock(mocker.spy(pathlib.PosixPath, "touch"), "touch")
    mock_manager.attach_mock(
        mocker.patch("app.db_streamer.select", autospec=True, wraps=_make_select_wrapper(frozen_time)), "select"
    )

    mock_manager._slot_created = False
    mock_manager._execute_retval_queue = deque()

    def _execute_side_effect(statement, params):
        nonlocal mock_manager

        if mock_manager._execute_retval_queue:
            # this mechanism is needed so we can have a one-off custom behaviour that *immediately*
            # resets itself or moves on to another behaviour, avoiding getting stuck in a tight loop
            v = mock_manager._execute_retval_queue.popleft()
            if isinstance(v, BaseException):
                raise v
            return v

        if "pg_create_logical_replication_slot" in str(statement):
            r = mocker.Mock()
            r.all.return_value = () if mock_manager._slot_created else ((params["slot_name"], "12/345"),)
            mock_manager._slot_created = True
            return r

        return mocker.DEFAULT

    mock_manager.attach_mock(
        mocker.patch("app.db_streamer.db").engine.connect.return_value.__enter__.return_value, "connection"
    )
    mock_manager.connection.engine.url.database = "some_db_name"
    mock_manager.connection.execute.side_effect = _execute_side_effect

    mock_manager.attach_mock(
        mocker.patch("app.metrics.db_streamer._iteration_duration", autospec=True), "metric_iteration_duration"
    )
    mock_manager.attach_mock(
        mocker.patch("app.metrics.db_streamer._result_raw_change_rows", autospec=True), "metric_result_raw_change_rows"
    )
    mock_manager.attach_mock(
        mocker.patch("app.metrics.db_streamer._result_change_counts", autospec=True), "metric_result_change_counts"
    )
    mock_manager.attach_mock(
        mocker.patch("app.metrics.db_streamer._result_applied_upserts", autospec=True), "metric_result_applied_upserts"
    )
    mock_manager.attach_mock(
        mocker.patch("app.metrics.db_streamer._result_write_reduction_factor", autospec=True),
        "metric_result_write_reduction_factor",
    )

    with context_manager if context_manager is not None else nullcontext():
        db_streamer_loop(
            app,
            pipe_fds[0],
            frozenset(
                (
                    signal.SIGTERM,
                    signal.SIGINT,
                )
            ),
        )

    assert healthcheck_path.exists()

    return mock_manager


def _expand_metric_result_change_counts_calls(
    counted_inserts, counted_updates, ignored_inserts, ignored_updates, ignored_deletes
):
    return (
        call.metric_result_change_counts.record(
            counted_inserts,
            {
                "db_streamer.iteration.result.changes.operation": "insert",
                "db_streamer.iteration.result.changes.treatment": "counted",
            },
        ),
        call.metric_result_change_counts.record(
            counted_updates,
            {
                "db_streamer.iteration.result.changes.operation": "update",
                "db_streamer.iteration.result.changes.treatment": "counted",
            },
        ),
        call.metric_result_change_counts.record(
            ignored_inserts,
            {
                "db_streamer.iteration.result.changes.operation": "insert",
                "db_streamer.iteration.result.changes.treatment": "ignored",
            },
        ),
        call.metric_result_change_counts.record(
            ignored_updates,
            {
                "db_streamer.iteration.result.changes.operation": "update",
                "db_streamer.iteration.result.changes.treatment": "ignored",
            },
        ),
        call.metric_result_change_counts.record(
            ignored_deletes,
            {
                "db_streamer.iteration.result.changes.operation": "delete",
                "db_streamer.iteration.result.changes.treatment": "ignored",
            },
        ),
    )


def test_loop_fail_lock_then_one_cycle(
    caplog, notify_api, notify_app_no_context, healthcheck_path, pipe_fds, frozen_time, mocker
):
    def _inner_side_effect(write_fd, mock_manager):
        frozen_time.tick(0.01)
        yield LockNotAcquired

        frozen_time.tick(0.1)
        os.write(write_fd, bytes((signal.SIGTERM,)))

        yield ProcessNotificationsReplicationSlotChangesResult(
            change_counter_keys=0,
            advanced_to_lsn="13/E5",
            raw_change_rows=3,
            counted_inserts=0,
            counted_updates=0,
            ignored_inserts=2,
            ignored_updates=0,
            ignored_deletes=0,
            applied_upserts=0,
        )

    mock_manager = _common_test_body(
        _inner_side_effect, caplog, notify_api, healthcheck_path, pipe_fds, frozen_time, mocker
    )

    assert caplog.messages == [
        "Created replication slot 'db_streamer_some_db_name'",
        "Couldn't acquire advisory lock",
        "Received terminating signal(s): SIGTERM",
    ]
    assert mock_manager.mock_calls == [
        call.select((pipe_fds[0],), (), (), 0),
        call.touch(AnyStringMatching(r".*healthcheck\/db_streamer\.healthy", coerce=True)),
        call.connection.execute(
            AnyStringMatching(r".*pg_create_logical_replication_slot.*", flags=re.S, coerce=True),
            {"slot_name": "db_streamer_some_db_name"},
        ),
        call.inner("db_streamer_some_db_name", connection=mock_manager.connection, upto_nchanges=10000),
        call.metric_iteration_duration.record(
            _approx1e5(0.01),
            {
                "db_streamer.iteration.outcome": "lock_not_acquired",
                "error.type": "app.dao.notifications_wal_changes_dao.LockNotAcquired",
            },
        ),
        call.select((pipe_fds[0],), (), (), 1),
        call.touch(AnyStringMatching(r".*healthcheck\/db_streamer\.healthy", coerce=True)),
        call.connection.execute(
            AnyStringMatching(r".*pg_create_logical_replication_slot.*", flags=re.S, coerce=True),
            {"slot_name": "db_streamer_some_db_name"},
        ),
        call.inner("db_streamer_some_db_name", connection=mock_manager.connection, upto_nchanges=10000),
        call.metric_result_raw_change_rows.record(3),
        call.metric_result_applied_upserts.record(0),
        *_expand_metric_result_change_counts_calls(0, 0, 2, 0, 0),
        call.metric_iteration_duration.record(
            _approx1e5(0.1), {"db_streamer.iteration.outcome": "raw_changes_lt_nchanges"}
        ),
        call.select((pipe_fds[0],), (), (), 1),
    ]


def test_loop_no_changes_then_plenty(
    caplog, notify_api, notify_app_no_context, healthcheck_path, pipe_fds, frozen_time, mocker
):
    def _inner_side_effect(write_fd, mock_manager):
        for _ in range(12):
            frozen_time.tick(0.1)

            yield ProcessNotificationsReplicationSlotChangesResult(
                change_counter_keys=0,
                advanced_to_lsn=None,
                raw_change_rows=0,
                counted_inserts=0,
                counted_updates=0,
                ignored_inserts=0,
                ignored_updates=0,
                ignored_deletes=0,
                applied_upserts=0,
            )

        frozen_time.tick(0.2)

        yield ProcessNotificationsReplicationSlotChangesResult(
            change_counter_keys=0,
            advanced_to_lsn="13/567",
            raw_change_rows=70_000,
            counted_inserts=0,
            counted_updates=0,
            ignored_inserts=0,
            ignored_updates=0,
            ignored_deletes=2,
            applied_upserts=0,
        )

        # force it to perform multiple reads to discover the SIGTERM
        os.write(write_fd, bytes((signal.SIGINT,) * 123) + bytes((signal.SIGTERM,)))

        frozen_time.tick(0.05)

        yield ProcessNotificationsReplicationSlotChangesResult(
            change_counter_keys=0,
            advanced_to_lsn="13/999",
            raw_change_rows=2,
            counted_inserts=0,
            counted_updates=0,
            ignored_inserts=0,
            ignored_updates=5,
            ignored_deletes=0,
            applied_upserts=0,
        )

    mock_manager = _common_test_body(
        _inner_side_effect, caplog, notify_api, healthcheck_path, pipe_fds, frozen_time, mocker
    )

    assert caplog.messages == [
        "Created replication slot 'db_streamer_some_db_name'",
        "Received terminating signal(s): SIGINT, SIGTERM",
    ]
    assert mock_manager.mock_calls == [
        call.select((pipe_fds[0],), (), (), 0),  # initial 0s timeout
    ] + (
        [
            call.touch(AnyStringMatching(r".*healthcheck\/db_streamer\.healthy", coerce=True)),
            call.connection.execute(
                AnyStringMatching(r".*pg_create_logical_replication_slot.*", flags=re.S, coerce=True),
                {"slot_name": "db_streamer_some_db_name"},
            ),
            call.inner("db_streamer_some_db_name", connection=mock_manager.connection, upto_nchanges=10000),
            call.metric_result_raw_change_rows.record(0),
            call.metric_result_applied_upserts.record(0),
            *_expand_metric_result_change_counts_calls(0, 0, 0, 0, 0),
            call.metric_iteration_duration.record(_approx1e5(0.1), {"db_streamer.iteration.outcome": "no_raw_changes"}),
            call.select((pipe_fds[0],), (), (), 1),
        ]
        * 10  # cycle repeated until we transition to 5s timeouts
    ) + (
        [
            call.touch(AnyStringMatching(r".*healthcheck\/db_streamer\.healthy", coerce=True)),
            call.connection.execute(
                AnyStringMatching(r".*pg_create_logical_replication_slot.*", flags=re.S, coerce=True),
                {"slot_name": "db_streamer_some_db_name"},
            ),
            call.inner("db_streamer_some_db_name", connection=mock_manager.connection, upto_nchanges=10000),
            call.metric_result_raw_change_rows.record(0),
            call.metric_result_applied_upserts.record(0),
            *_expand_metric_result_change_counts_calls(0, 0, 0, 0, 0),
            call.metric_iteration_duration.record(_approx1e5(0.1), {"db_streamer.iteration.outcome": "no_raw_changes"}),
            call.select((pipe_fds[0],), (), (), 5),
        ]
        * 2  # cycle repeated until we actually receive data
    ) + [
        call.touch(AnyStringMatching(r".*healthcheck\/db_streamer\.healthy", coerce=True)),
        call.connection.execute(
            AnyStringMatching(r".*pg_create_logical_replication_slot.*", flags=re.S, coerce=True),
            {"slot_name": "db_streamer_some_db_name"},
        ),
        call.inner("db_streamer_some_db_name", connection=mock_manager.connection, upto_nchanges=10000),
        call.metric_result_raw_change_rows.record(70_000),
        call.metric_result_applied_upserts.record(0),
        *_expand_metric_result_change_counts_calls(0, 0, 0, 0, 2),
        call.metric_iteration_duration.record(
            _approx1e5(0.2), {"db_streamer.iteration.outcome": "raw_changes_ge_nchanges"}
        ),
        call.select((pipe_fds[0],), (), (), 0),
        call.touch(AnyStringMatching(r".*healthcheck\/db_streamer\.healthy", coerce=True)),
        call.connection.execute(
            AnyStringMatching(r".*pg_create_logical_replication_slot.*", flags=re.S, coerce=True),
            {"slot_name": "db_streamer_some_db_name"},
        ),
        call.inner("db_streamer_some_db_name", connection=mock_manager.connection, upto_nchanges=10000),
        call.metric_result_raw_change_rows.record(2),
        call.metric_result_applied_upserts.record(0),
        *_expand_metric_result_change_counts_calls(0, 0, 0, 5, 0),
        call.metric_iteration_duration.record(
            _approx1e5(0.05), {"db_streamer.iteration.outcome": "raw_changes_lt_nchanges"}
        ),
        call.select((pipe_fds[0],), (), (), 1),
    ]


def test_loop_non_terminating_signals(
    caplog, notify_api, notify_app_no_context, healthcheck_path, pipe_fds, frozen_time, mocker
):
    def _inner_side_effect(write_fd, mock_manager):
        frozen_time.tick(0.1)
        yield ProcessNotificationsReplicationSlotChangesResult(
            change_counter_keys=5,
            advanced_to_lsn="13/199",
            raw_change_rows=9,
            counted_inserts=3,
            counted_updates=4,
            ignored_inserts=1,
            ignored_updates=2,
            ignored_deletes=3,
            applied_upserts=5,
        )

        frozen_time.tick(0.2)
        os.write(write_fd, bytes((signal.SIGUSR1,)) * 250)

        yield ProcessNotificationsReplicationSlotChangesResult(
            change_counter_keys=1,
            advanced_to_lsn="13/299",
            raw_change_rows=8,
            counted_inserts=1,
            counted_updates=1,
            ignored_inserts=1,
            ignored_updates=1,
            ignored_deletes=1,
            applied_upserts=3,
        )

        frozen_time.tick(0.3)

        yield ProcessNotificationsReplicationSlotChangesResult(
            change_counter_keys=0,
            advanced_to_lsn="13/399",
            raw_change_rows=7,
            counted_inserts=0,
            counted_updates=0,
            ignored_inserts=0,
            ignored_updates=0,
            ignored_deletes=0,
            applied_upserts=0,
        )

        frozen_time.tick(0.25)
        os.write(
            write_fd,
            bytes(
                (
                    signal.SIGHUP,
                    signal.SIGUSR2,
                )
            )
            * 4,
        )

        yield ProcessNotificationsReplicationSlotChangesResult(
            change_counter_keys=1,
            advanced_to_lsn="13/499",
            raw_change_rows=7,
            counted_inserts=1,
            counted_updates=0,
            ignored_inserts=1,
            ignored_updates=0,
            ignored_deletes=0,
            applied_upserts=1,
        )

        frozen_time.tick(0.15)
        os.write(write_fd, bytes((signal.SIGSTOP,)))
        mock_manager._slot_created = False  # oops someone deleted it

        yield ProcessNotificationsReplicationSlotChangesResult(
            change_counter_keys=0,
            advanced_to_lsn="13/899",
            raw_change_rows=0,
            counted_inserts=0,
            counted_updates=0,
            ignored_inserts=0,
            ignored_updates=0,
            ignored_deletes=0,
            applied_upserts=0,
        )

        frozen_time.tick(0.05)
        os.write(write_fd, bytes((signal.SIGINT,)))  # end the test

        yield ProcessNotificationsReplicationSlotChangesResult(
            change_counter_keys=0,
            advanced_to_lsn="13/999",
            raw_change_rows=0,
            counted_inserts=0,
            counted_updates=0,
            ignored_inserts=0,
            ignored_updates=0,
            ignored_deletes=0,
            applied_upserts=0,
        )

    mocker.patch(
        "app.db_streamer.BACKOFF_SEQUENCE",
        new=(
            0,
            2,
            4,
        ),
    )

    mock_manager = _common_test_body(
        _inner_side_effect, caplog, notify_api, healthcheck_path, pipe_fds, frozen_time, mocker
    )

    assert caplog.messages == [
        "Created replication slot 'db_streamer_some_db_name'",
        "Created replication slot 'db_streamer_some_db_name'",  # recreated because of apparent deletion
        "Received terminating signal(s): SIGINT",
    ]
    assert mock_manager.mock_calls == [
        call.select((pipe_fds[0],), (), (), 0),
        call.touch(AnyStringMatching(r".*healthcheck\/db_streamer\.healthy", coerce=True)),
        call.connection.execute(
            AnyStringMatching(r".*pg_create_logical_replication_slot.*", flags=re.S, coerce=True),
            {"slot_name": "db_streamer_some_db_name"},
        ),
        call.inner("db_streamer_some_db_name", connection=mock_manager.connection, upto_nchanges=10000),
        call.metric_result_raw_change_rows.record(9),
        call.metric_result_applied_upserts.record(5),
        call.metric_result_write_reduction_factor.record(_approx1e5(2.2)),
        *_expand_metric_result_change_counts_calls(3, 4, 1, 2, 3),
        call.metric_iteration_duration.record(
            _approx1e5(0.1), {"db_streamer.iteration.outcome": "raw_changes_lt_nchanges"}
        ),
        call.select((pipe_fds[0],), (), (), 2),
        call.touch(AnyStringMatching(r".*healthcheck\/db_streamer\.healthy", coerce=True)),
        call.connection.execute(
            AnyStringMatching(r".*pg_create_logical_replication_slot.*", flags=re.S, coerce=True),
            {"slot_name": "db_streamer_some_db_name"},
        ),
        call.inner("db_streamer_some_db_name", connection=mock_manager.connection, upto_nchanges=10000),
        call.metric_result_raw_change_rows.record(8),
        call.metric_result_applied_upserts.record(3),
        call.metric_result_write_reduction_factor.record(_approx1e5(1.0)),
        *_expand_metric_result_change_counts_calls(1, 1, 1, 1, 1),
        call.metric_iteration_duration.record(
            _approx1e5(0.2), {"db_streamer.iteration.outcome": "raw_changes_lt_nchanges"}
        ),
        call.select((pipe_fds[0],), (), (), 2),
        call.touch(AnyStringMatching(r".*healthcheck\/db_streamer\.healthy", coerce=True)),
        call.connection.execute(
            AnyStringMatching(r".*pg_create_logical_replication_slot.*", flags=re.S, coerce=True),
            {"slot_name": "db_streamer_some_db_name"},
        ),
        call.inner("db_streamer_some_db_name", connection=mock_manager.connection, upto_nchanges=10000),
        call.metric_result_raw_change_rows.record(7),
        call.metric_result_applied_upserts.record(0),
        *_expand_metric_result_change_counts_calls(0, 0, 0, 0, 0),
        call.metric_iteration_duration.record(
            _approx1e5(0.3), {"db_streamer.iteration.outcome": "raw_changes_lt_nchanges"}
        ),
        call.select((pipe_fds[0],), (), (), 2),
        call.touch(AnyStringMatching(r".*healthcheck\/db_streamer\.healthy", coerce=True)),
        call.connection.execute(
            AnyStringMatching(r".*pg_create_logical_replication_slot.*", flags=re.S, coerce=True),
            {"slot_name": "db_streamer_some_db_name"},
        ),
        call.inner("db_streamer_some_db_name", connection=mock_manager.connection, upto_nchanges=10000),
        call.metric_result_raw_change_rows.record(7),
        call.metric_result_applied_upserts.record(1),
        call.metric_result_write_reduction_factor.record(_approx1e5(1.0)),
        *_expand_metric_result_change_counts_calls(1, 0, 1, 0, 0),
        call.metric_iteration_duration.record(
            _approx1e5(0.25), {"db_streamer.iteration.outcome": "raw_changes_lt_nchanges"}
        ),
        call.select((pipe_fds[0],), (), (), 2),
        call.touch(AnyStringMatching(r".*healthcheck\/db_streamer\.healthy", coerce=True)),
        call.connection.execute(
            AnyStringMatching(r".*pg_create_logical_replication_slot.*", flags=re.S, coerce=True),
            {"slot_name": "db_streamer_some_db_name"},
        ),
        call.inner("db_streamer_some_db_name", connection=mock_manager.connection, upto_nchanges=10000),
        call.metric_result_raw_change_rows.record(0),
        call.metric_result_applied_upserts.record(0),
        *_expand_metric_result_change_counts_calls(0, 0, 0, 0, 0),
        call.metric_iteration_duration.record(_approx1e5(0.15), {"db_streamer.iteration.outcome": "no_raw_changes"}),
        call.select((pipe_fds[0],), (), (), 4),
        call.touch(AnyStringMatching(r".*healthcheck\/db_streamer\.healthy", coerce=True)),
        call.connection.execute(
            AnyStringMatching(r".*pg_create_logical_replication_slot.*", flags=re.S, coerce=True),
            {"slot_name": "db_streamer_some_db_name"},
        ),
        call.inner("db_streamer_some_db_name", connection=mock_manager.connection, upto_nchanges=10000),
        call.metric_result_raw_change_rows.record(0),
        call.metric_result_applied_upserts.record(0),
        *_expand_metric_result_change_counts_calls(0, 0, 0, 0, 0),
        call.metric_iteration_duration.record(_approx1e5(0.05), {"db_streamer.iteration.outcome": "no_raw_changes"}),
        call.select((pipe_fds[0],), (), (), 4),  # 4 being limit of BACKOFF_SEQUENCE
    ]


def test_loop_exceptions(caplog, notify_api, notify_app_no_context, healthcheck_path, pipe_fds, frozen_time, mocker):
    def _inner_side_effect(write_fd, mock_manager):
        frozen_time.tick(0.11)

        yield ProcessNotificationsReplicationSlotChangesResult(
            change_counter_keys=1,
            advanced_to_lsn="13/A0",
            raw_change_rows=3,
            counted_inserts=1,
            counted_updates=0,
            ignored_inserts=0,
            ignored_updates=0,
            ignored_deletes=0,
            applied_upserts=1,
        )

        for _ in range(5):
            frozen_time.tick(0.12)
            yield LockNotAcquired

        frozen_time.tick(0.13)

        yield ProcessNotificationsReplicationSlotChangesResult(
            change_counter_keys=1,
            advanced_to_lsn="13/A9",
            raw_change_rows=30_000,
            counted_inserts=1,
            counted_updates=0,
            ignored_inserts=1,
            ignored_updates=0,
            ignored_deletes=0,
            applied_upserts=1,
        )

        frozen_time.tick(55)

        # this will have an effect *after* the next yield when the following loop iteration tries to ensure the slot
        # exists, then should immediately revert to its old behaviour
        mock_manager._execute_retval_queue.append(TypeError("Something worse happened"))

        yield ValueError("Something bad happened")

        frozen_time.tick(0.33)

        yield ProcessNotificationsReplicationSlotChangesResult(
            change_counter_keys=0,
            advanced_to_lsn="13/C5",
            raw_change_rows=0,
            counted_inserts=0,
            counted_updates=0,
            ignored_inserts=0,
            ignored_updates=0,
            ignored_deletes=0,
            applied_upserts=0,
        )

        frozen_time.tick(0.44)

        yield SyntaxError("It's happening again")

        frozen_time.tick(0.55)

        yield OSError("That's enough")

    mocker.patch(
        "app.db_streamer.BACKOFF_SEQUENCE",
        new=(
            0,
            2,
            4,
        ),
    )
    mocker.patch("app.db_streamer.TOPLEVEL_EXCEPTION_LIMIT", new=4)

    mock_manager = _common_test_body(
        _inner_side_effect,
        caplog,
        notify_api,
        healthcheck_path,
        pipe_fds,
        frozen_time,
        mocker,
        context_manager=pytest.raises(SystemExit, match="49"),
    )

    assert caplog.messages == [
        "Created replication slot 'db_streamer_some_db_name'",
        "Couldn't acquire advisory lock",
        "Couldn't acquire advisory lock",
        "Couldn't acquire advisory lock",
        "Couldn't acquire advisory lock",
        "Couldn't acquire advisory lock",
        "Caught exception ValueError('Something bad happened')",
        "Caught exception TypeError('Something worse happened')",  # from ensuring the slot exists
        'Caught exception SyntaxError("It\'s happening again")',
        'Exiting due to exception OSError("That\'s enough") (TOPLEVEL_EXCEPTION_LIMIT reached)',
    ]
    assert mock_manager.mock_calls == [
        call.select((pipe_fds[0],), (), (), 0),
        call.touch(AnyStringMatching(r".*healthcheck\/db_streamer\.healthy", coerce=True)),
        call.connection.execute(
            AnyStringMatching(r".*pg_create_logical_replication_slot.*", flags=re.S, coerce=True),
            {"slot_name": "db_streamer_some_db_name"},
        ),
        call.inner("db_streamer_some_db_name", connection=mock_manager.connection, upto_nchanges=10000),
        call.metric_result_raw_change_rows.record(3),
        call.metric_result_applied_upserts.record(1),
        call.metric_result_write_reduction_factor.record(1),
        *_expand_metric_result_change_counts_calls(1, 0, 0, 0, 0),
        call.metric_iteration_duration.record(
            _approx1e5(0.11), {"db_streamer.iteration.outcome": "raw_changes_lt_nchanges"}
        ),
        call.select((pipe_fds[0],), (), (), 2),
    ] + (
        [
            call.touch(AnyStringMatching(r".*healthcheck\/db_streamer\.healthy", coerce=True)),
            call.connection.execute(
                AnyStringMatching(r".*pg_create_logical_replication_slot.*", flags=re.S, coerce=True),
                {"slot_name": "db_streamer_some_db_name"},
            ),
            call.inner("db_streamer_some_db_name", connection=mock_manager.connection, upto_nchanges=10000),
            call.metric_iteration_duration.record(
                _approx1e5(0.12),
                {
                    "db_streamer.iteration.outcome": "lock_not_acquired",
                    "error.type": "app.dao.notifications_wal_changes_dao.LockNotAcquired",
                },
            ),
            call.select((pipe_fds[0],), (), (), 2),
        ]
        * 5
    ) + [
        call.touch(AnyStringMatching(r".*healthcheck\/db_streamer\.healthy", coerce=True)),
        call.connection.execute(
            AnyStringMatching(r".*pg_create_logical_replication_slot.*", flags=re.S, coerce=True),
            {"slot_name": "db_streamer_some_db_name"},
        ),
        call.inner("db_streamer_some_db_name", connection=mock_manager.connection, upto_nchanges=10000),
        call.metric_result_raw_change_rows.record(30_000),
        call.metric_result_applied_upserts.record(1),
        call.metric_result_write_reduction_factor.record(1),
        *_expand_metric_result_change_counts_calls(1, 0, 1, 0, 0),
        call.metric_iteration_duration.record(
            _approx1e5(0.13), {"db_streamer.iteration.outcome": "raw_changes_ge_nchanges"}
        ),
        call.select((pipe_fds[0],), (), (), 0),
        call.touch(AnyStringMatching(r".*healthcheck\/db_streamer\.healthy", coerce=True)),
        call.connection.execute(
            AnyStringMatching(r".*pg_create_logical_replication_slot.*", flags=re.S, coerce=True),
            {"slot_name": "db_streamer_some_db_name"},
        ),
        call.inner("db_streamer_some_db_name", connection=mock_manager.connection, upto_nchanges=10000),
        call.metric_iteration_duration.record(
            _approx1e5(55),
            {
                "db_streamer.iteration.outcome": "exception",
                "error.type": "builtins.ValueError",
            },
        ),
        call.select((pipe_fds[0],), (), (), 2),
        call.touch(AnyStringMatching(r".*healthcheck\/db_streamer\.healthy", coerce=True)),
        call.connection.execute(
            AnyStringMatching(r".*pg_create_logical_replication_slot.*", flags=re.S, coerce=True),
            {"slot_name": "db_streamer_some_db_name"},
        ),
        # NOTE no `inner` call
        call.metric_iteration_duration.record(
            _approx1e5(0),
            {
                "db_streamer.iteration.outcome": "exception",
                "error.type": "builtins.TypeError",
            },
        ),
        call.select((pipe_fds[0],), (), (), 4),
        call.touch(AnyStringMatching(r".*healthcheck\/db_streamer\.healthy", coerce=True)),
        call.connection.execute(
            AnyStringMatching(r".*pg_create_logical_replication_slot.*", flags=re.S, coerce=True),
            {"slot_name": "db_streamer_some_db_name"},
        ),
        call.inner("db_streamer_some_db_name", connection=mock_manager.connection, upto_nchanges=10000),
        call.metric_result_raw_change_rows.record(0),
        call.metric_result_applied_upserts.record(0),
        *_expand_metric_result_change_counts_calls(0, 0, 0, 0, 0),
        call.metric_iteration_duration.record(_approx1e5(0.33), {"db_streamer.iteration.outcome": "no_raw_changes"}),
        call.select((pipe_fds[0],), (), (), 4),
        call.touch(AnyStringMatching(r".*healthcheck\/db_streamer\.healthy", coerce=True)),
        call.connection.execute(
            AnyStringMatching(r".*pg_create_logical_replication_slot.*", flags=re.S, coerce=True),
            {"slot_name": "db_streamer_some_db_name"},
        ),
        call.inner("db_streamer_some_db_name", connection=mock_manager.connection, upto_nchanges=10000),
        call.metric_iteration_duration.record(
            _approx1e5(0.44),
            {
                "db_streamer.iteration.outcome": "exception",
                "error.type": "builtins.SyntaxError",
            },
        ),
        call.select((pipe_fds[0],), (), (), 4),
        call.touch(AnyStringMatching(r".*healthcheck\/db_streamer\.healthy", coerce=True)),
        call.connection.execute(
            AnyStringMatching(r".*pg_create_logical_replication_slot.*", flags=re.S, coerce=True),
            {"slot_name": "db_streamer_some_db_name"},
        ),
        call.inner("db_streamer_some_db_name", connection=mock_manager.connection, upto_nchanges=10000),
    ]
