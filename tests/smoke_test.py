#!/usr/bin/env python3
"""Smoke test for the ReDry proposal server.

Runs with NO DATABASE_URL and NO TEAM_PASSWORD set, so every DB call
no-ops and auth is bypassed. The point is to catch deploy-breakers
before they reach Render: import errors, missing dependencies, broken
route registration, obviously-wrong status codes. It does NOT exercise
Postgres, Stripe, or SendGrid.

Run: python tests/smoke_test.py   (exits non-zero on first failure)
"""
import os
import sys

# Make sure the app boots in its "no external services" mode.
os.environ.pop("DATABASE_URL", None)
os.environ.pop("TEAM_PASSWORD", None)

# Import from the repo root regardless of where pytest/CI invokes us.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

failures = []

def check(name, cond, detail=""):
    status = "PASS" if cond else "FAIL"
    print(f"[{status}] {name}" + (f" -- {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)

# 1. Import must succeed (catches syntax errors, missing deps, bad
#    module-level code). init_db() and the startup backfills run here;
#    they must no-op cleanly without a database.
import server  # noqa: E402

client = server.app.test_client()

# 2. Health endpoint
r = client.get("/health")
check("GET /health -> 200", r.status_code == 200, f"got {r.status_code}")
check("GET /health body", r.get_json() == {"status": "ok"}, f"got {r.data!r}")

# 3. SPA index served at root
r = client.get("/")
check("GET / -> 200", r.status_code == 200, f"got {r.status_code}")

# 4. Auth check endpoint responds (auth disabled when TEAM_PASSWORD unset)
r = client.get("/api/auth/check")
check("GET /api/auth/check -> 200", r.status_code == 200, f"got {r.status_code}")

# 5. Invalid proposal id is rejected by validate_pid
r = client.get("/api/proposal/NOT-A-VALID-ID")
check("GET /api/proposal/<bad> -> 400", r.status_code == 400, f"got {r.status_code}")

# 6. Well-formed but unknown id returns 404 (no DB, load returns None)
r = client.get("/api/proposal/abcdef123456")
check("GET /api/proposal/<unknown> -> 404", r.status_code == 404, f"got {r.status_code}")

# 7. Admin diagnostics reachable (auth bypassed) and reports no DB configured
r = client.get("/api/admin/diagnostics")
check("GET /api/admin/diagnostics -> 200", r.status_code == 200, f"got {r.status_code}")
if r.status_code == 200:
    d = r.get_json()
    check("diagnostics reports databaseConfigured == False",
          d.get("databaseConfigured") is False, f"got {d.get('databaseConfigured')}")
    for key in ("schemaOk", "totalProposals", "rowsWithErrorKey", "recent"):
        check(f"diagnostics has '{key}'", key in d, f"missing {key}")

# 8. Admin page renders HTML
r = client.get("/admin")
check("GET /admin -> 200", r.status_code == 200, f"got {r.status_code}")
check("GET /admin is HTML", b"<html" in r.data.lower(), "no <html> in body")

# 9. Tax-rate helper responds for a known state
r = client.get("/api/tax-rate?state=TX")
check("GET /api/tax-rate?state=TX -> 200", r.status_code == 200, f"got {r.status_code}")

# 10. Whitelist sanitizer keeps allowed form keys and drops everything else.
sample = {
    "clientCompany": "Acme",
    "projectName": "Crockett",
    "leaseType": "performance",
    "wetSF": "11600",
    "_proposalId": "abcdef123456",
    # Junk that must be dropped:
    "error": "Not found",
    "foo": "bar",
    "_baseUrl": "https://evil.example.com",
    "_createdAt": "1970-01-01",
}
server._sanitize_incoming_config(sample)
check("sanitize keeps clientCompany", sample.get("clientCompany") == "Acme")
check("sanitize keeps _proposalId", sample.get("_proposalId") == "abcdef123456")
check("sanitize drops error", "error" not in sample)
check("sanitize drops arbitrary foo", "foo" not in sample)
check("sanitize drops client-sent _baseUrl", "_baseUrl" not in sample)
check("sanitize drops client-sent _createdAt", "_createdAt" not in sample)
check("sanitize tolerates non-dict input", server._sanitize_incoming_config(None) is None)

# 11. proposal_value: the revenue lens for analytics. Every assertion below
#     pins a behavior that, if wrong, would silently mis-report the pipeline.
check("value perf strings",
      server.proposal_value({"wetSF":"11600","ratePSF":"2.00","scanCost":"4500","numScans":"4"}) == 41200.0)
check("value perf waived scans drop to base only",
      server.proposal_value({"wetSF":"1000","ratePSF":"2","scanCost":"4500","numScans":"4","waiveScans":True}) == 2000.0)
check("value fixed (leaseTerm is NOT multiplied)",
      server.proposal_value({"leaseType":"fixed","numVents":"5","ventRate":"1000","leaseTerm":"12","installFee":"500"}) == 5500.0)
check("value hidePricing is 0",
      server.proposal_value({"wetSF":"1000","ratePSF":"2","hidePricing":True}) == 0.0)
check("value empty config is 0", server.proposal_value({}) == 0.0)
check("value non-dict is 0", server.proposal_value(None) == 0.0)
check("value garbage strings tolerated",
      server.proposal_value({"wetSF":"abc","ratePSF":None,"scanCost":"","numScans":"x"}) == 0.0)

# 12. Analytics endpoint degrades to a shaped empty when DB is unavailable.
r = client.get("/api/analytics")
check("GET /api/analytics -> 200", r.status_code == 200, f"got {r.status_code}")
if r.status_code == 200:
    a = r.get_json() or {}
    for key in ("pipeline", "funnel", "staleBids", "monthly", "periods", "timezone", "generatedAt"):
        check(f"analytics has '{key}'", key in a, f"missing {key}")
    check("analytics ok=False when no DB", a.get("ok") is False, f"got {a.get('ok')}")
    check("analytics periods is a list", isinstance(a.get("periods"), list))

# 13. Dashboard endpoint shape (engagement fields don't break the no-DB path).
r = client.get("/api/dashboard")
check("GET /api/dashboard -> 200", r.status_code == 200, f"got {r.status_code}")
if r.status_code == 200:
    d = r.get_json() or {}
    for key in ("stats", "proposals", "signatures", "payments"):
        check(f"dashboard has '{key}'", key in d, f"missing {key}")
    check("dashboard proposals is a list", isinstance(d.get("proposals"), list))

# 14a. _period_windows: prev "same-elapsed" windows must NEVER spill into the
#      current period (double counting). Mar 30 is the canonical trap: Feb has
#      28 days, so Feb 1 + 29.6 elapsed days would reach into March.
from datetime import datetime as _dt, timezone as _tz
_btz = server._business_tz()
for probe in (_dt(2026, 3, 30, 15, 0, tzinfo=_btz),    # Feb shorter than elapsed
              _dt(2026, 5, 31, 23, 0, tzinfo=_btz),    # Apr shorter than May
              _dt(2026, 9, 30, 18, 0, tzinfo=_btz),    # Q3 (92d) vs Q2 (91d)
              _dt(2024, 12, 31, 23, 0, tzinfo=_btz)):  # leap-year YTD
    for key, label, start, end, ps, pe in server._period_windows(probe):
        if ps is None:
            continue
        check(f"window '{key}' prev does not overlap current ({probe.date()})",
              pe <= start, f"prev_end={pe} > start={start}")
        check(f"window '{key}' prev is non-empty ({probe.date()})",
              ps < pe, f"prev_start={ps} >= prev_end={pe}")

# 14b. Stale bids: filter is on LAST ACTIVITY, not send date.
_now = _dt(2026, 6, 10, 12, 0, tzinfo=_tz.utc)
def _row(pid, status, sent_days_ago):
    from datetime import timedelta as _td
    return {"id": pid, "status": status, "config": {},
            "project_name": pid, "client_company": "",
            "sent_at": _now - _td(days=sent_days_ago), "created_at": _now - _td(days=sent_days_ago)}
from datetime import timedelta as _td
_rows = [
    _row("oldnoview", "sent", 30),                 # stale: 30d, never engaged
    _row("oldviewedyday", "viewed", 30),           # NOT stale: viewed yesterday
    _row("freshsent", "sent", 2),                  # NOT stale: only 2d old
    _row("signedone", "signed", 40),               # excluded: already signed
]
_engagement = {"oldviewedyday": _now - _td(days=1)}
_stale = server._compute_stale_bids(_rows, _engagement, 10, _now)
_ids = [s["id"] for s in _stale]
check("stale includes never-engaged old bid", _ids == ["oldnoview"], f"got {_ids}")
check("stale daysStale measured from last activity", _stale[0]["daysStale"] == 30, f"got {_stale[0]['daysStale']}")

# 14c. _request_is_admin is False when auth is disabled (otherwise no view
#      would ever be logged on no-password deployments).
with server.app.test_request_context("/api/proposal/abc123abc123"):
    check("_request_is_admin False without TEAM_PASSWORD", server._request_is_admin() is False)

# 14d. Warranty page: public, served by the SPA catch-all, no auth, no DB.
r = client.get("/warranty")
check("GET /warranty -> 200", r.status_code == 200, f"got {r.status_code}")
check("GET /warranty is the SPA shell", b"<html" in r.data.lower(), "no <html> in body")
# The warranty text ships inside the SPA bundle, so assert the agreement is
# actually present -- a silently-empty legal page would be worse than a 404.
check("warranty text present in bundle",
      b"Limited Material Warranty Agreement" in r.data, "warranty heading missing")
check("warranty sections present in bundle",
      b"Waiver of Jury Trial" in r.data and b"Limitation of Liability" in r.data,
      "warranty clauses missing")

# 14e. Signing captures payment preference + warranty assent. Validate the
#      server-side normalization directly (no DB needed for the accept path's
#      guard logic -- a junk paymentMethod must not reach the record).
check("warranty version is exposed to the SPA",
      b"WARRANTY_VERSION" in r.data, "WARRANTY_VERSION missing from bundle")

# 15. Roof MRI scan: pricing tiers, per-address sum, and override behavior.
check("mri tier under 100k", server.mri_baseline_price(58000) == 4000.0)
check("mri tier boundary at 100k is the 6k tier", server.mri_baseline_price(100000) == 6000.0)
check("mri tier 200k inclusive", server.mri_baseline_price(200000) == 6000.0)
check("mri over 200k is custom (0 baseline)", server.mri_baseline_price(200001) == 0.0)
check("mri garbage sf is 0", server.mri_baseline_price("abc") == 0.0)
_mri = {"leaseType": "roofmri", "scanAddresses": [
    {"address": "A", "sf": "58000", "price": ""},
    {"address": "B", "sf": "145000", "price": ""},
    {"address": "C", "sf": "240000", "price": "9500"}]}
check("mri per-address sum with override", server.proposal_value(_mri) == 19500.0,
      f"got {server.proposal_value(_mri)}")
check("mri totalSF sums", server.mri_totals(_mri)["totalSF"] == 443000.0)
check("mri empty is 0", server.proposal_value({"leaseType": "roofmri"}) == 0.0)
check("mri hidePricing is 0",
      server.proposal_value({"leaseType": "roofmri", "hidePricing": True,
                             "scanAddresses": [{"sf": "58000"}]}) == 0.0)
check("mri garbage row tolerated",
      server.proposal_value({"leaseType": "roofmri",
                             "scanAddresses": [{"sf": "x", "price": "y"}, "notadict"]}) == 0.0)

# 16. Roof MRI config keys survive the whitelist (silently dropped = invisible bug).
_cfg = {"leaseType": "roofmri", "scanAddresses": [{"address": "A", "sf": "1"}],
        "roofAccess": "redry", "knownHazards": "skylights", "siteContactName": "Carlos",
        "siteContactPhone": "555", "accessNotes": "gate 1234", "includeRedryBid": True,
        "reportDays": "5", "bogusKey": "drop me"}
server._sanitize_incoming_config(_cfg)
for k in ("scanAddresses", "roofAccess", "knownHazards", "siteContactName",
          "siteContactPhone", "accessNotes", "includeRedryBid", "reportDays"):
    check(f"sanitize keeps '{k}'", k in _cfg, f"{k} was dropped")
check("sanitize drops bogus roofmri sibling", "bogusKey" not in _cfg)
check("scanAddresses rows survive intact", _cfg["scanAddresses"][0]["sf"] == "1")

# 17. The Roof MRI PDF generators import and produce a PDF with no DB.
_pdf = server.generate_mri_proposal_pdf(_mri)
check("mri proposal pdf generated", _pdf[:4] == b"%PDF" and len(_pdf) > 2000, f"got {len(_pdf)} bytes")
_cpdf = server.generate_mri_client_pdf(_mri)
check("mri client pdf generated", _cpdf[:4] == b"%PDF" and len(_cpdf) > 2000)

# 18. SPA carries the Roof MRI path and the approved wording. A babel syntax
#     error would blank the whole app, so assert on rendered bundle content.
_r = client.get("/")
check("SPA has Roof MRI Scan option", b"Roof MRI Scan" in _r.data)
check("SPA uses non-destructive wording", b"non-destructive" in _r.data)
check("SPA uses minimally invasive wording", b"minimally invasive" in _r.data)
check("SPA never claims non-invasive", b"non-invasive" not in _r.data,
      "the word 'non-invasive' is not defensible -- pin probes penetrate the membrane")
check("SPA never claims no penetrations", b"no penetrations" not in _r.data.lower())
check("SPA links the example report", b"example-report-college-gravel-bur" in _r.data)
check("SPA does not link discover.roof-mri.com", b"discover.roof-mri.com" not in _r.data,
      "owner asked for this link to be removed -- it names another client's project")
check("SPA states the 72-hour turnaround", b"within 72 hours of scan completion" in _r.data)
check("PHD expands to Physical, not Precise",
      b"Precise Hydrology Detection" not in _r.data)
import proposal_generator as _pg
_src = open(_pg.__file__, encoding="utf-8").read()
check("PDF generator uses Physical Hydrology Detection",
      "Precise Hydrology Detection" not in _src and "Physical Hydrology Detection" in _src)
check("PDF terms carry the 72-hour commitment",
      any("72 hours" in body for _h, body in _pg.MRI_TERMS))
_ct = dict(_pg.mri_terms_for({"mriTermsPreset": "contractor"}))
check("Contractor terms carry 50/50 payment", "Fifty percent (50%) of the Scan Fee" in _ct.get("Payment", ""))
check("Contractor terms carry indemnity", "indemnify, defend, and hold harmless" in _ct.get("Indemnification", ""))
check("Contractor terms carry $250/hr after 3 hrs",
      "three (3) hours" in _ct.get("Post-Inspection and Reporting Work", "")
      and "$250 per hour" in _ct.get("Post-Inspection and Reporting Work", ""))
check("Default terms unchanged without a preset", _pg.mri_terms_for({}) is _pg.MRI_TERMS)
check("Terms preset and scope notes survive sanitize",
      {"mriTermsPreset", "scopeNotes"} <= set(server._sanitize_incoming_config(
          {"mriTermsPreset": "contractor", "scopeNotes": "x"})))
check("SPA mirrors contractor terms", b"MRI_TERMS_CONTRACTOR" in _r.data)
check("Roof MRI applies no sales tax",
      server.mri_totals({"scanAddresses": [{"sf": "58000"}], "taxRate": "0.0625"})["subtotal"] == 4000.0,
      "scan fees are a service -- owner confirmed no tax")

# 19. Overview share link: the redaction is the security boundary. Every
#     assertion below is a leak that would reach a third party if it broke.
_leaky = {
    "leaseType": "performance", "projectName": "Crockett", "clientCompany": "Tebben",
    "projectAddress": "5601 Menchaca Rd", "projectCity": "Austin", "wetSF": "11600",
    # None of the following may ever cross the overview boundary:
    "ratePSF": "2.00", "scanCost": "4500", "taxRate": "0.0625", "ventRate": "1000",
    "installFee": "500", "showOption1": True, "customOptionLabel": "Net 30",
    "customOptionAdj": "-3", "customOptionPayments": [{"pct": "100"}],
    "clientContact": "Justin Boren", "clientTitle": "Estimator",
    "clientPhone": "512-555-0100", "clientEmail": "gc@example.com",
    "_proposalId": "abcdef123456", "_ventMapFilename": "x.png", "hidePricing": False,
}
_pub = server.overview_public_config(_leaky)
check("overview keeps projectName", _pub.get("projectName") == "Crockett")
check("overview keeps wetSF (scope, not price)", _pub.get("wetSF") == "11600")
check("overview keeps clientCompany", _pub.get("clientCompany") == "Tebben")
for _k in ("ratePSF", "scanCost", "taxRate", "ventRate", "installFee", "showOption1",
           "customOptionLabel", "customOptionAdj", "customOptionPayments"):
    check(f"overview redacts pricing key '{_k}'", _k not in _pub, "PRICING LEAK")
for _k in ("clientContact", "clientTitle", "clientPhone", "clientEmail"):
    check(f"overview redacts contact PII '{_k}'", _k not in _pub, "PII LEAK")
check("overview redacts _proposalId",
      "_proposalId" not in _pub,
      "would let a building owner walk to the priced /proposal/<id> page")
check("overview reports hasVentMap", _pub.get("hasVentMap") is True)

# Roof MRI: per-address prices live INSIDE a list, which a top-level
# whitelist cannot see. This is the easiest leak to reintroduce.
_mri_leaky = {"leaseType": "roofmri", "projectName": "Portfolio", "scanAddresses": [
    {"address": "A", "city": "Austin", "state": "TX", "zip": "78745",
     "sf": "58000", "price": "9500"}]}
_mpub = server.overview_public_config(_mri_leaky)
check("overview keeps scan address + SF", _mpub["scanAddresses"][0]["sf"] == "58000")
check("overview strips per-address price",
      "price" not in _mpub["scanAddresses"][0], "NESTED PRICING LEAK")
check("overview tolerates non-dict config", server.overview_public_config(None) == {})

# 20. Overview endpoints reject malformed tokens and 404 unknown ones.
r = client.get("/api/overview/short")
check("GET /api/overview/<malformed> -> 400", r.status_code == 400, f"got {r.status_code}")
r = client.get("/api/overview/" + "a" * 32)
check("GET /api/overview/<unknown> -> 404", r.status_code == 404, f"got {r.status_code}")
r = client.get("/api/overview/" + "a" * 32 + "/pdf")
check("GET /api/overview/<unknown>/pdf -> 404", r.status_code == 404, f"got {r.status_code}")
r = client.get("/overview/" + "a" * 32)
check("GET /overview/<token> serves the SPA", r.status_code == 200, f"got {r.status_code}")
r = client.get("/api/proposal/abcdef123456/share-token")
check("share-token for unknown pid -> 404", r.status_code == 404, f"got {r.status_code}")

# 21. The overview page ships in the bundle and stays read-only.
_r = client.get("/")
check("SPA carries the overview view", b"OverviewView" in _r.data)
check("overview page has a contact CTA", b"Questions about this project?" in _r.data)
check("builders expose the no-pricing link", b"Overview link" in _r.data)

# 22. Every link we hand a client must be https. Render terminates TLS at its
#     edge and forwards plain HTTP, so an unguarded request.host_url reports
#     http:// and the proposal link a client clicks gets an "insecure" browser
#     interstitial and trips corporate mail filters. Regression-guard it.
def _origin(**kw):
    with server.app.test_request_context("/", **kw):
        return server.public_base_url()

check("render origin is https when the proxy header is present",
      _origin(base_url="http://redry-proposal-app.onrender.com",
              headers={"X-Forwarded-Proto": "https"}).startswith("https://"))
check("render origin is https even without the proxy header",
      _origin(base_url="http://redry-proposal-app.onrender.com").startswith("https://"),
      "a public host must never yield an http:// link")
check("custom domain is upgraded to https",
      _origin(base_url="http://proposals.re-dry.com") == "https://proposals.re-dry.com")
check("an https request stays https",
      _origin(base_url="https://redry-proposal-app.onrender.com") == "https://redry-proposal-app.onrender.com")
check("localhost keeps http so dev still works",
      _origin(base_url="http://127.0.0.1:5000") == "http://127.0.0.1:5000")
check("localhost by name keeps http",
      _origin(base_url="http://localhost:8080") == "http://localhost:8080")
check("no raw host_url survives outside the helper",
      open(server.__file__, encoding="utf-8").read().count('request.host_url.rstrip("/")') == 1,
      "a new call site would reintroduce http:// links")

# 23. Baseline security headers on every response.
_r = client.get("/")
check("nosniff header present", _r.headers.get("X-Content-Type-Options") == "nosniff")
check("frame options present", _r.headers.get("X-Frame-Options") == "SAMEORIGIN")
check("referrer policy present", _r.headers.get("Referrer-Policy") == "strict-origin-when-cross-origin")
check("HSTS not sent over plain http (dev safety)",
      _r.headers.get("Strict-Transport-Security") is None)
_rs = client.get("/", base_url="https://redry-proposal-app.onrender.com")
check("HSTS sent over https",
      "max-age=31536000" in (_rs.headers.get("Strict-Transport-Security") or ""),
      "HSTS is what stops an emailed http:// link from ever leaving the browser insecure")

# 24. "Invoice sent separately": the client must still SIGN, but must not be
#     forced to pick a payment option or a payment method.
_inv = {"leaseType": "performance", "clientCompany": "Acme", "projectName": "P",
        "wetSF": "1000", "ratePSF": "2", "invoiceSeparately": True}
server._sanitize_incoming_config(_inv)
check("invoiceSeparately survives the config whitelist", _inv.get("invoiceSeparately") is True,
      "would be silently dropped and the toggle would do nothing")
check("invoiceSeparately does not change the bid value",
      server.proposal_value(_inv) == 2000.0, "pricing is unaffected; only collection changes")
_r = client.get("/")
check("builders expose the invoice-separately toggle", b"Invoice sent separately" in _r.data)
check("signing gate accounts for invoiceSeparately",
      b"!form.invoiceSeparately && selectedOption===null" in _r.data,
      "the 'select an option to continue' block must not fire in this mode")
check("signature is still required in this mode",
      _r.data.count(b"!sigName||!sigDate||!termsOk") >= 3,
      "every client view must still require name, date and terms")

# 14. Events endpoint: malformed id rejected, well-formed unknown returns []
r = client.get("/api/proposal/NOT-A-VALID-ID/events")
check("GET /api/proposal/<bad>/events -> 400", r.status_code == 400, f"got {r.status_code}")
r = client.get("/api/proposal/abcdef123456/events")
check("GET /api/proposal/<unknown>/events -> 200", r.status_code == 200, f"got {r.status_code}")
if r.status_code == 200:
    check("events without DB is empty list", r.get_json() == [], f"got {r.data!r}")

print()
if failures:
    print(f"{len(failures)} smoke check(s) FAILED: {', '.join(failures)}")
    sys.exit(1)
print("All smoke checks passed.")
