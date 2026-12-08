"""One-off production cleanup of test/experiment data (v3.4.29).

Modes:
  --mode inventory  (default) Read-only: classifies companies/users/artifacts
                    and writes a JSON inventory. Never writes to the DB.
  --mode apply      Deletes classified test data in ONE transaction after
                    writing a JSON backup of every row it removes. Requires
                    CONFIRM_DELETE_TEST_DATA=DELETE_TEST_DATA in the env.
                    The main (owner) company and paid companies are never
                    deleted. Test companies are removed with their whole row
                    graph (FK-propagated). Test users/artifacts inside
                    protected companies are soft-deactivated (is_active=0)
                    so history stays intact.
"""
import argparse
import datetime
import decimal
import json
import os
import sys

TEST_TERMS = [
    "اختبار", "تجريبي", "تجربة", "فحص", "test", "testing", "demo", "sample",
    "delme", "loginsec", "mixeduser", "rgtest",
]
TEST_EMAIL_DOMAINS = {"test.com", "rg.com", "example.com"}
PROTECTED_USERNAMES = {
    "admin", "gm", "storekeeper", "chef", "divemanager",
    "costcontroller", "purchaser",
}


def _json_safe(v):
    if isinstance(v, (datetime.datetime, datetime.date, datetime.time)):
        return v.isoformat()
    if isinstance(v, decimal.Decimal):
        return float(v)
    if isinstance(v, (bytes, bytearray)):
        return "<binary>"
    return v


def _matches_test(text):
    t = str(text or "").lower()
    return any(term in t for term in TEST_TERMS)


def _email_is_test(email):
    e = str(email or "").strip().lower()
    if not e or "@" not in e:
        return False
    if e.split("@")[-1] in TEST_EMAIL_DOMAINS:
        return True
    return _matches_test(e)


def _row_text(row, keys):
    return " ".join(str(row.get(k) or "") for k in keys)


def connect():
    import psycopg2
    import psycopg2.extras

    url = (os.environ.get("CLEANUP_DATABASE_URL") or os.environ.get("DATABASE_URL")
           or os.environ.get("BACKUP_DATABASE_URL") or "").strip()
    if not url:
        print("ERROR: no database URL in CLEANUP_DATABASE_URL/DATABASE_URL/BACKUP_DATABASE_URL", flush=True)
        sys.exit(2)
    return psycopg2.connect(url, cursor_factory=psycopg2.extras.RealDictCursor)


def fetchall(cur, sql, params=()):
    cur.execute(sql, params)
    return [dict(r) for r in cur.fetchall()]


def classify(conn):
    cur = conn.cursor()
    companies = fetchall(cur, "SELECT * FROM companies ORDER BY id")
    users = fetchall(cur, "SELECT id, username, full_name_ar, full_name_en, email, role, company_id, is_active FROM users ORDER BY id")
    main_id = companies[0]["id"] if companies else None
    users_by_company = {}
    for u in users:
        users_by_company.setdefault(u.get("company_id"), []).append(u)

    company_reports = []
    test_company_ids = []
    for comp in companies:
        cid = comp["id"]
        comp_users = users_by_company.get(cid, [])
        owners = [u for u in comp_users if u.get("role") == "admin"]
        owner = owners[0] if owners else (comp_users[0] if comp_users else {})
        text = _row_text(comp, ["name_ar", "name_en", "code"]) + " " + _row_text(owner, ["username", "email", "full_name_ar", "full_name_en"])
        if cid == main_id:
            classification = "protected-main"
        elif str(comp.get("plan") or "") == "paid":
            classification = "protected-paid"
        elif _matches_test(text) or _email_is_test(owner.get("email")):
            classification = "test-company"
            test_company_ids.append(cid)
        else:
            classification = "review"
        company_reports.append({
            "id": cid, "name_ar": comp.get("name_ar"), "name_en": comp.get("name_en"),
            "code": comp.get("code"), "plan": comp.get("plan"),
            "created_at": _json_safe(comp.get("created_at")),
            "classification": classification, "users_count": len(comp_users),
            "users": [{"id": u.get("id"), "username": u.get("username"), "email": u.get("email"),
                       "role": u.get("role"), "is_active": _json_safe(u.get("is_active"))} for u in comp_users],
        })

    protected_company_ids = {c["id"] for c in companies} - set(test_company_ids)
    test_users_in_protected = []
    for u in users:
        if u.get("company_id") not in protected_company_ids:
            continue
        if str(u.get("username") or "").strip().lower() in PROTECTED_USERNAMES:
            continue
        if _matches_test(_row_text(u, ["username", "email", "full_name_ar", "full_name_en"])) or _email_is_test(u.get("email")):
            test_users_in_protected.append({"id": u.get("id"), "username": u.get("username"), "email": u.get("email"),
                                            "role": u.get("role"), "company_id": u.get("company_id"),
                                            "is_active": _json_safe(u.get("is_active"))})

    items = fetchall(cur, "SELECT id, sku, name_ar, name_en, company_id, is_active FROM items WHERE company_id = ANY(%s)", (list(protected_company_ids),)) if protected_company_ids else []
    test_items = [i for i in items if _matches_test(_row_text(i, ["sku", "name_ar", "name_en"]))]
    customers = fetchall(cur, "SELECT id, name_ar, name_en, email, company_id, is_active FROM customers WHERE company_id = ANY(%s)", (list(protected_company_ids),)) if protected_company_ids else []
    test_customers = [c for c in customers if _matches_test(_row_text(c, ["name_ar", "name_en", "email"])) or _email_is_test(c.get("email"))]

    cur.close()
    return {
        "generated_at": datetime.datetime.utcnow().isoformat() + "Z",
        "main_company_id": main_id,
        "companies": company_reports,
        "test_company_ids": test_company_ids,
        "test_users_in_protected_companies": test_users_in_protected,
        "test_artifacts_in_protected_companies": {
            "items": {"count": len(test_items), "rows": test_items[:100]},
            "customers": {"count": len(test_customers), "rows": test_customers[:100]},
        },
        "counts": {
            "companies_total": len(companies),
            "test_companies": len(test_company_ids),
            "review_companies": sum(1 for c in company_reports if c["classification"] == "review"),
            "users_total": len(users),
            "test_users_in_protected": len(test_users_in_protected),
            "test_items_in_protected": len(test_items),
            "test_customers_in_protected": len(test_customers),
        },
    }


def _chunks(seq, n=400):
    seq = list(seq)
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def _schema_graph(cur):
    tables = [r["table_name"] for r in fetchall(cur, """
        SELECT DISTINCT table_name FROM information_schema.columns
        WHERE table_schema = 'public' AND column_name = 'id' ORDER BY table_name""")]
    company_tables = {r["table_name"] for r in fetchall(cur, """
        SELECT DISTINCT table_name FROM information_schema.columns
        WHERE table_schema = 'public' AND column_name = 'company_id'""")}
    fks = fetchall(cur, """
        SELECT tc.table_name AS child, kcu.column_name AS col, ccu.table_name AS parent
        FROM information_schema.table_constraints tc
        JOIN information_schema.key_column_usage kcu
          ON tc.constraint_name = kcu.constraint_name AND tc.table_schema = kcu.table_schema
        JOIN information_schema.constraint_column_usage ccu
          ON ccu.constraint_name = tc.constraint_name AND ccu.table_schema = tc.table_schema
        WHERE tc.constraint_type = 'FOREIGN KEY' AND tc.table_schema = 'public'""")
    return tables, company_tables, fks


def _collect_delete_ids(cur, tables, company_tables, fks, company_ids):
    delete_ids = {t: set() for t in tables}
    for t in company_tables:
        if t == "companies":
            continue
        for chunk in _chunks(company_ids):
            for r in fetchall(cur, f'SELECT id FROM "{t}" WHERE company_id IN %s', (tuple(chunk),)):
                delete_ids[t].add(r["id"])
    if "companies" in delete_ids:
        delete_ids["companies"] |= set(company_ids)
    # Propagate through FK references until stable.
    changed = True
    while changed:
        changed = False
        for fk in fks:
            child, col, parent = fk["child"], fk["col"], fk["parent"]
            if child not in delete_ids or parent not in delete_ids or not delete_ids[parent]:
                continue
            for chunk in _chunks(delete_ids[parent]):
                try:
                    rows = fetchall(cur, f'SELECT id FROM "{child}" WHERE "{col}" IN %s', (tuple(chunk),))
                except Exception:
                    continue
                for r in rows:
                    if r["id"] not in delete_ids[child]:
                        delete_ids[child].add(r["id"])
                        changed = True
    return delete_ids


def _deletion_order(tables, fks, delete_ids):
    children = {t: set() for t in tables}
    for fk in fks:
        if fk["parent"] in children and fk["child"] in delete_ids:
            children[fk["parent"]].add(fk["child"])
    remaining = {t for t in tables if delete_ids.get(t)}
    order = []
    while remaining:
        ready = [t for t in sorted(remaining) if not (children.get(t, set()) & remaining)]
        if not ready:  # cycle fallback: alphabetical
            ready = [sorted(remaining)[0]]
        for t in ready:
            order.append(t)
            remaining.discard(t)
    return order


def apply_cleanup(conn, report, backup_out):
    cur = conn.cursor()
    test_company_ids = report["test_company_ids"]
    protected_test_user_ids = [u["id"] for u in report["test_users_in_protected_companies"]]
    test_item_ids = [r["id"] for r in report["test_artifacts_in_protected_companies"]["items"]["rows"]]
    # NOTE sample is capped at 100 in the report; re-derive full id lists here.
    protected_ids = [c["id"] for c in report["companies"] if c["classification"] != "test-company"]
    if protected_ids:
        rows = fetchall(cur, "SELECT id, sku, name_ar, name_en FROM items WHERE company_id = ANY(%s)", (protected_ids,))
        test_item_ids = [r["id"] for r in rows if _matches_test(_row_text(r, ["sku", "name_ar", "name_en"]))]
        rows = fetchall(cur, "SELECT id, name_ar, name_en, email FROM customers WHERE company_id = ANY(%s)", (protected_ids,))
        test_customer_ids = [r["id"] for r in rows if _matches_test(_row_text(r, ["name_ar", "name_en", "email"])) or _email_is_test(r.get("email"))]
    else:
        test_customer_ids = []

    tables, company_tables, fks = _schema_graph(cur)
    delete_ids = _collect_delete_ids(cur, tables, company_tables, fks, test_company_ids) if test_company_ids else {t: set() for t in tables}
    order = _deletion_order(tables, fks, delete_ids)

    # --- Backup every row that will be removed/deactivated ---
    backup = {"generated_at": datetime.datetime.utcnow().isoformat() + "Z", "tables": {}}
    for t in order:
        rows = []
        for chunk in _chunks(delete_ids[t]):
            got = fetchall(cur, f'SELECT * FROM "{t}" WHERE id IN %s', (tuple(chunk),))
            for r in got:
                rows.append({k: _json_safe(v) for k, v in r.items() if k != "password_hash"})
        if rows:
            backup["tables"][t] = rows
    if protected_test_user_ids:
        rows = fetchall(cur, "SELECT * FROM users WHERE id = ANY(%s)", (protected_test_user_ids,))
        backup["deactivated_users"] = [{k: _json_safe(v) for k, v in r.items() if k != "password_hash"} for r in rows]
    if test_item_ids:
        rows = fetchall(cur, "SELECT * FROM items WHERE id = ANY(%s)", (test_item_ids,))
        backup["deactivated_items"] = [{k: _json_safe(v) for k, v in r.items()} for r in rows]
    if test_customer_ids:
        rows = fetchall(cur, "SELECT * FROM customers WHERE id = ANY(%s)", (test_customer_ids,))
        backup["deactivated_customers"] = [{k: _json_safe(v) for k, v in r.items()} for r in rows]
    with open(backup_out, "w", encoding="utf-8") as fh:
        json.dump(backup, fh, ensure_ascii=False, indent=1)
    print(f"backup written: {backup_out} tables={len(backup['tables'])}", flush=True)

    # --- Delete test-company graph ---
    deleted_counts = {}
    for t in order:
        total = 0
        for chunk in _chunks(delete_ids[t]):
            cur.execute(f'DELETE FROM "{t}" WHERE id IN %s', (tuple(chunk),))
            total += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        deleted_counts[t] = total

    # --- Soft-deactivate test users/artifacts inside protected companies ---
    deactivated = {}
    if protected_test_user_ids:
        cur.execute("UPDATE users SET is_active = FALSE WHERE id = ANY(%s) AND is_active <> FALSE", (protected_test_user_ids,))
        deactivated["users"] = cur.rowcount
        cur.execute("UPDATE password_resets SET used = TRUE WHERE user_id = ANY(%s) AND used = FALSE", (protected_test_user_ids,))
    if test_item_ids:
        cur.execute("UPDATE items SET is_active = FALSE WHERE id = ANY(%s) AND is_active <> FALSE", (test_item_ids,))
        deactivated["items"] = cur.rowcount
    if test_customer_ids:
        cur.execute("UPDATE customers SET is_active = FALSE WHERE id = ANY(%s) AND is_active <> FALSE", (test_customer_ids,))
        deactivated["customers"] = cur.rowcount

    conn.commit()
    cur.close()
    return {"deleted_by_table": deleted_counts, "deactivated": deactivated, "backup_out": backup_out}


def classify_with_retry(conn, attempts=6):
    """classify() with deadlock retries: the live app may hold schema locks
    briefly while creating indexes at startup, which can deadlock a reader."""
    import time
    last = None
    for attempt in range(attempts):
        try:
            return classify(conn)
        except Exception as e:
            last = e
            try:
                conn.rollback()
            except Exception:
                pass
            msg = str(e).lower()
            if "deadlock" not in msg and "could not serialize" not in msg and "lock" not in msg:
                raise
            time.sleep(2 * (attempt + 1))
    raise last


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["inventory", "apply"], default="inventory")
    ap.add_argument("--out", default="cleanup_inventory.json")
    ap.add_argument("--backup-out", default="pre_test_cleanup_backup.json")
    args = ap.parse_args()

    conn = connect()
    report = classify_with_retry(conn)
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=1)
    print(json.dumps({"mode": "inventory", "counts": report["counts"],
                      "test_company_ids": report["test_company_ids"]}, ensure_ascii=False), flush=True)
    if args.mode == "apply":
        if (os.environ.get("CONFIRM_DELETE_TEST_DATA") or "").strip() != "DELETE_TEST_DATA":
            print("ERROR: apply mode requires CONFIRM_DELETE_TEST_DATA=DELETE_TEST_DATA", flush=True)
            conn.close()
            sys.exit(3)
        result = apply_cleanup(conn, report, args.backup_out)
        print(json.dumps({"mode": "apply", "result": result}, ensure_ascii=False, default=str), flush=True)
        after = classify_with_retry(conn)
        print(json.dumps({"mode": "after", "counts": after["counts"],
                          "test_company_ids": after["test_company_ids"]}, ensure_ascii=False), flush=True)
    conn.close()


if __name__ == "__main__":
    main()
