#!/usr/bin/env python3
"""NAS「ロケハン写真」→ YUMI-CHA ロケ地写真の同期 (scan → match → 人物除外 → 最適化 → 登録)。

- NAS (/Volumes/ロケハン写真) は読み取り専用。元ファイルの移動・削除・上書きは一切しない。
- #recycle / @eaDir / ドットファイル、書類・地図系トップフォルダ(MAP, 撮影関係, とりあえず)は対象外。
- ロケ地名(bulk_locations_master.csv / mymap_*.csv / locations_master.db)とフォルダ名を照合。
  確実な一致だけ登録し、同名異所などの曖昧なものは report の ambiguous に回す。
- 肖像権保護: Apple Vision(人体・顔・人物ラベル, タイル分割) と YOLO11m(person, conf>=0.10, 1280px)
  の両方で人物ゼロの写真だけ採用。判定不能・微妙なものも除外。書類・地図・スクショも除外。
- 長辺1200px WebP(q80)・EXIF/GPS除去のコピーを static/loc_photos/nas/<id>/ に置き、
  static/loc_photos/nas/manifest.json に登録(公開マニフェストに NAS のパスや作品名は載せない)。
- 判定済みファイルは state(既定: ~/yumicha-photo-staging/nas_sync_state.json)に記録し、次回はスキップ。

使い方:  ~/yumicha-photo-staging/venv/bin/python scripts/sync_nas_photos.py [--dry-run] [--recheck-published]
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import unicodedata
from collections import defaultdict
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
NAS = Path(os.environ.get("NAS_ROOT", "/Volumes/ロケハン写真"))
WORK = Path(os.environ.get("NAS_SYNC_WORK", str(Path.home() / "yumicha-photo-staging")))
OUT_DIR = REPO / "static" / "loc_photos" / "nas"
MANIFEST = OUT_DIR / "manifest.json"
STATE = WORK / "nas_sync_state.json"
REPORT = WORK / "nas_sync_report.json"
DETECTOR_SRC = REPO / "scripts" / "person_detect.swift"
DETECTOR_BIN = WORK / "tools" / "person_detect"
YOLO_WEIGHTS = WORK / "models" / "yolo11m.pt"

IMG_EXT = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp"}
SKIP_DIRS = {"#recycle", "@eaDir", "#snapshot", "@Recycle", "$RECYCLE.BIN", "System Volume Information"}
SKIP_TOP = {"MAP", "撮影関係", "とりあえず"}
PRIVATE_RE = re.compile(r"住宅・家|アパート|マンション|タワマン|グループホーム|シェアハウス|別荘|社宅|寮|自宅|個人宅|実家|号室|表札|ゴミ|事件|資料|書類|領収|台本|香盤|スケジュール|地図|MAP|マップ", re.I)
MAX_PHOTOS = int(os.environ.get("NAS_MAX_PHOTOS", "5"))       # 代表1 + サブ4 (容量予算 NAS_BUDGET_MB 内)
MAX_TRIES = int(os.environ.get("NAS_MAX_TRIES", "40"))        # 1ロケ地あたり判定する候補数の上限
LONG_EDGE = 1200
WEBP_Q = int(os.environ.get("NAS_WEBP_Q", "78"))
NONPHOTO_LABELS = {"document", "screenshot", "text", "map", "diagram", "chart", "paper", "receipt",
                   "handwriting", "illustrations", "cartoon", "printed_page"}

GENERIC = set("""
会社 オフィス 事務所 ビル 喫茶店 カフェ 居酒屋 レストラン 飲食店 焼肉店 焼肉屋 定食屋 食堂 蕎麦屋 寿司 寿司屋 バー スナック
ホール 宴会場 イベント会場 結婚式場 スタジオ ハウススタジオ 病院 クリニック 学校 高校 中学校 小学校 大学 公園 神社 寺 駅 ホテル 旅館
マンション アパート 豪邸 一軒家 住宅 屋上 駐車場 倉庫 工場 外観 内観 室内 店舗 店 道 道路 橋 トンネル 河川敷 海 山 森 川 港 空港
商店街 公民館 体育館 教室 会議室 ロビー 廊下 階段 トイレ 屋外 屋内 その他 決定 候補 写真 ロケハン ロケ地 ロケハン写真 整理 雑居ビル
平日相談可能 空きテナント テナント エントランス 昔の豪邸 デパート 百貨店 リハ室 リハーサル室 近辺 周辺 付近 横 前 裏
""".split())
PREFS = ("北海道 青森 岩手 宮城 秋田 山形 福島 茨城 栃木 群馬 埼玉 千葉 東京 神奈川 新潟 富山 石川 福井 山梨 長野 岐阜 静岡 "
         "愛知 三重 滋賀 京都 大阪 兵庫 奈良 和歌山 鳥取 島根 岡山 広島 山口 徳島 香川 愛媛 高知 福岡 佐賀 長崎 熊本 大分 宮崎 "
         "鹿児島 沖縄").split()

# 社のロケ地は関東圏中心。圏外の同名ロケ地はパス中の地名で確認できた時だけ採用する
KANTO_RE = r"^(?:東京都|神奈川県|埼玉県|千葉県|茨城県|栃木県|群馬県|山梨県|静岡県)?[^都道府県]*$|^(?:東京都|神奈川県|埼玉県|千葉県|茨城県|栃木県|群馬県|山梨県|静岡県)"
PUNCT_RE = re.compile(r"[\s\u3000・･,、。.．()（）\[\]［］「」『』【】<>〈〉《》\-‐－―~〜～_/／＠@!！?？'\"’”&＆#＃:：;；+＋*＊]+")
CORP_RE = re.compile(r"株式会社|有限会社|合同会社|一般社団法人|公益財団法人|一般財団法人|\(株\)|（株）|㈱|㈲")
SPLIT_RE = re.compile(r"[\s\u3000＠@/／、,（）()「」【】]+")


def norm(text: str) -> str:
    s = unicodedata.normalize("NFKC", str(text or "")).lower()
    s = CORP_RE.sub("", s)
    return PUNCT_RE.sub("", s)


def name_keys(name: str) -> list[str]:
    """公開マニフェスト用のハッシュ化キー。app.py の nas_photo_keys() と同じ規則。"""
    raw = unicodedata.normalize("NFKC", str(name or ""))
    variants = [raw, re.sub(r"[(（][^)）]*[)）]", "", raw),
                re.sub(r"^(?:東京都|北海道|(?:京都|大阪)府|.{2,3}県)?(?:[一-龥]{1,6}[市区町村]){1,2}[の\s]+", "", raw)]
    out = []
    for v in variants:
        n = norm(v)
        if len(n) >= 2:
            h = hashlib.sha1(("yumicha:" + n).encode("utf-8")).hexdigest()[:16]
            if h not in out:
                out.append(h)
    return out


def city_of(address: str) -> str:
    a = unicodedata.normalize("NFKC", str(address or "")).replace(" ", "")
    a = re.sub(r"^〒?\d{3}-?\d{4}", "", a.lstrip("〒"))
    m = re.match(r"(東京都|北海道|(?:京都|大阪)府|.{2,3}県)?(.+?[市区町村郡])", a)
    if not m:
        return ""
    return (m.group(1) or "") + m.group(2)


def log(*args):
    print(time.strftime("%H:%M:%S"), *args, flush=True)


# ---------------------------------------------------------------- ロケ地インデックス
def load_locations() -> dict:
    idx: dict = defaultdict(lambda: {"names": set(), "cities": set()})

    def add(name, address):
        name = str(name or "").strip()
        n = norm(name)
        if len(n) < 2:
            return
        e = idx[n]
        e["names"].add(name)
        c = city_of(address)
        if c:
            e["cities"].add(c)

    for path in [REPO / "bulk_locations_master.csv", *sorted(REPO.glob("mymap_*.csv"))]:
        try:
            with open(path, encoding="utf-8-sig", newline="") as f:
                for row in csv.DictReader(f):
                    add(row.get("ロケ地名"), row.get("住所") or row.get("住所 / 所在地") or "")
        except Exception as exc:
            log("skip", path.name, exc)
    db = REPO / "locations_master.db"
    if db.exists():
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            for name, address in con.execute(
                "select location_name, address from locations where location_name is not null"
            ):
                add(name, address)
            con.close()
        except Exception as exc:
            log("db skip", exc)
    return idx


# ---------------------------------------------------------------- NAS スキャン
def scan_nas(file_list):
    out = []
    if file_list and Path(file_list).exists():
        for line in open(file_list, encoding="utf-8", errors="replace"):
            rel = line.strip()
            if rel.startswith("./"):
                rel = rel[2:]
            if Path(rel).suffix.lower() in IMG_EXT:
                out.append((rel, 0, 0.0))
        return out
    for root, dirs, files in os.walk(NAS):
        rel_root = os.path.relpath(root, NAS)
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")
                   and not (rel_root == "." and d in SKIP_TOP)]
        for fn in files:
            if fn.startswith(".") or Path(fn).suffix.lower() not in IMG_EXT:
                continue
            full = os.path.join(root, fn)
            try:
                st = os.stat(full)
            except OSError:
                continue
            out.append((os.path.relpath(full, NAS), st.st_size, st.st_mtime))
    return out


# ---------------------------------------------------------------- 照合
def match_component(comp: str, path_text: str, idx):
    """戻り値 (status, key, name, reason)。status = high / ambiguous。"""
    comp_n = unicodedata.normalize("NFKC", comp)
    tokens = [t for t in SPLIT_RE.split(comp_n) if t]
    cands = []
    whole = norm(comp)
    if whole in idx and len(whole) >= 3 and whole not in GENERIC:
        cands.append((whole, "フォルダ名完全一致"))
    for t in tokens:
        n = norm(t)
        if len(n) < 3 or t in GENERIC or n in GENERIC or t in PREFS or re.fullmatch(r"[0-9a-z]{1,3}", n):
            continue
        if re.fullmatch(r".{1,3}[市区町村]", t):
            continue
        if n in idx:
            cands.append((n, f"トークン一致「{t}」"))
    seen = {}
    for n, why in cands:
        seen.setdefault(n, why)
    if not seen:
        return None
    if len(seen) > 1:
        keys = sorted(seen, key=len, reverse=True)
        if all(k in keys[0] for k in keys[1:]):
            seen = {keys[0]: seen[keys[0]]}
        else:
            return ("ambiguous", "|".join(keys), "/".join(keys), "複数ロケ地名に一致")
    n, why = next(iter(seen.items()))
    whole_hit = why == "フォルダ名完全一致"
    e = idx[n]
    # 「日野市」と「東京都日野市」は同一扱い(都道府県を外した市区町村名で比較)
    by_local = {}
    for c in sorted(e["cities"], key=len, reverse=True):
        local_c = re.sub(r"^(?:東京都|北海道|(?:京都|大阪)府|.{2,3}県)", "", c)
        by_local.setdefault(local_c, c)
    cities = sorted(by_local.values())
    name = sorted(e["names"], key=len)[0]
    hint = unicodedata.normalize("NFKC", path_text)
    hits = []
    for c in cities:
        parts = [p for p in re.split(r"(?<=[都道府県])", c) if p]
        local = re.sub(r"[市区町村郡]$", "", parts[-1]) if parts else ""
        if local and len(local) >= 2 and local in hint:
            hits.append(c)
    if len(hits) == 1:
        return ("high", n + "@" + hits[0], name, why + f"・所在地をパス中の地名で確認 {hits[0]}")
    if len(cities) > 1:
        return ("ambiguous", n, name, why + f"・同名が{len(cities)}地域 ({', '.join(cities[:4])})")
    if len(n) <= 3:
        return ("ambiguous", n, name, why + "・短い名前で所在地をパスから確認できない")
    if cities and not re.match(KANTO_RE, cities[0]):
        return ("ambiguous", n, name, why + f"・所在地 {cities[0]} が関東圏外でパスから確認できない")
    if not whole_hit and len(n) < 6:
        return ("ambiguous", n, name, why + "・部分一致の短い名前で所在地をパスから確認できない")
    if not whole_hit and cities and len(n) < 8:
        return ("ambiguous", n, name, why + f"・部分一致で所在地 {cities[0]} をパスから確認できない")
    return ("high", n + "@" + (cities[0] if cities else ""), name,
            why + (f"・所在地 {cities[0]}" if cities else "・社内アーカイブ登録名"))


JUNK_NAME_RE = re.compile(
    r"^\d{1,4}[_\s.-]|様|daytime|nighttime|images|selected|dcim|^img|^dsc|^\d+$|^[0-9a-z_\-]{1,6}$|^新しいフォルダ|^無題|未整理|folder-?\d|候補|_\d{3,4}$|[①-⑳]|劇用|いえ$|宅$",
    re.I)


def match_dirs(files, idx):
    by_dir = defaultdict(list)
    for rel, size, mtime in files:
        parts = rel.split("/")
        if parts[0] in SKIP_TOP or any(p in SKIP_DIRS or p.startswith(".") for p in parts):
            continue
        by_dir[os.path.dirname(rel)].append((rel, size, mtime))
    matched = defaultdict(lambda: {"name": "", "reason": "", "sources": set(), "files": []})
    ambiguous = {}
    for d, items in by_dir.items():
        comps = d.split("/")
        if PRIVATE_RE.search(d):
            continue
        result = None
        for i in range(len(comps) - 1, 0, -1):
            if JUNK_NAME_RE.search(unicodedata.normalize("NFKC", comps[i]).strip()):
                continue
            if comps[0] == "カテゴリー" and i < 3:   # カテゴリー/大分類/小分類 はジャンル名なので照合しない
                break
            r = match_component(comps[i], d, idx)
            if r:
                result = (r, "/".join(comps[: i + 1]))
                break
        if not result:
            continue
        (status, key, name, reason), src = result
        if status != "high":
            a = ambiguous.setdefault(src, {"folder": src, "candidate": name, "reason": reason, "images": 0})
            a["images"] += len(items)
            continue
        m = matched[key]
        m["name"] = name
        m["reason"] = reason
        m["sources"].add(src)
        m["files"].extend(items)
    return matched, ambiguous


# ---------------------------------------------------------------- 人物検出
def ensure_detector():
    DETECTOR_BIN.parent.mkdir(parents=True, exist_ok=True)
    if not DETECTOR_BIN.exists() or DETECTOR_BIN.stat().st_mtime < DETECTOR_SRC.stat().st_mtime:
        subprocess.run(["swiftc", "-O", str(DETECTOR_SRC), "-o", str(DETECTOR_BIN)], check=True)


class Detector:
    """Apple Vision + YOLO11m の二重チェック。どちらかが人物を見つけたら除外。"""

    def __init__(self):
        ensure_detector()
        from ultralytics import YOLO
        YOLO_WEIGHTS.parent.mkdir(parents=True, exist_ok=True)
        cwd = os.getcwd()
        os.chdir(YOLO_WEIGHTS.parent)
        self.yolo = YOLO(YOLO_WEIGHTS.name)
        os.chdir(cwd)
        try:
            import torch
            self.device = "mps" if torch.backends.mps.is_available() else "cpu"
        except Exception:
            self.device = "cpu"

    def vision(self, paths):
        """Swift の Vision 判定プロセスを常駐させ、1行ずつ問い合わせる。"""
        out = {}
        for path in paths:
            for attempt in range(2):
                try:
                    if getattr(self, "_proc", None) is None or self._proc.poll() is not None:
                        self._proc = subprocess.Popen([str(DETECTOR_BIN)], stdin=subprocess.PIPE,
                                                      stdout=subprocess.PIPE, text=True, bufsize=1)
                    self._proc.stdin.write(path.replace("\n", " ") + "\n")
                    self._proc.stdin.flush()
                    line = self._proc.stdout.readline()
                    d = json.loads(line)
                    out[path] = d
                    break
                except Exception:
                    try:
                        self._proc.kill()
                    except Exception:
                        pass
                    self._proc = None
        return out

    def yolo_people(self, path):
        r = self.yolo.predict(path, conf=0.10, classes=[0], imgsz=1280, verbose=False, device=self.device)[0]
        return [round(float(c), 3) for c in r.boxes.conf]

    def check(self, path):
        """('clean'|'person'|'nonphoto'|'error', reasons)。迷ったら除外側。"""
        v = self.vision([path]).get(path)
        if not v or v.get("error"):
            return "error", ["読込不可"]
        if v.get("person"):
            return "person", ["vision:" + ",".join(v.get("reasons", []))]
        labels = {str(x).split(":")[0] for x in v.get("labels", [])}
        if labels & NONPHOTO_LABELS:
            return "nonphoto", ["labels:" + ",".join(sorted(labels & NONPHOTO_LABELS))]
        try:
            ys = self.yolo_people(path)
        except Exception as exc:
            return "error", [f"yolo:{exc}"]
        if ys:
            return "person", [f"yolo:{ys}"]
        return "clean", []


# ---------------------------------------------------------------- 最適化
def to_webp(src, dst):
    from PIL import Image, ImageOps
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
    except Exception:
        pass
    with Image.open(src) as im:
        im = ImageOps.exif_transpose(im)
        im = im.convert("RGB")
        im.thumbnail((LONG_EDGE, LONG_EDGE), Image.LANCZOS)
        Path(dst).parent.mkdir(parents=True, exist_ok=True)
        im.save(dst, "WEBP", quality=WEBP_Q, method=6)  # exif を渡さない = EXIF/GPS 除去
    return Path(dst).stat().st_size


def loc_id(key):
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]


def spread(items, n):
    if len(items) <= n:
        return items
    step = len(items) / n
    return [items[int(i * step)] for i in range(n)]


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


# 既存の自社写真(static/loc_photos/*.jpg)と元写真フォルダ(repo の photos/)の対応
LEGACY = {
    "jsol.jpg": "JSOL＠会社",
    "wework.jpg": "WEWORK＠会社",
    "quartz-gallery-shibuya.jpg": "クォーツギャラリー　渋谷",
    "legaseed-shinagawa.jpg": "レガシード　会社　オフィス　品川　平日相談可能",
    "sumitomo-shinjuku-grand-tower.jpg": "住友　新宿グランドタワー",
    "kitaaoyama-world.jpg": "北青山ワールド社　ビル　空きテナント",
}


def replace_legacy(det, filename, stats):
    """人物ありで外した既存写真を、同じロケ地の人物なし写真で差し替える(800px JPEG, EXIF除去)。"""
    from PIL import Image, ImageOps
    folder = LEGACY.get(filename)
    src_dir = REPO / "photos" / folder if folder else None
    if not src_dir or not src_dir.exists():
        return ""
    for src in sorted(src_dir.iterdir(), key=lambda p: p.name):
        if src.suffix.lower() not in {".jpg", ".jpeg", ".png"}:
            continue
        verdict, _ = det.check(str(src))
        stats["legacy_candidates_scanned"] += 1
        if verdict != "clean":
            continue
        dst = REPO / "static" / "loc_photos" / filename
        with Image.open(src) as im:
            im = ImageOps.exif_transpose(im).convert("RGB")
            im.thumbnail((800, 800), Image.LANCZOS)
            im.save(dst, "JPEG", quality=82, optimize=True, progressive=True)
        return src.name
    return ""


def recheck_published(det, manifest, stats):
    """公開済み画像(static/loc_photos 配下)を全件再スキャンし、人物ありはファイルとマニフェストから外す。"""
    removed = []
    for p in sorted((REPO / "static" / "loc_photos").rglob("*")):
        if p.suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp"}:
            continue
        verdict, why = det.check(str(p))
        stats["published_scanned"] += 1
        if verdict == "clean":
            continue
        rel = "app/" + str(p.relative_to(REPO))
        removed.append({"file": str(p.relative_to(REPO)), "verdict": verdict, "reasons": why})
        p.unlink()
        if p.parent == REPO / "static" / "loc_photos":
            removed[-1]["replaced_with"] = replace_legacy(det, p.name, stats) or "(代替ビジュアルへフォールバック)"
        for loc in manifest.get("locations", []):
            if rel in loc.get("photos", []):
                loc["photos"].remove(rel)
    manifest["locations"] = [l for l in manifest.get("locations", []) if l.get("photos")]
    stats["published_removed"] = len(removed)
    return removed


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="照合だけして画像は作らない")
    ap.add_argument("--recheck-published", action="store_true", help="公開済み画像を全件人物再スキャン")
    ap.add_argument("--file-list", help="事前に作った NAS ファイル一覧(相対パス)を使う")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    if not NAS.exists():
        log("NAS が見つかりません:", NAS)
        sys.exit(2)
    stats = defaultdict(int)
    idx = load_locations()
    log("ロケ地名", len(idx))
    files = scan_nas(args.file_list)
    log("NAS 画像", len(files))
    stats["nas_images"] = len(files)
    matched, ambiguous = match_dirs(files, idx)
    log("一致ロケ地", len(matched), "曖昧フォルダ", len(ambiguous))

    report = {"matched": [], "ambiguous": sorted(ambiguous.values(), key=lambda x: -x["images"]),
              "removed_published": []}
    if args.dry_run:
        for key, m in sorted(matched.items(), key=lambda kv: kv[1]["name"]):
            report["matched"].append({"key": key, "name": m["name"], "reason": m["reason"],
                                      "sources": sorted(m["sources"]), "images": len(m["files"])})
        save_json(REPORT.with_name("nas_sync_dryrun.json"), report)
        log("dry-run 完了")
        return

    state = load_json(STATE, {"files": {}})
    manifest = load_json(MANIFEST, {"version": 1, "locations": []})
    det = Detector()
    if args.recheck_published:
        report["removed_published"] = recheck_published(det, manifest, stats)
    by_id = {l["id"]: l for l in manifest.get("locations", [])}

    tmp_dir = WORK / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    items = sorted(matched.items(), key=lambda kv: kv[1]["name"])
    if args.limit:
        items = items[: args.limit]
    budget = int(float(os.environ.get("NAS_BUDGET_MB", "220")) * 1024 * 1024)
    used = sum(p.stat().st_size for p in OUT_DIR.rglob("*.webp")) if OUT_DIR.exists() else 0
    rows = {}
    # 1周目: 全ロケ地に代表写真1枚 → 2周目: 容量予算内でサブ写真を MAX_PHOTOS 枚まで
    for target in (1, MAX_PHOTOS):
        for n_loc, (key, m) in enumerate(items, 1):
            lid = loc_id(key)
            entry = by_id.get(lid) or {"id": lid, "photos": []}
            city = key.split("@", 1)[1] if "@" in key else ""
            entry.update({"keys": name_keys(m["name"]), "city": city})
            entry.pop("name", None)
            entry["photos"] = [p for p in entry["photos"] if (REPO / p[4:]).exists()]
            have = len(entry["photos"])
            files_sorted = sorted({f[0]: f for f in m["files"]}.values(), key=lambda f: f[0])
            files_sorted.sort(key=lambda f: (Path(f[0]).suffix.lower() not in {".jpg", ".jpeg"}, f[0]))
            tries = 0
            for rel, size, mtime in spread(files_sorted, MAX_TRIES * 2):
                if have >= target or tries >= MAX_TRIES or (target > 1 and used >= budget):
                    break
                st = state["files"].get(rel)
                if st and st.get("verdict") in {"person", "nonphoto", "error", "small", "published"}:
                    continue
                src = NAS / rel
                tries += 1
                stats["scanned"] += 1
                check_path = src
                if src.suffix.lower() in {".heic", ".heif"}:
                    tmp = tmp_dir / (loc_id(rel) + ".jpg")
                    subprocess.run(["sips", "-s", "format", "jpeg", str(src), "--out", str(tmp)], capture_output=True)
                    check_path = tmp
                try:
                    if os.path.getsize(check_path) < 40_000:
                        state["files"][rel] = {"verdict": "small"}
                        stats["excluded_small"] += 1
                        continue
                except OSError:
                    state["files"][rel] = {"verdict": "error"}
                    stats["excluded_error"] += 1
                    continue
                verdict, why = det.check(str(check_path))
                if verdict != "clean":
                    state["files"][rel] = {"verdict": verdict, "reasons": why}
                    stats["excluded_" + verdict] += 1
                    continue
                n = 1
                while (OUT_DIR / lid / f"{n}.webp").exists():
                    n += 1
                dst = OUT_DIR / lid / f"{n}.webp"
                try:
                    size_out = to_webp(check_path, dst)
                except Exception as exc:
                    state["files"][rel] = {"verdict": "error", "reasons": [str(exc)]}
                    stats["excluded_error"] += 1
                    continue
                used += size_out
                stats["bytes_added"] += size_out
                have += 1
                web = "app/" + str(dst.relative_to(REPO))
                entry["photos"].append(web)
                state["files"][rel] = {"verdict": "published", "photo": web}
                stats["published_new"] += 1
            if entry["photos"]:
                by_id[lid] = entry
            rows[lid] = {"id": lid, "name": m["name"], "city": city, "reason": m["reason"],
                         "sources": sorted(m["sources"]), "nas_images": len(m["files"]),
                         "photos": len(entry["photos"])}
            if n_loc % 10 == 0:
                save_json(STATE, state)
                save_json(MANIFEST, {"version": 1, "updated": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                                     "locations": sorted((l for l in by_id.values() if l.get("photos")),
                                                         key=lambda l: l["id"])})
                log(f"pass{target} {n_loc}/{len(items)}", m["name"], len(entry["photos"]), f"{used/1e6:.0f}MB")
        if MAX_PHOTOS <= 1:
            break
    if not args.limit:
        # 照合ルール変更などで一致しなくなったロケ地は公開から外す(生成コピーのみ削除。NAS は触らない)
        import shutil
        live = {loc_id(k) for k, _ in items}
        for lid in [k for k in by_id if k not in live]:
            by_id.pop(lid, None)
            stats["pruned_locations"] += 1
        for d in OUT_DIR.iterdir() if OUT_DIR.exists() else []:
            if d.is_dir() and d.name not in by_id:
                shutil.rmtree(d)
    report["matched"] = sorted(rows.values(), key=lambda r: r["name"])
    stats["total_bytes_public"] = used

    manifest = {"version": 1, "updated": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "locations": sorted((l for l in by_id.values() if l.get("photos")), key=lambda l: l["id"])}
    save_json(MANIFEST, manifest)
    save_json(STATE, state)
    report["stats"] = dict(stats)
    save_json(REPORT, report)
    log("完了", json.dumps(dict(stats), ensure_ascii=False))


if __name__ == "__main__":
    main()
