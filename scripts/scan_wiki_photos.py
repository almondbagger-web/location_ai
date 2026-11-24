#!/usr/bin/env python3
"""Wikipedia 代表画像の人物チェック(肖像権保護)。

app.py はロケ地名と同名の Wikipedia 記事の代表画像をカードに使うが、画像に人が写っていることがある。
このスクリプトはロケ地名(CSV/DB)ごとに記事の代表画像を事前に取得し、sync_nas_photos と同じ
Apple Vision + YOLO の二重チェックで人物ゼロのものだけ wiki_photo_allowlist.json に載せる。
app.py は allowlist に載っている画像だけを表示し、それ以外は代替ビジュアルにする。

使い方: ~/yumicha-photo-staging/venv/bin/python scripts/scan_wiki_photos.py [--limit N]
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sync_nas_photos as nas  # noqa: E402

REPO = nas.REPO
ALLOW = REPO / "wiki_photo_allowlist.json"
CHECKS = nas.WORK / "wiki_checks.json"
UA = "YUMI-CHA/1.0 (https://yumi-cha.streamlit.app/; photo safety scan)"
SKIP_RE = re.compile(r"\.svg|logo|ロゴ|emblem|seal|校章|flag|map|location|位置|地図|symbol|mark", re.I)


def title_variants(name: str) -> list[str]:
    raw = re.sub(r"\s+", " ", str(name or "")).strip()
    out = []
    for cand in (raw, re.sub(r"[（(][^）)]*[）)]", "", raw).strip()):
        if len(cand) >= 5 and cand not in out and not cand.startswith("第") and not re.search(r"[|#<>\[\]{}]", cand):
            out.append(cand)
    return out


def all_titles() -> list[str]:
    names = set()
    for path in [REPO / "bulk_locations_master.csv", *sorted(REPO.glob("mymap_*.csv"))]:
        with open(path, encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                names.add(str(row.get("ロケ地名") or "").strip())
    db = REPO / "locations_master.db"
    if db.exists():
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        names.update(str(n).strip() for (n,) in con.execute("select distinct location_name from locations"))
        con.close()
    titles = set()
    for n in names:
        titles.update(title_variants(n))
    return sorted(titles)


def query(session, chunk):
    r = session.get("https://ja.wikipedia.org/w/api.php", params={
        "action": "query", "format": "json", "formatversion": "2", "redirects": "1",
        "prop": "pageimages|pageprops", "piprop": "thumbnail|name", "pithumbsize": "640",
        "ppprop": "disambiguation", "titles": "|".join(chunk)}, timeout=20)
    data = r.json().get("query") or {}
    normalized = {i.get("from"): i.get("to") for i in data.get("normalized") or []}
    redirects = {i.get("from"): i.get("to") for i in data.get("redirects") or []}
    pages = {p.get("title"): p for p in data.get("pages") or []}
    found = {}
    for t in chunk:
        target = redirects.get(normalized.get(t, t), normalized.get(t, t))
        page = pages.get(target) or {}
        if not page or page.get("missing") or "disambiguation" in (page.get("pageprops") or {}):
            continue
        src = str((page.get("thumbnail") or {}).get("source") or "")
        if src.startswith(("https://upload.wikimedia.org/", "https://thumb.wikimedia.org/")) and not SKIP_RE.search(
                str(page.get("pageimage") or "") + " " + src):
            found[t] = src
    return found


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()
    import requests
    s = requests.Session()
    s.headers["User-Agent"] = UA
    checks = nas.load_json(CHECKS, {"titles": {}, "images": {}})
    titles = [t for t in all_titles() if t not in checks["titles"]]
    if args.limit:
        titles = titles[: args.limit]
    nas.log("未確認タイトル", len(titles))
    for i in range(0, len(titles), 45):
        chunk = titles[i:i + 45]
        try:
            found = query(s, chunk)
        except Exception as exc:
            nas.log("api error", exc)
            time.sleep(5)
            continue
        for t in chunk:
            checks["titles"][t] = found.get(t, "")
        if (i // 45) % 20 == 0:
            nas.log("api", i + len(chunk), "/", len(titles))
            nas.save_json(CHECKS, checks)
        time.sleep(0.3)
    nas.save_json(CHECKS, checks)

    det = nas.Detector()
    tmp = nas.WORK / "tmp" / "wiki"
    tmp.mkdir(parents=True, exist_ok=True)
    srcs = sorted({u for u in checks["titles"].values() if u and u not in checks["images"]})
    nas.log("未判定画像", len(srcs))
    stats = {"scanned": 0, "person": 0, "clean": 0, "other": 0}
    for n, url in enumerate(srcs, 1):
        path = tmp / (hashlib.sha1(url.encode()).hexdigest()[:16] + Path(url.split("?")[0]).suffix.lower())
        try:
            r = s.get(url, timeout=20)
            r.raise_for_status()
            path.write_bytes(r.content)
            verdict, why = det.check(str(path))
        except Exception as exc:
            verdict, why = "error", [str(exc)[:120]]
        checks["images"][url] = verdict
        stats["scanned"] += 1
        stats[verdict if verdict in stats else "other"] += 1
        path.unlink(missing_ok=True)
        if n % 100 == 0:
            nas.save_json(CHECKS, checks)
            nas.log("img", n, "/", len(srcs), stats)
        time.sleep(0.1)
    nas.save_json(CHECKS, checks)
    allow = sorted(u for u, v in checks["images"].items() if v == "clean")
    ALLOW.write_text(json.dumps({"version": 1, "updated": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                                 "detector": "Apple Vision + YOLO11m", "allow": allow},
                                ensure_ascii=False, indent=0), encoding="utf-8")
    total = dict(person=sum(v == "person" for v in checks["images"].values()),
                 clean=len(allow), scanned=len(checks["images"]))
    nas.log("完了", stats, total)


if __name__ == "__main__":
    main()
