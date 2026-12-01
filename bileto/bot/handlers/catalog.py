"""«All tickets»: the list, the city filter, pages and the listing card."""
from __future__ import annotations

from aiogram import Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from ...money import fmt_money
from ..callbacks import AlertCb, CardCb, CatCb, CityMenuCb, OfferCb, SafeCb
from ..context import Ctx
from ..middlewares import Btn
from ..ui import btn, esc, kb, listing_public, pager, pages_count, seller_contacts, title_of

router = Router(name="catalog")
ITEM_TITLE = 28  # an inline button is one short line: the start of the description, then the price


async def render_catalog(ctx: Ctx, page: int, city: str) -> tuple[str, InlineKeyboardMarkup]:
    size = ctx.cfg.page_size
    rows, total = await ctx.repo.catalog(city or None, size, page * size)
    pages = pages_count(total, size)
    if total and page >= pages:  # list got shorter since the button was drawn
        page = pages - 1
        rows, total = await ctx.repo.catalog(city or None, size, page * size)

    city_name = esc(ctx.i18n.city(ctx.lang, city)) if city else ""
    # «tell me about new ones», with the city of the filter
    alert_row = [btn(ctx.t("alert.catalog_btn"), AlertCb(action="new", value=city))]
    if total == 0:
        text = ctx.t("catalog.title") + "\n\n"
        text += ctx.t("catalog.empty_city", city=city_name) if city else ctx.t("catalog.empty")
        markup = kb(
            alert_row,  # nothing here yet: «tell me when one appears»
            [btn(ctx.t("catalog.reset_btn"), CatCb(page=0, city=""))] if city else None,
            [btn(ctx.t("support.btn"), url=ctx.cfg.support_url)],
        )
        return text, markup

    lines = [ctx.t("catalog.title"), ctx.t("catalog.count", count=total),
             *([ctx.t("catalog.filter_on", city=city_name)] if city else []), "", ctx.t("catalog.hint")]
    item_rows = [
        [btn(
            ctx.t("catalog.item", title=title_of(r["description"], ITEM_TITLE), price=fmt_money(r["price"]))
            + (ctx.t("catalog.verified") if r["fee_paid_at"] and r["status"] != "sold" else "")
            + (ctx.t("catalog.sold") if r["status"] == "sold" else ""),
            CardCb(id=r["id"], page=page, city=city),
        )]
        for r in rows
    ]
    filter_row = [btn(ctx.t("catalog.filter_btn"), CityMenuCb(city=city))]
    reset = [btn(ctx.t("catalog.reset_btn"), CatCb(page=0, city=""))] if city else None
    markup = kb(*item_rows, pager(ctx, page, pages, lambda p: CatCb(page=p, city=city)), filter_row, alert_row, reset)
    return "\n".join(lines), markup


async def _edit(call: CallbackQuery, text: str, markup: InlineKeyboardMarkup) -> None:
    try:
        await call.message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e):
            # e.g. the old message was a photo: send a fresh one instead
            await call.message.answer(text, reply_markup=markup)


@router.message(Btn("menu.catalog"))
async def menu_catalog(message: Message, state: FSMContext, ctx: Ctx) -> None:
    await state.clear()
    text, markup = await render_catalog(ctx, 0, "")
    await message.answer(text, reply_markup=markup)


@router.callback_query(CatCb.filter())
async def on_page(call: CallbackQuery, callback_data: CatCb, ctx: Ctx) -> None:
    text, markup = await render_catalog(ctx, max(0, callback_data.page), callback_data.city)
    await call.answer()
    await _edit(call, text, markup)


@router.callback_query(CityMenuCb.filter())
async def on_city_menu(call: CallbackQuery, callback_data: CityMenuCb, ctx: Ctx) -> None:
    await call.answer()
    cities = await ctx.repo.catalog_cities()
    rows = [
        [btn(ctx.t("catalog.city_item", city=ctx.i18n.city(ctx.lang, code), count=n), CatCb(page=0, city=code))]
        for code, n in cities
    ]
    rows.append([btn(ctx.t("catalog.to_list"), CatCb(page=0, city=callback_data.city))])
    text = ctx.t("catalog.choose_city") if cities else ctx.t("catalog.empty")
    await _edit(call, text, kb(*rows))


def card_markup(ctx: Ctx, tg_row: list | None, page: int, flt: str, offer_row: list | None = None,
                safe_row: list | None = None) -> InlineKeyboardMarkup:
    # «Offer my price» first, then «Write in Telegram», then «Safe deal through Bileto»
    return kb(offer_row, tg_row, safe_row, [btn(ctx.t("catalog.to_list"), CatCb(page=page, city=flt))])


def safe_row(ctx: Ctx, listing: dict) -> list | None:
    """«Safe deal through Bileto» for a buyer: the money goes through the operator, not straight to the seller."""
    if listing["seller_id"] == ctx.user_id:
        return None
    return [btn(ctx.t("safe.btn.new"), SafeCb(a="new", id=listing["id"]))]


async def offer_row(ctx: Ctx, listing: dict) -> list | None:
    """«Offer my price» for a buyer, or their open offer on this listing; nothing on one's own listing."""
    if listing["seller_id"] == ctx.user_id:
        return None
    mine = await ctx.repo.open_offer(listing["id"], ctx.user_id)
    if mine:
        return [btn(ctx.t("offer.btn.mine"), OfferCb(a="open", id=mine["id"]))]
    return [btn(ctx.t("offer.btn.bid"), OfferCb(a="bid", id=listing["id"]))]


@router.callback_query(CardCb.filter())
async def on_card(call: CallbackQuery, callback_data: CardCb, ctx: Ctx) -> None:
    listing = await ctx.repo.get_listing(callback_data.id)
    if ctx.repo.is_sold_shown(listing):  # sold: the card without the seller's contacts
        await call.answer()
        text = ctx.t("catalog.sold_card") + "\n\n" + listing_public(ctx, listing, listing["id"])
        await _edit(call, text, card_markup(ctx, None, callback_data.page, callback_data.city))
        return
    if not ctx.repo.is_available(listing):
        await call.answer(ctx.t("common.not_available"), show_alert=True)
        text, markup = await render_catalog(ctx, callback_data.page, callback_data.city)
        await _edit(call, text, markup)
        return
    contacts, tg_row = await seller_contacts(ctx, listing)
    await ctx.repo.log_contact(listing["id"], ctx.user_id, "view")  # the card shows the seller's contacts
    text = listing_public(ctx, listing, listing["id"]) + "\n\n" + contacts + "\n\n" + ctx.t("catalog.safety")
    await call.answer()
    await _edit(call, text, card_markup(ctx, tg_row, callback_data.page, callback_data.city, await offer_row(ctx, listing),
                                        safe_row(ctx, listing)))
