"""Non-blocking synced LRC lyrics provider modeled on YesPlayMusic's parser."""

from __future__ import annotations

import bisect
import logging
import re
import threading
from collections import OrderedDict

import requests

log = logging.getLogger("ryujin_dash.lyrics")

_LRC_LINE_RE = re.compile(r"^(?P<stamps>(?:\[\d+:\d+(?:[.:]\d+)?\])+)(?!\[)(?P<text>.+)$")
_LRC_STAMP_RE = re.compile(r"\[(?P<min>\d+):(?P<sec>\d+)(?:[.:](?P<frac>\d+))?\]")
_HEADERS = {"User-Agent": "RyujinDashboard/1.0"}


def parse_lrc(lrc: str) -> list[tuple[float, str]]:
    """Parse LRC text into sorted, deduplicated (time_seconds, line_text) tuples."""
    if not isinstance(lrc, str) or not lrc.strip():
        return []
    items: list[tuple[float, str]] = []
    seen: set[tuple[int, str]] = set()
    for raw_line in lrc.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = _LRC_LINE_RE.match(line)
        if not m:
            continue
        text = " ".join(m.group("text").split())
        if not text:
            continue
        for sm in _LRC_STAMP_RE.finditer(m.group("stamps")):
            mins = int(sm.group("min"))
            secs = int(sm.group("sec"))
            frac_raw = sm.group("frac") or ""
            if frac_raw:
                # Support centiseconds (.xx), milliseconds (.xxx), or deciseconds (.x).
                frac = int(frac_raw) / float(10 ** len(frac_raw))
            else:
                frac = 0.0
            ts = mins * 60.0 + secs + frac
            dedup_key = (int(round(ts * 100.0)), text)
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            items.append((ts, text))
    items.sort(key=lambda pair: pair[0])
    return items


def find_active_lyric_index(lines: list[tuple[float, str]], position_s: float) -> int:
    """Return active lyric index for position_s, or -1 before the first line."""
    if not lines:
        return -1
    times = [pair[0] for pair in lines]
    return bisect.bisect_right(times, float(position_s)) - 1


def _norm_key(artist: str, title: str) -> tuple[str, str]:
    return (" ".join((artist or "").strip().lower().split()), " ".join((title or "").strip().lower().split()))


class LyricsProvider:
    """Async LRCLIB synced-lyrics fetcher with thread-safe LRU caching."""

    def __init__(self, max_cache: int = 128, timeout_s: float = 3.5) -> None:
        self.max_cache = max(8, int(max_cache))
        self.timeout_s = max(1.0, float(timeout_s))
        self._lock = threading.Lock()
        self._cache: OrderedDict[tuple[str, str], tuple[str, list[tuple[float, str]]]] = OrderedDict()
        self._inflight: set[tuple[str, str]] = set()

    def peek(self, artist: str, title: str) -> tuple[str, list[tuple[float, str]]]:
        """Non-blocking cache check without spawning a network fetch."""
        key = _norm_key(artist, title)
        if not key[1]:
            return "none", []
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None:
                self._cache.move_to_end(key)
                return hit[0], list(hit[1])
            if key in self._inflight:
                return "loading", []
        return "idle", []

    def request(
        self, artist: str, title: str, album: str = "", duration_s: float = 0.0
    ) -> tuple[str, list[tuple[float, str]]]:
        """Return cached lyrics immediately or trigger a background LRCLIB fetch."""
        key = _norm_key(artist, title)
        if not key[1]:
            return "none", []
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None:
                self._cache.move_to_end(key)
                return hit[0], list(hit[1])
            if key in self._inflight:
                return "loading", []
            self._inflight.add(key)

        t = threading.Thread(
            target=self._fetch_worker,
            args=(key, artist.strip(), title.strip(), album.strip(), float(duration_s or 0.0)),
            name="LyricsFetch",
            daemon=True,
        )
        t.start()
        return "loading", []

    def _store(self, key: tuple[str, str], status: str, lines: list[tuple[float, str]]) -> None:
        with self._lock:
            self._inflight.discard(key)
            self._cache[key] = (status, lines)
            self._cache.move_to_end(key)
            while len(self._cache) > self.max_cache:
                self._cache.popitem(last=False)

    def _fetch_worker(
        self, key: tuple[str, str], artist: str, title: str, album: str, duration_s: float
    ) -> None:
        synced_text = ""
        try:
            params: dict[str, str | int] = {"track_name": title}
            if artist:
                params["artist_name"] = artist
            if album:
                params["album_name"] = album
            if duration_s > 0.0:
                params["duration"] = int(round(duration_s))

            if artist:
                r = requests.get(
                    "https://lrclib.net/api/get",
                    params=params,
                    headers=_HEADERS,
                    timeout=self.timeout_s,
                )
                if r.status_code == 200:
                    data = r.json()
                    if isinstance(data, dict):
                        synced_text = str(data.get("syncedLyrics") or "")

            if not synced_text:
                q = f"{artist} {title}".strip()
                r2 = requests.get(
                    "https://lrclib.net/api/search",
                    params={"q": q},
                    headers=_HEADERS,
                    timeout=self.timeout_s,
                )
                if r2.status_code == 200:
                    results = r2.json()
                    if isinstance(results, list):
                        best_text = ""
                        best_score = float("inf")
                        for row in results:
                            if not isinstance(row, dict):
                                continue
                            cand = str(row.get("syncedLyrics") or "")
                            if not cand.strip():
                                continue
                            cand_dur = float(row.get("duration") or 0.0)
                            if duration_s > 0.0 and cand_dur > 0.0:
                                diff = abs(cand_dur - duration_s)
                                if diff > 10.0:
                                    continue
                                score = diff
                            else:
                                score = 5.0
                            if score < best_score:
                                best_score = score
                                best_text = cand
                        synced_text = best_text
        except Exception as exc:
            log.debug("LRCLIB lookup failed for %s - %s: %s", artist, title, exc)

        lines = parse_lrc(synced_text)
        status = "ok" if lines else "none"
        self._store(key, status, lines)
