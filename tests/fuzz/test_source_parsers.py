"""Station data is untrusted: parsers return a value or refuse, never crash otherwise."""

import math

from hypothesis import example, given
from hypothesis import strategies as st

from app.services.collection_schedule import failure_delay, next_delay, retry_after
from app.services.metadata import _json_path, parse_icy_block, radiofrance_start, split_title

JSON = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats() | st.text(max_size=20),
    lambda inner: st.lists(inner, max_size=4) | st.dictionaries(st.text(max_size=8), inner),
    max_leaves=20,
)


@given(st.text(max_size=400))
def test_split_title(raw):
    artist, title = split_title(raw)
    assert isinstance(title, str)
    assert artist is None or (artist and artist == artist.strip())
    assert "\x00" not in title and title == title.strip()


@given(st.binary(max_size=600))
def test_icy_block(block):
    title = parse_icy_block(block)
    assert title is None or (title and title == title.strip())


@example(4.4e-238)
@example("1969-12-31T00:00:00Z")
@given(st.one_of(JSON, st.text(max_size=40)))
def test_radiofrance_start(value):
    start = radiofrance_start(value)
    assert start is None or (isinstance(start, int) and start > 0)


@given(JSON, st.text(alphabet="ab.0123", max_size=10))
def test_json_path_refuses_with_lookup_errors_only(payload, path):
    try:
        _json_path(payload, path)
    except (KeyError, IndexError, TypeError, ValueError):
        pass


@given(st.one_of(st.none(), st.text(max_size=60), st.integers().map(str)))
def test_retry_after(value):
    delay = retry_after(value)
    assert delay is None or 0 <= delay <= 2**31 - 1


@given(st.integers(min_value=0, max_value=10_000), st.one_of(st.none(), st.floats(0, 1e6)))
def test_failure_delay_is_bounded_and_grows(failures, provider):
    delay = failure_delay(failures, provider)
    assert delay >= failure_delay(max(0, failures - 1), provider)
    assert delay <= max(300, provider or 0)


@given(
    st.dictionaries(st.integers(), st.floats(-1e6, 1e6, allow_nan=False), max_size=10),
    st.floats(-1e6, 1e6, allow_nan=False),
)
def test_next_delay_is_bounded(schedule, now):
    delay = next_delay(schedule, now)
    assert 1 <= delay <= 20 and not math.isnan(delay)
