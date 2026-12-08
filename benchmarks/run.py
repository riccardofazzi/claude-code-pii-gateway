"""Precision/recall benchmark of the gateway's two detection engines (spaCy and GLiNER2-PII).

Runs the real detection path (pii_gateway.detection.find_entities + pii_gateway.redaction.acceptable)
on benchmarks/dataset.jsonl and writes benchmarks/results.md and benchmarks/results.json.

    uv run --extra gliner python benchmarks/run.py

How a prediction is produced (same as mask_text in redaction.py):
  1. find_entities(text) -> (gateway type, value, score) triples, no offsets;
  2. acceptable(...) applies the config (entity toggles, threshold, never-mask list, shape filters);
  3. the gateway masks by value (vault.replace_known), so the predicted spans are every whole-token
     occurrence of each accepted value in the text.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
# isolate from the user's real gateway data (config, vault, history)
os.environ["PII_GATEWAY_DATA_DIR"] = tempfile.mkdtemp(prefix="pii-bench-")
sys.path.insert(0, str(ROOT / "src"))

from pii_gateway import detection, redaction  # noqa: E402
from pii_gateway.settings import DEFAULT_CONFIG, config  # noqa: E402

TYPE_MAP = {  # gateway type -> benchmark type; everything else is "other" (not scored)
    "PERSON": "PERSON", "LOCATION": "LOCATION", "EMAIL_ADDRESS": "EMAIL", "PHONE_NUMBER": "PHONE",
    "IT_FISCAL_CODE": "FISCAL_CODE", "IT_VAT_CODE": "VAT_NUMBER", "IBAN_CODE": "IBAN",
    "CREDIT_CARD": "CREDIT_CARD", "DATE_OF_BIRTH": "DATE_OF_BIRTH", "HEALTH_DATA": "HEALTH_DATA", "SECRET": "SECRET",
}
BENCH_TYPES = ["PERSON", "LOCATION", "EMAIL", "PHONE", "FISCAL_CODE", "VAT_NUMBER", "IBAN", "CREDIT_CARD",
               "DATE_OF_BIRTH", "HEALTH_DATA", "SECRET"]
DEFAULT_ON = [t for g, t in TYPE_MAP.items() if DEFAULT_CONFIG["entities"].get(g)]
DEFAULT_ON = [t for t in BENCH_TYPES if t in DEFAULT_ON]


def set_config(mode: str):
    config["entities"] = dict(DEFAULT_CONFIG["entities"])
    config["threshold"] = DEFAULT_CONFIG["threshold"]
    if mode == "all_types":  # every benchmark type switched on (ORGANIZATION stays off: not scored)
        for g in TYPE_MAP:
            config["entities"][g] = True


def predict(text: str, all_types: bool):
    """Returns (spans [(start,end,type)], other_count) for the active engine/config."""
    never = {m.lower() for m in config["never_mask"]}
    spans, other = [], 0
    for type_, value, score in detection.find_entities(text, all_types=all_types, cache=False):
        if not redaction.acceptable(type_, value, score, never):
            continue
        bt = TYPE_MAP.get(type_)
        if bt is None:
            other += 1
            continue
        for m in re.finditer(r"(?<!\w)" + re.escape(value) + r"(?!\w)", text):
            spans.append((m.start(), m.end(), bt))
    return sorted(set(spans)), other


def overlap(a, b):
    return a[0] < b[1] and b[0] < a[1]


def score_text(gold, pred):
    """Per type counts (tp_pred, n_pred, tp_gold, n_gold) for exact and overlap match."""
    out = defaultdict(lambda: defaultdict(int))
    for p in pred:
        out[p[2]]["n_pred"] += 1
        if any(p[2] == g[2] and (p[0], p[1]) == (g[0], g[1]) for g in gold):
            out[p[2]]["exact_tp_pred"] += 1
        if any(p[2] == g[2] and overlap(p, g) for g in gold):
            out[p[2]]["over_tp_pred"] += 1
    for g in gold:
        out[g[2]]["n_gold"] += 1
        if any(p[2] == g[2] and (p[0], p[1]) == (g[0], g[1]) for p in pred):
            out[g[2]]["exact_tp_gold"] += 1
        if any(p[2] == g[2] and overlap(p, g) for p in pred):
            out[g[2]]["over_tp_gold"] += 1
    return out


def prf(c, kind, types):
    n_pred = sum(c[t]["n_pred"] for t in types)
    n_gold = sum(c[t]["n_gold"] for t in types)
    tp_p = sum(c[t][f"{kind}_tp_pred"] for t in types)
    tp_g = sum(c[t][f"{kind}_tp_gold"] for t in types)
    p = tp_p / n_pred if n_pred else None
    r = tp_g / n_gold if n_gold else None
    f = 2 * p * r / (p + r) if p and r else (0.0 if p is not None and r is not None else None)
    return {"precision": p, "recall": r, "f1": f, "n_pred": n_pred, "n_gold": n_gold}


def aggregate(rows, results, types_scored):
    """results: id -> (per type counts). Returns {lang: {...}} for lang in it/en/all."""
    out = {}
    for lang in ("all", "it", "en"):
        c = defaultdict(lambda: defaultdict(int))
        for r in rows:
            if lang != "all" and r["lang"] != lang:
                continue
            for t, d in results[r["id"]].items():
                for k, v in d.items():
                    c[t][k] += v
        block = {"per_type": {}, "micro": {}}
        for kind in ("exact", "overlap"):
            kk = "over" if kind == "overlap" else "exact"
            block["per_type"][kind] = {t: prf(c, kk, [t]) for t in BENCH_TYPES}
            block["micro"][kind] = prf(c, kk, types_scored)
        # micro over every benchmark type, whatever is enabled (predictions of disabled types simply do not exist)
        block["micro_all_types"] = {}
        for kind in ("exact", "overlap"):
            kk = "over" if kind == "overlap" else "exact"
            block["micro_all_types"][kind] = prf(c, kk, BENCH_TYPES)
        out[lang] = block
    return out


def run_engine(engine: str, rows):
    config["engine"] = engine
    detection.clear_cache()
    runs = {}
    modes = [("default", False, DEFAULT_ON), ("all_types", True, BENCH_TYPES)]
    for mode, all_types, scored in modes:
        set_config(mode)
        # warm-up (model load paths, first-call overhead)
        detection.find_entities(rows[0]["text"], all_types=all_types, cache=False)
        results, other_total, times = {}, defaultdict(int), []
        per_text = {}
        for r in rows:
            t0 = time.perf_counter()
            pred, other = predict(r["text"], all_types)
            times.append((time.perf_counter() - t0) * 1000)
            gold = [(s["start"], s["end"], s["type"]) for s in r["spans"]]
            results[r["id"]] = score_text(gold, pred)
            other_total[r["lang"]] += other
            per_text[r["id"]] = {"gold": gold, "pred": pred}
        res = aggregate(rows, results, scored)
        res["latency_ms_mean"] = sum(times) / len(times)
        res["latency_ms_mean_by_lang"] = {
            lg: sum(t for t, r in zip(times, rows) if r["lang"] == lg) / sum(1 for r in rows if r["lang"] == lg)
            for lg in ("it", "en")}
        res["other_type_masks"] = dict(other_total)
        res["scored_types"] = scored
        res["_per_text"] = per_text
        runs[mode] = res
    return runs


def fmt(x):
    return "n/a" if x is None else f"{x:.3f}"


def table_micro(all_res, mode, kind):
    lines = ["| Engine | Language | Gold | Predicted | Precision | Recall | F1 |", "|---|---|---|---|---|---|---|"]
    for eng, runs in all_res.items():
        for lang in ("all", "it", "en"):
            m = runs[mode][lang]["micro"][kind]
            lines.append(f"| {eng} | {lang} | {m['n_gold']} | {m['n_pred']} | {fmt(m['precision'])} | {fmt(m['recall'])} | {fmt(m['f1'])} |")
    return "\n".join(lines)


def table_per_type(all_res, mode, kind, lang="all"):
    engs = list(all_res)
    head = "| Type | Gold | " + " | ".join(f"{e} P / R / F1" for e in engs) + " |"
    lines = [head, "|---|---|" + "---|" * len(engs)]
    for t in BENCH_TYPES:
        cells, ng = [], 0
        for e in engs:
            m = all_res[e][mode][lang]["per_type"][kind][t]
            ng = m["n_gold"]
            cells.append(f"{fmt(m['precision'])} / {fmt(m['recall'])} / {fmt(m['f1'])}")
        lines.append(f"| {t} | {ng} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def write_markdown(all_res, rows, path):
    n = {lg: sum(1 for r in rows if r["lang"] == lg) for lg in ("it", "en")}
    ng = {lg: sum(len(r["spans"]) for r in rows if r["lang"] == lg) for lg in ("it", "en")}
    md = [
        "# Benchmark results", "",
        "Generated by `benchmarks/run.py`; do not edit by hand. Method and caveats: `docs/evaluation.md`.", "",
        f"Dataset: {len(rows)} texts ({n['it']} Italian, {n['en']} English), {sum(ng.values())} gold spans "
        f"({ng['it']} it, {ng['en']} en). Default config: entities on = {', '.join(DEFAULT_ON)}; threshold "
        f"{DEFAULT_CONFIG['threshold']}. \"All types on\": every benchmark type enabled (ORGANIZATION stays off, it is not scored).", "",
        "Precision = predicted spans that match a gold span of the same type / predicted spans. Recall = gold spans matched by a "
        "predicted span of the same type / gold spans. Exact = identical offsets; overlap = any shared character.", "",
        "Under the default config the gateway switches LOCATION, DATE_OF_BIRTH, HEALTH_DATA and SECRET off, so the default-config "
        "micro averages are computed over the types it enables (rows PERSON, EMAIL, PHONE, FISCAL_CODE, VAT_NUMBER, IBAN, CREDIT_CARD); "
        "the same figures over all 11 types are in the second table of each section.", ""]
    for mode, title in (("default", "Default config"), ("all_types", "All types on")):
        md += [f"## {title}", ""]
        for kind in ("overlap", "exact"):
            md += [f"### Micro-averaged, {kind} match" + (f" (scored types: {', '.join(all_res['spacy'][mode]['scored_types'])})"), "",
                   table_micro(all_res, mode, kind), ""]
            if mode == "default":
                md += [f"Same, {kind} match, over all 11 types (recall is capped by the types the default config disables):", "",
                       "| Engine | Language | Precision | Recall | F1 |", "|---|---|---|---|---|"]
                for eng, runs in all_res.items():
                    for lang in ("all", "it", "en"):
                        m = runs[mode][lang]["micro_all_types"][kind]
                        md.append(f"| {eng} | {lang} | {fmt(m['precision'])} | {fmt(m['recall'])} | {fmt(m['f1'])} |")
                md.append("")
        for lang in ("all", "it", "en"):
            for kind in ("overlap", "exact"):
                md += [f"### Per type, {kind} match, language: {lang}", "", table_per_type(all_res, mode, kind, lang), ""]
        md += ["### Detections of types that are not benchmark types (masked but not scored)", "",
               "| Engine | it | en |", "|---|---|---|"]
        for eng, runs in all_res.items():
            o = runs[mode]["other_type_masks"]
            md.append(f"| {eng} | {o.get('it', 0)} | {o.get('en', 0)} |")
        md.append("")
    md += ["## Latency", "", "Mean wall-clock time per text for the detection path (`find_entities` without cache + `acceptable`), "
           "after one warm-up call, single process, CPU.", "",
           "| Engine | Config | All texts (ms) | it (ms) | en (ms) |", "|---|---|---|---|---|"]
    for eng, runs in all_res.items():
        for mode in ("default", "all_types"):
            r = runs[mode]
            md.append(f"| {eng} | {mode} | {r['latency_ms_mean']:.1f} | {r['latency_ms_mean_by_lang']['it']:.1f} | {r['latency_ms_mean_by_lang']['en']:.1f} |")
    path.write_text("\n".join(md) + "\n", encoding="utf-8")


def main():
    rows = [json.loads(l) for l in (HERE / "dataset.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    all_res = {}
    print("spaCy...", flush=True)
    all_res["spacy"] = run_engine("spacy", rows)
    if not detection.gliner_installed():
        sys.exit("gliner extra missing: run with `uv run --extra gliner python benchmarks/run.py`")
    print("loading GLiNER2-PII...", flush=True)
    detection._load_gliner()
    if detection.gliner["state"] != "ready":
        sys.exit("GLiNER failed: " + detection.gliner["error"])
    print("GLiNER...", flush=True)
    all_res["gliner"] = run_engine("gliner", rows)
    assert detection.effective_engine() == "gliner"
    write_markdown(all_res, rows, HERE / "results.md")
    # raw per-text predictions go to a separate file used for error analysis
    errors = {e: {m: r.pop("_per_text") for m, r in runs.items()} for e, runs in all_res.items()}
    (HERE / "results.json").write_text(json.dumps(all_res, indent=1, ensure_ascii=False), encoding="utf-8")
    (HERE / "predictions.json").write_text(json.dumps(errors, ensure_ascii=False), encoding="utf-8")
    print("done")


if __name__ == "__main__":
    main()
