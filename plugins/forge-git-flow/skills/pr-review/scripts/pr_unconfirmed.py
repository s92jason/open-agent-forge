#!/usr/bin/env python3
"""送到 Gitea、還沒有結果的那幾筆：怎麼記，怎麼從 Gitea 現在的清單認出來。

需求來源：2026-12-30 的複查。1.12.2 以前，送出 review 時只要沒等到回應就說「沒有送出」並讓使用者再按一次；
Gitea 其實常常已經收下了，再按一次就多一份 review。

這個模組只有判斷，不連網、不寫檔：``pr_server.ReviewService`` 在發請求之前把要送的東西記進 ``review.json`` 的
``unconfirmed``，每次讀 Gitea 之後用 :func:`look` 認。三種結果的規則在 ``pr_outcome``。

Gitea 的 review 沒有地方放我們自己的編號，只能照內容認。所以「內容一樣」只是像，另外要說得出它是這個人在那之後送的，
才算送出了；說不出來就是不確定（兩個方向都不能猜：說成沒有會多送一份，說成有會漏掉一份）。

一筆的樣子（review 與用回覆 API 送的回覆共用）：

- ``attempt``：頁面每按一次「送出」給的編號。頁面斷線之後拿它來問「那一次後來怎麼了」
- ``at``：送出的時間。比它早讀到的清單不能拿來下結論
- ``answered``：對方回過錯誤、不會再做了（例如 500）：重讀一次就有定論，不用等
- ``kind``、``event``、``body``、``comments``、``head``：送出去的內容，用來在清單裡認。回覆另外有 ``path`` 與
  ``reply_to``（回覆的是哪一則）；review 另外有 ``summary``（使用者打的那一段，沒有送到時要放回輸入框）
- ``after``：送之前 Gitea 上最大的編號，比它舊的不可能是這一次送的。那時候沒有整份讀完就是 ``None``（不知道）
- ``drafts``：送了哪幾則草稿、當時的字。之後改過的草稿不能當成已經送出
- ``why``：現在還認不出來的原因（:data:`UNREADABLE`、:data:`LOOKS_LIKE`），空的是還在等
- ``absent``：查過了，沒有送到。紀錄留著：再送之前會再認一次，晚一點才出現的也不會變成兩份
- ``told``：「沒有送到」已經告訴過使用者了
"""
from __future__ import annotations

from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

import pr_outcome as outcomes

REVIEW = "review"
REPLY = "reply"

UNREADABLE = "unreadable"  # 讀不到（或沒有讀完）PR 上的 review 與留言
LOOKS_LIKE = "looks_like"  # 有一份內容一樣的，但說不出是不是這個人在那之後送的


def _text(value: Any) -> str:
    return str(value or "").replace("\r\n", "\n").strip()


def _newest(items: Iterable[Dict[str, Any]]) -> int:
    return max((item["id"] for item in items if isinstance(item.get("id"), int)), default=0)


def record(kind: str, attempt: str, now: float, drafts: List[Dict[str, str]], seen: Dict[str, Any], **sent: Any) -> Dict[str, Any]:
    """發請求之前記下的一筆。``seen`` 是最近一次向 Gitea 讀到的 review 與留言（``reviews``、``comments``、``complete``）。"""
    known = _newest(seen.get("reviews" if kind == REVIEW else "comments") or []) if seen.get("complete") else None
    return {"kind": kind, "attempt": attempt, "at": now, "after": known, "drafts": drafts, **sent}


def waiting(item: Dict[str, Any]) -> bool:
    """還不知道結果。它的草稿不能再送一次。"""
    return not item.get("absent")


def untold(item: Dict[str, Any]) -> bool:
    """結果還沒有告訴使用者：還不知道，或那一份 review 沒有送到而他還沒看到。
    （沒有送到的回覆不用另外說：它就列在待送出裡。）"""
    return waiting(item) or (item["kind"] == REVIEW and not item.get("told"))


def stuck(item: Dict[str, Any], now: float) -> bool:
    """等得夠久了還是認不出來，再等也不會有結果：要請使用者自己到 Gitea 看。"""
    return waiting(item) and bool(item.get("why")) and outcomes.waited(item["at"], now)


def look(item: Dict[str, Any], fetched: Dict[str, Any], submitted: List[Dict[str, Any]], same_thread: Callable[[Any, Any], bool]
         ) -> Tuple[str, Optional[Dict[str, Any]], str]:
    """拿剛讀到的清單認這一筆。回傳（結果、Gitea 上的那一份、還不確定的原因）。

    ``fetched`` 要是「送出之後才開始讀」的。``submitted`` 是已經認過的紀錄，``same_thread`` 說兩則留言是不是同一串。"""
    if not fetched.get("complete"):
        return outcomes.UNSURE, None, UNREADABLE
    user = str(fetched["connection"].get("user") or "").lower()
    found = _find(item, fetched, user, submitted, same_thread)
    if found and user and item.get("after") is not None:
        return outcomes.SENT, found, ""
    if found:
        return outcomes.UNSURE, found, LOOKS_LIKE
    return outcomes.when_absent(None if item.get("answered") else item["at"], fetched["read_at"]), None, ""


def _find(item: Dict[str, Any], fetched: Dict[str, Any], user: str, submitted: List[Dict[str, Any]],
          same_thread: Callable[[Any, Any], bool]) -> Optional[Dict[str, Any]]:
    """清單裡內容一樣的那一份；沒有是 ``None``。

    已經認過的不會認第二次：一次送了兩則「收到」，其中一則沒等到回應時，不能拿另一則當成它。"""
    own_reviews = {entry.get("review_id") for entry in submitted}
    taken = own_reviews if item["kind"] == REVIEW else {number for entry in submitted for number in entry.get("reply_ids") or []}

    def like(entry: Dict[str, Any]) -> bool:
        return (isinstance(entry.get("id"), int) and entry["id"] > int(item.get("after") or 0) and entry["id"] not in taken
                and (not user or str(entry.get("user") or "").lower() == user)
                and _text(entry.get("body")) == _text(item.get("body")))

    comments = fetched.get("comments") or []
    if item["kind"] == REPLY:
        target = next((entry for entry in comments if entry.get("id") == item.get("reply_to")), {})
        # 從這裡送出的另一份 review 裡，可能有同一行、同一句話的行內留言：那不是回覆
        other_reviews = own_reviews - {target.get("review_id")}
        return next((entry for entry in comments if like(entry) and entry.get("review_id") not in other_reviews
                     and same_thread(entry["id"], item.get("reply_to"))), None)
    for entry in fetched.get("reviews") or []:
        if not like(entry) or entry.get("state") != item.get("event"):
            continue
        if entry.get("commit_id") and item.get("head") and entry["commit_id"] != item["head"]:
            continue
        # 整體說明常常是空的，只看它會認到自己在 Gitea 網頁上的另一份：行內留言也要都在裡面
        there = [_text(comment.get("body")) for comment in comments if comment.get("review_id") == entry["id"]]
        if all(_text(comment.get("body")) in there for comment in item.get("comments") or []):
            return entry
    return None


def same_content(item: Dict[str, Any], event: str, body: str, comments: List[Dict[str, Any]]) -> bool:
    """這一次要送的，和還沒確認的那一筆是不是同一份。"""
    def key(entries: Any) -> List[Any]:
        return sorted((str(c.get("path")), str(c.get("side")), int(c.get("line") or 0), _text(c.get("body"))) for c in entries or [])

    return item.get("event") == event and _text(item.get("body")) == _text(body) and key(item.get("comments")) == key(comments)
