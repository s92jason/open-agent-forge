#!/usr/bin/env python3
"""「回報 bug」與「我的回報」：在頁面上寫好、確認過會公開的內容再送出；看每一則的進度。

需求來源：2026-12-17 定案的「回報→自動修」第 3 步；2026-12-21 的頁面改版第一段（規格 §3，與第二次獨立審查後補的 §8）；
2026-12-23 改版成兩欄、可以附檔與截圖（``docs/forge-git-flow/pr-review-feedback-ui-3/handoff.md``）。
設計上的幾條界線：

- **兩種送法**：這個檔管的是到 GitHub 的表單送出（只產生預先填好的網址，不用登入）。登入過 GitHub 的人直接在頁面上
  公開送出與回覆，在 ``pr_feedback_send``；登入與憑證在 ``pr_feedback_login``。兩種送的都是這裡產生的同一份預覽。
- **送出去的一定是預覽過的那一份**（§3.3、§8.1）：會公開的內容由這裡產生、記在草稿裡，編號是那一份全文的 sha256。
  送出、複製、打開表單都只帶編號；編號不等於草稿最新的那一份就不動作。
- **附上的文字檔只留最後幾行**，整份先遮過憑證才截、才寫進草稿。**截圖不會送到這裡**：圖只在頁面的記憶體裡，
  由使用者自己貼到 GitHub；這裡只記還差幾張（貼到一半關掉頁面，才提醒得了）。
- **草稿是所有 PR 共用的一個檔**（``draft.json``）：每個 PR 的服務是不同的行程，讀改寫一律拿檔案鎖（:func:`locked`）。
  草稿帶版本號，頁面存檔時帶上次讀到的版本，對不上就不存、回最新的內容（不合併，畫面上看到的就是檔裡的）。
- **公開前先遮**（:class:`Masker`，§3.5、§8.3）：先解碼到不再變化、再遮憑證、最後換代稱（``主機 A``、``專案 A``…）。
  確定是內部的（主機與網址、``owner/repo``、本機路徑、email、IP）與看起來像的（單一個 owner 或 repo 名、分支、
  PR 標題裡的詞、檔名、人名）預設都換掉；每一個都看得到原本的字、可以改回來再換回去。只有憑證不給原字、也不能改回來。
  範圍是「草稿編輯過的每一個 PR，加上現在這一個」。``@名字`` 與 ``#數字`` 用反引號包起來，GitHub 才不會通知別人或連到別的 issue。
- **錯誤在發生的當下就記下它提到的名稱**（:func:`record_error`）：分支、檔名、人名、專案，和訊息存在同一筆。之後那個 PR 的紀錄清掉了、
  換到別的 PR 的頁面寫回報，照樣換得掉。使用者自己寫的字用的是草稿的範圍，不會因為錯誤來自別的 PR 就多換掉幾個字。
- **按下送出的那一刻**（§8.4）：預覽過的那一份連同編號存進 ``reports.json`` 的那一則，草稿清掉；之後重新打開表單用存下來的那一份。
- **「正在送」的紀錄**（``outbox.json``，:func:`outbox`）放在這一層：送出的流程（``pr_feedback_send``）寫它，草稿的畫面與「我的回報」讀它，
  所以還不確定有沒有送出去的那一則，每一個分頁、每一個 PR 的頁面都看得到。
- **我的回報不另外查事件**（§8.7）：列出所有回報是一個請求，結果快取 :data:`STATUS_TTL_SECONDS` 秒；
  送出與結束的時間來自 issue，中間每一步記這台電腦第一次查到的時間。不登入每個對外 IP 每小時只有 60 次。
- **約定只有一份**：標籤、表單欄位、必填、等級的說明、回報編號的格式都讀 ``references/feedback.json``，不寫死成 pr-review。
- **長期狀態放 XDG data**（回報編號是之後認 issue 的唯一線索），快取（``issues.json``）可以隨時刪。
"""
from __future__ import annotations

import contextlib
import hashlib
import http.client
import json
import math
import os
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
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Set, Tuple

try:  # 檔案鎖：macOS 與 Linux 有；Windows 沒有時只靠同一個行程裡的鎖
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

import pr_config as cfg
import pr_state as rs
from pr_ai_redact import PLACEHOLDER_RE, redact_text
from pr_source import parse_remote_url

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_DIR = SCRIPT_DIR.parent
CONTRACT_PATH = SKILL_DIR / "references" / "feedback.json"
GITHUB_WEB = "https://github.com"
GITHUB_API = "https://api.github.com"
# 我的回報：查過的結果留多久（秒）。不登入每小時只有 60 次，辦公室共用 IP 時要省著用
STATUS_TTL_SECONDS = 300
# 「重新查」「我送出了，查一次」最短間隔：再按寫「剛查過，一分鐘後可以再查。」
MIN_REFRESH_SECONDS = 60
# 開了表單卻沒送出的回報編號留幾天：最後一次查成功的時候已經超過這麼久、而且 GitHub 上沒有，才從清單拿掉
UNSENT_DAYS = 3
# 一直查不成（連不上 GitHub）時最多留幾天，清單才不會一直變長
UNSENT_MAX_DAYS = 30
# 回給頁面的「多久後再查」最長多久（秒）：GitHub 的額度一小時重設一次
MAX_WAIT_SECONDS = 3600
# 命令列：同一個錯誤在這段時間內再產生連結時沿用同一個回報編號，免得出錯幾次就多幾個沒送出的編號
REUSE_SECONDS = 600
# 帶進回報的錯誤要多新
ERROR_FRESH_SECONDS = 7 * 86400
# 一天內的錯誤預設附上（使用者可以拿掉）；更舊的不替他附，但可以自己加
ERROR_ATTACH_SECONDS = 86400
MAX_ERROR_CHARS = 4000
# 留幾筆最近的錯誤（「回報這個錯誤」用編號找回那一筆，§8.9）
RECENT_ERRORS = 5
# GitHub 的網址太長會被拒絕；留一點餘裕。一個中文字在網址裡佔 9 個字元，大約 700 多個中文字就滿（§8.5）
MAX_URL_CHARS = 7000
MAX_TITLE_CHARS = 200
# 內文最多公開幾個字（只剩一欄，舊草稿的三欄各 5,000 字併進來也放得下）。
# 只在產生會公開的那一份時擋（_too_long）；草稿存全文，不然切走再回來時後半段已經不見了
MAX_FIELD_CHARS = 16000
MAX_REPLY_CHARS = 5000
# 附上的文字檔：只公開最後幾行。整則的長度要在 GitHub 的上限（API 的錯誤訊息寫 65536 字）以內
MAX_FILE_LINES = 40
MAX_FILE_CHARS = 20000
MAX_SHOTS = 3
# 草稿記住在哪幾個 PR 編輯過（代稱的範圍，§8.3）
MAX_DRAFT_PRS = 20
REPORTS_FILE = "reports.json"
CACHE_FILE = "issues.json"
ERROR_FILE = "last-error.json"
DRAFT_FILE = "draft.json"
# 送出了、還不知道 GitHub 有沒有收下的：回報用回報編號當鍵，回覆在前面加上 REPLY_KEY
OUTBOX_FILE = "outbox.json"
REPLY_KEY = "reply:"
# 要補充資訊時寫的回覆：和草稿分開存，存回覆不會讓正在寫回報的分頁以為「別的分頁改過」
REPLIES_FILE = "replies.json"
# 命令列與頁面打不開時沒有「現在這個 PR」：看這台電腦上最近 review 過的這麼多個 PR
MAX_KNOWN_STATES = 200
SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
# 使用者自己寫的欄位
USER_FIELDS = ("title", "actual")
# 表單的網址放不下時，先拿掉錯誤訊息；還放不下就拿掉所有自己寫的欄位（§8.5）。回報編號、版本、環境一定留著
LONG_FIELDS = ("actual", "error")
# 1.11.0 以前分三欄寫：舊的草稿併成一欄時，每一段前面寫上原本的欄位名稱
OLD_FIELDS = (("steps", "做了什麼"), ("actual", "實際的結果"), ("expected", "預期的結果"))
# 登入的人查每一步真正的時間：一次最多查幾則（一則一個請求）
MAX_EXACT = 10
# 中間的步驟：記這台電腦第一次查到的時間（§8.7）
MIDDLE_STEPS = ("received", "running", "pr_open", "needs_info", "maintainer")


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


def report_id_in(body: Any, spec: Dict[str, Any]) -> Optional[str]:
    """公開的回報裡寫的回報編號：認最後一個。編號是最後一欄，前面的文字可能提到別則的編號（「和 PRR-… 一樣的問題」）。"""
    found = report_id_re(spec).findall(str(body or ""))
    return found[-1] if found else None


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
    digest = hashlib.sha256()
    for path in sorted(SCRIPT_DIR.glob("*.py")):
        digest.update(path.name.encode("utf-8") + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()[:12]


def iso(moment: float) -> str:
    return datetime.fromtimestamp(moment, timezone.utc).isoformat(timespec="seconds")


def _age_seconds(iso: Any, now: float) -> float:
    try:
        return now - datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return float("inf")


# --------------------------------------------------------------------------- 同一個檔的讀改寫排隊

# 每個 PR 的服務是不同的行程，同一個行程裡又會同時處理好幾個請求：先讀再整份寫回的地方都要排隊，
# 不然後寫的會蓋掉先寫的（兩個分頁同時寫同一個檔）。做法照 pr_schedule.py 的 RunLock（flock：行程怎麼結束系統都會放開鎖），
# 差別是這裡要等（不是拿不到就算了），而且同一個執行緒可以重入。
_THREAD_LOCKS: Dict[str, "threading.RLock"] = {
    "reports": threading.RLock(), "draft": threading.RLock(), "errors": threading.RLock(), "cache": threading.RLock(),
    "replies": threading.RLock(), "login": threading.RLock(), "send": threading.RLock(),
}
_DEPTH = threading.local()


@contextlib.contextmanager
def locked(name: str, wait: bool = True) -> Iterator[bool]:
    """拿到 ``name`` 這個檔的鎖：同一個行程裡的執行緒用 RLock，不同的行程用 ``flock``。

    ``wait=False``：別人正拿著就不等，給 ``False``，由呼叫的人決定這一次不做。"""
    if not _THREAD_LOCKS[name].acquire(blocking=wait):
        yield False
        return
    depth = getattr(_DEPTH, name, 0)
    handle: Any = None
    try:
        if depth == 0 and fcntl is not None:
            folder = feedback_dir()
            folder.mkdir(parents=True, exist_ok=True)
            handle = open(folder / f".{name}.lock", "a+")
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:  # 別的行程正拿著
                yield False
                return
        setattr(_DEPTH, name, depth + 1)
        yield True
    finally:
        setattr(_DEPTH, name, depth)
        if handle is not None:
            handle.close()  # 關掉檔案就放開鎖
        _THREAD_LOCKS[name].release()


# --------------------------------------------------------------------------- 遮蔽


def decode(text: str) -> str:
    """把 URL 編碼解開，解到內容不再變化為止（§8.3）。要在遮憑證之前做：``token%3Dghp_…`` 不解開就認不出來（§3.5）。"""
    for _ in range(20):
        if not re.search(r"%[0-9A-Fa-f]{2}", text):
            break
        decoded = urllib.parse.unquote(text)
        if decoded == text:
            break
        text = decoded
    return text


def _decode_url(url: str) -> str:
    """一條網址解碼。「使用者:密碼@」裡編碼過的 ``/ ? # @`` 解完再編回去：解開的話看起來像路徑，就認不出那是密碼。"""
    found = re.match(r"([A-Za-z][A-Za-z0-9+.\-]*://)([^/\s]*)@", url)
    if not found:
        return decode(url)
    login = re.sub(r"[/?#@]", lambda char: urllib.parse.quote(char.group(0), safe=""), decode(found.group(2)))
    return f"{found.group(1)}{login}@{decode(url[found.end():])}"


def _decode_keep_urls(text: str, redact: bool = False) -> str:
    """解碼（:func:`decode`），但網址不會因為解碼斷開：``Payment%20Design`` 解成空白的話，網址的規則就在空白那裡停下、後半段漏掉。

    先在原文找出整條網址（``://`` 本身也被編碼的也算），網址各自解碼（要遮憑證時也在這裡遮），把會讓網址斷開的字
    （空白、引號、中文的標點）重新編碼，其他的部分照常解碼。寫錯誤紀錄、換代稱、公開前的處理都走這裡，三條路切網址的方式一樣。"""
    text = re.sub(r"%(?:25)+(?=[0-9A-Fa-f]{2})", "%", text)  # 編碼過好幾次的先攤成一次：反正都要解到底
    parts: List[str] = []
    urls: List[str] = []
    position = 0
    for match in _RAW_URL_RE.finditer(text):
        parts.append(_plain(decode(text[position:match.start()])))
        url = _plain(_decode_url(f"{match.group('scheme')}://{match.group('rest')}"))
        url = redact_text(url) if redact else url
        url = re.sub(f"[{_URL_STOP}]", lambda found: urllib.parse.quote(found.group(0)), url)
        if url and url[-1] in ".,;:!?)]}":  # 網址最後的標點不算網址：原本編碼過的要留在網址裡
            url = url[:-1] + urllib.parse.quote(url[-1])
        urls.append(url)
        parts.append(f"https://\ue002{len(urls) - 1}\ue002")
        position = match.end()
    parts.append(_plain(decode(text[position:])))
    # 網址以外的整段一起遮，網址先用記號佔著位置：指令列的密碼常寫在網址後面（curl https://… -u 帳號:密碼），切成幾段看就認不出來
    whole = redact_text("".join(parts)) if redact else "".join(parts)
    return re.sub("(?:https://)?\ue002(\\d+)\ue002", lambda found: urls[int(found.group(1))], whole).replace("\ue002", "")


def _plain(text: str) -> str:
    """換代稱時拿私用區的這三個字當暫時的記號：原文裡同樣的字（編碼過的解開之後也是）先拿掉，免得被當成記號。"""
    return re.sub("[\ue000-\ue002]", "", text)


# 前面只看 ASCII 的英數字：Python 的 \w 含中文字，「請@Composable」「第#123 個」要照樣包起來（中文寫作常不留空白）
_MENTION_RE = re.compile(r"(?<![A-Za-z0-9_.@`])@[A-Za-z0-9][A-Za-z0-9_\-]*")
_ISSUE_REF_RE = re.compile(r"(?<![A-Za-z0-9_&#`])#\d+(?!\d)")
# 已經是程式碼的部分（成對的 ``` 或單行的 `…`）不動；落單的反引號當成一般的字，後面的 @ 照樣包
# 行內的程式碼可以跨行（GitHub 照 CommonMark），空一行才算段落結束：跨行的 `…@名字…` 也不能拆開，拆開反而變成真的提及
# 下一行是空行、或是區塊的開頭（清單項目、標題、引用、圍欄、分隔線）時，段落在那裡結束，行內程式碼不能跨過去
_BLOCK_START = r"[ \t]*(?:\n|$|(?:[-*+]|1[.)])(?:[ \t]|$)|#{1,6}(?:[ \t]|$)|>|```|~~~|(?:[-*_][ \t]*){3,}$)"
_CODE_SPAN = re.compile(r"(```[\s\S]*?```|`(?:[^`\n]|\n(?!" + _BLOCK_START + r"))+`)", re.MULTILINE)


def quote_mentions(text: str) -> str:
    """``@名字`` 與 ``#數字`` 用反引號包起來：不包的話 GitHub 會通知同名的帳號（寫 Android 的人常貼 ``@Composable``），
    或連到別的 issue（§8.3）。已經在程式碼裡的不再包。錯誤訊息那一欄本來就是程式碼區塊，不用處理。"""
    if not text:
        return text
    parts = _CODE_SPAN.split(text)
    for index in range(0, len(parts), 2):  # 偶數的是程式碼以外的部分
        parts[index] = _ISSUE_REF_RE.sub(lambda m: f"`{m.group(0)}`", _MENTION_RE.sub(lambda m: f"`{m.group(0)}`", parts[index]))
    return "".join(parts)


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


# 國家網域底下常見的第二層（com.tw、co.jp、ac.uk…）：這種結尾是公共的後綴，網域要再多取一段
_SECOND_LEVEL = frozenset("com net org gov edu co ac or ne go idv gob mil ltd plc sch nhs".split())


def _site(host: str) -> Optional[str]:
    """主機的網域：``git.corp.example`` → ``corp.example``、``gitea.bank.com.tw`` → ``bank.com.tw``。

    結尾是 ``com.tw``、``co.jp`` 這種公共的後綴時多取一段，不然整個 ``.com.tw`` 底下的主機都會被當成同一家的。
    IP、取不到（主機本身就是網域，已經另外換掉）、或網域是公開的網站時回傳 None。"""
    labels = host.lower().strip(".").split(".")
    if all(label.isdigit() for label in labels):
        return None
    suffix = 2 if len(labels) >= 2 and len(labels[-1]) == 2 and labels[-2] in _SECOND_LEVEL else 1
    if len(labels) < suffix + 2:
        return None
    site = ".".join(labels[-(suffix + 1):])
    return None if _public_host(site) else site


# 代稱的類別（畫面上與公開的內容裡寫的字）
LABELS = {
    "host": "主機", "project": "專案", "owner": "組織", "folder": "專案資料夾", "home": "家目錄", "secret": "憑證",
    "branch": "分支", "file": "檔案", "person": "人名", "name": "名稱", "email": "email", "ip": "IP",
    "url": "網址", "share": "網路資料夾",
}
# 「已經換成代稱」那一列的說明。確定是內部的：只寫類別，不顯示原本的字
CERTAIN_NOTES = {
    "host": "主機或網址", "project": "你的專案名稱", "folder": "這台電腦上的資料夾", "home": "你的家目錄",
    "email": "email 地址", "ip": "IP 位址", "secret": "看起來像密碼或金鑰，已經遮掉",
    "url": "網址，連路徑與參數一起換掉", "share": "網路上的共用資料夾", "other_home": "家目錄，路徑裡有使用者名稱",
}
LOGIN_URL_NOTE = "網址裡有帳號或密碼，整條遮掉"
# 看起來像、但不確定的
UNSURE_NOTES = {
    "owner": "組織名稱", "project": "專案名稱", "branch": "分支名稱", "file": "檔案名稱", "person": "人名或帳號",
    "name": "內部的名稱", "url": "公開網站的網址，路徑裡可能有內部的名稱",
}
# 公開的主機：寫出來也沒關係（不換）
PUBLIC_HOSTS = (
    "github.com", "githubusercontent.com", "github.io", "githubassets.com", "example.com", "example.org", "example.net",
    "gitea.com", "gitea.io", "python.org", "pypi.org", "npmjs.com", "anthropic.com", "claude.ai", "claude.com",
    "openai.com", "google.com", "googleapis.com", "apple.com", "microsoft.com", "azure.com", "stackoverflow.com",
    "mozilla.org", "w3.org", "jetbrains.com", "android.com", "kotlinlang.org", "gradle.org", "nodejs.org",
)
# 認得是主機名的結尾。檔名常見的副檔名（py、md、sh、rs、app、in…）不放：review-page.html 不是主機。
# example 是保留給範例的網域（RFC 2606），測試與文件裡拿它當公司網域的替身
_TLDS = ("com", "net", "org", "io", "dev", "co", "cloud", "ai", "tw", "jp", "cn", "hk", "sg", "kr", "us", "uk", "de",
         "info", "biz", "me", "tech", "site", "online", "xyz", "internal", "local", "lan", "corp", "intra", "intranet",
         "gov", "edu", "example")
_HOST_RE = re.compile(
    r"(?<![A-Za-z0-9_.@\-])(?:[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?\.)+(?:" + "|".join(_TLDS) + r")(?![A-Za-z0-9_\-])"
    r"(?!\.[A-Za-z0-9])", re.IGNORECASE)
_EMAIL_RE = re.compile(r"(?<![A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9\-]{1,63}(?:\.[A-Za-z0-9\-]{1,63})+")
# 有 scheme 的網址整條：主機、port、路徑、參數、「使用者:密碼@」都在裡面（http://intranet/wiki 這種一段的主機也算）。
# 結尾的標點不算網址；中文的標點與空白是網址的結束
_URL_STOP = "\\s<>\"'`，。、；：！？「」『』（）【】〈〉《》"
_URL_RE = re.compile(rf"(?<![A-Za-z0-9+.\-])[A-Za-z][A-Za-z0-9+.\-]{{1,15}}://[^{_URL_STOP}]*[^{_URL_STOP}.,;:!?)\]}}]")
# 還沒解碼的原文裡的網址：``://`` 可能也被編碼了（https%3A%2F%2F…），前面可能緊接著另一個編碼過的字（%22https…）
_RAW_URL_RE = re.compile(
    r"(?:(?<![A-Za-z0-9+.\-])|(?<=%[0-9A-Fa-f]{2}))(?P<scheme>[A-Za-z][A-Za-z0-9+.\-]{1,15})(?::|%3A)(?:/|%2F){2}"
    rf"(?P<rest>[^{_URL_STOP}]*[^{_URL_STOP}.,;:!?)\]}}])", re.IGNORECASE)
# 主機後面接著的 port、路徑與參數（沒寫 scheme 的網址）：路徑也可能是內部的名稱，跟主機一起換成同一個代稱
_HOST_TAIL = rf"(?::\d{{1,5}})?(?:[/?#][^{_URL_STOP}]*[^{_URL_STOP}.,;:!?)\]}}])?"
# 任何人的家目錄（不只這台電腦的）：路徑裡的使用者名稱就是人名
# 名字：一個字，或中間有空白、後面接著路徑分隔的幾個字（C:\Users\Some One\x）
_HOME_NAME = r"(?:[^\\/\s:*?'\"`<>|，。、；（）]+(?: [^\\/\s:*?'\"`<>|，。、；（）]+)+(?=[\\/])|[^\\/\s:*?'\"`<>|，。、；（）]+)"
# 前面還有路徑的也算（/System/Volumes/Data/Users/名字、WSL 的 /mnt/c/Users/名字），連前面那段一起換掉
_UNIX_HOME_RE = re.compile(r"(?<![A-Za-z0-9_.\-~])(?:/[A-Za-z0-9._\-]+)*?/(?:Users|home)/" + _HOME_NAME, re.IGNORECASE)
_WIN_HOME_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:(?:\\{1,2}|/)Users(?:\\{1,2}|/)" + _HOME_NAME, re.IGNORECASE)
# Windows 的網路資料夾 \\主機\分享（JSON 裡的反斜線會變成兩個）
_UNC_RE = re.compile(r"(?<![A-Za-z0-9_:\\/])(?:\\){2,4}[A-Za-z0-9._$\-]+(?:\\){1,2}[A-Za-z0-9._$\-]+")
_IP_RE = re.compile(r"(?<![\d.])(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?![\d.])")
# IPv6：要有「::」或完整的八段才算，12:30:45 這種時間、std::vector、Foo::class 都不會被當成位址
_IP6_RE = re.compile(r"(?<![0-9A-Za-z:.])(?=[0-9A-Fa-f:]*::|(?:[0-9A-Fa-f]{1,4}:){7})(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}"
                     r"(?![0-9A-Za-z:])")
# 不列入「看起來像內部名稱」的常見字（§8.3 的清單，加上 PR 標題與路徑裡常見的英文字：不加的話「update」「button」都會被當成內部名稱）。
# 3 個字以下的也不列入（:data:`MIN_NAME_CHARS`）
COMMON_WORDS = frozenset("""
main master develop src test java kotlin res app android ios api web lib core common utils
about above after again against also always another apps assets async auth await back base before being below between
both branch bug bugs build builds button cache cannot change changes check class clean click client close code color
comment comments config correct could crash create current data date debug default delete display does doing done down
draft drawable each edit empty enable error errors event every false feat feature features file files first fix fixed
fixes flow from function gitea github gradle handle have helper here hotfix html http https icon image impl index info
internal into issue item items javascript json just label last layout libs light line lines list load loading local
login logout make merge message method missing mode model module more must name need network never next null object
only open other page pages parse patch path python query readme refactor release remove rename render request reset
resource resources response result review revert right same screen script scripts send server service setting settings
should show some source spec specs start state status still string style submit support swift tests text than that
their them then there these they this time title tmp token true type types update used user users using util value
values version view views when where which while will with without work would wrong
""".split())
MIN_NAME_CHARS = 4
_DIGITS_ONLY = re.compile(r"^[\d._\-]+$")
_SENTINEL = re.compile("\ue000(k?)(\\d+)\ue001")


def _own_names() -> Set[str]:
    """這個 skill 自己的檔名與名稱：維護者 review 這個 repo 時，錯誤訊息裡的 pr_server.py 不能被當成內部的檔名。

    從資料夾與約定讀，不寫死：skill 的資料夾名、plugin 的名稱、腳本、樣板與約定檔的檔名。"""
    names = {SKILL_DIR.name.lower(), "skill.md", CONTRACT_PATH.name.lower()}
    for path in [*SCRIPT_DIR.glob("*.py"), *(SKILL_DIR / "references" / "templates").glob("*")]:
        names.update({path.name.lower(), path.stem.lower()})
    try:
        names.add(str(contract()["plugin"]["name"]).lower())
    except (OSError, ValueError, KeyError):
        pass
    return names


class _Rule:
    """一條遮蔽規則：``names`` 有值時是一組固定的名稱（小寫 → 代稱的鍵），沒有時用比對到的字當鍵。

    ``kinds`` 有值時，每個名稱各自是哪一類（分支、檔名…）：好幾類的名稱放在同一條規則裡，才能長的先換。"""

    __slots__ = ("pattern", "kind", "label", "certain", "note", "names", "skip", "alias", "kinds")

    def __init__(self, pattern: "re.Pattern[str]", kind: str, certain: bool, note: str, *, label: Optional[str] = None,
                 names: Optional[Dict[str, str]] = None, skip: Optional[Callable[[str], bool]] = None,
                 alias: Optional[str] = None, kinds: Optional[Dict[str, str]] = None) -> None:
        self.pattern, self.kind, self.certain, self.note = pattern, kind, certain, note
        self.label = label or LABELS.get(kind, kind)
        self.names, self.skip, self.alias, self.kinds = names, skip, alias, kinds


def _letter(index: int) -> str:
    return chr(65 + index % 26) + (str(index // 26 + 1) if index >= 26 else "")


def _alternation(names: Iterable[str]) -> str:
    return "|".join(re.escape(name) for name in sorted(set(names), key=len, reverse=True))


def _static_rule(mapping: Dict[str, str], kind: str, certain: bool, note: str, boundary: str, **extra: Any) -> Optional[_Rule]:
    if not mapping:
        return None
    body = "(?:" + _alternation(mapping) + ")"
    if boundary == "host":
        body = rf"(?<![A-Za-z0-9_.\-])(?P<host>{body})(?![A-Za-z0-9_\-]){_HOST_TAIL}"
    elif boundary == "name":
        # 名稱接在 - 或 _ 後面、前面也算（shop-android、my_shop）；只有連在英數字中間的不換
        body = rf"(?<![A-Za-z0-9]){body}(?![A-Za-z0-9])"
    elif boundary == "path":
        body = rf"{body}(?![A-Za-z0-9_\-])"
    return _Rule(re.compile(body, re.IGNORECASE), kind, certain, note, names=mapping, **extra)


def _public_host(host: str) -> bool:
    host = host.lower().rstrip(".")
    return host == "localhost" or any(host == item or host.endswith("." + item) for item in PUBLIC_HOSTS)


def _url_host(url: str) -> Tuple[str, str, str]:
    """網址的主機、netloc 與路徑（小寫的主機）。解析不了時是空的。"""
    try:
        parts = urllib.parse.urlsplit(url)
        return (parts.hostname or "").lower(), parts.netloc, parts.path
    except ValueError:
        return "", "", ""


def _own_repo_url(url: str) -> bool:
    """回報目標自己的 repo 的網址（公開庫的 issue 連結）：寫出來就是要給維護者看的，原樣留著。"""
    host, netloc, path = _url_host(url)
    try:
        repo = str(contract()["repo"]).lower().strip("/")
    except (OSError, ValueError, KeyError):
        return False
    path = path.lower().strip("/")
    return host == "github.com" and "@" not in netloc and (path == repo or path.startswith(repo + "/"))


def _load_states(state_dirs: Iterable[Any]) -> List[Dict[str, Any]]:
    """幾個 PR 的長期狀態（``state.json``）。讀不到的略過。"""
    states, seen = [], set()
    for folder in state_dirs:
        text = str(folder or "")
        if not text or text in seen:
            continue
        seen.add(text)
        raw = rs.read_json(Path(text) / "state.json")
        if isinstance(raw, dict):
            states.append(raw)
    return states


def _certain_sources(repo_paths: Iterable[Any], states: List[Dict[str, Any]]) -> Tuple[List[str], List[Tuple[str, str]], List[str]]:
    """確定是內部的名稱：設定裡的 Gitea（含 SSH 別名）、每個專案 remote 的主機與 owner／repo、專案資料夾。"""
    hosts: List[str] = []
    pairs: List[Tuple[str, str]] = []
    folders: List[str] = []
    for url, entry in (cfg.load_config().get("hosts") or {}).items():
        hosts.append(url)
        for alias in (entry or {}).get("ssh_hosts") or []:
            hosts.append(alias)
    seen = set()
    for path in [*map(Path, repo_paths), *[Path(p["path"]) for p in cfg.load_projects()]]:
        text = str(path)
        if text in seen:
            continue
        seen.add(text)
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
    for state in states:  # 資料夾已經搬走的專案：長期狀態裡還記著 owner／repo
        if isinstance(state.get("owner"), str) and isinstance(state.get("repo"), str) and state["owner"] and state["repo"]:
            pairs.append((state["owner"], state["repo"]))
    return hosts, pairs, folders


def _words(text: str) -> List[str]:
    return re.findall(r"[A-Za-z][A-Za-z0-9_\-]*[A-Za-z0-9]", text or "")


def known_names(extra: Optional[Dict[str, Iterable[str]]] = None,
                states: Iterable[Dict[str, Any]] = ()) -> Dict[str, Set[str]]:
    """出現在使用者寫的字裡就要標出來的名稱（§3.5「請你看一下」的來源；範圍照 §8.3）。

    ``branch``：PR 的分支（完整的與 ``/`` 隔開的每一段）；``file``：PR 改過的檔案（完整路徑、檔名、去掉副檔名的檔名、
    路徑裡的資料夾名）；``person``：PR 的作者與 Gitea 的帳號；``name``：PR 標題裡的英數字詞。
    常見的字（:data:`COMMON_WORDS`）、3 個字以下的、只有數字的、pr-review 自己的檔名不算。
    ``states`` 是範圍內每個 PR 的長期狀態；``extra`` 是頁面另外知道的（同樣的鍵，``title`` 是標題的原文）。
    """
    found: Dict[str, Set[str]] = {"branch": set(), "file": set(), "person": set(), "name": set()}
    own = _own_names()

    def keep(word: str) -> bool:
        lowered = word.lower()
        return (len(word) >= MIN_NAME_CHARS and lowered not in COMMON_WORDS and lowered not in own
                and not _DIGITS_ONLY.match(word))

    def add_branch(name: Any) -> None:
        if not isinstance(name, str) or not name.strip() or name.strip().startswith("refs/"):
            return
        name = name.strip()
        if keep(name):
            found["branch"].add(name)
        for part in name.split("/"):
            if keep(part):
                found["branch"].add(part)

    def add_file(path: Any) -> None:
        if not isinstance(path, str) or not path.strip():
            return
        parts = path.strip().strip("/").split("/")
        if len(parts) > 1:
            found["file"].add("/".join(parts))
        for part in parts:
            stem = part.rsplit(".", 1)[0] if "." in part[1:] else part
            if "." in part[1:] and keep(stem):
                found["file"].add(part)
            if keep(stem):
                found["file"].add(stem)

    def add_person(name: Any) -> None:
        if isinstance(name, str) and keep(name.strip()):
            found["person"].add(name.strip())

    def add_title(title: Any) -> None:
        for word in _words(title if isinstance(title, str) else ""):
            if keep(word):
                found["name"].add(word)

    for state in states:
        add_branch(state.get("head_ref"))
        add_person(state.get("author"))
        add_title(state.get("title"))
        for record in state.get("rounds") or []:
            if not isinstance(record, dict):
                continue
            add_branch(record.get("base_ref"))
            for path in record.get("file_signatures") or {}:
                add_file(path)
    adders = {"branch": add_branch, "file": add_file, "person": add_person, "title": add_title}
    for key, values in (extra or {}).items():
        for value in values or []:
            if key in adders:
                adders[key](value)
    return found


def name_sources(repo_paths: Iterable[Any] = (), names: Optional[Dict[str, Iterable[str]]] = None,
                 state_dirs: Iterable[Any] = ()) -> Dict[str, Any]:
    """這個範圍裡要換成代稱的名稱：確定是內部的（``hosts``、``pairs``、``folders``）與看起來像的（``names``，照類別分）。

    ``repo_paths`` 與設定裡的 Gitea、用過的專案決定「確定是內部的」；``state_dirs``（幾個 PR 的長期狀態）與 ``names``
    決定「看起來像內部名稱」的。全部是一般的字串與清單，可以整份存成 JSON（:func:`record_error`）。"""
    states = _load_states(state_dirs)
    hosts, pairs, folders = _certain_sources(repo_paths, states)
    return {"hosts": hosts, "pairs": [list(pair) for pair in pairs], "folders": folders,
            "names": {kind: sorted(words) for kind, words in known_names(names, states).items()}}


def build_rules(sources: Iterable[Dict[str, Any]], home: Optional[Path] = None) -> List[_Rule]:
    """遮蔽的規則，照套用的順序：長的、確定的先換，不確定的最後。

    ``sources`` 是一個以上的 :func:`name_sources`；同一個字在好幾份裡類別不同時，照最前面的那一份（代稱才會一樣）。"""
    parts = list(sources)
    hosts = [host for part in parts for host in part["hosts"]]
    pairs = [(owner, repo) for part in parts for owner, repo in part["pairs"]]
    folders = [folder for part in parts for folder in part["folders"]]
    rules: List[Optional[_Rule]] = []
    hostnames: Dict[str, str] = {}
    sites: Set[str] = set()
    for item in hosts:
        parsed = urllib.parse.urlsplit(item if "://" in item else f"//{item}")
        name = (parsed.hostname or "").lower()
        # 專案放在 github.com 上時，github.com 不是內部的主機；但只略過和清單完全相同的：
        # 掛在公開網域底下的自己的主機（acme-gitea.japaneast.cloudapp.azure.com）照樣是內部的
        if not name or name in PUBLIC_HOSTS or name == "localhost":
            continue
        hostnames[name] = name
        site = _site(name)
        if site:
            sites.add(site)
    def internal_host(host: str) -> bool:  # 設定的主機、或它的網域底下的主機
        return host in hostnames or any(host == site or host.endswith("." + site) for site in sites)

    def public_url(url: str) -> bool:
        """公開網站的網址：清單上的網域、沒有「使用者@」、不是設定的主機或它的網域底下的。本機的（可能帶著頁面的金鑰）不算。"""
        host, netloc, _ = _url_host(url)
        return bool(host) and "@" not in netloc and _public_host(host) and host != "localhost" and not internal_host(host)

    # 順序要緊：整條網址與 email 先換，主機之後才換。主機先換的話 ann.lee@corp.example 會變成 ann.lee@主機 A，帳號留著。
    # 內部的網址確定要換；公開網站的網址路徑裡也可能有內部的名稱（dev.azure.com/組織/專案），預設也換、可以改回來
    rules.append(_Rule(_URL_RE, "url", True, CERTAIN_NOTES["url"], skip=public_url))
    rules.append(_Rule(_URL_RE, "url", False, UNSURE_NOTES["url"], skip=_own_repo_url))
    # 公開網站的 git@、noreply@ 留著；內部主機的 git@主機 也在這裡換掉（一般主機的規則不換 @ 後面的字）
    rules.append(_Rule(_EMAIL_RE, "email", True, CERTAIN_NOTES["email"],
                       skip=lambda text: _public_host(text.rsplit("@", 1)[-1]) and text.split("@", 1)[0].lower() in ("git", "noreply")))
    pair_names = {f"{owner}/{repo}".lower(): repo.lower() for owner, repo in pairs}
    rules.append(_static_rule(pair_names, "project", True, CERTAIN_NOTES["project"], "name"))
    folder_names = {folder.lower(): folder.lower() for folder in folders if len(folder) > 1}
    rules.append(_static_rule(folder_names, "folder", True, CERTAIN_NOTES["folder"], "path"))
    home_text = str(home or Path.home())
    if len(home_text) > 1:
        rules.append(_static_rule({home_text.lower(): "~"}, "home", True, CERTAIN_NOTES["home"], "path", alias="~"))
    for pattern in (_UNIX_HOME_RE, _WIN_HOME_RE):  # 別人的家目錄（CI 的紀錄、同事貼的錯誤）也換成 ~
        rules.append(_Rule(pattern, "home", True, CERTAIN_NOTES["other_home"], alias="~"))
    rules.append(_Rule(_UNC_RE, "share", True, CERTAIN_NOTES["share"]))
    rules.append(_static_rule(hostnames, "host", True, CERTAIN_NOTES["host"], "host"))
    if sites:  # 同一個網域底下的其他主機（x.git.corp.example、corp.example 本身）
        site_re = rf"(?<![A-Za-z0-9_\-])(?P<host>(?:[A-Za-z0-9\-]+\.)*(?:{_alternation(sites)}))(?![A-Za-z0-9_\-]){_HOST_TAIL}"
        rules.append(_Rule(re.compile(site_re, re.IGNORECASE), "host", True, CERTAIN_NOTES["host"]))
    # 主機名整個換成一個代稱，再換裡面可能出現的名稱（sso.megacorp.com 不會被切成 sso.檔案 A.com）
    rules.append(_Rule(re.compile(rf"(?P<host>{_HOST_RE.pattern}){_HOST_TAIL}", re.IGNORECASE), "host", True, CERTAIN_NOTES["host"],
                       skip=lambda text: _public_host(re.split(r"[:/?#]", text, maxsplit=1)[0])))
    rules.append(_Rule(_IP_RE, "ip", True, CERTAIN_NOTES["ip"],
                       skip=lambda text: text.startswith("127.") or text in ("0.0.0.0", "255.255.255.255")))
    rules.append(_Rule(_IP6_RE, "ip", True, CERTAIN_NOTES["ip"], skip=lambda text: text in ("::", "::1") or text.count(":") < 2))
    # ---- 以下是不確定的：預設也換掉，使用者可以按「不是，改回來」
    own = _own_names()

    def single(name: str) -> bool:
        return len(name) >= MIN_NAME_CHARS and name not in COMMON_WORDS and name not in own

    # 所有「看起來像內部名稱」放進同一條規則、長的先換：分支 feature/greeting-atlas 不會先被檔名 greeting 切開
    kinds: Dict[str, str] = {}
    for part in parts:
        for owner, repo in part["pairs"]:
            if single(repo.lower()):
                kinds.setdefault(repo.lower(), "project")
            if single(owner.lower()):
                kinds.setdefault(owner.lower(), "owner")
        for kind in ("branch", "file", "person", "name"):
            for name in part["names"].get(kind) or []:
                kinds.setdefault(name.lower(), kind)
    if kinds:
        body = rf"(?<![A-Za-z0-9])(?:{_alternation(kinds)})(?![A-Za-z0-9])"
        rules.append(_Rule(re.compile(body, re.IGNORECASE), "name", False, UNSURE_NOTES["name"],
                           names={name: name for name in kinds}, kinds=kinds))
    return [rule for rule in rules if rule is not None]


def _has_login(text: str) -> bool:
    """網址裡帶著「使用者:密碼@」（或只有權杖的「權杖@」）：當成憑證，原本的字不給頁面看，也不能改回來。

    密碼裡直接寫著 ``/`` 的也算（``https://bot:ab/cd@主機``）。``主機:8080/@名字`` 是 port 與路徑，不算。"""
    if "://" not in text:
        return False
    if "@" in text.split("://", 1)[1].split("/", 1)[0]:
        return True
    found = _SLASH_LOGIN_RE.search(text)
    return bool(found) and ("." in found.group("host") or not re.match(r"\d{1,5}/", found.group("password")))


_SLASH_LOGIN_RE = re.compile(r"://[^\s/:@]+:(?P<password>[^\s]+)@(?P<host>[^\s/:@?#]+)")


class Masker:
    """把這台電腦的名稱換成代稱。同一個名稱在同一則回報裡每次都換成同一個代稱（``專案 A``），類別各自從 A 開始編。

    ``restored`` 是使用者按過「用原本的名稱」的字（小寫）：每一種名稱都可以改回來，他看得到原本的字、自己決定。
    只有憑證不行（``locked``）：遮掉的密碼與金鑰、網址裡的「使用者:密碼@」不給原字，也不能改回來。
    改回來的字也記成一列（:meth:`rows` 的 ``restored``），頁面才能放「換成代稱」讓使用者再換回去。
    用法：``masker(text)`` 只換名稱（先解碼）；:meth:`clean` 先解碼、再遮憑證、最後換名稱（公開前一律走這個）。
    ``error_rules``：錯誤訊息那一段（``source`` 是 ``"error"``）用的規則，多了發生錯誤的那個 PR 的名稱；其他段落用 ``rules``。
    代稱表是同一份，兩段裡同一個名稱是同一個代稱。
    遮不到的：駝峰式寫在一起的名稱（``AcmeBilling``）、跟名稱無關的公司內部用語。所以頁面提醒送出前再看一次。
    """

    def __init__(self, rules: List[_Rule], restored: Iterable[str] = (), error_rules: Optional[List[_Rule]] = None) -> None:
        self._rules = rules
        self._error_rules = rules if error_rules is None else error_rules
        self.restored = {str(item).lower() for item in restored}
        self._tokens: List[Dict[str, Any]] = []
        self._index: Dict[Tuple[str, str], int] = {}
        self._letters: Dict[str, int] = {}
        self._hits: Dict[str, Set[int]] = {}
        self._kept: List[str] = []

    def _token(self, label: str, key: str, info: Dict[str, Any]) -> int:
        slot = (label, key)
        if slot not in self._index:
            alias = info.pop("alias", None)
            if not alias and not info.get("restored"):
                number = self._letters.get(label, 0)
                self._letters[label] = number + 1
                alias = f"{label} {_letter(number)}"
            self._tokens.append({"alias": alias or "", "label": label, "key": key, **info})
            self._index[slot] = len(self._tokens) - 1
        return self._index[slot]

    def _replace(self, rule: _Rule, match: "re.Match[str]", source: str) -> str:
        original = match.group(0)
        if rule.skip is not None and rule.skip(original):
            return original
        # 主機後面接著路徑時，整段一起換掉，代稱照主機算（同一台主機的不同路徑是同一個代稱）。owner/repo 也是，照 repo 算。
        # 代稱表那一列只寫 base，改回來時也只放回 base：後面的路徑、前面的組織名稱他沒有看到，不能跟著公開
        base = self._expand(match.group("host") if "host" in match.re.groupindex else original)
        owner = ""
        if rule.kind == "project" and not rule.kinds and "/" in base:
            owner, base = base.split("/", 1)
        key = (rule.names or {}).get(base.lower(), base.lower())
        kind = (rule.kinds or {}).get(key, rule.kind)
        label = LABELS.get(kind, rule.label) if rule.kinds else rule.label
        note = UNSURE_NOTES.get(kind, rule.note) if rule.kinds else rule.note
        locked = _has_login(self._expand(original))
        restored = key in self.restored and not locked
        index = self._token(label, key, {"kind": kind, "certain": rule.certain, "locked": locked,
                                         "note": LOGIN_URL_NOTE if locked else note,
                                         "original": "" if locked else base, "alias": rule.alias,
                                         "restored": restored})
        self._hits.setdefault(source, set()).add(index)
        if not restored:
            return f"\ue000{index}\ue001"
        if owner:
            return f"{self._owner(owner, source)}/{self._keep(base)}"
        rest = original[len(match.group("host")):] if "host" in match.re.groupindex else ""
        return self._keep(base + ("" if not rest else "/…" if re.search(r"[/?#]", rest) else ":…"))

    def _keep(self, text: str) -> str:
        """改回來的字用記號保護起來：後面的規則不會把裡面的一段又換掉（改回來的網址裡有主機名）。"""
        self._kept.append(text)
        return f"\ue000k{len(self._kept) - 1}\ue001"

    def _owner(self, owner: str, source: str) -> str:
        """``owner/repo`` 只把 repo 改回來時，前面的 owner 照樣換成代稱；它自己是一列，要另外決定。"""
        key = owner.lower()
        restored = key in self.restored
        index = self._token(LABELS["owner"], key, {"kind": "owner", "certain": True, "locked": False, "note": UNSURE_NOTES["owner"],
                                                   "original": owner, "alias": None, "restored": restored})
        self._hits.setdefault(source, set()).add(index)
        return self._keep(owner) if restored else f"\ue000{index}\ue001"

    def _expand(self, text: str) -> str:
        """把前面的規則放的記號換回原本的字：代稱表上寫的、用來認是不是同一個名稱的，都要是使用者看得懂的字。"""
        return _SENTINEL.sub(lambda m: self._kept[int(m.group(2))] if m.group(1) else
                             self._tokens[int(m.group(2))].get("original") or self._tokens[int(m.group(2))]["alias"], text)

    def _apply(self, text: str, source: str) -> str:
        for rule in self._error_rules if source == "error" else self._rules:
            text = rule.pattern.sub(lambda m, r=rule: self._replace(r, m, source), text)
        return _SENTINEL.sub(lambda m: self._kept[int(m.group(2))] if m.group(1) else self._tokens[int(m.group(2))]["alias"], text)

    def mask(self, text: str, source: str = "text") -> str:
        """先解碼（網址不斷開），再把名稱換成代稱（不遮憑證；公開前用 :meth:`clean`）。"""
        return self._apply(_decode_keep_urls(text or ""), source)

    __call__ = mask

    def clean(self, text: str, source: str = "user") -> str:
        """公開前的處理：先解碼、再遮憑證、最後換掉名稱（§3.5：編碼過的憑證不能漏掉）。網址在解碼時不會斷開。"""
        redacted = _decode_keep_urls(text or "", redact=True)
        for kind in PLACEHOLDER_RE.findall(redacted):
            index = self._token("secret", kind, {"kind": "secret", "certain": True, "note": CERTAIN_NOTES["secret"],
                                                 "original": "", "alias": f"［已遮蔽：疑似{kind}］",
                                                 "restored": False, "locked": True})
            self._hits.setdefault(source, set()).add(index)
        return self._apply(redacted, source)

    def rows(self) -> List[Dict[str, Any]]:
        """「換成代稱的名稱」的每一列（照第一次出現的順序）：代稱、原本的字（只給使用者自己看）、改回來用的鍵；改回來的標
        ``restored``。``locked`` 的（憑證）沒有原本的字，也沒有鍵。"""
        used: Set[int] = set()
        for hits in self._hits.values():
            used |= hits
        rows = []
        for index in sorted(used):
            token = self._tokens[index]
            row: Dict[str, Any] = {"alias": token["alias"], "kind": token["kind"], "certain": bool(token["certain"]),
                                   "locked": bool(token["locked"]), "note": token["note"]}
            if not token["locked"]:
                row.update(key=token["key"], original=token["original"], restored=bool(token["restored"]))
            rows.append(row)
        return rows


def masker(repo_paths: Iterable[Any] = (), home: Optional[Path] = None, names: Optional[Dict[str, Iterable[str]]] = None,
           restored: Iterable[str] = (), state_dirs: Iterable[Any] = (), error: Optional[Dict[str, Any]] = None) -> Masker:
    """這台電腦的遮蔽規則組成的 :class:`Masker`（可以直接當函式呼叫：只換名稱）。

    ``error``：要一起公開的那一筆錯誤。它自己記著發生時提到的名稱，只用在錯誤訊息那一段。"""
    own = name_sources(repo_paths, names, state_dirs)
    error_rules = build_rules([own, error["scope"]], home) if error and error.get("scope") else None
    return Masker(build_rules([own], home), restored, error_rules)


def clean(text: str, mask: Callable[[str], str]) -> str:
    """公開前的處理：先解碼、再遮憑證，最後換掉名稱。"""
    if isinstance(mask, Masker):
        return mask.clean(text)
    return mask(_decode_keep_urls(text or "", redact=True))


# --------------------------------------------------------------------------- 最近的錯誤


def redact_then_cut(text: str, limit: int) -> str:
    """留開頭 ``limit`` 個字，先遮憑證再截：先截的話，剛好被切成兩半的憑證太短、遮蔽的規則認不出來。

    太長的先砍到 10 倍的長度（遮蔽不用掃整份），砍的地方那個被切斷的字整個丟掉。"""
    if len(text) > limit * 10:
        text = re.sub(r"\S+\Z", "", text[:limit * 10])
    text = _decode_keep_urls(text, redact=True)
    if len(text) <= limit:
        return text
    # 切在一個字中間時，最後那一段也丟掉：半個主機名、半個專案名稱認不出來，換不了代稱
    return re.sub(rf"(?<=[{_URL_STOP}])[^{_URL_STOP}]+\Z", "", text[:limit])


def keep_tail(text: str, limit: int) -> str:
    """留最後 ``limit`` 個字（紀錄最有用的在後面）。開頭切到一半的那一行、那一個字整個丟掉：

    只剩後半段的網址、主機、路徑認不出來，換不了代稱，會原樣公開。所有「太長、只留後面」的地方都用這一個。"""
    if len(text) <= limit:
        return text
    tail = text[-limit:]
    line = tail.find("\n")
    if 0 <= line < limit // 2:
        return tail[line + 1:]
    return re.sub(rf"\A[^{_URL_STOP}]+", "", tail).lstrip() or "（太長，中間沒有可以斷開的地方，沒有留下內容）"


def _names_in(text: str, context: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """一段錯誤提到的內部名稱（:func:`name_sources` 的樣子，看起來像名稱的只留訊息裡真的有的），發生的當下就找出來、跟它存在一起。

    ``context`` 是發生時的那個 PR（和 :func:`preview` 的一樣）。不知道是哪一個 PR 時（``known`` 是 False），
    用這台電腦上 review 過的每一個 PR 來找，而且之後不自動附上：沒辦法確定名稱都找到了。"""
    known = bool((context or {}).get("state_dir"))
    found = name_sources(**_scope({}, context or {}, None if known else all_state_dirs()))
    lowered = text.lower()
    names = {kind: [word for word in words if word.lower() in lowered] for kind, words in found["names"].items()}
    return {**found, "names": names, "known": known}


def record_error(message: str, where: str, context: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """記下一個錯誤，回傳它的編號（頁面的「回報這個錯誤」帶著編號，按下去帶的才是那一次的，§8.9）。

    寫之前先解碼、遮憑證，並記下它提到的名稱（:func:`_names_in`；``context`` 是發生時的那個 PR）；留最近
    :data:`RECENT_ERRORS` 筆。失敗也不影響原本的流程（回傳 None）。"""
    try:
        text = keep_tail(_decode_keep_urls(str(message or "").strip(), redact=True), MAX_ERROR_CHARS)
        if not text:
            return None
        ref = secrets.token_hex(6)
        entry = {"ref": ref, "at": rs.now_iso(), "where": where[:40], "message": text, "scope": _names_in(text, context)}
        with locked("errors"):
            recent = [item for item in _recent_errors() if item["ref"]]
            rs.write_json_atomic(feedback_dir() / ERROR_FILE, {**entry, "recent": [entry, *recent][:RECENT_ERRORS]})
        return ref
    except Exception:  # noqa: BLE001 - 記不下來只是回報少帶一段
        return None


def _error_item(raw: Any) -> Optional[Dict[str, Any]]:
    """一筆錯誤的紀錄（:data:`ERROR_FILE` 或草稿裡存的那一份）。1.12.2 以前記的沒有 ``scope``：當成不知道是哪個 PR 的，現在才找名稱。"""
    if not isinstance(raw, dict) or not isinstance(raw.get("message"), str):
        return None
    scope = raw.get("scope")
    if not isinstance(scope, dict) or not all(key in scope for key in ("hosts", "pairs", "folders", "names")):
        scope = _names_in(raw["message"], None)
    return {"ref": str(raw.get("ref") or ""), "at": str(raw.get("at")), "where": str(raw.get("where") or ""),
            "message": raw["message"], "scope": scope}


def _recent_errors() -> List[Dict[str, Any]]:
    """最近的幾筆錯誤，新的在前。"""
    raw = rs.read_json(feedback_dir() / ERROR_FILE)
    if not isinstance(raw, dict):
        return []
    items = raw["recent"] if isinstance(raw.get("recent"), list) and raw["recent"] else [raw]
    return [item for item in map(_error_item, items) if item]


def last_error(now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """最近一次的錯誤；超過 :data:`ERROR_FRESH_SECONDS` 的不帶。"""
    latest = next(iter(_recent_errors()), None)
    if latest is None or _age_seconds(latest["at"], time.time() if now is None else now) > ERROR_FRESH_SECONDS:
        return None
    return latest


def error_by_ref(ref: str) -> Optional[Dict[str, Any]]:
    """用編號找回最近的某一個錯誤（「回報這個錯誤」）；找不到時是 None。"""
    return next((item for item in _recent_errors() if ref and item["ref"] == ref), None)


def _error_text(error: Dict[str, Any], mask: Masker) -> str:
    """錯誤訊息那一欄：發生的時間（這台電腦的時區，和頁面上「今天 15:58 的錯誤」一致）、在哪裡、遮過的訊息。"""
    try:
        stamp = datetime.fromisoformat(str(error.get("at")).replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        stamp = str(error.get("at") or "").replace("T", " ")[:16]
    return f"（{stamp}，{error.get('where') or '不明'}）\n{_no_fences(mask.clean(error['message'], 'error'))}"


def _no_fences(text: str) -> str:
    """行首的 ``` 換成一般的引號。這一欄是程式碼區塊，GitHub 的表單固定用三個反引號包：裡面有一樣的一行，區塊就提早結束，
    後面的 ``@名字``、``#數字`` 會變成真的提及與連結。"""
    return re.sub(r"^([ \t]*)(`{3,})", lambda found: found.group(1) + "'" * len(found.group(2)), text, flags=re.MULTILINE)


# --------------------------------------------------------------------------- 附上的文字檔與截圖

_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
# 控制字元，加上會改變顯示方向的字（公開的內容和看到的要一樣）
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
# 下面兩條會拿來看公開庫的 issue，內文是任何人都能寫的（最多 65,536 字）。比對的時候 Python 不讓別的執行緒動，
# 所以每一條都不能有「比對失敗就從下一個字再試一次、每次又掃到底」的寫法，不然一則塞滿反引號的 issue 就讓整個服務停十幾秒。
# 一串反引號（或 ~）只從開頭、整串一起算（前後的 (?<!`)、(?!`)）：GitHub 也是這樣認的
_CODE_RE = re.compile(r"^(`{3,}(?!`)|~{3,}(?!~))[^\n]*\n.*?(?:^\1[`~]*[ \t]*$|\Z)|(?<!`)(`+)(?!`)[^\n]+?(?<!`)\2(?!`)",
                      re.DOTALL | re.MULTILINE)
# 圖的說明最多看 500 字；<img 的屬性看到下一個 < 為止
_IMAGE_RE = re.compile(r"!\[[^\]\n]{0,500}\]\(\s*<?https?://|<img\b[^<>]*\bsrc\s*=", re.IGNORECASE)


def attached_file(raw: Any) -> Optional[Dict[str, Any]]:
    """頁面送來的文字檔，換成存進草稿的樣子：檔名、大小、最後 :data:`MAX_FILE_LINES` 行。不能附的回傳 None。

    整份先遮憑證再截：只看最後幾行的話，開頭被切掉的多行金鑰認不出來。沒遮過的字不寫進硬碟。"""
    if not isinstance(raw, dict) or not isinstance(raw.get("text"), str) or not isinstance(raw.get("name"), str):
        return None
    name = " ".join(_CONTROL_RE.sub("", re.split(r"[/\\]", raw["name"])[-1]).split())
    if not name.lower().endswith((".log", ".txt")):
        return None
    text = _CONTROL_RE.sub("", _ANSI_RE.sub("", re.sub("\r\n|[\r\u2028\u2029]", "\n", raw["text"])))
    lines = _decode_keep_urls(text.rstrip().lstrip("\n"), redact=True).split("\n")
    kept = "\n".join(lines[-MAX_FILE_LINES:])
    if not kept.strip():
        return None
    size = raw.get("size")
    return {"name": name[-80:], "size": size if isinstance(size, int) and size >= 0 else len(raw["text"].encode("utf-8")),
            "text": keep_tail(kept, MAX_FILE_CHARS), "cut": len(lines) > MAX_FILE_LINES or len(kept) > MAX_FILE_CHARS}


def _file_block(file: Dict[str, Any], mask: Masker) -> Dict[str, str]:
    """附上的文字檔公開的樣子：檔名與內容都換過代稱。"""
    name, text = mask.clean(str(file["name"]), "file"), _no_fences(mask.clean(str(file["text"]), "file"))
    count = len(text.split("\n"))
    return {"name": f"{name} 的最後 {count} 行" if file.get("cut") else name, "text": text}


def count_images(body: Any) -> int:
    """GitHub 上的一段內文放了幾張圖（貼進去的圖會變成 ``![…](…)`` 或 ``<img …>``）。程式碼區塊裡的不算。"""
    return len(_IMAGE_RE.findall(_CODE_RE.sub("", str(body or ""))))


# --------------------------------------------------------------------------- 本機記下的回報


def outbox() -> Dict[str, Dict[str, Any]]:
    """送出了、還沒等到結果的（:data:`OUTBOX_FILE`）：``{回報編號或 REPLY_KEY 加編號: {preview, at, by, …}}``。

    回報的那一筆另外有 ``entry``（:func:`report_entry` 的整份，寫的內容不會不見）；``absent`` 是查過了、確定沒有送到，
    留著只為了下一次送之前再查一次。"""
    raw = rs.read_json(feedback_dir() / OUTBOX_FILE)
    items = raw.get("items") if isinstance(raw, dict) else None
    return {str(key): value for key, value in (items or {}).items() if isinstance(value, dict)}


def set_outbox(key: str, item: Optional[Dict[str, Any]]) -> None:
    """記下或拿掉（``None``）一筆。呼叫的人要拿著 ``send`` 的鎖。"""
    items = outbox()
    if item is None:
        items.pop(key, None)
    else:
        items[key] = item
    rs.write_json_atomic(feedback_dir() / OUTBOX_FILE, {"schema_version": 1, "items": items})


def outbox_entry(report_id: str, item: Dict[str, Any], fallback: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """「正在送」的那一筆記著的回報（:func:`report_entry` 的樣子）。1.12.2 以前的紀錄只有公開的內容與標題，用它們與 ``fallback`` 補。"""
    if isinstance(item.get("entry"), dict):
        return item["entry"]
    old = {key: value for key, value in (fallback or {}).items() if key != "draft"}
    old.update(id=report_id)
    old.setdefault("created_at", iso(float(item.get("at") or 0)))
    if isinstance(item.get("made"), dict):
        old.update(preview=item["made"], title=item.get("title") or old.get("title") or "")
    return old


def pending_reports() -> List[Dict[str, Any]]:
    """還不確定有沒有送出去的那幾則回報，標上 ``pending``。它們還不在 ``reports.json``，「我的回報」要列在最前面。"""
    known = {report["id"] for report in load_reports()}
    return [{**outbox_entry(key, item), "pending": True} for key, item in outbox().items()
            if not key.startswith(REPLY_KEY) and not item.get("absent") and key not in known]


def load_reports() -> List[Dict[str, Any]]:
    """記下的回報（新的在前）。"""
    raw = rs.read_json(feedback_dir() / REPORTS_FILE)
    items = raw.get("reports") if isinstance(raw, dict) else None
    return [item for item in items or [] if isinstance(item, dict) and isinstance(item.get("id"), str)]


def save_reports(reports: List[Dict[str, Any]]) -> None:
    rs.write_json_atomic(feedback_dir() / REPORTS_FILE, {"schema_version": 1, "reports": reports})


def add_report(entry: Dict[str, Any]) -> None:
    """加一則（同一個編號已經有了就換掉）。拿到鎖之後重讀再寫，兩個行程同時加不會少一則。"""
    with locked("reports"):
        reports = [r for r in load_reports() if r.get("id") != entry["id"]]
        save_reports([entry, *reports])


def change_report(report_id: str, **change: Any) -> bool:
    """改一則的紀錄（拿到鎖之後重讀再寫）。沒有這一則時是 False。"""
    with locked("reports"):
        reports = load_reports()
        found = next((r for r in reports if r.get("id") == report_id), None)
        if found is None:
            return False
        found.update(change)
        save_reports(reports)
        return True


def _prune(reports: List[Dict[str, Any]], cache: Optional[Dict[str, Any]], now: float) -> List[Dict[str, Any]]:
    """拿掉開了表單卻沒有送出的：最後一次查成功（``cache`` 的 ``fetched_at``）時已經開了 :data:`UNSENT_DAYS` 天、GitHub 上也沒有。

    看的是查成功的時間，不是現在：送出之後放幾天假才再打開頁面的，要先查過才知道他送出了沒。"""
    looked, seen = float((cache or {}).get("fetched_at") or 0), (cache or {}).get("items") or {}

    def keep(report: Dict[str, Any]) -> bool:
        if report.get("issue") or report.get("pending") or report["id"] in seen:
            return True
        made = report.get("created_at")
        return _age_seconds(made, looked) < UNSENT_DAYS * 86400 and _age_seconds(made, now) < UNSENT_MAX_DAYS * 86400

    return [report for report in reports if keep(report)]


def remove_report(report_id: str) -> bool:
    """從「我的回報」拿掉一則（只刪本機的紀錄，GitHub 上的 issue 不動）。"""
    with locked("reports"):
        reports = load_reports()
        kept = [r for r in reports if r.get("id") != report_id]
        if len(kept) == len(reports):
            return False
        save_reports(kept)
        return True


# --------------------------------------------------------------------------- 表單的網址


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
    """公開的內容寫的版本：同事認得的是 skill 的名稱（``pr-review 1.12.0``），不是 plugin 的。"""
    version = plugin_version()
    name = SKILL_DIR.name
    return f"{name} {version}" if version else f"{name}（讀不到版本，程式指紋 {code_fingerprint()}）"


def _query_url(spec: Dict[str, Any], values: Dict[str, str], title: str) -> str:
    query = {"template": spec["template"], "title": title}
    query.update({key: value for key, value in values.items() if value})
    return f"{GITHUB_WEB}/{spec['repo']}/issues/new?" + urllib.parse.urlencode(query, quote_via=urllib.parse.quote)


def issue_url(spec: Dict[str, Any], fields: Dict[str, str], title: str) -> Tuple[str, bool]:
    """命令列與頁面打不開時的連結：太長時從錯誤訊息的開頭砍（留最後面，通常是最有用的），回傳（網址, 有沒有砍）。"""
    url = _query_url(spec, fields, title)
    if len(url) <= MAX_URL_CHARS:
        return url, False
    values = dict(fields)
    for key in ("error", "actual"):
        text = values.get(key, "")
        while text and len(_query_url(spec, values, title)) > MAX_URL_CHARS:
            text = keep_tail(text, len(text) * 3 // 4 - 1) if len(text) > 100 else ""
            values[key] = ("（太長，只留最後的部分）\n" + text) if text else ""
        if len(_query_url(spec, values, title)) <= MAX_URL_CHARS:
            break
    return _query_url(spec, values, title), True


def form_url(spec: Dict[str, Any], fields: Dict[str, str], title: str) -> Tuple[str, List[str]]:
    """頁面送出用的表單網址與「沒放進網址、要使用者複製貼上」的欄位（§8.5）。不截一半：

    放得下就全放；放不下先拿掉錯誤訊息；還放不下就拿掉所有自己寫的欄位。回報編號、版本、環境、標題一定留著。"""
    values = {key: value for key, value in fields.items() if value}
    url = _query_url(spec, values, title)
    if len(url) <= MAX_URL_CHARS:
        return url, []
    if values.get("error"):
        trimmed = {key: value for key, value in values.items() if key != "error"}
        url = _query_url(spec, trimmed, title)
        if len(url) <= MAX_URL_CHARS:
            return url, ["error"]
    # 照公開表單上欄位的順序（約定的 fields），逐欄複製的按鈕才跟表單一樣由上而下
    omitted = [key for key in spec["fields"] if key in LONG_FIELDS and values.get(key)]
    return _query_url(spec, {key: value for key, value in values.items() if key not in omitted}, title), omitted


def all_state_dirs() -> List[str]:
    """這台電腦上 review 過的 PR 的長期狀態資料夾（新的先，最多 :data:`MAX_KNOWN_STATES` 個）。"""
    found = []
    for path in rs.data_root().glob("*/pr-*/state.json"):
        try:
            found.append((path.stat().st_mtime, str(path.parent)))
        except OSError:  # 剛好被清掉的那一個略過，不能讓其他的也跟著找不到
            continue
    return [folder for _, folder in sorted(found, reverse=True)[:MAX_KNOWN_STATES]]


def build_report(*, context: Optional[Dict[str, Any]] = None, where: str = "", now: Optional[float] = None,
                 error_ref: Optional[str] = None) -> Dict[str, Any]:
    """命令列的 ``report`` 與頁面整個打不開時的連結（§8.11）：回報編號、預先填好的表單網址（帶錯誤訊息）。

    ``error_ref`` 是剛才發生的那一次（:func:`record_error` 給的編號），一定附那一筆：重讀「最近一次」的話，可能已經是別的 PR 的了。
    沒有指定時，要不要附最近一次的，和頁面用同一條規則（:func:`_attach_by_default`）。
    這兩條路沒有預覽可以改回來，所以「看起來像內部名稱」的也直接換掉。頁面不走這裡（:func:`preview`、:func:`send`）。"""
    spec = contract()
    moment = time.time() if now is None else now
    error = error_by_ref(error_ref) if error_ref else last_error(moment)
    if error and not error_ref and not _attach_by_default(error, moment):
        error = None
    place = context or {}
    mask = masker(**_scope({}, place), error=error)
    fields = {
        "version": version_text(),
        "environment": environment_text(place.get("gitea_version")),
        "error": _error_text(error, mask) if error else "",
    }
    with locked("reports"):
        reports = _prune(load_reports(), _read_cache(str(spec["repo"])), moment)
        reuse = next((r for r in reports if not r.get("issue") and _age_seconds(r.get("created_at"), moment) < REUSE_SECONDS
                      and r.get("error_at") == (error or {}).get("at") and not r.get("preview")), None)
        report_id = str(reuse["id"]) if reuse else new_report_id(spec)
        if reuse is None:
            reports.insert(0, {"id": report_id, "created_at": iso(moment), "where": where[:40],
                               "error_at": (error or {}).get("at"), "issue": None, "url": None, "seen": None,
                               # 之後在別的 PR 的頁面回覆這一則時，這個 PR 的名稱照樣要換
                               "prs": [str(place["state_dir"])] if place.get("state_dir") else [], "names": place.get("names") or {}})
        save_reports(reports)
    fields["report_id"] = report_id
    title = str(spec["title_prefix"])
    url, cut = issue_url(spec, fields, title)
    return {"ok": True, "report_id": report_id, "url": url, "truncated": cut, "fields": fields, "repo": spec["repo"],
            "note": FORM_TYPING_NOTE}


# 直接給表單網址的地方（命令列、頁面打不開時、送出之後）都附這一句（§8.4、§8.11）
FORM_TYPING_NOTE = "表單上自己打的字是公開的，不會換成代稱。"


def report_url_or_none(**kwargs: Any) -> Optional[str]:
    """出錯時給的回報連結；連產生連結都失敗就不給（不能讓回報本身擋住原本的錯誤訊息）。"""
    try:
        return str(build_report(**kwargs)["url"])
    except Exception:  # noqa: BLE001
        return None


# --------------------------------------------------------------------------- 寫回報：草稿、預覽、送出

CONFLICT_MESSAGE = "這份內容在別的分頁改過，已經換成最新的。"
STALE_MESSAGE = "內容在別的分頁改過了，請再確認一次。"


def empty_draft(version: int = 0) -> Dict[str, Any]:
    # since：這一則是從哪個版本號開始寫的。頁面靠它認出「換成下一則了」，記憶體裡的圖才不會跟到別則
    return {"schema_version": 3, "version": version, "since": version, "updated_at": None,
            "fields": {key: "" for key in USER_FIELDS}, "attach_error": None, "error_ref": None, "file": None, "shots": 0,
            "restored": [], "step": "write", "preview": None, "report_id": None, "prs": [], "names": {}, "sent": None,
            # error：從「回報這個錯誤」選的那一筆的整份（只記編號的話，之後又出了幾個錯就找不回來）
            # form：開過 GitHub 的表單又「回去修改」的那一份。使用者可能已經在 GitHub 上按過送出，直接送出之前要先查
            "error": None, "form": None}


def _own_fields(raw: Any) -> Dict[str, str]:
    """草稿裡自己寫的字。舊版分成三欄（做了什麼、實際的結果、預期的結果）的，併成現在的一欄，一個字都不丟。"""
    fields = raw if isinstance(raw, dict) else {}
    text = {key: value for key, value in fields.items() if isinstance(value, str)}
    actual = text.get("actual", "")
    if (text.get("steps") or "").strip() or (text.get("expected") or "").strip():
        actual = "\n\n".join(f"{label}：\n{text[key].strip()}" for key, label in OLD_FIELDS if (text.get(key) or "").strip())
    return {"title": text.get("title", ""), "actual": actual}


def _own_file(raw: Any) -> Optional[Dict[str, Any]]:
    good = isinstance(raw, dict) and all(isinstance(raw.get(key), str) for key in ("name", "text"))
    return {"name": raw["name"], "size": raw.get("size") or 0, "text": raw["text"], "cut": bool(raw.get("cut"))} if good else None


def _own_names_by_kind(raw: Any) -> Dict[str, List[str]]:
    """存下來的名稱（``{類別: [字]}``，:func:`known_names` 的 ``extra``）。"""
    items = raw.items() if isinstance(raw, dict) else ()
    return {str(kind): [str(word) for word in words if isinstance(word, str)] for kind, words in items if isinstance(words, list)}


def _own_shots(raw: Any) -> int:
    return min(raw, MAX_SHOTS) if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0 else 0


def load_draft() -> Dict[str, Any]:
    """寫到一半的回報（所有 PR 的頁面共用同一份）。檔案不在或壞掉時是空的。"""
    raw = rs.read_json(feedback_dir() / DRAFT_FILE)
    draft = empty_draft()
    if not isinstance(raw, dict):
        return draft
    if isinstance(raw.get("version"), int):
        draft["version"] = raw["version"]
    draft["since"] = raw["since"] if isinstance(raw.get("since"), int) else 0
    draft["fields"] = _own_fields(raw.get("fields"))
    draft["file"], draft["shots"] = _own_file(raw.get("file")), _own_shots(raw.get("shots"))
    if raw.get("attach_error") in (True, False):
        draft["attach_error"] = raw["attach_error"]
    for key in ("error_ref", "updated_at", "sent", "report_id"):
        if isinstance(raw.get(key), str):
            draft[key] = raw[key]
    draft["restored"] = [str(item) for item in raw.get("restored") or [] if isinstance(item, str)]
    draft["prs"] = [str(item) for item in raw.get("prs") or [] if isinstance(item, str)][:MAX_DRAFT_PRS]
    draft["names"], draft["error"] = _own_names_by_kind(raw.get("names")), _error_item(raw.get("error"))
    if isinstance(raw.get("form"), dict) and isinstance(raw["form"].get("entry"), dict):
        draft["form"] = raw["form"]
    if raw.get("step") in ("write", "confirm", "sent"):
        draft["step"] = raw["step"]
    if isinstance(raw.get("preview"), dict) and isinstance(raw["preview"].get("blocks"), list):
        draft["preview"] = raw["preview"]  # 舊版產生的預覽（欄位不同、沒有 blocks）不能照著送，回到寫內容的那一步
    if draft["step"] == "confirm" and not draft["preview"]:
        draft["step"] = "write"
    if draft["step"] == "sent" and not draft["sent"]:
        draft["step"] = "write"
    return draft


def save_draft(draft: Dict[str, Any]) -> Dict[str, Any]:
    """存草稿，版本號加一。呼叫的人要拿著 ``draft`` 的鎖。"""
    draft["version"] = int(draft.get("version") or 0) + 1
    draft["updated_at"] = rs.now_iso()
    rs.write_json_atomic(feedback_dir() / DRAFT_FILE, draft)
    return draft


def _note_pr(draft: Dict[str, Any], context: Dict[str, Any]) -> None:
    """記下在哪個 PR 編輯過（代稱的範圍：草稿編輯過的每一個 PR，加上現在這一個）。

    那個 PR 的頁面才知道的名稱（在上面留過言的人，只在那個服務的記憶體裡）也一起記：換到別的 PR 的頁面預覽時就問不到了。"""
    state_dir = context.get("state_dir")
    if state_dir and state_dir not in draft["prs"]:
        draft["prs"] = [state_dir, *draft["prs"]][:MAX_DRAFT_PRS]
    draft["names"] = _merge_names(draft.get("names"), context.get("names"))


def _merge_names(*parts: Optional[Dict[str, Iterable[str]]]) -> Dict[str, List[str]]:
    """幾份 ``{類別: 名稱}`` 合在一起。"""
    merged: Dict[str, Set[str]] = {}
    for part in parts:
        for kind, words in (part or {}).items():
            merged.setdefault(kind, set()).update(words)
    return {kind: sorted(words) for kind, words in merged.items()}


def _draft_error(draft: Dict[str, Any], now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """這一則要附上的錯誤：從「回報這個錯誤」進來的那一筆，沒有的話是最近一次的錯誤。"""
    if draft.get("error_ref"):
        # 選的那一筆整份存在草稿裡；舊的草稿只有編號，已經被擠出最近 5 筆的話就不附，不要換成別的一筆
        return draft.get("error") or error_by_ref(str(draft["error_ref"]))
    return last_error(now)


def _attach(draft: Dict[str, Any], error: Optional[Dict[str, Any]], now: Optional[float] = None) -> bool:
    """要不要附上錯誤訊息：使用者選過的照他的，從「回報這個錯誤」進來的一律附上，其他的看 :func:`_attach_by_default`。
    他在「會一起附上」看得到、可以改。"""
    if not error:
        return False
    if isinstance(draft.get("attach_error"), bool):
        return bool(draft["attach_error"])
    return bool(draft.get("error_ref")) or _attach_by_default(error, time.time() if now is None else now, draft.get("report_id"))


def _attach_by_default(error: Dict[str, Any], now: float, report_id: Optional[str] = None) -> bool:
    """使用者沒有選過時，要不要替他附上最近一次的錯誤。三個條件都要：

    知道是哪一個 PR 的（不知道的話，沒辦法確定裡面的名稱都認得出來）；一天內發生的；還沒有跟著別的一則公開過
    （同一個錯誤不用公開兩次。只看已經在 GitHub 上的：打開過表單、沒有按送出的不算）。"""
    if not error["scope"].get("known") or _age_seconds(error["at"], now) >= ERROR_ATTACH_SECONDS:
        return False
    return not any(r.get("error_at") == error["at"] and r.get("id") != report_id and r.get("issue") for r in load_reports())


def update_draft(patch: Dict[str, Any], base: Optional[int], context: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """改寫到一半的回報。``base`` 是頁面上次讀到的版本號，對不上就不存（``conflict``），回最新的草稿讓頁面換成它。

    - ``fields``：``{欄位: 文字}``（標題與發生了什麼事）；``attach_error``：要不要附上錯誤訊息（None 回到預設）
    - ``file``：附上的文字檔（``{name, size, text}``，None 是拿掉）；``shots``：打算貼幾張截圖。圖本身不會送到這裡，
      也不在預覽的那一份裡，所以改張數不讓預覽作廢
    - ``error_ref``：從「回報這個錯誤」進來，換成那一次的錯誤（寫到一半的內容留著，回到寫內容的那一步，§8.9）
    - ``step``：``"write"``（回去修改）；``reset``：再寫一則（整份清空）
    內容一改，會公開的那一份就作廢（預覽清掉，送出時會被拒絕）。``context`` 是在哪個 PR 的頁面上改的（:func:`_note_pr`）。"""
    place = context or {}
    with locked("draft"):
        draft = load_draft()
        if base is None or base != draft["version"]:
            return {"ok": False, "conflict": True, "message": CONFLICT_MESSAGE, "draft": draft}
        ref = patch.get("error_ref")
        chosen = error_by_ref(ref) if isinstance(ref, str) and ref else None
        if ref and not chosen:
            return {"ok": False, "message": "那一次的錯誤已經找不到了，沒有帶上。你寫的內容還在。"}
        file = attached_file(patch["file"]) if patch.get("file") is not None else None
        if patch.get("file") is not None and file is None:
            return {"ok": False, "bad_file": True, "message": "這個檔案不能附上。可以附 .log 或 .txt 的文字檔。"}
        if patch.get("reset") is True:
            draft = empty_draft(draft["version"])
            _note_pr(draft, place)
            return {"ok": True, "draft": save_draft(draft)}
        content = False
        fields = patch.get("fields")
        if isinstance(fields, dict):
            for key in USER_FIELDS:
                value = fields.get(key)
                if isinstance(value, str):
                    if key == "title":
                        value = value[:MAX_TITLE_CHARS]  # 頁面的輸入框本來就只能打這麼多
                    if draft["fields"][key] != value:
                        draft["fields"][key] = value
                        content = True
        if "attach_error" in patch and patch["attach_error"] in (True, False, None) and patch["attach_error"] != draft["attach_error"]:
            draft["attach_error"] = patch["attach_error"]
            content = True
        if "file" in patch and file != draft["file"]:
            draft["file"] = file
            content = True
        if "shots" in patch and draft["step"] != "sent":
            draft["shots"] = _own_shots(patch["shots"])
        if chosen:
            draft["error_ref"], draft["error"] = ref, chosen
            draft["attach_error"] = None  # 從「回報這個錯誤」進來：預設勾
            content = True
        if content or patch.get("step") == "write":
            if draft["step"] == "sent":
                draft["sent"] = None  # 送出之後又開始寫：是下一則
            draft["step"] = "write"
            draft["preview"] = None
        _note_pr(draft, place)
        return {"ok": True, "draft": save_draft(draft)}


def _too_long(draft: Dict[str, Any]) -> Optional[str]:
    """內文超過能公開的長度時，要給使用者看的說明（和頁面按「預覽公開內容」時寫的一樣）；沒超過是 None。"""
    size = len(draft["fields"]["actual"])
    if size <= MAX_FIELD_CHARS:
        return None
    return f"「發生了什麼事」最多 {MAX_FIELD_CHARS} 字，現在有 {size} 字。長的紀錄請存成 .log 檔，再加進來。"


def _preview_id(title: str, fields: Dict[str, str]) -> str:
    """預覽的編號：那一份全文的 sha256（§8.1）。內容差一個字編號就不同。"""
    payload = json.dumps({"title": title, "fields": fields}, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _scope(draft: Dict[str, Any], context: Dict[str, Any], others: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    """遮蔽的範圍：草稿編輯過的每一個 PR，加上現在這一個（§8.3），以及 ``others``（另外指定的 PR）。"""
    state_dirs = [context.get("state_dir"), *(draft.get("prs") or []), *(others or [])]
    return {"repo_paths": context.get("repo_paths") or [], "names": _merge_names(draft.get("names"), context.get("names")),
            "state_dirs": [item for item in state_dirs if item]}


def _make_preview(draft: Dict[str, Any], spec: Dict[str, Any], context: Dict[str, Any], moment: float) -> Dict[str, Any]:
    """照送出的樣子產生一份：遮過、換過代稱、``@``／``#`` 包好。

    附哪一筆錯誤在第一次預覽時決定，整份記在預覽裡：之後改代稱、重新產生時照用，不會因為中間又出了別的錯就換成另一筆。"""
    fields = draft["fields"]
    before = draft.get("preview") or {}
    if "error" in before:
        error = before["error"]
    else:
        error = _draft_error(draft, moment)
        error = error if _attach(draft, error, moment) else None
    scope = _scope(draft, context)
    mask = masker(restored=draft["restored"], error=error, **scope)
    title = " ".join(mask.clean(fields["title"], "user").split())
    public = {
        "version": version_text(), "environment": environment_text(context.get("gitea_version")),
        "actual": quote_mentions(mask.clean(fields["actual"].strip(), "user")), "error": "",
    }
    # 公開的表單只有一欄「錯誤訊息」：文字檔放前面、錯誤訊息在後面；頁面上分成兩塊看
    blocks = [_file_block(draft["file"], mask)] if draft.get("file") else []
    if error:
        blocks.append({"name": "錯誤訊息", "text": _error_text(error, mask)})
    public["error"] = "\n\n".join(f"{block['name']}：\n{block['text']}" for block in blocks) if draft.get("file") \
        else "".join(block["text"] for block in blocks)
    public["report_id"] = draft.get("report_id") or new_report_id(spec)  # 同一則沿用同一個回報編號
    full_title = str(spec["title_prefix"]) + title
    rows = mask.rows()
    url, omitted = form_url(spec, public, full_title)
    return {
        "id": _preview_id(full_title, public), "made_at": iso(moment), "title": full_title, "short_title": title,
        "fields": public, "blocks": blocks, "rows": rows, "aliases": [row["alias"] for row in rows if row["alias"] and row["alias"] != "~"
                                                     and not row.get("restored")],
        "url": url, "omitted": omitted, "error": error, "error_at": error["at"] if error else None,
        # 編輯過的 PR 裡有幾個的紀錄已經清掉：裡面的名稱認不出來，頁面要請使用者自己再看一次
        "gone": sum(1 for folder in draft.get("prs") or [] if not (Path(folder) / "state.json").is_file()),
    }


def _public_preview(made: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not made:
        return None
    return {key: made.get(key) for key in ("id", "title", "short_title", "fields", "blocks", "rows", "aliases", "omitted", "made_at", "gone")}


def draft_view(draft: Dict[str, Any], context: Dict[str, Any], now: Optional[float] = None) -> Dict[str, Any]:
    """頁面上「寫回報」要的全部：版本號、在哪一步、兩欄、一定會附上的版本與環境、最近的錯誤什麼時候發生的、要不要附上、
    附上的文字檔（檔名與大小）、打算貼幾張截圖、會公開的那一份、送出之後的那一則，以及這一則是不是送出過、還不確定結果
    （``pending``；``same`` 是送出的就是現在顯示的這一份）。"""
    error = _draft_error(draft, now)
    waiting = outbox().get(draft["report_id"]) if draft.get("report_id") else None
    file = draft.get("file")
    sent = None
    if draft["step"] == "sent" and draft.get("sent"):
        entry = next((r for r in load_reports() if r.get("id") == draft["sent"]), None)
        if entry:
            sent = sent_view(entry)
    return {
        "version": draft["version"], "since": draft["since"], "step": draft["step"] if draft["step"] != "sent" or sent else "write",
        "fields": draft["fields"], "attach_error": _attach(draft, error, now),
        "error": {"at": error["at"], "chosen": bool(draft.get("error_ref")), "known": bool(error["scope"].get("known"))} if error else None,
        "file": {"name": file["name"], "size": file["size"]} if file else None, "shots": draft.get("shots") or 0,
        "version_text": version_text(), "environment": environment_text(context.get("gitea_version")),
        "preview": _public_preview(draft.get("preview")) if draft["step"] == "confirm" else None, "sent": sent,
        "pending": {"same": (draft.get("preview") or {}).get("id") == waiting.get("preview")}
        if waiting and not waiting.get("absent") else None,
    }


def sent_view(entry: Dict[str, Any]) -> Dict[str, Any]:
    made = entry.get("preview") or {}
    return {"report_id": entry["id"], "title": entry.get("title") or "", "form_url": entry.get("form_url"),
            "preview_id": made.get("id"), "omitted": made.get("omitted") or [], "at": entry.get("created_at"),
            "found": bool(entry.get("issue")), "issue_url": entry.get("url") if entry.get("issue") else None,
            "direct": bool(entry.get("direct")), "by": entry.get("by") or None, "shots": _own_shots(entry.get("shots")),
            "issue_at": entry.get("issue_at"), "since": entry.get("since")}


def page_contract() -> Dict[str, Any]:
    """頁面要的約定：必填的欄位、欄位的名稱、等級的說明、要補充資訊時那一句（§8.2、§8.4、§8.6）。"""
    spec = contract()
    # 頁面要的登入資料（帳號、驗證碼的進度）不在這裡，在 pr_feedback_login.state
    return {"required": list(spec.get("required") or ["title"]),
            "labels": {key: meta.get("label") for key, meta in spec["fields"].items()},
            "level_note": spec.get("level_note") or "", "needs_info_note": spec.get("needs_info_note") or "",
            "product": spec["plugin"]["name"], "repo": spec["repo"], "max_chars": MAX_FIELD_CHARS}


def preview(base: Optional[int], context: Dict[str, Any], now: Optional[float] = None) -> Dict[str, Any]:
    """「預覽公開內容」：照送出的樣子產生一份，記在草稿裡（之後送出的就是這一份），回傳給頁面顯示。

    必填的沒寫時不產生（``missing``），內文太長時也不產生（不默默截掉：後面那一段常常就是錯誤訊息）。不確定的名稱預設也換掉，所以送出的按鈕不用等使用者一項一項處理。"""
    spec = contract()
    moment = time.time() if now is None else now
    with locked("draft"):
        draft = load_draft()
        if base is None or base != draft["version"]:
            return {"ok": False, "conflict": True, "message": CONFLICT_MESSAGE, "draft": draft}
        missing = [key for key in page_contract()["required"] if key in USER_FIELDS and not draft["fields"][key].strip()]
        if missing:
            return {"ok": False, "missing": missing}
        too_long = _too_long(draft)
        if too_long:
            return {"ok": False, "message": too_long}
        made = _make_preview(draft, spec, context, moment)
        draft.update(preview=made, step="confirm", report_id=made["fields"]["report_id"])
        _note_pr(draft, context)
        save_draft(draft)
    return {"ok": True, "preview": _public_preview(made), "version": draft["version"]}


def toggle_name(key: str, preview_id: str, context: Dict[str, Any], now: Optional[float] = None) -> Dict[str, Any]:
    """「不是，改回來」與「換成代稱」：這個字換不換。只收預覽列出來、不是憑證的那幾個；預覽與編號重新產生（§8.3）。"""
    spec = contract()
    moment = time.time() if now is None else now
    with locked("draft"):
        draft = load_draft()
        made = draft.get("preview") or {}
        allowed = {row.get("key") for row in made.get("rows") or [] if not row.get("locked")}
        if draft["step"] != "confirm" or made.get("id") != preview_id or key not in allowed:
            return stale(draft, spec, context, moment)
        restored = set(draft["restored"])
        restored.symmetric_difference_update({key})
        draft["restored"] = sorted(restored)
        made = _make_preview(draft, spec, context, moment)
        draft["preview"] = made
        save_draft(draft)
    return {"ok": True, "preview": _public_preview(made), "version": draft["version"]}


def stale(draft: Dict[str, Any], spec: Dict[str, Any], context: Dict[str, Any], moment: float) -> Dict[str, Any]:
    """編號對不上（別的分頁改過）：照草稿現在的內容重新產生一份、重新顯示會公開的內容（§8.1）。
    草稿已經送出了、必填的不齊或內文太長（別的分頁正在改內容）時不產生，只回 ``stale``，頁面重讀草稿換過去。
    呼叫的人要拿著 ``draft`` 的鎖。"""
    required = [key for key in page_contract()["required"] if key in USER_FIELDS]
    if draft["step"] != "sent" and all(draft["fields"][key].strip() for key in required) and not _too_long(draft):
        made = _make_preview(draft, spec, context, moment)
        draft.update(preview=made, step="confirm", report_id=made["fields"]["report_id"])
        save_draft(draft)
        return {"ok": False, "stale": True, "message": STALE_MESSAGE, "preview": _public_preview(made),
                "version": draft["version"]}
    return {"ok": False, "stale": True, "message": STALE_MESSAGE}


def already_sent(draft: Dict[str, Any], preview_id: str) -> Optional[Dict[str, Any]]:
    """這一份剛才已經送出了（另一個分頁、另一個 PR 的頁面也按了，或連按兩次）：回第一次的結果，不說成「別的分頁改過」。"""
    if draft["step"] != "sent" or not draft.get("sent") or not preview_id:
        return None
    entry = next((r for r in load_reports() if r.get("id") == draft["sent"]), None)
    if not entry or (entry.get("preview") or {}).get("id") != preview_id:
        return None
    return {"ok": True, "again": True, "url": entry.get("form_url"), "omitted": (entry.get("preview") or {}).get("omitted") or [],
            "report_id": entry["id"], "version": draft["version"], "sent": sent_view(entry)}


def confirmed(draft: Dict[str, Any], preview_id: str) -> Optional[Dict[str, Any]]:
    """草稿最新的那一份預覽，而且編號就是頁面上顯示的那一份；不是的話是 None（不能送）。"""
    made = draft.get("preview")
    return made if draft["step"] == "confirm" and made and preview_id and made.get("id") == preview_id else None


def report_entry(draft: Dict[str, Any], made: Dict[str, Any], moment: float) -> Dict[str, Any]:
    """送出的那一則存進 ``reports.json`` 的樣子：預覽過的那一份，加上「回去修改」用的草稿。"""
    return {
        "id": str(made["fields"]["report_id"]), "created_at": iso(moment), "where": "review 頁面", "issue": None, "url": None,
        "seen": None, "title": made.get("short_title") or "", "form_url": made.get("url"),
        "error_at": made.get("error_at"),  # 附了哪一次的錯誤：下一則就不再預設附上同一個
        "preview": {key: made.get(key) for key in ("id", "title", "fields", "omitted")},
        "shots": _own_shots(draft.get("shots")),  # 還差幾張截圖沒有貼到 GitHub（貼好、或不放了就變成 0）
        "since": draft.get("since"),  # 是從哪一份草稿來的：別的分頁靠它認出手上的圖是不是這一則的
        # 送出之後也留著：在別的 PR 的頁面回覆時，這一則換過的名稱照樣要換
        "prs": list(draft.get("prs") or []), "names": dict(draft.get("names") or {}),
        # 「回去修改」把這一份放回草稿（只在這台電腦上；查到 GitHub 上有這一則之後就刪掉）
        "draft": {**{key: draft.get(key) for key in ("fields", "attach_error", "error_ref", "file", "shots", "restored", "prs", "names")},
                  "error": made.get("error") or draft.get("error")},
    }


def with_shots(draft: Dict[str, Any], shots: Any) -> Dict[str, Any]:
    """按下送出的那個分頁打算貼幾張圖。圖只在那個分頁的記憶體裡，張數以它說的為準：別的分頁存過別的數字也一樣。"""
    return draft if shots is None else {**draft, "shots": _own_shots(shots)}


def send(preview_id: str, context: Dict[str, Any], now: Optional[float] = None, shots: Any = None) -> Dict[str, Any]:
    """「到 GitHub 的表單送出」：頁面只傳那一份的編號（§8.1）。編號等於草稿最新的那一份才動作，否則重新顯示會公開的內容。

    動作的那一刻（§8.4）：預覽過的那一份連同編號存進 ``reports.json`` 的那一則（另外留一份草稿，「回去修改」用），
    草稿清掉、停在送出之後的畫面。回傳表單的網址與沒放進網址的欄位（放不下時，§8.5）。不替使用者送出。"""
    spec = contract()
    moment = time.time() if now is None else now
    with locked("draft"):
        draft = load_draft()
        again = already_sent(draft, preview_id)
        if again:
            return again
        made = confirmed(draft, preview_id)
        if made is None:
            return stale(draft, spec, context, moment)
        entry = report_entry(with_shots(draft, shots), made, moment)
        report_id = entry["id"]
        add_report(entry)
        fresh = empty_draft(draft["version"])
        fresh.update(step="sent", sent=report_id)
        save_draft(fresh)
    return {"ok": True, "url": made.get("url"), "omitted": made.get("omitted") or [], "report_id": report_id,
            "version": fresh["version"], "sent": sent_view(entry)}


def unsend(report_id: str, base: Optional[int]) -> Dict[str, Any]:
    """送出之後的「回去修改」：把送出的那一份放回草稿、回到寫內容的那一步，並移除那一則還沒送出的（§8.4）。

    已經在 GitHub 上看到那一則時不動（那時回去改也改不到 GitHub 上的那一則）。"""
    with locked("draft"):
        draft = load_draft()
        if base is None or base != draft["version"]:
            return {"ok": False, "conflict": True, "message": CONFLICT_MESSAGE, "draft": draft}
        with locked("reports"):
            reports = load_reports()
            entry = next((r for r in reports if r.get("id") == report_id), None)
            if entry is None:
                return {"ok": False, "message": "找不到這一則：開了表單三天都沒有送出，已經從清單拿掉。"}
            if entry.get("issue"):
                return {"ok": False, "message": "這一則已經在 GitHub 上了，要補充請到「我的回報」。"}
            save_reports([r for r in reports if r.get("id") != report_id])
        backup = entry.get("draft") or {}
        back = empty_draft(draft["version"])
        back["fields"] = _own_fields(backup.get("fields"))
        back["file"], back["shots"] = _own_file(backup.get("file")), _own_shots(backup.get("shots"))
        back["attach_error"] = backup.get("attach_error") if backup.get("attach_error") in (True, False) else None
        back["error_ref"] = backup.get("error_ref") if isinstance(backup.get("error_ref"), str) else None
        back["error"], back["names"] = _error_item(backup.get("error")), _own_names_by_kind(backup.get("names"))
        if back["error"] and not back["error_ref"] and back["attach_error"] is None:
            back["error_ref"] = back["error"]["ref"] or None  # 那一份附過的錯誤照樣附著，不換成這段時間裡發生的另一個
        back["restored"] = [str(item) for item in backup.get("restored") or []]
        back["prs"] = [str(item) for item in backup.get("prs") or []][:MAX_DRAFT_PRS]
        back["report_id"] = report_id  # 回報編號沿用：表單如果其實已經送出了，之後還認得出是同一則
        back["form"] = {"preview": (entry.get("preview") or {}).get("id"), "by": None, "form": True,
                        "entry": {key: value for key, value in entry.items() if key != "draft"}}
        return {"ok": True, "draft": save_draft(back)}


def copy_text(preview_id: str, field: str) -> Dict[str, Any]:
    """「複製」：給預覽過的那一份裡某一欄的字（§8.5）。編號要等於草稿最新的那一份、或已經送出的那一則存下來的那一份。

    ``field`` 是約定裡的欄位（``actual``、``error``…），或 ``all``：會公開的全文，每一段前面寫欄位名稱（公司帳號不能在這裡送出，
    換過代稱的這一份還可以拿去別的地方用）。回覆用 :func:`reply_copy`。"""
    draft = load_draft()
    made = draft.get("preview") if draft["step"] == "confirm" else None
    if not (made and made.get("id") == preview_id):
        entry = next((r for r in load_reports() if (r.get("preview") or {}).get("id") == preview_id and not r.get("issue")), None)
        made = (entry or {}).get("preview")
    if not made or made.get("id") != preview_id:
        return {"ok": False, "stale": True, "message": STALE_MESSAGE}
    fields = made.get("fields") or {}
    if field == "all":
        parts = [f"{meta.get('label') or key}：\n{fields[key]}" for key, meta in contract()["fields"].items() if fields.get(key)]
        return {"ok": True, "text": "\n\n".join([str(made.get("title") or ""), *parts])}
    text = fields.get(field)
    if not isinstance(text, str) or not text:
        return {"ok": False, "message": "沒有這一欄。"}
    return {"ok": True, "text": text}


# --------------------------------------------------------------------------- 回覆（§8.6）


def _load_replies() -> Dict[str, Any]:
    raw = rs.read_json(feedback_dir() / REPLIES_FILE)
    items = raw.get("replies") if isinstance(raw, dict) else None
    return {str(k): v for k, v in (items or {}).items() if isinstance(v, dict)}


def _save_replies(replies: Dict[str, Any]) -> None:
    rs.write_json_atomic(feedback_dir() / REPLIES_FILE, {"schema_version": 1, "replies": replies})


def reply_preview(report_id: str, text: str, context: Dict[str, Any]) -> Dict[str, Any]:
    """要補充資訊時的回覆：照貼到 GitHub 的樣子產生一份（遮過、換過代稱），編號是 sha256。

    存在 ``replies.json``，不動草稿：存回覆不會讓正在寫回報的分頁以為「別的分頁改過」。"""
    text = (text or "").strip()
    if not text:
        return {"ok": False, "missing": ["reply"]}
    if len(text) > MAX_REPLY_CHARS:  # 不默默截掉：後面那一段常常就是錯誤訊息
        return {"ok": False, "message": f"回覆最多 {MAX_REPLY_CHARS} 字，現在有 {len(text)} 字。請刪短一點，或分兩次回覆。"}
    draft = load_draft()  # 只讀：遮蔽的範圍（草稿編輯過的 PR）
    with locked("replies"):
        replies = _load_replies()
        reply = replies.get(report_id) or {}
        restored = [str(item) for item in reply.get("restored") or []]  # 改回來的字是對那個字的決定，改了回覆也留著
        made = _make_reply(report_id, text, restored, draft, context)
        replies[report_id] = {**reply, "text": text, "restored": restored, "preview": made}
        _save_replies(replies)
    return {"ok": True, "preview": made}


def _make_reply(report_id: str, text: str, restored: List[str], draft: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
    report = next((item for item in load_reports() if item.get("id") == report_id), None) or {}
    prs = [*(report.get("prs") or (report.get("draft") or {}).get("prs") or []), *(draft.get("prs") or [])]
    names = _merge_names(_own_names_by_kind(report.get("names")), draft.get("names"))
    mask = masker(restored=restored, **_scope({"prs": [str(item) for item in prs], "names": names}, context))
    body = quote_mentions(mask.clean(text, "user"))
    rows = mask.rows()
    return {"id": hashlib.sha256(json.dumps({"report": report_id, "body": body}, ensure_ascii=False).encode("utf-8")).hexdigest(),
            "report_id": report_id, "body": body, "rows": rows,
            "aliases": [row["alias"] for row in rows if row["alias"] and row["alias"] != "~" and not row.get("restored")]}


def reply_toggle(report_id: str, key: str, preview_id: str, context: Dict[str, Any]) -> Dict[str, Any]:
    """回覆的「不是，改回來」與「換成代稱」。編號對不上時不動。"""
    draft = load_draft()
    with locked("replies"):
        replies = _load_replies()
        reply = replies.get(report_id) or {}
        made = reply.get("preview") or {}
        allowed = {row.get("key") for row in made.get("rows") or [] if row.get("key") and not row.get("locked")}
        if made.get("id") != preview_id or key not in allowed:
            return {"ok": False, "stale": True, "message": STALE_MESSAGE, "preview": made or None}
        restored = set(reply.get("restored") or [])
        restored.symmetric_difference_update({key})
        made = _make_reply(report_id, str(reply.get("text") or ""), sorted(restored), draft, context)
        replies[report_id] = {**reply, "restored": sorted(restored), "preview": made}
        _save_replies(replies)
    return {"ok": True, "preview": made}


def replies_of(report_id: str) -> Dict[str, Any]:
    """一則回報的回覆：寫到一半的字、預覽、送出過的紀錄。"""
    return _load_replies().get(report_id) or {}


def change_reply(report_id: str, **change: Any) -> None:
    """改一則回覆的紀錄（重讀再寫，不蓋掉別的分頁剛寫的字）。"""
    with locked("replies"):
        replies = _load_replies()
        replies[report_id] = {**(replies.get(report_id) or {}), **change}
        _save_replies(replies)


def reply_copy(report_id: str, preview_id: str) -> Dict[str, Any]:
    """「複製回覆，到 GitHub 上貼上」：給預覽過的那一份回覆，以及那一則在 GitHub 上的網址。編號對不上不給。"""
    made = (_load_replies().get(report_id) or {}).get("preview") or {}
    if not preview_id or made.get("id") != preview_id:
        return {"ok": False, "stale": True, "message": STALE_MESSAGE, "preview": made or None}
    entry = next((r for r in load_reports() if r.get("id") == report_id), None)
    return {"ok": True, "text": made.get("body") or "", "url": (entry or {}).get("url")}


# --------------------------------------------------------------------------- 我的回報


def status_of(item: Optional[Dict[str, Any]], spec: Dict[str, Any], installed: Optional[str]) -> Dict[str, Any]:
    """一則回報現在的進度（``key``），以及修好的版本、要不要更新。

    ``key``：``not_found`` 還沒在 GitHub 上看到、``received`` 已收到、``running`` 修正中、``pr_open`` 已經有修正等維護者確認、
    ``fixed`` 已修好、``needs_info`` 需要更多資訊、``maintainer`` 要維護者親自處理、``closed`` 關掉了但不是修好。
    從頁面直接送出的另外有 ``sent``（已送出）與 ``pending``（還不確定有沒有送出去），由 :func:`_current` 決定。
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


def _with_update(status: Dict[str, Any], installed: Optional[str]) -> Dict[str, Any]:
    """沿用上次查到的進度時，要不要更新照現在裝的版本重算。"""
    status = dict(status)
    if status.get("key") == "fixed":
        have, want = version_tuple(installed), version_tuple(status.get("version"))
        status["update"] = None if have is None or want is None else have < want
    return status


def _read_cache(repo: str) -> Optional[Dict[str, Any]]:
    raw = rs.read_json(feedback_dir() / CACHE_FILE)
    return raw if isinstance(raw, dict) and raw.get("repo") == repo else None


def _fetch(spec: Dict[str, Any], opener: Callable[..., Any]) -> Dict[str, Any]:
    """一個請求：列出公開庫裡這個 skill 的所有回報（帶著目標標籤的 issue，不論開或關），只留認進度要的欄位與回報編號。

    ``created_at`` 是「你送出了回報」的時間，``closed_at`` 是「已修好／已關閉」的時間（§8.7）。不另外查事件或留言。"""
    query = urllib.parse.urlencode({"labels": _label(spec, "target"), "state": "all", "per_page": "100",
                                    "sort": "updated", "direction": "desc"})
    request = urllib.request.Request(f"{GITHUB_API}/repos/{spec['repo']}/issues?{query}")
    request.add_header("Accept", "application/vnd.github+json")
    request.add_header("User-Agent", "forge-pr-review")
    prefix = str(spec.get("title_prefix") or "")
    with opener(request, timeout=10) as response:
        payload = json.loads(response.read().decode("utf-8"))
    items: Dict[str, Dict[str, Any]] = {}
    for issue in payload if isinstance(payload, list) else []:
        if not isinstance(issue, dict) or "pull_request" in issue:
            continue
        found = report_id_in(issue.get("body"), spec)
        if not found or found in items and items[found]["number"] < issue.get("number", 0):
            continue  # 同一個編號出現在好幾則時，認最早開的那一則
        title = str(issue.get("title") or "")
        items[found] = {
            "number": issue.get("number"), "url": issue.get("html_url"), "state": issue.get("state"),
            "state_reason": issue.get("state_reason"),
            "labels": [str(label.get("name")) for label in issue.get("labels") or [] if isinstance(label, dict)],
            "title": title[len(prefix):].strip() if prefix and title.startswith(prefix) else title.strip(),
            "created_at": issue.get("created_at"), "closed_at": issue.get("closed_at"), "updated_at": issue.get("updated_at"),
            "by": str((issue.get("user") or {}).get("login") or "") if isinstance(issue.get("user"), dict) else "",
            "images": count_images(issue.get("body")),
        }
    return items


def _needs_lookup(reports: List[Dict[str, Any]], spec: Dict[str, Any]) -> bool:
    """還有可能變的回報才要查清單：已修好或關掉、而且看過的不用再查；還不確定的由送出那一側用回報編號查。"""
    return any(not r.get("pending") and not str(r.get("seen") or "").startswith(("fixed:", "closed:")) for r in reports)


def _current(report: Dict[str, Any], items: Dict[str, Dict[str, Any]], spec: Dict[str, Any],
             installed: Optional[str]) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]], bool]:
    """一則現在的進度：（進度、GitHub 上的那一則、是不是沿用上次查到的）。

    這一次的結果裡沒有它（快取刪了、不在最近的 100 則裡、查不到）時一律沿用上次查到的（§3.4 順手修），
    連上次都沒有才說「暫時查不到」或「還沒在 GitHub 上看到」。"""
    item = items.get(report["id"])
    if item is not None:
        return status_of(item, spec, installed), item, False
    if report.get("pending"):
        return {"key": "pending"}, None, False
    last = report.get("last") if isinstance(report.get("last"), dict) else None
    if report.get("direct") and (not last or last.get("key") == "sent"):
        return {"key": "sent"}, None, False  # 從頁面直接送出的：公開庫還沒貼上標籤之前，清單裡查不到它
    if last and last.get("key"):
        return _with_update(last, installed), None, True
    if report.get("issue"):
        return {"key": "unknown"}, None, False  # 查不到（被限流、沒網路）：不要說成還沒送出
    return {"key": "not_found"}, None, False


def _not_sure(report: Dict[str, Any], status: Dict[str, Any], cache: Optional[Dict[str, Any]]) -> bool:
    """「還沒在 GitHub 上看到」是真的查過才這樣說，還是沒查成（這一次出錯，或打開表單之後還沒有查成功過）。"""
    if status.get("key") != "not_found":
        return False
    return bool((cache or {}).get("error")) or _age_seconds(report.get("created_at"), float((cache or {}).get("fetched_at") or 0)) < 0


def _next_look(result: Dict[str, Any], age: float, now: float) -> int:
    """再過幾秒去查才有用：剛查過的等滿最短間隔，被限流的等 GitHub 說的時間，其他的一分鐘。頁面照它排下一次。"""
    wait: float = MIN_REFRESH_SECONDS
    if result["too_soon"]:
        wait = MIN_REFRESH_SECONDS - age
    elif result["error"] == "rate_limited":
        wait = float(result["retry_at"] or now) - now
    return min(MAX_WAIT_SECONDS, max(0, math.ceil(wait)) + 1)


def timeline(report: Dict[str, Any], status: Dict[str, Any]) -> List[Dict[str, Any]]:
    """一則的時間軸（§8.7）：送出（issue 的 ``created_at``）、中間每一步（這台電腦第一次查到的時間）、
    已修好或已關閉（``closed_at``）。這台電腦沒查到過的步驟不補畫。"""
    steps: List[Dict[str, Any]] = []
    if report.get("issue_at"):
        steps.append({"key": "sent", "at": report["issue_at"]})
    middle = report.get("steps") if isinstance(report.get("steps"), dict) else {}
    for key, at in sorted(((k, v) for k, v in middle.items() if k in MIDDLE_STEPS and isinstance(v, str)), key=lambda kv: kv[1]):
        steps.append({"key": key, "at": at})
    if status.get("key") in ("fixed", "closed") and report.get("closed_at"):
        steps.append({"key": status["key"], "at": report["closed_at"],
                      **({"version": status.get("version")} if status.get("key") == "fixed" else {})})
    return steps


def _since(report: Dict[str, Any], status: Dict[str, Any]) -> Optional[str]:
    """現在這一步從什麼時候開始：結束的看 ``closed_at``，中間的看這台電腦第一次查到它的時間。"""
    key = status.get("key")
    if key in ("fixed", "closed"):
        return report.get("closed_at")
    middle = report.get("steps") if isinstance(report.get("steps"), dict) else {}
    return middle.get(key) or (report.get("issue_at") if key == "received" else None)


def shots_left(report: Dict[str, Any], status: Dict[str, Any]) -> int:
    """這一則還差幾張截圖沒貼：GitHub 上有那一則、而且還沒結束的才算。"""
    if not report.get("issue") or status.get("key") in ("fixed", "closed", "not_found"):
        return 0
    return _own_shots(report.get("shots"))


def _counts(rows: Iterable[Tuple[Dict[str, Any], Dict[str, Any]]]) -> Dict[str, Any]:
    """入口的標記要的數：等他回覆、而且還沒在頁面上回覆的幾則（``needs``）；文字送出了、截圖還沒貼的幾則（``shots``）；
    還不確定有沒有送出去的幾則（``pending``）；
    有結果了、還沒看過的幾則（修好、不會修各幾則）。同一則又要回覆又差圖時只算一次，不然數字會比清單上的多。"""
    needs = shots = pending = 0
    results = {"fixed": 0, "closed": 0}
    replies = _load_replies()
    for report, status in rows:
        if status.get("key") == "needs_info" and answered_at(report, replies) is None:
            needs += 1
        elif status.get("key") == "pending":
            pending += 1
        elif shots_left(report, status):
            shots += 1
        elif status.get("key") in results and report.get("seen") != _seen_key(status):
            results[status["key"]] += 1
    return {"needs": needs, "shots": shots, "pending": pending, "results": results}


def answered_at(report: Dict[str, Any], replies: Dict[str, Dict[str, Any]]) -> Optional[str]:
    """從頁面回覆過、還在等下一步的：回覆送出的時間。回覆之後又再問了一次（``asked_at`` 比回覆晚）就不算回覆過。"""
    posted = (replies.get(str(report.get("id"))) or {}).get("posted_at")
    if not isinstance(posted, str) or str(report.get("asked_at") or "")[:19] > posted[:19]:  # 都是 UTC，只有結尾的寫法不同
        return None
    return posted


def _asked_again(item: Dict[str, Any], posted: Optional[str], image_at: Optional[str] = None) -> Optional[str]:
    """查不到標籤紀錄時（沒登入）怎麼知道又問了一次：回覆過了兩分鐘以上，那一則還有新的動靜。

    他自己貼截圖也是動靜（``image_at``），不能當成又被問了一次。"""
    updated = item.get("updated_at")
    if not posted or not isinstance(updated, str):
        return None

    def gap(since: str) -> float:
        return (datetime.fromisoformat(updated.replace("Z", "+00:00"))
                - datetime.fromisoformat(since.replace("Z", "+00:00"))).total_seconds()

    try:
        if isinstance(image_at, str) and abs(gap(image_at)) <= 120:
            return None
        return updated if gap(posted) > 120 else None
    except (TypeError, ValueError):
        return None


def step_times(events: Iterable[Any], spec: Dict[str, Any]) -> Dict[str, str]:
    """每一步真正的時間：公開庫貼上那個標籤的時間（登入的人才查，§8.12）。同一個標籤貼過好幾次時取第一次；
    另外用 ``asked_at`` 記最近一次要他補充是什麼時候。"""
    keys = {_label(spec, "target"): "received", _label(spec, "running"): "running", _label(spec, "pr_open"): "pr_open",
            _label(spec, "needs_info"): "needs_info", _label(spec, "needs_maintainer"): "maintainer"}
    times: Dict[str, str] = {}
    for event in events:
        if not isinstance(event, dict) or event.get("event") != "labeled" or not isinstance(event.get("label"), dict):
            continue
        key, at = keys.get(str(event["label"].get("name"))), event.get("created_at")
        if key and isinstance(at, str) and (key not in times or at < times[key]):
            times[key] = at
        if key == "needs_info" and isinstance(at, str) and at > times.get("asked_at", ""):
            times["asked_at"] = at
    return times


def _exact_mark(item: Dict[str, Any], spec: Dict[str, Any]) -> List[str]:
    """查過這一則的標籤紀錄時記下的樣子，變了才再查。在等他補充的那幾則連更新時間一起記：再問一次時標籤不變。"""
    labels = sorted(item.get("labels") or [])
    return [*labels, str(item.get("updated_at"))] if _label(spec, "needs_info") in labels else labels


def _exact_steps(reports: List[Dict[str, Any]], items: Dict[str, Dict[str, Any]], spec: Dict[str, Any],
                 events: Callable[[int], Iterable[Any]]) -> Dict[str, Dict[str, str]]:
    """進度變過的那幾則，查每一步真正的時間（一則一個請求，一次最多 :data:`MAX_EXACT` 則）。查不到就用這台電腦看到的時間。"""
    found: Dict[str, Dict[str, str]] = {}
    for report in reports:
        item = items.get(report["id"])
        if item is None or not isinstance(item.get("number"), int) or len(found) >= MAX_EXACT:
            continue
        if report.get("exact_for") != _exact_mark(item, spec):
            try:
                found[report["id"]] = step_times(events(item["number"]), spec)
            except Exception:  # noqa: BLE001 - 只是時間沒那麼準，不影響進度
                break
    return found


def _own_words(report: Dict[str, Any]) -> str:
    """時間線上「你」寫的那一段：送出的內文（換過代稱的那一份）。舊版分三欄的併起來。"""
    text = _own_fields((report.get("preview") or {}).get("fields"))["actual"]
    return text if len(text) <= 1500 else text[:1500] + "…"


def _reply_view(report_id: str, replies: Dict[str, Dict[str, Any]], waiting: Dict[str, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """寫過、還沒確定送到的回覆：寫的字，以及是不是送出了、還不確定結果（``pending``）。別的分頁打開這一則時接得下去。"""
    text = str((replies.get(report_id) or {}).get("text") or "")
    pending = REPLY_KEY + report_id in waiting
    return {"text": text, "pending": pending} if text or pending else None


def report_statuses(*, force: bool = False, now: Optional[float] = None, who: Optional[str] = None,
                    opener: Callable[..., Any] = urllib.request.urlopen,
                    events: Optional[Callable[[int], Iterable[Any]]] = None) -> Dict[str, Any]:
    """「我的回報」：每一則的進度。最多發一個請求，結果快取 :data:`STATUS_TTL_SECONDS` 秒。

    ``force``（「重新查」「我送出了，查一次」、分頁重新看得見時）略過快取，但離上次查不到 :data:`MIN_REFRESH_SECONDS` 秒時
    照樣用快取並回 ``too_soon``。查不到時（被限流、沒網路）照樣列出每一則（沿用上次查到的），``error`` 寫原因、
    ``checked_at`` 是上次查到的時間、``retry_at`` 是被限流時什麼時候會再查、``wait`` 是再過幾秒去查才有用。
    連不上或 GitHub 出錯之後，``force`` 可以馬上再試（沒有用掉額度，網路可能已經好了）；只有被限流一定要等。
    查到的每一則記下：GitHub 上的編號與網址、送出與結束的時間、這台電腦第一次查到每一步的時間。

    登入的人（``who`` 是帳號名稱）用他的身分查：``opener`` 帶著他的登入，``events`` 查一則的標籤紀錄（每一步真正的時間）。
    不登入被限流時記下的「什麼時候再查」不擋登入的人：額度不是同一份。
    """
    spec = contract()
    moment = time.time() if now is None else now
    reports = [*pending_reports(), *load_reports()]
    installed = plugin_version()
    result: Dict[str, Any] = {"ok": True, "repo": spec["repo"], "installed": installed, "reports": [], "error": None,
                              "checked_at": None, "retry_at": None, "too_soon": False, "wait": None, "counts": _counts([]),
                              "new_url": f"{GITHUB_WEB}/{spec['repo']}/issues"}
    if not reports:
        return result
    repo = str(spec["repo"])
    with locked("cache"):
        cache = _read_cache(repo)
    age = moment - float(cache.get("fetched_at") or 0) if cache else float("inf")
    result["too_soon"] = bool(force and age < MIN_REFRESH_SECONDS)
    fresh = age < (MIN_REFRESH_SECONDS if force else STATUS_TTL_SECONDS)
    fetched = False
    waiting = bool(cache and cache.get("retry_at", 0) > moment and cache.get("who") == who
                   and not (force and cache.get("error") != "rate_limited"))
    if not fresh and _needs_lookup(reports, spec) and not waiting:
        try:
            cache = {"repo": repo, "fetched_at": moment, "items": _fetch(spec, opener), "error": None}
            fetched = True
        except urllib.error.HTTPError as exc:
            limited = exc.code in (403, 429)
            reset = exc.headers.get("X-RateLimit-Reset") if exc.headers else None
            # 被限流：照 GitHub 說的時間；其他的錯（502 這類）和連不到一樣，一分鐘後按「重新查」就能再試
            if limited:
                retry = float(reset) if reset and reset.isdigit() else moment + STATUS_TTL_SECONDS
            else:
                retry = moment + MIN_REFRESH_SECONDS
            cache = {**(cache or {}), "repo": repo, "who": who, "error": "rate_limited" if limited else "http",
                     "retry_at": retry, "fetched_at": (cache or {}).get("fetched_at", 0)}
        except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException):
            cache = {**(cache or {}), "repo": repo, "who": who, "error": "network", "retry_at": moment + MIN_REFRESH_SECONDS,
                     "fetched_at": (cache or {}).get("fetched_at", 0)}
        with locked("cache"):
            try:
                rs.write_json_atomic(feedback_dir() / CACHE_FILE, cache)
            except OSError:
                pass
    items = (cache or {}).get("items") or {}
    result["error"] = (cache or {}).get("error") if cache else None
    result["checked_at"] = (cache or {}).get("fetched_at") or None
    if result["error"] == "rate_limited":
        result["retry_at"] = (cache or {}).get("retry_at")
    result["wait"] = _next_look(result, age, moment)
    reports = _prune(reports, cache, moment)
    checked_iso = iso(float(result["checked_at"])) if result["checked_at"] else None
    exact = _exact_steps(reports, items, spec, events) if fetched and events is not None else {}
    replies, waiting = _load_replies(), outbox()
    updates: Dict[str, Dict[str, Any]] = {}
    pairs = []
    for report in reports:
        status, item, stale = _current(report, items, spec, installed)
        change: Dict[str, Any] = {}
        if item is not None:
            for key, value in (("issue", item.get("number")), ("url", item.get("url")), ("issue_at", item.get("created_at")),
                               ("closed_at", item.get("closed_at")), ("by", item.get("by") or report.get("by"))):
                if report.get(key) != value:
                    change[key] = value
            if item.get("title") and report.get("title") != item.get("title"):
                change["title"] = item["title"]
            stored = {key: value for key, value in status.items() if key != "update"}
            if report.get("last") != stored:
                change["last"] = stored
            if fetched:
                change["last_at"] = checked_iso
            steps = dict(report.get("steps") or {})
            if status["key"] in MIDDLE_STEPS and status["key"] not in steps and checked_iso:
                steps[status["key"]] = checked_iso  # 這台電腦第一次查到這一步
                change["steps"] = steps
            if report["id"] in exact:
                times = dict(exact[report["id"]])
                asked = times.pop("asked_at", None)
                change["steps"] = {**steps, **times}
                change["exact_for"] = _exact_mark(item, spec)
            else:
                asked = _asked_again(item, answered_at(report, replies), report.get("image_at")) if events is None else None
            if asked and asked != report.get("asked_at"):
                change["asked_at"] = asked
            if _own_shots(report.get("shots")):
                pictures = int(item.get("images") or 0)
                if pictures >= _own_shots(report.get("shots")):
                    change["shots"] = 0  # 在 GitHub 的表單上、或編輯那一則時已經放了圖
                elif report.get("form_shots") != pictures:
                    change["form_shots"] = pictures  # 只放了幾張：剩下的貼在留言裡時，兩邊要加起來算
            if report.get("draft") is not None:
                change["draft"] = None  # 已經在 GitHub 上了：留給「回去修改」的那一份不用了
            report.update(change)
        if change:
            updates[report["id"]] = change
        steps_view = timeline(report, status) if (item is not None or stale or status["key"] == "sent") else []
        pairs.append((report, status))
        search = f"{GITHUB_WEB}/{spec['repo']}/issues?" + urllib.parse.urlencode({"q": f"\"{report['id']}\""})
        result["reports"].append({
            "id": report["id"], "created_at": report.get("created_at"), "issue": report.get("issue"),
            # 還不確定的不給表單的連結：再送一次就可能是第二則
            "url": report.get("url") or search, "form_url": None if report.get("pending") else report.get("form_url"),
            "preview_id": (report.get("preview") or {}).get("id"), "omitted": (report.get("preview") or {}).get("omitted") or [],
            "title": report.get("title") or "", **status, "unsure": _not_sure(report, status, cache),
            "since": _since(report, status), "timeline": steps_view,
            "stale": stale, "as_of": report.get("last_at") if stale else checked_iso,
            # 從頁面回覆過、還在等下一步的：回覆送出的時間。是誰開的：登入別的帳號時不能替他回
            "replied_at": answered_at(report, replies) if status["key"] == "needs_info" else None,
            "by": report.get("by") or None, "shots": shots_left(report, status), "text": _own_words(report),
            "reply": _reply_view(report["id"], replies, waiting),
            "unseen": status["key"] in ("fixed", "closed") and report.get("seen") != _seen_key(status),
        })
    result["counts"] = _counts(pairs)
    if updates:
        # 去 GitHub 查的這段時間裡，可能有別的分頁加了或移除了回報：重新讀一次，只把查到的寫進去，不整份蓋回去
        with locked("reports"):
            latest = load_reports()
            for report in latest:
                change = dict(updates.get(report["id"], {}))
                if "steps" in change:
                    merged = dict(report.get("steps") or {})
                    for key, at in change["steps"].items():
                        if key not in merged or str(at) < str(merged[key]):
                            merged[key] = at
                    change["steps"] = merged
                report.update(change)
                if report.get("draft") is None:
                    report.pop("draft", None)
            save_reports(latest)
    return result


def mark_seen(statuses: List[Dict[str, Any]]) -> None:
    """使用者打開了「我的回報」：記下每一則現在的進度。有結果的（修好、不會修）之後就不再出現在入口上。"""
    by_id = {row["id"]: row for row in statuses if isinstance(row, dict) and row.get("id")}
    with locked("reports"):
        reports = load_reports()
        changed = False
        for report in reports:
            row = by_id.get(report["id"])
            if row and row.get("key") not in ("unknown", "not_found", "pending"):
                key = _seen_key(row)
                if report.get("seen") != key:
                    report["seen"] = key
                    changed = True
        if changed:
            save_reports(reports)


def page_state() -> Dict[str, Any]:
    """頁面一打開就要的值（不發請求，只看快取與上次查到的）：有沒有回報、要不要查、入口的第二行要寫什麼。

    ``needs``：要你補充資訊的幾則（在頁面上回覆了就消失；到 GitHub 上回覆的，進度變了才消失）；``results``：有結果了、還沒看過的幾則
    （打開「我的回報」看過一次就消失）。約定檔讀不到時 ``available`` 是 False，頁面不放入口。"""
    try:
        spec = contract()
        cache = _read_cache(str(spec["repo"]))
        reports = _prune([*pending_reports(), *load_reports()], cache, time.time())
        items = (cache or {}).get("items") or {}
        installed = plugin_version()
        pairs = [(report, _current(report, items, spec, installed)[0]) for report in reports]
        return {"available": True, "repo": spec["repo"], "count": len(reports), "version": installed,
                "lookup": _needs_lookup(reports, spec) or bool(outbox()), **_counts(pairs)}
    except Exception:  # noqa: BLE001 - 約定檔讀不到時頁面只是沒有這個功能
        return {"available": False}
