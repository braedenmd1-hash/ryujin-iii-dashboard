"""YesPlayMusic 3.2 cover color palette engine and persistent Record Shelf store."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import math
import re
import threading
from dataclasses import replace
from pathlib import Path

import numpy as np
from PIL import Image

from ryujin_dash.models import ShelfAlbum

log = logging.getLogger("ryujin_dash.shelf")

PROJECT_ROOT = Path(__file__).resolve().parents[3]
MAX_REAL_ALBUMS = 24
MIN_FLANK_SPINES = 4
TONE_SIDE = 48
THUMB_SIDE = 160
HISTORY_VERSION = 2

_WHITE: tuple[int, int, int] = (255, 255, 255)
_INK: tuple[int, int, int] = (11, 11, 13)
_EMPTY_DOMINANT: tuple[int, int, int] = (0x1C, 0x1C, 0x20)
_PLAIN_CARD: tuple[int, int, int] = (0x24, 0x24, 0x28)
_PLAIN_DEEP: tuple[int, int, int] = (0x1C, 0x1C, 0x20)
_SAFE_HASH_RE = re.compile(r"[^A-Za-z0-9_-]")


def _clamp_u8(v: float) -> int:
    return max(0, min(255, int(round(v))))


def _rgb_to_hsl(r: float, g: float, b: float) -> tuple[float, float, float]:
    """Convert RGB in [0, 255] to (hue [0, 360), saturation [0, 1], lightness [0, 1])."""
    rn = r / 255.0
    gn = g / 255.0
    bn = b / 255.0
    mx = max(rn, gn, bn)
    mn = min(rn, gn, bn)
    d = mx - mn
    l = (mx + mn) * 0.5
    if d == 0.0:
        return 0.0, 0.0, l
    denom = 1.0 - abs(2.0 * l - 1.0)
    s = (d / denom) if denom > 0.0 else 0.0
    if mx == rn:
        h = ((gn - bn) / d) % 6.0
    elif mx == gn:
        h = ((bn - rn) / d) + 2.0
    else:
        h = ((rn - gn) / d) + 4.0
    h *= 60.0
    if h < 0.0:
        h += 360.0
    return h % 360.0, max(0.0, min(1.0, s)), max(0.0, min(1.0, l))


def _rgb_to_hsl_vec(
    r: np.ndarray, g: np.ndarray, b: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Vectorized RGB [0, 255] -> (hue [0, 360), saturation [0, 1], lightness [0, 1])."""
    rn = r / 255.0
    gn = g / 255.0
    bn = b / 255.0
    mx = np.maximum(np.maximum(rn, gn), bn)
    mn = np.minimum(np.minimum(rn, gn), bn)
    d = mx - mn
    l = (mx + mn) * 0.5
    denom = 1.0 - np.abs(2.0 * l - 1.0)
    s = np.where((d > 0.0) & (denom > 0.0), d / np.where(denom > 0.0, denom, 1.0), 0.0)
    safe_d = np.where(d > 0.0, d, 1.0)
    h = np.zeros_like(rn)
    mask_r = (d > 0.0) & (mx == rn)
    mask_g = (d > 0.0) & ~mask_r & (mx == gn)
    mask_b = (d > 0.0) & ~mask_r & ~mask_g
    h[mask_r] = ((gn[mask_r] - bn[mask_r]) / safe_d[mask_r]) % 6.0
    h[mask_g] = ((bn[mask_g] - rn[mask_g]) / safe_d[mask_g]) + 2.0
    h[mask_b] = ((rn[mask_b] - gn[mask_b]) / safe_d[mask_b]) + 4.0
    h = (h * 60.0) % 360.0
    return h, np.clip(s, 0.0, 1.0), np.clip(l, 0.0, 1.0)


def _hsl_to_rgb(h: float, s: float, l: float) -> tuple[int, int, int]:
    """Convert HSL (hue [0, 360), sat [0, 1], light [0, 1]) to 8-bit RGB."""
    h = h % 360.0
    s = max(0.0, min(1.0, s))
    l = max(0.0, min(1.0, l))
    c = (1.0 - abs(2.0 * l - 1.0)) * s
    x = c * (1.0 - abs(((h / 60.0) % 2.0) - 1.0))
    m = l - c * 0.5
    if h < 60.0:
        rp, gp, bp = c, x, 0.0
    elif h < 120.0:
        rp, gp, bp = x, c, 0.0
    elif h < 180.0:
        rp, gp, bp = 0.0, c, x
    elif h < 240.0:
        rp, gp, bp = 0.0, x, c
    elif h < 300.0:
        rp, gp, bp = x, 0.0, c
    else:
        rp, gp, bp = c, 0.0, x
    return (
        _clamp_u8((rp + m) * 255.0),
        _clamp_u8((gp + m) * 255.0),
        _clamp_u8((bp + m) * 255.0),
    )


def _wcag_luminance(rgb: tuple[int, int, int]) -> float:
    """Relative luminance of an sRGB color per WCAG."""
    def _linear(v: int) -> float:
        x = v / 255.0
        if x <= 0.03928:
            return x / 12.92
        return math.pow((x + 0.055) / 1.055, 2.4)

    return 0.2126 * _linear(rgb[0]) + 0.7152 * _linear(rgb[1]) + 0.0722 * _linear(rgb[2])


def ypm_dominant(img: Image.Image) -> tuple[int, int, int]:
    """Extract the dominant cover tone (faithful NumPy port of YesPlayMusic tone.go)."""
    thumb = img.convert("RGBA")
    thumb.thumbnail((TONE_SIDE, TONE_SIDE), Image.Resampling.BILINEAR)
    arr = np.asarray(thumb, dtype=np.uint8)
    if arr.ndim != 3 or arr.shape[2] < 4:
        return _EMPTY_DOMINANT

    alpha = arr[:, :, 3]
    valid = alpha >= 128
    total_valid = int(np.count_nonzero(valid))
    if total_valid == 0:
        return _EMPTY_DOMINANT

    pixels = arr[valid]
    r = pixels[:, 0].astype(np.int64)
    g = pixels[:, 1].astype(np.int64)
    b = pixels[:, 2].astype(np.int64)

    idx = ((r >> 4) << 8) | ((g >> 4) << 4) | (b >> 4)
    counts = np.bincount(idx, minlength=4096)
    non_empty = np.nonzero(counts)[0]
    if non_empty.size == 0:
        return _EMPTY_DOMINANT

    sum_r = np.bincount(idx, weights=r, minlength=4096)[non_empty]
    sum_g = np.bincount(idx, weights=g, minlength=4096)[non_empty]
    sum_b = np.bincount(idx, weights=b, minlength=4096)[non_empty]
    cnt = counts[non_empty].astype(np.float64)

    avg_r = sum_r / cnt
    avg_g = sum_g / cnt
    avg_b = sum_b / cnt

    mx = np.maximum(np.maximum(avg_r, avg_g), avg_b)
    mn = np.minimum(np.minimum(avg_r, avg_g), avg_b)
    chroma = (mx - mn) / 255.0
    lightness = (mx + mn) / 510.0

    colorful = int(np.sum(counts[non_empty][chroma > 0.16]))

    weights = 0.01 + chroma * chroma
    extreme = (lightness < 0.12) | (lightness > 0.92)
    weights = np.where(extreme, weights * 0.15, weights)
    scores = cnt * weights

    best_pos = int(np.argmax(scores))
    if colorful * 25 < total_valid:
        overall_r = float(np.sum(sum_r)) / float(total_valid)
        overall_g = float(np.sum(sum_g)) / float(total_valid)
        overall_b = float(np.sum(sum_b)) / float(total_valid)
        return (_clamp_u8(overall_r), _clamp_u8(overall_g), _clamp_u8(overall_b))

    best_rgb = (float(avg_r[best_pos]), float(avg_g[best_pos]), float(avg_b[best_pos]))
    best_hue, _, _ = _rgb_to_hsl(*best_rgb)

    hues, sats, lights = _rgb_to_hsl_vec(avg_r, avg_g, avg_b)
    dh = np.abs(hues - best_hue)
    dh = np.minimum(dh, 360.0 - dh)
    cluster = (sats >= 0.2) & (lights >= 0.12) & (lights <= 0.92) & (dh <= 18.0)

    cluster_cnt = float(np.sum(cnt[cluster]))
    if cluster_cnt > 0.0:
        cr = float(np.sum(sum_r[cluster])) / cluster_cnt
        cg = float(np.sum(sum_g[cluster])) / cluster_cnt
        cb = float(np.sum(sum_b[cluster])) / cluster_cnt
        return (_clamp_u8(cr), _clamp_u8(cg), _clamp_u8(cb))

    return (_clamp_u8(best_rgb[0]), _clamp_u8(best_rgb[1]), _clamp_u8(best_rgb[2]))


def ypm_palette_of(
    rgb: tuple[int, int, int],
) -> tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int], bool]:
    """Compute (card, on_card, deep, dark_text) from a dominant RGB (ypm3_palette.go)."""
    hue, saturation, lightness = _rgb_to_hsl(float(rgb[0]), float(rgb[1]), float(rgb[2]))
    colorful = saturation > 0.12
    s = min(saturation, 0.72) if colorful else 0.0
    deep_l = 0.30 if colorful else 0.20
    card = _hsl_to_rgb(hue, s, min(max(lightness, 0.30), 0.82))
    deep = _hsl_to_rgb(hue, s, deep_l)
    on_card = _INK if _wcag_luminance(card) > 0.42 else _WHITE
    return card, on_card, deep, on_card != _WHITE


def _blank_sleeve(slot_id: str, track_count: int = 10) -> ShelfAlbum:
    """Return an empty glass sleeve placeholder (never fake song metadata or art)."""
    return ShelfAlbum(
        album_id=slot_id,
        title="",
        artist="",
        year=0,
        art_hash="",
        art_bytes=b"",
        is_seed=True,
        track_count=track_count,
    )


def build_seed_albums() -> list[ShelfAlbum]:
    """Kept for API compatibility; returns no fabricated seed tracks."""
    return []


def _album_id_for(display: str, artist: str) -> str:
    norm = f"{display.strip().lower()}\x1f{artist.strip().lower()}"
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:12]


def _safe_hash(h: str) -> str:
    return _SAFE_HASH_RE.sub("", h or "")[:32]


def _extract_art_and_palette(
    art_bytes: bytes,
) -> tuple[
    bytes,
    tuple[int, int, int],
    tuple[int, int, int],
    tuple[int, int, int],
    bool,
] | None:
    """Decode cover bytes, extract YPM palette, and encode a compact 160x160 PNG thumbnail."""
    if not art_bytes:
        return None
    try:
        with Image.open(io.BytesIO(art_bytes)) as img:
            img.load()
            dom = ypm_dominant(img)
            card, on_card, deep, dark_text = ypm_palette_of(dom)

            thumb = img.convert("RGBA")
            thumb.thumbnail((THUMB_SIDE, THUMB_SIDE), Image.Resampling.LANCZOS)
            bg = Image.new("RGBA", thumb.size, (*deep, 255))
            bg.alpha_composite(thumb)
            buf = io.BytesIO()
            bg.convert("RGB").save(buf, format="PNG", optimize=True)
            return buf.getvalue(), card, on_card, deep, dark_text
    except Exception as exc:
        log.debug("Failed to process shelf cover art: %s", exc)
        return None


def _rgb_tuple(val: object, fallback: tuple[int, int, int]) -> tuple[int, int, int]:
    if isinstance(val, (list, tuple)) and len(val) == 3:
        try:
            return (_clamp_u8(float(val[0])), _clamp_u8(float(val[1])), _clamp_u8(float(val[2])))
        except Exception:
            pass
    return fallback


class ShelfStore:
    """Thread-safe persistent Record Shelf store with YesPlayMusic cover palettes."""

    def __init__(self, cache_dir: Path | str | None = None) -> None:
        self._cache_dir = Path(cache_dir) if cache_dir is not None else (PROJECT_ROOT / "cache")
        self._history_path = self._cache_dir / "shelf_history.json"
        self._covers_dir = self._cache_dir / "shelf_covers"
        self._lock = threading.Lock()
        # Chronological list of real played tracks (oldest at index 0 -> newest at right end).
        self._real: list[ShelfAlbum] = []
        self._active_id: str = ""
        self._load()

    def _cover_path(self, art_hash: str) -> Path | None:
        cleaned = _safe_hash(art_hash)
        if not cleaned:
            return None
        return self._covers_dir / f"{cleaned}.png"

    def _load(self) -> None:
        if not self._history_path.exists():
            return
        try:
            raw = json.loads(self._history_path.read_text(encoding="utf-8"))
        except Exception as exc:
            log.warning("Could not load shelf history from %s: %s", self._history_path, exc)
            return
        if not isinstance(raw, dict):
            return
        try:
            version = int(raw.get("version") or 1)
        except Exception:
            version = 1
        items = raw.get("albums")
        if not isinstance(items, list):
            return
        loaded: list[ShelfAlbum] = []
        seen: set[str] = set()
        for entry in items:
            if not isinstance(entry, dict):
                continue
            title = str(entry.get("title") or "").strip()
            artist = str(entry.get("artist") or "").strip()
            if not title:
                continue
            aid = str(entry.get("album_id") or "").strip() or _album_id_for(title, artist)
            if aid in seen:
                continue
            seen.add(aid)
            art_hash = _safe_hash(str(entry.get("art_hash") or ""))
            art_bytes = b""
            cp = self._cover_path(art_hash)
            if cp is not None and cp.exists():
                try:
                    art_bytes = cp.read_bytes()
                except Exception:
                    art_bytes = b""
            card = _rgb_tuple(entry.get("card_color"), _PLAIN_CARD)
            on_card = _rgb_tuple(entry.get("on_card_color"), _WHITE)
            deep = _rgb_tuple(entry.get("deep_color"), _PLAIN_DEEP)
            dark_text = bool(entry.get("dark_text", on_card != _WHITE))
            try:
                year = int(entry.get("year") or 0)
            except Exception:
                year = 0
            try:
                track_count = max(1, int(entry.get("track_count") or 10))
            except Exception:
                track_count = 10
            loaded.append(
                ShelfAlbum(
                    album_id=aid,
                    title=title,
                    artist=artist,
                    year=year,
                    art_hash=art_hash,
                    art_bytes=art_bytes,
                    card_color=card,
                    on_card_color=on_card,
                    deep_color=deep,
                    dark_text=dark_text,
                    track_count=track_count,
                    is_seed=False,
                )
            )
            if len(loaded) >= MAX_REAL_ALBUMS:
                break
        if version < HISTORY_VERSION:
            # Migrate v1 (most-recent-first) to v2 chronological order (oldest -> newest).
            loaded.reverse()
        self._real = loaded
        active = str(raw.get("active_id") or "").strip()
        if any(a.album_id == active for a in loaded):
            self._active_id = active
        elif loaded:
            self._active_id = loaded[-1].album_id

    def _persist_locked(self) -> None:
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": HISTORY_VERSION,
            "active_id": self._active_id,
            "albums": [
                {
                    "album_id": a.album_id,
                    "title": a.title,
                    "artist": a.artist,
                    "year": a.year,
                    "art_hash": a.art_hash,
                    "card_color": list(a.card_color),
                    "on_card_color": list(a.on_card_color),
                    "deep_color": list(a.deep_color),
                    "dark_text": a.dark_text,
                    "track_count": a.track_count,
                }
                for a in self._real[:MAX_REAL_ALBUMS]
            ],
        }
        tmp_path = self._history_path.with_suffix(".json.tmp")
        tmp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp_path.replace(self._history_path)

    def _save_cover(self, art_hash: str, thumb_bytes: bytes) -> None:
        cp = self._cover_path(art_hash)
        if cp is None or not thumb_bytes or cp.exists():
            return
        try:
            self._covers_dir.mkdir(parents=True, exist_ok=True)
            tmp_path = cp.with_suffix(".png.tmp")
            tmp_path.write_bytes(thumb_bytes)
            tmp_path.replace(cp)
        except Exception as exc:
            log.debug("Failed to save shelf cover %s: %s", cp, exc)

    def lookup_art(
        self, title: str, artist: str = "", album: str = ""
    ) -> tuple[bytes, str] | None:
        """Return cached (art_bytes, art_hash) for a previously recorded track, if present."""
        display = (title or album or "").strip()
        if not display:
            return None
        aid = _album_id_for(display, (artist or "").strip())
        with self._lock:
            for a in self._real:
                if a.album_id == aid and a.art_bytes:
                    return (a.art_bytes, a.art_hash)
        return None

    def record(
        self,
        title: str,
        artist: str,
        album: str = "",
        art_bytes: bytes = b"",
        art_hash: str = "",
        year: int = 0,
    ) -> None:
        """Record the currently playing track in chronological order without reordering history."""
        display = (title or album or "").strip()
        if not display:
            return
        artist_clean = (artist or "").strip()
        aid = _album_id_for(display, artist_clean)

        cleaned_hash = _safe_hash(art_hash)
        if art_bytes and not cleaned_hash:
            cleaned_hash = hashlib.md5(art_bytes).hexdigest()[:12]

        # Fast-path check before decoding cover art.
        with self._lock:
            existing_idx = next((i for i, a in enumerate(self._real) if a.album_id == aid), -1)
            existing = self._real[existing_idx] if existing_idx >= 0 else None
            art_updated = bool(
                cleaned_hash and (existing is None or cleaned_hash != existing.art_hash)
            )
            year_updated = bool(year and (existing is None or (existing.year == 0 and year > 0)))
            already_active = existing is not None and self._active_id == aid
            if existing is not None and already_active and not art_updated and not year_updated:
                return

        # Extract palette and compact thumbnail outside the lock.
        extracted = None
        if art_bytes and (existing is None or art_updated or not existing.art_bytes):
            extracted = _extract_art_and_palette(art_bytes)
            if extracted is not None and cleaned_hash:
                self._save_cover(cleaned_hash, extracted[0])

        with self._lock:
            existing_idx = next((i for i, a in enumerate(self._real) if a.album_id == aid), -1)
            if existing_idx >= 0:
                # Keep chronological slot fixed so Prev/Next slides naturally across history.
                cur = self._real[existing_idx]
                changed = (self._active_id != aid)
                if extracted is not None:
                    thumb_bytes, card, on_card, deep, dark_text = extracted
                    cur.art_hash = cleaned_hash
                    cur.art_bytes = thumb_bytes
                    cur.card_color = card
                    cur.on_card_color = on_card
                    cur.deep_color = deep
                    cur.dark_text = dark_text
                    changed = True
                if year and cur.year == 0:
                    cur.year = int(year)
                    changed = True
                self._active_id = aid
                if changed:
                    self._persist_locked()
                return

            if extracted is not None:
                thumb_bytes, card, on_card, deep, dark_text = extracted
                final_hash = cleaned_hash
            else:
                thumb_bytes = b""
                card = _PLAIN_CARD
                on_card = _WHITE
                deep = _PLAIN_DEEP
                dark_text = False
                final_hash = ""

            # Deterministic subtle spine-thickness variation for real tracks (8..17).
            track_count = 8 + (int(aid[:2], 16) % 10)
            entry = ShelfAlbum(
                album_id=aid,
                title=display,
                artist=artist_clean,
                year=int(year or 0),
                art_hash=final_hash,
                art_bytes=thumb_bytes,
                card_color=card,
                on_card_color=on_card,
                deep_color=deep,
                dark_text=dark_text,
                track_count=track_count,
                is_seed=False,
            )
            active_idx = next((i for i, a in enumerate(self._real) if a.album_id == self._active_id), -1)
            if active_idx >= 0:
                self._real.insert(active_idx + 1, entry)
            else:
                self._real.append(entry)
            while len(self._real) > MAX_REAL_ALBUMS:
                self._real.pop(0)
            self._active_id = aid
            self._persist_locked()

    def snapshot(
        self, upcoming: list[ShelfAlbum] | None = None
    ) -> tuple[list[ShelfAlbum], int]:
        """Return (albums, active_index) in chronological order, optionally showing upcoming queue on the right."""
        with self._lock:
            if upcoming:
                def _norm_pair(t: str, a: str) -> tuple[str, str]:
                    return (t.strip().lower(), a.strip().lower())

                if not self._real:
                    left_blanks = [_blank_sleeve(f"blank-l-{i}") for i in range(MIN_FLANK_SPINES)]
                    center = _blank_sleeve("blank-center")
                    right_queue: list[ShelfAlbum] = []
                    for item in upcoming[:8]:
                        qid = f"q-{len(right_queue)}-{item.album_id}"
                        right_queue.append(replace(item, album_id=qid, is_seed=False))
                    need_right = max(0, MIN_FLANK_SPINES - len(right_queue))
                    right_side = right_queue + [_blank_sleeve(f"blank-r-{i}") for i in range(need_right)]
                    return left_blanks + [center] + right_side, len(left_blanks)

                cur_idx = next((i for i, a in enumerate(self._real) if a.album_id == self._active_id), -1)
                if cur_idx < 0:
                    cur_idx = len(self._real) - 1

                active = self._real[cur_idx]
                left_reals = list(self._real[:cur_idx])
                need_left = max(0, MIN_FLANK_SPINES - len(left_reals))
                left_side = [_blank_sleeve(f"blank-l-{i}") for i in range(need_left)] + left_reals

                active_norm = _norm_pair(active.title, active.artist)
                right_queue = []
                for idx, item in enumerate(upcoming):
                    if idx == 0 and _norm_pair(item.title, item.artist) == active_norm:
                        continue
                    if len(right_queue) >= 8:
                        break
                    qid = f"q-{len(right_queue)}-{item.album_id}"
                    right_queue.append(replace(item, album_id=qid, is_seed=False))

                need_right = max(0, MIN_FLANK_SPINES - len(right_queue))
                right_side = right_queue + [_blank_sleeve(f"blank-r-{i}") for i in range(need_right)]
                return left_side + [active] + right_side, len(left_side)

            if not self._real:
                blanks = [_blank_sleeve(f"blank-{i}") for i in range(MIN_FLANK_SPINES * 2 + 1)]
                return blanks, MIN_FLANK_SPINES

            cur_idx = next((i for i, a in enumerate(self._real) if a.album_id == self._active_id), -1)
            if cur_idx < 0:
                cur_idx = len(self._real) - 1

            need_left = max(0, MIN_FLANK_SPINES - cur_idx)
            need_right = max(0, MIN_FLANK_SPINES - (len(self._real) - 1 - cur_idx))

            left_blanks = [_blank_sleeve(f"blank-l-{i}") for i in range(need_left)]
            right_blanks = [_blank_sleeve(f"blank-r-{i}") for i in range(need_right)]
            albums = left_blanks + list(self._real) + right_blanks
            return albums, len(left_blanks) + cur_idx
