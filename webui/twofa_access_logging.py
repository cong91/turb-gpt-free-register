"""Scoped access-log suppression for successful 2FA progress polling."""
from __future__ import annotations

import logging
import re
import threading
from collections import OrderedDict
from urllib.parse import parse_qs, urlsplit

_REQUEST_RE = re.compile(
    r'^\S+\s+\S+\s+\S+\s+\[[^\]]+\]\s+"(?P<request>[^\"]*)"\s+(?P<status>\d{3})\b'
)
_MAX_BATCHES = 256


class TwofaStatusPollFilter(logging.Filter):
    """Keep the first successful poll line per batch and all meaningful records."""

    def __init__(self) -> None:
        super().__init__()
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._lock = threading.Lock()

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        match = _REQUEST_RE.search(message)
        if not match or match.group("status") != "200":
            return True
        parts = match.group("request").split()
        if len(parts) != 3 or parts[0] != "GET":
            return True
        try:
            request_url = urlsplit(parts[1])
        except ValueError:
            return True
        if request_url.path != "/api/accounts/change-twofa-status":
            return True
        query = parse_qs(request_url.query, keep_blank_values=True)
        batch_ids = query.get("batch_id", [])
        if len(batch_ids) != 1 or not re.fullmatch(r"[0-9a-fA-F]+", batch_ids[0]):
            return True
        batch_id = batch_ids[0].casefold()
        with self._lock:
            if batch_id in self._seen:
                self._seen.move_to_end(batch_id)
                return False
            self._seen[batch_id] = None
            if len(self._seen) > _MAX_BATCHES:
                self._seen.popitem(last=False)
        return True


def install_twofa_status_poll_filter(logger: logging.Logger) -> TwofaStatusPollFilter:
    """Attach one filter to an access logger and return it for testability."""
    for current in logger.filters:
        if isinstance(current, TwofaStatusPollFilter):
            return current
    current = TwofaStatusPollFilter()
    logger.addFilter(current)
    return current
