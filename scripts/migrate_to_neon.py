"""One-time data migration: current PostgreSQL (Render) -> Neon.

Copies every public-schema table with PostgreSQL COPY (fast, binary-safe
enough for our plain types), after letting the application itself create the
schema in the empty Neon database. The source database is only READ.

Usage (from repo root):
    python scripts/migrate_to_neon.py --env-file C:\\path\\to\\neon_migrate.env

The env file must contain (NEVER commit it, NEVER paste the values in chat):
    OLD_DATABASE_URL=postgresql://...   (Render external connection string)
    NEW_DATABASE_URL=postgresql://...   (Neon DIRECT / unpooled connection string)

What it does:
  1. Boots the app's own init_db() against the NEW database (creates schema).
  2. Truncates all tables in the NEW database (removes init seed rows).
  3. COPYs every table OLD -> NEW (FK triggers bypassed via replica role).
  4. Resets all sequences to MAX(id)+... so future inserts never collide.
  5. Verifies per-table row counts OLD vs NEW and exits non-zero on mismatch.

Rollback: nothing is changed on the OLD database, and Render keeps pointing
at it until you switch the DATABASE_URL env var yourself afterwards.
"""
import argparse
import io
import os
import sys


def load_env_file(path):
    vals = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            vals[k.strip()] = v.strip().strip('"').strip("'")
    return vals


def connect(url):
    import psycopg2
    try:
        return psycopg2.connect(url, sslmode="require")
    except Exception:
        return psycopg2.connect(url)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--env-file", default="", help="File with OLD_DATABASE_URL / NEW_DATABASE_URL")
    args = ap.parse_args()

    cfg = {}
    if args.env_file:
        cfg = load_env_file(args.env_file)
    old_url = (cfg.get("OLD_DATABASE_URL") or os.environ.get("OLD_DATABASE_URL", "")).strip()
    new_url = (cfg.get("NEW_DATABASE_URL") or os.environ.get("NEW_DATABASE_URL", "")).strip()
    if not old_url or not new_url:
        print("ERROR: OLD_DATABASE_URL and NEW_DATABASE_URL are required (env vars or --env-file).")
        sys.exit(2)

    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sys.path.insert(0, repo_root)

    # 1) Create the schema in the NEW (empty) database using the app itself.
    #    (env must be set BEFORE importing app: it reads DATABASE_URL at import time)
    os.environ["DATABASE_URL"] = new_url
    os.environ["USE_POSTGRESQL"] = "true"
    import app as appmod
    print("Step 1/5: initializing schema in the NEW database via app init_db()...")
    with appmod.app.app_context():
        appmod.init_db()

    old = connect(old_url)
    new = connect(new_url)
    ocur = old.cursor()
    ncur = new.cursor()

    ocur.execute(
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_schema='public' AND table_type='BASE TABLE' ORDER BY table_name"
    )
    tables = [r[0] for r in ocur.fetchall()]
    print(f"Step 2/5: found {len(tables)} tables in source database.")
    if not tables:
        print("ERROR: no tables in source database - wrong OLD_DATABASE_URL?")
        sys.exit(2)

    # 2) Clear the freshly-seeded target (schema stays).
    #    Fast path: bypass FK triggers (replica role). Fallback: copy in
    #    FK-dependency order (parents first) - works without superuser.
    replica_ok = False
    try:
        ncur.execute("SET session_replication_role = replica")
        replica_ok = True
    except Exception:
        new.rollback()
        print("  (replica role unavailable - will copy in FK dependency order)")
    ncur.execute("TRUNCATE TABLE " + ", ".join(f'"{t}"' for t in tables) + " CASCADE")
    new.commit()
    print("Step 3/5: target truncated (seed rows removed, schema intact).")

    copy_order = tables
    if not replica_ok:
        ocur.execute(
            "SELECT tc.table_name, ccu.table_name FROM information_schema.table_constraints tc "
            "JOIN information_schema.key_column_usage kcu ON tc.constraint_name = kcu.constraint_name "
            "AND tc.table_schema = kcu.table_schema "
            "JOIN information_schema.constraint_column_usage ccu ON ccu.constraint_name = tc.constraint_name "
            "WHERE tc.table_schema='public' AND tc.constraint_type='FOREIGN KEY'"
        )
        deps = {t: set() for t in tables}
        for child, parent in ocur.fetchall():
            if child in deps and parent in deps and child != parent:
                deps[child].add(parent)
        order = []
        ready = [t for t in tables if not deps[t]]
        while ready:
            n = ready.pop(0)
            order.append(n)
            for t in tables:
                if n in deps[t]:
                    deps[t].discard(n)
                    if not deps[t] and t not in order and t not in ready:
                        ready.append(t)
        copy_order = order + [t for t in tables if t not in order]

    # 3) COPY each table OLD -> NEW, with an explicit shared column list.
    #    (Column ORDER differs between an old DB upgraded by ALTER TABLE and a
    #    fresh CREATE TABLE, so a bare COPY would shift values into wrong columns.)
    def _cols(cur):
        cur.execute(
            "SELECT table_name, column_name FROM information_schema.columns "
            "WHERE table_schema='public' ORDER BY table_name, ordinal_position"
        )
        out = {}
        for t_, c_ in cur.fetchall():
            out.setdefault(t_, []).append(c_)
        return out
    src_cols = _cols(ocur)
    tgt_cols = _cols(ncur)
    for t in copy_order:
        cols = [c for c in tgt_cols.get(t, []) if c in set(src_cols.get(t, []))]
        if not cols:
            print(f"  SKIP {t} (no shared columns)")
            continue
        colsql = ", ".join(f'"{c}"' for c in cols)
        buf = io.StringIO()
        ocur.copy_expert(f'COPY "{t}" ({colsql}) TO STDOUT', buf)
        buf.seek(0)
        ncur.copy_expert(f'COPY "{t}" ({colsql}) FROM STDIN', buf)
        print(f"  copied {t}")
    new.commit()
    print("Step 4/5: data copied. Resetting sequences...")

    # 4) Reset sequences backed by serial/identity columns.
    ocur.execute(
        "SELECT table_name, column_name FROM information_schema.columns "
        "WHERE table_schema='public' AND column_default LIKE 'nextval%%'"
    )
    for t, col in ocur.fetchall():
        seq_row = None
        ncur.execute("SELECT pg_get_serial_sequence(%s, %s)", (t, col))
        r = ncur.fetchone()
        if r and r[0]:
            seq_row = r[0]
        ncur.execute(f'SELECT MAX("{col}") FROM "{t}"')
        mx = ncur.fetchone()[0]
        if seq_row:
            if mx is None:
                ncur.execute("SELECT setval(%s, 1, false)", (seq_row,))
            else:
                ncur.execute("SELECT setval(%s, %s, true)", (seq_row, int(mx)))
    new.commit()

    if replica_ok:
        try:
            ncur.execute("SET session_replication_role = origin")
        except Exception:
            new.rollback()
    new.commit()

    # 5) Verify per-table row counts.
    print("Step 5/5: verifying row counts OLD vs NEW...")
    mismatches = []
    for t in tables:
        ocur.execute(f'SELECT COUNT(*) FROM "{t}"')
        oc = ocur.fetchone()[0]
        ncur.execute(f'SELECT COUNT(*) FROM "{t}"')
        nc = ncur.fetchone()[0]
        flag = "OK " if oc == nc else "MISMATCH"
        if oc != nc:
            mismatches.append((t, oc, nc))
        print(f"  [{flag}] {t}: old={oc} new={nc}")
    old.close(); new.close()

    if mismatches:
        print("\nMIGRATION FAILED verification for:", mismatches)
        print("Do NOT switch Render to Neon yet. The OLD database is untouched.")
        sys.exit(1)
    print("\nMIGRATION OK - all table counts match.")
    print("Next: set DATABASE_URL (Neon POOLED string) on the Render web service,")
    print("then verify the live app, and add the GitHub backup secrets. See docs/neon-migration.md")


if __name__ == "__main__":
    main()
