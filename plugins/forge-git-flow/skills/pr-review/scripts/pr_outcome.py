#!/usr/bin/env python3
"""送出東西之後，結果只有三種：送出了、確定沒有送出、不確定。這件事的判斷只寫在這個檔。

需求來源：2026-12-30 使用者要求「同一個判斷不要在程式裡寫好幾份」。在這之前，「對方可能已經做了嗎」連 GitHub 的那一層
寫了一份、連 Gitea 的那一層沒有寫（逾時也說成「沒有送出」，再送一次就變成兩份 review），頁面又在五個地方各自判斷。
公開的回報與送出的 review 都收不回來，所以規則是：**說得出根據才能說「沒有送出」，其他一律是不確定。**

用的地方：``pr_feedback_send``（公開的回報與回覆）、``pr_unconfirmed`` 與 ``pr_server``（Gitea 的 review 與回覆）、
頁面的 ``PageLogic.sendOutcome``（讀回應裡的 ``outcome``；沒有這一欄就是不確定）。
"""
from __future__ import annotations

import urllib.error
from typing import Any, Dict, Optional

SENT = "sent"
NOT_SENT = "not_sent"
UNSURE = "unsure"
OUTCOMES = (SENT, NOT_SENT, UNSURE)

# 送出之後多久還查不到，才能說「沒有送出去」：對方慢的時候，過幾秒才列得出來
SETTLE_SECONDS = 60
# 伺服器自己回的「出錯了」：這個請求它處理完了，不會晚一點才出現。別的 5xx（代理各有自己的代碼，例如 524）不能這樣說
FINISHED_STATUS = (500,)


def after_failure(error: BaseException) -> str:
    """寫入的請求失敗了，對方可能已經做了嗎？``error`` 是 ``urllib`` 丟出來的例外。

    ``urllib`` 只把「連線與送出請求」這一段的錯包成 ``URLError``：請求沒有完整送到，對方不可能做了。
    送到了、但等不到（或看不懂）回應的，對方可能已經做了。"""
    if isinstance(error, urllib.error.HTTPError):  # 也是 URLError 的一種，要先看
        return UNSURE if error.code >= 500 else NOT_SENT
    return NOT_SENT if isinstance(error, urllib.error.URLError) else UNSURE


def still_working(status: Optional[int]) -> bool:
    """對方可能還在做，現在查不到不代表之後也沒有。沒有回應（``None``）、認不得的錯誤都算。"""
    return status not in FINISHED_STATUS


def waited(sent_at: float, now: float) -> bool:
    """送出之後等得夠久了嗎。兩邊的時鐘差太多（算出來是負的）也算，不會一直等。"""
    return abs(now - sent_at) >= SETTLE_SECONDS


def when_absent(sent_at: Optional[float], now: float) -> str:
    """查過了，對方那裡沒有。剛送出不久的還不能說沒有送到，等得夠久（:func:`waited`）才能說沒有送出去。

    ``sent_at`` 是送出的時間，``None`` 代表沒有正在等結果的那一次。"""
    return NOT_SENT if sent_at is None or waited(sent_at, now) else UNSURE


def answer(outcome: str, message: str = "", **more: Any) -> Dict[str, Any]:
    """給頁面的回答。送出東西的路都經這裡，回答才不會漏掉 ``outcome``（漏了頁面就當成不確定）。"""
    if outcome not in OUTCOMES:
        raise ValueError(f"unknown outcome: {outcome!r}")
    result: Dict[str, Any] = {"ok": outcome == SENT, "outcome": outcome, **more}
    if message:
        result["message"] = message
    return result
