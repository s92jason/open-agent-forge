#!/usr/bin/env python3
"""「回報問題」與「我的回報」：開一張填好的 GitHub 回報表單、記下回報編號、不登入讀公開的 issue 看進度。

需求來源：2026-12-17 定案的「回報→自動修」第 3 步。設計上的幾條界線：

- **頁面與命令列共用同一個產生器**（:func:`build_report`）：頁面打不開時，命令列出錯也給同一條連結。
- **送出的是使用者自己**：這裡只產生網址，表單在 GitHub 上由使用者看過、自己按送出；不用 token，也不替他送。
- **公開前先遮**：這台電腦的 Gitea 主機名、owner／repo 名、專案資料夾與家目錄換成代稱（:func:`masker`），
  憑證照「問 AI」的 ``pr_ai_redact`` 遮。只有使用者自己寫或錯誤訊息這種自由文字會遮，版本與環境本來就不含這些。
- **約定只有一份**：標籤、表單欄位 id、回報編號的格式都讀 ``references/feedback.json``；公開庫的表單與 workflow、
  私人庫的自動修也照它（repo 級的測試檢查一致）。回報送到哪個 repo 也寫在那裡，拿去用的人改成自己的 repo。
- **不登入讀 GitHub 每個對外 IP 每小時 60 次**，辦公室常共用一個 IP：一次只發一個請求（列出所有回報的 issue，
  在本機用回報編號認出自己的），結果快取 :data:`STATUS_TTL_SECONDS` 秒；沒有回報、或回報都已經結束而且看過時不發請求。
- **長期狀態放 XDG data**（回報編號是之後認 issue 的唯一線索，刪了就認不出來），不放 ``.ai-artifacts/``。
  快取（``issues.json``）可以隨時刪，下一次重查。
"""
from __future__ import annotations

import json
import platform
import re
import secrets
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

import pr_config as cfg
import pr_state as rs
from pr_ai_redact import redact_text
from pr_source import parse_remote_url

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_DIR = SCRIPT_DIR.parent
CONTRACT_PATH = SKILL_DIR / "references" / "feedback.json"
GITHUB_WEB = "https://github.com"
GITHUB_API = "https://api.github.com"
# 我的回報：查過的結果留多久（秒）。不登入每小時只有 60 次，辦公室共用 IP 時要省著用
STATUS_TTL_SECONDS = 300
# 「重新查」最短間隔：按了也不會比這更頻繁
MIN_REFRESH_SECONDS = 60
# 開了表單卻沒送出的回報編號留幾天（之後從清單拿掉）
UNSENT_DAYS = 3
# 同一個錯誤在這段時間內再產生連結時沿用同一個回報編號，免得出錯幾次就多幾個沒送出的編號
REUSE_SECONDS = 600
# 帶進表單的「最近一次的錯誤」要多新
ERROR_FRESH_SECONDS = 7 * 86400
MAX_ERROR_CHARS = 4000
# GitHub 的網址太長會被拒絕；留一點餘裕
MAX_URL_CHARS = 7000
REPORTS_FILE = "reports.json"
CACHE_FILE = "issues.json"
ERROR_FILE = "last-error.json"
SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


# --------------------------------------------------------------------------- 約定與存放的位置


def contract() -> Dict[str, Any]:
    """讀約定檔（references/feedback.json）。"""
    return json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))


def feedback_dir() -> Path:
    """回報的長期狀態與快取放在這裡（XDG data）。"""
    return cfg.config_dir() / "feedback"


def _label(spec: Dict[str, Any], key: str) -> str:
    """約定裡某個標籤的文字（``target`` 是這個 skill 的目標標籤，表單會自動加上）。"""
    return str(spec["labels"][key])


def report_id_re(spec: Dict[str, Any]) -> "re.Pattern[str]":
    """回報編號的格式（由約定的前綴、字母表與分組組出來）。"""
    rid = spec["report_id"]
    alphabet = re.escape(str(rid["alphabet"]))
    return re.compile(re.escape(str(rid["prefix"])) + "-".join(f"[{alphabet}]{{{int(n)}}}" for n in rid["groups"]))


def new_report_id(spec: Dict[str, Any]) -> str:
    """隨機的回報編號，例如 ``PRR-7K3M-Q9XA``。"""
    rid = spec["report_id"]
    alphabet = str(rid["alphabet"])
    groups = ["".join(secrets.choice(alphabet) for _ in range(int(n))) for n in rid["groups"]]
    return str(rid["prefix"]) + "-".join(groups)


def plugin_version() -> Optional[str]:
    """裝著的版本：plugin 佈局讀 ``.claude-plugin/plugin.json``；攤平或匯出安裝的佈局讀不到，回傳 None。"""
    manifest = SKILL_DIR.parent.parent / ".claude-plugin" / "plugin.json"
    try:
        version = json.loads(manifest.read_text(encoding="utf-8")).get("version")
    except (OSError, ValueError, AttributeError):
        return None
    return version if isinstance(version, str) and SEMVER.match(version) else None


def version_tuple(text: Optional[str]) -> Optional[Tuple[int, int, int]]:
    match = SEMVER.match(text or "")
    return (int(match.group(1)), int(match.group(2)), int(match.group(3))) if match else None


def code_fingerprint() -> str:
    """讀不到版本時，用程式的指紋讓維護者分得出是哪一版（同 ``pr_review.code_version`` 的算法，只算這個資料夾）。"""
    import hashlib

    digest = hashlib.sha256()
    for path in sorted(SCRIPT_DIR.glob("*.py")):
        digest.update(path.name.encode("utf-8") + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()[:12]


# --------------------------------------------------------------------------- 遮蔽


def _git_remotes(folder: Path) -> List[str]:
    """這個專案 remote 的網址，照設定檔裡原本寫的，加上 ``insteadOf`` 改寫的兩邊。

    ``git remote -v`` 會套用 ``insteadOf`` 改寫、看不到真的主機名；設定檔裡 remote 寫的可能是改寫後的短網址，
    真正的主機寫在 ``url.<真的網址>.insteadOf``。兩邊都收，認不出 owner／repo 的（例如本機路徑）之後會略過。"""
    urls: List[str] = []
    for pattern in (r"^remote\..*\.(push)?url$", r"^url\..*\.(push)?insteadof$"):
        try:
            result = subprocess.run(["git", "-C", str(folder), "config", "--get-regexp", pattern],
                                    capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            continue
        for line in result.stdout.splitlines():
            parts = line.split(None, 1)
            if len(parts) != 2:
                continue
            key, value = parts
            urls.append(value.strip())
            if key.lower().startswith("url.") and key.lower().endswith("insteadof"):
                urls.append(key[len("url."):key.lower().rindex(".")])  # url.<這一段>.insteadOf
    return urls


def _host_of(url: str) -> Optional[str]:
    """網址裡的主機名（``https://host/…``、``ssh://user@host/…``、``user@host:path``）；本機路徑回傳 None。"""
    text = url.strip()
    if "://" in text:
        return urllib.parse.urlsplit(text).hostname
    match = re.match(r"^(?:[^@/\s]+@)?([A-Za-z0-9.\-]+\.[A-Za-z]{2,}):", text)
    return match.group(1).lower() if match else None


def _site(host: str) -> Optional[str]:
    """主機名的網域（最後兩段）：``git.corp.example`` → ``corp.example``。IP 或只有一段時沒有。"""
    labels = host.split(".")
    if len(labels) < 3 or all(label.isdigit() for label in labels):
        return None
    return ".".join(labels[-2:])


def masker(repo_paths: Iterable[Path] = (), home: Optional[Path] = None) -> Callable[[str], str]:
    """回傳一個把這台電腦的名稱換成代稱的函式。

    換掉的：Gitea 的網址與主機名（含 SSH 的別名、insteadOf 改寫的兩邊），以及同一個網域底下的其他主機；
    每個專案 remote 的 owner／repo（後面接 ``-``、``_`` 的也算，例如 ``shop-android``）；專案資料夾的路徑；家目錄。
    文字裡有 URL 編碼（``%2F``）時先解碼再換，編碼過的名稱藏不住。
    同一個名稱每次都換成同一個代稱（例如 ``gitea-1.example``、``owner-1/repo-1``），維護者看得出是不是同一台、同一個專案。
    遮不到的：駝峰式寫在一起的名稱（``AcmeBilling``）、跟名稱無關的公司內部用語。所以表單與頁面都提醒送出前再看一次。
    """
    hosts: List[str] = []
    pairs: List[Tuple[str, str]] = []
    folders: List[str] = []
    config = cfg.load_config()
    for url, entry in (config.get("hosts") or {}).items():
        hosts.append(url)
        for alias in (entry or {}).get("ssh_hosts") or []:
            hosts.append(alias)
    seen_paths = set()
    for path in [*repo_paths, *[Path(p["path"]) for p in cfg.load_projects()]]:
        text = str(path)
        if text in seen_paths:
            continue
        seen_paths.add(text)
        folders.append(text)
        for url in _git_remotes(path):
            remote = parse_remote_url("remote", url)
            if remote is None:
                host = _host_of(url)  # 只有主機、沒有 owner/repo 的（例如 insteadOf 的那一段）：至少把主機換掉
                if host:
                    hosts.append(host)
                continue
            hosts.append(remote.host)
            if remote.web_base:
                hosts.append(remote.web_base)
            pairs.append((remote.owner, remote.repo))

    replacements: List[Tuple[str, str, str]] = []  # (原文, 代稱, 種類：text／host／name)
    host_names: Dict[str, str] = {}
    sites: Dict[str, str] = {}
    for item in hosts:
        parsed = urllib.parse.urlsplit(item if "://" in item else f"//{item}")
        name = (parsed.hostname or "").lower()
        if not name:
            continue
        alias = host_names.setdefault(name, f"gitea-{len(host_names) + 1}.example")
        if "://" in item:
            replacements.append((item.rstrip("/"), f"https://{alias}", "text"))
        replacements.append((name, alias, "host"))
        site = _site(name)
        if site:
            sites.setdefault(site, f"internal-{len(sites) + 1}.example")
    owners: Dict[str, str] = {}
    repos: Dict[str, str] = {}
    for owner, repo in pairs:
        o = owners.setdefault(owner.lower(), f"owner-{len(owners) + 1}")
        r = repos.setdefault(repo.lower(), f"repo-{len(repos) + 1}")
        replacements.append((f"{owner}/{repo}", f"{o}/{r}", "name"))
    for name, alias in [*owners.items(), *repos.items()]:
        if len(name) >= 3:
            replacements.append((name, alias, "name"))
    for index, folder in enumerate(sorted(set(folders), key=len, reverse=True), 1):
        if len(folder) > 1:
            replacements.append((folder, f"<專案{index}>", "text"))
    home_text = str(home or Path.home())
    if len(home_text) > 1:
        replacements.append((home_text, "~", "text"))
    # 長的先換：網址先於主機名、owner/repo 先於單獨的 owner
    replacements.sort(key=lambda item: len(item[0]), reverse=True)
    patterns = []
    for original, alias, kind in replacements:
        body = re.escape(original)
        if kind == "host":
            body = rf"(?<![A-Za-z0-9_.\-]){body}(?![A-Za-z0-9_\-])"
        elif kind == "name":
            # 名稱接在 - 或 _ 後面、前面也算（shop-android、my_shop）；只有連在英數字中間的不換
            body = rf"(?<![A-Za-z0-9]){body}(?![A-Za-z0-9])"
        patterns.append((re.compile(body, re.IGNORECASE), alias))
    # 同一個網域底下的其他主機（x.git.corp.example、corp.example 本身）：主機名換完之後再換
    for site, alias in sorted(sites.items(), key=lambda item: len(item[0]), reverse=True):
        patterns.append((re.compile(rf"(?<![A-Za-z0-9_\-])(?:[A-Za-z0-9\-]+\.)*{re.escape(site)}(?![A-Za-z0-9_\-])",
                                    re.IGNORECASE), alias))

    def apply(text: str) -> str:
        if re.search(r"%[0-9A-Fa-f]{2}", text):
            text = urllib.parse.unquote(text)
        for pattern, alias in patterns:
            text = pattern.sub(alias, text)
        return text

    return apply


def clean(text: str, mask: Callable[[str], str]) -> str:
    """公開前的處理：先遮憑證，再換掉名稱。"""
    return mask(redact_text(text or ""))


# --------------------------------------------------------------------------- 最近一次的錯誤


def record_error(message: str, where: str) -> None:
    """記下最近一次的錯誤（只留一筆），給「回報問題」帶進表單。寫之前先遮憑證；失敗也不影響原本的流程。"""
    try:
        text = redact_text(str(message or "").strip())[-MAX_ERROR_CHARS:]
        if not text:
            return
        rs.write_json_atomic(feedback_dir() / ERROR_FILE, {"at": rs.now_iso(), "where": where[:40], "message": text})
    except Exception:  # noqa: BLE001 - 記不下來只是表單少帶一段
        pass


def last_error(now: Optional[float] = None) -> Optional[Dict[str, str]]:
    """最近一次的錯誤；超過 :data:`ERROR_FRESH_SECONDS` 的不帶。"""
    raw = rs.read_json(feedback_dir() / ERROR_FILE)
    if not isinstance(raw, dict) or not isinstance(raw.get("message"), str):
        return None
    try:
        at = datetime.fromisoformat(str(raw.get("at")).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None
    if (now if now is not None else time.time()) - at > ERROR_FRESH_SECONDS:
        return None
    return {"at": str(raw.get("at")), "where": str(raw.get("where") or ""), "message": raw["message"]}


# --------------------------------------------------------------------------- 本機記下的回報


def load_reports() -> List[Dict[str, Any]]:
    """記下的回報（新的在前）。"""
    raw = rs.read_json(feedback_dir() / REPORTS_FILE)
    items = raw.get("reports") if isinstance(raw, dict) else None
    return [item for item in items or [] if isinstance(item, dict) and isinstance(item.get("id"), str)]


def save_reports(reports: List[Dict[str, Any]]) -> None:
    rs.write_json_atomic(feedback_dir() / REPORTS_FILE, {"schema_version": 1, "reports": reports})


# 頁面會同時送好幾個請求（查進度、準備回報、移除）；先讀再整份寫回的地方都要排隊，不然後寫的會蓋掉先寫的
_REPORTS_LOCK = threading.RLock()


def _age_seconds(iso: Any, now: float) -> float:
    try:
        return now - datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return float("inf")


def _prune(reports: List[Dict[str, Any]], now: float) -> List[Dict[str, Any]]:
    """開了表單卻一直沒在 GitHub 上出現的編號，幾天後拿掉。"""
    return [r for r in reports if r.get("issue") or _age_seconds(r.get("created_at"), now) < UNSENT_DAYS * 86400]


def remove_report(report_id: str) -> bool:
    """從「我的回報」拿掉一則（只刪本機的紀錄，GitHub 上的 issue 不動）。"""
    with _REPORTS_LOCK:
        reports = load_reports()
        kept = [r for r in reports if r.get("id") != report_id]
        if len(kept) == len(reports):
            return False
        save_reports(kept)
        return True


# --------------------------------------------------------------------------- 產生回報的網址


def environment_text(gitea_version: Optional[str] = None) -> str:
    """作業系統、Python、Gitea 的版本（不含電腦名稱與使用者名稱）。"""
    system = platform.system()
    if system == "Darwin":
        release = platform.mac_ver()[0] or platform.release()
        os_text = f"macOS {release}"
    else:
        os_text = f"{system} {platform.release()}".strip()
    parts = [f"{os_text}（{platform.machine()}）", f"Python {platform.python_version()}"]
    if gitea_version and re.fullmatch(r"[0-9A-Za-z.+\-]{1,40}", gitea_version):
        parts.append(f"Gitea {gitea_version}")
    return "、".join(parts)


def version_text() -> str:
    spec = contract()
    version = plugin_version()
    name = str(spec["plugin"]["name"])
    return f"{name} {version}" if version else f"{name}（讀不到版本，程式指紋 {code_fingerprint()}）"


def issue_url(spec: Dict[str, Any], fields: Dict[str, str], title: str) -> Tuple[str, bool]:
    """組出預先填好的表單網址。太長時從錯誤訊息的開頭砍（留最後面，通常是最有用的），回傳（網址, 有沒有砍）。"""
    base = f"{GITHUB_WEB}/{spec['repo']}/issues/new"

    def build(values: Dict[str, str]) -> str:
        query = {"template": spec["template"], "title": title}
        query.update({key: value for key, value in values.items() if value})
        return base + "?" + urllib.parse.urlencode(query, quote_via=urllib.parse.quote)

    url = build(fields)
    if len(url) <= MAX_URL_CHARS:
        return url, False
    values = dict(fields)
    for key in ("error", "actual", "steps", "expected"):
        text = values.get(key, "")
        while text and len(build(values)) > MAX_URL_CHARS:
            text = text[len(text) // 4 + 1:]
            values[key] = ("（太長，只留最後的部分）\n" + text) if text else ""
        if len(build(values)) <= MAX_URL_CHARS:
            break
    return build(values), True


def build_report(*, repo_paths: Iterable[Path] = (), gitea_version: Optional[str] = None, where: str = "",
                 now: Optional[float] = None) -> Dict[str, Any]:
    """產生一則回報：回報編號（記在本機）、預先填好的表單網址、表單會帶上的內容（給頁面先看一次）。"""
    spec = contract()
    moment = time.time() if now is None else now
    mask = masker(repo_paths)
    error = last_error(moment)
    error_text = ""
    if error:
        error_text = clean(error["message"], mask)
        stamp = error["at"].replace("T", " ")[:16]
        error_text = f"（{stamp}，{error['where'] or '不明'}）\n{error_text}"
    fields = {
        "version": version_text(),
        "environment": environment_text(gitea_version),
        "error": error_text,
    }
    with _REPORTS_LOCK:
        reports = _prune(load_reports(), moment)
        reuse = next((r for r in reports if not r.get("issue") and _age_seconds(r.get("created_at"), moment) < REUSE_SECONDS
                      and r.get("error_at") == (error or {}).get("at")), None)
        report_id = str(reuse["id"]) if reuse else new_report_id(spec)
        if reuse is None:
            reports.insert(0, {"id": report_id, "created_at": datetime.fromtimestamp(moment, timezone.utc).isoformat(timespec="seconds"),
                               "where": where[:40], "error_at": (error or {}).get("at"), "issue": None, "url": None, "seen": None})
        save_reports(reports)
    fields["report_id"] = report_id
    title = str(spec["title_prefix"])
    url, cut = issue_url(spec, fields, title)
    return {"ok": True, "report_id": report_id, "url": url, "truncated": cut, "fields": fields, "repo": spec["repo"]}


def report_url_or_none(**kwargs: Any) -> Optional[str]:
    """出錯時給的回報連結；連產生連結都失敗就不給（不能讓回報本身擋住原本的錯誤訊息）。"""
    try:
        return str(build_report(**kwargs)["url"])
    except Exception:  # noqa: BLE001
        return None


# --------------------------------------------------------------------------- 我的回報


def status_of(item: Optional[Dict[str, Any]], spec: Dict[str, Any], installed: Optional[str]) -> Dict[str, Any]:
    """一則回報現在的進度（``key``），以及修好的版本、要不要更新。

    ``key``：``not_found`` 還沒在 GitHub 上看到、``received`` 已收到、``running`` 修正中、``pr_open`` 已經有修正等維護者確認、
    ``fixed`` 已修好、``needs_info`` 需要更多資訊、``maintainer`` 要維護者親自處理、``closed`` 關掉了但不是修好。
    """
    if item is None:
        return {"key": "not_found"}
    labels = set(item.get("labels") or [])
    prefix = str(spec["labels"]["fixed_in_prefix"])
    fixed_versions = sorted((v for v in (name[len(prefix):] for name in labels if name.startswith(prefix)) if version_tuple(v)),
                            key=lambda v: version_tuple(v) or (0, 0, 0))
    if item.get("state") == "closed":
        if fixed_versions or item.get("state_reason") in (None, "completed"):
            version = fixed_versions[-1] if fixed_versions else None
            have, want = version_tuple(installed), version_tuple(version)
            update = None if have is None or want is None else have < want
            return {"key": "fixed", "version": version, "update": update}
        return {"key": "closed"}
    for key, status in (("needs_maintainer", "maintainer"), ("needs_info", "needs_info"), ("pr_open", "pr_open"),
                        ("running", "running")):
        if _label(spec, key) in labels:
            return {"key": status}
    return {"key": "received"}


def _seen_key(status: Dict[str, Any]) -> str:
    return f"{status['key']}:{status.get('version') or ''}"


def _read_cache(repo: str) -> Optional[Dict[str, Any]]:
    raw = rs.read_json(feedback_dir() / CACHE_FILE)
    return raw if isinstance(raw, dict) and raw.get("repo") == repo else None


def _fetch(spec: Dict[str, Any], opener: Callable[..., Any]) -> Dict[str, Any]:
    """一個請求：列出公開庫裡這個 skill 的所有回報（帶著目標標籤的 issue，不論開或關），只留認進度要的欄位與回報編號。"""
    query = urllib.parse.urlencode({"labels": _label(spec, "target"), "state": "all", "per_page": "100",
                                    "sort": "updated", "direction": "desc"})
    request = urllib.request.Request(f"{GITHUB_API}/repos/{spec['repo']}/issues?{query}")
    request.add_header("Accept", "application/vnd.github+json")
    request.add_header("User-Agent", "forge-pr-review")
    pattern = report_id_re(spec)
    with opener(request, timeout=10) as response:
        payload = json.loads(response.read().decode("utf-8"))
    items: Dict[str, Dict[str, Any]] = {}
    for issue in payload if isinstance(payload, list) else []:
        if not isinstance(issue, dict) or "pull_request" in issue:
            continue
        found = pattern.search(str(issue.get("body") or ""))
        if not found or found.group(0) in items and items[found.group(0)]["number"] < issue.get("number", 0):
            continue  # 同一個編號出現在好幾則時，認最早開的那一則
        items[found.group(0)] = {
            "number": issue.get("number"), "url": issue.get("html_url"), "state": issue.get("state"),
            "state_reason": issue.get("state_reason"),
            "labels": [str(label.get("name")) for label in issue.get("labels") or [] if isinstance(label, dict)],
        }
    return items


def _needs_lookup(reports: List[Dict[str, Any]], spec: Dict[str, Any]) -> bool:
    """還有可能變的回報才要查：已修好或關掉、而且看過的不用再查。"""
    return any(not str(r.get("seen") or "").startswith(("fixed:", "closed:")) for r in reports)


def report_statuses(*, force: bool = False, now: Optional[float] = None,
                    opener: Callable[..., Any] = urllib.request.urlopen) -> Dict[str, Any]:
    """「我的回報」：每一則的進度。最多發一個請求，結果快取 :data:`STATUS_TTL_SECONDS` 秒。

    ``force``（使用者按「重新查」）會略過快取，但離上次查不到 :data:`MIN_REFRESH_SECONDS` 秒時照樣用快取。
    查不到時（被限流、沒網路）照樣列出每一則，``error`` 寫原因，每一則附 issue 或搜尋的連結。
    """
    spec = contract()
    moment = time.time() if now is None else now
    reports = _prune(load_reports(), moment)
    installed = plugin_version()
    result: Dict[str, Any] = {"ok": True, "repo": spec["repo"], "installed": installed, "reports": [], "error": None,
                              "checked_at": None, "new_url": f"{GITHUB_WEB}/{spec['repo']}/issues"}
    if not reports:
        return result
    cache = _read_cache(str(spec["repo"]))
    age = moment - float(cache.get("fetched_at") or 0) if cache else float("inf")
    fresh = age < (MIN_REFRESH_SECONDS if force else STATUS_TTL_SECONDS)
    if not fresh and _needs_lookup(reports, spec) and not (cache and cache.get("retry_at", 0) > moment):
        try:
            cache = {"repo": spec["repo"], "fetched_at": moment, "items": _fetch(spec, opener), "error": None}
        except urllib.error.HTTPError as exc:
            limited = exc.code in (403, 429)
            reset = exc.headers.get("X-RateLimit-Reset") if exc.headers else None
            retry = float(reset) if limited and reset and reset.isdigit() else moment + STATUS_TTL_SECONDS
            cache = {**(cache or {}), "repo": spec["repo"], "error": "rate_limited" if limited else "http",
                     "retry_at": retry, "fetched_at": (cache or {}).get("fetched_at", 0)}
        except (urllib.error.URLError, OSError, ValueError):
            cache = {**(cache or {}), "repo": spec["repo"], "error": "network", "retry_at": moment + MIN_REFRESH_SECONDS,
                     "fetched_at": (cache or {}).get("fetched_at", 0)}
        try:
            rs.write_json_atomic(feedback_dir() / CACHE_FILE, cache)
        except OSError:
            pass
    items = (cache or {}).get("items") or {}
    result["error"] = (cache or {}).get("error") if cache else None
    result["checked_at"] = (cache or {}).get("fetched_at") or None
    updates: Dict[str, Dict[str, Any]] = {}
    for report in reports:
        item = items.get(report["id"])
        if item and (report.get("issue") != item.get("number") or report.get("url") != item.get("url")):
            report["issue"], report["url"] = item.get("number"), item.get("url")
            updates.setdefault(report["id"], {}).update(issue=item.get("number"), url=item.get("url"))
        last = report.get("last") if isinstance(report.get("last"), dict) else None
        if item is not None:
            status: Dict[str, Any] = status_of(item, spec, installed)
            if report.get("last") != status:
                report["last"] = status
                updates.setdefault(report["id"], {})["last"] = status
        elif last and last.get("key") in ("fixed", "closed"):
            # 已經結束的不再查（或這一次沒查到）：用上次記下的，版本比較照現在裝的重算
            status = dict(last)
            if status.get("key") == "fixed":
                have, want = version_tuple(installed), version_tuple(status.get("version"))
                status["update"] = None if have is None or want is None else have < want
        elif report.get("issue"):
            status = {"key": "unknown"}  # 查不到（被限流、沒網路），或不在最近的 100 則裡：不要說成還沒送出
        else:
            status = {"key": "not_found"}
        search = f"{GITHUB_WEB}/{spec['repo']}/issues?" + urllib.parse.urlencode({"q": f"\"{report['id']}\""})
        result["reports"].append({
            "id": report["id"], "created_at": report.get("created_at"), "issue": report.get("issue"),
            "url": report.get("url") or search, **status,
            "unseen": status["key"] not in ("unknown", "not_found") and report.get("seen") != _seen_key(status),
        })
    if updates:
        # 去 GitHub 查的這段時間裡，可能有人加了或移除了回報：重新讀一次，只把查到的進度寫進去，不整份蓋回去
        with _REPORTS_LOCK:
            latest = load_reports()
            for report in latest:
                report.update(updates.get(report["id"], {}))
            save_reports(latest)
    return result


def mark_seen(statuses: List[Dict[str, Any]]) -> None:
    """使用者打開了「我的回報」：記下每一則現在的進度，之後有變才再提示。"""
    by_id = {row["id"]: row for row in statuses if isinstance(row, dict) and row.get("id")}
    with _REPORTS_LOCK:
        reports = load_reports()
        changed = False
        for report in reports:
            row = by_id.get(report["id"])
            if row and row.get("key") not in ("unknown", "not_found"):
                key = _seen_key(row)
                if report.get("seen") != key:
                    report["seen"] = key
                    changed = True
        if changed:
            save_reports(reports)


def has_unseen() -> bool:
    """只看快取（不發請求）：有沒有還沒看過的新進度。頁面一打開就要知道入口要不要加提示。"""
    try:
        spec = contract()
        cache = _read_cache(str(spec["repo"]))
        items = (cache or {}).get("items") or {}
        installed = plugin_version()
        for report in load_reports():
            item = items.get(report["id"])
            if item is None:
                continue
            status = status_of(item, spec, installed)
            if report.get("seen") != _seen_key(status):
                return True
    except Exception:  # noqa: BLE001 - 讀不到只是不加提示
        return False
    return False


def page_state() -> Dict[str, Any]:
    """頁面一打開就要的值（不發請求）：有沒有回報、要不要查、入口要不要加提示。"""
    try:
        spec = contract()
        reports = _prune(load_reports(), time.time())
        return {"available": True, "repo": spec["repo"], "count": len(reports),
                "lookup": bool(reports) and _needs_lookup(reports, spec), "unseen": has_unseen()}
    except Exception:  # noqa: BLE001 - 約定檔讀不到時頁面只是沒有這個功能
        return {"available": False}

