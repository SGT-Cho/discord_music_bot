import asyncio
import importlib
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


connections = importlib.import_module("src.utils.connection_monitor")
metrics = importlib.import_module("src.utils.performance_monitor")


@pytest.mark.parametrize("mode", ["periodic", "stats", "quick"])
async def test_connection_scan_runs_outside_event_loop(monkeypatch, mode):
    event_thread = threading.get_ident()
    observed_threads = []

    def scan(*, kind):
        assert kind == "tcp"
        observed_threads.append(threading.get_ident())
        return [SimpleNamespace(status="ESTABLISHED"), SimpleNamespace(status="TIME_WAIT")]

    monkeypatch.setattr(connections, "PSUTIL_AVAILABLE", True)
    monkeypatch.setattr(connections.psutil, "net_connections", scan)
    monitor = connections.ConnectionMonitor()
    if mode == "periodic":
        await monitor._check_connections()
        assert monitor.get_current_count() == 2
    elif mode == "stats":
        assert (await monitor.get_connection_stats())["states"] == {"ESTABLISHED": 1, "TIME_WAIT": 1}
    else:
        assert await connections.quick_connection_check() == 2
    assert len(observed_threads) == 1
    assert observed_threads[0] != event_thread


async def test_critical_callback_remains_on_event_loop(monkeypatch):
    loop = asyncio.get_running_loop()
    event_thread = threading.get_ident()

    async def critical():
        assert asyncio.get_running_loop() is loop
        assert threading.get_ident() == event_thread

    callback = AsyncMock(side_effect=critical)
    monkeypatch.setattr(connections, "PSUTIL_AVAILABLE", True)
    monkeypatch.setattr(connections.psutil, "net_connections", lambda **_: [SimpleNamespace(status="TIME_WAIT")])
    monitor = connections.ConnectionMonitor(critical_threshold=1, on_critical=callback)
    await monitor._check_connections()
    callback.assert_awaited_once()
    assert monitor.get_current_count() == 1


async def test_cancelled_scan_cannot_report_a_late_critical_result(monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def scan(**_):
        entered.set()
        try:
            assert release.wait(2)
            return [SimpleNamespace(status="TIME_WAIT")]
        finally:
            finished.set()

    monkeypatch.setattr(connections, "PSUTIL_AVAILABLE", True)
    monkeypatch.setattr(connections.psutil, "net_connections", scan)
    callback = AsyncMock()
    monitor = connections.ConnectionMonitor(critical_threshold=1, on_critical=callback)
    task = asyncio.create_task(monitor.start_monitoring(interval=300))
    try:
        assert await asyncio.to_thread(entered.wait, 1)
        monitor.stop_monitoring()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        assert await asyncio.to_thread(finished.wait, 1)
        callback.assert_not_awaited()
        assert monitor.get_current_count() == 0
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_scan_permission_errors_keep_public_results(monkeypatch):
    def denied(**_):
        raise connections.psutil.AccessDenied()

    monkeypatch.setattr(connections, "PSUTIL_AVAILABLE", True)
    monkeypatch.setattr(connections.psutil, "net_connections", denied)
    monitor = connections.ConnectionMonitor()
    await monitor._check_connections()
    assert monitor.get_current_count() == 0
    assert (await monitor.get_connection_stats())["count"] == -1
    assert await connections.quick_connection_check() == -1


async def test_monitor_stop_cancels_sleep_and_can_restart(monkeypatch):
    monkeypatch.setattr(connections, "PSUTIL_AVAILABLE", True)
    monitor = connections.ConnectionMonitor()
    checked = asyncio.Event()

    async def check():
        checked.set()

    monkeypatch.setattr(monitor, "_check_connections", check)
    for _ in range(2):
        checked.clear()
        task = asyncio.create_task(monitor.start_monitoring(interval=300))
        try:
            await asyncio.wait_for(checked.wait(), 1)
            monitor.stop_monitoring()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(task), 0.1)
            assert task.done()
            assert monitor._task is None
            assert not monitor._running
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_replacement_monitor_survives_previous_cleanup(monkeypatch):
    monkeypatch.setattr(connections, "PSUTIL_AVAILABLE", True)
    monitor = connections.ConnectionMonitor()
    entered = asyncio.Event()
    checks = 0

    async def check():
        nonlocal checks
        checks += 1
        entered.set()

    monkeypatch.setattr(monitor, "_check_connections", check)
    previous = asyncio.create_task(monitor.start_monitoring())
    await entered.wait()
    monitor.stop_monitoring()
    entered.clear()
    replacement = asyncio.create_task(monitor.start_monitoring())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        await asyncio.gather(previous, return_exceptions=True)
        assert monitor._task is replacement
        assert monitor._running
        assert checks == 2
        await monitor.start_monitoring()
        assert checks == 2
    finally:
        monitor.stop_monitoring()
        await asyncio.gather(previous, replacement, return_exceptions=True)


async def test_concurrent_measurements_keep_every_sample(monkeypatch):
    monitor = metrics.PerformanceMonitor()
    monkeypatch.setattr(metrics, "performance_monitor", monitor)
    entered = 0
    ready = asyncio.Event()

    @metrics.measure_performance("extract")
    async def operation(index):
        nonlocal entered
        entered += 1
        if entered == 20:
            ready.set()
        await ready.wait()
        return index

    assert await asyncio.gather(*(operation(i) for i in range(20))) == list(range(20))
    assert monitor.get_metrics()["extract"]["count"] == 20
    assert not monitor.start_times


async def test_cancelled_measurement_leaves_no_active_timer(monkeypatch):
    monitor = metrics.PerformanceMonitor()
    monkeypatch.setattr(metrics, "performance_monitor", monitor)
    entered = asyncio.Event()

    @metrics.measure_performance("extract")
    async def operation():
        entered.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(operation())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not monitor.start_times
    assert monitor.get_metrics()["extract"]["count"] == 1


def test_nested_sync_measurements_and_errors_are_retained(monkeypatch):
    monitor = metrics.PerformanceMonitor()
    monkeypatch.setattr(metrics, "performance_monitor", monitor)

    @metrics.measure_performance("nested")
    def operation(depth):
        if depth:
            return operation(depth - 1)
        raise ValueError("failure")

    with pytest.raises(ValueError, match="failure"):
        operation(2)
    assert monitor.get_metrics()["nested"]["count"] == 3
    assert not monitor.start_times


def test_manual_timer_uses_monotonic_elapsed_time(monkeypatch):
    values = iter((10.0, 10.25))
    monkeypatch.setattr(metrics.time, "perf_counter", lambda: next(values))
    monitor = metrics.PerformanceMonitor()
    monitor.start_timer("manual")
    assert monitor.end_timer("manual") == 0.25
    assert monitor.get_average_latency("manual") == 0.25
    assert monitor.end_timer("manual") is None


async def test_overlapping_calls_retain_their_own_duration(monkeypatch):
    monitor = metrics.PerformanceMonitor()
    monkeypatch.setattr(metrics, "performance_monitor", monitor)
    now = 10.0
    monkeypatch.setattr(metrics.time, "perf_counter", lambda: now)
    started = [asyncio.Event(), asyncio.Event()]
    release = [asyncio.Event(), asyncio.Event()]

    @metrics.measure_performance("extract")
    async def operation(index):
        started[index].set()
        await release[index].wait()

    first = asyncio.create_task(operation(0))
    await started[0].wait()
    now = 20.0
    second = asyncio.create_task(operation(1))
    await started[1].wait()
    now = 30.0
    release[1].set()
    await second
    now = 50.0
    release[0].set()
    await first
    assert monitor.get_metrics()["extract"] == {"average": 25.0, "min": 10.0, "max": 40.0, "count": 2}


def test_decorated_metrics_keep_only_recent_samples(monkeypatch):
    monitor = metrics.PerformanceMonitor()
    monkeypatch.setattr(metrics, "performance_monitor", monitor)
    values = iter(value for index in range(101) for value in (0.0, float(index)))
    monkeypatch.setattr(metrics.time, "perf_counter", lambda: next(values))

    @metrics.measure_performance("extract")
    def operation():
        pass

    for _ in range(101):
        operation()
    assert monitor.get_metrics()["extract"] == {"average": 50.5, "min": 1.0, "max": 100.0, "count": 100}
