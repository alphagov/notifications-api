import os
import pathlib
import signal
from select import select

import pytest
from freezegun import freeze_time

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
    # all this achieves is avoiding the whole test body being indented an extra level
    with freeze_time("2025-06-07T08:09:10Z") as f:
        yield f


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


def test_dummy(caplog, notify_api, notify_app_no_context, healthcheck_path, pipe_fds, frozen_time, mocker):
    def _inner_side_effect(write_fd):
        yield LockNotAcquired

        for _ in range(40):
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

        os.write(write_fd, bytes((signal.SIGTERM,)))

        yield ProcessNotificationsReplicationSlotChangesResult(
            change_counter_keys=0,
            advanced_to_lsn="0/E5",
            raw_change_rows=3,
            counted_inserts=0,
            counted_updates=0,
            ignored_inserts=2,
            ignored_updates=0,
            ignored_deletes=0,
            applied_upserts=0,
        )

    mock_manager = mocker.Mock()

    mock_manager.attach_mock(
        mocker.patch(
            "app.db_streamer.dao_process_notifications_replication_slot_changes",
            autospec=True,
            side_effect=_inner_side_effect(pipe_fds[1]),
        ),
        "inner",
    )
    mock_manager.attach_mock(mocker.spy(pathlib.PosixPath, "touch"), "touch")
    mock_manager.attach_mock(
        mocker.patch("app.db_streamer.select", autospec=True, wraps=_make_select_wrapper(frozen_time)), "select"
    )

    mock_manager.attach_mock(
        mocker.patch("app.db_streamer.db").engine.connect.return_value.__enter__.return_value, "connection"
    )
    mock_manager.connection.engine.url.database = "some_db_name"

    db_streamer_loop(notify_api, pipe_fds[0], frozenset((signal.SIGTERM, signal.SIGINT,)))

    assert healthcheck_path.exists()

    assert not mock_manager.mock_calls
