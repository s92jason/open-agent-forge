#!/usr/bin/env python3
"""pr-review 的暫存清理：``<repo>/.ai-artifacts/pr-review/`` 底下每個 PR 的 worktree、chunks 與頁面。

暫存都能重建（每一輪的 commit 有私有 ref 留住，不用連網），所以可以自動清；長期狀態（XDG 那邊的輪次、分析、
待送出的留言、問 AI 的問答）不在這裡，這個模組不碰。``rm -rf <repo>/.ai-artifacts/`` 永遠安全：清理用的時間戳記
（``usage.json``）也放在暫存資料夾裡，跟著一起消失，消失之後就沒有東西要清。

規則（設定在 ``pr_config.load_cleanup_settings``，所有專案共用）：

1. PR 已合併或關閉：知道之後過了 ``closed_days`` 天，移除整份暫存。
2. PR 還開著、``idle_days`` 天沒開：只移除 worktree（頁面與分析留著）。
3. 一個專案的 worktree 超過 ``max_worktrees`` 個：從最久沒開的開始移除 worktree。
4. 專案設成「不建立完整檔案」：既有的 worktree 在下一次清理時移除。

不能動：review 服務還在跑的 PR、一小時內剛準備好的 PR、呼叫端指定的 PR（例如這一次預跑要分析的）。
只看資料夾與時間，不算大小；大小只在真的移除時量一次，用來回報釋出了多少。

清理的結果（:func:`run`、:func:`merge_reports`、:func:`error_report`）一律是同一個形狀：
``removed`` 真的不在了的、``freed_bytes`` 它們釋出的空間、``failed`` 刪不掉的（還在的）、``errors`` 清理本身出錯、
``summary`` 一句現成的白話（成功與失敗寫在一起）。只有「刪完之後資料夾真的不在了」才算清掉；
刪不掉與出錯都留在結果裡一路帶給使用者，不會被當成「沒有要清的」。技術訊息放在各項的 ``detail``（家目錄換成 ``~``），
不放進 ``summary``。
"""
from __future__ import annotations

import errno
import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

ARTIFACTS_SUBDIR = Path(".ai-artifacts") / "pr-review"
USAGE_FILE = "usage.json"
# 頁面有請求時記下「最後使用時間」的間隔：不用每個請求都寫，一小時一次就夠判斷「幾天沒開」
TOUCH_INTERVAL = 3600.0
# 剛準備好的 PR 不動：prepare 結束、Claude 正要接著分析的時候不能被另一個清理清掉
RECENT_SECONDS = 3600.0
DAY = 86400.0
# 開著的 PR 清單讀到這麼多筆時可能沒讀完（_paged 的上限），不拿它來判斷「已經關了」
OPEN_LIST_CAP = 1000

_PR_DIR = re.compile(r"^pr-(\d+)$")


@dataclass
class Entry:
    """一個 PR 的暫存資料夾。時間都是 epoch 秒。"""

    art: Path
    key: str  # 來源的專案鍵（舊版只用編號命名的資料夾是空字串）
    number: int
    worktree: Optional[Path]  # 有 worktree 時是它的路徑
    used_at: float  # 最後一次 prepare、serve 或頁面有請求的時間
    prepared_at: float
    closed_at: Optional[float]  # 第一次知道 PR 已合併或關閉的時間；還開著（或不知道）是 None
    state_dir: str  # 長期狀態的資料夾（context.json 記的）；舊資料可能是空字串


def artifacts_root(repo: Path) -> Path:
    return repo / ARTIFACTS_SUBDIR


def _now() -> float:
    return time.time()


def _iso(moment: float) -> str:
    return datetime.fromtimestamp(moment).astimezone().isoformat(timespec="seconds")


def _parse(text: Any) -> Optional[float]:
    if not isinstance(text, str) or not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _read_usage(art: Path) -> Dict[str, Any]:
    try:
        raw = json.loads((art / USAGE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _write_usage(art: Path, usage: Dict[str, Any]) -> None:
    """盡力而為：寫不進去只影響清理的判斷（會用資料夾的時間代替），不影響 review。"""
    if not art.is_dir():
        return
    try:
        tmp = art / (USAGE_FILE + ".tmp")
        tmp.write_text(json.dumps(usage, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, art / USAGE_FILE)
    except OSError:
        pass


def touch(art: Path, *, prepared: bool = False, now: Optional[float] = None) -> None:
    """記下這個 PR 剛被用過（``prepared`` 時也記下準備的時間）。"""
    moment = _iso(now if now is not None else _now())
    usage = _read_usage(art)
    usage["used_at"] = moment
    if prepared:
        usage["prepared_at"] = moment
    _write_usage(art, usage)


def mark_state(art: Path, closed: bool, now: Optional[float] = None) -> None:
    """記下 PR 現在是開著還是已經合併／關閉。關閉只記第一次知道的時間；又打開了就拿掉。"""
    usage = _read_usage(art)
    if closed and not usage.get("closed_at"):
        usage["closed_at"] = _iso(now if now is not None else _now())
    elif not closed and "closed_at" in usage:
        usage.pop("closed_at")
    else:
        return
    _write_usage(art, usage)


def mark_open_list(repo: Path, key: str, open_numbers: Iterable[int], now: Optional[float] = None) -> int:
    """依某個來源開著的 PR 清單，記下本機有暫存、卻不在清單上的 PR 已經關了。回傳新記下的個數。

    只在清單完整時呼叫（連上 Gitea、列表成功）；筆數到了讀取上限可能沒讀完，那時不判斷。
    """
    numbers = set(open_numbers)
    if len(numbers) >= OPEN_LIST_CAP:
        return 0
    folder = artifacts_root(repo) / key
    marked = 0
    for art in sorted(folder.glob("pr-*")) if folder.is_dir() else []:
        match = _PR_DIR.match(art.name)
        if not match or not art.is_dir():
            continue
        closed = int(match.group(1)) not in numbers
        if closed and not _read_usage(art).get("closed_at"):
            marked += 1
        mark_state(art, closed, now)
    return marked


def scan(repo: Path) -> List[Entry]:
    """這個專案每個 PR 的暫存資料夾（「來源／編號」，以及舊版只用編號命名的）。"""
    root = artifacts_root(repo)
    if not root.is_dir():
        return []
    candidates: List[Tuple[Path, str]] = []
    for child in sorted(root.iterdir()):
        if not child.is_dir():
            continue
        if _PR_DIR.match(child.name):
            candidates.append((child, ""))
            continue
        candidates.extend((art, child.name) for art in sorted(child.iterdir()) if art.is_dir() and _PR_DIR.match(art.name))
    entries: List[Entry] = []
    for art, key in candidates:
        context_path = art / "context.json"
        try:
            context = json.loads(context_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            context = {}
        context = context if isinstance(context, dict) else {}
        try:
            fallback = context_path.stat().st_mtime if context_path.exists() else art.stat().st_mtime
        except OSError:
            fallback = 0.0
        usage = _read_usage(art)
        worktree = art / "worktree"
        entries.append(
            Entry(
                art=art, key=key or str(context.get("project_key") or ""),
                number=int(_PR_DIR.match(art.name).group(1)),  # type: ignore[union-attr]
                worktree=worktree if worktree.exists() else None,
                used_at=_parse(usage.get("used_at")) or fallback,
                prepared_at=_parse(usage.get("prepared_at")) or fallback,
                closed_at=_parse(usage.get("closed_at")),
                state_dir=str(context.get("state_dir") or ""),
            )
        )
    return entries


def plan(
    entries: List[Entry], settings: Dict[str, Any], *, now: float, worktrees_allowed: bool,
    protected: Callable[[Entry], bool],
) -> List[Dict[str, Any]]:
    """照規則決定要清什麼；回傳 ``[{"entry", "action": "all"|"worktree", "reason"}]``，不動任何檔。

    ``reason``：``closed`` 已合併或關閉、``idle`` 很久沒開、``too_many`` 超過最多保留的個數、``no_worktree`` 專案設成不建立完整檔案。
    """
    actions: List[Dict[str, Any]] = []
    kept: List[Entry] = []
    closed_days, idle_days, limit = settings.get("closed_days"), settings.get("idle_days"), settings.get("max_worktrees")
    for entry in entries:
        if protected(entry):
            if entry.worktree:
                kept.append(entry)
            continue
        if closed_days is not None and entry.closed_at is not None and now - entry.closed_at >= closed_days * DAY:
            actions.append({"entry": entry, "action": "all", "reason": "closed"})
            continue
        if entry.worktree is None:
            continue
        if not worktrees_allowed:
            actions.append({"entry": entry, "action": "worktree", "reason": "no_worktree"})
            continue
        if idle_days is not None and entry.closed_at is None and now - entry.used_at >= idle_days * DAY:
            actions.append({"entry": entry, "action": "worktree", "reason": "idle"})
            continue
        kept.append(entry)
    if limit is not None and len(kept) > limit:
        removable = sorted((entry for entry in kept if not protected(entry)), key=lambda entry: entry.used_at)
        for entry in removable[: len(kept) - limit]:
            actions.append({"entry": entry, "action": "worktree", "reason": "too_many"})
    return actions


def folder_size(path: Path) -> int:
    """資料夾實際佔用的空間（位元組）；不跟著 symlink 走。讀不到的檔案略過。"""
    total = 0
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as items:
                for item in items:
                    try:
                        info = item.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    blocks = getattr(info, "st_blocks", None)
                    total += blocks * 512 if blocks is not None else info.st_size
                    if item.is_dir(follow_symlinks=False):
                        stack.append(Path(item.path))
        except OSError:
            continue
    return total


def entry_sizes(entry: Entry) -> Tuple[int, int]:
    """``(整份暫存的大小, 其中 worktree 的大小)``；worktree 只走一次。"""
    worktree_size = folder_size(entry.worktree) if entry.worktree else 0
    rest = 0
    try:
        with os.scandir(entry.art) as items:
            for item in items:
                if entry.worktree is not None and item.name == entry.worktree.name:
                    continue
                if item.is_dir(follow_symlinks=False):
                    rest += folder_size(Path(item.path))
                else:
                    try:
                        info = item.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    blocks = getattr(info, "st_blocks", None)
                    rest += blocks * 512 if blocks is not None else info.st_size
    except OSError:
        pass
    return rest + worktree_size, worktree_size


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        check=False, timeout=600,
    )


def remove_worktree(repo: Path, worktree: Path) -> None:
    """移除 pr-review 自己建的 worktree。只動 ``.ai-artifacts/pr-review/`` 裡面的路徑，使用者其他的 worktree 不碰。

    ``git worktree remove`` 沒有拿掉的（例如裡面有沒有權限刪的檔），再直接刪資料夾；還是刪不掉就丟出 ``OSError``，
    不會安靜地留下一份。git 那邊留下的登記由之後的 ``git worktree prune`` 收掉。
    """
    root = artifacts_root(repo)
    if not _inside(worktree, root):
        raise ValueError(f"不是 pr-review 的暫存路徑：{worktree}")
    _git(repo, "worktree", "remove", "--force", str(worktree))
    if os.path.lexists(worktree):
        shutil.rmtree(worktree)


def _home_masked(text: str) -> str:
    """技術訊息裡的家目錄換成 ``~``：這段文字會出現在指令的輸出與對話裡，不用帶著使用者的帳號名稱。"""
    home = str(Path.home())
    if not home or home == "/":
        return text
    # 只換整段的家目錄：家目錄是 /Users/jo 時，/Users/joe 不能變成 ~e
    return re.sub(re.escape(home) + r"(?=[/\\'\"\s]|$)", "~", text)


def technical(exc: BaseException) -> str:
    """例外的原文（給要查原因的人看，不放進給使用者看的那一句）。"""
    return _home_masked(f"{type(exc).__name__}: {exc}")


def explain(exc: BaseException, *, removing: bool) -> Tuple[str, str]:
    """把例外換成 ``(原因代碼, 白話)``。``removing`` 是刪某一個 PR 的暫存時；否則是整個清理出錯。

    原因代碼：``permission`` 沒有權限、``busy`` 檔案正在被使用、``read_only`` 磁碟唯讀、``timeout`` git 太久沒回應、
    ``no_git`` 找不到 git、``error`` 其他。
    """
    if isinstance(exc, subprocess.TimeoutExpired):
        return "timeout", "git 太久沒有回應"
    if isinstance(exc, FileNotFoundError) and Path(str(exc.filename or "")).name == "git":
        return "no_git", "找不到 git"
    if isinstance(exc, OSError):
        if isinstance(exc, PermissionError) or exc.errno in (errno.EACCES, errno.EPERM):
            return "permission", "沒有刪除的權限" if removing else "沒有存取暫存資料夾的權限"
        if exc.errno in (errno.EBUSY, errno.ETXTBSY):
            return "busy", "有檔案正在被使用"
        if exc.errno == errno.EROFS:
            return "read_only", "暫存所在的磁碟是唯讀的"
    return "error", "刪除時發生錯誤" if removing else "發生了預期外的錯誤"


def apply(repo: Path, actions: List[Dict[str, Any]], *, measure: bool = True) -> Dict[str, Any]:
    """執行 :func:`plan` 的結果，回傳清理的結果（形狀見模組說明）。

    每一項刪完都再看一次：資料夾真的不在了才算清掉、才算進釋出的空間；還在的記進 ``failed``（附白話的原因），
    一項出錯不影響其他項。
    """
    root = artifacts_root(repo)
    removed: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    freed = 0
    for action in actions:
        entry: Entry = action["entry"]
        target = entry.art if action["action"] == "all" else entry.worktree
        if target is None or not _inside(target, root):
            continue
        size = folder_size(target) if measure else 0
        problem: Optional[BaseException] = None
        try:
            if entry.worktree is not None:
                remove_worktree(repo, entry.worktree)
            if action["action"] == "all":
                shutil.rmtree(entry.art)
                if entry.key and entry.art.parent != root:
                    try:
                        entry.art.parent.rmdir()  # 這個來源沒有別的 PR 了
                    except OSError:
                        pass  # 還有別的 PR：留著是對的
        except Exception as exc:  # noqa: BLE001 — 一項刪不掉不能擋住其他項，原因記進 failed
            problem = exc
        item = {"number": entry.number, "key": entry.key, "action": action["action"], "reason": action["reason"]}
        if os.path.lexists(target):
            cause, message = explain(problem, removing=True) if problem else ("still_there", "刪完之後檔案還在")
            failed.append({
                **item, "cause": cause, "message": message,
                "detail": technical(problem) if problem else _home_masked(f"還在：{target}"),
            })
            continue
        freed += size
        removed.append({**item, "bytes": size})
    if removed or failed:
        _git(repo, "worktree", "prune")
    return report(removed, freed, failed)


def report(
    removed: List[Dict[str, Any]], freed: int, failed: Optional[List[Dict[str, Any]]] = None,
    errors: Optional[List[Dict[str, Any]]] = None, *, name_projects: bool = False, after_error: str = "",
) -> Dict[str, Any]:
    """組出清理的結果（形狀見模組說明）。"""
    failed, errors = list(failed or []), list(errors or [])
    return {
        "removed": removed, "freed_bytes": freed, "failed": failed, "errors": errors,
        "summary": summarize(removed, freed, failed, errors, name_projects=name_projects, after_error=after_error),
    }


def error_report(exc: BaseException, *, project: str = "", after_error: str = "") -> Dict[str, Any]:
    """清理本身出錯（例如讀不到暫存資料夾）時的結果：沒有清任何東西，``errors`` 寫出原因。

    ``after_error`` 接在那一句後面，例如「不影響這次 review。」。
    """
    cause, message = explain(exc, removing=False)
    return report([], 0, [], [{"project": project, "cause": cause, "message": message, "detail": technical(exc)}],
                  after_error=after_error)


def human_size(size: int) -> str:
    """給人看的大小：0.1 GB 以上用 GB 帶一位小數（約 0.4 GB、約 2.6 GB），更小的用 MB。"""
    if size >= 0.1 * 1024 ** 3:
        return f"約 {size / 1024 ** 3:.1f} GB"
    if size >= 1024 ** 2:
        return f"約 {max(1, round(size / 1024 ** 2))} MB"
    return f"約 {max(1, round(size / 1024))} KB" if size else "不到 1 KB"


_REASON_WORDS = {
    "closed": "{n} 個已合併或關閉 PR 的暫存",
    "idle": "{n} 個很久沒開的 PR 的完整檔案",
    "too_many": "{n} 個 PR 的完整檔案（超過最多保留的個數）",
    "no_worktree": "{n} 個 PR 的完整檔案（這個專案設成不建立）",
}


_FAILED_WHAT = {"all": "暫存", "worktree": "完整檔案"}


def _unique(texts: Iterable[str]) -> List[str]:
    seen: List[str] = []
    for text in texts:
        if text and text not in seen:
            seen.append(text)
    return seen


def summarize(
    removed: List[Dict[str, Any]], freed: int, failed: Iterable[Dict[str, Any]] = (), errors: Iterable[Dict[str, Any]] = (),
    *, name_projects: bool = False, after_error: str = "",
) -> str:
    """一句白話，成功與失敗寫在一起；什麼都沒有時是空字串。例如：

    - 「清掉 2 個已合併或關閉 PR 的暫存，釋出約 0.9 GB。」
    - 「清掉 1 個已合併或關閉 PR 的暫存，釋出約 8 KB。另外有 1 個 PR 的完整檔案沒清掉：沒有刪除的權限。」
    - 「暫存清理沒有完成：沒有存取暫存資料夾的權限。不影響這次 review。」（``after_error`` 是最後那一句）

    ``name_projects``：好幾個專案合在一起時，出錯的那一句寫出是哪個專案。
    """
    failed, errors = list(failed), list(errors)
    sentences: List[str] = []
    if removed:
        counts: Dict[str, int] = {}
        for item in removed:
            counts[item["reason"]] = counts.get(item["reason"], 0) + 1
        parts = [_REASON_WORDS[reason].format(n=count) for reason, count in counts.items() if reason in _REASON_WORDS]
        sentences.append(f"清掉 {'、'.join(parts)}，釋出{human_size(freed)}。")
    if failed:
        what = "、".join(
            f"{count} 個 PR 的{_FAILED_WHAT[action]}"
            for action in ("all", "worktree")
            for count in [sum(1 for item in failed if item.get("action") == action)] if count
        )
        reasons = "；".join(_unique(item.get("message", "") for item in failed))
        sentences.append(f"{'另外有' if removed else '有'} {what}沒清掉：{reasons}。")
    if errors:
        if name_projects and all(item.get("project") for item in errors):
            sentences.extend(f"{item['project']} 的暫存清理沒有完成：{item.get('message', '')}。" for item in errors)
        else:
            sentences.append(f"暫存清理沒有完成：{'；'.join(_unique(item.get('message', '') for item in errors))}。")
        if after_error:
            sentences.append(after_error)
    return "".join(sentences)


def merge_reports(reports: Iterable[Optional[Dict[str, Any]]], *, after_error: str = "") -> Optional[Dict[str, Any]]:
    """把好幾個專案的清理結果合成一份（清掉的、刪不掉的、出錯的都留著）；三樣都沒有時回傳 None。"""
    removed: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    freed = 0
    for item in reports:
        if item:
            removed.extend(item.get("removed") or [])
            failed.extend(item.get("failed") or [])
            errors.extend(item.get("errors") or [])
            freed += item.get("freed_bytes") or 0
    if not (removed or failed or errors):
        return None
    return report(removed, freed, failed, errors, name_projects=True, after_error=after_error)


def run(
    repo: Path, settings: Dict[str, Any], *, worktrees_allowed: bool, protected_numbers: Set[Tuple[str, int]] = frozenset(),
    is_serving: Callable[[Entry], bool] = lambda entry: False, force: bool = False, now: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """掃一次這個專案、照規則清理。設定關掉自動清理（``auto`` 是 false）而且不是 ``force`` 時什麼都不做，回傳 None。

    ``protected_numbers`` 是 ``(來源的專案鍵, 編號)``：這次一定不能動的 PR（剛準備好的、這次預跑要分析的）。
    沒有要清的時候回傳 None；有刪不掉的就算一個都沒清掉，也回傳結果（``failed`` 寫出原因）。
    掃描本身出錯時丟出例外，由呼叫端（``pr_review.auto_cleanup``）換成 :func:`error_report`。
    """
    if not settings.get("auto") and not force:
        return None
    moment = now if now is not None else _now()
    entries = scan(repo)

    def protected(entry: Entry) -> bool:
        return (
            (entry.key, entry.number) in protected_numbers
            or moment - entry.prepared_at < RECENT_SECONDS
            or is_serving(entry)
        )

    actions = plan(entries, settings, now=moment, worktrees_allowed=worktrees_allowed, protected=protected)
    if not actions:
        return None
    result = apply(repo, actions)
    return result if result["removed"] or result["failed"] else None
