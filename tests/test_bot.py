"""End-to-end scenarios through the real handlers (fake Telegram, no token)."""
from datetime import timedelta

import pytest

from bileto.i18n import I18n
from bileto.repo import LS, today_local

from .harness import Harness, alerts, buttons_of, texts

SELLER, BUYER, STRANGER, ADMIN = 1, 2, 3, 900
DESC = "Севара концерти, 25 декабрь 19:00, партер, 7-қатор, 2 та чипта"
ITEM = "Севара концерти, 25 декабрь… · 2\xa0000\xa0000 сум"  # the listing in the catalog: the start of DESC, the price
RU_WITHDRAWN = I18n().texts["ru"]["status.withdrawn"]


@pytest.fixture
async def h(tmp_path):
    harness = await Harness(tmp_path / "bot.db").start()
    yield harness
    await harness.stop()


async def choose_lang(h, uid, lang):
    first = await h.send(uid, "/start")
    assert "Выберите язык" in texts(first) and "Тилни танланг" in texts(first)
    return await h.click(uid, f"lang:{lang}")


async def create_listing(h, uid=SELLER, price="2 000 000"):
    """Seller (in Uzbek) walks the whole wizard: the description, the price, the city, the contacts.
    Returns the calls of the final «send»."""
    first = await h.send(uid, "➕ Чипта сотиш")
    assert "1/4-қадам" in texts(first) and "Чиптани тавсифланг" in texts(first)
    await h.send(uid, DESC)
    await h.send(uid, price)
    await h.click(uid, "sl:city:tashkent")
    await h.send(uid, "Алишер")
    preview = await h.send(uid, contact="+998901112233")
    pt = texts(preview)
    assert DESC in pt and "Шаҳар: Тошкент" in pt and "Нарх: <b>2\xa0000\xa0000 сўм" in pt
    # a new listing: the offer and the commission of a safe deal are ticked before it is sent
    assert "<b>10%</b> комиссияни сотувчи тўлайди" in pt and "Тўғридан-тўғри сотилганда комиссия йўқ" in pt
    assert h.button(uid, "☐ Оферта ва 10% комиссияга розиман") == "sl:accept:"
    assert alerts(await h.click(uid, "sl:send:")) == ["Аввал оферта ва комиссияга розилигингизни белгиланг — «Юбориш» устидаги тугма."]
    await h.click(uid, "sl:accept:")
    assert h.button(uid, "☑ Оферта ва 10% комиссияга розиман") == "sl:accept:"
    # the contacts are public now: the seller sees them as every buyer will
    assert "Сотувчи: <b>Алишер</b>" in pt and "+998901112233" in pt and "@user1" in pt
    assert "барча харидорлар кўради" in pt
    assert "келишилади" not in pt
    toggled = texts(await h.click(uid, "sl:negotiable:"))
    assert "сўм</b> · <i>келишилади</i>" in toggled
    await h.click(uid, "sl:negotiable:")  # back to a fixed price
    return await h.click(uid, "sl:send:")


async def test_full_happy_path(h):
    # --- languages
    sel = await choose_lang(h, SELLER, "uz")
    assert "Тил: ўзбекча" in texts(sel) and "Асосий" not in texts(sel)
    assert "Барча чипталар" in [b.text.split(" ", 1)[1] for c in sel for b in
                                     (getattr(getattr(c, "reply_markup", None), "keyboard", None) or [[]])[0]]
    await choose_lang(h, BUYER, "ru")
    await choose_lang(h, ADMIN, "ru")
    await choose_lang(h, STRANGER, "ru")

    # --- empty catalog
    empty = await h.send(BUYER, "🎟 Все билеты")
    assert "Пока нет билетов в продаже" in texts(empty)
    assert "https://t.me/s_sarvar" in h.url_buttons(BUYER)

    # --- sell
    sent = await create_listing(h)
    assert "№1 эълон текширувга юборилди" in texts(sent)
    # a new listing: the seller is asked to follow Bileto on Instagram
    assert "Instagram саҳифамизга обуна бўлинг" in texts(sent)
    assert "https://www.instagram.com/2fit_uz/" in h.url_buttons(SELLER)
    assert "Новое объявление №1" in h.texts_to(ADMIN)
    assert (await h.repo.get_listing(1))["status"] == LS.PENDING
    # not in catalog until approved
    assert "Пока нет билетов в продаже" in texts(await h.send(BUYER, "🎟 Все билеты"))

    # --- closed admin
    assert "Админка" not in texts(await h.send(STRANGER, "/admin"))
    assert alerts(await h.click(STRANGER, "ad:open:1:0:")) == ["Эта кнопка устарела. Откройте раздел заново."]
    assert "+998901112233" not in h.texts_to(STRANGER)
    home = await h.send(ADMIN, "/admin")
    assert "Админка Bileto" in texts(home)
    card = await h.click(ADMIN, "ad:open:1:0:")
    assert "+998901112233" in texts(card) and "Алишер" in texts(card) and "@user1" in texts(card)
    await h.click(ADMIN, "ad:appr:1:0:")
    assert "№1 эълон маъқулланди" in h.texts_to(SELLER)

    # --- catalog & card (buyer, Russian)
    cat = await h.send(BUYER, "🎟 Все билеты")
    assert "Найдено: 1" in texts(cat)
    assert h.button(BUYER, ITEM) == "card:1:0:"
    card = await h.click(BUYER, "card:1:0:")
    ct = texts(card)
    # labels in the buyer's language, the description in the seller's own words
    assert "Объявление №1" in ct and f"🎟 {DESC}" in ct
    assert "Город: Ташкент" in ct and "Цена: <b>2\xa0000\xa0000 сум</b>" in ct and "договорная" not in ct
    # --- the seller's contacts, straight on the card: a regular marketplace
    assert "Продавец: <b>Алишер</b>" in ct and "+998901112233" in ct and "@user1" in ct
    assert "https://t.me/user1" in h.url_buttons(BUYER)
    assert "Не переводите деньги" in ct and "buy:" not in str([getattr(c, "reply_markup", None) for c in card])

    # --- city filter
    await h.click(BUYER, "cty:")
    assert "Найдено: 1" in texts(await h.click(BUYER, "cat:0:tashkent"))
    assert "В городе Бухара пока нет" in texts(await h.click(BUYER, "cat:0:bukhara"))

    # --- the seller sold it: the admin hears, buyers see «Sold» for a month without the contacts
    assert "30 кун" in texts(await h.click(SELLER, "my:sold:1:0"))
    sold = await h.click(SELLER, "my:sold!:1:0")
    assert "сотилди деб белгиланди" in texts(sold)
    assert "отметил объявление №1 как проданное" in h.texts_to(ADMIN) and "Открыли контакты: 1" in h.texts_to(ADMIN)
    assert (await h.repo.get_listing(1))["status"] == LS.SOLD
    listed = await h.send(BUYER, "🎟 Все билеты")
    assert ITEM + " · ✅ ПРОДАНО" in [b.text for c in listed for b in buttons_of(c)]
    card = texts(await h.click(BUYER, "card:1:0:"))
    assert "Продано" in card and "+998" not in card and "tg://" not in card
    await h.repo.db.execute("UPDATE listings SET sale_reported_at='2020-01-01T00:00:00+00:00' WHERE id=1")
    assert "Пока нет билетов" in texts(await h.send(BUYER, "🎟 Все билеты"))  # a month later it is gone
    assert any("недоступно" in a for a in alerts(await h.click(BUYER, "card:1:0:")))
    stats = texts(await h.click(ADMIN, "ad:stats:0:0:"))
    assert "Продано: 1" in stats and "Оплат размещения: 0" in stats


async def test_listing_fee_is_paid_before_moderation(tmp_path):
    h = await Harness(tmp_path / "fee.db", fee=30_000, payment_token="CLICK:TEST").start()
    try:
        await choose_lang(h, SELLER, "uz")
        await choose_lang(h, ADMIN, "ru")
        assert "Эълон жойлаш — 30\xa0000 сўм, бир марта" in texts(await h.send(SELLER, "/start"))
        assert "30\xa0000 сўм" in texts(await h.send(SELLER, "➕ Чипта сотиш"))
        await h.send(SELLER, "/start")
        sent = await create_listing(h)
        invoices = [c for c in sent if type(c).__name__ == "SendInvoice"]
        assert len(invoices) == 1
        inv = invoices[0]
        assert (inv.currency, inv.prices[0].amount, inv.payload, inv.provider_token) == \
            ("UZS", 3_000_000, "fee:1", "CLICK:TEST")
        assert "тўлаш қолди" in texts(sent) and "Instagram" in texts(sent)
        assert type(sent[-1]).__name__ == "SendInvoice"  # the invoice stays at the bottom of the chat
        assert (await h.repo.get_listing(1))["status"] == LS.UNPAID
        assert "Новое объявление" not in h.texts_to(ADMIN)  # not before the payment

        # Telegram asks first: a wrong sum, someone else's listing, a strange payload are refused
        def answer(calls):
            return next(c for c in calls if type(c).__name__ == "AnswerPreCheckoutQuery")
        assert answer(await h.pre_checkout(SELLER, "fee:1", 1_000_000)).ok is False
        assert answer(await h.pre_checkout(STRANGER, "fee:1", 3_000_000)).ok is False
        assert answer(await h.pre_checkout(SELLER, "nonsense", 3_000_000)).ok is False
        assert answer(await h.pre_checkout(SELLER, "fee:1", 3_000_000)).ok is True

        paid = await h.pay(SELLER, "fee:1", 3_000_000)
        assert "30\xa0000 сўм тўлов қабул қилинди" in texts(paid)
        listing = await h.repo.get_listing(1)
        assert listing["status"] == LS.PENDING and listing["fee_paid_at"]
        assert "Новое объявление №1" in h.texts_to(ADMIN)
        assert "Оплачено размещение: 30\xa0000" in h.texts_to(ADMIN)
        assert "Размещение оплачено: 30\xa0000" in texts(await h.click(ADMIN, "ad:open:1:0:"))
        # the same payment reported twice changes nothing
        assert texts(await h.pay(SELLER, "fee:1", 3_000_000)) == ""
        assert answer(await h.pre_checkout(SELLER, "fee:1", 3_000_000)).ok is False  # already paid
        stats = texts(await h.click(ADMIN, "ad:stats:0:0:"))
        assert "Оплат размещения: 1" in stats and "Получено: 30\xa0000" in stats

        # editing after the payment is free: straight back to moderation
        await h.click(ADMIN, "ad:appr:1:0:")
        await h.click(SELLER, "my:edit:1:0")
        await h.click(SELLER, "sl:edit:")
        await h.click(SELLER, "sl:field:desc")
        again = await h.send(SELLER, DESC + ", ёнма-ён")
        assert "тўлаб юбориш" not in str([c.reply_markup for c in again])
        resent = await h.click(SELLER, "sl:send:")
        assert not [c for c in resent if type(c).__name__ == "SendInvoice"]
        assert "Instagram" not in texts(resent)  # asked once, not on every edit
        assert (await h.repo.get_listing(1))["status"] == LS.PENDING
    finally:
        await h.stop()


async def test_fee_paid_by_hand_through_the_operator(tmp_path):
    """Until Payme works: the seller writes to the operator, an admin presses «Payment received»."""
    h = await Harness(tmp_path / "manual.db", fee=30_000, fee_manual=True).start()
    try:
        await choose_lang(h, SELLER, "uz")
        await choose_lang(h, ADMIN, "ru")
        assert "Тўлов — эълонни юборгандан кейин оператор орқали" in texts(await h.send(SELLER, "➕ Чипта сотиш"))
        await h.send(SELLER, "/start")
        sent = await create_listing(h)
        assert not [c for c in sent if type(c).__name__ == "SendInvoice"]
        assert "Операторга (@s_sarvar) ёзинг" in texts(sent) and "№1" in texts(sent)
        assert "t.me/s_sarvar" in str([getattr(c, "reply_markup", None) for c in sent])
        assert (await h.repo.get_listing(1))["status"] == LS.UNPAID
        assert "Объявление №1 ждёт оплаты 30\xa0000 сум" in h.texts_to(ADMIN)

        assert "t.me/s_sarvar" in str([getattr(c, "reply_markup", None) for c in await h.click(SELLER, "my:pay:1:0")])
        assert "Подтвердить, что за объявление №1 получено" in texts(await h.click(ADMIN, "ad:fee:1:0:"))
        await h.click(ADMIN, "ad:fee!:1:0:")
        listing = await h.repo.get_listing(1)
        assert listing["status"] == LS.PENDING and listing["fee_paid_at"]
        assert "30\xa0000 сўм тўлов қабул қилинди" in h.texts_to(SELLER)
        assert "Новое объявление №1" in h.texts_to(ADMIN)
        assert any("уже" in a.lower() or "оплач" in a.lower() for a in alerts(await h.click(ADMIN, "ad:fee!:1:0:")))
        assert "Оплат размещения: 1" in texts(await h.click(ADMIN, "ad:stats:0:0:"))
        # paid and published: buyers see it as checked
        await h.click(ADMIN, "ad:appr:1:0:")
        await choose_lang(h, BUYER, "ru")
        lst = await h.send(BUYER, "🎟 Все билеты")
        assert ITEM + " · ✔️" in [b.text for c in lst for b in buttons_of(c)]
        assert "✔️ <b>Проверено</b>" in texts(await h.click(BUYER, "card:1:0:"))
    finally:
        await h.stop()


async def test_unpaid_listing_can_be_paid_later(tmp_path):
    h = await Harness(tmp_path / "later.db", fee=30_000, payment_token="CLICK:TEST").start()
    try:
        await choose_lang(h, SELLER, "uz")
        await create_listing(h)
        card = texts(await h.click(SELLER, "my:open:1:0"))
        assert "Эълон жойлаш тўланмаган: 30\xa0000 сўм" in card
        again = await h.click(SELLER, "my:pay:1:0")
        assert [c for c in again if type(c).__name__ == "SendInvoice"]
        await choose_lang(h, STRANGER, "ru")
        assert alerts(await h.click(STRANGER, "my:pay:1:0")) == ["Объявление не найдено."]
        # withdrawn while unpaid: it never reached the admins and still owes the fee
        await h.click(SELLER, "my:wd!:1:0")
        assert (await h.repo.get_listing(1))["status"] == LS.WITHDRAWN
        assert alerts(await h.click(SELLER, "my:pay:1:0"))
    finally:
        await h.stop()


async def test_admin_sees_who_made_a_listing_and_did_not_pay(tmp_path):
    h = await Harness(tmp_path / "nopay.db", fee=30_000, payment_token="CLICK:TEST").start()
    try:
        await choose_lang(h, SELLER, "uz")
        for _ in range(3):
            await create_listing(h)
        await h.pay(SELLER, "fee:2", 3_000_000)  # №2 is paid: not in the list
        await h.click(SELLER, "my:wd!:3:0")  # №3 is withdrawn without paying: in the list, marked
        await h.repo.payme_insert("payme-1", 1, 3_000_000, 1, 1)  # a payment for №1 was started and not finished
        await choose_lang(h, ADMIN, "ru")
        rows, totals = await h.repo.fee_debtors(10, 0)
        assert [r["id"] for r in rows] == [3, 1]
        assert totals == {"listings": 2, "people": 1, "waiting": 1, "fees": 30_000, "paid": 1, "total": 3, "gone": 1}
        await h.click(ADMIN, "ad:stats:0:0:")
        assert h.button(ADMIN, "Не оплатили (2)") == "ad:lst:0:0:nopay"
        text = texts(await h.click(ADMIN, "ad:lst:0:0:nopay"))
        assert "• ждут оплаты: 1 (на 30\xa0000 сум)\n• сняли, не оплатив: 1" in text
        assert "• всего платных объявлений: 3\n• из них оплачено: 1" in text
        gone, one = (block for block in text.split("\n• ") if block.startswith("№"))  # newest first: №3, №1
        assert 'tg://user?id=1">Алишер</a> @user1' in one and "+998901112233" in one
        assert "начал платить в Payme: 1" in one and RU_WITHDRAWN not in one
        assert "Payme" not in gone and RU_WITHDRAWN in gone
        assert gone.startswith("№3 ") and one.startswith("№1 ") and "№2" not in text
        # the card opened from the list comes back to it
        assert h.button(ADMIN, "№1") == "ad:open:1:0:nopay"
        await h.click(ADMIN, "ad:open:1:0:nopay")
        assert h.button(ADMIN, "Назад") == "ad:lst:0:0:nopay"
    finally:
        await h.stop()


async def test_wizard_navigation_and_validation(h):
    await choose_lang(h, SELLER, "ru")
    first = await h.send(SELLER, "➕ Продать билет")
    assert "Шаг 1/4" in texts(first) and "Опишите билет (10–500 символов)" in texts(first)
    # the first question of a new listing: nothing to go back to
    assert [b.callback_data for b in buttons_of(first[-1])] == ["sl:cancel:"]
    assert "минимум 10 символов" in texts(await h.send(SELLER, "Концерт"))
    assert "максимум 500 символов" in texts(await h.send(SELLER, "я" * 501))
    assert "контакты" in texts(await h.send(SELLER, "Концерт Севары, пишите @alisher_tickets"))
    desc = "Концерт Севары Назархан, 25 декабря 19:00, партер, ряд 7, 2 билета рядом"
    assert "Шаг 2/4" in texts(await h.send(SELLER, desc))
    assert "цифрами" in texts(await h.send(SELLER, "дорого"))
    asked = await h.send(SELLER, "3000000")  # the price is not repeated back: the city is asked straight away
    assert len(asked) == 1 and texts(asked).startswith("<b>Шаг 3/4.</b> В каком городе")
    assert "Шаг 2/4" in texts(await h.click(SELLER, "sl:back:"))  # back to the price
    await h.send(SELLER, "3000000")
    assert "Выберите действие" in texts(await h.send(SELLER, "Самарканд"))  # the city is a button, not a text
    named = await h.click(SELLER, "sl:city:samarkand")
    assert "<b>Самарканд</b>" in texts(named) and "Шаг 4/4" in texts(named)
    assert "Шаг 3/4" in texts(await h.click(SELLER, "sl:back:"))  # back to the city
    assert alerts(await h.click(SELLER, "sl:city:moscow")) == ["Эта кнопка устарела. Откройте раздел заново."]
    await h.click(SELLER, "sl:city:samarkand")
    assert "от 2 до 60" in texts(await h.send(SELLER, "А"))
    await h.send(SELLER, "Алишер")
    assert "Не удалось распознать номер" in texts(await h.send(SELLER, "12"))
    await h.send(SELLER, "+998901112233")
    # change the price from the preview, then send: no fee while payments are off
    await h.click(SELLER, "sl:edit:")
    await h.click(SELLER, "sl:field:price")
    changed = await h.send(SELLER, "2 500 000")
    assert "Цена: <b>2\xa0500\xa0000 сум" in texts(changed)
    assert "📤 Отправить" in str([c.reply_markup for c in changed])
    await h.click(SELLER, "sl:accept:")
    await h.click(SELLER, "sl:send:")
    listing = await h.repo.get_listing(1)
    assert listing["price"] == 2_500_000 and listing["status"] == LS.PENDING
    assert (listing["description"], listing["city"], listing["price_negotiable"]) == (desc, "samarkand", 0)
    assert (listing["seller_name"], listing["seller_phone"]) == ("Алишер", "+998901112233")
    # main-menu buttons work from anywhere and cancel the wizard
    await h.send(SELLER, "➕ Продать билет")
    how = await h.send(SELLER, "ℹ️ Как это работает")
    assert "не организатор мероприятий и не билетная касса" in texts(how)
    assert "Выберите действие" in texts(await h.send(SELLER, desc))  # wizard was cancelled: not taken as a description


async def test_my_listings_edit_withdraw(h):
    await choose_lang(h, SELLER, "uz")
    await choose_lang(h, ADMIN, "ru")
    await create_listing(h)
    await h.click(ADMIN, "ad:rej:1:0:")
    await h.send(ADMIN, "Уберите контакты из описания")
    assert "рад этилди" in h.texts_to(SELLER) and "Уберите контакты" in h.texts_to(SELLER)

    my = await h.send(SELLER, "📂 Менинг эълонларим")
    assert "Рад этилган" in str([c.reply_markup for c in my])
    await h.click(SELLER, "my:open:1:0")
    await h.click(SELLER, "my:edit:1:0")
    await h.click(SELLER, "sl:edit:")
    await h.click(SELLER, "sl:field:desc")
    await h.send(SELLER, "Тоза тавсиф")
    await h.click(SELLER, "sl:send:")
    assert "қайта текширувга" in h.texts_to(SELLER)
    assert (await h.repo.get_listing(1))["status"] == LS.PENDING
    assert "изменено и ждёт повторной модерации" in h.texts_to(ADMIN)

    await h.click(ADMIN, "ad:appr:1:0:")

    # someone else cannot touch my listing
    await choose_lang(h, STRANGER, "ru")
    assert alerts(await h.click(STRANGER, "my:wd!:1:0")) == ["Эта кнопка устарела. Откройте раздел заново."]

    await h.click(SELLER, "my:wd:1:0")
    await h.click(SELLER, "my:wd!:1:0")
    assert (await h.repo.get_listing(1))["status"] == LS.WITHDRAWN
    assert "Продавец снял объявление №1" in h.texts_to(ADMIN)

    # deleted: the seller no longer has it, the admin still does and gives it back
    await h.click(SELLER, "my:del:1:0")
    await h.click(SELLER, "my:del!:1:0")
    assert (await h.repo.get_listing(1))["deleted_at"]
    assert "Продавец удалил объявление №1" in h.texts_to(ADMIN)
    assert await h.repo.seller_listings(SELLER, 10, 0) == ([], 0)
    assert len(alerts(await h.click(SELLER, "my:open:1:0"))) == 1
    card = await h.click(ADMIN, "ad:open:1:0:")
    assert "ad:undel:1" in str([getattr(c, "reply_markup", None) for c in card]) and "Удалено продавцом" in texts(card)
    await h.click(ADMIN, "ad:undel:1:0:")
    assert (await h.repo.get_listing(1))["deleted_at"] is None
    assert "тикланди" in h.texts_to(SELLER)
    assert (await h.repo.seller_listings(SELLER, 10, 0))[1] == 1


async def test_support_and_language_switch(h):
    await choose_lang(h, BUYER, "ru")
    sup = await h.send(BUYER, "💬 Поддержка")
    assert "@s_sarvar" in texts(sup) and "https://t.me/s_sarvar" in h.url_buttons(BUYER)
    await h.send(BUYER, "🌐 Сменить язык")
    switched = await h.click(BUYER, "lang:uz")
    assert "Тил: ўзбекча" in texts(switched)
    assert "ёрдам хизмати" in texts(await h.send(BUYER, "💬 Ёрдам"))


async def test_restart_keeps_language_data_and_wizard(tmp_path):
    db = tmp_path / "restart.db"
    h1 = await Harness(db).start()
    await choose_lang(h1, SELLER, "uz")
    await h1.send(SELLER, "➕ Чипта сотиш")
    await h1.send(SELLER, DESC)
    await h1.send(SELLER, "2 000 000")
    await h1.stop()

    h2 = await Harness(db).start()  # "restart"
    nxt = await h2.click(SELLER, "sl:city:tashkent")  # wizard continues at the city step, in Uzbek
    assert "<b>Тошкент</b>" in texts(nxt) and "4/4-қадам" in texts(nxt)
    draft = (await h2.dp.storage.get_data(_key(h2)))["draft"]
    assert draft == {"description": DESC, "price": 2_000_000, "city": "tashkent"}  # what was typed before it
    welcome = await h2.send(SELLER, "/start")
    assert "Тилни танланг" not in texts(welcome) and "Эълон жойлаш — бепул" in texts(welcome)
    await h2.stop()


async def test_bot_ignores_group_chats(h):
    upd = {"message": {"message_id": 5, "date": 0, "chat": {"id": -100, "type": "supergroup"},
                       "from": h._user(SELLER), "text": "/start"}}
    assert await h._feed(upd) == []


def _key(h):
    from aiogram.fsm.storage.base import StorageKey
    return StorageKey(bot_id=h.bot.id, chat_id=SELLER, user_id=SELLER)


async def test_admin_asks_every_seller_to_update_the_price(h):
    await choose_lang(h, SELLER, "uz")
    await choose_lang(h, ADMIN, "ru")
    await create_listing(h)                       # №1, in moderation
    await create_listing(h)                       # №2, published
    await h.repo.approve(2, ADMIN)
    await h.repo.touch_user(STRANGER, "user3", "Name3")
    from .test_core import draft as repo_draft
    gone = await h.repo.create_listing(STRANGER, "ru", repo_draft())
    await h.repo.withdraw_by_seller(gone, STRANGER)  # withdrawn: not asked

    assert "Админка" not in texts(await h.send(STRANGER, "/askprice"))  # admins only
    ask = texts(await h.send(ADMIN, "/askprice"))
    assert "1 продавцам (2 объявлений" in ask
    before = len(h.to(SELLER))
    done = await h.click(ADMIN, "ad:askp!:0:0:")
    assert "Отправлено: 1. Не доставлено: 0" in texts(done)
    got = h.to(SELLER)[before:]
    assert len(got) == 1 and "Бу Bileto оператори" in texts(got) and "Bileto жамоаси" in texts(got)
    assert [b.callback_data for c in got for b in buttons_of(c)] == ["my:open:1:0", "my:open:2:0"]
    assert not h.to(STRANGER)[-1:] or "нархини" not in texts(h.to(STRANGER)[-1:])


async def test_admin_sees_how_many_people_come(h, tmp_path):
    """Unique people per day through the bot and the Mini App; the admins are not counted."""
    await choose_lang(h, SELLER, "ru")
    await choose_lang(h, BUYER, "uz")
    await h.send(BUYER, "🎟 Барча чипталар")  # the same person twice a day is one visit
    await h.repo.touch_user(STRANGER, None, "Mini App", source="app")
    await h.repo.touch_user(SELLER, None, "Seller", source="app")
    # someone who came 3 days ago and not since
    old = (today_local() - timedelta(days=3)).isoformat()
    await h.repo.db.execute("INSERT INTO visits(day, user_id, source) VALUES (?,?,?)", (old, 77, "bot"))
    await choose_lang(h, ADMIN, "ru")
    v = await h.repo.visit_stats(exclude=h.cfg.admin_ids)
    assert (v["today"], v["today_bot"], v["today_app"], v["d7"], v["d7_app"]) == (3, 2, 2, 4, 2)
    assert v["new_today"] == 3 and v["days"][3]["came"] == 1
    text = texts(await h.click(ADMIN, "ad:stats:0:0:"))
    assert "• сегодня: <b>3</b>\n   бот: 2\n   Mini App: 2" in text and "• за 7 дней: 4\n" in text
    assert "Админы не считаются" in text


# ------------------------------------------------------------------ alerts
async def test_alert_buyer_hears_about_a_matching_listing(h):
    cheap = 4  # wants Tashkent too, but only up to 1 000 000
    for uid, lang in ((SELLER, "uz"), (BUYER, "ru"), (STRANGER, "ru"), (cheap, "ru"), (ADMIN, "ru")):
        await choose_lang(h, uid, lang)

    # the buyer: menu -> add -> Tashkent -> up to 3 000 000
    menu = await h.send(BUYER, "🔔 Уведомления")
    assert "Выберите город и цену" in texts(menu)
    assert h.button(BUYER, "Добавить уведомление") == "al:new:"
    assert "В каком городе" in texts(await h.click(BUYER, "al:new:"))
    assert h.button(BUYER, "Любой город") == "al:city:any" and h.button(BUYER, "Ташкент") == "al:city:tashkent"
    assert "<b>Ташкент</b>" in texts(await h.click(BUYER, "al:city:tashkent"))
    assert h.button(BUYER, "до 2\xa0000\xa0000") == "al:price:tashkent-2000000"
    assert h.button(BUYER, "Любая цена") == "al:price:tashkent-0"
    saved = await h.click(BUYER, "al:price:tashkent-3000000")
    assert "Сохранено: Ташкент · до 3\xa0000\xa0000 сум" in texts(saved)

    # another city, the price typed by hand
    await h.click(STRANGER, "al:city:samarkand")
    assert "Укажите цену цифрами" in texts(await h.send(STRANGER, "5"))
    assert "Самарканд · до 5\xa0000\xa0000 сум" in texts(await h.send(STRANGER, "5 000 000"))
    # a menu button pressed on the price step opens its section, it is not read as a price
    assert "<b>Любой город</b>" in texts(await h.click(STRANGER, "al:city:any"))
    assert "Укажите цену" not in texts(await h.send(STRANGER, "📂 Мои объявления"))

    await h.click(cheap, "al:price:tashkent-1000000")
    await h.click(SELLER, "al:price:any-0")  # any city and price: still never their own listing
    other_city = 5  # any price, but only in Samarkand: a ticket in Tashkent is not for them
    await choose_lang(h, other_city, "ru")
    await h.click(other_city, "al:price:samarkand-0")
    assert [(a["city"], a["max_price"]) for a in await h.repo.user_alerts(other_city)] == [("samarkand", None)]

    await create_listing(h)  # Tashkent, 2 000 000
    calls = await h.click(ADMIN, "ad:appr:1:0:")
    hits = [c for c in calls if "Новый билет по вашему запросу" in texts([c]) or "янги чипта" in texts([c])]
    assert [c.chat_id for c in hits] == [BUYER]
    assert "Объявление №1" in texts(hits) and "2\xa0000\xa0000 сум" in texts(hits) and DESC in texts(hits)
    assert h.button(BUYER, "Открыть объявление") == "card:1:0:"
    assert h.button(BUYER, "Настроить уведомления") == "al:menu:"
    assert await h.repo.claim_alerts(1) == []  # published again after an edit: nobody hears twice

    # the seller brings the price down to 900 000 and it is published again: the one who wanted it under
    # 1 000 000 hears now, the others not again
    await h.repo.db.execute("UPDATE listings SET price=900000 WHERE id=1")
    assert await h.repo.claim_alerts(1) == [cheap]
    assert await h.repo.claim_alerts(1) == []

    # the same city again only changes the price; deleting takes it off the list
    await h.click(BUYER, "al:price:tashkent-5000000")
    alerts_now = await h.repo.user_alerts(BUYER)
    assert [(a["city"], a["max_price"]) for a in alerts_now] == [("tashkent", 5_000_000)]
    assert "Выберите город и цену" in texts(await h.click(BUYER, f"al:del:{alerts_now[0]['id']}"))


async def test_alert_from_catalog_and_limit(h):
    await choose_lang(h, BUYER, "ru")
    await h.send(BUYER, "🎟 Все билеты")
    assert h.button(BUYER, "Сообщать о новых") == "al:new:"  # an empty catalog offers to tell when one appears
    # ... and with the city of the filter: straight to the price
    assert "В городе Бухара пока нет" in texts(await h.click(BUYER, "cat:0:bukhara"))
    assert h.button(BUYER, "Сообщать о новых") == "al:new:bukhara"
    assert "Шаг 2 из 2. <b>Бухара</b>" in texts(await h.click(BUYER, "al:new:bukhara"))
    assert h.button(BUYER, "Любая цена") == "al:price:bukhara-0"
    for city in ("tashkent", "samarkand", "bukhara", "andijan", "namangan"):
        await h.click(BUYER, f"al:price:{city}-0")
    full = await h.click(BUYER, "al:price:fergana-0")
    assert "не больше 5 уведомлений" in texts(full) and len(await h.repo.user_alerts(BUYER)) == 5
    assert not [b for c in full for b in buttons_of(c) if "Добавить уведомление" in b.text]
    assert alerts(await h.click(BUYER, "al:price:moscow-0")) == ["Эта кнопка устарела. Откройте раздел заново."]
