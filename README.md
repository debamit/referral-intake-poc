# Fax field extraction — Xiaomi-OCR-0 POC

Local 0.8B vision-language model (Xiaomi-OCR-0, GGUF on llama.cpp) reads a faxed
specialty-pharmacy order form and returns the canonical fields defined in
`spec/extract-fields.json` as key→value JSON, with per-field confidence.

## How it works

- **Model server.** `llama-server` (llama.cpp, OpenAI-compatible) serves
  `Xiaomi-OCR-0-Q4_K_M.gguf` + `mmproj-Xiaomi-OCR-0-F16.gguf` on this host.
  Nothing leaves the machine when the default localhost URL is used.
- **Extraction (`webapp/vlm.py`).** Sends the page image (downscaled to
  1600 px on the long edge) to `/v1/chat/completions` with a JSON-schema
  prompt built from `spec/extract-fields.json` — the per-field descriptions
  carry the semantics, so printed labels on the form can vary.
  Two modes: `split` (default) asks for the 35 fields in six small groups so
  the 0.8B keeps the key names; `single` puts everything in one request (baseline).
- **Parsing.** Model replies are parsed as JSON with a regex salvage fallback
  for a missing quote/comma; keys are mapped back with fuzzy matching; values
  are coerced per field type; derived fields (address parts, drug strength) are
  computed in code.
- **Confidence.** With `confidence: true` (default), the request asks llama.cpp
  for token logprobs and each field gets the geometric mean probability of the
  tokens in its value (0–1, `confidence_meta` has `min_token_prob` and token count).
  It is the model's own likelihood, **not calibrated** — use it to rank review
  order, not as a gate. It costs ~4× slower decode on the ROCm build, ~nothing on CPU.
- **Derived/validation.** Fields with no gate are simply `read` or `missing`;
  deterministic validators (NPI Luhn, date plausibility, case-number checksum)
  are a next step, not built yet.

## Get the model

Weights are GitHub Release assets (not in this repo; Hugging Face is blocked
on the corporate network):

https://github.com/debamit/referral-intake-poc/releases/tag/models-v1

```bash
base=https://github.com/debamit/referral-intake-poc/releases/download/models-v1
curl -fL -O "$base/Xiaomi-OCR-0-Q4_K_M.gguf"
curl -fL -O "$base/mmproj-Xiaomi-OCR-0-F16.gguf"
curl -fL -O "$base/SHA256SUMS" && sha256sum -c SHA256SUMS
```

Licence: Apache-2.0 (base model `xiaomi-research/Xiaomi-OCR-0`; GGUF quant from
`prithivMLmods/Xiaomi-OCR-0-GGUF`). Licence text is a release asset.

## Run

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements.txt

# 1) model server (CPU 8 threads; add -ngl 99 on a ROCm build for GPU)
llama-server -m Xiaomi-OCR-0-Q4_K_M.gguf --mmproj mmproj-Xiaomi-OCR-0-F16.gguf \
    --host 127.0.0.1 --port 8082 -t 8 -c 8192

# 2) web app (default VLM_URL is the CPU server :8081 — point it at :8082)
VLM_URL=http://127.0.0.1:8082/v1/chat/completions \
    ./run.sh webapp/server.py --host 0.0.0.0 --port 8765

# or one-shot CLI
./run.sh webapp/vlm.py webapp/samples/form-unmasked.jpg \
    --url http://127.0.0.1:8082/v1/chat/completions --confidence
```

Open http://127.0.0.1:8765 and drop a form image in. `run.sh` invokes the venv
with `-E -s` so an inherited `PYTHONPATH` cannot shadow the venv's packages.

## Benchmark

```bash
./run.sh webapp/vlm_bench.py --image webapp/samples/form-unmasked.jpg \
    --gold webapp/samples/gold-form-01.json --label cpu --out scratch/bench-cpu.json
```

Scores every field after normalisation (dates, digits, enum synonyms, booleans):
`exact` gold fields feed the headline accuracy, `best_effort` (handwriting /
checkbox) are reported separately. Reference numbers on the sample form:
25–26 / 33 exact; ~23–30 s for the 6-group split on CPU, 6–13 s on the ROCm GPU.
The sample form and gold file are local only (gitignored) — they are not in this repo.

## Layout

```
spec/extract-fields.json  35 fields: key, group, type, semantic description
webapp/vlm.py             llama-server client, group prompts, parse/salvage, confidence
webapp/vlm_bench.py       accuracy benchmark against a gold file
webapp/server.py          stdlib HTTP server: GET /, /health; POST /api/vlm
webapp/index.html         one-panel UI: drop image, show the field table
run.sh                    runs project code in .venv with -E -s
```

## Status

Proof of concept, measured on a single synthetic form (n=1). Not validated on
real/aged/handwritten faxes yet; the systematic misses seen so far (year read as
2020, "Byrd" read as "Burd", one dropped digit in the case number) are input
legibility issues — address with validators / crops before considering a
larger model.
