#!/usr/bin/env python3
"""
rubric.py
=========
評分規則表：從評分標準（Markdown）的表格讀出規則，並依審查發現算出分數。

評分標準分兩層，都是 Markdown：
  - 共用品質標準 —— 所有題目共用（協程、錯誤處理、型別安全…），改一次全部生效
  - 題目的 prompt —— 這一題專屬的需求與規則

規則寫在表格裡，表頭要有「編號、規則、分數」三欄（「說明」可有可無）::

    | 編號 | 規則 | 分數 | 說明 |
    |---|---|---|---|
    | ARCH-1 | ViewModel 直接建立 Repository 具體實作 | -15 | 預設參數也算 |
    | ARCH-2 | 多個元件各自建立 Repository | -10 / -15 | 重：造成共享狀態不一致 |
    | ARCH-3 | 空的 domain package | 0 | 只列入可以改進的地方 |
    | BONUS-1 | Offline-first | +5 | 要有程式碼證據 |
    | KT-9 | （這一題不適用） | 停用 | |

分數欄：負數是扣分、正數是加分、0 是只提不扣；``-10 / -15`` 是輕、重兩級；
``停用`` 是在題目裡拿掉共用標準的那一條。規則所屬的面向 = 表格上方最近的標題。
題目裡的規則與共用標準同編號時，以題目的為準。規則文字裡要用 ``|`` 時寫成 ``\\|``。

計分參數與分數判讀也用表格::

    | 計分項目 | 值 |          | 分數 | 評價 |
    |---|---|                 |---|---|
    | 底分 | 80 |              | 90–100 | 明確達到 Senior |
    | 加分上限 | 20 |

分數 = 底分 + min(加分合計, 加分上限) − 扣分合計，再套「分數上限」，最後限制在 0～100。
同一條規則只算一次（有輕有重時取重的），所以同一個根因不會重複扣分。
沒寫計分參數時底分 100、加分上限 0，也就是純扣分制。

分數上限表讓嚴重後果（閃退、資料遺失、必要功能不能用）不會被加分抵掉::

    | 規則 | 輕重 | 上限 |
    |---|---|---|
    | CRASH-1 | 重 | 79 |
    | PERF-5 | — | 79 |

成立的發現（upheld，或面試官實測的 observed）命中其中一列時，分數最多是那一列的上限；
「輕重」寫「重」「輕」只在那一級成立時算，寫「—」不分輕重。uncertain 不觸發。
共用標準與題目都可以有這張表，同規則同輕重以題目為準。為什麼看後果列表、不看扣分大小：
和可靠性無關的大扣分（例如少數檔案是 Java）不該被封頂，該封頂的是使用者會遇到的嚴重後果。

為什麼由程式加總而不是讓模型算：模型每次算出來的數字會飄，而且會不自覺地「湊」一個看起來合理的總分；
規則與分數固定、加總交給程式，同一組發現永遠得到同一個分數。

題目的 prompt 裡沒有任何規則表時是「舊格式」（legacy）：整份照舊交給審查者自己算分，本模組不介入，
也不套用共用標準（舊格式的題目自己已經把品質標準寫在裡面，再套一次會重複扣分）。

本模組只處理文字與數字，不讀寫任何檔案；讀題目、存結果由呼叫的腳本負責。
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, Optional, Sequence

RULE_ID = re.compile(r"[A-Z][A-Z0-9]{0,11}-\d{1,3}")
# 說明欄裡提到的規則編號（前後不能黏著英數字，免得把 UTF-8、SHA-256 這類字當成編號）
RULE_MENTION = re.compile(r"(?<![A-Za-z0-9])([A-Z][A-Z0-9]{0,11})-(\d{1,3})(?![0-9])")
SIGNED_POINTS = re.compile(r"[+-]\d{1,3}|0")
SCORE_RANGE = re.compile(r"(\d{1,3})\s*[–—\-~～]\s*(\d{1,3})")
SEPARATOR_CELL = re.compile(r":?-+:?")
HEADING = re.compile(r"\s{0,3}#{1,6}(\s|$)")
FENCE = re.compile(r"\s{0,3}(```|~~~)")

DEFAULT_BASE = 100
DEFAULT_BONUS_CAP = 0
LEVELS: tuple[str, ...] = ("light", "heavy")
VERDICTS: tuple[str, ...] = ("upheld", "uncertain")
PARAM_KEYS = {"底分": "base", "加分上限": "bonus_cap"}
# 報告裡怎麼稱呼兩級：扣分是輕／重，加分是一般／顯著
LEVEL_TEXT = {
    "deduct": {"light": "（輕）", "heavy": "（重）"},
    "bonus": {"light": "（一般）", "heavy": "（顯著）"},
}
# 分數上限表「輕重」欄的寫法；None 代表不分輕重
CAP_LEVELS = {"重": "heavy", "輕": "light", "—": None, "-": None, "": None, "不分": None}
# 規則條件不能寫成執行結果（本工具不執行候選人的程式）；說明欄出現這些字時提醒
EXECUTION_WORDS: tuple[str, ...] = ("執行時", "實際執行", "實際跑", "跑起來", "跑過", "執行結果", "通過")
# 共用標準的規則數量上限：每一條都要逐條下結論，太多會拖慢審查、判定也會不一致
SHARED_RULE_LIMIT = 70


class RubricError(ValueError):
    """審查發現對不上規則表，無法計分。``problems`` 逐條列出原因。"""

    def __init__(self, problems: Sequence[str]) -> None:
        super().__init__("；".join(problems))
        self.problems = list(problems)


@dataclass(frozen=True)
class Rule:
    """一條評分規則。

    kind：``deduct`` 扣分、``bonus`` 加分、``note`` 只提不扣。
    light／heavy 存的是絕對值；只有一個分數時 heavy 是 None。
    """

    id: str
    title: str
    dimension: str
    kind: str
    light: int
    heavy: Optional[int]
    detail: str
    source: str

    def points(self, level: Optional[str]) -> int:
        """這條規則在指定輕重下對分數的影響（扣分為負、加分為正）。"""
        amount = self.heavy if (level == "heavy" and self.heavy is not None) else self.light
        return -amount if self.kind == "deduct" else amount if self.kind == "bonus" else 0

    def points_label(self) -> str:
        """給人看的分數寫法，例如 ``-10 / -15``。"""
        if self.kind == "note":
            return "0"
        sign = "-" if self.kind == "deduct" else "+"
        if self.heavy is None:
            return f"{sign}{self.light}"
        return f"{sign}{self.light} / {sign}{self.heavy}"

    def to_dict(self) -> dict[str, Any]:
        """給 CLI 輸出用的欄位。"""
        return {
            "id": self.id, "title": self.title, "points": self.points_label(), "kind": self.kind,
            "two_levels": self.heavy is not None, "detail": self.detail, "source": self.source,
        }


@dataclass
class ParsedDocument:
    """一份 Markdown 裡讀到的規則、計分參數與分數判讀。

    rule_tables 是讀到幾個規則表的表頭：只要有表頭就算新格式，
    即使每一列都寫錯（那時 problems 會說哪裡錯），也不會被默默當成舊格式。
    """

    rules: list[Rule] = field(default_factory=list)
    disabled: list[str] = field(default_factory=list)
    params: dict[str, int] = field(default_factory=dict)
    bands: list[tuple[int, int, str]] = field(default_factory=list)
    caps: dict[tuple[str, Optional[str]], int] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    rule_tables: int = 0


@dataclass
class Rubric:
    """合併共用標準與題目之後、實際用來評分的規則表。"""

    mode: str  # rules / legacy
    rules: dict[str, Rule] = field(default_factory=dict)
    base: int = DEFAULT_BASE
    bonus_cap: int = DEFAULT_BONUS_CAP
    bands: list[tuple[int, int, str]] = field(default_factory=list)
    # 分數上限：（規則編號, 輕重或 None）→ 上限
    caps: dict[tuple[str, Optional[str]], int] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    uses_shared: bool = False

    def caps_list(self) -> list[dict[str, Any]]:
        """分數上限表，依規則表的順序。"""
        order = {rule_id: index for index, rule_id in enumerate(self.rules)}
        return [{"rule": rule_id, "level": level, "limit": limit}
                for (rule_id, level), limit in sorted(self.caps.items(),
                                                       key=lambda kv: (order.get(kv[0][0], 10**6), str(kv[0][1])))]

    def dimensions(self) -> list[str]:
        """各面向，依第一次出現的順序。"""
        seen: list[str] = []
        for rule in self.rules.values():
            if rule.dimension not in seen:
                seen.append(rule.dimension)
        return seen

    def band_for(self, score: int) -> Optional[str]:
        """分數落在哪一段評價。"""
        for low, high, text in self.bands:
            if low <= score <= high:
                return f"{low}–{high}：{text}"
        return None

    def to_dict(self) -> dict[str, Any]:
        """給 CLI 輸出用：規則依面向分組。"""
        return {
            "mode": self.mode,
            "uses_shared": self.uses_shared,
            "base": self.base,
            "bonus_cap": self.bonus_cap,
            "bands": [{"low": low, "high": high, "text": text} for low, high, text in self.bands],
            "caps": self.caps_list(),
            "rule_count": len(self.rules),
            "dimensions": [
                {"dimension": dimension,
                 "rules": [rule.to_dict() for rule in self.rules.values() if rule.dimension == dimension]}
                for dimension in self.dimensions()
            ],
            "problems": self.problems,
            "notes": self.notes,
        }


# ---------------------------------------------------------------------------
# 讀 Markdown
# ---------------------------------------------------------------------------

def _split_row(line: str) -> Optional[list[str]]:
    """把表格的一列拆成儲存格；不是表格列時回傳 None。``\\|`` 還原成 ``|``。"""
    stripped = line.strip()
    if not stripped.startswith("|"):
        return None
    body = stripped[1:-1] if stripped.endswith("|") and not stripped.endswith("\\|") and len(stripped) > 1 \
        else stripped[1:]
    return [cell.strip().replace("\\|", "|") for cell in re.split(r"(?<!\\)\|", body)]


def _plain(cell: str) -> str:
    """去掉儲存格外層的粗體、行內程式碼記號與空白。"""
    return cell.strip().strip("*`").strip()


def _narrow(text: str) -> str:
    """全形的正負號、斜線換成半形，並拿掉空白。"""
    for wide, narrow in (("－", "-"), ("−", "-"), ("＋", "+"), ("／", "/")):
        text = text.replace(wide, narrow)
    return text.replace(" ", "")


def parse_points(cell: str) -> tuple[str, int, Optional[int]]:
    """解析分數欄，回傳（kind, 輕, 重）；寫法不對時丟 ValueError。"""
    text = _narrow(_plain(cell))
    if text == "停用":
        return "disabled", 0, None
    parts = text.split("/")
    if not 1 <= len(parts) <= 2 or not all(SIGNED_POINTS.fullmatch(part) for part in parts):
        raise ValueError("分數要寫成 -15、+5、0、-10 / -15 或「停用」（非零的數字要帶正負號）")
    values = [int(part) for part in parts]
    if len(values) == 1:
        value = values[0]
        return ("deduct" if value < 0 else "bonus" if value > 0 else "note"), abs(value), None
    first, second = values
    if first == 0 or second == 0 or (first < 0) != (second < 0) or abs(first) == abs(second):
        raise ValueError("輕、重兩級要同為扣分或同為加分，而且數字不同")
    low, high = sorted((abs(first), abs(second)))
    return ("deduct" if first < 0 else "bonus"), low, high


def _heading_text(line: str) -> str:
    """標題列的文字（去掉 #、❌ 與空白）。"""
    return line.strip().lstrip("#").replace("❌", "").strip()


def _check_bands(bands: list[tuple[int, int, str]]) -> list[str]:
    """分數判讀要從 0 涵蓋到 100、彼此不重疊。"""
    if not bands:
        return []
    problems = []
    ordered = sorted(bands)
    expected = 0
    for low, high, _ in ordered:
        if low > expected:
            problems.append(f"分數判讀沒有涵蓋 {expected}–{low - 1}")
        elif low < expected:
            problems.append(f"分數判讀的 {low}–{high} 和前一段重疊")
        expected = max(expected, high + 1)
    if expected <= 100:
        problems.append(f"分數判讀沒有涵蓋 {expected}–100")
    return problems


def parse_document(markdown: str, source: str) -> ParsedDocument:
    """從一份 Markdown 讀出規則表、計分參數表與分數判讀表。

    程式碼區塊（``` 或 ~~~）裡的表格是範例，不讀。
    """
    doc = ParsedDocument()
    heading = "未分類"
    table: Optional[str] = None
    columns: dict[str, int] = {}
    in_fence = False
    seen: set[str] = set()

    for lineno, line in enumerate(markdown.splitlines(), 1):
        if FENCE.match(line):
            in_fence, table = not in_fence, None
            continue
        if in_fence:
            continue
        if HEADING.match(line):
            heading = _heading_text(line) or heading
            table = None
            continue
        cells = _split_row(line)
        if cells is None:
            table = None
            continue
        if any(cells) and all(SEPARATOR_CELL.fullmatch(cell) for cell in cells if cell):
            continue

        header = [_plain(cell).replace(" ", "") for cell in cells]
        if {"編號", "規則", "分數"} <= set(header):
            table = "rules"
            doc.rule_tables += 1
            columns = {name: header.index(name) for name in ("編號", "規則", "分數")}
            columns["說明"] = header.index("說明") if "說明" in header else -1
            columns["_width"] = len(header)
            continue
        if {"規則", "輕重", "上限"} <= set(header):
            table = "caps"
            columns = {name: header.index(name) for name in ("規則", "輕重", "上限")}
            continue
        if header[0] == "計分項目":
            table = "params"
            continue
        if header[0] == "分數" and len(header) >= 2:
            table = "bands"
            continue

        if table == "rules":
            if len(cells) != columns["_width"]:
                doc.problems.append(f"第 {lineno} 行：欄位數和表頭不同（規則文字裡的 | 要寫成 \\|）")
                continue
            rule_id = _plain(cells[columns["編號"]])
            if not RULE_ID.fullmatch(rule_id):
                doc.problems.append(f"第 {lineno} 行：編號「{rule_id}」格式不對（要像 ARCH-1：大寫英文開頭、連字號、數字）")
                continue
            try:
                kind, light, heavy = parse_points(cells[columns["分數"]])
            except ValueError as exc:
                doc.problems.append(f"第 {lineno} 行（{rule_id}）：{exc}")
                continue
            if rule_id in seen:
                doc.problems.append(f"第 {lineno} 行：編號 {rule_id} 重複")
                continue
            seen.add(rule_id)
            if kind == "disabled":
                doc.disabled.append(rule_id)
                continue
            title = cells[columns["規則"]].strip()
            if not title:
                doc.problems.append(f"第 {lineno} 行（{rule_id}）：沒有寫規則內容")
                continue
            detail = cells[columns["說明"]].strip() if columns["說明"] >= 0 else ""
            doc.rules.append(Rule(rule_id, title, heading, kind, light, heavy, detail, source))
        elif table == "params" and len(cells) >= 2:
            name = _plain(cells[0]).replace(" ", "")
            key = PARAM_KEYS.get(name)
            if key is None:
                doc.problems.append(f"第 {lineno} 行：不認得的計分項目「{name}」（只有{'、'.join(PARAM_KEYS)}）")
                continue
            value = _plain(cells[1]).replace(" ", "").removesuffix("分")
            if not value.isdigit() or not 0 <= int(value) <= 100:
                doc.problems.append(f"第 {lineno} 行：「{name}」要是 0 到 100 的整數")
                continue
            doc.params[key] = int(value)
        elif table == "bands" and len(cells) >= 2:
            found = SCORE_RANGE.fullmatch(_plain(cells[0]).replace(" ", "").removesuffix("分"))
            if not found:
                doc.problems.append(f"第 {lineno} 行：分數判讀的區間要寫成像 90–100")
                continue
            low, high = sorted((int(found.group(1)), int(found.group(2))))
            doc.bands.append((low, high, cells[1].strip()))
        elif table == "caps":
            _parse_cap_row(doc, cells, columns, lineno)
    doc.problems += _check_bands(doc.bands)
    return doc


def _parse_cap_row(doc: ParsedDocument, cells: list[str], columns: dict[str, int], lineno: int) -> None:
    """分數上限表的一列：規則編號、輕重（重／輕／—）、上限（0～100）。"""
    if max(columns.values()) >= len(cells):
        doc.problems.append(f"第 {lineno} 行：分數上限表的欄位數不夠")
        return
    rule_id = _plain(cells[columns["規則"]])
    level_text = _plain(cells[columns["輕重"]]).replace(" ", "")
    limit_text = _plain(cells[columns["上限"]]).replace(" ", "").removesuffix("分")
    if not RULE_ID.fullmatch(rule_id):
        doc.problems.append(f"第 {lineno} 行：分數上限表的規則「{rule_id}」要是一個規則編號（例如 CRASH-1）")
        return
    if level_text not in CAP_LEVELS:
        doc.problems.append(f"第 {lineno} 行（{rule_id}）：分數上限表的輕重要寫「重」「輕」或「—」")
        return
    if not limit_text.isdigit() or not 0 <= int(limit_text) <= 100:
        doc.problems.append(f"第 {lineno} 行（{rule_id}）：分數上限要是 0 到 100 的整數")
        return
    key = (rule_id, CAP_LEVELS[level_text])
    if key in doc.caps:
        doc.problems.append(f"第 {lineno} 行：分數上限表的 {rule_id}（{level_text or '—'}）重複")
        return
    doc.caps[key] = int(limit_text)


def build_rubric(assignment_prompt: str, shared_prompt: Optional[str]) -> Rubric:
    """合併共用標準與題目，得到實際用來評分的規則表。

    ``shared_prompt`` 是 None 代表這一題不套用共用標準（或還沒有共用標準）。
    題目本身沒有任何規則表時回傳 legacy，不看共用標準。
    """
    own = parse_document(assignment_prompt, "assignment")
    if not own.rule_tables:
        return Rubric(mode="legacy", problems=[f"題目 {text}" for text in own.problems])
    shared = parse_document(shared_prompt, "shared") if shared_prompt else ParsedDocument()
    return _combine(own, shared, own_label="題目", uses_shared=bool(shared_prompt))


def _combine(own: ParsedDocument, shared: ParsedDocument, *, own_label: str, uses_shared: bool) -> Rubric:
    """把兩份讀好的文件合併成規則表，並檢查合併之後才看得出來的問題。"""
    problems = [f"共用標準 {text}" for text in shared.problems] + [f"{own_label} {text}" for text in own.problems]
    notes: list[str] = []
    if shared.disabled:
        problems.append(f"共用標準裡的「停用」沒有作用（{'、'.join(shared.disabled)}）：停用要寫在題目裡")
    rules = {rule.id: rule for rule in shared.rules}
    for rule_id in own.disabled:
        if rules.pop(rule_id, None) is None:
            problems.append(f"題目停用了 {rule_id}，但共用標準裡沒有這一條")
    for rule in own.rules:
        rules[rule.id] = rule  # 同編號時以題目為準；位置沿用共用標準裡的，報告順序才穩定
    params = {**shared.params, **own.params}
    caps = _combine_caps(rules, shared, own, own_label, problems, notes)
    rubric = Rubric(
        mode="rules",
        rules=rules,
        base=params.get("base", DEFAULT_BASE),
        bonus_cap=params.get("bonus_cap", DEFAULT_BONUS_CAP),
        bands=own.bands or shared.bands,
        caps=caps,
        problems=problems,
        notes=notes,
        uses_shared=uses_shared,
    )
    if not rules:
        problems.append("合併之後一條規則都沒有")
    if "base" not in params:
        notes.append(f"沒有寫底分，用 {DEFAULT_BASE} 分（純扣分制）")
    if any(rule.kind == "bonus" for rule in rules.values()) and rubric.bonus_cap == 0:
        problems.append("有加分規則，但加分上限是 0，加分不會算進分數（在計分參數表寫「加分上限」）")
    if not rubric.bands:
        notes.append("沒有分數判讀表，報告不會附評價")
    return rubric


def _combine_caps(rules: dict[str, Rule], shared: ParsedDocument, own: ParsedDocument, own_label: str,
                  problems: list[str], notes: list[str]) -> dict[tuple[str, Optional[str]], int]:
    """合併兩份分數上限表（同規則同輕重以題目為準），只留下對得上規則表的列。

    對不上的列不會被套用，所以算進 problems（和寫錯的規則列一樣，那一列不會影響分數）；
    規則被題目停用而跟著失效的，只記在 notes。
    """
    merged = {**shared.caps, **own.caps}
    caps: dict[tuple[str, Optional[str]], int] = {}
    for (rule_id, level), limit in merged.items():
        where = own_label if (rule_id, level) in own.caps else "共用標準"
        label = f"{where} 分數上限表的 {rule_id}"
        rule = rules.get(rule_id)
        if rule is None:
            if rule_id in own.disabled:
                notes.append(f"{rule_id} 在題目裡停用了，分數上限表的那一列不適用")
            else:
                problems.append(f"{label}：規則表裡沒有這一條")
            continue
        if rule.kind != "deduct":
            problems.append(f"{label}：只有扣分規則能設分數上限")
            continue
        if level is not None and rule.heavy is None:
            problems.append(f"{label}：這條規則不分輕重，輕重欄要寫「—」")
            continue
        caps[(rule_id, level)] = limit
    return caps


def rubric_fingerprint(assignment_prompt: str, shared_prompt: Optional[str]) -> str:
    """評分標準的指紋：共用標準或題目任何一邊改了，指紋就不同。

    之後回頭比分數時，靠它知道兩次是不是用同一版標準評的。
    ``shared_prompt`` 要傳「實際套用的」共用標準（見 :func:`resolve_assignment`）；
    沒有套用時指紋就是題目本身的 sha256，和改版前的紀錄算法相同，舊紀錄不會全部變成過期。
    """
    digest = hashlib.sha256(assignment_prompt.encode("utf-8"))
    if shared_prompt is not None:
        digest.update(b"\n---shared---\n")
        digest.update(shared_prompt.encode("utf-8"))
    return digest.hexdigest()


@dataclass
class ResolvedRubric:
    """一個題目實際用來評分的規則表、指紋，以及有沒有套用共用標準。"""

    rubric: Rubric
    fingerprint: str
    shared_applied: Optional[str]
    shared_missing: bool


def resolve_assignment(assignment: dict[str, Any], shared_prompt: Optional[str]) -> ResolvedRubric:
    """依題目檔（含 ``use_shared_standard``）與目前的共用標準，算出實際的規則表與指紋。

    題目設定套用共用標準、但共用標準還沒建立時 ``shared_missing`` 是 True，規則表的 problems 也會提到。
    """
    prompt = str(assignment.get("prompt", ""))
    wants_shared = assignment.get("use_shared_standard", True) is not False
    rubric = build_rubric(prompt, shared_prompt if wants_shared else None)
    applied = shared_prompt if (rubric.mode == "rules" and wants_shared and shared_prompt) else None
    missing = rubric.mode == "rules" and wants_shared and not shared_prompt
    if missing:
        rubric.problems.append("這一題設定要套用共用品質標準，但還沒有建立共用標準（/android-hw-grader standard）")
    return ResolvedRubric(rubric, rubric_fingerprint(prompt, applied), applied, missing)


# ---------------------------------------------------------------------------
# 檢查寫法（lint）
# ---------------------------------------------------------------------------

SOURCE_LABEL = {"shared": "共用標準", "assignment": "題目"}


def _mentions(text: str) -> list[tuple[str, str]]:
    """說明文字裡提到的規則編號（依出現順序、不重複），回傳（編號, 字首）。"""
    seen: dict[str, str] = {}
    for found in RULE_MENTION.finditer(text):
        seen.setdefault(found.group(0), found.group(1))
    return list(seen.items())


def _reference_problems(rubric: Rubric, ignore: set[str]) -> list[str]:
    """說明欄提到另一條規則時，那一條也要回指；提到不存在的規則也要回報。

    為什麼要互相回指：說明欄的「用某某條」「和某某條取較重」是在劃兩條規則的界線，
    只寫在一邊時，審查者從另一條讀進來就看不到界線，同一個情況會被判成兩種分數。
    只檢查同一份文件裡的兩條：共用標準不知道每一題有哪些規則，沒辦法回指題目的規則。
    ``ignore`` 是題目停用的編號（提到它們不算錯）。
    """
    families = {rule_id.rsplit("-", 1)[0] for rule_id in [*rubric.rules, *ignore]}
    problems = []
    for rule in rubric.rules.values():
        where = SOURCE_LABEL.get(rule.source, rule.source)
        for other_id, family in _mentions(rule.detail):
            if other_id == rule.id or other_id in ignore:
                continue
            other = rubric.rules.get(other_id)
            if other is None:
                if family in families:
                    problems.append(f"{where} {rule.id} 的說明提到 {other_id}，但規則表裡沒有這一條")
                continue
            if other.source == rule.source and rule.id not in dict(_mentions(other.detail)):
                problems.append(f"{where} {rule.id} 的說明提到 {other_id}，{other_id} 的說明也要提到 {rule.id}"
                                "（兩條的界線要互相寫明）")
    return problems


def _wording_warnings(rubric: Rubric, *, shared_limit: bool) -> list[str]:
    """不擋存檔、但要提醒的寫法：規則條件寫成執行結果、共用標準的規則太多。"""
    warnings = []
    for rule in rubric.rules.values():
        words = [word for word in EXECUTION_WORDS if word in f"{rule.title} {rule.detail}"]
        if words:
            warnings.append(f"{SOURCE_LABEL.get(rule.source, rule.source)} {rule.id} 出現「{'」「'.join(words)}」："
                            "本工具不執行候選人的程式，規則條件要寫成讀程式碼看得到的事，不能寫成執行結果")
    if shared_limit and len(rubric.rules) > SHARED_RULE_LIMIT:
        warnings.append(f"共用標準有 {len(rubric.rules)} 條規則，超過約 {SHARED_RULE_LIMIT} 條的上限："
                        "新規則先看能不能併進看後果的規則，不能的話寫成 0 分規則")
    return warnings


def _lint_payload(rubric: Rubric, kind: str, warnings: Optional[list[str]] = None) -> dict[str, Any]:
    payload = {
        "kind": kind,
        "mode": rubric.mode,
        "ok": not rubric.problems,
        "problems": rubric.problems,
        "warnings": warnings or [],
        "notes": rubric.notes,
        "uses_shared": rubric.uses_shared,
        "rule_count": len(rubric.rules),
        "dimensions": [
            {"dimension": dimension, "count": sum(1 for rule in rubric.rules.values() if rule.dimension == dimension)}
            for dimension in rubric.dimensions()
        ],
    }
    if rubric.mode == "rules":
        payload.update({
            "base": rubric.base,
            "bonus_cap": rubric.bonus_cap,
            "bands": [{"low": low, "high": high, "text": text} for low, high, text in rubric.bands],
            "caps": rubric.caps_list(),
        })
    return payload


def lint_standard(shared_prompt: str) -> dict[str, Any]:
    """檢查共用品質標準的寫法。"""
    doc = parse_document(shared_prompt, "shared")
    extra: list[str] = []
    if not doc.rule_tables:
        extra.append("共用標準 沒有找到規則表（表頭要有「編號、規則、分數」三欄）")
    if doc.disabled:
        extra.append(f"共用標準 裡的「停用」沒有作用（{'、'.join(doc.disabled)}）：停用要寫在題目裡")
        doc.disabled = []
    rubric = _combine(doc, ParsedDocument(), own_label="共用標準", uses_shared=False)
    rubric.problems = extra + rubric.problems + _reference_problems(rubric, set())
    return _lint_payload(rubric, "standard", _wording_warnings(rubric, shared_limit=True))


def lint_assignment(assignment: dict[str, Any], shared_prompt: Optional[str]) -> dict[str, Any]:
    """檢查題目的寫法（含合併共用標準之後的結果）。舊格式的題目照實說是舊格式。"""
    resolved = resolve_assignment(assignment, shared_prompt)
    if resolved.rubric.mode == "legacy":
        payload = _lint_payload(resolved.rubric, "assignment")
        payload["notes"] = payload["notes"] + [
            "沒有規則表：這一題是舊格式，整份由審查者自己算分，也不套用共用標準"]
        return payload
    own = parse_document(str(assignment.get("prompt", "")), "assignment")
    lint_problems = _reference_problems(resolved.rubric, set(own.disabled))
    payload = _lint_payload(resolved.rubric, "assignment", _wording_warnings(resolved.rubric, shared_limit=False))
    payload["problems"] = payload["problems"] + lint_problems
    payload["ok"] = not payload["problems"]
    shared_ids = {rule.id for rule in parse_document(resolved.shared_applied, "shared").rules} \
        if resolved.shared_applied else set()
    payload.update({
        "own_rule_count": len(own.rules),
        "shared_rule_count": len(shared_ids),
        "disabled": own.disabled,
        "overridden": [rule.id for rule in own.rules if rule.id in shared_ids],
        "shared_missing": resolved.shared_missing,
    })
    return payload


# ---------------------------------------------------------------------------
# 計分
# ---------------------------------------------------------------------------

def _locations(finding: dict[str, Any]) -> list[str]:
    return [f"{item['file']}:{item['line']}" for item in finding.get("evidence") or []
            if isinstance(item, dict) and isinstance(item.get("file"), str) and _is_line(item.get("line"))]


def _is_line(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def validate_findings(rubric: Rubric, findings: Sequence[Any]) -> list[str]:
    """檢查每一筆發現對不對得上規則表；回傳問題清單（空的代表可以計分）。

    這裡只看格式與規則表；程式碼位置是不是真的存在，由讀得到作業資料夾的呼叫端檢查。
    """
    problems = []
    for index, finding in enumerate(findings, 1):
        label = f"第 {index} 筆"
        if not isinstance(finding, dict):
            problems.append(f"{label}：要是一個物件")
            continue
        rule = rubric.rules.get(str(finding.get("rule", "")))
        if rule is None:
            problems.append(f"{label}：規則表裡沒有「{finding.get('rule')}」")
            continue
        label = f"{label}（{rule.id}）"
        if rule.heavy is not None and finding.get("level") not in LEVELS:
            problems.append(f"{label}：這條規則分輕重，level 要填 light 或 heavy")
        observed = finding.get("observed", False)
        if not isinstance(observed, bool):
            problems.append(f"{label}：observed 要是 true 或 false")
            observed = False
        verdict = finding.get("verdict")
        if verdict == "refuted":
            problems.append(f"{label}：被推翻的發現不計分，請移到 dismissed")
        elif observed:
            if verdict not in (None, "upheld"):
                problems.append(f"{label}：面試官實測（observed）的發現直接成立，verdict 不用填或填 upheld")
        elif rule.kind != "note" and verdict not in VERDICTS:
            problems.append(f"{label}：會影響分數的發現要先驗證，verdict 要填 upheld 或 uncertain")
        disputed = finding.get("disputed_level")
        if disputed is not None and (rule.heavy is None or disputed not in LEVELS
                                     or disputed == finding.get("level")):
            problems.append(f"{label}：disputed_level 只用在分輕重的規則，填另一種沒採用的級別（light 或 heavy）")
        if not str(finding.get("summary", "")).strip():
            problems.append(f"{label}：沒有寫 summary")
        evidence = finding.get("evidence") or []
        if not isinstance(evidence, list) or len(_locations(finding)) != len(evidence):
            problems.append(f"{label}：evidence 每一項都要有 file（字串）與 line（從 1 開始的整數）")
        elif not evidence:
            if rule.kind == "bonus":
                problems.append(f"{label}：加分一定要附程式碼位置")
            elif observed:
                problems.append(f"{label}：面試官實測的發現要指到候選人程式裡的位置（堆疊中第一個屬於作業的 frame，"
                                "或觸發那個操作的起點）")
            elif not finding.get("absent"):
                problems.append(f"{label}：沒有附程式碼位置（該有的東西完全沒做、沒有位置可指時，設 absent 為 true）")
    return problems


def _entry(rule: Rule, finding: dict[str, Any]) -> dict[str, Any]:
    level = finding.get("level") if rule.heavy is not None else None
    return {
        "rule": rule.id, "title": rule.title, "dimension": rule.dimension, "kind": rule.kind,
        "level": level, "locations": _locations(finding), "summary": str(finding["summary"]).strip(),
        "observed": finding.get("observed") is True,
    }


def _merge(rubric: Rubric, findings: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """同一條規則只算一次：位置合併、輕重取重的；依規則表的順序輸出，報告才穩定。"""
    counted: dict[str, dict[str, Any]] = {}
    for finding in findings:
        rule = rubric.rules[finding["rule"]]
        entry = _entry(rule, finding)
        existing = counted.get(rule.id)
        if existing is None:
            counted[rule.id] = {**entry, "summaries": [entry["summary"]]}
            continue
        existing["locations"] = list(dict.fromkeys(existing["locations"] + entry["locations"]))
        existing["summaries"].append(entry["summary"])
        existing["observed"] = existing["observed"] or entry["observed"]
        if entry["level"] == "heavy":
            existing["level"] = "heavy"
    items = []
    for rule_id, rule in rubric.rules.items():
        entry = counted.get(rule_id)
        if entry:
            entry["points"] = rule.points(entry["level"])
            items.append(entry)
    return items


def _level_label(item: dict[str, Any]) -> str:
    return LEVEL_TEXT.get(item["kind"], {}).get(item["level"] or "", "")


def _triggered_caps(rubric: Rubric, items: Sequence[dict[str, Any]]) -> list[tuple[int, str]]:
    """成立的扣分命中了分數上限表的哪幾列：（上限, 「CRASH-1（重）」）。"""
    hits = []
    for item in items:
        if item["kind"] != "deduct":
            continue
        for (rule_id, level), limit in rubric.caps.items():
            if rule_id == item["rule"] and (level is None or level == item["level"]):
                hits.append((limit, f"{item['rule']}{_level_label(item)}"))
    return hits


def _totals(rubric: Rubric, items: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """加總：底分 + min(加分, 加分上限) − 扣分 → 套分數上限 → 限制在 0～100。"""
    deductions = -sum(item["points"] for item in items if item["points"] < 0)
    bonus_raw = sum(item["points"] for item in items if item["points"] > 0)
    bonus = min(bonus_raw, rubric.bonus_cap)
    raw = rubric.base + bonus - deductions
    hits = _triggered_caps(rubric, items)
    cap = None
    capped = raw
    if hits:
        limit = min(limit for limit, _ in hits)
        cap = {"limit": limit, "rules": list(dict.fromkeys(label for value, label in hits if value == limit)),
               "applied": raw > limit}
        capped = min(raw, limit)
    return {"deductions": deductions, "bonus_raw": bonus_raw, "bonus": bonus,
            "raw": raw, "cap": cap, "score": max(0, min(100, capped))}


def score_findings(rubric: Rubric, findings: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """依規則表與審查發現算出分數與明細。發現對不上規則表時丟 :class:`RubricError`。

    ``uncertain``（驗證者無法判斷）的發現不計分，另外列出「如果成立，分數會變成幾分」，
    讓使用者在討論時決定。``observed``（面試官實際執行看到的）不用驗證就成立。
    輕重有分歧、取了較輕一級的發現，可以在 ``disputed_level`` 填沒採用的那一級，
    結果的 ``disputed`` 會列出「照那一級算是幾分」（含分數上限），讓使用者看得到判重的代價。
    """
    problems = validate_findings(rubric, findings)
    if problems:
        raise RubricError(problems)

    def is_uncertain(finding: dict[str, Any]) -> bool:
        return (rubric.rules[finding["rule"]].kind != "note" and finding.get("verdict") == "uncertain"
                and finding.get("observed") is not True)

    upheld = [finding for finding in findings if not is_uncertain(finding)]
    items = _merge(rubric, upheld)
    totals = _totals(rubric, items)

    uncertain = []
    for finding in findings:
        if is_uncertain(finding):
            rule = rubric.rules[finding["rule"]]
            entry = _entry(rule, finding)
            entry["points_if_upheld"] = rule.points(entry["level"])
            entry["score_if_upheld"] = _totals(rubric, _merge(rubric, [*upheld, finding]))["score"]
            uncertain.append(entry)

    disputed = []
    for index, finding in enumerate(upheld):
        if finding.get("disputed_level") in LEVELS:
            rule = rubric.rules[finding["rule"]]
            other = {**finding, "level": finding["disputed_level"]}
            entry = _entry(rule, finding)
            entry["disputed_level"] = finding["disputed_level"]
            entry["points_if_disputed"] = rule.points(finding["disputed_level"])
            entry["score_if_disputed"] = _totals(
                rubric, _merge(rubric, [*upheld[:index], other, *upheld[index + 1:]]))["score"]
            disputed.append(entry)

    by_dimension = []
    for dimension in rubric.dimensions():
        group = [item for item in items if item["dimension"] == dimension]
        if group:
            by_dimension.append({
                "dimension": dimension,
                "deducted": -sum(item["points"] for item in group if item["points"] < 0),
                "bonus": sum(item["points"] for item in group if item["points"] > 0),
                "rules": [item["rule"] for item in group],
            })

    def label(item: dict[str, Any]) -> str:
        observed = "（面試官實測）" if item.get("observed") else ""
        return f"{item['rule']} {item['title']}{_level_label(item)}{observed}"

    calculation = [f"底分：{rubric.base} 分"]
    calculation += [f"{label(item)}：{item['points']} 分" for item in items if item["points"] < 0]
    calculation += [f"{label(item)}：+{item['points']} 分" for item in items if item["points"] > 0]
    if totals["bonus_raw"] > totals["bonus"]:
        calculation.append(f"加分合計 {totals['bonus_raw']} 分，超過上限，只計 {totals['bonus']} 分")
    cap = totals["cap"]
    if cap:
        names = "、".join(cap["rules"])
        line = f"{names}{'' if names.endswith('）') else ' '}成立，分數上限 {cap['limit']}"
        calculation.append(f"{line}：從 {totals['raw']} 分降到 {cap['limit']} 分" if cap["applied"]
                           else f"{line}（目前 {totals['raw']} 分，沒有超過）")
    if min(totals["raw"], cap["limit"] if cap else totals["raw"]) != totals["score"]:
        calculation.append("分數限制在 0 到 100 之間")
    calculation.append(f"最終分數：{totals['score']}/100")

    return {
        "score": totals["score"],
        "base": rubric.base,
        "bonus": totals["bonus"],
        "bonus_raw": totals["bonus_raw"],
        "bonus_cap": rubric.bonus_cap,
        "deductions": totals["deductions"],
        "raw_score": totals["raw"],
        "cap": cap,
        "band": rubric.band_for(totals["score"]),
        "by_dimension": by_dimension,
        "items": items,
        "uncertain": uncertain,
        "disputed": disputed,
        "observed": [item["rule"] for item in items if item.get("observed")],
        "calculation": calculation,
    }


def rule_hits(items: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """成績卡與歷史分析用的精簡版：命中哪些規則、輕重、幾分（面試官實測的另外標出）。"""
    hits = []
    for item in items:
        hit = {"rule": item["rule"], "level": item["level"], "points": item["points"]}
        if item.get("observed"):
            hit["observed"] = True
        hits.append(hit)
    return hits
