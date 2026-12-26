#!/usr/bin/env python3
"""
assignment_manager.py
=====================
管理 Android 面試作業題目的 CRUD 工具。

儲存位置：${XDG_DATA_HOME:-$HOME/.local/share}/claude-forge/android-hw-grader/assignments/<name>.json

CLI 介面：
  python3 assignment_manager.py list                          # 列出所有題目（JSON 陣列）
  python3 assignment_manager.py get <name>                    # 取得題目（JSON 物件）
  python3 assignment_manager.py add --name <n> --prompt-file <path>  # 從檔案讀取 prompt
  python3 assignment_manager.py add --name <n> --prompt -     # 從 stdin 讀取 prompt
  python3 assignment_manager.py update --name <n> --prompt -  # 更新題目 prompt（stdin）
  python3 assignment_manager.py delete <name>                 # 刪除題目
  python3 assignment_manager.py set-keywords --name <n> --keyword <k> [--keyword <k> ...]
                                                              # 設定「偵測是哪一題」用的關鍵字
  python3 assignment_manager.py set-shared --name <n> --use yes|no
                                                              # 這一題要不要套用共用品質標準
  python3 assignment_manager.py standard-get                  # 看共用品質標準
  python3 assignment_manager.py standard-set --prompt -       # 更新共用品質標準（stdin；或 --prompt-file）

題目檔的欄位：
  name / prompt / created_at / updated_at
  keywords             選填。這一題的解答原始碼裡一定會出現、別題不會出現的字串（例如 API 路徑），
                       submission_manager.py detect 用它判斷一份作業是哪一題。
  use_shared_standard  選填，預設 true。這一題要不要套用共用品質標準（shared-standard.json）。
                       題目是舊格式（沒有規則表）時一律不套用，見 rubric.py。

add、update、standard-set 存檔後會附上 ``lint``（規則表寫法的檢查結果，同 review_manager.py lint）。
所有輸出為 JSON 格式（包含錯誤）。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path

# 不假設工作目錄：同資料夾的 hw_store 一律從腳本所在位置找
sys.path.insert(0, str(Path(__file__).resolve().parent))
import hw_store  # noqa: E402
import rubric  # noqa: E402
from hw_store import assignments_dir, json_error, json_output  # noqa: E402

# 一題最多幾個偵測關鍵字、每個最長幾個字：關鍵字是拿來掃整個作業的，太多太長只會變慢、不會更準
MAX_KEYWORDS = 20
MAX_KEYWORD_LENGTH = 80


def get_data_dir() -> Path:
    """取得題目的儲存目錄。"""
    return assignments_dir()


def validate_name(name: str) -> bool:
    """驗證題目名稱：允許中文、英數字、底線、連字號，不允許空白與特殊符號。"""
    return bool(re.fullmatch(r"[\w\u4e00-\u9fff\u3400-\u4dbf-]+", name))


def cmd_list(args: argparse.Namespace) -> None:
    """列出所有題目。"""
    data_dir = get_data_dir()
    if not data_dir.exists():
        json_output([])
        return

    shared = hw_store.load_shared_standard()
    assignments: list[dict[str, object]] = []
    for f in sorted(data_dir.glob("*.json")):
        try:
            item = json.loads(f.read_text(encoding="utf-8"))
            resolved = rubric.resolve_assignment(item, shared)
            assignments.append({
                "name": item["name"],
                "created_at": item.get("created_at", ""),
                "updated_at": item.get("updated_at", ""),
                "keywords": item.get("keywords", []),
                "mode": resolved.rubric.mode,
                "use_shared_standard": item.get("use_shared_standard", True) is not False,
                "shared_applied": resolved.shared_applied is not None,
            })
        except (json.JSONDecodeError, KeyError):
            continue

    json_output(assignments)


def cmd_get(args: argparse.Namespace) -> None:
    """取得指定題目的完整內容。"""
    name: str = args.name
    if not validate_name(name):
        json_error(f"無效的題目名稱：{name}（僅允許中文、英數字、底線、連字號）")

    data_dir = get_data_dir()
    path = data_dir / f"{name}.json"
    if not path.exists():
        json_error(f"找不到題目：{name}")

    item = json.loads(path.read_text(encoding="utf-8"))
    json_output(item)


def cmd_add(args: argparse.Namespace) -> None:
    """新增題目。"""
    name: str = args.name
    if not validate_name(name):
        json_error(f"無效的題目名稱：{name}（僅允許中文、英數字、底線、連字號）")

    # 讀取 prompt 內容
    if args.prompt_file:
        prompt_path = Path(args.prompt_file)
        if not prompt_path.exists():
            json_error(f"找不到檔案：{args.prompt_file}")
        prompt = prompt_path.read_text(encoding="utf-8").strip()
    elif args.prompt == "-":
        prompt = sys.stdin.read().strip()
    else:
        json_error("必須指定 --prompt-file <path> 或 --prompt -")

    if not prompt:
        json_error("prompt 內容不可為空")

    data_dir = get_data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)

    path = data_dir / f"{name}.json"
    if path.exists():
        json_error(f"題目已存在：{name}（請先刪除再新增）")

    item = {
        "name": name,
        "prompt": prompt,
        "created_at": datetime.now().isoformat(timespec="seconds"),
    }
    path.write_text(json.dumps(item, ensure_ascii=False, indent=2), encoding="utf-8")
    json_output({"status": "created", "name": name, "path": str(path),
                 "lint": rubric.lint_assignment(item, hw_store.load_shared_standard())})


def cmd_update(args: argparse.Namespace) -> None:
    """更新指定題目的 prompt。"""
    name: str = args.name
    if not validate_name(name):
        json_error(f"無效的題目名稱：{name}（僅允許中文、英數字、底線、連字號）")

    data_dir = get_data_dir()
    path = data_dir / f"{name}.json"
    if not path.exists():
        json_error(f"找不到題目：{name}")

    # 讀取新 prompt 內容
    if args.prompt_file:
        prompt_path = Path(args.prompt_file)
        if not prompt_path.exists():
            json_error(f"找不到檔案：{args.prompt_file}")
        prompt = prompt_path.read_text(encoding="utf-8").strip()
    elif args.prompt == "-":
        prompt = sys.stdin.read().strip()
    else:
        json_error("必須指定 --prompt-file <path> 或 --prompt -")

    if not prompt:
        json_error("prompt 內容不可為空")

    item = json.loads(path.read_text(encoding="utf-8"))
    item["prompt"] = prompt
    item["updated_at"] = datetime.now().isoformat(timespec="seconds")
    path.write_text(json.dumps(item, ensure_ascii=False, indent=2), encoding="utf-8")
    json_output({"status": "updated", "name": name, "path": str(path),
                 "lint": rubric.lint_assignment(item, hw_store.load_shared_standard())})


def cmd_delete(args: argparse.Namespace) -> None:
    """刪除指定題目。"""
    name: str = args.name
    if not validate_name(name):
        json_error(f"無效的題目名稱：{name}（僅允許中文、英數字、底線、連字號）")

    data_dir = get_data_dir()
    path = data_dir / f"{name}.json"
    if not path.exists():
        json_error(f"找不到題目：{name}")

    path.unlink()
    json_output({"status": "deleted", "name": name})


def cmd_set_keywords(args: argparse.Namespace) -> None:
    """設定題目的偵測關鍵字（整組取代）。"""
    name: str = args.name
    if not validate_name(name):
        json_error(f"無效的題目名稱：{name}（僅允許中文、英數字、底線、連字號）")

    path = get_data_dir() / f"{name}.json"
    if not path.exists():
        json_error(f"找不到題目：{name}")

    keywords: list[str] = []
    for raw in args.keyword or []:
        keyword = raw.strip()
        if not keyword:
            continue
        if len(keyword) > MAX_KEYWORD_LENGTH:
            json_error(f"關鍵字太長（上限 {MAX_KEYWORD_LENGTH} 字）：{keyword[:30]}…")
        if keyword.casefold() not in {k.casefold() for k in keywords}:
            keywords.append(keyword)
    if len(keywords) > MAX_KEYWORDS:
        json_error(f"關鍵字太多（上限 {MAX_KEYWORDS} 個）")

    item = json.loads(path.read_text(encoding="utf-8"))
    item["keywords"] = keywords
    item["updated_at"] = datetime.now().isoformat(timespec="seconds")
    path.write_text(json.dumps(item, ensure_ascii=False, indent=2), encoding="utf-8")
    json_output({"status": "updated", "name": name, "keywords": keywords})


def read_prompt_arg(args: argparse.Namespace) -> str:
    """從 ``--prompt-file`` 或 ``--prompt -``（stdin）讀內容；空的就結束並回報錯誤。"""
    if args.prompt_file:
        prompt_path = Path(args.prompt_file)
        if not prompt_path.exists():
            json_error(f"找不到檔案：{args.prompt_file}")
        prompt = prompt_path.read_text(encoding="utf-8").strip()
    elif args.prompt == "-":
        prompt = sys.stdin.read().strip()
    else:
        json_error("必須指定 --prompt-file <path> 或 --prompt -")
    if not prompt:
        json_error("內容不可為空")
    return prompt


def cmd_set_shared(args: argparse.Namespace) -> None:
    """設定這一題要不要套用共用品質標準。"""
    name: str = args.name
    if not validate_name(name):
        json_error(f"無效的題目名稱：{name}（僅允許中文、英數字、底線、連字號）")
    path = get_data_dir() / f"{name}.json"
    if not path.exists():
        json_error(f"找不到題目：{name}")
    item = json.loads(path.read_text(encoding="utf-8"))
    item["use_shared_standard"] = args.use == "yes"
    item["updated_at"] = datetime.now().isoformat(timespec="seconds")
    hw_store.write_json(path, item)
    json_output({"status": "updated", "name": name, "use_shared_standard": item["use_shared_standard"],
                 "lint": rubric.lint_assignment(item, hw_store.load_shared_standard())})


def cmd_standard_get(args: argparse.Namespace) -> None:
    """看共用品質標準；還沒建立時 ``exists`` 是 false。"""
    item = hw_store.read_json(hw_store.shared_standard_path())
    if not isinstance(item, dict) or not str(item.get("prompt", "")).strip():
        json_output({"exists": False, "prompt": None, "updated_at": None,
                     "path": str(hw_store.shared_standard_path())})
        return
    json_output({"exists": True, "prompt": item["prompt"], "updated_at": item.get("updated_at"),
                 "path": str(hw_store.shared_standard_path()),
                 "lint": rubric.lint_standard(str(item["prompt"]))})


def cmd_standard_set(args: argparse.Namespace) -> None:
    """建立或整份取代共用品質標準。"""
    prompt = read_prompt_arg(args)
    path = hw_store.shared_standard_path()
    existed = path.exists()
    hw_store.write_json(path, {"prompt": prompt, "updated_at": datetime.now().isoformat(timespec="seconds")})
    # 哪些題目會受影響：新格式、而且設定套用共用標準的題目
    affected = []
    for f in sorted(get_data_dir().glob("*.json")) if get_data_dir().is_dir() else []:
        item = hw_store.read_json(f)
        if isinstance(item, dict) and "name" in item and rubric.resolve_assignment(item, prompt).shared_applied:
            affected.append(item["name"])
    json_output({"status": "updated" if existed else "created", "path": str(path),
                 "affected_assignments": affected, "lint": rubric.lint_standard(prompt)})


def main() -> None:
    """主程式進入點。"""
    parser = argparse.ArgumentParser(
        description="Android 面試作業題目管理工具",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # list
    subparsers.add_parser("list", help="列出所有題目")

    # get
    get_parser = subparsers.add_parser("get", help="取得指定題目")
    get_parser.add_argument("name", help="題目名稱")

    # add
    add_parser = subparsers.add_parser("add", help="新增題目")
    add_parser.add_argument("--name", required=True, help="題目名稱（中文、英數字、底線、連字號）")
    prompt_group = add_parser.add_mutually_exclusive_group(required=True)
    prompt_group.add_argument("--prompt-file", help="從檔案讀取 prompt")
    prompt_group.add_argument("--prompt", help="使用 - 從 stdin 讀取 prompt")

    # update
    update_parser = subparsers.add_parser("update", help="更新指定題目的 prompt")
    update_parser.add_argument("--name", required=True, help="題目名稱（中文、英數字、底線、連字號）")
    update_prompt_group = update_parser.add_mutually_exclusive_group(required=True)
    update_prompt_group.add_argument("--prompt-file", help="從檔案讀取新 prompt")
    update_prompt_group.add_argument("--prompt", help="使用 - 從 stdin 讀取新 prompt")

    # delete
    delete_parser = subparsers.add_parser("delete", help="刪除指定題目")
    delete_parser.add_argument("name", help="題目名稱")

    # set-keywords
    keywords_parser = subparsers.add_parser("set-keywords", help="設定偵測是哪一題用的關鍵字（整組取代）")
    keywords_parser.add_argument("--name", required=True, help="題目名稱")
    keywords_parser.add_argument(
        "--keyword", action="append", default=[],
        help="解答原始碼裡一定會出現、別題不會出現的字串；可重複指定，不給則清空",
    )

    # set-shared
    shared_parser = subparsers.add_parser("set-shared", help="這一題要不要套用共用品質標準")
    shared_parser.add_argument("--name", required=True, help="題目名稱")
    shared_parser.add_argument("--use", required=True, choices=["yes", "no"], help="yes 套用、no 不套用")

    # standard-get / standard-set
    subparsers.add_parser("standard-get", help="看共用品質標準")
    standard_parser = subparsers.add_parser("standard-set", help="建立或整份取代共用品質標準")
    standard_group = standard_parser.add_mutually_exclusive_group(required=True)
    standard_group.add_argument("--prompt-file", help="從檔案讀取")
    standard_group.add_argument("--prompt", help="使用 - 從 stdin 讀取")

    args = parser.parse_args()

    commands = {
        "list": cmd_list,
        "get": cmd_get,
        "add": cmd_add,
        "update": cmd_update,
        "delete": cmd_delete,
        "set-keywords": cmd_set_keywords,
        "set-shared": cmd_set_shared,
        "standard-get": cmd_standard_get,
        "standard-set": cmd_standard_set,
    }
    commands[args.command](args)


if __name__ == "__main__":
    main()
