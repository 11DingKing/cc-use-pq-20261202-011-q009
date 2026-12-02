"""两类工作器的登记、撤权与接单范围维护。

local 是网关同机运维账户使用的小型试用工作器；entrusted 是园区登记的
受托工作器，凭自己的双向 TLS 证书在网络上领取与提交，只看本园区登记联调台。
"""

from ..values import choice, hexadecimal, human, ident, integer, object_value, refuse, unique

KINDS = frozenset({"local", "entrusted"})


def row(db, code):
    found = db.execute("SELECT * FROM workers WHERE code=?", (ident(code, "工作器"),)).fetchone()
    if found is None:
        refuse("unknown", "没有该工作器登记")
    return found


def scope_benches(db, code):
    return [item["bench"] for item in db.execute(
        "SELECT bench FROM worker_benches WHERE worker=? ORDER BY bench", (code,)).fetchall()]


def trusted_identity(db, fingerprint):
    found = db.execute(
        """SELECT w.code,w.org,w.kind,w.fingerprint FROM workers w JOIN orgs o ON o.code=w.org
           WHERE w.fingerprint=? AND w.active=1 AND w.kind='entrusted' AND o.active=1""",
        (hexadecimal(fingerprint),)).fetchone()
    if found is None:
        refuse("identity", "证书未登记为受托工作器或身份已停用")
    return dict(found)


def bench_choices(db, org, raw):
    if type(raw) is not list:
        refuse("shape", "接单范围须是联调台标识列表")
    benches = unique(raw, lambda value: ident(value, "联调台")) if raw else []
    for code in benches:
        place = db.execute("SELECT org,active FROM benches WHERE code=?", (code,)).fetchone()
        if place is None or place["org"] != org:
            refuse("unknown", "接单范围只能包含本园区已登记联调台")
        if not place["active"]:
            refuse("closed", "接单范围中的联调台已停用")
    return benches


def replace_scope(db, code, benches, now):
    db.execute("DELETE FROM worker_benches WHERE worker=?", (code,))
    db.executemany("INSERT INTO worker_benches(worker,bench,since) VALUES(?,?,?)",
                   ((code, bench, now) for bench in benches))


def add_worker(db, now, raw, journal):
    object_value(raw, ("worker", "org", "kind", "benches"), ("fingerprint",))
    code = ident(raw["worker"], "工作器")
    org = db.execute("SELECT code,active FROM orgs WHERE code=? AND active=1",
                     (ident(raw["org"], "机构"),)).fetchone()
    if org is None:
        refuse("unknown", "没有可用机构")
    kind = choice(raw["kind"], KINDS, "工作器类型")
    fingerprint = None
    if kind == "entrusted":
        if "fingerprint" not in raw:
            refuse("shape", "受托工作器必须登记证书摘要")
        fingerprint = hexadecimal(raw["fingerprint"])
        if db.execute("SELECT 1 FROM workers WHERE fingerprint=?", (fingerprint,)).fetchone():
            refuse("exists", "证书摘要已登记给其他工作器")
        if db.execute("SELECT 1 FROM peers WHERE fingerprint=?", (fingerprint,)).fetchone():
            refuse("exists", "证书摘要已登记给其他办理身份")
    elif "fingerprint" in raw:
        refuse("shape", "同机工作器不绑定网络证书")
    benches = bench_choices(db, org["code"], raw["benches"])
    created = db.execute(
        "INSERT OR IGNORE INTO workers(code,org,kind,fingerprint,enrolled) VALUES(?,?,?,?,?)",
        (code, org["code"], kind, fingerprint, now),
    ).rowcount
    if not created:
        refuse("exists", "工作器标识已登记")
    replace_scope(db, code, benches, now)
    facts = {"org": org["code"], "kind": kind, "benches": benches}
    if fingerprint is not None:
        facts["cert"] = fingerprint
    journal.record(db, now, "operator", "worker-enrolled", code, facts)
    return {"worker": code, "org": org["code"], "kind": kind, "benches": benches, "active": True}


def set_scope(db, now, raw, journal):
    object_value(raw, ("worker", "benches", "reason"))
    worker = row(db, raw["worker"])
    if not worker["active"]:
        refuse("closed", "已撤权工作器不能调整接单范围")
    reason = human(raw["reason"], "范围变更原因")
    benches = bench_choices(db, worker["org"], raw["benches"])
    previous = scope_benches(db, worker["code"])
    if benches == previous:
        return {"worker": worker["code"], "benches": benches, "changed": False}
    replace_scope(db, worker["code"], benches, now)
    journal.record(db, now, "operator", "worker-scope-changed", worker["code"],
                   {"before": previous, "after": benches, "reason": reason})
    return {"worker": worker["code"], "benches": benches, "changed": True}


def stop_worker(db, now, raw, journal):
    object_value(raw, ("worker", "reason"))
    worker = row(db, raw["worker"])
    reason = human(raw["reason"], "撤权原因")
    if not worker["active"]:
        return {"worker": worker["code"], "changed": False, "held": 0}
    db.execute("UPDATE workers SET active=0,disabled=? WHERE code=?", (now, worker["code"]))
    journal.record(db, now, "operator", "worker-disabled", worker["code"], {"reason": reason})
    held = [row["number"] for row in db.execute(
        "SELECT number FROM jobs WHERE state='working' AND worker=? ORDER BY number", (worker["code"],))]
    from ..execution import lifecycle
    for number in held:
        slot = lifecycle.row(db, number)
        target = "reserved" if slot["attempts"] < lifecycle.MAX_ATTEMPTS else "failed"
        lifecycle.transition(db, journal, now, slot, target, "worker_revoked", "operator")
    return {"worker": worker["code"], "changed": True, "held": len(held)}


def listing(db, raw):
    object_value(raw, optional=("after", "limit", "org", "kind", "state"))
    after = ident(raw["after"]) if "after" in raw else ""
    limit = integer(raw.get("limit", 20), "页长", 1, 80)
    where, params = ["w.code>?"], [after]
    if "org" in raw:
        where.append("w.org=?")
        params.append(ident(raw["org"], "机构"))
    if "kind" in raw:
        where.append("w.kind=?")
        params.append(choice(raw["kind"], KINDS, "工作器类型"))
    if "state" in raw:
        state = choice(raw["state"], {"active", "closed"}, "登记范围")
        where.append("w.active=1" if state == "active" else "w.active=0")
    rows = db.execute(
        f"""SELECT w.*,o.active AS org_active FROM workers w JOIN orgs o ON o.code=w.org
            WHERE {' AND '.join(where)} ORDER BY w.code LIMIT ?""", (*params, limit + 1),
    ).fetchall()
    items = []
    for entry in rows[:limit]:
        item = {key: entry[key] for key in ("code", "org", "kind", "fingerprint", "enrolled", "disabled")}
        item["active"] = bool(entry["active"] and entry["org_active"])
        item["benches"] = scope_benches(db, entry["code"])
        items.append(item)
    return {"items": items, "next": items[-1]["code"] if len(rows) > limit else None}


ACTIONS = {
    "add-worker": add_worker, "set-worker-scope": set_scope,
    "stop-worker": stop_worker, "worker-list": listing,
}
