#!/usr/bin/env python3
"""回報→自動修的放行判斷：issue 收到回報時要不要觸發自動修；回報被修好時標上版本。

這是引擎的一部分（``scripts/feedback/``），不放任何一個 repo 專屬的值。這個檔會被複製到 issue 所在的 repo
（``.github/feedback/feedback_gate.py``，由 ``feedback_install.py install`` 產生），讀同一個資料夾的 ``feedback.json``：
那是從 repo 的設定產生的，只有標籤、固定句子、每個目標的標籤、放行方式與版本檔的位置。
私人那一側的固定步驟（``feedback_autofix.py``）也用這裡的判斷，傳的是完整的設定（``feedback_config.load``）。

**目標**：可以收回報的 skill 或專案，每個有自己的標籤，由那個目標的回報表單自動加上；這裡只認登記過的標籤。

**放行**是每個目標的等級的一欄：

- ``once_per_person``：回報帶著 ``auto-fix`` 標籤（只有維護者能加），或這位作者以前有任何一則被加過 ``auto-fix``；
- ``every_issue``：每一則都要維護者加上 ``auto-fix``，別的回報的放行不算。

觸發只傳 issue 編號這一個數字。issue 的標題、內文、留言都只在這裡當資料讀，不會進任何指令；
程式所在的 repo 名稱放在 secret（``PRIVATE_REPO``），這個檔不印出它。issue 收在程式所在的同一個 repo 時
（設定沒寫 ``issue_repo``），不用另外的 token：用 GitHub 自動發的 token 觸發同一個 repo 的 workflow。
認不出是哪一個目標的回報照樣觸發，由私人那一側交給維護者（那裡才有在 issue 留言的權限）。

子命令：

  gate    讀 GitHub 送來的事件（``$GITHUB_EVENT_PATH``），決定要不要觸發，要的話觸發自動修的 workflow
  fixed   回報被 commit 關掉時（``Fixes #N``），查出那個目標在那一版的版本號，加上 ``fixed-in-<版本>`` 標籤與固定的留言；
          目標沒有版本檔時只留「已經修好」的固定句子

只用標準函式庫，Python 3.9 以上。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

API_ROOT = os.environ.get("GITHUB_API_URL", "https://api.github.com")
DEFAULT_PRIVATE_WORKFLOW = "feedback-autofix.yml"
SEMVER = re.compile(r"^\d+\.\d+\.\d+$")
# issue 所在的 repo 讀的設定（install 產生），放在這個檔的旁邊
PUBLIC_CONFIG = "feedback.json"
APPROVALS = ("once_per_person", "every_issue")
# 回報編號前綴後面的樣子（和頁面產生的一樣，例如 PRR-AB12-CD34）
REPORT_ID_REST = r"[A-Z0-9]{4}-[A-Z0-9]{4}"
# 留言裡的圖（貼進留言框的圖會變成這兩種寫法；還在上傳的網址是空的），與 HTML 的註解
PICTURE_RE = re.compile(r"!\[[^\]]{0,500}\]\([^)]{0,2000}\)|<img\b[^>]{0,2000}>|<!--.{0,2000}?-->", re.IGNORECASE | re.DOTALL)
NOT_BY_HAND = "放行的標籤不是維護者自己在 GitHub 上貼的（透過 App 貼的不算），請拿掉再貼一次"


# --------------------------------------------------------------------------- 約定


def load_contract(path: Optional[Path] = None) -> Dict[str, Any]:
    """讀 issue 所在的 repo 的設定（``feedback.json``，預設在這個檔的旁邊）。"""
    found = path or Path(__file__).resolve().parent / PUBLIC_CONFIG
    if not found.is_file():
        raise SystemExit(f"找不到設定檔 {found.name}（由 feedback_install.py install 產生）")
    return json.loads(found.read_text(encoding="utf-8"))


def label(contract: Dict[str, Any], key: str) -> str:
    """約定裡某個標籤的名稱（``report``、``approved``、``needs_info``…）。"""
    return str(contract["labels"][key]["name"])


def marker(contract: Dict[str, Any], key: str) -> str:
    """固定留言裡藏的記號：用來認出「這是自動修留的話」，避免把它當成回報人的回覆。"""
    return str(contract["comments"]["marker"]).replace("{key}", key)


def marker_prefix(contract: Dict[str, Any]) -> str:
    """所有固定留言共同的記號開頭。"""
    return str(contract["comments"]["marker"]).split("{key}", 1)[0]


def comment_body(contract: Dict[str, Any], key: str, **values: str) -> str:
    """一則固定的留言：寫死的句子加上記號。只有 ``{product}``、``{version}`` 會被換掉，而且值來自設定或驗證過的版本號。"""
    text = str(contract["comments"][key])
    for name, value in values.items():
        text = text.replace("{" + name + "}", value)
    return f"{text}\n\n{marker(contract, key)}"


def _label_names(issue: Dict[str, Any]) -> List[str]:
    return [str(item.get("name", "")) for item in issue.get("labels") or [] if isinstance(item, dict)]


def target_labels(contract: Dict[str, Any]) -> Dict[str, str]:
    """登記過的目標標籤 → 目標的鍵。"""
    return {str(spec["label"]): key for key, spec in (contract.get("targets") or {}).items() if isinstance(spec, dict)}


def targets_of(labels: List[str], contract: Dict[str, Any]) -> List[str]:
    """issue 上的標籤對到哪幾個目標（照登記表的順序）。正常的回報剛好一個；沒有或兩個以上都交給維護者。"""
    known = target_labels(contract)
    found = {known[name] for name in labels if name in known}
    return [key for key in (contract.get("targets") or {}) if key in found]


def target_by_report_id(issue: Dict[str, Any], contract: Dict[str, Any]) -> Optional[str]:
    """從頁面直接送出的回報沒有標籤（開的人沒有寫入權限，GitHub 會默默丟掉他帶的標籤）：看內文最後一行的回報編號是哪個目標的。

    回報編號在公開之前就給開的人看過，不另外藏記號。剛好對到一個目標才算；內文其他地方提到的編號不看。"""
    lines = [line.strip() for line in str(issue.get("body") or "").splitlines() if line.strip()]
    if not lines:
        return None
    found = [key for key, spec in (contract.get("targets") or {}).items()
             if spec.get("report_id_prefix") and re.fullmatch(re.escape(str(spec["report_id_prefix"])) + REPORT_ID_REST, lines[-1])]
    return found[0] if len(found) == 1 else None


def approval_of(labels: List[str], contract: Dict[str, Any]) -> str:
    """這則回報的放行方式：剛好一個目標時照那個目標的等級；認不出目標時用最寬的（由私人那一側交給維護者）。"""
    found = targets_of(labels, contract)
    if len(found) == 1:
        approval = str(contract["targets"][found[0]].get("approval") or "once_per_person")
        return approval if approval in APPROVALS else "every_issue"  # 看不懂的一律當成最嚴的
    return "once_per_person"


def only_pictures(body: Any) -> bool:
    """這則留言拿掉圖之後是不是沒有字。自動修正的 Claude 看不到圖，只有圖的留言幫不上忙：不重跑，也就不會用掉一次嘗試。"""
    return not PICTURE_RE.sub("", str(body or "")).strip()


# --------------------------------------------------------------------------- 判斷（不碰網路，測試直接呼叫）


def label_to_add(event_name: str, payload: Dict[str, Any], contract: Dict[str, Any]) -> Optional[str]:
    """從頁面直接送出的回報（剛開、還沒有目標標籤）：照內文的回報編號，要替它貼上哪一個標籤。"""
    issue = payload.get("issue") if isinstance(payload.get("issue"), dict) else None
    number = (issue or {}).get("number")
    if issue is None or event_name != "issues" or payload.get("action") != "opened" or issue.get("pull_request") is not None \
            or not isinstance(number, int) or isinstance(number, bool) or number <= 0:
        return None
    labels = _label_names(issue)
    if label(contract, "diagnosis") in labels or targets_of(labels, contract):
        return None
    direct = target_by_report_id(issue, contract)
    return str(contract["targets"][direct]["label"]) if direct else None


def decide(
    event_name: str,
    payload: Dict[str, Any],
    contract: Dict[str, Any],
    approved_before: Callable[[str, int], bool],
    by_hand: Callable[[int], bool],
) -> Dict[str, Any]:
    """看一個 GitHub 事件，決定要不要觸發私人庫的自動修。

    ``approved_before(作者, 這則的編號)`` 回答「這位作者以前有沒有別則 issue 被加過 auto-fix」；
    ``by_hand(編號)`` 回答「這一則的放行標籤是不是人自己貼的（不是透過 App）」。都只在需要時才呼叫（要打 API）。
    回傳 ``{"dispatch": bool, "issue": 編號或 None, "reason": 白話的原因}``；從頁面直接送出、還沒有目標標籤的回報另外有
    ``add_label``：要替它貼上的標籤。
    """
    def no(reason: str, number: Optional[int] = None) -> Dict[str, Any]:
        return {"dispatch": False, "issue": number, "reason": reason}

    issue = payload.get("issue") if isinstance(payload.get("issue"), dict) else None
    if issue is None:
        return no("不是 issue 的事件")
    number = issue.get("number")
    if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
        return no("事件裡沒有 issue 編號")
    if issue.get("pull_request") is not None:
        return no("這是 PR，不是回報", number)
    labels = _label_names(issue)
    author = str((issue.get("user") or {}).get("login") or "")
    approved = label(contract, "approved") in labels
    if label(contract, "diagnosis") in labels:
        return no("這是自動診斷留給維護者的 issue，不是回報", number)
    action = payload.get("action")
    extra: Dict[str, Any] = {}
    direct = label_to_add(event_name, payload, contract)
    if direct:
        extra["add_label"] = direct
        labels = [*labels, direct]
    every_issue = approval_of(labels, contract) == "every_issue"

    def approved_or_known() -> bool:
        if approved and by_hand(number):
            return True
        # 每一則都要放行的目標：別的回報的放行不算
        return not every_issue and bool(author) and approved_before(author, number)

    if event_name == "issues" and action == "opened":
        if not targets_of(labels, contract) and not approved:
            return no("不是從回報表單開的（沒有登記過的目標標籤）", number)
        if approved_or_known():
            return {"dispatch": True, "issue": number, "reason": "已經放行過", **extra}
        if every_issue:
            return {**no("這個目標每一則都要維護者看過、加上放行的標籤", number), **extra}
        return {**no("第一次回報，等維護者看過、加上放行的標籤", number), **extra}
    if event_name == "issues" and action == "labeled":
        added = str((payload.get("label") or {}).get("name") or "")
        if added != label(contract, "approved"):
            return no("加的不是放行的標籤", number)
        if issue.get("state") != "open":
            return no("issue 已經關了", number)
        if not by_hand(number):
            return no(NOT_BY_HAND, number)
        return {"dispatch": True, "issue": number, "reason": "維護者加上了放行的標籤"}
    if event_name == "issue_comment" and action == "created":
        comment = payload.get("comment") if isinstance(payload.get("comment"), dict) else {}
        if issue.get("state") != "open":
            return no("issue 已經關了", number)
        if label(contract, "needs_info") not in labels:
            return no("這則回報沒有在等補充資訊", number)
        if marker_prefix(contract) in str(comment.get("body") or ""):
            return no("這是自動修自己留的話", number)
        commenter = str((comment.get("user") or {}).get("login") or "")
        if not commenter or commenter != author:
            return no("不是回報人自己的回覆", number)
        if only_pictures(comment.get("body")):
            return no("只有截圖、沒有文字，不算補充資訊", number)
        if approved_or_known():
            return {"dispatch": True, "issue": number, "reason": "回報人補充了資訊，再試一次"}
        return no("這位回報人還沒被放行", number)
    return no("這個事件不用處理", number)


def is_eligible(issue: Dict[str, Any], contract: Dict[str, Any], approved_before: Callable[[str, int], bool],
                by_hand: Callable[[int], bool], approval: Optional[str] = None) -> Tuple[bool, str]:
    """私人那一側開始自動修之前再判斷一次：issue 還開著、不是 PR、有放行的標籤，或（放行方式是每人一次時）作者以前被放行過。

    ``approval`` 沒給時照 issue 上的目標標籤決定。"""
    number = issue.get("number")
    if not isinstance(number, int) or number <= 0:
        return False, "讀不到 issue 編號"
    if issue.get("pull_request") is not None:
        return False, "這是 PR，不是回報"
    if issue.get("state") != "open":
        return False, "issue 已經關了"
    labels = _label_names(issue)
    if label(contract, "approved") in labels and by_hand(number):
        return True, "有放行的標籤"
    if (approval or approval_of(labels, contract)) == "every_issue":
        return False, "這個目標每一則都要維護者放行"
    author = str((issue.get("user") or {}).get("login") or "")
    if author and approved_before(author, number):
        return True, "這位回報人之前已經被放行過"
    return False, "這則回報還沒被放行"


# --------------------------------------------------------------------------- GitHub API


class GitHubError(Exception):
    """GitHub API 回了錯誤。訊息裡只有狀態碼與路徑，不含 token 與私人庫的名稱。"""


def api(method: str, path: str, token: Optional[str], payload: Optional[Dict[str, Any]] = None,
        root: Optional[str] = None, timeout: float = 30.0) -> Any:
    """呼叫 GitHub REST API，回傳解析過的 JSON（沒有內容時回傳 None）。"""
    url = (root or API_ROOT).rstrip("/") + path
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Accept", "application/vnd.github+json")
    request.add_header("X-GitHub-Api-Version", "2022-11-28")
    request.add_header("User-Agent", "feedback-autofix")
    if data is not None:
        request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - 網址是固定的 API 根
            body = response.read()
    except urllib.error.HTTPError as exc:
        raise GitHubError(f"GitHub 回了 {exc.code}（{method} {path.split('?')[0]}）") from None
    except (urllib.error.URLError, OSError) as exc:
        raise GitHubError(f"連不上 GitHub（{exc.__class__.__name__}）") from None
    return json.loads(body.decode("utf-8")) if body.strip() else None


def label_by_hand_api(repo: str, contract: Dict[str, Any], token: Optional[str], root: Optional[str] = None,
                      tries: int = 3) -> Callable[[int], bool]:
    """回傳「放行的標籤是不是人自己貼的」的查法：看最近一次貼上它的紀錄，``performed_via_github_app`` 要是 null。

    同事登入 GitHub 之後，憑證放在他的電腦上，那個憑證能做的事包含替有寫入權限的人貼標籤。放行只能由維護者自己在 GitHub 上做，
    所以透過 App 貼的不算（規格 §5.5）。查不到紀錄、紀錄裡沒有這個欄位、GitHub 回錯，一律當成不算。"""
    def check(number: int) -> bool:
        for attempt in range(tries):
            last: Optional[Dict[str, Any]] = None
            for page in range(1, 11):
                events = api("GET", f"/repos/{repo}/issues/{number}/events?per_page=100&page={page}", token, root=root) or []
                for event in events:
                    if (isinstance(event, dict) and event.get("event") == "labeled"
                            and (event.get("label") or {}).get("name") == label(contract, "approved")):
                        last = event  # 照時間順序，留最後一次貼上的
                if len(events) < 100:
                    break
            if last is not None:
                return "performed_via_github_app" in last and last["performed_via_github_app"] is None
            if attempt + 1 < tries:
                time.sleep(2)  # 剛貼上的標籤，紀錄可能晚一點才查得到
        return False
    return check


def approved_before_api(repo: str, contract: Dict[str, Any], token: Optional[str], root: Optional[str] = None) -> Callable[[str, int], bool]:
    """回傳「這位作者以前有沒有別則 issue 被加過 auto-fix」的查法：列出這位作者、帶著放行標籤的 issue（不論開或關）。
    透過 App 貼的放行標籤不算，不然替自己放行一次之後就一路通行。"""
    by_hand = label_by_hand_api(repo, contract, token, root)

    def check(author: str, number: int) -> bool:
        query = urllib.parse.urlencode({"creator": author, "labels": label(contract, "approved"), "state": "all", "per_page": "10"})
        items = api("GET", f"/repos/{repo}/issues?{query}", token, root=root) or []
        return any(
            isinstance(item, dict) and item.get("number") != number and item.get("pull_request") is None
            and by_hand(int(item["number"]))
            for item in items
        )
    return check


def dispatch(private_repo: str, workflow: str, ref: str, number: int, token: str, root: Optional[str] = None) -> None:
    """觸發私人庫的自動修：只帶 issue 編號。"""
    api("POST", f"/repos/{private_repo}/actions/workflows/{workflow}/dispatches", token,
        {"ref": ref, "inputs": {"issue": str(number)}}, root=root)


def ensure_label(repo: str, name: str, color: str, description: str, token: Optional[str],
                 root: Optional[str] = None) -> None:
    """建一個標籤；已經有了（GitHub 回 422）就算了。"""
    try:
        api("POST", f"/repos/{repo}/labels", token, {"name": name, "color": color, "description": description}, root=root)
    except GitHubError as exc:
        if "422" not in str(exc):
            raise


def closing_commit(repo: str, number: int, token: Optional[str], root: Optional[str] = None) -> Optional[str]:
    """回報是被哪個 commit 關掉的（``Fixes #N``）；不是被 commit 關掉的回傳 None。"""
    commit = None
    for page in range(1, 11):  # 事件一頁最多 100 筆；看到最後一頁（最多 1000 筆）
        events = api("GET", f"/repos/{repo}/issues/{number}/events?per_page=100&page={page}", token, root=root) or []
        for event in events:
            if isinstance(event, dict) and event.get("event") == "closed":
                commit = event.get("commit_id") or None  # 照時間順序，留最後一次關掉的
        if len(events) < 100:
            break
    return str(commit) if commit and re.fullmatch(r"[0-9a-f]{7,40}", str(commit)) else None


def closing_version(repo: str, number: int, manifest: str, token: Optional[str], root: Optional[str] = None) -> Optional[str]:
    """回報被 commit 關掉時（``Fixes #N``），那個 commit 裡版本檔的版本號；不是被 commit 關掉的回傳 None。"""
    commit = closing_commit(repo, number, token, root)
    if not commit:
        return None
    content = api("GET", f"/repos/{repo}/contents/{manifest}?ref={commit}", token, root=root) or {}
    import base64

    try:
        version = json.loads(base64.b64decode(str(content.get("content") or "")).decode("utf-8")).get("version")
    except (ValueError, AttributeError):
        return None
    return version if isinstance(version, str) and SEMVER.match(version) else None


# --------------------------------------------------------------------------- 子命令


def _event(path: Optional[str]) -> Dict[str, Any]:
    event_path = path or os.environ.get("GITHUB_EVENT_PATH") or ""
    if not event_path:
        raise SystemExit("沒有事件檔（GITHUB_EVENT_PATH）")
    data = json.loads(Path(event_path).read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


def _out(payload: Dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False))


def cmd_gate(args: argparse.Namespace) -> int:
    """公開庫：決定要不要觸發，要的話觸發。私人庫的名稱與觸發用的 token 從環境變數（secret）讀，不印出。"""
    contract = load_contract(Path(args.contract) if args.contract else None)
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    event_name = args.event_name or os.environ.get("GITHUB_EVENT_NAME", "")
    read_token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    event = _event(args.event)
    direct = label_to_add(event_name, event, contract)
    if direct and not args.dry_run:
        # 先貼標籤，再查放行、再觸發：頁面靠它顯示「已收到」，私人那一側靠它認出目標。放在前面，後面查詢失敗時標籤也已經貼上。
        # 用 GitHub 自動發的 token 貼，不會再觸發一次這個 workflow
        api("POST", f"/repos/{repo}/issues/{int(event['issue']['number'])}/labels", read_token, {"labels": [direct]})
    decision = decide(event_name, event, contract, approved_before_api(repo, contract, read_token),
                      label_by_hand_api(repo, contract, read_token))
    if decision["dispatch"] and not args.dry_run:
        private_repo = os.environ.get("PRIVATE_REPO", "").strip()
        token = os.environ.get("DISPATCH_TOKEN", "").strip()
        if contract.get("same_repo"):
            # issue 收在程式所在的同一個 repo：GitHub 自動發的 token 可以觸發同一個 repo 的 workflow_dispatch
            private_repo = private_repo or repo
            token = token or (read_token or "")
        if not private_repo or not token:
            decision.update(dispatch=False, reason="還沒設定觸發用的 secret（PRIVATE_REPO、DISPATCH_TOKEN）")
            _out(decision)
            return 1
        try:
            dispatch(private_repo, os.environ.get("PRIVATE_WORKFLOW") or DEFAULT_PRIVATE_WORKFLOW,
                     os.environ.get("PRIVATE_REF") or "main", int(decision["issue"]), token)
        except GitHubError as exc:
            # 錯誤訊息的路徑裡有私人庫的名稱，不印出來
            decision.update(dispatched=False, reason=f"觸發失敗：{str(exc).split('（')[0]}")
            _out(decision)
            return 1
        decision["dispatched"] = True
    _out(decision)
    return 0


def cmd_fixed(args: argparse.Namespace) -> int:
    """公開庫：回報被同步的 commit 關掉時，加上 ``fixed-in-<版本>`` 標籤與固定的留言。"""
    contract = load_contract(Path(args.contract) if args.contract else None)
    payload = _event(args.event)
    issue = payload.get("issue") if isinstance(payload.get("issue"), dict) else {}
    number = issue.get("number")
    if payload.get("action") != "closed" or not isinstance(number, int) or issue.get("pull_request") is not None:
        _out({"labeled": False, "reason": "不是 issue 被關掉的事件"})
        return 0
    if issue.get("state_reason") not in (None, "completed"):
        _out({"labeled": False, "reason": "不是以「完成」關掉的"})
        return 0
    labels = _label_names(issue)
    targets = targets_of(labels, contract)
    if len(targets) != 1:
        _out({"labeled": False, "reason": "不是回報，或認不出是哪一個目標的"})
        return 0
    spec = contract["targets"][targets[0]]
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not spec.get("version_file"):
        # 沒有版本檔的目標：被 commit 關掉時只留「已經修好」
        if not closing_commit(repo, number, token):
            _out({"labeled": False, "reason": "不是被 commit 關掉的"})
            return 0
        if not args.dry_run:
            _clear_status(repo, number, labels, contract, token)
            api("POST", f"/repos/{repo}/issues/{number}/comments", token, {"body": comment_body(contract, "fixed_plain")})
        _out({"labeled": False, "commented": True, "reason": "目標沒有版本檔"})
        return 0
    version = closing_version(repo, number, str(spec["version_file"]), token)
    if not version:
        _out({"labeled": False, "reason": "不是被 commit 關掉的，或讀不到那一版的版本號"})
        return 0
    name = f"{contract['labels']['fixed_in_prefix']}{version}"
    if not args.dry_run:
        ensure_label(repo, name, str(contract["labels"].get("fixed_in_color") or "0e8a16"),
                     f"修好了，包含在 {spec['product']} {version}", token)
        api("POST", f"/repos/{repo}/issues/{number}/labels", token, {"labels": [name]})
        _clear_status(repo, number, labels, contract, token)
        api("POST", f"/repos/{repo}/issues/{number}/comments", token,
            {"body": comment_body(contract, "fixed", product=str(spec["product"]), version=version)})
    _out({"labeled": True, "label": name, "version": version})
    return 0


def _clear_status(repo: str, number: int, labels: List[str], contract: Dict[str, Any], token: Optional[str]) -> None:
    for key in ("running", "pr_open", "needs_info", "needs_maintainer"):
        if label(contract, key) in labels:
            try:
                api("DELETE", f"/repos/{repo}/issues/{number}/labels/{urllib.parse.quote(label(contract, key))}", token)
            except GitHubError:
                pass  # 標籤已經不在了


def build_parser() -> argparse.ArgumentParser:
    """命令列。"""
    parser = argparse.ArgumentParser(description="回報的放行判斷。")
    parser.add_argument("--contract", help="設定檔的路徑（預設讀這個檔旁邊的 feedback.json）")
    sub = parser.add_subparsers(dest="cmd", required=True)
    gate = sub.add_parser("gate", help="決定要不要觸發自動修")
    gate.add_argument("--event", help="事件檔（預設 $GITHUB_EVENT_PATH）")
    gate.add_argument("--event-name", help="事件名稱（預設 $GITHUB_EVENT_NAME）")
    gate.add_argument("--dry-run", action="store_true", help="只判斷，不觸發")
    gate.set_defaults(func=cmd_gate)
    fixed = sub.add_parser("fixed", help="回報被 commit 關掉時標上修好的版本")
    fixed.add_argument("--event", help="事件檔（預設 $GITHUB_EVENT_PATH）")
    fixed.add_argument("--dry-run", action="store_true", help="只判斷，不改 issue")
    fixed.set_defaults(func=cmd_fixed)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    """命令列進入點。"""
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except GitHubError as exc:
        _out({"ok": False, "error": str(exc)})
        return 1


if __name__ == "__main__":
    sys.exit(main())
