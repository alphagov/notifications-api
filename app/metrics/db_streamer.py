from notifications_utils.semconv import set_error_type
from opentelemetry.metrics import get_meter
from opentelemetry.util.types import AttributeValue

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


_iteration_duration = _meter.create_histogram(
    "db_streamer.iteration.duration",
    unit="s",
    description=("Time spent performing a single db_streamer iteration, whatever the outcome of that iteration was."),
    explicit_bucket_boundaries_advisory=ITERATION_DURATION_HISTOGRAM_BUCKETS,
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
