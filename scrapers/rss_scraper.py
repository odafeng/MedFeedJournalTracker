"""RSS scraper for fetching journal articles from RSS feeds."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from typing import Dict, List, Optional

import ssl
import urllib.error
import urllib.request

import feedparser

from .base_scraper import BaseScraper

_SSL_CONTEXT = ssl.create_default_context()

logger = logging.getLogger("journal_tracker")

# Hard cap on entries processed per feed. Some feeds (e.g. Gastroenterology's
# DDW conference abstract dump) emit 6000+ items in a single response. We
# only ever care about the newest articles, and processing more than this
# explodes downstream dedup costs without benefit.
MAX_ENTRIES_PER_FEED = 200

# XML 1.0 forbids most C0 control characters (except tab, LF, CR).
_ILLEGAL_XML_CHARS = re.compile(r"[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]")

# A polite academic feed-reader UA. Browser-like UAs trigger Fastly "Client
# Challenge" HTML on Springer Nature / BMC; a non-browser aggregator UA
# receives the actual RSS.
FEED_READER_HEADERS = {
    "User-Agent": (
        "MedFeedJournalTracker/1.0 "
        "(+https://github.com/odafeng/MedFeedJournalTracker; academic RSS aggregator)"
    ),
    "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*",
    "Accept-Language": "en",
}

# Some hosts (Annual Reviews, occasionally others) serve RSS to a full
# browser UA but 403 a feed-reader UA via Cloudflare. Tried second.
BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "application/rss+xml, application/xml, text/xml, "
        "application/atom+xml, */*;q=0.8"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

_HEADER_ATTEMPTS: tuple[tuple[str, dict[str, str]], ...] = (
    ("feed-reader", FEED_READER_HEADERS),
    ("browser", BROWSER_HEADERS),
)


class FeedUnavailable(Exception):
    """The URL did not return a parseable RSS/Atom feed (HTML, HTTP error, etc.)."""


class RSSScraper(BaseScraper):
    """通用 RSS 爬蟲，適用於大部分提供 RSS feed 的期刊。"""

    def __init__(self) -> None:
        # Kept for backward compatibility with tests / callers that read it.
        self.user_agent = FEED_READER_HEADERS["User-Agent"]

    def fetch_articles(
        self,
        url: str,
        rss_url: Optional[str] = None,
        days_back: int = 7,
    ) -> List[Dict]:
        """
        下載並解析 RSS/Atom feed，抓取近期文章。

        Raises:
            FeedUnavailable: 回應不是 feed（HTML 挑戰頁、404/403 等）。
                呼叫端可改走 PubMed 後援。合法但沒有 entry 的 feed 回傳 []。
        """
        if not rss_url:
            logger.warning(f"沒有提供 RSS URL: {url}")
            return []

        try:
            logger.info(f"開始解析 RSS feed: {rss_url}")
            raw = self._download(rss_url)
            feed = self._parse_feed(raw, rss_url)

            if not feed.entries:
                logger.warning(f"RSS feed 沒有文章: {rss_url}")
                return []

            total = len(feed.entries)
            if total > MAX_ENTRIES_PER_FEED:
                logger.warning(
                    f"Feed has {total} entries, capping at {MAX_ENTRIES_PER_FEED}: {rss_url}"
                )

            cutoff_date = datetime.now() - timedelta(days=days_back)
            now = datetime.now()

            articles: List[Dict] = []
            # Only walk the first MAX_ENTRIES_PER_FEED entries. Most feeds are
            # sorted newest-first, so this preserves recent items.
            for entry in feed.entries[:MAX_ENTRIES_PER_FEED]:
                try:
                    article = self._parse_entry(entry, cutoff_date, now)
                    if article:
                        articles.append(article)
                except Exception as e:
                    logger.error(f"解析文章失敗: {e}")
                    continue

            logger.info(
                f"成功解析 {len(articles)} 篇文章（過去 {days_back} 天，"
                f"檢查了 {min(total, MAX_ENTRIES_PER_FEED)}/{total} 個 entries）"
            )
            return articles

        except FeedUnavailable:
            raise
        except Exception as e:
            logger.error(f"RSS feed 解析失敗 ({rss_url}): {e}")
            raise FeedUnavailable(f"{rss_url}: {e}") from e

    def _download(self, rss_url: str) -> bytes:
        """GET the feed, trying feed-reader headers then a browser UA."""
        last_error = "no response"
        final_urls: list[str] = []
        for label, headers in _HEADER_ATTEMPTS:
            try:
                status, content_type, body, final_url = self._http_get(rss_url, headers)
            except urllib.error.URLError as e:
                last_error = f"{label} request failed: {e}"
                logger.warning(f"RSS GET failed ({label}) {rss_url}: {e}")
                continue

            if final_url:
                final_urls.append(final_url)

            if 200 <= status < 300 and _looks_like_feed(body):
                if label != "feed-reader":
                    logger.info(f"RSS fetched with {label} headers: {rss_url}")
                return body

            kind = "HTML" if _looks_like_html(content_type, body) else (content_type or "unknown")
            last_error = f"{label} HTTP {status} ({kind})"
            logger.warning(f"RSS not a feed via {label}: HTTP {status} {kind} {rss_url}")

        alt = _springer_search_rss_url(rss_url, final_urls)
        if alt and alt not in (rss_url, *final_urls):
            logger.info(f"Retrying via Springer search RSS: {alt}")
            status, content_type, body, _final = self._http_get(alt, FEED_READER_HEADERS)
            if 200 <= status < 300 and _looks_like_feed(body):
                return body
            last_error = f"{last_error}; springer-alt HTTP {status}"

        raise FeedUnavailable(f"{rss_url}: {last_error}")

    def _http_get(self, url: str, headers: dict[str, str]) -> tuple[int, str, bytes, str]:
        # Use stdlib urllib rather than requests: Fastly's client-challenge
        # fingerprints the TLS/HTTP stack, and Python-requests is blocked
        # even when the User-Agent is a feed reader. urllib gets the RSS.
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=20, context=_SSL_CONTEXT) as resp:
                content_type = resp.headers.get("Content-Type") or ""
                final_url = resp.geturl() or url
                return resp.status, content_type, resp.read() or b"", final_url
        except urllib.error.HTTPError as e:
            body = e.read() if hasattr(e, "read") else b""
            content_type = ""
            if e.headers:
                content_type = e.headers.get("Content-Type") or ""
            final_url = getattr(e, "url", None) or url
            return int(e.code or 0), content_type, body or b"", final_url

    def _parse_feed(self, raw: bytes, rss_url: str):
        cleaned = _sanitize_xml_bytes(raw)
        feed = feedparser.parse(cleaned)
        if feed.bozo:
            logger.warning(f"RSS feed 格式警告: {rss_url}")
            if not feed.entries:
                exc = getattr(feed, "bozo_exception", "unknown parse error")
                logger.error(f"RSS feed 解析失敗: {exc}")
                raise FeedUnavailable(f"{rss_url}: unparseable ({exc})")
        return feed

    def _parse_entry(
        self, entry, cutoff_date: datetime, now: datetime
    ) -> Optional[Dict]:
        """
        解析單一 RSS entry。

        Args:
            entry: feedparser entry 物件
            cutoff_date: 截止日期（早於此日期的文章會被過濾掉）
            now: 當前時間（用於拒絕未來日期）

        Returns:
            Optional[Dict]: 文章資料，如果不符合條件則返回 None
        """
        # 提取發表日期
        published_date = self._extract_date(entry)
        if not published_date:
            logger.debug(f"無法提取日期，跳過文章: {entry.get('title', 'Unknown')}")
            return None

        # 檢查日期是否在範圍內
        if published_date < cutoff_date:
            return None

        # 拒絕未來日期（feed 偶爾有 typo 或時區問題）
        # 給 1 天的緩衝，因為時區差異可能讓「明天」的文章合法出現
        if published_date > now + timedelta(days=1):
            logger.debug(
                f"日期在未來，跳過文章: {entry.get('title', 'Unknown')} "
                f"({published_date})"
            )
            return None

        # 提取 DOI
        doi = self._extract_doi(entry)
        if not doi:
            logger.debug(f"無法提取 DOI，跳過文章: {entry.get('title', 'Unknown')}")
            return None

        # 提取標題
        title = entry.get("title", "").strip()
        if not title:
            logger.debug(f"沒有標題，跳過文章: DOI {doi}")
            return None

        # 提取網址
        article_url = entry.get("link", "")
        if not article_url:
            article_url = f"https://doi.org/{doi}"

        # 提取作者
        authors = self._extract_authors(entry)

        # 提取摘要
        abstract = self._extract_abstract(entry)

        article = {
            "title": title,
            "doi": doi,
            "url": article_url,
            "published_date": published_date.strftime("%Y-%m-%d"),
            "authors": authors,
            "abstract": abstract,
        }

        logger.debug(f"成功解析文章: {title[:50]}...")
        return article

    def _extract_date(self, entry) -> Optional[datetime]:
        """從 entry 中提取發表日期。

        優先順序：published > prism_publicationdate > updated > created
        published 比 updated 可靠，因為 updated 可能在每次 feed 重建時被刷新。
        """
        # 嘗試 *_parsed 結構化欄位（feedparser 已標準化為 time.struct_time）
        for field in ("published_parsed", "updated_parsed", "created_parsed"):
            if hasattr(entry, field):
                time_struct = getattr(entry, field)
                if time_struct:
                    try:
                        return datetime(*time_struct[:6])
                    except Exception:
                        pass

        # 嘗試字串格式（包含 prism:publicationDate，常見於 Atypon 平台）
        date_str_fields = (
            "published",
            "prism_publicationdate",
            "updated",
            "created",
            "dc_date",
        )
        for field in date_str_fields:
            date_str = entry.get(field, "")
            if date_str:
                parsed = self.parse_date(date_str)
                if parsed:
                    try:
                        return datetime.strptime(parsed, "%Y-%m-%d")
                    except Exception:
                        pass

        return None

    def _extract_doi(self, entry) -> Optional[str]:
        """從 entry 中提取 DOI。"""
        # 方法 1: 從 prism:doi 欄位
        doi = entry.get("prism_doi", "") or entry.get("dc_identifier", "")
        if doi:
            return self.clean_doi(doi)

        # 方法 2: 從 link 中提取
        link = entry.get("link", "")
        if "doi.org" in link:
            doi_match = re.search(r"10\.\d{4,}/[^\s&]+", link)
            if doi_match:
                return self.clean_doi(doi_match.group(0))

        # 方法 3: 從 id 欄位
        entry_id = entry.get("id", "")
        if entry_id:
            doi_match = re.search(r"10\.\d{4,}/[^\s&]+", entry_id)
            if doi_match:
                return self.clean_doi(doi_match.group(0))

        # 方法 4: 從 summary/description 中提取
        summary = entry.get("summary", "") + entry.get("description", "")
        if summary:
            doi_match = re.search(r"(?:doi:|DOI:)?\s*(10\.\d{4,}/[^\s<&]+)", summary)
            if doi_match:
                return self.clean_doi(doi_match.group(1))

        return None

    def _extract_authors(self, entry) -> Optional[str]:
        """從 entry 中提取作者列表。"""
        authors_list = []

        # 方法 1: 從 authors 欄位
        if hasattr(entry, "authors") and entry.authors:
            for author in entry.authors:
                name = author.get("name", "")
                if name:
                    authors_list.append(name)

        # 方法 2: 從 author 欄位
        elif hasattr(entry, "author") and entry.author:
            authors_list.append(entry.author)

        # 方法 3: 從 dc:creator
        elif "dc_creator" in entry:
            authors_list.append(entry.dc_creator)

        if authors_list:
            # 限制作者數量，避免太長
            if len(authors_list) > 10:
                authors_str = ", ".join(authors_list[:10]) + " et al."
            else:
                authors_str = ", ".join(authors_list)
            return self.truncate_text(authors_str, 500)

        return None

    def _extract_abstract(self, entry) -> Optional[str]:
        """從 entry 中提取摘要。"""
        # 嘗試不同的摘要欄位
        abstract = (
            entry.get("summary", "")
            or entry.get("description", "")
            or entry.get("content", "")
        )

        if isinstance(abstract, list) and abstract:
            abstract = abstract[0].get("value", "")

        if abstract:
            # 移除 HTML 標籤
            abstract = re.sub(r"<[^>]+>", "", abstract)
            # 移除多餘空白
            abstract = re.sub(r"\s+", " ", abstract).strip()
            # 截斷長度
            return self.truncate_text(abstract, 1000)

        return None



def _springer_search_rss_url(original: str, final_urls: list[str]) -> str | None:
    """If a BMC/Springer HTML redirect reveals a journal id, build the search RSS URL."""
    for candidate in (*final_urls, original):
        match = re.search(r"link\.springer\.com/journal/(\d+)", candidate)
        if match:
            journal_id = match.group(1)
            return (
                "https://link.springer.com/search.rss"
                f"?facet-content-type=Article&facet-journal-id={journal_id}"
            )
    return None

def _looks_like_feed(body: bytes) -> bool:
    """True if the body starts like RSS, RDF, or Atom (ignore a UTF-8 BOM)."""
    start = body.lstrip()
    if start.startswith(b"\xef\xbb\xbf"):
        start = start[3:].lstrip()
    head = start[:800].lower()
    return (
        b"<rss" in head
        or b"<rdf:rdf" in head
        or b"<feed" in head
        or b"<?xml" in head
    )


def _looks_like_html(content_type: str, body: bytes) -> bool:
    ct = (content_type or "").lower()
    if "html" in ct and not any(t in ct for t in ("xml", "rss", "atom")):
        return True
    head = body.lstrip()[:500].lower()
    if head.startswith(b"\xef\xbb\xbf"):
        head = head[3:].lstrip()
    return head.startswith(b"<!doctype html") or head.startswith(b"<html")


def _sanitize_xml_bytes(raw: bytes) -> bytes:
    """Strip a UTF-8 BOM and illegal XML 1.0 control characters."""
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("utf-8", errors="replace")
    return _ILLEGAL_XML_CHARS.sub("", text).encode("utf-8")
