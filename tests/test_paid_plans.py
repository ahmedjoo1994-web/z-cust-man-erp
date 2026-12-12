"""Paid plans in the platform panel (isolated): catalog exposure to owner
only, tier assignment + custom user limit, limits enforced on item/user
creation, owner+main-company exemption, non-owner cannot assign, invalid
tier rejected, /auth/me carries tier info."""
import os
import pathlib
import shutil
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
fails = []

def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + ((" | " + str(extra)[:500]) if extra else ""))
    if not cond: fails.append(name)

tmp = pathlib.Path(tempfile.mkdtemp(prefix="TEST_plans_"))
(tmp / "frontend").mkdir(parents=True)
for name in ("app.py", "document_reversal.py", "financial_statements.py", "accounting_cycle.py", "hotels.py"):
    shutil.copy(ROOT / name, tmp / name)
shutil.copy(ROOT / "frontend" / "index.html", tmp / "frontend" / "index.html")
os.chdir(tmp); sys.path.insert(0, str(tmp))
import app as m  # noqa

c = m.app.test_client()
def login(u, p="admin123"):
    r = c.post("/api/auth/login", json={"username": u, "password": p})
    return r.status_code, r.get_json() or {}
s0, d0 = login("admin"); H = {"Authorization": "Bearer " + d0["token"]}

def api(method, path, payload=None, headers=None):
    r = getattr(c, method)(path, json=payload, headers=headers or H)
    return r.status_code, r.get_json() or {}

# Tenant company (trial tier by default)
r = c.post("/api/auth/register-public", json={"username": "plantenant", "password": "secret123",
             "full_name_ar": "مالك خطة", "company_name": "TEST-PLAN-CO", "email": "plan@test.com", "country_code": "SA"})
reg = r.get_json() or {}
TH = {"Authorization": "Bearer " + str(reg.get("token"))}
tc_id = reg.get("company_id")
check("tenant registered (trial)", reg.get("success") and reg.get("plan") == "trial", reg)
s, me = api("get", "/api/auth/me", headers=TH)
sub = ((me.get("user") or {}).get("subscription") or {})
check("me carries trial tier info", (sub.get("plan_tier_info") or {}).get("tier") == "trial", sub.get("plan_tier_info"))

# Catalog visible to platform owner only
s, plats = api("get", "/api/platform/companies")
cat = plats.get("plan_catalog") or []
tiers = [x.get("tier") for x in cat]
check("catalog has 4 tiers with prices", s == 200 and tiers == ["trial", "basic", "pro", "business"]
      and any(x.get("monthly_price") == 199 for x in cat), (s, tiers))
s, row = api("get", "/api/platform/companies")
trow = next((x for x in (row.get("companies") or []) if x.get("id") == tc_id), {})
check("tenant row shows trial tier", trow.get("plan_tier") == "trial", trow.get("plan_tier"))
r = c.get("/api/platform/companies", headers=TH)
check("non-owner catalog 403", r.status_code == 403, r.status_code)

# Assign basic with custom user limit 1 (tenant already has 1 user)
s, bad = api("put", f"/api/platform/companies/{tc_id}/subscription", {"action": "set_plan_tier", "plan_tier": "gold"})
check("invalid tier rejected", s == 400 and bad.get("success") is False, (s, bad))
s, asg = api("put", f"/api/platform/companies/{tc_id}/subscription",
             {"action": "set_plan_tier", "plan_tier": "basic", "custom_user_limit": 1})
check("assign basic+custom limit1", s == 200 and asg.get("success") and (asg.get("plan") or {}).get("max_users") == 1, (s, asg))
s, me2 = api("get", "/api/auth/me", headers=TH)
check("me reflects basic tier", ((me2.get("user") or {}).get("subscription") or {}).get("plan_tier_info", {}).get("tier") == "basic",
      ((me2.get("user") or {}).get("subscription") or {}).get("plan_tier_info"))

# Limits enforced inside tenant: 2nd user blocked; items up to 500 fine (spot-check first)
s, u2 = api("post", "/api/auth/register", {"username": "plantenant2", "password": "secret123", "role": "accountant"}, headers=TH)
check("plan user-limit blocks 2nd user", s == 400 and u2.get("plan_limit") is True, (s, u2))
s, it1 = api("post", "/api/items", {"sku": "PLAN-IT-1", "name_ar": "صنف خطة", "type": "product", "uom": "piece", "current_cost": 10}, headers=TH)
check("item within basic limit accepted", s == 200 and it1.get("success"), (s, it1))

# Upgrade to pro with custom limit 3 -> user creation works again
s, asg2 = api("put", f"/api/platform/companies/{tc_id}/subscription",
              {"action": "set_plan_tier", "plan_tier": "pro", "custom_user_limit": 3})
s, u3 = api("post", "/api/auth/register", {"username": "plantenant2", "password": "secret123", "role": "accountant"}, headers=TH)
check("after upgrade user creation works", s == 200 and u3.get("success"), (s, u3))

# Non-owner cannot assign plans
s, no = api("put", f"/api/platform/companies/{tc_id}/subscription",
            {"action": "set_plan_tier", "plan_tier": "business"}, headers=TH)
check("non-owner assignment blocked", s in (403, 404) and no.get("success") is not True, (s, no))

# Main (owner) company exempt from limits
s, it2 = api("post", "/api/items", {"sku": "PLAN-OWNER-IT", "name_ar": "صنف مالك", "type": "product", "uom": "piece", "current_cost": 10})
check("owner company item creation unaffected", s == 200 and it2.get("success"), (s, it2))

print(f"\nTEST_DB: {tmp / 'erp_taklif.db'}")
if fails:
    print("FAILURES:", len(fails), fails); sys.exit(1)
print("ALL PAID PLANS TESTS PASSED")
