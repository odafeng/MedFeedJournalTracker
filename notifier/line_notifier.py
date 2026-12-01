"""LINE Messaging API notifier.

Parallel channel to Telegram. LINE is used for *raw alerts* to multiple
subscribers filtered by category (CRC / SDS); Telegram carries the
LLM-processed curated digest for a single operator.

Design note
-----------
LINE's push API requires a recipient ID on every call, unlike Telegram
where the chat_id is fixed at bot level. To keep the BaseNotifier
interface (``send(message) -> bool``) uniform, we bind ``user_id`` in
the constructor and create one instance per subscriber. It's cheap —
no network at construction — and keeps the call-site symmetric with
TelegramNotifier.
"""

from __future__ import annotations

import logging
import time
from typing import Any

import requests
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from notifier.base_notifier import BaseNotifier

logger = logging.getLogger("journal_tracker")

# LINE's documented limit is 5000 characters per text message. Stay under
# that with a margin: some payloads were rejected at exactly 5000 after
# naive Python ``len()`` truncation (UTF-16 code-unit counting, etc.).
DEFAULT_MAX_LENGTH = 4900
# LINE accepts at most 5 message objects in a single push request.
MAX_MESSAGES_PER_REQUEST = 5
# Reserved for a "[12/12]\n\n" prefix when a digest is split.
_PREFIX_BUDGET = 16


def line_len(text: str) -> int:
    """LINE-safe length: UTF-16 code units (JavaScript string length)."""
    return len(text.encode("utf-16-le")) // 2


def split_line_message(message: str, max_len: int = DEFAULT_MAX_LENGTH) -> list[str]:
    """Split a digest under ``max_len``, preferring article (``\\n\\n``) boundaries."""
    if line_len(message) <= max_len:
        return [message] if message else []

    parts: list[str] = []
    current = ""
    for para in message.split("\n\n"):
        if line_len(para) > max_len:
            if current:
                parts.append(current.strip())
                current = ""
            for line in para.split("\n"):
                if line_len(line) > max_len:
                    if current:
                        parts.append(current.strip())
                        current = ""
                    parts.extend(_hard_split(line, max_len))
                    continue
                candidate = f"{current}\n{line}" if current else line
                if line_len(candidate) <= max_len:
                    current = candidate
                else:
                    parts.append(current.strip())
                    current = line
        else:
            candidate = f"{current}\n\n{para}" if current else para
            if line_len(candidate) <= max_len:
                current = candidate
            else:
                parts.append(current.strip())
                current = para
    if current.strip():
        parts.append(current.strip())
    return parts


def _hard_split(text: str, max_len: int) -> list[str]:
    """Last-resort split of a single oversized line by UTF-16 code units."""
    parts: list[str] = []
    buf: list[str] = []
    size = 0
    for ch in text:
        unit = line_len(ch)
        if size + unit > max_len and buf:
            parts.append("".join(buf))
            buf = [ch]
            size = unit
        else:
            buf.append(ch)
            size += unit
    if buf:
        parts.append("".join(buf))
    return parts


class LineNotifier(BaseNotifier):
    """Send a push message to one LINE user, splitting when needed."""

    MAX_LENGTH = DEFAULT_MAX_LENGTH
    MAX_MESSAGES_PER_REQUEST = MAX_MESSAGES_PER_REQUEST
    API_URL = "https://api.line.me/v2/bot/message/push"

    def __init__(self, channel_access_token: str, user_id: str) -> None:
        self._token = channel_access_token
        self._user_id = user_id
        self._headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {channel_access_token}",
        }

    def send(self, message: str) -> bool:
        """Send ``message``, splitting into chunks under the LINE text limit."""
        if not message:
            return True

        if line_len(message) <= self.MAX_LENGTH:
            return self._push([message])

        parts = split_line_message(message, max_len=self.MAX_LENGTH - _PREFIX_BUDGET)
        if not parts:
            return True
        total = len(parts)
        labeled = [f"[{idx}/{total}]\n\n{part}" for idx, part in enumerate(parts, 1)]
        # Guard against a prefix pushing a part over the hard 5000 limit.
        labeled = [
            p if line_len(p) <= 5000 else p[: _safe_slice(p, 4997)] + "..."
            for p in labeled
        ]
        logger.info(f"LINE message split into {total} parts")

        all_ok = True
        batch_size = self.MAX_MESSAGES_PER_REQUEST
        for start in range(0, len(labeled), batch_size):
            batch = labeled[start : start + batch_size]
            ok = self._push(batch)
            all_ok = all_ok and ok
            if start + batch_size < len(labeled):
                time.sleep(0.3)
        return all_ok

    @retry(
        reraise=True,
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=8),
        retry=retry_if_exception_type((requests.RequestException,)),
    )
    def _push(self, texts: list[str]) -> bool:
        payload: dict[str, Any] = {
            "to": self._user_id,
            "messages": [{"type": "text", "text": text} for text in texts],
        }
        try:
            response = requests.post(
                self.API_URL, json=payload, headers=self._headers, timeout=15
            )
            if response.status_code == 200:
                return True
            logger.error(
                f"LINE send failed ({response.status_code}) "
                f"for user {self._user_id[:8]}...: {response.text[:300]}"
            )
            return False
        except requests.RequestException as e:
            logger.error(f"LINE request exception: {e}")
            raise


def _safe_slice(text: str, max_units: int) -> int:
    """Return a Python index such that text[:index] is <= max_units UTF-16 units."""
    size = 0
    for i, ch in enumerate(text):
        unit = line_len(ch)
        if size + unit > max_units:
            return i
        size += unit
    return len(text)
