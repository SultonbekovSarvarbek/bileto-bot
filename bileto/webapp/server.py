"""Telegram Mini App: one static page plus a JSON API.

The API is a thin layer over ``Repo`` — the same rules as in the bot apply (who may do what,
the listing fee before moderation, no contacts in descriptions). Every request is authenticated with the
``initData`` string signed by Telegram; nothing else identifies the user.
"""
from __future__ import annotations

import html
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.utils.web_app import safe_parse_webapp_init_data
from aiohttp import web

from ..bot.callbacks import AdmCb
from ..bot.context import Ctx
from ..bot.notify import Notifier
from ..bot import offers as offer_msgs
from ..bot import safe as safe_msgs
from ..bot.payments import announce_awaiting, announce_paid, announce_refunded, fee_invoice_link
from ..bot.ui import btn, kb, title_of
from ..config import Config
from ..payme import Payme
from ..money import fmt_money
from ..i18n import CITIES, LANGS, I18n
from ..repo import BUYER, DS, LS, OS, SELLER, Repo, RepoError
from ..validators import (
    DESC_MAX,
    DESC_MIN,
    NAME_MAX,
    PRICE_MAX,
    PRICE_MIN,
    ValidationError,
    normalize_phone,
    parse_description,
    parse_name,
    parse_price,
)

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"
LEGAL_DIR = Path(__file__).resolve().parent.parent / "legal"
LEGAL_PAGE = """<!doctype html><html lang="{lang}"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{title} — Bileto</title>
<style>
:root {{ color-scheme: light dark; --fg: #0e0f13; --bg: #fff; --muted: #646b7a; }}
@media (prefers-color-scheme: dark) {{ :root {{ --fg: #f4f5f7; --bg: #0e0f13; --muted: #9aa0ad; }} }}
body {{ margin: 0; background: var(--bg); color: var(--fg); font: 16px/1.55 -apple-system, system-ui, "Segoe UI", Roboto, sans-serif; }}
main {{ max-width: 760px; margin: 0 auto; padding: 24px 16px 48px; overflow-wrap: anywhere; }}
h1 {{ font-size: 24px; line-height: 1.25; }} h2 {{ font-size: 18px; margin-top: 28px; }}
a {{ color: inherit; }} .langs {{ color: var(--muted); font-size: 14px; }}
</style></head><body><main><p class="langs"><a href="?lang=ru">Русский</a> · <a href="?lang=uz">Ўзбекча</a></p>
{body}</main></body></html>"""
INIT_DATA_MAX_AGE = 24 * 3600  # seconds; Telegram re-signs initData on every launch
MY_LIMIT = 100
CATALOG_PAGE_MAX = 50
# Texts the page needs, by key prefix. Everything else stays on the server.
CLIENT_TEXT_PREFIXES = ("app.", "city.", "status.", "offer.state.", "offer.status.", "safe.state.", "safe.status.")

# Per-request context. Newer aiohttp wants typed keys; older versions only know strings.
CTX = web.RequestKey("ctx", Ctx) if hasattr(web, "RequestKey") else "ctx"


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, field: str | None = None):
        super().__init__(code)
        self.status, self.code, self.message, self.field = status, code, message, field


# ------------------------------------------------------------------ serializers
def seller_view(listing: dict[str, Any], seller: dict[str, Any] | None) -> dict[str, Any]:
    """How buyers reach the seller: the name and phone from the listing, today's Telegram username."""
    return {"name": listing["seller_name"], "phone": listing["seller_phone"],
            "username": (seller or {}).get("username"), "user_id": listing["seller_id"]}


def public_view(listing: dict[str, Any]) -> dict[str, Any]:
    """What a buyer sees in the list — the contacts come with the listing itself."""
    view = {k: listing[k] for k in ("id", "city", "price", "description")}
    view["title"] = title_of(listing["description"])  # a listing has no title: the start of its description
    view["price_negotiable"] = bool(listing["price_negotiable"])
    view["verified"] = bool(listing["fee_paid_at"])  # the listing fee is paid: shown as «✓ Checked»
    view["sold"] = listing["status"] == LS.SOLD  # shown a month with the «Sold» badge, never with contacts
    return view


def offer_view(ctx: Ctx, offer: dict[str, Any], listing: dict[str, Any], seller: dict[str, Any] | None) -> dict[str, Any]:
    """A price offer as one of its sides sees it: the listing, the prices, what happens now, what they may do.
    Once a price is agreed the buyer gets the seller's contacts (the ones on the listing). The seller never
    learns who the buyer is: the buyer writes first, or asks for a safe deal."""
    side = Repo.side_of(offer, ctx.user_id)
    key = offer_msgs.state_key(offer, side)
    view = {
        "id": offer["id"], "side": side, "status": offer["status"], "state": key, "price": offer["price"],
        "asking": listing["price"], "listing": public_view(listing),
        "waiting": Repo.waits_for(offer, side),
        "can": {"answer": key.startswith("answer"),                       # agree, another price, or no
                "withdraw": key == "wait_buyer",                          # the buyer takes the offer back
                "again": side == BUYER and offer["status"] in (OS.DECLINED, OS.CLOSED)
                         and Repo.is_available(listing)},                 # a no is not the end: another price
    }
    if key == "agreed_buyer":
        view["seller"] = seller_view(listing, seller)
    return view


def deal_view(ctx: Ctx, deal: dict[str, Any], listing: dict[str, Any]) -> dict[str, Any]:
    """A safe deal as one of its sides sees it. The commission is the seller's: only the seller sees it."""
    side = Repo.side_of(deal, ctx.user_id)
    status = deal["status"]
    view = {
        "id": deal["id"], "side": side, "status": status, "state": safe_msgs.state_key(deal, side),
        "price": deal["price"], "listing": public_view(listing),
        "waiting": status == DS.REQUESTED and side == SELLER,
        "can": {"answer": status == DS.REQUESTED and side == SELLER,       # yes or no
                "quit": status in (DS.REQUESTED, DS.ACCEPTED) and not (status == DS.REQUESTED and side == SELLER)},
    }
    if side == SELLER:
        view.update(percent=deal["commission_percent"], commission=deal["commission_amount"], net=deal["seller_amount"])
    return view


def own_view(ctx: Ctx, listing: dict[str, Any]) -> dict[str, Any]:
    status = listing["status"]
    unpaid = status == LS.UNPAID and Repo.fee_due(listing)
    return {
        **public_view(listing),
        "status": status,
        "reject_reason": listing["reject_reason"] if status == LS.REJECTED else None,
        "fee": listing["fee_amount"] or 0,
        "fee_due": Repo.fee_due(listing),  # an edit sends it back unpaid until it is paid
        "can_pay": unpaid and ctx.cfg.can_take_fee,
        "seller_name": listing["seller_name"],
        "seller_phone": listing["seller_phone"],
        "can_edit": status in LS.SELLER_EDITABLE,
        "can_withdraw": status in LS.SELLER_WITHDRAWABLE,
        "can_sold": status in LS.SELLER_SELLABLE,
        "can_delete": status in LS.SELLER_DELETABLE,
    }


class WebApp:
    def __init__(self, repo: Repo, i18n: I18n, cfg: Config, bot: Bot, notifier: Notifier):
        self.repo, self.i18n, self.cfg, self.bot, self.notifier = repo, i18n, cfg, bot, notifier
        system = Ctx(repo, i18n, cfg, {"id": 0, "lang": "ru"})  # notifications go out in each one's language
        self.payme = Payme(
            repo, cfg, receipt_title=lambda lid: f'{i18n.t("ru", "pay.label")} №{lid}',
            on_paid=lambda listing, first, amount: announce_paid(notifier, system, listing, first, amount),
            on_refunded=lambda listing, amount: announce_refunded(notifier, system, listing, amount),
        )

    # ------------------------------------------------------------------ plumbing
    def build(self) -> web.Application:
        app = web.Application(middlewares=[self.errors_mw, self.auth_mw], client_max_size=64 * 1024)
        r = app.router
        r.add_get("/", self.index)
        r.add_get("/offer", self.legal)  # opened in the browser: no Telegram login needed
        r.add_get("/terms", self.legal)
        r.add_get("/api/bootstrap", self.bootstrap)
        r.add_post("/api/lang", self.set_lang)
        r.add_get("/api/catalog", self.catalog)
        r.add_get("/api/my", self.my)
        r.add_post("/api/listings", self.create)
        r.add_get(r"/api/listings/{id:\d+}", self.listing)
        r.add_put(r"/api/listings/{id:\d+}", self.update)
        r.add_post(r"/api/listings/{id:\d+}/invoice", self.invoice)
        r.add_post(r"/api/listings/{id:\d+}/withdraw", self.withdraw)
        r.add_post(r"/api/listings/{id:\d+}/sold", self.sold)
        r.add_post(r"/api/listings/{id:\d+}/delete", self.delete)
        r.add_post(r"/api/listings/{id:\d+}/contact", self.contact)
        r.add_post(r"/api/listings/{id:\d+}/offer", self.make_offer)
        r.add_post(r"/api/listings/{id:\d+}/deal", self.request_deal)
        r.add_get(r"/api/deals/{id:\d+}", self.deal)
        r.add_post(r"/api/deals/{id:\d+}/{action:accept|decline|quit}", self.deal_action)
        r.add_get("/api/offers", self.offers)
        r.add_get(r"/api/offers/{id:\d+}", self.offer)
        r.add_post(r"/api/offers/{id:\d+}/{action:accept|counter|decline}", self.offer_action)
        r.add_get("/api/alerts", self.alerts)
        r.add_post("/api/alerts", self.save_alert)
        r.add_delete(r"/api/alerts/{id:\d+}", self.delete_alert)
        if self.cfg.payme_enabled:
            r.add_post("/payme", self.payme_rpc)  # Payme's own Basic auth, not initData
        return app

    @web.middleware
    async def errors_mw(self, request: web.Request, handler):
        try:
            return await handler(request)
        except ApiError as e:
            body = {"error": e.code, "message": e.message}
            if e.field:
                body["field"] = e.field
            return web.json_response(body, status=e.status)
        except web.HTTPException as e:
            if not request.path.startswith("/api/"):
                raise
            return web.json_response({"error": "http", "message": e.reason}, status=e.status)
        except Exception:  # noqa: BLE001
            log.exception("webapp request failed: %s %s", request.method, request.path)
            ctx = request.get(CTX)
            message = ctx.t("common.error") if ctx else self.i18n.t(None, "app.err.network")
            return web.json_response({"error": "internal", "message": message}, status=500)

    @web.middleware
    async def auth_mw(self, request: web.Request, handler):
        if not request.path.startswith("/api/"):
            return await handler(request)
        scheme, _, init_data = request.headers.get("Authorization", "").partition(" ")
        denied = ApiError(401, "unauthorized", self.i18n.t(None, "app.err.auth"))
        if scheme.lower() != "tma" or not init_data:
            raise denied
        try:
            data = safe_parse_webapp_init_data(self.cfg.bot_token, init_data)
        except ValueError:
            raise denied from None
        age = (datetime.now(timezone.utc) - data.auth_date).total_seconds()
        tg_user = data.user
        if tg_user is None or tg_user.is_bot or not -300 <= age <= INIT_DATA_MAX_AGE:
            raise denied
        full_name = " ".join(x for x in (tg_user.first_name, tg_user.last_name) if x)
        user = await self.repo.touch_user(tg_user.id, tg_user.username, full_name, source="app")
        if user["lang"] is None:
            # Opened before choosing a language in the chat: follow the Telegram client language
            # for this request only — the bot will still ask once.
            user = {**user, "lang": "uz" if tg_user.language_code == "uz" else "ru", "lang_guessed": True}
        request[CTX] = Ctx(self.repo, self.i18n, self.cfg, user)
        return await handler(request)

    @staticmethod
    async def _json(request: web.Request) -> dict[str, Any]:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = None
        if not isinstance(body, dict):
            raise ApiError(400, "bad_request", "Bad request")
        return body

    async def _notify_admins(self, ctx: Ctx, key: str, listing_id: int, action: str = "open", **fmt: Any) -> None:
        await self.notifier.admins(ctx, lambda a: (
            a.t(key, id=listing_id, **fmt),
            kb([btn(a.t("admin.open_btn", id=listing_id), AdmCb(action=action, id=listing_id))]),
        ))

    # ------------------------------------------------------------------ pages
    async def legal(self, request: web.Request) -> web.Response:
        """The public offer or the user agreement, with the requisites from the settings."""
        doc = request.path.strip("/")
        lang = request.query.get("lang", "ru")
        lang = lang if lang in LANGS else "ru"
        body = (LEGAL_DIR / f"{doc}.{lang}.html").read_text(encoding="utf-8")
        missing = "[не указано]" if lang == "ru" else "[кўрсатилмаган]"
        c = self.cfg
        values = {"LEGAL_NAME": c.legal_name, "LEGAL_INN": c.legal_inn, "LEGAL_ADDRESS": c.legal_address,
                  "LEGAL_BANK": c.legal_bank, "LEGAL_ACCOUNT": c.legal_account, "LEGAL_MFO": c.legal_mfo,
                  "LEGAL_PHONE": c.legal_phone, "LEGAL_EMAIL": c.legal_email, "EFFECTIVE_DATE": c.legal_date,
                  "FEE": fmt_money(c.listing_fee), "OPERATOR": c.operator,
                  "COMMISSION": str(c.commission_percent)}
        for key, value in values.items():
            if not value:  # a requisite not given: its own line goes, a mention inside a sentence is marked
                body = re.sub(r"<p>[^<]*\{\{" + key + r"\}\}[^<]*</p>\n?", "", body)
            body = body.replace("{{" + key + "}}", html.escape(value) if value else missing)
        # the documents link to each other as «offer» / «terms»: keep the language
        body = body.replace('href="offer"', f'href="offer?lang={lang}"').replace('href="terms"', f'href="terms?lang={lang}"')
        title = self.i18n.t(lang, "legal.offer" if doc == "offer" else "legal.terms")
        return web.Response(text=LEGAL_PAGE.format(lang=lang, title=html.escape(title), body=body),
                            content_type="text/html", headers={"Cache-Control": "no-cache"})

    async def index(self, request: web.Request) -> web.StreamResponse:
        return web.FileResponse(STATIC_DIR / "index.html", headers={
            "Cache-Control": "no-cache",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        })

    async def payme_rpc(self, request: web.Request) -> web.Response:
        """Payme Merchant API. Always HTTP 200 with a JSON-RPC result or error, as Payme expects."""
        answer = await self.payme.handle(await request.read(), request.headers.get("Authorization"))
        return web.json_response(answer)

    # ------------------------------------------------------------------ profile
    async def _bootstrap(self, ctx: Ctx) -> dict[str, Any]:
        texts = {k: v for k, v in self.i18n.texts[ctx.lang].items() if k.startswith(CLIENT_TEXT_PREFIXES)}
        return {
            "lang": ctx.lang,
            "langs": [{"code": code, "name": self.i18n.t(code, f"lang.{code}")} for code in LANGS],
            "texts": texts,
            "vars": {"operator": self.cfg.operator, "fee": self.cfg.listing_fee if self.cfg.fee_enabled else 0,
                     "fee_text": ctx.fee_text(), "instagram": self.cfg.instagram_url,
                     "pay_manual": self.cfg.fee_manual and self.cfg.fee_enabled,
                     "commission": self.cfg.commission_percent},
            "offers_waiting": await self._waiting(ctx),  # the dot on the «My» tab
            "support_url": self.cfg.support_url,
            "cities": list(CITIES),
            "user": {"name": ctx.user.get("contact_name") or ctx.user.get("tg_name") or "",
                     "phone": ctx.user.get("contact_phone") or "", "username": ctx.user.get("username") or ""},
            "limits": {
                "price_min": PRICE_MIN, "price_max": PRICE_MAX, "desc_min": DESC_MIN, "desc_max": DESC_MAX,
                "name_max": NAME_MAX,
            },
        }

    async def bootstrap(self, request: web.Request) -> web.Response:
        return web.json_response(await self._bootstrap(request[CTX]))

    async def set_lang(self, request: web.Request) -> web.Response:
        ctx = request[CTX]
        lang = (await self._json(request)).get("lang")
        if lang not in LANGS:
            raise ApiError(400, "bad_lang", "Unknown language")
        await self.repo.set_lang(ctx.user_id, lang)
        ctx.user["lang"] = lang
        return web.json_response(await self._bootstrap(ctx))

    # ------------------------------------------------------------------ catalog
    async def catalog(self, request: web.Request) -> web.Response:
        q = request.query
        city = q.get("city", "")
        if city and city not in CITIES:
            city = ""
        try:
            offset = max(0, int(q.get("offset", "0")))
            limit = min(CATALOG_PAGE_MAX, max(1, int(q.get("limit", "20"))))
        except ValueError:
            raise ApiError(400, "bad_request", "Bad request") from None
        rows, total = await self.repo.catalog(city or None, limit, offset)
        cities = await self.repo.catalog_cities()
        return web.json_response({
            "items": [public_view(r) for r in rows],
            "total": total,
            "city": city,
            "cities": [{"code": code, "count": n} for code, n in cities],
        })

    # ------------------------------------------------------------------ alerts
    async def _alerts(self, ctx: Ctx) -> web.Response:
        rows = await self.repo.user_alerts(ctx.user_id)
        return web.json_response({"items": [{"id": r["id"], "city": r["city"], "max_price": r["max_price"]}
                                            for r in rows],
                                  "max": Repo.ALERTS_MAX})

    async def alerts(self, request: web.Request) -> web.Response:
        """«Tell me when one appears»: the buyer's cities and top prices; the bot writes in the chat."""
        return await self._alerts(request[CTX])

    async def save_alert(self, request: web.Request) -> web.Response:
        ctx = request[CTX]
        body = await self._json(request)
        city = body.get("city") or ""
        if city and city not in CITIES:
            raise ApiError(400, "bad_city", ctx.t("app.err.city"), "city")
        max_price = None
        if body.get("max_price") not in (None, ""):  # empty: any price
            try:
                max_price = parse_price(str(body["max_price"]))
            except ValidationError as e:
                raise ApiError(400, e.code, ctx.t(f"err.{e.code}"), "max_price") from None
        try:
            await self.repo.save_alert(ctx.user_id, city, max_price)
        except RepoError:
            raise ApiError(409, "limit", ctx.t("alert.limit", max=Repo.ALERTS_MAX)) from None
        return await self._alerts(ctx)

    async def delete_alert(self, request: web.Request) -> web.Response:
        ctx = request[CTX]
        await self.repo.delete_alert(int(request.match_info["id"]), ctx.user_id)
        return await self._alerts(ctx)

    async def listing(self, request: web.Request) -> web.Response:
        ctx = request[CTX]
        listing_id = int(request.match_info["id"])
        listing = await self.repo.get_listing(listing_id)
        if listing and listing["seller_id"] == ctx.user_id and not listing["deleted_at"]:
            return web.json_response({"listing": own_view(ctx, listing), "own": True})
        if self.repo.is_sold_shown(listing):  # still in the list as «Sold»: the seller is no longer reachable
            return web.json_response({"listing": public_view(listing), "own": False})
        if not self.repo.is_available(listing):
            raise ApiError(404, "not_available", ctx.t("common.not_available"))
        view = public_view(listing)
        seller = await self.repo.get_user(listing["seller_id"])
        view["seller"] = seller_view(listing, seller)
        await self.repo.log_contact(listing_id, ctx.user_id, "view")  # the card shows the contacts
        mine = await self.repo.open_offer(listing_id, ctx.user_id)  # the buyer's own price for it, still open
        deal = await self.repo.live_deal(listing_id, ctx.user_id)   # ... and their safe deal request
        return web.json_response({"listing": view, "own": False,
                                  "offer": offer_view(ctx, mine, listing, seller) if mine else None,
                                  "deal": deal_view(ctx, deal, listing) if deal else None,
                                  "deal_price": await self.repo.deal_price(listing, ctx.user_id)})

    # ------------------------------------------------------------------ safe deals
    async def _waiting(self, ctx: Ctx) -> int:
        """Offers and safe deal requests that wait for this user's answer."""
        return await self.repo.offers_waiting(ctx.user_id) + await self.repo.deals_waiting(ctx.user_id)

    def _deal_error(self, ctx: Ctx, e: RepoError) -> ApiError:
        return ApiError(404 if e.code == "not_found" else 409, e.code, safe_msgs.error_text(ctx, e.code))

    async def _deal_json(self, ctx: Ctx, deal: dict[str, Any]) -> web.Response:
        listing = await self.repo.get_listing(deal["listing_id"])
        return web.json_response({"deal": deal_view(ctx, deal, listing), "waiting": await self._waiting(ctx)})

    async def deal(self, request: web.Request) -> web.Response:
        ctx = request[CTX]
        try:
            deal, _ = await self.repo.party_deal(int(request.match_info["id"]), ctx.user_id)
        except RepoError as e:
            raise self._deal_error(ctx, e) from None
        return await self._deal_json(ctx, deal)

    async def request_deal(self, request: web.Request) -> web.Response:
        """«Safe deal through Bileto»: the seller is asked in the chat (and sees it in the Mini App), the admins hear."""
        ctx = request[CTX]
        try:
            deal = await self.repo.request_deal(int(request.match_info["id"]), ctx.user_id)
        except RepoError as e:
            raise self._deal_error(ctx, e) from None
        await safe_msgs.announce(self.notifier, ctx, deal, "requested", ctx.user_id)
        return await self._deal_json(ctx, deal)

    async def deal_action(self, request: web.Request) -> web.Response:
        ctx = request[CTX]
        deal_id, action = int(request.match_info["id"]), request.match_info["action"]
        others: list[dict[str, Any]] = []
        try:
            if action == "accept":
                deal, others = await self.repo.accept_deal(deal_id, ctx.user_id)
                event = "accepted"
            elif action == "decline":
                deal, event = await self.repo.decline_deal(deal_id, ctx.user_id), "declined"
            else:
                deal, event = await self.repo.quit_deal(deal_id, ctx.user_id), "cancelled"
        except RepoError as e:
            raise self._deal_error(ctx, e) from None
        await safe_msgs.announce(self.notifier, ctx, deal, event, ctx.user_id)
        for other in others:  # the other buyers who asked for the same listing
            await safe_msgs.announce(self.notifier, ctx, other, "cancelled", ctx.user_id, admins=False)
        return await self._deal_json(ctx, deal)

    # ------------------------------------------------------------------ price offers
    def _offer_error(self, ctx: Ctx, e: RepoError) -> ApiError:
        status = 404 if e.code == "not_found" else 400 if e.code == "bad_price" else 409
        return ApiError(status, e.code, offer_msgs.error_text(ctx, e.code), "price" if e.code == "bad_price" else None)

    async def _offer_json(self, ctx: Ctx, offer: dict[str, Any]) -> web.Response:
        listing = await self.repo.get_listing(offer["listing_id"])
        seller = await self.repo.get_user(offer["seller_id"])
        return web.json_response({"offer": offer_view(ctx, offer, listing, seller),
                                  "waiting": await self._waiting(ctx)})

    def _price(self, ctx: Ctx, body: dict[str, Any]) -> int:
        value = body.get("price")
        value = str(value) if isinstance(value, int) and not isinstance(value, bool) else value
        return self._field(ctx, "price", parse_price, value)

    async def offers(self, request: web.Request) -> web.Response:
        """The user's price offers, as a buyer and as a seller; ``waiting``: how many wait for their answer."""
        ctx = request[CTX]
        items = []
        for offer in await self.repo.user_offers(ctx.user_id):
            items.append(offer_view(ctx, offer, await self.repo.get_listing(offer["listing_id"]),
                                    await self.repo.get_user(offer["seller_id"])))
        deals = [deal_view(ctx, d, await self.repo.get_listing(d["listing_id"])) for d in await self.repo.user_deals(ctx.user_id)]
        return web.json_response({"items": items, "deals": deals, "waiting": await self._waiting(ctx)})

    async def offer(self, request: web.Request) -> web.Response:
        ctx = request[CTX]
        try:
            offer, _ = await self.repo.party_offer(int(request.match_info["id"]), ctx.user_id)
        except RepoError as e:
            raise self._offer_error(ctx, e) from None
        return await self._offer_json(ctx, offer)

    async def make_offer(self, request: web.Request) -> web.Response:
        """«Offer my price»: the seller gets a message in the chat with the buttons to answer, and sees
        the offer in the Mini App."""
        ctx = request[CTX]
        price = self._price(ctx, await self._json(request))
        try:
            offer = await self.repo.make_offer(int(request.match_info["id"]), ctx.user_id, price)
        except RepoError as e:
            raise self._offer_error(ctx, e) from None
        await offer_msgs.announce(self.notifier, ctx, offer, "offered", ctx.user_id)
        return await self._offer_json(ctx, offer)

    async def offer_action(self, request: web.Request) -> web.Response:
        """A side answers from the Mini App; the other side hears in the chat, the same as from the bot."""
        ctx = request[CTX]
        offer_id, action = int(request.match_info["id"]), request.match_info["action"]
        try:
            if action == "accept":
                offer, event = await self.repo.accept_offer(offer_id, ctx.user_id), "agreed"
            elif action == "counter":
                offer = await self.repo.counter_offer(offer_id, ctx.user_id, self._price(ctx, await self._json(request)))
                event = "agreed" if offer["status"] == OS.AGREED else "countered"
            else:
                offer, event = await self.repo.decline_offer(offer_id, ctx.user_id), "declined"
        except RepoError as e:
            raise self._offer_error(ctx, e) from None
        await offer_msgs.announce(self.notifier, ctx, offer, event, ctx.user_id)
        return await self._offer_json(ctx, offer)

    async def contact(self, request: web.Request) -> web.Response:
        """A buyer tapped the seller's phone, Telegram, «Call» or «Offer my price»: the admin sees who and how often."""
        ctx = request[CTX]
        action = (await self._json(request)).get("action")
        if action not in ("call", "telegram", "copy", "offer"):
            raise ApiError(400, "bad_request", "Bad request")
        listing_id = int(request.match_info["id"])
        if not self.repo.is_available(await self.repo.get_listing(listing_id)):
            raise ApiError(404, "not_available", ctx.t("common.not_available"))
        await self.repo.log_contact(listing_id, ctx.user_id, action)
        return web.json_response({"ok": True})

    # ------------------------------------------------------------------ selling
    @staticmethod
    def _field(ctx: Ctx, field: str, parse, value: Any, *args: Any) -> Any:
        try:
            return parse(value if isinstance(value, str) else None, *args)
        except ValidationError as e:
            raise ApiError(400, e.code, ctx.t(f"err.{e.code}", min_len=DESC_MIN, max_len=DESC_MAX), field) from None

    def _draft(self, ctx: Ctx, body: dict[str, Any]) -> dict[str, Any]:
        """The sell form: the description, the price, the city and the contacts every buyer sees —
        all required, all checked like in the bot."""
        raw_price = body.get("price")  # the form may send 2000000 or "2 000 000"
        if isinstance(raw_price, int) and not isinstance(raw_price, bool):
            raw_price = str(raw_price)
        draft = {  # checked in the order of the form: the first wrong field is the one shown
            "description": self._field(ctx, "description", parse_description, body.get("description") or ""),
            "price": self._field(ctx, "price", parse_price, raw_price),
            "price_negotiable": body.get("price_negotiable") is True,
        }
        if body.get("city") not in CITIES:
            raise ApiError(400, "bad_city", ctx.t("app.err.city"), "city")
        draft["city"] = body["city"]
        draft["seller_name"] = self._field(ctx, "name", parse_name, body.get("name"))
        draft["seller_phone"] = self._field(ctx, "phone", normalize_phone, body.get("phone"))
        return draft

    async def create(self, request: web.Request) -> web.Response:
        ctx = request[CTX]
        body = await self._json(request)
        draft = self._draft(ctx, body)
        fee = self.cfg.listing_fee if self.cfg.fee_enabled else 0
        listing_id = await self.repo.create_listing(ctx.user_id, ctx.lang, draft, fee=fee)
        await self.repo.save_contact(ctx.user_id, draft["seller_name"], draft["seller_phone"])
        listing = await self.repo.get_listing(listing_id)
        if listing["status"] == LS.UNPAID:  # the admins hear about it once it is paid
            if self.cfg.fee_manual:  # ... or now, to confirm the money when the seller pays the operator
                await announce_awaiting(self.notifier, ctx, listing)
            return web.json_response({"id": listing_id, "invoice_url": await self._invoice_url(ctx, listing)},
                                     status=201)
        await self._notify_admins(ctx, "admin.n.new_listing", listing_id)
        return web.json_response({"id": listing_id}, status=201)

    async def _invoice_url(self, ctx: Ctx, listing: dict[str, Any]) -> str | None:
        """None when Telegram does not answer: the listing is saved, the seller pays later from «My listings».
        None too when the fee is paid by hand: the Mini App sends the seller to the operator."""
        if self.cfg.fee_manual:
            return None
        try:
            return await fee_invoice_link(self.bot, ctx, listing)
        except TelegramAPIError as e:
            log.warning("could not make an invoice for listing %s: %s", listing["id"], e)
            return None

    async def invoice(self, request: web.Request) -> web.Response:
        ctx = request[CTX]
        listing_id = int(request.match_info["id"])
        listing = await self._own(ctx, listing_id)
        problem = await self.repo.fee_problem(listing_id, ctx.user_id)
        if problem or not self.cfg.can_take_fee:
            raise ApiError(409, problem or "off", ctx.t(f"pay.err.{problem or 'off'}"))
        if self.cfg.fee_manual:
            return web.json_response({"invoice_url": None, "manual": True})
        url = await self._invoice_url(ctx, listing)
        if not url:
            raise ApiError(502, "invoice", ctx.t("common.error"))
        return web.json_response({"invoice_url": url})

    async def _own(self, ctx: Ctx, listing_id: int) -> dict[str, Any]:
        listing = await self.repo.seller_listing(listing_id, ctx.user_id)
        if not listing:  # other people's listings and the deleted ones do not exist here
            raise ApiError(404, "not_found", ctx.t("common.not_available"))
        return listing

    async def update(self, request: web.Request) -> web.Response:
        ctx = request[CTX]
        listing_id = int(request.match_info["id"])
        await self._own(ctx, listing_id)
        draft = self._draft(ctx, await self._json(request))
        try:
            await self.repo.update_listing_by_seller(listing_id, ctx.user_id, ctx.lang, draft)
        except RepoError:
            raise ApiError(409, "bad_status", ctx.t("sell.edit_blocked")) from None
        await self.repo.save_contact(ctx.user_id, draft["seller_name"], draft["seller_phone"])
        listing = await self.repo.get_listing(listing_id)
        if listing["status"] == LS.UNPAID:
            return web.json_response({"id": listing_id, "invoice_url": await self._invoice_url(ctx, listing)})
        await self._notify_admins(ctx, "admin.n.edited_listing", listing_id)
        return web.json_response({"id": listing_id})

    # ------------------------------------------------------------------ my listings
    async def my(self, request: web.Request) -> web.Response:
        ctx = request[CTX]
        rows, total = await self.repo.seller_listings(ctx.user_id, MY_LIMIT, 0)
        return web.json_response({"items": [own_view(ctx, r) for r in rows], "total": total})

    async def withdraw(self, request: web.Request) -> web.Response:
        ctx = request[CTX]
        listing_id = int(request.match_info["id"])
        was_unpaid = (await self._own(ctx, listing_id))["status"] == LS.UNPAID
        try:
            await self.repo.withdraw_by_seller(listing_id, ctx.user_id)
        except RepoError:
            raise ApiError(409, "bad_status", ctx.t("my.cant_withdraw")) from None
        if not was_unpaid:  # the admins never saw an unpaid one
            await self._notify_admins(ctx, "admin.n.withdrawn", listing_id)
        return web.json_response({"listing": own_view(ctx, await self.repo.get_listing(listing_id))})

    async def sold(self, request: web.Request) -> web.Response:
        ctx = request[CTX]
        listing_id = int(request.match_info["id"])
        await self._own(ctx, listing_id)
        try:
            await self.repo.mark_sold(listing_id, ctx.user_id)
        except RepoError:
            raise ApiError(409, "bad_status", ctx.t("my.cant_sold")) from None
        await self._notify_admins(ctx, "admin.n.sold", listing_id, **await self.repo.contact_counts(listing_id))
        return web.json_response({"listing": own_view(ctx, await self.repo.get_listing(listing_id))})

    async def delete(self, request: web.Request) -> web.Response:
        ctx = request[CTX]
        listing_id = int(request.match_info["id"])
        await self._own(ctx, listing_id)
        try:
            await self.repo.delete_by_seller(listing_id, ctx.user_id)
        except RepoError:
            raise ApiError(409, "bad_status", ctx.t("my.cant_delete")) from None
        await self._notify_admins(ctx, "admin.n.deleted", listing_id)
        return web.json_response({"deleted": listing_id})


def create_webapp(repo: Repo, i18n: I18n, cfg: Config, bot: Bot, notifier: Notifier) -> web.Application:
    return WebApp(repo, i18n, cfg, bot, notifier).build()


async def start_webapp(repo: Repo, i18n: I18n, cfg: Config, bot: Bot, notifier: Notifier) -> web.AppRunner:
    runner = web.AppRunner(create_webapp(repo, i18n, cfg, bot, notifier), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, cfg.webapp_host, cfg.webapp_port).start()
    log.info("web server on %s:%s (Mini App: %s, Payme: %s)", cfg.webapp_host, cfg.webapp_port,
             cfg.webapp_url or "off", "POST /payme" if cfg.payme_enabled else "off")
    return runner
