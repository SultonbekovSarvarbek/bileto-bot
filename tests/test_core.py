"""Business rules: the listing fee, validation, statuses, one payment per listing, persistence."""
import pytest

from bileto.money import calc_commission, fmt_money
from bileto.repo import LS, Repo, RepoError
from bileto.validators import ValidationError, contains_contacts, normalize_phone, parse_description, parse_price


def draft(price=2_000_000, **kw):
    d = {
        "description": "Концерт Севары, 25 декабря, партер, 2 билета", "price": price, "city": "tashkent",
        "seller_name": "Алишер", "seller_phone": "+998901112233",
    }
    d.update(kw)
    return d


@pytest.fixture
async def repo(tmp_path):
    r = Repo(tmp_path / "t.db", 10)
    await r.connect()
    for uid in (1, 2, 3, 99):
        await r.touch_user(uid, f"user{uid}", f"User {uid}")
    yield r
    await r.close()


# ------------------------------------------------------------------ money
def test_commission_example_from_spec():
    c = calc_commission(2_000_000, 10)
    assert (c.commission, c.net) == (200_000, 1_800_000)


def test_commission_rounding_and_sum():
    for price in (10_001, 1_234_567, 99_999_999, 15):
        c = calc_commission(price, 10)
        assert c.commission + c.net == price
    assert calc_commission(15, 10).commission == 2  # 1.5 -> rounded half up


def test_fmt_money():
    assert fmt_money(2_000_000) == "2 000 000"


# ------------------------------------------------------------------ validators
def test_price_parsing():
    assert parse_price("2 000 000") == 2_000_000
    assert parse_price("1.500.000 сум") == 1_500_000
    for bad in ("abc", "5000", "999999999", "", "-100000"):
        with pytest.raises(ValidationError):
            parse_price(bad)


def test_phone():
    assert normalize_phone("+998 90 123-45-67") == "+998901234567"
    assert normalize_phone("90 123 45 67") == "+998901234567"
    with pytest.raises(ValidationError):
        normalize_phone("123")


@pytest.mark.parametrize("text", [
    "звоните +998 90 123 45 67", "пишите @alisher_tickets", "t.me/alisher", "tel 901234567",
    "https://example.com", "mail me a@b.uz", "998901234567",
])
def test_contacts_detected(text):
    assert contains_contacts(text)


@pytest.mark.parametrize("text", [
    "Осталось 7 месяцев, цена 1 500 000", "Годовой безлимит до мая", "12 500 000 сум, торг", "Қолган 5 ой",
])
def test_no_false_positive(text):
    assert not contains_contacts(text)


def test_description_rejects_contacts():
    with pytest.raises(ValidationError, match="bad_contacts"):
        parse_description("звоните 90 123 45 67")


# ------------------------------------------------------------------ listings
async def test_name_and_phone_are_required(repo):
    """Buyers call the seller: a listing without a phone is no use to anyone."""
    for missing in ("seller_name", "seller_phone"):
        with pytest.raises(RepoError, match="incomplete"):
            await repo.create_listing(1, "ru", draft(**{missing: ""}))


async def test_unpaid_listing_waits_for_the_fee(repo):
    lid = await repo.create_listing(1, "ru", draft(), fee=30_000)
    listing = await repo.get_listing(lid)
    assert (listing["status"], listing["fee_amount"], listing["fee_paid_at"]) == (LS.UNPAID, 30_000, None)
    assert await repo.count_status(LS.PENDING) == 0  # the admins do not see it yet
    with pytest.raises(RepoError, match="bad_status"):
        await repo.approve(lid, 99)
    assert await repo.fee_problem(lid, 2) == "not_found"  # someone else's listing
    assert await repo.fee_problem(lid, 1, 25_000) == "stale"  # an invoice for another sum
    assert await repo.fee_problem(lid, 1, 30_000) is None

    listing, first = await repo.pay_fee(lid, 1, 30_000, "UZS", "charge-1", "click-1")
    assert first and listing["status"] == LS.PENDING and listing["fee_paid_at"]
    assert await repo.fee_problem(lid, 1, 30_000) == "already"
    # Telegram may report the same payment twice: it is counted once
    _, again = await repo.pay_fee(lid, 1, 30_000, "UZS", "charge-1", "click-1")
    assert not again
    s = await repo.stats()
    assert (s["payments"], s["fees"], s["pending"], s["unpaid"]) == (1, 30_000, 1, 0)


async def test_paid_listing_is_edited_for_free(repo):
    lid = await repo.create_listing(1, "ru", draft(), fee=30_000)
    await repo.pay_fee(lid, 1, 30_000, "UZS", "charge-1")
    await repo.approve(lid, 99)
    await repo.update_listing_by_seller(lid, 1, "ru", draft(price=1_500_000))
    assert (await repo.get_listing(lid))["status"] == LS.PENDING  # back to moderation, not to the cashier


async def test_withdrawing_does_not_waive_the_fee(repo):
    lid = await repo.create_listing(1, "ru", draft(), fee=30_000)
    await repo.withdraw_by_seller(lid, 1)
    assert await repo.fee_problem(lid, 1) == "already"  # nothing to pay for while it is withdrawn
    await repo.update_listing_by_seller(lid, 1, "ru", draft())
    assert (await repo.get_listing(lid))["status"] == LS.UNPAID  # editing it back does not skip the fee


async def test_free_listing_goes_straight_to_moderation(repo):
    lid = await repo.create_listing(1, "ru", draft())  # payments are off
    listing = await repo.get_listing(lid)
    assert listing["status"] == LS.PENDING and not repo.fee_due(listing)


async def test_seller_marks_it_sold(repo):
    lid = await repo.create_listing(1, "ru", draft())
    with pytest.raises(RepoError, match="bad_status"):
        await repo.mark_sold(lid, 1)  # not published yet
    await repo.approve(lid, 99)
    with pytest.raises(RepoError, match="not_found"):
        await repo.mark_sold(lid, 2)
    await repo.mark_sold(lid, 1)
    assert (await repo.get_listing(lid))["status"] == LS.SOLD
    rows, total = await repo.catalog(None, 10, 0)  # a month in the list as «Sold»: proof that deals happen here
    assert total == 1 and rows[0]["status"] == LS.SOLD and repo.is_sold_shown(rows[0]) and not repo.is_available(rows[0])
    await repo.db.execute("UPDATE listings SET sale_reported_at='2020-01-01T00:00:00+00:00' WHERE id=?", (lid,))
    assert (await repo.catalog(None, 10, 0))[1] == 0
    with pytest.raises(RepoError, match="bad_status"):
        await repo.update_listing_by_seller(lid, 1, "ru", draft())  # sold is final


async def test_listing_visible_only_after_approval(repo):
    lid = await repo.create_listing(1, "ru", draft())
    assert (await repo.catalog(None, 10, 0))[1] == 0
    await repo.approve(lid, 99)
    rows, total = await repo.catalog(None, 10, 0)
    assert total == 1 and rows[0]["id"] == lid


async def test_catalog_hides_unpaid_and_withdrawn_keeps_sold_a_month(repo):
    ids = [await repo.create_listing(1, "ru", draft()) for _ in range(4)]
    for i in ids:
        await repo.approve(i, 99)
    await repo.withdraw_by_seller(ids[0], 1)
    await repo.mark_sold(ids[1], 1)
    await repo.create_listing(1, "ru", draft(), fee=30_000)  # unpaid
    rows, total = await repo.catalog(None, 10, 0)
    assert total == 3 and rows[0]["id"] == ids[1]  # the sold one is shown for a month, above the free ones
    await repo.pay_fee_manually(ids[3], 99, 30_000)  # «✓ Checked»: above the sold one
    rows, _ = await repo.catalog(None, 10, 0)
    assert [r["id"] for r in rows] == [ids[3], ids[1], ids[2]]
    assert repo.is_available(await repo.get_listing(ids[2]))
    assert not repo.is_available(await repo.get_listing(ids[1]))  # sold: shown, but nobody reaches the seller


async def test_catalog_newest_first_and_city_filter(repo):
    a = await repo.create_listing(1, "ru", draft(city="tashkent"))
    b = await repo.create_listing(1, "ru", draft(city="samarkand"))
    await repo.approve(a, 99)
    await repo.approve(b, 99)
    rows, _ = await repo.catalog(None, 10, 0)
    assert [r["id"] for r in rows] == [b, a]
    rows, total = await repo.catalog("samarkand", 10, 0)
    assert total == 1 and rows[0]["id"] == b
    assert dict(await repo.catalog_cities()) == {"tashkent": 1, "samarkand": 1}


async def test_edit_goes_back_to_moderation(repo):
    lid = await repo.create_listing(1, "ru", draft())
    await repo.approve(lid, 99)
    await repo.update_listing_by_seller(lid, 1, "ru", draft(price=1_500_000))
    listing = await repo.get_listing(lid)
    assert listing["status"] == LS.PENDING and listing["commission_accepted_price"] == 1_500_000
    with pytest.raises(RepoError, match="not_found"):
        await repo.update_listing_by_seller(lid, 2, "ru", draft())  # someone else's listing


async def test_reject_with_reason(repo):
    lid = await repo.create_listing(1, "ru", draft())
    listing = await repo.reject(lid, 99, "Контакты в описании")
    assert listing["status"] == LS.REJECTED and listing["reject_reason"] == "Контакты в описании"
    with pytest.raises(RepoError, match="bad_status"):
        await repo.approve(lid, 99)


async def test_data_survives_restart(tmp_path):
    path = tmp_path / "persist.db"
    r = Repo(path)
    await r.connect()
    await r.touch_user(1, "u", "U")
    await r.set_lang(1, "uz")
    lid = await r.create_listing(1, "uz", draft())
    await r.fsm_set_state("k", "SellForm:price")
    await r.fsm_set_data("k", {"draft": {"city": "tashkent"}})
    await r.close()

    r2 = Repo(path)
    await r2.connect()
    assert (await r2.get_user(1))["lang"] == "uz"
    assert (await r2.get_listing(lid))["status"] == LS.PENDING
    assert await r2.fsm_get("k") == ("SellForm:price", {"draft": {"city": "tashkent"}})
    await r2.close()


def test_default_commission_is_10(monkeypatch):
    from bileto.config import load_config
    monkeypatch.delenv("COMMISSION_PERCENT", raising=False)
    monkeypatch.setattr("bileto.config.load_dotenv", lambda *a, **k: None)
    assert load_config().commission_percent == 10


def test_description_is_the_listing():
    """A ticket is described in the seller's own words: long enough to say what it is, without contacts."""
    text = "Концерт Севары, 25 декабря 19:00, партер, ряд 7, места 15 и 16"
    assert parse_description("  " + text + "\n\n\n\nторг") == text + "\n\nторг"
    for bad, code in (("", "bad_desc_short"), ("2 билета", "bad_desc_short"), ("я" * 501, "bad_desc_long"),
                      (text + ", пишите @seller_1", "bad_contacts")):
        with pytest.raises(ValidationError) as e:
            parse_description(bad)
        assert e.value.code == code


async def test_a_listing_needs_a_description_a_price_and_a_city(repo):
    for missing in ("description", "price", "city", "seller_name", "seller_phone"):
        with pytest.raises(RepoError) as e:
            await repo.create_listing(1, "ru", draft(**{missing: ""}))
        assert e.value.code == "incomplete"
    listing = await repo.get_listing(await repo.create_listing(1, "ru", draft()))
    assert listing["status"] == LS.PENDING and listing["description"].startswith("Концерт Севары")
