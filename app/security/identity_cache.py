"""Short-TTL bounded SHA-256 identity cache to shield Java auth endpoints from poll storms.

Security invariants:
- Never stores plaintext JWT tokens; keys strictly by `(role, sha256(token))`.
- Only caches verified positive integer operator/user IDs; never caches 401/403/502 errors.
- Bounded `max_entries` with FIFO/TTL eviction prevents memory exhaustion under token flooding.
"""
from collections import OrderedDict
import hashlib
import time


class IdentityCache:
    """Bounded short-TTL cache mapping `(role, sha256(token))` -> verified integer actor ID."""

    def __init__(
        self,
        *,
        ttl_seconds: float = 20.0,
        max_entries: int = 1000,
        clock=time.monotonic,
    ) -> None:
        if type(max_entries) is not int or max_entries <= 0:
            raise ValueError('max_entries must be a positive integer')
        if isinstance(ttl_seconds, bool) or ttl_seconds < 0:
            raise ValueError('ttl_seconds must be a non-negative number')
        self.ttl_seconds = float(ttl_seconds)
        self.max_entries = max_entries
        self._clock = clock
        self._entries: OrderedDict[tuple[str, str], tuple[int, float]] = OrderedDict()

    @staticmethod
    def _hash_token(token: str) -> str:
        return hashlib.sha256(token.encode('utf-8')).hexdigest()

    def __len__(self) -> int:
        return len(self._entries)

    def get(self, role: str, token: str, *, ttl_override: float | None = None) -> int | None:
        effective_ttl = self.ttl_seconds if ttl_override is None else float(ttl_override)
        if effective_ttl <= 0:
            return None
        key = (role, self._hash_token(token))
        record = self._entries.get(key)
        if record is None:
            return None
        actor_id, expires_at = record
        if self._clock() >= expires_at:
            self._entries.pop(key, None)
            return None
        self._entries.move_to_end(key)
        return actor_id

    def put(self, role: str, token: str, actor_id: int, *, ttl_override: float | None = None) -> None:
        effective_ttl = self.ttl_seconds if ttl_override is None else float(ttl_override)
        if effective_ttl <= 0 or isinstance(actor_id, bool) or type(actor_id) is not int or actor_id <= 0:
            return
        now = self._clock()
        key = (role, self._hash_token(token))
        self._entries[key] = (actor_id, now + effective_ttl)
        self._entries.move_to_end(key)
        while len(self._entries) > self.max_entries:
            self._entries.popitem(last=False)

    def invalidate(self, role: str, token: str) -> bool:
        key = (role, self._hash_token(token))
        return self._entries.pop(key, None) is not None

    def clear(self) -> None:
        self._entries.clear()


identity_cache = IdentityCache(ttl_seconds=20.0, max_entries=1000)
