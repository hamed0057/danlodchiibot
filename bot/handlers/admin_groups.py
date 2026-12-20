from aiogram import Router, F
from aiogram.types import CallbackQuery, InlineKeyboardMarkup
from bot.config import settings
from bot.database.session import get_db_session
from bot.database import crud
from bot.utils.keyboards import ikb_btn
from bot.utils.telegram_helpers import safe_edit

router = Router(name="admin_groups_router")


def is_admin_filter(event) -> bool:
    user = event.from_user
    return user is not None and settings.is_admin(user.id)


router.callback_query.filter(is_admin_filter)


@router.callback_query(F.data == "admin_groups")
async def cb_admin_groups(callback: CallbackQuery):
    async with get_db_session() as session:
        groups = await crud.list_groups(session, limit=15)

    if not groups:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            ikb_btn(text="🔙 بازگشت به منو", callback_data="admin_menu")
        ]])
        await safe_edit(callback.message, "🏢 ربات هنوز به هیچ گروهی اضافه نشده است.", reply_markup=kb)
        await callback.answer()
        return

    lines = ["🏢 **مدیریت گروه‌های ربات**\n"]
    buttons = []

    for idx, grp in enumerate(groups, 1):
        status = "🟢 فعال" if grp.is_active else "🔴 غیرفعال"
        clean_badge = "🤫 تمیز" if (grp.clean_mode if grp.clean_mode is not None else True) else "💬 کامل"
        title = grp.title or f"گروه {grp.group_id}"
        lines.append(
            f"{idx}. **{title}**\n"
            f"   🆔 `{grp.group_id}` | {status} | {clean_badge} | 📥 {grp.download_count or 0}"
        )
        buttons.append([
            ikb_btn(
                text=f"⚙️ تنظیم #{idx} ({title[:18]})",
                callback_data=f"agrp_open:{grp.group_id}",
                style="primary" if grp.is_active else None
            )
        ])

    buttons.append([ikb_btn(text="🔙 بازگشت به منو", callback_data="admin_menu")])
    await safe_edit(callback.message, "\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    await callback.answer()


async def _render_group_detail(callback: CallbackQuery, group_id: int):
    async with get_db_session() as session:
        gs = await crud.get_group_settings(session, group_id)

    title = gs["title"] or f"گروه {group_id}"
    auto_txt = "🟢 فعال" if gs["is_active"] else "🔴 غیرفعال"
    clean_txt = "🟢 فعال (فقط فایل)" if gs["clean_mode"] else "🔴 غیرفعال (با پیام وضعیت)"
    btns_txt = "🟢 نمایش" if gs["show_buttons"] else "🔴 مخفی"

    text = (
        f"⚙️ **تنظیمات گروه: {title}**\n"
        f"🆔 شناسه: `{group_id}` | 📥 دانلودها: **{gs['download_count']}**\n\n"
        f"• **دانلود خودکار لینک‌ها:** {auto_txt}\n"
        f"• **حالت تمیز (بی‌صدا):** {clean_txt}\n"
        f"• **دکمه‌های زیر فایل:** {btns_txt}"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            ikb_btn(
                text=f"دانلود خودکار: {'🟢 روشن' if gs['is_active'] else '🔴 خاموش'}",
                callback_data=f"agrp_tog:{group_id}:is_active",
                style="success" if gs["is_active"] else "danger",
            )
        ],
        [
            ikb_btn(
                text=f"حالت تمیز: {'🟢 روشن' if gs['clean_mode'] else '🔴 خاموش'}",
                callback_data=f"agrp_tog:{group_id}:clean_mode",
                style="primary" if gs["clean_mode"] else None,
            )
        ],
        [
            ikb_btn(
                text=f"دکمه‌های زیر فایل: {'🟢 نمایش' if gs['show_buttons'] else '🔴 مخفی'}",
                callback_data=f"agrp_tog:{group_id}:show_buttons",
            )
        ],
        [
            ikb_btn(text="🔙 لیست گروه‌ها", callback_data="admin_groups"),
        ],
    ])
    await safe_edit(callback.message, text, reply_markup=kb)


@router.callback_query(F.data.startswith("agrp_open:"))
async def cb_admin_group_open(callback: CallbackQuery):
    group_id = int(callback.data.split(":", 1)[1])
    await _render_group_detail(callback, group_id)
    await callback.answer()


@router.callback_query(F.data.startswith("agrp_tog:"))
async def cb_admin_group_toggle(callback: CallbackQuery):
    _, gid_str, field = callback.data.split(":", 2)
    group_id = int(gid_str)
    async with get_db_session() as session:
        gs = await crud.get_group_settings(session, group_id)
        if field not in ("is_active", "clean_mode", "show_buttons"):
            await callback.answer("گزینه نامعتبر.", show_alert=True)
            return
        new_val = not bool(gs[field])
        await crud.update_group_settings(session, group_id, **{field: new_val})
    await callback.answer("✅ تنظیمات گروه به‌روز شد.")
    await _render_group_detail(callback, group_id)


@router.callback_query(F.data.startswith("toggle_grp:"))
async def cb_toggle_group_legacy(callback: CallbackQuery):
    group_id = int(callback.data.split(":")[1])
    async with get_db_session() as session:
        current_status = await crud.is_group_active(session, group_id)
        await crud.set_group_active(session, group_id, not current_status)
    await callback.answer("✅ وضعیت گروه تغییر کرد.")
    await _render_group_detail(callback, group_id)
