import logging
import os
import signal
from collections.abc import Set
from logging.config import dictConfig as logging_dictConfig
from typing import Final

from notifications_utils.semconv import set_service_instance_id
from opentelemetry.instrumentation import auto_instrumentation

from app import create_app
from app.db_streamer import db_streamer_loop
from app.notify_api_flask_app import NotifyApiFlaskApp

TERMINATING_SIGNALS: Final[Set[signal.Signals]] = frozenset((signal.SIGINT, signal.SIGTERM))


if __name__ == "__main__":
    # set up signal handling to write TERMINATING_SIGNALS events to a file descriptor using set_wakeup_fd instead
    # of actually interrupting us while we're processing. we can pick up the signal "synchronously" when we have
    # finished the iteration and gracefully exit the loop.
    signal_read_fd, signal_write_fd = os.pipe()
    os.set_blocking(signal_read_fd, False)
    os.set_blocking(signal_write_fd, False)

    for s in TERMINATING_SIGNALS:
        # set_wakeup_fd will only operate for signals we've set a handler for, so install a dummy handler
        signal.signal(s, lambda n, f: None)

    signal.set_wakeup_fd(signal_write_fd)

    if os.environ.get("OTEL_SERVICE_NAME") is not None:
        set_service_instance_id()
        auto_instrumentation.initialize()

    application = NotifyApiFlaskApp("app")
    create_app(application)
    application.config["ENABLE_DATABASE_CONNECTION_CHECKOUT_OUTSIDE_CONTEXT_WARNING"] = False

    logging_dictConfig(
        {
            # configuration very similar to that we apply to celery
            "version": 1,
            "disable_existing_loggers": False,
            "formatters": {
                "generic": {
                    "class": "notifications_utils.logging.formatting.JSONFormatter",
                    "format": "ext://notifications_utils.logging.formatting.LOG_FORMAT",
                    "datefmt": "ext://notifications_utils.logging.formatting.TIME_FORMAT",
                },
            },
            "handlers": {
                "default": {
                    "formatter": "generic",
                    "class": "logging.StreamHandler",
                    "stream": "ext://sys.stdout",
                },
            },
            "loggers": {
                "db_streamer": {"handlers": ["default"], "level": "INFO", "propagate": False},
            },
        }
    )
    logging.getLogger("db_streamer").info("Logging configured")

    db_streamer_loop(application, signal_read_fd, TERMINATING_SIGNALS)
