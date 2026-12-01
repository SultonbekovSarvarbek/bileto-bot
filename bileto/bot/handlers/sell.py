"""«Sell a ticket» wizard: the description, the price, the city, then the seller's name and phone.
Also used to edit an existing listing (re-moderation)."""
from __future__ import annotations

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from ...i18n import CITIES
from ...money import fmt_money
from ...repo import LS, Repo, RepoError
from ...validators import (
    DESC_MAX,
    DESC_MIN,
    ValidationError,
    normalize_phone,
    parse_description,
    parse_name,
    parse_price,
)
from ..callbacks import AdmCb, SellCb
from ..context import Ctx
from ..middlewares import Btn
from ..notify import Notifier
from ..payments import announce_awaiting, send_fee_invoice
from ..ui import btn, contacts_block, esc, kb, legal_links, listing_public, main_menu, phone_kb

router = Router(name="sell")


class SellForm(StatesGroup):
    desc = State()
    price = State()
    city = State()
    name = State()
    phone = State()
    preview = State()
    choose = State()


STEPS = ["desc", "price", "city", "name", "phone"]
STATE_OF = {s: getattr(SellForm, s) for s in STEPS}
NUMBERED = ["desc", "price", "city", "name"]  # shown as «Step n/total»; the phone belongs to the name
FIELDS = {"desc": "desc", "price": "price", "city": "city", "contacts": "name"}  # «Change» menu -> first step to ask


# ------------------------------------------------------------------ prompts
def _nav(ctx: Ctx, step: str, extra: list | None = None, first: bool = False) -> InlineKeyboardMarkup:
    """``first``: the first question of a new listing, so there is nothing to go back to."""
    rows = list(extra or [])
    bottom = []
    if not first:
        bottom.append(btn(ctx.t("common.back"), SellCb(action="back")))
    bottom.append(btn(ctx.t("common.cancel"), SellCb(action="cancel")))
    rows.append(bottom)
    return kb(*rows)


def prompt(ctx: Ctx, step: str) -> str:
    title = ctx.t("sell.step", n=NUMBERED.index(step) + 1, total=len(NUMBERED)) if step in NUMBERED else ""
    return title + ctx.t(f"sell.ask_{step}", min_len=DESC_MIN, max_len=DESC_MAX)


async def ask(message: Message, state: FSMContext, ctx: Ctx, step: str) -> None:
    await state.set_state(STATE_OF[step])
    data = await state.get_data()
    if step == "desc":
        first = data.get("mode") == "new" and not data.get("single")
        await message.answer(prompt(ctx, step), reply_markup=_nav(ctx, step, first=first))
    elif step == "price":
        await message.answer(prompt(ctx, step), reply_markup=_nav(ctx, step))
    elif step == "city":
        names = [btn(ctx.i18n.city(ctx.lang, c), SellCb(action="city", value=c)) for c in CITIES]
        rows = [names[i:i + 2] for i in range(0, len(names), 2)]
        await message.answer(prompt(ctx, step), reply_markup=_nav(ctx, step, rows))
    elif step == "name":
        extra = []
        u = ctx.user
        if u.get("contact_name") and u.get("contact_phone"):
            extra = [[btn(ctx.t("sell.use_saved", name=u["contact_name"], phone=u["contact_phone"]),
                          SellCb(action="saved"))]]
        await message.answer(prompt(ctx, step), reply_markup=_nav(ctx, step, extra))
    elif step == "phone":
        await message.answer(ctx.t("sell.ask_phone"), reply_markup=phone_kb(ctx))


async def advance(message: Message, state: FSMContext, ctx: Ctx, step: str) -> None:
    """Go to the step after ``step`` — or back to the preview when editing a single field."""
    data = await state.get_data()
    if step == "name":  # the name and the phone belong together
        await ask(message, state, ctx, "phone")
        return
    if data.get("single") or step == "phone":
        await show_preview(message, state, ctx)
        return
    await ask(message, state, ctx, STEPS[STEPS.index(step) + 1])


async def draft_update(state: FSMContext, **values) -> dict:
    data = await state.get_data()
    draft = dict(data.get("draft") or {})
    draft.update(values)
    await state.update_data(draft=draft)
    return draft


# ------------------------------------------------------------------ preview
async def fee_due(ctx: Ctx, data: dict) -> int:
    """What the seller pays on «Send»: the fee for a new listing, or the one an earlier listing still owes."""
    if data.get("mode") == "edit":
        listing = await ctx.repo.get_listing(data.get("listing_id") or 0)
        return listing["fee_amount"] if listing and Repo.fee_due(listing) else 0
    return ctx.cfg.listing_fee if ctx.cfg.fee_enabled else 0


def preview_text(ctx: Ctx, data: dict, fee: int = 0) -> str:
    d = data["draft"]
    parts = [
        ctx.t("sell.preview_title"),
        listing_public(ctx, d, data.get("listing_id") or "—"),
        contacts_block(ctx, d["seller_name"], d["seller_phone"], ctx.user.get("username"), ctx.user_id),
        ctx.t("sell.contacts_public"),
        ctx.t("sell.fee_note_manual" if ctx.cfg.fee_manual else "sell.fee_note", fee=fmt_money(fee)) if fee else "",
    ]
    if data.get("mode") != "edit":  # a new listing: what the tick under the preview is about, with the documents
        parts.append(ctx.t("sell.accept_note") + legal_links(ctx))
    return "\n\n".join(p for p in parts if p)


def preview_kb(ctx: Ctx, data: dict) -> InlineKeyboardMarkup:
    negotiable = bool((data.get("draft") or {}).get("price_negotiable"))
    accept = None
    if data.get("mode") != "edit":  # a new listing: the seller ticks the offer and the commission first
        accept = [btn(ctx.t("sell.accept_on" if data.get("terms_ok") else "sell.accept_off"), SellCb(action="accept"))]
    return kb(
        [btn(ctx.t("sell.negotiable_on" if negotiable else "sell.negotiable_off"), SellCb(action="negotiable"))],
        accept,
        [btn(ctx.t("sell.send"), SellCb(action="send"))],  # always «to moderation»: the fee is paid on the next screen
        [btn(ctx.t("sell.edit"), SellCb(action="edit")), btn(ctx.t("sell.cancel"), SellCb(action="cancel"))],
    )


def _missing(draft: dict) -> str | None:
    """The first step a draft has no answer for (a preview needs them all)."""
    for step, key in (("desc", "description"), ("price", "price"), ("city", "city"), ("name", "seller_name"),
                      ("name", "seller_phone")):
        if not draft.get(key):
            return step
    return None


async def show_preview(message: Message, state: FSMContext, ctx: Ctx) -> None:
    data = await state.get_data()
    missing = _missing(data.get("draft") or {})
    if missing:
        await state.update_data(single=True)
        await ask(message, state, ctx, missing)
        return
    await state.set_state(SellForm.preview)
    await state.update_data(single=False)
    data = await state.get_data()
    await message.answer(preview_text(ctx, data, await fee_due(ctx, data)), reply_markup=preview_kb(ctx, data))


async def _redraw_preview(call: CallbackQuery, state: FSMContext, ctx: Ctx) -> None:
    data = await state.get_data()
    await call.answer()
    await call.message.edit_text(preview_text(ctx, data, await fee_due(ctx, data)), reply_markup=preview_kb(ctx, data))


# ------------------------------------------------------------------ entry points
def _fee_intro(ctx: Ctx) -> str:
    key = "sell.intro_fee_manual" if ctx.cfg.fee_manual else "sell.intro_fee"
    text = ctx.t(key, fee=fmt_money(ctx.cfg.listing_fee)) if ctx.cfg.fee_enabled else ctx.t("sell.intro_free")
    return text + legal_links(ctx)  # sending a listing accepts the offer


@router.message(Btn("menu.sell"))
async def menu_sell(message: Message, state: FSMContext, ctx: Ctx) -> None:
    await state.clear()
    await state.set_data({"mode": "new", "draft": {}})
    await message.answer(ctx.t("sell.intro") + _fee_intro(ctx), reply_markup=main_menu(ctx))
    await ask(message, state, ctx, "desc")


async def start_edit(message: Message, state: FSMContext, ctx: Ctx, listing: dict) -> None:
    """Called from «My listings»: open the preview of an existing listing for editing."""
    draft = {k: listing[k] for k in ("description", "price", "price_negotiable", "city", "seller_name", "seller_phone")}
    await state.clear()
    await state.set_data({"mode": "edit", "listing_id": listing["id"], "draft": draft})
    await message.answer(ctx.t("sell.edit_intro", id=listing["id"]))
    await show_preview(message, state, ctx)


# ------------------------------------------------------------------ navigation
_WIZARD = (SellForm.desc, SellForm.price, SellForm.city, SellForm.name, SellForm.phone, SellForm.preview,
           SellForm.choose)


@router.callback_query(SellCb.filter(F.action == "cancel"), F.message)
async def on_cancel(call: CallbackQuery, state: FSMContext, ctx: Ctx) -> None:
    if await state.get_state() not in {s.state for s in _WIZARD}:
        await call.answer(ctx.t("common.stale"), show_alert=True)
        return
    await state.clear()
    await call.answer()
    await call.message.edit_reply_markup(reply_markup=None)
    await call.message.answer(ctx.t("sell.cancelled"), reply_markup=main_menu(ctx))


@router.callback_query(SellCb.filter(F.action == "back"))
async def on_back(call: CallbackQuery, state: FSMContext, ctx: Ctx) -> None:
    current = await state.get_state()
    step = next((s for s in STEPS if STATE_OF[s].state == current), None)
    if step is None:
        await call.answer(ctx.t("common.stale"), show_alert=True)
        return
    await call.answer()
    await call.message.edit_reply_markup(reply_markup=None)
    data = await state.get_data()
    if (data.get("single") and step != "phone") or step == STEPS[0]:
        await show_preview(call.message, state, ctx)
    else:
        await ask(call.message, state, ctx, STEPS[STEPS.index(step) - 1])


async def _phone_text_nav(message: Message, state: FSMContext, ctx: Ctx) -> bool:
    """«Back»/«Cancel» typed via the reply keyboard on the phone step."""
    text = message.text or ""
    if text in ctx.i18n.variants("common.cancel"):
        await state.clear()
        await message.answer(ctx.t("sell.cancelled"), reply_markup=main_menu(ctx))
        return True
    if text in ctx.i18n.variants("common.back"):
        await message.answer(ctx.t("menu.hint"), reply_markup=main_menu(ctx))
        await ask(message, state, ctx, "name")
        return True
    return False


# ------------------------------------------------------------------ steps
async def _text_step(message: Message, state: FSMContext, ctx: Ctx, step: str, parser, field: str) -> None:
    if not message.text:
        await message.answer(ctx.t("err.text_expected"))
        return
    try:
        value = parser(message.text)
    except ValidationError as e:
        await message.answer(ctx.t(f"err.{e.code}", min_len=DESC_MIN, max_len=DESC_MAX), reply_markup=_nav(ctx, step))
        return
    await draft_update(state, **{field: value})
    await advance(message, state, ctx, step)


@router.message(SellForm.desc)
async def on_desc(message: Message, state: FSMContext, ctx: Ctx) -> None:
    await _text_step(message, state, ctx, "desc", parse_description, "description")


@router.message(SellForm.price)
async def on_price(message: Message, state: FSMContext, ctx: Ctx) -> None:
    await _text_step(message, state, ctx, "price", parse_price, "price")


@router.callback_query(SellForm.city, SellCb.filter(F.action == "city"))
async def on_city(call: CallbackQuery, callback_data: SellCb, state: FSMContext, ctx: Ctx) -> None:
    if callback_data.value not in CITIES:
        await call.answer(ctx.t("common.stale"), show_alert=True)
        return
    await call.answer()
    await call.message.edit_text(prompt(ctx, "city") + " <b>" + esc(ctx.i18n.city(ctx.lang, callback_data.value)) + "</b>")
    await draft_update(state, city=callback_data.value)
    await advance(call.message, state, ctx, "city")


@router.message(SellForm.name)
async def on_name(message: Message, state: FSMContext, ctx: Ctx) -> None:
    await _text_step(message, state, ctx, "name", parse_name, "seller_name")


@router.callback_query(SellForm.name, SellCb.filter(F.action == "saved"))
async def on_saved_contact(call: CallbackQuery, state: FSMContext, ctx: Ctx) -> None:
    u = ctx.user
    if not (u.get("contact_name") and u.get("contact_phone")):
        await call.answer(ctx.t("common.stale"), show_alert=True)
        return
    await call.answer()
    await call.message.edit_reply_markup(reply_markup=None)
    await draft_update(state, seller_name=u["contact_name"], seller_phone=u["contact_phone"])
    await show_preview(call.message, state, ctx)


@router.message(SellForm.phone)
async def on_phone(message: Message, state: FSMContext, ctx: Ctx) -> None:
    if not message.contact and await _phone_text_nav(message, state, ctx):
        return
    raw = message.contact.phone_number if message.contact else message.text
    try:
        phone = normalize_phone(raw)
    except ValidationError as e:
        await message.answer(ctx.t(f"err.{e.code}"), reply_markup=phone_kb(ctx))
        return
    draft = await draft_update(state, seller_phone=phone)
    await ctx.repo.save_contact(ctx.user_id, draft["seller_name"], phone)
    await message.answer(ctx.t("sell.phone_ok"), reply_markup=main_menu(ctx))
    await advance(message, state, ctx, "phone")


# ------------------------------------------------------------------ preview actions
@router.callback_query(SellForm.preview, SellCb.filter(F.action == "negotiable"))
async def on_negotiable(call: CallbackQuery, state: FSMContext, ctx: Ctx) -> None:
    """Fixed or negotiable price: shown to buyers next to the price."""
    data = await state.get_data()
    await draft_update(state, price_negotiable=not (data.get("draft") or {}).get("price_negotiable"))
    await _redraw_preview(call, state, ctx)


@router.callback_query(SellForm.preview, SellCb.filter(F.action == "accept"))
async def on_accept(call: CallbackQuery, state: FSMContext, ctx: Ctx) -> None:
    """The tick «I accept the offer and the commission of a safe deal»: a new listing is not sent without it."""
    data = await state.get_data()
    await state.update_data(terms_ok=not data.get("terms_ok"))
    await _redraw_preview(call, state, ctx)


@router.callback_query(SellForm.preview, SellCb.filter(F.action == "edit"))
async def on_edit(call: CallbackQuery, state: FSMContext, ctx: Ctx) -> None:
    await state.set_state(SellForm.choose)
    names = [btn(ctx.t(f"sell.field.{f}"), SellCb(action="field", value=f)) for f in FIELDS]
    rows = [names[i:i + 2] for i in range(0, len(names), 2)]
    rows.append([btn(ctx.t("sell.to_preview"), SellCb(action="preview"))])
    await call.answer()
    await call.message.edit_reply_markup(reply_markup=None)
    await call.message.answer(ctx.t("sell.choose_field"), reply_markup=kb(*rows))


@router.callback_query(SellForm.choose, SellCb.filter(F.action == "field"))
async def on_field(call: CallbackQuery, callback_data: SellCb, state: FSMContext, ctx: Ctx) -> None:
    step = FIELDS.get(callback_data.value)
    if not step:
        await call.answer(ctx.t("common.stale"), show_alert=True)
        return
    await call.answer()
    await call.message.edit_reply_markup(reply_markup=None)
    await state.update_data(single=True)
    await ask(call.message, state, ctx, step)


@router.callback_query(SellForm.choose, SellCb.filter(F.action == "preview"))
async def on_to_preview(call: CallbackQuery, state: FSMContext, ctx: Ctx) -> None:
    await call.answer()
    await call.message.edit_reply_markup(reply_markup=None)
    await show_preview(call.message, state, ctx)


@router.callback_query(SellForm.preview, SellCb.filter(F.action == "send"))
async def on_send(call: CallbackQuery, state: FSMContext, ctx: Ctx, notifier: Notifier) -> None:
    data = await state.get_data()
    draft = dict(data.get("draft") or {})
    if data.get("mode") != "edit" and not data.get("terms_ok"):
        await call.answer(ctx.t("sell.accept_need"), show_alert=True)
        return
    fee = ctx.cfg.listing_fee if ctx.cfg.fee_enabled else 0
    try:
        if data.get("mode") == "edit":
            listing_id = data["listing_id"]
            await ctx.repo.update_listing_by_seller(listing_id, ctx.user_id, ctx.lang, draft)
            done_key, admin_key = "sell.resent", "admin.n.edited_listing"
        else:
            listing_id = await ctx.repo.create_listing(ctx.user_id, ctx.lang, draft, fee=fee, accepted=True)
            done_key, admin_key = "sell.sent", "admin.n.new_listing"
    except RepoError as e:
        await call.answer()
        await state.clear()
        key = "sell.edit_blocked" if e.code in ("bad_status", "not_found") else "common.error"
        await call.message.answer(ctx.t(key), reply_markup=main_menu(ctx))
        return

    await state.clear()
    await call.answer()
    await call.message.edit_reply_markup(reply_markup=None)
    listing = await ctx.repo.get_listing(listing_id)
    if listing["status"] == LS.UNPAID:
        # Saved, but the admins see it only once it is paid (payments handler).
        await call.message.answer(ctx.t("sell.pay_now", id=listing_id, fee=fmt_money(listing["fee_amount"])),
                                  reply_markup=main_menu(ctx))
        await ask_instagram(call.message, ctx, data)
        await send_fee_invoice(call.bot, ctx, ctx.user_id, listing)  # last, so the «Pay» button is at the bottom
        if ctx.cfg.fee_manual and data.get("mode") != "edit":  # the admins confirm the money by hand
            await announce_awaiting(notifier, ctx, listing)
        return
    await call.message.answer(ctx.t(done_key, id=listing_id), reply_markup=main_menu(ctx))
    await ask_instagram(call.message, ctx, data)
    await notifier.admins(ctx, lambda a: (
        a.t(admin_key, id=listing_id),
        kb([btn(a.t("admin.open_btn", id=listing_id), AdmCb(action="open", id=listing_id))]),
    ))


async def ask_instagram(message: Message, ctx: Ctx, data: dict) -> None:
    """A new listing: ask the seller to follow Bileto on Instagram (not again on every edit)."""
    if ctx.cfg.instagram_url and data.get("mode") != "edit":
        await message.answer(ctx.t("sell.instagram"),
                             reply_markup=kb([btn(ctx.t("sell.instagram_btn"), url=ctx.cfg.instagram_url)]))


# Text typed while a button is expected (city / preview / field menu).
@router.message(SellForm.city)
@router.message(SellForm.preview)
@router.message(SellForm.choose)
async def on_text_instead_of_button(message: Message, ctx: Ctx) -> None:
    await message.answer(ctx.t("common.unknown"))


__all__ = ["router", "start_edit", "LS"]
