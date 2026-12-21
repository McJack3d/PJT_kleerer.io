#!/usr/bin/env python3
"""Stage a sourced batch in an isolated copy; require normal review before merge."""

import argparse
import datetime as dt
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import parse_qsl, urlencode, urlsplit

import build_scores
import verification

ROOT = Path(__file__).resolve().parents[2]


def url_key(value):
    p = urlsplit(value or "")
    host = p.hostname or ""
    if p.scheme != "https" or not host or p.username or p.password:
        raise ValueError(f"expected public HTTPS evidence URL: {value!r}")
    query = [(k, v) for k, v in parse_qsl(p.query) if not k.startswith("utm_")
             and k not in {"gclid", "fbclid"}]
    return (host.removeprefix("www."), p.path.rstrip("/"), urlencode(sorted(query)))


def ean_key(product):
    s = str(product.get("ean") or "")
    if s and not re.fullmatch(r"[0-9]{8}|[0-9]{12,14}", s):
        raise ValueError(f"invalid GTIN: {s}")
    return s.lstrip("0") if s else None


def positive(p, names):
    for k in names:
        n = p.get(k)
        if type(n) not in (int, float) or not math.isfinite(n) or n <= 0:
            raise ValueError(f"{k} must be a positive number")


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def dump(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")


def scored(path):
    return json.loads(path.read_text(encoding="utf-8").split("const N3GH_DATA = ", 1)[1]
                      .strip().removesuffix(";"))["products"]


def stage(batch, target, out):
    if not isinstance(batch, list) or not 1 <= len(batch) <= 10:
        raise ValueError("batch must contain 1–10 sourced products")
    d = ROOT / "compare/data"
    existing = read(d / "products_raw.json")["products"]
    for folder in ("fr", "instore"):
        for path in sorted((d / folder).glob("*.json")):
            existing.extend(read(path))
    ids = {p.get("id") or build_scores.slug(p["brand"], p["name"], p.get("variant", ""))
           for p in existing}
    eans = {str(p["ean"]).lstrip("0") for p in existing if p.get("ean")}
    # Exact offer URLs trigger review even when the name was slightly rewritten.
    offers = set()
    for p in existing:
        if p.get("url"):
            try:
                offers.add(url_key(p["url"]))
            except ValueError:
                pass  # do not change unrelated legacy records
    proofs = read(d / "label-verifications.json")
    rows, added = [], []
    for item in batch:
        p = item["product"]
        if set(p) & {"id", "scores", "rank_in_category", "label_hash", "verification"}:
            raise ValueError("derived fields cannot be supplied")
        if p.get("category") not in build_scores.STD:
            raise ValueError("an existing category is required")
        for field in ("brand", "name", "variant", "form", "url"):
            if not isinstance(p.get(field), str) or not p[field].strip():
                raise ValueError(f"missing {field}")
        if (p.get("full_label") is not True or not isinstance(p.get("additives"), list)
                or not all(isinstance(a, str) and a.strip() for a in p["additives"])):
            raise ValueError("require the complete label, with explicit additives list")
        dose_fields = (("pack_g", "serving_g", "active_per_100g") if "pack_g" in p
                       else ("units_pack", "units_per_day", "active_per_unit"))
        positive(p, ("price_eur", *dose_fields))
        pid = build_scores.slug(p["brand"], p["name"], p["variant"])
        ean, offer = ean_key(p), url_key(p["url"])
        if pid in ids or (ean and ean in eans) or offer in offers:
            raise ValueError(f"duplicate id, GTIN or offer: {pid}")
        ids.add(pid)
        if ean:
            eans.add(ean)
        offers.add(offer)
        date = dt.date.fromisoformat(item["checked_on"])
        if date > dt.date.today():
            raise ValueError(f"future observation: {pid}")
        for key in ("label_url", "price_url"):
            url_key(item[key])
        identity = {k: p.get(k) for k in verification.IDENTITY_FIELDS}
        fields = {k: p[k] for k in (*dose_fields, "form", "additives", "nutrients",
                                   "secondary_actives", "active_unit", "active_per_serving_g")
                  if k in p}
        p = dict(p, price_note=f"Offre fabricant observée le {date} ; hors livraison.",
                 price_context={"kind": "observed_offer", "checked_on": str(date),
                                "source_url": item["price_url"]})
        proofs["products"][pid] = {
            "label": {"checked_on": str(date), "source_url": item["label_url"],
                      "scope": item["label_scope"], "fields": fields,
                      "product_identity": identity},
            "price": {"checked_on": str(date), "source_url": item["price_url"],
                      "scope": "Prix fabricant pour cette variante, en EUR, hors livraison.",
                      "product_identity": identity, "variant": p["variant"],
                      "price_eur": p["price_eur"]},
        }
        if not isinstance(item["label_scope"], str) or not item["label_scope"].strip():
            raise ValueError(f"missing verification scope: {pid}")
        rows.append(p)
        added.append(pid)
    paths = [f"compare/data/fr/{target}.json", "compare/data/label-verifications.json",
             "compare/data.js"]
    if (ROOT / paths[0]).exists():
        raise ValueError(f"choose a new batch name, not {target}")
    with tempfile.TemporaryDirectory(prefix="nei-catalogue-") as tmp:
        tmp = Path(tmp)
        local = tmp / "site"
        shutil.copytree(ROOT / "compare", local / "compare",
                        ignore=shutil.ignore_patterns("__pycache__", "snapshots", "reports"))
        alert = local / "compare/scripts/alert.py"
        alert.write_text("def cleared(*args): pass\ndef review_needed(*args): pass\n",
                         encoding="utf-8")  # no private log, OS notification or webhook in dry run
        dump(local / paths[0], rows)
        dump(local / paths[1], proofs)
        build = subprocess.run([sys.executable, "compare/scripts/build_scores.py"], cwd=local,
                               text=True, capture_output=True)
        if build.returncode:
            raise ValueError("native build failed: " + (build.stderr or build.stdout))
        before = {p["id"]: p for p in scored(ROOT / "compare/data.js")}
        after = {p["id"]: p for p in scored(local / paths[2])}
        missing = set(added) - after.keys()
        if missing:
            queue = read(local / "compare/data/review-queue.json")
            held = [p for p in queue.get("withheld_products", []) if p["id"] in missing]
            raise ValueError(f"withheld by native build: {held or sorted(missing)}")
        if after.keys() - before.keys() != set(added) or before.keys() - after.keys():
            raise ValueError("build changed the existing set of published products")
        if any(before[k]["scores"] != after[k]["scores"] for k in before):
            raise ValueError("build changed an existing Health & Compo score")
        for pid in added:
            if not all(after[pid]["verification"].get(k)
                       for k in ("label_checked_on", "price_checked_on")):
                raise ValueError(f"native verification did not attach both checks: {pid}")
        print(json.dumps({"before": len(before), "after": len(after),
                          "added": [{"id": a, "category": after[a]["category"]} for a in added]},
                         ensure_ascii=False))
        if out:
            if out.exists():
                raise ValueError("output must be a new staging directory")
            for p in paths:
                dest = out / p
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(local / p, dest)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", type=Path)
    parser.add_argument("--batch-name", required=True)
    parser.add_argument("--out", type=Path, help="new directory outside the checkout")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-z0-9_]{3,70}", args.batch_name):
        parser.error("batch name: lowercase ASCII, digits and underscores")
    if args.out:
        out = args.out.resolve()
        if out == ROOT or ROOT in out.parents:
            parser.error("output must be outside the checkout")
    else:
        out = None
    try:
        stage(read(args.batch), args.batch_name, out)
    except (ValueError, KeyError, TypeError) as err:
        parser.exit(1, f"Catalogue intake refused: {err}\n")


if __name__ == "__main__":
    main()

