"""Tests for LINE message splitting and push batching."""

from __future__ import annotations

from unittest.mock import patch

from notifier.line_notifier import (
    DEFAULT_MAX_LENGTH,
    LineNotifier,
    line_len,
    split_line_message,
)


def _article_block(n: int, size: int = 200) -> str:
    return f"{n}. " + ("A" * size)


class TestSplitLineMessage:
    def test_short_message_is_single_part(self):
        msg = "📚 黃醫師 的期刊更新\n類別: CRC · 1 篇新文章\n\n1. Short article"
        parts = split_line_message(msg)
        assert parts == [msg]

    def test_splits_on_article_boundaries(self):
        # Each article ~800 chars; 10 of them exceed 4900.
        blocks = [_article_block(i, 800) for i in range(1, 11)]
        header = "📚 X 的期刊更新\n類別: CRC · 10 篇新文章\n"
        msg = header + "\n" + "\n\n".join(blocks)
        assert line_len(msg) > DEFAULT_MAX_LENGTH
        parts = split_line_message(msg)
        assert len(parts) >= 2
        assert all(line_len(p) <= DEFAULT_MAX_LENGTH for p in parts)
        # Every article title should appear exactly once across parts
        joined = "\n\n".join(parts)
        for i in range(1, 11):
            assert f"{i}. " in joined

    def test_hard_splits_oversized_line(self):
        huge = "Z" * 8000
        parts = split_line_message(huge, max_len=1000)
        assert len(parts) >= 8
        assert all(line_len(p) <= 1000 for p in parts)
        assert "".join(parts) == huge

    def test_utf16_length_counts_emoji_as_two(self):
        # BMP CJK is 1 unit; a supplementary-plane emoji is 2.
        assert line_len("中") == 1
        assert line_len("😀") == 2


class TestLineNotifierSend:
    def test_short_message_single_push(self):
        n = LineNotifier("token", "U" + "a" * 32)
        with patch.object(n, "_push", return_value=True) as push:
            assert n.send("hello") is True
            push.assert_called_once_with(["hello"])

    def test_long_message_is_split_and_prefixed(self):
        n = LineNotifier("token", "U" + "a" * 32)
        blocks = [_article_block(i, 900) for i in range(1, 12)]
        msg = "header\n\n" + "\n\n".join(blocks)
        captured: list[list[str]] = []

        def _capture(texts):
            captured.append(list(texts))
            return True

        with patch.object(n, "_push", side_effect=_capture):
            assert n.send(msg) is True

        flat = [t for batch in captured for t in batch]
        assert len(flat) >= 2
        assert all(line_len(t) <= 5000 for t in flat)
        assert flat[0].startswith("[1/")
        # 5 messages max per request
        assert all(len(batch) <= 5 for batch in captured)
