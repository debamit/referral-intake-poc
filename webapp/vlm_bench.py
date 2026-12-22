#!/usr/bin/env python3
"""Benchmark single-pass vs split extraction against a gold file.

Runs vlm.analyze() on one image in each requested mode and scores every field
after normalisation (dates, digits, enum synonyms, booleans). 'exact' gold
fields feed the headline accuracy; 'best_effort' handwriting/checkbox fields
are reported separately and excluded from it.

Usage:
  ./run.sh webapp/vlm_bench.py --image webapp/samples/form-unmasked.jpg \
      --gold webapp/samples/gold-form-01.json --label cpu --out scratch/bench-cpu.json
"""
import argparse
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import vlm  # noqa: E402

DIGIT_KEYS = {"patient_phone", "prescriber_header_phone", "prescriber_header_fax",
              "return_fax_number", "prescriber_npi", "specialty_id", "member_number",
              "patient_address_zip"}
DATE_KEYS = {"patient_date_of_birth", "clinical_measure_date", "signature_date",
             "return_fax_date"}
BOOL_KEYS = {"sig_changed", "signature_present", "substitution"} - {"substitution"}
ENUM_KEYS = {"dispense", "refills", "substitution"}


def _date_norm(s):
    m = re.search(r"(\d{1,2})\s*[/\-.]\s*(\d{1,2})\s*[/\-.]\s*(\d{2,4})", s)
    if not m:
        return None
    mo, da, yr = int(m.group(1)), int(m.group(2)), m.group(3)
    if len(yr) == 2:
        yr = "20" + yr if int(yr) < 40 else "19" + yr
    return "%02d/%02d/%s" % (mo, da, yr)


def norm(key, v):
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    s = str(v).strip()
    if not s:
        return None
    if key in BOOL_KEYS:
        low = s.lower()
        if low in ("true", "yes", "y", "1", "checked", "marked"):
            return True
        if low in ("false", "no", "n", "0", "unchecked", "empty", "none"):
            return False
        return low
    if key in DIGIT_KEYS:
        d = re.sub(r"\D", "", s)
        return d or None
    if key in DATE_KEYS:
        d = _date_norm(s)
        return d if d else re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()
    if key == "dispense":
        low = s.lower()
        if "other" in low:
            return "other"
        if re.search(r"\b3\b|three", low):
            return "3-month"
        if re.search(r"\b1\b|\bone\b", low):
            return "1-month"
        return re.sub(r"[^a-z0-9]+", " ", low).strip()
    if key == "refills":
        low = s.lower()
        if "other" in low:
            return "other"
        if re.search(r"\bno\b|none", low):
            return "no-refills"
        if "year" in low:
            return "1-year"
        if re.search(r"\b3\b|three", low):
            return "3-refills"
        return re.sub(r"[^a-z0-9]+", " ", low).strip()
    if key == "substitution":
        low = s.lower()
        if "written" in low:
            return "dispense-as-written"
        if "permitted" in low or "product" in low:
            return "product-selection-permitted"
        return None
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def score(result, gold, spec):
    by_key = {f["key"]: f for f in result["fields"]}
    exact_total = exact_ok = 0
    be_total = be_ok = 0
    wrong, missing, be_wrong = [], [], []
    for key, g in gold["fields"].items():
        got = by_key.get(key, {}).get("value")
        gv, ov = norm(key, g["value"]), norm(key, got)
        ok = gv == ov
        entry = {"key": key, "gold": g["value"], "got": got}
        if g["certainty"] == "exact":
            exact_total += 1
            exact_ok += int(ok)
            if not ok:
                (missing if got is None else wrong).append(entry)
        else:
            be_total += 1
            be_ok += int(ok)
            if not ok:
                be_wrong.append(entry)
    def pct(a, b):
        return round(100.0 * a / b, 1) if b else None
    return {
        "exact": {"n": exact_total, "correct": exact_ok, "accuracy_pct": pct(exact_ok, exact_total),
                  "wrong": wrong, "missing": missing},
        "best_effort": {"n": be_total, "correct": be_ok, "accuracy_pct": pct(be_ok, be_total),
                        "wrong": be_wrong},
        "read_fields": sum(1 for f in result["fields"] if f["state"] == "read"),
        "total_seconds": result["total_seconds"],
        "pass_timings": result["pass_timings"],
        "warnings": result["warnings"],
        "values": {f["key"]: f["value"] for f in result["fields"]},
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--image", required=True)
    ap.add_argument("--gold", required=True)
    ap.add_argument("--url", default=vlm.DEFAULT_URL)
    ap.add_argument("--label", default="cpu")
    ap.add_argument("--modes", default="single,split")
    ap.add_argument("--max-side", type=int, default=vlm.DEFAULT_MAX_SIDE)
    ap.add_argument("--out", default=None)
    a = ap.parse_args()

    spec = vlm.load_spec()
    with open(a.gold) as f:
        gold = json.load(f)
    report = {"label": a.label, "url": a.url, "max_side": a.max_side, "modes": {}}
    for mode in [m.strip() for m in a.modes.split(",") if m.strip()]:
        res = vlm.analyze(a.image, url=a.url, mode=mode, max_side=a.max_side)
        sc = score(res, gold, spec)
        report["modes"][mode] = sc
        print("[%s] %-6s total=%ss  exact=%d/%d (%s%%)  best_effort=%d/%d  read=%d  warnings=%d" % (
            a.label, mode, sc["total_seconds"], sc["exact"]["correct"], sc["exact"]["n"],
            sc["exact"]["accuracy_pct"], sc["best_effort"]["correct"], sc["best_effort"]["n"],
            sc["read_fields"], len(sc["warnings"])))
        for w in sc["exact"]["wrong"]:
            print("   WRONG %-26s gold=%r got=%r" % (w["key"], w["gold"], w["got"]))
        for m in sc["exact"]["missing"]:
            print("   MISS  %-26s gold=%r" % (m["key"], m["gold"]))
    if a.out:
        os.makedirs(os.path.dirname(a.out), exist_ok=True)
        with open(a.out, "w") as f:
            json.dump(report, f, indent=2, default=str)
        print("wrote", a.out)


if __name__ == "__main__":
    main()
