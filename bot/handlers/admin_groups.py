from aiogram import Router, F
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from bot.config import settings
from bot.database.session import get_db_session
from bot.database import crud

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
                InlineKeyboardButton(text="🔙 بازگشت به منو", callback_data="admin_menu")
            ]])
            await callback.message.edit_text("🏢 ربات هنوز به هیچ گروهی اضافه نشده است.", reply_markup=kb)
            return

        lines = ["🏢 **فهرست گروه‌های فعال ربات:**\n"]
        buttons = []

        for idx, grp in enumerate(groups, 1):
            status = "🟢 فعال" if grp.is_active else "🔴 غیرفعال"
            title = grp.title or f"گروه {grp.group_id}"
            lines.append(
                f"{idx}. **{title}**\n"
                f"   🆔 آیدی: `{grp.group_id}` | وضعیت: {status}\n"
                f"   📥 تعداد دانلودها: {grp.download_count}\n"
            )

            btn_text = f"غیرفعال‌سازی #{idx}" if grp.is_active else f"فعال‌سازی #{idx}"
            buttons.append([
                InlineKeyboardButton(text=btn_text, callback_data=f"toggle_grp:{grp.group_id}")
            ])

        buttons.append([InlineKeyboardButton(text="🔙 بازگشت به منوی اصلی", callback_data="admin_menu")])
        await callback.message.edit_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@router.callback_query(F.data.startswith("toggle_grp:"))
async def cb_toggle_group(callback: CallbackQuery):
    group_id = int(callback.data.split(":")[1])
    async with get_db_session() as session:
        current_status = await crud.is_group_active(session, group_id)
        new_status = not current_status
        await crud.set_group_active(session, group_id, new_status)
        txt = "فعال شد" if new_status else "غیرفعال گردید"
        await callback.answer(f"گروه مورد نظر با موفقیت {txt}.", show_alert=True)
    await cb_admin_groups(callback)
