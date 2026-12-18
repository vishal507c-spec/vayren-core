"""Bounded shared-memory tick ring for cross-process distribution (Phase-3).

One producer process (the market-data owner) writes fixed-size tick
records into a sequence-indexed ring; independent consumer processes read
with their own cursors. Design choices, all measured/verified in tests:

- **Overwrite-oldest, bounded**: the segment never grows; a consumer that
  falls behind loses the overwritten range and learns the exact gap from
  sequence arithmetic (never silent).
- **Corruption detection**: every entry carries a CRC32; a flipped byte
  is counted and skipped, never delivered as a valid tick.
- **Versioned + stale rejection**: header carries magic/version; consumers
  verify both on attach and can reject entries older than a threshold
  (restarted consumers never replay ancient ticks as fresh).
- **Ordering**: sequence numbers are assigned by the single producer;
  consumers detect duplicates/out-of-order slots and count them.

Windows and Linux both support ``multiprocessing.shared_memory``; the
segment name is the only rendezvous needed. This is stdlib-only.
"""

from __future__ import annotations

import contextlib
import struct
import threading
import zlib
from multiprocessing import shared_memory
from typing import Any

_MAGIC = b"VYRING10"
_VERSION = 1
_HEADER = struct.Struct("<8sIIIIQQQ")
_HEADER_SIZE = 64
_ENTRY = struct.Struct("<Qqdd24sII")
_ENTRY_SIZE = _ENTRY.size  # 64 bytes, fixed by construction below
assert _ENTRY_SIZE == 64, _ENTRY_SIZE
_SYMBOL_BYTES = 24


def _entry_crc(seq: int, ts_epoch: int, price: float, cum_vol: float, symbol: bytes) -> int:
    body = struct.pack("<Qqdd24sI", seq, ts_epoch, price, cum_vol, symbol, 0)
    return zlib.crc32(body) & 0xFFFFFFFF


class RingProducer:
    """Single-writer end of the ring. Thread-safe within the process."""

    def __init__(self, name: str, capacity: int = 65_536) -> None:
        self._capacity = int(capacity)
        if self._capacity < 64:
            raise ValueError("ring capacity must be >= 64 entries")
        try:
            self._shm = shared_memory.SharedMemory(name=name, create=True, size=self._size())
        except FileExistsError:
            # Stale segment from a dead producer: reattach and reset. The
            # attach validation below (in RingConsumer terms) is implicit:
            # we rewrite the header wholesale, so a foreign segment of the
            # right size is simply re-initialized as a fresh ring.
            self._shm = shared_memory.SharedMemory(name=name, create=False)
            if self._shm.size < self._size():
                self._shm.close()
                raise ValueError("existing ring segment too small for requested capacity") from None
        self.name = self._shm.name
        _buf = self._shm.buf
        assert _buf is not None
        self._buf: Any = _buf
        self._lock = threading.Lock()
        self._closed = False
        self._write_header(0)

    def _size(self) -> int:
        return _HEADER_SIZE + self._capacity * _ENTRY_SIZE

    def _write_header(self, write_seq: int) -> None:
        _HEADER.pack_into(
            self._buf,
            0,
            _MAGIC,
            _VERSION,
            self._capacity,
            _ENTRY_SIZE,
            0,
            write_seq,
            max(0, write_seq - self._capacity),
            0,
        )

    @property
    def capacity(self) -> int:
        return self._capacity

    def write(
        self, symbol: str, price: float, cum_volume: float, ts_epoch: int, flags: int = 0
    ) -> int:
        """Append one tick; returns its sequence number (1-based).

        ``flags`` bit 0: volume is cumulative-day (vs per-tick delta).
        """
        sym = symbol.encode("utf-8", "replace")[:_SYMBOL_BYTES].ljust(_SYMBOL_BYTES, b"\x00")
        with self._lock:
            if self._closed:
                raise RuntimeError("ring producer closed")
            current = _HEADER.unpack_from(self._buf, 0)[5]
            seq = int(current) + 1
            slot = (seq - 1) % self._capacity
            crc = _entry_crc(seq, int(ts_epoch), float(price), float(cum_volume), sym)
            _ENTRY.pack_into(
                self._buf,
                _HEADER_SIZE + slot * _ENTRY_SIZE,
                seq,
                int(ts_epoch),
                float(price),
                float(cum_volume),
                sym,
                crc,
                int(flags),
            )
            self._write_header(seq)
            return seq

    def close(self, *, unlink: bool = True) -> None:
        if self._closed:
            return
        self._closed = True
        with self._lock:
            self._shm.close()
            if unlink:
                with contextlib.suppress(OSError):
                    self._shm.unlink()


class RingConsumer:
    """Independent-cursor reader. One consumer per process/object."""

    def __init__(self, name: str) -> None:
        self._shm = shared_memory.SharedMemory(name=name, create=False)
        _buf = self._shm.buf
        assert _buf is not None
        self._buf: Any = _buf
        magic, version, capacity, entry_size, _pad, write_seq, _over, _ts = _HEADER.unpack_from(
            self._buf, 0
        )
        if magic != _MAGIC or version != _VERSION or entry_size != _ENTRY_SIZE:
            self._shm.close()
            raise ValueError("shared-memory segment is not a VAYREN tick ring (version/magic)")
        self._capacity = int(capacity)
        self._cursor = 1  # next seq to read (1-based); 0 then = from oldest
        self._received = 0
        self._gap_dropped = 0
        self._corrupted = 0
        self._duplicates = 0
        self._stale_rejected = 0
        self._last_seq = 0
        self._closed = False
        _ = write_seq

    @property
    def stats(self) -> dict[str, Any]:
        return {
            "received": self._received,
            "gap_dropped": self._gap_dropped,
            "corrupted": self._corrupted,
            "duplicates": self._duplicates,
            "stale_rejected": self._stale_rejected,
            "cursor": self._cursor,
            "last_seq": self._last_seq,
            "capacity": self._capacity,
        }

    def _latest_seq(self) -> int:
        return int(_HEADER.unpack_from(self._buf, 0)[5])

    def read_available(
        self,
        max_n: int = 10_000,
        *,
        reject_older_than_epoch: int | None = None,
    ) -> list[dict[str, Any]]:
        """Deliver every readable entry in order; report gaps via stats.

        ``reject_older_than_epoch``: entries with a strictly older
        exchange timestamp are counted stale and skipped (restart policy).
        """
        latest = self._latest_seq()
        if latest == 0:
            return []
        oldest_available = max(1, latest - self._capacity + 1)
        if self._cursor < oldest_available:
            self._gap_dropped += oldest_available - self._cursor
            self._cursor = oldest_available
        out: list[dict[str, Any]] = []
        while self._cursor <= latest and len(out) < max_n:
            seq = self._cursor
            slot = (seq - 1) % self._capacity
            raw = bytes(self._buf[_HEADER_SIZE + slot * _ENTRY_SIZE :][:_ENTRY_SIZE])
            e_seq, ts_epoch, price, cum_vol, sym_raw, crc, _flags = _ENTRY.unpack(raw)
            body_crc = zlib.crc32(raw[: _ENTRY_SIZE - 8] + b"\x00\x00\x00\x00") & 0xFFFFFFFF
            self._cursor += 1
            if body_crc != crc or e_seq != seq:
                self._corrupted += 1
                continue
            if e_seq <= self._last_seq:
                self._duplicates += 1
                continue
            if reject_older_than_epoch is not None and ts_epoch < reject_older_than_epoch:
                self._stale_rejected += 1
                continue
            self._last_seq = int(e_seq)
            self._received += 1
            out.append(
                {
                    "symbol": sym_raw.split(b"\x00", 1)[0].decode("utf-8", "replace"),
                    "price": float(price),
                    "cum_volume": float(cum_vol),
                    "ts_epoch": int(ts_epoch),
                    "seq": int(e_seq),
                    "flags": int(_flags),
                }
            )
        return out

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._shm.close()
