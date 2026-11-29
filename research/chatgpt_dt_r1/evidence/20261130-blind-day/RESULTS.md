# 2026年11月30日のDT-R1結果非参照検証

全国の公式台帳35レースを対象に、凍結DT-R1 `chatgpt-dt-r1` と認証済みの出走資料・前日までの公式選手履歴を用いる。入力時刻は実行時刻と各レースの締切15分前の早い方に固定し、対象日の着順を取り込む前に予想を暗号化する。 [入力時刻の修正](https://github.com/haji84/RACE-AI/pull/518) · [一括予想の実行](https://github.com/haji84/RACE-AI/actions/runs/46284792196)

公式事前資料30件を確認した。取得した30件の締切は11:02〜20:27 JST。予想保留の対象は奈良1R・9R、玉野9R、小倉3R・8R。公式並びの分類と図が一致しない資料が3件、競り・多段表示を既存の認証経路で扱えない資料が2件だった。5件は登録35件の分母に含める。 [最後の公式取得と独立読戻し](https://github.com/haji84/RACE-AI/actions/runs/46283810486) · [資料の固定索引](official-input-readiness.json) · [取得の理由別集計](final-input-capture.json) · [保留枠の照合](public-source-holds.json)

01:44:19 JST、30レースの予想を暗号化して固定した。固定前の対象日結果の読取りは0件。保護実行のログに残った固定時刻と2つのハッシュを、GitHubから読み戻した集計と暗号原本に照合した。モデルSHA-256は `5e022092a35c0258954090c6f3d0f8fa14f03f22511b28d6aa9183f5a38c381c`。暗号原本SHA-256は `3a6076fe21e9038d4cef3bd1b54bbfe2d7ec68fb3e84151df2e9ba2400673307`。 [固定集計](freeze-receipt.json) · [暗号原本](frozen-forecast.sealed.json)

三連単は上位候補の累積予測確率が20%に達する最小点数を選び、上限は12点。実績は1〜8点、合計131点、平均4.37点だった。

| 三連単の点数 | 1点 | 2点 | 3点 | 4点 | 5点 | 6点 | 7点 | 8点 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| レース数 | 1 | 6 | 5 | 3 | 6 | 3 | 5 | 1 |

## 公式結果の照合

01:48 JST、別ランナーで暗号原本を復元し、固定時刻、ハッシュ、登録35件、予想30件、保留5件、買い目点数分布が元の実行と一致することを確認した。この時点では公式着順が0件で、30レースすべてが結果待ち。 [独立復元の実行](https://github.com/haji84/RACE-AI/actions/runs/46285860771) · [独立復元の固定集計](independent-original-readback.json)

予想済みの最終締切20:27 JST以降、既存の公式取得で着順が保全された後に、同じ実行IDの暗号原本で三連単の固定1・2・4・9・12点、二車単の固定1・2点および可変点数の成績を照合する。登録件数、予想件数、公式結果件数と共通採点件数を記録する。 [既存の公式取得と採点](https://github.com/haji84/RACE-AI/actions/workflows/keirin-result-live.yml)

```sh
gh workflow run keirin-result-live.yml -R haji84/RACE-AI --ref main \
  -f mode=dt-r1-official-blind-rescore \
  -f dossier_day=2026-11-30 -f dt_r1_producer_run=46284792196
```
