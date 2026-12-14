#!/usr/bin/env python3
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

T3_USERDATA_DIR = Path.home() / ".t3" / "userdata"
T3_APP_DATA_SUBDIR = "antigravity-acp"
CLI_DATA_DIR = Path.home() / ".gemini" / "antigravity-cli"

TOKEN_FILENAME = "antigravity-oauth-token"
INSTALLATION_ID_FILENAME = "installation_id"
JETSKI_STATE_FILENAME = "jetski_state.pbtxt"
IDENTITY_FILES = (TOKEN_FILENAME, INSTALLATION_ID_FILENAME, JETSKI_STATE_FILENAME)

DEFAULT_SLOT_ID = "antigravity"
DEFAULT_MAX_AGE_SECONDS = 600
AGY_TIMEOUT_SECONDS = 35
STOP_TERM_TIMEOUT_SECONDS = 3.0
STOP_KILL_TIMEOUT_SECONDS = 1.0

GROUP_SHORT_NAMES = {
    "Gemini Models": "Gemini",
    "Claude and GPT models": "Claude / GPT",
}
WINDOW_ORDER = {"5h": 0, "weekly": 1}
WINDOW_LABELS = {"5h": "5h", "weekly": "Week"}
ACCOUNT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


class AgySwapError(RuntimeError):
    pass


class ConfigError(AgySwapError):
    pass


class AmbiguousAccountError(AgySwapError):
    pass


def safe_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def is_safe_account_id(account_id: str) -> bool:
    return bool(ACCOUNT_ID_RE.match(account_id))


def config_dir() -> Path:
    override = os.environ.get("AGY_SWAP_CONFIG_DIR")
    if override:
        return Path(override)
    base = os.environ.get("XDG_CONFIG_HOME")
    root = Path(base) if base else Path.home() / ".config"
    return root / "agy-swap"


def cache_dir() -> Path:
    override = os.environ.get("AGY_SWAP_CACHE_DIR")
    if override:
        return Path(override)
    base = os.environ.get("XDG_CACHE_HOME")
    root = Path(base) if base else Path.home() / ".cache"
    return root / "agy-swap"


def config_file() -> Path:
    return config_dir() / "config.json"


def accounts_dir() -> Path:
    return config_dir() / "accounts"


def swap_lock_file() -> Path:
    return config_dir() / "swap.lock"


def usage_cache_file() -> Path:
    return cache_dir() / "usage-cache.json"


def fetch_lock_file() -> Path:
    return cache_dir() / "fetch.lock"


def usage_homes_dir() -> Path:
    return cache_dir() / "homes"


def t3_userdata_dir() -> Path:
    override = os.environ.get("AGY_SWAP_T3_DIR")
    if override:
        return Path(override)
    return T3_USERDATA_DIR


def t3_settings_path() -> Path:
    return t3_userdata_dir() / "settings.json"


def t3_providers_dir() -> Path:
    return t3_userdata_dir() / "providers" / "antigravity"


def cli_data_dir() -> Path:
    override = os.environ.get("AGY_SWAP_CLI_DIR")
    if override:
        return Path(override)
    return CLI_DATA_DIR


def provider_hash(instance_id: str) -> str:
    return hashlib.sha256(instance_id.encode("utf-8")).hexdigest()


def t3_slot_gemini_dir(slot_id: str) -> Path:
    return t3_providers_dir() / provider_hash(slot_id)


def t3_slot_app_dir(slot_id: str) -> Path:
    return t3_slot_gemini_dir(slot_id) / T3_APP_DATA_SUBDIR


def ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def atomic_write_bytes(target: Path, data: bytes, mode: int = 0o600) -> None:
    ensure_private_dir(target.parent)
    fd, temp_path = tempfile.mkstemp(prefix=f".{target.name}-", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_path, mode)
        os.replace(temp_path, target)
    except OSError:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


def atomic_write_json(target: Path, payload: dict) -> None:
    encoded = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
    atomic_write_bytes(target, encoded, mode=0o600)


def atomic_copy_file(src: Path, dst: Path, mode: int = 0o600) -> None:
    data = src.read_bytes()
    atomic_write_bytes(dst, data, mode=mode)


def default_target_mode() -> str:
    if t3_userdata_dir().is_dir():
        return "t3"
    return "cli"


def default_config() -> dict:
    return {
        "version": 1,
        "target": default_target_mode(),
        "slotId": os.environ.get("AGY_SWAP_SLOT_ID") or DEFAULT_SLOT_ID,
        "activeId": "",
        "accounts": [],
    }


def load_config(strict: bool = False) -> dict:
    path = config_file()
    if not path.exists():
        return default_config()
    if not path.is_file():
        if strict:
            raise ConfigError(f"Config path '{path}' is not a regular file")
        return default_config()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        if strict:
            raise ConfigError(f"Cannot read config file '{path}': {exc}") from exc
        return default_config()
    if not isinstance(data, dict):
        if strict:
            raise ConfigError(f"Config file '{path}' must contain a JSON object")
        return default_config()
    cfg = default_config()
    if data.get("target") in ("t3", "cli", "both"):
        cfg["target"] = data["target"]
    if isinstance(data.get("slotId"), str) and data["slotId"].strip():
        cfg["slotId"] = data["slotId"].strip()
    if isinstance(data.get("activeId"), str):
        candidate_active = data["activeId"].strip()
        cfg["activeId"] = candidate_active if is_safe_account_id(candidate_active) else ""
    raw_accounts = data.get("accounts")
    if isinstance(raw_accounts, list):
        cleaned = []
        for item in raw_accounts:
            if not isinstance(item, dict):
                continue
            acc_id = str(item.get("id") or "").strip()
            if not is_safe_account_id(acc_id):
                continue
            cleaned.append(
                {
                    "id": acc_id,
                    "name": str(item.get("name") or acc_id).strip(),
                    "email": str(item.get("email") or "").strip().lower(),
                }
            )
        cfg["accounts"] = cleaned
    return cfg


def save_config(cfg: dict) -> None:
    atomic_write_json(config_file(), cfg)


def account_dir(account_id: str) -> Path:
    if not is_safe_account_id(account_id):
        raise ValueError(f"Invalid account id: {account_id!r}")
    return accounts_dir() / account_id


def read_token_email(token_path: Path) -> str:
    try:
        data = json.loads(token_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return ""
        return str(data.get("id_token_email") or "").strip().lower()
    except (OSError, ValueError):
        return ""


def slugify(raw: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", raw.strip().lower()).strip("-")
    return cleaned or "account"


def unique_account_id(base: str, accounts: list[dict]) -> str:
    existing = {a["id"] for a in accounts}
    candidate = slugify(base)
    if candidate not in existing:
        return candidate
    suffix = 2
    while f"{candidate}-{suffix}" in existing:
        suffix += 1
    return f"{candidate}-{suffix}"


def target_dirs_for_config(cfg: dict) -> list[Path]:
    mode = cfg.get("target") or default_target_mode()
    slot_id = cfg.get("slotId") or DEFAULT_SLOT_ID
    dirs = []
    if mode in ("t3", "both"):
        dirs.append(t3_slot_app_dir(slot_id))
    if mode in ("cli", "both"):
        dirs.append(cli_data_dir())
    return dirs


def primary_target_dir(cfg: dict) -> Path:
    dirs = target_dirs_for_config(cfg)
    return dirs[0]


def detect_active_email(cfg: dict) -> str:
    for directory in target_dirs_for_config(cfg):
        email = read_token_email(directory / TOKEN_FILENAME)
        if email:
            return email
    return ""


def find_account_by_email(cfg: dict, email: str) -> dict | None:
    target = email.strip().lower()
    if not target:
        return None
    for account in cfg["accounts"]:
        if account.get("email", "").lower() == target:
            return account
    return None


def find_account(cfg: dict, query: str) -> dict | None:
    needle = query.strip().lower()
    if not needle:
        return None
    for account in cfg["accounts"]:
        if account["id"].lower() == needle:
            return account
    for account in cfg["accounts"]:
        if account["name"].lower() == needle:
            return account
    for account in cfg["accounts"]:
        if account.get("email", "").lower() == needle:
            return account
    return None


def resolve_account_query(cfg: dict, query: str) -> dict | None:
    needle = query.strip().lower()
    if not needle:
        return None
    for account in cfg["accounts"]:
        if account["id"].lower() == needle:
            return account
    name_matches = [account for account in cfg["accounts"] if account["name"].lower() == needle]
    if len(name_matches) == 1:
        return name_matches[0]
    if len(name_matches) > 1:
        ids = ", ".join(account["id"] for account in name_matches)
        raise AmbiguousAccountError(
            f"Multiple accounts match name '{query.strip()}'; specify an account id or email ({ids})"
        )
    email_matches = [account for account in cfg["accounts"] if account.get("email", "").lower() == needle]
    if len(email_matches) == 1:
        return email_matches[0]
    if len(email_matches) > 1:
        ids = ", ".join(account["id"] for account in email_matches)
        raise AmbiguousAccountError(
            f"Multiple accounts match email '{query.strip()}'; specify an account id ({ids})"
        )
    return None


def resolve_active_account(cfg: dict) -> dict | None:
    live_email = detect_active_email(cfg)
    if live_email:
        matched = find_account_by_email(cfg, live_email)
        if matched:
            return matched
    active_id = cfg.get("activeId") or ""
    if active_id:
        return find_account(cfg, active_id)
    return None


def save_back_from_dir(cfg: dict, source_dir: Path) -> str | None:
    token_path = source_dir / TOKEN_FILENAME
    if not token_path.is_file():
        return None
    live_email = read_token_email(token_path)
    if not live_email:
        return None
    account = find_account_by_email(cfg, live_email)
    if not account:
        return None
    dest = account_dir(account["id"])
    ensure_private_dir(dest)
    atomic_copy_file(token_path, dest / TOKEN_FILENAME, mode=0o600)
    for extra in (INSTALLATION_ID_FILENAME, JETSKI_STATE_FILENAME):
        src_extra = source_dir / extra
        if src_extra.is_file():
            atomic_copy_file(src_extra, dest / extra, mode=0o600)
    return account["id"]


def install_account_to_dir(account_id: str, dest_dir: Path) -> None:
    src_dir = account_dir(account_id)
    src_token = src_dir / TOKEN_FILENAME
    if not src_token.is_file():
        raise FileNotFoundError(f"Saved token missing for account '{account_id}'")
    ensure_private_dir(dest_dir)
    atomic_copy_file(src_token, dest_dir / TOKEN_FILENAME, mode=0o600)
    for extra in (INSTALLATION_ID_FILENAME, JETSKI_STATE_FILENAME):
        src_extra = src_dir / extra
        dst_extra = dest_dir / extra
        if src_extra.is_file():
            atomic_copy_file(src_extra, dst_extra, mode=0o600)
        elif dst_extra.exists():
            try:
                dst_extra.unlink()
            except OSError:
                pass


def resolve_path_str(raw: str) -> str:
    try:
        return str(Path(raw).resolve())
    except OSError:
        return os.path.normpath(raw)


def argv_matches_slot(parts: list[str], slot_gemini: str) -> bool:
    if not parts:
        return False
    binary_name = os.path.basename(parts[0])
    if binary_name != "agy" or "acp" not in parts[1:3]:
        return False
    for idx, arg in enumerate(parts):
        if arg in ("--gemini-dir", "--gemini_dir") and idx + 1 < len(parts):
            if resolve_path_str(parts[idx + 1]) == slot_gemini:
                return True
        elif arg.startswith("--gemini-dir=") or arg.startswith("--gemini_dir="):
            if resolve_path_str(arg.split("=", 1)[1]) == slot_gemini:
                return True
    return False


def ps_command_matches_slot(cmd_text: str, slot_gemini: str) -> bool:
    try:
        parts = shlex.split(cmd_text)
    except ValueError:
        parts = cmd_text.split()
    if argv_matches_slot(parts, slot_gemini):
        return True

    gemini_match = re.search(r"(?:^|\s)--gemini[-_]dir(?:=|\s+)(.+?)(?:\s+--|\s*$)", cmd_text)
    if not gemini_match:
        return False
    if resolve_path_str(gemini_match.group(1).strip()) != slot_gemini:
        return False

    prefix = cmd_text[: gemini_match.start()]
    acp_match = re.search(r"\s+acp(?:\s|$)", prefix)
    if not acp_match:
        return False
    exe_part = prefix[: acp_match.start()].strip()
    if not exe_part or re.search(r"\s/", exe_part):
        return False
    return exe_part == "agy" or exe_part.endswith("/agy")


def parse_ps_output(output: str, slot_gemini: str, my_uid: int, my_pid: int) -> list[int]:
    pids = []
    for line in output.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        fields = stripped.split(None, 2)
        if len(fields) < 3:
            continue
        try:
            pid = int(fields[0])
            uid = int(fields[1])
        except ValueError:
            continue
        if pid == my_pid or uid != my_uid:
            continue
        if ps_command_matches_slot(fields[2], slot_gemini):
            pids.append(pid)
    return sorted(pids)


def find_slot_acp_pids_via_ps(slot_gemini: str, my_uid: int, my_pid: int) -> list[int]:
    try:
        proc = subprocess.run(
            ["ps", "-axww", "-o", "pid=,uid=,args="],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    return parse_ps_output(proc.stdout, slot_gemini, my_uid, my_pid)


def find_slot_acp_pids(slot_id: str) -> list[int]:
    slot_gemini = resolve_path_str(str(t3_slot_gemini_dir(slot_id)))
    my_uid = os.getuid()
    my_pid = os.getpid()
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return find_slot_acp_pids_via_ps(slot_gemini, my_uid, my_pid)
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return find_slot_acp_pids_via_ps(slot_gemini, my_uid, my_pid)
    pids = []
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == my_pid:
            continue
        try:
            if entry.stat().st_uid != my_uid:
                continue
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if not raw:
            continue
        parts = [p.decode("utf-8", "replace") for p in raw.split(b"\0") if p]
        if argv_matches_slot(parts, slot_gemini):
            pids.append(pid)
    return sorted(pids)


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def stop_pids(pids: list[int]) -> list[int]:
    if not pids:
        return []
    signaled = []
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
            signaled.append(pid)
        except (ProcessLookupError, PermissionError):
            pass
    deadline = time.monotonic() + STOP_TERM_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        remaining = [pid for pid in signaled if pid_alive(pid)]
        if not remaining:
            return signaled
        time.sleep(0.1)
    remaining = [pid for pid in signaled if pid_alive(pid)]
    killed = []
    for pid in remaining:
        try:
            os.kill(pid, signal.SIGKILL)
            killed.append(pid)
        except (ProcessLookupError, PermissionError):
            pass
    kill_deadline = time.monotonic() + STOP_KILL_TIMEOUT_SECONDS
    while killed and time.monotonic() < kill_deadline:
        if not any(pid_alive(pid) for pid in killed):
            break
        time.sleep(0.1)
    return signaled


def read_usage_cache() -> dict | None:
    path = usage_cache_file()
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("accounts"), list):
            return data
    except (OSError, ValueError):
        return None
    return None


def write_usage_cache(payload: dict) -> None:
    try:
        atomic_write_json(usage_cache_file(), payload)
    except OSError:
        pass


def patch_usage_cache_after_config_change(cfg: dict) -> None:
    cached = read_usage_cache()
    if not cached:
        return
    active = resolve_active_account(cfg)
    active_id = active["id"] if active else cfg.get("activeId", "")
    active_email = detect_active_email(cfg) or (active["email"] if active else "")
    by_id = {item.get("id"): item for item in cached.get("accounts") or [] if isinstance(item, dict)}
    updated_accounts = []
    for acc in cfg["accounts"]:
        prev = by_id.get(acc["id"])
        if prev:
            entry = dict(prev)
            entry["name"] = acc["name"]
            entry["email"] = acc["email"]
            entry["active"] = acc["id"] == active_id
        else:
            entry = {
                "id": acc["id"],
                "name": acc["name"],
                "email": acc["email"],
                "active": acc["id"] == active_id,
                "ok": False,
                "error": "Not fetched yet",
                "groups": [],
            }
        updated_accounts.append(entry)
    cached["activeId"] = active_id
    cached["activeEmail"] = active_email
    cached["accounts"] = updated_accounts
    write_usage_cache(cached)


def with_swap_lock():
    ensure_private_dir(config_dir())
    handle = swap_lock_file().open("a+", encoding="utf-8")
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    return handle


def isolated_agy_env(home_dir: Path, allow_gui: bool = False) -> dict[str, str]:
    runtime_dir = home_dir / "run"
    tmp_dir = home_dir / "tmp"
    ensure_private_dir(runtime_dir)
    ensure_private_dir(tmp_dir)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home_dir),
        "USER": os.environ.get("USER", ""),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "TMPDIR": str(tmp_dir),
        "XDG_CONFIG_HOME": str(home_dir / ".config"),
        "XDG_DATA_HOME": str(home_dir / ".local" / "share"),
        "XDG_CACHE_HOME": str(home_dir / ".cache"),
        "XDG_STATE_HOME": str(home_dir / ".local" / "state"),
        "XDG_RUNTIME_DIR": str(runtime_dir),
    }
    passthrough_prefixes = ("LC_", "SSL_", "NODE_EXTRA_CA_CERTS")
    passthrough_keys = {
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
        "TZ",
        "LOGNAME",
        "TERM",
        "COLORTERM",
    }
    if allow_gui:
        passthrough_keys.update({"DISPLAY", "WAYLAND_DISPLAY", "BROWSER"})
    for key, value in os.environ.items():
        if key in passthrough_keys or key.startswith(passthrough_prefixes):
            env[key] = value
    return env


def parse_groups(raw_groups: object) -> list[dict]:
    if not isinstance(raw_groups, list):
        return []
    parsed = []
    for group in raw_groups:
        if not isinstance(group, dict):
            continue
        full_name = str(group.get("name") or "").strip()
        short_name = GROUP_SHORT_NAMES.get(full_name, full_name or "Models")
        raw_buckets = group.get("buckets")
        if not isinstance(raw_buckets, list):
            raw_buckets = []
        buckets = []
        for bucket in raw_buckets:
            if not isinstance(bucket, dict):
                continue
            window = str(bucket.get("window") or "").strip().lower()
            remaining_fraction = bucket.get("remaining_fraction")
            if (
                isinstance(remaining_fraction, (int, float))
                and not isinstance(remaining_fraction, bool)
                and math.isfinite(remaining_fraction)
            ):
                clamped = max(0.0, min(1.0, float(remaining_fraction)))
                remaining_pct = int(round(clamped * 100))
                used_pct = 100 - remaining_pct
            else:
                remaining_pct = -1
                used_pct = -1
            buckets.append(
                {
                    "id": str(bucket.get("id") or window),
                    "window": window,
                    "label": WINDOW_LABELS.get(window, str(bucket.get("name") or window)),
                    "remainingPct": remaining_pct,
                    "usedPct": used_pct,
                    "resetTime": str(bucket.get("reset_time") or "").strip(),
                }
            )
        buckets.sort(key=lambda b: WINDOW_ORDER.get(b["window"], 99))
        parsed.append(
            {
                "name": full_name,
                "shortName": short_name,
                "buckets": buckets,
            }
        )
    return parsed


def extract_json_payload(stdout: str) -> dict:
    text = stdout.strip()
    if not text:
        raise ValueError("Empty output from agy usage")
    try:
        parsed = json.loads(text)
    except ValueError:
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    parsed = json.loads(line)
                except ValueError:
                    continue
                if isinstance(parsed, dict):
                    return parsed
        raise
    if not isinstance(parsed, dict):
        raise ValueError("Expected JSON object from agy usage")
    return parsed


def darwin_route_output_is_online(stdout: str) -> bool:
    iface = ""
    gateway = ""
    for line in stdout.splitlines():
        stripped = line.strip()
        if stripped.startswith("gateway:"):
            gateway = stripped.split(":", 1)[1].strip()
        elif stripped.startswith("interface:"):
            iface = stripped.split(":", 1)[1].strip()
    if iface == "lo0":
        return False
    return bool(gateway or iface)


def has_darwin_default_route() -> bool:
    route_bin = shutil.which("route") or "/sbin/route"
    for cmd in ([route_bin, "-n", "get", "default"], [route_bin, "-n", "get", "-inet6", "default"]):
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3)
        except OSError:
            return True
        except subprocess.SubprocessError:
            continue
        if proc.returncode == 0 and darwin_route_output_is_online(proc.stdout):
            return True
    return False


def has_default_route() -> bool:
    if sys.platform == "darwin":
        return has_darwin_default_route()
    try:
        with open("/proc/net/route", "r", encoding="utf-8") as handle:
            next(handle, None)
            for line in handle:
                fields = line.split()
                if len(fields) < 8:
                    continue
                iface, dest, _, flags_hex, _, _, _, mask = fields[:8]
                if iface != "lo" and dest == "00000000" and mask == "00000000":
                    if int(flags_hex, 16) & 0x1:
                        return True
    except OSError:
        return True
    try:
        with open("/proc/net/ipv6_route", "r", encoding="utf-8") as handle:
            for line in handle:
                fields = line.split()
                if len(fields) < 10:
                    continue
                dest, prefix_len, _, _, _, _, _, _, flags_hex, iface = fields[:10]
                if iface != "lo" and dest == "00000000000000000000000000000000" and prefix_len == "00":
                    flags = int(flags_hex, 16)
                    if (flags & 0x1) and not (flags & 0x200000):
                        return True
    except OSError:
        pass
    return False


def has_ok_account(payload: dict | None) -> bool:
    if not payload:
        return False
    return any(acc.get("ok") for acc in payload.get("accounts") or [])


def cached_with_notice(cached: dict, notice: str, cfg: dict) -> dict:
    result = reconcile_usage_payload_with_config(cached, cfg)
    result["error"] = notice
    return result


def reconcile_usage_payload_with_config(payload: dict, cfg: dict) -> dict:
    active = resolve_active_account(cfg)
    active_id = active["id"] if active else cfg.get("activeId", "")
    active_email = detect_active_email(cfg) or (active["email"] if active else "")
    by_id = {
        item.get("id"): item
        for item in payload.get("accounts") or []
        if isinstance(item, dict) and item.get("id")
    }
    merged_accounts = []
    for acc in cfg["accounts"]:
        prev = by_id.get(acc["id"])
        if prev:
            entry = dict(prev)
            entry["name"] = acc["name"]
            entry["email"] = acc.get("email") or entry.get("email") or ""
            entry["active"] = acc["id"] == active_id
        else:
            entry = {
                "id": acc["id"],
                "name": acc["name"],
                "email": acc.get("email") or "",
                "active": acc["id"] == active_id,
                "ok": False,
                "error": "Not fetched yet",
                "groups": [],
            }
        merged_accounts.append(entry)
    result = dict(payload)
    result["activeId"] = active_id
    result["activeEmail"] = active_email
    result["accounts"] = merged_accounts
    return result


def unfetched_usage_payload(cfg: dict) -> dict:
    base = {
        "ok": True,
        "installed": True,
        "fetchedAt": 0,
        "accounts": [],
        "error": "",
    }
    return reconcile_usage_payload_with_config(base, cfg)


def source_token_for_account(cfg: dict, account: dict, is_active: bool) -> Path:
    saved_token = account_dir(account["id"]) / TOKEN_FILENAME
    if is_active:
        for directory in target_dirs_for_config(cfg):
            live_token = directory / TOKEN_FILENAME
            if live_token.is_file() and read_token_email(live_token) == account.get("email", "").lower():
                return live_token
    return saved_token


def fetch_account_usage(cfg: dict, account: dict, active_id: str, agy_binary: str) -> dict:
    acc_id = account["id"]
    is_active = acc_id == active_id
    saved_dir = account_dir(acc_id)
    token_source = source_token_for_account(cfg, account, is_active)
    result = {
        "id": acc_id,
        "name": account["name"],
        "email": account.get("email") or "",
        "active": is_active,
        "ok": False,
        "error": "",
        "groups": [],
    }
    if not token_source.is_file():
        result["error"] = "Not signed in"
        return result

    token_email = read_token_email(token_source)
    if token_email:
        result["email"] = token_email

    home_dir = usage_homes_dir() / acc_id
    cli_dir = home_dir / ".gemini" / "antigravity-cli"
    target_token = cli_dir / TOKEN_FILENAME
    try:
        ensure_private_dir(home_dir)
        ensure_private_dir(cli_dir)
        atomic_copy_file(token_source, target_token, mode=0o600)
        for extra in (INSTALLATION_ID_FILENAME, JETSKI_STATE_FILENAME):
            src_extra = saved_dir / extra
            if src_extra.is_file():
                atomic_copy_file(src_extra, cli_dir / extra, mode=0o600)
        before_bytes = target_token.read_bytes()
    except OSError as exc:
        result["error"] = f"Failed to prepare token: {exc}"
        return result

    try:
        proc = subprocess.run(
            [agy_binary, "usage", "--json"],
            env=isolated_agy_env(home_dir),
            capture_output=True,
            text=True,
            timeout=AGY_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        result["error"] = "Timed out waiting for agy usage"
        return result
    except OSError as exc:
        result["error"] = f"Failed to run agy: {exc}"
        return result

    try:
        after_bytes = target_token.read_bytes()
    except OSError:
        after_bytes = before_bytes

    if after_bytes != before_bytes or any(
        (cli_dir / extra).is_file() and not (saved_dir / extra).is_file()
        for extra in (INSTALLATION_ID_FILENAME, JETSKI_STATE_FILENAME)
    ):
        swap_lock = with_swap_lock()
        try:
            latest_cfg = load_config()
            latest_acc = find_account(latest_cfg, acc_id)
            if latest_acc and latest_acc["id"] == acc_id and saved_dir.is_dir():
                if after_bytes != before_bytes:
                    refreshed_email = read_token_email(target_token)
                    expected_email = (latest_acc.get("email") or account.get("email") or token_email).lower()
                    if refreshed_email and (not expected_email or refreshed_email == expected_email):
                        try:
                            atomic_write_bytes(saved_dir / TOKEN_FILENAME, after_bytes, mode=0o600)
                        except OSError:
                            pass
                for extra in (INSTALLATION_ID_FILENAME, JETSKI_STATE_FILENAME):
                    generated_extra = cli_dir / extra
                    saved_extra = saved_dir / extra
                    if generated_extra.is_file() and not saved_extra.is_file():
                        try:
                            atomic_copy_file(generated_extra, saved_extra, mode=0o600)
                        except OSError:
                            pass
        finally:
            swap_lock.close()

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        result["error"] = detail[-1][:140] if detail else f"agy exited with code {proc.returncode}"
        return result

    try:
        payload = extract_json_payload(proc.stdout)
    except ValueError:
        result["error"] = "Unexpected output from agy usage"
        return result

    if payload.get("status") != "SUCCESS":
        result["error"] = str(payload.get("error") or payload.get("status") or "agy usage failed")
        return result

    command_obj = payload.get("command")
    command_data = command_obj.get("data") if isinstance(command_obj, dict) else None
    raw_groups = command_data.get("groups") if isinstance(command_data, dict) else []
    result["ok"] = True
    result["groups"] = parse_groups(raw_groups)
    return result


def offline_usage_payload(cfg: dict) -> dict:
    active = resolve_active_account(cfg)
    active_id = active["id"] if active else cfg.get("activeId", "")
    active_email = detect_active_email(cfg) or (active["email"] if active else "")
    accounts = []
    for acc in cfg["accounts"]:
        is_active = acc["id"] == active_id
        token_path = source_token_for_account(cfg, acc, is_active)
        signed_in = token_path.is_file()
        accounts.append(
            {
                "id": acc["id"],
                "name": acc["name"],
                "email": acc.get("email") or (read_token_email(token_path) if signed_in else ""),
                "active": is_active,
                "ok": False,
                "error": "Waiting for network connection" if signed_in else "Not signed in",
                "groups": [],
            }
        )
    return {
        "ok": True,
        "installed": True,
        "fetchedAt": 0,
        "activeId": active_id,
        "activeEmail": active_email,
        "accounts": accounts,
        "error": "Waiting for network connection",
    }


def fetch_all_usage(cfg: dict, agy_binary: str) -> dict:
    active = resolve_active_account(cfg)
    active_id = active["id"] if active else cfg.get("activeId", "")
    active_email = detect_active_email(cfg) or (active["email"] if active else "")
    results = []
    for account in cfg["accounts"]:
        results.append(fetch_account_usage(cfg, account, active_id, agy_binary))
    return {
        "ok": True,
        "installed": True,
        "fetchedAt": int(time.time()),
        "activeId": active_id,
        "activeEmail": active_email,
        "accounts": results,
        "error": "",
    }


def cmd_import_t3(args: argparse.Namespace) -> int:
    lock = with_swap_lock()
    try:
        cfg = load_config(strict=True)
        settings_file = t3_settings_path()
        display_names = {}
        enabled_ids = []
        if settings_file.is_file():
            try:
                settings = json.loads(settings_file.read_text(encoding="utf-8"))
                instances = settings.get("providerInstances") if isinstance(settings, dict) else None
                if isinstance(instances, dict):
                    for inst_id, inst_cfg in instances.items():
                        if isinstance(inst_cfg, dict) and inst_cfg.get("driver") == "antigravity":
                            display_names[inst_id] = str(inst_cfg.get("displayName") or inst_id).strip()
                            if inst_cfg.get("enabled") is not False:
                                enabled_ids.append(inst_id)
            except (OSError, ValueError):
                pass

        providers_root = t3_providers_dir()
        hash_to_inst = {provider_hash(inst_id): inst_id for inst_id in display_names}
        discovered = []
        if providers_root.is_dir():
            for child in sorted(providers_root.iterdir()):
                app_dir = child / T3_APP_DATA_SUBDIR
                token_path = app_dir / TOKEN_FILENAME
                if not token_path.is_file():
                    continue
                email = read_token_email(token_path)
                if not email:
                    continue
                inst_id = hash_to_inst.get(child.name, "")
                name = display_names.get(inst_id) or email.split("@")[0]
                discovered.append((inst_id, name, email, app_dir))

        discovered.sort(key=lambda item: (0 if item[0] == DEFAULT_SLOT_ID else 1, item[1].lower(), item[2]))

        imported = []
        updated = []
        for inst_id, name, email, app_dir in discovered:
            existing = find_account_by_email(cfg, email)
            if existing:
                acc_id = existing["id"]
                dest = account_dir(acc_id)
                ensure_private_dir(dest)
                atomic_copy_file(app_dir / TOKEN_FILENAME, dest / TOKEN_FILENAME, mode=0o600)
                for extra in (INSTALLATION_ID_FILENAME, JETSKI_STATE_FILENAME):
                    src_extra = app_dir / extra
                    if src_extra.is_file():
                        atomic_copy_file(src_extra, dest / extra, mode=0o600)
                updated.append({"id": acc_id, "name": existing["name"], "email": email, "source": inst_id})
            else:
                acc_id = unique_account_id(name, cfg["accounts"])
                dest = account_dir(acc_id)
                ensure_private_dir(dest)
                atomic_copy_file(app_dir / TOKEN_FILENAME, dest / TOKEN_FILENAME, mode=0o600)
                for extra in (INSTALLATION_ID_FILENAME, JETSKI_STATE_FILENAME):
                    src_extra = app_dir / extra
                    if src_extra.is_file():
                        atomic_copy_file(src_extra, dest / extra, mode=0o600)
                cfg["accounts"].append({"id": acc_id, "name": name, "email": email})
                imported.append({"id": acc_id, "name": name, "email": email, "source": inst_id})

        active = resolve_active_account(cfg)
        if active:
            cfg["activeId"] = active["id"]
        elif cfg["accounts"] and not cfg.get("activeId"):
            cfg["activeId"] = cfg["accounts"][0]["id"]

        save_config(cfg)
        patch_usage_cache_after_config_change(cfg)

        result = {
            "ok": True,
            "imported": imported,
            "updated": updated,
            "total": len(cfg["accounts"]),
            "activeId": cfg["activeId"],
            "enabledSlots": enabled_ids,
        }
        if args.json:
            print(json.dumps(result))
        else:
            print(f"Imported {len(imported)} new account(s), updated {len(updated)}. Total: {len(cfg['accounts'])}.")
            for acc in cfg["accounts"]:
                marker = "*" if acc["id"] == cfg["activeId"] else " "
                print(f" {marker} {acc['id']} ({acc['name']}) <{acc['email']}>")
        return 0
    finally:
        lock.close()


def cmd_list(args: argparse.Namespace) -> int:
    cfg = load_config(strict=True)
    active = resolve_active_account(cfg)
    active_id = active["id"] if active else cfg.get("activeId", "")
    active_email = detect_active_email(cfg) or (active["email"] if active else "")
    cached = read_usage_cache()
    cached_by_id = {}
    if cached:
        for item in cached.get("accounts") or []:
            if isinstance(item, dict) and item.get("id"):
                cached_by_id[item["id"]] = item

    rows = []
    for acc in cfg["accounts"]:
        entry = {
            "id": acc["id"],
            "name": acc["name"],
            "email": acc["email"],
            "active": acc["id"] == active_id,
        }
        cached_item = cached_by_id.get(acc["id"])
        if cached_item:
            entry["ok"] = bool(cached_item.get("ok"))
            entry["error"] = str(cached_item.get("error") or "")
            entry["groups"] = cached_item.get("groups") or []
        rows.append(entry)

    payload = {
        "ok": True,
        "target": cfg["target"],
        "slotId": cfg["slotId"],
        "activeId": active_id,
        "activeEmail": active_email,
        "fetchedAt": safe_int(cached.get("fetchedAt"), 0) if cached else 0,
        "accounts": rows,
    }
    if args.json:
        print(json.dumps(payload))
    else:
        if not rows:
            print("No saved accounts. Run 'agy-swap import-t3' or 'agy-swap add'.")
            return 0
        for row in rows:
            marker = "*" if row["active"] else " "
            print(f" {marker} {row['id']}  {row['name']}  <{row['email']}>")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config(strict=True)
    active = resolve_active_account(cfg)
    active_email = detect_active_email(cfg)
    running_pids = find_slot_acp_pids(cfg["slotId"]) if cfg["target"] in ("t3", "both") else []
    payload = {
        "ok": True,
        "target": cfg["target"],
        "slotId": cfg["slotId"],
        "targetDirs": [str(p) for p in target_dirs_for_config(cfg)],
        "activeId": active["id"] if active else "",
        "activeName": active["name"] if active else "",
        "activeEmail": active_email,
        "accountCount": len(cfg["accounts"]),
        "runningAcpPids": running_pids,
    }
    if args.json:
        print(json.dumps(payload))
    else:
        print(f"Target: {payload['target']} (slot: {payload['slotId']})")
        print(f"Active: {payload['activeName'] or payload['activeId'] or 'none'} <{payload['activeEmail'] or 'not signed in'}>")
        print(f"Saved accounts: {payload['accountCount']}")
        print(f"Running agy acp processes: {len(running_pids)}")
    return 0


def cmd_switch(args: argparse.Namespace) -> int:
    lock = with_swap_lock()
    try:
        cfg = load_config(strict=True)
        target_acc = resolve_account_query(cfg, args.account)
        if not target_acc:
            payload = {"ok": False, "switched": False, "error": f"Account '{args.account}' not found"}
            if args.json:
                print(json.dumps(payload))
            else:
                print(payload["error"], file=sys.stderr)
            return 1

        target_token = account_dir(target_acc["id"]) / TOKEN_FILENAME
        if not target_token.is_file():
            payload = {"ok": False, "switched": False, "error": f"Saved token missing for '{target_acc['id']}'"}
            if args.json:
                print(json.dumps(payload))
            else:
                print(payload["error"], file=sys.stderr)
            return 1

        target_token_email = read_token_email(target_token)
        expected_email = target_acc.get("email", "").lower()
        if expected_email and target_token_email != expected_email:
            detail = (
                f"Saved token email '{target_token_email}' does not match '{expected_email}'"
                if target_token_email
                else f"Saved token for '{target_acc['id']}' is unreadable or missing id_token_email"
            )
            payload = {
                "ok": False,
                "switched": False,
                "error": detail,
            }
            if args.json:
                print(json.dumps(payload))
            else:
                print(payload["error"], file=sys.stderr)
            return 1

        previous_acc = resolve_active_account(cfg)
        targets = target_dirs_for_config(cfg)
        all_targets_match = bool(targets) and bool(target_token_email) and all(
            read_token_email(directory / TOKEN_FILENAME) == target_token_email
            for directory in targets
        )
        if previous_acc and previous_acc["id"] == target_acc["id"] and all_targets_match:
            cfg["activeId"] = target_acc["id"]
            save_config(cfg)
            patch_usage_cache_after_config_change(cfg)
            payload = {
                "ok": True,
                "switched": False,
                "reason": "Already active",
                "from": previous_acc,
                "to": target_acc,
                "stoppedPids": [],
            }
            if args.json:
                print(json.dumps(payload))
            else:
                print(f"Already using {target_acc['name']} <{target_acc['email']}>.")
            return 0

        for directory in targets:
            save_back_from_dir(cfg, directory)

        stopped_pids = []
        if not args.no_stop and cfg["target"] in ("t3", "both"):
            running_pids = find_slot_acp_pids(cfg["slotId"])
            stopped_pids = stop_pids(running_pids)

        for directory in targets:
            save_back_from_dir(cfg, directory)

        installed_dirs = []
        try:
            for directory in targets:
                install_account_to_dir(target_acc["id"], directory)
                installed_dirs.append(directory)
        except OSError:
            if previous_acc and (account_dir(previous_acc["id"]) / TOKEN_FILENAME).is_file():
                for directory in installed_dirs:
                    try:
                        install_account_to_dir(previous_acc["id"], directory)
                    except OSError:
                        pass
            raise

        cfg["activeId"] = target_acc["id"]
        save_config(cfg)
        patch_usage_cache_after_config_change(cfg)

        payload = {
            "ok": True,
            "switched": True,
            "from": previous_acc,
            "to": target_acc,
            "stoppedPids": stopped_pids,
        }
        if args.json:
            print(json.dumps(payload))
        else:
            stopped_note = f" (stopped {len(stopped_pids)} active session(s))" if stopped_pids else ""
            print(f"Switched to {target_acc['name']} <{target_acc['email']}>{stopped_note}.")
        return 0
    finally:
        lock.close()


def cmd_add(args: argparse.Namespace) -> int:
    agy_binary = shutil.which("agy")
    if not agy_binary:
        payload = {"ok": False, "error": "agy command not found in PATH"}
        if args.json:
            print(json.dumps(payload))
        else:
            print(payload["error"], file=sys.stderr)
        return 127

    load_config(strict=True)

    with tempfile.TemporaryDirectory(prefix="agy-swap-login-") as temp_home_str:
        temp_home = Path(temp_home_str)
        ensure_private_dir(temp_home)
        cli_dir = temp_home / ".gemini" / "antigravity-cli"
        ensure_private_dir(cli_dir)

        login_cmd = [agy_binary, "login"]
        if args.no_browser:
            login_cmd.append("--no-browser")

        if not args.json:
            print("Sign in to the new Antigravity account in your browser...")

        run_kwargs = {"env": isolated_agy_env(temp_home, allow_gui=True)}
        if args.json:
            run_kwargs["stdout"] = sys.stderr
        try:
            proc = subprocess.run(login_cmd, **run_kwargs)
        except OSError as exc:
            return emit_error(args, f"Failed to run agy login: {exc}", exit_code=1)
        if proc.returncode != 0:
            payload = {"ok": False, "error": f"agy login failed with code {proc.returncode}"}
            if args.json:
                print(json.dumps(payload))
            else:
                print(payload["error"], file=sys.stderr)
            return proc.returncode or 1

        token_path = cli_dir / TOKEN_FILENAME
        if not token_path.is_file():
            payload = {"ok": False, "error": "Sign-in finished without creating a token file"}
            if args.json:
                print(json.dumps(payload))
            else:
                print(payload["error"], file=sys.stderr)
            return 1

        email = read_token_email(token_path)
        if not email:
            payload = {"ok": False, "error": "Could not read id_token_email from new token"}
            if args.json:
                print(json.dumps(payload))
            else:
                print(payload["error"], file=sys.stderr)
            return 1

        lock = with_swap_lock()
        try:
            cfg = load_config(strict=True)
            existing = find_account_by_email(cfg, email)
            clean_name = (args.name or "").strip()
            if existing:
                acc = existing
                if clean_name:
                    acc["name"] = clean_name
                created = False
            else:
                display_name = clean_name or email.split("@")[0]
                acc_id = unique_account_id(display_name, cfg["accounts"])
                acc = {"id": acc_id, "name": display_name, "email": email}
                cfg["accounts"].append(acc)
                created = True

            dest = account_dir(acc["id"])
            ensure_private_dir(dest)
            atomic_copy_file(token_path, dest / TOKEN_FILENAME, mode=0o600)
            for extra in (INSTALLATION_ID_FILENAME, JETSKI_STATE_FILENAME):
                src_extra = cli_dir / extra
                if src_extra.is_file():
                    atomic_copy_file(src_extra, dest / extra, mode=0o600)

            save_config(cfg)
            patch_usage_cache_after_config_change(cfg)
        finally:
            lock.close()

    if args.activate:
        switch_args = argparse.Namespace(account=acc["id"], json=args.json, no_stop=False)
        return cmd_switch(switch_args)

    payload = {"ok": True, "created": created, "account": acc}
    if args.json:
        print(json.dumps(payload))
    else:
        verb = "Added" if created else "Updated"
        print(f"{verb} account '{acc['name']}' <{acc['email']}> (id: {acc['id']}).")
    return 0


def cmd_rename(args: argparse.Namespace) -> int:
    new_name = args.name.strip()
    if not new_name:
        payload = {"ok": False, "error": "New name cannot be empty"}
        if args.json:
            print(json.dumps(payload))
        else:
            print(payload["error"], file=sys.stderr)
        return 1

    lock = with_swap_lock()
    try:
        cfg = load_config(strict=True)
        acc = resolve_account_query(cfg, args.account)
        if not acc:
            payload = {"ok": False, "error": f"Account '{args.account}' not found"}
            if args.json:
                print(json.dumps(payload))
            else:
                print(payload["error"], file=sys.stderr)
            return 1
        acc["name"] = new_name
        save_config(cfg)
        patch_usage_cache_after_config_change(cfg)
        payload = {"ok": True, "account": acc}
        if args.json:
            print(json.dumps(payload))
        else:
            print(f"Renamed '{acc['id']}' to '{new_name}'.")
        return 0
    finally:
        lock.close()


def cmd_remove(args: argparse.Namespace) -> int:
    lock = with_swap_lock()
    try:
        cfg = load_config(strict=True)
        acc = resolve_account_query(cfg, args.account)
        if not acc:
            payload = {"ok": False, "error": f"Account '{args.account}' not found"}
            if args.json:
                print(json.dumps(payload))
            else:
                print(payload["error"], file=sys.stderr)
            return 1
        active = resolve_active_account(cfg)
        if active and active["id"] == acc["id"] and not args.force:
            payload = {"ok": False, "error": "Cannot remove the active account without --force"}
            if args.json:
                print(json.dumps(payload))
            else:
                print(payload["error"], file=sys.stderr)
            return 1
        cfg["accounts"] = [item for item in cfg["accounts"] if item["id"] != acc["id"]]
        if cfg.get("activeId") == acc["id"]:
            cfg["activeId"] = ""
        save_config(cfg)
        shutil.rmtree(account_dir(acc["id"]), ignore_errors=True)
        shutil.rmtree(usage_homes_dir() / acc["id"], ignore_errors=True)
        patch_usage_cache_after_config_change(cfg)
        payload = {"ok": True, "removed": acc}
        if args.json:
            print(json.dumps(payload))
        else:
            print(f"Removed account '{acc['name']}' <{acc['email']}>.")
        return 0
    finally:
        lock.close()


def cmd_config(args: argparse.Namespace) -> int:
    lock = with_swap_lock()
    try:
        cfg = load_config(strict=True)
        changed = False
        if args.target:
            cfg["target"] = args.target
            changed = True
        if args.slot_id is not None:
            cleaned_slot = args.slot_id.strip()
            if not cleaned_slot:
                payload = {"ok": False, "error": "Slot ID cannot be empty"}
                if args.json:
                    print(json.dumps(payload))
                else:
                    print(payload["error"], file=sys.stderr)
                return 1
            cfg["slotId"] = cleaned_slot
            changed = True
        if changed:
            save_config(cfg)
        payload = {"ok": True, "target": cfg["target"], "slotId": cfg["slotId"]}
        if args.json:
            print(json.dumps(payload))
        else:
            print(f"target={cfg['target']} slotId={cfg['slotId']}")
        return 0
    finally:
        lock.close()


def print_usage_text(payload: dict) -> None:
    accounts = payload.get("accounts") or []
    if not accounts:
        print("No saved accounts. Run 'agy-swap import-t3' or 'agy-swap add'.")
        return
    for acc in accounts:
        marker = "*" if acc.get("active") else " "
        print(f"{marker} {acc.get('name')} <{acc.get('email')}>")
        if not acc.get("ok"):
            print(f"    error: {acc.get('error') or 'unavailable'}")
            continue
        for group in acc.get("groups") or []:
            parts = []
            for bucket in group.get("buckets") or []:
                rem = bucket.get("remainingPct", -1)
                parts.append(f"{bucket.get('label')}: {rem}% left" if rem >= 0 else f"{bucket.get('label')}: --")
            print(f"    {group.get('shortName')}: {', '.join(parts)}")
    if payload.get("error"):
        print(f"Note: {payload['error']}")


def cmd_usage(args: argparse.Namespace) -> int:
    agy_binary = shutil.which("agy")
    if not agy_binary:
        payload = {
            "ok": False,
            "installed": False,
            "fetchedAt": 0,
            "activeId": "",
            "activeEmail": "",
            "accounts": [],
            "error": "agy command not found in PATH",
        }
        if args.json:
            print(json.dumps(payload))
        else:
            print(payload["error"], file=sys.stderr)
        return 127

    cfg = load_config(strict=True)
    cached = read_usage_cache()
    if args.cached_only:
        if cached:
            payload = cached_with_notice(cached, str(cached.get("error") or ""), cfg)
        else:
            payload = unfetched_usage_payload(cfg)
        if args.json:
            print(json.dumps(payload))
        else:
            print_usage_text(payload)
        return 0

    now = int(time.time())
    if not args.force and cached and now - safe_int(cached.get("fetchedAt"), 0) < max(0, args.max_age):
        payload = cached_with_notice(cached, str(cached.get("error") or ""), cfg)
        if args.json:
            print(json.dumps(payload))
        else:
            print_usage_text(payload)
        return 0

    ensure_private_dir(cache_dir())
    with fetch_lock_file().open("a+", encoding="utf-8") as lock_handle:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        cfg = load_config(strict=True)
        cached = read_usage_cache()
        now = int(time.time())
        if not args.force and cached and now - safe_int(cached.get("fetchedAt"), 0) < max(0, args.max_age):
            payload = cached_with_notice(cached, str(cached.get("error") or ""), cfg)
            if args.json:
                print(json.dumps(payload))
            else:
                print_usage_text(payload)
            return 0
        if not has_default_route():
            if has_ok_account(cached):
                payload = cached_with_notice(cached, "Offline; showing cached usage", cfg)
            else:
                payload = offline_usage_payload(cfg)
            if args.json:
                print(json.dumps(payload))
            else:
                print_usage_text(payload)
            return 0

        payload = fetch_all_usage(cfg, agy_binary)
        swap_lock = with_swap_lock()
        try:
            latest_cfg = load_config(strict=True)
            merged_payload = reconcile_usage_payload_with_config(payload, latest_cfg)
            latest_cached = read_usage_cache()
            if has_ok_account(merged_payload) or not merged_payload["accounts"]:
                write_usage_cache(merged_payload)
                output = merged_payload
            elif has_ok_account(latest_cached) and not args.force:
                output = cached_with_notice(latest_cached, "Refresh failed; showing cached usage", latest_cfg)
            else:
                output = merged_payload
        finally:
            swap_lock.close()

        if args.json:
            print(json.dumps(output))
        else:
            print_usage_text(output)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agy-swap",
        description="Manage and manually switch Antigravity accounts for T3 Code and agy CLI.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    list_parser = subparsers.add_parser("list", help="List saved accounts")
    list_parser.add_argument("--json", action="store_true")
    list_parser.set_defaults(func=cmd_list)

    status_parser = subparsers.add_parser("status", help="Show active account and slot status")
    status_parser.add_argument("--json", action="store_true")
    status_parser.set_defaults(func=cmd_status)

    switch_parser = subparsers.add_parser("switch", help="Switch the active account")
    switch_parser.add_argument("account", help="Account id, name, or email")
    switch_parser.add_argument("--no-stop", action="store_true", help="Do not stop running agy acp processes")
    switch_parser.add_argument("--json", action="store_true")
    switch_parser.set_defaults(func=cmd_switch)

    add_parser = subparsers.add_parser("add", help="Sign in to a new account via agy login and save it")
    add_parser.add_argument("name", nargs="?", default="", help="Friendly display name")
    add_parser.add_argument("--no-browser", action="store_true", help="Print sign-in URL instead of opening browser")
    add_parser.add_argument("--activate", action="store_true", help="Switch to this account after adding")
    add_parser.add_argument("--json", action="store_true")
    add_parser.set_defaults(func=cmd_add)

    import_parser = subparsers.add_parser("import-t3", help="Import existing Antigravity accounts from T3 Code")
    import_parser.add_argument("--json", action="store_true")
    import_parser.set_defaults(func=cmd_import_t3)

    rename_parser = subparsers.add_parser("rename", help="Rename a saved account")
    rename_parser.add_argument("account", help="Account id, name, or email")
    rename_parser.add_argument("name", help="New display name")
    rename_parser.add_argument("--json", action="store_true")
    rename_parser.set_defaults(func=cmd_rename)

    remove_parser = subparsers.add_parser("remove", help="Remove a saved account")
    remove_parser.add_argument("account", help="Account id, name, or email")
    remove_parser.add_argument("--force", action="store_true")
    remove_parser.add_argument("--json", action="store_true")
    remove_parser.set_defaults(func=cmd_remove)

    config_parser = subparsers.add_parser("config", help="View or update target mode and T3 slot ID")
    config_parser.add_argument("--target", choices=("t3", "cli", "both"))
    config_parser.add_argument("--slot-id")
    config_parser.add_argument("--json", action="store_true")
    config_parser.set_defaults(func=cmd_config)

    usage_parser = subparsers.add_parser("usage", help="Check quota usage for all saved accounts")
    usage_parser.add_argument("--force", action="store_true")
    usage_parser.add_argument("--cached-only", action="store_true")
    usage_parser.add_argument("--max-age", type=int, default=DEFAULT_MAX_AGE_SECONDS)
    usage_parser.add_argument("--json", action="store_true")
    usage_parser.set_defaults(func=cmd_usage)

    return parser


def emit_error(
    args: argparse.Namespace,
    message: str,
    exit_code: int = 1,
    extra: dict | None = None,
) -> int:
    payload: dict = {"ok": False}
    if extra:
        payload.update(extra)
    payload["error"] = message
    if getattr(args, "json", False):
        print(json.dumps(payload))
    else:
        print(message, file=sys.stderr)
    return exit_code


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    extra = {"switched": False} if args.command == "switch" else None
    try:
        return args.func(args)
    except KeyboardInterrupt:
        return emit_error(args, "Interrupted", exit_code=130, extra=extra)
    except (AgySwapError, OSError) as exc:
        return emit_error(args, str(exc), exit_code=1, extra=extra)


if __name__ == "__main__":
    sys.exit(main())
