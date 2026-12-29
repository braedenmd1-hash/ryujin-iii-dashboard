"""Live ChatGPT (Codex CLI sessions) and Gemini (Antigravity CLI) usage provider."""

from __future__ import annotations

import json
import logging
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from ryujin_dash.models import AiUsageData, QuotaWindow

log = logging.getLogger("ryujin_dash.ai_usage")

DEFAULT_AGY_CLI = str(Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe")


def _format_countdown(resets_at: float | None, now: float | None = None) -> str:
    if resets_at is None:
        return "--"
    now_ts = time.time() if now is None else now
    diff = resets_at - now_ts
    if diff <= 0:
        return "Ready"
    mins = int(round(diff / 60.0))
    if mins < 60:
        return f"{max(1, mins)}m"
    hours = mins // 60
    rem_m = mins % 60
    if hours < 24:
        return f"{hours}h {rem_m}m" if rem_m else f"{hours}h"
    days = hours // 24
    rem_h = hours % 24
    return f"{days}d {rem_h}h" if rem_h else f"{days}d"


def _parse_iso_ts(ts: str | None) -> float | None:
    if not ts:
        return None
    try:
        s = str(ts).replace("Z", "+00:00")
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        return None


class AiUsageProvider:
    """Polls ChatGPT/Codex session logs and Antigravity CLI quota on a background thread."""

    def __init__(
        self,
        agy_cli_path: str = DEFAULT_AGY_CLI,
        codex_sessions_dir: str = "",
        refresh_seconds: float = 45.0,
    ) -> None:
        self.agy_cli_path = agy_cli_path or DEFAULT_AGY_CLI
        self.codex_sessions_dir = (
            Path(codex_sessions_dir)
            if codex_sessions_dir
            else Path.home() / ".codex" / "sessions"
        )
        self.refresh_seconds = max(15.0, float(refresh_seconds))
        self._lock = threading.Lock()
        self._data = AiUsageData()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    def get(self) -> AiUsageData:
        with self._lock:
            return self._data

    def trigger_refresh(self) -> None:
        self._wake.set()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="AiUsageProvider", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=2.0)

    def fetch_once(self) -> AiUsageData:
        now = time.time()
        with self._lock:
            cur = AiUsageData(
                chatgpt_plan=self._data.chatgpt_plan,
                chatgpt_5h=self._data.chatgpt_5h,
                chatgpt_weekly=self._data.chatgpt_weekly,
                chatgpt_today_tokens=self._data.chatgpt_today_tokens,
                chatgpt_session_tokens=self._data.chatgpt_session_tokens,
                chatgpt_status=self._data.chatgpt_status,
                gemini_5h=self._data.gemini_5h,
                gemini_weekly=self._data.gemini_weekly,
                gemini_3p_5h=self._data.gemini_3p_5h,
                gemini_3p_weekly=self._data.gemini_3p_weekly,
                gemini_today_tokens=self._data.gemini_today_tokens,
                gemini_status=self._data.gemini_status,
                combined_today_tokens=self._data.combined_today_tokens,
                updated_at=now,
            )

        self._poll_codex(cur, now)
        self._poll_gemini(cur, now)
        cur.gemini_today_tokens = self._poll_gemini_today_tokens()
        cur.combined_today_tokens = max(0, int(cur.chatgpt_today_tokens)) + max(0, int(cur.gemini_today_tokens))

        with self._lock:
            self._data = cur
        return cur

    def _poll_codex(self, out: AiUsageData, now: float) -> None:
        try:
            root = self.codex_sessions_dir
            if not root.exists():
                out.chatgpt_status = "no sessions dir"
                return

            files = sorted(
                root.rglob("*.jsonl"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if not files:
                out.chatgpt_status = "no sessions"
                return

            # Sum today's total tokens across today's YYYY/MM/DD session folder (local & UTC)
            today_local = datetime.now()
            today_utc = datetime.now(timezone.utc)
            today_dirs = {
                root / f"{today_local.year:04d}" / f"{today_local.month:02d}" / f"{today_local.day:02d}",
                root / f"{today_utc.year:04d}" / f"{today_utc.month:02d}" / f"{today_utc.day:02d}",
            }
            seen_files: set[Path] = set()
            today_tokens = 0
            for d in today_dirs:
                if d.exists():
                    for jf in d.glob("*.jsonl"):
                        if jf in seen_files:
                            continue
                        seen_files.add(jf)
                        today_tokens += self._max_session_tokens(jf)
            out.chatgpt_today_tokens = today_tokens

            # Search newest 15 sessions for the most recent codex rate_limits payload
            found_rl = None
            latest_session_tokens = 0
            for idx, jf in enumerate(files[:15]):
                rl, sess_tok = self._extract_latest_codex_state(jf)
                if idx == 0:
                    latest_session_tokens = sess_tok
                if rl is not None and found_rl is None:
                    found_rl = rl
                    if idx > 0 and latest_session_tokens == 0:
                        latest_session_tokens = sess_tok
                if found_rl is not None and idx >= 0:
                    break

            out.chatgpt_session_tokens = latest_session_tokens
            if found_rl is None:
                out.chatgpt_status = "no rate_limits"
                return

            plan = str(found_rl.get("plan_type") or "plus").capitalize()
            out.chatgpt_plan = plan

            def _to_window(label: str, raw: dict | None) -> QuotaWindow:
                if not isinstance(raw, dict):
                    return QuotaWindow(label=label, remaining_pct=100.0, used_pct=0.0, reset_text="--")
                used = float(raw.get("used_percent") or 0.0)
                resets_at = raw.get("resets_at")
                resets_f = float(resets_at) if resets_at is not None else None
                if resets_f is not None and now >= resets_f:
                    # Window already reset since last recorded session event!
                    return QuotaWindow(
                        label=label,
                        remaining_pct=100.0,
                        used_pct=0.0,
                        resets_at=resets_f,
                        reset_text="Ready",
                    )
                used = max(0.0, min(100.0, used))
                rem = max(0.0, min(100.0, 100.0 - used))
                return QuotaWindow(
                    label=label,
                    remaining_pct=rem,
                    used_pct=used,
                    resets_at=resets_f,
                    reset_text=_format_countdown(resets_f, now),
                )

            out.chatgpt_5h = _to_window("5H", found_rl.get("primary"))
            out.chatgpt_weekly = _to_window("7D", found_rl.get("secondary"))
            out.chatgpt_status = "ok"
        except Exception as exc:
            log.warning("Codex usage parse failed: %s", exc)
            out.chatgpt_status = f"error: {type(exc).__name__}"

    def _max_session_tokens(self, path: Path) -> int:
        best = 0
        try:
            with path.open("r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    if '"total_token_usage"' not in line:
                        continue
                    try:
                        obj = json.loads(line)
                        info = (obj.get("payload") or {}).get("info") or {}
                        tot = (info.get("total_token_usage") or {}).get("total_tokens")
                        if isinstance(tot, (int, float)) and tot > best:
                            best = int(tot)
                    except json.JSONDecodeError:
                        continue
        except OSError:
            pass
        return best

    def _extract_latest_codex_state(self, path: Path) -> tuple[dict | None, int]:
        latest_rl = None
        best_tokens = 0
        try:
            # Read backwards in chunks if large, or scan lines safely
            size = path.stat().st_size
            read_from = max(0, size - 512_000)
            with path.open("r", encoding="utf-8", errors="ignore") as f:
                if read_from > 0:
                    f.seek(read_from)
                    f.readline()  # discard partial line
                for line in f:
                    if '"token_count"' not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    payload = obj.get("payload") or {}
                    if payload.get("type") != "token_count":
                        continue
                    info = payload.get("info") or {}
                    tot = (info.get("total_token_usage") or {}).get("total_tokens")
                    if isinstance(tot, (int, float)) and tot > best_tokens:
                        best_tokens = int(tot)
                    rl = payload.get("rate_limits")
                    if isinstance(rl, dict):
                        lid = rl.get("limit_id")
                        if lid == "codex" or (rl.get("primary") or rl.get("secondary")):
                            latest_rl = rl
        except OSError:
            pass
        return latest_rl, best_tokens

    def _poll_gemini(self, out: AiUsageData, now: float) -> None:
        try:
            if not Path(self.agy_cli_path).exists():
                out.gemini_status = "agy missing"
                return
            creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            proc = subprocess.run(
                [self.agy_cli_path, "usage", "--json"],
                capture_output=True,
                text=True,
                timeout=15,
                creationflags=creation_flags,
            )
            if proc.returncode != 0 or not proc.stdout.strip():
                out.gemini_status = f"cli rc={proc.returncode}"
                return

            payload = json.loads(proc.stdout)
            groups = ((payload.get("command") or {}).get("data") or {}).get("groups") or []
            for grp in groups:
                gname = str(grp.get("name", "")).lower()
                buckets = grp.get("buckets") or []
                for b in buckets:
                    bid = str(b.get("id", "")).lower()
                    rem_frac = b.get("remaining_fraction")
                    rem_pct = max(0.0, min(100.0, float(rem_frac) * 100.0)) if rem_frac is not None else 0.0
                    used_pct = max(0.0, min(100.0, 100.0 - rem_pct))
                    resets_at = _parse_iso_ts(b.get("reset_time"))
                    qw = QuotaWindow(
                        label=bid,
                        remaining_pct=rem_pct,
                        used_pct=used_pct,
                        resets_at=resets_at,
                        reset_text=_format_countdown(resets_at, now),
                    )
                    if "gemini" in gname and "5h" in bid:
                        qw.label = "5H"
                        out.gemini_5h = qw
                    elif "gemini" in gname and "weekly" in bid:
                        qw.label = "7D"
                        out.gemini_weekly = qw
                    elif ("claude" in gname or "3p" in bid) and "5h" in bid:
                        qw.label = "3P 5H"
                        out.gemini_3p_5h = qw
                    elif ("claude" in gname or "3p" in bid) and "weekly" in bid:
                        qw.label = "3P 7D"
                        out.gemini_3p_weekly = qw
            out.gemini_status = "ok"
        except Exception as exc:
            log.warning("Gemini quota poll failed: %s", exc)
            out.gemini_status = f"error: {type(exc).__name__}"

    def _poll_gemini_today_tokens(self) -> int:
        """Sum today's Gemini tokens (input + cache_read + output) from Antigravity transcripts."""
        try:
            today_local = datetime.now().date()
            cutoff = time.time() - 172800.0  # skip files untouched for >48h
            roots = (
                Path.home() / ".gemini" / "antigravity" / "brain",
                Path.home() / ".gemini" / "antigravity-cli" / "brain",
            )
            best_by_step: dict[tuple[str, int], int] = {}
            for root in roots:
                if not root.exists():
                    continue
                for tf in root.glob("*/.system_generated/logs/transcript.jsonl"):
                    try:
                        if tf.stat().st_mtime < cutoff:
                            continue
                    except OSError:
                        continue
                    conv_id = tf.parent.parent.parent.name
                    try:
                        with tf.open("r", encoding="utf-8", errors="ignore") as f:
                            for line in f:
                                if '"input_tokens"' not in line and '"output_tokens"' not in line:
                                    continue
                                try:
                                    obj = json.loads(line)
                                except json.JSONDecodeError:
                                    continue
                                model = str(obj.get("model") or "").lower()
                                if "gemini" not in model:
                                    continue
                                ts = _parse_iso_ts(obj.get("created_at"))
                                if ts is None:
                                    continue
                                if datetime.fromtimestamp(ts).date() != today_local:
                                    continue
                                step_idx = int(obj.get("step_index") or 0)
                                inp = int(obj.get("input_tokens") or 0)
                                cr = int(obj.get("cache_read_tokens") or 0)
                                out_tok = int(obj.get("output_tokens") or 0)
                                total = max(0, inp) + max(0, cr) + max(0, out_tok)
                                key = (conv_id, step_idx)
                                if total > best_by_step.get(key, -1):
                                    best_by_step[key] = total
                    except OSError:
                        continue
            return sum(best_by_step.values())
        except Exception as exc:
            log.warning("Gemini transcript token scan failed: %s", exc)
            return 0

    def _run(self) -> None:
        while not self._stop.is_set():
            self.fetch_once()
            self._wake.wait(timeout=self.refresh_seconds)
            self._wake.clear()
