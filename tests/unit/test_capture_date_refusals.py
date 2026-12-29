"""What a capture date refuses."""

import pytest

from app import dates


@pytest.mark.parametrize(
    ("date", "precision"),
    [("May 1999", None), ("1700", None), ("1999-13", None), ("1999-05", "week")],
)
def test_a_date_that_cannot_be_read_is_refused(date: str, precision: str | None):
    with pytest.raises(ValueError, match=r"capture|precision"):
        dates.normalise(date, precision)


def test_an_empty_stored_value_is_no_date():
    assert dates._as_effective({"date": " "}, "video") is None  # pyright: ignore[reportPrivateUsage]
