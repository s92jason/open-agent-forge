#!/usr/bin/env python3
"""
review_manager.py
=================
規則表格式的審查：拿到合併後的規則清單、檢查規則表的寫法、依審查發現計分。

審查分三步（流程見 references/review-procedure.md）::

    ④a 找問題   逐條規則檢查，違反的附 檔名:行號
    ④b 驗證     另一個沒看過結論的審查者回頭讀那幾行，試著推翻
    ④c 計分     本腳本的 score：照規則表加總

CLI 介面：
  python3 review_manager.py rules --assignment <題目> [--target <id|path>]
      # 合併後的規則（依面向分組）、底分、加分上限、分數判讀、mode、problems、rubric_sha256，
      # 題目與共用標準的原文，以及同題的參考樣本（最多 3 份，只用來對齊輕重）
  python3 review_manager.py lint --assignment <題目>      # 檢查已存的題目（含合併共用標準之後）
  python3 review_manager.py lint --standard               # 檢查已存的共用品質標準
  python3 review_manager.py lint --file <path> [--kind standard|assignment] [--shared-file <path>]
      # 檢查還沒存的草稿；題目草稿預設和已存的共用標準合併，給 --shared-file 就改用那個檔
  python3 review_manager.py score --target <id|path> --assignment <題目> --findings -
      # 驗證每筆發現（規則存在、已驗證、位置在作業資料夾裡而且行號存在），算分，
      # 結果存成 submissions/<id>/last-score.json 並輸出（record 時寫進成績卡）
  python3 review_manager.py calibrate [--assignment <題目>] [--file [<題目>=]<草稿>]... [--shared-file <共用標準草稿>]
      # 校準回歸：用現行或草稿的規則表重算每一份校準案例，列出新舊分數與排序；不寫入任何資料

所有輸出為 JSON 格式（包含錯誤）。流程要依錯誤分支時看 ``reason`` 欄位。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path, PurePosixPath
from typing import Any, Optional

# 不假設工作目錄：同資料夾的模組一律從腳本所在位置找
sys.path.insert(0, str(Path(__file__).resolve().parent))
import history_manager  # noqa: E402
import hw_store  # noqa: E402
import rubric  # noqa: E402
import submission_manager as sm  # noqa: E402
from hw_store import json_error, json_output  # noqa: E402


def load_assignment_or_exit(name: str) -> dict[str, Any]:
    """讀題目；找不到就結束並回報。"""
    item = hw_store.load_assignment(name)
    if item is None:
        json_error(f"找不到題目：{sm.clean_text(name, 60)}", reason="assignment_not_found")
    return item


def read_text_file(path: str) -> str:
    """讀草稿檔；找不到就結束並回報。"""
    source = Path(path).expanduser()
    if not source.is_file():
        json_error(f"找不到檔案：{path}", reason="file_not_found")
    return source.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# rules
# ---------------------------------------------------------------------------

def cmd_rules(args: argparse.Namespace) -> None:
    """合併後的規則清單，給審查者當檢查表用。"""
    item = load_assignment_or_exit(args.assignment)
    resolved = rubric.resolve_assignment(item, hw_store.load_shared_standard())
    target_id: Optional[str] = None
    if args.target:
        record, _ = sm.resolve_target(args.target)
        target_id = record["id"] if record else None
    payload: dict[str, Any] = {
        "assignment": item["name"],
        "rubric_sha256": resolved.fingerprint,
        "shared_missing": resolved.shared_missing,
        **resolved.rubric.to_dict(),
        "prompt": item.get("prompt", ""),
        "shared_prompt": resolved.shared_applied,
        "target": target_id,
    }
    if resolved.rubric.mode == "legacy":
        payload["note"] = "舊格式（沒有規則表）：照題目的 prompt 評分、自己算分，不套用共用標準"
        payload["references"] = []
    else:
        payload["references"] = history_manager.reference_summaries(item["name"], resolved.fingerprint, target_id)
        payload["references_note"] = "參考樣本只用來對齊「同一種問題判輕還是判重」，不是拿來比較誰比較好"
    json_output(payload)


# ---------------------------------------------------------------------------
# lint
# ---------------------------------------------------------------------------

def cmd_lint(args: argparse.Namespace) -> None:
    """檢查規則表的寫法。有問題時 ``ok`` 是 false、``problems`` 逐條列出。"""
    if (args.kind or args.shared_file) and not args.file:
        json_error("--kind 與 --shared-file 只能和 --file 一起用。", reason="invalid_arguments")
    if args.standard:
        shared = hw_store.load_shared_standard()
        if shared is None:
            json_error("還沒有建立共用品質標準。", reason="standard_not_found")
        json_output({"target": "standard", **rubric.lint_standard(shared)})
        return
    if args.assignment:
        item = load_assignment_or_exit(args.assignment)
        json_output({"target": item["name"], **rubric.lint_assignment(item, hw_store.load_shared_standard())})
        return
    text = read_text_file(args.file)
    if args.kind == "standard":
        if args.shared_file:
            json_error("檢查共用標準的草稿時不用 --shared-file。", reason="invalid_arguments")
        json_output({"target": args.file, **rubric.lint_standard(text)})
        return
    shared = read_text_file(args.shared_file) if args.shared_file else hw_store.load_shared_standard()
    json_output({"target": args.file, "shared_source": args.shared_file or ("stored" if shared else None),
                 **rubric.lint_assignment({"prompt": text}, shared)})


# ---------------------------------------------------------------------------
# score
# ---------------------------------------------------------------------------

def read_findings(args: argparse.Namespace) -> dict[str, Any]:
    """讀審查發現（JSON 物件：findings 與 dismissed）。"""
    raw = read_text_file(args.findings_file) if args.findings_file else sys.stdin.read()
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        json_error(f"發現不是合法的 JSON：第 {exc.lineno} 行 {exc.msg}", reason="invalid_findings")
    if isinstance(payload, list):  # 只給清單時當成 findings
        payload = {"findings": payload}
    if not isinstance(payload, dict) or not isinstance(payload.get("findings"), list):
        json_error("發現要是一個 JSON 物件，含 findings 陣列（可再加 dismissed 陣列）。", reason="invalid_findings")
    if not isinstance(payload.get("dismissed", []), list):
        json_error("dismissed 要是陣列。", reason="invalid_findings")
    return payload


def check_locations(root: Path, findings: list[Any]) -> list[str]:
    """每一筆發現的程式碼位置要真的存在：在作業資料夾裡、檔案存在、行號不超過檔案長度。

    審查者寫錯行號、或把別的專案的檔名寫進來時，在這裡擋下，報告才不會指向不存在的程式碼。
    """
    problems = []
    lengths: dict[Path, int] = {}
    for index, finding in enumerate(findings, 1):
        if not isinstance(finding, dict):
            continue
        for item in finding.get("evidence") or []:
            if not isinstance(item, dict) or not isinstance(item.get("file"), str):
                continue  # 格式問題由 rubric.validate_findings 回報
            label = f"第 {index} 筆（{finding.get('rule')}）的 {sm.clean_text(item['file'], 120)}"
            rel = item["file"].strip().replace("\\", "/")
            if not rel or PurePosixPath(rel).is_absolute() or ".." in PurePosixPath(rel).parts:
                problems.append(f"{label}：要寫相對於作業資料夾的路徑")
                continue
            path = (root / rel).resolve()
            if root != path and root not in path.parents:
                problems.append(f"{label}：跑出作業資料夾了")
                continue
            if not path.is_file():
                problems.append(f"{label}：作業裡沒有這個檔")
                continue
            if path not in lengths:
                lengths[path] = len(sm.read_lines(path))
            line = item.get("line")
            if isinstance(line, int) and not isinstance(line, bool) and line > lengths[path]:
                problems.append(f"{label}：第 {line} 行超過檔案長度（只有 {lengths[path]} 行）")
    return problems


def check_dismissed(dismissed: list[Any]) -> list[str]:
    """被推翻的疑點要寫出為什麼被推翻，報告的「已排除的疑點」才有內容。"""
    problems = []
    for index, item in enumerate(dismissed, 1):
        if not isinstance(item, dict):
            problems.append(f"dismissed 第 {index} 筆：要是一個物件")
        elif not str(item.get("reason", "")).strip():
            problems.append(f"dismissed 第 {index} 筆（{item.get('rule')}）：沒有寫被推翻的理由（reason）")
        elif not str(item.get("summary", "")).strip():
            problems.append(f"dismissed 第 {index} 筆（{item.get('rule')}）：沒有寫原本懷疑什麼（summary）")
    return problems


def cmd_score(args: argparse.Namespace) -> None:
    """依審查發現計分；結果存成 last-score.json 給 record 用。"""
    record, root = sm.resolve_target(args.target, create=True)
    assert record is not None
    root = root.resolve()
    item = load_assignment_or_exit(args.assignment)
    resolved = rubric.resolve_assignment(item, hw_store.load_shared_standard())
    if resolved.rubric.mode == "legacy":
        json_error("這一題是舊格式（沒有規則表），分數由審查者照題目的 prompt 自己算，不用 score。",
                   reason="legacy_rubric")
    payload = read_findings(args)
    findings: list[Any] = payload["findings"]
    dismissed: list[Any] = payload.get("dismissed") or []
    problems = rubric.validate_findings(resolved.rubric, findings) + check_locations(root, findings) \
        + check_dismissed(dismissed)
    if problems:
        json_error("有發現對不上規則表或作業內容，沒有計分。", reason="invalid_findings", problems=problems)
    result = rubric.score_findings(resolved.rubric, findings)

    card = {
        "assignment": item["name"],
        "rubric_sha256": resolved.fingerprint,
        "head": sm.current_head(root),
        "scored_at": sm.now_iso(),
        "result": result,
        "dismissed": dismissed,
        "findings": findings,
    }
    if not sm.record_path(record["id"]).exists():
        sm.save_record(record)  # 不是用網址抓的資料夾：先建紀錄，record 時才找得到這份結果
    hw_store.write_json(sm.last_score_path(record["id"]), card)
    json_output({
        "status": "scored",
        "id": record["id"],
        "assignment": item["name"],
        "rubric_sha256": resolved.fingerprint,
        **result,
        "dismissed": dismissed,
        "rubric_problems": resolved.rubric.problems,
        "saved_to": str(sm.last_score_path(record["id"])),
    })


# ---------------------------------------------------------------------------
# calibrate
# ---------------------------------------------------------------------------
#
# 為什麼要有校準回歸：改規則表時，只看規則文字看不出整體分數會往哪裡偏。
# 2026-12-02 的事件就是這樣——會閃退的作業 97 分、扎實的控制組 80 分，排序整個反過來，工具自己發現不了。
# 固定一組案例（同一組發現），每次改規則都重算一次，就看得到新舊分數、排序與「已知沒有嚴重問題的掉了幾分」。

SYNTHETIC_CASES = Path(__file__).resolve().parent.parent / "references" / "calibration-cases.json"
KNOWN_GOOD_MAX_DROP = 5  # 已知沒有嚴重問題的案例，規則改版後最多只能掉這麼多分
CASE_EVIDENCE = [{"file": "calibration-case", "line": 1}]  # 校準案例沒有程式碼，給計分用的佔位位置


def load_case_file(path: Path, source: str) -> tuple[list[dict[str, Any]], list[str]]:
    """讀一個案例檔：``{"cases": [...]}`` 或單一案例物件。讀不懂時回報問題，不中斷。"""
    data = hw_store.read_json(path)
    if isinstance(data, dict) and isinstance(data.get("cases"), list):
        items = data["cases"]
    elif isinstance(data, dict) and "findings" in data:
        items = [data]
    else:
        return [], [f"{path.name}：讀不到案例（要是含 cases 陣列的物件，或單一案例）"]
    cases, problems = [], []
    for index, case in enumerate(items, 1):
        if not isinstance(case, dict) or not isinstance(case.get("findings"), list) \
                or not str(case.get("id", "")).strip() or not str(case.get("assignment", "")).strip():
            problems.append(f"{path.name} 第 {index} 筆：案例要有 id、assignment 與 findings")
            continue
        cases.append({**case, "source": case.get("source") or source, "_file": path.name})
    return cases, problems


def load_calibration_cases() -> tuple[list[dict[str, Any]], list[str]]:
    """合成案例（skill 的 references/）加上真實案例（使用者資料夾的 calibration/，可以沒有）。只讀。"""
    cases, problems = load_case_file(SYNTHETIC_CASES, "synthetic") if SYNTHETIC_CASES.is_file() \
        else ([], ["找不到合成案例檔 references/calibration-cases.json"])
    real_dir = hw_store.calibration_dir()
    for path in sorted(real_dir.glob("*.json")) if real_dir.is_dir() else []:
        found, issues = load_case_file(path, "real")
        cases += found
        problems += issues
    return cases, problems


def case_findings(case: dict[str, Any]) -> list[dict[str, Any]]:
    """把案例的發現（rule／level，可附 note）轉成 score_findings 收得下的格式。

    案例只記規則與輕重，沒有程式碼位置與驗證結論：一律當成已驗證（upheld），位置用佔位值。
    案例自己寫了 verdict（例如 uncertain）或 observed 時照它的。
    """
    findings = []
    for item in case["findings"]:
        if not isinstance(item, dict):
            findings.append(item)  # 交給 validate_findings 回報
            continue
        finding = {"rule": item.get("rule"), "verdict": item.get("verdict", "upheld"),
                   "summary": item.get("note") or f"校準案例 {case['id']}", "evidence": CASE_EVIDENCE}
        for key in ("level", "observed", "disputed_level"):
            if key in item:
                finding[key] = item[key]
        if finding.get("observed"):
            finding.pop("verdict")
        findings.append(finding)
    return findings


def score_case(rubric_obj: Optional[rubric.Rubric], case: dict[str, Any], label: str) -> tuple[Optional[dict[str, Any]], list[str]]:
    """用一份規則表算一個案例；算不出來時回傳（None, 原因）。"""
    if rubric_obj is None:
        return None, [f"{label}：沒有「{case['assignment']}」這一題"]
    if rubric_obj.mode != "rules":
        return None, [f"{label}：「{case['assignment']}」是舊格式（沒有規則表），算不出分數"]
    try:
        return rubric.score_findings(rubric_obj, case_findings(case)), []
    except rubric.RubricError as exc:
        return None, [f"{label}：{problem}" for problem in exc.problems]


def parse_draft_files(values: list[str], assignment: Optional[str]) -> dict[str, str]:
    """``--file`` 的值：``<題目>=<路徑>``，或只給路徑（要搭配 --assignment）。回傳 {題目: 草稿內容}。"""
    drafts: dict[str, str] = {}
    for value in values:
        name, sep, path = value.partition("=")
        if not sep:
            if not assignment:
                json_error("--file 只給路徑時要搭配 --assignment；一次給好幾題的草稿用 --file <題目>=<路徑>。",
                           reason="invalid_arguments")
            name, path = assignment, value
        name = name.strip()
        if not hw_store.ASSIGNMENT_NAME.fullmatch(name):
            json_error(f"題目名稱不合法：{sm.clean_text(name, 60)}", reason="invalid_arguments")
        if name in drafts:
            json_error(f"「{name}」的草稿給了兩次。", reason="invalid_arguments")
        drafts[name] = read_text_file(path.strip())
    return drafts


def calibration_rubrics(names: list[str], drafts: dict[str, str], shared_draft: Optional[str]) \
        -> tuple[dict[str, Optional[rubric.Rubric]], dict[str, Optional[rubric.Rubric]], dict[str, list[str]]]:
    """每一題的現行規則表與草稿規則表（沒給草稿時草稿那一份是 None），以及草稿的寫法問題。"""
    stored_shared = hw_store.load_shared_standard()
    current: dict[str, Optional[rubric.Rubric]] = {}
    draft: dict[str, Optional[rubric.Rubric]] = {}
    problems: dict[str, list[str]] = {}
    drafting = bool(drafts) or shared_draft is not None
    for name in names:
        item = hw_store.load_assignment(name)
        current[name] = rubric.resolve_assignment(item, stored_shared).rubric if item else None
        if not drafting:
            continue
        prompt = drafts.get(name, item.get("prompt") if item else None)
        if prompt is None:
            draft[name] = None
            continue
        use_shared = item.get("use_shared_standard", True) if item else True
        resolved = rubric.resolve_assignment({"prompt": prompt, "use_shared_standard": use_shared},
                                             shared_draft if shared_draft is not None else stored_shared)
        draft[name] = resolved.rubric
        problems[name] = resolved.rubric.problems
    return current, draft, problems


def band_of(case: dict[str, Any]) -> tuple[Optional[dict[str, Any]], bool]:
    """案例的面試官區間，以及能不能拿來比（要使用者核可過、而且有上下限）。"""
    band = case.get("expected_band")
    if not isinstance(band, dict):
        return None, False
    comparable = band.get("approved") is True and isinstance(band.get("low"), int) and isinstance(band.get("high"), int)
    return band, comparable


def cmd_calibrate(args: argparse.Namespace) -> None:
    """校準回歸。不寫入任何資料：只讀案例、題目與共用標準（或草稿），輸出 JSON。"""
    if args.assignment and not hw_store.ASSIGNMENT_NAME.fullmatch(args.assignment):
        json_error(f"題目名稱不合法：{sm.clean_text(args.assignment, 60)}", reason="invalid_arguments")
    drafts = parse_draft_files(args.file or [], args.assignment)
    if args.assignment and any(name != args.assignment for name in drafts):
        json_error("--assignment 只算一題時，--file 只能給那一題的草稿。", reason="invalid_arguments")
    shared_draft = read_text_file(args.shared_file) if args.shared_file else None
    drafting = bool(drafts) or shared_draft is not None

    cases, problems = load_calibration_cases()
    if args.assignment:
        cases = [case for case in cases if case["assignment"] == args.assignment]
    if not cases:
        json_error("沒有可以算的校準案例。", reason="no_cases", problems=problems)
    seen: dict[str, int] = {}
    for case in cases:
        seen[case["id"]] = seen.get(case["id"], 0) + 1
    problems += [f"案例編號 {case_id} 重複了 {count} 次" for case_id, count in seen.items() if count > 1]

    names = list(dict.fromkeys(case["assignment"] for case in cases))
    current, draft, draft_problems = calibration_rubrics(names, drafts, shared_draft)

    rows = []
    warnings: list[str] = []
    for case in cases:
        name = case["assignment"]
        now, now_issues = score_case(current[name], case, "現行規則表")
        new_result, new_issues = (score_case(draft[name], case, "草稿") if drafting else (now, now_issues))
        recorded = case.get("recorded_score") if isinstance(case.get("recorded_score"), int) else None
        if drafting:
            old, old_from = (now["score"], "current") if now else (recorded, "recorded")
        else:
            old, old_from = recorded, "recorded"
        new = new_result["score"] if new_result else None
        band, comparable = band_of(case)
        row: dict[str, Any] = {
            "id": case["id"], "name": case.get("name", ""), "assignment": name, "source": case["source"],
            "known_good": case.get("known_good") is True, "known_severe": case.get("known_severe") is True,
            "recorded": recorded, "current": now["score"] if now else None,
            "draft": (new_result["score"] if new_result else None) if drafting else None,
            "old": old, "old_from": old_from, "new": new,
            "delta": (new - old) if new is not None and old is not None else None,
            "expected_band": band,
            "out_of_band": bool(comparable and new is not None and not band["low"] <= new <= band["high"]),
            "hits": rubric.rule_hits(new_result["items"]) if new_result else [],
            "cap": new_result["cap"] if new_result else None,
            "unscored_severe": case.get("unscored_severe") or [],
            "problems": new_issues,
        }
        if drafting and now is None:
            row["old_note"] = f"現行規則表算不出來，舊分數用登記時的（{'；'.join(now_issues)}）"
        rows.append(row)
        label = f"{case['id']}（{case.get('name', '')}）"
        if new is None:
            warnings.append(f"{label}算不出新分數：{'；'.join(row['problems'])}")
        if row["known_good"] and row["delta"] is not None and -row["delta"] > KNOWN_GOOD_MAX_DROP:
            warnings.append(f"{label}已知沒有嚴重問題，卻掉了 {-row['delta']} 分（上限 {KNOWN_GOOD_MAX_DROP} 分）")
        if row["out_of_band"]:
            warnings.append(f"{label}{new} 分，落在核可的區間 {band['low']}–{band['high']} 之外")

    good_scores = [row["new"] for row in rows if row["known_good"] and row["new"] is not None]
    if good_scores:
        floor = min(good_scores)
        for row in rows:
            if row["known_severe"] and row["new"] is not None and row["new"] >= floor:
                warnings.append(f"{row['id']}（{row['name']}）已知有嚴重問題，{row['new']} 分卻沒有低於"
                                f"已知沒有嚴重問題的案例（最低 {floor} 分）")

    scored = sorted((row for row in rows if row["new"] is not None), key=lambda row: (-row["new"], row["id"]))
    ranking = []
    for index, row in enumerate(scored):
        rank = ranking[-1]["rank"] if ranking and ranking[-1]["new"] == row["new"] else index + 1
        ranking.append({"rank": rank, "id": row["id"], "name": row["name"], "assignment": row["assignment"],
                        "new": row["new"], "old": row["old"], "known_good": row["known_good"],
                        "known_severe": row["known_severe"]})

    json_output({
        "status": "calibrated",
        "mode": "draft" if drafting else "current",
        "compares": ("舊＝現行規則表（算不出來時用登記時的分數）；新＝草稿" if drafting
                     else "舊＝登記時的分數；新＝現行規則表"),
        "writes": "none",
        "drafts": (["shared-standard"] if shared_draft is not None else []) + sorted(drafts),
        "draft_problems": {name: items for name, items in draft_problems.items() if items},
        "case_count": len(rows),
        "sources": {source: sum(1 for row in rows if row["source"] == source)
                    for source in sorted({row["source"] for row in rows})},
        "cases": rows,
        "ranking": ranking,
        "warnings": warnings,
        "problems": problems,
    })


# ---------------------------------------------------------------------------
# 進入點
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    """建立命令列參數。"""
    parser = argparse.ArgumentParser(description="規則表格式的審查：規則清單、寫法檢查、計分")
    subparsers = parser.add_subparsers(dest="command", required=True)

    rules = subparsers.add_parser("rules", help="合併後的規則清單（審查用的檢查表）")
    rules.add_argument("--assignment", required=True, help="題目名稱")
    rules.add_argument("--target", help="正在評的作業（id 或資料夾）；參考樣本會排除它自己")

    lint = subparsers.add_parser("lint", help="檢查規則表的寫法")
    which = lint.add_mutually_exclusive_group(required=True)
    which.add_argument("--assignment", help="檢查已存的題目")
    which.add_argument("--standard", action="store_true", help="檢查已存的共用品質標準")
    which.add_argument("--file", help="檢查還沒存的草稿檔")
    lint.add_argument("--kind", choices=["standard", "assignment"],
                      help="--file 是共用標準還是題目（預設題目）")
    lint.add_argument("--shared-file", help="題目草稿要搭配的共用標準草稿（預設用已存的共用標準）")

    score = subparsers.add_parser("score", help="依審查發現計分")
    score.add_argument("--target", required=True, help="作業 id，或作業資料夾的路徑")
    score.add_argument("--assignment", required=True, help="題目名稱")
    source = score.add_mutually_exclusive_group(required=True)
    source.add_argument("--findings", choices=["-"], help="使用 - 從 stdin 讀發現（JSON）")
    source.add_argument("--findings-file", help="從檔案讀發現（JSON）")

    calibrate = subparsers.add_parser("calibrate", help="校準回歸：重算校準案例的分數與排序（不寫入任何資料）")
    calibrate.add_argument("--assignment", help="只算這一題的案例")
    calibrate.add_argument("--file", action="append",
                           help="題目草稿：<題目>=<路徑>（可以給好幾次）；搭配 --assignment 時可以只給路徑")
    calibrate.add_argument("--shared-file", help="共用標準的草稿（預設用已存的共用標準）")
    return parser


def main() -> None:
    """主程式進入點。"""
    args = build_parser().parse_args()
    commands = {"rules": cmd_rules, "lint": cmd_lint, "score": cmd_score, "calibrate": cmd_calibrate}
    commands[args.command](args)


if __name__ == "__main__":
    main()
