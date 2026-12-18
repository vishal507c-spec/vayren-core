"""Phase-3 shared-memory tick ring: ordering, gaps, corruption, restart.

Faults are injected for real (byte flips in the segment, overflow past
capacity, stale timestamps, a separate consumer OS process) — nothing
here is mocked at the IPC layer.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

from broker.market_data_fanout import MarketDataFanout
from broker.market_data_ring import RingConsumer, RingProducer

REPO = Path(__file__).resolve().parents[3]


def _name() -> str:
    return f"vayren_ring_test_{uuid.uuid4().hex[:12]}"


@pytest.fixture()
def ring_name() -> Any:
    name = _name()
    yield name
    # Best effort: producers/consumers in each test close their handles;
    # unlink leftovers so Windows segments do not leak between tests.
    try:
        from multiprocessing import shared_memory

        shared_memory.SharedMemory(name=name, create=False).unlink()
    except Exception:  # noqa: BLE001 - cleanup only
        pass


def test_write_read_in_order(ring_name: str) -> None:
    producer = RingProducer(ring_name, capacity=1024)
    consumer = RingConsumer(ring_name)
    try:
        for i in range(5):
            producer.write("KEC", 100.0 + i, float(i * 10), 1_700_000_000 + i)
        ticks = consumer.read_available()
        assert [t["seq"] for t in ticks] == [1, 2, 3, 4, 5]
        assert ticks[2]["price"] == 102.0
        assert ticks[2]["cum_volume"] == 20.0
        assert ticks[2]["symbol"] == "KEC"
        assert consumer.stats["received"] == 5
        assert consumer.read_available() == []
    finally:
        consumer.close()
        producer.close()


def test_overflow_gap_is_counted_never_silent(ring_name: str) -> None:
    producer = RingProducer(ring_name, capacity=64)
    consumer = RingConsumer(ring_name)
    try:
        for i in range(200):
            producer.write("KEC", 100.0, float(i), 1_700_000_000 + i)
        ticks = consumer.read_available()
        stats = consumer.stats
        assert stats["gap_dropped"] == 200 - 64
        assert len(ticks) == 64
        assert ticks[0]["seq"] == 137
        assert ticks[-1]["seq"] == 200
    finally:
        consumer.close()
        producer.close()


def test_corrupted_entry_skipped_not_delivered(ring_name: str) -> None:
    producer = RingProducer(ring_name, capacity=1024)
    consumer = RingConsumer(ring_name)
    try:
        for i in range(4):
            producer.write("KEC", 100.0 + i, float(i), 1_700_000_000 + i)
        # Flip a price byte of seq 2 (slot 1) directly in the segment.
        offset = 64 + 1 * 64 + 16  # header + slot*entry + price field
        seg_buf = producer._shm.buf  # noqa: SLF001 - fault injection below
        assert seg_buf is not None
        seg_buf[offset] ^= 0xFF
        ticks = consumer.read_available()
        assert [t["seq"] for t in ticks] == [1, 3, 4]
        assert consumer.stats["corrupted"] == 1
    finally:
        consumer.close()
        producer.close()


def test_stale_entries_rejected_on_restart(ring_name: str) -> None:
    producer = RingProducer(ring_name, capacity=1024)
    try:
        for i in range(3):
            producer.write("KEC", 100.0, float(i), 1_700_000_000 + i)
        producer.write("KEC", 101.0, 9.0, 1_700_000_100)
        consumer = RingConsumer(ring_name)
        try:
            ticks = consumer.read_available(reject_older_than_epoch=1_700_000_050)
            assert [t["seq"] for t in ticks] == [4]
            assert consumer.stats["stale_rejected"] == 3
        finally:
            consumer.close()
    finally:
        producer.close()


def test_foreign_segment_rejected(ring_name: str) -> None:
    from multiprocessing import shared_memory

    shm = shared_memory.SharedMemory(name=ring_name, create=True, size=4096)
    try:
        with pytest.raises(ValueError, match="not a VAYREN tick ring"):
            RingConsumer(ring_name)
    finally:
        shm.close()
        shm.unlink()


def test_second_producer_reinitializes_stale_segment(ring_name: str) -> None:
    first = RingProducer(ring_name, capacity=128)
    first.write("KEC", 100.0, 1.0, 1_700_000_000)
    first.close(unlink=False)  # simulate crash: segment left behind
    second = RingProducer(ring_name, capacity=128)
    consumer = RingConsumer(ring_name)
    try:
        second.write("KEC", 101.0, 2.0, 1_700_000_001)
        ticks = consumer.read_available()
        assert [t["seq"] for t in ticks] == [1]
    finally:
        consumer.close()
        second.close()


def test_cross_process_consumer_reads_ring(ring_name: str) -> None:
    producer = RingProducer(ring_name, capacity=1024)
    try:
        for i in range(20):
            producer.write("KEC", 100.0 + i, float(i * 3), 1_700_000_000 + i)
        env = dict(os.environ)
        env["PYTHONPATH"] = str(REPO / "src") + os.pathsep + env.get("PYTHONPATH", "")
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        code = (
            "import json,sys;"
            "from broker.market_data_ring import RingConsumer;"
            f"c=RingConsumer({ring_name!r});"
            "ticks=c.read_available();"
            "print(json.dumps({'n':len(ticks),'last':ticks[-1]['price'] if ticks else None,"
            "'stats':c.stats}))"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=120,
            env=env,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr[-500:]
        import json

        result = json.loads(proc.stdout.strip().splitlines()[-1])
        assert result["n"] == 20
        assert result["last"] == 119.0
        assert result["stats"]["received"] == 20
    finally:
        producer.close()


def test_fanout_mirrors_quotes_into_ring(ring_name: str) -> None:
    class _Face:
        name = "fake"

        def __init__(self) -> None:
            self._q: list[dict[str, Any]] = []

        def poll(self) -> tuple[dict[str, Any], ...]:
            out = tuple(self._q)
            self._q.clear()
            return out

        def health(self) -> tuple[bool, str]:
            return True, "ok"

    face = _Face()
    fanout = MarketDataFanout(face)  # type: ignore[arg-type]
    producer = RingProducer(ring_name, capacity=1024)
    consumer = RingConsumer(ring_name)
    try:
        fanout.set_ring_producer(producer)
        sub = fanout.subscription("KEC", ("NSE:KEC-EQ",))
        for i in range(3):
            face._q.append(  # noqa: SLF001 - test face injection
                {
                    "symbol": "NSE:KEC-EQ",
                    "price": 100.0 + i,
                    "volume": float(i * 10),
                    "exchange_timestamp": 1_700_000_000 + i,
                }
            )
            sub.poll()
        ticks = consumer.read_available()
        assert len(ticks) == 3
        assert ticks[0]["symbol"] == "NSE:KEC-EQ"
        assert ticks[2]["price"] == 102.0
        assert ticks[2]["cum_volume"] == 20.0
    finally:
        consumer.close()
        producer.close()
        fanout.close()
