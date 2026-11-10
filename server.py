"""Read-only remote MCP server for NCKU Moodle (streamable HTTP).

Secrets come only from environment variables:
  MOODLE_TOKEN  - Moodle mobile web service token
  MCP_SECRET    - random path segment; MCP endpoint is /mcp/{MCP_SECRET}
"""
from __future__ import annotations

import asyncio
import hmac
import io
import logging
import os
import time
from collections import OrderedDict
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import httpx
from mcp.server.fastmcp import FastMCP
from starlette.responses import PlainTextResponse, Response

MOODLE_HOST = "moodle.ncku.edu.tw"
REST_URL = f"https://{MOODLE_HOST}/webservice/rest/server.php"
TZ = ZoneInfo("Asia/Taipei")
PAGE_CHARS = 15000
CACHE_LIMIT = 50 * 1024 * 1024          # ~50MB of extracted text
MAX_DOWNLOAD = 40 * 1024 * 1024         # refuse files larger than 40MB

# Only read-only web service functions may ever be called.
ALLOWED_FUNCTIONS = frozenset({
    "core_webservice_get_site_info",
    "core_enrol_get_users_courses",
    "core_course_get_contents",
    "mod_assign_get_assignments",
    "core_calendar_get_action_events_by_timesort",
    "gradereport_overview_get_course_grades",
    "gradereport_user_get_grade_items",
    "mod_forum_get_forums_by_courses",
    "mod_forum_get_forum_discussions",
    "mod_assign_get_submission_status",
})
# The separate attendance-service token may only call these (it also grants write functions
# such as mod_attendance_update_user_status, which must never be used).
ATTENDANCE_FUNCTIONS = frozenset({
    "mod_attendance_get_courses_with_today_sessions",
    "mod_attendance_get_session",
})

def _load_dotenv(path: str = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")) -> None:
    """Local dev only: load KEY=VALUE lines from .env without overriding real env vars."""
    if os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_dotenv()
MOODLE_TOKEN = os.environ.get("MOODLE_TOKEN", "").strip()
MCP_SECRET = os.environ.get("MCP_SECRET", "").strip()
ATTENDANCE_TOKEN = os.environ.get("ATTENDANCE_TOKEN", "").strip()

# httpx logs full request URLs (which may contain the token) at INFO level.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("moodle-mcp")


def redact(text: object) -> str:
    s = str(text)
    for secret in (MOODLE_TOKEN, MCP_SECRET, ATTENDANCE_TOKEN):
        if secret:
            s = s.replace(secret, "***")
    return s


class MoodleError(Exception):
    pass


def _flatten(prefix: str, value, out: list[tuple[str, str]]) -> None:
    """Encode nested params the way Moodle REST expects: a[0][b]=..."""
    if isinstance(value, dict):
        for k, v in value.items():
            _flatten(f"{prefix}[{k}]" if prefix else k, v, out)
    elif isinstance(value, (list, tuple)):
        for i, v in enumerate(value):
            _flatten(f"{prefix}[{i}]", v, out)
    else:
        out.append((prefix, str(int(value)) if isinstance(value, bool) else str(value)))


async def call(wsfunction: str, *, attendance: bool = False, **params):
    """Call a whitelisted read-only wsfunction with the mobile token (or the attendance token)."""
    allowed, token, env = ((ATTENDANCE_FUNCTIONS, ATTENDANCE_TOKEN, "ATTENDANCE_TOKEN") if attendance
                           else (ALLOWED_FUNCTIONS, MOODLE_TOKEN, "MOODLE_TOKEN"))
    if wsfunction not in allowed:
        raise MoodleError(f"{wsfunction} 不在唯讀白名單內,拒絕呼叫")
    if not token:
        raise MoodleError(f"伺服器尚未設定 {env} 環境變數")
    data: list[tuple[str, str]] = [
        ("wstoken", token), ("wsfunction", wsfunction), ("moodlewsrestformat", "json")]
    _flatten("", params, data)
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            # POST body keeps the token out of URLs (and therefore out of logs/errors).
            r = await client.post(REST_URL, content=urlencode(data),
                                  headers={"Content-Type": "application/x-www-form-urlencoded"})
            r.raise_for_status()
            result = r.json()
    except httpx.HTTPError as e:
        raise MoodleError(f"連線 Moodle 失敗:{type(e).__name__}: {redact(e)}") from None
    except ValueError:
        raise MoodleError("Moodle 回傳的不是 JSON(可能被防火牆或登入頁攔截)") from None
    if isinstance(result, dict) and "exception" in result:
        code = result.get("errorcode", "")
        msg = redact(result.get("message", ""))
        if code == "accessexception":
            raise MoodleError(
                f"學校的 Moodle 沒有開放 {wsfunction} 給這個 token(accessexception)。"
                f"這是校方 web service 權限設定,無法從這裡解決。原始訊息:{msg}")
        if code == "invalidtoken":
            raise MoodleError(f"Moodle token 無效或已被重設,請更新 {env}")
        raise MoodleError(f"Moodle 錯誤 {code}:{msg}")
    return result


def fmt_time(ts) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(int(ts), TZ).strftime("%Y-%m-%d %H:%M (%a)")


def fmt_size(n) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024


def html_to_text(html: str | None, keep_links: bool = False) -> str:
    """Strip Moodle HTML to readable plain text (optionally keeping link/image URLs)."""
    import html as htmllib
    import re
    if not html:
        return ""
    s = re.sub(r"(?is)<(script|style).*?</\1>", "", html)
    if keep_links:
        def _a(m):
            href, text = m.group(1), re.sub(r"<[^>]+>", "", m.group(2)).strip()
            return f"{text} ({href})" if text and text != href else href
        s = re.sub(r'(?is)<a\s[^>]*?href\s*=\s*["\']([^"\']+)["\'][^>]*>(.*?)</a>', _a, s)
        s = re.sub(r'(?is)<img\s[^>]*?src\s*=\s*["\']([^"\']+)["\'][^>]*>', r"[圖片: \1]", s)
    s = re.sub(r"(?i)<br\s*/?>|</(p|div|li|h\d|tr)>", "\n", s)
    s = re.sub(r"(?i)<li[^>]*>", "• ", s)
    s = htmllib.unescape(re.sub(r"<[^>]+>", "", s)).replace("\xa0", " ")
    return re.sub(r"\n\s*\n+", "\n", re.sub(r"[ \t]+", " ", s)).strip()


async def gather_limited(coros, limit: int = 8):
    sem = asyncio.Semaphore(limit)

    async def run(c):
        async with sem:
            try:
                return await c
            except MoodleError as e:
                return e
    return await asyncio.gather(*(run(c) for c in coros))


_userid: int | None = None


async def my_userid() -> int:
    global _userid
    if _userid is None:
        _userid = int((await call("core_webservice_get_site_info"))["userid"])
    return _userid


async def my_courses() -> dict[int, str]:
    courses = await call("core_enrol_get_users_courses", userid=await my_userid())
    return {int(c["id"]): c.get("fullname", "") for c in courses}


def safe_tool(fn):
    """Turn any exception into a readable, token-free message instead of crashing."""
    import functools

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        try:
            return await fn(*args, **kwargs)
        except MoodleError as e:
            return f"⚠️ {redact(e)}"
        except Exception as e:  # noqa: BLE001
            log.warning("tool %s failed: %s", fn.__name__, redact(repr(e)))
            return f"⚠️ 發生錯誤:{type(e).__name__}: {redact(e)}"
    return wrapper


mcp = FastMCP(
    "ncku-moodle",
    instructions="唯讀存取成大 Moodle:課程、講義、作業(含繳交狀態)、成績、公告與行事曆。先用 list_courses 取得 course_id。",
    host="0.0.0.0",
    port=int(os.environ.get("PORT", "8000")),
    streamable_http_path=f"/mcp/{MCP_SECRET}",
    stateless_http=True,
    json_response=True,
    log_level="WARNING",
)


@mcp.tool()
@safe_tool
async def list_courses() -> str:
    """列出我在成大 Moodle 修的所有課程(含 course_id)。"""
    courses = await call("core_enrol_get_users_courses", userid=await my_userid())
    if not courses:
        return "沒有找到任何課程。"
    lines = [f"共 {len(courses)} 門課:"]
    for c in sorted(courses, key=lambda c: -(c.get("startdate") or 0)):
        lines.append(f"- [{c['id']}] {c.get('fullname')} ({c.get('shortname')})")
    return "\n".join(lines)


@mcp.tool()
@safe_tool
async def list_materials(course_id: int) -> str:
    """依章節列出課程的所有模組與檔案(檔名、fileurl、大小、修改時間)。fileurl 可交給 read_file。"""
    sections = await call("core_course_get_contents", courseid=course_id)
    lines: list[str] = []
    for sec in sections:
        mods = sec.get("modules") or []
        if not mods:
            continue
        lines.append(f"\n## {sec.get('name') or '(未命名章節)'}")
        for m in mods:
            lines.append(f"- [{m.get('modname')}] {m.get('name')}")
            for f in m.get("contents") or []:
                if f.get("type") == "file":
                    lines.append(
                        f"    • {f.get('filename')} | {fmt_size(f.get('filesize'))} | "
                        f"{fmt_time(f.get('timemodified'))}\n      {f.get('fileurl')}")
                elif f.get("type") == "url":
                    lines.append(f"    • 連結:{f.get('fileurl')}")
    return "\n".join(lines).strip() or "這門課沒有任何模組。"


# ---------- file reading ----------
_cache: OrderedDict[str, tuple[str, str]] = OrderedDict()   # key -> (filename, text)
_cache_bytes = 0


def _cache_get(key: str):
    if key in _cache:
        _cache.move_to_end(key)
        return _cache[key]
    return None


def _cache_put(key: str, value: tuple[str, str]) -> None:
    global _cache_bytes
    size = len(value[1].encode())
    if size > CACHE_LIMIT:
        return
    _cache[key] = value
    _cache_bytes += size
    while _cache_bytes > CACHE_LIMIT:
        _, old = _cache.popitem(last=False)
        _cache_bytes -= len(old[1].encode())


def _ppsx_to_pptx(data: bytes) -> bytes:
    """A .ppsx is a .pptx with a different main content type; patch it so python-pptx accepts it."""
    import zipfile
    src, out = zipfile.ZipFile(io.BytesIO(data)), io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for item in src.infolist():
            content = src.read(item.filename)
            if item.filename == "[Content_Types].xml":
                content = content.replace(b"slideshow.main+xml", b"presentation.main+xml")
            dst.writestr(item, content)
    return out.getvalue()


SCAN_WARNING = "⚠️ 這份 PDF 可能是掃描檔,文字無法抽取,請直接下載檔案上傳給 Claude 看。"
EMPTY_WARNING = "⚠️ 這份檔案抽不到任何文字(可能全是圖片),請直接下載檔案上傳給 Claude 看。"


def _extract(filename: str, data: bytes) -> str | None:
    ext = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""
    if ext == "pdf":
        from pypdf import PdfReader
        pages = [p.extract_text() or "" for p in PdfReader(io.BytesIO(data)).pages]
        text = "\n\n".join(f"--- 第 {i} 頁 ---\n{t}" for i, t in enumerate(pages, 1))
        avg = sum(len(t.strip()) for t in pages) / max(1, len(pages))
        return f"{SCAN_WARNING}\n\n{text}" if avg < 50 else text
    if ext in ("pptx", "ppsx"):
        from pptx import Presentation
        if ext == "ppsx":
            data = _ppsx_to_pptx(data)
        out, total = [], 0
        for i, slide in enumerate(Presentation(io.BytesIO(data)).slides, 1):
            texts = [sh.text_frame.text for sh in slide.shapes if sh.has_text_frame and sh.text_frame.text.strip()]
            if slide.has_notes_slide and slide.notes_slide.notes_text_frame.text.strip():
                texts.append("[備註] " + slide.notes_slide.notes_text_frame.text)
            total += sum(len(t.strip()) for t in texts)
            out.append(f"--- 投影片 {i} ---\n" + "\n".join(texts))
        text = "\n\n".join(out)
        return f"{EMPTY_WARNING}\n\n{text}" if total == 0 else text
    if ext == "docx":
        from docx import Document
        doc = Document(io.BytesIO(data))
        parts = [p.text for p in doc.paragraphs if p.text.strip()]
        for t in doc.tables:
            for row in t.rows:
                parts.append(" | ".join(c.text for c in row.cells))
        text = "\n".join(parts)
        return text if text.replace("|", "").strip() else EMPTY_WARNING
    return None


def _normalize_url(file_url: str) -> tuple[str, str]:
    """Validate host and return (cache_key_url, download_url_with_token)."""
    u = urlsplit(file_url.strip())
    if u.scheme != "https" or (u.hostname or "").lower() != MOODLE_HOST or u.port not in (None, 443):
        raise MoodleError(f"只接受 https://{MOODLE_HOST}/ 的檔案網址,已拒絕")
    path = u.path
    if path.startswith("/pluginfile.php/"):
        path = "/webservice" + path
    if not path.startswith("/webservice/pluginfile.php/"):
        raise MoodleError("只接受 Moodle pluginfile 檔案網址(請用 list_materials 給的 fileurl)")
    query = [(k, v) for k, v in parse_qsl(u.query) if k not in ("token", "wstoken")]
    clean = urlunsplit(("https", MOODLE_HOST, path, urlencode(query), ""))
    download = urlunsplit(("https", MOODLE_HOST, path, urlencode(query + [("token", MOODLE_TOKEN)]), ""))
    return clean, download


@mcp.tool()
@safe_tool
async def read_file(file_url: str, page: int = 1) -> str:
    """下載 Moodle 檔案並轉成文字(PDF/PPTX/PPSX/DOCX),每頁約 15000 字元。file_url 用 list_materials 給的網址。"""
    clean, download = _normalize_url(file_url)
    if not MOODLE_TOKEN:
        raise MoodleError("伺服器尚未設定 MOODLE_TOKEN 環境變數")
    filename = clean.split("?")[0].rsplit("/", 1)[-1]
    cached = _cache_get(clean)
    if cached is None:
        from urllib.parse import unquote
        filename = unquote(filename)
        if filename.lower().rsplit(".", 1)[-1] not in ("pdf", "pptx", "ppsx", "docx"):
            return f"不支援轉文字的格式:{filename}\n連結:{clean}"
        try:
            async with httpx.AsyncClient(timeout=60, follow_redirects=False) as client:
                async with client.stream("GET", download) as r:
                    if r.status_code != 200:
                        raise MoodleError(f"下載失敗,HTTP {r.status_code}")
                    ctype = r.headers.get("content-type", "")
                    buf = bytearray()
                    async for chunk in r.aiter_bytes():
                        buf.extend(chunk)
                        if len(buf) > MAX_DOWNLOAD:
                            raise MoodleError(f"檔案超過 {MAX_DOWNLOAD // 2**20}MB,不處理。連結:{clean}")
        except httpx.HTTPError as e:
            raise MoodleError(f"下載失敗:{type(e).__name__}: {redact(e)}") from None
        if "json" in ctype:
            raise MoodleError(f"Moodle 拒絕下載:{redact(bytes(buf[:300]).decode(errors='replace'))}")
        text = _extract(filename, bytes(buf))
        if text is None:
            return f"不支援轉文字的格式:{filename}\n連結:{clean}"
        cached = (filename, text)
        _cache_put(clean, cached)
    filename, text = cached
    total = max(1, -(-len(text) // PAGE_CHARS))
    if page < 1 or page > total:
        return f"頁碼超出範圍:{filename} 共 {total} 頁"
    chunk = text[(page - 1) * PAGE_CHARS: page * PAGE_CHARS]
    warn = next((w for w in (SCAN_WARNING, EMPTY_WARNING) if text.startswith(w)), None)
    if warn and page > 1:
        chunk = f"{warn}\n\n{chunk}"
    return f"《{filename}》第 {page}/{total} 頁\n\n{chunk}"


def _submission_label(status: dict | Exception | None) -> str:
    if status is None:
        return "—"
    if isinstance(status, Exception):
        return "查詢失敗"
    la = status.get("lastattempt") or {}
    if la.get("submissionsenabled") is False:
        return "免線上繳交"
    sub = la.get("submission") or la.get("teamsubmission") or {}
    return "已交" if sub.get("status") == "submitted" else "未交"


@mcp.tool()
@safe_tool
async def list_assignments(course_id: int | None = None) -> str:
    """列出作業、截止時間(Asia/Taipei)與已交/未交狀態。不給 course_id 則列出所有課程的作業。題目內容用 get_assignment 讀。"""
    params = {"courseids": [course_id]} if course_id else {}
    data = await call("mod_assign_get_assignments", **params)
    all_assigns = [a for c in data.get("courses", []) for a in c.get("assignments") or []]
    # Few assignments: check all. Many: only those not yet due or due within the past 7 days.
    now = int(time.time())
    check = [a for a in all_assigns
             if len(all_assigns) <= 40 or not a.get("duedate") or a["duedate"] >= now - 7 * 86400]
    results = await gather_limited(call("mod_assign_get_submission_status", assignid=a["id"]) for a in check)
    status = {a["id"]: r for a, r in zip(check, results)}
    lines = []
    for c in data.get("courses", []):
        assigns = c.get("assignments") or []
        if not assigns:
            continue
        lines.append(f"\n## [{c.get('id')}] {c.get('fullname')}")
        for a in sorted(assigns, key=lambda a: a.get("duedate") or 0):
            lines.append(f"- [{a['id']}] {a.get('name')}|截止:{fmt_time(a.get('duedate'))}"
                         f"|最後期限:{fmt_time(a.get('cutoffdate'))}|{_submission_label(status.get(a['id']))}")
    return "\n".join(lines).strip() or "沒有找到作業。"


def _file_lines(files: list | None) -> list[str]:
    """Same shape as list_materials so the fileurl can be passed straight to read_file."""
    return [f"- {f.get('filename')} | {fmt_size(f.get('filesize'))} | {fmt_time(f.get('timemodified'))}\n"
            f"    {f.get('fileurl')}" for f in files or [] if f.get("filename") not in (None, ".")]


@mcp.tool()
@safe_tool
async def get_assignment(assign_id: int) -> str:
    """讀取作業頁面的題目:說明文字(保留連結)、題目附件、說明內嵌檔案;Moodle 4.x 另含繳交時說明。附件 fileurl 可直接交給 read_file。"""
    courses = await my_courses()
    data = await call("mod_assign_get_assignments", courseids=list(courses))
    found = [(c, a) for c in data.get("courses", []) for a in c.get("assignments") or [] if a["id"] == assign_id]
    if not found:
        return (f"⚠️ 找不到作業 {assign_id}:它不在你修的課程裡,或 ID 有誤。"
                "請用 list_assignments 查作業 ID(每行開頭的 [數字])。")
    c, a = found[0]
    out = [f"# {a.get('name')}",
           f"課程:{c.get('fullname')}|作業 ID:{a['id']}|頁面:https://{MOODLE_HOST}/mod/assign/view.php?id={a.get('cmid')}",
           f"開放繳交:{fmt_time(a.get('allowsubmissionsfromdate'))}|截止:{fmt_time(a.get('duedate'))}"
           f"|最後期限:{fmt_time(a.get('cutoffdate'))}", "", "## 題目說明"]
    intro = html_to_text(a.get("intro"), keep_links=True)
    out.append(intro or "⚠️ 題目說明是空的。可能老師沒有寫在說明欄、題目放在附件裡,"
               "或作業設定為「開放繳交後才顯示說明」而目前還沒開放。")
    if "activity" in a:  # Moodle 4.x only
        out += ["", "## 繳交時顯示的說明(activity)",
                html_to_text(a.get("activity"), keep_links=True) or "(空)"]
    for title, key in (("題目附件", "introattachments"), ("說明內嵌檔案", "introfiles"),
                       ("繳交時說明的附件", "activityattachments")):
        lines = _file_lines(a.get(key))
        if lines:
            out += ["", f"## {title}(可用 read_file 讀取)"] + lines
    if not intro and not any(a.get(k) for k in ("introattachments", "introfiles", "activity", "activityattachments")):
        out += ["", "⚠️ 這份作業沒有任何說明文字或附件可讀,請到作業頁面確認。"]
    return "\n".join(out)


@mcp.tool()
@safe_tool
async def submission_status(assign_id: int) -> str:
    """查單一作業的繳交狀態:是否已交、繳交時間、是否遲交、評分狀態、分數與老師回饋。assign_id 見 list_assignments 的 [數字]。"""
    s, assigns = await asyncio.gather(call("mod_assign_get_submission_status", assignid=assign_id),
                                      call("mod_assign_get_assignments"))
    a = next((x for c in assigns.get("courses", []) for x in c.get("assignments") or []
              if x["id"] == assign_id), {})
    la = s.get("lastattempt") or {}
    sub = la.get("submission") or la.get("teamsubmission") or {}
    submitted = sub.get("status") == "submitted"
    due = la.get("extensionduedate") or a.get("duedate") or 0
    t_sub = sub.get("timemodified") if submitted else None
    if not submitted:
        late = "已逾期" if due and time.time() > due else "—"
    else:
        late = "是" if due and t_sub and t_sub > due else "否"
    grading = {"graded": "已評分", "notgraded": "未評分", "released": "已公布"}.get(
        la.get("gradingstatus"), la.get("gradingstatus") or "—")
    fb = s.get("feedback") or {}
    if fb.get("gradeddate") and html_to_text(fb.get("gradefordisplay")) not in ("", "-"):
        grading = "已評分"  # Moodle may still report "notgraded" when the grade came from the gradebook
    comments = []
    for p in fb.get("plugins") or []:
        for ef in p.get("editorfields") or []:
            if html_to_text(ef.get("text")):
                comments.append(html_to_text(ef.get("text")))
    lines = [
        f"作業:{a.get('name', assign_id)}",
        f"截止:{fmt_time(due)}",
        f"是否已交:{'已交' if submitted else ('免線上繳交' if la.get('submissionsenabled') is False else '未交')}",
        f"繳交時間:{fmt_time(t_sub)}",
        f"是否遲交:{late}",
        f"評分狀態:{grading}",
        f"分數:{html_to_text(fb.get('gradefordisplay')) or '未評分'}",
        f"評分時間:{fmt_time(fb.get('gradeddate'))}",
        f"老師回饋:{chr(10).join(comments) or '(無)'}",
    ]
    return "\n".join(lines)


@mcp.tool()
@safe_tool
async def grades_overview() -> str:
    """列出每門課的目前總成績。"""
    data, names = await asyncio.gather(call("gradereport_overview_get_course_grades"), my_courses())
    lines = ["各課程目前總成績:"]
    for g in data.get("grades", []):
        cid = int(g["courseid"])
        grade = g.get("grade")
        lines.append(f"- [{cid}] {names.get(cid, '(未知課程)')}:{grade if grade not in (None, '', '-') else '未評分'}")
    return "\n".join(lines) if len(lines) > 1 else "沒有成績資料。"


def _num(v) -> str:
    return f"{float(v):g}" if v not in (None, "") else "?"


@mcp.tool()
@safe_tool
async def course_grades(course_id: int) -> str:
    """列出某門課每個成績項目的分數/滿分、百分比、權重與老師回饋。"""
    data = await call("gradereport_user_get_grade_items", courseid=course_id, userid=await my_userid())
    ugs = data.get("usergrades") or []
    if not ugs:
        return "這門課沒有成績資料。"
    lines = []
    for it in ugs[0].get("gradeitems") or []:
        kind = it.get("itemtype")
        name = it.get("itemname") or ("課程總成績" if kind == "course" else "(未命名)")
        if kind == "category":
            name = f"[分類] {name}"
        raw = it.get("graderaw")
        if raw is None:
            score = "未評分"
            pct = "—"
        else:
            score = f"{_num(raw)} / {_num(it.get('grademax'))}"
            pct = it.get("percentageformatted") or (
                f"{float(raw) / float(it['grademax']) * 100:.1f} %" if it.get("grademax") else "—")
        weight = it.get("weightformatted") or "—"
        line = f"- {name}|{score}|百分比:{pct}|權重:{weight}"
        fb = html_to_text(it.get("feedback"))
        if fb:
            line += f"\n    老師回饋:{fb}"
        lines.append(line)
    return "\n".join(lines)


@mcp.tool()
@safe_tool
async def announcements(course_id: int | None = None, limit: int = 10) -> str:
    """列出課程公告(公佈欄)的最新討論串。不給 course_id 則查所有課程並依時間排序。"""
    limit = max(1, min(int(limit), 50))
    names = await my_courses()
    cids = [course_id] if course_id else list(names)
    forums = await call("mod_forum_get_forums_by_courses", courseids=cids)
    news = [f for f in forums if f.get("type") == "news"]
    if not news:
        return "找不到公告區。"
    # sortorder 3 = newest created first; pinned posts always come first, so fetch extra
    results = await gather_limited(call("mod_forum_get_forum_discussions", forumid=f["id"],
                                        sortorder=3, page=0, perpage=limit + 10) for f in news)
    posts, errors = [], []
    for f, r in zip(news, results):
        if isinstance(r, Exception):
            errors.append(f"{names.get(int(f['course']), f['course'])}:{redact(r)}")
            continue
        for d in r.get("discussions") or []:
            posts.append((d.get("created") or d.get("timemodified") or 0, int(f["course"]), d))
    posts.sort(key=lambda p: p[0], reverse=True)
    lines = []
    for ts, cid, d in posts[:limit]:
        body = html_to_text(d.get("message"))
        if len(body) > 2000:
            body = body[:2000] + "…(已截斷)"
        lines.append(f"## {html_to_text(d.get('subject') or d.get('name'))}\n"
                     f"課程:{names.get(cid, cid)}|發文者:{(d.get('userfullname') or '').strip()}|"
                     f"時間:{fmt_time(ts)}\n{body}")
    if errors:
        lines.append("⚠️ 部分公告區讀取失敗:\n" + "\n".join(errors))
    return "\n\n".join(lines) or "沒有公告。"


@mcp.tool()
@safe_tool
async def upcoming_events(days: int = 14) -> str:
    """列出未來 N 天(預設 14 天)的行事曆待辦事件,例如作業截止、測驗。"""
    days = max(1, min(int(days), 180))
    now = int(time.time())
    data = await call("core_calendar_get_action_events_by_timesort",
                      timesortfrom=now, timesortto=now + days * 86400, limitnum=50)
    events = data.get("events", [])
    if not events:
        return f"未來 {days} 天沒有待辦事件。"
    lines = [f"未來 {days} 天共 {len(events)} 個事件:"]
    for e in events:
        course = (e.get("course") or {}).get("fullname", "")
        lines.append(f"- {fmt_time(e.get('timesort') or e.get('timestart'))}|{e.get('name')}|{course}")
    return "\n".join(lines)


async def _attendance_pages() -> dict[int, tuple[str, str, str]]:
    """attendance instance id -> (course name, activity name, view.php URL). Read-only."""
    names = await my_courses()
    contents = await gather_limited(call("core_course_get_contents", courseid=cid) for cid in names)
    pages = {}
    for cid, secs in zip(names, contents):
        if isinstance(secs, Exception):
            continue
        for sec in secs:
            for m in sec.get("modules") or []:
                if m.get("modname") == "attendance":
                    url = m.get("url") or f"https://{MOODLE_HOST}/mod/attendance/view.php?id={m['id']}"
                    pages[int(m["instance"])] = (names[cid], m.get("name", "點名"), url)
    return pages


@mcp.tool()
@safe_tool
async def attendance_links() -> str:
    """列出每門課「點名」活動頁面的直接連結(用瀏覽器打開即可簽到或看整學期出缺席紀錄)。"""
    pages = await _attendance_pages()
    if not pages:
        return "你的課程裡沒有找到點名活動。"
    lines = ["各課程點名頁面(可加到手機主畫面當捷徑):"]
    for course, name, url in sorted(pages.values()):
        lines.append(f"- {course}|{name}\n    {url}")
    return "\n".join(lines)


async def _my_attendance_status(session_id: int, uid: int) -> str:
    """Only my own status is extracted; the session payload may contain the whole class."""
    try:
        sess = await call("mod_attendance_get_session", attendance=True, sessionid=session_id)
    except MoodleError as e:
        return f"查不到({redact(e)[:60]})"
    statuses = {int(s["id"]): s for s in sess.get("statuses") or [] if "id" in s}
    mine = [x for x in sess.get("attendance_log") or [] if int(x.get("studentid", -1)) == uid]
    if not mine:
        return "尚無紀錄"
    st = statuses.get(int(mine[-1].get("statusid", -1)), {})
    label = st.get("description") or st.get("acronym") or f"狀態 {mine[-1].get('statusid')}"
    remarks = html_to_text(mine[-1].get("remarks"))
    return label + (f"(備註:{remarks})" if remarks else "")


@mcp.tool()
@safe_tool
async def attendance_today() -> str:
    """列出今天有點名的課程與場次:時間、老師是否已點名、能否自行簽到,以及我的出缺席狀態(查得到時)。"""
    uid = await my_userid()
    data = await call("mod_attendance_get_courses_with_today_sessions", attendance=True, userid=uid)
    if isinstance(data, dict):
        data = data.get("courses") or []
    lines = []
    pages = await _attendance_pages() if data else {}
    for c in data or []:
        for inst in c.get("attendance_instances") or []:
            link = pages.get(int(inst.get("id") or 0), ("", "", ""))[2]
            for s in inst.get("today_sessions") or []:
                start, dur = int(s.get("sessdate") or 0), int(s.get("duration") or 0)
                end = datetime.fromtimestamp(start + dur, TZ).strftime("%H:%M") if start else "?"
                desc = html_to_text(s.get("description"))
                lines.append(
                    f"- {c.get('fullname') or c.get('shortname')}|{inst.get('name')}\n"
                    f"    時間:{fmt_time(start)} ~ {end}"
                    f"|{'老師已點名' if int(s.get('lasttaken') or 0) else '老師尚未點名'}"
                    f"|{'開放自行簽到' if int(s.get('studentscanmark') or 0) else '不開放自行簽到'}\n"
                    f"    我的狀態:{await _my_attendance_status(int(s['id']), uid)}"
                    + (f"\n    說明:{desc[:200]}" if desc else "")
                    + (f"\n    點名頁面:{link}" if link else ""))
    return "今天有點名的場次:\n" + "\n".join(lines) if lines else "今天沒有任何點名場次。"


@mcp.custom_route("/health", methods=["GET", "HEAD"])
async def health(_request) -> Response:
    return Response(status_code=200)


def build_app():
    inner = mcp.streamable_http_app()
    mcp_path = f"/mcp/{MCP_SECRET}"

    async def app(scope, receive, send):
        """Allow only /health and the exact secret MCP path; everything else is 404."""
        if scope["type"] == "http":
            path = scope.get("path", "")
            if not (path == "/health" or hmac.compare_digest(path.rstrip("/").encode(), mcp_path.encode())):
                await PlainTextResponse("Not Found", status_code=404)(scope, receive, send)
                return
            if path != "/health":
                scope = dict(scope, path=mcp_path, raw_path=mcp_path.encode())
        await inner(scope, receive, send)
    return app


if __name__ == "__main__":
    import uvicorn
    if len(MCP_SECRET) < 32:
        raise SystemExit("MCP_SECRET 未設定或太短(至少 32 字元)")
    logging.basicConfig(level=logging.WARNING)
    # access_log=False: request paths contain MCP_SECRET and must never be logged.
    uvicorn.run(build_app(), host="0.0.0.0", port=int(os.environ.get("PORT", "8000")),
                access_log=False, proxy_headers=True, forwarded_allow_ips="*")
