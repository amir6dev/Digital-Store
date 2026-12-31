"""Role commands receive authenticated numeric IDs, never callback-provided actors."""

from uuid import uuid4

from sqlalchemy import text


class Denied(PermissionError):
    pass


def validate_identity(value):
    if type(value) is not int or not 0 < value < 2**63:
        raise ValueError("Invalid identity")


def roles(c, user):
    validate_identity(user)
    return set(
        c.scalars(
            text("""SELECT r.role FROM membership_roles r
    JOIN memberships m ON m.id=r.membership_id
    JOIN stores s ON s.id=m.store_id JOIN users u ON u.id=m.user_id
    WHERE m.active AND s.active AND s.id=1 AND u.telegram_id=:user"""),
            {"user": user},
        )
    )


def audit(c, actor, action, target, result, reason):
    c.execute(
        text("""INSERT INTO audit_logs(store_id,actor,action,target,result,reason,trace_id)
      VALUES(1,:actor,:action,:target,:result,:reason,:trace)"""),
        {
            "actor": actor,
            "action": action,
            "target": target,
            "result": result,
            "reason": reason,
            "trace": uuid4().hex,
        },
    )


def member(c, target):
    params = {"id": target}
    c.execute(
        text("INSERT INTO users(telegram_id) VALUES(:id) ON CONFLICT DO NOTHING"),
        params,
    )
    c.execute(
        text("""INSERT INTO memberships(store_id,user_id)
        SELECT 1,id FROM users WHERE telegram_id=:id ON CONFLICT DO NOTHING"""),
        params,
    )
    mid = c.scalar(
        text("""SELECT m.id FROM memberships m JOIN users u ON m.user_id=u.id
        WHERE u.telegram_id=:id AND m.store_id=1 AND m.active"""),
        params,
    )
    if mid is None:
        raise Denied("inactive")
    return mid


def change(engine, actor, action, target):
    if action not in (
        "bootstrap",
        "grant_admin",
        "revoke_admin",
        "remove_owner",
        "grant_support",
        "revoke_support",
        "grant_operator",
        "revoke_operator",
        "grant_finance",
        "revoke_finance",
    ):
        raise ValueError("Invalid command")
    validate_identity(actor)
    validate_identity(target)
    try:
        with engine.begin() as c:
            lock = " FOR UPDATE" if c.dialect.name == "postgresql" else ""
            if not lock:
                c.exec_driver_sql("BEGIN IMMEDIATE")
            if not c.scalar(text("SELECT active FROM stores WHERE id=1" + lock)):
                raise Denied("inactive_store")
            owners = set(
                c.scalars(
                    text("""SELECT u.telegram_id FROM membership_roles r
                JOIN memberships m ON m.id=r.membership_id JOIN users u ON u.id=m.user_id
                WHERE m.store_id=1 AND r.role='owner'""")
                )
            )
            if action == "bootstrap":
                if actor != target or (owners and owners != {actor}):
                    raise Denied("already_initialized")
                if owners:
                    if "owner" not in roles(c, actor):
                        raise Denied("inactive")
                    return False
            elif "owner" not in roles(c, actor):
                raise Denied("owner_required")
            if action == "remove_owner":
                # Phase one supports exactly one owner; no transfer via role commands.
                raise Denied("last_owner")
            if action.startswith("revoke_"):
                result = c.execute(
                    text("""DELETE FROM membership_roles WHERE role=:role
                    AND membership_id IN (SELECT m.id FROM memberships m JOIN users u
                    ON u.id=m.user_id WHERE m.store_id=1 AND u.telegram_id=:id)"""),
                    {"id": target, "role": action.removeprefix("revoke_")},
                )
            else:
                result = c.execute(
                    text("""INSERT INTO membership_roles(membership_id,role)
                    VALUES(:mid,:role) ON CONFLICT DO NOTHING"""),
                    {
                        "mid": member(c, target),
                        "role": "owner"
                        if action == "bootstrap"
                        else action.removeprefix("grant_"),
                    },
                )
            audit(
                c,
                actor,
                action,
                target,
                "ok",
                "changed" if result.rowcount else "unchanged",
            )
            return bool(result.rowcount)
    except Denied as exc:
        with engine.begin() as c:
            audit(c, actor, action, target, "denied", str(exc))
        raise


def report(engine, actor):
    with engine.begin() as c:
        if roles(c, actor) & {"admin", "owner"}:
            return c.execute(
                text(
                    "SELECT action,result,created_at FROM audit_logs ORDER BY id DESC LIMIT 10"
                )
            ).all()
    with engine.begin() as c:
        audit(c, actor, "report", actor, "denied", "role_required")
    raise Denied("role_required")
