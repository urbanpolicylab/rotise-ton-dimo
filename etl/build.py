"""Υπολογίζει τους δείκτες του «Ρώτησε τον Δήμο σου» από το Open Data API του ΚΗΜΔΗΣ.

Τρέχει μία φορά την εβδομάδα (GitHub Actions). Γράφει μόνο συγκεντρωτικά στοιχεία
ανά δήμο: κανένα όνομα ή ΑΦΜ αναδόχου δεν φεύγει από τη μνήμη του script.

Οι δείκτες είναι περιγραφικοί ή ενδείξεις κινδύνου προς διερεύνηση. Δεν είναι ευρήματα
ελέγχου νομιμότητας. Πλήρεις ορισμοί: METHODOLOGY.md.

Χρήση: python build.py [--end YYYY-MM-DD] [--no-cache]
"""
import argparse, collections, datetime as dt, json, pathlib, re, statistics
from khmdhs import all_pages

ROOT = pathlib.Path(__file__).resolve().parent.parent
METHOD_VERSION = "0.9"
THRESHOLD = 30_000          # γενικό όριο απευθείας ανάθεσης, άρθρο 118 ν. 4412/2016 (χωρίς ΦΠΑ)
MAX_DIRECT = 60_000         # ανώτατο ειδικό όριο· πάνω από αυτό, η τιμή επισημαίνεται για έλεγχο
EXCLUDE_TITLE = ("ΠΡΟΓΡΑΜΜΑΤΙΚΗ ΣΥΜΒΑΣΗ", "ΠΡΟΓΡΑΜΜΑΤΙΚΗΣ ΣΥΜΒΑΣΗΣ")
DIRECT, NEGOTIATED = "6", "12"
BAND_LO, BAND_HI = 28_000, 30_000   # κλειστό διάστημα: 28.000 ≤ αξία ≤ 30.000
REPEAT_MIN = 3              # ίδιος ανάδοχος, ίδια ομάδα CPV, ≥3 αναθέσεις στο 12μηνο
UNKNOWN = "?"
FIVE_DAYS = 5          # άρθρο 120 παρ. 3 στοιχ. α ν. 4412/2016: η πρόσκληση αναρτάται τουλάχιστον 5 ημέρες πριν από την κοινοποίηση της απόφασης ανάθεσης (προμήθειες και υπηρεσίες άνω των 2.500 €)
FIVE_DAY_MIN = 2_500
WORKS = "Έργα"
BOOK2 = {"6", "7"}      # legalContext του ΚΗΜΔΗΣ: ν. 4412/2016 Βιβλίο ΙΙ (άνω/κάτω των ορίων)
is_book2 = lambda c: (c.get("legalContext") or {}).get("key") in BOOK2

def workdays_between(a, b):
    """Εργάσιμες ημέρες από την επόμενη της a έως και την b (χωρίς Σάββατα και Κυριακές· οι αργίες δεν αφαιρούνται)."""
    n, d = 0, a
    while d < b:
        d += dt.timedelta(days=1)
        if d.weekday() < 5: n += 1
    return n
# Όριο 60.000 €: έργα (άρθρο 118) και υπηρεσίες των άρθρων 107–110 / 318–321, Παράρτημα XIV της Οδηγίας 2014/24/ΕΕ.
# Κωδικοί CPV χωρίς ψηφίο ελέγχου. Δύο λάθη του επίσημου κειμένου διορθώθηκαν: «794300000» → 79430000
# (υπηρεσίες διαχείρισης κρίσεων) και, στο ελληνικό κείμενο του νόμου, «9813000» → 98130000 (όπως στο EUR-Lex).
ANNEX_XIV_CODES = {75200000, 75231200, 75231240, 79611000, 79622000, 79624000, 79625000, 98133100, 98133000, 98200000,
    98500000, 85321000, 85322000, 75000000, 75121000, 75122000, 75124000, 79950000, 79951000, 79952000, 79952100,
    79953000, 79954000, 79955000, 79956000, 75300000, 75310000, 75311000, 75312000, 75313000, 75313100, 75314000,
    75320000, 75330000, 75340000, 98000000, 98120000, 98132000, 98133110, 98130000, 98131000, 55520000, 55522000,
    55523000, 55524000, 55510000, 55511000, 55512000, 55523100, 75231100, 75123000, 79430000, 98113100, 79722000,
    79723000, 98900000, 98910000, 64000000, 64100000, 64110000, 64111000, 64112000, 64113000, 64114000, 64115000,
    64116000, 64122000, 50116510, 71550000}
ANNEX_XIV_RANGES = [(85000000, 85323000), (98513000, 98514000), (79995000, 79995200), (80000000, 80660000),
    (92000000, 92700000), (55100000, 55410000), (55521000, 55521200), (79100000, 79140000), (75100000, 75120000),
    (75125000, 75131000), (75200000, 75231000), (75231210, 75231230), (75240000, 75252000), (79700000, 79721000)]
org = lambda c: (c.get("organization") or {}).get("key") or UNKNOWN
raw = lambda c: float(c.get("totalCostWithoutVAT") or 0)
proc = lambda c: (c.get("procedureType") or {}).get("key")

def months_back(end, n=12):
    """Πρώτη ημέρα του μήνα που απέχει n-1 μήνες από τον μήνα του end (12 πλήρεις μήνες)."""
    y, m = end.year, end.month - (n - 1)
    while m <= 0:
        m += 12; y -= 1
    return dt.date(y, m, 1)

def windows(start, end, days=90):
    a = start
    while a <= end:
        b = min(a + dt.timedelta(days=days - 1), end)
        yield a.isoformat(), b.isoformat()
        a = b + dt.timedelta(days=1)

def contractor(c):
    m = ((c.get("contractingDataDetails") or {}).get("contractingMembersDataList") or [])
    ids = sorted((x.get("vatNumber") or x.get("name") or "").strip() for x in m)
    ids = [i for i in ids if i]
    return "|".join(ids) or UNKNOWN

def cpvs(c):
    return [cpv["key"] for o in (c.get("objectDetailsList") or []) for cpv in (o.get("cpvs") or []) if cpv.get("key")]

def in_annex_xiv(code8):
    try: k = int(code8[:8])
    except (TypeError, ValueError): return False
    return k in ANNEX_XIV_CODES or any(a <= k <= b for a, b in ANNEX_XIV_RANGES)

def limit_of(c):
    """Όριο απευθείας ανάθεσης της υπόθεσης: 60.000 € για έργα και υπηρεσίες του Παραρτήματος XIV, αλλιώς 30.000 €."""
    if (c.get("contractType") or {}).get("value") == WORKS or in_annex_xiv(cpv_prefix(c, 8)):
        return MAX_DIRECT
    return THRESHOLD

def cpv_prefix(c, n):
    """Το CPV της μεγαλύτερης σε αξία γραμμής του αντικειμένου, κομμένο στα n ψηφία."""
    best, best_v = None, -1.0
    for o in c.get("objectDetailsList") or []:
        keys = [x["key"] for x in (o.get("cpvs") or []) if x.get("key")]
        v = float(o.get("costWithoutVAT") or 0)
        if keys and v > best_v:
            best, best_v = keys[0], v
    return best[:n] if best else UNKNOWN

def dedupe(rows):
    seen, out = set(), []
    for i, c in enumerate(rows):
        key = c.get("referenceNumber") or f"__χωρίς_ΑΔΑΜ_{i}"
        if key not in seen:
            seen.add(key); out.append(c)
    return out

def cases(contracts, awards):
    """Υποθέσεις προμήθειας: αρχικές συμβάσεις + αναθέσεις χωρίς σύνδεση με σύμβαση.
    Εξαιρούνται ακυρωμένες, τροποποιήσεις και προγραμματικές συμβάσεις."""
    title_ok = lambda c: not any(x in (c.get("title") or "").upper() for x in EXCLUDE_TITLE)
    out = [c for c in contracts if not c.get("cancelled") and not c.get("prevReferenceNo") and title_ok(c)]
    linked = set()
    for c in contracts:
        if c.get("auctionRefNo"): linked.add(c["auctionRefNo"])
        for o in c.get("objectDetailsList") or []:
            if o.get("requestRefNo", "") and "AWRD" in o["requestRefNo"]: linked.add(o["requestRefNo"])
    out += [a for a in awards if not a.get("cancelled") and not a.get("contractRefNo")
            and not a.get("amendsAuctionRefNo") and a.get("referenceNumber") not in linked and title_ok(a)]
    mods = sum(1 for c in contracts if not c.get("cancelled") and c.get("prevReferenceNo"))
    return out, mods

def indicators(orig, mods):
    raw = lambda c: float(c.get("totalCostWithoutVAT") or 0)
    proc = lambda c: (c.get("procedureType") or {}).get("key")
    year = lambda c: (c.get("submissionDate") or "")[:4]
    pct = lambda a, b: round(100 * a / b, 1) if b else None

    direct = [c for c in orig if proc(c) == DIRECT]
    nego = [c for c in orig if proc(c) == NEGOTIATED]
    flagged = [c for c in direct if raw(c) > MAX_DIRECT]
    fl = {id(c) for c in flagged}
    val = lambda c: 0.0 if id(c) in fl else raw(c)          # κύρια σειρά: χωρίς τις επισημασμένες τιμές

    n_all, v_all = len(orig), sum(map(val, orig))
    n_d, v_d = len(direct), sum(map(val, direct))
    v_all_raw, v_d_raw = sum(map(raw, orig)), sum(map(raw, direct))   # ανάλυση ευαισθησίας

    d30 = [c for c in direct if limit_of(c) == THRESHOLD]      # η ζώνη κάτω από το όριο αφορά μόνο όσες έχουν όριο 30.000 €
    d60 = [c for c in direct if limit_of(c) == MAX_DIRECT]
    band = [c for c in d30 if BAND_LO <= val(c) <= BAND_HI]
    band60 = [c for c in d60 if 58_000 <= raw(c) <= MAX_DIRECT]
    # Σύγκριση με τη διπλανή ζώνη και κατανομή 20–40 χιλ. € (ανά 2.000 €· τα ακριβώς 30.000 € χωριστά)
    below = [c for c in d30 if 26_000 <= val(c) < 28_000]
    hist = [0] * 10; at_limit = 0
    for c in d30:
        v = val(c)
        if v == 30_000: at_limit += 1
        elif 20_000 <= v < 40_000: hist[int((v - 20_000) // 2_000)] += 1

    # Επαναλαμβανόμενος ανάδοχος: ίδιος ανάδοχος + ίδια ομάδα CPV (3 ψηφία), ≥3 αναθέσεις
    pairs = collections.defaultdict(list)
    for c in direct:
        if contractor(c) != UNKNOWN: pairs[(org(c), contractor(c), cpv_prefix(c, 3))].append(val(c))
    rep = {k: v for k, v in pairs.items() if len(v) >= REPEAT_MIN}

    # Σωρευτική αξία συναφών αναθέσεων προς διερεύνηση (OCP R055, προσαρμοσμένο):
    # (α) ίδιος ανάδοχος + ίδια κλάση CPV (4 ψηφία) + ίδιο έτος, ≥2 αναθέσεις, άθροισμα > 30.000
    # (β) οποιοσδήποτε ανάδοχος + ίδια κλάση CPV (4 ψηφία) + ίδιο έτος, ≥2 αναθέσεις, άθροισμα > 30.000
    same_firm, any_firm = collections.defaultdict(list), collections.defaultdict(list)
    # Από την έκδοση 0.9 το όριο είναι 60.000 € για έργα και υπηρεσίες του Παραρτήματος XIV (το όριο μπαίνει στο κλειδί).
    for c in direct:
        cls = cpv_prefix(c, 4)
        if cls == UNKNOWN: continue
        lim = limit_of(c)
        any_firm[(org(c), cls, year(c), lim)].append(val(c))
        if contractor(c) != UNKNOWN: same_firm[(org(c), contractor(c), cls, year(c), lim)].append(val(c))
    cum_same = {k: v for k, v in same_firm.items() if len(v) >= 2 and sum(v) > k[-1]}
    cum_any = {k: v for k, v in any_firm.items() if len(v) >= 2 and sum(v) > k[-1]}

    # Συγκέντρωση: μόνο αναθέσεις με γνωστό ανάδοχο
    by_firm = collections.Counter()
    for c in direct:
        if contractor(c) != UNKNOWN: by_firm[contractor(c)] += val(c)
    v_known = sum(by_firm.values())
    top5 = sum(v for _, v in by_firm.most_common(5))
    hhi = round(sum((100 * v / v_known) ** 2 for v in by_firm.values())) if v_known else None
    unknown_n = sum(1 for c in direct if contractor(c) == UNKNOWN)

    # Πράσινες προμήθειες (πεδίο greenContracts του ΚΗΜΔΗΣ, ανά γραμμή αντικειμένου)
    # 1 = δεν εμπίπτει στο ΕΣΔ ΠΔΣ, 2 = εμπίπτει και υιοθετήθηκαν κριτήρια, 3 = εμπίπτει χωρίς κριτήρια
    def green(c):
        ks = {str((o.get("greenContracts") or {}).get("key")) for o in c.get("objectDetailsList") or []}
        return "3" if "3" in ks else ("2" if "2" in ks else ("1" if "1" in ks else None))
    g = [green(c) for c in orig]
    g_in = [x for x in g if x in ("2", "3")]
    g_in_value = sum(raw(c) for c, x in zip(orig, g) if x in ("2", "3"))
    g_ok_value = sum(raw(c) for c, x in zip(orig, g) if x == "2")
    # Τροποποιήσεις, ένας προσφέρων, πληρότητα, χρόνος καταχώρισης
    signed = [c for c in orig if "contractSignedDate" in c]
    nond = [c for c in orig if proc(c) != DIRECT]
    nond_b = [c for c in nond if c.get("bidsSubmitted") is not None]
    single = sum(1 for c in nond_b if c.get("bidsSubmitted") == 1)
    # Πληρότητα: ποσοστό των πεδίων που θα έπρεπε να είναι συμπληρωμένα και είναι
    filled = needed = 0
    for c in orig:
        checks = [contractor(c) != UNKNOWN, cpv_prefix(c, 3) != UNKNOWN, raw(c) > 0]
        if "contractSignedDate" in c:
            ada = c.get("diavgeiaADA") or any((c.get("contractRelatedADA") or {}).values())
            checks += [bool(c.get("contractSignedDate")), bool(ada)]
            if proc(c) != DIRECT: checks.append(c.get("bidsSubmitted") is not None)
        filled += sum(checks); needed += len(checks)
    lags = []
    for c in signed:
        sd, sub = c.get("contractSignedDate"), (c.get("submissionDate") or "")[:10]
        try:
            d = (dt.date.fromisoformat(sub) - dt.date.fromisoformat(sd[:10])).days
            if d >= 0: lags.append(d)
        except (TypeError, ValueError):
            pass

    quarters = collections.defaultdict(lambda: [0, 0])
    for c in orig:
        d = (c.get("submissionDate") or "")[:7]
        if len(d) == 7:
            q = f"{d[:4]}-Q{(int(d[5:7]) - 1) // 3 + 1}"
            quarters[q][1] += 1
            if proc(c) == DIRECT: quarters[q][0] += 1

    return {
        "contracts": n_all, "value": round(v_all),
        "direct": n_d, "direct_value": round(v_d),
        "direct_share_count": pct(n_d, n_all), "direct_share_value": pct(v_d, v_all),
        "direct_share_value_incl_flagged": pct(v_d_raw, v_all_raw),
        "band_28_30": len(band), "band_share_of_direct": pct(len(band), len(d30)),
        "direct_limit30": len(d30), "direct_limit60": len(d60), "band_58_60": len(band60),
        "direct_book2": sum(1 for c in direct if is_book2(c)), "direct_book2_share": pct(sum(1 for c in direct if is_book2(c)), n_d),
        "band_26_28": len(below), "hist_20_40": hist, "at_30000": at_limit,
        "repeat_pairs": len(rep), "repeat_awards": sum(len(v) for v in rep.values()),
        "repeat_share_of_direct_value": pct(sum(sum(v) for v in rep.values()), v_d),
        "cum_same_pairs": len(cum_same), "cum_same_share_of_direct_value": pct(sum(sum(v) for v in cum_same.values()), v_d),
        "cum_any_groups": len(cum_any), "cum_any_share_of_direct_value": pct(sum(sum(v) for v in cum_any.values()), v_d),
        "top5_share_of_direct_value": pct(top5, v_known),
        "hhi_direct": hhi, "distinct_direct_contractors": len(by_firm), "unknown_contractor_awards": unknown_n,
        "open_procedures": sum(1 for c in orig if proc(c) == "1"), "restricted_procedures": sum(1 for c in orig if proc(c) == "2"),
        "open_value_share": pct(sum(val(c) for c in orig if proc(c) in ("1", "2")), v_all),
        "negotiated_no_notice": len(nego), "negotiated_value": round(sum(map(val, nego))),
        "modifications": mods,
        "modification_rate": pct(mods, len(signed)),
        "single_bidder_share": pct(single, len(nond_b)), "single_bidder_n": len(nond_b),
        "single_bidder_coverage": pct(len(nond_b), len(nond)),
        "data_completeness": pct(filled, needed),
        "reg_lag_median_days": statistics.median(lags) if lags else None,
        "reg_lag_over30_share": pct(sum(1 for d in lags if d > 30), len(lags)),
        "green_in_scope": len(g_in),
        "green_in_scope_share": pct(len(g_in), len(orig)),
        "green_adopted_share": pct(sum(1 for x in g_in if x == "2"), len(g_in)),
        "green_adopted_value_share": pct(g_ok_value, g_in_value),
        "green_field_coverage": pct(sum(1 for x in g if x is not None), len(orig)),
        "data_quality_flags": len(flagged), "flagged_value": round(sum(map(raw, flagged))),
        "by_quarter": {q: {"direct": a, "all": b} for q, (a, b) in sorted(quarters.items())},
    }

def summary(rows):
    n = sum(m["contracts"] for m in rows); nd = sum(m["direct"] for m in rows)
    v = sum(m["value"] for m in rows); vd = sum(m["direct_value"] for m in rows)
    med = lambda k, g=None: round(statistics.median([m[k] for m in rows if m[k] is not None and (g is None or m["group"] == g)] or [0]), 1)
    groups = sorted({m["group"] for m in rows})
    return {
        "municipalities": len(rows), "cases": n, "direct": nd, "value": v, "direct_value": vd,
        "pooled_direct_share_count": round(100 * nd / n, 1) if n else None,
        "pooled_direct_share_value": round(100 * vd / v, 1) if v else None,
        "median_direct_share_count": med("direct_share_count"),
        "median_direct_share_value": med("direct_share_value"),
        "by_group": {g: {"n": sum(1 for m in rows if m["group"] == g),
                         "median_direct_share_count": med("direct_share_count", g),
                         "median_direct_share_value": med("direct_share_value", g)} for g in groups},
    }

is_direct_invite = lambda n: ((n.get("typeOfProcedure") or {}).get("key") == DIRECT
                                and (n.get("noticeType") or {}).get("value") == "Πρόσκληση" and not n.get("cancelled"))

def five_day(orig, contracts, awards, notices):
    """Πενθήμερη προθεσμία (άρθρο 120 παρ. 3 στοιχ. α): από τη δημοσίευση της πρώτης πρόσκλησης στο ΚΗΜΔΗΣ
    ως τη δημοσίευση της ανάθεσης. Μετρά μόνο όπου ο δήμος συνέδεσε την ανάθεση με την πρόσκληση.
    Ημερομηνίες: καταχώριση στο ΚΗΜΔΗΣ (submissionDate). Η προθεσμία αρχίζει την επόμενη ημέρα,
    άρα ανάθεση έως και 5 ημέρες μετά την πρόσκληση μετρά ως «νωρίτερα από την προθεσμία»."""
    inv = {n["referenceNumber"]: n for n in notices if is_direct_invite(n) and n.get("referenceNumber")}
    awd = {a.get("referenceNumber"): a for a in awards}
    def notice_of(c):
        r = c.get("noticeRefNo") or c.get("noticeReferenceNumber")
        if r: return r
        refs = [c.get("auctionRefNo")] + [o.get("requestRefNo") for o in c.get("objectDetailsList") or []]
        for x in refs:
            if x and x in awd and awd[x].get("noticeRefNo"): return awd[x]["noticeRefNo"]
        return None
    # Μόνο προμήθειες και υπηρεσίες άνω των 2.500 € (όχι έργα), όπως ορίζει η διάταξη
    direct = [c for c in orig if proc(c) == DIRECT and (c.get("contractType") or {}).get("value") != WORKS and raw(c) > FIVE_DAY_MIN]
    # Βιβλίο Ι (άρθρο 120 παρ. 3 στοιχ. α): 5 ημέρες. Βιβλίο ΙΙ (άρθρο 330 παρ. 3 στοιχ. α): 5 εργάσιμες ημέρες.
    gaps, early = [], 0
    for c in direct:
        n = inv.get(notice_of(c))
        if not n: continue
        try:
            a = dt.date.fromisoformat((n.get("submissionDate") or "")[:10]); b = dt.date.fromisoformat((c.get("submissionDate") or "")[:10])
        except ValueError:
            continue
        gaps.append((b - a).days)
        if (workdays_between(a, b) if is_book2(c) else (b - a).days) <= FIVE_DAYS: early += 1
    pct = lambda a, b: round(100 * a / b, 1) if b else None
    return {"invites": len(inv), "five_day_linked": len(gaps), "five_day_link_share": pct(len(gaps), len(direct)),
            "five_day_early": early,
            "five_day_median": statistics.median(gaps) if gaps else None}

def open_invites(code, today):
    """Ανοιχτές προσκλήσεις απευθείας ανάθεσης: προθεσμία υποβολής από σήμερα και μετά.
    Μόνο δημόσια στοιχεία της πρόσκλησης του φορέα· κανένα στοιχείο αναδόχου."""
    rows = list(all_pages("notice", {"organizations": [code], "dateFrom": (today - dt.timedelta(days=60)).isoformat(), "dateTo": today.isoformat()}))
    out = []
    for n in dedupe(rows):
        dl = (n.get("finalSubmissionDate") or "")[:10]
        if not is_direct_invite(n) or not dl or dl < today.isoformat(): continue
        cpv = next((x.get("value") for o in n.get("objectDetails") or [] for x in (o.get("cpvs") or []) if x.get("value")), "")
        out.append({"ref": n.get("referenceNumber"), "title": (n.get("title") or "").strip()[:200],
                    "value": round(float(n.get("totalCostWithoutVAT") or 0)), "deadline": dl,
                    "published": (n.get("submissionDate") or "")[:10], "cpv": cpv[:80]})
    return sorted(out, key=lambda x: x["deadline"])

PREV_CACHE = ROOT / "etl" / ".cache" / "prev_contracts.json"
def prev_contracts(refs):
    """Αρχικές συμβάσεις που τροποποιήθηκαν, όταν είναι πριν από την περίοδο. Ανακτώνται μία φορά και φυλάσσονται."""
    cache = json.loads(PREV_CACHE.read_text(encoding="utf-8")) if PREV_CACHE.exists() else {}
    from khmdhs import post
    for r in sorted(set(refs) - set(cache)):
        try:
            j = post("contract", {"referenceNumber": r}, 0, tries=4)
            hit = [x for x in (j.get("content") or []) if x.get("referenceNumber") == r]
            cache[r] = {"value": raw(hit[0]), "type": (hit[0].get("contractType") or {}).get("value")} if hit else None
        except RuntimeError:
            continue
    PREV_CACHE.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    return cache

def mod_split(contracts):
    """Τροποποιήσεις: με αύξηση της αξίας ή χωρίς (π.χ. μόνο παράταση). Οι αναθεωρήσεις έργων είναι
    τροποποιήσεις συμβάσεων έργων με αύξηση της αξίας. Σύγκριση με την αμέσως προηγούμενη πράξη."""
    mods = [c for c in contracts if not c.get("cancelled") and c.get("prevReferenceNo")]
    here = {c.get("referenceNumber"): {"value": raw(c), "type": (c.get("contractType") or {}).get("value")} for c in contracts}
    missing = [m["prevReferenceNo"] for m in mods if m["prevReferenceNo"] not in here]
    prev = {**prev_contracts(missing), **here} if missing else here
    inc = same = dec = unk = works_inc = 0; inc_val = 0.0
    for m in mods:
        p = prev.get(m["prevReferenceNo"])
        if not p: unk += 1; continue
        d = raw(m) - p["value"]
        if d > 1:
            inc += 1; inc_val += d
            if (m.get("contractType") or {}).get("value") == "Έργα": works_inc += 1
        elif d < -1: dec += 1
        else: same += 1
    pct = lambda a, b: round(100 * a / b, 1) if b else None
    return {"mod_increase": inc, "mod_same_value": same, "mod_decrease": dec, "mod_unknown": unk,
            "mod_increase_value": round(inc_val), "mod_works_increase": works_inc,
            "mod_increase_share": pct(inc, inc + same + dec)}

ALE_SOURCE = {"0": "Τακτικός προϋπολογισμός", "1": "ΠΔΕ", "2": "Συγχρηματοδοτούμενα", "3": "Ταμείο Ανάκαμψης",
              "4": "Πράσινο Ταμείο", "5": "Φιλόδημος / Αντώνης Τρίτσης"}
def funding(orig):
    """Πηγή χρηματοδότησης, μόνο για συμβάσεις (οι αναθέσεις χωρίς σύμβαση δεν έχουν το πεδίο).
    Πρώτα από το πρώτο ψηφίο του ΑΛΕ (μορφή 000.0000000, από το 2026), αλλιώς από τα πεδία χρηματοδότησης."""
    val = lambda c: 0.0 if raw(c) > MAX_DIRECT and proc(c) == DIRECT else raw(c)
    by = collections.Counter(); covered = 0.0; total = sum(val(c) for c in orig)
    for c in orig:
        fd = c.get("fundingDetails")
        if fd is None: continue
        code = (fd.get("regularBudgetFundedProgramRef") or fd.get("selfFundProgramRef") or "").strip()
        m = re.match(r"^(\d)\d{2}\.\d{7}", code)
        if m and m.group(1) in ALE_SOURCE: src = ALE_SOURCE[m.group(1)]
        elif fd.get("espaFundProgramRef") or fd.get("cofundProgramRef") or fd.get("publicFundingRef"): src = "Χρηματοδοτούμενη (χωρίς ΑΛΕ)"
        elif code: src = "Τακτικός προϋπολογισμός / ίδιοι πόροι"
        else: continue
        by[src] += val(c); covered += val(c)
    own = by.get("Τακτικός προϋπολογισμός", 0) + by.get("Τακτικός προϋπολογισμός / ίδιοι πόροι", 0)
    pct = lambda a, b: round(100 * a / b, 1) if b else None
    return {"funded_value_share": pct(covered - own, covered), "funding_coverage": pct(covered, total),
            "funding_by_source": {k: round(v) for k, v in by.most_common()}}

def fetch(tag, code, start, end, no_cache):
    """Συμβάσεις και αναθέσεις ενός φορέα ΚΗΜΔΗΣ για την περίοδο, με τοπική προσωρινή αποθήκευση."""
    got = {}
    for resource, suf in (("contract", ""), ("auction", "_awrd"), ("notice", "_ntc")):
        cache = ROOT / "etl" / ".cache" / f"{tag}{suf}_{start}_{end}.json"
        if cache.exists() and not no_cache:
            rows = json.loads(cache.read_text(encoding="utf-8"))
        else:
            rows = []
            for a, b in windows(start, end):
                rows += list(all_pages(resource, {"organizations": [code], "dateFrom": a, "dateTo": b}))
            cache.parent.mkdir(exist_ok=True)
            cache.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        got[resource] = dedupe(rows)
    return got

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--end", help="τελευταία ημέρα περιόδου (προεπιλογή: τέλος προηγούμενου μήνα)")
    ap.add_argument("--no-cache", action="store_true", help="αγνοεί τα αποθηκευμένα δεδομένα")
    args = ap.parse_args()
    today = dt.date.today()
    end = dt.date.fromisoformat(args.end) if args.end else today.replace(day=1) - dt.timedelta(days=1)
    start = months_back(end, 12)
    pilot = json.loads((ROOT / "etl" / "pilot.json").read_text(encoding="utf-8"))
    ef = ROOT / "etl" / "entities.json"
    entities = json.loads(ef.read_text(encoding="utf-8")).get("include", {}) if ef.exists() else {}
    out, failed = [], []
    for m in pilot["municipalities"]:
        if not m.get("khmdhs_code"):
            print("χωρίς κωδικό ΚΗΜΔΗΣ:", m["name"]); failed.append(m["name"]); continue
        try:
            got = fetch(m["id"], m["khmdhs_code"], start, end, args.no_cache)
        except RuntimeError as e:
            print("παραλείφθηκε:", m["name"], e); failed.append(m["name"]); continue
        orig_m, mods_m = cases(got["contract"], got["auction"])
        ind = indicators(orig_m, mods_m) | five_day(orig_m, got["contract"], got["auction"], got["notice"]) | mod_split(got["contract"]) | funding(orig_m)
        try:
            ind["open_invites"] = open_invites(m["khmdhs_code"], today)
        except RuntimeError as e:
            print("ανοιχτές προσκλήσεις: παραλείφθηκε", m["name"], e); ind["open_invites"] = None
        row = {k: m.get(k, "") for k in ("id", "name", "group", "region", "khmdhs_code", "protocol_email", "email_type", "eservice_url")} | {"categories": m.get("categories", [])} | ind
        # Δήμος και φορείς του: οι υποθέσεις των φορείων προστίθενται σε αυτές του δήμου
        ents = entities.get(m["id"], {})
        if ents:
            allc, alla, alln, elist = list(got["contract"]), list(got["auction"]), list(got["notice"]), []
            for code, ename in ents.items():
                try:
                    eg = fetch(f"ent{code}", code, start, end, args.no_cache)
                except RuntimeError as e:
                    print("φορέας παραλείφθηκε:", ename, e); elist.append({"code": code, "name": ename, "error": True}); continue
                orig, _ = cases(eg["contract"], eg["auction"])
                ed = [c for c in orig if proc(c) == DIRECT]
                elist.append({"code": code, "name": ename, "contracts": len(orig), "direct": len(ed),
                              "value": round(sum(raw(c) for c in orig if not (proc(c) == DIRECT and raw(c) > MAX_DIRECT))),
                              "direct_value": round(sum(raw(c) for c in ed if raw(c) <= MAX_DIRECT))})
                allc += eg["contract"]; alla += eg["auction"]; alln += eg["notice"]
            oc, mc = cases(dedupe(allc), dedupe(alla))
            comb = indicators(oc, mc) | five_day(oc, dedupe(allc), dedupe(alla), dedupe(alln)) | mod_split(dedupe(allc)) | funding(oc)
            comb.pop("by_quarter", None)
            row["entities"] = elist
            row["with_entities"] = comb
        out.append(row)
        print(f"{m['name']}: {ind['contracts']} προμήθειες, απευθείας {ind['direct_share_count']}% / {ind['direct_share_value']}%")
    data = {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "period": {"from": start.isoformat(), "to": end.isoformat()},
        "method_version": METHOD_VERSION,
        "source": "ΚΗΜΔΗΣ Open Data API, https://cerpp.eprocurement.gov.gr/khmdhs-opendata/help (CC BY 4.0)",
        "notes": "Μονάδα: καταγεγραμμένη υπόθεση προμήθειας (αρχική σύμβαση ή ανάθεση χωρίς σύνδεση με σύμβαση), όπως ανακτήθηκε από το ΚΗΜΔΗΣ· εξαιρούνται ακυρώσεις, τροποποιήσεις και προγραμματικές συμβάσεις. Απευθείας αναθέσεις άνω των 60.000 € χωρίς ΦΠΑ επισημαίνονται για έλεγχο και δεν μετρούν στις αξίες της κύριας σειράς· δίνεται και η τιμή με αυτές. Ημερομηνία = καταχώριση στο ΚΗΜΔΗΣ. Αξίες χωρίς ΦΠΑ.",
        "summary": summary(out),
        "threshold_histogram": {"bins_from": 20_000, "bin_width": 2_000,
                                "counts": [sum(r["hist_20_40"][i] for r in out) for i in range(10)],
                                "at_30000": sum(r["at_30000"] for r in out),
                                "note": "Απευθείας αναθέσεις μόνο των δήμων (χωρίς φορείς) με όριο 30.000 €, δηλαδή χωρίς έργα και υπηρεσίες του Παραρτήματος XIV· αξία χωρίς ΦΠΑ. Οι αναθέσεις αξίας ακριβώς 30.000 € μετρούν χωριστά."},
        "municipalities": out,
        "incomplete": failed,
    }
    dest = ROOT / "site" / "data" / "indicators.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    if failed and not out:
        raise SystemExit("Καμία επιτυχής ανάκτηση· τα προηγούμενα δεδομένα μένουν ως έχουν.")
    dest.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    print("γράφτηκε", dest)
    if failed:
        print("ΠΡΟΣΟΧΗ, δεν ολοκληρώθηκαν:", ", ".join(failed))

if __name__ == "__main__":
    main()
