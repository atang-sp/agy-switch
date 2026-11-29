#!/usr/bin/env python3
"""
gemini-switch / agy-switch
Multi-account manager & switcher for Google Antigravity CLI (agy), IDE, and Gemini.
"""

import sys
import os
import json
import base64
import argparse
import subprocess
import math
import re
import shutil
import hashlib
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib import request, parse, error

try:
    import keyring
    from keyring.backend import KeyringBackend
    from keyring.errors import PasswordDeleteError
except ImportError:
    print("\033[91m错误: 未找到 keyring 模块。请先运行 `pip install keyring`。\033[0m")
    sys.exit(1)

SERVICE_NAME = "gemini"
ACTIVE_USERNAME = "antigravity"
PROFILE_SERVICE = "gemini-accounts"

CONFIG_DIR = Path.home() / ".gemini"
OLD_ACCOUNTS_DIR = CONFIG_DIR / "accounts"
META_FILE = CONFIG_DIR / "accounts_meta.json"
PROJECTS_FILE = CONFIG_DIR / "agy-switch" / "projects.json"
PROJECT_HOMES_DIR = CONFIG_DIR / "agy-switch" / "project-homes"
CREDENTIALS_DIR = CONFIG_DIR / "agy-switch" / "credentials"
ACTIVE_TOKEN_FILE = CONFIG_DIR / "antigravity-cli" / "antigravity-oauth-token"
STANDALONE_TOKEN_FILE = CONFIG_DIR / "antigravity-cli" / "jetski-standalone-oauth-token"

# ANSI Colors
GREEN = "\033[92m"
YELLOW = "\033[93m"
CYAN = "\033[96m"
RED = "\033[91m"
BOLD = "\033[1m"
DIM = "\033[2m"
RESET = "\033[0m"

# The regular cloudcode-pa host can return an availability-style all-100 Gemini
# response for these accounts. agy uses the daily host for account quota; do not
# fall back to a different host and risk displaying misleading data.
QUOTA_URL = "https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary"
QUOTA_BUCKETS_URL = "https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuota"
OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
_OAUTH_CLIENTS = None
LOCAL_FILE_BACKEND = False


class QuotaError(Exception):
    pass


def configure_linux_session_bus():
    if sys.platform != "linux" or os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        return
    runtime_dir = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    bus = runtime_dir / "bus"
    if bus.is_socket():
        os.environ["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={parse.quote(str(bus))}"


def detect_environment() -> dict:
    """Detect current OS, WSL environment, D-Bus session, and available credential backends."""
    is_wsl = False
    try:
        if os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP"):
            is_wsl = True
        elif Path("/proc/version").is_file():
            version_text = Path("/proc/version").read_text(encoding="utf-8", errors="ignore").lower()
            if "microsoft" in version_text or "wsl" in version_text:
                is_wsl = True
    except Exception:
        pass

    dbus_addr = os.environ.get("DBUS_SESSION_BUS_ADDRESS")
    has_dbus = bool(dbus_addr)

    has_secretservice = False
    ss_error = None
    if has_dbus:
        try:
            from keyring.backends.SecretService import Keyring as SSKeyring
            ss = SSKeyring()
            ss.get_password("__probe__", "__probe__")
            has_secretservice = True
        except Exception as exc:
            ss_error = str(exc)
    else:
        ss_error = "未设置 DBUS_SESSION_BUS_ADDRESS 环境变量"

    if sys.platform == "darwin":
        active_backend = "keychain"
    elif sys.platform == "win32":
        active_backend = "winvault"
    elif has_secretservice:
        active_backend = "secretservice"
    else:
        active_backend = "file"

    return {
        "platform": sys.platform,
        "is_wsl": is_wsl,
        "has_dbus": has_dbus,
        "dbus_address": dbus_addr,
        "has_secretservice": has_secretservice,
        "secretservice_error": ss_error,
        "active_backend": active_backend,
    }


class AdaptiveKeyring(KeyringBackend):
    """Adaptive keyring backend that bridges SecretService with file fallbacks.

    - On Linux with active SecretService (native Linux or modern WSL2 with D-Bus):
      Active credentials delegate to SecretService (matching agy's go-keyring)
      while synchronizing with local token files.
    - On headless Linux, legacy WSL without D-Bus, or container environments:
      Active credentials automatically fall back to local owner-only files (0o600).
    - Saved profile credentials (gemini-accounts) are reliably persisted in
      ~/.gemini/agy-switch/credentials/{sha256(email)}.json and mirrored to
      SecretService if available.
    """
    priority = 1

    def __init__(self, env: dict | None = None):
        super().__init__()
        self._env = env if env is not None else detect_environment()
        self._ss = None
        if self._env.get("has_secretservice"):
            try:
                from keyring.backends.SecretService import Keyring as SSKeyring
                self._ss = SSKeyring()
            except Exception:
                self._ss = None

    def _profile_path(self, username: str) -> Path:
        digest = hashlib.sha256(username.encode("utf-8")).hexdigest()
        return CREDENTIALS_DIR / f"{digest}.json"

    # ---- active credential helpers ----

    def _active_get(self) -> str | None:
        if self._ss is not None:
            try:
                val = self._ss.get_password(SERVICE_NAME, ACTIVE_USERNAME)
                if val:
                    return val
            except Exception:
                pass
        for p in (ACTIVE_TOKEN_FILE, STANDALONE_TOKEN_FILE):
            try:
                if p.is_file():
                    return p.read_text(encoding="utf-8")
            except Exception:
                pass
        return None

    def _active_set(self, password: str):
        if self._ss is not None:
            attributes = {"service": SERVICE_NAME, "username": ACTIVE_USERNAME}
            label = f"Password for '{ACTIVE_USERNAME}' on '{SERVICE_NAME}'"
            collection = self._ss.get_preferred_collection()
            with closing(collection.connection):
                # agy looks up by service and username. Python keyring adds an
                # application attribute, which can create a second matching item.
                item = collection.create_item(label, attributes, password, replace=True)
                duplicates = list(collection.search_items(attributes))
                for duplicate in duplicates:
                    if duplicate.item_path != item.item_path:
                        self._ss.unlock(duplicate)
                        duplicate.delete()
        for p in (ACTIVE_TOKEN_FILE, STANDALONE_TOKEN_FILE):
            p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd, temp = tempfile.mkstemp(prefix=".credential-", dir=p.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write(password)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.chmod(temp, 0o600)
                os.replace(temp, p)
            finally:
                if os.path.exists(temp):
                    os.unlink(temp)

    def _active_delete(self):
        deleted = False
        if self._ss is not None:
            attributes = {"service": SERVICE_NAME, "username": ACTIVE_USERNAME}
            collection = self._ss.get_preferred_collection()
            with closing(collection.connection):
                for item in list(collection.search_items(attributes)):
                    self._ss.unlock(item)
                    item.delete()
                    deleted = True
        for p in (ACTIVE_TOKEN_FILE, STANDALONE_TOKEN_FILE):
            try:
                p.unlink()
                deleted = True
            except FileNotFoundError:
                pass
            except Exception:
                pass
        if not deleted:
            raise PasswordDeleteError("Credential does not exist")

    # ---- profile credential helpers ----

    def _profile_get(self, username: str) -> str | None:
        p = self._profile_path(username)
        if p.is_file():
            try:
                return p.read_text(encoding="utf-8")
            except Exception:
                pass
        if self._ss is not None:
            try:
                return self._ss.get_password(PROFILE_SERVICE, username)
            except Exception:
                pass
        return None

    def _profile_set(self, username: str, password: str):
        p = self._profile_path(username)
        p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, temp = tempfile.mkstemp(prefix=".credential-", dir=p.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(password)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temp, 0o600)
            os.replace(temp, p)
        finally:
            if os.path.exists(temp):
                os.unlink(temp)
        if self._ss is not None:
            try:
                self._ss.set_password(PROFILE_SERVICE, username, password)
            except Exception:
                pass

    def _profile_delete(self, username: str):
        deleted = False
        p = self._profile_path(username)
        try:
            p.unlink()
            deleted = True
        except FileNotFoundError:
            pass
        except Exception:
            pass
        if self._ss is not None:
            try:
                self._ss.delete_password(PROFILE_SERVICE, username)
                deleted = True
            except Exception:
                pass
        if not deleted:
            raise PasswordDeleteError("Credential does not exist")

    # ---- keyring interface ----

    def get_password(self, service: str, username: str) -> str | None:
        if service == SERVICE_NAME and username == ACTIVE_USERNAME:
            return self._active_get()
        if service == PROFILE_SERVICE:
            return self._profile_get(username)
        if self._ss is not None:
            try:
                return self._ss.get_password(service, username)
            except Exception:
                pass
        return None

    def set_password(self, service: str, username: str, password: str):
        if service == SERVICE_NAME and username == ACTIVE_USERNAME:
            self._active_set(password)
            return
        if service == PROFILE_SERVICE:
            self._profile_set(username, password)
            return
        if self._ss is not None:
            self._ss.set_password(service, username, password)

    def delete_password(self, service: str, username: str):
        if service == SERVICE_NAME and username == ACTIVE_USERNAME:
            self._active_delete()
            return
        if service == PROFILE_SERVICE:
            self._profile_delete(username)
            return
        if self._ss is not None:
            self._ss.delete_password(service, username)


def agy_binary():
    """Find the actual agy binary when a local project launcher is installed."""
    binary = os.environ.get("AGY_BIN") or shutil.which("agy")
    if binary:
        path = Path(binary)
        real = path.with_name("agy-real")
        if path.name == "agy" and real.is_file() and os.access(real, os.X_OK):
            try:
                with path.open("rb") as candidate:
                    if candidate.read(2) == b"#!":
                        return str(real)
            except OSError:
                pass
    return binary


def oauth_clients():
    """Discover agy's installed OAuth client without storing it in source control."""
    global _OAUTH_CLIENTS
    if _OAUTH_CLIENTS is not None:
        return _OAUTH_CLIENTS

    candidates = []
    env_id = os.environ.get("AGY_OAUTH_CLIENT_ID")
    env_secret = os.environ.get("AGY_OAUTH_CLIENT_SECRET")
    if env_id and env_secret:
        candidates.append((env_id, env_secret))

    binary = agy_binary()
    if binary:
        try:
            content = Path(binary).read_bytes()
            client_ids = list(dict.fromkeys(match.decode("ascii") for match in re.findall(
                rb"[0-9]+-[a-z0-9]+\.apps\.googleusercontent\.com", content)))
            client_secrets = list(dict.fromkeys(match.decode("ascii") for match in re.findall(
                rb"GOCSPX-[A-Za-z0-9_-]{28}", content)))
            for client_id in client_ids:
                for client_secret in client_secrets:
                    pair = (client_id, client_secret)
                    if pair not in candidates:
                        candidates.append(pair)
        except (OSError, ValueError):
            pass

    _OAUTH_CLIENTS = candidates
    return candidates


def parse_time(value):
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.astimezone()
    except (ValueError, TypeError, AttributeError):
        return None


def format_reset(value):
    dt = parse_time(value)
    if dt is None:
        return "重置时间未知"
    minutes = math.ceil((dt - datetime.now(timezone.utc)).total_seconds() / 60)
    if minutes <= 0:
        return "已到期"
    if minutes < 60:
        return f"{minutes} 分钟后"
    if minutes < 1440:
        return f"{minutes // 60} 小时 {minutes % 60} 分钟后"
    return f"{minutes // 1440} 天 {minutes % 1440 // 60} 小时后"


def quota_bar(fraction, width=14):
    filled = max(0, min(width, round(fraction * width)))
    if fraction >= 0.5:
        color = GREEN
    elif fraction >= 0.2:
        color = YELLOW
    else:
        color = RED
    return f"{color}{'█' * filled}{DIM}{'░' * (width - filled)}{RESET}"


def post_json(url, body, headers):
    req = request.Request(url, data=body, headers=headers, method="POST")
    with request.urlopen(req, timeout=12) as response:
        result = json.load(response)
    if not isinstance(result, dict):
        raise QuotaError("额度接口返回格式异常")
    return result


def refresh_quota_token(data):
    token = data.get("token", {})
    if not token.get("refresh_token"):
        raise QuotaError("登录已过期且无刷新凭证，请重新登录")
    if data.get("auth_method", "consumer") != "consumer":
        raise QuotaError("此认证类型暂不支持自动刷新，请通过 agy 更新登录")
    clients = oauth_clients()
    if not clients:
        raise QuotaError("未找到 agy 的 OAuth 客户端配置，请通过 agy 重新登录")
    last_error = None
    for client_id, client_secret in clients:
        body = parse.urlencode({
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": token["refresh_token"],
            "grant_type": "refresh_token",
        }).encode()
        try:
            result = post_json(OAUTH_TOKEN_URL, body,
                               {"Content-Type": "application/x-www-form-urlencoded"})
        except error.HTTPError as exc:
            last_error = exc.code
            continue
        if result.get("access_token"):
            # Query with a temporary token; never replace another process's login state.
            return result["access_token"]
        last_error = "invalid response"
    if isinstance(last_error, int):
        raise QuotaError(f"刷新登录失败 (HTTP {last_error})，请通过 agy 重新登录")
    raise QuotaError("刷新登录未返回访问凭证，请通过 agy 重新登录")


def _valid_fraction(value):
    return (
        isinstance(value, (float, int))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and 0 <= value <= 1
    )


def _pick_group_bucket(buckets, prefixes):
    matched = [
        b for b in buckets
        if isinstance(b, dict) and any((b.get("modelId") or "").startswith(p) for p in prefixes)
    ]
    if not matched:
        return None
    scored = [b for b in matched if _valid_fraction(b.get("remainingFraction"))]
    chosen = min(scored, key=lambda b: b["remainingFraction"]) if scored else matched[0]
    bucket = {"window": "5h"}
    if "remainingFraction" in chosen:
        bucket["remainingFraction"] = chosen["remainingFraction"]
    if chosen.get("resetTime"):
        bucket["resetTime"] = chosen["resetTime"]
    if chosen.get("disabled"):
        bucket["disabled"] = True
    return bucket


def fetch_quota(data):
    """Read each account independently; errors never expose response bodies/tokens."""
    try:
        if not isinstance(data, dict) or not isinstance(data.get("token"), dict):
            raise QuotaError("未找到有效的账号凭证")
        token = data["token"]
        access = token.get("access_token")
        expiry = parse_time(token.get("expiry"))
        refreshed = not access or (expiry and expiry <= datetime.now(timezone.utc))
        if refreshed:
            access = refresh_quota_token(data)
        def query(url=QUOTA_URL):
            return post_json(url, b"{}", {
                "Authorization": "Bearer " + access,
                "Content-Type": "application/json", "User-Agent": "antigravity",
            })
        try:
            result = query()
        except error.HTTPError as exc:
            if exc.code != 401 or refreshed:
                raise
            access = refresh_quota_token(data)
            result = query()
        groups = result.get("groups", [])
        if not groups and result.get("buckets"):
            groups = [{"displayName": "模型额度", "buckets": result["buckets"]}]
        if not isinstance(groups, list) or any(
            not isinstance(g, dict) or not isinstance(g.get("buckets", []), list)
            or any(not isinstance(b, dict) for b in g.get("buckets", [])) for g in groups
        ):
            raise QuotaError("额度接口返回格式异常")
        has_gemini = any("gemini" in (g.get("displayName") or "").lower() for g in groups)
        if not has_gemini:
            try:
                detail = query(QUOTA_BUCKETS_URL)
            except (error.HTTPError, error.URLError, TimeoutError, OSError, QuotaError, ValueError, TypeError):
                detail = {}
            raw_buckets = detail.get("buckets") if isinstance(detail, dict) else None
            if isinstance(raw_buckets, list):
                gemini_bucket = _pick_group_bucket(raw_buckets, ("gemini-",))
                if gemini_bucket:
                    groups = [{"displayName": "Gemini Models", "buckets": [gemini_bucket]}] + list(groups)
        return {"groups": groups}
    except QuotaError as exc:
        return {"error": str(exc)}
    except error.HTTPError as exc:
        return {"error": f"额度查询失败 (HTTP {exc.code})"}
    except (error.URLError, TimeoutError, OSError):
        return {"error": "额度查询超时或网络不可用"}
    except (ValueError, TypeError):
        return {"error": "额度接口返回格式异常"}


def format_bucket(bucket):
    if not bucket:
        return "未提供"
    fraction = bucket.get("remainingFraction")
    if _valid_fraction(fraction):
        remaining = fraction * 100
        percentage = f"{quota_bar(fraction)} {remaining:.1f}% 剩余"
        if bucket.get("disabled"):
            return f"{percentage}  · 当前不适用"
    else:
        percentage = "未提供"
        if bucket.get("disabled"):
            return "当前不适用"
    return f"{percentage}  · 重置 {format_reset(bucket.get('resetTime'))}"


def print_quota(result, indent="    "):
    if result.get("error"):
        print(f"{indent}{YELLOW}{result['error']}{RESET}")
        return
    if not result.get("groups"):
        print(f"{indent}5h / 一周额度: 接口未提供")
    for group in result.get("groups", []):
        label = group.get("displayName", "模型额度")
        if label == "Gemini Models":
            label = "Gemini"
        elif label == "Claude and GPT models":
            label = "Claude / GPT-OSS"
        print(f"{indent}{CYAN}{label} 共享额度{RESET}")
        buckets = group.get("buckets", [])
        for window, title in [("5h", "5h"), ("weekly", "一周")]:
            bucket = next((b for b in buckets if b.get("window") == window), None)
            print(f"{indent}  {title:<4} {format_bucket(bucket)}")


def parse_id_token(id_token: str) -> dict:
    if not id_token:
        return {}
    try:
        parts = id_token.split(".")
        if len(parts) >= 2:
            payload = parts[1]
            payload += "=" * (-len(payload) % 4)
            return json.loads(base64.urlsafe_b64decode(payload.encode("utf-8")))
    except Exception:
        pass
    return {}


def get_current_keyring_token():
    try:
        raw_str = keyring.get_password(SERVICE_NAME, ACTIVE_USERNAME)
        if raw_str:
            return json.loads(raw_str)
    except Exception as e:
        print(f"{YELLOW}读取系统钥匙串时出错: {e}{RESET}")
    return None


def set_current_keyring_token(data: dict):
    raw_str = json.dumps(data)
    keyring.set_password(SERVICE_NAME, ACTIVE_USERNAME, raw_str)


def delete_current_keyring_token():
    try:
        keyring.delete_password(SERVICE_NAME, ACTIVE_USERNAME)
    except PasswordDeleteError:
        pass


def find_running_agy_processes():
    """Return agy PIDs that may still hold and refresh an old login.

    Antigravity keeps the OAuth token in memory and periodically persists a
    refreshed copy. Replacing the credential while an older CLI is alive is
    therefore unsafe: the old process can later restore its own account.
    """
    current_pid = os.getpid()
    processes = []

    proc_root = Path("/proc")
    if proc_root.is_dir():
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid == current_pid:
                continue
            try:
                name = (entry / "comm").read_text(encoding="utf-8").strip()
            except (OSError, UnicodeError):
                continue
            if name in ("agy", "agy-real", "agy.exe"):
                processes.append(pid)
        return sorted(processes)

    if os.name == "posix":
        try:
            for name in ("agy", "agy-real"):
                result = subprocess.run(
                    ["pgrep", "-x", name], capture_output=True, text=True,
                    check=False,
                )
                processes.extend(
                    int(line) for line in result.stdout.splitlines()
                    if line.strip().isdigit() and int(line) != current_pid
                )
        except (FileNotFoundError, OSError):
            pass
    elif os.name == "nt":
        try:
            result = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq agy.exe", "/FO", "CSV", "/NH"],
                capture_output=True, text=True, check=False,
            )
            for line in result.stdout.splitlines():
                match = re.match(r'^"agy\.exe","(\d+)"', line.strip(), re.I)
                if match and int(match.group(1)) != current_pid:
                    processes.append(int(match.group(1)))
        except (FileNotFoundError, OSError):
            pass
    return sorted(set(processes))


def require_agy_stopped(action):
    """Refuse credential mutations while agy can overwrite them again."""
    processes = find_running_agy_processes()
    if not processes:
        return True
    pids = ", ".join(str(pid) for pid in processes)
    print(f"{RED}无法{action}: 检测到正在运行的 agy 进程 (PID: {pids})。{RESET}")
    print("每个 agy 会缓存启动时的账号，并在刷新登录时重新写入全局凭据；此时切换会被旧账号覆盖。")
    print(f"请先在所有 agy 窗口中按 {BOLD}Ctrl+C{RESET} 退出，确认进程已结束后再重试。")
    return False


def load_meta() -> dict:
    if not META_FILE.exists():
        return {}
    try:
        with open(META_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_meta(meta: dict):
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    with open(META_FILE, "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2, ensure_ascii=False)
    os.chmod(META_FILE, 0o600)


def project_root(path=None):
    """Use the Git worktree root so subdirectories share one account binding."""
    directory = Path(path or os.getcwd()).expanduser().resolve()
    if not directory.is_dir():
        raise ValueError(f"项目目录不存在: {directory}")
    try:
        result = subprocess.run(
            ["git", "-C", str(directory), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, check=False,
        )
    except FileNotFoundError:
        return str(directory)
    if result.returncode == 0 and result.stdout.strip():
        return str(Path(result.stdout.strip()).resolve())
    return str(directory)


def load_projects():
    if not PROJECTS_FILE.exists():
        return {}
    with open(PROJECTS_FILE, "r", encoding="utf-8") as stream:
        projects = json.load(stream)
    if not isinstance(projects, dict):
        raise ValueError("项目绑定文件格式错误")
    return projects


def save_projects(projects):
    PROJECTS_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    PROJECTS_FILE.parent.chmod(0o700)
    fd, temp = tempfile.mkstemp(prefix=".projects-", dir=PROJECTS_FILE.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(projects, stream, indent=2, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, PROJECTS_FILE)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def supports_project_accounts():
    return LOCAL_FILE_BACKEND


def project_account():
    """Return the account bound to the current directory, if any."""
    if not supports_project_accounts():
        return None
    return load_projects().get(project_root())


def project_home(root, email):
    digest = hashlib.sha256((root + "\0" + email).encode("utf-8")).hexdigest()
    return PROJECT_HOMES_DIR / digest


def running_project_sessions(emails):
    """Count agy processes using each project's isolated credential home."""
    if not supports_project_accounts() or not Path("/proc").is_dir():
        return {}
    sessions = {}
    for pid in find_running_agy_processes():
        proc = Path("/proc") / str(pid)
        try:
            environment = (proc / "environ").read_bytes().split(b"\0")
            home = next((entry[5:].decode("utf-8") for entry in environment
                         if entry.startswith(b"HOME=")), None)
            root = project_root((proc / "cwd").resolve(strict=True))
        except (OSError, UnicodeError, ValueError):
            continue
        for email in emails:
            if home == str(project_home(root, email)):
                sessions.setdefault(email, {}).setdefault(root, 0)
                sessions[email][root] += 1
                break
    return sessions


def prepare_project_home(root, email, payload):
    """Keep agy's token and mutable state private to this project/account pair."""
    home = project_home(root, email)
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    PROJECT_HOMES_DIR.chmod(0o700)
    home.chmod(0o700)
    real_home = Path.home()
    # Preserve common user configuration for tools launched by agy. The .gemini
    # tree remains private, so a refreshed token cannot overwrite global login.
    for item in real_home.iterdir():
        link = home / item.name
        if item.name != ".gemini" and not link.exists() and not link.is_symlink():
            link.symlink_to(item, target_is_directory=item.is_dir())
    gemini_dir = home / ".gemini"
    auth_dir = gemini_dir / "antigravity-cli"
    auth_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    for source, target in (
        (real_home / ".gemini" / "config", gemini_dir / "config"),
        (real_home / ".gemini" / "antigravity-cli" / "settings.json", auth_dir / "settings.json"),
    ):
        if source.exists() and not target.exists() and not target.is_symlink():
            target.symlink_to(source, target_is_directory=source.is_dir())
    token_file = auth_dir / "antigravity-oauth-token"
    try:
        existing = json.loads(token_file.read_text(encoding="utf-8"))
        current = get_token_summary(existing)
        if current and current["email"] == email:
            return home
    except (FileNotFoundError, ValueError, OSError):
        pass
    fd, temp = tempfile.mkstemp(prefix=".credential-", dir=auth_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temp, 0o600)
        os.replace(temp, token_file)
        standalone_token = auth_dir / "jetski-standalone-oauth-token"
        try:
            if not standalone_token.exists() and not standalone_token.is_symlink():
                standalone_token.symlink_to(token_file.name)
        except Exception:
            pass
    finally:
        if os.path.exists(temp):
            os.unlink(temp)
    return home


def cmd_run_agy(agy_args):
    binary = agy_binary()
    if not binary:
        print(f"{RED}错误: 未在 PATH 中找到 agy。{RESET}")
        return
    env = os.environ.copy()
    email = project_account()
    if email:
        root = project_root()
        payload = get_profile_payload(email)
        summary = get_token_summary(payload) if payload else None
        if not summary or summary["email"] != email:
            print(f"{RED}错误: 项目账号 [{email}] 的档案凭据缺失或邮箱不匹配。{RESET}")
            return
        env["HOME"] = str(prepare_project_home(root, email, payload))
        print(f"{GREEN}项目账号: {email}{RESET}", flush=True)
    os.execvpe(binary, [binary] + agy_args, env)


def save_profile(name: str, email: str, data: dict):
    # 1. Save metadata (no sensitive tokens)
    meta = load_meta()
    # Remove any existing alias for this email to prevent duplicates
    for old_name, info in list(meta.items()):
        if info.get("email") == email and old_name != name:
            del meta[old_name]

    meta[name] = {
        "email": email,
        "saved_at": datetime.now().isoformat()
    }
    save_meta(meta)
    
    # 2. Save actual token to keyring
    data["email"] = email
    keyring.set_password(PROFILE_SERVICE, email, json.dumps(data))


def get_profile_payload(email: str) -> dict:
    raw_str = keyring.get_password(PROFILE_SERVICE, email)
    if raw_str:
        return json.loads(raw_str)
    return None


def delete_profile(name: str):
    meta = load_meta()
    if name in meta:
        email = meta[name]["email"]
        del meta[name]
        save_meta(meta)
        # Only delete token from keyring if no remaining profile uses this email
        if not any(info.get("email") == email for info in meta.values()):
            try:
                if keyring.get_password(PROFILE_SERVICE, email):
                    keyring.delete_password(PROFILE_SERVICE, email)
            except keyring.errors.PasswordDeleteError:
                pass


def resolve_token_email(data: dict) -> str:
    """Extract email from data, id_token, or by querying Google tokeninfo."""
    if not isinstance(data, dict):
        return "未知邮箱"

    email = data.get("id_token_email") or data.get("email")
    if email:
        return email

    claims = parse_id_token(data.get("id_token", ""))
    if claims.get("email"):
        data["email"] = claims["email"]
        return claims["email"]

    token = data.get("token")
    if isinstance(token, dict) and token.get("email"):
        data["email"] = token["email"]
        return token["email"]

    access = token.get("access_token") if isinstance(token, dict) else None
    if access:
        try:
            req = request.Request(
                f"https://oauth2.googleapis.com/tokeninfo?access_token={access}",
                headers={"User-Agent": "antigravity"},
            )
            with request.urlopen(req, timeout=5) as resp:
                info = json.load(resp)
                if info.get("email"):
                    data["email"] = info["email"]
                    return info["email"]
        except Exception:
            pass

    try:
        new_access = refresh_quota_token(data)
        req = request.Request(
            f"https://oauth2.googleapis.com/tokeninfo?access_token={new_access}",
            headers={"User-Agent": "antigravity"},
        )
        with request.urlopen(req, timeout=5) as resp:
            info = json.load(resp)
            if info.get("email"):
                data["email"] = info["email"]
                return info["email"]
    except Exception:
        pass

    return "未知邮箱"


def get_token_summary(data: dict):
    if not data:
        return None
    email = resolve_token_email(data)
    exp = data.get("token", {}).get("expiry", "无过期时间")
    has_refresh = bool(data.get("token", {}).get("refresh_token"))
    return {
        "email": email,
        "expiry": exp,
        "has_refresh": has_refresh,
        "auth_method": data.get("auth_method", "consumer")
    }


def migrate_old_accounts():
    """Migrate plain text accounts to Keyring and metadata file."""
    if not OLD_ACCOUNTS_DIR.exists():
        return
    
    json_files = list(OLD_ACCOUNTS_DIR.glob("*.json"))
    if not json_files:
        return
        
    print(f"{YELLOW}检测到旧版本明文保存的账号档案，正在执行安全迁移...{RESET}")
    migrated_count = 0
    meta = load_meta()
    
    for file in json_files:
        try:
            with open(file, "r", encoding="utf-8") as f:
                content = json.load(f)
            
            name = file.stem
            email = content.get("email")
            payload = content.get("payload")
            saved_at = content.get("saved_at", datetime.now().isoformat())
            
            if email and payload:
                # 1. Save to keyring
                keyring.set_password(PROFILE_SERVICE, email, json.dumps(payload))
                # 2. Update meta
                meta[name] = {"email": email, "saved_at": saved_at}
                migrated_count += 1
                
            # Rename file to prevent re-migration
            file.rename(file.with_suffix(".json.bak"))
        except Exception as e:
            print(f"{RED}迁移档案 {file.name} 失败: {e}{RESET}")
            
    save_meta(meta)
    if migrated_count > 0:
        print(f"{GREEN}✓ 成功将 {migrated_count} 个账号安全迁移到系统密钥环！旧文件已重命名为 .bak 备份。{RESET}")


def cmd_current(args):
    project_email = project_account()
    cur_data = get_profile_payload(project_email) if project_email else get_current_keyring_token()
    if not cur_data:
        if project_email:
            print(f"{RED}项目绑定的账号 [{project_email}] 已没有可用档案，请重新保存该账号。{RESET}")
        else:
            print(f"{YELLOW}当前未检测到任何已登录的 Antigravity / Gemini 账号。{RESET}")
            print(f"请运行 {BOLD}agy{RESET} 进行初次登录。")
        return

    summary = get_token_summary(cur_data)
    meta = load_meta()
    
    matched_profile = None
    for name, info in meta.items():
        if info.get("email") == summary["email"]:
            matched_profile = name
            if name != summary["email"]:
                break

    if project_email and summary["email"] != project_email:
        print(f"{RED}错误: 项目绑定账号与档案凭据不匹配。{RESET}")
        return
    title = "当前项目账号" if project_email else "当前全局凭据账号"
    print(f"\n{BOLD}=== {title}（新启动的 agy） ==={RESET}")
    if project_email:
        print(f"  {DIM}项目: {project_root()}{RESET}")
    if matched_profile and matched_profile != summary["email"]:
        print(f"  {GREEN}●{RESET}  {BOLD}{matched_profile}{RESET}  {summary['email']}")
    elif matched_profile:
        print(f"  {GREEN}●{RESET}  {summary['email']}  {DIM}(默认邮箱别名){RESET}")
    else:
        print(f"  {YELLOW}●{RESET}  {summary['email']}  {DIM}(未保存别名){RESET}")
    running = find_running_agy_processes() if not project_email else []
    if running:
        pids = ", ".join(str(pid) for pid in running)
        print(f"  {YELLOW}⚠ 已运行的 agy 不会随凭据切换，且可能在刷新时覆盖它 (PID: {pids}){RESET}")
    if not getattr(args, "no_quota", False):
        print()
        print_quota(fetch_quota(cur_data), "  ")
        print()


def cmd_list(args):
    project_email = project_account()
    cur_data = get_profile_payload(project_email) if project_email else get_current_keyring_token()
    cur_summary = get_token_summary(cur_data) if cur_data else None
    cur_email = cur_summary["email"] if cur_summary else None

    meta = load_meta()
    projects = load_projects() if supports_project_accounts() else {}
    sessions = running_project_sessions({info.get("email") for info in meta.values() if info.get("email")})

    print(f"\n{BOLD}=== 账号额度 ==={RESET}")
    if not meta:
        print(f"  {DIM}(当前尚无保存的账号档案){RESET}")
    else:
        profiles = []
        for name, info in sorted(meta.items()):
            try:
                data = cur_data if info.get("email") == cur_email else get_profile_payload(info.get("email"))
            except Exception:
                data = None
            profiles.append((name, info, data))
        show_quota = not getattr(args, "no_quota", False)
        if show_quota:
            print(f"  {DIM}正在刷新额度 · 进度条和百分比均表示剩余{RESET}", flush=True)
            with ThreadPoolExecutor(max_workers=min(4, len(profiles))) as pool:
                quotas = list(pool.map(fetch_quota, [p[2] for p in profiles]))
        else:
            quotas = [None] * len(profiles)
        for (name, info, data), quota in zip(profiles, quotas):
            is_active = (cur_email and info.get("email") == cur_email)
            current_label = "本目录" if project_email else "全局默认"
            marker = f"{GREEN}● {current_label}{RESET}" if is_active else f"{DIM}○{RESET}"
            email = info.get("email", "unknown")
            alias_display = f"{BOLD}{name}{RESET}" if name != email else f"{DIM}{name}{RESET} {YELLOW}(默认邮箱别名){RESET}"
            print(f"\n  {marker}  {alias_display}  {email}")
            if supports_project_accounts():
                bound_roots = sorted(root for root, bound_email in projects.items() if bound_email == email)
                running = sessions.get(email, {})
                if not bound_roots and not running:
                    print(f"    {DIM}项目: 未绑定{RESET}")
                for root in bound_roots:
                    count = running.get(root, 0)
                    status = f"运行中 {count} 个 agy" if count else "已绑定，未运行"
                    print(f"    项目: {root}  · {status}")
                for root in sorted(set(running) - set(bound_roots)):
                    print(f"    项目: {root}  · 运行中 {running[root]} 个 agy（当前绑定已变更）")
            if quota is not None:
                print_quota(quota)

    if cur_email:
        has_custom = any(info.get("email") == cur_email and name != cur_email for name, info in meta.items())
        if not has_custom:
            print(f"\n{YELLOW}提示: 当前活跃账号 {cur_email} 尚未设置别名，可运行 `agy-switch alias <别名>` 或 `agy-switch save <别名>`。{RESET}")
    print()


def cmd_save(args):
    cur_data = get_current_keyring_token()
    if not cur_data:
        print(f"{RED}错误: 当前没有检测到已登录的账号，无法保存。{RESET}")
        return

    summary = get_token_summary(cur_data)
    email = summary["email"]
    name = args.name or email

    save_profile(name, email, cur_data)
    print(f"{GREEN}✓ 成功将账号 [{email}] 保存为配置档案: {BOLD}{name}{RESET}")


def cmd_switch(args):
    if getattr(args, "default", False):
        if args.target:
            print(f"{RED}错误: `switch --default` 不需要账号参数。{RESET}")
            return
        root = project_root()
        projects = load_projects()
        if root in projects:
            del projects[root]
            save_projects(projects)
        print(f"{GREEN}✓ 项目 {root} 将使用全局默认账号。{RESET}")
        return
    target = args.target
    if not target:
        print(f"{RED}错误: 请指定账号别名或邮箱。{RESET}")
        return
    meta = load_meta()

    selected_name = None
    target_email = None

    # Exact match by name
    if target in meta:
        selected_name = target
        target_email = meta[target]["email"]
    else:
        # Match by email (prefer custom alias if multiple exist)
        for name, info in meta.items():
            if info.get("email") == target:
                selected_name = name
                target_email = info.get("email")
                if name != target:
                    break

    if not target_email:
        print(f"{RED}错误: 未找到名为或邮箱为 [{target}] 的账号档案。{RESET}")
        print(f"请使用 `agy-switch list` 查看所有可用档案。")
        return

    # Fetch token from keyring
    payload = get_profile_payload(target_email)
    if not payload:
        print(f"{RED}错误: 无法在密钥环中读取到账号 [{target_email}] 的凭据。可能是被手动删除或未成功迁移。{RESET}")
        return

    payload_summary = get_token_summary(payload)
    if not payload_summary or payload_summary["email"] != target_email:
        actual_email = payload_summary["email"] if payload_summary else "未知邮箱"
        print(f"{RED}错误: 档案 [{selected_name}] 的凭据属于 [{actual_email}]，与元数据 [{target_email}] 不一致。{RESET}")
        print("为避免切换到错误账号，操作已取消；请重新登录该账号并保存档案。")
        return

    if supports_project_accounts() and not getattr(args, "global_switch", False):
        root = project_root()
        projects = load_projects()
        projects[root] = target_email
        save_projects(projects)
        print(f"{GREEN}✓ 项目 {root} 已设置为 [{selected_name}] ({target_email})。{RESET}")
        print("在该目录直接运行 `agy` 即可使用此账号。")
        return

    # Check if already active
    cur_data = get_current_keyring_token()
    cur_summary = get_token_summary(cur_data) if cur_data else None

    # Even when the credential file already names the target, an older agy can
    # still be using another in-memory account and overwrite the file later.
    if not require_agy_stopped("切换账号"):
        return

    already_active = cur_summary and cur_summary["email"] == target_email
    if not already_active:
        # Auto-save current account if unsaved
        if cur_data and cur_summary:
            cur_email = cur_summary["email"]
            if not any(info.get("email") == cur_email for info in meta.values()):
                print(f"{YELLOW}检测到当前活跃账号 [{cur_email}] 尚未备份，正在自动保存为档案...{RESET}")
                save_profile(cur_email, cur_email, cur_data)
        print(f"正在切换到账号: {BOLD}{target_email}{RESET} (档案: {selected_name})...")

    try:
        # Repair stale mirrors on retry while keeping the active account's refreshed token.
        set_current_keyring_token(cur_data if already_active else payload)
    except Exception as exc:
        print(f"{RED}错误: 无法写入活跃凭据: {exc}{RESET}")
        return 1
    written = get_token_summary(get_current_keyring_token())
    if not written or written["email"] != target_email:
        actual_email = written["email"] if written else "未检测到凭据"
        print(f"{RED}错误: 写入后校验失败，当前凭据为 [{actual_email}]，并非目标账号。{RESET}")
        return 1
    if already_active:
        print(f"{YELLOW}提示: 当前已经在使用账号 [{target_email}] (档案: {selected_name})。{RESET}")
        return
    print(f"{GREEN}✓ 成功切换到账号 [{target_email}]！{RESET}")
    print(f"{DIM}提示: 下次启动 `agy` 或开启新任务时将自动使用此账号。若 IDE 正在运行，重载窗口即可生效。{RESET}")


def cmd_add(args):
    if not require_agy_stopped("添加账号"):
        return

    cur_data = get_current_keyring_token()
    cur_summary = get_token_summary(cur_data) if cur_data else None

    # Step 1: Check if current account is already logged in but unsaved
    if cur_data and cur_summary:
        cur_email = cur_summary["email"]
        meta = load_meta()
        custom_aliases = [name for name, info in meta.items() if info.get("email") == cur_email and name != cur_email]
        if not custom_aliases:
            target_name = args.name or cur_email
            print(f"\n{YELLOW}检测到当前已有活跃登录账号: [{cur_email}]{RESET}")
            if target_name != cur_email:
                print(f"您指定了别名: {BOLD}{target_name}{RESET}")
            try:
                choice = input(f"是否直接将当前账号保存为档案别名 [{BOLD}{target_name}{RESET}]？(Y/n): ").strip().lower()
            except (KeyboardInterrupt, EOFError):
                print("\n操作已取消。")
                return
            if choice in ("", "y", "yes"):
                save_profile(target_name, cur_email, cur_data)
                print(f"{GREEN}✓ 成功将当前账号 [{cur_email}] 保存为配置档案: {BOLD}{target_name}{RESET}")
                return
            else:
                # User chose 'n' - wants to log into a different account
                if not any(info.get("email") == cur_email for info in meta.values()):
                    save_profile(cur_email, cur_email, cur_data)
                    print(f"{GREEN}✓ 当前账号已临时备份为 [{cur_email}]。{RESET}")
        else:
            if not any(info.get("email") == cur_email for info in meta.values()):
                save_profile(cur_email, cur_email, cur_data)

    # Step 2: Clear keyring token and launch agy for new login
    print(f"\n{CYAN}准备添加并登录新账号:{RESET}")
    print(f"1. 即将临时清空当前活跃登录态（旧凭据已安全保存在本地档案中）。")
    print(f"2. 启动 agy 后，请在弹出的浏览器中登录您的【新 Google 账号】并授权。")
    print(f"3. 登录成功后，若进入了 agy 对话界面，按 {BOLD}Ctrl+C{RESET} 退出即可完成保存。\n")
    try:
        input(f"{BOLD}请按回车键继续 (或 Ctrl+C 取消)...{RESET}")
    except (KeyboardInterrupt, EOFError):
        print("\n操作已取消。")
        return

    try:
        delete_current_keyring_token()
    except Exception as exc:
        print(f"{RED}错误: 无法清除活跃凭据: {exc}{RESET}")
        return 1
    print(f"{YELLOW}已清除活跃登录态。正在启动 agy 触发登录流程...{RESET}\n")

    try:
        subprocess.run([agy_binary() or "agy"], check=False)
    except KeyboardInterrupt:
        print()
    except FileNotFoundError:
        print(f"{RED}未在 PATH 中找到 agy 命令。请手动运行 agy 完成新账号登录。{RESET}")
        if cur_data:
            set_current_keyring_token(cur_data)
        return

    # Step 3: Check if new login succeeded
    new_data = get_current_keyring_token()
    if not new_data:
        print(f"\n{RED}未检测到新登录凭证。{RESET}")
        if cur_data:
            set_current_keyring_token(cur_data)
            print(f"{GREEN}✓ 已恢复之前的账号登录状态。{RESET}")
        print(f"提示: 您可以稍后运行 `agy` 登录，随后使用 `agy-switch save [别名]` 保存。")
        return

    new_summary = get_token_summary(new_data)
    new_email = new_summary["email"]
    name = args.name or new_email
    save_profile(name, new_email, new_data)

    print(f"\n{GREEN}✓ 新账号 [{new_email}] 登录并保存成功！档案别名: {BOLD}{name}{RESET}")
    print(f"您随时可以使用 {BOLD}agy-switch switch {name}{RESET} 切换回此账号。")


def cmd_rename(args):
    positionals = args.names
    meta = load_meta()
    
    if len(positionals) == 1:
        new_name = positionals[0]
        cur_data = get_current_keyring_token()
        cur_summary = get_token_summary(cur_data) if cur_data else None
        if not cur_summary:
            print(f"{RED}错误: 未指定目标账号，且当前未检测到活跃账号。{RESET}")
            print(f"用法: `agy-switch alias [账号邮箱或旧别名] <新别名>` 或 `agy-switch alias <新别名>` (针对当前账号)")
            return
        cur_email = cur_summary["email"]
        selected_name = None
        for name, info in meta.items():
            if info.get("email") == cur_email:
                selected_name = name
                break
        if not selected_name:
            save_profile(new_name, cur_email, cur_data)
            print(f"{GREEN}✓ 成功将当前账号 [{cur_email}] 保存为配置档案: {BOLD}{new_name}{RESET}")
            return
    elif len(positionals) == 2:
        target, new_name = positionals[0], positionals[1]
        selected_name = None
        if target in meta:
            selected_name = target
        else:
            for name, info in meta.items():
                if info.get("email") == target:
                    selected_name = name
                    break
        if not selected_name:
            print(f"{RED}错误: 未找到名为或邮箱为 [{target}] 的账号档案。{RESET}")
            print(f"请使用 `agy-switch list` 查看所有可用档案。")
            return
    else:
        print(f"{RED}错误: 参数数量不正确。{RESET}")
        print(f"用法: `agy-switch alias [旧别名或邮箱] <新别名>` 或针对当前账号 `agy-switch alias <新别名>`")
        return

    if selected_name == new_name:
        print(f"{YELLOW}档案别名已经是 [{new_name}]，无需修改。{RESET}")
        return

    if new_name in meta and meta[new_name].get("email") != meta[selected_name].get("email"):
        print(f"{RED}错误: 别名 [{new_name}] 已被其他账号 ({meta[new_name].get('email')}) 使用。{RESET}")
        return

    email = meta[selected_name]["email"]
    info = meta.pop(selected_name)
    info["saved_at"] = datetime.now().isoformat()
    
    # Remove any other duplicate entries for this email
    for old_name, old_info in list(meta.items()):
        if old_info.get("email") == email:
            del meta[old_name]

    meta[new_name] = info
    save_meta(meta)
    print(f"{GREEN}✓ 成功将账号 [{email}] 的别名修改为: {BOLD}{new_name}{RESET}")


def cmd_remove(args):
    name = args.name
    meta = load_meta()
    target_name = None
    if name in meta:
        target_name = name
    else:
        for n, info in meta.items():
            if info.get("email") == name:
                target_name = n
                break

    if not target_name:
        print(f"{RED}错误: 档案 [{name}] 不存在。{RESET}")
        return

    email = meta[target_name]["email"]
    try:
        confirm = input(f"确认删除账号档案 [{target_name}] ({email}) 吗？(y/N): ").strip().lower()
    except (KeyboardInterrupt, EOFError):
        print("\n操作已取消。")
        return
    if confirm == "y":
        delete_profile(target_name)
        print(f"{GREEN}✓ 已删除档案 [{target_name}]。{RESET}")
    else:
        print("操作已取消。")


def cmd_doctor(args):
    env = detect_environment()
    print(f"\n{BOLD}=== agy-switch 环境诊断 ==={RESET}")

    # 1. Platform & OS
    platform_name = {
        "linux": "Linux",
        "darwin": "macOS",
        "win32": "Windows",
    }.get(env["platform"], env["platform"])
    wsl_str = f" ({YELLOW}WSL 环境{RESET})" if env["is_wsl"] else f" ({GREEN}原生 Linux{RESET})" if env["platform"] == "linux" else ""
    print(f"  • {BOLD}操作系统{RESET}: {platform_name}{wsl_str}")

    # 2. D-Bus & SecretService
    if env["platform"] == "linux":
        if env["has_dbus"]:
            print(f"  • {BOLD}D-Bus 会话{RESET}: {GREEN}正常{RESET} ({env['dbus_address']})")
        else:
            print(f"  • {BOLD}D-Bus 会话{RESET}: {YELLOW}未检测到 (无头终端或未启动 D-Bus){RESET}")

        if env["has_secretservice"]:
            print(f"  • {BOLD}系统密钥环 (SecretService){RESET}: {GREEN}可用{RESET}")
        else:
            print(f"  • {BOLD}系统密钥环 (SecretService){RESET}: {YELLOW}不可用 ({env['secretservice_error']}){RESET}")

    # 3. Active Backend
    backend_desc = {
        "secretservice": f"{GREEN}SecretService (系统密钥环){RESET} + 本地文件同步",
        "file": f"{YELLOW}本地保护文件 (0600){RESET} [WSL / 无头模式]",
        "keychain": f"{GREEN}macOS Keychain{RESET}",
        "winvault": f"{GREEN}Windows Credential Manager{RESET}",
    }.get(env["active_backend"], env["active_backend"])
    print(f"  • {BOLD}活跃凭据后端{RESET}: {backend_desc}")

    # 4. Profile storage
    cred_count = len(list(CREDENTIALS_DIR.glob("*.json"))) if CREDENTIALS_DIR.is_dir() else 0
    print(f"  • {BOLD}多账号档案库{RESET}: {CREDENTIALS_DIR} ({cred_count} 个档案)")

    # 5. agy executable
    binary = agy_binary()
    if binary:
        version_str = "未知版本"
        try:
            res = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=2)
            if res.returncode == 0 and res.stdout.strip():
                version_str = res.stdout.strip().splitlines()[0]
        except Exception:
            pass
        print(f"  • {BOLD}agy 可执行文件{RESET}: {GREEN}{binary}{RESET} ({version_str})")
    else:
        print(f"  • {BOLD}agy 可执行文件{RESET}: {RED}未在 PATH 中找到 agy{RESET}")

    # 6. Current account
    meta = load_meta()
    cur_data = get_current_keyring_token()
    cur_summary = get_token_summary(cur_data) if cur_data else None
    if cur_summary and cur_summary.get("email"):
        matched_alias = next((k for k, v in meta.items() if v.get("email") == cur_summary["email"]), "未设置别名")
        print(f"  • {BOLD}当前活跃账号{RESET}: {GREEN}{cur_summary['email']}{RESET} (别名: {matched_alias})")
    else:
        print(f"  • {BOLD}当前活跃账号{RESET}: {YELLOW}未检测到登录账号{RESET}")

    # 7. Running processes
    running = find_running_agy_processes()
    if running:
        pids = ", ".join(str(p) for p in running)
        print(f"  • {BOLD}运行中 agy 进程{RESET}: {YELLOW}{len(running)} 个 (PID: {pids}){RESET}")
    else:
        print(f"  • {BOLD}运行中 agy 进程{RESET}: {GREEN}无{RESET}")

    print()


def main():
    # Automatically install adaptive keyring
    configure_linux_session_bus()
    try:
        keyring.set_keyring(AdaptiveKeyring())
    except Exception:
        pass

    # The interactive shell's `agy` function forwards here. Keep agy flags
    # untouched, including flags unknown to this account manager.
    if len(sys.argv) > 1 and sys.argv[1] == "--launch-agy":
        cmd_run_agy(sys.argv[2:])
        return

    # Attempt migration if needed
    try:
        migrate_old_accounts()
    except Exception:
        pass

    parser = argparse.ArgumentParser(
        prog="gemini-switch",
        description="Google Antigravity CLI (agy) & Gemini 多账号一键管理与切换工具"
    )
    subparsers = parser.add_subparsers(dest="subcommand", help="子命令")

    # list
    p_list = subparsers.add_parser("list", aliases=["ls"], help="列出所有已保存账号及当前激活账号")
    p_list.add_argument("--no-quota", action="store_true", help="仅查看本地账号信息，不联网查询额度")
    p_list.set_defaults(func=cmd_list)

    # current
    p_cur = subparsers.add_parser("current", aliases=["status", "whoami"], help="查看当前活跃账号详情")
    p_cur.add_argument("--no-quota", action="store_true", help="仅查看本地账号信息，不联网查询额度")
    p_cur.set_defaults(func=cmd_current)

    # save
    p_save = subparsers.add_parser("save", help="将当前系统活跃账号保存为档案")
    p_save.add_argument("name", nargs="?", default=None, help="配置别名 (留空默认使用邮箱)")
    p_save.set_defaults(func=cmd_save)

    # alias / rename
    p_alias = subparsers.add_parser("alias", aliases=["rename", "set-alias"], help="修改或设置账号别名")
    p_alias.add_argument("names", nargs="+", help="[旧别名或邮箱] <新别名>，若仅提供一个参数则修改当前账号别名")
    p_alias.set_defaults(func=cmd_rename)

    # switch
    p_switch = subparsers.add_parser("switch", aliases=["use"], help="为当前目录设置账号 (按别名或邮箱)")
    p_switch.add_argument("target", nargs="?", help="目标档案别名或邮箱")
    switch_options = p_switch.add_mutually_exclusive_group()
    switch_options.add_argument("--global", dest="global_switch", action="store_true", help="切换全局默认账号")
    switch_options.add_argument("--default", action="store_true", help="清除当前项目绑定，改用全局账号")
    p_switch.set_defaults(func=cmd_switch)

    # add
    p_add = subparsers.add_parser("add", help="添加并登录一个全新的 Google 账号")
    p_add.add_argument("name", nargs="?", default=None, help="新账号的别名 (留空默认使用邮箱)")
    p_add.set_defaults(func=cmd_add)

    # remove
    p_rm = subparsers.add_parser("remove", aliases=["rm"], help="删除指定的账号档案")
    p_rm.add_argument("name", help="要删除的档案别名或邮箱")
    p_rm.set_defaults(func=cmd_remove)

    # doctor
    p_doc = subparsers.add_parser("doctor", help="诊断运行环境、D-Bus、系统密钥环与凭据存储后端")
    p_doc.set_defaults(func=cmd_doctor)

    if len(sys.argv) == 1:
        email = project_account()
        current_data = get_profile_payload(email) if email else get_current_keyring_token()
        current = get_token_summary(current_data)
        listed = current and any(info.get("email") == current["email"] for info in load_meta().values())
        cmd_current(argparse.Namespace(no_quota=bool(listed)))
        cmd_list(argparse.Namespace(no_quota=False))
        print(f"{DIM}运行 `agy-switch --help` 查看所有切换与管理命令。{RESET}")
        return

    args = parser.parse_args()
    if hasattr(args, "func"):
        return args.func(args)
    else:
        parser.print_help()


if __name__ == "__main__":
    sys.exit(main())
