#!/usr/bin/env python3
"""登入 GitHub 之後，在頁面上直接公開送出回報與回覆。

需求來源：規格 §5.4、§8.12。設計上的幾條界線：

- **送的一定是預覽時顯示過的那一份**：頁面只傳預覽的編號，內容從草稿（回覆是 ``replies.json``）裡存下來的那一份拿；
  編號不等於最新的那一份就不送，重新顯示會公開的內容。這裡不接受任何頁面傳來的文字。
- **不會多開一則**：整段拿著 ``send`` 的鎖（跨行程），連按兩次或另一個分頁也按時，後面的等前面的做完、回第一次的結果。
  發請求之前先在 ``outbox.json`` 記下「正在送」；記錄還在（逾時、服務中途關掉）的，下一次先用回報編號到 GitHub 查有沒有，再決定。
- **等 GitHub 的時候不拿草稿的鎖**：別的分頁照樣能存字。送完重讀草稿，這段時間被改過的那一份留著，只是換一個新的回報編號。
- **每一種結果都在** :data:`RESULTS` **登記**：算「送出了、沒有送出、不確定」的哪一種（``pr_outcome``），以及對使用者說的話。
  所有的回答都經 :func:`_result`，頁面只看 ``outcome`` 決定要不要鎖住按鈕、要不要再確認；沒登記過的一律算不確定。
- **不確定的那一則不會被忘記**：:func:`settle` 把「正在送」的每一則查到有結果為止，不管寫它的那一頁還在不在、草稿是不是已經換成別則。
- **一天的上限**（``preferences.json`` 的 ``report_panel.daily_limit``）看 ``sends.json``：從「我的回報」拿掉一則不會讓次數變少。
- 說明只寫發生什麼事、內容還在不在；GitHub 回的內容不往外帶。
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
import pr_outcome as outcomes
import pr_state as rs
from pr_outcome import NOT_SENT, SENT, UNSURE

SENDS_FILE = "sends.json"
# 沒等到回應時，隔幾秒用回報編號查一次有沒有送出去（剛開的回報不一定馬上列得出來）
CHECK_DELAYS = (0.0, 2.0, 4.0)
MAX_SENDS = 200
COMMENT_PAGES = 10
_TIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

# 每一種結果：（算哪一種、送出回報時說的話、送出回覆時說的話）。冒號後面是同一種的另一種說法，頁面看到的 ``problem`` 是冒號前面那個。
# 新增一種只要加一列；``GitHubError`` 的種類沒有登記在這裡的，照「不確定」處理。
RESULTS: Dict[str, Tuple[str, str, str]] = {
    "offline": (NOT_SENT, "沒有送出，連不上 GitHub。\n你寫的內容還在。", "回覆沒有送出，連不上 GitHub。\n內容還在。"),
    "refused": (NOT_SENT, "沒有送出，GitHub 沒有收下這一則。\n你寫的內容還在。", "回覆沒有送出，GitHub 沒有收下。\n內容還在。"),
    "forbidden": (NOT_SENT, "GitHub 不讓這個帳號在這裡送出，請換一個帳號。\n你寫的內容還在。",
                  "GitHub 不讓這個帳號在這裡回覆，請換一個帳號。\n內容還在。"),
    "limited": (NOT_SENT, "GitHub 說送得太快了，{time} 之後才能再送。\n你寫的內容還在。",
                "GitHub 說送得太快了，{time} 之後才能再送。\n回覆的內容還在。"),
    "expired": (NOT_SENT, "GitHub 的登入過期了，要再登入一次。\n你寫的內容還在。", "GitHub 的登入過期了，要再登入一次。\n回覆的內容還在。"),
    "account": (NOT_SENT, "登入的帳號剛剛換了。還沒有送出，請再確認一次。", "登入的帳號剛剛換了。回覆還沒有送出，請再確認一次。"),
    "account:named": (NOT_SENT, "現在登入的是 @{who}，不是剛才的 @{shown}。還沒有送出，請再確認一次。",
                      "現在登入的是 @{who}，不是剛才的 @{shown}。回覆還沒有送出，請再確認一次。"),
    "other_account": (NOT_SENT, "", "這一則是用 @{by} 開的，要用同一個帳號回覆，才會繼續處理。內容還在。"),
    "not_found": (NOT_SENT, "", "還沒在 GitHub 上看到這一則，等一下再回覆。內容還在。"),
    "daily": (NOT_SENT, "今天已經從這台電腦送出 {count} 則，明天才能再送。", ""),
    "not_sent": (NOT_SENT, "GitHub 上沒有這一則，沒有送出去。你寫的內容還在，可以再送一次。",
                 "GitHub 上沒有這則回覆，沒有送出去。內容還在，可以再送一次。"),
    # 送到的是改之前的那一份；現在這一份還沒有送
    "sent_before": (NOT_SENT, "這一則之前已經送出去了，後來改的內容不在裡面。再送一次會另外開一則。",
                    "改之前的那一則回覆已經送出去了。改過的內容還在，要補充的話再送一次。"),
    "unsure": (UNSURE, "不確定有沒有送出去，正在確認。", "不確定回覆有沒有送出去，正在確認。"),
    "unsure:settling": (UNSURE, "現在在 GitHub 上還查不到這一則，等一下會再確認。", "現在在 GitHub 上還查不到這則回覆，等一下會再確認。"),
    "unsure:limited": (UNSURE, "不確定有沒有送出去。GitHub 要等到 {time} 才能再查，到時候再確認一次。",
                       "不確定回覆有沒有送出去。GitHub 要等到 {time} 才能再查，到時候再確認一次。"),
}


def _clock(at: Optional[float]) -> str:
    return datetime.fromtimestamp(at).strftime("%H:%M") if at else "過幾分鐘"


def _result(kind: str, reply: bool = False, words: Optional[Dict[str, Any]] = None, **more: Any) -> Dict[str, Any]:
    """:data:`RESULTS` 裡某一種結果的回答。``words`` 填進說明裡的空格，``more`` 是頁面另外要的欄位。"""
    if kind not in RESULTS:
        kind = "unsure"
    outcome, *texts = RESULTS[kind]
    return outcomes.answer(outcome, texts[int(reply)].format(**(words or {})), problem=kind.split(":")[0], **more)


def _problem(error: login.GitHubError, reply: bool = False) -> Dict[str, Any]:
    return _result(error.kind, reply, {"time": _clock(error.retry_at)})


def _still_unsure(error: login.GitHubError, reply: bool = False) -> Dict[str, Any]:
    """以前送過、還沒確認結果，這一次又查不到：不管原因是什麼都只能說不確定，不能說「沒有送出去」。"""
    if error.kind == "limited" and error.retry_at:  # 頁面不要每幾秒再查一次
        return _result("unsure:limited", reply, {"time": _clock(error.retry_at)}, wait=True)
    return _result("unsure", reply)


def _absent(before: Optional[Dict[str, Any]], now: float, reply: bool = False) -> Dict[str, Any]:
    """查成功了，GitHub 上沒有：剛送出不久的還不能說沒有送到（``settling``：頁面繼續查，會有結果）。"""
    if outcomes.when_absent(_sent_at(before), now) == UNSURE:
        return _result("unsure:settling", reply, settling=True)
    return _result("not_sent", reply)


def _sent_at(item: Optional[Dict[str, Any]]) -> Optional[float]:
    at = (item or {}).get("at")
    return float(at) if isinstance(at, (int, float)) else None


def _other_account(who: str, shown_as: Optional[str], reply: bool = False) -> Optional[Dict[str, Any]]:
    """頁面上寫「用 @A 送出」，別的視窗已經換成 B 登入：不送，說出現在是誰。沒說是用哪個帳號的也不送。"""
    if shown_as is None or who.lower() == shown_as.lower():
        return None
    return _result("account:named" if shown_as else "account", reply, {"who": who, "shown": shown_as})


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


def _finish(entry: Dict[str, Any], issue: Dict[str, Any], now: float, who: Optional[str], direct: bool = True) -> Dict[str, Any]:
    """GitHub 上有這一則了：記進「我的回報」、記一次送出、拿掉「正在送」，草稿停在送出之後的畫面。

    ``direct=False`` 是使用者自己在 GitHub 的表單上送出的：不算進一天的上限。"""
    report_id, preview_id, written = entry["id"], (entry.get("preview") or {}).get("id"), entry.get("draft")
    entry = {key: value for key, value in entry.items() if key not in ("draft", "form_url")}
    entry.update(issue=issue["number"], url=issue.get("html_url"), issue_at=issue.get("created_at"), direct=direct, by=who,
                 last={"key": "sent"})
    feedback.add_report(entry)
    if direct and not any(item.get("report") == report_id and item.get("kind") == "report" for item in _sends()):
        _log_send("report", report_id, now)
    feedback.set_outbox(report_id, None)
    version, kept = _settle_draft(report_id, preview_id, written)
    return outcomes.answer(SENT, report_id=report_id, version=version, kept=kept, sent=feedback.sent_view(entry))


def _settle_draft(report_id: str, preview_id: Optional[str], written: Optional[Dict[str, Any]]) -> Tuple[int, bool]:
    """送出之後的草稿：還是剛才那一份就清掉、停在送出之後的畫面；這段時間在別的分頁改過的留著（回傳 True），但不能再用同一個回報編號。"""
    with feedback.locked("draft"):
        draft = feedback.load_draft()
        # 別的分頁只是按了「回去修改」、一個字都沒改：和送出的那一份一樣，也清掉，不然會再送一則一樣的
        same = bool(written) and draft.get("report_id") == report_id and all(
            draft.get(key) == written.get(key) for key in ("fields", "attach_error", "error_ref", "file", "restored"))
        if same or feedback.confirmed(draft, preview_id or ""):
            fresh = feedback.empty_draft(draft["version"])
            fresh.update(step="sent", sent=report_id)
            return int(feedback.save_draft(fresh)["version"]), False
        if draft.get("report_id") == report_id:
            draft.update(report_id=None, form=None, preview=None, step="write" if draft["step"] == "confirm" else draft["step"])
            feedback.save_draft(draft)
        return int(draft["version"]), any(str(text).strip() for text in draft["fields"].values())


def _stale(draft: Dict[str, Any], context: Dict[str, Any], now: float) -> Dict[str, Any]:
    """編號不是最新的那一份：什麼都沒送，重新顯示會公開的內容。"""
    return {**feedback.stale(draft, feedback.contract(), context, now), "outcome": NOT_SENT}


def _settle_report(report_id: str, item: Dict[str, Any], now: float, fallback: Optional[Dict[str, Any]] = None
                   ) -> Tuple[str, Dict[str, Any]]:
    """可能已經送出去的那一則，到 GitHub 查一次。回傳（那一則算哪一種、給頁面的回答），並照結果收好紀錄。

    ``item`` 是「正在送」的紀錄（或開過表單的紀錄）；``fallback`` 是草稿現在的那一份，紀錄不完整時補用。"""
    who = item["by"] if "by" in item else login.logged_in()
    try:
        issue = _find_issue(report_id, now, who)
    except login.GitHubError as error:
        return UNSURE, _still_unsure(error)
    if issue:
        author = str((issue.get("user") or {}).get("login") or "") or who
        return SENT, _finish(feedback.outbox_entry(report_id, item, fallback), issue, now, author, direct=not item.get("form"))
    answer = _absent(item, now)
    if answer["outcome"] == NOT_SENT:
        _not_delivered(report_id, item)
    return str(answer["outcome"]), answer


def _not_delivered(report_id: str, item: Dict[str, Any]) -> None:
    """確定沒有送到：寫的內容不能跟著不見。

    草稿還是這一則時內容就在草稿裡；紀錄標成 ``absent`` 留著，再送之前會先查一次（晚一點才出現的也不會多開一則）。
    草稿已經換成別則時，把它放進「我的回報」（和開過表單、還沒送出的一樣，可以打開表單、也可以放回草稿）。"""
    if report_id not in feedback.outbox():
        return
    if feedback.load_draft().get("report_id") == report_id:
        feedback.set_outbox(report_id, {**item, "absent": True})
        return
    if not item.get("absent"):
        feedback.add_report(feedback.outbox_entry(report_id, item))
    feedback.set_outbox(report_id, None)


def settle(now: Optional[float] = None) -> None:
    """把還不知道結果的每一則（回報與回覆）到 GitHub 查一次。看進度時先做：寫它的那一頁關掉了，也會有結果。

    別的分頁正在送的時候不等它，下次再說。"""
    moment = time.time() if now is None else now
    if not feedback.outbox():
        return
    with feedback.locked("send", wait=False) as mine:
        if not mine:
            return
        for key, item in feedback.outbox().items():
            if item.get("absent"):  # 已經知道沒送到：草稿還是它就留著，不是了就不用再記
                if feedback.load_draft().get("report_id") != key:
                    feedback.set_outbox(key, None)
                continue
            if 0 <= moment - float(item.get("looked") or 0) < feedback.MIN_REFRESH_SECONDS:
                continue  # 剛查過：不登入每小時只有 60 次，而且頁面自己也在查
            if key.startswith(feedback.REPLY_KEY):
                _, answer = _settle_reply(key[len(feedback.REPLY_KEY):], item, moment)
            else:
                _, answer = _settle_report(key, item, moment)
            if answer["outcome"] != UNSURE:
                continue
            if not answer.get("settling") and not answer.get("wait"):
                return  # 連不上：後面的也查不到，不用一則一則等到逾時
            feedback.set_outbox(key, {**item, "looked": moment})


def _earlier(report_id: str, preview_id: str, before: Dict[str, Any], entry: Dict[str, Any], context: Dict[str, Any], now: float
             ) -> Tuple[str, Dict[str, Any]]:
    """這一則以前可能已經送出去了：先查。送到的是改之前的那一份時，現在這一份換新的編號、重新給使用者看。"""
    earlier, answer = _settle_report(report_id, before, now, entry)
    if earlier == SENT and before.get("preview") not in (None, preview_id):
        with feedback.locked("draft"):
            fresh = _stale(feedback.load_draft(), context, now)
        answer = {**fresh, **_result("sent_before")}
    return earlier, answer


def send_by_form(preview_id: str, context: Dict[str, Any], now: Optional[float] = None, shots: Any = None) -> Dict[str, Any]:
    """「到 GitHub 的表單送出」。同一則正在直接送出時先等它做完；上一次不確定有沒有送出去的先查過，
    查不到結果就不開表單：表單上再送一次就是第二則。

    這條路的 ``sent`` 是「換到送出之後的畫面了」：真的送出由使用者在 GitHub 上按。"""
    moment = time.time() if now is None else now
    with feedback.locked("send"):
        with feedback.locked("draft"):
            draft = feedback.load_draft()
            made = feedback.confirmed(draft, preview_id)
            entry = feedback.report_entry(feedback.with_shots(draft, shots), made, moment) if made else None
        before = feedback.outbox().get(entry["id"]) if entry else None
        if entry and before:
            earlier, answer = _earlier(entry["id"], preview_id, before, entry, context, moment)
            if earlier != NOT_SENT:
                return answer
            feedback.set_outbox(entry["id"], None)  # 確定沒有送到：從這裡開始走表單
        result = feedback.send(preview_id, context, now, shots)
        return {**result, "outcome": SENT if result.get("ok") else NOT_SENT}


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
                return {**again, "outcome": SENT}
            made = feedback.confirmed(draft, preview_id)
            if made is None:
                return _stale(draft, context, moment)
            entry = feedback.report_entry(feedback.with_shots(draft, shots), made, moment)
        report_id, who = entry["id"], login.logged_in()
        # 開過表單又「回去修改」的（draft["form"]）：使用者可能已經在 GitHub 上按過送出
        before = feedback.outbox().get(report_id) or draft.get("form")
        if before or only_check:  # 只查的時候沒有記錄也要問 GitHub，不能沒查就說沒有送出去
            earlier, answer = _earlier(report_id, preview_id, before or {"entry": entry}, entry, context, moment)
            if only_check or earlier != NOT_SENT:
                return answer
        if not who:  # 不往下走：沒有名字可以比對，這一刻別的視窗剛好登入的話會用那個帳號送出
            return _result("expired")
        other = _other_account(who, shown_as)
        if other:
            return other
        count = sent_today(moment)
        if count >= cfg.report_daily_limit():
            return _result("daily", words={"count": count})
        kept = feedback.outbox().get(report_id)
        feedback.set_outbox(report_id, {"preview": preview_id, "at": moment, "by": who, "entry": entry})
        try:
            issue = login.api(f"/repos/{spec['repo']}/issues", {"title": made["title"], "body": issue_body(spec, made["fields"])}, moment,
                              who=who)
            if not isinstance(issue, dict) or not isinstance(issue.get("number"), int):
                raise login.GitHubError("unsure")
        except login.GitHubError as error:
            problem = _problem(error)
            if problem["outcome"] != UNSURE:
                feedback.set_outbox(report_id, kept)  # 確定沒有送到
                return problem
            try:
                issue = _look_again(lambda: _find_issue(report_id, moment, who))
            except login.GitHubError as unsure:
                return _problem(unsure)
            if issue is None:  # 查了幾次都沒有。「正在送」的記錄留著：再按一次時會先查，晚一點才出現的也不會多開一則
                return _absent(feedback.outbox().get(report_id), moment)
        return _finish(entry, issue, moment, who)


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


def _last_reply(report_id: str) -> str:
    return str(feedback.replies_of(report_id).get("posted_at") or "")


def _look_for_reply(report_id: str, body: str, after: str, who: Optional[str], now: float) -> Optional[Dict[str, Any]]:
    """這則回覆在 GitHub 上了沒：``who`` 在 ``after`` 之後有沒有留過一樣的話。"""
    entry = next((r for r in feedback.load_reports() if r.get("id") == report_id), None) or {}
    if not isinstance(entry.get("issue"), int):
        return None
    return _find_comment(str(feedback.contract()["repo"]), entry["issue"], body, after if _TIME_RE.match(after) else "", who, now)


def _finish_reply(report_id: str, preview_id: Any, comment: Any, now: float) -> str:
    """GitHub 上有這則回覆了：記下來、拿掉「正在送」，寫的字還是那一份就清掉（這段時間改過的留著）。回傳留言的時間。"""
    posted_at = _posted_at(comment, now)
    asked = next((str(r.get("asked_at") or "") for r in feedback.load_reports() if r.get("id") == report_id), "")
    done: Dict[str, Any] = {"posted": preview_id, "posted_at": posted_at}
    feedback.set_outbox(feedback.REPLY_KEY + report_id, None)
    _log_send("reply", report_id, now)
    with feedback.locked("replies"):
        same = (feedback.replies_of(report_id).get("preview") or {}).get("id") == preview_id
        if same and posted_at[:19] >= asked[:19]:  # 之後又被問了一次的：那是上一次的回答，一樣的話可能正要再送
            done.update(text="", preview=None, restored=[])
        feedback.change_reply(report_id, **done)
    return posted_at


def _settle_reply(report_id: str, item: Dict[str, Any], now: float) -> Tuple[str, Dict[str, Any]]:
    """可能已經送出去的那則回覆，到 GitHub 查一次。回傳（那一則算哪一種、給頁面的回答），並照結果收好紀錄。"""
    try:
        after = str(item["after"] if "after" in item else _last_reply(report_id))
        comment = _look_for_reply(report_id, str(item.get("body") or ""), after, item["by"] if "by" in item else login.logged_in(), now)
    except login.GitHubError as error:
        return UNSURE, _still_unsure(error, reply=True)
    if comment:
        return SENT, outcomes.answer(SENT, replied_at=_finish_reply(report_id, item.get("preview"), comment, now))
    answer = _absent(item, now, reply=True)
    if answer["outcome"] == NOT_SENT and feedback.REPLY_KEY + report_id in feedback.outbox():
        feedback.set_outbox(feedback.REPLY_KEY + report_id, None)  # 寫的字在 replies.json，沒有東西會不見
    return str(answer["outcome"]), answer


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
            return outcomes.answer(SENT, again=True, replied_at=answered)  # 連按兩次。又再問一次時，一樣的話可以再送
        made = saved.get("preview") or {}
        if not preview_id or made.get("id") != preview_id or not made.get("body"):
            return outcomes.answer(NOT_SENT, feedback.STALE_MESSAGE, stale=True, preview=saved.get("preview"))
        number, who = entry.get("issue"), login.logged_in()
        if not isinstance(number, int):
            return _result("not_found", reply=True)
        if who and entry.get("by") and str(entry["by"]).lower() != who.lower():
            # 只有開回報的那個帳號回覆，公開庫才會再試一次修正
            return _result("other_account", reply=True, words={"by": entry["by"]})
        key = feedback.REPLY_KEY + report_id
        before = feedback.outbox().get(key)
        if before or only_check:
            earlier, answer = _settle_reply(report_id, before or {"preview": preview_id, "body": made["body"]}, moment)
            if only_check or earlier == UNSURE:
                return answer
            if earlier == SENT and (before or {}).get("preview") != preview_id:  # 送到的是改之前的那一則
                return {**answer, **_result("sent_before", reply=True)}
            if earlier == SENT and str(answer["replied_at"])[:19] >= str(entry.get("asked_at") or "")[:19]:
                return answer
            # 送到的是上一次被問時的回答，之後又被問了一次：那一則到此為止，這一次照樣要送
        if not who:
            return _result("expired", reply=True)
        other = _other_account(who, shown_as, reply=True)
        if other:
            return other
        # 比這個早的留言不是這一次送的：上一次的回覆，或這一次被問之前他在 GitHub 網頁上留的同一句話。
        # 送的當下就記下來：等結果的時候可能又被問一次，那時候再算就會漏掉剛送出去的這一則
        after = max(_last_reply(report_id), str(entry.get("asked_at") or ""))
        feedback.set_outbox(key, {"preview": preview_id, "at": moment, "by": who, "body": made["body"], "after": after})
        try:
            comment = login.api(f"/repos/{spec['repo']}/issues/{number}/comments", {"body": made["body"]}, moment, who=who)
        except login.GitHubError as error:
            problem = _problem(error, reply=True)
            if problem["outcome"] != UNSURE:
                feedback.set_outbox(key, None)
                return problem
            try:
                comment = _look_again(lambda: _look_for_reply(report_id, made["body"], after, who, moment))
            except login.GitHubError as unsure:
                return _problem(unsure, reply=True)
            if comment is None:
                return _absent(feedback.outbox().get(key), moment, reply=True)
        return outcomes.answer(SENT, replied_at=_finish_reply(report_id, preview_id, comment, moment))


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
