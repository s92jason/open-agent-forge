#!/usr/bin/env python3
"""
history_manager.py
==================
審核過的作業：標記狀態、清理、歷史分析、參考樣本重評。

CLI 介面：
  python3 history_manager.py mark <id> <pending|interview|hired|rejected>
                                                    # 標記狀態（待決定／面試／錄取／未錄取）
  python3 history_manager.py cleanup                # 只列建議：建議刪、留作參考、提醒去標記
  python3 history_manager.py cleanup --apply <id> [<id> …] [--include-reference]
                                                    # 清掉列出的那幾份（沒有「全部」的選項）
  python3 history_manager.py insights [--assignment <題目>]
                                                    # 分數分布、常被扣的規則、AI 使用跡象趨勢、各版標準
  python3 history_manager.py drift [--assignment <題目>]
                                                    # 參考樣本是不是用舊標準評的、過去重評的結果

清理（``cleanup --apply``）對每一份依序做：
  1. 刪作業資料夾 —— 只在它位於設定的作業資料夾（workspace_dir）底下、不是 workspace_dir 本身、
     不是捷徑、也沒有別的紀錄用到時才刪；不符合就不刪資料夾並說明（紀錄照樣清）
  2. 設定要留成績卡（keep_scorecard）而且評過分時，寫一張去掉身分的成績卡到 ``scorecards/``
  3. 刪掉 ``submissions/<id>/``（紀錄、報告、網址都在裡面）
狀態是面試或錄取的（參考樣本）要另外加 ``--include-reference`` 才會清。

成績卡只有這些欄位：題目、評分標準指紋、評分月份、分數、各面向扣分、命中的規則與輕重、
AI 使用跡象等級、狀態、程式碼指紋。不留網址、主機、資料夾路徑、id、commit、報告文字、精確時間。

歷史分析只描述現況：每一項都帶樣本數 ``n``，不推論「哪條規則最能分辨錄取與否」——
每題只有十幾份時這種數字沒有統計意義。

所有輸出為 JSON 格式（包含錯誤）。
"""
from __future__ import annotations

import argparse
import os
import shutil
import stat
import statistics
import sys
import uuid
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

# 不假設工作目錄：同資料夾的模組一律從腳本所在位置找
sys.path.insert(0, str(Path(__file__).resolve().parent))
import hw_store  # noqa: E402
import rubric  # noqa: E402
import submission_manager as sm  # noqa: E402
from hw_store import json_error, json_output  # noqa: E402

REFERENCE_STATUSES: tuple[str, ...] = ("interview", "hired")
STATUS_LABELS = {"pending": "待決定", "interview": "面試", "hired": "錄取", "rejected": "未錄取"}
SCORE_BUCKETS: tuple[tuple[int, int], ...] = ((90, 100), (80, 89), (70, 79), (60, 69), (0, 59))
MAX_REFERENCES = 3
TOP_RULES = 5

# 成績卡的欄位（白名單）：多一個欄位都可能洩漏身分，所以用列舉而不是「去掉哪些」
SCORECARD_FIELDS: tuple[str, ...] = (
    "assignment", "rubric_sha256", "graded_month", "score", "by_dimension", "rules",
    "ai_level", "status", "code_fingerprints",
)


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def now() -> datetime:
    """現在時間（含時區）。測試會換掉它。"""
    return datetime.now().astimezone()


def parse_time(value: Any) -> Optional[datetime]:
    """讀紀錄裡的時間；沒有時區的當成本機時間。"""
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.astimezone()


def days_since(value: Any) -> Optional[int]:
    """到現在過了幾天（無條件捨去）。"""
    moment = parse_time(value)
    return None if moment is None else max(int((now() - moment).total_seconds() // 86400), 0)


def latest(*values: Any) -> Optional[str]:
    """幾個時間裡最晚的那個。"""
    moments = [(parse_time(value), value) for value in values]
    moments = [(moment, value) for moment, value in moments if moment is not None]
    return max(moments)[1] if moments else None


def short(fingerprint: Optional[str]) -> Optional[str]:
    """評分標準指紋的前 12 碼，給人看用。"""
    return fingerprint[:12] if fingerprint else None


# ---------------------------------------------------------------------------
# 參考樣本與成績卡
# ---------------------------------------------------------------------------

def reference_records(assignment: str, exclude_id: Optional[str] = None) -> list[dict[str, Any]]:
    """參考樣本：狀態是面試或錄取、有這一題的評分、資料夾還在的作業。"""
    samples = []
    for record in sm.all_records():
        if record["id"] == exclude_id or sm.record_status(record) not in REFERENCE_STATUSES:
            continue
        if sm.last_grade(record, assignment) is None:
            continue
        if not record.get("path") or not Path(record["path"]).is_dir():
            continue
        samples.append(record)
    return samples


def reference_summaries(assignment: str, current_fingerprint: str,
                        exclude_id: Optional[str] = None) -> list[dict[str, Any]]:
    """給審查者對齊輕重用的參考樣本摘要（最多 3 份）：分數、命中的規則與輕重、是不是同一版標準。

    不給 id 與原始碼：用途是「同一種問題判輕還是判重要前後一致」，不是拿來比較誰比較好。
    只取有規則命中紀錄的（舊格式的評分沒有可以對齊的東西）。
    """
    candidates = []
    for record in reference_records(assignment, exclude_id):
        grade = sm.last_grade(record, assignment)
        if grade is None or grade.get("rules") is None:
            continue
        candidates.append((grade.get("rubric_sha256") == current_fingerprint, str(grade.get("graded_at", "")),
                           record, grade))
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    summaries = []
    for index, (same, _, record, grade) in enumerate(candidates[:MAX_REFERENCES], 1):
        summaries.append({
            "label": f"參考樣本 {index}",
            "status": sm.record_status(record),
            "score": grade.get("score"),
            "graded_month": str(grade.get("graded_at", ""))[:7] or None,
            "same_rubric": same,
            "rules": grade.get("rules"),
        })
    return summaries


def build_scorecard(record: dict[str, Any]) -> Optional[dict[str, Any]]:
    """去掉身分的成績卡；沒評過分時回傳 None。只輸出 :data:`SCORECARD_FIELDS` 裡的欄位。"""
    grade = sm.last_grade(record)
    if grade is None:
        return None
    card = {
        "assignment": grade.get("assignment"),
        "rubric_sha256": grade.get("rubric_sha256"),
        "graded_month": str(grade.get("graded_at", ""))[:7] or None,
        "score": grade.get("score"),
        "by_dimension": grade.get("by_dimension"),   # 舊格式的評分沒有，存 None
        "rules": grade.get("rules"),
        "ai_level": grade.get("ai_level"),
        "status": sm.record_status(record),
        "code_fingerprints": list((record.get("code_fingerprints") or {}).get("files") or []),
    }
    return {key: card[key] for key in SCORECARD_FIELDS}


# ---------------------------------------------------------------------------
# mark
# ---------------------------------------------------------------------------

def cmd_mark(args: argparse.Namespace) -> None:
    """標記一份作業的狀態。"""
    record = sm.load_record(args.id)
    if record is None:
        json_error(f"找不到作業：{sm.clean_text(args.id, 80)}（用 submission_manager.py list 看有哪些）",
                   reason="not_found")
    previous = sm.record_status(record)
    record["status"] = args.status
    record["status_updated_at"] = sm.now_iso()
    sm.save_record(record)
    json_output({"status": "marked", "id": record["id"], "previous": previous, "current": args.status,
                 "label": STATUS_LABELS[args.status]})


# ---------------------------------------------------------------------------
# cleanup
# ---------------------------------------------------------------------------

def deletable_folder(record: dict[str, Any], workspace: Optional[str],
                     records: list[dict[str, Any]]) -> tuple[Optional[Path], str]:
    """這份作業的資料夾能不能刪；回傳（要刪的資料夾或 None, 說明）。

    刪資料夾不可復原，所以條件寫死、逐條檢查：在設定的作業資料夾底下、不是作業資料夾本身、
    不是捷徑、而且沒有別的紀錄用到（包含上下層）。
    """
    raw = record.get("path")
    if not raw:
        return None, "紀錄裡沒有作業資料夾"
    folder = Path(raw)
    if not folder.exists():
        return None, "作業資料夾已經不在了"
    if not workspace:
        return None, "還沒設定作業資料夾（workspace），不刪任何資料夾"
    if folder.is_symlink():
        return None, "作業資料夾是捷徑（symlink），不刪"
    resolved, root = folder.resolve(), Path(workspace).resolve()
    if resolved == root or root not in resolved.parents:
        return None, f"不在設定的作業資料夾（{root}）底下，不刪；要刪請自己動手"
    for other in records:
        if other["id"] == record["id"] or not other.get("path"):
            continue
        other_path = Path(other["path"]).resolve()
        if other_path == resolved or resolved in other_path.parents or other_path in resolved.parents:
            return None, f"作業 {other['id']} 也用到這個資料夾，不刪"
    return resolved, "會刪除"


def report_count(record: dict[str, Any]) -> int:
    """這份作業存了幾份報告。"""
    reports = sm.record_path(record["id"]).parent / "reports"
    return len(list(reports.glob("*.md"))) if reports.is_dir() else 0


def describe(record: dict[str, Any], workspace: Optional[str], records: list[dict[str, Any]],
             reason: str) -> dict[str, Any]:
    """清理建議的一筆：是誰、為什麼、會刪掉什麼。"""
    grade = sm.last_grade(record)
    folder, folder_note = deletable_folder(record, workspace, records)
    return {
        "id": record["id"],
        "assignment": record.get("assignment"),
        "status": sm.record_status(record),
        "status_label": STATUS_LABELS[sm.record_status(record)],
        "score": grade.get("score") if grade else None,
        "graded_at": grade.get("graded_at") if grade else None,
        "reason": reason,
        "folder": record.get("path"),
        "folder_will_be_deleted": folder is not None,
        "folder_note": folder_note,
        "reports": report_count(record),
        "record_dir": str(sm.record_path(record["id"]).parent),
    }


def cleanup_suggestions() -> dict[str, Any]:
    """依設定把每一份作業分到「建議刪」「留作參考」「提醒去標記」（或都不是）。"""
    settings = hw_store.history_settings()
    workspace = hw_store.load_config().get("workspace_dir")
    records = sm.all_records()
    suggest_delete, keep, remind = [], [], []
    threshold = int(settings["cleanup_score_threshold"])
    pending_days = int(settings["pending_days"])
    rejected_days = int(settings["rejected_retention_days"])
    for record in records:
        status = sm.record_status(record)
        grade = sm.last_grade(record)
        if status in REFERENCE_STATUSES:
            keep.append(describe(record, workspace, records,
                                 f"{STATUS_LABELS[status]}：留作參考樣本（之後換標準時拿來比）"))
            continue
        if status == "rejected":
            since = days_since(record.get("status_updated_at")) or 0
            if since >= rejected_days:
                keep_days = f"（設定保留 {rejected_days} 天，已過 {since} 天）" if rejected_days else ""
                suggest_delete.append(describe(record, workspace, records, f"未錄取{keep_days}"))
            continue
        # 待決定
        if grade is None:
            idle = days_since(latest(record.get("status_updated_at"), record.get("fetched_at"),
                                     record.get("created_at")))
            if idle is not None and idle >= pending_days:
                remind.append(describe(record, workspace, records, f"抓下來 {idle} 天還沒評分"))
            continue
        graded_days = days_since(grade.get("graded_at"))
        score = grade.get("score")
        if (isinstance(score, int) and score < threshold and graded_days is not None
                and graded_days >= pending_days):
            suggest_delete.append(describe(
                record, workspace, records,
                f"待決定，{score} 分低於 {threshold} 分，評完已 {graded_days} 天"))
            continue
        idle = days_since(latest(record.get("status_updated_at"), grade.get("graded_at")))
        if idle is not None and idle >= pending_days:
            remind.append(describe(record, workspace, records, f"待決定已 {idle} 天，記得標記結果"))
    return {
        "settings": settings,
        "workspace_dir": workspace,
        "suggest_delete": suggest_delete,
        "keep_as_reference": keep,
        "remind_to_mark": remind,
    }


def _force_writable(func: Callable[..., Any], path: str, _: Any) -> None:
    """rmtree 遇到唯讀檔（git 的 pack 檔）時改權限再試一次。"""
    os.chmod(path, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
    func(path)


def remove_tree(path: Path) -> None:
    """刪掉整個資料夾。"""
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_force_writable)
    else:  # pragma: no cover - 舊版 Python
        shutil.rmtree(path, onerror=_force_writable)


def write_scorecard(card: dict[str, Any]) -> Path:
    """存一張成績卡；檔名是隨機的，不帶任何身分。"""
    path = hw_store.scorecards_dir() / f"{uuid.uuid4().hex}.json"
    hw_store.write_json(path, card)
    return path


def apply_cleanup(ids: list[str], include_reference: bool) -> dict[str, Any]:
    """清掉列出的那幾份作業。每一份各自成敗，一份失敗不影響其他份。"""
    settings = hw_store.history_settings()
    workspace = hw_store.load_config().get("workspace_dir")
    results = []
    for submission_id in dict.fromkeys(ids):
        record = sm.load_record(submission_id)
        if record is None:
            results.append({"id": submission_id, "done": False, "note": "找不到這份作業"})
            continue
        status = sm.record_status(record)
        if status in REFERENCE_STATUSES and not include_reference:
            results.append({"id": submission_id, "done": False,
                            "note": f"狀態是{STATUS_LABELS[status]}（參考樣本），要清請加 --include-reference"})
            continue
        records = sm.all_records()
        folder, folder_note = deletable_folder(record, workspace, records)
        entry: dict[str, Any] = {"id": submission_id, "folder": record.get("path"),
                                 "folder_deleted": False, "folder_note": folder_note,
                                 "scorecard_saved": False, "record_deleted": False}
        if folder is not None:
            try:
                remove_tree(folder)
            except OSError as exc:
                entry.update({"done": False, "folder_note": f"刪資料夾失敗，紀錄先留著：{exc.strerror or exc}"})
                results.append(entry)
                continue
            entry.update({"folder_deleted": True, "folder_note": "已刪除"})
        card = build_scorecard(record) if settings["keep_scorecard"] else None
        if card is not None:
            write_scorecard(card)
            entry["scorecard_saved"] = True
        try:
            remove_tree(sm.record_path(submission_id).parent)
        except OSError as exc:
            entry.update({"done": False, "record_note": f"刪紀錄失敗：{exc.strerror or exc}"})
            results.append(entry)
            continue
        entry.update({"record_deleted": True, "done": True})
        results.append(entry)
    return {"status": "applied", "results": results,
            "done": sum(1 for item in results if item.get("done")),
            "skipped": sum(1 for item in results if not item.get("done"))}


def cmd_cleanup(args: argparse.Namespace) -> None:
    """只列建議；加上 --apply 才清掉指定的那幾份。"""
    if args.include_reference and not args.apply:
        json_error("--include-reference 只能和 --apply 一起用。", reason="invalid_arguments")
    if args.apply:
        json_output(apply_cleanup(args.apply, args.include_reference))
    else:
        json_output(cleanup_suggestions())


# ---------------------------------------------------------------------------
# insights
# ---------------------------------------------------------------------------

def collect_points(assignment: Optional[str]) -> list[dict[str, Any]]:
    """歷史分析的資料點：每份紀錄的最後一次評分，加上每一張成績卡。"""
    points = []
    for record in sm.all_records():
        grade = sm.last_grade(record)
        if grade is None or (assignment and grade.get("assignment") != assignment):
            continue
        points.append({
            "source": "record", "assignment": grade.get("assignment"), "score": grade.get("score"),
            "status": sm.record_status(record), "ai_level": grade.get("ai_level"),
            "rules": grade.get("rules"), "rubric_sha256": grade.get("rubric_sha256"),
            "month": str(grade.get("graded_at", ""))[:7] or None,
        })
    for card in hw_store.load_scorecards():
        if assignment and card.get("assignment") != assignment:
            continue
        points.append({
            "source": "scorecard", "assignment": card.get("assignment"), "score": card.get("score"),
            "status": card.get("status") or "pending", "ai_level": card.get("ai_level"),
            "rules": card.get("rules"), "rubric_sha256": card.get("rubric_sha256"),
            "month": card.get("graded_month"),
        })
    return points


def score_stats(points: list[dict[str, Any]]) -> dict[str, Any]:
    """分數分布：最低、中位數、最高、分段。"""
    scores = [point["score"] for point in points if isinstance(point.get("score"), int)]
    if not scores:
        return {"n": 0}
    return {
        "n": len(scores),
        "min": min(scores),
        "median": statistics.median(scores),
        "max": max(scores),
        "buckets": [{"range": f"{low}–{high}", "n": sum(1 for s in scores if low <= s <= high)}
                    for low, high in SCORE_BUCKETS],
    }


def rule_stats(points: list[dict[str, Any]], current: Optional[rubric.Rubric]) -> dict[str, Any]:
    """規則的命中情形。只看有規則紀錄的評分（舊格式的沒有）。"""
    with_rules = [point for point in points if isinstance(point.get("rules"), list)]
    n = len(with_rules)
    if not n:
        return {"n": 0, "note": "還沒有用規則表評過的作業，算不出規則的命中情形"}
    hits: Counter[str] = Counter()
    deducted: Counter[str] = Counter()
    for point in with_rules:
        seen = {item["rule"] for item in point["rules"]}
        hits.update(seen)
        deducted.update({item["rule"] for item in point["rules"] if item.get("points", 0) < 0})
    titles = {rule.id: rule.title for rule in current.rules.values()} if current else {}
    result: dict[str, Any] = {
        "n": n,
        "most_deducted": [{"rule": rule, "title": titles.get(rule), "count": count}
                          for rule, count in deducted.most_common(TOP_RULES)],
        "always_hit": [{"rule": rule, "title": titles.get(rule)} for rule, count in sorted(hits.items())
                       if count == n],
    }
    if current is not None:
        result["never_hit"] = [{"rule": rule.id, "title": rule.title} for rule in current.rules.values()
                               if rule.kind != "note" and rule.id not in hits]
    return result


def ai_stats(points: list[dict[str, Any]]) -> dict[str, Any]:
    """AI 使用跡象各等級的份數，以及每月的趨勢。"""
    with_level = [point for point in points if point.get("ai_level")]
    by_month: dict[str, Counter[str]] = {}
    for point in with_level:
        by_month.setdefault(point.get("month") or "未知", Counter())[point["ai_level"]] += 1
    return {
        "n": len(with_level),
        "counts": dict(Counter(point["ai_level"] for point in with_level)),
        "by_month": [{"month": month, "n": sum(counter.values()), "counts": dict(counter)}
                     for month, counter in sorted(by_month.items())],
    }


def rubric_versions(points: list[dict[str, Any]], current_fingerprint: Optional[str]) -> list[dict[str, Any]]:
    """評分標準各版本的份數與平均分。"""
    groups: dict[Optional[str], list[int]] = {}
    for point in points:
        if isinstance(point.get("score"), int):
            groups.setdefault(point.get("rubric_sha256"), []).append(point["score"])
    return [{"rubric_sha256": short(fingerprint), "n": len(scores),
             "mean_score": round(statistics.mean(scores), 1), "current": fingerprint == current_fingerprint}
            for fingerprint, scores in sorted(groups.items(), key=lambda item: -len(item[1]))]


def cmd_insights(args: argparse.Namespace) -> None:
    """歷史分析：只描述現況，每一項都帶樣本數。"""
    points = collect_points(args.assignment)
    shared = hw_store.load_shared_standard()
    names = sorted({str(point["assignment"]) for point in points if point.get("assignment")})
    assignments = []
    for name in names:
        group = [point for point in points if point.get("assignment") == name]
        item = hw_store.load_assignment(name)
        resolved = rubric.resolve_assignment(item, shared) if item else None
        current = resolved.rubric if resolved and resolved.rubric.mode == "rules" else None
        assignments.append({
            "assignment": name,
            "n": len(group),
            "sources": dict(Counter(point["source"] for point in group)),
            "scores": score_stats(group),
            "status": {"n": len(group), "counts": dict(Counter(point["status"] for point in group))},
            "rules": rule_stats(group, current),
            "ai_levels": ai_stats(group),
            "rubric_versions": rubric_versions(group, resolved.fingerprint if resolved else None),
        })
    json_output({
        "n": len(points),
        "assignments": assignments,
        "note": "數字只描述現況、每一項都附樣本數 n；樣本少時不要推論因果（例如哪條規則能分辨錄取與否）。",
    })


# ---------------------------------------------------------------------------
# drift
# ---------------------------------------------------------------------------

def cmd_drift(args: argparse.Namespace) -> None:
    """參考樣本是不是用舊標準評的，以及過去重評的結果。"""
    shared = hw_store.load_shared_standard()
    names = [args.assignment] if args.assignment else sorted(
        {str(record.get("assignment")) for record in sm.all_records() if record.get("assignment")})
    alert_points = int(hw_store.history_settings()["drift_alert_points"])
    result = []
    for name in names:
        item = hw_store.load_assignment(name)
        if item is None:
            if args.assignment:
                json_error(f"找不到題目：{sm.clean_text(name, 60)}", reason="assignment_not_found")
            continue
        current = rubric.resolve_assignment(item, shared).fingerprint
        samples = []
        for record in reference_records(name):
            grade = sm.last_grade(record, name)
            assert grade is not None
            checks = [check for check in record.get("drift_checks") or [] if check.get("assignment") == name]
            stale = grade.get("rubric_sha256") != current
            checked_now = any(check.get("rubric_sha256") == current for check in checks)
            samples.append({
                "id": record["id"],
                "status": sm.record_status(record),
                "score": grade.get("score"),
                "graded_at": grade.get("graded_at"),
                "graded_rubric": short(grade.get("rubric_sha256")),
                "stale": stale,
                "checked_with_current": checked_now,
                "needs_recheck": stale and not checked_now,
                "drift_checks": [
                    {key: check.get(key) for key in ("checked_at", "previous_score", "score", "delta", "alert",
                                                      "rules_added", "rules_removed", "level_changed")}
                    | {"rubric": short(check.get("rubric_sha256"))}
                    for check in checks[-3:]
                ],
            })
        result.append({
            "assignment": name,
            "current_rubric": short(current),
            "reference_count": len(samples),
            "stale_count": sum(1 for sample in samples if sample["stale"]),
            "needs_recheck_count": sum(1 for sample in samples if sample["needs_recheck"]),
            "samples": samples,
        })
    json_output({"drift_alert_points": alert_points, "assignments": result})


# ---------------------------------------------------------------------------
# 進入點
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    """建立命令列參數。"""
    parser = argparse.ArgumentParser(description="審核過的作業：狀態、清理、歷史分析、參考樣本重評")
    subparsers = parser.add_subparsers(dest="command", required=True)

    mark = subparsers.add_parser("mark", help="標記作業的狀態")
    mark.add_argument("id", help="作業 id（submission_manager.py list 看得到）")
    mark.add_argument("status", choices=sm.STATUSES,
                      help="pending 待決定、interview 面試、hired 錄取、rejected 未錄取")

    cleanup = subparsers.add_parser("cleanup", help="列出清理建議；加 --apply 才真的清")
    cleanup.add_argument("--apply", nargs="+", metavar="ID", help="要清掉的作業 id（逐一列出，沒有全部的選項）")
    cleanup.add_argument("--include-reference", action="store_true",
                         help="允許清掉狀態是面試或錄取的作業（參考樣本）")

    insights = subparsers.add_parser("insights", help="歷史分析（每一項都帶樣本數）")
    insights.add_argument("--assignment", help="只看這一題")

    drift = subparsers.add_parser("drift", help="參考樣本是不是用舊標準評的、過去重評的結果")
    drift.add_argument("--assignment", help="只看這一題")
    return parser


def main() -> None:
    """主程式進入點。"""
    args = build_parser().parse_args()
    commands = {
        "mark": cmd_mark,
        "cleanup": cmd_cleanup,
        "insights": cmd_insights,
        "drift": cmd_drift,
    }
    commands[args.command](args)


if __name__ == "__main__":
    main()
