アーティストYUMITAの20年間の現場の汗、判断、知恵を、1秒で。


## NAS ロケハン写真の自動紐付け（scripts/sync_nas_photos.py）

UGREEN NAS `/Volumes/ロケハン写真` のロケハン写真を、YUMI-CHA のロケ地カードに代表写真＋サブ写真として表示します。

- **NAS は読み取り専用**。元ファイルの移動・削除・上書きは一切しません。`#recycle` / `@eaDir` / ドットファイル、書類・地図系フォルダ（MAP・撮影関係・とりあえず）、個人宅・住宅系フォルダ（自宅・号室・アパート・マンション等）は対象外。
- **照合**: ロケ地名（`bulk_locations_master.csv` / `mymap_*.csv` / `locations_master.db`）とフォルダ名を全角半角・空白・「株式会社」などを正規化して照合。同名が複数地域にある・名前が短い・部分一致で所在地が確認できないものは登録せず、レポートの `ambiguous` に回します。
- **肖像権保護（人物除外）**: 全候補画像を Apple Vision（人体検出＋2×2タイル・顔検出・人物ラベル分類）と YOLO11m（person, conf≥0.10, 1280px）の両方にかけ、どちらかが少しでも人物を検出したら除外。読めない画像・書類／地図／スクショも除外。
- **最適化**: 長辺1200px・WebP(q78)・EXIF/GPS 除去のコピーを `static/loc_photos/nas/<id>/N.webp` に出力。`static/loc_photos/nas/manifest.json` に登録（施設名は平文で置かず、正規化名のハッシュで照合）。
- **容量**: 1周目で全ロケ地に代表写真1枚、2周目で容量予算（`NAS_BUDGET_MB`, 既定220MB）内でサブ写真を `NAS_MAX_PHOTOS`（既定5）枚まで。
- **差分実行**: 判定済みファイルは `~/yumicha-photo-staging/nas_sync_state.json` に記録し、次回はスキップ。結果は `~/yumicha-photo-staging/nas_sync_report.json`（一致一覧・曖昧一覧・除外件数）。
- **表示の優先順**: NAS写真 > 既存の自社写真(static/loc_photos/*.jpg) > Street View(キー設定時) > 人物チェック済みの Wikipedia 画像 > シーン別の代替ビジュアル。写真が無いロケ地は代替ビジュアルのまま（リンク切れなし）。

### 実行方法（Mac mini）

```bash
cd ~/Desktop/location_ai
# 初回のみ: python3 -m venv ~/yumicha-photo-staging/venv && ~/yumicha-photo-staging/venv/bin/pip install ultralytics pillow pillow-heif requests
~/yumicha-photo-staging/venv/bin/python scripts/sync_nas_photos.py --dry-run          # 照合結果だけ確認
~/yumicha-photo-staging/venv/bin/python scripts/sync_nas_photos.py --recheck-published  # 同期＋公開済み画像の人物再スキャン
~/yumicha-photo-staging/venv/bin/python scripts/scan_wiki_photos.py                     # Wikipedia 画像の人物チェック → wiki_photo_allowlist.json
git add static/loc_photos wiki_photo_allowlist.json && git commit -m "NAS写真を同期" && git push   # Streamlit Cloud に自動デプロイ
```

`--recheck-published` は `static/loc_photos` 配下の公開済み画像を全件再スキャンし、人物が写っていれば削除してマニフェストから外します（既存の自社写真は repo の `photos/` から人物なしの写真に差し替え）。毎週日曜21時ごろの定期同期でもこの順で実行します。
