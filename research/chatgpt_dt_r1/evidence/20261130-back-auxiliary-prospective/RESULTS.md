# 最終バック補助学習の11月30日独立比較

2025年10〜12月の6,536レースで学習した二つのDT-R1を再読込する。対照は着順のみ、候補は着順と最終バック先頭の補助損失0.25。両方の推論には競走得点の相対値、脚質3列、並びの3列、ライン先頭同士の相対得点差の8列を用いる。現行の比較対象は11月30日分の保存済みDT-R1原本。 [学習結果](../20261129-archive-back-leader-auxiliary/RESULTS.md) · [結果公開前に固定した比較条件](https://github.com/haji84/RACE-AI/issues/67#issuecomment-7262570191)

学習時のモデルSHA-256と一致した二方式の重みを、既存の所有者公開鍵で暗号化した。暗号ファイルのSHA-256は `17b037a2ff96119060c9e5dc59ff31cb7fdb7fb638b397ca158fb625c35b0de1`。5月の固定アーカイブから取得した12出走表について、学習時と現在のコードで全24分布と特徴量のハッシュが一致した。互換確認に着順は使用していない。 [暗号化した重み](research-models.sealed.json) · [互換検査](archive-numerical-parity.json)

全国登録35件のうち、現行版が通常の公式資料を認証済みの30件を対象とする。公式資料、出走車番、入力基準時刻を現行版の暗号原本に照合し、最早締切の15分前（10:47 JST）までに比較用予想の暗号保存と読戻しを確認する。公式着順が保全された後は固定点数で同じレースを採点し、三連単・二車単1点のペア別集計と確率のLog Lossを記録する。11月30日の成績は独立比較の初日として扱う。 [比較元の保護実行](https://github.com/haji84/RACE-AI/actions/runs/46284792196) · [全35件の予想記録](../20261130-blind-day/RESULTS.md)

## 11月30日に固定した比較用予想

06:22:00 JST、保護実行で従来学習の二方式を復元し、固定した公式資料30件から比較用予想を生成した。対象日結果の読取りは0件。暗号ファイルのSHA-256 `bc8b2d47d2f31248201830571cad7be2a9b1b039028bd3101a4f3cc11281393e`、サーバー側の保全完了06:22:07 JST、比較元の公式資料を固定した索引 `87072c37551bc297bab7986b55a0b8273486a81c` をGitHubから読み戻した。 [保護実行](https://github.com/haji84/RACE-AI/actions/runs/46311174179) · [安全な集計](forecast-freeze.json) · [暗号原本](forecasts.sealed.json)

06:25:37 JST、別の保護ランナーが同じ版 `734f06107e6f8c1920e81c8bccf07ff2b6fd245b` で暗号原本を復元し、2モデルと現行版に共通の30件を確認した。対象日結果の読取りは0件。最早締切の15分前である10:47 JSTより4時間以上早く読戻しが完了した。 [独立読戻しの実行](https://github.com/haji84/RACE-AI/actions/runs/46311814107) · [保存済みの読戻し集計](independent-readback.json)

公式着順が保全され次第、採点で生成と独立読戻しの実行IDを使う。

```sh
gh workflow run keirin-result-live.yml -R haji84/RACE-AI --ref main \
  -f mode=dt-r1-official-back-auxiliary-rescore -f dossier_day=2026-11-30 \
  -f dt_r1_producer_run=46311174179 -f dt_r1_readback_run=46311814107
```
