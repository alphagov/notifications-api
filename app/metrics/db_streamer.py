from notifications_utils.semconv import set_error_type
from opentelemetry.metrics import get_meter
from opentelemetry.util.types import AttributeValue

from app.dao.notifications_wal_changes_dao import ProcessNotificationsReplicationSlotChangesResult

_meter = get_meter(__name__)


ITERATION_DURATION_HISTOGRAM_BUCKETS = [
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.0,
    4.0,
    8.0,
    15.0,
    30.0,
    60.0,
    120.0,
]


COUNT_HISTOGRAM_BUCKETS = [0] + [2**n for n in range(17)]


_iteration_duration = _meter.create_histogram(
    "db_streamer.iteration.duration",
    unit="s",
    description=("Time spent performing a single db_streamer iteration, whatever the outcome of that iteration was."),
    explicit_bucket_boundaries_advisory=ITERATION_DURATION_HISTOGRAM_BUCKETS,
)


_result_raw_change_rows = _meter.create_histogram(
    "db_streamer.iteration.result.raw_change_rows",
    unit="1",
    description="Total number of change rows returned by peek_changes call in this db_streamer iteration.",
    explicit_bucket_boundaries_advisory=COUNT_HISTOGRAM_BUCKETS,
)


_result_change_counts = _meter.create_histogram(
    "db_streamer.iteration.result.change_counts",
    unit="1",
    description="Total number of (INSERT/UPDATE/DELETE) changes counted or ignored in this db_streamer iteration.",
    explicit_bucket_boundaries_advisory=COUNT_HISTOGRAM_BUCKETS,
)


_result_applied_upserts = _meter.create_histogram(
    "db_streamer.iteration.result.applied_upserts",
    unit="1",
    description="Total number of rows 'upsert'ed by this db_streamer iteration.",
    explicit_bucket_boundaries_advisory=COUNT_HISTOGRAM_BUCKETS,
)


_result_write_reduction_factor = _meter.create_histogram(
    "db_streamer.iteration.result.write_reduction_factor",
    unit="1",
    description=(
        "Factor by which this iteration reduced row-writes compared to a naive change-tracking implementation "
        "(e.g. using triggers), 1.0 being no reduction."
    ),
    explicit_bucket_boundaries_advisory=COUNT_HISTOGRAM_BUCKETS,
)


def record_iteration_duration(duration: float, outcome: str) -> None:
    attributes: dict[str, AttributeValue] = {
        "db_streamer.iteration.outcome": outcome,
    }

    set_error_type(attributes)

    _iteration_duration.record(
        duration,
        attributes,
    )


def record_process_changes_result(result: ProcessNotificationsReplicationSlotChangesResult) -> None:
    _result_raw_change_rows.record(result.raw_change_rows)
    _result_applied_upserts.record(result.applied_upserts)

    if (write_reduction_factor := result.get_write_reduction_factor()) is not None:
        _result_write_reduction_factor.record(write_reduction_factor)

    _result_change_counts.record(
        result.counted_inserts,
        {
            "db_streamer.iteration.result.changes.operation": "insert",
            "db_streamer.iteration.result.changes.treatment": "counted",
        },
    )
    _result_change_counts.record(
        result.counted_updates,
        {
            "db_streamer.iteration.result.changes.operation": "update",
            "db_streamer.iteration.result.changes.treatment": "counted",
        },
    )
    _result_change_counts.record(
        result.ignored_inserts,
        {
            "db_streamer.iteration.result.changes.operation": "insert",
            "db_streamer.iteration.result.changes.treatment": "ignored",
        },
    )
    _result_change_counts.record(
        result.ignored_updates,
        {
            "db_streamer.iteration.result.changes.operation": "update",
            "db_streamer.iteration.result.changes.treatment": "ignored",
        },
    )
    _result_change_counts.record(
        result.ignored_deletes,
        {
            "db_streamer.iteration.result.changes.operation": "delete",
            "db_streamer.iteration.result.changes.treatment": "ignored",
        },
    )
