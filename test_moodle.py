"""Check which Moodle web service functions this token can use. Never prints the token."""
import asyncio
import time

import server

ROWS: list[tuple[str, str, str]] = []


async def check(name, coro):
    try:
        result = await coro
        ROWS.append((name, "✅ 可用", ""))
        return result
    except server.MoodleError as e:
        ROWS.append((name, "❌ 被擋/錯誤", server.redact(e)[:90]))
    except Exception as e:  # noqa: BLE001
        ROWS.append((name, "❌ 例外", server.redact(f"{type(e).__name__}: {e}")[:90]))
    return None


async def main():
    if not server.MOODLE_TOKEN:
        raise SystemExit("MOODLE_TOKEN 未設定(請填入 .env)")
    info = await check("core_webservice_get_site_info", server.call("core_webservice_get_site_info"))
    course_id = None
    if info:
        courses = await check("core_enrol_get_users_courses",
                              server.call("core_enrol_get_users_courses", userid=info["userid"]))
        if courses:
            course_id = max(courses, key=lambda c: c.get("startdate") or 0)["id"]
    if course_id:
        await check("core_course_get_contents", server.call("core_course_get_contents", courseid=course_id))
    else:
        ROWS.append(("core_course_get_contents", "⏭ 略過", "沒有 course_id"))
    await check("mod_assign_get_assignments", server.call("mod_assign_get_assignments"))
    now = int(time.time())
    await check("core_calendar_get_action_events_by_timesort",
                server.call("core_calendar_get_action_events_by_timesort",
                            timesortfrom=now, timesortto=now + 14 * 86400, limitnum=5))
    print("| wsfunction | 結果 | 說明 |\n|---|---|---|")
    for r in ROWS:
        print(f"| {r[0]} | {r[1]} | {r[2]} |")


if __name__ == "__main__":
    asyncio.run(main())
