"""Message formatting and keyboards shared by handlers."""
from __future__ import annotations

import html
from datetime import date, datetime
from typing import Any

from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    WebAppInfo,
)

from ..i18n import LANGS
from ..money import fmt_money
from ..repo import TZ
from .callbacks import NOOP, LangCb
from .context import Ctx


def esc(value: Any) -> str:
    return html.escape(str(value), quote=False)


def fmt_date(iso: str) -> str:
    return date.fromisoformat(iso).strftime("%d.%m.%Y")


def fmt_dt(iso: str | None) -> str:
    if not iso:
        return "—"
    return datetime.fromisoformat(iso).astimezone(TZ).strftime("%d.%m.%Y %H:%M")


def btn(text: str, cb: Any = None, url: str | None = None) -> InlineKeyboardButton:
    if url:
        return InlineKeyboardButton(text=text, url=url)
    data = cb.pack() if hasattr(cb, "pack") else cb
    return InlineKeyboardButton(text=text, callback_data=data)


def kb(*rows: list[InlineKeyboardButton] | None) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[r for r in rows if r])


def app_btn(ctx: Ctx, text: str, query: str = "") -> InlineKeyboardButton:
    """A button that opens the Mini App; ``query`` («listing=12», «alerts=1») opens it on that screen."""
    url = ctx.cfg.webapp_url
    if query:
        url += ("&" if "?" in url else "?") + query
    return InlineKeyboardButton(text=text, web_app=WebAppInfo(url=url))


def open_app_kb(ctx: Ctx) -> InlineKeyboardMarkup:
    """«Open the app», and under it «Turn on notifications»: the app straight on the alerts screen."""
    return kb([app_btn(ctx, ctx.t("app.open_btn"))], [app_btn(ctx, ctx.t("alert.enable_btn"), "alerts=1")])


def main_menu(ctx: Ctx) -> ReplyKeyboardMarkup | ReplyKeyboardRemove:
    if ctx.cfg.webapp_enabled:
        # With the Mini App on, the chat keeps a single «Open app» button; the old keyboard is taken away.
        return ReplyKeyboardRemove()
    b = lambda key: KeyboardButton(text=ctx.t(key))  # noqa: E731
    return ReplyKeyboardMarkup(
        keyboard=[
            [b("menu.catalog")],
            [b("menu.sell"), b("menu.my")],
            [b("menu.offers")],
            [b("menu.support"), b("menu.how")],
            [b("menu.alerts"), b("menu.lang")],
        ],
        resize_keyboard=True,
        is_persistent=True,
    )


def phone_kb(ctx: Ctx) -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=ctx.t("sell.share_phone"), request_contact=True)],
            [KeyboardButton(text=ctx.t("common.back")), KeyboardButton(text=ctx.t("common.cancel"))],
        ],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


def lang_kb(i18n) -> InlineKeyboardMarkup:
    return kb([btn(i18n.t(code, f"lang.{code}"), LangCb(code=code)) for code in LANGS])


def operator_btn(ctx: Ctx) -> InlineKeyboardButton:
    return btn(ctx.t("common.operator_btn"), url=ctx.cfg.support_url)


def noop_btn(text: str) -> InlineKeyboardButton:
    return btn(text, NOOP)


def pager(ctx: Ctx, page: int, pages: int, make_cb) -> list[InlineKeyboardButton] | None:
    if pages <= 1:
        return None
    row = []
    row.append(btn(ctx.t("common.prev"), make_cb(page - 1)) if page > 0 else noop_btn(" "))
    row.append(noop_btn(ctx.t("common.page", page=page + 1, pages=pages)))
    row.append(btn(ctx.t("common.next"), make_cb(page + 1)) if page + 1 < pages else noop_btn(" "))
    return row


def pages_count(total: int, size: int) -> int:
    return max(1, -(-total // size))


def status_label(ctx: Ctx, listing: dict[str, Any]) -> str:
    return ctx.t(f"status.{listing['status']}")


TITLE_MAX = 60  # a listing has no title of its own: lists show the start of its description


def title_of(description: str | None, limit: int = TITLE_MAX) -> str:
    """«Концерт Севары, 25 декабря, сектор A…»: the first line of the description, cut at a word."""
    line = next((x.strip() for x in (description or "").splitlines() if x.strip()), "")
    if len(line) <= limit:
        return line
    cut = line[:limit].rsplit(" ", 1)[0] if " " in line[:limit] else line[:limit]
    return cut.rstrip(" ,.;:—-") + "…"


def listing_public(ctx: Ctx, data: dict[str, Any], listing_id: int | str = "—") -> str:
    """Public part of a listing: only what a buyer may see. Labels in the viewer's language,
    the seller's own words (the description) as written."""
    text = ctx.t(
        "card.body",
        id=listing_id,
        desc=esc(data.get("description") or ""),
        city=esc(ctx.i18n.city(ctx.lang, data["city"])),
        price=fmt_money(data.get("price") or 0),
    )
    if data.get("price_negotiable"):
        text += ctx.t("card.negotiable")
    if data.get("fee_paid_at"):  # placement paid: Payme or confirmed by an admin
        text += ctx.t("card.verified")
    return text


def legal_links(ctx: Ctx) -> str:
    """«📄 Offer · User agreement»: the pages the Mini App's server shows; empty without the Mini App."""
    if not ctx.cfg.webapp_enabled:
        return ""
    base = ctx.cfg.webapp_url if ctx.cfg.webapp_url.endswith("/") else ctx.cfg.webapp_url.rsplit("/", 1)[0] + "/"
    return "\n\n" + ctx.t("legal.links", offer=f"{base}offer?lang={ctx.lang}", terms=f"{base}terms?lang={ctx.lang}")


def tg_url(username: str | None) -> str | None:
    """https://t.me/name opens the seller's chat for anyone; without a username there is no such link."""
    return f"https://t.me/{username}" if username else None


def contacts_block(ctx: Ctx, name: str, phone: str, username: str | None, user_id: int) -> str:
    """«👤 Сарвар · 📞 +998 90 123 45 67 · ✈️ @name»: what every buyer sees to reach the seller directly."""
    if username:
        tg = f'<a href="{tg_url(username)}">@{esc(username)}</a>'
    else:  # a mention works without a username, unless the seller's privacy settings hide it
        tg = f'<a href="tg://user?id={int(user_id)}">{esc(ctx.t("card.tg_write"))}</a>'
    return ctx.t("card.contacts", name=esc(name), phone=esc(phone or "—"), tg=tg)


async def seller_contacts(ctx: Ctx, listing: dict[str, Any]) -> tuple[str, list[InlineKeyboardButton] | None]:
    """The contacts block and a «Write in Telegram» button for a listing, with today's username of the seller."""
    seller = await ctx.repo.get_user(listing["seller_id"]) or {}
    username = seller.get("username")
    text = contacts_block(ctx, listing["seller_name"], listing["seller_phone"], username, listing["seller_id"])
    url = tg_url(username)
    return text, [btn(ctx.t("card.tg_btn"), url=url)] if url else None


def tg_ref(user: dict[str, Any] | None, user_id: int) -> str:
    if user and user.get("username"):
        return f"{user_id} (@{esc(user['username'])})"
    return str(user_id)
