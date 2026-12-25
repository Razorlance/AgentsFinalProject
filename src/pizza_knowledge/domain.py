"""The shop's rules and transactional storage; no model dependencies."""

import re
import sqlite3
from contextlib import closing
from pathlib import Path

TODAY = "2026-12-15"
EMAIL = re.compile(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9.-]+\.[a-z]{2,63}", re.ASCII)
ORDER = re.compile(r"A-\d{1,12}", re.ASCII)
STATUS = {"paid": "оплачен", "refunded": "возврат оформлен", "cancelled": "отменён"}


def normalize_email(value):
    value = value.strip().lower()
    return value if len(value) <= 254 and EMAIL.fullmatch(value) else None


def outcome(status, text, **fields):
    return {"status": status, "text": text, "sources": [], **fields}


def init_db(db_path, seed_path="shop.sql"):
    seed = Path(seed_path).read_text(encoding="utf-8")
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(exist_ok=False)
    try:
        with closing(sqlite3.connect(path)) as con:
            con.executescript(seed)
            con.execute("PRAGMA foreign_keys=ON")
            if con.execute("PRAGMA foreign_key_check").fetchone():
                raise sqlite3.IntegrityError("Invalid seed foreign key")
    except Exception:
        path.unlink(missing_ok=True)
        raise


class Shop:
    _ORDERS = """
        SELECT o.id AS order_id, c.title AS course, o.amount, o.status,
               o.created_at AS paid_at, o.progress_pct, c.start_date,
               cert.created_at AS certificate_date, ref.created_at AS refund_date
        FROM orders AS o JOIN customers AS u ON u.id = o.customer_id
        JOIN courses AS c ON c.id = o.course_id
        LEFT JOIN certificates AS cert ON cert.order_id = o.id
        LEFT JOIN refunds AS ref ON ref.order_id = o.id
        WHERE u.email = ?
    """

    def __init__(self, db_path):
        self.path = Path(db_path).resolve()

    def connect(self):
        con = sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=2)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys=ON")
        return con

    def catalog(self):
        with closing(self.connect()) as con:
            return [dict(row) for row in con.execute(
                "SELECT title, price, start_date, status FROM courses ORDER BY start_date, id"
            )]

    @staticmethod
    def _label(order):
        return (f"{order['order_id']} · {order['course']} · {STATUS[order['status']]} "
                f"· {order['amount']} ₽ · прогресс {order['progress_pct']}%")

    def list_orders(self, email):
        with closing(self.connect()) as con:
            rows = [dict(row) for row in con.execute(
                self._ORDERS + " ORDER BY o.created_at DESC, o.id", (email,)
            )]
        if not rows:
            return outcome("not_found", "Заказы по указанному email не найдены.")
        return outcome("orders_found", "\n".join(map(self._label, rows)), orders=rows)

    def _row(self, con, email, order_id):
        row = con.execute(self._ORDERS + " AND o.id = ?", (email, order_id)).fetchone()
        return dict(row) if row else None

    def inspect(self, email, order_id, kind=None):
        with closing(self.connect()) as con:
            order = self._row(con, email, order_id)
        return self._assess(order, kind)

    def _assess(self, order, kind):
        if not order:
            return outcome("not_found", "Заказ по указанному email не найден.")
        label = f"Заказ {order['order_id']}"
        if kind is None:
            return outcome("order_found", self._label(order), order=order)
        if kind == "refund" and (order["refund_date"] or order["status"] == "refunded"):
            return outcome("denied", f"{label}: возврат уже оформлен.", order=order)
        if kind == "certificate" and order["certificate_date"]:
            return outcome("certificate_issued", f"{label}: сертификат уже выдан {order['certificate_date']}.", order=order)
        if order["status"] != "paid":
            return outcome("denied", f"{label}: заказ {STATUS[order['status']]}; операция доступна только по оплаченному заказу.", order=order)
        if kind == "refund":
            if order["start_date"] <= TODAY:
                if order["progress_pct"] >= 30:
                    return outcome("denied", f"{label}: возврата нет, прогресс {order['progress_pct']}%, нужен прогресс меньше 30%.", order=order)
                if order["paid_at"] < "2026-12-01":
                    return outcome("denied", f"{label}: возврата нет, заказ оплачен до 1 декабря 2026 года.", order=order)
            return outcome("refund_eligible", f"{label}: возможен возврат {order['amount']} ₽. Деньги приходят за 5–10 рабочих дней.", order=order)
        if kind != "certificate":
            raise ValueError("Unknown action")
        if order["progress_pct"] < 80:
            return outcome("denied", f"{label}: прогресс {order['progress_pct']}%, для сертификата нужно не менее 80%.", order=order)
        return outcome("certificate_eligible", f"{label}: можно выдать сертификат.", order=order)

    def commit(self, email, kind, snapshot):
        order_id = snapshot["order_id"]
        with closing(self.connect()) as con, con:
            con.execute("BEGIN IMMEDIATE")
            current = self._row(con, email, order_id)
            check = self._assess(current, kind)
            if current != snapshot or check["status"] != f"{kind}_eligible":
                return outcome("stale_approval", "Заказ изменился; запросите новый предпросмотр.")
            if kind == "refund":
                con.execute("INSERT INTO refunds(order_id, amount, created_at, reason) VALUES (?, ?, ?, ?)",
                            (order_id, current["amount"], TODAY, "по запросу покупателя"))
                con.execute("UPDATE orders SET status = 'refunded' WHERE id = ?", (order_id,))
                text = f"Возврат по заказу {order_id} оформлен: {current['amount']} ₽. Срок: 5–10 рабочих дней."
            else:
                con.execute("INSERT INTO certificates(order_id, created_at) VALUES (?, ?)", (order_id, TODAY))
                text = f"Сертификат по заказу {order_id} выдан {TODAY}."
        return outcome("success", text)
