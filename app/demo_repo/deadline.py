"""Convert an ISO 8601 contest deadline to UTC."""
from datetime import datetime, timezone


def deadline_utc(timestamp):
    deadline = datetime.fromisoformat(timestamp)
    if deadline.tzinfo is None:
        raise ValueError("A UTC offset is required")
    return deadline.replace(tzinfo=timezone.utc)
