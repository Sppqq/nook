"""Мультиаккаунтинг, пул, бюджеты и уведомления о сбросе для Antigravity."""

import asyncio
import datetime as dt
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import pty
import re
import select
import shutil
import signal
import struct
import subprocess
import tempfile
import termios
import time
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from codex_pool import owned_path


MOSCOW = ZoneInfo("Europe/Moscow")
FRESH = 60
POLL = 120
FIVE_HOUR_WINDOW_MINUTES = 5 * 60
FIVE_HOUR_NOTICE_MIN_USED = 90
DAY = 86400
WEEK = 7 * DAY
WARMUP_COOLDOWN = 6 * 3600
WARMUP_MODELS = {
    "gemini/weekly": "gemini-3.8-flash-low",
    "3p/weekly": "claude-sonnet-5-5-low",
}
LOGIN_TTL = 15 * 60
DAILY_API = "https://daily-cloudcode-pa.googleapis.com/v1internal:"
FALLBACK_API = "https://cloudcode-pa.googleapis.com/v1internal:"
QUOTA_USER_AGENT = "antigravity/2.30.0"

LIMIT_ERROR = re.compile(
    r"usage[_ -]?limit|rate[_ -]?limit|429|resource_exhausted|quota(?:_|\s+)(?:exceeded|exhausted)|"
    r"model_capacity_exhausted|capacity_exhausted|hit your limit",
    re.I,
)
AUTH_ERROR = re.compile(
    r"\b401\b|unauthenticated|invalid_grant|refresh[_ -]?token|please sign in|authentication required|"
    r"not eligible|unavailable in your region|invalid model selection",
    re.I,
)
STRATEGIES = {
    "active": "Основной первым",
    "reserve": "Основной в запасе",
    "balance": "Больше остатка первым",
    "least": "Меньше остатка первым",
}
ANSI_RE = re.compile(rb"\x1b\[[0-9;?]*[a-zA-Z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
OAUTH_URL_ALLOWED = re.compile(r"^https://accounts\.google\.com/o/oauth2/auth\?[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+$")


def get_pool(core):
    registry = core.get("REG")
    mod = registry.mods.get("antigravity_pool") if registry else None
    return getattr(mod, "pool", None)


def remaining_time(seconds):
    minutes = max(1, math.ceil(seconds / 60))
    days, minutes = divmod(minutes, 1440)
    hours, minutes = divmod(minutes, 60)
    if days:
        return f"{days} д {hours} ч"
    if hours:
        return f"{hours} ч {minutes} мин"
    return f"{minutes} мин"


def msk(stamp):
    return dt.datetime.fromtimestamp(stamp, MOSCOW).strftime("%d.%m %H:%M")


def cap_left(windows, cap):
    return min((max(0.0, cap - window[0]) for window in windows.values()), default=0.0)


def parse_time(value):
    value = re.sub(r"(\.\d{6})\d+", r"\1", str(value))
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


def atomic_write_bytes(path: Path, data: bytes, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{time.time_ns()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, payload, mode=0o600):
    raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    atomic_write_bytes(path, raw, mode=mode)


def validate_token_payload(payload):
    if not isinstance(payload, dict):
        return None
    token = payload.get("token")
    if not isinstance(token, dict):
        return None
    if not any(isinstance(token.get(field), str) and token[field]
               for field in ("access_token", "refresh_token")):
        return None
    return payload


def read_token_file(path: Path):
    try:
        owned_path(path, private=True)
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return validate_token_payload(payload)


def quota_request(method, token):
    headers = {
        "Authorization": "Bearer " + token["access_token"],
        "Content-Type": "application/json",
        "User-Agent": QUOTA_USER_AGENT,
    }
    try:
        req = Request(DAILY_API + method, data=b"{}", headers=headers)
        with urlopen(req, timeout=8) as response:
            return json.load(response)
    except HTTPError as exc:
        if exc.code == 401:
            raise
        req = Request(FALLBACK_API + method, data=b"{}", headers=headers)
        with urlopen(req, timeout=8) as response:
            return json.load(response)


def fetch_email_from_userinfo(access_token):
    if not access_token:
        return ""
    try:
        req = Request(
            "https://www.googleapis.com/oauth2/v2/userinfo",
            headers={"Authorization": "Bearer " + access_token, "User-Agent": "antigravity"},
        )
        with urlopen(req, timeout=8) as response:
            data = json.load(response)
        email = (data.get("email") or "").strip()
        return email
    except Exception:
        return ""


def token_expiry_ts(payload):
    try:
        expiry = (payload.get("token") or {}).get("expiry")
        return parse_time(expiry).timestamp() if expiry else 0.0
    except Exception:
        return 0.0


def token_identity(payload):
    email = (payload.get("id_token_email") or "").strip()
    if email:
        ident = hashlib.sha256(f"email:{email.lower()}".encode()).hexdigest()[:16]
        return ident, email
    refresh = ((payload.get("token") or {}).get("refresh_token") or "").strip()
    seed = refresh or ((payload.get("token") or {}).get("access_token") or "")
    ident = hashlib.sha256(f"tok:{seed}".encode()).hexdigest()[:16]
    return ident, ""


def extract_oauth_url(raw_bytes):
    osc = re.findall(rb"\x1b\]8;;(https://accounts\.google\.com/[^\x07\x1b]+)", raw_bytes)
    for item in osc:
        candidate = item.decode("utf-8", "ignore").strip()
        if OAUTH_URL_ALLOWED.match(candidate) and "code_challenge=" in candidate:
            return candidate
    clean = ANSI_RE.sub(b"\n", raw_bytes).decode("utf-8", "ignore")
    start = clean.find("https://accounts.google.com/o/oauth2/auth")
    if start == -1:
        return None
    tail = clean[start:]
    for stop in ("─", "Copy and paste", "Click here", "After authenticating"):
        idx = tail.find(stop)
        if idx != -1:
            tail = tail[:idx]
    candidate = re.sub(r"\s+", "", tail)
    if OAUTH_URL_ALLOWED.match(candidate) and "code_challenge=" in candidate and "state=" in candidate:
        return candidate
    return None


def parse_oauth_code(text):
    raw = (text or "").strip()
    if not raw:
        return ""
    if raw.startswith(("http://", "https://")):
        qs = parse_qs(urlparse(raw).query)
        if qs.get("code"):
            return qs["code"][0].strip()
    # Accept plain code pasted from browser (e.g., 4/0A... or alphanumeric token).
    token = raw.split()[0].strip("`\"'<>")
    return token


def family_for_model(model):
    if model and any(word in str(model).lower() for word in ("claude", "gpt", "3p")):
        return "3p"
    return "gemini"


def warmup_key(account_id, window):
    # Keep existing Gemini attempts and cooldowns under their original keys.
    return account_id if window == "gemini/weekly" else f"{account_id}/{window}"


def label_for_window(key, mins):
    if mins == FIVE_HOUR_WINDOW_MINUTES or key.endswith("/5h"):
        return "5 ч"
    if mins == WEEK // 60 or key.endswith("/weekly"):
        return "неделя"
    return key.split("/", 1)[-1] or "квота"


def parse_quota_payload(raw, summary):
    """Parse cloudcode-pa quota responses into groups (UI) and windows (pool)."""
    groups = []
    windows = {}
    covered = set()

    def make_bucket(entry, forced_label=None):
        if "remainingFraction" not in entry:
            return None
        try:
            fraction = float(entry["remainingFraction"])
        except (TypeError, ValueError):
            return None
        if not math.isfinite(fraction) or not 0 <= fraction <= 1:
            return None
        window = entry.get("window")
        reset_str = entry.get("resetTime")
        reset_ts = 0.0
        if reset_str:
            try:
                reset_ts = parse_time(reset_str).timestamp()
            except Exception:
                reset_ts = 0.0
        mins = 0
        win_key = "quota"
        label = forced_label
        if window in ("5h", "5-hour"):
            mins = FIVE_HOUR_WINDOW_MINUTES
            win_key = "5h"
            label = label or "5 ч"
        elif window in ("weekly", "week"):
            mins = WEEK // 60
            win_key = "weekly"
            label = label or "неделя"
        elif reset_ts:
            delta = reset_ts - time.time()
            if 0 < delta <= 6 * 3600:
                mins = FIVE_HOUR_WINDOW_MINUTES
                win_key = "5h"
                label = label or "5 ч"
            elif 6 * 3600 < delta <= 8 * DAY:
                mins = WEEK // 60
                win_key = "weekly"
                label = label or "неделя"
        label = label or window or "квота"
        used = round(max(0.0, min(100.0, (1.0 - fraction) * 100.0)), 2)
        return {
            "label": label,
            "win_key": win_key,
            "mins": mins,
            "used": used,
            "reset": reset_str,
            "reset_ts": reset_ts,
        }

    for group in (summary or {}).get("groups", []):
        name = group.get("displayName", "")
        lower = name.lower()
        family = "gemini" if "gemini" in lower else "3p" if any(w in lower for w in ("claude", "gpt")) else None
        if not family:
            continue
        rows = []
        for entry in group.get("buckets", []):
            window = entry.get("window")
            forced = {"weekly": "неделя", "5h": "5 ч"}.get(window, window or "квота")
            b = make_bucket(entry, forced)
            if b:
                rows.append({"label": b["label"], "used": b["used"], "reset": b["reset"]})
                wkey = f"{family}/{b['win_key']}"
                if wkey in windows:
                    prev = windows[wkey]
                    if b["used"] > prev[0]:
                        windows[wkey] = (b["used"], b["mins"], b["reset_ts"], b["label"])
                else:
                    windows[wkey] = (b["used"], b["mins"], b["reset_ts"], b["label"])
        if rows:
            rows.sort(key=lambda r: (0 if r["label"] == "5 ч" else 1 if r["label"] == "неделя" else 2, r["label"]))
            covered.add(family)
            groups.append({"name": "Gemini" if family == "gemini" else "Claude / GPT", "rows": rows})

    for family, name, prefixes in (
        ("gemini", "Gemini", ("gemini-",)),
        ("3p", "Claude / GPT", ("claude-", "gpt-")),
    ):
        if family in covered:
            continue
        parsed = []
        for entry in (raw or {}).get("buckets", []):
            if not str(entry.get("modelId") or "").startswith(prefixes):
                continue
            b = make_bucket(entry)
            if b:
                parsed.append((entry.get("modelId", ""), b))
        if not parsed:
            continue
        unique = {(round(b["used"], 5), b["reset"]) for _, b in parsed}
        if len(unique) == 1:
            b = parsed[0][1]
            groups.append({"name": name, "rows": [{"label": b["label"], "used": b["used"], "reset": b["reset"]}]})
            windows[f"{family}/{b['win_key']}"] = (b["used"], b["mins"], b["reset_ts"], b["label"])
        else:
            # Distinct pools inside same family: track worst remaining in pool windows, display each in UI.
            worst = {}
            for model_id, b in parsed:
                groups.append({
                    "name": model_id,
                    "rows": [{"label": b["label"], "used": b["used"], "reset": b["reset"]}],
                })
                wkey = f"{family}/{b['win_key']}"
                prev = worst.get(wkey)
                if prev is None or b["used"] > prev[0]:
                    worst[wkey] = (b["used"], b["mins"], b["reset_ts"], b["label"])
            windows.update(worst)

    if not groups:
        raise ValueError("No quota returned")
    return {
        "at": time.time(),
        "groups": sorted(groups, key=lambda x: x["name"] != "Gemini"),
        "windows": windows,
    }


def cli_log_failure_kind(root: Path, started_wall: float):
    """Inspect recent agy cli.log lines after a failed run to detect quota/auth errors."""
    log_path = root / "cli.log"
    try:
        st = log_path.stat()
        if st.st_mtime < started_wall - 5:
            return None
        size = st.st_size
        with open(log_path, "rb") as handle:
            if size > 65536:
                handle.seek(size - 65536)
            tail = handle.read().decode("utf-8", "ignore")
    except OSError:
        return None
    if AUTH_ERROR.search(tail):
        return "auth"
    if LIMIT_ERROR.search(tail):
        return "limit"
    return None


class AgyPool:
    def __init__(self, mod, core, runtime):
        self.mod, self.core = mod, core
        self.root = Path.home() / ".gemini" / "antigravity-cli"
        self.live_token = self.root / "antigravity-oauth-token"
        self.accounts_dir = self.root / "accounts"
        self.registry_path = self.accounts_dir / "registry.json"
        self.shared = runtime
        self.store = mod.state
        self.cache = runtime["cache"]
        self.busy = runtime["busy"]
        self.cooldown = runtime["cooldown"]
        self.changed = runtime["changed"]

    def enabled(self):
        return self.store.get("enabled", False) is True

    def native(self):
        return self.enabled() and self.core["is_antigravity_model"](self.core["CFG"].get("model"))

    def model(self):
        model, effort = self.core["current_model"]()
        if self.core["is_antigravity_model"](model):
            return model, effort
        return tuple(self.store.get("last_model", ("antigravity-neon", "high")))

    def _load_registry(self):
        try:
            owned_path(self.accounts_dir, directory=True, private=True)
            owned_path(self.registry_path, private=True)
            data = json.loads(self.registry_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("accounts"), list):
                data["accounts"] = [entry for entry in data["accounts"]
                                    if isinstance(entry, dict) and isinstance(entry.get("id"), str)
                                    and re.fullmatch(r"[a-f0-9]{16}", entry["id"])]
                if not any(entry["id"] == data.get("active_account_id") for entry in data["accounts"]):
                    data["active_account_id"] = None
                return data
        except (OSError, ValueError):
            pass
        return {"active_account_id": None, "accounts": []}

    def _ensure_store(self):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        owned_path(self.root.parent, directory=True)
        owned_path(self.root, directory=True)
        self.accounts_dir.mkdir(mode=0o700, exist_ok=True)
        owned_path(self.accounts_dir, directory=True, private=True)

    def _save_registry(self, registry):
        self._ensure_store()
        atomic_write_json(self.registry_path, registry, mode=0o600)

    def _restore_binding(self):
        marker = self.accounts_dir / ".route.json"
        if not marker.exists() and not marker.is_symlink():
            return
        self._ensure_store()
        owned_path(marker, private=True)
        previous = json.loads(marker.read_text(encoding="utf-8")).get("previous")
        if not isinstance(previous, str) or not re.fullmatch(r"[a-f0-9]{16}", previous):
            raise OSError("Unknown prior Antigravity account")
        payload = read_token_file(self._token_path(previous))
        if not payload:
            raise OSError("Previous Antigravity login is missing")
        atomic_write_json(self.live_token, payload)
        marker.unlink()

    def _token_path(self, ident):
        return self.accounts_dir / f"{ident}.oauth-token.json"

    def sync_live_token(self):
        """Auto-import or refresh active account from live antigravity-oauth-token when idle."""
        if self.shared.get("active_runs", 0) > 0:
            return
        self._restore_binding()
        payload = read_token_file(self.live_token)
        if not payload:
            return
        ident, email = token_identity(payload)
        registry = self._load_registry()
        accounts = registry["accounts"]
        existing = next((a for a in accounts if a.get("id") == ident), None)
        dest = self._token_path(ident)
        changed = False
        if existing is None:
            self._ensure_store()
            atomic_write_json(dest, payload, mode=0o600)
            accounts.append({
                "id": ident,
                "email": email,
                "alias": "",
                "auth_method": payload.get("auth_method") or "consumer",
                "added_at": int(time.time()),
                "file": dest.name,
            })
            registry["active_account_id"] = ident
            changed = True
        else:
            stored = read_token_file(dest)
            if not stored or token_expiry_ts(payload) > token_expiry_ts(stored):
                atomic_write_json(dest, payload, mode=0o600)
            if email and not existing.get("email"):
                existing["email"] = email
                changed = True
            if registry.get("active_account_id") != ident:
                registry["active_account_id"] = ident
                changed = True
        if changed:
            self._save_registry(registry)

    def upsert_account(self, payload, *, make_active=False):
        payload = validate_token_payload(payload)
        if not payload:
            raise ValueError("invalid oauth token payload")
        ident, email = token_identity(payload)
        if not email:
            fetched = fetch_email_from_userinfo((payload.get("token") or {}).get("access_token"))
            if fetched:
                payload = dict(payload, id_token_email=fetched)
                ident, email = token_identity(payload)
        self._ensure_store()
        dest = self._token_path(ident)
        atomic_write_json(dest, payload, mode=0o600)
        registry = self._load_registry()
        existing = next((a for a in registry["accounts"] if a.get("id") == ident), None)
        if existing is None:
            existing = {
                "id": ident,
                "email": email,
                "alias": "",
                "auth_method": payload.get("auth_method") or "consumer",
                "added_at": int(time.time()),
                "file": dest.name,
            }
            registry["accounts"].append(existing)
        else:
            if email:
                existing["email"] = email
            existing["file"] = dest.name
            if payload.get("auth_method"):
                existing["auth_method"] = payload["auth_method"]
        if make_active or (not registry.get("active_account_id") and not self.shared["active_runs"]):
            registry["active_account_id"] = ident
            atomic_write_json(self.live_token, payload, mode=0o600)
        self._save_registry(registry)
        return self._entry_from_record(existing, registry.get("active_account_id"))

    def _entry_from_record(self, item, active_id):
        ident = item["id"]
        name = item.get("alias") or item.get("email") or f"Аккаунт {ident[:6]}"
        return {
            "id": ident,
            "name": " ".join(str(name).replace("`", "").split())[:56],
            "email": item.get("email") or "",
            "active": ident == active_id,
            "source": self._token_path(ident),
        }

    def accounts(self):
        try:
            self.sync_live_token()
        except (OSError, ValueError, AttributeError) as error:
            self.mod.log.warning("Antigravity account store unavailable (%s)", type(error).__name__)
            return []
        registry = self._load_registry()
        active_id = registry.get("active_account_id")
        entries = []
        for item in registry.get("accounts", []):
            ident = item.get("id")
            if not ident:
                continue
            entry = self._entry_from_record(item, active_id)
            if not entry["source"].is_file() and not (entry["active"] and self.live_token.is_file()):
                continue
            entries.append(entry)
        entries.sort(key=lambda item: (not item["active"], item["name"].casefold()))
        return entries

    def cap(self, account):
        caps = self.store.get("caps", {})
        value = caps.get(account["id"]) if isinstance(caps, dict) else None
        return value if type(value) is int and 0 <= value <= 100 else 100

    def _read_account_payload(self, account):
        payload = read_token_file(account["source"])
        if payload:
            return payload
        if account["active"]:
            return read_token_file(self.live_token)
        return None

    def _refresh_token_sync(self, account):
        """Refresh a single account OAuth token using agy models in an isolated temp HOME."""
        payload = self._read_account_payload(account)
        if not payload:
            raise OSError("saved Antigravity login is missing")
        agy_bin = self.core.get("AGY_BIN") or shutil.which("agy") or os.path.expanduser("~/.local/bin/agy")
        with tempfile.TemporaryDirectory(prefix="domovoy-agy-refresh-") as tmp:
            cli_dir = Path(tmp) / ".gemini" / "antigravity-cli"
            cli_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
            stage_token = cli_dir / "antigravity-oauth-token"
            atomic_write_json(stage_token, payload, mode=0o600)
            env = {
                key: os.environ[key]
                for key in ("PATH", "LANG", "LC_ALL", "SSL_CERT_FILE", "SSL_CERT_DIR", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY")
                if key in os.environ
            }
            env["HOME"] = tmp
            env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
            subprocess.run(
                [agy_bin, "models"],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=25,
                check=True,
            )
            refreshed = read_token_file(stage_token)
            if not refreshed:
                raise RuntimeError("refreshed token missing")
            if account["email"] and not refreshed.get("id_token_email"):
                refreshed["id_token_email"] = account["email"]
            if account["email"] and (refreshed.get("id_token_email") or "").lower() != account["email"].lower():
                raise RuntimeError("refreshed token email mismatch")
            atomic_write_json(account["source"], refreshed, mode=0o600)
            if self.shared.get("active_runs", 0) == 0 and account["active"]:
                live = read_token_file(self.live_token)
                if not live or (live.get("id_token_email") or "").lower() == (refreshed.get("id_token_email") or "").lower():
                    atomic_write_json(self.live_token, refreshed, mode=0o600)
            return refreshed

    def _snapshot_sync(self, account):
        payload = self._read_account_payload(account)
        if not payload:
            raise OSError("Antigravity token missing")
        token = payload["token"]
        if token_expiry_ts(payload) < time.time() + 30:
            payload = self._refresh_token_sync(account)
            token = payload["token"]
        try:
            summary = quota_request("retrieveUserQuotaSummary", token)
        except HTTPError as exc:
            if exc.code != 401:
                summary = {}
            else:
                payload = self._refresh_token_sync(account)
                token = payload["token"]
                summary = quota_request("retrieveUserQuotaSummary", token)
        except Exception:
            summary = {}
        try:
            raw = quota_request("retrieveUserQuota", token)
        except HTTPError as exc:
            if exc.code != 401:
                raw = {}
            else:
                payload = self._refresh_token_sync(account)
                token = payload["token"]
                raw = quota_request("retrieveUserQuota", token)
                try:
                    summary = quota_request("retrieveUserQuotaSummary", token)
                except Exception:
                    pass
        except Exception:
            raw = {}
        return parse_quota_payload(raw, summary)

    async def sample(self, account, *, force=False, running=False):
        ident = account["id"]
        lock = self.shared["locks"].setdefault(ident, asyncio.Lock())
        async with lock:
            current = self.cache.get(ident)
            if current and current.get("active") != account["active"]:
                current = None
            if ident in self.busy and not running:
                return current
            if not force and current and time.time() - current["at"] < FRESH:
                return current
            if self.shared["login_lock"].locked():
                return current
            if not running:
                self.busy.add(ident)
            try:
                updated = await asyncio.to_thread(self._snapshot_sync, account)
            except (OSError, RuntimeError, ValueError, TypeError, KeyError, HTTPError, subprocess.SubprocessError) as error:
                self.mod.log.info("Antigravity pool quota unavailable for %s (%s)", ident, type(error).__name__)
                if current:
                    current["stale"] = True
                return current
            finally:
                if not running:
                    self.busy.discard(ident)
                    self.changed.set()
            updated["active"] = account["active"]
            self.cache[ident] = updated
            return updated

    async def refresh(self, accounts, force=False):
        await asyncio.gather(*(self.sample(a, force=force) for a in accounts))

    def relevant(self, snap, model):
        if not snap:
            return {}
        family = family_for_model(model)
        windows = snap.get("windows") or {}
        selected = {k: v for k, v in windows.items() if k.startswith(family + "/")}
        if not selected and windows:
            return dict(windows)
        return selected

    def status(self, account, model, now):
        snap = self.cache.get(account["id"])
        if not self.cap(account):
            return "excluded", self.relevant(snap, model)
        if not snap or snap.get("active") != account["active"]:
            return "unknown", {}
        windows = self.relevant(snap, model)
        if snap.get("stale") or now - snap["at"] > 2 * POLL or not windows:
            return "unknown", windows
        invalid = any(w[2] and w[2] <= now for w in windows.values())
        if invalid:
            return "unknown", windows
        if self.cooldown.get((account["id"], model), 0) > now:
            return "cooldown", windows
        if cap_left(windows, self.cap(account)) <= 0:
            return "blocked", windows
        return "ready", windows

    def next_available(self, accounts, model, now):
        choices = []
        for account in accounts:
            status, windows = self.status(account, model, now)
            if status == "excluded":
                continue
            if status == "ready":
                return now
            cap = self.cap(account)
            hit = [w[2] for w in windows.values() if w[0] >= cap and w[2] > now]
            if status in ("blocked", "cooldown") and hit:
                choices.append(max(hit))
            elif status == "cooldown":
                choices.append(self.cooldown.get((account["id"], model), now + POLL))
            else:
                choices.append(now + POLL)
        return min(choices, default=now + POLL)

    def record(self, account, model, effort, before, after, duration):
        if not before or not after or after.get("stale") or after is before or duration < 4:
            return
        now = time.time()
        samples = self.store.setdefault("samples", [])
        rates = {}
        newer = self.relevant(after, model)
        for key, (used, mins, reset, _) in self.relevant(before, model).items():
            end = newer.get(key)
            if end and end[1] == mins and end[0] >= used:
                # Allow initial floating resetTime (when used was 0) or matching reset window.
                if not used or not reset or abs(end[2] - reset) <= 60:
                    rates[f"{key}/{mins}"] = round(end[0] - used, 3)
        if rates:
            self.store["last_model"] = [model, effort]
            samples[:] = [row for row in samples if row[0] >= now - 30 * DAY][-999:]
            samples.append([now, account["id"], model, effort, round(duration, 1), rates])
            self.mod.save()

    def estimate(self, account, model, effort, windows):
        cap = self.cap(account)
        if cap_left(windows, cap) <= 0:
            return 0
        samples = [
            row for row in self.store.get("samples", ())
            if row[0] >= time.time() - 30 * DAY and row[1:4] == [account["id"], model, effort]
        ]
        hours = []
        for key, (used, mins, _, _) in windows.items():
            label = f"{key}/{mins}"
            valid = [row for row in samples if label in row[5]]
            elapsed = sum(row[4] for row in valid)
            spent = sum(row[5][label] for row in valid)
            if len(valid) < 3 or elapsed < 180 or spent < 1:
                return None
            hours.append((cap - used) * elapsed / spent / 3600)
        return min(hours) if hours else None

    def summary(self, accounts):
        model, effort = self.model()
        now = time.time()
        remaining, unknown, resets = [], 0, []
        for account in accounts:
            status, windows = self.status(account, model, now)
            if status == "unknown" and self.cap(account):
                unknown += 1
            if status == "ready":
                hours = self.estimate(account, model, effort, windows)
                if hours is None:
                    unknown += 1
                else:
                    remaining.append(hours)
            if status not in ("excluded", "unknown"):
                resets += [(w[2], w[1], account["name"]) for w in windows.values() if w[0] > 0 and w[2] > now]
        total = sum(remaining)
        soon = min(resets, default=None)
        ready = sum(self.status(a, model, now)[0] == "ready" for a in accounts)
        count = sum(bool(self.cap(a)) for a in accounts)
        risk = None
        if soon and ready and (remaining or not unknown):
            horizon = (soon[0] - now) / 3600
            if total >= horizon:
                risk = False
            elif not unknown:
                risk = True
        return ready, count, total, unknown, soon, risk

    def short(self, accounts):
        ready, count, hours, unknown, _, _ = self.summary(accounts)
        label = f"Пул Antigravity {ready}/{count}"
        if ready and (hours or not unknown):
            label += f" · ≈ {'≥ ' if unknown else ''}{hours:.1f} ч"
        return label

    def weekly_forecast(self, accounts, model, effort, now):
        resets = []
        remaining = 0
        complete = True
        has_weekly = False
        included = [account for account in accounts if self.cap(account)]
        if not included:
            return False, None, None, None, False
        for account in included:
            snap = self.cache.get(account["id"])
            if (not snap or snap.get("stale") or snap.get("active") != account["active"]
                    or now - snap["at"] > 2 * POLL):
                complete = False
                continue
            windows = {key: w for key, w in self.relevant(snap, model).items() if w[1] == WEEK // 60}
            if not windows:
                continue
            has_weekly = True
            if any(w[2] and w[2] <= now for w in windows.values()):
                complete = False
                continue
            resets.extend((w[2], account["name"]) for w in windows.values() if w[0] > 0 and w[2] > now)
            hours = self.estimate(account, model, effort, windows)
            if hours is None:
                complete = False
            else:
                remaining += hours
        if not has_weekly:
            return False, None, None, None, False
        reset = min(resets, default=None)
        expected = None
        samples = self.store.get("samples", ())
        first = min((row[0] for row in samples), default=now)
        coverage = min(WEEK, now - first)
        if reset and coverage >= 3 * DAY:
            active_seconds = sum(row[4] for row in samples if now - WEEK <= row[0] <= now)
            expected = (active_seconds / coverage) * (reset[0] - now) / 3600
        return True, reset, remaining, expected, complete

    def render_weekly(self, accounts, model, effort, now):
        has_weekly, reset, stock, expected, complete = self.weekly_forecast(accounts, model, effort, now)
        if not has_weekly:
            return []
        e = self.core["E"]
        lines = [f"\n{e('repeat')} **Недельный лимит**"]
        if reset:
            stamp, name = reset
            lines.append(f"Сброс через **{remaining_time(stamp - now)}** · {msk(stamp)} МСК")
            lines.append(f"`{name}`")
        else:
            lines.append("Недельный лимит полный — окно ещё не начато.")
        if stock is not None and (complete or stock > 0):
            left = remaining_time(stock * 3600) if stock else "0 мин"
            prefix = "≈" if complete else "от"
            lines.append(f"Недельный запас · **{prefix} {left}** активной работы")
        if expected is not None and stock is not None:
            needed = remaining_time(expected * 3600) if expected else "0 мин"
            lines.append(f"До сброса по недавней нагрузке · **≈ {needed}**")
            if stock >= expected and (stock > 0 or complete):
                lines.append(f"{e('ok')} **Недельного запаса должно хватить.**")
                return lines
            if complete:
                lines.append(f"{e('warn')} **Стоит экономить недельный лимит.**")
                return lines
        lines.append(f"{e('info')} Пока мало данных, чтобы оценить расход до недельного сброса.")
        return lines

    def render_remaining(self, accounts, model, now):
        if not accounts:
            return []
        lines = ["**Остаток квоты по аккаунтам**"]
        for account in accounts[:20]:
            snap = self.cache.get(account["id"])
            remaining = []
            if (snap and snap.get("active") == account["active"]
                    and not snap.get("stale") and now - snap["at"] <= 2 * POLL):
                for key, (used, mins, reset, label) in sorted(
                    self.relevant(snap, model).items(),
                    key=lambda item: (item[1][1] or 999999, item[0]),
                ):
                    if not reset or reset > now:
                        left = round(max(0.0, 100.0 - used), 1)
                        piece = f"{label} — **{left:g}%**"
                        if mins == WEEK // 60 and used > 0 and reset and reset > now:
                            piece += f" ({remaining_time(reset - now)})"
                        remaining.append(piece)
            detail = " · ".join(remaining)
            role = " ★" if account["active"] else ""
            lines.append(f"`{account['name']}`{role} · " + (detail or "нет свежих данных"))
        if len(accounts) > 20:
            lines.append(f"Ещё {len(accounts) - 20} — в карточках аккаунтов.")
        return lines

    def render(self, accounts):
        e = self.core["E"]
        now = time.time()
        ready, count, hours, unknown, soon, risk = self.summary(accounts)
        title = f"{e('antigravity')} **Лимиты Antigravity**"
        if not accounts:
            return f"{title}\nСохранённых аккаунтов пока нет."
        model, effort = self.model()
        remaining = self.render_remaining(accounts, model, now)
        if not self.enabled():
            return "\n".join([title, "Пул на паузе.", "", *remaining])
        lines = [title, f"В пуле доступны **{ready} из {count}**", "", *remaining]
        if ready and (hours or not unknown):
            duration = remaining_time(hours * 3600)
            prefix = "От" if unknown else "≈"
            lines.append(f"\n{e('uptime')} **{prefix} {duration} активной работы**")
            lines.append(f"Прогноз для `{model}` · {effort}")
        elif not ready and not unknown:
            lines.append(f"\n{e('uptime')} **Нет запаса для новых задач**")
        else:
            lines.append(f"\n{e('uptime')} Собираю данные для прогноза.")
        if soon and soon[1] != WEEK // 60:
            reset, mins, name = soon
            win_lbl = self.core["win_name"](mins) if mins else "окно"
            lines.append(f"\n{e('cal')} **Ближайший сброс через {remaining_time(reset - now)}**")
            lines.append(f"{win_lbl} · {msk(reset)} МСК · `{name}`")
            if risk is True:
                lines.append(f"{e('warn')} **Стоит экономить** при непрерывной работе.")
            elif risk is False:
                lines.append(f"{e('ok')} **До сброса должно хватить** при непрерывной работе.")
            elif unknown:
                lines.append(f"{e('info')} Пока мало данных, чтобы оценить расход до сброса.")
        lines.extend(self.render_weekly(accounts, model, effort, now))
        return "\n".join(lines)

    def render_account(self, account):
        e = self.core["E"]
        model, effort = self.model()
        now = time.time()
        cap = self.cap(account)
        status, windows = self.status(account, model, now)
        labels = {
            "excluded": ("stop", "Вне пула"),
            "unknown": ("warn", "Свежих данных пока нет"),
            "cooldown": ("uptime", "Временно пропускаю"),
            "blocked": ("stop", "Сейчас недоступен"),
            "ready": ("ok", "Доступен"),
        }
        icon, description = labels[status]
        role = " · основной" if account["active"] else ""
        lines = [f"{e('antigravity')} `{account['name']}`{role}", f"{e(icon)} {description} · бюджет {cap}%"]
        if status == "ready" and self.enabled():
            estimate = self.estimate(account, model, effort, windows)
            if estimate is not None:
                lines.append(f"{e('uptime')} **≈ {remaining_time(estimate * 3600)} активной работы**")
        snap = self.cache.get(account["id"])
        if snap and snap.get("groups"):
            for group in snap["groups"]:
                lines.append(f"\n**{group['name']}**")
                for row in group["rows"]:
                    left = round(max(0.0, 100.0 - row["used"]), 1)
                    meter = self.core["bar"](left, 6)
                    lines.append(f"{row['label']} · {meter} **{left:g}% осталось**")
                    if 0 < cap < 100:
                        lines.append(f"По бюджету доступно {max(0.0, cap - row['used']):g} п.п.")
                    if row.get("reset") and row.get("used", 0) > 0:
                        try:
                            reset_ts = parse_time(row["reset"]).timestamp()
                            if reset_ts > now:
                                lines.append(f"Сброс через {remaining_time(reset_ts - now)} · {msk(reset_ts)} МСК")
                        except Exception:
                            pass
        elif snap and snap.get("stale"):
            age = max(0, int(now - snap["at"]) // 60)
            lines.append(f"\n{e('warn')} Данные {age} мин назад")
        return "\n".join(lines)

    async def switch_active(self, ident):
        """Make a saved account the primary active account on disk."""
        async with self.shared["token_lock"]:
            if self.shared.get("active_runs", 0) > 0:
                raise RuntimeError("busy")
            accounts = self.accounts()
            chosen = next((a for a in accounts if a["id"] == ident), None)
            if not chosen:
                raise KeyError("not_found")
            payload = self._read_account_payload(chosen)
            if not payload:
                raise OSError("missing_token")
            backup = None
            if self.live_token.exists():
                backup = self.live_token.with_name("antigravity-oauth-token.bak-switch-" + str(time.time_ns()))
                shutil.copy2(self.live_token, backup)
                os.chmod(backup, 0o600)
            try:
                self._ensure_store()
                atomic_write_json(self.live_token, payload, mode=0o600)
                registry = self._load_registry()
                registry["active_account_id"] = ident
                self._save_registry(registry)
                self.core["antigravity_limits"].CACHE.update(data=None, at=0.0)
                # Invalidate active flag mismatch in cache so next refresh picks up cleanly.
                for item in self.cache.values():
                    item["active"] = False
                if ident in self.cache:
                    self.cache[ident]["active"] = True
            except BaseException:
                if backup and backup.exists():
                    atomic_write_bytes(self.live_token, backup.read_bytes(), mode=0o600)
                raise
            finally:
                if backup and backup.exists():
                    try:
                        backup.unlink()
                    except OSError:
                        pass

    async def remove_account(self, ident):
        async with self.shared["token_lock"]:
            if self.shared.get("active_runs", 0) > 0:
                raise RuntimeError("busy")
            registry = self._load_registry()
            accounts = registry.get("accounts", [])
            if len(accounts) <= 1:
                raise ValueError("last_account")
            remaining = [a for a in accounts if a.get("id") != ident]
            if len(remaining) == len(accounts):
                raise KeyError("not_found")
            registry["accounts"] = remaining
            if registry.get("active_account_id") == ident:
                next_active = remaining[0]
                registry["active_account_id"] = next_active["id"]
                next_file = self._token_path(next_active["id"])
                payload = read_token_file(next_file)
                if payload:
                    atomic_write_json(self.live_token, payload, mode=0o600)
            self._save_registry(registry)
            try:
                self._token_path(ident).unlink(missing_ok=True)
            except OSError:
                pass
            self.cache.pop(ident, None)
            self.store.get("caps", {}).pop(ident, None)
            self.mod.save()
            self.core["antigravity_limits"].CACHE.update(data=None, at=0.0)

    def _cleanup_expired_login(self):
        session = self.shared.get("login_session")
        if session and session["until"] <= time.time():
            self._close_login_session(session)
            self.shared["login_session"] = None

    @staticmethod
    def _close_login_session(session):
        if not session:
            return
        proc = session.get("proc")
        if proc and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(timeout=2)
            except Exception:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except Exception:
                    pass
        master = session.get("master")
        if master is not None:
            try:
                os.close(master)
            except OSError:
                pass
            session["master"] = None
        stage = session.get("stage")
        if stage and os.path.isdir(stage):
            shutil.rmtree(stage, ignore_errors=True)

    async def warm_account(self, account, model):
        """Send one minimal non-destructive turn in an isolated HOME to start the weekly window."""
        payload = self._read_account_payload(account)
        if not payload:
            return False
        agy_bin = self.core.get("AGY_BIN") or shutil.which("agy") or os.path.expanduser("~/.local/bin/agy")
        with tempfile.TemporaryDirectory(prefix="domovoy-agy-warmup-") as tmp:
            cli_dir = Path(tmp) / ".gemini" / "antigravity-cli"
            cli_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
            stage_token = cli_dir / "antigravity-oauth-token"
            atomic_write_json(stage_token, payload, mode=0o600)
            cwd = Path(tmp) / "empty"
            cwd.mkdir(mode=0o700, exist_ok=True)
            env = {
                key: os.environ[key]
                for key in ("PATH", "LANG", "LC_ALL", "SSL_CERT_FILE", "SSL_CERT_DIR", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY")
                if key in os.environ
            }
            env["HOME"] = tmp
            env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
            proc = await asyncio.create_subprocess_exec(
                agy_bin,
                "--model", model,
                "--disable-slash-commands",
                "--output-format", "json",
                "-p", "Reply with just OK.",
                cwd=str(cwd),
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
            try:
                out, _ = await asyncio.wait_for(proc.communicate(), 45)
            except BaseException:
                if proc.returncode is None:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    await proc.communicate()
                raise
            finally:
                refreshed = read_token_file(stage_token)
                if refreshed:
                    ref_email = (refreshed.get("id_token_email") or "").lower()
                    if not account["email"] or not ref_email or ref_email == account["email"].lower():
                        stored = read_token_file(account["source"])
                        if not stored or token_expiry_ts(refreshed) > token_expiry_ts(stored):
                            try:
                                atomic_write_json(account["source"], refreshed, mode=0o600)
                            except OSError:
                                pass
            if proc.returncode != 0:
                return False
            try:
                data = json.loads(out.decode("utf-8", "ignore"))
                return data.get("status") in (None, "SUCCESS")
            except (ValueError, TypeError):
                return True

    async def warm_after_resets(self, accounts):
        login_lock = self.shared["login_lock"]
        warmups = self.store.get("weekly_warmups", {})
        for account in accounts:
            for window, model in WARMUP_MODELS.items():
                if not self.enabled() or not self.store.get("warm_weekly", False) or get_pool(self.core) is not self:
                    return
                warmup = warmups.get(warmup_key(account["id"], window))
                if warmup and warmup[1] == "pending":
                    await self.warm_window(account, window, model, warmup, login_lock)

    async def warm_window(self, account, window, model, warmup, login_lock):
        ident = account["id"]
        now = time.time()
        if warmup[0] + WEEK <= now:
            warmup[1] = "expired"
            self.mod.save()
            return
        if ident in self.busy or login_lock.locked():
            return
        status, windows = self.status(account, model, now)
        weekly = windows.get(window)
        if status != "ready" or not weekly or weekly[1] != WEEK // 60:
            return
        if weekly[0] > 0:
            warmup[1] = "already_started"
            self.mod.save()
            return
        self.busy.add(ident)
        try:
            # Persist before starting so a restart or ambiguous timeout cannot resend a turn.
            warmup[1] = "attempted"
            self.mod.save()
            ok = await self.warm_account(account, model)
            warmup[1] = "ok" if ok else "failed"
            self.mod.save()
            self.mod.log.info("Antigravity weekly warmup for %s (%s): %s", ident, window, warmup[1])
            if ok:
                await self.sample(account, force=True, running=True)
        except (OSError, asyncio.TimeoutError) as error:
            warmup[1] = "failed"
            self.mod.save()
            self.mod.log.info("Antigravity weekly warmup for %s (%s): %s", ident, window, type(error).__name__)
        finally:
            self.busy.discard(ident)
            self.changed.set()

    async def poll(self):
        async with self.shared["poll_lock"]:
            await self.poll_locked()

    async def poll_locked(self):
        self._cleanup_expired_login()
        if not self.enabled():
            return
        accounts = self.accounts()
        included = [a for a in accounts if self.cap(a)]
        if not included:
            return
        await self.refresh(included, force=True)
        if not self.enabled() or get_pool(self.core) is not self:
            return
        now = time.time()
        watched = self.store.setdefault("windows", {})
        pending = self.store.setdefault("reset_notices", {})
        warmups = self.store.setdefault("weekly_warmups", {})
        changed = False
        for account in included:
            snap = self.cache.get(account["id"])
            if not snap or snap.get("stale") or now - snap["at"] > 2 * POLL or snap.get("active") != account["active"]:
                continue
            for key, (used, mins, reset, label) in (snap.get("windows") or {}).items():
                ident = f"{account['id']}/{key}/{mins}"
                prev = watched.get(ident)
                if reset and reset <= now:
                    continue
                reset_confirmed = (
                    prev and 0 < prev[0] <= now and prev[0] != reset and prev[1] > 0
                    and (reset > now or used < prev[1])
                )
                if (key in WARMUP_MODELS and mins == WEEK // 60 and used == 0
                        and self.store.get("warm_weekly", False)):
                    group_key = warmup_key(account["id"], key)
                    previous_warmup = warmups.get(group_key)
                    unstarted = not reset or reset - now >= WEEK - 300
                    if reset_confirmed and (not previous_warmup or previous_warmup[0] < prev[0]):
                        warmups[group_key] = [prev[0], "pending"]
                        changed = True
                    elif unstarted and (not previous_warmup or (
                        previous_warmup[1] != "pending" and now - previous_warmup[0] >= WARMUP_COOLDOWN
                    )):
                        warmups[group_key] = [now, "pending"]
                        changed = True
                if prev == [reset, used]:
                    continue
                if (reset_confirmed and self.store.get("notify", False)
                        and (mins != FIVE_HOUR_WINDOW_MINUTES or prev[1] >= FIVE_HOUR_NOTICE_MIN_USED)):
                    family = "Gemini" if key.startswith("gemini/") else "Claude / GPT"
                    win_label = f"{family} · {label}"
                    pending[f"{ident}/{int(prev[0])}"] = [account["id"], win_label, max(0.0, self.cap(account) - used)]
                watched[ident] = [reset, used]
                changed = True
        if changed:
            self.mod.save()
        if pending and self.store.get("notify", False):
            batch = list(pending.items())[:15]
            names = {a["id"]: a["name"] for a in included}
            lines = [
                f"`{names[ident]}` · {label} · доступно {left:g} п.п. по бюджету"
                for _, (ident, label, left) in batch if ident in names
            ]
            title = f"{self.core['E']('bell')} **Лимиты Antigravity обновились**"
            button = self.mod.btn("Пул Antigravity", "open", icon="antigravity", style="primary")
            if not lines or await self.mod.send(title + "\n\n" + "\n".join(lines), [[button]]):
                for key, _ in batch:
                    pending.pop(key, None)
                self.mod.save()
        await self.warm_after_resets(included)

    async def _acquire_account(self, candidates, strategy):
        """Pick an account compatible with current live token binding, or return None to wait."""
        async with self.shared["token_lock"]:
            active_runs = self.shared.get("active_runs", 0)
            bound_id = self.shared.get("bound_id")
            if active_runs > 0 and bound_id:
                same = next((row for row in candidates if row[0]["id"] == bound_id), None)
                if same is None:
                    return None
                account = same[0]
                self.shared["active_runs"] = active_runs + 1
                self.busy.add(account["id"])
                return account
            account, _ = max(
                candidates,
                key=lambda row: (
                    row[0]["active"] if strategy == "active" else (not row[0]["active"]) if strategy == "reserve" else False,
                    -row[1] if strategy == "least" else row[1],
                ),
            )
            payload = self._read_account_payload(account)
            if not payload:
                raise OSError("saved Antigravity login is missing")
            self._ensure_store()
            if not account["active"]:
                previous = self._load_registry().get("active_account_id")
                if not previous or not read_token_file(self._token_path(previous)):
                    raise OSError("Previous Antigravity login is missing")
                # Recover the primary login if the process exits during a reserve run.
                atomic_write_json(self.accounts_dir / ".route.json", {"previous": previous})
            atomic_write_json(self.live_token, payload, mode=0o600)
            self.shared["bound_id"] = account["id"]
            self.shared["active_runs"] = 1
            self.busy.add(account["id"])
            return account

    async def _release_account(self, account):
        ident = account["id"]
        async with self.shared["token_lock"]:
            try:
                live = read_token_file(self.live_token)
                if live:
                    live_email = (live.get("id_token_email") or "").lower()
                    if token_identity(live)[0] == ident or (
                            account["email"] and live_email == account["email"].lower()):
                        stored = read_token_file(account["source"])
                        if not stored or token_expiry_ts(live) >= token_expiry_ts(stored):
                            atomic_write_json(account["source"], live, mode=0o600)
            finally:
                remaining = max(0, self.shared.get("active_runs", 1) - 1)
                self.shared["active_runs"] = remaining
                if remaining == 0:
                    self.shared["bound_id"] = None
                    self.busy.discard(ident)
                    try:
                        self._restore_binding()
                    finally:
                        self.changed.set()
    async def run(self, base, prompt, thread_id, images, on_step, run, timeout):
        run = run or self.core["Run"]()
        model, effort = self.model()
        deadline = time.monotonic() + timeout
        attempted = set()
        original = prompt
        while not run.cancelled and time.monotonic() < deadline:
            if not self.enabled() and not attempted:
                return await base(prompt, thread_id, images, on_step, run, deadline - time.monotonic())
            accounts = [a for a in self.accounts() if self.cap(a) and a["id"] not in attempted]
            await self.refresh(accounts)
            if run.cancelled or time.monotonic() >= deadline:
                break
            now = time.time()
            ready = []
            unknown = False
            for account in accounts:
                status, windows = self.status(account, model, now)
                if status == "ready":
                    ready.append((account, cap_left(windows, self.cap(account))))
                elif status == "unknown":
                    unknown = True
            if not ready or self.shared["login_lock"].locked():
                if self.shared["login_lock"].locked():
                    self.changed.clear()
                    try:
                        await asyncio.wait_for(self.changed.wait(), min(1, max(0.05, deadline - time.monotonic())))
                    except asyncio.TimeoutError:
                        pass
                    continue
                if unknown and not attempted:
                    return thread_id, "", "Пул Antigravity: свежие квоты не получены. Проверь экран «Аккаунты Antigravity»."
                reset = self.next_available(self.accounts(), model, now)
                hint = f" Ближайшее обновление около {msk(reset)} МСК." if reset > now + 60 else ""
                return thread_id, "", f"Antigravity usage limit: в пуле сейчас нет аккаунта с доступной квотой.{hint}"
            strategy = self.store.get("strategy", "least")
            try:
                account = await self._acquire_account(ready, strategy)
            except OSError:
                # Could not bind chosen account; wait briefly or retry after refresh.
                await asyncio.sleep(0.5)
                continue
            if account is None:
                self.changed.clear()
                try:
                    await asyncio.wait_for(self.changed.wait(), min(1, max(0.05, deadline - time.monotonic())))
                except asyncio.TimeoutError:
                    pass
                continue
            ident = account["id"]
            try:
                age = time.time() - self.cache.get(ident, {}).get("at", 0)
                before = await self.sample(account, force=age > 15, running=True)
                status, _ = self.status(account, model, time.time())
                if run.cancelled or time.monotonic() >= deadline:
                    break
                if status != "ready":
                    continue
                attempted.add(ident)
                started = time.monotonic()
                started_wall = time.time()
                returned_thread, final, error = await base(
                    prompt, thread_id, images, on_step, run, max(0.01, deadline - started),
                )
                if thread_id and returned_thread and returned_thread != thread_id:
                    run.effects_possible = True
                    return thread_id, "", "Antigravity вернул другой сеанс. Автоповтор остановлен."
                thread_id = returned_thread or thread_id
                duration = time.monotonic() - started
            finally:
                await self._release_account(account)

            if run.cancelled:
                return thread_id, final, error
            after = await self.sample(account, force=True, running=True)
            self.record(account, model, effort, before, after, duration)
            if not error:
                return thread_id, final, None

            status, _ = self.status(account, model, time.time())
            log_kind = cli_log_failure_kind(self.root, started_wall) if not final else None
            is_auth = bool(AUTH_ERROR.search(error)) or log_kind == "auth"
            is_limit = bool(LIMIT_ERROR.search(error)) or status == "blocked" or log_kind == "limit"
            if not (is_auth or is_limit):
                return thread_id, final, error
            self.cooldown[(ident, model)] = time.time() + (600 if is_auth else POLL)
            if final:
                run.effects_possible = True
            if run.effects_possible:
                return thread_id, final, error
            if thread_id:
                prompt = (
                    "[Продолжение после прерванного обращения к Antigravity.] Продолжи ту же задачу "
                    "с места остановки. Проверь уже выполненные действия и их результаты перед новыми "
                    "действиями. Не повторяй успешно выполненные команды и отправки. "
                    "Если работа закончена, дай итог.\n\nИсходное сообщение:\n" + original
                )
        return thread_id, "", "остановлено" if run.cancelled else "таймаут Antigravity"


def install_runner(core, runtime):
    if "run_antigravity" not in runtime:
        base_run = core["run_antigravity"]

        async def run_antigravity(prompt, thread_id=None, images=(), on_step=None, run=None,
                                  timeout=core["USER_TIMEOUT"]):
            pool = get_pool(core)
            if pool and pool.native():
                return await pool.run(base_run, prompt, thread_id, images, on_step, run, timeout)
            return await base_run(prompt, thread_id, images, on_step, run, timeout)

        runtime["run_antigravity"] = run_antigravity
    core["run_antigravity"] = runtime["run_antigravity"]


def install(core):
    runtime = core.get("AGY_POOL_RUNTIME")
    if runtime is not None:
        install_runner(core, runtime)
        return runtime
    base_quota_status = core["model_quota_status"]
    base_limits_note = core["limits_note"]
    runtime = {
        "cache": {},
        "busy": set(),
        "cooldown": {},
        "locks": {},
        "changed": asyncio.Event(),
        "poll_lock": asyncio.Lock(),
        "token_lock": asyncio.Lock(),
        "login_lock": asyncio.Lock(),
        "active_runs": 0,
        "bound_id": None,
        "pending": None,
        "login_session": None,
    }

    async def model_quota_status():
        pool = get_pool(core)
        if pool and pool.native():
            accounts = pool.accounts()
            await pool.refresh([a for a in accounts if pool.cap(a)])
            return "Antigravity", pool.short(accounts)
        return await base_quota_status()

    async def limits_note(engine=None, antigravity_model=None):
        pool = get_pool(core)
        if pool and pool.native() and engine in (None, "antigravity"):
            accounts = pool.accounts()
            ready, _, _, _, _, risk = pool.summary(accounts)
            if risk is True or not ready:
                tail = " · при непрерывной работе стоит экономить" if risk else ""
                return f"\n\n*{pool.short(accounts)}{tail}*"
            return ""
        return await base_limits_note(engine, antigravity_model)

    install_runner(core, runtime)
    core.update(
        AGY_POOL_RUNTIME=runtime,
        model_quota_status=model_quota_status,
        limits_note=limits_note,
    )
    return runtime


def _start_agy_oauth_pty(agy_bin):
    """Spawn agy in an isolated HOME pty, choose Google OAuth, and return (proc, master, stage, url)."""
    stage = tempfile.mkdtemp(prefix="domovoy-agy-login-")
    os.chmod(stage, 0o700)
    env = {
        key: os.environ[key]
        for key in ("PATH", "LANG", "LC_ALL", "SSL_CERT_FILE", "SSL_CERT_DIR", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY")
        if key in os.environ
    }
    env.update(
        HOME=stage,
        SSH_CONNECTION="1 2 3 4",
        TERM="xterm-256color",
        AGY_CLI_FORCE_FILE_TOKEN_STORAGE="1",
    )
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 45, 600, 0, 0))
    proc = subprocess.Popen(
        [agy_bin],
        env=env,
        stdin=slave,
        stdout=slave,
        stderr=slave,
        start_new_session=True,
        close_fds=True,
    )
    os.close(slave)
    buf = b""
    sent_enter = False
    deadline = time.time() + 18
    url = None
    try:
        while time.time() < deadline:
            if proc.poll() is not None:
                break
            rlist, _, _ = select.select([master], [], [], 0.25)
            if rlist:
                try:
                    chunk = os.read(master, 8192)
                    if not chunk:
                        break
                    buf += chunk
                except OSError:
                    break
            if not sent_enter and b"Google OAuth" in buf:
                time.sleep(0.25)
                os.write(master, b"\r")
                sent_enter = True
            if sent_enter and b"authorization code" in buf.lower():
                time.sleep(0.25)
                while select.select([master], [], [], 0.1)[0]:
                    try:
                        chunk = os.read(master, 8192)
                        if not chunk:
                            break
                        buf += chunk
                    except OSError:
                        break
                url = extract_oauth_url(buf)
                if url:
                    return proc, master, stage, url
        url = extract_oauth_url(buf)
        if url and proc.poll() is None:
            return proc, master, stage, url
    except BaseException:
        pass
    AgyPool._close_login_session({"proc": proc, "master": master, "stage": stage})
    raise RuntimeError("Не удалось получить ссылку входа Google OAuth от Antigravity CLI")


def _submit_agy_oauth_code(session, code):
    """Send authorization code into pty and wait for antigravity-oauth-token."""
    master = session["master"]
    proc = session["proc"]
    token_path = Path(session["stage"]) / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    os.write(master, (code.strip() + "\r").encode("utf-8"))
    deadline = time.time() + 30
    buf = b""
    while time.time() < deadline:
        rlist, _, _ = select.select([master], [], [], 0.3)
        if rlist:
            try:
                chunk = os.read(master, 8192)
                if chunk:
                    buf += chunk
            except OSError:
                pass
        payload = read_token_file(token_path)
        if payload and (payload.get("token") or {}).get("access_token"):
            return payload
        if proc.poll() is not None:
            break
    payload = read_token_file(token_path)
    if payload and (payload.get("token") or {}).get("access_token"):
        return payload
    clean = ANSI_RE.sub(b" ", buf).decode("utf-8", "ignore")
    if re.search(r"invalid|error|failed|expired|denied", clean, re.I):
        raise RuntimeError("Google отклонил код авторизации (возможно, он истёк или введён не полностью).")
    raise RuntimeError("Не дождался сохранения токена Antigravity. Попробуй войти заново.")


def setup(m):
    core = m.core.codex_login.__globals__
    runtime = install(core) if "run_antigravity" in core else None
    if runtime is not None:
        runtime["cache"].clear()
        previous = runtime.get("store")
        if previous is not None:
            m.state = previous
        runtime["store"] = m.state
    pool = AgyPool(m, core, runtime) if runtime is not None else None
    m.pool = pool

    async def edit_menu(ctx, text, rows):
        if "edit_menu" in core:
            return await core["edit_menu"](ctx, text, rows)
        return await ctx.edit(text, rows)

    def any_busy():
        return bool(
            runtime.get("active_runs", 0) > 0
            or any(getattr(core.get(name), "current", None) for name in ("user_lane", "bg_lane"))
        )

    async def show(ctx, *, force=False):
        accounts = pool.accounts()
        await pool.refresh(accounts, force=force)
        rows = [
            [m.btn(a["name"][:38], "account", a["id"], icon="spark" if a["active"] else "antigravity")]
            for a in accounts
        ]
        rows.append([
            m.btn("Войти в новый", "login", icon="login", style="primary"),
            m.btn("Настройки пула", "settings", icon="more"),
        ])
        rows.append([
            m.btn("Обновить", "refresh", icon="refresh"),
            core["btn"]("Лимиты", "limits", "back"),
        ])
        text = f"{core['E']('antigravity')} **Аккаунты Antigravity**"
        if accounts:
            model, _ = pool.model()
            text += "\n\n" + "\n".join(pool.render_remaining(accounts, model, time.time()))
        else:
            text += "\nСохранённых аккаунтов пока нет."
        await edit_menu(ctx, text, rows)

    @m.button("Пул Antigravity", icon="antigravity", where="mods")
    async def show_button(ctx):
        await ctx.toast("Открываю пул Antigravity")
        await show(ctx)

    @m.button("Аккаунты Antigravity", icon="antigravity", where="menu")
    async def menu_button(ctx):
        await ctx.toast("Открываю аккаунты Antigravity")
        await show(ctx)

    @m.callback("open")
    async def open_pool(ctx):
        await ctx.toast("Открываю пул Antigravity")
        await show(ctx)

    @m.callback("refresh")
    async def refresh(ctx):
        await ctx.toast("Обновляю квоты Antigravity")
        await show(ctx, force=True)

    async def show_settings(ctx):
        strategy = pool.store.get("strategy", "least")
        enabled = pool.enabled()
        notify = pool.store.get("notify", False)
        warm = pool.store.get("warm_weekly", False)
        rows = [
            [
                m.btn(f"Пул {'вкл' if enabled else 'выкл'}", "toggle", "enabled",
                      icon="antigravity", style="success" if enabled else None),
                m.btn(f"Сбросы {'вкл' if notify else 'выкл'}", "toggle", "notify",
                      icon="bell", style="success" if notify else None),
            ],
            [
                m.btn(f"Прогрев недельного лимита {'вкл' if warm else 'выкл'}", "toggle", "warm_weekly",
                      icon="spark", style="success" if warm else None),
            ],
            *[
                [m.btn(label, "strategy", key, icon="ok" if key == strategy else None,
                       style="success" if key == strategy else None)]
                for key, label in STRATEGIES.items()
            ],
            [m.btn("Аккаунты Antigravity", "open", icon="back")],
        ]
        await edit_menu(
            ctx,
            f"{core['E']('more')} **Настройки пула Antigravity**\n\n"
            f"{core['E']('repeat')} **Порядок выбора аккаунтов**\n"
            f"{STRATEGIES.get(strategy, STRATEGIES['least'])}",
            rows,
        )

    @m.callback("settings")
    async def settings(ctx):
        await show_settings(ctx)

    @m.callback("toggle")
    async def toggle(ctx):
        if ctx.arg in ("enabled", "notify", "warm_weekly"):
            pool.store[ctx.arg] = not (pool.store.get(ctx.arg, False) is True)
            if ctx.arg == "notify" and not pool.store[ctx.arg]:
                pool.store.pop("reset_notices", None)
            if ctx.arg == "warm_weekly" and not pool.store[ctx.arg]:
                for warmup in pool.store.get("weekly_warmups", {}).values():
                    if warmup[1] == "pending":
                        warmup[1] = "cancelled"
            m.save()
            if ctx.arg in ("enabled", "warm_weekly") and pool.enabled():
                task = asyncio.create_task(pool.poll())
                m.tasks.append(task)
        await show_settings(ctx)

    @m.callback("strategy")
    async def strategy(ctx):
        if ctx.arg in STRATEGIES:
            pool.store["strategy"] = ctx.arg
            m.save()
        await show_settings(ctx)

    @m.callback("account")
    async def account(ctx):
        ident, _, action = ctx.arg.partition(",")
        accounts = pool.accounts()
        chosen = next((a for a in accounts if a["id"] == ident), None)
        if not chosen:
            return await ctx.toast("Аккаунт пропал из списка")
        if action == "refresh":
            await ctx.toast("Обновляю лимиты аккаунта")
        await pool.refresh([chosen], force=action == "refresh")
        rows = [
            [
                m.btn("Обновить", "account", f"{ident},refresh", icon="refresh"),
                m.btn("Бюджет", "budget", ident, icon="shield", style="primary"),
            ],
        ]
        second_row = []
        if not chosen["active"]:
            second_row.append(m.btn("Сделать основным", "make_active", ident, icon="spark"))
        if len(accounts) > 1:
            second_row.append(m.btn("Удалить", "rm_ask", ident, icon="cross", style="danger"))
        if second_row:
            rows.append(second_row)
        rows.append([m.btn("Аккаунты Antigravity", "open", icon="back")])
        await edit_menu(ctx, pool.render_account(chosen), rows)

    @m.callback("make_active")
    async def make_active(ctx):
        ident = ctx.arg
        if runtime["login_lock"].locked():
            return await ctx.toast("Сейчас выполняется вход. Дождись его завершения.")
        if any_busy():
            return await ctx.toast("Сначала дождись завершения текущей задачи.")
        try:
            await pool.switch_active(ident)
        except RuntimeError:
            return await ctx.toast("Antigravity сейчас занят. Попробуй чуть позже.")
        except KeyError:
            return await ctx.toast("Аккаунт пропал из списка.")
        except OSError:
            return await ctx.toast("Не удалось переключить токен Antigravity.")
        await ctx.toast("Основной аккаунт переключён")
        await show(ctx)

    @m.callback("rm_ask")
    async def rm_ask(ctx):
        ident = ctx.arg
        accounts = pool.accounts()
        chosen = next((a for a in accounts if a["id"] == ident), None)
        if not chosen:
            return await ctx.toast("Аккаунт пропал из списка")
        if len(accounts) <= 1:
            return await ctx.toast("Это единственный аккаунт — сначала добавь другой.")
        rows = [
            [
                m.btn("Да, удалить", "rm_ok", ident, icon="cross", style="danger"),
                m.btn("Отмена", "account", ident, icon="back"),
            ]
        ]
        await edit_menu(
            ctx,
            f"{core['E']('warn')} **Удалить аккаунт Antigravity?**\n\n`{chosen['name']}`\n"
            "Сохранённый OAuth-токен этого аккаунта будет удалён из пула.",
            rows,
        )

    @m.callback("rm_ok")
    async def rm_ok(ctx):
        ident = ctx.arg
        if any_busy():
            return await ctx.toast("Сначала дождись завершения текущей задачи.")
        try:
            await pool.remove_account(ident)
        except ValueError:
            return await ctx.toast("Нельзя удалить последний аккаунт.")
        except RuntimeError:
            return await ctx.toast("Antigravity сейчас занят. Попробуй позже.")
        except KeyError:
            return await ctx.toast("Аккаунт уже удалён.")
        await ctx.toast("Аккаунт удалён из пула")
        await show(ctx)

    async def show_budget(ctx, ident):
        chosen = next((a for a in pool.accounts() if a["id"] == ident), None)
        if not chosen:
            return await ctx.toast("Аккаунт пропал из списка")
        limit = pool.cap(chosen)
        rows = [
            [m.btn(f"{pct}%", "cap", f"{ident},{pct}", style="success" if pct == limit else None) for pct in group]
            for group in ((0, 25, 50, 70), (80, 90, 95, 100))
        ]
        rows.append([
            m.btn("Свой %", "custom", ident, icon="more"),
            m.btn("Назад", "account", ident, icon="back"),
        ])
        await edit_menu(
            ctx,
            f"{core['E']('shield')} **Бюджет Antigravity** · `{chosen['name']}`\n\n"
            f"**Потолок {limit}%** для каждого окна этого аккаунта.\n"
            "0% убирает аккаунт из пула. Бюджет проверяю перед запуском. "
            "Уже запущенная задача может выйти за выбранный процент.",
            rows,
        )

    @m.callback("budget")
    async def budget(ctx):
        await show_budget(ctx, ctx.arg)

    def set_cap(ident, pct):
        if not any(a["id"] == ident for a in pool.accounts()) or not 0 <= pct <= 100:
            return False
        pool.store.setdefault("caps", {})[ident] = pct
        m.save()
        return True

    @m.callback("cap")
    async def cap(ctx):
        ident, _, pct = ctx.arg.partition(",")
        if pct.isdecimal() and set_cap(ident, int(pct)):
            await show_budget(ctx, ident)
        else:
            await ctx.toast("Выбери аккаунт ещё раз")

    @m.callback("custom")
    async def custom(ctx):
        runtime["pending"] = (ctx.chat, ctx.arg, time.time() + 300)
        await ctx.reply("Напиши «83%» или другое целое число от 0 до 100 в ближайшие 5 минут.")

    @m.callback("login")
    async def login(ctx):
        if runtime["login_lock"].locked():
            return await ctx.toast("Запуск входа уже выполняется.")
        existing = runtime.get("login_session")
        if existing:
            AgyPool._close_login_session(existing)
            runtime["login_session"] = None
        await ctx.toast("Готовлю ссылку входа Google…")

        async def start_flow():
            async with runtime["login_lock"]:
                agy_bin = core.get("AGY_BIN") or shutil.which("agy") or os.path.expanduser("~/.local/bin/agy")
                try:
                    proc, master, stage, url = await asyncio.to_thread(_start_agy_oauth_pty, agy_bin)
                except Exception as exc:
                    m.log.warning("Could not start Antigravity sign-in (%s)", type(exc).__name__)
                    await m.send(f"{core['E']('warn')} Не удалось открыть вход Antigravity.")
                    return
                session = {
                    "chat": ctx.chat,
                    "proc": proc,
                    "master": master,
                    "stage": stage,
                    "until": time.time() + LOGIN_TTL,
                }
                runtime["login_session"] = session
                rows = []
                ikb = core.get("InlineKeyboardButton")
                if ikb is not None:
                    rows.append([ikb(text="Открыть вход Google", url=url)])
                rows.append([m.btn("Отменить вход", "login_cancel", icon="cross")])
                text = (
                    f"{core['E']('login')} **Вход в новый аккаунт Antigravity**\n\n"
                    "1. Открой ссылку ниже и войди в нужный Google-аккаунт.\n"
                    "2. Скопируй код авторизации, который покажет браузер.\n"
                    "3. Пришли этот код следующим сообщением сюда.\n\n"
                    f"{url}\n\n"
                    "*Текущий аккаунт и работа бота не затрагиваются. Ссылка действует 15 минут.*"
                )
                await m.send(text, rows)

        task = asyncio.create_task(start_flow())
        m.tasks.append(task)

    @m.callback("login_cancel")
    async def login_cancel(ctx):
        session = runtime.get("login_session")
        if session:
            AgyPool._close_login_session(session)
            runtime["login_session"] = None
        await ctx.toast("Вход отменён")
        if ctx.cb:
            try:
                await ctx.cb.message.delete()
            except Exception:
                pass

    @m.on_text(r"^.+$")
    async def handle_text(ctx):
        now = time.time()
        # 1. Active OAuth login waiting for authorization code.
        session = runtime.get("login_session")
        if session and session["chat"] == ctx.chat:
            if session["until"] <= now:
                AgyPool._close_login_session(session)
                runtime["login_session"] = None
            else:
                text = (ctx.text or "").strip()
                if text.lower() in ("отмена", "cancel", "стоп"):
                    AgyPool._close_login_session(session)
                    runtime["login_session"] = None
                    return "Вход в Antigravity отменён."
                code = parse_oauth_code(text)
                if len(code) < 8:
                    return "Это не похоже на код авторизации Google. Пришли код из браузера или напиши «отмена»."
                # Try deleting the message containing the OAuth code from chat history.
                if ctx.msg:
                    try:
                        await ctx.msg.delete()
                    except Exception:
                        pass
                runtime["login_session"] = None
                try:
                    async with runtime["login_lock"]:
                        payload = await asyncio.to_thread(_submit_agy_oauth_code, session, code)
                        async with runtime["token_lock"]:
                            entry = await asyncio.to_thread(pool.upsert_account, payload, make_active=False)
                except Exception as exc:
                    m.log.warning("Could not finish Antigravity sign-in (%s)", type(exc).__name__)
                    return f"{core['E']('warn')} Не удалось завершить вход Antigravity."
                finally:
                    AgyPool._close_login_session(session)
                await pool.sample(entry, force=True)
                if pool.enabled() and pool.store.get("warm_weekly", False):
                    task = asyncio.create_task(pool.poll())
                    m.tasks.append(task)
                await ctx.reply(
                    f"{core['E']('ok')} Аккаунт Antigravity `{entry['name']}` добавлен в пул!",
                    [[m.btn("Аккаунты Antigravity", "open", icon="antigravity", style="primary")]],
                )
                return True

        # 2. Custom budget percentage input.
        pending = runtime.get("pending")
        if pending and pending[0] == ctx.chat and pending[2] > now:
            if re.match(r"^\s*([0-9]{1,3})\s*%?\s*$", ctx.text or ""):
                pct = int(re.search(r"[0-9]+", ctx.text).group())
                if pct > 100:
                    return "Введи целое число от 0 до 100."
                runtime["pending"] = None
                if set_cap(pending[1], pct):
                    return f"Бюджет Antigravity установлен на {pct}% для каждого окна."
                return "Аккаунт пропал из списка. Открой «Пул Antigravity»."
        return None

    @m.on_start
    @m.every(POLL)
    async def poll():
        await pool.poll()
