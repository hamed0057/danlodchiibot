import csv
import html
import io
import logging
from datetime import datetime
from typing import Dict, Any, Optional

from aiogram import Router, F, Bot
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    BufferedInputFile,
)

from bot.config import settings
from bot.database.session import get_db_session
from bot.database import crud
from bot.downloader.account_pool import account_pool
from bot.utils.keyboards import ikb_btn

logger = logging.getLogger(__name__)

router = Router(name="admin_activity_router")


def is_admin_filter(event) -> bool:
    user = event.from_user
    return user is not None and settings.is_admin(user.id)


router.message.filter(is_admin_filter)
router.callback_query.filter(is_admin_filter)


class AdminMonitorSearchState(StatesGroup):
    waiting_for_query = State()


def _fmt_dt(dt: Optional[datetime]) -> str:
    if not dt:
        return "—"
    today_str = datetime.utcnow().strftime("%Y-%m-%d")
    if dt.strftime("%Y-%m-%d") == today_str:
        return f"امروز {dt.strftime('%H:%M')}"
    return dt.strftime("%m/%d %H:%M")


def _fmt_user_html(user_info: Dict[str, Any]) -> str:
    uid = user_info.get("user_id")
    uname = (user_info.get("username") or "").strip().lstrip("@")
    fname = (user_info.get("first_name") or "").strip()
    label = html.escape(fname or (f"@{uname}" if uname else f"کاربر {uid}"))
    link = f'<a href="tg://user?id={uid}">{label}</a>'
    if uname:
        return f"{link} (@{html.escape(uname)}) • <code>{uid}</code>"
    return f"{link} • <code>{uid}</code>"


def _fmt_user_obj_html(user_obj, uid: int) -> str:
    return _fmt_user_html({
        "user_id": uid,
        "username": getattr(user_obj, "username", None) if user_obj else None,
        "first_name": getattr(user_obj, "first_name", None) if user_obj else None,
    })


# =====================================================================
# 1. ADMIN STORY MONITORS (Which pages are monitored by which users!)
# =====================================================================
async def _render_monitors_panel(
    event_message: Message,
    mode: str = "active",   # active | all | bypage
    page: int = 0,
    search_query: Optional[str] = None,
    edit: bool = True,
):
    async with get_db_session() as session:
        stats = await crud.get_story_monitoring_stats(session)

        acc_badge = "🟢 متصل" if account_pool.has_connected_account() else "🔴 بدون اکانت (متوقف)"

        def _tab(key: str, label: str):
            is_on = (mode == key and not search_query)
            return ikb_btn(
                text=f"✓ {label}" if is_on else label,
                callback_data=f"admin_mon_view:{key}:0",
                style="primary" if is_on else None,
            )

        rows = []
        if mode == "bypage" and not search_query:
            limit = 6
            offset = page * limit
            groups, total_items = await crud.get_story_monitors_grouped_by_page(
                session, limit=limit, offset=offset
            )
            total_pages = max(1, (total_items + limit - 1) // limit)
            header = (
                "👀 <b>گزارش پیج‌های مانیتور شده (گروه‌بندی بر اساس پیج)</b>\n\n"
                f"📌 پیج‌های یکتا: <b>{stats['distinct_targets']}</b> | "
                f"اشتراک فعال: <b>{stats['total_monitors']}</b> | "
                f"کاربران: <b>{stats['distinct_users']}</b>\n"
                f"🍪 وضعیت اکانت: <b>{acc_badge}</b>\n"
                "──────────────────────\n"
            )
            blocks = []
            if not groups:
                blocks.append("⚠️ هیچ پیج فعالی در استوری‌چک ثبت نشده است.")
            else:
                for idx, g in enumerate(groups, start=offset + 1):
                    target = html.escape(g["target_username"])
                    ig_link = f'<a href="https://instagram.com/{target}/">@{target}</a>'
                    u_lines = []
                    for u in g["users"][:6]:
                        u_lines.append(f"   • {_fmt_user_html(u)}")
                    if len(g["users"]) > 6:
                        u_lines.append(f"   • ... و {len(g['users']) - 6} کاربر دیگر")
                    blocks.append(
                        f"<b>{idx}.</b> {ig_link} — <b>{g['count']} کاربر</b> "
                        f"(آخرین بررسی: {_fmt_dt(g['last_checked_at'])})\n"
                        + "\n".join(u_lines)
                    )
            body = header + "\n\n".join(blocks)
        else:
            limit = 7
            offset = page * limit
            active_only = (mode == "active")
            items, total_items = await crud.get_story_monitors_admin(
                session,
                active_only=active_only,
                query=search_query,
                limit=limit,
                offset=offset,
            )
            total_pages = max(1, (total_items + limit - 1) // limit)

            title_suffix = f" (جستجو: {html.escape(search_query)})" if search_query else (
                " (فعال‌ها)" if active_only else " (همه موارد)"
            )
            header = (
                f"👀 <b>مانیتورهای استوری کاربران{title_suffix}</b>\n\n"
                f"📌 پیج‌های یکتا: <b>{stats['distinct_targets']}</b> | "
                f"اشتراک فعال: <b>{stats['total_monitors']}</b> | "
                f"کاربران: <b>{stats['distinct_users']}</b>\n"
                f"🍪 وضعیت اکانت: <b>{acc_badge}</b>\n"
                f"📋 نمایش: <b>{total_items}</b> مورد\n"
                "──────────────────────\n"
            )
            blocks = []
            del_btns = []
            if not items:
                blocks.append("⚠️ موردی برای نمایش یافت نشد.")
            else:
                for idx, (mon, user) in enumerate(items, start=offset + 1):
                    target = html.escape(mon.target_username)
                    ig_link = f'<a href="https://instagram.com/{target}/">@{target}</a>'
                    badge = "🟢 فعال" if mon.is_active else "⚪ حذف‌شده"
                    sc_txt = f" • {mon.last_story_count or 0} استوری" if mon.last_story_count else ""
                    blocks.append(
                        f"<b>{idx}.</b> {ig_link} [{badge}]{sc_txt}\n"
                        f"├ 👤 {_fmt_user_obj_html(user, mon.user_id)}\n"
                        f"└ 🕒 ثبت: {_fmt_dt(mon.created_at)} | بررسی: {_fmt_dt(mon.last_checked_at)} | اعلان: {_fmt_dt(mon.last_notified_at)}"
                    )
                    if mon.is_active:
                        del_btns.append(
                            ikb_btn(
                                text=f"🗑 @{mon.target_username[:12]} (#{mon.id})",
                                callback_data=f"adm_mon_del:{mon.id}:{mode}:{page}",
                                style="danger",
                            )
                        )
            body = header + "\n\n".join(blocks)
            if del_btns:
                for i in range(0, len(del_btns), 2):
                    rows.append(del_btns[i:i + 2])

    # Navigation tabs
    nav_tabs = [
        _tab("active", "🟢 فعال‌ها"),
        _tab("bypage", "📊 بر اساس پیج"),
        _tab("all", "📋 همه"),
    ]
    rows.insert(0, nav_tabs)

    # Pagination
    if total_pages > 1 or page > 0:
        p_row = []
        if page > 0:
            p_row.append(ikb_btn("◀️ قبلی", callback_data=f"admin_mon_view:{mode}:{page - 1}"))
        p_row.append(ikb_btn(f"📄 {page + 1}/{total_pages}", callback_data="noop"))
        if page < total_pages - 1:
            p_row.append(ikb_btn("بعدی ▶️", callback_data=f"admin_mon_view:{mode}:{page + 1}"))
        rows.append(p_row)

    rows.append([
        ikb_btn("🔎 جستجو (پیج یا کاربر)", callback_data="adm_mon_search", style="primary"),
        ikb_btn("📊 خروجی CSV", callback_data="export_monitors_csv", style="success"),
    ])
    rows.append([
        ikb_btn("🎬 تنظیم استوری", callback_data="admin_story_settings"),
        ikb_btn("🧾 همه فعالیت‌ها", callback_data="admin_activity"),
    ])
    rows.append([ikb_btn("🔙 منوی اصلی ادمین", callback_data="admin_menu")])

    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    if edit:
        await event_message.edit_text(body, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)
    else:
        await event_message.answer(body, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)


@router.callback_query(F.data == "admin_story_monitors")
async def cb_admin_story_monitors(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await _render_monitors_panel(callback.message, mode="active", page=0, edit=True)
    await callback.answer()


@router.callback_query(F.data.startswith("admin_mon_view:"))
async def cb_admin_mon_view(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    parts = callback.data.split(":")
    mode = parts[1] if len(parts) > 1 else "active"
    page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
    await _render_monitors_panel(callback.message, mode=mode, page=page, edit=True)
    await callback.answer()


@router.callback_query(F.data.startswith("adm_mon_del:"))
async def cb_adm_mon_del(callback: CallbackQuery):
    parts = callback.data.split(":")
    mon_id = int(parts[1])
    mode = parts[2] if len(parts) > 2 else "active"
    page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0

    async with get_db_session() as session:
        removed = await crud.admin_remove_story_monitor_by_id(session, mon_id)
        if removed:
            target, uid = removed
            await crud.log_admin_action(
                session,
                callback.from_user.id,
                "remove_story_monitor",
                f"monitor_id={mon_id} target=@{target} user={uid}",
            )

    if removed:
        await callback.answer(f"✅ مانیتور @{removed[0]} برای کاربر {removed[1]} غیرفعال شد.", show_alert=True)
    else:
        await callback.answer("⚠️ مورد یافت نشد.", show_alert=True)
    await _render_monitors_panel(callback.message, mode=mode, page=page, edit=True)


@router.callback_query(F.data == "adm_mon_search")
async def cb_adm_mon_search(callback: CallbackQuery, state: FSMContext):
    await state.set_state(AdminMonitorSearchState.waiting_for_query)
    await callback.message.edit_text(
        "🔎 <b>جستجو در مانیتورهای استوری</b>\n\n"
        "آیدی پیج اینستاگرام، نام کاربری تلگرام، نام یا شناسه عددی کاربر را بفرستید:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            ikb_btn("❌ انصراف", callback_data="admin_story_monitors")
        ]]),
        parse_mode="HTML",
    )
    await callback.answer()


@router.message(AdminMonitorSearchState.waiting_for_query, F.text)
async def process_adm_mon_search(message: Message, state: FSMContext):
    q = (message.text or "").strip()
    await state.clear()
    await _render_monitors_panel(message, mode="all", page=0, search_query=q, edit=False)


@router.callback_query(F.data == "export_monitors_csv")
async def cb_export_monitors_csv(callback: CallbackQuery, bot: Bot):
    await callback.answer("⏳ در حال ساخت فایل CSV مانیتورها...")
    try:
        async with get_db_session() as session:
            rows = await crud.get_all_story_monitors_for_export(session, limit=5000)

        out = io.StringIO()
        out.write("\ufeff")
        writer = csv.writer(out)
        writer.writerow([
            "Monitor_ID", "Target_Instagram", "Is_Active", "User_ID",
            "User_Username", "User_First_Name", "Last_Story_Count",
            "Created_At", "Last_Checked_At", "Last_Notified_At"
        ])
        for mon, user in rows:
            writer.writerow([
                mon.id,
                mon.target_username,
                "ACTIVE" if mon.is_active else "REMOVED",
                mon.user_id,
                (user.username or "") if user else "",
                (user.first_name or "") if user else "",
                mon.last_story_count or 0,
                mon.created_at.strftime("%Y-%m-%d %H:%M:%S") if mon.created_at else "",
                mon.last_checked_at.strftime("%Y-%m-%d %H:%M:%S") if mon.last_checked_at else "",
                mon.last_notified_at.strftime("%Y-%m-%d %H:%M:%S") if mon.last_notified_at else "",
            ])
        csv_bytes = out.getvalue().encode("utf-8-sig")
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        await bot.send_document(
            chat_id=callback.from_user.id,
            document=BufferedInputFile(csv_bytes, filename=f"story_monitors_{ts}.csv"),
            caption=f"👀 گزارش کامل استوری‌چک کاربران — {len(rows)} ردیف",
        )
    except Exception as e:
        logger.error(f"export_monitors_csv error: {e}", exc_info=True)
        await callback.message.answer(f"❌ خطا در ساخت CSV: {e}")


# =====================================================================
# 2. UNIFIED ACTIVITY CENTER (All Bot Activities Organized & Chronological)
# =====================================================================
_ACT_CATEGORIES = {
    "all": "🔥 همه",
    "downloads": "📥 دانلودها",
    "monitors": "👀 استوری‌چک",
    "story_views": "📸 بازدید استوری",
    "users": "👥 عضویت/دعوت",
    "tickets": "💬 تیکت/معافیت",
    "admin_logs": "🛡 لاگ ادمین",
}


def _format_activity_event(ev: Dict[str, Any]) -> str:
    kind = ev["kind"]
    ts = _fmt_dt(ev.get("ts"))
    u_str = _fmt_user_html(ev["user"])

    if kind == "download":
        st_icon = "✅" if ev["status"] == "COMPLETED" else ("⏳" if ev["status"] in ("QUEUED", "DOWNLOADING") else "❌")
        plat = html.escape(str(ev["platform"]))
        ctype = html.escape(str(ev["content_type"]))
        size_mb = f" • {ev['file_size'] / (1024 * 1024):.1f}MB" if ev.get("file_size") else ""
        url_esc = html.escape(ev.get("url") or "")
        link = f'<a href="{url_esc}">لینک ↗️</a>' if url_esc.startswith("http") else f"<code>{url_esc[:32]}</code>"
        err_line = f"\n   ⚠️ <i>{html.escape(ev['error'])}</i>" if ev["status"] == "FAILED" and ev.get("error") else ""
        return (
            f"📥 <b>دانلود #{ev['id']}</b> {st_icon} ({plat}/{ctype}{size_mb}) • {ts}\n"
            f"   👤 {u_str} | {link}{err_line}"
        )

    if kind == "monitor":
        target = html.escape(ev["target"])
        badge = "🟢 فعال" if ev["is_active"] else "⚪ حذف‌شده"
        return (
            f"👀 <b>استوری‌چک #{ev['id']}</b> [{badge}] • {ts}\n"
            f"   👤 {u_str} → <a href=\"https://instagram.com/{target}/\">@{target}</a>"
        )

    if kind == "story_view":
        target = html.escape(ev["target"])
        return (
            f"📸 <b>بازدید استوری</b> • {ts}\n"
            f"   👤 {u_str} → <a href=\"https://instagram.com/{target}/\">@{target}</a>"
        )

    if kind == "user_join":
        ref_txt = f" (دعوت‌کننده: <code>{ev['referrer_id']}</code>)" if ev.get("referrer_id") else ""
        return (
            f"🆕 <b>عضویت کاربر جدید</b> • {ts}\n"
            f"   👤 {u_str}{ref_txt}"
        )

    if kind == "referral":
        inv = _fmt_user_html(ev["invited"])
        return (
            f"🎁 <b>دعوت موفق (+{ev['reward']} سهمیه)</b> • {ts}\n"
            f"   👤 {u_str}\n"
            f"   └ دعوت‌شده: {inv}"
        )

    if kind == "ticket":
        txt = html.escape(ev.get("text") or "")
        return (
            f"💬 <b>تیکت #{ev['id']}</b> [{html.escape(ev['status'])}] • {ts}\n"
            f"   👤 {u_str}\n"
            f"   └ <i>{txt}</i>"
        )

    if kind == "exemption":
        return (
            f"🛡 <b>درخواست معافیت #{ev['id']}</b> [{html.escape(ev['status'])}] • {ts}\n"
            f"   👤 {u_str} ({html.escape(ev.get('reason') or '')})"
        )

    if kind == "admin_log":
        det = html.escape(ev.get("details") or "")
        return (
            f"🔧 <b>اقدام ادمین:</b> <code>{html.escape(ev['action'])}</code> • {ts}\n"
            f"   👤 {u_str}" + (f"\n   └ <i>{det}</i>" if det else "")
        )

    return f"• رویداد • {ts}"


async def _render_activity_panel(callback: CallbackQuery, category: str = "all", page: int = 0):
    if category not in _ACT_CATEGORIES:
        category = "all"
    limit = 7
    offset = page * limit

    async with get_db_session() as session:
        counts = await crud.get_activity_summary_counts(session)
        events, total_items = await crud.get_unified_activity_feed(
            session, category=category, limit=limit, offset=offset
        )

    total_pages = max(1, (total_items + limit - 1) // limit)
    cat_label = _ACT_CATEGORIES[category]

    header = (
        "🧾 <b>مرکز جامع فعالیت‌های ربات</b>\n\n"
        f"📥 دانلود: <b>{counts['downloads']}</b> | "
        f"👀 استوری‌چک فعال: <b>{counts['monitors_active']}</b> | "
        f"📸 بازدید استوری: <b>{counts['story_views']}</b>\n"
        f"👥 کاربران: <b>{counts['users']}</b> | "
        f"🎁 دعوت‌ها: <b>{counts['referrals']}</b> | "
        f"💬 تیکت باز: <b>{counts['tickets_open']}</b>\n"
        f"🛡 معافیت در انتظار: <b>{counts['exemptions_pending']}</b> | "
        f"🔧 لاگ ادمین: <b>{counts['admin_logs']}</b>\n"
        f"──────────────────────\n"
        f"🔍 دسته فعال: <b>{cat_label}</b>\n\n"
    )

    if not events:
        body = header + "⚠️ هنوز فعالیتی در این بخش ثبت نشده است."
    else:
        body = header + "\n\n".join(_format_activity_event(e) for e in events)

    def _cbtn(key: str, label: str):
        sel = (category == key)
        return ikb_btn(
            text=f"✓ {label}" if sel else label,
            callback_data=f"admin_act_tab:{key}:0",
            style="primary" if sel else None,
        )

    rows = [
        [_cbtn("all", "🔥 همه"), _cbtn("downloads", "📥 دانلود"), _cbtn("monitors", "👀 استوری‌چک")],
        [_cbtn("story_views", "📸 بازدید"), _cbtn("users", "👥 عضو/دعوت"), _cbtn("tickets", "💬 تیکت")],
        [_cbtn("admin_logs", "🛡 لاگ ادمین")],
    ]

    if total_pages > 1 or page > 0:
        p_row = []
        if page > 0:
            p_row.append(ikb_btn("◀️ قبلی", callback_data=f"admin_act_tab:{category}:{page - 1}"))
        p_row.append(ikb_btn(f"📄 {page + 1}/{total_pages}", callback_data="noop"))
        if page < total_pages - 1:
            p_row.append(ikb_btn("بعدی ▶️", callback_data=f"admin_act_tab:{category}:{page + 1}"))
        rows.append(p_row)

    rows.append([
        ikb_btn("👀 استوری‌چک کاربران", callback_data="admin_story_monitors", style="success"),
        ikb_btn("🔄 تازه‌سازی", callback_data=f"admin_act_tab:{category}:{page}"),
    ])
    rows.append([
        ikb_btn("📂 آرشیو دانلود", callback_data="admin_downloads"),
        ikb_btn("🔙 منوی اصلی ادمین", callback_data="admin_menu"),
    ])

    await callback.message.edit_text(
        body,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML",
        disable_web_page_preview=True,
    )


@router.callback_query(F.data == "admin_activity")
async def cb_admin_activity(callback: CallbackQuery):
    await _render_activity_panel(callback, category="all", page=0)
    await callback.answer()


@router.callback_query(F.data.startswith("admin_act_tab:"))
async def cb_admin_act_tab(callback: CallbackQuery):
    parts = callback.data.split(":")
    cat = parts[1] if len(parts) > 1 else "all"
    page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
    await _render_activity_panel(callback, category=cat, page=page)
    await callback.answer()
