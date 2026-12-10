import signal
import os
import pathlib

import pytest
from flask import has_app_context

from app.db_streamer import db_streamer_loop
from app.dao.notifications_wal_changes_dao import ProcessNotificationsReplicationSlotChangesResult, LockNotAcquired
from tests.conftest import set_config


@pytest.fixture
def pipe_fds():
    signal_read_fd, signal_write_fd = os.pipe()
    os.set_blocking(signal_read_fd, False)
    os.set_blocking(signal_write_fd, False)

    yield signal_read_fd, signal_write_fd

    os.close(signal_read_fd)
    os.close(signal_write_fd)


@pytest.fixture
def healthcheck_tmpdir(notify_api, tmp_path):
    hc = tmp_path / "healthcheck" / "db_streamer.healthy"
    with set_config(notify_api, "DB_STREAMER_HEALTHCHECK_FILE", str(hc)):
        yield hc


def test_dummy(caplog, notify_api, notify_app_no_context, healthcheck_tmpdir, pipe_fds, mocker):
    def _inner_side_effect():
        yield LockNotAcquired

        os.write(pipe_fds[1], bytes((signal.SIGTERM,)))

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
            side_effect=_inner_side_effect(),
        ),
        "inner",
    )
    mock_manager.attach_mock(
        mocker.patch("app.db_streamer.db").engine.connect.return_value.__enter__.return_value, "connection"
    )
    mock_manager.connection.engine.url.database = "some_db_name"
    mock_manager.attach_mock(mocker.spy(pathlib.PosixPath, "touch"), "touch")

    db_streamer_loop(notify_api, pipe_fds[0], frozenset((signal.SIGTERM,)))

    assert not mock_manager.mock_calls
