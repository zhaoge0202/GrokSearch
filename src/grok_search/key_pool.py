"""Thread-safe round-robin API key pool with per-key cooldown support."""
from __future__ import annotations

import threading
import time
from typing import Callable


class KeyPool:
    """Round-robin selector over ordered API keys with temporary failure cooldowns."""

    def __init__(self, name: str, *, clock: Callable[[], float] = time.monotonic):
        self.name = name
        self._clock = clock
        self._lock = threading.Lock()
        self._index = 0
        # key -> (monotonic deadline when key recovers, redacted short reason)
        self._cooldowns: dict[str, tuple[float, str]] = {}

    @property
    def index(self) -> int:
        with self._lock:
            return self._index

    @index.setter
    def index(self, value: int) -> None:
        with self._lock:
            self._index = int(value)

    def reset(self) -> None:
        """Reset cursor and clear all active cooldowns."""
        with self._lock:
            self._index = 0
            self._cooldowns.clear()

    def clear_cooldowns(self) -> None:
        """Clear cooldown state while preserving round-robin cursor."""
        with self._lock:
            self._cooldowns.clear()

    def _prune_locked(self, now: float) -> None:
        expired = [k for k, (until, _) in self._cooldowns.items() if until <= now]
        for k in expired:
            del self._cooldowns[k]

    def next_key(
        self,
        keys: list[str],
        *,
        cooldown_s: float = 1800.0,
        exclude: set[str] | frozenset[str] = frozenset(),
    ) -> str | None:
        """Select next healthy key in round-robin order; fall back to earliest cooldown expiry if all are cooling."""
        if not keys:
            return None
        with self._lock:
            now = self._clock()
            self._prune_locked(now)
            n = len(keys)
            start = self._index % n
            # Pass 1: healthy (not excluded, not in cooldown).
            for offset in range(n):
                idx = (start + offset) % n
                candidate = keys[idx]
                if candidate in exclude or candidate in self._cooldowns:
                    continue
                self._index = (idx + 1) % n
                return candidate
            # Pass 2: all non-excluded keys are cooling; pick earliest expiry.
            best_idx: int | None = None
            best_until: float | None = None
            for offset in range(n):
                idx = (start + offset) % n
                candidate = keys[idx]
                if candidate in exclude:
                    continue
                until = self._cooldowns.get(candidate, (0.0, ""))[0]
                if best_until is None or until < best_until:
                    best_until = until
                    best_idx = idx
            if best_idx is None:
                return None
            self._index = (best_idx + 1) % n
            return keys[best_idx]

    def mark_failure(self, key: str, *, cooldown_s: float = 1800.0, reason: str = "") -> None:
        """Place a failing key into cooldown for `cooldown_s` seconds (no-op when <= 0)."""
        if not key or cooldown_s <= 0:
            return
        with self._lock:
            self._cooldowns[key] = (self._clock() + float(cooldown_s), reason)

    def mark_success(self, key: str) -> None:
        """Remove any active cooldown for a key that succeeded."""
        if not key:
            return
        with self._lock:
            self._cooldowns.pop(key, None)

    def status(self, keys: list[str], mask_fn: Callable[[str], str]) -> dict:
        """Return non-secret pool health summary for diagnostics."""
        with self._lock:
            now = self._clock()
            self._prune_locked(now)
            cooled = []
            for key in keys:
                entry = self._cooldowns.get(key)
                if entry is not None:
                    until, reason = entry
                    item: dict = {"key": mask_fn(key), "retry_after_s": max(0.0, round(until - now, 1))}
                    if reason:
                        item["reason"] = reason
                    cooled.append(item)
            summary: dict = {
                "total": len(keys),
                "active": max(0, len(keys) - len(cooled)),
                "cooling_down": len(cooled),
            }
            if cooled:
                summary["cooled_keys"] = cooled
            return summary
