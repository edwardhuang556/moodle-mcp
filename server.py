"""Read-only remote MCP server for NCKU Moodle (streamable HTTP).

Secrets come only from environment variables:
  MOODLE_TOKEN  - Moodle mobile web service token
  MCP_SECRET    - random path segment; MCP endpoint is /mcp/{MCP_SECRET}
"""
from __future__ import annotations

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

# httpx logs full request URLs (which may contain the token) at INFO level.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("moodle-mcp")


def redact(text: object) -> str:
    s = str(text)
    for secret in (MOODLE_TOKEN, MCP_SECRET):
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


async def call(wsfunction: str, **params):
    if wsfunction not in ALLOWED_FUNCTIONS:
        raise MoodleError(f"{wsfunction} 不在唯讀白名單內,拒絕呼叫")
    if not MOODLE_TOKEN:
        raise MoodleError("伺服器尚未設定 MOODLE_TOKEN 環境變數")
    data: list[tuple[str, str]] = [
        ("wstoken", MOODLE_TOKEN), ("wsfunction", wsfunction), ("moodlewsrestformat", "json")]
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
            raise MoodleError("Moodle token 無效或已被重設,請更新 MOODLE_TOKEN")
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
    instructions="唯讀存取成大 Moodle:課程、講義、作業與行事曆。先用 list_courses 取得 course_id。",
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
    info = await call("core_webservice_get_site_info")
    courses = await call("core_enrol_get_users_courses", userid=info["userid"])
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


def _extract(filename: str, data: bytes) -> str | None:
    ext = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""
    if ext == "pdf":
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(data))
        return "\n\n".join(f"--- 第 {i} 頁 ---\n{p.extract_text() or ''}"
                           for i, p in enumerate(reader.pages, 1))
    if ext in ("pptx", "ppsx"):
        from pptx import Presentation
        if ext == "ppsx":
            data = _ppsx_to_pptx(data)
        out = []
        for i, slide in enumerate(Presentation(io.BytesIO(data)).slides, 1):
            texts = [sh.text_frame.text for sh in slide.shapes if sh.has_text_frame and sh.text_frame.text]
            if slide.has_notes_slide and slide.notes_slide.notes_text_frame.text:
                texts.append("[備註] " + slide.notes_slide.notes_text_frame.text)
            out.append(f"--- 投影片 {i} ---\n" + "\n".join(texts))
        return "\n\n".join(out)
    if ext == "docx":
        from docx import Document
        doc = Document(io.BytesIO(data))
        parts = [p.text for p in doc.paragraphs if p.text]
        for t in doc.tables:
            for row in t.rows:
                parts.append(" | ".join(c.text for c in row.cells))
        return "\n".join(parts)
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
    if not text.strip():
        chunk = "(抽不到文字,可能是掃描檔或純圖片)"
    return f"《{filename}》第 {page}/{total} 頁\n\n{chunk}"


@mcp.tool()
@safe_tool
async def list_assignments(course_id: int | None = None) -> str:
    """列出作業與截止時間(Asia/Taipei)。不給 course_id 則列出所有課程的作業。"""
    params = {"courseids": [course_id]} if course_id else {}
    data = await call("mod_assign_get_assignments", **params)
    lines = []
    for c in data.get("courses", []):
        assigns = c.get("assignments") or []
        if not assigns:
            continue
        lines.append(f"\n## [{c.get('id')}] {c.get('fullname')}")
        for a in sorted(assigns, key=lambda a: a.get("duedate") or 0):
            lines.append(f"- {a.get('name')}|截止:{fmt_time(a.get('duedate'))}"
                         f"|最後期限:{fmt_time(a.get('cutoffdate'))}")
    return "\n".join(lines).strip() or "沒有找到作業。"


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
