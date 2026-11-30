# DT-R1の選手別ライン役割・連係の実入力監査

11月30日22:27:34 JST、公式台帳35枠のうち、公式事前資料を認証して予想原本を固定していた30レースを検査した。2024〜2025年の54,709レースで学習した106特徴版と113特徴版を、所有者の保護実行で復号し、それぞれ学習時のモデルSHA-256と一致することを確認した。113特徴版の追加は、登録番号で対応付けた掲載役割、同じ相手との連係、前後順を区別した隣接の7列。公式原本と元の予想時刻に照合し、対象日より前の7日分から実際に使える履歴を数えた。 [事前に登録した条件](https://github.com/haji84/RACE-AI/blob/609bae11b209440a467162df26eeb65e6a9fc309/research/chatgpt_dt_r1/evidence/20261130-official-line-relationships/PROTOCOL.md) · [保護実行](https://github.com/haji84/RACE-AI/actions/runs/46426819687) · [集計の読戻し](nov30-official-input-audit.json)

| 公式履歴から取得できた入力 | 対象選手行 | 履歴が一つ以上あるレース |
| --- | ---: | ---: |
| 同じ掲載役割の成績 | 126/206 | — |
| 同じライン相手との成績 | 47/206 | 14/30 |
| 前後順も一致する隣接の成績 | 33/206 | 12/30 |

台帳外の28枠と台帳内で事前原本を欠く5枠は集計範囲から外れる。対象日の着順読取り、予想作成、外部データ追加取得、予想や学習状態の書込みは各0件。読み戻した集計のSHA-256は `440a606469b686dc80fb9b396cf73299cccb640b6c79ab57bd87629879d4342f`。この段階で確認したのは重みの復元と実入力の取得件数。 [11月30日の開催範囲と現行版の結果](../20261130-blind-day/RESULTS.md)

12月1日以降、未使用の最初の3適格開催日で現行凍結版、二年106特徴版、113特徴版の追加7列を0にした方式、113特徴版の公式履歴入り方式を比較する。既存の基準原本の実行IDが確定したら、最早締切15分前までに候補3方式の原本と別ランナーの読戻しを保全する。公式着順が保存された後に少点数の的中と確率の指標を照合する。主比較は同じ113特徴版の重みでの三連単1点。 [固定手順と終了条件](https://github.com/haji84/RACE-AI/blob/609bae11b209440a467162df26eeb65e6a9fc309/research/chatgpt_dt_r1/evidence/20261130-official-line-relationships/PROTOCOL.md)


## 保存済み出走資料での分布再計算

[PR #563](https://github.com/haji84/RACE-AI/pull/563) の統合版で、対象日の結果を読まず、11月30日の保存済み30出走資料から候補3方式の分布を再計算する監査を実行した。12月1日00:00:09 JSTに保護ジョブが `LINE_RELATIONSHIP_RUNTIME_UNVERIFIED` で終了した。GitHubから読み戻した集計のSHA-256は `d174dc65bb21ce2809783cf1838ffa1a6f9dcce17d9023a74e87ab3d568f0e2d`。重みと入力の監査まで実証済み。候補確率の再計算と照合はこの実行で確認できていない。再実行時は個別資料を出さず、失敗段階と完了件数を記録する。 [分布監査の保護実行](https://github.com/haji84/RACE-AI/actions/runs/46442831305) · [失敗の読戻し](nov30-replay-failure-readback.json)


12月1日00:26:14 JST、段階別診断を入れたmain `40f4c9d064e3ec53c6c3dd247ba00b06e6ece135` の保護実行は、基準原本と重みの復元を通過し、最初の出走資料の復元で停止した。完了した候補分布は0件。内部の失敗理由は未分類。既存の出典照合の段階と許可済み理由を使って、出走原本の取得、証跡の認証、過去履歴、入力投影、特徴追加を切り分ける。 [診断実行](https://github.com/haji84/RACE-AI/actions/runs/46449718039) · [診断の読戻し](nov30-card-replay-failure-readback.json)


12月1日00:35 JST、同じ固定索引の公式事前原本30件に対応する5実行を確認。所有者の既存GitHub CLIから作成・独立読戻しの証跡ZIPを各5件取得し、既存の証跡クライアントでジョブ・時刻・ZIPのSHA-256を照合した。個別出走資料の復号と対象結果の読取りは各0件。保護ランナーでの取得と分布計算は、出典の工程別診断を統合した後の実行46452253933で確認する。 [証跡ZIPの集計](nov30-original-source-bundles-readback.json) · [保護実行](https://github.com/haji84/RACE-AI/actions/runs/46452253933)

12月1日の公式出走資料取得は00時台の1要求で公式台帳を取得できず、認証済み原本は0件だった。公開参照も00:13 JSTの観測では未保存。次の実行は、当日の台帳と少なくとも1件の認証済み事前原本が保存された時点で対象数と締切を確認する。 [資料取得実行](https://github.com/haji84/RACE-AI/actions/runs/46445346710) · [12月1日の取得状況](../20261201-blind-day/official-source-readback.json)

## 次の実行

1. 対象日の公式事前資料を使った基準実行 `dt-r1-official-blind-day` と、公式台帳および最早締切を確認する。基準の暗号原本を取得でき、生成から別ランナー読戻しまで最早締切15分前に収まる日を対象にする。
2. `keirin-result-live.yml` の `dt-r1-official-line-relationship-freeze` に対象日と基準実行ID（`dt_r1_producer_run`）を渡す。成功したら別ランナーの `dt-r1-official-line-relationship-rescore` に新しい生成実行ID（`dt_r1_producer_run`）と元の基準実行ID（`dt_r1_blind_base_run`）を渡し、`LINE_RELATIONSHIP_PROSPECTIVE_READY_FOR_OFFICIAL_RESULTS` を締切15分前までに確認する。
3. 公式着順がGitHubの暗号索引に保存された後、同じ `rescore` モードに別ランナーの実行ID（`dt_r1_readback_run`）も渡す。登録、固定済み、共通採点、保留の各件数と、公開集計および確率採点の暗号ファイルのSHAを記録する。
