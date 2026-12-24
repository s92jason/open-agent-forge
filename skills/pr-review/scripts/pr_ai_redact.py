#!/usr/bin/env python3
"""「問 AI」送出前遮掉看起來像憑證的內容。

為什麼獨立成一個檔、而且分兩道（需求來源：「問 AI」規格第 3 節，以及 2026-12-01 獨立審查的第 1、2、4 則）：

1. **先在原始的「行」上遮**（:func:`redact_lines`、:func:`redact_text`）：讀完整個檔、還沒加行號、還沒只取提問附近的片段之前就遮。
   私鑰區塊要看到 BEGIN 到 END 才知道範圍，片段切下去之後就看不到了；``NAME=值`` 這種設定檔的寫法要錨定在行首，
   加了行號之後行首就不是名稱了。所以遮蔽一定要在切片段、加行號之前做。
2. **送出前對整段文字再遮一次**（:func:`redact_formatted`）：先把每行前面的行號（``  12│``、diff 的 ``舊3 新4 +``）拿掉再套同一套規則，
   最後再用共用腳本的 ``detect_sensitive_markers`` 檢查一次，還認得出金鑰格式的整行換掉。這一道是保險：
   以後有人新增了一段內容卻忘了先遮，送出前仍會被擋下。

遮過的地方換成 ``［已遮蔽：疑似<種類>］``；跨好幾行的金鑰，後面的行換成 ``［已遮蔽］``。
遮了幾處是數「送出去的文字」裡有幾個 ``［已遮蔽：疑似…］``（:func:`count`），所以清單上的數字就是實際送出的情況。
同一段文字遮兩次結果不變。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_DIR = SCRIPT_DIR.parent


def _shared_scripts_dir() -> Path:
    """找出 shared/scripts：plugin 原生佈局在上兩層，攤平或匯出安裝的佈局在上一層（照 pr_review.py 的做法）。"""
    for candidate in (
        SKILL_DIR.parent.parent / "shared" / "scripts",
        SKILL_DIR.parent / "shared" / "scripts",
    ):
        if (candidate / "utils.py").exists():
            return candidate
    raise SystemExit("找不到 shared/scripts/utils.py；pr-review 必須與 forge-git-flow 的共用腳本一起安裝。")


sys.path.insert(0, str(_shared_scripts_dir()))

from utils import detect_sensitive_markers  # noqa: E402

CONTINUATION = "［已遮蔽］"
PLACEHOLDER_RE = re.compile(r"［已遮蔽：疑似([^］\n]{1,40})］")


def placeholder(kind: str) -> str:
    """遮蔽的替代字。"""
    return f"［已遮蔽：疑似{kind}］"


# --------------------------------------------------------------------------- 跨行的金鑰

# PEM 與 PGP 的私鑰：-----BEGIN RSA PRIVATE KEY-----、-----BEGIN PRIVATE KEY-----、-----BEGIN PGP PRIVATE KEY BLOCK-----…
_BEGIN = re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----")
_END = re.compile(r"-----END (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----")
# 金鑰本體的一行：base64、PGP 的檢查碼（=XXXX），或 PGP／PEM 的標頭（Version: …）
_BODY = re.compile(r"^(?:[A-Za-z0-9+/]{16,}={0,2}|=[A-Za-z0-9+/]{4})$")
_ARMOR_HEADER = re.compile(r"^(?:Version|Comment|Proc-Type|DEK-Info|Hash|Charset|MessageID):\s")
# 很長的 base64 行：沒有 BEGIN／END 時（例如 diff 只改到金鑰中間幾行），用它認出金鑰被切開的片段
_LONG_B64 = re.compile(r"^[A-Za-z0-9+/]{56,}={0,2}$")


def _core(line: str) -> str:
    """去掉程式碼裡包住金鑰的引號、跳脫的換行與連接符號，只留內容（``"MIIE…\\n" +`` → ``MIIE…``）。"""
    text = line.strip().replace("\\n", "").replace("\\r", "")
    return text.strip(" \t\"'`,;+()")


def _blank(line: str) -> bool:
    return not _core(line)


def _body_like(line: str) -> bool:
    core = _core(line)
    return bool(_BODY.match(core) or _ARMOR_HEADER.match(core))


def _long_b64(line: str) -> bool:
    core = _core(line)
    if not _LONG_B64.match(core):
        return False
    # 只有小寫或只有大寫的（例如十六進位的雜湊值）不算
    return bool(re.search(r"[a-z]", core) and re.search(r"[A-Z]", core)) or "+" in core or "/" in core


def _mark_pem_blocks(out: List[str], done: List[bool]) -> None:
    """BEGIN 到 END 整段遮掉；只有 BEGIN 時遮到金鑰本體結束為止。"""
    index, total = 0, len(out)
    while index < total:
        begin = None if done[index] else _BEGIN.search(out[index])
        if begin is None:
            index += 1
            continue
        same_line_end = _END.search(out[index], begin.end())
        if same_line_end:  # 整把金鑰寫在一行（例如 JSON 裡用 \n 接起來）
            out[index] = out[index][:begin.start()] + placeholder("private key") + out[index][same_line_end.end():]
            done[index] = True
            index += 1
            continue
        end_line = next((k for k in range(index + 1, total) if _END.search(out[k])), None)
        if end_line is not None and not all(_body_like(out[k]) or _blank(out[k]) for k in range(index + 1, end_line)):
            end_line = None  # 中間夾著程式：BEGIN 與 END 各自處理，只遮它們旁邊像金鑰本體的行
        last = end_line
        if last is None:
            last, probe = index, index + 1
            while probe < total and (_body_like(out[probe]) or _blank(out[probe])):
                if _body_like(out[probe]):
                    last = probe
                probe += 1
        out[index] = out[index][:begin.start()] + placeholder("private key")
        done[index] = True
        for k in range(index + 1, last + 1):
            if k == end_line:
                match = _END.search(out[k])
                assert match is not None
                out[k] = CONTINUATION + out[k][match.end():]
            elif not _blank(out[k]):
                out[k] = CONTINUATION
            done[k] = True
        index = last + 1


def _mark_orphan_ends(out: List[str], done: List[bool]) -> None:
    """只看到 END（片段從金鑰中間開始）：連同上面的金鑰本體一起遮。"""
    for index, line in enumerate(out):
        end = None if done[index] else _END.search(line)
        if end is None:
            continue
        k = index - 1
        while k >= 0 and not done[k] and (_body_like(out[k]) or _blank(out[k])):
            k -= 1
        for t in range(k + 1, index):
            if not _blank(out[t]):
                out[t] = CONTINUATION
            done[t] = True
        out[index] = placeholder("private key") + line[end.end():]
        done[index] = True


def _mark_base64_runs(out: List[str], done: List[bool]) -> None:
    """沒有 BEGIN／END 的長 base64：連續兩行以上，或單獨一行剛好是 PEM（64）或 MIME（76）的寬度。"""
    index, total = 0, len(out)
    while index < total:
        if done[index] or not _long_b64(out[index]):
            index += 1
            continue
        end = index
        while end < total and not done[end] and _long_b64(out[end]):
            end += 1
        width = len(_core(out[index]))
        if end - index >= 2 or width in (64, 76):
            out[index] = placeholder("金鑰或憑證的片段")
            for k in range(index + 1, end):
                out[k] = CONTINUATION
            for k in range(index, end):
                done[k] = True
        index = end


# --------------------------------------------------------------------------- 單一行的規則

_TOKEN_PATTERNS: List[Tuple[str, "re.Pattern[str]"]] = [
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})")),
    ("GitLab token", re.compile(r"\bglpat-[A-Za-z0-9_\-]{20,}")),
    ("Slack token", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}")),
    ("Stripe key", re.compile(r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}")),
    ("npm token", re.compile(r"\bnpm_[A-Za-z0-9]{36}\b")),
    ("Anthropic API key", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{20,}")),
    ("OpenAI 類的 API key", re.compile(r"\bsk-(?:proj-|or-v1-|svcacct-)?[A-Za-z0-9_\-]{20,}")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}")),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}")),
]
_VALUE = r"[A-Za-z0-9._~+/=\-]"
# (種類, 規則)：第 1 組是保留的前綴，第 2 組是要換掉的值，第 3 組（有的話）是保留的後綴。
# 每條規則都以固定字樣起頭、量詞都有上限，長行也是線性時間（需求來源：獨立複查第 H 則，8KB 的一行曾花 12 秒）。
_VALUE_PATTERNS: List[Tuple[str, "re.Pattern[str]"]] = [
    ("網址裡的密碼", re.compile(r"(\b[a-z][a-z0-9+.\-]{0,30}://[^\s/:@\"'`]{1,200}:)([^\s/@\"'`]{3,200}|(?!\d{1,5}/)[^\s@\"'`]{3,200})(@)")),
    ("Slack webhook", re.compile(r"(https://hooks\.slack\.com/services/)([A-Za-z0-9/_\-]{8,200})")),
    # Authorization: Bearer …、{"Authorization": "Bearer …"}、.addHeader("Authorization", "Bearer …")、headers["Authorization"] = "token …"
    ("Authorization 標頭", re.compile(
        r"(?i)(\bauthorization\b[\"'`\]\)]{0,3}\s{0,4}(?:[,:=>]|\bto\b){1,3}\s{0,4}[\"'`]?\s{0,4}"
        r"(?:(?:bearer|token|basic|digest|apikey|sso-key)\s{1,4})?)(" + _VALUE + r"{12,500})"
    )),
    ("API key 標頭", re.compile(
        r"(?i)(\b(?:x-api-key|api-key|x-goog-api-key|x-auth-token|private-token|ocp-apim-subscription-key)\b"
        r"[\"'`\]\)]{0,3}\s{0,4}(?:[,:=>]|\bto\b){1,3}\s{0,4}[\"'`]?\s{0,4})(" + _VALUE + r"{12,500})"
    )),
    ("Bearer token", re.compile(r"(?i)(\bbearer\s{1,4})(" + _VALUE + r"{20,500})")),
    # "Basic " + "dXNl…"、"Bearer " + "…"：標頭拆成兩段字串接起來
    ("Authorization 標頭", re.compile(r"(?i)([\"'](?:basic|bearer|token)\s?[\"']\s{0,4}\+\s{0,4}[\"'])([A-Za-z0-9+/=._\-]{12,500})")),
    ("Cookie", re.compile(r"(?i)(\b(?:set-)?cookie[\"'`\]\)]{0,3}\s{0,4}[:,]\s{0,4}[\"'`]?)([^\s\"'`;=]{1,100}=[^\"'`\n]{6,500})")),
    ("網址參數裡的憑證", re.compile(
        r"(?i)([?&](?:access_token|refresh_token|id_token|token|api_?key|apikey|key|secret|client_secret|password|passwd"
        r"|sig|signature|auth)=)([^&\s\"'`#<>]{8,500})"
    )),
    # curl／wget -u 帳號:密碼（只在這兩個指令後面算，免得 date -u +%H:%M 被當成帳號密碼）
    ("帳號密碼", re.compile(r"(?i)(\b(?:curl|wget)\b[^\n]{0,200}?\s(?:-u|--user)\s{1,4}[\"']?[^\s:\"']{1,100}:)((?:(?![\s\"'`])[\x21-\x7e]){3,200})")),
    # mysql -p密碼（-p 後面直接接密碼）
    ("帳號密碼", re.compile(r"(?i)(\bmysql(?:dump|admin)?\b[^\n]{0,200}?\s-p)((?!-)(?:(?![\s\"'`])[\x21-\x7e]){3,200})")),
    # docker／podman／helm login -p 密碼、--password 密碼
    ("帳號密碼", re.compile(r"(?i)(\blogin\b[^\n]{0,200}?\s(?:-p|--password)(?:=|\s{1,4}))((?!-)(?:(?![\s\"'`])[\x21-\x7e]){3,200})")),
    # 中文標籤：「密碼：…」「金鑰＝…」（值要是英數符號，說明文字不算）
    ("憑證", re.compile(r"((?:密碼|密码|口令|金鑰|密鑰|密钥|令牌|權杖)\s{0,2}(?:是|為|为)?\s{0,2}[：:=＝]\s{0,4})"
                      r"((?:(?![\s\"'`])[\x21-\x7e]){4,200})")),
]

# --------------------------------------------------------------------------- 「名稱 + 分隔 + 值」

# 名稱：先用線性的方式找出每個識別字，再判斷它像不像憑證的名稱（不用「名稱的一部分」這種重疊的量詞，避免長行變慢）
_IDENT = re.compile(r"[A-Za-z_][\w.\-]{0,80}")
_CRED_WORDS = re.compile(
    r"(?i)passw(?:or)?d|passwd|pwd|passphrase|secret|token|api[_-]?key|apikey|access[_-]?key|account[_-]?key"
    r"|private[_-]?key|credential|auth[_-]?key|signing[_-]?key"
)
_AUTH_ONLY = re.compile(r"(?i)(?:^|[_\-.])auth$")   # .npmrc 的 _auth
# 「密碼類」的名稱：最後一個字是 password／secret／passphrase…，或結尾是 …AccessKey、…PrivateKey 這種。
# 只是「含有」secret、token 的設定名稱（secret_store、token_rejected、output_tokens）不算，值的規則比較嚴。
_STRONG_TAILS = {"password", "passwd", "pwd", "passphrase", "secret", "credential", "credentials", "pass"}
_STRONG_KEY = re.compile(r"(?i)(?:account|access|private|signing|secret|encryption)[_\-]?key(?:[_\-]?id)?$")
_WORDS = re.compile(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])")
# 名稱後面：收尾的引號或括號、型別標註、分隔、值（引號裡的值可以有空白與跳脫的引號）
_AFTER = re.compile(
    r"""(?P<close>["'`]?\]?)
    (?P<sep>
        \s{0,4}:\s{0,4}(?P<type>[A-Za-z_][\w.<>?\[\]]{0,40}[?!]?)\s{0,4}=(?![=>])\s{0,4}
      | \s{0,4}(?::=|=>|=(?!=)|:(?!:))\s{0,4}
      | \s{0,4},\s{0,4}
      | [ \t]{1,4}
    )
    (?:
        [rbuf]?(?P<q>["'`])(?P<qv>(?:\\.|(?!(?P=q))[^\\\n]){1,300}?)(?P=q)
      | (?P<bare>(?:(?![\s"'`,;()\[\]{}<>\\])[\x21-\x7e]){1,200})
    )""",
    re.VERBOSE,
)
_LITERALS = {"true", "false", "null", "none", "nil", "undefined", "required", "optional", "default", "changeit"}
_TYPE_NAMES = {"string", "str", "int", "integer", "long", "short", "byte", "char", "boolean", "bool", "float", "double",
               "number", "any", "unit", "void", "object", "bytes", "list", "map", "set", "array", "charsequence", "uuid"}
_ENV_NAME = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+")
_DOTTED = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+")


def _is_cred_name(name: str) -> bool:
    base = name.rsplit(".", 1)[-1] if not name.endswith(".") else name
    return bool(_CRED_WORDS.search(base) or _AUTH_ONLY.search(base))


def _is_strong_name(name: str) -> bool:
    base = name.rsplit(".", 1)[-1] if not name.endswith(".") else name
    words = _WORDS.findall(base)
    return bool((words and words[-1].lower() in _STRONG_TAILS) or _STRONG_KEY.search(base))


def _value_is_secret(name: str, kind: str, value: str, quoted: bool, at_line_start: bool) -> bool:
    """值像不像祕密。排除變數引用、樣板、型別、環境變數的名稱、網址與路徑，免得把一般的程式碼換掉（獨立複查第 I 則）。"""
    core = value.strip().strip("\\\"'") if quoted else value
    if not core or core.startswith(("$", "{", "<", "%", "@", "#{", "［", "/", "~/", "./", "../")):
        return False
    if not core.isascii():                                        # 說明文字、錯誤訊息（中文）不是祕密
        return False
    lowered = core.lower().rstrip("?!")
    if lowered in _LITERALS or lowered in _TYPE_NAMES or re.match(r"[a-z][a-z0-9+.\-]{0,30}://", lowered):
        return False
    if _DOTTED.fullmatch(core):                                   # BuildConfig.API_KEY、process.env.TOKEN
        return False
    if re.fullmatch(r"[A-Za-z_]\w*", core) and (core == name or (_is_cred_name(core) and not re.search(r"\d", core))):
        return False                                              # password=password、token=apiToken、{"password", "passwd"}（名稱）
    if quoted and (_ENV_NAME.fullmatch(core) or re.fullmatch(r"[a-z]+(?:_[a-z]+)+", core)):
        return False                                              # "GITEA_TOKEN"、"cache_read_input_tokens" 是名稱，不是值
    if kind == ":" and not quoted and not at_line_start and re.fullmatch(r"[A-Z][A-Za-z]*[?!]?", core):
        return False                                              # fun login(password: Password)
    has_digit, has_letter = bool(re.search(r"\d", core)), bool(re.search(r"[A-Za-z]", core))
    if kind == "space" and not quoted:                            # .netrc、aws configure set …：要像密碼才算
        return len(core) >= 8 and has_digit and has_letter
    strong = _is_strong_name(name)
    if core.isdigit() and not strong:                             # max_tokens=4096
        return False
    if strong:                                                    # 密碼可以有空白（passphrase），但要夠長
        return len(core) >= (12 if " " in core else 6)
    if " " in core:                                               # token、key 不會有空白
        return False
    return (has_digit and has_letter and len(core) >= 6) or len(core) >= 16


def _redact_pairs(line: str) -> str:
    """找出「像憑證的名稱 + 分隔 + 值」，換掉值。涵蓋 ``NAME=值``、``name: 值``、``val apiKey: String = "…"``、
    ``storePassword 'x'``、``put("token", "x")``、``buildConfigField("String", "API_KEY", "\\"x\\"")``、連線字串的 ``Password=x;``、
    句子中間的 ``DB_PASSWORD=x``、``.netrc`` 的 ``password x``（需求來源：獨立複查第 A 則）。"""
    spans: List[Tuple[int, int]] = []
    last_end = -1
    for match in _IDENT.finditer(line):
        name = match.group(0)
        if match.start() < last_end or not _is_cred_name(name):
            continue
        after = _AFTER.match(line, match.end())
        if after is None:
            continue
        sep = after.group("sep")
        kind = "=" if after.group("type") is not None or "=" in sep else (
            ":" if ":" in sep else ("," if "," in sep else "space"))
        quoted = after.group("q") is not None
        if kind == "," and not (after.group("close") and quoted):   # 逗號只在 put("token", "x") 這種名稱有引號的寫法算
            continue
        value_group = "qv" if quoted else "bare"
        if not quoted and line[after.end("bare"):after.end("bare") + 1] in ("(", "["):
            continue                                                 # hashed_password = _sha512_hex(…)：是函式呼叫
        prefix = line[:match.start()].strip().strip("-").strip()
        at_line_start = prefix in ("", "export")
        if _value_is_secret(name, kind, after.group(value_group), quoted, at_line_start):
            spans.append((after.start(value_group), after.end(value_group)))
            last_end = after.end(value_group)
    for start, end in reversed(spans):
        line = line[:start] + placeholder("憑證") + line[end:]
    return line


# XML：<password>…</password>、<string name="facebook_client_token">…</string>、<add key="ApiKey" value="…"/>
_XML_ELEMENT = re.compile(r"<([\w.\-:]{1,60})((?:\s[^<>]{0,200})?)>([^<>\n]{1,300})</\1\s*>")
_XML_NAME_ATTR = re.compile(r"""\b(?:name|key)\s*=\s*["']([^"']{1,100})["']""")
_XML_KEY_VALUE = re.compile(r"""(\b(?:key|name)\s*=\s*["']([^"']{1,100})["']\s{1,4}value\s*=\s*["'])([^"']{1,300})(["'])""")


def _redact_xml(line: str) -> str:
    def element(match: "re.Match[str]") -> str:
        tag, attrs, value = match.group(1), match.group(2), match.group(3)
        named = _XML_NAME_ATTR.search(attrs or "")
        name = named.group(1) if named else tag.rsplit(":", 1)[-1]
        if _is_cred_name(name) and _value_is_secret(name, "=", value, True, False):
            return f"<{tag}{attrs}>{placeholder('憑證')}</{tag}>"
        return match.group(0)

    def key_value(match: "re.Match[str]") -> str:
        if _is_cred_name(match.group(2)) and _value_is_secret(match.group(2), "=", match.group(3), True, False):
            return match.group(1) + placeholder("憑證") + match.group(4)
        return match.group(0)

    line = _XML_ELEMENT.sub(element, line)
    return _XML_KEY_VALUE.sub(key_value, line)


def _redact_line(line: str) -> str:
    """一行裡的 token、標頭、XML 與「名稱 + 值」。只換掉值，名稱留著（讀的人才知道那裡原本是什麼）。"""
    for kind, pattern in _TOKEN_PATTERNS:
        line = pattern.sub(placeholder(kind), line)
    for kind, pattern in _VALUE_PATTERNS:
        line = pattern.sub(lambda m, k=kind: m.group(1) + placeholder(k) + (m.group(3) if m.re.groups >= 3 else ""), line)
    line = _redact_xml(line)
    return _redact_pairs(line)


# --------------------------------------------------------------------------- 對外的函式


def redact_lines(lines: List[str]) -> List[str]:
    """遮掉一串原始的行（還沒加行號、還沒切片段）。行數不變，所以之後加的行號仍然對得上。"""
    out = list(lines)
    done = [False] * len(out)
    _mark_pem_blocks(out, done)
    _mark_orphan_ends(out, done)
    _mark_base64_runs(out, done)
    for index, line in enumerate(out):
        if not done[index]:
            out[index] = _redact_line(line)
    return out


def redact_text(text: str) -> str:
    """遮掉一段沒有行號的文字（PR 描述、問題、AI 先前寫的意見）。"""
    if not text:
        return text
    return "\n".join(redact_lines(text.split("\n")))


# 送出前那一道要先拿掉的行首：完整內容的「  12│」、diff 的「   舊3     新4 + 」
_PREFIXES = (re.compile(r"^( *\d+│)"), re.compile(r"^( *(?:舊\d+)? +(?:新\d+)? [ +\-] )"))
_STRONG_MARKERS = {"Possible AWS Access Key", "Private key block"}


def _split_prefix(line: str) -> Tuple[str, str]:
    for pattern in _PREFIXES:
        match = pattern.match(line)
        if match:
            return match.group(1), line[match.end():]
    return "", line


def redact_formatted(text: str) -> str:
    """對排好、帶行號的整段文字再遮一次（送出前的保險）。遮過的文字再遮一次結果不變。"""
    if not text:
        return text
    pairs = [_split_prefix(line) for line in text.split("\n")]
    bodies = redact_lines([body for _, body in pairs])
    lines = [prefix + body for (prefix, _), body in zip(pairs, bodies)]
    result = "\n".join(lines)
    # 最後一道：共用腳本還認得出金鑰的格式，就把那一整行換掉
    if _STRONG_MARKERS & set(detect_sensitive_markers(result)):
        lines = [
            (prefix + placeholder("憑證")) if _STRONG_MARKERS & set(detect_sensitive_markers(line)) else line
            for (prefix, _), line in zip(pairs, lines)
        ]
        result = "\n".join(lines)
    return result


def count(texts: Iterable[Optional[str]]) -> Dict[str, object]:
    """數送出去的文字裡遮了幾處，回傳 ``{"count": 幾處, "kinds": {種類: 幾處}}``。"""
    kinds: Dict[str, int] = {}
    for text in texts:
        for kind in PLACEHOLDER_RE.findall(text or ""):
            kinds[kind] = kinds.get(kind, 0) + 1
    return {"count": sum(kinds.values()), "kinds": kinds}
