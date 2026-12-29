#!/usr/bin/env python3
"""登入 GitHub 之後，在頁面上直接公開送出回報與回覆。

需求來源：規格 §5.4、§8.12。設計上的幾條界線：

- **送的一定是預覽時顯示過的那一份**：頁面只傳預覽的編號，內容從草稿（回覆是 ``replies.json``）裡存下來的那一份拿；
  編號不等於最新的那一份就不送，重新顯示會公開的內容。這裡不接受任何頁面傳來的文字。
- **不會多開一則**：整段拿著 ``send`` 的鎖（跨行程），連按兩次或另一個分頁也按時，後面的等前面的做完、回第一次的結果。
  發請求之前先在 ``outbox.json`` 記下「正在送」；記錄還在（逾時、服務中途關掉）的，下一次先用回報編號到 GitHub 查有沒有，再決定。
- **等 GitHub 的時候不拿草稿的鎖**：別的分頁照樣能存字。送完重讀草稿，這段時間被改過的那一份留著，只是換一個新的回報編號。
- **一天的上限**（``preferences.json`` 的 ``report_panel.daily_limit``）看 ``sends.json``：從「我的回報」拿掉一則不會讓次數變少。
- 失敗的說明都在 :data:`PROBLEMS`，只寫發生什麼事、內容還在不在；GitHub 回的內容不往外帶。
"""
from __future__ import annotations

import json
import re
import time
import urllib.parse
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

import pr_config as cfg
import pr_feedback as feedback
import pr_feedback_login as login
import pr_state as rs

OUTBOX_FILE = "outbox.json"
SENDS_FILE = "sends.json"
# 沒等到回應時，隔幾秒用回報編號查一次有沒有送出去（剛開的回報不一定馬上列得出來）
CHECK_DELAYS = (0.0, 2.0, 4.0)
# 送出之後多久還查不到，才能說「沒有送出去」：GitHub 慢的時候，過幾秒才列得出來
SETTLE_SECONDS = 60
MAX_SENDS = 200

# 失敗的說明：（送出回報、送出回覆）。``{time}`` 是可以再送的時間
_TIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
PROBLEMS = {
    "offline": ("沒有送出，連不上 GitHub。\n你寫的內容還在。", "回覆沒有送出，連不上 GitHub。\n內容還在。"),
    "refused": ("沒有送出，GitHub 沒有收下這一則。\n你寫的內容還在。", "回覆沒有送出，GitHub 沒有收下。\n內容還在。"),
    "forbidden": ("GitHub 不讓這個帳號在這裡送出，請換一個帳號。\n你寫的內容還在。", "GitHub 不讓這個帳號在這裡回覆，請換一個帳號。\n內容還在。"),
    "limited": ("GitHub 說送得太快了，{time} 之後才能再送。\n你寫的內容還在。", "GitHub 說送得太快了，{time} 之後才能再送。\n回覆的內容還在。"),
    "expired": ("GitHub 的登入過期了，要再登入一次。\n你寫的內容還在。", "GitHub 的登入過期了，要再登入一次。\n回覆的內容還在。"),
    "unsure": ("不確定有沒有送出去，正在確認。", "不確定回覆有沒有送出去，正在確認。"),
    "account": ("登入的帳號剛剛換了。還沒有送出，請再確認一次。", "登入的帳號剛剛換了。回覆還沒有送出，請再確認一次。"),
}
NOT_YET = ("現在在 GitHub 上還查不到這一則，等一下會再確認。", "現在在 GitHub 上還查不到這則回覆，等一下會再確認。")
NOT_SENT = ("GitHub 上沒有這一則，沒有送出去。你寫的內容還在，可以再送一次。", "GitHub 上沒有這則回覆，沒有送出去。內容還在，可以再送一次。")
REPLY_SENT_BEFORE = "改之前的那一則回覆已經送出去了。改過的內容還在，要補充的話再送一次。"
SENT_BEFORE = "這一則之前已經送出去了，後來改的內容不在裡面。再送一次會另外開一則。"
COMMENT_PAGES = 10


def _problem(error: login.GitHubError, reply: bool = False) -> Dict[str, Any]:
    kind = error.kind if error.kind in PROBLEMS else "refused"
    clock = datetime.fromtimestamp(error.retry_at).strftime("%H:%M") if error.retry_at else ""
    return {"ok": False, "problem": kind, "message": PROBLEMS[kind][int(reply)].replace("{time}", clock or "過幾分鐘")}


def _unknown(error: login.GitHubError, reply: bool = False) -> Dict[str, Any]:
    """以前送過、還沒確認結果，這一次又查不到：不管原因是什麼都只能說不確定，不能說「沒有送出去」。"""
    result = _problem(login.GitHubError("unsure"), reply)
    if error.kind == "limited" and error.retry_at:  # 頁面不要每幾秒再查一次
        clock = datetime.fromtimestamp(error.retry_at).strftime("%H:%M")
        result.update(wait=True, message=f"不確定{'回覆' if reply else ''}有沒有送出去。GitHub 要等到 {clock} 才能再查，到時候再確認一次。")
    return result


def _missing(before: Optional[Dict[str, Any]], now: float, reply: bool = False) -> Dict[str, Any]:
    """查了，GitHub 上沒有。剛送出不久的還不能說沒有送到（可能過幾秒才列得出來）；過了一分鐘還沒有，才能再送一次。"""
    if before and abs(now - float(before.get("at") or 0)) < SETTLE_SECONDS:
        return {"ok": False, "problem": "unsure", "settling": True, "message": NOT_YET[int(reply)]}  # settling：頁面繼續查，會有結果
    return {"ok": False, "problem": "not_sent", "message": NOT_SENT[int(reply)]}


def _other_account(who: str, shown_as: Optional[str], reply: bool = False) -> Optional[Dict[str, Any]]:
    """頁面上寫「用 @A 送出」，別的視窗已經換成 B 登入：不送，說出現在是誰。沒說是用哪個帳號的也不送。"""
    if shown_as is None or who.lower() == shown_as.lower():
        return None
    if not shown_as:
        return {"ok": False, "problem": "account", "message": PROBLEMS["account"][int(reply)]}
    return {"ok": False, "problem": "account",
            "message": f"現在登入的是 @{who}，不是剛才的 @{shown_as}。{'回覆' if reply else ''}還沒有送出，請再確認一次。"}


def _read(path: str, now: float) -> Any:
    """讀公開庫的資料。有登入就用登入的身分；沒登入或登入過期時不登入讀：確認有沒有送出去不需要重新登入。"""
    if login.logged_in():
        try:
            return login.api(path, now=now)
        except login.GitHubError as error:
            if error.kind != "expired":
                raise
    try:
        return login.call(feedback.GITHUB_API + path, now=now)
    except login.GitHubError as error:
        if error.kind == "limited":  # 說得出要等到幾點：當成連不上的話會一直再查
            raise
        raise login.GitHubError("offline") from None


# --------------------------------------------------------------------------- 送出的紀錄


def _outbox() -> Dict[str, Dict[str, Any]]:
    """「正在送」的記錄：只有確定送到、或確定沒送到才拿掉，不照時間丟。它是唯一知道「可能已經送出去」的地方。"""
    raw = rs.read_json(feedback.feedback_dir() / OUTBOX_FILE)
    items = raw.get("items") if isinstance(raw, dict) else None
    return {str(key): item for key, item in (items or {}).items() if isinstance(item, dict)}


def _set_outbox(key: str, item: Optional[Dict[str, Any]]) -> None:
    """記下（或拿掉）一則「正在送」。呼叫的人要拿著 ``send`` 的鎖。"""
    items = _outbox()
    if item is None:
        items.pop(key, None)
    else:
        items[key] = item
    rs.write_json_atomic(feedback.feedback_dir() / OUTBOX_FILE, {"schema_version": 1, "items": items})


def _sends() -> List[Dict[str, Any]]:
    raw = rs.read_json(feedback.feedback_dir() / SENDS_FILE)
    items = raw.get("sends") if isinstance(raw, dict) else None
    return [item for item in items or [] if isinstance(item, dict)]


def _log_send(kind: str, report_id: str, now: float) -> None:
    rs.write_json_atomic(feedback.feedback_dir() / SENDS_FILE,
                         {"schema_version": 1, "sends": [*_sends(), {"at": now, "kind": kind, "report": report_id}][-MAX_SENDS:]})


def sent_today(now: float) -> int:
    """今天（這台電腦的時區）已經直接送出幾則回報。"""
    today = datetime.fromtimestamp(now).date()
    return sum(1 for item in _sends() if item.get("kind") == "report" and isinstance(item.get("at"), (int, float))
               and datetime.fromtimestamp(item["at"]).date() == today)


# --------------------------------------------------------------------------- 送出回報


def issue_body(spec: Dict[str, Any], fields: Dict[str, str]) -> str:
    """公開的回報的內文，和從 GitHub 的表單送出的長得一樣（欄位的名稱當標題，沒寫的是 ``_No response_``）。

    約定裡標了 ``code`` 的欄位（錯誤訊息）放進程式碼區塊；內容裡有 ``` 時用更長的圍欄，才不會提早結束。"""
    parts = []
    for key, meta in spec["fields"].items():
        text = str(fields.get(key) or "")
        if text and meta.get("code"):
            fence = "`" * max([3, *(len(run) + 1 for run in re.findall(r"`{3,}", text))])
            text = f"{fence}{meta['code']}\n{text}\n{fence}"
        parts.append(f"### {meta['label']}\n\n{text or '_No response_'}")
    return "\n\n".join(parts) + "\n"


def _find_issue(report_id: str, now: float, who: Optional[str]) -> Optional[Dict[str, Any]]:
    """用回報編號查 ``who`` 最近開的回報裡有沒有這一則；同一個編號有好幾則時認最早的。"""
    spec = feedback.contract()
    query = {"state": "all", "sort": "created", "direction": "desc", "per_page": "100", **({"creator": who} if who else {})}
    found = _read(f"/repos/{spec['repo']}/issues?{urllib.parse.urlencode(query)}", now)
    same = [item for item in (found if isinstance(found, list) else []) if isinstance(item, dict) and "pull_request" not in item
            and isinstance(item.get("number"), int) and feedback.report_id_in(item.get("body"), spec) == report_id]
    return min(same, key=lambda item: item["number"]) if same else None


def _look_again(find: Callable[[], Optional[Dict[str, Any]]]) -> Optional[Dict[str, Any]]:
    """沒等到回應之後，隔幾秒查一次、查到就停。一次都查不成時丟 ``unsure``：還是不知道有沒有送出去。"""
    answered = False
    for delay in CHECK_DELAYS:
        time.sleep(delay)
        try:
            found = find()
        except login.GitHubError:
            continue
        answered = True
        if found:
            return found
    if not answered:
        raise login.GitHubError("unsure")
    return None


def _finish(entry: Dict[str, Any], issue: Dict[str, Any], now: float, who: Optional[str]) -> Dict[str, Any]:
    """GitHub 上有這一則了：記進「我的回報」、記一次送出、拿掉「正在送」，草稿停在送出之後的畫面。"""
    report_id, preview_id, written = entry["id"], entry["preview"]["id"], entry.get("draft")
    entry = {key: value for key, value in entry.items() if key not in ("draft", "form_url")}
    entry.update(issue=issue["number"], url=issue.get("html_url"), issue_at=issue.get("created_at"), direct=True, by=who,
                 last={"key": "sent"})
    feedback.add_report(entry)
    if not any(item.get("report") == report_id and item.get("kind") == "report" for item in _sends()):
        _log_send("report", report_id, now)
    _set_outbox(report_id, None)
    version, kept = _settle_draft(report_id, preview_id, written)
    return {"ok": True, "report_id": report_id, "version": version, "kept": kept, "sent": feedback.sent_view(entry)}


def _settle_draft(report_id: str, preview_id: str, written: Optional[Dict[str, Any]]) -> Tuple[int, bool]:
    """送出之後的草稿：還是剛才那一份就清掉、停在送出之後的畫面；這段時間在別的分頁改過的留著（回傳 True），但不能再用同一個回報編號。"""
    with feedback.locked("draft"):
        draft = feedback.load_draft()
        # 別的分頁只是按了「回去修改」、一個字都沒改：和送出的那一份一樣，也清掉，不然會再送一則一樣的
        same = bool(written) and draft.get("report_id") == report_id and all(
            draft.get(key) == written.get(key) for key in ("fields", "attach_error", "error_ref", "file", "restored"))
        if same or feedback.confirmed(draft, preview_id):
            fresh = feedback.empty_draft(draft["version"])
            fresh.update(step="sent", sent=report_id)
            return int(feedback.save_draft(fresh)["version"]), False
        if draft.get("report_id") == report_id:
            draft.update(report_id=None, preview=None, step="write" if draft["step"] == "confirm" else draft["step"])
            feedback.save_draft(draft)
        return int(draft["version"]), any(str(text).strip() for text in draft["fields"].values())


def _sent_before(entry: Dict[str, Any], before: Dict[str, Any], context: Dict[str, Any], now: float) -> Optional[Dict[str, Any]]:
    """上一次按「公開送出」不確定結果的那一則：查 GitHub 上有沒有。有就回傳要給頁面的結果，沒有是 ``None``，查不到就丟例外。"""
    report_id, who = entry["id"], before.get("by") or login.logged_in()
    found = _find_issue(report_id, now, who)
    if not found:
        return None
    if before.get("preview") in (None, entry["preview"]["id"]):  # 沒有記錄（None）時，同一個回報編號就是這一則
        return _finish(entry, found, now, who)
    # 送出去的是改之前的那一份：記下那一則，現在這一份換新的編號
    old = {**{key: value for key, value in entry.items() if key != "draft"}, "shots": 0}  # 截圖跟著現在這一份
    _finish({**old, "preview": before.get("made") or entry["preview"], "title": before.get("title") or entry["title"]}, found, now, who)
    with feedback.locked("draft"):
        fresh = feedback.stale(feedback.load_draft(), feedback.contract(), context, now)
    return {**fresh, "problem": "sent_before", "message": SENT_BEFORE}


def send_by_form(preview_id: str, context: Dict[str, Any], now: Optional[float] = None, shots: Any = None) -> Dict[str, Any]:
    """「到 GitHub 的表單送出」。同一則正在直接送出時先等它做完；上一次不確定有沒有送出去的先查過，
    查不到結果就不開表單：表單上再送一次就是第二則。"""
    moment = time.time() if now is None else now
    with feedback.locked("send"):
        with feedback.locked("draft"):
            draft = feedback.load_draft()
            made = feedback.confirmed(draft, preview_id)
            entry = feedback.report_entry(feedback.with_shots(draft, shots), made, moment) if made else None
        before = _outbox().get(entry["id"]) if entry else None
        if entry and before:
            try:
                done = _sent_before(entry, before, context, moment)
            except login.GitHubError as error:
                return _unknown(error)
            if done:
                return done
            missing = _missing(before, moment)
            if missing["problem"] == "unsure":
                return missing
        return feedback.send(preview_id, context, now, shots)


def send(preview_id: str, context: Dict[str, Any], *, only_check: bool = False, shown_as: Optional[str] = None,
         now: Optional[float] = None, shots: Any = None) -> Dict[str, Any]:
    """「公開送出」。``only_check``：上一次沒等到回應，只查有沒有送出去，不送。``shown_as``：頁面上寫的是用哪個帳號送。
    ``shots``：按下去的那個分頁有幾張截圖要貼。"""
    spec = feedback.contract()
    moment = time.time() if now is None else now
    with feedback.locked("send"):
        with feedback.locked("draft"):
            draft = feedback.load_draft()
            again = feedback.already_sent(draft, preview_id)
            if again:
                return again
            made = feedback.confirmed(draft, preview_id)
            if made is None:
                return feedback.stale(draft, spec, context, moment)
            entry = feedback.report_entry(feedback.with_shots(draft, shots), made, moment)
        report_id = entry["id"]
        who = login.logged_in()
        try:
            before = _outbox().get(report_id)
            if before or only_check:  # 只查的時候沒有記錄也要問 GitHub，不能沒查就說沒有送出去
                try:
                    done = _sent_before(entry, before or {}, context, moment)
                except login.GitHubError as error:
                    return _unknown(error)
                if done:
                    return done
                missing = _missing(before, moment)
                if only_check or missing["problem"] == "unsure":
                    return missing
            if not who:  # 不往下走：沒有名字可以比對，這一刻別的視窗剛好登入的話會用那個帳號送出
                raise login.GitHubError("expired")
            other = _other_account(who, shown_as)
            if other:
                return other
            count, limit = sent_today(moment), cfg.report_daily_limit()
            if count >= limit:
                return {"ok": False, "problem": "daily", "message": f"今天已經從這台電腦送出 {count} 則，明天才能再送。"}
            _set_outbox(report_id, {"preview": preview_id, "at": moment, "by": who, "title": entry["title"], "made": entry["preview"]})
            try:
                issue = login.api(f"/repos/{spec['repo']}/issues", {"title": made["title"], "body": issue_body(spec, made["fields"])}, moment,
                                  who=who)
                if not isinstance(issue, dict) or not isinstance(issue.get("number"), int):
                    raise login.GitHubError("unsure")
            except login.GitHubError as error:
                if error.kind != "unsure":
                    _set_outbox(report_id, before)  # 確定沒有送到
                    raise
                issue = _look_again(lambda: _find_issue(report_id, moment, who))
                if issue is None:  # 查了幾次都沒有。「正在送」的記錄留著：再按一次時會先查，晚一點才出現的也不會多開一則
                    return _missing(_outbox().get(report_id), moment)
            return _finish(entry, issue, moment, who)
        except login.GitHubError as error:
            return _problem(error)


# --------------------------------------------------------------------------- 送出回覆


def _find_comment(repo: str, number: int, body: str, after: str, who: Optional[str], now: float) -> Optional[Dict[str, Any]]:
    """這個帳號在 ``after`` 之後有沒有留過一樣的話。``after`` 是 GitHub 給的時間（上一次回覆的時間），空的就全部看：
    不能用這台電腦的時間，時鐘快幾分鐘就會漏掉剛送出去的那一則、再送一次。"""
    for page in range(1, COMMENT_PAGES + 1):
        found = _read(f"/repos/{repo}/issues/{number}/comments?per_page=100&page={page}" + (f"&since={after}" if after else ""), now)
        found = found if isinstance(found, list) else []
        for item in found:
            if not isinstance(item, dict) or str((item.get("user") or {}).get("login") or "").lower() != str(who or "").lower():
                continue
            if after and str(item.get("created_at") or "") <= after:
                continue  # 上一次的回覆：又被問一次時，可以再回一樣的話
            if str(item.get("body") or "").replace("\r\n", "\n").strip() == body.strip():
                return item
        if len(found) < 100:
            break
    return None


def _posted_at(comment: Any, now: float) -> str:
    """留言的時間。用 GitHub 的：之後要和它貼標籤的時間比，這台電腦的時鐘可能不準。"""
    created = comment.get("created_at") if isinstance(comment, dict) else None
    return created if isinstance(created, str) and _TIME_RE.match(created) else feedback.iso(now)


def reply(report_id: str, preview_id: str, *, only_check: bool = False, shown_as: Optional[str] = None,
          now: Optional[float] = None) -> Dict[str, Any]:
    """「公開送出回覆」：用登入的帳號在那一則底下留言。只認預覽過的那一份的編號；同一份只送一次。"""
    spec = feedback.contract()
    moment = time.time() if now is None else now
    with feedback.locked("send"):
        saved = feedback.replies_of(report_id)
        entry = next((r for r in feedback.load_reports() if r.get("id") == report_id), None) or {}
        answered = feedback.answered_at({"id": report_id, **entry}, {report_id: saved})
        if preview_id and saved.get("posted") == preview_id and answered:
            return {"ok": True, "again": True, "replied_at": answered}  # 連按兩次。又再問一次時，一樣的話可以再送
        made = saved.get("preview") or {}
        if not preview_id or made.get("id") != preview_id or not made.get("body"):
            return {"ok": False, "stale": True, "message": feedback.STALE_MESSAGE, "preview": saved.get("preview")}
        number, who = entry.get("issue"), login.logged_in()
        if not isinstance(number, int):
            return {"ok": False, "problem": "not_found", "message": "還沒在 GitHub 上看到這一則，等一下再回覆。內容還在。"}
        if who and entry.get("by") and str(entry["by"]).lower() != who.lower():
            # 只有開回報的那個帳號回覆，公開庫才會再試一次修正
            return {"ok": False, "problem": "other_account",
                    "message": f"這一則是用 @{entry['by']} 開的，要用同一個帳號回覆，才會繼續處理。內容還在。"}
        key = f"reply:{report_id}"

        after = str(saved.get("posted_at") or "")
        before = _outbox().get(key)
        first = before or {}
        edited = bool(before) and first.get("preview") != preview_id and bool(first.get("body"))

        def find(body: str) -> Optional[Dict[str, Any]]:
            return _find_comment(str(spec["repo"]), number, body, after if _TIME_RE.match(after) else "", first.get("by") or who, moment)

        comment = None
        if before or only_check:
            try:  # 還沒確認的那一則如果是改之前的字，要用那時候的字去找
                comment = find(str(first["body"]) if edited else made["body"])
            except login.GitHubError as error:
                return _unknown(error, reply=True)
            asked = str(entry.get("asked_at") or "")[:19]
            if comment is not None and before and not only_check and str(comment.get("created_at") or "")[:19] < asked:
                # 送到的是上一次被問時的回覆，之後又被問了一次：那一則到此為止，這一次照樣要送
                after = _posted_at(comment, moment)
                _set_outbox(key, None)
                feedback.change_reply(report_id, posted=first.get("preview"), posted_at=after)
                comment, before, first, edited = None, None, {}, False
            missing = _missing(before, moment, reply=True)
            if comment is None and (only_check or missing["problem"] == "unsure"):
                return missing
        if comment is not None and edited:  # 送到的是改之前的那一則：記下來，改過的字留著，由使用者決定要不要再送
            posted_at = _posted_at(comment, moment)
            _set_outbox(key, None)
            _log_send("reply", report_id, moment)
            feedback.change_reply(report_id, posted=first["preview"], posted_at=posted_at)
            return {"ok": False, "problem": "sent_before", "message": REPLY_SENT_BEFORE, "replied_at": posted_at}
        if comment is None:
            if not who:
                return _problem(login.GitHubError("expired"), reply=True)
            other = _other_account(who, shown_as, reply=True)
            if other:
                return other
            _set_outbox(key, {"preview": preview_id, "at": moment, "by": who, "body": made["body"]})
            try:
                comment = login.api(f"/repos/{spec['repo']}/issues/{number}/comments", {"body": made["body"]}, moment, who=who)
            except login.GitHubError as error:
                if error.kind != "unsure":
                    _set_outbox(key, before)
                    return _problem(error, reply=True)
                first = {"by": who}
                try:
                    comment = _look_again(lambda: find(made["body"]))
                except login.GitHubError as unsure:
                    return _problem(unsure, reply=True)
                if comment is None:
                    return _missing(_outbox().get(key), moment, reply=True)
        _set_outbox(key, None)
        _log_send("reply", report_id, moment)
        posted_at = _posted_at(comment, moment)
        done: Dict[str, Any] = {"posted": preview_id, "posted_at": posted_at}
        with feedback.locked("replies"):
            if (feedback.replies_of(report_id).get("preview") or {}).get("id") == preview_id:
                done.update(text="", preview=None, restored=[])  # 這段時間在別的分頁改過的字不清掉
            feedback.change_reply(report_id, **done)
        return {"ok": True, "replied_at": posted_at}


# --------------------------------------------------------------------------- 截圖貼好了沒

# 還差截圖的畫面多久查一次（秒）：登入的、沒登入的（每個對外 IP 每小時只有 60 次，
# 整個辦公室共用，所以三分鐘才查一次；回到這個分頁時會馬上查）。離上一次太近的不查，直接回還要等多久
SHOT_WAIT = (10, 180)
SHOT_GAP = (4, 20)
_shot_checks: Dict[str, float] = {}


def _count_pasted(repo: str, number: int, after: str, by: Optional[str], now: float) -> Tuple[int, Optional[str]]:
    """``by`` 在那一則底下貼了幾張圖、最後一張是什麼時候。不知道是誰開的（查不到）時，機器人以外的都算。"""
    total, last = 0, None
    for page in range(1, COMMENT_PAGES + 1):
        found = _read(f"/repos/{repo}/issues/{number}/comments?per_page=100&page={page}" + (f"&since={after}" if after else ""), now)
        found = found if isinstance(found, list) else []
        for item in found:
            user = item.get("user") if isinstance(item, dict) and isinstance(item.get("user"), dict) else {}
            mine = str(user.get("login") or "").lower() == by.lower() if by else user.get("type") != "Bot"
            images = feedback.count_images(item.get("body")) if mine else 0
            if images:
                total += images
                last = max(str(last or ""), str(item.get("updated_at") or item.get("created_at") or "")) or None
        if len(found) < 100:
            break
    return total, last


def check_shots(report_id: str, now: Optional[float] = None) -> Dict[str, Any]:
    """「還差截圖」的畫面問：貼好了沒。貼的圖夠了就記下來（``done``），不夠就回還差幾張（``left``）與多久後再問（``wait``，秒）。

    圖由使用者自己貼到 GitHub（GitHub 沒有給 App 上傳圖片的方法），所以只能看那一則的留言裡有沒有出現圖，
    再加上他在表單上就放好的（``form_shots``，查進度時記下的）。離上一次太近時不去查，回 ``skipped``：
    那不是「查成功了」，頁面上「查不到」的那一句要留著。"""
    moment = time.time() if now is None else now
    entry = next((r for r in feedback.load_reports() if r.get("id") == report_id), None)
    if entry is None:
        return {"ok": False, "message": "這台電腦上沒有這一則的紀錄了。", "wait": 300}
    want = entry.get("shots") if isinstance(entry.get("shots"), int) else 0
    if not want:
        return {"ok": True, "done": True, "left": 0}
    if not isinstance(entry.get("issue"), int):
        return {"ok": False, "message": "還沒在 GitHub 上看到這一則，等一下再貼。", "wait": 60}
    signed = int(not login.logged_in())
    wait, gap = SHOT_WAIT[signed], SHOT_GAP[signed]
    waited = moment - _shot_checks.get(report_id, float("-inf"))
    if 0 <= waited < gap:
        return {"ok": True, "done": False, "skipped": True, "left": want, "wait": max(1, int(gap - waited) + 1)}
    _shot_checks[report_id] = moment
    after = str(entry.get("issue_at") or "")
    try:
        total, last = _count_pasted(str(feedback.contract()["repo"]), entry["issue"], after if _TIME_RE.match(after) else "",
                                    entry.get("by") or None, moment)
    except login.GitHubError as error:
        if error.kind == "limited" and error.retry_at:
            clock = datetime.fromtimestamp(error.retry_at).strftime("%H:%M")
            return {"ok": False, "message": f"GitHub 要等到 {clock} 才能再查，到時候會自己再查。", "wait": max(30, int(error.retry_at - moment) + 1)}
        return {"ok": False, "message": "查不到貼好了沒，連不上 GitHub。等一下會再查。", "wait": 30}
    total += entry["form_shots"] if isinstance(entry.get("form_shots"), int) else 0
    if total < want:
        return {"ok": True, "done": False, "left": want - total, "wait": wait}
    feedback.change_report(report_id, shots=0, image_at=last or feedback.iso(moment))
    return {"ok": True, "done": True, "left": 0}


def drop_shots(report_id: str) -> Dict[str, Any]:
    """「不放截圖了」：這一則不再提醒。圖本來就只在頁面的記憶體裡，這裡沒有東西要刪。"""
    if not feedback.change_report(report_id, shots=0):
        return {"ok": False, "message": "這台電腦上沒有這一則的紀錄了。"}
    return {"ok": True}
