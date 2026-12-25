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
import re
import tempfile
import time
import unicodedata
from collections import OrderedDict
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import httpx
from mcp.server.fastmcp import FastMCP, Image
from starlette.responses import PlainTextResponse, Response

MOODLE_HOST = "moodle.ncku.edu.tw"
REST_URL = f"https://{MOODLE_HOST}/webservice/rest/server.php"
TZ = ZoneInfo("Asia/Taipei")
PAGE_CHARS = 15000
CACHE_LIMIT = 50 * 1024 * 1024          # ~50MB of extracted text
MAX_DOWNLOAD = 200 * 1024 * 1024        # refuse files larger than 200MB
DISK_CACHE_LIMIT = 400 * 1024 * 1024    # downloaded files live on disk, not in memory (Render free: 512MB RAM)
DOWNLOAD_WAIT = 45                      # seconds before telling the caller to retry (download goes on)
MAX_FOUND = 40                          # results per find_materials call
ANNOUNCE_CHARS = 2000                   # longer announcements are cut; discussion_id gives the full text
IMAGE_MAX_EDGE = 1280                   # longest edge of images sent to Claude (~1.5k tokens each)
MAX_VIEW_PAGES = 5                      # pages (or slides) per view_page call
MAX_VIEW_IMAGES = 8                     # embedded pictures per view_page call for PPTX
IMAGE_EXTS = ("png", "jpg", "jpeg", "gif", "bmp", "tif", "tiff", "webp")
TEXT_EXTS = frozenset("""txt md markdown rst csv tsv log json yaml yml toml ini cfg conf xml html css js ts
    c h cc cpp cxx hpp hh py ipynb java go rs rb pl lua sh bash zsh sql r m tex s asm v sv cmake mk makefile
    dockerfile diff patch gitignore""".split())      # a file without extension is looked up by its name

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
    "mod_forum_get_forum_discussion_posts",
    "mod_assign_get_submission_status",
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


def _client(read_timeout: float) -> httpx.AsyncClient:
    """Moodle sometimes hangs on TCP connect: fail the connect fast and retry it twice.
    (transport retries only cover connection errors, so a request is never sent twice.)"""
    return httpx.AsyncClient(timeout=httpx.Timeout(read_timeout, connect=8),
                             transport=httpx.AsyncHTTPTransport(retries=2), follow_redirects=False)


NAME_KEYS = frozenset({"name", "fullname", "shortname", "filename", "itemname", "subject", "displayname"})


def _unescape_names(obj):
    """Moodle returns names HTML-escaped ("Chap 3 &amp; Calculus"); decode name-like fields only
    (HTML bodies such as intro/message are decoded later by html_to_text)."""
    import html as htmllib
    if isinstance(obj, list):
        return [_unescape_names(x) for x in obj]
    if isinstance(obj, dict):
        return {k: (htmllib.unescape(v) if k in NAME_KEYS and isinstance(v, str) else _unescape_names(v))
                for k, v in obj.items()}
    return obj


async def call(wsfunction: str, **params):
    """Call a whitelisted read-only wsfunction."""
    if wsfunction not in ALLOWED_FUNCTIONS:
        raise MoodleError(f"{wsfunction} 不在唯讀白名單內,拒絕呼叫")
    if not MOODLE_TOKEN:
        raise MoodleError("伺服器尚未設定 MOODLE_TOKEN 環境變數")
    data: list[tuple[str, str]] = [
        ("wstoken", MOODLE_TOKEN), ("wsfunction", wsfunction), ("moodlewsrestformat", "json")]
    _flatten("", params, data)
    try:
        async with _client(30) as client:
            # POST body keeps the token out of URLs (and therefore out of logs/errors).
            r = await client.post(REST_URL, content=urlencode(data),
                                  headers={"Content-Type": "application/x-www-form-urlencoded"})
            r.raise_for_status()
            result = r.json()
    except httpx.HTTPError as e:
        hint = "(Moodle 暫時連不上,稍後再試)" if isinstance(e, httpx.ConnectError | httpx.ConnectTimeout) else ""
        raise MoodleError(f"連線 Moodle 失敗{hint}:{type(e).__name__}: {redact(e)}") from None
    except ValueError:
        raise MoodleError("Moodle 回傳的不是 JSON(可能被防火牆或登入頁攔截)") from None
    if not (isinstance(result, dict) and "exception" in result):
        return _unescape_names(result)
    code = result.get("errorcode", "")
    msg = redact(result.get("message", ""))
    if code == "accessexception":
        raise MoodleError(
            f"學校的 Moodle 沒有開放 {wsfunction} 給這個 token(accessexception)。"
            f"這是校方 web service 權限設定,無法從這裡解決。原始訊息:{msg}")
    if code == "invalidtoken":
        raise MoodleError("Moodle token 無效、過期或已被重設,請到 Moodle 安全性金鑰頁面取得新的並更新 MOODLE_TOKEN")
    raise MoodleError(f"Moodle 錯誤 {code}:{msg}")


def fmt_time(ts) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(int(ts), TZ).strftime("%Y-%m-%d %H:%M (%a)")


def fmt_date(ts) -> str:
    return datetime.fromtimestamp(int(ts), TZ).strftime("%Y-%m-%d") if ts else "-"


def short_ref(url: str | None) -> str:
    """Moodle file URL -> short path that read_file/view_page accept back. Host, /webservice,
    ?forcedownload=1 and %-escapes are dropped, and so is "mod_resource/content" (most files):
      .../pluginfile.php/2184562/mod_resource/content/0/HW1.pdf -> 2184562/0/HW1.pdf
      .../pluginfile.php/2143813/mod_forum/attachment/657521/a.pdf -> 2143813/mod_forum/attachment/657521/a.pdf
    Any other URL is returned unchanged."""
    from urllib.parse import unquote
    if not url:
        return ""
    u = urlsplit(url)
    m = re.fullmatch(r"(?:/webservice)?/pluginfile\.php/(\d+/.+)", u.path)
    extra = [k for k, _ in parse_qsl(u.query) if k not in ("forcedownload", "token")]
    if (u.hostname or "").lower() != MOODLE_HOST or not m or extra:
        return url
    return unquote(re.sub(r"^(\d+)/mod_resource/content/(\d+)/", r"\1/\2/", m[1]))


def file_line(f: dict, indent: str = "") -> str:
    """One line per file; the path ends with the file name."""
    return f"{indent}• {short_ref(f.get('fileurl'))} ({fmt_size(f.get('filesize'))},{fmt_date(f.get('timemodified'))})"


def _squeeze(s: str | None) -> str:
    """Lower case, full-width -> half-width, no spaces or punctuation: for comparing names."""
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", s or "")).lower()


def titled_file_line(title: str | None, f: dict) -> str:
    """file_line() with the activity title in front, unless the file name already says it."""
    title = (title or "").strip()
    same = _squeeze(title) == _squeeze((f.get("filename") or "").rsplit(".", 1)[0])
    return file_line(f) if same else f"• {title}:{file_line(f)[2:]}"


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
            href, text = short_ref(m.group(1)), re.sub(r"<[^>]+>", "", m.group(2)).strip()
            return f"{text} ({href})" if text and text != href else href
        s = re.sub(r'(?is)<a\s[^>]*?href\s*=\s*["\']([^"\']+)["\'][^>]*>(.*?)</a>', _a, s)
        s = re.sub(r'(?is)<img\s[^>]*?src\s*=\s*["\']([^"\']+)["\'][^>]*>', lambda m: f"[圖片: {short_ref(m.group(1))}]", s)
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


def split_current(courses: list[dict], now: float | None = None) -> tuple[list[dict], list[dict]]:
    """(current, past) courses, by date, so nothing needs changing when a new semester starts.
    A course stays current for 30 days after it ends (final grades arrive late). Courses without an
    end date are assumed to last half a year. Between semesters, fall back to the latest ones."""
    now, day = now or time.time(), 86400

    def end(c):
        return c.get("enddate") or (c.get("startdate") or 0) + 184 * day
    current = [c for c in courses if end(c) + 30 * day >= now]
    if not current and courses:
        latest = max(c.get("startdate") or 0 for c in courses)
        current = [c for c in courses if (c.get("startdate") or 0) == latest]
    ids = {c["id"] for c in current}
    return current, [c for c in courses if c["id"] not in ids]


async def current_courses() -> dict[int, str]:
    """This semester's courses only: the default scope of tools called without a course_id."""
    courses = await call("core_enrol_get_users_courses", userid=await my_userid())
    return {int(c["id"]): c.get("fullname", "") for c in split_current(courses)[0]}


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
    instructions="唯讀存取成大 Moodle:課程、講義、作業(含繳交狀態)、我交出去的檔案內容、成績、公告與行事曆。先用 list_courses 取得 course_id。",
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
    """列出我在成大 Moodle 的課程(含 course_id),分本學期與過去學期。作業、公告、點名不給 course_id 時只查本學期。"""
    courses = await call("core_enrol_get_users_courses", userid=await my_userid())
    if not courses:
        return "沒有找到任何課程。"
    lines = []
    for title, group in zip(("本學期", "過去學期"), split_current(courses)):
        if group:
            lines.append(f"{title} {len(group)} 門課:")
            lines += [f"- [{c['id']}] {c.get('fullname')} ({c.get('shortname')})"
                      for c in sorted(group, key=lambda c: -(c.get("startdate") or 0))]
    return "\n".join(lines)


@mcp.tool()
@safe_tool
async def list_materials(course_id: int) -> str:
    """依章節列出課程的所有模組與檔案(大小、修改日期)。檔案以「2184562/0/檔名.pdf」這種路徑表示,整串原樣交給 read_file(轉文字)或 view_page(看圖,圖片檔也行)。"""
    sections = await call("core_course_get_contents", courseid=course_id)
    lines: list[str] = []
    for sec in sections:
        mods = sec.get("modules") or []
        if not mods:
            continue
        lines.append(f"\n## {sec.get('name') or '(未命名章節)'}")
        for m in mods:
            contents = m.get("contents") or []
            if m.get("modname") == "resource" and len(contents) == 1 and contents[0].get("type") == "file":
                lines.append(titled_file_line(m.get("name"), contents[0]))   # the usual case fits on one line
                continue
            lines.append(f"- [{m.get('modname')}] {m.get('name')}")
            for f in contents:
                if f.get("type") == "file":
                    lines.append(file_line(f, "  "))
                elif f.get("type") == "url":
                    lines.append(f"  • 連結:{f.get('fileurl')}")
    return "\n".join(lines).strip() or "這門課沒有任何模組。"


async def _announcement_files(cids: list[int]) -> list[tuple[int, str, dict]] | MoodleError:
    """(course_id, subject, file) for the attachments of each course's latest 50 announcements."""
    try:
        forums = await call("mod_forum_get_forums_by_courses", courseids=cids) if cids else []
    except MoodleError as e:
        return e
    news = [f for f in forums if f.get("type") == "news"]
    results = await gather_limited(call("mod_forum_get_forum_discussions", forumid=f["id"],
                                        sortorder=3, page=0, perpage=50) for f in news)
    if failed := next((r for r in results if isinstance(r, MoodleError)), None):
        return failed
    return [(int(f["course"]), d.get("subject") or d.get("name") or "", a)
            for f, r in zip(news, results) for d in r.get("discussions") or [] for a in d.get("attachments") or []]


@mcp.tool()
@safe_tool
async def find_materials(query: str = "", days: int | None = None, course_id: int | None = None) -> str:
    """跨課程找教材與公告附件,不用逐門 list_materials。query:關鍵字,比對章節、活動、公告標題與檔案名稱(不含檔案內文),空格分開的字都要符合。
    days:只列最近 N 天新增或修改的檔案,新的在前。兩者至少給一個;不給 course_id 則查本學期所有課程。
    不含作業的附件(用 get_assignment 查)。"""
    words = [w for w in map(_squeeze, query.split()) if w]
    if not words and not days:
        return "請給 query(關鍵字)或 days(最近幾天)。"
    since = time.time() - max(1, int(days)) * 86400 if days else 0
    names = await (my_courses() if course_id else current_courses())
    if course_id:
        names = {course_id: names.get(course_id, "")}
    contents, news = await asyncio.gather(
        gather_limited(call("core_course_get_contents", courseid=cid) for cid in names),
        _announcement_files(list(names)))
    found: list[tuple[int, int, str]] = []       # (course_id, file time, line)
    errors = [f"⚠️ 公告附件:{redact(news)}"] if isinstance(news, Exception) else []
    for cid, subject, f in [] if isinstance(news, Exception) else news:
        text, ts = _squeeze(subject) + " " + _squeeze(f.get("filename")), int(f.get("timemodified") or 0)
        if all(w in text for w in words) and ts >= since:
            found.append((cid, ts, "• [公告] " + titled_file_line(subject, f)[2:]))
    for (cid, name), secs in zip(names.items(), contents):
        if isinstance(secs, Exception):
            errors.append(f"⚠️ {name or cid}:{redact(secs)}")
            continue
        for sec in secs:
            for m in sec.get("modules") or []:
                about = _squeeze(sec.get("name")) + " " + _squeeze(m.get("name"))
                files = [f for f in m.get("contents") or [] if f.get("type") == "file"]
                for f in files:
                    text, ts = about + " " + _squeeze(f.get("filename")), int(f.get("timemodified") or 0)
                    if all(w in text for w in words) and ts >= since:
                        found.append((cid, ts, titled_file_line(m.get("name"), f)))
                if not files and not days and all(w in about for w in words):    # links, assignments, ...
                    link = next((f.get("fileurl") for f in m.get("contents") or []), None) or m.get("url") or ""
                    found.append((cid, 0, f"• [{m.get('modname')}] {m.get('name')} {link}".rstrip()))
    total = len(found)
    if days:
        found.sort(key=lambda x: -x[1])          # so the cut below keeps the newest of all courses
    lines = []
    for cid, name in names.items():
        if rows := [line for c, _, line in found[:MAX_FOUND] if c == cid]:
            lines += [f"\n## [{cid}] {name}", *rows]
    if total > MAX_FOUND:
        lines.append(f"\n(共 {total} 筆,只列前 {MAX_FOUND} 筆;請加關鍵字或 course_id 縮小範圍)")
    if not total:
        lines.append("沒有符合的教材。" + ("只比對名稱、不比對檔案內文;可換同義詞或中英文再試。" if words else ""))
    return "\n".join(lines + errors).strip()


# ---------- file reading ----------
_cache: OrderedDict[str, tuple[str, str, str]] = OrderedDict()   # key -> (filename, text, header)
_cache_bytes = 0
_disk_cache: OrderedDict[str, tuple[str, int]] = OrderedDict()   # key -> (path, size)
_disk_bytes = 0
_tmpdir = tempfile.TemporaryDirectory(prefix="moodle-mcp-")
_heavy_lock = asyncio.Lock()
_downloads: dict[str, asyncio.Task] = {}                         # key -> running download


def _cache_get(key: str):
    if key in _cache:
        _cache.move_to_end(key)
        return _cache[key]
    return None


def _cache_put(key: str, value: tuple[str, str, str]) -> None:
    global _cache_bytes
    size = len(value[1].encode())
    if size > CACHE_LIMIT:
        return
    _cache[key] = value
    _cache_bytes += size
    while _cache_bytes > CACHE_LIMIT:
        _, old = _cache.popitem(last=False)
        _cache_bytes -= len(old[1].encode())


def _disk_put(key: str, path: str, size: int) -> None:
    global _disk_bytes
    _disk_cache[key] = (path, size)
    _disk_bytes += size
    while _disk_bytes > DISK_CACHE_LIMIT and len(_disk_cache) > 1:
        _, (old, old_size) = _disk_cache.popitem(last=False)
        _disk_bytes -= old_size
        os.unlink(old)


def _drop_cached(key: str) -> None:
    """Forget a file, and everything read out of it if it's a zip."""
    global _cache_bytes, _disk_bytes
    for k in [k for k in _cache if k == key or k.startswith(key + "!/")]:
        _cache_bytes -= len(_cache.pop(k)[1].encode())
    for k in [k for k in _disk_cache if k == key or k.startswith(key + "!/")]:
        path, size = _disk_cache.pop(k)
        _disk_bytes -= size
        os.unlink(path)


def _open_pptx(path: str):
    """Open a .pptx/.ppsx without loading its pictures and videos (they can be 100MB+): each media
    file is replaced by "@<name in zip>", which _media_bytes() reads back when it's needed.
    A .ppsx only differs in its main content type; patch it so python-pptx accepts it."""
    import zipfile
    from pptx import Presentation
    out = io.BytesIO()
    with zipfile.ZipFile(path) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as dst:
        for name in src.namelist():
            if name.startswith(("ppt/media/", "ppt/embeddings/")):
                content = b"@" + name.encode()
            else:
                content = src.read(name)
                if name == "[Content_Types].xml":
                    content = content.replace(b"slideshow.main+xml", b"presentation.main+xml")
            dst.writestr(name, content)
    out.seek(0)
    return Presentation(out)


def _media_bytes(path: str, blob: bytes) -> bytes:
    """Real bytes of a picture from a presentation opened with _open_pptx."""
    import zipfile
    if not blob.startswith(b"@ppt/"):
        return blob
    with zipfile.ZipFile(path) as z:
        return z.read(blob[1:].decode())


async def _run_heavy(fn, *args):
    """Run file parsing in a worker thread, one at a time, and give the memory back afterwards.
    Parsed presentations are full of reference cycles, and glibc keeps freed memory; without this
    the process grows by tens of MB per file until it hits Render's 512MB limit."""
    def work():
        import ctypes
        import gc
        try:
            return fn(*args)
        finally:
            gc.collect()
            try:
                ctypes.CDLL("libc.so.6").malloc_trim(0)
            except (OSError, AttributeError):      # not glibc (macOS, Alpine)
                pass
    async with _heavy_lock:
        return await asyncio.to_thread(work)


def _shape_texts(shapes) -> list[str]:
    """Text of all shapes, including tables and shapes nested in groups."""
    from pptx.shapes.group import GroupShape        # sh.shape_type raises on unknown shapes
    out = []
    for sh in shapes:
        if isinstance(sh, GroupShape):
            out += _shape_texts(sh.shapes)
        elif getattr(sh, "has_table", False):
            rows = [" | ".join(" ".join(c.text.split()) for c in row.cells) for row in sh.table.rows]
            out += [x for x in rows if x.replace("|", "").strip()]
        elif sh.has_text_frame and sh.text_frame.text.strip():
            out.append(sh.text_frame.text)
    return out


SCAN_WARNING = "⚠️ 這份 PDF 可能是掃描檔,文字幾乎抽不到,請用 view_page 看圖(一次最多 5 頁,例如 pages=\"1-5\")。"
EMPTY_WARNING = "⚠️ 這份檔案抽不到任何文字(可能全是圖片),請用 view_page 看圖。"
MARK_IMAGE = "[本頁有圖]"
MARK_GARBLED = "[⚠️ 本頁文字可能有誤(公式或字型轉換失敗),建議用 view_page 確認]"
MARK_INK = "[本頁有手寫或繪圖內容:上面的文字抽不到手寫部分,或只有不可靠的 OCR 亂碼,請以 view_page 的圖為準]"


def _page_ranges(nums: list[int]) -> str:
    """[1,2,3,5,7,8] -> '1-3,5,7-8'"""
    out, i = [], 0
    while i < len(nums):
        j = i
        while j + 1 < len(nums) and nums[j + 1] == nums[j] + 1:
            j += 1
        out.append(str(nums[i]) if i == j else f"{nums[i]}-{nums[j]}")
        i = j + 1
    return ",".join(out)


def _parse_pages(spec: str | int, total: int) -> list[int]:
    """'3' / '3-5' / '2,4,7-9' -> sorted page numbers within 1..total."""
    nums: set[int] = set()
    for part in str(spec).replace(" ", "").replace("、", ",").replace("~", "-").split(","):
        if not part:
            continue
        a, _, b = part.partition("-")
        try:
            lo, hi = int(a), int(b or a)
        except ValueError:
            raise MoodleError(f"看不懂頁碼「{spec}」,請用 \"3\"、\"3-5\" 或 \"2,4,7\" 這種格式") from None
        if lo > hi:
            lo, hi = hi, lo
        nums.update(range(max(1, lo), min(total, hi) + 1))
    if not nums:
        raise MoodleError(f"頁碼「{spec}」超出範圍,這份檔案共 {total} 頁")
    return sorted(nums)


def _ok_char(cp: int) -> bool:
    """Scripts expected in course material. Others (Telugu, Tai Le, CJK Ext-A, CJK compatibility
    squares, Hangul...) in a Taiwanese handout almost always mean a broken font→Unicode mapping."""
    return (cp < 0x0250 or 0x02B0 <= cp < 0x0400 or 0x2000 <= cp < 0x2C00 or 0x2E80 <= cp < 0x2FE0
            or 0x3000 <= cp < 0x3130 or 0x4E00 <= cp < 0xA000 or 0xE000 <= cp < 0xFB00
            or 0xFE00 <= cp < 0xFE50 or 0xFF00 <= cp < 0xFFF0 or 0x1D400 <= cp < 0x1D800
            or 0x1F000 <= cp < 0x1FB00)


EQ_FONT = re.compile(r"Symbol|MT-?Extra|Math|^CM(MI|SY|EX)|Euclid|Italic", re.I)


def _columns_to_lines(rows: list[list]) -> list[str]:
    """Rows of [x0, x1, text] segments -> lines. When many rows split at the same x (two code
    boxes side by side, formula on the left and its explanation on the right), print the left
    column before the right one instead of interleaving them row by row. A row that crosses the
    gutter (a title, a full-width sentence) ends the two-column stretch."""
    from collections import Counter
    def join(segs):
        return "   ".join(sg[2].strip() for sg in segs)
    starts = Counter(round(sg[0] / 10) * 10 for row in rows if len(row) > 1 for sg in row[1:])
    if not starts or starts.most_common(1)[0][1] < 3:
        return [join(row) for row in rows]
    gutter = starts.most_common(1)[0][0] - 5
    out: list[str] = []
    left: list[str] = []
    right: list[str] = []
    for row in rows:
        if any(sg[0] < gutter < sg[1] for sg in row):
            out += left + right + [join(row)]
            left, right = [], []
            continue
        lpart = [sg for sg in row if sg[0] < gutter]
        rpart = [sg for sg in row if sg[0] >= gutter]
        if lpart:
            left.append(join(lpart))
        if rpart:
            right.append(join(rpart))
    return out + left + right


def _is_pua_or_space(t: str) -> bool:
    return all(c.isspace() or 0xE000 <= ord(c) < 0xF900 for c in t)


def _pdf_page_text(pg) -> tuple[str, bool]:
    """(text, garbled) for one PDF page.

    Text is rebuilt line by line from spans: spans whose vertical center falls inside a line's
    main text band join that line, ordered by x. Some PDFs (equation editors, slides exported
    from PowerPoint) place every symbol or word as its own span, even in reverse order; plain
    get_text() then prints one symbol per line. Sub/superscripts stay on their line.

    garbled = text that probably extracted wrongly, for a ⚠️ mark:
    - math fonts whose glyphs come out as ! " # $ (e.g. ½MR² -> '" # 𝑀𝑅#')
    - characters from scripts that don't belong (Chinese -> 'ᥦ౪㌶㐨㎈⛣')
    - words made almost entirely of Latin Extended letters ('Displacement' -> 'ŝƐƉůĂĐĞŵĞŶƚ')
    - equation-editor formulas (MathType / Equation Editor: Symbol, MT Extra, italic serif, each
      symbol a separate span): fractions, indices and vector arrows can't survive as plain text.
      (A "many short lines" rule misfires on code slides full of lone braces; fonts don't.)"""
    import pymupdf
    math_bad = rare = shifted = eq_bits = 0
    spans = []
    # TEXTFLAGS_TEXT: text only; the default "dict" also decodes every image (slow, memory-hungry)
    for block in pg.get_text("dict", flags=pymupdf.TEXTFLAGS_TEXT)["blocks"]:
        for line in block.get("lines", []):
            horizontal = abs(line["dir"][1]) < 0.1
            for sp in line["spans"]:
                t = sp["text"]
                if "Math" in sp["font"]:
                    math_bad += sum(t.count(c) for c in '!"#$%&')
                if 0 < len(t.strip()) <= 3 and EQ_FONT.search(sp["font"].split("+")[-1]):
                    eq_bits += 1
                rare += sum(1 for c in t if c == "\ufffd" or not (c.isspace() or _ok_char(ord(c))))
                for word in re.findall(r"[^\W\d_]{4,}", t):
                    ext = sum(1 for c in word if 0x0100 <= ord(c) < 0x0250)
                    shifted += ext >= 0.6 * len(word)
                if t.strip():
                    spans.append((sp, horizontal))

    # Group into lines. Biggest text first, so a line's band is its main text, not a subscript.
    lines: list[list] = []                       # [y0, y1, [spans]]
    for sp, horizontal in sorted(spans, key=lambda x: -x[0]["size"]):
        y0, y1 = sp["bbox"][1], sp["bbox"][3]
        cy, best = (y0 + y1) / 2, None
        if horizontal:
            for ln in lines:
                h = ln[1] - ln[0]
                if ln[0] - 0.15 * h <= cy <= ln[1] + 0.15 * h:
                    d = abs(cy - (ln[0] + ln[1]) / 2)
                    if best is None or d < best[0]:
                        best = (d, ln)
        if best:
            best[1][2].append(sp)
        else:
            lines.append([y0, y1, [sp]])
    rows = []                                    # each row: segments split at big gaps
    for _, _, sps in sorted(lines, key=lambda ln: (ln[0], ln[2][0]["bbox"][0])):
        sps.sort(key=lambda sp: sp["bbox"][0])
        segs: list[list] = []                    # [x0, x1, text]
        for sp in sps:
            t, (x0, _, x1, _) = sp["text"], sp["bbox"]
            if segs:
                gap, size = x0 - segs[-1][1], max(sp["size"], 1)
                if gap > 3 * size:               # separate column / text box
                    segs.append([x0, x1, t])
                    continue
                if gap > 0.15 * size and not segs[-1][2].endswith(" ") and not t.startswith(" "):
                    segs[-1][2] += " "
                segs[-1][2] += t
                segs[-1][1] = max(segs[-1][1], x1)
            else:
                segs.append([x0, x1, t])
        segs = [sg for sg in segs if not _is_pua_or_space(sg[2])]
        if segs:
            rows.append(segs)
    out = _columns_to_lines(rows)
    garbled = math_bad > 0 or rare >= 3 or shifted >= 2 or eq_bits >= 20
    return "\n".join(out), garbled


def _pdf_page_kind(pg) -> str | None:
    """'ink' for handwriting/heavy vector drawing, 'image' for real figures, None otherwise.
    Small images (logos, bullets) and plain layout rectangles don't count."""
    area = pg.rect.width * pg.rect.height or 1
    curves = lines = 0
    for d in pg.get_drawings():
        for it in d["items"]:
            if it[0] == "c":
                curves += 1
            elif it[0] in ("l", "qu"):
                lines += 1
    if curves >= 200:
        return "ink"
    if curves + lines >= 8:
        return "image"
    # get_image_info only reads placement; get_image_rects would decode every image (~270MB on a 14MB PDF).
    for info in pg.get_image_info():
        x0, y0, x1, y1 = info["bbox"]
        if (x1 - x0) * (y1 - y0) / area >= 0.02:
            return "image"
    return None


def _visual_header(image_pages: list[int], ink_pages: list[int], unit: str) -> str:
    lines = []
    if ink_pages:
        lines.append(f"✍️ 第 {_page_ranges(ink_pages)} {unit}有手寫或繪圖內容(常見於解答、板書),"
                     "文字抽取看不到或只有亂碼,請用 view_page 看圖為準。")
    if image_pages:
        lines.append(f"🖼️ 第 {_page_ranges(image_pages)} {unit}有圖片或圖表,需要時用 view_page 看"
                     "(pages 可給範圍,一次最多 5 {0})。".format(unit))
    return "\n".join(lines)


def _slide_pictures(shapes) -> list:
    """Picture shapes on a slide, including those nested in groups."""
    from pptx.shapes.group import GroupShape        # sh.shape_type raises on unknown shapes
    pics = []
    for sh in shapes:
        if isinstance(sh, GroupShape):
            pics.extend(_slide_pictures(sh.shapes))
        else:
            try:
                if sh.image.blob:                  # pictures and filled picture placeholders
                    pics.append(sh)
            except Exception:  # noqa: BLE001  (not a picture, empty placeholder, linked picture, ...)
                continue
    return pics


def _to_jpeg(pix) -> bytes:
    """Encode a rendered (RGB/gray, no alpha) PyMuPDF Pixmap as JPEG."""
    return pix.tobytes("jpeg", jpg_quality=80)


def _blob_to_jpeg(blob: bytes) -> bytes:
    """Any image PyMuPDF can read -> JPEG on a white background (transparent PNGs would turn black
    if the alpha were just dropped), longest edge <= IMAGE_MAX_EDGE."""
    import pymupdf
    w, h = (lambda p: (p.width, p.height))(pymupdf.Pixmap(blob))
    with pymupdf.open() as doc:
        pg = doc.new_page(width=w, height=h)
        pg.insert_image(pg.rect, stream=blob)
        zoom = min(1.0, IMAGE_MAX_EDGE / max(w, h))
        return _to_jpeg(pg.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False))


def _extract(filename: str, path: str) -> tuple[str, str] | None:
    """Returns (text, header); header lists warnings and pages that need view_page."""
    ext = filename.lower().rsplit(".", 1)[-1]       # "Makefile" -> "makefile"
    if ext == "pdf":
        import pymupdf
        with pymupdf.open(path, filetype="pdf") as doc:
            texts, garbled = map(list, zip(*(_pdf_page_text(pg) for pg in doc))) if doc.page_count else ([], [])
            scanned = sum(map(len, texts)) / max(1, len(texts)) < 50
            kinds = [None] * len(texts) if scanned else [_pdf_page_kind(pg) for pg in doc]
            if scanned:
                garbled = [False] * len(texts)
        if scanned:   # per-page marks would just be noise
            text = "\n\n".join(f"--- 第 {i} 頁 ---\n{t}" for i, t in enumerate(texts, 1))
            return text, f"{SCAN_WARNING}(共 {len(texts)} 頁)"
        out = []
        for i, (t, kind, bad) in enumerate(zip(texts, kinds, garbled), 1):
            mark = {"ink": f"\n{MARK_INK}", "image": f"\n{MARK_IMAGE}"}.get(kind, "")
            if bad:
                mark += f"\n{MARK_GARBLED}"
            out.append(f"--- 第 {i} 頁 ---\n{t}{mark}")
        header = _visual_header([i for i, k in enumerate(kinds, 1) if k == "image"],
                                [i for i, k in enumerate(kinds, 1) if k == "ink"], "頁")
        if bad_pages := [i for i, b in enumerate(garbled, 1) if b]:
            header += (f"\n⚠️ 第 {_page_ranges(bad_pages)} 頁的文字可能有誤(公式的上下標/分數,或字型轉換失敗的亂碼),"
                       "涉及這些頁的公式或數值請用 view_page 確認。")
        return "\n\n".join(out), header
    if ext in ("pptx", "ppsx"):
        out, total, pic_slides = [], 0, []
        for i, slide in enumerate(_open_pptx(path).slides, 1):
            texts = _shape_texts(slide.shapes)
            if slide.has_notes_slide and slide.notes_slide.notes_text_frame.text.strip():
                texts.append("[備註] " + slide.notes_slide.notes_text_frame.text)
            total += sum(len(t.strip()) for t in texts)
            if n_pic := len(_slide_pictures(slide.shapes)):
                texts.append(f"[本張有 {n_pic} 張圖片]")
                pic_slides.append(i)
            out.append(f"--- 投影片 {i} ---\n" + "\n".join(texts))
        header = _visual_header(pic_slides, [], "張投影片")
        if total == 0:
            header = f"{EMPTY_WARNING}\n{header}".strip()
        return "\n\n".join(out), header
    if ext == "docx":
        from docx import Document
        doc = Document(path)
        parts = [p.text for p in doc.paragraphs if p.text.strip()]
        for t in doc.tables:
            for row in t.rows:
                parts.append(" | ".join(c.text for c in row.cells))
        text = "\n".join(parts)
        n_img = sum(1 for r in doc.part.rels.values() if "image" in r.reltype)
        header = f"🖼️ 這份文件含 {n_img} 張圖片,用 view_page 看(pages 是第幾張圖,一次最多 5 張)。" if n_img else ""
        if not text.replace("|", "").strip():
            header = f"{EMPTY_WARNING}\n{header}".strip()
        return text, header
    if ext in TEXT_EXTS:
        with open(path, "rb") as f:
            return _decode_text(f.read()), ""
    return None


def _decode_text(raw: bytes) -> str:
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    for enc in ("utf-8-sig", "cp950"):               # cp950: files saved as Big5 on Chinese Windows
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            pass
    return raw.decode("utf-8", errors="replace")


def _zip_members(z) -> dict:
    """{readable name: ZipInfo} without folders and macOS clutter. Zips made on Windows may store
    names as Big5 without saying so; zipfile then decodes them as cp437 (mojibake)."""
    out = {}
    for info in z.infolist():
        name = info.filename
        if not info.flag_bits & 0x800:
            try:
                name = _decode_text(name.encode("cp437")).replace("\\", "/")
            except UnicodeEncodeError:
                pass
        name = unicodedata.normalize("NFC", name)
        if not (info.is_dir() or name.startswith("__MACOSX/") or name.rsplit("/", 1)[-1] == ".DS_Store"):
            out[name] = info
    return out


def _open_zip(path: str):
    import zipfile
    try:
        return zipfile.ZipFile(path)
    except zipfile.BadZipFile:
        raise MoodleError("這個 zip 打不開:檔案損毀,或其實不是 zip 格式") from None


def _zip_listing(ref: str, path: str) -> tuple[str, str]:
    with _open_zip(path) as z:
        members = _zip_members(z)
    lines = [f"• {ref}!/{name} ({fmt_size(i.file_size)}{',有密碼,無法讀取' if i.flag_bits & 1 else ''})"
             for name, i in members.items()]
    return "\n".join(lines), (f"壓縮檔內有 {len(lines)} 個檔案,整串路徑可直接交給 read_file / view_page"
                              "(影片等其他格式只能確認檔案存在):" if lines else "⚠️ 這個壓縮檔是空的。")


def _unzip_member(path: str, inner: str) -> tuple[str, int]:
    """Extract one file to the temp folder under a random name; returns (path, size)."""
    import zipfile
    with _open_zip(path) as z:
        info = _zip_members(z).get(unicodedata.normalize("NFC", inner))
        if info is None:
            raise MoodleError(f"壓縮檔裡沒有「{inner}」,請先用 read_file 讀壓縮檔本身看清單")
        if info.flag_bits & 1:
            raise MoodleError(f"「{inner}」有密碼保護,無法讀取")
        fd, out_path = tempfile.mkstemp(dir=_tmpdir.name)
        size = 0
        try:
            with os.fdopen(fd, "wb") as out, z.open(info) as src:
                while chunk := src.read(1 << 20):
                    size += len(chunk)
                    if size > MAX_DOWNLOAD:           # don't trust the size the zip declares
                        raise MoodleError(f"「{inner}」解壓縮後超過 {MAX_DOWNLOAD // 2**20}MB,不處理")
                    out.write(chunk)
        except BaseException as e:
            os.unlink(out_path)
            if isinstance(e, (zipfile.BadZipFile, NotImplementedError, EOFError)) or type(e).__name__ == "error":
                raise MoodleError(f"「{inner}」解壓縮失敗,檔案可能損毀:{e}") from None
            raise
    return out_path, size


def _split_member(ref: str) -> tuple[str, str] | None:
    """"…/hw.zip!/src/main.c" -> ("…/hw.zip", "src/main.c"); None if not inside a zip."""
    m = re.fullmatch(r"(?is)(.+\.zip)!/(.+)", ref.strip())
    return (m[1], m[2]) if m else None


def _file_key(ref: str) -> tuple[str, str]:
    """(cache key, file name) of a Moodle file or a file inside a zip."""
    from urllib.parse import unquote
    if member := _split_member(ref):
        return f"{_file_key(member[0])[0]}!/{member[1]}", member[1].rsplit("/", 1)[-1]
    clean = _normalize_url(ref)[0]
    return clean, unquote(clean.split("?")[0].rsplit("/", 1)[-1])


async def _fetch(ref: str) -> str:
    """Local path of a Moodle file or a file inside a zip."""
    if not MOODLE_TOKEN:
        raise MoodleError("伺服器尚未設定 MOODLE_TOKEN 環境變數")
    member = _split_member(ref)
    if not member:
        return await _download(*_normalize_url(ref))
    key = _file_key(ref)[0]
    if key not in _disk_cache:
        path, size = await _run_heavy(_unzip_member, await _fetch(member[0]), member[1])
        if key in _disk_cache:                       # a parallel call was faster
            os.unlink(path)
        else:
            _disk_put(key, path, size)
    _disk_cache.move_to_end(key)
    return _disk_cache[key][0]


def _normalize_url(file_url: str) -> tuple[str, str]:
    """Accept a short_ref path or a full URL; validate and return (cache_key_url, download_url_with_token)."""
    from urllib.parse import quote, unquote
    file_url = file_url.strip()
    if re.match(r"\d+/", file_url):
        ref = re.sub(r"^(\d+)/(\d+)/", r"\1/mod_resource/content/\2/", file_url)
        file_url = f"https://{MOODLE_HOST}/pluginfile.php/{quote(ref, safe='/')}"
    u = urlsplit(file_url)
    if u.scheme != "https" or (u.hostname or "").lower() != MOODLE_HOST or u.port not in (None, 443):
        raise MoodleError(f"只接受 https://{MOODLE_HOST}/ 的檔案網址或 list_materials 給的路徑,已拒絕")
    path = quote(unquote(u.path), safe="/")
    if ".." in path.split("/"):
        raise MoodleError("檔案路徑不合法,已拒絕")
    if path.startswith("/pluginfile.php/"):
        path = "/webservice" + path
    if not path.startswith("/webservice/pluginfile.php/"):
        raise MoodleError("只接受 Moodle pluginfile 檔案網址(請用 list_materials 給的路徑)")
    query = [(k, v) for k, v in parse_qsl(u.query) if k not in ("token", "wstoken", "forcedownload")]
    clean = urlunsplit(("https", MOODLE_HOST, path, urlencode(query), ""))
    download = urlunsplit(("https", MOODLE_HOST, path, urlencode(query + [("token", MOODLE_TOKEN)]), ""))
    return clean, download


async def _download(clean: str, download: str) -> str:
    """Path of the downloaded file. The download runs as its own task: if it takes too long the
    caller is asked to retry and finds the file ready, and parallel calls share one download."""
    if (hit := _disk_cache.get(clean)) is not None:
        _disk_cache.move_to_end(clean)
        return hit[0]
    task = _downloads.get(clean)
    if task is None:
        task = _downloads[clean] = asyncio.create_task(_download_to_disk(clean, download))

        def done(t):
            _downloads.pop(clean, None)
            t.cancelled() or t.exception()      # mark as retrieved even if nobody is waiting any more
        task.add_done_callback(done)
    try:
        return await asyncio.wait_for(asyncio.shield(task), DOWNLOAD_WAIT)
    except asyncio.TimeoutError:
        raise MoodleError("檔案較大,還在下載中,請過一會兒用同樣的參數再呼叫一次") from None


async def _download_to_disk(clean: str, download: str) -> str:
    too_big = f"檔案超過 {MAX_DOWNLOAD // 2**20}MB,不處理。連結:{clean}"
    fd, path = tempfile.mkstemp(dir=_tmpdir.name)
    size = 0
    try:
        with os.fdopen(fd, "wb") as out:
            async with _client(60) as client, client.stream("GET", download) as r:
                if r.status_code != 200:
                    raise MoodleError(f"下載失敗,HTTP {r.status_code}")
                if int(r.headers.get("content-length") or 0) > MAX_DOWNLOAD:
                    raise MoodleError(too_big)
                if "json" in r.headers.get("content-type", ""):
                    body = (await r.aread())[:300].decode(errors="replace")
                    raise MoodleError(f"Moodle 拒絕下載:{redact(body)}")
                async for chunk in r.aiter_bytes():
                    size += len(chunk)
                    if size > MAX_DOWNLOAD:
                        raise MoodleError(too_big)
                    out.write(chunk)
    except BaseException as e:
        os.unlink(path)
        if isinstance(e, httpx.HTTPError):
            raise MoodleError(f"下載失敗:{type(e).__name__}: {redact(e)}") from None
        raise
    _disk_put(clean, path, size)
    return path


@mcp.tool()
@safe_tool
async def read_file(file_url: str, page: int = 1, pages: str | int | None = None) -> str:
    """下載 Moodle 檔案並轉成文字(PDF/PPTX/PPSX/DOCX、程式碼與純文字檔;ZIP 會列出裡面的檔案),每段約 15000 字元,page 是第幾段。file_url 用其他工具列出的檔案路徑(完整網址也行)。
    開頭會列出哪些頁有圖片/手寫內容或文字可能有誤;需要時用 view_page 看圖。
    已知要看哪幾頁時給 pages(例如 "12-15"、"3,7"),只回傳那些 PDF 頁/投影片,比較省。"""
    key, filename = _file_key(file_url)
    cached = _cache_get(key)
    if cached is None:
        ext = filename.lower().rsplit(".", 1)[-1]
        if ext in IMAGE_EXTS:
            return f"《{filename}》是圖片檔,請用 view_page(file_url) 直接看圖。"
        if ext not in {"pdf", "pptx", "ppsx", "docx", "zip"} | TEXT_EXTS:
            return f"不支援轉文字的格式:{filename}\n連結:{key}"
        path = await _fetch(file_url)
        cached = (filename, *(await _run_heavy(_zip_listing, file_url.strip(), path) if ext == "zip"
                              else await _run_heavy(_extract, filename, path)))
        _cache_put(key, cached)
    filename, text, header = cached
    if pages is not None and str(pages).strip():
        blocks = re.split(r"\n\n(?=--- (?:第|投影片) \d+)", text)
        if len(blocks) < 2 and not blocks[0].startswith("--- "):
            return f"《{filename}》沒有分頁,不能用 pages,請改用 page(段落)。"
        nums = _parse_pages(pages, len(blocks))
        picked = "\n\n".join(blocks[n - 1] for n in nums)
        if len(picked) > PAGE_CHARS:
            picked = picked[:PAGE_CHARS] + "\n…(太長已截斷,請縮小 pages 範圍)"
        return "\n\n".join(x for x in (f"《{filename}》第 {_page_ranges(nums)} 頁(共 {len(blocks)} 頁)",
                                         header, picked) if x)
    chunks = _chunks(text)
    total = len(chunks)
    if page < 1 or page > total:
        return f"段落超出範圍:{filename} 共 {total} 段"
    chunk = chunks[page - 1]
    title = f"《{filename}》第 {page}/{total} 段"
    if total > 1:
        nums = re.findall(r"^--- (?:第|投影片) (\d+)", chunk, re.M)
        if nums:
            title += f"(第 {nums[0]}–{nums[-1]} {'張' if '投影片' in chunk[:20] else '頁'})"
        if page < total:
            title += f",下一段用 read_file(page={page + 1})"
    return "\n\n".join(x for x in (title, header, chunk) if x)


def _chunks(text: str) -> list[str]:
    """Split into ~PAGE_CHARS pieces at page/slide boundaries; hard-split only an oversized page."""
    parts = re.split(r"\n\n(?=--- (?:第|投影片) \d+)", text)
    out, cur = [], ""
    for part in parts:
        while len(part) > PAGE_CHARS:            # a single huge page (or a DOCX with no pages)
            if cur:
                out.append(cur)
                cur = ""
            out.append(part[:PAGE_CHARS])
            part = part[PAGE_CHARS:]
        if cur and len(cur) + 2 + len(part) > PAGE_CHARS:
            out.append(cur)
            cur = part
        else:
            cur = f"{cur}\n\n{part}" if cur else part
    if cur or not out:
        out.append(cur)
    return out


def _content_rect(pg):
    """Page area that has content, plus a small margin: cropping the white margins of A4 handouts
    gives larger, sharper text for the same image size (= same tokens)."""
    import pymupdf
    page = pg.rect
    box = pymupdf.Rect()
    for _kind, r in pg.get_bboxlog():
        r = pymupdf.Rect(r) & page
        if r.is_empty or (r.width > page.width * 0.97 and r.height > page.height * 0.97):
            continue                                   # full-page background
        box |= r
    if box.is_empty:
        return page
    box = (box + (-12, -12, 12, 12)) & page
    return box if box.width * box.height < page.width * page.height * 0.85 else page


def _render_view(ext: str, path: str, pages: str | int) -> tuple[list, int, list[int], list[int], str]:
    """CPU-heavy part of view_page (runs in a worker thread)."""
    import pymupdf
    out: list = []
    if ext == "pdf":
        with pymupdf.open(path, filetype="pdf") as doc:
            total = doc.page_count
            nums = _parse_pages(pages, total)
            shown = nums[:MAX_VIEW_PAGES]
            for n in shown:
                pg = doc[n - 1]
                clip = _content_rect(pg)
                zoom = min(3.0, IMAGE_MAX_EDGE / max(clip.width, clip.height))
                jpg = _to_jpeg(pg.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), clip=clip, alpha=False))
                out += [f"--- 第 {n} 頁 ---", Image(data=jpg, format="jpeg")]
        unit = "頁"
    elif ext == "docx":
        import zipfile
        with zipfile.ZipFile(path) as z:
            media = sorted((n for n in z.namelist() if n.startswith("word/media/")),
                           key=lambda n: [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", n)])
            total = len(media)
            if not total:
                raise MoodleError("這份 DOCX 沒有圖片,文字請用 read_file")
            nums = _parse_pages(pages, total)
            shown = nums[:MAX_VIEW_PAGES]
            for n in shown:
                out.append(f"--- 圖片 {n} ---")
                try:
                    out.append(Image(data=_blob_to_jpeg(z.read(media[n - 1])), format="jpeg"))
                except Exception:  # noqa: BLE001  (EMF/WMF)
                    out.append("(圖片格式無法轉換)")
        unit = "張圖"
    else:
        slides = _open_pptx(path).slides
        total = len(slides)
        nums = _parse_pages(pages, total)
        shown, budget, skipped = [], MAX_VIEW_IMAGES, 0
        for n in nums[:MAX_VIEW_PAGES]:
            pics = _slide_pictures(slides[n - 1].shapes)
            if pics and budget <= 0:
                break                              # leave this slide for the next call
            shown.append(n)
            if not pics:
                out.append(f"--- 投影片 {n}:沒有內嵌圖片 ---")
                continue
            out.append(f"--- 投影片 {n}({len(pics)} 張圖片)---")
            for k, sh in enumerate(pics):
                if budget <= 0:
                    out.append(f"(這張還有 {len(pics) - k} 張圖片超過單次上限 {MAX_VIEW_IMAGES} 張,未顯示)")
                    break
                try:
                    out.append(Image(data=_blob_to_jpeg(_media_bytes(path, sh.image.blob)), format="jpeg"))
                    budget -= 1
                except Exception:  # noqa: BLE001  (EMF/WMF and other formats PyMuPDF can't decode)
                    skipped += 1
        if skipped:
            out.append(f"有 {skipped} 張圖片格式無法轉換(多半是 EMF/WMF 向量圖)。")
        unit = "張"
    return out, total, nums, shown, unit


@mcp.tool()
@safe_tool
async def view_page(file_url: str, pages: str | int = "1"):
    """以圖片檢視 Moodle 檔案,看得到圖表、公式、手寫解答、掃描檔。pages 是 PDF 頁碼或投影片編號:
    "3"、"3-5"、"2,4,7",一次最多 5 頁(不是 read_file 的段落編號)。
    PDF 會整頁渲染成圖;PPTX/PPSX 只回傳投影片內嵌的圖片,DOCX 也是(pages 是第幾張圖),文字請用 read_file;圖片檔(png/jpg…)直接回傳,pages 不用給。"""
    key, filename = _file_key(file_url)
    ext = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""
    if ext not in ("pdf", "pptx", "ppsx", "docx") + IMAGE_EXTS:
        return f"view_page 只支援 PDF / PPTX / PPSX / DOCX 與圖片檔:{filename}(壓縮檔、程式碼請用 read_file)"
    path = await _fetch(file_url)
    if ext in IMAGE_EXTS:
        try:
            jpg = await _run_heavy(lambda: _blob_to_jpeg(open(path, "rb").read()))
        except Exception:  # noqa: BLE001
            return f"《{filename}》圖片格式無法轉換。連結:{key}"
        return [f"《{filename}》", Image(data=jpg, format="jpeg")]
    out, total, nums, shown, unit = await _run_heavy(_render_view, ext, path, pages)
    head = f"《{filename}》共 {total} {unit},顯示第 {_page_ranges(shown)} {unit}"
    if rest := nums[len(shown):]:
        head += f"。單次上限已到,其餘({_page_ranges(rest)})請再呼叫一次"
    return [head] + out


_final: set[int] = set()        # assignments known to be submitted and closed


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
async def list_assignments(course_id: int | None = None, include_done: bool = False) -> str:
    """列出作業、截止時間(Asia/Taipei)與已交/未交狀態。不給 course_id 則查本學期所有課程。
    預設省略「已交且已截止」的作業,include_done=true 才全列。題目內容用 get_assignment 讀。"""
    cids = [course_id] if course_id else list(await current_courses())
    if not cids:
        return "沒有找到任何課程。"
    data = await call("mod_assign_get_assignments", courseids=cids)
    now = time.time()
    check = [a for c in data.get("courses", []) for a in c.get("assignments") or [] if a["id"] not in _final]
    results = await gather_limited(call("mod_assign_get_submission_status", assignid=a["id"]) for a in check)
    label = {a["id"]: _submission_label(r) for a, r in zip(check, results)}
    # Submitted and past the cut-off: the status can't change any more, so don't ask again next time.
    _final.update(a["id"] for a in check if label[a["id"]] == "已交" and 0 < (a.get("cutoffdate") or 0) < now)
    lines, hidden = [], 0
    for c in data.get("courses", []):
        rows = []
        for a in sorted(c.get("assignments") or [], key=lambda a: a.get("duedate") or 0):
            state, due, cutoff = label.get(a["id"], "已交"), a.get("duedate") or 0, a.get("cutoffdate") or 0
            if not include_done and state in ("已交", "免線上繳交") and 0 < due < now:
                hidden += 1
                continue
            rows.append(f"- [{a['id']}] {(a.get('name') or '').strip()}|截止:{fmt_time(due)}"
                        + (f"|最後期限:{fmt_time(cutoff)}" if cutoff and cutoff - due > 3600 else "") + f"|{state}")
        if rows:
            lines += [f"\n## [{c.get('id')}] {c.get('fullname')}", *rows]
    if hidden:
        lines.append(f"\n(另有 {hidden} 份已交且已截止,未列出;include_done=true 可看全部)")
    return "\n".join(lines).strip() or "沒有找到作業。"


def _file_lines(files: list | None) -> list[str]:
    """Same shape as list_materials so the path can be passed straight to read_file."""
    return [file_line(f) for f in files or [] if f.get("filename") not in (None, ".")]


@mcp.tool()
@safe_tool
async def get_assignment(assign_id: int) -> str:
    """讀取一份作業:題目說明(保留連結)、題目附件、我的繳交狀態(是否已交、遲交、分數、老師回饋)、我交出去的檔案與線上文字。
    使用者要確認交出去的東西對不對時:先用這個工具(重新繳交後也要再呼叫一次,才會讀到新版),再用 read_file / view_page
    打開「我交的內容」列出的檔案,對照題目的格式、檔名與內容要求逐項檢查。
    assign_id 見 list_assignments 的 [數字];附件路徑可直接交給 read_file / view_page。"""
    courses = await my_courses()
    data, status = await asyncio.gather(
        call("mod_assign_get_assignments", courseids=list(courses)),
        call("mod_assign_get_submission_status", assignid=assign_id), return_exceptions=True)
    if isinstance(data, BaseException):
        raise data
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
    out += ["", "## 我的繳交狀態"]
    out += ([f"⚠️ 查不到:{redact(status)}"] if isinstance(status, BaseException)
            else _status_lines(status, a) + _submitted_lines(status))
    return "\n".join(out)


def _status_lines(s: dict, a: dict) -> list[str]:
    """My own submission / grading status for one assignment."""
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
    lines = [f"延長後的截止:{fmt_time(due)}"] if la.get("extensionduedate") else []
    lines += [
        f"是否已交:{'已交' if submitted else ('免線上繳交' if la.get('submissionsenabled') is False else '未交')}",
        f"繳交時間:{fmt_time(t_sub)}",
        f"是否遲交:{late}",
        f"評分狀態:{grading}",
        f"分數:{html_to_text(fb.get('gradefordisplay')) or '未評分'}",
        f"評分時間:{fmt_time(fb.get('gradeddate'))}",
        f"老師回饋:{chr(10).join(comments) or '(無)'}",
    ]
    return [f"- {x}" for x in lines]


_submitted_seen: dict[str, tuple] = {}      # submitted file -> (timemodified, size) when last listed


def _submitted_lines(s: dict) -> list[str]:
    """What I handed in: files (paths work with read_file / view_page) and online text."""
    la = s.get("lastattempt") or {}
    files, texts, draft = [], [], False
    for sub in (la.get("submission"), la.get("teamsubmission")):
        for p in (sub or {}).get("plugins") or []:
            if p.get("type") == "comments":
                continue
            found = [f for area in p.get("fileareas") or [] for f in area.get("files") or []
                     if f.get("filename") not in (None, ".")]
            text = [t for ef in p.get("editorfields") or [] if (t := html_to_text(ef.get("text"), keep_links=True))]
            files += [f for f in found if f not in files]
            texts += [t for t in text if t not in texts]
            draft |= bool(found or text) and sub.get("status") == "draft"
    for f in files:
        # A resubmitted file keeps its URL, so a cached copy may be the old version.
        key, version = _file_key(f["fileurl"])[0], (f.get("timemodified"), f.get("filesize"))
        if _submitted_seen.get(key) != version:
            _drop_cached(key)
            _submitted_seen[key] = version
    out = ["", "## 我交的內容"]
    if draft:
        out.append("⚠️ 目前只是草稿,還沒正式送出,要到作業頁面按「送出作業」才算繳交。")
    if files:
        out += ["檔案(可用 read_file / view_page 讀取):", *_file_lines(files)]
    for t in texts:
        out.append(f"線上文字(不含空白共 {len(re.sub(r'\s', '', t))} 字元):\n{t}")
    return out if files or texts else out + ["(沒有檔案或線上文字)"]


def _num(v) -> str:
    return f"{float(v):g}" if v not in (None, "") else "?"


@mcp.tool()
@safe_tool
async def grades(course_id: int | None = None) -> str:
    """成績。不給 course_id:每門課目前總成績;給 course_id:該課每個成績項目的分數/滿分、百分比、權重與老師回饋。"""
    if course_id is None:
        data, names = await asyncio.gather(call("gradereport_overview_get_course_grades"), my_courses())
        lines = ["各課程目前總成績:"]
        for g in data.get("grades", []):
            cid = int(g["courseid"])
            grade = g.get("grade")
            lines.append(f"- [{cid}] {names.get(cid, '(未知課程)')}:{grade if grade not in (None, '', '-') else '未評分'}")
        return "\n".join(lines) if len(lines) > 1 else "沒有成績資料。"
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


def _post_body(p: dict, max_chars: int | None = None) -> str:
    """Text of a forum post (links kept) followed by its attachments."""
    body = html_to_text(p.get("message"), keep_links=True)
    if max_chars and len(body) > max_chars:
        body = body[:max_chars] + f"…(已截斷,全文用 discussion_id={p.get('discussion')})"
    return "\n".join([body, *(f"附件{x}" for x in _file_lines(p.get("attachments")))])


@mcp.tool()
@safe_tool
async def announcements(course_id: int | None = None, limit: int = 10, discussion_id: int | None = None) -> str:
    """列出課程公告(公佈欄)的最新討論串與附件(附件路徑可直接交給 read_file / view_page)。
    不給 course_id 則查本學期所有課程並依時間排序。給 discussion_id:讀該則公告的全文與回覆。"""
    if discussion_id:
        data = await call("mod_forum_get_forum_discussion_posts", discussionid=discussion_id)
        posts = sorted(data.get("posts") or [], key=lambda p: p.get("created") or 0)
        return "\n\n".join(
            f"## {html_to_text(p.get('subject'))}\n發文者:{(p.get('userfullname') or '').strip()}|"
            f"時間:{fmt_time(p.get('created'))}\n" + _post_body(p) for p in posts) or "找不到這則公告。"
    limit = max(1, min(int(limit), 50))
    names = await (my_courses() if course_id else current_courses())
    cids = [course_id] if course_id else list(names)
    if not cids:
        return "沒有找到任何課程。"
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
        body = _post_body(d, ANNOUNCE_CHARS)
        if n := int(d.get("numreplies") or 0):
            body += f"\n({n} 則回覆,用 discussion_id={d.get('discussion')} 看)"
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


@mcp.tool()
@safe_tool
async def attendance() -> str:
    """本學期各課程「點名」頁面的連結(用瀏覽器打開即可簽到或看整學期出缺席紀錄)。
    無法直接查出缺席狀態或今天有沒有點名,請使用者開連結看。"""
    # The attendance plugin's web service lists today's sessions only for users who may *take*
    # attendance (teachers), so for a student it always says "none". Don't bring it back.
    names = await current_courses()
    contents = await gather_limited(call("core_course_get_contents", courseid=cid) for cid in names)
    lines, errors = [], []
    for name, secs in zip(names.values(), contents):
        if isinstance(secs, Exception):
            errors.append(f"⚠️ {name}:{redact(secs)}")
            continue
        for m in (m for sec in secs for m in sec.get("modules") or [] if m.get("modname") == "attendance"):
            url = m.get("url") or f"https://{MOODLE_HOST}/mod/attendance/view.php?id={m['id']}"
            lines.append(f"- {name}|{m.get('name', '點名')}\n    {url}")
    return "\n".join(lines + errors) or "本學期的課程都沒有點名頁面。"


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
                access_log=False, proxy_headers=True, forwarded_allow_ips="*",
                # Default is 5s: closing idle connections that Render's proxy is about to reuse can cause a 502.
                timeout_keep_alive=120)
