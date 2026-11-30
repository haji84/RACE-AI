# 2026年12月1日のDT-R1出走資料

00:44 JST、既存の公式取得ワークフローが開催表の最初のGETをHTTP 200で受理した。表示月が12月と一致せず、公式台帳と公式出走原本は各0件。00:44:56 JSTに公開参照の当日分もGitHub未保存だった。初回取得と、取得・照合の数を保った診断版の2実行を確認した。 [初回取得](official-source-readback.json) · [月不一致の固定集計](official-calendar-month-hold-readback.json) · [00:44の取得実行](https://github.com/haji84/RACE-AI/actions/runs/46452961245)

公開開催一覧では、玉野・奈良・小田原・四日市・豊橋・岐阜・広島・熊本・立川の9会場を確認した。開催一覧のリンク先の結果は開かなかった。公式台帳がないためDT-R1の当日予想は0件。月を指定する通信は現行の公式取得の許可条件に含まれない。通常の公式取得が12月の開催表を取得し、公式出走原本を固定した時点で対象を照合する。 [12月1日の公開開催一覧](https://keirin.kdreams.jp/kaisai/2026/12/01/) · [公式取得の許可条件](https://github.com/haji84/RACE-AI/blob/1e617fcf7bbf0c6a62afdc77a54605c85ce94956/docs/KEIRIN_OFFICIAL_SOURCE_CONTINUATION_20261121.md#許可する既存経路)

01:02:55 JSTの通常取得でも開催表の表示月不一致を確認した。公式開催表の1件の要求はHTTP 200、拒否なし。公式台帳・公式出走原本は各0件。01:03:32 JSTのGitHub公開参照は未保存。次は通常の取得が12月の公式台帳を保存した時点で再開する。 [01:02の取得実行](https://github.com/haji84/RACE-AI/actions/runs/46456861823) · [受領集計](official-calendar-month-hold-0100-readback.json)

01:10 JST、公式取得ワークフローが有効で、mainの定期設定が10分間隔であることをGitHubで照合した。実行履歴で最新の定期イベントは前日21:23 JSTで、公式取得ジョブは21:24 JSTに完了。当日の01:02 JSTの月不一致は既存の手動実行で確認した。次に実際に作られる定期取得の実行IDと、保存された当日台帳を確認する。 [定期実行の照合](official-capture-schedule-readback.json) · [最新定期実行](https://github.com/haji84/RACE-AI/actions/runs/46418099660)

01:48 JST、日付変更後の定期起動が記録されていなかったため、既存の公式取得を同じ権限で1回実行した。開催表1要求はHTTP 200、拒否なし。表示月不一致を再確認し、12月1日の公式台帳と出走原本は各0件だった。01:49:50 JSTのGitHub読戻しでも当日台帳・公開参照は未保存。次の通常取得で当日の公式出走原本が固定された枠から結果非参照予想に進む。 [取得実行](https://github.com/haji84/RACE-AI/actions/runs/46465605319) · [固定受領集計](official-calendar-month-hold-0148-readback.json)

## サイト用出走資料から作成した83レースの予想

06:21:18 JST、サイト用の定期実行が当日取得したKドリームスの出走表で、観測した9会場83レースすべてのDT-R1予想を暗号保存した。固定前の当日着順の読取りは0件。二媒体の条件を満たした参考資料は66件。17件はKドリームスの並びの車番と実出走車番の整合条件を満たさなかった。DT-R1はこの17件も、出走車番と締切を確認した出走表から予想した。 [定期実行](https://github.com/haji84/RACE-AI/actions/runs/46515175482) · [保存ログと取得件数](site-forecast-producer.json) · [暗号原本の追加](https://github.com/haji84/RACE-AI/commit/662251b728b78191ea084f96c688fd7d04399f8e)

06:29 JST、別ランナーが83原本をすべて復号し、レースID、出走資料の暗号文との対応、固定時刻、凍結モデル、買い目の整合性を確認した。別ランナーも当日着順を読んでいない。モデルは `chatgpt-dt-r1`、SHA-256は `5e022092a35c0258954090c6f3d0f8fa14f03f22511b28d6aa9183f5a38c381c`。三連単の選定は上位組み合わせの累積予測確率20%を満たす最小点数で、上限12点。 [独立読戻し実行](https://github.com/haji84/RACE-AI/actions/runs/46516692334) · [読戻し集計](site-forecast-readback.json)

当日とmainのSHAを固定する予想専用起動は保護チェック後にmainへ反映した。今回の83件を保存したのは既存の定期実行で、予想専用起動の追加実行は行っていない。 [変更と保護チェック](https://github.com/haji84/RACE-AI/pull/576)

06:29 JST時点で公式台帳、公開出走者表、サイト用DT-R1買い目は未保存。83件はサイト用資料で観測できた分母として維持する。公開出走者表と確定着順の保存後、同じ生成実行 `46515175482@1` を既存の `dt-r1-note-score` に渡す。車番、締切、確定着順を確認できた共通レースを固定点数と実際の選定点数で採点する。 [公開結果の定期実行](https://github.com/haji84/RACE-AI/actions/workflows/keirin-public-site-results.yml) · [採点の入口](https://github.com/haji84/RACE-AI/actions/workflows/keirin-result-live.yml)

## 保存済みの入力と点数の照合

06:53 JST、同じ83原本の暗号文集合SHAを照合し、並びを使用した58件と並びが欠けた25件を確認した。25件はDT-R1の入力の状態を数えたもの。先の17件は二媒体の参考資料で並び車番の照合を保留した件数。保存した三連単は1〜12点、合計387点。1点が3件、10点が1件、12点が6件。買い目と点数は保存時のものを集計し、今回の独立読戻しでも当日着順は0件だった。 [点数分布と読戻し集計](site-forecast-input-aggregate.json) · [実行ログ](https://github.com/haji84/RACE-AI/actions/runs/46520954850)

サイト用の公開経路を保護チェック後にmainへ反映した。既存の公開出走者表を対応する予想台帳のSHAで照合し、公式索引の開催範囲、出走車番、締切が揃った場合に公開できる。この経路ではサイトに掲載する三連単に通常の8点上限が適用される。照合用の公式台帳と公開出走者表は引き続き未保存。 [公開経路](https://github.com/haji84/RACE-AI/pull/577) · [公開点数の方針](https://github.com/haji84/RACE-AI/pull/571)

07:55 JSTにGitHubの保存状態を確認した。公式の当日索引、公開出走者表、公開確定着順、サイト用DT-R1買い目は未保存。06:21の結果非参照83原本を使う公開・照合には、先に記録した公式索引と台帳に対応する公開資料が必要である。別の11月28日資料では、公式7日履歴をサイト用DT-R1へ接続できることを保護環境で確認した。 [サイト用履歴の実データ検証](../20261201-site-official-history/RESULTS.md)
