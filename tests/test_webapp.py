"""Mini App API through a real aiohttp server: signed initData, same rules as in the bot."""
import hashlib
import hmac
import json
import re
import time
from urllib.parse import urlencode

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bileto.i18n import I18n
from bileto.repo import LS
from bileto.webapp.server import create_webapp

from .harness import Harness, buttons_of, texts

SELLER, BUYER, STRANGER, ADMIN = 1, 2, 3, 900
DESC = "Концерт Севары Назархан, 25 декабря 19:00, партер, ряд 7, 2 билета рядом"
TITLE = "Концерт Севары Назархан, 25 декабря 19:00, партер, ряд 7, 2…"  # lists show the start of the description
PUBLIC = {"id", "city", "price", "description", "title", "price_negotiable", "verified", "sold"}


def init_data(token: str, uid: int, *, age: int = 0, lang: str = "ru") -> str:
    """What Telegram hands to the page: fields signed with a key derived from the bot token."""
    fields = {
        "auth_date": str(int(time.time()) - age),
        "query_id": "AAF",
        "user": json.dumps({"id": uid, "first_name": f"Name{uid}", "username": f"user{uid}", "language_code": lang}),
    }
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


class Api:
    def __init__(self, client: TestClient, token: str):
        self.client, self.token = client, token

    async def call(self, method, path, uid, body=None, **kw):
        headers = {"Authorization": "tma " + init_data(self.token, uid, **kw)}
        res = await self.client.request(method, path, json=body, headers=headers)
        return res.status, await res.json()


@pytest.fixture
async def h(tmp_path):
    harness = await Harness(tmp_path / "bot.db").start()
    yield harness
    await harness.stop()


@pytest.fixture
async def api(h):
    app = create_webapp(h.repo, I18n(), h.cfg, h.bot, h.dp["notifier"])
    async with TestClient(TestServer(app)) as client:
        yield Api(client, h.cfg.bot_token)


def draft(**over):
    body = {"description": DESC, "price": "2 000 000", "city": "tashkent",
            "name": "Алишер", "phone": "+998 90 111 22 33", "accept": True}
    body.update(over)
    return body


async def publish(h, api, uid=SELLER, **over) -> int:
    status, data = await api.call("POST", "/api/listings", uid, draft(**over))
    assert status == 201, data
    await h.repo.approve(data["id"], ADMIN)
    return data["id"]


# ------------------------------------------------------------------ access
async def test_page_is_served_without_auth(api):
    res = await api.client.get("/")
    assert res.status == 200 and "telegram-web-app.js" in await res.text()


async def test_api_needs_valid_telegram_signature(api):
    for headers in ({}, {"Authorization": "tma user=%7B%22id%22%3A1%7D&hash=00"},
                    {"Authorization": "tma " + init_data("42:OTHER", SELLER)},
                    {"Authorization": "Bearer " + init_data(api.token, SELLER)}):
        res = await api.client.get("/api/bootstrap", headers=headers)
        assert res.status == 401
    status, _ = await api.call("GET", "/api/bootstrap", SELLER, age=2 * 24 * 3600)
    assert status == 401  # an old initData string cannot be replayed forever
    status, _ = await api.call("GET", "/api/bootstrap", SELLER)
    assert status == 200


async def test_tampered_user_is_rejected(api):
    forged = init_data(api.token, SELLER).replace("Name1", "Name9")
    res = await api.client.get("/api/my", headers={"Authorization": "tma " + forged})
    assert res.status == 401


async def test_bootstrap_language_and_switch(h, api):
    status, data = await api.call("GET", "/api/bootstrap", SELLER, lang="uz")
    assert status == 200 and data["lang"] == "uz" and data["texts"]["app.tab.sell"] == "Сотиш"
    assert (await h.repo.get_user(SELLER))["lang"] is None  # a guess is not saved: the bot still asks
    # Only page texts leave the server — no admin texts
    assert not [k for k in data["texts"] if k.startswith(("admin.", "notify."))]
    status, data = await api.call("POST", "/api/lang", SELLER, {"lang": "ru"}, lang="uz")
    assert data["lang"] == "ru" and (await h.repo.get_user(SELLER))["lang"] == "ru"
    status, _ = await api.call("POST", "/api/lang", SELLER, {"lang": "en"})
    assert status == 400


# ------------------------------------------------------------------ selling
async def test_catalog_is_sorted_paid_then_sold_then_newest_first(h, api):
    async def order():
        return [x["id"] for x in (await api.call("GET", "/api/catalog", BUYER))[1]["items"]]

    mid = await publish(h, api, price="2 000 000")
    high = await publish(h, api, price="3 500 000")
    low = await publish(h, api, price="1 500 000")
    assert await order() == [low, high, mid]  # the newest first, whatever the price
    await h.repo.mark_sold(mid, SELLER)
    assert await order() == [mid, low, high]  # sold lately: above the free ones
    await h.repo.pay_fee_manually(high, ADMIN, 30_000)
    assert await order() == [high, mid, low]  # a paid placement: above everything


async def test_negotiable_price_is_saved_and_shown(h, api):
    fixed = await publish(h, api)
    negotiable = await publish(h, api, price_negotiable=True)
    assert (await h.repo.get_listing(fixed))["price_negotiable"] == 0
    assert (await h.repo.get_listing(negotiable))["price_negotiable"] == 1
    _, cat = await api.call("GET", "/api/catalog", BUYER)
    assert {x["id"]: x["price_negotiable"] for x in cat["items"]} == {fixed: False, negotiable: True}
    # Only a real JSON true counts; the flag can be switched off on edit
    status, _ = await api.call("PUT", f"/api/listings/{negotiable}", SELLER, draft(price_negotiable="yes"))
    assert status == 200 and (await h.repo.get_listing(negotiable))["price_negotiable"] == 0


async def test_create_listing_goes_to_moderation_and_notifies_admin(h, api):
    await h.repo.touch_user(ADMIN, "boss", "Boss")
    # a new listing is not sent until the offer and the commission of a safe deal are ticked
    for unticked in (draft(accept=False), {k: v for k, v in draft().items() if k != "accept"}):
        status, err = await api.call("POST", "/api/listings", SELLER, unticked)
        assert (status, err["field"], err["message"]) == (400, "accept", "Отметьте согласие с офертой и комиссией.")
    assert (await h.repo.seller_listings(SELLER, 10, 0))[1] == 0
    status, data = await api.call("POST", "/api/listings", SELLER, draft())
    assert status == 201
    listing = await h.repo.get_listing(data["id"])
    assert listing["terms_accepted_at"]  # when it was ticked: kept with the listing, shown to the admins
    await h.repo.set_lang(ADMIN, "ru")
    assert "Оферта и комиссия приняты:" in texts(await h.click(ADMIN, f"ad:open:{data['id']}:0:"))
    assert listing["status"] == LS.PENDING and listing["price"] == 2_000_000
    assert listing["seller_phone"] == "+998901112233" and listing["fee_amount"] is None  # payments are off
    assert f"№{data['id']}" in h.texts_to(ADMIN)
    assert h.button(ADMIN, "Открыть").startswith(f"ad:open:{data['id']}:")
    # Not in the catalog until approved
    _, cat = await api.call("GET", "/api/catalog", BUYER)
    assert cat["total"] == 0
    # Contacts are remembered for the next form
    _, boot = await api.call("GET", "/api/bootstrap", SELLER)
    assert boot["user"] == {"name": "Алишер", "phone": "+998901112233", "username": f"user{SELLER}"}


@pytest.mark.parametrize("over, code, field", [
    ({"city": "moscow"}, "bad_city", "city"),
    ({"price": "100"}, "bad_price", "price"),
    ({"price": 2000000.5}, "bad_price", "price"),
    ({"price": None}, "bad_price", "price"),
    ({"description": "Концерт, пишите @alisher_tickets"}, "bad_contacts", "description"),
    ({"description": "x" * 501}, "bad_desc_long", "description"),
    ({"description": "Концерт"}, "bad_desc_short", "description"),
    ({"description": None}, "bad_desc_short", "description"),  # the description is the listing: required
    ({"name": ""}, "bad_name", "name"),
    ({"phone": "12"}, "bad_phone", "phone"),
    ({"phone": None}, "bad_phone", "phone"),  # buyers call the seller: the phone is required
])
async def test_create_listing_validation(h, api, over, code, field):
    status, data = await api.call("POST", "/api/listings", SELLER, draft(**over))
    assert (status, data["error"], data["field"]) == (400, code, field)
    assert data["message"] and "{" not in data["message"]
    assert (await h.repo.seller_listings(SELLER, 10, 0))[1] == 0


# ------------------------------------------------------------------ catalog and contacts
async def test_catalog_shows_only_public_fields(h, api):
    lid = await publish(h, api)
    await publish(h, api, uid=STRANGER, city="samarkand", price="1500000")
    status, cat = await api.call("GET", "/api/catalog", BUYER)
    assert status == 200 and cat["total"] == 2
    assert {c["code"]: c["count"] for c in cat["cities"]} == {"tashkent": 1, "samarkand": 1}
    for item in cat["items"]:
        assert set(item) == PUBLIC
        # A listing has no title of its own: the description as written, and its start for the lists.
        assert (item["description"], item["title"]) == (DESC, TITLE)
        assert (item["price_negotiable"], item["verified"], item["sold"]) == (False, False, False)
    _, only = await api.call("GET", "/api/catalog?city=samarkand", BUYER)
    assert [i["city"] for i in only["items"]] == ["samarkand"]

    # The card itself carries the seller's contacts — a regular marketplace — and nothing else on top.
    status, card = await api.call("GET", f"/api/listings/{lid}", BUYER)
    assert status == 200 and card["own"] is False
    assert card["listing"]["seller"] == {"name": "Алишер", "phone": "+998901112233", "username": f"user{SELLER}",
                                         "user_id": SELLER}
    assert set(card["listing"]) == PUBLIC | {"seller"}


# ------------------------------------------------------------------ my listings
async def test_my_listings_are_private_to_the_seller(h, api):
    status, data = await api.call("POST", "/api/listings", SELLER, draft())
    lid = data["id"]
    _, mine = await api.call("GET", "/api/my", SELLER)
    assert [(x["id"], x["status"], x["fee_due"]) for x in mine["items"]] == [(lid, "pending", False)]
    assert mine["items"][0]["seller_phone"] == "+998901112233"
    _, other = await api.call("GET", "/api/my", STRANGER)
    assert other["items"] == []
    # A pending listing is visible to its seller only
    status, card = await api.call("GET", f"/api/listings/{lid}", SELLER)
    assert status == 200 and card["own"] is True and card["listing"]["can_edit"]
    status, _ = await api.call("GET", f"/api/listings/{lid}", STRANGER)
    assert status == 404
    for method, path in (("PUT", f"/api/listings/{lid}"), ("POST", f"/api/listings/{lid}/withdraw"),
                         ("POST", f"/api/listings/{lid}/sold"), ("POST", f"/api/listings/{lid}/invoice")):
        status, data = await api.call(method, path, STRANGER, draft())
        assert (status, data["error"]) == (404, "not_found")
    assert (await h.repo.get_listing(lid))["status"] == LS.PENDING


async def test_edit_sends_back_to_moderation(h, api):
    lid = await publish(h, api)
    await h.repo.touch_user(ADMIN, "boss", "Boss")
    status, data = await api.call("PUT", f"/api/listings/{lid}", SELLER, draft(price="1 500 000"))
    assert status == 200
    listing = await h.repo.get_listing(lid)
    assert (listing["status"], listing["price"], listing["published_at"]) == (LS.PENDING, 1_500_000, None)
    assert "повторной модерации" in h.texts_to(ADMIN)
    _, cat = await api.call("GET", "/api/catalog", BUYER)
    assert cat["total"] == 0


async def test_withdraw_and_sold(h, api):
    await h.repo.touch_user(ADMIN, "boss", "Boss")
    lid = await publish(h, api)
    status, data = await api.call("POST", f"/api/listings/{lid}/withdraw", SELLER)
    assert status == 200 and data["listing"]["status"] == "withdrawn" and not data["listing"]["can_withdraw"]
    assert "снял объявление" in h.texts_to(ADMIN)
    status, data = await api.call("POST", f"/api/listings/{lid}/withdraw", SELLER)
    assert (status, data["error"]) == (409, "bad_status")
    _, cat = await api.call("GET", "/api/catalog", BUYER)
    assert cat["total"] == 0

    sold = await publish(h, api)
    _, mine = await api.call("GET", "/api/my", SELLER)
    assert next(x for x in mine["items"] if x["id"] == sold)["can_sold"] is True
    status, data = await api.call("POST", f"/api/listings/{sold}/sold", SELLER)
    assert status == 200 and data["listing"]["status"] == "sold" and not data["listing"]["can_sold"]
    assert not data["listing"]["can_edit"]
    status, data = await api.call("POST", f"/api/listings/{sold}/sold", SELLER)
    assert (status, data["error"]) == (409, "bad_status")
    assert "отметил объявление" in h.texts_to(ADMIN)
    status, data = await api.call("GET", f"/api/listings/{sold}", BUYER)
    assert status == 200 and data["listing"]["sold"] is True and "seller" not in data["listing"]
    status, _ = await api.call("POST", f"/api/listings/{sold}/contact", BUYER, {"action": "call"})
    assert status == 404
    _, cat = await api.call("GET", "/api/catalog", BUYER)
    assert [(x["id"], x["sold"]) for x in cat["items"]] == [(sold, True)]


async def test_seller_deletes_and_admin_restores(h, api):
    await h.repo.touch_user(ADMIN, "boss", "Boss")
    lid = await publish(h, api)
    status, data = await api.call("POST", f"/api/listings/{lid}/delete", SELLER)
    assert (status, data["error"]) == (409, "bad_status")  # still on sale: withdraw it first
    status, data = await api.call("POST", f"/api/listings/{lid}/withdraw", SELLER)
    assert data["listing"]["can_delete"] is True
    status, _ = await api.call("POST", f"/api/listings/{lid}/delete", BUYER)
    assert status == 404  # not theirs
    status, data = await api.call("POST", f"/api/listings/{lid}/delete", SELLER)
    assert (status, data) == (200, {"deleted": lid})
    assert "удалил объявление" in h.texts_to(ADMIN)

    # gone for the seller: the list, the card and every action
    _, mine = await api.call("GET", "/api/my", SELLER)
    assert mine == {"items": [], "total": 0}
    for method, path in (("GET", f"/api/listings/{lid}"), ("PUT", f"/api/listings/{lid}"),
                         ("POST", f"/api/listings/{lid}/delete"), ("POST", f"/api/listings/{lid}/invoice")):
        status, _ = await api.call(method, path, SELLER, draft() if method == "PUT" else None)
        assert status == 404, path
    # the row is kept, as it was, and the admin gives it back
    kept = await h.repo.get_listing(lid)
    assert kept["status"] == LS.WITHDRAWN and kept["deleted_at"]
    restored = await h.repo.restore(lid, ADMIN)
    assert restored["deleted_at"] is None
    _, mine = await api.call("GET", "/api/my", SELLER)
    assert [x["id"] for x in mine["items"]] == [lid]

    # a sold one leaves the catalog too once its seller deletes it
    sold = await publish(h, api)
    await api.call("POST", f"/api/listings/{sold}/sold", SELLER)
    await api.call("POST", f"/api/listings/{sold}/delete", SELLER)
    _, cat = await api.call("GET", "/api/catalog", BUYER)
    assert cat["total"] == 0
    status, _ = await api.call("GET", f"/api/listings/{sold}", BUYER)
    assert status == 404


async def test_listing_fee_in_the_mini_app(tmp_path):
    h = await Harness(tmp_path / "fee.db", fee=30_000, payment_token="CLICK:TEST").start()
    links = []

    async def fake_link(bot, ctx, listing):
        links.append(listing["id"])
        return f"https://t.me/$invoice-{listing['id']}"
    import bileto.webapp.server as server
    real, server.fee_invoice_link = server.fee_invoice_link, fake_link
    try:
        await h.repo.touch_user(ADMIN, "boss", "Boss")
        app = create_webapp(h.repo, I18n(), h.cfg, h.bot, h.dp["notifier"])
        async with TestClient(TestServer(app)) as client:
            api = Api(client, h.cfg.bot_token)
            _, boot = await api.call("GET", "/api/bootstrap", SELLER)
            assert boot["vars"]["fee"] == 30_000 and "30" in boot["vars"]["fee_text"]
            status, made = await api.call("POST", "/api/listings", SELLER, draft())
            lid = made["id"]
            assert status == 201 and made["invoice_url"] == f"https://t.me/$invoice-{lid}"
            assert (await h.repo.get_listing(lid))["status"] == LS.UNPAID
            assert h.texts_to(ADMIN) == ""  # the admins hear of it once it is paid
            _, mine = await api.call("GET", "/api/my", SELLER)
            own = mine["items"][0]
            assert (own["status"], own["fee"], own["fee_due"], own["can_pay"]) == ("unpaid", 30_000, True, True)
            status, inv = await api.call("POST", f"/api/listings/{lid}/invoice", SELLER)
            assert status == 200 and inv["invoice_url"]
            status, err = await api.call("POST", f"/api/listings/{lid}/invoice", STRANGER)
            assert status == 404
            # editing an unpaid listing keeps it unpaid and offers the payment again
            status, edited = await api.call("PUT", f"/api/listings/{lid}", SELLER, draft(price="1 900 000"))
            assert status == 200 and edited["invoice_url"]
            assert (await h.repo.get_listing(lid))["status"] == LS.UNPAID
            # paid (the bot gets Telegram's payment message): no more invoices
            await h.repo.pay_fee(lid, SELLER, 30_000, "UZS", "charge-1")
            status, err = await api.call("POST", f"/api/listings/{lid}/invoice", SELLER)
            assert (status, err["error"]) == (409, "already")
            status, edited = await api.call("PUT", f"/api/listings/{lid}", SELLER, draft())
            assert status == 200 and "invoice_url" not in edited
            assert "повторной модерации" in h.texts_to(ADMIN)
    finally:
        server.fee_invoice_link = real
        await h.stop()


# ------------------------------------------------------------------ bot side
def _markups(calls):
    return [c.reply_markup for c in calls if getattr(c, "reply_markup", None) is not None]


async def test_app_command_only_when_configured(h):
    await h.send(SELLER, "/start")
    await h.click(SELLER, "lang:ru")
    calls = await h.send(SELLER, "/app")
    assert not [m for m in _markups(calls) if hasattr(m, "inline_keyboard")]
    object.__setattr__(h.cfg, "webapp_url", "https://app.example.com/")
    calls = await h.send(SELLER, "/app")
    button = calls[-1].reply_markup.inline_keyboard[0][0]
    assert button.web_app.url == "https://app.example.com/"
    notify = calls[-1].reply_markup.inline_keyboard[1][0]  # under it: the app straight on the alerts screen
    assert "Включить уведомления" in notify.text and notify.web_app.url == "https://app.example.com/?alerts=1"


async def test_chat_keeps_only_the_open_app_button(h):
    object.__setattr__(h.cfg, "webapp_url", "https://app.example.com/")
    await h.send(SELLER, "/start")
    calls = await h.click(SELLER, "lang:ru")
    calls += await h.send(SELLER, "/start")
    calls += await h.send(SELLER, "что-то непонятное")
    calls += await h.send(SELLER, "/menu")
    markups = _markups(calls)
    # The old reply keyboard is removed and never sent again
    assert any(type(m).__name__ == "ReplyKeyboardRemove" for m in markups)
    assert not [m for m in markups if hasattr(m, "keyboard")]
    buttons = [b for m in markups if hasattr(m, "inline_keyboard") for row in m.inline_keyboard for b in row]
    # each time: «Open the app», and «Turn on notifications» (the app on its alerts screen)
    assert [b.web_app.url for b in buttons] == ["https://app.example.com/", "https://app.example.com/?alerts=1"] * 4
    assert "Выберите действие в меню" not in h.texts_to(SELLER)


def repo_draft():
    return {"description": DESC, "city": "tashkent", "price": 2_000_000,
            "seller_name": "A", "seller_phone": "+998901112233"}


def T(boot, key):
    import re
    return re.sub(r"\{(\w+)\}", lambda m: str(boot["vars"].get(m.group(1), "")), boot["texts"][key])


async def test_buyers_reaching_the_seller_are_recorded_for_the_admin(h, api):
    from bileto.bot.handlers.admin import render_card, render_contacts
    from bileto.bot.context import Ctx
    lid = await publish(h, api)
    # the buyer opens the card and taps «Call» and Telegram; the seller's own taps do not count
    assert (await api.call("GET", f"/api/listings/{lid}", BUYER))[0] == 200
    await h.repo.save_contact(BUYER, "Покупатель", "+998 90 555 44 33")  # a name they gave when selling
    for action in ("call", "telegram", "call"):  # the second «Call» within 10 minutes is the same contact
        assert (await api.call("POST", f"/api/listings/{lid}/contact", BUYER, {"action": action}))[0] == 200
    await api.call("GET", f"/api/listings/{lid}", STRANGER)  # only looked
    await api.call("POST", f"/api/listings/{lid}/contact", SELLER, {"action": "call"})
    status, err = await api.call("POST", f"/api/listings/{lid}/contact", BUYER, {"action": "hack"})
    assert status == 400
    status, _ = await api.call("POST", "/api/listings/9999/contact", BUYER, {"action": "call"})
    assert status == 404

    assert await h.repo.contact_counts(lid) == {"buyers": 2, "reached": 1}
    rows = {r["user_id"]: r for r in await h.repo.contact_buyers(lid)}
    assert set(rows) == {STRANGER, BUYER}
    buyer = rows[BUYER]
    assert (buyer["views"], buyer["calls"], buyer["telegram"], buyer["copies"]) == (1, 1, 1, 0)

    ctx = Ctx(h.repo, I18n(), h.cfg, {"id": ADMIN, "lang": "ru"})
    card, markup = await render_card(ctx, await h.repo.get_listing(lid))
    assert "Открыли контакты продавца: 2" in card and "«Позвонить»: 1" in card
    assert any("Кто связывался (2)" in b.text for row in markup.inline_keyboard for b in row)
    text, _ = await render_contacts(ctx, await h.repo.get_listing(lid))
    assert f'<a href="tg://user?id={BUYER}">Покупатель</a> @user{BUYER} — 📞 ✈️' in text
    assert "+998 90 555 44 33" in text and "👀 открыл" in text


async def test_bot_card_view_is_recorded(h):
    await h.repo.touch_user(SELLER, "seller", "Seller")
    lid = await h.repo.create_listing(SELLER, "ru", {**repo_draft(), "city": "tashkent"})
    await h.repo.approve(lid, ADMIN)
    await h.repo.touch_user(BUYER, "buyer", "Buyer")
    await h.repo.set_lang(BUYER, "ru")
    from bileto.bot.callbacks import CardCb
    await h.click(BUYER, CardCb(id=lid).pack())
    assert await h.repo.contact_counts(lid) == {"buyers": 1, "reached": 0}


async def test_documents_are_public(h, api):
    res = await api.client.get("/offer?lang=ru")
    text = await res.text()
    assert res.status == 200 and "Публичная оферта" in text and "@s_sarvar" in text and "{{" not in text
    assert "ИНН:" not in text and "МФО:" not in text  # requisites not given: their lines are left out
    assert 'href="terms?lang=ru"' in text
    # the commission of a safe deal, at the rate from the settings; none on a direct sale
    assert "комиссию — 10% от цены, по которой продан билет" in text and "напрямую, без Безопасной сделки, комиссия не взимается" in text
    res = await api.client.get("/terms?lang=uz")
    text = await res.text()
    assert res.status == 200 and "{{" not in text and "сотув нархининг 10%ини" in text
    # tickets, not the memberships the documents were first written for
    for doc in ("offer", "terms"):
        for lang in ("ru", "uz"):
            page = await (await api.client.get(f"/{doc}?lang={lang}")).text()
            assert not re.search("абонемент|1fit|клуб|скриншот|переоформ|расмийлаштир", page, re.I), (doc, lang)


async def test_free_listing_paid_later_gets_the_badge_and_rises(h, api):
    """A listing placed for free is already in the catalog; the seller pays the operator, an admin presses
    «Payment received»: it stays published, gets «✓ Checked» and goes above the free ones."""
    dear = await publish(h, api, price="3 500 000")
    cheap = await publish(h, api, price="1 500 000")  # placed later: the newest of the free ones comes first
    _, cat = await api.call("GET", "/api/catalog", BUYER)
    assert [(i["id"], i["verified"]) for i in cat["items"]] == [(cheap, False), (dear, False)]

    object.__setattr__(h.cfg, "listing_fee", 30_000)  # the fee was switched on after they were placed
    await h.repo.touch_user(ADMIN, "admin", "Admin")
    await h.repo.set_lang(ADMIN, "ru")
    await h.repo.set_lang(SELLER, "ru")
    await h.click(ADMIN, f"ad:open:{dear}:0:")
    assert h.button(ADMIN, "Оплата 30\xa0000 сум получена") == f"ad:fee:{dear}:0:"
    assert "поднимется выше бесплатных" in texts(await h.click(ADMIN, f"ad:fee:{dear}:0:"))
    await h.click(ADMIN, f"ad:fee!:{dear}:0:")

    listing = await h.repo.get_listing(dear)
    assert listing["status"] == LS.APPROVED and listing["fee_paid_at"] and listing["fee_amount"] == 30_000
    assert "получило отметку «Проверено»" in h.texts_to(SELLER)
    _, cat = await api.call("GET", "/api/catalog", BUYER)
    assert [(i["id"], i["verified"]) for i in cat["items"]] == [(dear, True), (cheap, False)]
    # once paid, the button is gone
    await h.click(ADMIN, f"ad:open:{dear}:0:")
    assert not [b for b in buttons_of(h.to(ADMIN)[-1]) if "получена" in b.text]


# ------------------------------------------------------------------ alerts
async def test_alerts_api(h, api):
    assert (await api.call("GET", "/api/alerts", BUYER))[1] == {"items": [], "max": 5}
    status, data = await api.call("POST", "/api/alerts", BUYER, {"city": "tashkent", "max_price": "3 000 000"})
    assert status == 200 and data["items"] == [{"id": 1, "city": "tashkent", "max_price": 3_000_000}]
    _, data = await api.call("POST", "/api/alerts", BUYER, {"city": "tashkent", "max_price": None})
    assert data["items"] == [{"id": 1, "city": "tashkent", "max_price": None}]  # the same one: only the price
    status, data = await api.call("POST", "/api/alerts", BUYER, {"city": "moscow"})
    assert status == 400 and data["field"] == "city"
    status, data = await api.call("POST", "/api/alerts", BUYER, {"city": "", "max_price": "5"})
    assert status == 400 and data["field"] == "max_price"

    await api.call("POST", "/api/alerts", SELLER, {"city": ""})  # the seller's own listing is not news to them
    await api.call("POST", "/api/alerts", STRANGER, {"city": "samarkand"})  # another city
    assert [a["city"] for a in await h.repo.user_alerts(STRANGER)] == ["samarkand"]
    lid = await publish(h, api)
    assert await h.repo.claim_alerts(lid) == [BUYER]

    await api.call("DELETE", "/api/alerts/1", STRANGER)  # someone else's alert stays
    assert len((await api.call("GET", "/api/alerts", BUYER))[1]["items"]) == 1
    assert (await api.call("DELETE", "/api/alerts/1", BUYER))[1]["items"] == []

    # no more than five for one buyer
    for city in ("tashkent", "samarkand", "bukhara", "andijan", "namangan"):
        assert (await api.call("POST", "/api/alerts", BUYER, {"city": city}))[0] == 200
    status, data = await api.call("POST", "/api/alerts", BUYER, {"city": "fergana"})
    assert (status, data["error"]) == (409, "limit") and "не больше 5 уведомлений" in data["message"]
