import logging
import os
import signal
from collections.abc import Iterator, Set
from itertools import chain
from pathlib import Path
from select import select
from sys import exit
from time import perf_counter
from typing import Final

from flask import Flask, current_app
from sqlalchemy import text
from sqlalchemy.engine import Connection

from app import db
from app.dao.notifications_wal_changes_dao import (
    REPLICATION_SLOT_UPTO_NCHANGES,
    LockNotAcquired,
    dao_process_notifications_replication_slot_changes,
)
from app.metrics.db_streamer import record_iteration_duration, record_process_changes_result

# not using current_app.logger because we'll be jumping in and out of app contexts
logger = logging.getLogger(__name__)


# this sequence determines how many seconds we will sleep as we decide whether our loop should be tighter
# or looser. a tight loop (when we know we almost certainly have a backlog of changes to continue
# processing) will sleep for `BACKOFF_SEQUENCE[0]` seconds, and a very loose loop that hasn't seen
# changes for a while will be sleeping for the maximum (`BACKOFF_SEQUENCE[-1]` seconds) every iteration.
BACKOFF_SEQUENCE: Final[tuple[float, ...]] = (0,) + ((1,) * 10) + ((5,) * 20) + ((10,) * 20) + (20,)

TOPLEVEL_EXCEPTION_LIMIT: Final[int] = 20


def _read_fd_until_blocks(fd: int, read_size: int) -> Iterator[bytes]:
    # it's unlikely that something will send us so many signals that multiple read calls
    # are actually necessary but it's not impossible
    while True:
        try:
            yield os.read(fd, read_size)
        except BlockingIOError:
            return


def _interruptible_sleep(
    signal_read_fd: int, timeout: float, terminating_signals: Set[signal.Signals]
) -> Set[signal.Signals]:
    readable, *_ = select((signal_read_fd,), (), (), timeout)
    if readable:
        received_signals = {signal.Signals(n) for n in chain.from_iterable(_read_fd_until_blocks(readable[0], 1024))}

        # a more involved implementation would probably re-enter the `select` for the remaining timeout time
        # if none of the signals turned out to be interesting
        return received_signals & terminating_signals
    else:
        return frozenset({})


def _report_healthy() -> None:
    # update a file's timestamp - this can be checked by a healthcheck process which will fail if it's
    # too far in the past
    healthcheck_file = Path(current_app.config["DB_STREAMER_HEALTHCHECK_FILE"])
    healthcheck_file.parent.mkdir(parents=True, exist_ok=True)
    healthcheck_file.touch()


def _get_slot_name(connection: Connection) -> str:
    # including database name in slot name to avoid collisions - slot names are cluster-global in postgres
    return f"db_streamer_{connection.engine.url.database}"


def _ensure_slot_exists(connection: Connection, slot_name: str) -> None:
    result = connection.execute(
        text(
            """
            SELECT pg_create_logical_replication_slot(:slot_name, 'wal2json')
            WHERE NOT EXISTS (
                SELECT 1
                FROM pg_replication_slots
                WHERE slot_name = :slot_name
            )
            """
        ),
        {"slot_name": slot_name},
    ).all()
    if result:
        extra = {"slot_name": result[0][0], "start_lsn": result[0][1]}
        logger.info("Created replication slot %(slot_name)r", extra, extra=extra)


def db_streamer_loop(app: Flask, signal_read_fd: int, terminating_signals: Set[signal.Signals]) -> None:
    toplevel_exception_count: int = 0
    backoff_index: int = 0

    while not (
        received_signals := _interruptible_sleep(
            signal_read_fd, BACKOFF_SEQUENCE[min(len(BACKOFF_SEQUENCE) - 1, backoff_index)], terminating_signals
        )
    ):
        iteration_start_time: float = perf_counter()
        try:
            # note use of an explicit Connection here. we don't need the features of an ORM session and
            # we *must* perform our actions using a single underlying db session. this connection won't
            # get checked back in until we fall back out of this context manager.
            with app.app_context(), db.engine.connect() as connection:
                _report_healthy()  # we've managed to enter the app context and check out a connection at least

                slot_name = _get_slot_name(connection)

                _ensure_slot_exists(connection, slot_name)

                try:
                    result = dao_process_notifications_replication_slot_changes(
                        slot_name,
                        connection=connection,
                        upto_nchanges=REPLICATION_SLOT_UPTO_NCHANGES,
                    )
                except LockNotAcquired:
                    logger.debug("Couldn't acquire advisory lock")
                    record_iteration_duration(perf_counter() - iteration_start_time, "lock_not_acquired")

                    # reset to the shortest sleep - we'd prefer whatever else has the lock to be able to immediately
                    # re-acquire it and perform another iteration if it wants to, but we want to be ready to step in
                    # quickly if necessary
                    backoff_index = 1
                    continue

                record_process_changes_result(result)

                if not result.raw_change_rows:
                    record_iteration_duration(perf_counter() - iteration_start_time, "no_raw_changes")

                    # we exhausted the changes - loosen the loop for reduced load and log volume on an idle
                    # environment.
                    # increment backoff_index but not past the end of BACKOFF_SEQUENCE
                    backoff_index = min(len(BACKOFF_SEQUENCE) - 1, backoff_index + 1)
                elif result.raw_change_rows < REPLICATION_SLOT_UPTO_NCHANGES:
                    record_iteration_duration(perf_counter() - iteration_start_time, "raw_changes_lt_nchanges")

                    # reset to the shortest sleep to avoid an unnecessarily tight loop and allow
                    # enough changes to accumulate to make our batches efficient
                    backoff_index = 1
                else:
                    record_iteration_duration(perf_counter() - iteration_start_time, "raw_changes_ge_nchanges")

                    # there are almost certainly more changes already waiting for us - reset
                    # to zero sleep.
                    backoff_index = 0
        except Exception as e:
            toplevel_exception_count += 1
            if toplevel_exception_count >= TOPLEVEL_EXCEPTION_LIMIT:
                logger.exception(
                    "Exiting due to exception %r (TOPLEVEL_EXCEPTION_LIMIT reached)",
                    e,
                    extra={"toplevel_exception_count": toplevel_exception_count},
                )
                exit(49)  # arbitrary number unlikely to collide with anything else
            else:
                logger.exception("Caught exception %r", e, extra={"toplevel_exception_count": toplevel_exception_count})
                record_iteration_duration(perf_counter() - iteration_start_time, "exception")

                # increment backoff_index but not past the end of BACKOFF_SEQUENCE. possibly the issue is external
                # and we need to give it a chance to resolve itself. it's likely we'll hit TOPLEVEL_EXCEPTION_LIMIT
                # before backoff_index gets very high anyway
                backoff_index = min(len(BACKOFF_SEQUENCE) - 1, backoff_index + 1)
    else:
        logger.info("Received terminating signal(s): %s", ", ".join(s.name for s in sorted(received_signals)))
