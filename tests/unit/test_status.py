from datetime import timedelta

import pytest

from charon.services.status import format_duration


@pytest.mark.parametrize(
    ("delta", "expected"),
    [
        (timedelta(0), "0s"),
        (timedelta(seconds=5), "5s"),
        (timedelta(minutes=12, seconds=5), "12m 5s"),
        (timedelta(hours=4, minutes=12, seconds=9), "4h 12m"),
        (timedelta(days=3, hours=4, minutes=1), "3d 4h"),
        (timedelta(days=2, minutes=7), "2d 7m"),
        (timedelta(seconds=-10), "0s"),
    ],
)
def test_format_duration(delta: timedelta, expected: str) -> None:
    assert format_duration(delta) == expected
