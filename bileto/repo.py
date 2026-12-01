"""SQLite storage and all business rules of the marketplace.

Every state change goes through this module, so the rules (who may do what,
one payment per listing fee) live in one place and are covered by tests.
"""
from __future__ import annotations

import asyncio
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import aiosqlite


# Uzbekistan has no DST: UTC+5 all year round.
TZ = timezone(timedelta(hours=5))


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def today_local() -> date:
    return datetime.now(TZ).date()


class LS:  # listing statuses
    UNPAID = "unpaid"        # filled in, the listing fee is not paid yet: nobody but the seller sees it
    PENDING = "pending"      # waiting for moderation
    APPROVED = "approved"    # published in the catalog
    REJECTED = "rejected"    # rejected by admin with a reason
    WITHDRAWN = "withdrawn"  # taken down by the seller
    REMOVED = "removed"      # taken down by an admin
    RESERVED = "reserved"    # in a safe deal the seller agreed to: out of the catalog until the deal ends
    SOLD = "sold"            # the seller marked it sold

    ALL = (UNPAID, PENDING, APPROVED, REJECTED, WITHDRAWN, REMOVED, RESERVED, SOLD)
    SELLER_EDITABLE = (UNPAID, PENDING, APPROVED, REJECTED, WITHDRAWN, REMOVED)
    SELLER_WITHDRAWABLE = (UNPAID, PENDING, APPROVED, REJECTED)
    SELLER_DELETABLE = (REJECTED, WITHDRAWN, REMOVED, SOLD)  # no longer on sale: the seller may hide it for good
    SELLER_SELLABLE = (APPROVED,)  # «Sold»: the seller takes it out of the catalog for good
    ADMIN_REMOVABLE = (PENDING, APPROVED, REJECTED)


class OS:  # offer statuses: a buyer's price for a listing and the seller's answer
    OPEN = "open"          # bargaining: ``turn`` says who answers
    AGREED = "agreed"      # one side took the other's price: they finish the deal themselves, by the seller's contacts
    DECLINED = "declined"  # one side said no
    CLOSED = "closed"      # nobody answered in time, or the listing is no longer on sale


class DS:  # safe deal statuses: the buyer pays the operator, who pays the seller once the ticket is handed over
    REQUESTED = "requested"  # the buyer asked for it: the seller says yes or no
    ACCEPTED = "accepted"    # the seller agreed: the listing is held, the operator takes the buyer's money
    PAID = "paid"            # the operator has the money: the seller hands the ticket over
    DONE = "done"            # handed over, the seller is paid out, the listing is sold
    DECLINED = "declined"    # the seller said no
    CANCELLED = "cancelled"  # called off: a side (before the money), an admin, nobody answered, another buyer's deal went on

    LIVE = (REQUESTED, ACCEPTED, PAID)


SELLER, BUYER = "seller", "buyer"  # the two sides of an offer or a deal


class RepoError(Exception):
    """Business rule violation. ``code`` is mapped to a user/admin message."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY,           -- Telegram user id
    lang          TEXT,
    username      TEXT,
    tg_name       TEXT,
    contact_name  TEXT,
    contact_phone TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);

-- Who came on which day (Tashkent time), through the bot or the Mini App: one row per person, day and way.
CREATE TABLE IF NOT EXISTS visits (
    day      TEXT NOT NULL,      -- YYYY-MM-DD
    user_id  INTEGER NOT NULL,
    source   TEXT NOT NULL,      -- bot | app
    PRIMARY KEY (day, user_id, source)
);

CREATE TABLE IF NOT EXISTS listings (
    id                        INTEGER PRIMARY KEY AUTOINCREMENT,
    seller_id                 INTEGER NOT NULL REFERENCES users(id),
    lang                      TEXT NOT NULL,
    city                      TEXT NOT NULL,
    description               TEXT NOT NULL,      -- the ticket in the seller's words: the event, the date, the seats
    price                     INTEGER NOT NULL CHECK (price > 0),
    price_negotiable          INTEGER NOT NULL DEFAULT 0,  -- 1: price is open to negotiation
    seller_name               TEXT NOT NULL,
    seller_phone              TEXT NOT NULL,
    commission_accepted_price INTEGER NOT NULL,   -- price the seller explicitly accepted the commission for
    commission_percent        INTEGER,            -- the rate the seller accepted; a later change of rate does not touch it
    status                    TEXT NOT NULL,
    reject_reason             TEXT,
    reserved_request_id       INTEGER,
    final_price               INTEGER,
    final_price_confirmed     INTEGER NOT NULL DEFAULT 0,
    sale_reported_at          TEXT,
    created_at                TEXT NOT NULL,
    updated_at                TEXT NOT NULL,
    published_at              TEXT,
    fee_amount                INTEGER,            -- the listing fee to pay, сум; NULL or 0: placed for free
    fee_paid_at               TEXT,               -- when the seller paid it
    fee_charge_id             TEXT,               -- Telegram's payment charge id: one payment, one listing
    deleted_at                TEXT,               -- the seller deleted it: hidden from them and the buyers, kept for the admins
    terms_accepted_at         TEXT                -- when the seller ticked «I accept the offer and the commission»
);
CREATE INDEX IF NOT EXISTS ix_listings_catalog ON listings(status, city, published_at);
CREATE INDEX IF NOT EXISTS ix_listings_seller ON listings(seller_id);

CREATE TABLE IF NOT EXISTS fee_payments (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id          INTEGER NOT NULL REFERENCES listings(id),
    user_id             INTEGER NOT NULL,
    amount              INTEGER NOT NULL,          -- сум
    currency            TEXT NOT NULL,
    charge_id           TEXT NOT NULL UNIQUE,      -- telegram_payment_charge_id: never counted twice
    provider_charge_id  TEXT,
    paid_at             TEXT NOT NULL,
    refunded_at         TEXT                       -- Payme cancelled a performed payment (money returned)
);

-- Buyers reaching a seller: opening the listing's contacts, tapping the phone, Telegram or «Call».
-- Lets the admin ask the buyers themselves whether a deal happened (sellers may not report a sale).
CREATE TABLE IF NOT EXISTS contact_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id  INTEGER NOT NULL,
    user_id     INTEGER NOT NULL,
    action      TEXT NOT NULL,                     -- view | call | telegram | copy | offer (pressed «Offer my price»)
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_contact_listing ON contact_events(listing_id, user_id);

-- Payme Merchant API: one row per Payme transaction. Times are Unix milliseconds, as Payme sends them.
CREATE TABLE IF NOT EXISTS payme_transactions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,  -- ours: «transaction» in the answers to Payme
    payme_id      TEXT NOT NULL UNIQUE,
    listing_id    INTEGER NOT NULL,
    amount        INTEGER NOT NULL,                   -- tiyin
    payme_time    INTEGER NOT NULL,                   -- when Payme made it (GetStatement filters by it)
    create_time   INTEGER NOT NULL,
    perform_time  INTEGER NOT NULL DEFAULT 0,
    cancel_time   INTEGER NOT NULL DEFAULT 0,
    state         INTEGER NOT NULL,                   -- 1 created, 2 performed, -1 cancelled, -2 cancelled after perform
    reason        INTEGER
);
CREATE INDEX IF NOT EXISTS ix_payme_listing ON payme_transactions(listing_id, state);
CREATE INDEX IF NOT EXISTS ix_payme_time ON payme_transactions(payme_time);

CREATE TABLE IF NOT EXISTS purchase_requests (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id  INTEGER NOT NULL REFERENCES listings(id),
    buyer_id    INTEGER NOT NULL REFERENCES users(id),
    buyer_name  TEXT NOT NULL,
    buyer_phone TEXT NOT NULL,
    status      TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
-- one active request per buyer per listing
CREATE UNIQUE INDEX IF NOT EXISTS uq_active_request
    ON purchase_requests(listing_id, buyer_id) WHERE status IN ('new', 'selected');

CREATE TABLE IF NOT EXISTS deals (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id           INTEGER NOT NULL UNIQUE REFERENCES listings(id),  -- no double sale
    request_id           INTEGER REFERENCES purchase_requests(id),
    seller_id            INTEGER NOT NULL,
    seller_name          TEXT NOT NULL,
    seller_phone         TEXT NOT NULL,
    buyer_id             INTEGER,
    buyer_name           TEXT,
    buyer_phone          TEXT,
    sale_price           INTEGER NOT NULL,
    commission_percent   INTEGER NOT NULL,
    commission_amount    INTEGER NOT NULL,
    seller_amount        INTEGER NOT NULL,
    closed_at            TEXT NOT NULL,
    closed_by            INTEGER NOT NULL,
    commission_status    TEXT NOT NULL DEFAULT 'pending',
    commission_paid_at   TEXT,
    commission_marked_by INTEGER
);

-- «Offer my price»: a buyer names a price for a listing, the seller agrees, says no or names another one,
-- and so on by turns. Bileto only passes the answers on: the deal itself is between the two of them.
CREATE TABLE IF NOT EXISTS offers (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id   INTEGER NOT NULL REFERENCES listings(id),
    buyer_id     INTEGER NOT NULL,
    seller_id    INTEGER NOT NULL,
    price        INTEGER NOT NULL CHECK (price > 0),  -- on the table now; once agreed, the price they agreed on
    turn         TEXT NOT NULL,                       -- seller | buyer: who answers while it is open
    status       TEXT NOT NULL,
    closed_by    INTEGER,                             -- who declined it; NULL: the time ran out or the listing went
    close_reason TEXT,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
-- one open offer per buyer per listing
CREATE UNIQUE INDEX IF NOT EXISTS uq_open_offer ON offers(listing_id, buyer_id) WHERE status = 'open';
CREATE INDEX IF NOT EXISTS ix_offers_buyer ON offers(buyer_id);
CREATE INDEX IF NOT EXISTS ix_offers_seller ON offers(seller_id);

-- «Safe deal through Bileto», the buyer's choice: the buyer pays the operator by hand, the operator sees the
-- ticket handed over and pays the seller the price minus the commission. The bot keeps the steps.
CREATE TABLE IF NOT EXISTS safe_deals (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id         INTEGER NOT NULL REFERENCES listings(id),
    buyer_id           INTEGER NOT NULL,
    seller_id          INTEGER NOT NULL,
    price              INTEGER NOT NULL CHECK (price > 0),  -- what the buyer pays: the asking price, or the one agreed in an offer
    commission_percent INTEGER NOT NULL,           -- the seller's: kept out of the price
    commission_amount  INTEGER NOT NULL,
    seller_amount      INTEGER NOT NULL,           -- what the seller gets
    status             TEXT NOT NULL,
    accepted_at        TEXT,
    paid_at            TEXT,
    done_at            TEXT,
    closed_by          INTEGER,                    -- who declined, cancelled or completed it; NULL: the bot
    close_reason       TEXT,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);
-- one live deal per buyer per listing
CREATE UNIQUE INDEX IF NOT EXISTS uq_live_deal
    ON safe_deals(listing_id, buyer_id) WHERE status IN ('requested', 'accepted', 'paid');
CREATE INDEX IF NOT EXISTS ix_deals_buyer ON safe_deals(buyer_id);
CREATE INDEX IF NOT EXISTS ix_deals_seller ON safe_deals(seller_id);

CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id INTEGER,
    actor_id   INTEGER,
    action     TEXT NOT NULL,
    details    TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fsm (
    key   TEXT PRIMARY KEY,
    state TEXT,
    data  TEXT
);

CREATE TABLE IF NOT EXISTS settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- «Tell me when one appears»: a buyer's city (or any) and top price (or any); one per buyer and city.
CREATE TABLE IF NOT EXISTS alerts (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    city       TEXT NOT NULL DEFAULT '',   -- '' = any city
    max_price  INTEGER,                    -- сум, the price buyers see; NULL = any price
    created_at TEXT NOT NULL,
    UNIQUE (user_id, city)
);
-- A buyer hears about a listing once: when it is published.
CREATE TABLE IF NOT EXISTS alert_hits (
    user_id    INTEGER NOT NULL,
    listing_id INTEGER NOT NULL,
    sent_at    TEXT NOT NULL,
    PRIMARY KEY (user_id, listing_id)
);
"""


def _row(row: aiosqlite.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


class Repo:
    def __init__(self, db_path: str | Path, commission_percent: int = 10):
        self.db_path = str(db_path)
        self.commission_percent = commission_percent  # of a safe deal: the seller's
        self._db: aiosqlite.Connection | None = None
        # One connection shared by all handlers: the lock keeps transactions from interleaving.
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ setup
    async def connect(self) -> None:
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._db = await aiosqlite.connect(self.db_path, isolation_level=None)
        self._db.row_factory = aiosqlite.Row
        await self._db.execute("PRAGMA journal_mode = WAL")
        await self._db.executescript(SCHEMA)

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    @property
    def db(self) -> aiosqlite.Connection:
        assert self._db is not None, "Repo.connect() was not called"
        return self._db

    async def _one(self, sql: str, params: tuple | dict = ()) -> dict[str, Any] | None:
        async with self.db.execute(sql, params) as cur:
            return _row(await cur.fetchone())

    async def _all(self, sql: str, params: tuple | dict = ()) -> list[dict[str, Any]]:
        async with self.db.execute(sql, params) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def _scalar(self, sql: str, params: tuple | dict = ()) -> Any:
        async with self.db.execute(sql, params) as cur:
            row = await cur.fetchone()
            return row[0] if row else None

    async def _log(self, listing_id: int | None, actor_id: int | None, action: str, **details: Any) -> None:
        await self.db.execute(
            "INSERT INTO events(listing_id, actor_id, action, details, created_at) VALUES (?,?,?,?,?)",
            (listing_id, actor_id, action, json.dumps(details, ensure_ascii=False) if details else None, now_iso()),
        )

    class _Tx:
        def __init__(self, repo: "Repo"):
            self.repo = repo

        async def __aenter__(self):
            await self.repo._lock.acquire()
            await self.repo.db.execute("BEGIN IMMEDIATE")
            return self.repo

        async def __aexit__(self, exc_type, exc, tb):
            try:
                await self.repo.db.execute("ROLLBACK" if exc_type else "COMMIT")
            finally:
                self.repo._lock.release()
            return False

    def tx(self) -> "Repo._Tx":
        return Repo._Tx(self)

    # ------------------------------------------------------------------ users
    async def touch_user(self, user_id: int, username: str | None, tg_name: str | None,
                         source: str = "bot") -> dict[str, Any]:
        """Every message, button or Mini App request: the user's profile, and today's visit (counted once a day)."""
        async with self.tx():
            ts = now_iso()
            await self.db.execute("INSERT OR IGNORE INTO visits(day, user_id, source) VALUES (?,?,?)",
                                  (today_local().isoformat(), user_id, source))
            await self.db.execute(
                """INSERT INTO users(id, username, tg_name, created_at, updated_at) VALUES (?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET username=excluded.username, tg_name=excluded.tg_name,
                   updated_at=excluded.updated_at""",
                (user_id, username, tg_name, ts, ts),
            )
            return await self._one("SELECT * FROM users WHERE id=?", (user_id,))

    async def get_user(self, user_id: int) -> dict[str, Any] | None:
        return await self._one("SELECT * FROM users WHERE id=?", (user_id,))

    async def set_lang(self, user_id: int, lang: str) -> None:
        async with self.tx():
            await self.db.execute("UPDATE users SET lang=?, updated_at=? WHERE id=?", (lang, now_iso(), user_id))

    async def save_contact(self, user_id: int, name: str, phone: str) -> None:
        async with self.tx():
            await self.db.execute(
                "UPDATE users SET contact_name=?, contact_phone=?, updated_at=? WHERE id=?",
                (name, phone, now_iso(), user_id),
            )

    # --------------------------------------------------------------- listings
    async def get_listing(self, listing_id: int) -> dict[str, Any] | None:
        return await self._one("SELECT * FROM listings WHERE id=?", (listing_id,))

    @staticmethod
    def is_available(listing: dict[str, Any] | None) -> bool:
        """Visible in the catalog: buyers can reach the seller, offer a price, ask for a safe deal."""
        return bool(listing) and listing["status"] == LS.APPROVED

    @staticmethod
    def _check_draft(draft: dict[str, Any]) -> None:
        # The name and the phone are shown to every buyer: without them nobody can reach the seller.
        required = ("description", "price", "city", "seller_name", "seller_phone")
        if any(draft.get(k) in (None, "") for k in required):
            raise RepoError("incomplete")

    async def create_listing(self, seller_id: int, lang: str, draft: dict[str, Any], fee: int = 0,
                             accepted: bool = False) -> int:
        """``fee``: what the seller pays to place it; until then it waits as unpaid, unseen by the admins.
        ``accepted``: the seller ticked «I accept the offer and the commission of a safe deal»."""
        self._check_draft(draft)
        async with self.tx():
            ts = now_iso()
            cur = await self.db.execute(
                """INSERT INTO listings(seller_id, lang, city, description, price, price_negotiable, seller_name,
                       seller_phone, commission_accepted_price, commission_percent, status, created_at, updated_at,
                       fee_amount)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    seller_id, lang, draft["city"], draft["description"], draft["price"],
                    int(bool(draft.get("price_negotiable"))), draft["seller_name"], draft["seller_phone"],
                    draft["price"], self.commission_percent,
                    LS.UNPAID if fee > 0 else LS.PENDING, ts, ts, fee if fee > 0 else None,
                ),
            )
            listing_id = cur.lastrowid
            if accepted:
                await self.db.execute("UPDATE listings SET terms_accepted_at=? WHERE id=?", (ts, listing_id))
            await self._log(listing_id, seller_id, "created", price=draft["price"])
            return listing_id

    async def update_listing_by_seller(self, listing_id: int, seller_id: int, lang: str, draft: dict[str, Any]) -> None:
        self._check_draft(draft)
        async with self.tx():
            listing = await self.seller_listing(listing_id, seller_id)
            if not listing:
                raise RepoError("not_found")
            if listing["status"] not in LS.SELLER_EDITABLE:
                raise RepoError("bad_status")
            # Paid once, edited for free: only a listing still waiting for its fee stays unpaid.
            status = LS.UNPAID if self.fee_due(listing) else LS.PENDING
            await self.db.execute(
                """UPDATE listings SET lang=?, city=?, description=?, price=?, price_negotiable=?, seller_name=?,
                       seller_phone=?, commission_accepted_price=?, commission_percent=?, status=?, reject_reason=NULL,
                       published_at=NULL, sale_reported_at=NULL, updated_at=?
                   WHERE id=?""",
                (
                    lang, draft["city"], draft["description"], draft["price"],
                    int(bool(draft.get("price_negotiable"))), draft["seller_name"], draft["seller_phone"],
                    draft["price"], self.commission_percent, status, now_iso(), listing_id,
                ),
            )
            await self._log(listing_id, seller_id, "edited", price=draft["price"])

    async def seller_listings(self, seller_id: int, limit: int, offset: int) -> tuple[list[dict[str, Any]], int]:
        total = await self._scalar("SELECT COUNT(*) FROM listings WHERE seller_id=? AND deleted_at IS NULL", (seller_id,))
        rows = await self._all(
            "SELECT * FROM listings WHERE seller_id=? AND deleted_at IS NULL ORDER BY id DESC LIMIT ? OFFSET ?",
            (seller_id, limit, offset)
        )
        return rows, total

    async def seller_listing(self, listing_id: int, seller_id: int) -> dict[str, Any] | None:
        """The seller's own listing; None for somebody else's and for one they deleted."""
        listing = await self.get_listing(listing_id)
        return listing if listing and listing["seller_id"] == seller_id and not listing["deleted_at"] else None

    async def delete_by_seller(self, listing_id: int, seller_id: int) -> None:
        """«Delete»: the seller no longer sees it and neither do the buyers. The row stays: an admin can restore it."""
        async with self.tx():
            listing = await self.seller_listing(listing_id, seller_id)
            if not listing:
                raise RepoError("not_found")
            if listing["status"] not in LS.SELLER_DELETABLE:
                raise RepoError("bad_status")
            await self.db.execute("UPDATE listings SET deleted_at=?, updated_at=? WHERE id=?", (now_iso(), now_iso(), listing_id))
            await self._log(listing_id, seller_id, "deleted")

    async def restore(self, listing_id: int, admin_id: int) -> dict[str, Any]:
        """An admin gives a deleted listing back to its seller, in the status it had."""
        async with self.tx():
            listing = await self.get_listing(listing_id)
            if not listing:
                raise RepoError("not_found")
            if not listing["deleted_at"]:
                raise RepoError("already")
            await self.db.execute("UPDATE listings SET deleted_at=NULL, updated_at=? WHERE id=?", (now_iso(), listing_id))
            await self._log(listing_id, admin_id, "restored")
            return await self.get_listing(listing_id)

    async def withdraw_by_seller(self, listing_id: int, seller_id: int) -> None:
        async with self.tx():
            listing = await self.seller_listing(listing_id, seller_id)
            if not listing:
                raise RepoError("not_found")
            if listing["status"] not in LS.SELLER_WITHDRAWABLE:
                raise RepoError("bad_status")
            await self.db.execute(
                "UPDATE listings SET status=?, updated_at=? WHERE id=?", (LS.WITHDRAWN, now_iso(), listing_id)
            )
            await self._log(listing_id, seller_id, "withdrawn")

    async def mark_sold(self, listing_id: int, seller_id: int) -> None:
        """The seller sold it to a buyer who called: it leaves the catalog for good."""
        async with self.tx():
            listing = await self.seller_listing(listing_id, seller_id)
            if not listing:
                raise RepoError("not_found")
            if listing["status"] not in LS.SELLER_SELLABLE:
                raise RepoError("bad_status")
            ts = now_iso()
            await self.db.execute(
                "UPDATE listings SET status=?, sale_reported_at=?, updated_at=? WHERE id=?",
                (LS.SOLD, ts, ts, listing_id),
            )
            await self._log(listing_id, seller_id, "sold")

    # ------------------------------------------------------------- listing fee
    @staticmethod
    def fee_due(listing: dict[str, Any]) -> bool:
        """A fee was set when it was created and has not been paid (withdrawing it does not waive it)."""
        return bool(listing.get("fee_amount")) and not listing.get("fee_paid_at")

    async def fee_problem(self, listing_id: int, user_id: int, amount: int | None = None) -> str | None:
        """Why this listing cannot be paid for now (None: it can). Checked before Telegram takes the money."""
        listing = await self.seller_listing(listing_id, user_id)
        if not listing:
            return "not_found"
        if listing["status"] != LS.UNPAID or not self.fee_due(listing):
            return "already"
        if amount is not None and amount != listing["fee_amount"]:
            return "stale"  # the fee changed since the invoice was sent
        return None

    async def pay_fee(self, listing_id: int, user_id: int, amount: int, currency: str, charge_id: str,
                      provider_charge_id: str | None = None) -> tuple[dict[str, Any], bool]:
        """Telegram took the money: the listing goes to moderation. Returns (listing, first time).
        The same charge reported twice is recorded once; a payment is never lost, even for a listing
        that was withdrawn meanwhile (the admin sees it and can refund or publish)."""
        async with self.tx():
            if await self._one("SELECT id FROM fee_payments WHERE charge_id=?", (charge_id,)):
                return await self.get_listing(listing_id), False
            return await self._record_fee(listing_id, user_id, amount, currency, charge_id, provider_charge_id)

    @staticmethod
    def can_mark_paid(listing: dict[str, Any]) -> bool:
        """An admin may confirm a payment made by hand: for a listing that waits for its fee, and for one
        placed for free that is in moderation or in the catalog (the seller paid later, for the badge)."""
        if listing.get("fee_paid_at"):
            return False
        if listing["status"] == LS.UNPAID:
            return bool(listing.get("fee_amount"))
        return listing["status"] in (LS.PENDING, LS.APPROVED)

    async def pay_fee_manually(self, listing_id: int, admin_id: int, fee: int = 0) -> tuple[dict[str, Any], int]:
        """An admin confirms the seller paid the operator by hand. An unpaid listing goes to moderation;
        one already in moderation or in the catalog stays there, now paid: the badge, and above the free ones.
        ``fee``: today's fee, for a listing that was placed for free. Returns (listing, amount)."""
        async with self.tx():
            listing = await self.get_listing(listing_id)
            if not listing:
                raise RepoError("not_found")
            if not self.can_mark_paid(listing):
                raise RepoError("already")
            amount = listing["fee_amount"] or fee
            if not listing["fee_amount"]:
                await self.db.execute("UPDATE listings SET fee_amount=? WHERE id=?", (amount, listing_id))
            listing, _ = await self._record_fee(listing_id, listing["seller_id"], amount, "UZS",
                                                f"manual:{listing_id}:{admin_id}:{now_iso()}", None)
            await self._log(listing_id, admin_id, "fee_manual", amount=amount)
        return listing, amount

    async def _record_fee(self, listing_id: int, user_id: int, amount: int, currency: str, charge_id: str,
                          provider_charge_id: str | None) -> tuple[dict[str, Any], bool]:
        """Inside a transaction: the payment row, and the listing moves from unpaid to moderation."""
        listing = await self.get_listing(listing_id)
        if not listing:
            raise RepoError("not_found")
        ts = now_iso()
        await self.db.execute(
            """INSERT INTO fee_payments(listing_id, user_id, amount, currency, charge_id, provider_charge_id,
                   paid_at) VALUES (?,?,?,?,?,?,?)""",
            (listing_id, user_id, amount, currency, charge_id, provider_charge_id, ts),
        )
        first = not listing["fee_paid_at"]
        if first:
            await self.db.execute(
                "UPDATE listings SET fee_paid_at=?, fee_charge_id=?, updated_at=? WHERE id=?",
                (ts, charge_id, ts, listing_id),
            )
            await self.db.execute(
                "UPDATE listings SET status=? WHERE id=? AND status=?", (LS.PENDING, listing_id, LS.UNPAID)
            )
        await self._log(listing_id, user_id, "fee_paid", amount=amount, charge_id=charge_id, first=first)
        return await self.get_listing(listing_id), first

    async def _refund_fee(self, listing_id: int, charge_id: str) -> dict[str, Any] | None:
        """Inside a transaction: the payment was returned. If it was the one that paid the listing,
        the listing owes the fee again and leaves moderation and the catalog until it is paid."""
        ts = now_iso()
        await self.db.execute("UPDATE fee_payments SET refunded_at=? WHERE charge_id=? AND refunded_at IS NULL",
                              (ts, charge_id))
        listing = await self.get_listing(listing_id)
        if listing and listing["fee_charge_id"] == charge_id:
            await self.db.execute("UPDATE listings SET fee_paid_at=NULL, fee_charge_id=NULL, updated_at=? WHERE id=?",
                                  (ts, listing_id))
            await self.db.execute("UPDATE listings SET status=?, published_at=NULL WHERE id=? AND status IN (?,?)",
                                  (LS.UNPAID, listing_id, LS.PENDING, LS.APPROVED))
        await self._log(listing_id, None, "fee_refunded", charge_id=charge_id)
        return await self.get_listing(listing_id)

    # ---------------------------------------------------------- buyers reaching sellers
    CONTACT_ACTIONS = ("view", "call", "telegram", "copy", "offer")  # offer: pressed «Offer my price»
    CONTACT_REPEAT_SECONDS = 600  # the same tap again within 10 minutes is not a new contact

    async def log_contact(self, listing_id: int, user_id: int, action: str) -> bool:
        """A buyer saw or used the seller's contacts. The seller's own taps are not counted."""
        if action not in self.CONTACT_ACTIONS:
            return False
        listing = await self.get_listing(listing_id)
        if not listing or listing["seller_id"] == user_id:
            return False
        since = (datetime.now(timezone.utc) - timedelta(seconds=self.CONTACT_REPEAT_SECONDS)).isoformat(timespec="seconds")
        async with self.tx():
            if await self._scalar("SELECT 1 FROM contact_events WHERE listing_id=? AND user_id=? AND action=?"
                                  " AND created_at>=?", (listing_id, user_id, action, since)):
                return False
            await self.db.execute("INSERT INTO contact_events(listing_id, user_id, action, created_at) VALUES (?,?,?,?)",
                                  (listing_id, user_id, action, now_iso()))
        return True

    async def contact_buyers(self, listing_id: int, limit: int = 50) -> list[dict[str, Any]]:
        """Who reached this seller, most recent first: one row per buyer with how and when."""
        return await self._all(
            """SELECT e.user_id, u.username, u.tg_name, u.contact_name, u.contact_phone,
                      SUM(e.action='view') AS views, SUM(e.action='call') AS calls,
                      SUM(e.action='telegram') AS telegram, SUM(e.action='copy') AS copies,
                      SUM(e.action='offer') AS offer_taps,
                      MIN(e.created_at) AS first_at, MAX(e.created_at) AS last_at
               FROM contact_events e LEFT JOIN users u ON u.id = e.user_id
               WHERE e.listing_id=? GROUP BY e.user_id ORDER BY last_at DESC LIMIT ?""", (listing_id, limit))

    async def contact_counts(self, listing_id: int) -> dict[str, int]:
        """buyers: everyone who opened the contacts; reached: those who tapped the phone, Telegram or «Call»."""
        row = await self._one(
            """SELECT COUNT(DISTINCT user_id) AS buyers,
                      COUNT(DISTINCT CASE WHEN action NOT IN ('view', 'offer') THEN user_id END) AS reached
               FROM contact_events WHERE listing_id=?""", (listing_id,))
        return {"buyers": row["buyers"] or 0, "reached": row["reached"] or 0}

    # ---------------------------------------------------------- Payme transactions
    # Callers hold ``tx()``: Payme's calls for one listing must not interleave.
    async def payme_get(self, payme_id: str) -> dict[str, Any] | None:
        return await self._one("SELECT * FROM payme_transactions WHERE payme_id=?", (payme_id,))

    async def payme_active(self, listing_id: int) -> list[dict[str, Any]]:
        return await self._all("SELECT * FROM payme_transactions WHERE listing_id=? AND state=1", (listing_id,))

    async def payme_insert(self, payme_id: str, listing_id: int, amount: int, payme_time: int,
                           create_time: int) -> dict[str, Any]:
        await self.db.execute(
            """INSERT INTO payme_transactions(payme_id, listing_id, amount, payme_time, create_time, state)
               VALUES (?,?,?,?,?,1)""", (payme_id, listing_id, amount, payme_time, create_time))
        return await self.payme_get(payme_id)

    async def payme_update(self, payme_id: str, **fields: Any) -> dict[str, Any]:
        sets = ", ".join(f"{k}=?" for k in fields)
        await self.db.execute(f"UPDATE payme_transactions SET {sets} WHERE payme_id=?", (*fields.values(), payme_id))
        return await self.payme_get(payme_id)

    async def payme_statement(self, start: int, end: int) -> list[dict[str, Any]]:
        return await self._all(
            "SELECT * FROM payme_transactions WHERE payme_time BETWEEN ? AND ? ORDER BY payme_time", (start, end))

    # ------------------------------------------------------------------ offers
    OFFER_ANSWER_HOURS = 72  # an offer nobody answered for this long is closed

    async def get_offer(self, offer_id: int) -> dict[str, Any] | None:
        return await self._one("SELECT * FROM offers WHERE id=?", (offer_id,))

    @staticmethod
    def side_of(offer: dict[str, Any], user_id: int) -> str | None:
        return SELLER if user_id == offer["seller_id"] else BUYER if user_id == offer["buyer_id"] else None

    async def party_offer(self, offer_id: int, user_id: int) -> tuple[dict[str, Any], str]:
        """The offer and the user's side in it; other people's offers do not exist."""
        offer = await self.get_offer(offer_id)
        side = self.side_of(offer, user_id) if offer else None
        if not side:
            raise RepoError("not_found")
        return offer, side

    @staticmethod
    def waits_for(offer: dict[str, Any], side: str) -> bool:
        """This side has a price to answer."""
        return offer["status"] == OS.OPEN and offer["turn"] == side

    async def open_offer(self, listing_id: int, buyer_id: int) -> dict[str, Any] | None:
        """The buyer's offer on this listing that is still being bargained (at most one)."""
        return await self._one("SELECT * FROM offers WHERE listing_id=? AND buyer_id=? AND status=?",
                               (listing_id, buyer_id, OS.OPEN))

    async def user_offers(self, user_id: int, limit: int = 50) -> list[dict[str, Any]]:
        """The user's offers as a buyer and as a seller: the open ones first, then the latest."""
        return await self._all(
            """SELECT * FROM offers WHERE buyer_id=:u OR seller_id=:u
               ORDER BY CASE WHEN status='open' THEN 0 ELSE 1 END, updated_at DESC, id DESC LIMIT :lim""",
            {"u": user_id, "lim": limit})

    async def offers_waiting(self, user_id: int) -> int:
        """How many offers wait for this user's answer (the badge in the Mini App)."""
        return await self._scalar(
            """SELECT COUNT(*) FROM offers WHERE status='open'
               AND ((turn='seller' AND seller_id=:u) OR (turn='buyer' AND buyer_id=:u))""", {"u": user_id})

    async def listing_offers_count(self, listing_id: int) -> int:
        return await self._scalar("SELECT COUNT(*) FROM offers WHERE listing_id=? AND status=?", (listing_id, OS.OPEN))

    async def listing_offers(self, listing_id: int, limit: int = 50) -> list[dict[str, Any]]:
        """Every price offered for this listing, the latest first, with who offered it (for the admins)."""
        return await self._all(
            """SELECT o.*, o.buyer_id AS user_id, u.username, u.tg_name, u.contact_name, u.contact_phone
               FROM offers o LEFT JOIN users u ON u.id = o.buyer_id
               WHERE o.listing_id=? ORDER BY o.id DESC LIMIT ?""", (listing_id, limit))

    async def listing_offer_counts(self, listing_id: int) -> dict[str, int]:
        """offers: prices offered for this listing; agreed: how many ended in an agreed price; taps: how many
        people pressed «Offer my price»."""
        row = await self._one("SELECT COUNT(*) AS offers, COALESCE(SUM(status='agreed'), 0) AS agreed FROM offers"
                              " WHERE listing_id=?", (listing_id,))
        taps = await self._scalar("SELECT COUNT(DISTINCT user_id) FROM contact_events WHERE listing_id=? AND action='offer'",
                                  (listing_id,))
        return {"offers": row["offers"], "agreed": row["agreed"], "taps": taps or 0}

    async def offer_stats(self, exclude: frozenset[int] = frozenset(), today: date | None = None) -> dict[str, int]:
        """Price offers for the admins' statistics: how many were made (today, 7 and 30 days, in all), how
        they ended, and the presses of «Offer my price» — with how many people pressed and sent no price.
        ``exclude``: the admins, who try the button themselves."""
        today = today or today_local()
        day = lambda n: (today - timedelta(days=n)).isoformat()  # noqa: E731
        local = "date(created_at, '+5 hours')"  # created_at is UTC, the days are Tashkent's
        ex = tuple(exclude)
        skip = lambda col: f" AND {col} NOT IN ({','.join('?' * len(ex))})" if ex else ""  # noqa: E731

        async def made(since: str | None = None) -> int:
            where = f"{local}>=?" if since else "1=1"
            return await self._scalar(f"SELECT COUNT(*) FROM offers WHERE {where}{skip('buyer_id')}",
                                      ((since,) if since else ()) + ex)

        async def taps(since: str | None = None, people: bool = False) -> int:
            where = "action='offer'" + (f" AND {local}>=?" if since else "")
            what = "COUNT(DISTINCT user_id)" if people else "COUNT(*)"
            return await self._scalar(f"SELECT {what} FROM contact_events WHERE {where}{skip('user_id')}",
                                      ((since,) if since else ()) + ex)

        ended = await self._one(
            f"""SELECT COALESCE(SUM(status='agreed'),0) AS agreed, COALESCE(SUM(status='declined'),0) AS declined,
                       COALESCE(SUM(status='closed'),0) AS closed, COALESCE(SUM(status='open'),0) AS open
                FROM offers WHERE 1=1{skip('buyer_id')}""", ex)
        no_price = await self._scalar(
            f"""SELECT COUNT(*) FROM (SELECT DISTINCT e.listing_id, e.user_id FROM contact_events e
                    WHERE e.action='offer'{skip('e.user_id')} AND NOT EXISTS
                        (SELECT 1 FROM offers o WHERE o.listing_id=e.listing_id AND o.buyer_id=e.user_id))""", ex)
        return {"o_today": await made(day(0)), "o_7": await made(day(6)), "o_30": await made(day(29)), "o_all": await made(),
                **dict(ended),
                "t_today": await taps(day(0)), "t_7": await taps(day(6)), "t_30": await taps(day(29)),
                "t_people": await taps(people=True), "t_no_price": no_price}

    async def _on_sale(self, listing_id: int) -> dict[str, Any]:
        listing = await self.get_listing(listing_id)
        if not self.is_available(listing):
            raise RepoError("not_available")
        return listing

    async def _set_offer(self, offer: dict[str, Any], actor_id: int | None, action: str, **fields: Any) -> dict[str, Any]:
        sets = ", ".join(f"{k}=?" for k in fields)
        await self.db.execute(f"UPDATE offers SET {sets}, updated_at=? WHERE id=?", (*fields.values(), now_iso(), offer["id"]))
        await self._log(offer["listing_id"], actor_id, action, offer=offer["id"], price=fields.get("price", offer["price"]))
        return await self.get_offer(offer["id"])

    async def make_offer(self, listing_id: int, buyer_id: int, price: int) -> dict[str, Any]:
        """A buyer names a price, the asking one or lower; the seller answers next. The asking price itself
        is an offer too: the seller's yes to it is what lets the buyer ask for a safe deal."""
        async with self.tx():
            listing = await self._on_sale(listing_id)
            if listing["seller_id"] == buyer_id:
                raise RepoError("own")
            if await self.open_offer(listing_id, buyer_id):
                raise RepoError("exists")
            if price <= 0 or price > listing["price"]:
                raise RepoError("bad_price")
            ts = now_iso()
            cur = await self.db.execute(
                """INSERT INTO offers(listing_id, buyer_id, seller_id, price, turn, status, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (listing_id, buyer_id, listing["seller_id"], price, SELLER, OS.OPEN, ts, ts))
            await self._log(listing_id, buyer_id, "offer_made", offer=cur.lastrowid, price=price)
            return await self.get_offer(cur.lastrowid)

    async def _turn(self, offer_id: int, user_id: int) -> tuple[dict[str, Any], str]:
        """Inside a transaction: the open offer, if it is this user's turn to answer."""
        offer, side = await self.party_offer(offer_id, user_id)
        if offer["status"] != OS.OPEN:
            raise RepoError("bad_status")
        if offer["turn"] != side:
            raise RepoError("not_your_turn")
        return offer, side

    async def accept_offer(self, offer_id: int, user_id: int) -> dict[str, Any]:
        """The side whose turn it is takes the price on the table. The listing stays on sale: the two
        finish the deal themselves, and the seller marks it sold."""
        async with self.tx():
            offer, _ = await self._turn(offer_id, user_id)
            await self._on_sale(offer["listing_id"])
            return await self._set_offer(offer, user_id, "offer_agreed", status=OS.AGREED)

    async def counter_offer(self, offer_id: int, user_id: int, price: int) -> dict[str, Any]:
        """The side whose turn it is names another price; the other side answers next. The price already
        on the table again means «agreed»; nobody bargains above the asking price."""
        async with self.tx():
            offer, side = await self._turn(offer_id, user_id)
            listing = await self._on_sale(offer["listing_id"])
            if price <= 0 or price > listing["price"]:
                raise RepoError("bad_price")
            if price == offer["price"]:
                return await self._set_offer(offer, user_id, "offer_agreed", status=OS.AGREED)
            return await self._set_offer(offer, user_id, "offer_countered", price=price,
                                         turn=BUYER if side == SELLER else SELLER)

    async def decline_offer(self, offer_id: int, user_id: int) -> dict[str, Any]:
        """Either side says no (the buyer may also take their own offer back) while it is open."""
        async with self.tx():
            offer, side = await self.party_offer(offer_id, user_id)
            if offer["status"] != OS.OPEN:
                raise RepoError("bad_status")
            return await self._set_offer(offer, user_id, "offer_declined", status=OS.DECLINED, closed_by=user_id,
                                         close_reason=side)

    async def sweep_offers(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """Run now and then: open offers nobody answered in time, and those on listings no longer on sale,
        are closed. Returns them, for the messages to both sides."""
        limit = ((now or datetime.now(timezone.utc)) - timedelta(hours=self.OFFER_ANSWER_HOURS)).isoformat(timespec="seconds")
        closed = []
        async with self.tx():
            for offer in await self._all("SELECT * FROM offers WHERE status=?", (OS.OPEN,)):
                gone = not self.is_available(await self.get_listing(offer["listing_id"]))
                if gone or offer["updated_at"] < limit:
                    closed.append(await self._set_offer(offer, None, "offer_closed", status=OS.CLOSED,
                                                        close_reason="gone" if gone else "timeout"))
        return closed

    # ------------------------------------------------------------- safe deals
    DEAL_ANSWER_HOURS = 72  # a request the seller did not answer for this long is called off

    async def get_deal(self, deal_id: int) -> dict[str, Any] | None:
        return await self._one("SELECT * FROM safe_deals WHERE id=?", (deal_id,))

    async def party_deal(self, deal_id: int, user_id: int) -> tuple[dict[str, Any], str]:
        """The deal and the user's side in it; other people's deals do not exist."""
        deal = await self.get_deal(deal_id)
        side = self.side_of(deal, user_id) if deal else None
        if not side:
            raise RepoError("not_found")
        return deal, side

    async def live_deal(self, listing_id: int, buyer_id: int) -> dict[str, Any] | None:
        """The buyer's deal on this listing that is still going (at most one)."""
        return await self._one("SELECT * FROM safe_deals WHERE listing_id=? AND buyer_id=? AND status IN (?,?,?)",
                               (listing_id, buyer_id, *DS.LIVE))

    async def user_deals(self, user_id: int, limit: int = 30) -> list[dict[str, Any]]:
        """The user's safe deals as a buyer and as a seller: the ones still going first, then the latest."""
        return await self._all(
            """SELECT * FROM safe_deals WHERE buyer_id=:u OR seller_id=:u
               ORDER BY CASE WHEN status IN ('requested','accepted','paid') THEN 0 ELSE 1 END, updated_at DESC, id DESC
               LIMIT :lim""", {"u": user_id, "lim": limit})

    async def deals_waiting(self, user_id: int) -> int:
        """Requests that wait for this seller's yes or no."""
        return await self._scalar("SELECT COUNT(*) FROM safe_deals WHERE seller_id=? AND status=?", (user_id, DS.REQUESTED))

    async def deals_by_status(self, statuses: tuple[str, ...], limit: int, offset: int) -> tuple[list[dict[str, Any]], int]:
        marks = ",".join("?" * len(statuses))
        total = await self._scalar(f"SELECT COUNT(*) FROM safe_deals WHERE status IN ({marks})", statuses)
        rows = await self._all(
            f"SELECT * FROM safe_deals WHERE status IN ({marks}) ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?",
            (*statuses, limit, offset))
        return rows, total

    async def _set_deal(self, deal: dict[str, Any], actor_id: int | None, status: str, **fields: Any) -> dict[str, Any]:
        """Inside a transaction: the deal moves on. Called off while it held the listing: the listing is on sale again."""
        fields = {"status": status, **fields}
        if status in (DS.DECLINED, DS.CANCELLED, DS.DONE):
            fields["closed_by"] = actor_id
        sets = ", ".join(f"{k}=?" for k in fields)
        ts = now_iso()
        await self.db.execute(f"UPDATE safe_deals SET {sets}, updated_at=? WHERE id=?", (*fields.values(), ts, deal["id"]))
        if status == DS.CANCELLED:
            await self.db.execute(
                "UPDATE listings SET status=?, reserved_request_id=NULL, updated_at=? WHERE id=? AND status=?"
                " AND reserved_request_id=?", (LS.APPROVED, ts, deal["listing_id"], LS.RESERVED, deal["id"]))
        await self._log(deal["listing_id"], actor_id, f"deal_{status}", deal=deal["id"], price=deal["price"])
        return await self.get_deal(deal["id"])

    async def deal_price(self, listing: dict[str, Any], buyer_id: int) -> int | None:
        """What this buyer pays in a safe deal: the price the seller agreed to in their latest offer. None
        until there is one: a safe deal starts only from a price both have agreed on."""
        return await self._scalar(
            "SELECT price FROM offers WHERE listing_id=? AND buyer_id=? AND status=? ORDER BY id DESC LIMIT 1",
            (listing["id"], buyer_id, OS.AGREED))

    async def request_deal(self, listing_id: int, buyer_id: int) -> dict[str, Any]:
        """A buyer asks for a safe deal at the price the seller has agreed to («Offer my price»): without an
        agreed price there is nothing to ask for. The commission is fixed at today's rate and shown to the
        seller, who still says yes or no to the deal itself: the commission is theirs."""
        async with self.tx():
            listing = await self._on_sale(listing_id)
            if listing["seller_id"] == buyer_id:
                raise RepoError("own")
            if await self.live_deal(listing_id, buyer_id):
                raise RepoError("exists")
            price = await self.deal_price(listing, buyer_id)
            if not price:
                raise RepoError("no_price")
            percent = self.commission_percent
            commission = (price * percent + 50) // 100
            ts = now_iso()
            cur = await self.db.execute(
                """INSERT INTO safe_deals(listing_id, buyer_id, seller_id, price, commission_percent, commission_amount,
                       seller_amount, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (listing_id, buyer_id, listing["seller_id"], price, percent, commission, price - commission,
                 DS.REQUESTED, ts, ts))
            await self._log(listing_id, buyer_id, "deal_requested", deal=cur.lastrowid, price=price)
            return await self.get_deal(cur.lastrowid)

    async def accept_deal(self, deal_id: int, seller_id: int) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """The seller agrees: the listing leaves the catalog for this deal, and the other buyers' requests
        for it are called off. Returns (deal, those other requests)."""
        async with self.tx():
            deal, side = await self.party_deal(deal_id, seller_id)
            if side != SELLER or deal["status"] != DS.REQUESTED:
                raise RepoError("bad_status")
            await self._on_sale(deal["listing_id"])
            ts = now_iso()
            await self.db.execute("UPDATE listings SET status=?, reserved_request_id=?, updated_at=? WHERE id=?",
                                  (LS.RESERVED, deal_id, ts, deal["listing_id"]))
            others = await self._all("SELECT * FROM safe_deals WHERE listing_id=? AND status=? AND id!=?",
                                     (deal["listing_id"], DS.REQUESTED, deal_id))
            for other in others:
                await self._set_deal(other, None, DS.CANCELLED, close_reason="other")
            return await self._set_deal(deal, seller_id, DS.ACCEPTED, accepted_at=ts), others

    async def decline_deal(self, deal_id: int, seller_id: int) -> dict[str, Any]:
        async with self.tx():
            deal, side = await self.party_deal(deal_id, seller_id)
            if side != SELLER or deal["status"] != DS.REQUESTED:
                raise RepoError("bad_status")
            return await self._set_deal(deal, seller_id, DS.DECLINED, close_reason=SELLER)

    async def quit_deal(self, deal_id: int, user_id: int) -> dict[str, Any]:
        """Either side calls it off until the operator has the money; after that only an admin does."""
        async with self.tx():
            deal, side = await self.party_deal(deal_id, user_id)
            if deal["status"] not in (DS.REQUESTED, DS.ACCEPTED):
                raise RepoError("bad_status")
            return await self._set_deal(deal, user_id, DS.CANCELLED, close_reason=side)

    async def deal_paid(self, deal_id: int, admin_id: int) -> dict[str, Any]:
        """An admin confirms the buyer's money has come to the operator."""
        async with self.tx():
            deal = await self.get_deal(deal_id)
            if not deal:
                raise RepoError("not_found")
            if deal["status"] != DS.ACCEPTED:
                raise RepoError("bad_status")
            return await self._set_deal(deal, admin_id, DS.PAID, paid_at=now_iso())

    async def deal_done(self, deal_id: int, admin_id: int) -> dict[str, Any]:
        """An admin closes a paid deal: the ticket is handed over, the seller is paid out, the listing is sold."""
        async with self.tx():
            deal = await self.get_deal(deal_id)
            if not deal:
                raise RepoError("not_found")
            if deal["status"] != DS.PAID:
                raise RepoError("bad_status")
            ts = now_iso()
            await self.db.execute(
                """UPDATE listings SET status=?, sale_reported_at=?, final_price=?, final_price_confirmed=1,
                       reserved_request_id=NULL, updated_at=? WHERE id=?""",
                (LS.SOLD, ts, deal["price"], ts, deal["listing_id"]))
            return await self._set_deal(deal, admin_id, DS.DONE, done_at=ts)

    async def deal_cancel(self, deal_id: int, admin_id: int) -> dict[str, Any]:
        """An admin calls a deal off at any step before it is done; money already taken is returned by the operator."""
        async with self.tx():
            deal = await self.get_deal(deal_id)
            if not deal:
                raise RepoError("not_found")
            if deal["status"] not in DS.LIVE:
                raise RepoError("bad_status")
            return await self._set_deal(deal, admin_id, DS.CANCELLED, close_reason="admin")

    async def sweep_deals(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """Run now and then: requests the seller did not answer in time, or for listings no longer on sale,
        are called off. Deals the seller agreed to are the operator's to finish or cancel."""
        limit = ((now or datetime.now(timezone.utc)) - timedelta(hours=self.DEAL_ANSWER_HOURS)).isoformat(timespec="seconds")
        closed = []
        async with self.tx():
            for deal in await self._all("SELECT * FROM safe_deals WHERE status=?", (DS.REQUESTED,)):
                gone = not self.is_available(await self.get_listing(deal["listing_id"]))
                if gone or deal["updated_at"] < limit:
                    closed.append(await self._set_deal(deal, None, DS.CANCELLED, close_reason="gone" if gone else "timeout"))
        return closed

    async def deal_stats(self) -> dict[str, int]:
        row = await self._one(
            """SELECT COUNT(*) AS d_all, COALESCE(SUM(status='requested'),0) AS d_requested,
                      COALESCE(SUM(status='accepted'),0) AS d_accepted, COALESCE(SUM(status='paid'),0) AS d_paid,
                      COALESCE(SUM(status='done'),0) AS d_done,
                      COALESCE(SUM(CASE WHEN status='done' THEN price END),0) AS d_turnover,
                      COALESCE(SUM(CASE WHEN status='done' THEN commission_amount END),0) AS d_commission
               FROM safe_deals""")
        return dict(row)

    # ---------------------------------------------------------------- catalog
    SOLD_SHOWN_DAYS = 30  # a sold listing stays in the catalog this long, marked «Sold», without contacts

    @classmethod
    def _sold_since(cls) -> str:
        return (datetime.now(timezone.utc) - timedelta(days=cls.SOLD_SHOWN_DAYS)).isoformat(timespec="seconds")

    def is_sold_shown(self, listing: dict[str, Any] | None) -> bool:
        """Sold lately: buyers still see it in the catalog with the «Sold» badge (Bileto works), but cannot reach the seller."""
        return (bool(listing) and listing["status"] == LS.SOLD and not listing["deleted_at"]
                and (listing["sale_reported_at"] or "") >= self._sold_since())

    async def catalog(self, city: str | None, limit: int, offset: int) -> tuple[list[dict[str, Any]], int]:
        params: dict[str, Any] = {"st": LS.APPROVED, "sold": LS.SOLD, "since": self._sold_since()}
        where = "(status=:st OR (status=:sold AND sale_reported_at>=:since AND deleted_at IS NULL))"
        if city:
            where += " AND city=:city"
            params["city"] = city
        total = await self._scalar(f"SELECT COUNT(*) FROM listings WHERE {where}", params)
        rows = await self._all(
            # Paid placements («✓ Checked») first, then the ones sold lately (buyers see deals happen here:
            # at the very end nobody reached them), then the free ones. On sale: the newest first;
            # sold: the latest sale first.
            f"SELECT * FROM listings WHERE {where}"
            " ORDER BY CASE WHEN status=:sold THEN 1 WHEN fee_paid_at IS NULL THEN 2 ELSE 0 END,"
            " CASE WHEN status=:sold THEN sale_reported_at END DESC, published_at DESC, id DESC"
            " LIMIT :lim OFFSET :off",
            {**params, "lim": limit, "off": offset},
        )
        return rows, total

    async def catalog_cities(self) -> list[tuple[str, int]]:
        rows = await self._all(
            "SELECT city, COUNT(*) AS n FROM listings WHERE status=? GROUP BY city ORDER BY n DESC, city",
            (LS.APPROVED,),
        )
        return [(r["city"], r["n"]) for r in rows]

    # ----------------------------------------------------------------- alerts
    ALERTS_MAX = 5  # per buyer

    async def user_alerts(self, user_id: int) -> list[dict[str, Any]]:
        return await self._all("SELECT * FROM alerts WHERE user_id=? ORDER BY id", (user_id,))

    async def save_alert(self, user_id: int, city: str, max_price: int | None) -> int:
        """``city``: '' for any; ``max_price``: None for any. The same city again only changes the price."""
        async with self.tx():
            row = await self._one("SELECT id FROM alerts WHERE user_id=? AND city=?", (user_id, city))
            if row:
                await self.db.execute("UPDATE alerts SET max_price=? WHERE id=?", (max_price, row["id"]))
                return row["id"]
            if await self._scalar("SELECT COUNT(*) FROM alerts WHERE user_id=?", (user_id,)) >= self.ALERTS_MAX:
                raise RepoError("limit")
            cur = await self.db.execute(
                "INSERT INTO alerts(user_id, city, max_price, created_at) VALUES (?,?,?,?)",
                (user_id, city, max_price, now_iso()))
            return cur.lastrowid

    async def delete_alert(self, alert_id: int, user_id: int) -> None:
        async with self.tx():
            await self.db.execute("DELETE FROM alerts WHERE id=? AND user_id=?", (alert_id, user_id))

    async def claim_alerts(self, listing_id: int) -> list[int]:
        """The listing is in the catalog: who asked to hear about one like it (the city, and the price within
        their limit). Each buyer is returned once per listing, and never the seller."""
        async with self.tx():
            if not self.is_available(await self.get_listing(listing_id)):
                return []
            rows = await self._all(
                """SELECT DISTINCT a.user_id FROM alerts a JOIN listings l ON l.id=?
                    WHERE a.user_id != l.seller_id AND a.city IN ('', l.city)
                      AND (a.max_price IS NULL OR a.max_price >= l.price)
                      AND NOT EXISTS (SELECT 1 FROM alert_hits h WHERE h.user_id=a.user_id AND h.listing_id=l.id)
                    ORDER BY a.user_id""", (listing_id,))
            ts = now_iso()
            await self.db.executemany("INSERT INTO alert_hits(user_id, listing_id, sent_at) VALUES (?,?,?)",
                                      [(r["user_id"], listing_id, ts) for r in rows])
            return [r["user_id"] for r in rows]

    # ------------------------------------------------------------------ admin
    async def listings_by_status(self, status: str | None, limit: int, offset: int) -> tuple[list[dict[str, Any]], int]:
        if status:
            total = await self._scalar("SELECT COUNT(*) FROM listings WHERE status=?", (status,))
            rows = await self._all(
                "SELECT * FROM listings WHERE status=? ORDER BY id DESC LIMIT ? OFFSET ?", (status, limit, offset)
            )
        else:
            total = await self._scalar("SELECT COUNT(*) FROM listings")
            rows = await self._all("SELECT * FROM listings ORDER BY id DESC LIMIT ? OFFSET ?", (limit, offset))
        return rows, total

    async def live_listings_by_seller(self) -> dict[int, list[int]]:
        """Seller id -> ids of their listings that buyers see or will see soon (published or in moderation)."""
        rows = await self._all(
            "SELECT id, seller_id FROM listings WHERE status IN (?,?) ORDER BY seller_id, id",
            (LS.APPROVED, LS.PENDING),
        )
        out: dict[int, list[int]] = {}
        for r in rows:
            out.setdefault(r["seller_id"], []).append(r["id"])
        return out

    async def count_status(self, status: str) -> int:
        return await self._scalar("SELECT COUNT(*) FROM listings WHERE status=?", (status,))

    async def approve(self, listing_id: int, admin_id: int) -> dict[str, Any]:
        async with self.tx():
            listing = await self.get_listing(listing_id)
            if not listing:
                raise RepoError("not_found")
            if listing["status"] != LS.PENDING:
                raise RepoError("bad_status")
            ts = now_iso()
            await self.db.execute(
                "UPDATE listings SET status=?, reject_reason=NULL, published_at=?, updated_at=? WHERE id=?",
                (LS.APPROVED, ts, ts, listing_id),
            )
            await self._log(listing_id, admin_id, "approved")
            return await self.get_listing(listing_id)

    async def reject(self, listing_id: int, admin_id: int, reason: str) -> dict[str, Any]:
        async with self.tx():
            listing = await self.get_listing(listing_id)
            if not listing:
                raise RepoError("not_found")
            if listing["status"] != LS.PENDING:
                raise RepoError("bad_status")
            await self.db.execute(
                "UPDATE listings SET status=?, reject_reason=?, updated_at=? WHERE id=?",
                (LS.REJECTED, reason, now_iso(), listing_id),
            )
            await self._log(listing_id, admin_id, "rejected", reason=reason)
            return await self.get_listing(listing_id)

    async def remove(self, listing_id: int, admin_id: int) -> tuple[dict[str, Any], list[int]]:
        async with self.tx():
            listing = await self.get_listing(listing_id)
            if not listing:
                raise RepoError("not_found")
            if listing["status"] not in LS.ADMIN_REMOVABLE:
                raise RepoError("bad_status")
            await self.db.execute(
                "UPDATE listings SET status=?, updated_at=? WHERE id=?", (LS.REMOVED, now_iso(), listing_id)
            )
            await self._log(listing_id, admin_id, "removed")
            return await self.get_listing(listing_id), []

    async def fee_debtors(self, limit: int, offset: int) -> tuple[list[dict[str, Any]], dict[str, int]]:
        """Who made a listing and did not pay to place it: the listings whose fee was set and never paid,
        newest first, with the seller's Telegram name and how many times a payment was started in Payme.
        Those the seller withdrew without paying are here too. Returns (rows, totals)."""
        due = "fee_amount > 0 AND fee_paid_at IS NULL"
        totals = await self._one(
            f"""SELECT COALESCE(SUM({due}),0) AS listings,
                       COUNT(DISTINCT CASE WHEN {due} THEN seller_id END) AS people,
                       COALESCE(SUM({due} AND status=:st),0) AS waiting,
                       COALESCE(SUM(CASE WHEN {due} AND status=:st THEN fee_amount END),0) AS fees,
                       COALESCE(SUM(fee_paid_at IS NOT NULL),0) AS paid, COUNT(*) AS total
                FROM listings WHERE fee_amount > 0""", {"st": LS.UNPAID})
        totals["gone"] = totals["listings"] - totals["waiting"]
        rows = await self._all(
            f"""SELECT l.id, l.status, l.fee_amount, l.price, l.created_at, l.seller_id AS user_id,
                       l.seller_name AS contact_name, l.seller_phone AS contact_phone, u.username, u.tg_name,
                       (SELECT COUNT(*) FROM payme_transactions p WHERE p.listing_id = l.id) AS payme
                FROM listings l LEFT JOIN users u ON u.id = l.seller_id
                WHERE {due} ORDER BY l.id DESC LIMIT ? OFFSET ?""", (limit, offset)) if limit else []
        return rows, totals

    async def stats(self) -> dict[str, int]:
        fees = await self._one("SELECT COUNT(*) AS n, COALESCE(SUM(amount),0) AS total FROM fee_payments WHERE refunded_at IS NULL")
        return {
            "active": await self.count_status(LS.APPROVED),
            "pending": await self.count_status(LS.PENDING),
            "unpaid": await self.count_status(LS.UNPAID),
            "sold": await self.count_status(LS.SOLD),
            "payments": fees["n"],
            "fees": fees["total"],
        }

    VISIT_DAYS = 7  # the day-by-day lines in the statistics

    async def visit_stats(self, exclude: frozenset[int] = frozenset(), today: date | None = None) -> dict[str, Any]:
        """How many people came: unique per period, through the bot and the Mini App, and how many are new.
        ``exclude``: the admins, who come every day and are not the audience."""
        today = today or today_local()
        day = lambda n: (today - timedelta(days=n)).isoformat()  # noqa: E731
        skip = f" AND user_id NOT IN ({','.join('?' * len(exclude))})" if exclude else ""
        skip_users = skip.replace("user_id", "id")
        ex = tuple(exclude)

        async def came(since: str, until: str | None = None, source: str | None = None) -> int:
            where = "day>=?" + (" AND day<=?" if until else "") + (" AND source=?" if source else "")
            args = (since,) + ((until,) if until else ()) + ((source,) if source else ())
            return await self._scalar(f"SELECT COUNT(DISTINCT user_id) FROM visits WHERE {where}{skip}", args + ex)

        # a new user: their first day in Tashkent time (created_at is UTC)
        first_day = "date(created_at, '+5 hours')"

        async def new(since: str, until: str | None = None) -> int:
            where = f"{first_day}>=?" + (f" AND {first_day}<=?" if until else "")
            args = (since,) + ((until,) if until else ())
            return await self._scalar(f"SELECT COUNT(*) FROM users WHERE {where}{skip_users}", args + ex)

        days = []
        for n in range(self.VISIT_DAYS):
            d = day(n)
            days.append({"day": d, "came": await came(d, d), "new": await new(d, d)})
        since_row = await self._one("SELECT MIN(day) AS d FROM visits")
        return {
            "users": await self._scalar(f"SELECT COUNT(*) FROM users WHERE 1=1{skip_users}", ex),
            "new_today": await new(day(0)), "new_7": await new(day(6)), "new_30": await new(day(29)),
            "today": await came(day(0)), "today_bot": await came(day(0), source="bot"),
            "today_app": await came(day(0), source="app"),
            "yesterday": await came(day(1), day(1)),
            "d7": await came(day(6)), "d7_app": await came(day(6), source="app"),
            "d30": await came(day(29)),
            "days": days,
            "since": since_row["d"] if since_row else None,  # counting started that day
        }

    async def admins_langs(self, admin_ids: frozenset[int]) -> dict[int, str]:
        if not admin_ids:
            return {}
        marks = ",".join("?" * len(admin_ids))
        rows = await self._all(f"SELECT id, lang FROM users WHERE id IN ({marks})", tuple(admin_ids))
        found = {r["id"]: r["lang"] or "ru" for r in rows}
        return {a: found.get(a, "ru") for a in admin_ids}

    # -------------------------------------------------------------------- fsm
    async def fsm_get(self, key: str) -> tuple[str | None, dict[str, Any]]:
        row = await self._one("SELECT state, data FROM fsm WHERE key=?", (key,))
        if not row:
            return None, {}
        return row["state"], json.loads(row["data"] or "{}")

    async def fsm_set_state(self, key: str, state: str | None) -> None:
        async with self.tx():
            await self.db.execute(
                "INSERT INTO fsm(key, state, data) VALUES (?,?,'{}') ON CONFLICT(key) DO UPDATE SET state=excluded.state",
                (key, state),
            )

    async def fsm_set_data(self, key: str, data: dict[str, Any]) -> None:
        async with self.tx():
            await self.db.execute(
                "INSERT INTO fsm(key, state, data) VALUES (?,NULL,?) ON CONFLICT(key) DO UPDATE SET data=excluded.data",
                (key, json.dumps(data, ensure_ascii=False)),
            )

    # -------------------------------------------------------------------- settings
    async def get_setting(self, key: str) -> Any:
        row = await self._one("SELECT value FROM settings WHERE key=?", (key,))
        return json.loads(row["value"]) if row else None

    async def set_setting(self, key: str, value: Any) -> None:
        async with self.tx():
            await self.db.execute(
                "INSERT INTO settings(key, value, updated_at) VALUES (?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (key, json.dumps(value, ensure_ascii=False), now_iso()),
            )
