"""Each request can tell where its time went."""
import asyncio
import contextvars

import pytest

from sat_wms import timings


def test_nothing_is_recorded_outside_a_request():
    def outside():
        with timings.stage("read"):
            pass
        timings.note("scenes", 3)
        return timings.current()

    assert contextvars.Context().run(outside) is None


def test_stages_and_notes_of_a_request_are_summarised_in_order():
    record = timings.start()
    with timings.stage("catalogue"):
        pass
    with timings.stage("read"):
        pass
    timings.note("scenes", 3)
    timings.note("cache", "miss")
    summary = record.summary()
    assert summary.split()[0].startswith("catalogue=")
    assert summary.split()[1].startswith("read=")
    assert summary.endswith("scenes=3 cache=miss")
    assert all(part.split("=")[1].endswith("ms") for part in summary.split()[:2])


def test_the_time_of_a_stage_is_measured(monkeypatch):
    clock = iter([10.0, 10.25])
    monkeypatch.setattr(timings.time, "perf_counter", lambda: next(clock))
    record = timings.start()
    with timings.stage("read"):
        pass
    assert record.summary() == "read=250ms"


def test_a_stage_entered_several_times_adds_up(monkeypatch):
    clock = iter([0.0, 0.1, 5.0, 5.2])
    monkeypatch.setattr(timings.time, "perf_counter", lambda: next(clock))
    record = timings.start()
    for _ in range(2):
        with timings.stage("read"):
            pass
    assert record.summary() == "read=300ms"


def test_a_stage_that_fails_is_still_counted(monkeypatch):
    clock = iter([0.0, 0.5])
    monkeypatch.setattr(timings.time, "perf_counter", lambda: next(clock))
    record = timings.start()
    with pytest.raises(RuntimeError), timings.stage("read"):
        raise RuntimeError
    assert record.summary() == "read=500ms"


def test_a_request_with_nothing_to_tell_has_an_empty_summary():
    assert timings.start().summary() == ""


@pytest.mark.asyncio
async def test_what_tasks_of_the_request_record_ends_up_in_its_record():
    record = timings.start()

    async def work():
        timings.note("scenes", 2)

    await asyncio.gather(work())
    assert record.summary() == "scenes=2"


@pytest.mark.asyncio
async def test_requests_served_at_the_same_time_keep_separate_records():
    async def request(scenes):
        record = timings.start()
        await asyncio.sleep(0)
        timings.note("scenes", scenes)
        return record.summary()

    assert await asyncio.gather(request(1), request(2)) == ["scenes=1", "scenes=2"]
