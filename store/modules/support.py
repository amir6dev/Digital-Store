"""Private order tickets. No inventory, supplier or payment data in this projection."""

from store.access import Denied, audit, roles, validate_identity
from store.modules.catalog import Invalid, clock, label, number, query
from store.modules.orders import _lock, _transaction

SUMMARY = """SELECT t.id,t.order_id,t.topic,t.state,t.team,o.public_id,o.state AS order_state,
 CASE WHEN mt.order_id IS NOT NULL AND mt.activated_at IS NULL THEN 'manual'
 ELSE j.status END AS delivery_state,u.telegram_id=:user AS mine
 FROM tickets t JOIN orders o ON t.order_id=o.id
 JOIN memberships m ON m.id=o.buyer_id JOIN users u ON u.id=m.user_id
 JOIN stores s ON s.id=m.store_id LEFT JOIN outbox j ON j.kind='deliver' AND j.reference=o.id
 LEFT JOIN manual_tasks mt ON mt.order_id=o.id
 WHERE s.id=1 AND s.active AND m.active"""
TRANSITIONS = {
    "take": (("open",), "working"),
    "wait": (("working",), "waiting"),
    "close": (("working", "waiting"), "closed"),
    "escalate": (("open", "working", "waiting"), "open"),
}


def scope(c, user):
    rights = roles(c, user)
    team = []
    if rights & {"owner", "support"}:
        team.append("t.team='support'")
    if rights & {"owner", "finance"}:
        team.append("t.team='finance'")
    return " OR ".join(team) or "false"


def listing(engine, user, page=0, *, staff=False):
    with engine.connect() as c:
        condition = scope(c, user) if staff else "u.telegram_id=:user"
        if condition == "false":
            raise Denied("team_required")
        return query(
            c,
            SUMMARY
            + f" AND ({condition}) ORDER BY (t.state='closed'),t.updated_at DESC,t.id DESC LIMIT 11 OFFSET :n",
            user=user,
            n=10 * number(page, 0, 10**7),
        ).all()


def _get(c, user, tid):
    team = scope(c, user)
    row = query(
        c,
        SUMMARY + f" AND t.id=:tid AND (u.telegram_id=:user OR {team})",
        user=user,
        tid=number(tid),
    ).first()
    if not row:
        raise Denied("ticket_unavailable")
    return row


def detail(engine, user, tid, page=0):
    with engine.connect() as c:
        t = _get(c, user, tid)
        history = query(
            c,
            """SELECT action,body,created_at FROM ticket_events WHERE ticket_id=:tid
              ORDER BY id DESC LIMIT 6 OFFSET :n""",
            tid=t.id,
            n=5 * number(page, 0, 10**7),
        ).all()
        return t, history


def _record(c, user, tid, action, body, request):
    if not request or len(request) > 128:
        raise Invalid("دوباره از صفحه تیکت اقدام کنید.")
    if not query(
        c,
        """INSERT INTO ticket_events(ticket_id,actor,action,body,created_at,request_id)
        VALUES(:tid,:user,:action,:body,:now,:request) ON CONFLICT DO NOTHING RETURNING id""",
        tid=tid,
        user=user,
        action=action,
        body=body,
        request=request,
        now=clock(c),
    ).first():
        raise Invalid("این درخواست قبلاً ثبت شده است.")
    audit(c, user, "ticket", tid, "ok", action)


def create(engine, user, oid, topic, request):
    validate_identity(user)
    if topic not in ("delivery", "financial"):
        raise Invalid("موضوع معتبر نیست.")
    with _transaction(engine) as c:
        if not query(
            c,
            """SELECT o.id FROM orders o JOIN memberships m ON m.id=o.buyer_id
            JOIN users u ON u.id=m.user_id JOIN stores s ON s.id=m.store_id
            WHERE o.id=:oid AND u.telegram_id=:user AND m.active AND s.id=1 AND s.active""",
            oid=number(oid),
            user=user,
        ).first():
            raise Denied("order_unavailable")
        tid = query(
            c,
            """INSERT INTO tickets(order_id,topic,team,state,created_at,updated_at)
           VALUES(:oid,:topic,'support','open',:now,:now) ON CONFLICT DO NOTHING RETURNING id""",
            oid=oid,
            topic=topic,
            now=clock(c),
        ).scalar()
        if not tid:
            tid = query(
                c,
                "SELECT id FROM tickets WHERE order_id=:oid AND topic=:topic AND state<>'closed'",
                oid=oid,
                topic=topic,
            ).scalar()
            if not tid:
                raise Invalid("وضعیت تیکت تغییر کرد. دوباره تلاش کنید.")
            return tid
        _record(c, user, tid, "open", "", request)
        return tid


def update(engine, user, tid, action, request, body=""):
    tid = number(tid)
    with _transaction(engine) as c:
        query(c, "SELECT id FROM tickets WHERE id=:tid" + _lock(c), tid=tid)
        t = _get(c, user, tid)
        team = t.team
        if t.state == "closed":
            raise Invalid("تیکت بسته شده است.")
        if action == "reply":
            body = label(body, 450)
            if t.mine:
                action = "buyer"
                state = "working" if t.state == "waiting" else t.state
            else:
                action = "agent"
                state = "working"
        elif not t.mine and action in TRANSITIONS:
            allowed, state = TRANSITIONS[action]
            if t.state not in allowed or (action == "escalate" and team == "finance"):
                raise Invalid("وضعیت تغییر کرده است. تیکت را بازخوانی کنید.")
            if action == "escalate":
                team = "finance"
            body = ""
        else:
            raise Denied("ticket_action_denied")
        _record(c, user, tid, action, body, request)
        query(
            c,
            "UPDATE tickets SET team=:team,state=:state,updated_at=:now WHERE id=:tid",
            team=team,
            state=state,
            now=clock(c),
            tid=tid,
        )
