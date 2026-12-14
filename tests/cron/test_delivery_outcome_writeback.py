"""A queued cron delivery's real outcome is written back onto the run that queued it.

The in-process run hands its send to the durable queue and books ``delivery_queued`` /
ledger ``queued``. Once a gateway drain sends or refuses it, the job and the ledger must
say what actually happened (main's inline ``ok``/``delivered`` and ``delivery_failed``/
``failed`` + error) — including when the drain wins the race against the run's own
bookkeeping write.
"""
import pytest

from cron import executions, jobs, scheduler
from gateway.config import GatewayConfig, Platform, PlatformConfig


@pytest.mark.parametrize("drain_timing", ["after_run", "before_bookkeeping"])
@pytest.mark.parametrize("transport_ok", [True, False], ids=["sent", "refused"])
def test_drained_delivery_outcome_is_written_back(tmp_path, monkeypatch, transport_ok, drain_timing):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    config = GatewayConfig()
    config.platforms[Platform.TELEGRAM] = PlatformConfig(enabled=True)
    monkeypatch.setattr("gateway.config.load_gateway_config", lambda: config)
    sent = []

    async def send(platform, pconfig, chat_id, text, **kwargs):
        sent.append(text)
        return {"success": transport_ok, "message_id": "r",
                "error": None if transport_ok else "transport refused"}

    monkeypatch.setattr("gateway.outbound.send._send_to_platform", send)
    monkeypatch.setattr(scheduler, "run_job", lambda job, **kw: (True, "raw", "the result", None))
    if drain_timing == "before_bookkeeping":
        from cron import delivery_queue
        real_enqueue = delivery_queue.enqueue

        def enqueue_then_drain(*args, **kwargs):
            queued = real_enqueue(*args, **kwargs)
            assert scheduler.drain_delivery_queue({}, None) == 1
            return queued

        monkeypatch.setattr(delivery_queue, "enqueue", enqueue_then_drain)

    job = jobs.create_job(prompt="p", schedule="every 1h", deliver="telegram:fixture")
    scheduler.run_one_job(job)
    if drain_timing == "after_run":
        assert sent == [], "the run only queues; the gateway drain sends"
        assert scheduler.drain_delivery_queue({}, None) == 1

    assert len(sent) == 1
    saved = jobs.get_job(job["id"])
    row = executions.latest_execution(job["id"])
    if transport_ok:
        assert (saved["last_status"], saved["last_delivery_error"]) == ("ok", None)
        assert row["delivery_outcome"] == "delivered"
    else:
        assert saved["last_status"] == "delivery_failed"
        assert "transport refused" in saved["last_delivery_error"]
        assert row["delivery_outcome"] == "failed"


def _queued_job(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(scheduler, "run_job", lambda job, **kw: (True, "raw", "the result", None))
    job = jobs.create_job(prompt="p", schedule="every 1h", deliver="telegram:fixture")
    scheduler.run_one_job(job)
    assert jobs.get_job(job["id"])["last_status"] == "delivery_queued"
    return job, executions.latest_execution(job["id"])


def test_settlement_lands_when_next_run_claimed_before_drain(tmp_path, monkeypatch):
    """#169640: the next occurrence being claimed does not fence out settlement —
    until it completes, the job summary still describes the queued run."""
    from cron import delivery_queue

    job, execution = _queued_job(tmp_path, monkeypatch)
    executions.create_execution(job["id"], source="scheduler")  # next occurrence claimed
    sent = []
    delivery_queue.drain(lambda j, content, for_failure: sent.append(content) or None)
    saved = jobs.get_job(job["id"])
    assert len(sent) == 1
    assert (saved["last_status"], saved["last_delivery_error"]) == ("ok", None)
    row = executions.get_execution(execution["id"])
    assert (row["status"], row["delivery_outcome"]) == ("completed", "delivered")


def test_drain_reconciles_a_summary_whose_settlement_was_lost(tmp_path, monkeypatch):
    """#169640: both ledgers terminal but the summary stuck at delivery_queued
    (settlement fenced out or lost, no last_delivery_queued snapshot) converges
    on the next drain tick instead of reporting in-progress forever."""
    from cron import delivery_queue

    job, _execution = _queued_job(tmp_path, monkeypatch)
    delivery_queue.drain(lambda j, content, for_failure: None)
    assert jobs.get_job(job["id"])["last_status"] == "ok"
    # Recreate the stuck snapshot: terminal ledgers, summary never settled.
    jobs.update_job(job["id"], {"last_status": "delivery_queued", "last_delivery_queued": None})
    delivery_queue.drain(lambda j, content, for_failure: None)
    saved = jobs.get_job(job["id"])
    assert (saved["last_status"], saved["last_delivery_error"]) == ("ok", None)


def test_reconciliation_never_overwrites_a_later_completion(tmp_path, monkeypatch):
    """The execution-id fence: once a later run is the latest recorded completion,
    reconciling the earlier run's terminal delivery leaves the summary alone."""
    from cron import delivery_queue

    job, _execution = _queued_job(tmp_path, monkeypatch)
    delivery_queue.drain(lambda j, content, for_failure: None)
    saved = jobs.get_job(job["id"])
    jobs.update_job(job["id"], {
        "last_status": "delivery_queued",
        "canonical_completions": [*saved["canonical_completions"], "later-execution"],
    })
    delivery_queue.drain(lambda j, content, for_failure: None)
    assert jobs.get_job(job["id"])["last_status"] == "delivery_queued"
