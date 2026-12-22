#!/usr/bin/env python3
"""pr-review 的機器本地設定與 token 存放。

設定檔（不含祕密）在 ``${XDG_DATA_HOME:-~/.local/share}/claude-forge/pr-review/config.json``::

    {
      "version": 1,
      "hosts": {
        "https://gitea.example.com": { "ssh_hosts": ["git.example.com"] }
      }
    }

``hosts`` 列出「哪幾台 Gitea 有存 token」，以及 git remote 是 SSH 時、SSH 主機對應到哪個網址。
token 本身不寫在設定檔裡，由 secret store 保存，後端依平台選擇（與 feature-spec-builder 的做法一致）：

- macOS：鑰匙圈（``security`` CLI），service 為 :data:`KEYCHAIN_SERVICE`，account 是 Gitea 的網址
- 其他平台：設定檔旁邊、權限 0600 的 ``secrets.json``

設定檔可以用 ``"secret_store": "file"`` 或 ``"keychain"`` 指定後端。

同一個資料夾另有 ``preferences.json``，存 review 頁面的介面偏好（主題、看過的提示、「設定」裡送出 review 的三個選項）
與排程預先分析的整體設定（範圍、新專案的預設、其他人的草稿要不要跑、一次總共最多幾個），
以及 ``projects.json``，記下在哪些專案資料夾用過 pr-review、各自要不要讓排程預先分析、範圍有沒有另外設定。
專案資料夾的路徑因機器而異，所以只存在這裡，不寫進任何 repo。
「某個 PR 不用再預先分析」記在那個 PR 的長期狀態資料夾（:data:`PULL_PRERUN_FILE`）。

token 以「Gitea 的網址」為 key 存放，所以它天生綁定主機：呼叫端只在 API 的來源與那個網址相同時才把它取出來。
相較於環境變數，它也不會被這台機器上其他從 shell 啟動的程式讀到。
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional

CONFIG_VERSION = 1
KEYCHAIN_SERVICE = "com.claude.forge-pr-review"
THEMES = ("auto", "light", "dark")
# 頁面上只出現一次的提示；使用者按「知道了」之後記在這台電腦上
HINTS = ("line-comment",)
# 排程預先分析的範圍：mine 只跑請我 review 的與我 review 過的；all 再加上其他人開的所有 PR
PRERUN_SCOPES = ("mine", "all")
# 排程一次預先分析幾個 PR 的預設上限，所有專案加起來算（另一個 session 提的預設值，使用者看過沒有改）；None 代表不限
DEFAULT_PRERUN_LIMIT = 10
MAX_PRERUN_LIMIT = 999
# 「這個 PR 不用再預先分析」記在那個 PR 的長期狀態資料夾裡（以「來源＋編號」區分），跟著 cleanup --purge 一起刪
PULL_PRERUN_FILE = "prerun.json"
_KEEP: Any = object()
# 送出視窗預設選哪個結論：auto 依留言與 PR 的狀態決定；comment 永遠先選「只留言」（v1.5.0 以前的行為）
# 暫存（<repo>/.ai-artifacts/pr-review/ 底下的 worktree、chunks、頁面）的自動清理。所有專案共用，存在 preferences.json 的 cleanup。
# None 是「不自動清」（那一條規則不套用，按「現在清理」也一樣）
CLEANUP_CLOSED_DAYS = (1, 3, 7, 14)  # PR 已合併或關閉：知道之後幾天移除整份暫存
CLEANUP_IDLE_DAYS = (7, 14, 30)  # PR 還開著但很久沒開：幾天沒開就只移除 worktree
CLEANUP_MAX_WORKTREES = (3, 5, 10)  # 所有 PR 的 worktree 最多留幾個（每個專案各算），超過時從最久沒開的開始移除
DEFAULT_CLEANUP = {"auto": True, "closed_days": 3, "idle_days": 14, "max_worktrees": 5}

DEFAULT_EVENT_RULES = ("auto", "comment")
# 選「要求修改」而沒有整體留言時自動帶入的說明；{n} 換成會送出的行內留言數。存成空字串代表不自動帶入
DEFAULT_REQUEST_CHANGES_TEXT = "請參考行內的 {n} 則留言修改，改好後再請我看一次。"
MAX_REQUEST_CHANGES_TEXT = 2000


def config_dir() -> Path:
    """設定檔所在的資料夾（與 pr-review 的長期狀態同一個根目錄）。"""
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "share"
    return base / "claude-forge" / "pr-review"


def config_path() -> Path:
    """設定檔的路徑。"""
    return config_dir() / "config.json"


def secrets_path() -> Path:
    """檔案後端存放 token 的路徑。"""
    return config_dir() / "secrets.json"


def normalize_host_url(url: str) -> Optional[str]:
    """把 Gitea 的網址整理成固定的寫法（主機小寫、去掉結尾的斜線）；不是 http(s) 網址時回傳 ``None``。"""
    try:
        parsed = urllib.parse.urlsplit(url.strip())
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    netloc = parsed.hostname.lower()
    if port:
        netloc = f"{netloc}:{port}"
    return f"{parsed.scheme}://{netloc}{parsed.path.rstrip('/')}"


def load_config() -> Dict[str, Any]:
    """讀取設定檔；不存在或格式不對時回傳空的設定。"""
    config: Dict[str, Any] = {"version": CONFIG_VERSION, "hosts": {}}
    try:
        raw = json.loads(config_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return config
    if not isinstance(raw, dict):
        return config
    if raw.get("secret_store") in ("keychain", "file"):
        config["secret_store"] = raw["secret_store"]
    hosts = raw.get("hosts")
    if isinstance(hosts, dict):
        for url, entry in hosts.items():
            normalized = normalize_host_url(url) if isinstance(url, str) else None
            if not normalized:
                continue
            aliases = entry.get("ssh_hosts") if isinstance(entry, dict) else None
            config["hosts"][normalized] = {
                "ssh_hosts": sorted(
                    {alias.strip().lower() for alias in aliases or [] if isinstance(alias, str) and alias.strip()}
                )
            }
    return config


def write_private(path: Path, text: str) -> None:
    """以只有自己可讀寫的權限寫檔（資料夾 0700、檔案 0600），並以改名的方式原子替換。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    temp = path.with_name(path.name + ".tmp")
    fd = os.open(str(temp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.chmod(temp, 0o600)
    os.replace(temp, path)


_write_private = write_private


def save_config(config: Dict[str, Any]) -> None:
    """寫回設定檔。"""
    payload: Dict[str, Any] = {"version": CONFIG_VERSION, "hosts": config.get("hosts") or {}}
    if config.get("secret_store"):
        payload["secret_store"] = config["secret_store"]
    _write_private(config_path(), json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def preferences_path() -> Path:
    """介面偏好的路徑。與設定檔分開存：改偏好不會重寫記錄 Gitea 主機的那個檔。"""
    return config_dir() / "preferences.json"


def _load_preferences() -> Dict[str, Any]:
    try:
        raw = json.loads(preferences_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


# 「回報 pr-review 的 bug」側欄：推開之後 PR 的內容至少要這麼寬（px）才把內容往左推，不到就蓋在內容右邊。
# 頁面自己在 901px 寬時內容是 649px，所以 640 是它本來就接受的寬度（規格 §3.2）。因人而異，可以在 preferences.json 改
DEFAULT_REPORT_MIN_CONTENT = 640
REPORT_MIN_CONTENT_RANGE = (400, 2000)


def report_panel_min_content() -> int:
    """側欄推開內容的門檻（``preferences.json`` 的 ``report_panel.min_content_width``）；沒設或不合理時用預設值。"""
    raw = _load_preferences().get("report_panel")
    value = raw.get("min_content_width") if isinstance(raw, dict) else None
    low, high = REPORT_MIN_CONTENT_RANGE
    if isinstance(value, int) and not isinstance(value, bool) and low <= value <= high:
        return value
    return DEFAULT_REPORT_MIN_CONTENT


# 登入 GitHub 之後，這台電腦一天最多直接送出幾則回報。擋的是頁面出錯一直送；正常一天不會寫到這麼多。
# 可以在 preferences.json 的 report_panel.daily_limit 改
DEFAULT_REPORT_DAILY_LIMIT = 5
REPORT_DAILY_LIMIT_RANGE = (1, 50)


def report_daily_limit() -> int:
    """一天最多直接送出幾則回報；沒設或不合理時用預設值。"""
    raw = _load_preferences().get("report_panel")
    value = raw.get("daily_limit") if isinstance(raw, dict) else None
    low, high = REPORT_DAILY_LIMIT_RANGE
    if isinstance(value, int) and not isinstance(value, bool) and low <= value <= high:
        return value
    return DEFAULT_REPORT_DAILY_LIMIT


def load_theme() -> str:
    """review 頁面的主題：``"auto"``（跟隨系統）、``"light"`` 或 ``"dark"``；沒存過或內容不認得時是 ``"auto"``。

    存在這裡而不是瀏覽器裡，是因為 review 服務每次啟動的 port 不同，瀏覽器會把它當成另一個網站。
    """
    theme = _load_preferences().get("theme")
    return theme if theme in THEMES else "auto"


def save_theme(theme: str) -> bool:
    """記住 review 頁面的主題；不認得的值或寫不進去時回傳 ``False``。"""
    if theme not in THEMES:
        return False
    preferences = _load_preferences()
    preferences["theme"] = theme
    try:
        write_private(preferences_path(), json.dumps(preferences, ensure_ascii=False, indent=2) + "\n")
    except OSError:
        return False
    return True


def load_hints() -> List[str]:
    """使用者已經按過「知道了」的提示。和主題一樣存在這裡：服務每次啟動的 port 不同，瀏覽器記不住。"""
    seen = _load_preferences().get("hints_seen")
    return [hint for hint in HINTS if isinstance(seen, list) and hint in seen]


def save_hint(hint: str) -> bool:
    """記住某個提示已經看過；不認得的名稱或寫不進去時回傳 ``False``。"""
    if hint not in HINTS:
        return False
    preferences = _load_preferences()
    preferences["hints_seen"] = sorted(set(load_hints()) | {hint})
    try:
        write_private(preferences_path(), json.dumps(preferences, ensure_ascii=False, indent=2) + "\n")
    except OSError:
        return False
    return True


def _valid_limit(value: Any) -> bool:
    """上限是 1 到 :data:`MAX_PRERUN_LIMIT` 的整數，或 ``None``（不限）。"""
    return value is None or (
        isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= MAX_PRERUN_LIMIT
    )


def load_prerun_settings() -> Dict[str, Any]:
    """排程預先分析的設定；沒存過或內容不認得的欄位用預設值（舊版的設定檔沒有後兩欄，照樣讀得到）。

    - ``scope``：``"mine"``（預設）只跑請我 review 的與我 review 過的 PR；``"all"`` 再加上其他人開的所有 PR。
      專案可以自己設一個範圍蓋過它（:func:`set_project_scope`）
    - ``new_projects``：新記下的專案要不要預先分析（預設要）
    - ``other_drafts``：範圍包含其他人開的 PR 時，其他人的草稿要不要跑（預設不跑；請我 review 的草稿照跑）
    - ``limit``：排程一次最多預先分析幾個 PR，所有專案加起來算（預設 :data:`DEFAULT_PRERUN_LIMIT`；``None`` 是不限）

    幾點跑、星期幾跑不在這裡：那是排程自己的屬性，只存在排程裡，免得兩邊寫的不一樣。
    """
    raw = _load_preferences().get("prerun")
    saved = raw if isinstance(raw, dict) else {}
    # 存成 null 才是「不限」；沒有這一欄（舊版的設定檔）或內容不認得時用預設值
    limit = saved["limit"] if "limit" in saved and _valid_limit(saved["limit"]) else DEFAULT_PRERUN_LIMIT
    return {
        "scope": saved.get("scope") if saved.get("scope") in PRERUN_SCOPES else "mine",
        "new_projects": saved.get("new_projects") is not False,
        "other_drafts": saved.get("other_drafts") is True,
        "limit": limit,
    }


def save_prerun_settings(
    scope: Optional[str] = None,
    new_projects: Optional[bool] = None,
    other_drafts: Optional[bool] = None,
    limit: Any = _KEEP,
) -> bool:
    """修改排程預先分析的設定，``None`` 的欄位不動（``limit`` 不傳才是不動，傳 ``None`` 是改成不限）；
    不認得的值或寫不進去時回傳 ``False``，也不會動到其他欄位。"""
    if scope is not None and scope not in PRERUN_SCOPES:
        return False
    if other_drafts is not None and not isinstance(other_drafts, bool):
        return False
    if limit is not _KEEP and not _valid_limit(limit):
        return False
    settings = load_prerun_settings()
    if scope is not None:
        settings["scope"] = scope
    if new_projects is not None:
        settings["new_projects"] = bool(new_projects)
    if other_drafts is not None:
        settings["other_drafts"] = other_drafts
    if limit is not _KEEP:
        settings["limit"] = limit
    preferences = _load_preferences()
    preferences["prerun"] = settings
    try:
        write_private(preferences_path(), json.dumps(preferences, ensure_ascii=False, indent=2) + "\n")
    except OSError:
        return False
    return True


def load_schedule_settings() -> Dict[str, Any]:
    """設定頁的排程（pr-review 自己掛的系統排程）：開關、星期、時間、用哪個工具跑、模型、Effort。

    時間只存在這裡；系統排程是照它產生的（``pr_schedule.install``）。沒存過或內容不認得的欄位用預設值（關著、工作日 08:30、Claude Code）。
    """
    import pr_schedule as sched  # 用到才載入：它會帶進命令列工具的模組，其他地方讀設定不用付這個成本

    return sched.normalize_settings(_load_preferences().get("schedule"))


def save_schedule_settings(**fields: Any) -> bool:
    """修改排程的設定，沒給的欄位不動；有一項不合格或寫不進去時回傳 ``False``，也不會動到其他欄位。"""
    import pr_schedule as sched

    if not fields or any(not sched.validate_change(key, value) for key, value in fields.items()):
        return False
    settings = load_schedule_settings()
    settings.update(fields)
    preferences = _load_preferences()
    preferences["schedule"] = sched.normalize_settings(settings)
    try:
        write_private(preferences_path(), json.dumps(preferences, ensure_ascii=False, indent=2) + "\n")
    except OSError:
        return False
    return True


def load_review_settings() -> Dict[str, Any]:
    """review 頁面「設定」裡的值；沒存過或內容不認得的欄位用預設值。

    - ``default_event``：送出視窗預設選哪個結論（見 :data:`DEFAULT_EVENT_RULES`，預設 ``"auto"``）
    - ``request_changes_text``：選「要求修改」時自動帶入的整體說明（預設 :data:`DEFAULT_REQUEST_CHANGES_TEXT`，空字串代表不帶入）
    - ``ask_merge``：核准送出之後要不要接著問合併（預設要）

    和主題一樣存在這台電腦上：每個使用者習慣的寫法不同，不屬於某一個 PR。
    """
    raw = _load_preferences().get("review")
    saved = raw if isinstance(raw, dict) else {}
    text = saved.get("request_changes_text")
    return {
        "default_event": saved.get("default_event") if saved.get("default_event") in DEFAULT_EVENT_RULES else "auto",
        "request_changes_text": (
            text if isinstance(text, str) and len(text) <= MAX_REQUEST_CHANGES_TEXT else DEFAULT_REQUEST_CHANGES_TEXT
        ),
        "ask_merge": saved.get("ask_merge") is not False,
    }


def save_review_settings(
    default_event: Optional[str] = None, request_changes_text: Optional[str] = None, ask_merge: Optional[bool] = None
) -> bool:
    """修改 review 頁面的設定，``None`` 的欄位不動；不認得的值、太長的文字或寫不進去時回傳 ``False``。"""
    if default_event is not None and default_event not in DEFAULT_EVENT_RULES:
        return False
    if request_changes_text is not None and (
        not isinstance(request_changes_text, str) or len(request_changes_text) > MAX_REQUEST_CHANGES_TEXT
    ):
        return False
    if ask_merge is not None and not isinstance(ask_merge, bool):
        return False
    settings = load_review_settings()
    if default_event is not None:
        settings["default_event"] = default_event
    if request_changes_text is not None:
        settings["request_changes_text"] = request_changes_text
    if ask_merge is not None:
        settings["ask_merge"] = ask_merge
    preferences = _load_preferences()
    preferences["review"] = settings
    try:
        write_private(preferences_path(), json.dumps(preferences, ensure_ascii=False, indent=2) + "\n")
    except OSError:
        return False
    return True


_CLEANUP_CHOICES = {
    "closed_days": CLEANUP_CLOSED_DAYS, "idle_days": CLEANUP_IDLE_DAYS, "max_worktrees": CLEANUP_MAX_WORKTREES,
}


def _valid_cleanup(field: str, value: Any) -> bool:
    if field == "auto":
        return isinstance(value, bool)
    choices = _CLEANUP_CHOICES.get(field)
    return choices is not None and (value is None or (isinstance(value, int) and not isinstance(value, bool) and value in choices))


def load_cleanup_settings() -> Dict[str, Any]:
    """暫存自動清理的設定；沒存過或內容不認得的欄位用 :data:`DEFAULT_CLEANUP`。

    - ``auto``：準備 PR、開頁面、排程預跑的時候要不要順手清（關掉之後只有按「現在清理」或用說的才清）
    - ``closed_days``：PR 已合併或關閉，知道之後幾天移除整份暫存（``None`` 不自動清）
    - ``idle_days``：PR 還開著、幾天沒開就只移除 worktree（``None`` 不自動清）
    - ``max_worktrees``：一個專案最多留幾個 PR 的 worktree，超過時從最久沒開的開始移除（``None`` 不限）
    """
    raw = _load_preferences().get("cleanup")
    saved = raw if isinstance(raw, dict) else {}
    return {
        field: saved[field] if field in saved and _valid_cleanup(field, saved[field]) else default
        for field, default in DEFAULT_CLEANUP.items()
    }


def save_cleanup_settings(**fields: Any) -> bool:
    """修改暫存清理的設定（只改傳進來的欄位，``None`` 是「不自動清」／「不限」）；不認得的欄位或值、寫不進去時回傳 ``False``。"""
    if not fields or any(field not in DEFAULT_CLEANUP or not _valid_cleanup(field, value) for field, value in fields.items()):
        return False
    settings = load_cleanup_settings()
    settings.update(fields)
    preferences = _load_preferences()
    preferences["cleanup"] = settings
    try:
        write_private(preferences_path(), json.dumps(preferences, ensure_ascii=False, indent=2) + "\n")
    except OSError:
        return False
    return True


def projects_path() -> Path:
    """「用過的專案」清單的路徑。"""
    return config_dir() / "projects.json"


def load_projects() -> List[Dict[str, Any]]:
    """用過 pr-review 的專案，照記下的先後排列；檔案不存在或格式不對時是空的。

    每一項有 ``id``（同一個 repo 的每個 worktree 都一樣）、``path``（最近一次使用的資料夾）、
    ``prerun``（排程預先分析時要不要包含它）、``scope``（這個專案自己設的範圍；``None`` 是沿用整體的設定）、
    ``worktree``（準備 PR 時要不要建立完整檔案；預設要）與 ``added_at``。
    """
    try:
        raw = json.loads(projects_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    items = raw.get("projects") if isinstance(raw, dict) else None
    projects: List[Dict[str, Any]] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        project_id, path = item.get("id"), item.get("path")
        if not (isinstance(project_id, str) and project_id and isinstance(path, str) and path):
            continue
        added_at = item.get("added_at")
        projects.append(
            {
                "id": project_id, "path": path,
                # 只有明確寫成 false 才是關掉：沒有這一欄的舊資料視為開著
                "prerun": item.get("prerun") is not False,
                # 沒有這一欄（舊資料）或內容不認得：沿用整體的範圍
                "scope": item.get("scope") if item.get("scope") in PRERUN_SCOPES else None,
                # 只有明確寫成 false 才是「不建立完整檔案」
                "worktree": item.get("worktree") is not False,
                "added_at": added_at if isinstance(added_at, str) else "",
            }
        )
    return projects


def _project_record(project: Dict[str, Any]) -> Dict[str, Any]:
    """寫回檔案的樣子：沿用整體範圍的專案不寫 ``scope`` 這一欄。"""
    record = {key: project[key] for key in ("id", "path", "prerun", "added_at") if key in project}
    if project.get("scope") in PRERUN_SCOPES:
        record["scope"] = project["scope"]
    if project.get("worktree") is False:
        record["worktree"] = False  # 預設（建立）不寫，舊版讀得懂
    return record


def _save_projects(projects: List[Dict[str, Any]]) -> bool:
    records = [_project_record(project) for project in projects]
    try:
        write_private(
            projects_path(), json.dumps({"version": 1, "projects": records}, ensure_ascii=False, indent=2) + "\n"
        )
    except OSError:
        return False
    return True


def remember_project(project_id: str, path: str, now: str) -> bool:
    """記住一個用過的專案，回傳清單有沒有被改寫。

    新記下的專案要不要預先分析，照 :func:`load_prerun_settings` 的 ``new_projects``（預設要，使用者可以再個別開關）。
    已經記過的只在資料夾換了位置時更新，不會動使用者設定的開關。
    """
    projects = load_projects()
    for project in projects:
        if project["id"] == project_id:
            if project["path"] == path:
                return False
            project["path"] = path
            return _save_projects(projects)
    projects.append(
        {"id": project_id, "path": path, "prerun": load_prerun_settings()["new_projects"], "added_at": now}
    )
    return _save_projects(projects)


def forget_project(project_id: str) -> bool:
    """從清單移除一個專案（只移除清單上的這一項，不動那個專案的任何檔案與 PR 的長期狀態）。
    下次在那個專案 review PR 時會再記進來。沒記過這個專案、或寫不進去時回傳 ``False``。"""
    projects = load_projects()
    kept = [project for project in projects if project["id"] != project_id]
    if len(kept) == len(projects):
        return False
    return _save_projects(kept)


def prerun_enabled(project_id: str) -> Optional[bool]:
    """排程預先分析時要不要包含這個專案；還沒記過這個專案時回傳 ``None``。"""
    for project in load_projects():
        if project["id"] == project_id:
            return bool(project["prerun"])
    return None


def set_prerun(project_id: str, enabled: bool) -> bool:
    """開或關某個專案的預先分析；沒記過這個專案、或寫不進去時回傳 ``False``。"""
    projects = load_projects()
    for project in projects:
        if project["id"] == project_id:
            project["prerun"] = bool(enabled)
            return _save_projects(projects)
    return False


def worktree_enabled(project_id: str) -> bool:
    """準備這個專案的 PR 時要不要建立完整檔案（worktree）。沒記過的專案、認不出專案時是要（預設）。"""
    for project in load_projects():
        if project["id"] == project_id:
            return bool(project["worktree"])
    return True


def set_worktree_enabled(project_id: str, enabled: bool) -> bool:
    """這個專案要不要建立完整檔案；改成不建立之後，既有的 worktree 在下一次清理時移除。
    沒記過這個專案、或寫不進去時回傳 ``False``。"""
    if not isinstance(enabled, bool):
        return False
    projects = load_projects()
    for project in projects:
        if project["id"] == project_id:
            project["worktree"] = enabled
            return _save_projects(projects)
    return False


def project_scope(project_id: str) -> Optional[str]:
    """這個專案自己設的範圍；沒設（沿用整體的設定）或還沒記過這個專案時回傳 ``None``。"""
    for project in load_projects():
        if project["id"] == project_id:
            return project["scope"]
    return None


def set_project_scope(project_id: str, scope: Optional[str]) -> bool:
    """設定這個專案自己的範圍（``"mine"``／``"all"``）；``None`` 是回到沿用整體的設定。

    沒記過這個專案、不認得的範圍或寫不進去時回傳 ``False``。
    """
    if scope is not None and scope not in PRERUN_SCOPES:
        return False
    projects = load_projects()
    for project in projects:
        if project["id"] == project_id:
            project["scope"] = scope
            return _save_projects(projects)
    return False


def effective_scope(project_id: str) -> Dict[str, str]:
    """排程預先分析這個專案時實際套用的範圍：``{"value": "mine"|"all", "set_by": "project"|"global"}``。

    專案自己設了就用它（``set_by`` 是 ``"project"``），沒設就沿用整體的設定（``"global"``）。
    """
    own = project_scope(project_id) if project_id else None
    if own:
        return {"value": own, "set_by": "project"}
    return {"value": load_prerun_settings()["scope"], "set_by": "global"}


def pull_prerun_off(state_dir: Path) -> Optional[Dict[str, Any]]:
    """這個 PR 被標成「不用再預先分析」時，回傳 ``{"at": 標的時間, "title": 當時的標題}``；沒有標時回傳 ``None``。

    ``state_dir`` 是這個 PR 的長期狀態資料夾（``<data-root>/<來源的專案鍵>/pr-<N>/``），所以兩個來源的同一個編號各自獨立。
    """
    try:
        raw = json.loads((state_dir / PULL_PRERUN_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("off") is not True:
        return None
    return {
        "at": raw.get("at") if isinstance(raw.get("at"), str) else "",
        "title": raw.get("title") if isinstance(raw.get("title"), str) else "",
    }


def set_pull_prerun(state_dir: Path, enabled: bool, now: str = "", title: str = "") -> bool:
    """把這個 PR 標成「不用再預先分析」（``enabled`` 為假），或恢復（為真）；寫不進去時回傳 ``False``。

    只影響排程預先分析與 pending 的待分析清單：使用者指名要 review 這個 PR 時照常可以。
    存在另一個小檔，不寫 ``state.json``：review 服務與 prepare 也會寫那個檔，分開存才不會互相蓋掉。
    """
    path = state_dir / PULL_PRERUN_FILE
    if enabled:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            return False
        # 只為了標這個 PR 才建立的資料夾（還沒準備過的 PR）不留下來；裡面有別的檔就不是空的，rmdir 會失敗，照樣留著
        try:
            state_dir.rmdir()
        except OSError:
            pass
        return True
    try:
        write_private(path, json.dumps({"off": True, "at": now, "title": title[:300]}, ensure_ascii=False, indent=2) + "\n")
    except OSError:
        return False
    return True


def host_for_origin(config: Dict[str, Any], origin: Optional[tuple]) -> Optional[str]:
    """找出設定檔裡來源（scheme、主機、port）與 ``origin`` 相同的那一台。"""
    if origin is None:
        return None
    for url in config.get("hosts") or {}:
        if _origin(url) == origin:
            return url
    return None


def host_for_ssh(config: Dict[str, Any], ssh_host: str) -> Optional[str]:
    """git remote 是 SSH 時，找出這個 SSH 主機對應的 Gitea 網址。"""
    wanted = ssh_host.lower()
    for url, entry in (config.get("hosts") or {}).items():
        origin = _origin(url)
        if (origin and origin[1] == wanted) or wanted in (entry.get("ssh_hosts") or []):
            return url
    return None


def _origin(url: str) -> Optional[tuple]:
    try:
        parsed = urllib.parse.urlsplit(url)
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    return (parsed.scheme, parsed.hostname.lower(), port or (443 if parsed.scheme == "https" else 80))


# --------------------------------------------------------------------------- secret store


def backend(config: Dict[str, Any]) -> str:
    """回傳 ``"keychain"`` 或 ``"file"``。"""
    chosen = config.get("secret_store")
    if chosen in ("keychain", "file"):
        return chosen
    return "keychain" if sys.platform == "darwin" and shutil.which("security") else "file"


def store_label(config: Dict[str, Any]) -> str:
    """給使用者看的 secret store 名稱。"""
    return "macOS 鑰匙圈" if backend(config) == "keychain" else f"{secrets_path()}（權限 0600）"


def _security(args: List[str]) -> "subprocess.CompletedProcess[str]":
    try:
        return subprocess.run(["security", *args], capture_output=True, text=True, check=False)
    except OSError:
        return subprocess.CompletedProcess(args, returncode=1, stdout="", stderr="")


def _secrets_load() -> Dict[str, str]:
    try:
        data = json.loads(secrets_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)} if isinstance(data, dict) else {}


def secret_store_problem(config: Dict[str, Any]) -> Optional[str]:
    """secret store 目前不能安全使用時，回傳要告訴使用者的原因。"""
    if backend(config) != "file" or os.name != "posix":
        return None
    path = secrets_path()
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        return None
    if mode & 0o077:
        return f"{path} 的權限太寬（其他使用者也讀得到），沒有使用裡面的 token；請執行 chmod 600 \"{path}\"。"
    return None


def read_token(config: Dict[str, Any], url: str) -> Optional[str]:
    """讀出某一台 Gitea 的 token；沒有、或存放的檔案權限不安全時回傳 ``None``。"""
    if backend(config) == "keychain":
        result = _security(["find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", url, "-w"])
        return (result.stdout.strip() or None) if result.returncode == 0 else None
    if secret_store_problem(config):
        return None
    return _secrets_load().get(url) or None


def write_token(config: Dict[str, Any], url: str, token: str) -> bool:
    """存入（覆蓋）某一台 Gitea 的 token。

    鑰匙圈後端沿用 feature-spec-builder 的寫法：``security add-generic-password -w`` 只能從參數接收內容，
    寫入的瞬間 token 會出現在行程列表裡，這是 Apple 工具的限制。
    """
    if backend(config) == "keychain":
        _security(["delete-generic-password", "-s", KEYCHAIN_SERVICE, "-a", url])
        result = _security(
            ["add-generic-password", "-s", KEYCHAIN_SERVICE, "-a", url, "-l", f"forge pr-review: {url}", "-w", token]
        )
        return result.returncode == 0
    data = _secrets_load()
    data[url] = token
    try:
        _write_private(secrets_path(), json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    except OSError:
        return False
    return True


def delete_token(config: Dict[str, Any], url: str) -> bool:
    """刪除某一台 Gitea 的 token；原本就沒有時回傳 ``False``。"""
    if backend(config) == "keychain":
        return _security(["delete-generic-password", "-s", KEYCHAIN_SERVICE, "-a", url]).returncode == 0
    data = _secrets_load()
    if url not in data:
        return False
    del data[url]
    try:
        if data:
            _write_private(secrets_path(), json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        else:
            secrets_path().unlink()
    except OSError:
        return False
    return True
