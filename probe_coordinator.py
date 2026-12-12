#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

import threading
import time
from typing import Any, Callable, Hashable, Optional, Tuple


class ProbeCoordinator:
    """Serialize active probes and keep their health effects scoped."""

    def __init__(
        self,
        min_interval_s: float = 1.0,
        max_failure_scopes: int = 4096,
        failure_decay_s: float = 600.0,
    ):
        self.min_interval_s = max(0.0, float(min_interval_s))
        self.max_failure_scopes = max(1, int(max_failure_scopes))
        # Probe failure counts decay: a scope whose last failure is older than
        # this window starts counting from 1 again. Without decay, one failure
        # at 9am plus one at 3pm would arm the 2-strike gate — stale evidence
        # must not punish a scope that has been quiet for hours.
        self.failure_decay_s = max(0.0, float(failure_decay_s))
        self._condition = threading.Condition()
        self._active_by_provider: dict[str, Hashable] = {}
        self._last_finished_by_provider: dict[str, float] = {}
        self._real_request_generation = 0
        # scope -> (failure count, last failure monotonic ts)
        self._failure_counts: dict[Tuple[Hashable, str], Tuple[int, float]] = {}
        self._failure_types_by_key: dict[Hashable, set[str]] = {}

    @staticmethod
    def _provider_of(key: Hashable) -> str:
        if isinstance(key, tuple) and len(key) >= 2:
            return str(key[1] or "__global__")
        return "__global__"

    def note_real_request(self) -> None:
        with self._condition:
            self._real_request_generation += 1
            self._condition.notify_all()

    def run_auto(self, key: Hashable, fn: Callable[[], Any], *, recent_success: bool = False) -> tuple[bool, Any]:
        prov = self._provider_of(key)
        with self._condition:
            if recent_success or prov in self._active_by_provider:
                return False, None
            last_finished = self._last_finished_by_provider.get(prov, 0.0)
            if last_finished and time.monotonic() - last_finished < self.min_interval_s:
                return False, None
            generation = self._real_request_generation
            self._active_by_provider[prov] = key
        try:
            with self._condition:
                if generation != self._real_request_generation:
                    return False, None
            return True, fn()
        finally:
            with self._condition:
                if self._active_by_provider.get(prov) == key:
                    self._active_by_provider.pop(prov, None)
                self._last_finished_by_provider[prov] = time.monotonic()
                self._condition.notify_all()

    def run_manual(self, key: Hashable, fn: Callable[[], Any]) -> Any:
        prov = self._provider_of(key)
        with self._condition:
            while prov in self._active_by_provider:
                self._condition.wait(timeout=0.25)
            self._active_by_provider[prov] = key
        try:
            return fn()
        finally:
            with self._condition:
                if self._active_by_provider.get(prov) == key:
                    self._active_by_provider.pop(prov, None)
                self._last_finished_by_provider[prov] = time.monotonic()
                self._condition.notify_all()

    def record_success(self, key: Hashable) -> None:
        with self._condition:
            for error in self._failure_types_by_key.pop(key, set()):
                self._failure_counts.pop((key, error), None)

    def should_apply_failure(self, key: Hashable, error_type: str) -> bool:
        error = str(error_type or "unknown")
        if error in ("key_invalid", "quota_or_balance"):
            return True
        failure_key = (key, error)
        now = time.monotonic()
        with self._condition:
            count, last_ts = self._failure_counts.get(failure_key, (0, 0.0))
            if last_ts and self.failure_decay_s and now - last_ts > self.failure_decay_s:
                count = 0
            count = int(count) + 1
            if failure_key in self._failure_counts:
                self._failure_counts.pop(failure_key, None)
            self._failure_counts[failure_key] = (count, now)
            self._failure_types_by_key.setdefault(key, set()).add(error)
            while len(self._failure_counts) > self.max_failure_scopes:
                expired_key = next(iter(self._failure_counts))
                self._failure_counts.pop(expired_key, None)
                expired_scope, expired_error = expired_key
                errors = self._failure_types_by_key.get(expired_scope)
                if errors is not None:
                    errors.discard(expired_error)
                    if not errors:
                        self._failure_types_by_key.pop(expired_scope, None)
        return count >= 2

    def snapshot(self) -> dict:
        with self._condition:
            active_keys = list(self._active_by_provider.values())
            last_finished = (
                max(self._last_finished_by_provider.values())
                if self._last_finished_by_provider
                else 0.0
            )
            return {
                "running": bool(active_keys),
                "active": str(active_keys[0]) if active_keys else "",
                "active_key": active_keys[0] if active_keys else None,
                "active_count": len(active_keys),
                "last_finished_at": last_finished,
                "min_interval_s": self.min_interval_s,
                "failure_scopes": len(self._failure_counts),
            }
