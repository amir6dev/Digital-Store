"""Encrypted, two-step intake. No API in this module returns raw stock."""

import base64
import csv
import hmac
import os
import re
from datetime import date
from decimal import Decimal

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from store.access import audit
from store.modules.catalog import Invalid, label, number, query, require, today, write

MAX_ROWS = 5000
REASONS = {
    "invalid": "کد نامعتبر",
    "duplicate": "تکرار در همین فایل",
    "exists": "قبلاً ثبت شده",
    "expiry": "تاریخ انقضا نامعتبر یا گذشته",
    "format": "تعداد ستون یا قالب نامعتبر",
}


class Vault:
    def __init__(self, key, index_key, version):
        if len(key) != 32 or len(index_key) != 32 or key == index_key:
            raise Invalid("دو کلید مستقل ۳۲ بایتی لازم است.")
        self.cipher = AESGCM(key)
        self.index_key = index_key
        self.version = number(version, 1, 2**31 - 1)
        self.key_tag = hmac.digest(key, b"store/key-tag/v1", "sha256").hex()
        self.index_tag = hmac.digest(index_key, b"store/index-tag/v1", "sha256").hex()

    def register(self, c):
        rows = query(c, "SELECT * FROM key_registry").all()
        if any(
            r.fingerprint_tag != self.index_tag
            or (r.key_version == self.version and r.key_tag != self.key_tag)
            for r in rows
        ):
            raise Invalid(
                "کلید اثر انگشت یا نسخه کلید رمزنگاری با انبار همخوانی ندارد."
            )
        query(
            c,
            """INSERT INTO key_registry(key_version,key_tag,fingerprint_tag)
            VALUES(:version,:key,:idx) ON CONFLICT DO NOTHING""",
            version=self.version,
            key=self.key_tag,
            idx=self.index_tag,
        )

    def fingerprint(self, code):
        return hmac.digest(self.index_key, code.encode(), "sha256").hex()

    def seal(self, code, batch, line, fp):
        nonce = os.urandom(12)
        aad = f"stock:{batch}:{line}:{fp}".encode()
        return base64.b64encode(
            nonce + self.cipher.encrypt(nonce, code.encode(), aad)
        ).decode()


def parse_date(value):
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        raise Invalid("تاریخ باید میلادی و به شکل YYYY-MM-DD باشد.") from None


def parse_row(line, fmt):
    if fmt == "txt" or not line.strip():
        return line.strip(), ""
    try:
        parts = next(csv.reader([line], strict=True))
    except csv.Error:
        return None
    if len(parts) not in (1, 2):
        return None
    return parts[0].strip(), parts[1].strip() if len(parts) == 2 else ""


def stage(
    engine,
    actor,
    vault,
    plan,
    supplier,
    reference,
    cost,
    currency,
    lines,
    fmt="txt",
    purchased=None,
    expires=None,
):
    """Use physical row numbers. Reports never include source values."""
    plan = number(plan)
    supplier = number(supplier)
    if fmt not in ("txt", "csv") or not 1 <= len(lines) <= MAX_ROWS:
        raise Invalid("فایل باید بین ۱ تا ۵۰۰۰ ردیف داشته باشد.")
    if not re.fullmatch(
        r"[0-9]{1,12}(?:[.][0-9]{1,6})?", str(cost)
    ) or not re.fullmatch("[A-Z]{3}", currency):
        raise Invalid("هزینه یا واحد پول معتبر نیست.")
    bought = parse_date(purchased) if purchased else today()
    if bought > today():
        raise Invalid("تاریخ خرید در آینده است.")
    with write(engine, actor, "stage", plan) as c:
        if (
            not query(
                c, "SELECT 1 FROM suppliers WHERE id=:id AND active", id=supplier
            ).scalar()
            or not query(c, "SELECT 1 FROM variants WHERE id=:id", id=plan).scalar()
        ):
            raise Invalid("تأمین‌کننده فعال یا پلن پیدا نشد.")
        batch = query(
            c,
            """INSERT INTO purchase_batches(variant_id,supplier_id,reference,unit_cost_micros,currency,purchased_on,actor)
          VALUES(:plan,:supplier,:ref,:cost,:currency,:bought,:actor) RETURNING id""",
            plan=plan,
            supplier=supplier,
            ref=label(reference, 90),
            cost=int(Decimal(str(cost)) * 1000000),
            currency=currency,
            bought=bought,
            actor=actor,
        ).scalar_one()
        seen = set()
        registered = False
        for n, line in enumerate(lines, 1):
            row = parse_row(line, fmt)
            reason = None
            expiry = None
            if row is None:
                reason = "format"
            else:
                code, raw = row
                if not code or not code.isprintable() or len(code.encode()) > 512:
                    reason = "invalid"
                elif raw or expires:
                    try:
                        expiry = parse_date(raw or expires)
                        if expiry <= today():
                            reason = "expiry"
                    except Invalid:
                        reason = "expiry"
            if not reason:
                fp = vault.fingerprint(code)
                if fp in seen:
                    reason = "duplicate"
                elif query(
                    c, "SELECT id FROM inventory_items WHERE fingerprint=:fp", fp=fp
                ).scalar():
                    reason = "exists"
                seen.add(fp)
            if reason:
                reject(c, batch, n, reason)
            else:
                if not registered:
                    vault.register(c)
                    registered = True
                query(
                    c,
                    """INSERT INTO staged_items(batch_id,row_no,fingerprint,ciphertext,key_version,expires_on)
                    VALUES(:batch,:n,:fp,:secret,:version,:expiry)""",
                    batch=batch,
                    n=n,
                    fp=fp,
                    secret=vault.seal(code, batch, n, fp),
                    version=vault.version,
                    expiry=expiry,
                )
        if not query(
            c, "SELECT 1 FROM staged_items WHERE batch_id=:b LIMIT 1", b=batch
        ).scalar():
            query(
                c,
                "UPDATE purchase_batches SET status='cancelled', decided_at=CURRENT_TIMESTAMP,decided_by=:user WHERE id=:b",
                user=actor,
                b=batch,
            )
        audit(c, actor, "stage", batch, "ok", "intake")
        return batch


def reject(c, batch, line, reason):
    query(
        c,
        "INSERT INTO rejected_rows(batch_id,row_no,reason) VALUES(:b,:n,:r)",
        b=batch,
        n=line,
        r=reason,
    )


def summary(c, actor, batch):
    require(c, actor)
    row = (
        query(
            c,
            """SELECT b.*,s.title supplier,v.sku,
        (SELECT count(*) FROM staged_items WHERE batch_id=b.id) pending,
        (SELECT count(*) FROM inventory_items WHERE batch_id=b.id) received
        FROM purchase_batches b JOIN suppliers s ON b.supplier_id=s.id
        JOIN variants v ON b.variant_id=v.id WHERE b.id=:b""",
            b=number(batch),
        )
        .mappings()
        .first()
    )
    if row is None:
        raise Invalid("سری خرید پیدا نشد.")
    errors = query(
        c,
        "SELECT row_no,reason FROM rejected_rows WHERE batch_id=:b ORDER BY row_no",
        b=batch,
    ).all()
    return row, errors


def decide(engine, actor, batch, approve):
    batch = number(batch)
    if not isinstance(approve, bool):
        raise Invalid("انتخاب نامعتبر است.")
    with write(engine, actor, "review", batch) as c:
        info, _ = summary(c, actor, batch)
        if info.status != "pending":
            return info.status
        received = 0
        if approve:
            for row in query(
                c,
                "SELECT * FROM staged_items WHERE batch_id=:b ORDER BY row_no",
                b=batch,
            ).mappings():
                if row.expires_on and parse_date(row.expires_on) <= today():
                    reject(c, batch, row.row_no, "expiry")
                    continue
                item = query(
                    c,
                    """INSERT INTO inventory_items(batch_id,row_no,fingerprint,ciphertext,key_version,expires_on)
                  VALUES(:batch_id,:row_no,:fingerprint,:ciphertext,:key_version,:expires_on)
                  ON CONFLICT(fingerprint) DO NOTHING RETURNING id""",
                    **row,
                ).scalar()
                if item is None:
                    reject(c, batch, row.row_no, "exists")
                else:
                    movement(c, item, actor, "receive", "intake")
                    received += 1
        query(c, "DELETE FROM staged_items WHERE batch_id=:b", b=batch)
        status = "confirmed" if received else "cancelled"
        query(
            c,
            "UPDATE purchase_batches SET status=:s,decided_at=CURRENT_TIMESTAMP,decided_by=:actor WHERE id=:b",
            s=status,
            actor=actor,
            b=batch,
        )
        audit(c, actor, "review", batch, "ok", status)
        return status


def movement(c, item, actor, action, reason):
    query(
        c,
        """INSERT INTO inventory_movements(item_id,actor,action,reason)
    VALUES(:i,:actor,:action,:r)""",
        i=item,
        actor=actor,
        action=action,
        r=reason,
    )


def quarantine(engine, actor, item, hold, reason):
    item = number(item)
    if not isinstance(hold, bool) or reason not in ("quality", "supplier", "reviewed"):
        raise Invalid("دلیل نامعتبر است.")
    state, action = ("quarantined", "quarantine") if hold else ("available", "release")
    with write(engine, actor, action, item) as c:
        lock = " FOR UPDATE" if c.dialect.name == "postgresql" else ""
        row = query(
            c, "SELECT state,expires_on FROM inventory_items WHERE id=:i" + lock, i=item
        ).first()
        if not row:
            raise Invalid("واحد انبار پیدا نشد.")
        if row.state in ("reserved", "allocated"):
            raise Invalid("واحد رزروشده یا فروخته‌شده را نمی‌توان تغییر داد.")
        if not hold and row.expires_on and parse_date(row.expires_on) <= today():
            raise Invalid("کد منقضی شده است.")
        if row.state == state:
            return False
        query(c, "UPDATE inventory_items SET state=:s WHERE id=:i", s=state, i=item)
        movement(c, item, actor, action, reason)
        audit(c, actor, action, item, "ok", reason)
        return True


def take_for_order(c, variant, deadline):
    """Lock one confirmed, usable unit. No inventory payload leaves this module."""
    lock = " FOR UPDATE OF i SKIP LOCKED" if c.dialect.name == "postgresql" else ""
    for _ in range(2 if lock else 1):
        item = query(
            c,
            """SELECT i.id FROM inventory_items i
          JOIN purchase_batches b ON i.batch_id=b.id
          WHERE b.variant_id=:v AND b.status='confirmed' AND i.state='available'
          AND (i.expires_on IS NULL OR i.expires_on>:day)
          ORDER BY i.expires_on IS NULL, i.expires_on, i.id LIMIT 1"""
            + lock,
            v=variant,
            day=deadline.date(),
        ).scalar()
        if item is not None:
            query(
                c, "UPDATE inventory_items SET state='reserved' WHERE id=:id", id=item
            )
            return item
    return None


def release_order(c, order, now, actor, action):
    item = query(
        c,
        """UPDATE allocations SET released_at=:now
        WHERE order_id=:oid AND released_at IS NULL RETURNING item_id""",
        now=now,
        oid=order,
    ).scalar_one()
    if (
        query(
            c,
            """UPDATE inventory_items SET state='available'
        WHERE id=:item AND state='reserved'""",
            item=item,
        ).rowcount
        != 1
    ):
        raise RuntimeError("Inventory allocation mismatch")
    movement(c, item, actor, action, f"order:{order}")
