#!/usr/bin/env python3
"""Xiaomi-OCR-0 (0.8B VLM, GGUF on llama.cpp) field extraction for the fax PoC.

The page image is sent to a local llama-server's OpenAI-compatible
/v1/chat/completions endpoint (image_url as a data URL). Nothing leaves the
host when the default URL is used.

Two modes:
  split   one small request per field group from spec/extract-fields.json
          (default). Keeps the requested key list short enough that the 0.8B
          model keeps the key names and reads accurately.
  single  all fields in one request -- baseline for comparison.

Field spec lives in spec/extract-fields.json (key, group, type, description).
Descriptions carry the semantics so the printed label can vary across forms.

Run under the project venv:
    ./run.sh webapp/vlm.py <image> [--mode split|single] [--url URL] [--json]
"""
import base64
import difflib
import io
import json
import math
import os
import re
import sys
import time
import urllib.request

from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
SPEC_PATH = os.path.join(HERE, "..", "spec", "extract-fields.json")
DEFAULT_URL = os.environ.get("VLM_URL", "http://127.0.0.1:8081/v1/chat/completions")
MODEL_NAME = "xiaomi-ocr-0-q4_k_m"
DEFAULT_MAX_SIDE = 1600
DEFAULT_MAX_TOKENS = 700
FUZZY_KEY_CUTOFF = 0.80


def load_spec(path=SPEC_PATH):
    with open(path) as f:
        return json.load(f)


def _to_image(src):
    if isinstance(src, Image.Image):
        return src
    if isinstance(src, (bytes, bytearray)):
        return Image.open(io.BytesIO(src))
    return Image.open(src)


def prepare_image(src, max_side=DEFAULT_MAX_SIDE, quality=88):
    """Downscale to max_side on the long edge and return (b64 jpeg, (w, h))."""
    im = _to_image(src).convert("RGB")
    w, h = im.size
    s = min(1.0, float(max_side) / max(w, h))
    if s < 1.0:
        im = im.resize((max(1, int(w * s)), max(1, int(h * s))), Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=quality)
    return base64.b64encode(buf.getvalue()).decode(), im.size


def build_prompt(fields):
    """Prompt in the style the model was trained on (MCP KIE template) plus the
    per-field descriptions from the spec."""
    schema = "{\n" + "\n".join('  "%s": "",' % f["key"] for f in fields) + "\n}"
    desc = "\n".join("- %s: %s" % (f["key"], f["description"]) for f in fields)
    return ("Extract key information in the image\n\n"
            "Please output the key information in JSON format according to the following schema:\n"
            + schema +
            "\n\nWhat each key means:\n" + desc +
            "\n\nUse null for any field that is not present, blank or illegible. "
            "Do not guess. Return JSON only.")


def _post(url, payload, timeout):
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _salvage_pairs(text):
    """Recover key:value pairs from almost-JSON (the 0.8B drops a quote or a
    brace now and then). Quoted strings and bare null/true/false literals."""
    out = {}
    for m in re.finditer(r'"([^"\\]+)"\s*:\s*"((?:[^"\\]|\\.)*)"', text or ""):
        try:
            out[m.group(1)] = json.loads('"' + m.group(2) + '"')
        except Exception:
            out[m.group(1)] = m.group(2)
    for m in re.finditer(r'"([^"\\]+)"\s*:\s*(null|true|false|-?\d+(?:\.\d+)?)', text or ""):
        lit = m.group(2)
        val = {"null": None, "true": True, "false": False}.get(lit, lit)
        out.setdefault(m.group(1), val)
    return {k: v for k, v in out.items() if k.strip()}


def _parse_json(text):
    """Pull the first JSON object out of the model output and parse it.
    Falls back to pair salvage when strict parsing fails."""
    m = re.search(r"\{[\s\S]*\}", text or "")
    if not m:
        return None, "no JSON object in model output"
    raw = m.group(0)
    try:
        return json.loads(raw), None
    except json.JSONDecodeError:
        pass
    try:
        return json.loads(re.sub(r",\s*([}\]])", r"\1", raw)), "trailing comma repaired"
    except json.JSONDecodeError:
        pass
    salv = _salvage_pairs(raw)
    if salv:
        return salv, "invalid JSON repaired by pair salvage"
    return None, "model output contained invalid JSON"


def _as_bool(v):
    if isinstance(v, bool):
        return v
    if v is None:
        return None
    s = str(v).strip().lower()
    if s in ("true", "yes", "y", "1", "checked", "marked"):
        return True
    if s in ("false", "no", "n", "0", "unchecked", "empty", "none", ""):
        return False
    return v


def _map_keys(fields, data, warnings):
    """Map returned keys onto the requested keys. Exact match first; a close
    match is accepted with a warning; anything else is reported and dropped."""
    expected = [f["key"] for f in fields]
    out = {k: None for k in expected}
    remaining = set(expected)
    for k, v in data.items():
        if not isinstance(k, str) or not k.strip():
            continue
        if k in remaining:
            out[k] = v
            remaining.discard(k)
            continue
        cand = difflib.get_close_matches(k, list(remaining), n=1,
                                         cutoff=FUZZY_KEY_CUTOFF)
        if cand:
            out[cand[0]] = v
            remaining.discard(cand[0])
            warnings.append(f"key '{k}' mapped to '{cand[0]}' (fuzzy)")
        else:
            warnings.append(f"unknown key '{k}' ignored")
    for k in remaining:
        warnings.append(f"key '{k}' missing from model output")
    return out


def _coerce(field, v):
    if v is None:
        return None
    if isinstance(v, str) and not v.strip():
        return None
    if field.get("type") == "boolean":
        return _as_bool(v)
    return v


def _call(url, b64, prompt, max_tokens, timeout=600, cache_prompt=True, logprobs=False):
    payload = {
        "model": MODEL_NAME,
        "messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + b64}},
            {"type": "text", "text": prompt},
        ]}],
        "max_tokens": max_tokens,
        "temperature": 0,
        "cache_prompt": cache_prompt,
    }
    if logprobs:
        payload["logprobs"] = True
        payload["top_logprobs"] = 1
    t0 = time.time()
    j = _post(url, payload, timeout)
    wall = time.time() - t0
    try:
        ch = j["choices"][0]
        content = ch["message"]["content"]
    except Exception:
        ch = {}
        content = ""
    return {"content": content, "wall_seconds": round(wall, 2),
            "timings": j.get("timings"), "usage": j.get("usage"),
            "logprobs": ((ch.get("logprobs") or {}).get("content") if logprobs else None)}


_STREET_SUFFIX = re.compile(
    r"\b(ST|STREET|RD|ROAD|AVE|AVENUE|BLVD|BOULEVARD|DR|DRIVE|LN|LANE|WAY|CT|COURT|"
    r"CIR|CIRCLE|PL|PLACE|HWY|HIGHWAY|PKWY|PARKWAY|TER|TERRACE|LOOP|TRL|TRAIL)\b\.?",
    re.I)


def split_address(v):
    """Deterministic split of a one-line US address into street / city / state / zip."""
    out = {"patient_address_street": None, "patient_address_city": None,
           "patient_address_state": None, "patient_address_zip": None}
    if not v:
        return out
    s = str(v).strip()
    m = re.search(r",?\s*([A-Z]{2})\s+(\d{5}(?:-\d{4})?)\s*$", s)
    rest = s
    if m:
        out["patient_address_state"] = m.group(1)
        out["patient_address_zip"] = m.group(2)
        rest = s[:m.start()].strip().rstrip(",").strip()
    matches = list(_STREET_SUFFIX.finditer(rest))
    if matches:
        mm = matches[-1]
        out["patient_address_street"] = rest[:mm.end()].strip().rstrip(",").strip() or None
        out["patient_address_city"] = rest[mm.end():].strip().strip(",").strip() or None
    else:
        out["patient_address_street"] = rest or None
    return out


def derive_strength(drug):
    """Strength token from the Drug line, e.g. '40 MG'."""
    if not drug:
        return None
    m = re.search(r"(\d+(?:\.\d+)?\s*(?:MG/ML|MG|MCG|G|ML|%))\b", str(drug), re.I)
    return m.group(1) if m else None


def _derived_group(key):
    if key.startswith("patient_address"):
        return "patient_header"
    if key == "drug_strength":
        return "rx"
    return "derived"


def field_confidences(lp_content, keys):
    """Per-field confidence derived from token logprobs.

    The 0.8B cannot report a usable confidence of its own (asked for one, it
    echoes the prompt placeholder), so this uses llama.cpp's logprobs: for each
    extracted value, the geometric mean probability of the tokens that make up
    that value. It is the model's own likelihood of what it wrote — useful for
    ranking fields for review, not a calibrated probability of being correct.

    Returns {key: {"confidence": 0..1, "min_token_prob": 0..1, "tokens": n}}.
    """
    out = {}
    if not lp_content:
        return out
    spans, buf, pos = [], [], 0
    for t in lp_content:
        s = t.get("token", "")
        spans.append((pos, pos + len(s), float(t.get("logprob", 0.0))))
        buf.append(s)
        pos += len(s)
    text = "".join(buf)
    for k in keys:
        m = re.search(r'"%s"\s*:\s*' % re.escape(k), text)
        if not m:
            continue
        i = m.end()
        if i < len(text) and text[i] == '"':
            j = i + 1
            while j < len(text):
                if text[j] == "\\":
                    j += 2
                    continue
                if text[j] == '"':
                    break
                j += 1
            s0, s1 = i + 1, j
        else:
            mm = re.match(r"[-+0-9.eE]+|true|false|null|None", text[i:])
            if not mm:
                continue
            s0, s1 = i, i + mm.end()
        lps = [lp for (a, b, lp) in spans if b > s0 and a < s1]
        if not lps:
            continue
        out[k] = {"confidence": round(math.exp(sum(lps) / len(lps)), 4),
                  "min_token_prob": round(math.exp(min(lps)), 4),
                  "tokens": len(lps)}
    return out


def analyze(image, url=DEFAULT_URL, mode="split", max_side=DEFAULT_MAX_SIDE,
            max_tokens=DEFAULT_MAX_TOKENS, cache_prompt=True, timeout=600,
            groups=None, spec=None, confidence=False):
    """Extract every field in the spec from one page image.

    Returns a dict with per-field values/state, per-group raw output and
    timings, and warnings. In split mode each group is its own request.
    """
    spec = spec or load_spec()
    fields = spec["fields"]
    b64, size = prepare_image(image, max_side=max_side)
    warnings = []
    out_fields = []
    calls = []
    t0 = time.time()

    if mode == "single":
        passes = [(None, fields)]
    else:
        wanted = groups or spec["groups"]
        passes = [(g, [f for f in fields if f["group"] == g]) for g in wanted]
        passes = [(g, fs) for g, fs in passes if fs]

    by_key = {f["key"]: f for f in fields}
    values = {}
    confidences = {}
    for gname, fs in passes:
        prompt = build_prompt(fs)
        try:
            r = _call(url, b64, prompt, max_tokens, timeout=timeout,
                      cache_prompt=cache_prompt, logprobs=confidence)
        except Exception as e:
            warnings.append(f"group {gname or 'all'}: request failed: {type(e).__name__}: {e}")
            calls.append({"group": gname or "all", "error": f"{type(e).__name__}: {e}",
                          "wall_seconds": None, "timings": None})
            continue
        parsed, perr = _parse_json(r["content"])
        if perr:
            warnings.append(f"group {gname or 'all'}: {perr}")
        if parsed is None:
            parsed = {}
        if not isinstance(parsed, dict):
            warnings.append(f"group {gname or 'all'}: JSON was not an object")
            parsed = {}
        mapped = _map_keys(fs, parsed, warnings)
        for k, v in mapped.items():
            values[k] = _coerce(by_key[k], v)
        if confidence:
            confidences.update(field_confidences(r.get("logprobs"), [f["key"] for f in fs]))
        calls.append({"group": gname or "all", "raw": r["content"],
                      "wall_seconds": r["wall_seconds"],
                      "timings": r.get("timings"), "usage": r.get("usage"),
                      "parse_error": perr})

    for f in fields:
        v = values.get(f["key"])
        cm = confidences.get(f["key"])
        out_fields.append({
            "key": f["key"], "label": f["label"], "group": f["group"],
            "type": f.get("type", "string"), "required": f.get("required", False),
            "value": v, "state": "read" if v is not None else "missing",
            "confidence": cm.get("confidence") if cm else None,
            "confidence_meta": cm,
        })

    # Deterministic derivations: the model reads the whole line better than it
    # splits it, so address parts and drug strength are parsed here.
    if values.get("patient_address"):
        values.update(split_address(values["patient_address"]))
    values["drug_strength"] = values.get("drug_strength") or derive_strength(values.get("drug"))
    for d in spec.get("derived", []):
        v = values.get(d["key"])
        parent = d.get("derived_from")
        pcm = confidences.get(parent) if parent else None
        pc = pcm.get("confidence") if pcm else None
        out_fields.append({
            "key": d["key"], "label": d["label"], "group": _derived_group(d["key"]),
            "type": d.get("type", "string"), "required": False, "derived": True,
            "value": v, "state": "read" if v is not None else "missing",
            "confidence": pc,
            "confidence_meta": ({"confidence": pc, "inherited_from": parent} if pc is not None else None),
        })

    total = round(time.time() - t0, 2)
    per_pass = [{"group": c["group"], "wall_seconds": c["wall_seconds"],
                 "predicted_per_second": (c.get("timings") or {}).get("predicted_per_second"),
                 "prompt_n": (c.get("timings") or {}).get("prompt_n"),
                 "predicted_n": (c.get("timings") or {}).get("predicted_n"),
                 "cache_n": (c.get("timings") or {}).get("cache_n")}
                for c in calls]
    return {
        "engine": MODEL_NAME, "mode": mode, "url": url,
        "image": {"max_side": max_side, "size": list(size)},
        "total_seconds": total,
        "fields": out_fields,
        "calls": calls,
        "pass_timings": per_pass,
        "warnings": warnings,
        "confidence_method": (
            "token_logprob: geometric mean probability of the value's tokens "
            "(llama.cpp logprobs); the model's own likelihood, not calibrated"
            if confidence else None),
    }


def _strip_images(result):
    """Drop the raw model output for a compact CLI print."""
    return {k: v for k, v in result.items() if k != "calls"}


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("image")
    ap.add_argument("--mode", choices=("split", "single"), default="split")
    ap.add_argument("--url", default=DEFAULT_URL)
    ap.add_argument("--max-side", type=int, default=DEFAULT_MAX_SIDE)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--confidence", action="store_true",
                    help="request logprobs and add per-field token-probability confidence")
    a = ap.parse_args()
    res = analyze(a.image, url=a.url, mode=a.mode, max_side=a.max_side,
                  confidence=a.confidence)
    if a.json:
        print(json.dumps(_strip_images(res), indent=2, default=str))
    else:
        print("%s  mode=%s  %.2fs" % (MODEL_NAME, res["mode"], res["total_seconds"]))
        for f in res["fields"]:
            val = f["value"]
            if val is True:
                val = "true"
            elif val is False:
                val = "false"
            conf = f.get("confidence")
            print("%-26s %-8s %-5s %s" % (f["key"], f["state"],
                                          ("%.2f" % conf) if conf is not None else "—",
                                          val if val is not None else "—"))
        for p in res["pass_timings"]:
            print("  [%s] wall=%ss pred=%s tok/s prompt_n=%s pred_n=%s cache_n=%s" % (
                p["group"], p["wall_seconds"],
                round(p["predicted_per_second"], 1) if p["predicted_per_second"] else None,
                p["prompt_n"], p["predicted_n"], p["cache_n"]))
        for w in res["warnings"]:
            print("  warn:", w)
