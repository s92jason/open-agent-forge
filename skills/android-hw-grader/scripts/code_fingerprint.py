#!/usr/bin/env python3
"""
code_fingerprint.py
===================
程式碼指紋：找出「幾乎原樣複製」的作業。

每個 Kotlin／Java 檔去掉註解、空白、``package`` 與 ``import`` 之後算 sha256。
同一個檔改了縮排、加了註解、換了套件名稱，指紋仍然相同；改了任何一個識別字或邏輯就不同。

為什麼只抓「幾乎原樣」：大家都用 AI 做同一題時，結構相似是常態，相似本身不是證據。
這裡只在「相同的檔至少 3 個、而且佔這份作業三成以上」時列出事實，讓使用者自己判斷，不下抄襲的結論。

不算進來的檔：
  - 正規化之後少於 200 字的檔（太短，人人都會長得一樣）
  - Android Studio 新專案自帶的樣板檔（ExampleUnitTest、ExampleInstrumentedTest、Color、Type、Theme）

本模組只處理文字，不走資料夾也不讀檔：要算哪些檔由呼叫端決定（submission_manager.py 用它既有的安全掃描）。
指紋本身不含檔名與內容，所以清掉作業之後，成績卡只留指紋也還能拿來比。
"""
from __future__ import annotations

import hashlib
import re
from pathlib import PurePosixPath
from typing import Any, Iterable, Optional

SOURCE_SUFFIXES: tuple[str, ...] = (".kt", ".java")
MIN_NORMALIZED_CHARS = 200
BOILERPLATE_STEMS = frozenset({"ExampleUnitTest", "ExampleInstrumentedTest", "Color", "Type", "Theme"})

# 列進「相似的作業」的門檻（規格定的，不做成設定：調低只會多出一堆人人都有的檔）
MIN_SHARED_FILES = 3
MIN_SHARED_SHARE = 0.3
MAX_LISTED_FILES = 10

_PACKAGE_OR_IMPORT = re.compile(r"\s*(package|import)\s")
_WHITESPACE = re.compile(r"\s+")


def strip_comments(source: str) -> str:
    """去掉 ``//`` 與 ``/* */`` 註解，字串與字元常值裡的不動。

    Kotlin 的區塊註解可以巢狀，所以記深度；``\"\"\"`` 原始字串裡沒有跳脫字元。
    """
    out: list[str] = []
    i, n = 0, len(source)
    depth = 0
    while i < n:
        if depth:
            if source.startswith("/*", i):
                depth, i = depth + 1, i + 2
            elif source.startswith("*/", i):
                depth, i = depth - 1, i + 2
            else:
                if source[i] == "\n":
                    out.append("\n")  # 保留換行，之後才認得出 package／import 那一行
                i += 1
            continue
        if source.startswith("/*", i):
            depth, i = 1, i + 2
        elif source.startswith("//", i):
            end = source.find("\n", i)
            i = n if end < 0 else end
        elif source.startswith('"""', i):
            end = source.find('"""', i + 3)
            end = n if end < 0 else end + 3
            out.append(source[i:end])
            i = end
        elif source[i] in "\"'":
            quote, j = source[i], i + 1
            while j < n and source[j] != quote and source[j] != "\n":
                j += 2 if source[j] == "\\" else 1
            j = min(j + 1, n)
            out.append(source[i:j])
            i = j
        else:
            out.append(source[i])
            i += 1
    return "".join(out)


def normalize(source: str) -> str:
    """去掉註解、``package``／``import`` 與所有空白之後的程式碼。"""
    lines = strip_comments(source).splitlines()
    kept = [line for line in lines if not _PACKAGE_OR_IMPORT.match(line)]
    return _WHITESPACE.sub("", "".join(kept))


def file_fingerprint(rel_path: str, source: str) -> Optional[str]:
    """一個檔的指紋；不算進來的檔（不是 Kotlin／Java、樣板檔、太短）回傳 None。"""
    path = PurePosixPath(rel_path)
    if path.suffix.lower() not in SOURCE_SUFFIXES or path.stem in BOILERPLATE_STEMS:
        return None
    normalized = normalize(source)
    if len(normalized) < MIN_NORMALIZED_CHARS:
        return None
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def fingerprint_files(files: Iterable[tuple[str, str]]) -> dict[str, str]:
    """（相對路徑, 內容）→ {相對路徑: 指紋}，只留算得出指紋的檔。"""
    result = {}
    for rel_path, source in files:
        digest = file_fingerprint(rel_path, source)
        if digest:
            result[rel_path] = digest
    return result


def compare(current: dict[str, str], other: Iterable[str]) -> Optional[dict[str, Any]]:
    """這份作業（{路徑: 指紋}）和另一份（指紋清單）有多少檔一模一樣。

    相同的檔至少 :data:`MIN_SHARED_FILES` 個、而且佔這份作業 :data:`MIN_SHARED_SHARE` 以上才回傳，
    否則回傳 None。
    """
    if not current:
        return None
    other_set = set(other)
    shared = sorted(path for path, digest in current.items() if digest in other_set)
    share = len(shared) / len(current)
    if len(shared) < MIN_SHARED_FILES or share < MIN_SHARED_SHARE:
        return None
    return {
        "shared_files": len(shared),
        "total_files": len(current),
        "share": round(share, 2),
        "other_total_files": len(other_set),
        "files": shared[:MAX_LISTED_FILES],
    }
