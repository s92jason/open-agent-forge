#!/usr/bin/env python3
"""「問 AI」的設定：連接了哪幾家、各自的網址與模型、token 放哪裡，以及每個專案選了哪一家。

存放位置（與 pr-review 其他設定同一個資料夾，``pr_config.config_dir()``）：

- ``ai.json``（權限 0600）：每一家不含祕密的設定，以及每個專案選了哪一家::

      {
        "version": 1,
        "providers": {
          "anthropic": {"base_url": "https://api.anthropic.com/v1", "model": "…", "token_saved": true, "effort": "high",
                        "max_context_tokens": 32000, "max_output_tokens": 16000, "timeout_seconds": 300}
        },
        "projects": {"<project id>": {"provider": "anthropic"}}
      }

- ``ai-models.json``：命令列工具的模型清單快取（鍵包含工具的版本，一天過期；按「重新查」就重撈）。可以刪，下次重查。
- token：用 ``pr_config.py`` 的 secret store（macOS 鑰匙圈，其他平台是權限 0600 的 ``secrets.json``）。
  帳號名稱是 ``ai:<供應者>@<網址的來源>``：開頭的 ``ai:`` 和 Gitea 的 token（帳號是網址）分開；
  綁著來源，所以使用者把網址改到別的主機時，舊的 token 不會跟著送過去（會被刪掉，要重新貼）。

**每個專案各自選**：沒選過就是「還沒選」，``connection_for_project`` 會拒絕送出，不會自己挑一家。
公司的專案不能因為使用者另外連了個人的供應商就被送過去（需求來源：「問 AI」規格第 4 節）。
專案的識別沿用 pr-review 的 project id（``pr_review.project_identity()``：git 的共用資料夾，同一個 repo 的每個 worktree 都一樣）。

這個模組不印任何 token；``provider_status`` 的結果也不含任何祕密。
"""
from __future__ import annotations

import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import pr_config as cfg  # noqa: E402
from pr_ai_cli import cli_status, list_cli_models  # noqa: E402
from pr_ai_http import is_loopback  # noqa: E402
from pr_ai_providers import Provider, all_providers, get_provider  # noqa: E402
from pr_ai_types import AiError, Connection  # noqa: E402
from pr_source import url_origin  # noqa: E402

SETTINGS_VERSION = 1
TOKEN_ACCOUNT_PREFIX = "ai:"
MODELS_CACHE_SECONDS = 86400  # 命令列工具的模型清單一天重查一次（工具換版本時馬上重查）
# 一次提問最多等多久：表單上的選項（秒）。Effort 調到 xhigh 以上時建議調長
TIMEOUT_CHOICES = (300, 600, 1200)
_EFFORT_RE = re.compile(r"[a-z]{2,16}")

# 會因人而異、可以設定的數值：(預設, 最小, 最大)
LIMITS: Dict[str, tuple] = {
    "max_context_tokens": (32000, 2000, 1_000_000),   # 一次最多附多少內容（approx_tokens 估）
    "max_output_tokens": (16000, 256, 128_000),       # Anthropic 格式的回答上限（max_tokens）
    "timeout_seconds": (300, 30, 3600),               # 一次提問最多等多久
}


def settings_path() -> Path:
    """設定檔的路徑。"""
    return cfg.config_dir() / "ai.json"


def _load() -> Dict[str, Any]:
    data: Dict[str, Any] = {"version": SETTINGS_VERSION, "providers": {}, "projects": {}}
    try:
        raw = json.loads(settings_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return data
    if not isinstance(raw, dict):
        return data
    for key in ("providers", "projects"):
        if isinstance(raw.get(key), dict):
            data[key] = {k: v for k, v in raw[key].items() if isinstance(k, str) and isinstance(v, dict)}
    return data


def _save(data: Dict[str, Any]) -> None:
    cfg.write_private(settings_path(), json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def _origin_text(url: str) -> str:
    origin = url_origin(url)
    return f"{origin[0]}://{origin[1]}:{origin[2]}" if origin else ""


# token 只能是可以放進 HTTP 標頭的可見 ASCII 字元：中間夾了換行、空白、零寬空白或全形字，多半是複製時多帶了東西，
# 而且組標頭時會丟出帶著 token 的例外（需求來源：獨立審查第 3 則）
_TOKEN_RE = re.compile(r"[\x21-\x7e]{1,4096}")


def valid_token(token: str) -> bool:
    """token 的格式能不能放進請求的標頭。"""
    return bool(_TOKEN_RE.fullmatch(token))


def token_account(provider_id: str, base_url: str) -> str:
    """鑰匙圈裡存這把 token 的帳號名稱：``ai:<供應者>@<scheme>://<主機>:<port>``。"""
    return f"{TOKEN_ACCOUNT_PREFIX}{provider_id}@{_origin_text(base_url)}"


def _number(entry: Dict[str, Any], key: str) -> int:
    default, low, high = LIMITS[key]
    value = entry.get(key)
    return int(value) if isinstance(value, int) and low <= value <= high else default


def _base_url(provider: Provider, entry: Dict[str, Any]) -> str:
    value = entry.get("base_url")
    return (value if isinstance(value, str) and value else provider.default_base_url).rstrip("/")


def valid_effort(provider: Provider, effort: str) -> bool:
    """這一家收不收這個 Effort：空字串（照預設）一定收；其餘要是文件上的級別，或查得到級別的那幾家目錄裡列的字（例如 codex 的新級別）。"""
    if effort == "":
        return True
    if not provider.efforts or not _EFFORT_RE.fullmatch(effort):
        return False
    return effort in provider.efforts or bool(provider.effort_lookup)


def _effort(provider: Provider, entry: Dict[str, Any]) -> str:
    value = entry.get("effort")
    return value if isinstance(value, str) and valid_effort(provider, value) else ""


def _missing(provider: Provider, entry: Dict[str, Any]) -> List[str]:
    """這一家還缺什麼才能用：``base_url``、``model``、``token``（命令列工具的安裝另外在狀態裡看）。"""
    missing: List[str] = []
    if provider.needs_base_url and not _base_url(provider, entry):
        missing.append("base_url")
    if provider.transport != "cli" and not entry.get("model"):
        missing.append("model")
    if provider.token == "required" and not entry.get("token_saved"):
        missing.append("token")
    return missing


def _validate_url(provider: Provider, url: str, with_token: bool) -> str:
    """檢查使用者填的網址；不合格時丟出 ``AiError``（cause 是 ``bad_url``）。"""
    url = url.strip().rstrip("/")
    origin = url_origin(url)
    if origin is None or "@" in url.split("//", 1)[-1].split("/", 1)[0]:
        raise AiError("bad_url", "網址要是 http:// 或 https:// 開頭的網址，而且不能在網址裡放帳號密碼。")
    if "?" in url or "#" in url:
        raise AiError("bad_url", "網址不能帶 ? 或 # 後面的參數；填到 /v1 這一層就好。")
    if with_token and origin[0] != "https" and not is_loopback(url):
        raise AiError("bad_url", "要帶 token 的網址一定要是 https（這台電腦自己的 localhost 除外），不然 token 會以明碼在網路上傳送。")
    return url


def save_provider(
    provider_id: str,
    *,
    base_url: Optional[str] = None,
    model: Optional[str] = None,
    token: Optional[str] = None,
    max_context_tokens: Optional[int] = None,
    max_output_tokens: Optional[int] = None,
    timeout_seconds: Optional[int] = None,
    effort: Optional[str] = None,
) -> Dict[str, Any]:
    """新增或修改一家的設定，``None`` 的欄位不動；回傳這一家的狀態（:func:`provider_status` 的一列）。

    ``effort`` 是推理強度，空字串是「照預設」（不送這個參數）；只收那一家文件上的級別（``Provider.efforts``）。

    ``token`` 給空字串代表刪掉已存的 token。網址的來源改了，舊的 token 會被刪掉（它是綁著舊來源存的）。
    命令列工具的列只能設定模型：要執行什麼指令寫死在程式裡，不能從這裡指定。
    """
    provider = get_provider(provider_id)
    if provider is None:
        raise AiError("unknown_provider", f"不認得「{provider_id}」這一家。")
    if provider.transport == "cli" and (base_url or token):
        raise AiError("bad_request", f"{provider.name} 用它自己的登入，不能設定網址或 token。")
    if token and provider.token == "none":
        raise AiError("bad_request", f"{provider.name} 不用 token。")
    if token and token.strip() and not valid_token(token.strip()):
        # 不回顯 token 的任何部分
        raise AiError("bad_request", "token 裡有空白、換行或全形字元，可能是複製時多帶了東西。請重新複製一次再貼上。")

    data = _load()
    entry = dict(data["providers"].get(provider_id) or {})
    old_url = _base_url(provider, entry) if provider.needs_base_url else ""
    if base_url is not None and provider.needs_base_url:
        entry["base_url"] = base_url.strip().rstrip("/")
    new_url = _base_url(provider, entry) if provider.needs_base_url else ""
    if provider.needs_base_url and not new_url:
        raise AiError("bad_url", f"{provider.name} 要填網址，例如 {provider.base_url_hint}。")
    # 網址的來源改了，綁著舊來源的 token 不能跟過去
    origin_changed = bool(old_url) and _origin_text(old_url) != _origin_text(new_url)
    keeps_old_token = bool(entry.get("token_saved")) and not origin_changed and token is None
    if provider.needs_base_url:
        checked = _validate_url(provider, new_url, with_token=bool(token) or keeps_old_token)
        if base_url is not None:
            entry["base_url"] = checked

    if model is not None:
        model = model.strip()
        if len(model) > 200 or any(ord(ch) < 32 for ch in model):
            raise AiError("bad_request", "模型名稱的格式不對。")
        entry["model"] = model
    if effort is not None:
        if not isinstance(effort, str) or not valid_effort(provider, effort.strip()):
            raise AiError("bad_request", f"{provider.name} 不收這個 Effort。")
        entry["effort"] = effort.strip()
    for key, value in (("max_context_tokens", max_context_tokens), ("max_output_tokens", max_output_tokens),
                       ("timeout_seconds", timeout_seconds)):
        if value is not None:
            _, low, high = LIMITS[key]
            if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
                raise AiError("bad_request", f"{key} 要是 {low} 到 {high} 之間的整數。")
            entry[key] = value

    config = cfg.load_config()
    if origin_changed and entry.get("token_saved"):
        cfg.delete_token(config, token_account(provider_id, old_url))
        entry["token_saved"] = False
    if token is not None and provider.needs_base_url:
        account = token_account(provider_id, new_url)
        if token.strip():
            if not cfg.write_token(config, account, token.strip()):
                raise AiError("bad_request", f"token 沒有存進 {cfg.store_label(config)}。")
            entry["token_saved"] = True
        else:
            cfg.delete_token(config, account)
            entry["token_saved"] = False
    data["providers"][provider_id] = entry
    _save(data)
    row = _status_row(provider, entry, None, check_cli=False)
    # 選了這一列的專案：改了網址或 token 之後，這些專案的問題也會改送到新的地方，頁面應該提示使用者（獨立審查第 10 則）
    row["used_by_projects"] = sorted(pid for pid, choice in data["projects"].items() if choice.get("provider") == provider_id)
    return row


def remove_provider(provider_id: str) -> bool:
    """移除一家的設定與 token，並取消選了它的專案；原本就沒有時回傳 ``False``。"""
    provider = get_provider(provider_id)
    data = _load()
    entry = data["providers"].pop(provider_id, None)
    if entry is None:
        return False
    if provider is not None and provider.needs_base_url and entry.get("token_saved"):
        cfg.delete_token(cfg.load_config(), token_account(provider_id, _base_url(provider, entry)))
    data["projects"] = {pid: choice for pid, choice in data["projects"].items() if choice.get("provider") != provider_id}
    _save(data)
    return True


def choose_provider(project_id: str, provider_id: Optional[str]) -> None:
    """記住這個專案要問哪一家；``None`` 代表取消選擇（回到「還沒選」）。"""
    if not project_id:
        raise AiError("bad_request", "沒有專案的識別。")
    data = _load()
    if provider_id is None:
        data["projects"].pop(project_id, None)
    else:
        if get_provider(provider_id) is None:
            raise AiError("unknown_provider", f"不認得「{provider_id}」這一家。")
        if provider_id not in data["providers"]:
            raise AiError("not_configured", "這一家還沒有設定，先連接它再選。")
        data["projects"][project_id] = {"provider": provider_id}
    _save(data)


def chosen_provider(project_id: str) -> Optional[str]:
    """這個專案選了哪一家；沒選過時回傳 None（不會自己挑一個預設）。"""
    choice = _load()["projects"].get(project_id) or {}
    provider_id = choice.get("provider")
    return provider_id if isinstance(provider_id, str) and provider_id else None


def _status_row(provider: Provider, entry: Optional[Dict[str, Any]], chosen: Optional[str],
                check_cli: bool) -> Dict[str, Any]:
    configured = entry is not None
    entry = entry or {}
    row: Dict[str, Any] = {
        "id": provider.id, "name": provider.name, "transport": provider.transport,
        "configured": configured,
        "base_url": _base_url(provider, entry) if provider.needs_base_url else "",
        "base_url_hint": provider.base_url_hint or provider.default_base_url,
        "model": str(entry.get("model") or ""),
        "models": provider.models, "token": provider.token, "token_saved": bool(entry.get("token_saved")),
        "token_url": provider.token_url, "docs": list(provider.docs), "note": provider.note,
        "max_context_tokens": _number(entry, "max_context_tokens"),
        "max_output_tokens": _number(entry, "max_output_tokens"),
        "timeout_seconds": _number(entry, "timeout_seconds"),
        "selected": chosen == provider.id,
        # Effort：目前選的（空字串＝照預設）、文件上的級別（空的＝這一家不提供）、查不查得到每個模型支援哪幾級、工具會不會自己降級
        "effort": _effort(provider, entry), "efforts": list(provider.efforts),
        "effort_lookup": bool(provider.effort_lookup), "effort_self_downgrade": provider.effort_self_downgrade,
    }
    missing = ([] if configured else ["connect"]) + _missing(provider, entry)
    if provider.transport == "cli":
        status = cli_status(provider.cli, check_version=check_cli)
        row.update(installed=status["installed"], version=status["version"], login_hint=provider.login_hint)
        if not status["installed"]:
            missing.append("install")
        if status["message"]:
            row["message"] = status["message"]
    row["missing"] = missing
    row["ready"] = not missing
    return row


def provider_status(project_id: Optional[str] = None, check_cli: bool = True) -> Dict[str, Any]:
    """列出每一家的狀態（不含任何祕密），以及這個專案選了哪一家。

    回傳 ``{"selected": <id 或 None>, "providers": [...]}``；每一列有 ``configured``（連接了沒）、
    ``missing``（還缺什麼：``connect``、``base_url``、``model``、``token``、``install``）、``ready``（可以問了沒），
    命令列工具另外有 ``installed`` 與 ``version``（``check_cli`` 為 False 時不執行 ``--version``）。
    """
    data = _load()
    chosen = chosen_provider(project_id) if project_id else None
    rows = [_status_row(p, data["providers"].get(p.id), chosen, check_cli) for p in all_providers()]
    return {"selected": chosen, "providers": rows}


def connection_for(provider_id: str, *, require_model: bool = True) -> Connection:
    """組出某一家的連線設定（含 token）。缺東西時丟出 ``AiError``（cause 是 ``not_configured``）。

    ``require_model`` 為 False 時不檢查模型（查模型清單時還沒有選模型）。
    """
    provider = get_provider(provider_id)
    if provider is None:
        raise AiError("unknown_provider", f"不認得「{provider_id}」這一家。")
    entry = _load()["providers"].get(provider_id)
    if entry is None:
        raise AiError("not_configured", f"{provider.name} 還沒有連接。")
    missing = [item for item in _missing(provider, entry) if require_model or item != "model"]
    if missing:
        names = {"base_url": "網址", "model": "模型", "token": "token"}
        raise AiError("not_configured", f"{provider.name} 還缺{'、'.join(names.get(m, m) for m in missing)}。")
    base_url = _base_url(provider, entry) if provider.needs_base_url else ""
    token: Optional[str] = None
    if provider.needs_base_url and entry.get("token_saved"):
        config = cfg.load_config()
        token = cfg.read_token(config, token_account(provider_id, base_url))
        if token and not valid_token(token):
            raise AiError("not_configured", f"存的 {provider.name} token 格式不對（含空白、換行或全形字元），請重新貼一次。")
        if not token:
            problem = cfg.secret_store_problem(config)
            raise AiError("not_configured", problem or f"設定裡記著 {provider.name} 有 token，但 {cfg.store_label(config)} 裡找不到；請重新貼一次。")
    return Connection(
        provider=provider, base_url=base_url, model=str(entry.get("model") or ""), token=token,
        max_output_tokens=_number(entry, "max_output_tokens"), timeout=float(_number(entry, "timeout_seconds")),
        effort=_effort(provider, entry),
    )


def connection_for_project(project_id: str) -> Connection:
    """這個專案選的那一家的連線設定；沒選過就丟出 ``AiError``（cause 是 ``not_selected``），不會送給任何一家。"""
    provider_id = chosen_provider(project_id) if project_id else None
    if provider_id is None:
        raise AiError("not_selected", "這個專案還沒有選要問哪一家 AI。請先在設定裡選一家；不同專案要各自選。")
    return connection_for(provider_id)


def max_context_tokens(provider_id: str) -> int:
    """這一家設定的內容上限（沒設定時是預設值）。"""
    return _number(_load()["providers"].get(provider_id) or {}, "max_context_tokens")


def projects_using(provider_id: str) -> List[str]:
    """選了這一家的專案（移除或改設定之前，頁面要告訴使用者會影響幾個專案）。"""
    return sorted(pid for pid, choice in _load()["projects"].items() if choice.get("provider") == provider_id)


def provider_summary(provider_id: str) -> Optional[Dict[str, str]]:
    """這一家的顯示名稱與設定的模型（``{"id", "name", "model"}``），給頁面寫「會送到：…」與每一輪回答的出處。

    不讀鑰匙圈、不含任何祕密；不認得這一家時回傳 None。
    （需求來源：「問 AI」頁面規格——輸入框旁邊永遠寫著會送到哪一家，回答標明是哪一家回的）
    """
    provider = get_provider(provider_id)
    if provider is None:
        return None
    entry = _load()["providers"].get(provider_id) or {}
    return {"id": provider.id, "name": provider.name, "model": str(entry.get("model") or ""), "effort": _effort(provider, entry)}


def _models_cache_path() -> Path:
    return cfg.config_dir() / "ai-models.json"


def cli_models(provider: Provider, refresh: bool = False) -> Dict[str, Any]:
    """命令列工具的模型清單，加上 ``fetched_at``（什麼時候讀的）與 ``cached``（是不是沿用快取）。

    快取的鍵包含工具的版本（只跑 ``--version``，不花額度），一天過期；``refresh`` 是使用者按了「重新查」。
    列不出來時丟出 :class:`AiError`。
    """
    version = cli_status(provider.cli)["version"]
    try:
        cache = json.loads(_models_cache_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    cache = cache if isinstance(cache, dict) else {}
    hit = cache.get(provider.cli)
    if (
        not refresh and isinstance(hit, dict) and hit.get("version") == version and isinstance(hit.get("models"), list)
        and isinstance(hit.get("at"), (int, float)) and time.time() - hit["at"] < MODELS_CACHE_SECONDS
    ):
        return {**hit, "cached": True, "fetched_at": _iso(hit["at"])}
    listed = list_cli_models(provider.cli)
    now = time.time()
    cache[provider.cli] = {"version": version, "at": now, "models": listed["models"], "note": listed.get("note", ""),
                           "source": listed.get("source", "")}
    try:
        cfg.write_private(_models_cache_path(), json.dumps(cache, ensure_ascii=False, indent=2) + "\n")
    except OSError:
        pass  # 存不起來只是下次重查
    return {**cache[provider.cli], "cached": False, "fetched_at": _iso(now)}


def _iso(moment: float) -> str:
    return datetime.fromtimestamp(moment, timezone.utc).isoformat(timespec="seconds")
