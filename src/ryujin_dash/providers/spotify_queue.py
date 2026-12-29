"""Spotify Web API PKCE Queue provider (GET /v1/me/player/queue) for the Record Shelf."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import re
import secrets
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, urlencode, urlparse

import requests
from PIL import Image

from ryujin_dash.models import ShelfAlbum
from ryujin_dash.providers.shelf_store import (
    PROJECT_ROOT,
    THUMB_SIDE,
    ypm_dominant,
    ypm_palette_of,
)

log = logging.getLogger("ryujin_dash.spotify_queue")

SCOPES = "user-read-playback-state user-read-currently-playing"
AUTH_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
QUEUE_URL = "https://api.spotify.com/v1/me/player/queue"
DEFAULT_REDIRECT_URI = "http://127.0.0.1:8765/callback"
MAX_QUEUE_ITEMS = 10

_PLAIN_CARD: tuple[int, int, int] = (0x24, 0x24, 0x28)
_PLAIN_ON_CARD: tuple[int, int, int] = (255, 255, 255)
_PLAIN_DEEP: tuple[int, int, int] = (0x1C, 0x1C, 0x20)
_YEAR_RE = re.compile(r"^(\d{4})")

CoverInfo = tuple[
    str,
    bytes,
    tuple[int, int, int],
    tuple[int, int, int],
    tuple[int, int, int],
    bool,
]


def pkce_code_challenge(verifier: str) -> str:
    """Compute RFC 7636 S256 PKCE code_challenge (base64url without padding)."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _pick_image_url(images: object) -> str:
    """Pick the smallest image >= 160px wide/tall, else the largest available."""
    if not isinstance(images, list):
        return ""
    candidates: list[tuple[int, str]] = []
    for item in images:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if not url:
            continue
        try:
            w = int(item.get("width") or 0)
        except Exception:
            w = 0
        try:
            h = int(item.get("height") or 0)
        except Exception:
            h = 0
        size = max(w, h)
        candidates.append((size, url))
    if not candidates:
        return ""
    good = [c for c in candidates if c[0] >= 160]
    if good:
        good.sort(key=lambda c: c[0])
        return good[0][1]
    candidates.sort(key=lambda c: c[0], reverse=True)
    return candidates[0][1]


def _parse_year(release_date: object) -> int:
    if not release_date:
        return 0
    m = _YEAR_RE.match(str(release_date).strip())
    return int(m.group(1)) if m else 0


def _build_cover_info_from_bytes(raw: bytes, art_hash: str) -> CoverInfo | None:
    """Decode image bytes into compact 160x160 PNG thumbnail and YPM palette."""
    if not raw:
        return None
    try:
        with Image.open(io.BytesIO(raw)) as img:
            img.load()
            dom = ypm_dominant(img)
            card, on_card, deep, dark_text = ypm_palette_of(dom)

            thumb = img.convert("RGBA")
            thumb.thumbnail((THUMB_SIDE, THUMB_SIDE), Image.Resampling.LANCZOS)
            bg = Image.new("RGBA", thumb.size, (*deep, 255))
            bg.alpha_composite(thumb)
            buf = io.BytesIO()
            bg.convert("RGB").save(buf, format="PNG", optimize=True)
            return art_hash, buf.getvalue(), card, on_card, deep, dark_text
    except Exception as exc:
        log.debug("Failed to decode Spotify cover art: %s", exc)
        return None


def _download_and_cache_cover(
    url: str,
    covers_dir: Path,
    session: requests.Session | None = None,
) -> CoverInfo | None:
    """Load cached 160x160 cover PNG or fetch once from Spotify CDN and cache it."""
    if not url:
        return None
    art_hash = hashlib.md5(url.encode("utf-8")).hexdigest()[:16]
    cover_path = covers_dir / f"{art_hash}.png"
    if cover_path.exists():
        try:
            raw = cover_path.read_bytes()
            info = _build_cover_info_from_bytes(raw, art_hash)
            if info is not None:
                return info
        except Exception:
            pass

    http = session or requests
    try:
        resp = http.get(url, timeout=6.0)
        if resp.status_code != 200 or not resp.content:
            return None
        info = _build_cover_info_from_bytes(resp.content, art_hash)
        if info is None:
            return None
        try:
            covers_dir.mkdir(parents=True, exist_ok=True)
            tmp = cover_path.with_suffix(".png.tmp")
            tmp.write_bytes(info[1])
            tmp.replace(cover_path)
        except Exception as exc:
            log.debug("Failed to cache Spotify cover %s: %s", cover_path, exc)
        return info
    except Exception as exc:
        log.debug("Failed to fetch Spotify cover %s: %s", url, exc)
        return None


def parse_queue_payload(
    payload: object,
    cover_fetcher: Callable[[str], CoverInfo | None] | None = None,
    max_items: int = MAX_QUEUE_ITEMS,
) -> list[ShelfAlbum]:
    """Parse Spotify GET /v1/me/player/queue JSON payload into ShelfAlbum items."""
    if not isinstance(payload, dict):
        return []
    raw_queue = payload.get("queue")
    if not isinstance(raw_queue, list):
        return []

    out: list[ShelfAlbum] = []
    for item in raw_queue:
        if len(out) >= max_items:
            break
        if not isinstance(item, dict):
            continue

        item_type = str(item.get("type") or "").lower()
        title = str(item.get("name") or "").strip()
        if not title:
            continue

        raw_id = str(item.get("id") or "").strip()
        artist = ""
        year = 0
        image_url = ""
        track_count = 10

        if item_type == "episode" or ("show" in item and item_type != "track"):
            show = item.get("show") if isinstance(item.get("show"), dict) else {}
            artist = str(show.get("name") or "").strip()
            year = _parse_year(item.get("release_date"))
            image_url = _pick_image_url(item.get("images") or show.get("images"))
            track_count = 12
        else:
            artists = item.get("artists")
            if isinstance(artists, list):
                names = [str(a.get("name") or "").strip() for a in artists if isinstance(a, dict)]
                artist = ", ".join(n for n in names if n)
            album_obj = item.get("album") if isinstance(item.get("album"), dict) else {}
            year = _parse_year(album_obj.get("release_date"))
            image_url = _pick_image_url(album_obj.get("images"))
            try:
                tc = int(album_obj.get("total_tracks") or 10)
                track_count = max(1, min(30, tc))
            except Exception:
                track_count = 10

        if not raw_id:
            raw_id = hashlib.sha1(f"{title.lower()}\x1f{artist.lower()}".encode("utf-8")).hexdigest()[:12]

        art_hash = ""
        art_bytes = b""
        card = _PLAIN_CARD
        on_card = _PLAIN_ON_CARD
        deep = _PLAIN_DEEP
        dark_text = False
        if image_url and cover_fetcher is not None:
            info = cover_fetcher(image_url)
            if info is not None:
                art_hash, art_bytes, card, on_card, deep, dark_text = info

        idx = len(out)
        out.append(
            ShelfAlbum(
                album_id=f"q-{idx}-{raw_id}",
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
    return out


def _html_page(heading: str, detail: str, accent: str = "#1db954") -> bytes:
    html = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Spotify Queue — Ryujin Dashboard</title>
<style>
  body {{
    margin: 0; min-height: 100vh; display: grid; place-items: center;
    background: #0b0d12; color: #f1f5f9;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  }}
  .card {{
    max-width: 440px; padding: 32px 36px; border-radius: 16px;
    background: #141821; border: 1px solid #262c3a;
    box-shadow: 0 20px 60px rgba(0, 0, 0, 0.45);
    text-align: center;
  }}
  .dot {{
    width: 12px; height: 12px; border-radius: 50%;
    background: {accent}; margin: 0 auto 14px;
  }}
  h1 {{ margin: 0 0 10px; font-size: 20px; font-weight: 600; }}
  p {{ margin: 0; color: #94a3b8; font-size: 14px; line-height: 1.5; }}
</style>
</head>
<body>
  <div class="card">
    <div class="dot"></div>
    <h1>{heading}</h1>
    <p>{detail}</p>
  </div>
</body>
</html>"""
    return html.encode("utf-8")


def run_pkce_login(
    client_id: str,
    redirect_uri: str = DEFAULT_REDIRECT_URI,
    cache_dir: Path | str | None = None,
    timeout_s: float = 180.0,
    open_browser: bool = True,
) -> tuple[bool, str]:
    """Run local OAuth PKCE flow for Spotify Queue read access and save token JSON."""
    cid = (client_id or "").strip()
    if not cid:
        return False, "Missing Spotify client_id in config.json."

    cdir = Path(cache_dir) if cache_dir is not None else (PROJECT_ROOT / "cache")
    token_path = cdir / "spotify_token.json"

    parsed = urlparse(redirect_uri or DEFAULT_REDIRECT_URI)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 8765
    cb_path = parsed.path or "/callback"

    code_verifier = secrets.token_urlsafe(64)
    code_challenge = pkce_code_challenge(code_verifier)
    expected_state = secrets.token_urlsafe(24)

    result: dict[str, str] = {}
    done = threading.Event()

    class _CallbackHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            req = urlparse(self.path)
            if req.path != cb_path:
                self.send_response(404)
                self.end_headers()
                return
            qs = parse_qs(req.query)
            got_state = (qs.get("state") or [""])[0]
            got_error = (qs.get("error") or [""])[0]
            got_code = (qs.get("code") or [""])[0]

            if got_state != expected_state:
                result["error"] = "State mismatch in OAuth callback."
                body = _html_page(
                    "Spotify Authorization Failed",
                    "Invalid state parameter. Please re-run Connect-SpotifyQueue.bat.",
                    accent="#ef4444",
                )
                status = 400
            elif got_error:
                result["error"] = f"Spotify denied authorization: {got_error}"
                body = _html_page(
                    "Spotify Authorization Cancelled",
                    f"Spotify returned: {got_error}. You can close this tab.",
                    accent="#f59e0b",
                )
                status = 400
            elif not got_code:
                result["error"] = "No authorization code received."
                body = _html_page(
                    "Spotify Authorization Failed",
                    "No authorization code was returned. Please try again.",
                    accent="#ef4444",
                )
                status = 400
            else:
                result["code"] = got_code
                body = _html_page(
                    "Spotify Queue Connected",
                    "Spotify Queue Connected — you can close this tab!",
                    accent="#1db954",
                )
                status = 200

            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            done.set()

    try:
        server = HTTPServer((host, port), _CallbackHandler)
    except OSError as exc:
        return False, f"Could not bind callback server on {host}:{port}: {exc}"

    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    try:
        params = urlencode(
            {
                "response_type": "code",
                "client_id": cid,
                "scope": SCOPES,
                "redirect_uri": redirect_uri,
                "state": expected_state,
                "code_challenge_method": "S256",
                "code_challenge": code_challenge,
            }
        )
        auth_url = f"{AUTH_URL}?{params}"
        print(f"SPOTIFY_AUTH_URL={auth_url}", flush=True)
        if open_browser:
            try:
                webbrowser.open(auth_url)
            except Exception as exc:
                log.warning("Could not open browser automatically: %s", exc)

        if not done.wait(timeout=max(5.0, float(timeout_s))):
            return False, f"Timed out after {int(timeout_s)}s waiting for Spotify callback."
    finally:
        try:
            server.shutdown()
            server.server_close()
        except Exception:
            pass

    if "error" in result:
        return False, result["error"]

    code = result.get("code", "")
    try:
        tok_resp = requests.post(
            TOKEN_URL,
            data={
                "grant_type": "authorization_code",
                "client_id": cid,
                "code": code,
                "redirect_uri": redirect_uri,
                "code_verifier": code_verifier,
            },
            timeout=12.0,
        )
    except Exception as exc:
        return False, f"Token exchange failed: {exc}"

    if tok_resp.status_code != 200:
        return False, f"Token exchange returned HTTP {tok_resp.status_code}: {tok_resp.text[:240]}"

    tok_data = tok_resp.json()
    access_token = str(tok_data.get("access_token") or "")
    if not access_token:
        return False, "Token response did not include access_token."

    expires_in = int(tok_data.get("expires_in") or 3600)
    token_obj = {
        "access_token": access_token,
        "refresh_token": str(tok_data.get("refresh_token") or ""),
        "expires_at": time.time() + expires_in,
        "scope": str(tok_data.get("scope") or SCOPES),
        "client_id": cid,
    }
    _atomic_write_json(token_path, token_obj)

    # Immediately probe the queue endpoint to confirm permissions & live status.
    try:
        q_resp = requests.get(
            QUEUE_URL,
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=10.0,
        )
    except Exception as exc:
        return True, f"Connected and token saved (initial queue check failed: {exc})."

    if q_resp.status_code == 200:
        try:
            n = len((q_resp.json() or {}).get("queue") or [])
        except Exception:
            n = 0
        return True, f"Connected! Upcoming queue tracks: {n}"
    if q_resp.status_code == 204:
        return True, "Connected! No active Spotify playback right now; queue will appear when playing."
    if q_resp.status_code == 403:
        return False, "Spotify returned 403 Forbidden for /v1/me/player/queue (Spotify Premium is required)."
    return True, f"Connected and token saved (initial queue probe returned HTTP {q_resp.status_code})."


class SpotifyQueueProvider:
    """Thread-safe background poller for Spotify upcoming playback queue with token hot-reload."""

    def __init__(
        self,
        client_id: str,
        redirect_uri: str = DEFAULT_REDIRECT_URI,
        poll_seconds: float = 6.0,
        cache_dir: Path | str | None = None,
    ) -> None:
        self.client_id = (client_id or "").strip()
        self.redirect_uri = (redirect_uri or DEFAULT_REDIRECT_URI).strip()
        self.poll_seconds = max(2.0, float(poll_seconds))
        self._cache_dir = Path(cache_dir) if cache_dir is not None else (PROJECT_ROOT / "cache")
        self._token_path = self._cache_dir / "spotify_token.json"
        self._covers_dir = self._cache_dir / "shelf_covers"

        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._session = requests.Session()

        self._spotify_active = False
        self._token_mtime_ns: int = -1
        self._access_token = ""
        self._refresh_token = ""
        self._expires_at = 0.0
        self._token_client_id = self.client_id

        self._upcoming: list[ShelfAlbum] = []
        self._cover_cache: dict[str, CoverInfo] = {}
        self._backoff_until = 0.0
        self._warned_403 = False

        self._reload_token_if_changed()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="SpotifyQueue", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=2.0)

    def set_spotify_active(self, active: bool) -> None:
        flag = bool(active)
        with self._lock:
            changed = (flag != self._spotify_active)
            self._spotify_active = flag
            if not flag:
                self._upcoming = []
        if changed and flag:
            self._wake.set()

    def trigger_refresh(self) -> None:
        self._wake.set()

    def is_authenticated(self) -> bool:
        self._reload_token_if_changed()
        with self._lock:
            return bool(self._access_token or self._refresh_token)

    def get_upcoming(self) -> list[ShelfAlbum]:
        with self._lock:
            return list(self._upcoming)

    def _reload_token_if_changed(self) -> None:
        try:
            st = self._token_path.stat()
            mtime_ns = st.st_mtime_ns
        except FileNotFoundError:
            with self._lock:
                if self._token_mtime_ns != -1:
                    self._token_mtime_ns = -1
                    self._access_token = ""
                    self._refresh_token = ""
                    self._expires_at = 0.0
                    self._upcoming = []
            return
        except Exception:
            return

        with self._lock:
            if mtime_ns == self._token_mtime_ns:
                return

        try:
            raw = json.loads(self._token_path.read_text(encoding="utf-8"))
        except Exception as exc:
            log.debug("Failed to read Spotify token %s: %s", self._token_path, exc)
            return
        if not isinstance(raw, dict):
            return

        with self._lock:
            self._token_mtime_ns = mtime_ns
            self._access_token = str(raw.get("access_token") or "")
            self._refresh_token = str(raw.get("refresh_token") or "")
            try:
                self._expires_at = float(raw.get("expires_at") or 0.0)
            except Exception:
                self._expires_at = 0.0
            cid = str(raw.get("client_id") or "").strip()
            self._token_client_id = cid or self.client_id
            self._backoff_until = 0.0
            self._warned_403 = False

    def _save_token_locked(self) -> None:
        data = {
            "access_token": self._access_token,
            "refresh_token": self._refresh_token,
            "expires_at": self._expires_at,
            "scope": SCOPES,
            "client_id": self._token_client_id or self.client_id,
        }
        _atomic_write_json(self._token_path, data)
        try:
            self._token_mtime_ns = self._token_path.stat().st_mtime_ns
        except Exception:
            pass

    def _ensure_access_token(self) -> str:
        self._reload_token_if_changed()
        now = time.time()
        with self._lock:
            if self._access_token and now < (self._expires_at - 90.0):
                return self._access_token
            refresh_tok = self._refresh_token
            cid = self._token_client_id or self.client_id

        if not refresh_tok or not cid:
            return ""

        try:
            resp = self._session.post(
                TOKEN_URL,
                data={
                    "grant_type": "refresh_token",
                    "client_id": cid,
                    "refresh_token": refresh_tok,
                },
                timeout=10.0,
            )
        except Exception as exc:
            log.debug("Spotify token refresh network error: %s", exc)
            return ""

        if resp.status_code != 200:
            log.warning("Spotify token refresh failed (HTTP %d)", resp.status_code)
            with self._lock:
                self._backoff_until = time.monotonic() + (60.0 if resp.status_code in (400, 401) else 15.0)
            return ""

        try:
            data = resp.json()
        except Exception:
            return ""

        new_access = str(data.get("access_token") or "")
        if not new_access:
            return ""
        new_refresh = str(data.get("refresh_token") or refresh_tok)
        try:
            expires_in = int(data.get("expires_in") or 3600)
        except Exception:
            expires_in = 3600

        with self._lock:
            self._access_token = new_access
            self._refresh_token = new_refresh
            self._expires_at = time.time() + expires_in
            try:
                self._save_token_locked()
            except Exception as exc:
                log.debug("Failed to persist refreshed Spotify token: %s", exc)
            return self._access_token

    def _fetch_cover(self, url: str) -> CoverInfo | None:
        with self._lock:
            cached = self._cover_cache.get(url)
        if cached is not None:
            return cached
        info = _download_and_cache_cover(url, self._covers_dir, session=self._session)
        if info is not None:
            with self._lock:
                if len(self._cover_cache) > 128:
                    self._cover_cache.clear()
                self._cover_cache[url] = info
        return info

    def _poll_once(self) -> float:
        """Poll Spotify queue once and return next wait seconds."""
        token = self._ensure_access_token()
        if not token:
            return self.poll_seconds

        try:
            resp = self._session.get(
                QUEUE_URL,
                headers={"Authorization": f"Bearer {token}"},
                timeout=8.0,
            )
        except Exception as exc:
            log.debug("Spotify queue fetch failed: %s", exc)
            return max(self.poll_seconds, 10.0)

        if resp.status_code == 204:
            with self._lock:
                self._upcoming = []
            return self.poll_seconds

        if resp.status_code == 401:
            with self._lock:
                self._expires_at = 0.0
            return 2.0

        if resp.status_code == 403:
            with self._lock:
                self._upcoming = []
                if not self._warned_403:
                    self._warned_403 = True
                    log.warning("Spotify queue returned 403 Forbidden (Premium account required).")
            return 60.0

        if resp.status_code == 429:
            try:
                retry_after = float(resp.headers.get("Retry-After") or "10")
            except Exception:
                retry_after = 10.0
            return max(2.0, min(120.0, retry_after))

        if resp.status_code != 200:
            log.debug("Spotify queue returned HTTP %d", resp.status_code)
            return max(self.poll_seconds, 12.0)

        try:
            payload = resp.json()
        except Exception:
            return self.poll_seconds

        parsed = parse_queue_payload(payload, cover_fetcher=self._fetch_cover, max_items=MAX_QUEUE_ITEMS)
        with self._lock:
            self._upcoming = parsed
        return self.poll_seconds

    def _run(self) -> None:
        while not self._stop.is_set():
            self._reload_token_if_changed()
            wait_s = self.poll_seconds
            now_m = time.monotonic()
            with self._lock:
                active = self._spotify_active
                has_token = bool(self._access_token or self._refresh_token)
                backoff_rem = self._backoff_until - now_m

            if active and has_token:
                if backoff_rem > 0.0:
                    wait_s = min(backoff_rem, 5.0)
                else:
                    wait_s = self._poll_once()

            self._wake.wait(timeout=max(0.5, wait_s))
            self._wake.clear()
