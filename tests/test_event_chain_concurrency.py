from concurrent.futures import ThreadPoolExecutor
from threading import Event as Signal
from types import SimpleNamespace

import pytest

from adl_lite.models import DiscoveryStatus, Event, EventChain, EventType


@pytest.mark.parametrize("empty", [True, False])
def test_writers_cannot_select_the_same_tail(monkeypatch, empty):
    chain = EventChain(concept_id="shared")
    if not empty:
        chain.append(
            Event(
                concept_id="shared",
                event_type=EventType.REGISTER,
                timestamp="2024-01-01T00:00:00+00:00",
            )
        )
    prefix = chain.events
    first = Event(
        concept_id="shared",
        event_type=EventType.VALIDATE,
        payload={"confidence": 0.9},
        timestamp="2024-01-02T00:00:00+00:00",
    )
    second = Event(
        concept_id="shared",
        event_type=EventType.VALIDATE,
        payload={"confidence": 0.2},
        timestamp="2024-01-01T00:00:00+00:00",
    )
    linked, resume = Signal(), Signal()
    finalize = Event.model_post_init
    lock = chain._events_lock

    class ObservedLock:
        def __enter__(self):
            if linked.is_set():
                resume.set()
            lock.acquire()

        def __exit__(self, *exc):
            lock.release()

    def pause_before_publish(event, context):
        finalize(event, context)
        if event is first:
            linked.set()
            assert resume.wait(5), "Second writer never started"

    monkeypatch.setattr(chain, "_events_lock", ObservedLock())
    monkeypatch.setattr(Event, "model_post_init", pause_before_publish)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(chain.append, first)
        try:
            assert linked.wait(5), "First writer never selected a predecessor"
            chain.append(second)
        finally:
            resume.set()
        pending.result(timeout=5)

    assert chain.verify_integrity()
    assert chain.events == [*prefix, first, second]
    assert second.previous_event_id == first.event_id
    assert second.timestamp == first.timestamp
    assert chain.status == DiscoveryStatus.VALIDATED
    assert chain.confidence == pytest.approx(0.9)


def test_failed_finalization_does_not_publish_or_block_the_next_writer(monkeypatch):
    chain = EventChain(concept_id="shared")
    failed = Event(concept_id="shared", event_type=EventType.VALIDATE)
    next_event = Event(concept_id="shared", event_type=EventType.REGISTER)

    def fail(event, context):
        raise ValueError("Failed to finalize event")

    with ThreadPoolExecutor(max_workers=1) as pool:
        with monkeypatch.context() as patch:
            patch.setattr(Event, "model_post_init", fail)
            with pytest.raises(ValueError, match="Failed to finalize"):
                pool.submit(chain.append, failed).result(timeout=5)
        assert not chain.events
        assert chain.status == DiscoveryStatus.PROVISIONAL
        assert chain._events_lock.acquire(timeout=5)
        chain._events_lock.release()
        chain.append(next_event)
    assert chain.events == [next_event]
    assert chain.verify_integrity()


@pytest.mark.parametrize("raise_error", [False, True])
def test_e28_rejects_missing_writes_even_when_the_chain_is_valid(monkeypatch, raise_error):
    from experiments import e28_10k_concurrency as e28

    append = EventChain.append

    def drop_one(chain, event):
        if event.actor == "agent-0":
            if raise_error:
                raise ValueError("Injected worker failure")
            return
        append(chain, event)

    monkeypatch.setattr(EventChain, "append", drop_one)
    ticks = iter((0.0, 0.0005))
    monkeypatch.setattr(e28, "time", SimpleNamespace(perf_counter=ticks.__next__))
    experiment = e28.E28TenKConcurrency()
    experiment.N_CHAINS = 1
    experiment.N_AGENTS = 10
    experiment.EVENTS_PER_AGENT = 1
    experiment.MAX_WORKERS = 2
    result = experiment.run()
    assert result.metrics["integrity_rate"] == 1.0
    assert result.metrics["distribution_ok"]
    assert result.metrics["worker_errors"] == int(raise_error)
    assert result.status == "failed"
    assert result.metrics["total_events"] == 10
    assert result.metrics["appended_events"] == 9
    assert result.metrics["throughput_eps"] == 18_000
