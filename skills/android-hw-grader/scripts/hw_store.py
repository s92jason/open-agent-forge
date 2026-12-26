#!/usr/bin/env python3
"""
hw_store.py
===========
android-hw-grader 各腳本共用的資料位置、設定檔與 JSON 輸出。

所有資料都在機器本地、不進任何 repo::

    ${XDG_DATA_HOME:-$HOME/.local/share}/claude-forge/android-hw-grader/
    ├── config.json                      # 個人設定（作業 clone 到哪個資料夾、清理與重評的門檻）
    ├── shared-standard.json             # 所有題目共用的品質標準
    ├── assignments/<name>.json          # 題目與評分標準
    ├── submissions/<id>/record.json     # 每份作業一筆紀錄（含狀態、程式碼指紋）
    │   submissions/<id>/reports/*.md    # 歷次評分報告
    │   submissions/<id>/last-score.json # 最近一次腳本計分的結果（record 時寫進成績）
    ├── scorecards/<隨機 id>.json        # 清掉的作業留下的成績卡（去掉身分）
    └── calibration/*.json               # 真實作業的校準案例（review_manager.py calibrate 只讀不寫）

為什麼放 XDG data 而不是 repo 的 ``.ai-artifacts/``：題庫、候選人作業的位置與評分紀錄都是
跨專案的長期狀態，而且含候選人的個人資料，不能跟著任何一個 repo 走。
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any, NoReturn, Optional

CONFIG_VERSION = 1

# 題目名稱：中文、英數字、底線、連字號。讀題目檔前先擋，名稱才不會變成跑出資料夾的路徑
ASSIGNMENT_NAME = re.compile(r"[\w一-鿿㐀-䶿-]+")

# 清理與重評的設定：因人（與公司規定）而異，所以都能用 settings 改；這裡是沒設定時的值
HISTORY_DEFAULTS: dict[str, Any] = {
    "cleanup_score_threshold": 60,   # 低於這個分數才算「分數差」
    "pending_days": 30,              # 待決定放超過幾天要提醒；分數差的超過這麼多天就建議刪
    "rejected_retention_days": 0,    # 未錄取之後過幾天才建議刪（0 = 馬上）
    "keep_scorecard": True,          # 清掉之後留不留去掉身分的成績卡
    "drift_alert_points": 5,         # 參考樣本重評差幾分以上要提醒
}


def data_root() -> Path:
    """本 skill 所有資料的根目錄（可用 ``XDG_DATA_HOME`` 覆寫）。"""
    xdg_data = os.environ.get("XDG_DATA_HOME", "")
    base = Path(xdg_data) if xdg_data else Path.home() / ".local" / "share"
    return base / "claude-forge" / "android-hw-grader"


def assignments_dir() -> Path:
    """題目與評分標準的資料夾。"""
    return data_root() / "assignments"


def submissions_dir() -> Path:
    """候選人作業紀錄的資料夾。"""
    return data_root() / "submissions"


def config_path() -> Path:
    """個人設定檔的路徑。"""
    return data_root() / "config.json"


def shared_standard_path() -> Path:
    """共用品質標準的路徑。"""
    return data_root() / "shared-standard.json"


def scorecards_dir() -> Path:
    """清掉的作業留下的成績卡（去掉身分）的資料夾。"""
    return data_root() / "scorecards"


def calibration_dir() -> Path:
    """真實作業的校準案例（只有發現清單與分數，不含原始碼）的資料夾；合成案例在 skill 的 references/。"""
    return data_root() / "calibration"


def load_assignment(name: str) -> Optional[dict[str, Any]]:
    """讀一個題目檔；名稱不合法或不存在時回傳 None。"""
    if not ASSIGNMENT_NAME.fullmatch(name):
        return None
    item = read_json(assignments_dir() / f"{name}.json")
    return item if isinstance(item, dict) and "name" in item else None


def load_shared_standard() -> Optional[str]:
    """共用品質標準的內容；還沒建立時回傳 None。"""
    item = read_json(shared_standard_path())
    if isinstance(item, dict) and str(item.get("prompt", "")).strip():
        return str(item["prompt"])
    return None


def load_scorecards() -> list[dict[str, Any]]:
    """所有成績卡。"""
    base = scorecards_dir()
    cards = []
    for path in sorted(base.glob("*.json")) if base.is_dir() else []:
        card = read_json(path)
        if isinstance(card, dict) and "assignment" in card:
            cards.append(card)
    return cards


def read_json(path: Path, default: Any = None) -> Any:
    """讀 JSON 檔；檔案不存在或內容壞掉時回傳 ``default``。"""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def write_json(path: Path, data: Any) -> None:
    """寫 JSON 檔。

    先寫到同一個資料夾的暫存檔再換名，寫到一半被中斷時不會留下半個檔
    （紀錄檔壞掉等於那份作業的評分歷史不見）。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def load_config() -> dict[str, Any]:
    """讀個人設定；還沒設定過時回傳只有版本號的空設定。"""
    config = read_json(config_path(), default=None)
    if not isinstance(config, dict):
        return {"version": CONFIG_VERSION}
    return config


def save_config(config: dict[str, Any]) -> None:
    """存個人設定。"""
    config["version"] = CONFIG_VERSION
    write_json(config_path(), config)


def history_settings(config: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """清理與重評的設定：設定檔裡有的用設定檔的，沒有的用預設值。"""
    config = load_config() if config is None else config
    return {key: config.get(key, default) for key, default in HISTORY_DEFAULTS.items()}


def json_output(data: Any) -> None:
    """以 JSON 格式輸出到 stdout。"""
    print(json.dumps(data, ensure_ascii=False, indent=2))


def json_error(message: str, code: int = 1, **extra: Any) -> NoReturn:
    """以 JSON 格式輸出錯誤並結束。

    ``extra`` 放給流程判斷用的欄位，例如 ``reason="workspace_not_set"``：
    訊息是給人看的，會改寫；流程要分支時看 ``reason``，不要比對訊息文字。
    """
    payload: dict[str, Any] = {"error": message}
    payload.update(extra)
    json_output(payload)
    sys.exit(code)
