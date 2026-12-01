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

08:21 JST、競り比較の新しい保護実行で同じ83原本をすべて読戻した。競りの印0件、追加の比較原本0件、当日着順の読取り0件。08:23 JST時点で公式索引・公開出走者表・公開確定着順・サイト用DT-R1買い目はいずれも未保存。 [83原本の読戻し](../20261201-contest-line-prospective/RUNTIME.md)

## 09:14 JSTの公式索引と公開出走表

公式取得 `46542307088` が公式索引59件を保存し、独立ランナーで保全を確認した。公式暗号原本は1件で、締切15分前の条件を満たした原本は0件。保護監査 `46543058617` はサイトの二媒体参考66件のうち24件が公式原本の開催表から欠けることを確認した。2会場（場コード53、61）の各12件で、理由は当日の開催表に該当日なし。国全体の全件性は未確認。 [公式取得](https://github.com/haji84/RACE-AI/actions/runs/46542307088) · [保護監査の集計](official-coverage-audit-0913.json)

公開予想台帳には83件。既存公開結果ジョブ `46543362366` は対応する出走表を82件保存し、台帳バイトのSHA-256が一致した。09:13:30 JSTの結果は3件を観測したが、媒体間の着順・払戻等の比較結果は3件とも不一致で保留。採点可能0件。6:21のDT-R1予想原本83件と初回暗号セットは保持している。全件公開は公式開催範囲と出走表の一致を待ち、結果照合は媒体一致の結果が保存された枠から同じ原本で進める。 [公開結果ジョブ](https://github.com/haji84/RACE-AI/actions/runs/46543362366) · [照合したSHAと件数](public-roster-result-readback-0914.json)

### 09:28の再照合

公開台帳と同じSHAの出走表は82件。不足の1件は岐阜1Rで、公開台帳の締切時刻と照合済みの出走資料が不足している。既存の公開取得では出走資料が揃った82件を保持した。 [公開台帳](https://github.com/haji84/RACE-AI/blob/dc152562acc61cc6032374e08c2c943a59365aed/forecasts/2026-12-01.json) · [公開出走表](https://github.com/haji84/RACE-AI/blob/0c5994e6342e51f5590fe95fdcc9914ecf3c28ff/rosters/2026-12-01.json)

公開結果は5件を照合し、5件ともタイトル確認で保留した。09:13に保存した「媒体不一致」は、タイトルや払戻表の検証エラーにも使われる集約ラベルだった。同じ既存経路で確認したKドリームスの1件は開催場とレース番号が一致し、日付が `2026年12月01日` 表記だった。コードは月日をゼロ埋めしない表記だけを受理していた。この時点の採点対象は0件。06:21の83原本は固定済みで、結果取得後の予想再計算は行っていない。 [理由別集計・タイトル確認](public-title-check-0928.json) · [公開結果取得](https://github.com/haji84/RACE-AI/actions/runs/46545493882) · [診断追加 #582](https://github.com/haji84/RACE-AI/pull/582)

### 公開サイトの出走表予想

公開サイトの配信中のJavaScriptで、09:21の `racecard-forecasts` を当日登録に読み戻した。DT-R1の表示用予想は83件、1〜12点で計373点。作成時刻が記録上の締切前79件、締切以降4件。サイト版も同じ凍結モデルSHAを使う。06:21固定版は83件・計387点で、固定版の採点はその暗号原本で行う。 [配信サイト](https://keirin-20261119-race-note.chankuma.chatgpt.site/#results) · [公開データ](https://github.com/haji84/RACE-AI/blob/912ffe5421b90e5efce6bf4974b0a3324c4abc53/racecard-forecasts/2026-12-01.json) · [表示処理の読戻し集計](site-racecard-public-readback.json)

09:44の公開確定データを同じ表示処理へ渡すと、サイト版DT-R1は5件が照合対象となり、的中2件、不的中3件、残り78件は照合待ちの表示になった。ここでの的中は表示した買い目内の一致。 [公開結果](https://github.com/haji84/RACE-AI/blob/e920109479cfe40ae9ee83850dd1ef07e0e071db/results/2026-12-01.json) · [表示処理の読戻し集計](site-racecard-public-readback.json)

### 06:21固定版の初回採点

#585反映後の取得 `46547589834` で6件を調べ、5件で2媒体の三連単と二車単の着順・払戻が一致した。残る1件は三連単払戻の公表待ち。公開結果の版は `e920109479cfe40ae9ee83850dd1ef07e0e071db`。保護採点 `46547755980` は06:21の暗号原本83件を読み戻し、原本確認前の当日結果読取り0件を確認した後に同じ結果版を採点した。 [公開結果取得](https://github.com/haji84/RACE-AI/actions/runs/46547589834) · [原本採点](https://github.com/haji84/RACE-AI/actions/runs/46547755980) · [採点の受領記録](dt-r1-note-score-0944.json)

| 指標 | 的中 / 照合済み |
| --- | ---: |
| 三連単1点 | 0 / 5 |
| 三連単2点 | 1 / 5 |
| 三連単4点 | 2 / 5 |
| 二車単1点 | 1 / 5 |
| 保存した可変点数の三連単 | 2 / 5（21点） |

登録83件のうち採点5件、結果が対象版に届いていない77件、公表待ち1件。次の2媒体一致結果も同じ予想原本を使用する。

### 公式出走資料の追加とサイト原本の入力履歴

09:55、公式取得 `46547125616` の保全結果を独立読戻しと公式索引の暗号SHAで照合した。公式台帳59件、事前原本5件。追加の小田原・四日市各2件は公式締切15分前の条件を満たす時点で確認した。最早の公式締切は11:02 JST。公式出走資料を使うDT-R1の既存未来比較を `46548932887` で起動した。 [公式取得](https://github.com/haji84/RACE-AI/actions/runs/46547125616) · [対象と観測時刻](official-future-source-0955.json) · [DT-R1未来予想](https://github.com/haji84/RACE-AI/actions/runs/46548932887)

06:21のサイト予想83原本は初回の全Git blobと一致し、当日の後日形式 `starter_input` を含む新規原本はない。83件に使った出走HTMLはSite Noteの暗号添付に保存されている。既存の保護されたRSA読戻しは予想原本の復元とSite Note暗号文の照合まで行うため、この83原本に公式履歴を足す新規比較は保留した。次に `starter_input` 付きで時点を確認できたサイト原本から履歴あり・なしの比較を行う。 [証跡検査](site-legacy-starter-binding-audit.json) · [元の資料封入](https://github.com/haji84/RACE-AI/blob/719cd3f4689f34a5efd1a9b8eccd029a0f7b2913/scripts/keirin_note_feed_cycle.py#L271) · [同じ本文バイトの照合](https://github.com/haji84/RACE-AI/blob/719cd3f4689f34a5efd1a9b8eccd029a0f7b2913/scripts/keirin_publish_secondary_context.py#L233)

### 09:59の追加結果と10:04の締切前予想保存

公式側の結果更新通知で公開取得 `46549661209` が起動し、同じ着順と払戻を確認できたレースは7件になった。06:21の83原本を読戻してから採点した実行 `46549888569` では、三連単1点0/7、2点1/7、4点3/7、二車単1点1/7、可変の三連単2/7（27点）。公表待ち1件を含め、結果未照合は76件。 [公開取得](https://github.com/haji84/RACE-AI/actions/runs/46549661209) · [保護採点](https://github.com/haji84/RACE-AI/actions/runs/46549888569) · [採点集計](dt-r1-note-score-0959.json)

公式出走資料を使う未来実行 `46548932887` は、当日の着順読取り0件で新規4予想を暗号化し、全件を個別締切15分前までに保存した。公式履歴参照は延べ2レース分。公式台帳59件中、原本なし54件、締切余裕不足1件。独立読戻し `46550735503` はこのマニフェストを対象とする。 [予想保存](https://github.com/haji84/RACE-AI/actions/runs/46548932887) · [予想集計](dt-r1-future-shadow-1004.json) · [独立読戻し](https://github.com/haji84/RACE-AI/actions/runs/46550735503)

独立ジョブ `46550735503` は10:11の読戻しで同じマニフェストと4件の暗号文を検査した。4件ともローカル読戻し時点で各公式締切15分前。GitHubのジョブ時刻による承認判定と暗号原本の長期保全は、保全実行 `46551835938` が担当する。 [独立読戻しの受領集計](dt-r1-future-readback-1011.json) · [長期保全](https://github.com/haji84/RACE-AI/actions/runs/46551835938)

保全実行 `46551835938` はGitHubの独立ジョブ時刻まで検証し、4件全ての最初の予想原本を暗号保全コミット `9f744e9ca0512dcd1d5ad59ca83061705b0738c1` に追記した。同じ事前資料で独立Codex予想を生成する実行 `46553110208` を起動した。正式3モデル対戦で使用する既存A/B各50%の完全分布原本と、これら4件の公式結果を待つ。 [保全実行](https://github.com/haji84/RACE-AI/actions/runs/46551835938) · [暗号保全コミット](https://github.com/haji84/RACE-AI/commit/9f744e9ca0512dcd1d5ad59ca83061705b0738c1) · [保全集計](dt-r1-future-retention-1018.json) · [独立Codex生成](https://github.com/haji84/RACE-AI/actions/runs/46553110208)

10:15の公開結果版 `090e4c427b4249d7dafdcbf577dd272bf8995cf6` は一致9件、三連単の確定待ち1件。6:21固定版の採点 `46552157283` は三連単1点0/9、4点3/9、二車単1点1/9、可変の三連単2/9（31点）。未照合74件。 [公開取得](https://github.com/haji84/RACE-AI/actions/runs/46551838060) · [保護採点](https://github.com/haji84/RACE-AI/actions/runs/46552157283) · [採点原本](dt-r1-note-score-1015.json)

### 同じ公式資料でのCodex原本と信頼度の実行

独立Codexの `46553110208` は同じ公式索引とDT-R1のマニフェストで資料を特定し、当日着順読取り0件で、4レースの独自予想を10:28に暗号保存した。4件とも締切15分前の条件を満たした。独立読戻し `46553766679` が同じ暗号文を検証する。 [Codex生成](https://github.com/haji84/RACE-AI/actions/runs/46553110208) · [固定集計](codex-future-shadow-1028.json) · [独立読戻し](https://github.com/haji84/RACE-AI/actions/runs/46553766679)

#586の統合後に公開実行 `46553572293` が公開結果を更新し、公開済み83件を維持して信頼度を再集計した。DT-R1の11系列すべてが校正標本不足で保留、公開ランク付きは0件。既存のコードはモデル・券種・点数と評価時点を分け、今回の実行では同じ判定を保持した。 [変更](https://github.com/haji84/RACE-AI/pull/586) · [公開実行](https://github.com/haji84/RACE-AI/actions/runs/46553572293)

独立Codexの暗号文4件は10:32の独立読戻しで一致した。サーバー時刻の確認と長期保全を `46554318980` で進める。 [独立読戻しの受領記録](codex-future-readback-1032.json) · [長期保全](https://github.com/haji84/RACE-AI/actions/runs/46554318980)

公開結果の10:28版で、06:21固定予想の採点対象が10件になった。三連単1点0/10、4点3/10、二車単1点1/10、可変点数の三連単2/10（34点）。未照合73件。 [保護採点](https://github.com/haji84/RACE-AI/actions/runs/46553770282) · [採点集計](dt-r1-note-score-1028.json)

追加の公式取得 `46551384945` は新規A/B原本3件を保全した。独立読戻しの出典側暗号SHAまで一致したのは2件。対象の公式締切は11:50、16:29 JST。残る1件は既存の出典条件で確認する。次のDT-R1予想は、初回原本の4件を保全したまま、新着の公式出走資料を対象とする。 [公式取得](https://github.com/haji84/RACE-AI/actions/runs/46551384945) · [抽出集計](official-future-source-second-batch.json)

`46554318980` がCodexの4件のサーバー時刻を確認し、暗号保全コミット `594bc9701089b2fc1d46014e4d829dad1af6e7ba` に追記した。DT-R1とCodexで出走枠4件、公式資料の固定版、各締切を照合した。最早公式締切は11:02 JST。追加出走資料を対象とするDT-R1実行 `46554782563` を開始した。最早の別ランナー読戻し期限は11:35 JST。 [両モデルの資料照合](dt-r1-codex-common-future-1037.json) · [Codex保全集計](codex-future-retention-1036.json) · [追加分の実行](https://github.com/haji84/RACE-AI/actions/runs/46554782563)

### 10:46の追加DT-R1予想

`46554782563` は公式事前資料を新たに3件認証し、各公式締切15分前までに暗号予想を保存した。既存4原本を維持。新規3件で利用可能だった公式過去走の参照は0件。当日着順の読取りと提供元通信は各0件。`46556042003` で独立読戻しを進める。 [追加生成](https://github.com/haji84/RACE-AI/actions/runs/46554782563) · [固定集計](dt-r1-future-shadow-1046.json) · [独立読戻し](https://github.com/haji84/RACE-AI/actions/runs/46556042003)

10:44の公開結果版 `c896694100bf32c5468949663b1378f0f7c494b8` を06:21の83暗号原本で採点した。三連単1点0/11、4点4/11、二車単1点1/11、可変の三連単3/11（39点）。未照合72件。 [公開取得](https://github.com/haji84/RACE-AI/actions/runs/46555628469) · [原本採点](https://github.com/haji84/RACE-AI/actions/runs/46555849332) · [固定集計](dt-r1-note-score-1044.json)

追加3件の独立読戻しは10:49に完了し、同じマニフェストと全暗号文のSHAを検査した。対象の公式締切は11:50、12:15、16:29 JST。 [独立読戻し集計](dt-r1-future-readback-1049.json) · [独立実行](https://github.com/haji84/RACE-AI/actions/runs/46556042003)

長期保全 `46556470010` は3件の初回原本と独立ジョブの時刻を検証し、`c7312eb4c254b443b559205dfd7919a7e1a76b57` に追記した。この日の公式DT-R1の保全済みは計7件。新しい3件で同じ事前資料を使うCodex独自予想 `46557016856` を起動した。 [DT-R1保全](https://github.com/haji84/RACE-AI/commit/c7312eb4c254b443b559205dfd7919a7e1a76b57) · [受領集計](dt-r1-future-retention-1053.json) · [Codex生成](https://github.com/haji84/RACE-AI/actions/runs/46557016856)

10:43に起動した通常公式取得 `46555595829` は、取得前のテスト `test_official_settlement_signals_the_public_publisher_without_private_data` で失敗した。#586が公開結果ジョブに、GORIONE係数を開く既存の所有者鍵を参照するステップを追加していた。通常公式取得は提供元通信の前に停止し、同時に進めていた保存済み原本の予想・採点は完了した。公開結果、鍵を必要とする予想、信頼度集計をジョブ単位で分離する修正を進める。 [失敗した公式取得](https://github.com/haji84/RACE-AI/actions/runs/46555595829/job/142329725784)

10:56の公開結果版で06:21の83固定原本を再照合した。三連単1点0/13、4点5/13、二車単1点2/13、可変点数の三連単4/13（46点）。未照合70件。追加3件のCodex原本は同じ公式資料に固定し、当日着順の読取り0件で生成。11:03の別ランナーで全3暗号文を検証した。 [公開取得](https://github.com/haji84/RACE-AI/actions/runs/46557259323) · [採点集計](dt-r1-note-score-1056.json) · [Codex生成](codex-future-shadow-1057.json) · [Codex独立読戻し](codex-future-readback-1103.json)

#588は公開結果・オッズ・信頼度と鍵付き出走表予想を別ジョブへ分離し、保護されたmain `c84ff43ec53ce3074f4e3d15f4b72fa251f9a16a` に統合した。公開結果通知の実行から鍵付き予想を起動しないよう、ワークフローと予想CLIの両方で検査する。#587のオッズ更新と同一取得の再利用も維持した。公式取得、公開結果の専用CI、必須unitが通過。最初の比較対象1枠の公式結果は既存監視 `46558080995` で確認する。 [修正](https://github.com/haji84/RACE-AI/pull/588) · [公式取得の契約試験](https://github.com/haji84/RACE-AI/actions/runs/46557738725) · [第1枠の公式結果監視](https://github.com/haji84/RACE-AI/actions/runs/46558080995)

mainへの反映後の `46558105993` は公式取得前のテストを通過した。push専用の旧経路準備確認は従来の有効化フラグが未設定のため保留し、所有者鍵のピンと保存枝の読込みは成功した。現行の許可済み公式経路の確認はmain固定 `46558458660`、追加3件のCodex長期保全は `46558293007` で実行する。 [mainの契約試験](https://github.com/haji84/RACE-AI/actions/runs/46558105993/job/142338200854) · [旧経路の準備確認](https://github.com/haji84/RACE-AI/actions/runs/46558105993/job/142338972963) · [公式取得](https://github.com/haji84/RACE-AI/actions/runs/46558458660) · [Codex追加保全](https://github.com/haji84/RACE-AI/actions/runs/46558293007)

### 11:12の公開結果と公式取得の復旧確認

main `c84ff43e` の公式取得 `46558458660` は、公式台帳59件のうち新規3枠を193要求で取得・暗号保存し、別ランナーで読み戻した。提供元拒否0。修正後の公開実行 `46559186006` は鍵なしの結果ジョブとオッズ・信頼度ジョブが成功。公開予想83件は既に揃い、鍵付き予想ジョブは不要だった。三連単・二車単の更新対象は各68件。 [公式取得](https://github.com/haji84/RACE-AI/actions/runs/46558458660) · [公開実行](https://github.com/haji84/RACE-AI/actions/runs/46559186006) · [復旧の確認記録](official-source-recovery-1115.json)

06:21固定版の11:12再採点は、公開2媒体が一致した15件で三連単1点2/15、4点7/15、二車単1点4/15、可変の三連単6/15（49点）、未照合68件。 [実行](https://github.com/haji84/RACE-AI/actions/runs/46559552005) · [集計](dt-r1-note-score-1112.json)

11:02が公式締切の最初の2モデル共通枠は、公開2媒体の結果が一致した。保護公式監視 `46558080995` では公式結果ページへの応答はHTTP 200だったが、映像URLの公表識別子を検査する段階で保留し、公式結果原本は未保存。受領集計からURLが空欄か形式違いかは確定できない。同じ日・場・R・締切・登録番号を確認し、公式カレンダーの場表示を利用できる場合の照合を検証する。 [公式監視](https://github.com/haji84/RACE-AI/actions/runs/46558080995) · [安全な保留集計](first-common-official-result-hold-1116.json)

### 同じ公式資料の追加3枠と予想への学習成果の反映

11:19のCodex保全で、DT-R1と独立Codexの両方を締切15分前までに保全した公式共通枠は計7件になった。追加3件は公式索引・出典コミット・レース枠・締切が一致し、モデルSHAは別々。3モデルの公式対戦は未採点。追加取得した公式出走資料から、11:23に次のDT-R1予想 46560721763 を開始した。新着の最早締切は12:41 JST。 [追加保全](https://github.com/haji84/RACE-AI/actions/runs/46558293007) · [2モデル照合](dt-r1-codex-common-future-1119.json) · [次回生成](https://github.com/haji84/RACE-AI/actions/runs/46560721763)

朝6:21の83件には学習済みの凍結DT-R1（モデルSHA 5e022092a35c0258954090c6f3d0f8fa14f03f22511b28d6aa9183f5a38c381c）を使った。生成時の公開出走表経路と暗号原本の検証条件は、ともに公式過去走を0件と記録する。別の公式資料経路では初回4予想に公式過去走を延べ2レース分使用し、追加3予想の履歴使用は0件だった。映像や新規の比較候補は朝の83件の予想に含まれない。履歴の有効性は同じ資料・採点対象の履歴なし条件と照合する。 [凍結版の実学習](https://github.com/haji84/RACE-AI/actions/runs/46049489264) · [朝の入力処理](https://github.com/haji84/RACE-AI/blob/719cd3f4689f34a5efd1a9b8eccd029a0f7b2913/research/chatgpt_dt_r1/public_card_replay.py#L148-L172) · [初回公式集計](dt-r1-future-shadow-1004.json) · [追加公式集計](dt-r1-future-shadow-1046.json)

### 11:27の公開結果採点と公式結果照合の変更

公開実行 46561199956 の結果版 3d0214894436ec8081c545c45b3b036520ff5e49 と出走者表のSHAを読み戻した。6:21固定原本は83件とも同じ暗号保全から復元し、公開結果を開く前の当日結果読取りは0件。公開2媒体が一致した16件で三連単1点2件、4点7件、二車単1点4件、可変の三連単6件（55点）。未照合67件のうち1件は払戻公表待ち。 [公開結果取得](https://github.com/haji84/RACE-AI/actions/runs/46561199956) · [保護採点](https://github.com/haji84/RACE-AI/actions/runs/46561439421) · [採点集計](dt-r1-note-score-1127.json)

公式結果照合の #589 をmain 60bd867394aab3e332e97327ee67bc16f96816ae に統合。確認済みのPR版と統合版のGitツリーは同一。必須unit、公式ソースの専用CI、結果ワークフロー検査が成功した。公式結果ページの映像URLが明示的に空欄の場合、公式カレンダーで日・場を認証し、結果ヘッダーの場名を照合する。公式締切11:02、11:26の2枠で修正後の実動作を監視 46561643704 で確認する。 [変更](https://github.com/haji84/RACE-AI/pull/589) · [確認実行](https://github.com/haji84/RACE-AI/actions/runs/46561643704)

### 11:36の公式予想とA/B原本の形式

公式事前資料の追加3枠をDT-R1で計算し、当日着順を読まずにすべて公式締切15分前までに暗号保存した。予想入力の過去走は延べ1レース分。既存の公式締切前原本7件も維持した。追加の3枠は、別ランナーの時刻確認を待っている。最早の公式締切12:41 JST、時刻確認の期限12:26 JST。 [生成](https://github.com/haji84/RACE-AI/actions/runs/46560721763) · [生成集計](dt-r1-future-shadow-1136.json) · [独立読戻し](https://github.com/haji84/RACE-AI/actions/runs/46562399685)

DT-R1と独立Codexの保全済み共通7枠は、公式A/B保存索引の7枠と締切まで一致した。生成時の公式A/Bコード、main、Draft #327で保存仕様は同じ。公式A/Bの原本が保存する三連単順位とBの未校正展開重みだけでは、同条件で比較する完全な三連単・二車単のA/B各50%分布は再現できず、正式3モデルの共通枠は0件。先に両モデルの公式着順を照合できる実行を進める。 [索引との照合](official-ab-native-parity-1139.json) · [公式生成器](https://github.com/haji84/RACE-AI/blob/60bd867394aab3e332e97327ee67bc16f96816ae/race_ai/keirin_nationwide_auto_generator.py#L332-L356)

### 最初の公式確定結果と2モデル採点

11:38 JST、#589を統合した版の公式観測 46561643704 が、公式締切11:02の両モデル共通枠で初めて公式確定結果を保存した。保存索引で暗号文と証拠のSHA、取得日時、改訂1件、100円あたり払戻確認済みを読み戻した。同じ公式締切前のDT-R1とCodex原本を対象とする保護採点 46562908015 を始めた。 [結果保存](https://github.com/haji84/RACE-AI/commit/4b3d3610d11acce9b6a41b16aaf0bddd6342aef7) · [確認記録](first-common-official-result-1138.json) · [2モデルの採点](https://github.com/haji84/RACE-AI/actions/runs/46562908015)

### 11:45の公式資料と公開用原本

初回2モデル共通枠のうち、公式締切11:02と11:26の両結果を暗号保全した。観測時刻11:38と11:42、両方の払戻確認を同じ公式索引で確認した。保護採点 46562908015 はこの2件が保存された後に結果照合ジョブを開始した。別の公式取得 46562192964 は5枠を追加し、独立読戻しと保存索引の事前原本・証拠のSHAが5件とも一致。先行公式出走資料は計16枠。追加分の最早締切13:07、独立時刻の期限12:52 JST。 [観測と採点](https://github.com/haji84/RACE-AI/actions/runs/46562908015) · [公式取得](https://github.com/haji84/RACE-AI/actions/runs/46562192964) · [照合記録](official-coverage-progress-1145.json)

公開2媒体の11:43版で一致17件、公表待ち1件。朝6:21固定版の再採点 46563342845 を予約した。公開用83件の暗号原本のGit blobを初回版と照合し、すべて一致。公開用の履歴あり・なし比較には、出走資料の照合情報を封入した新しいSite原本と同一レースの公式原本が必要。次に現行の生成処理でその条件を満たせるのは12月2日の新規収集。今日の公式資料経路の検証は進行する。 [公開更新](https://github.com/haji84/RACE-AI/actions/runs/46563143922) · [原本再採点](https://github.com/haji84/RACE-AI/actions/runs/46563342845) · [履歴比較の実行条件](https://github.com/haji84/RACE-AI/blob/60bd867394aab3e332e97327ee67bc16f96816ae/.github/workflows/keirin-result-live.yml#L678)

11:50の独立読戻し 46562399685 は追加3予想の暗号文、同じ凍結モデルSHAと出典マニフェストを照合し、別ランナーのローカル時計で全件が公式締切15分前までだった。GitHubの独立実行時刻による確定と長期保全は 46564155457 で進める。公式結果の観測 46561643704 は対象2枠とも保全して終了し、提供元への確認29回、拒否・照合保留なし。 [独立読戻し](dt-r1-future-readback-1150.json) · [長期保全](https://github.com/haji84/RACE-AI/actions/runs/46564155457) · [公式結果の観測](https://github.com/haji84/RACE-AI/actions/runs/46561643704)

### 11:52の公式着順採点

公式台帳59枠から、DT-R1とCodexの同一資料・締切前の7組すべてを復元した。公式結果を認証できた3枠のうち、2モデルの原本も揃う共通2枠で、三連単1点はDT-R1 1/2、Codex 0/2。二車単1点もDT-R1 1/2、Codex 0/2。共通7枠の残り5枠は結果待ち。両券種の1点差の探索的95%区間はマイナス63.8〜プラス92.3ポイント。正式3モデル共通採点0件。 [実行](https://github.com/haji84/RACE-AI/actions/runs/46562908015) · [固定集計](official-dt-r1-codex-score-1152.json)

同じ2枠をDT-R1内部でも比較した。直前7日履歴あり・なし、8〜30日前の公式個人着順を追加した候補、最終バック候補を混合した方式は、すべて三連単1点と二車単1点が各1/2。長期個人履歴は延べ65着順を使用した。最終バック先頭の観測は共通2件で確認した。日中の小標本では先頭予測の的中数を保留する既存の公開条件を適用。PDCAは着順2件、局面を含む検証0件。各条件の有効性は、同じ先行手順で対象が増えてから判定する。 [候補別の採点と保留](official-dt-r1-codex-score-1152.json)

11:53に追加3件の期限内独立時刻を認証し、公式先行DT-R1の原本は計10件になった。保全コミットは8新規ファイルのみを追加。同じ公式出走資料・締切を使う独立Codex予想 46564661603 を起動した。最早の独立時刻期限は12:26 JST。既存の同条件両モデル7組のうち、公式締切11:50の次枠の結果は11:55の索引に未保存。 [DT-R1保全](dt-r1-future-retention-1153.json) · [Codex生成](https://github.com/haji84/RACE-AI/actions/runs/46564661603)

11:43公開版を朝6:21固定の83原本で照合した。公開2媒体一致17件で、三連単1点2件、4点7件、二車単1点4件、可変の三連単6件（60点）。未照合66件のうち1件は払戻公表待ち。当日結果を開く前に同じ原本を83件すべて確認した。 [保護採点](https://github.com/haji84/RACE-AI/actions/runs/46563342845) · [計数](dt-r1-note-score-1143.json)

### 12:01の自動取得、公開採点、106特徴候補

11:54の結果通知で自動起動した公開版を、朝6:21の83原本で採点した。三連単1点3/18、4点8/18、二車単1点5/18、可変の三連単7/18（63点）。未照合65件のうち1件は払戻公表待ち。公開結果・出走者表の保存SHAと採点のSHAを確認。 [自動更新](https://github.com/haji84/RACE-AI/actions/runs/46564569582) · [保護採点](https://github.com/haji84/RACE-AI/actions/runs/46564877014) · [採点集計](dt-r1-note-score-1154.json)

追加の独立Codex3件を、同じDT-R1マニフェスト・公式資料から生成した。当日の着順読取り0件。独立読戻し 46565368473 を起動。今後の候補評価は、既に期限内に保全したDT-R1の3枠に対し、固定106特徴短期モデルで上がり半周入力の有無を比較する既存の実行 46565433451 を予約した。短期モデルSHAは 293e3a99dc6a870cc38ec22b57aec3853c77fca3064df81e5bcddcee79d13ac0。同じ出走資料と締切に限り、最早の独立時刻期限は12:26 JST。 [Codex生成集計](codex-future-shadow-1158.json) · [独立読戻し](https://github.com/haji84/RACE-AI/actions/runs/46565368473) · [固定106特徴比較](https://github.com/haji84/RACE-AI/actions/runs/46565433451)

定期公式取得 46563768535 で公式事前原本を6件追加し、独立読戻しと保存索引の事前原本・証拠SHAが6件とも一致。公式出走資料は計22件。次のDT-R1生成に合わせる新着は二回の取得の11件で、最早公式締切13:07、最早の独立時刻期限12:52 JST。 [定期実行](https://github.com/haji84/RACE-AI/actions/runs/46563768535) · [取得の照合記録](official-source-scheduled-1201.json)

12:03のCodex独立読戻しで、追加3件の公式資料索引・出典コミット・レース枠・締切がDT-R1と一致した。モデルSHAは別々。独立ランナーのローカル時刻は3件とも期限内。CodexのGitHub実行時刻検証と長期保全は、先に12:26期限の106特徴版を独立確認する順で行う。 [受領集計](codex-future-readback-1203.json) · [独立読戻し](https://github.com/haji84/RACE-AI/actions/runs/46565368473)

### 12:13の新規候補保存と公開19件採点

固定106特徴短期モデルの原本を、公式出走資料が一致する3枠で当日着順を読まずに保存した。3枠すべて生成時点で期限内。過去走の公式上がりタイムを使う比較は1枠で封入でき、残る2枠は照合した過去走に利用できる上がりタイムがなく保留とした。独立読戻し 46566946055 が進行。Codex追加3件の長期保全 46567013005 をその直後へ予約した。 [候補生成](https://github.com/haji84/RACE-AI/actions/runs/46565433451) · [生成集計](dt-r1-order-half-lap-shadow-1213.json) · [候補の独立読戻し](https://github.com/haji84/RACE-AI/actions/runs/46566946055)

12:09の公開版を朝の固定83件で照合。2媒体一致19件で三連単1点4/19、4点9/19、二車単1点6/19、可変の三連単8/19（69点）。未照合64件のうち1件が払戻公表待ち。公式締切11:50の先行2モデル共通枠も公開2媒体では一致し、確定結果の公式取得を既存の独立した公式ワークフロー 46566717367 で進める。 [原本採点](https://github.com/haji84/RACE-AI/actions/runs/46566671504) · [採点集計](dt-r1-note-score-1209.json) · [公式取得](https://github.com/haji84/RACE-AI/actions/runs/46566717367)

12:16の独立ランナーで、固定106特徴版3原本の暗号文を確認。凍結版と出典コミット・公式索引・対象枠・締切がすべて一致し、独立ランナーのローカル時刻では全3件が期限内。新着11件で最も早い公式締切は13:07のため、増分DT-R1生成 46567396200 を先に予約した。106特徴版のサーバー時刻確認と長期保全は、期限が時刻付き読戻しに適用される既存経路で後続実行する。 [106特徴版の読戻し](dt-r1-order-half-lap-readback-1216.json) · [増分DT-R1生成](https://github.com/haji84/RACE-AI/actions/runs/46567396200)

12:19に追加3枠のCodexの独立時刻をGitHubの実行時刻で認証し、同じ公式資料・締切でDT-R1と独立Codexの両原本を保全した枠は計10件になった。保全先は8ファイルを追記し、両モデルのSHAは別々。公式採点済みは共通2件。次のDT-R1は新着資料を対象に46567396200で実行を開始した。 [Codex保全](codex-future-retention-1219.json) · [同条件10件の照合](dt-r1-codex-common-future-1219.json) · [次の生成](https://github.com/haji84/RACE-AI/actions/runs/46567396200)

12:21に公式継続取得の新着8枠を、別ランナーの読戻しと公式索引の事前原本・証拠SHAで照合した。追加8枠で公式出走資料は計30件。この8枠の最早締切は15:20 JST。既に処理中の増分DT-R1が参照した索引と固定原本の件数は実行終了後に確認する。公式結果の追加確認は同じ公式継続実行で進める。 [公式継続取得](https://github.com/haji84/RACE-AI/actions/runs/46566717367) · [照合記録](official-source-continuation-1221.json)

### 12:25公開版と公式照合の進行

12:25の公開2媒体で一致した21件を、朝6:21に固定した同じ83原本で採点した。三連単1点4/21、4点9/21、二車単1点6/21、可変の三連単8/21（78点）。未照合62件。公開結果を開く前に83原本を全て照合した。 [公開更新](https://github.com/haji84/RACE-AI/actions/runs/46568322308) · [採点実行](https://github.com/haji84/RACE-AI/actions/runs/46568502492) · [採点集計](dt-r1-note-score-1225.json)

公式締切11:50の共通枠は12:26までに公式結果と払戻の原本を保全。12:26の時点で共通の公式結果は3件あり、12:15締切の共通枠も公開2媒体で一致した。公式照合を継続し、元の締切前10組を対象に保護再採点 46568905466 を開始した。 [公式結果の保全](https://github.com/haji84/RACE-AI/commit/94d611f268ff40ea3ff096741f14373211e0cde0) · [保護再採点](https://github.com/haji84/RACE-AI/actions/runs/46568905466)

### 12:35の増分DT-R1生成

公式事前資料30件の版から、新しい19枠をDT-R1で生成し、既存の締切前10枠を維持した。新規19件は全て公式締切15分前までに生成・保存し、当日着順読取り0、提供元への追加通信0。予想時点より前の公式履歴を延べ35レース分参照した。独立読戻し 46569800733 を開始し、続けて同じ公式資料に対するCodex 46569882534 を予約した。 [生成実行](https://github.com/haji84/RACE-AI/actions/runs/46567396200) · [生成集計](dt-r1-future-shadow-1235.json) · [独立読戻し](https://github.com/haji84/RACE-AI/actions/runs/46569800733)

公式継続照合では11:50枠の新規公式結果を1件保存。12:15枠は公式最終結果の検証工程で保留。取得拒否と提供元停止は記録されなかった。一般照合の集計では検証コードは総括値のため、次は同枠を指定した公式観測で切り分ける。12:33の自動公開結果更新でも、採点可能な21件の結果内容と出走者表は12:25版と一致した。 [公式照合実行](https://github.com/haji84/RACE-AI/actions/runs/46566717367) · [公式照合の工程集計](official-settlement-stage-1234.json) · [自動公開更新](https://github.com/haji84/RACE-AI/actions/runs/46569394206)

12:39 JST、別ランナーは追加19件の暗号文をすべて読戻し、同じ凍結DT-R1ハッシュ、公式出典コミット、生成マニフェストを確認した。先行保全10枠と重複なし。最早の公式締切は13:07、最終は23:18で、ローカル実行時刻は全件締切15分前まで。GitHubの独立実行時刻を検証する長期保全は後続とし、先に最早12:52の独立時刻期限がある同資料のCodex予想を実行する。 [実行](https://github.com/haji84/RACE-AI/actions/runs/46569800733) · [独立読戻し集計](dt-r1-future-readback-1239.json) · [Codex生成](https://github.com/haji84/RACE-AI/actions/runs/46569882534)

### 12:44の増分Codex生成と公式採点の再現保留

追加19件について、同じDT-R1生成マニフェスト・公式事前資料からCodex独自予想を保存した。全19件が生成時点で期限内、当日着順の読取り0。既存10枠も維持。別ランナーの読戻し 46570759676 を開始し、最早独立時刻期限12:52 JST。 [Codex生成](https://github.com/haji84/RACE-AI/actions/runs/46569882534) · [生成集計](codex-future-shadow-1244.json) · [別ランナーの確認](https://github.com/haji84/RACE-AI/actions/runs/46570759676)

公式結果を追加した通常の保護再採点 46568905466 は、DT-R1の主予想に微小な数値差5件、履歴なし対照の市場ハッシュ差2件を検出し、共通採点0件で保留した。今回の再採点により前回の公式共通2件で確認済みの成績を更新していない。候補となる演算設定で再実行し、保存した主予想のハッシュが完全一致した枠を比較する既存モード 46570824235 を開始した。履歴なし対照等の再現と評価を別に追う。 [通常再採点](https://github.com/haji84/RACE-AI/actions/runs/46568905466) · [保留診断](official-dt-r1-codex-rescore-hold-1244.json) · [主予想の完全一致による再採点](https://github.com/haji84/RACE-AI/actions/runs/46570824235)

12:47の別ランナーで増分Codex19件をすべて読戻した。凍結DT-R1の増分19件と公式出典・公式登録索引・対象枠・締切が全件一致し、モデルSHAは別々。両モデルとも19件の読戻し時刻は締切15分前まで。長期保全時のGitHub時刻の検証をDT-R1 46570997165、Codex 46571144954で開始した。 [Codex読戻し](https://github.com/haji84/RACE-AI/actions/runs/46570759676) · [同条件の読戻し集計](codex-future-readback-1247.json) · [DT-R1保全](https://github.com/haji84/RACE-AI/actions/runs/46570997165) · [Codex保全](https://github.com/haji84/RACE-AI/actions/runs/46571144954)

12:50に増分DT-R1 19枠のGitHub独立実行時刻を認証し、既存10件を含めた締切前原本を計29件保全した。同じ19枠のCodexは期限内に別ランナーで確認済みで、長期保全は実行中。固定106特徴版3枠の時刻認証と保全 46571517503 をその直後へ予約した。12:48の公開更新では一致22件、1件公表待ちで、朝の同じ83原本による次の採点 46571305073 を予約した。 [DT-R1保全](dt-r1-future-retention-1250.json) · [Codex保全](https://github.com/haji84/RACE-AI/actions/runs/46571144954) · [106特徴版保全](https://github.com/haji84/RACE-AI/actions/runs/46571517503) · [公開更新](https://github.com/haji84/RACE-AI/actions/runs/46571196982)

12:53にCodex増分19件の独立実行時刻と暗号保存を認証。DT-R1とCodexの同じ公式出走資料・締切の先行原本は計29枠、両モデルのSHAは別々。採点済みの公式共通成績は前回の2枠であり、11:50枠を加えた主予想完全一致の再採点は実行中。公式なしのままの12:15・12:41の共通枠を指定し、別の公式観測46571864957を予約した。 [Codex保全](codex-future-retention-1253.json) · [同条件29枠の照合](dt-r1-codex-common-future-1253.json) · [公式対象観測](https://github.com/haji84/RACE-AI/actions/runs/46571864957)

### 12:56の公式再採点と短期106特徴版の保全

主予想の完全一致を要求する別設定の保護再採点で、同じ事前資料のDT-R1とCodexの原本10組を全て再現した。追加設定で主予想3件の完全一致を確認。公式共通3レースでは、三連単1点はDT-R1が2/3・Codexが0/3、二車単1点もDT-R1が2/3・Codexが0/3。残り7組は保存結果待ち。この標本で優劣は判断しない。履歴なし対照の採点はこの実行の対象外で、完全再現の確認 46572249462 を予約した。 [公式再採点](https://github.com/haji84/RACE-AI/actions/runs/46570824235) · [一致・的中・保留の集計](official-dt-r1-codex-primary-score-1256.json)

固定106特徴版の3枠は、GitHubが記録した独立読戻しの完了時刻が公式締切15分前までだったことを確認し、長期保全した。公式過去走の上がりタイムを使う対照が揃う枠は1件。公式結果が保存された枠から先行原本を採点する。 [106特徴版保全](https://github.com/haji84/RACE-AI/actions/runs/46571517503) · [保全集計](dt-r1-order-half-lap-retention-1256.json)

12:57の公式索引では、予想に使用した公式原本30件に加え夜間6枠の資料が追記されていた。追加6枠の締切は21:02〜21:42 JST。短期の公式結果照合と再現を先に進め、追加6枠の独立期限20:47までに先行原本を準備する。 [公式索引の固定版](https://github.com/haji84/RACE-AI/blob/963e850010916f3fc0ed79a969fd20f209a95227/state/keirin/ab/official-sp/v1/2026-12-01/index.json)

12:48公開版の22件を、朝6:21に固定した同じ83原本で採点した。三連単1点4/22、4点9/22、二車単1点6/22、可変の三連単8/22（83点）。未照合61件のうち1件は払戻公表待ち。公開結果と出走者表のSHAを照合した。 [保護採点](https://github.com/haji84/RACE-AI/actions/runs/46571305073) · [採点集計](dt-r1-note-score-1248.json)

13:00の確認で夜間6枠の公式事前原本を、別ランナーと保存索引の事前原本・証拠SHAで照合した。計36件。次のDT-R1生成 46572550629 を、実行中の対象限定公式観測の後へ予約。対象の最早公式締切は21:02 JST。 [公式取得](https://github.com/haji84/RACE-AI/actions/runs/46571054340) · [事前資料照合](official-source-continuation-1300.json) · [増分DT-R1予想](https://github.com/haji84/RACE-AI/actions/runs/46572550629)

### 13:10の選手履歴と最終バックの対照採点

公式結果索引 `3ecb0e19d7a03877b8b50fcf27517e5c3fe263ca` の通常結果6件のうち、DT-R1の締切前原本を再現して採点できたのは5件。三連単1点・二車単1点は各2/5。公式7日履歴の有無を同じモデルと事前資料で採点できた3件では、両条件とも三連単1点・二車単1点は各1/3。最終バックの混合と直接予想は共通4件で各2/4、8〜30日前の選手履歴を追加する対照は共通2件で各1/2。各対照の少点数差は0件だった。全29原本のうち10件を完全再現し、履歴なしの分布ハッシュ差10件と微小な数値差9件を保留した。 [採点実行](https://github.com/haji84/RACE-AI/actions/runs/46572249462) · [固定集計](official-dt-r1-history-comparison-1310.json)

朝06:21に固定したサイト用83件も同じ学習済みモデル `5e022092…` を使う。予想時の公式個人履歴は0件。公式資料を使う締切前予想の保全済み29件では、資料が揃う枠で過去7日の公式履歴を延べ38レース分使用した。 [朝の入力集計](site-forecast-input-aggregate.json) · [公式資料の増分19件](dt-r1-future-shadow-1235.json)

### 夜間6枠の公式事前予想と固定演算試験

13:19 JSTまでに、公式索引の夜間6枠を凍結DT-R1で先行予想し暗号保存した。当日着順の読取り0、公式履歴の参照は延べ7レース分。29枠の保全済み原本を維持し、新規6枠は別ランナーでの読戻しを予約した。最早の独立時刻期限は20:47 JST。 [6枠の生成](https://github.com/haji84/RACE-AI/actions/runs/46572550629) · [固定受領集計](dt-r1-future-shadow-1319.json) · [独立読戻し](https://github.com/haji84/RACE-AI/actions/runs/46575010054)

13:26 JST、同じ凍結モデルと架空の事前出走資料を使い、Ubuntu 24.04の異なる2ランナーで、主予想の全体ハッシュと履歴なし対照の三連単・二車単分布ハッシュが完全一致した。各ランナーでは各条件を2プロセスで計算し、実測した演算設定はHaswell／AVX2、4スレッド。買い目の並びを保ったまま確率の値を浮動小数点の最小刻みで変えると、履歴なし対照の検証が差を検出した。次は正式暗号原本の演算設定を特定し、保留した19件のうちどの原本を完全再現できるかを調べる。 [第1ランナー](https://github.com/haji84/RACE-AI/actions/runs/46575112079) · [第2ランナー](https://github.com/haji84/RACE-AI/actions/runs/46575461301) · [ハッシュ照合](fixed-runtime-fixture-parity-1326.json)

公開の13:11版では、台帳83枠すべてについて出走者と締切が揃い、台帳本文のSHAと照合した。以前は不足していた岐阜1Rは7車・締切20:38 JST。公開資料同士の照合を確認済み。朝に暗号固定した83原本との結果照合は、採点実行46574259285の受領集計を確認する。 [公開出走表](https://github.com/haji84/RACE-AI/blob/fcea4d892c6c3c9c50f52bf6542117a764d7b208/rosters/2026-12-01.json) · [採点](https://github.com/haji84/RACE-AI/actions/runs/46574259285)

13:27 JST、別ランナーの二モデル主予想採点はDT-R1を22/29件再現したが、Codexは29件すべてが確率分布の微小差で照合保留となり、共通採点0件だった。受領記録は、原本の完全一致条件による保留を示す。両モデルが再現できた先行3件の結果は12:56の保全記録を参照する。CodexのLightGBM出力と確率正規化の演算設定を分けて切り分ける。 [比較実行](https://github.com/haji84/RACE-AI/actions/runs/46572886786) · [集計](official-dt-r1-codex-primary-replay-hold-1327.json)

13:30 JSTの公式索引で、13:07枠を含む先行29組のうち締切後6枠の公式結果を確認。公式事前資料はさらに5枠増え、索引の保存件数は計41枠。増分5枠の最早締切は22:06 JST、独立時刻期限は21:51 JST。先に生成した夜間6枠の独立時刻と初回原本を保全し、その後に増分を同じ基準で処理する。 [公式索引](https://github.com/haji84/RACE-AI/blob/7cbf128807451222cbdde46260b97cf211fc7e2e/state/keirin/ab/official-sp/v1/2026-12-01/index.json) · [増分枠の照合](official-source-late-batch-1330.json)

13:30に朝の83原本を全件読戻し、公開13:27版で2媒体の結果が一致した25件を採点した。三連単1点4/25、2点7/25、4点10/25、9点13/25、12点14/25。二車単1点6/25、2点8/25。原本の可変点数は9/25的中（照合済み25レースで計100点）。未照合58件のうち払戻待ち1件。公開出走表の未確認は0件。公開台帳の締切が原本の記録と異なる7件は、両締切の条件を確認して採点した。 [固定集計](dt-r1-note-score-1330.json) · [採点実行](https://github.com/haji84/RACE-AI/actions/runs/46574259285)

13:31に固定106特徴版と凍結462特徴版の締切前原本3組を完全再現し、通常の公式結果が揃った1枠を採点した。両版とも三連単・二車単の固定点数で不的中。公式上がりタイムの有無も共通1枠で両方不的中、残り2枠は上がり履歴不足。代替演算を試した4回はHaswell／AVX2、4スレッドで原本と完全一致を確認した。 [固定集計](dt-r1-order-half-lap-prospective-score-1331.json) · [公式採点](https://github.com/haji84/RACE-AI/actions/runs/46574259406)

13:34に夜間6件の暗号文を別ランナーで全件読戻し、凍結DT-R1のSHA、マニフェスト、公式資料索引および各読戻し時刻を照合した。独立サーバー時刻の検証と長期保全46576742869を開始し、同じ事前資料によるCodex独立予想46576810601を予約。13:07締切分の公式結果が増えたため、凍結版と各対照の再採点46576742213を別枠で開始した。 [夜間6件の読戻し](dt-r1-future-readback-1334.json) · [保全実行](https://github.com/haji84/RACE-AI/actions/runs/46576742869) · [公式再採点](https://github.com/haji84/RACE-AI/actions/runs/46576742213)

13:37にCodexの架空の木出力を同一に固定し、NumPyの指数関数をAVX512_SKX・AVX2で比較した。OpenBLASの実測設定は両方ともSkylakeX、1スレッド。確率分布のハッシュが異なり、分類は買い目の並び順の変化だった。実原本29件の原因特定には、元の木出力と演算設定の照合が残る。次の検証は、公式資料・時刻・特徴の認証後に候補の演算を明示して再計算し、保存原本の全体ハッシュが完全一致した枠だけを採点する。 [実行](https://github.com/haji84/RACE-AI/actions/runs/46576857089) · [測定値](codex-probability-kernel-fixture-1337.json)

13:38、夜間6枠の独立サーバー時刻を認証し、6枠すべての初回暗号原本を長期保全した。固定索引を読み戻し、DT-R1は計35枠、Codexと共通の先行原本は29枠。夜間6枠のCodex予想を実行中。さらに公式事前資料が揃った5枠のDT-R1生成46577225833を、その後へ予約した。 [夜間保全](dt-r1-future-retention-1338.json) · [暗号保全のコミット](https://github.com/haji84/RACE-AI/commit/ba06a1685ecb2ef01461d76b3bd66e0435b8b5d1) · [Codex生成](https://github.com/haji84/RACE-AI/actions/runs/46576810601) · [追加5枠の予想](https://github.com/haji84/RACE-AI/actions/runs/46577225833)

13:44、DT-R1夜間6枠と同じ事前資料・マニフェストに結び付くCodex独自予想6枠を、全件締切15分前までに暗号保存した。対象レースの着順読取りは0件。別ランナーの読戻し46577965619を予約した。 [Codexの生成](https://github.com/haji84/RACE-AI/actions/runs/46576810601) · [保存集計](codex-night-forecast-1344.json) · [独立読戻し](https://github.com/haji84/RACE-AI/actions/runs/46577965619)

13:46の増分公式採点では、公式通常結果7件のうち、締切前原本が完全一致した6件を凍結DT-R1で採点した。三連単1点・二車単1点は各2/6。7日履歴の比較は共通4件で、あり・なしとも両券種1点が各1/4。最終バック混合の共通4件と、8〜30日前の履歴追加の共通2件でも、各対照との1点的中差は0件だった。 [公式採点](https://github.com/haji84/RACE-AI/actions/runs/46576742213) · [固定集計](dt-r1-official-increment-score-1346.json)

13:49、同じ朝の83原本を読み戻し、公開結果の一致26件を採点した。三連単1点4/26、4点10/26、二車単1点6/26。可変の三連単は9/26（採点済み26枠の買い目106点）。照合待ちは57件で、うち1件は払戻待ち。 [公開採点](https://github.com/haji84/RACE-AI/actions/runs/46577945143) · [固定集計](dt-r1-note-score-1349.json)

Codexの確率再現はPR #590で、時刻・資料・特徴を検証した後に元の木出力から別の演算設定で再試行する。保存原本の全体ハッシュが一致した枠だけを採点する。ローカル対象80試験中79件成功。対象CPUの実試験と、保護ランナーの公式原本での再現を続ける。 [PR #590](https://github.com/haji84/RACE-AI/pull/590) · [実装コミット](https://github.com/haji84/RACE-AI/commit/be96f1ef306faa504f896cc4d5bab5543c123179)

13:52、新しく公式資料が揃った夜間5枠の凍結DT-R1予想を、全件締切15分前までに暗号保存した。当日着順の読取りは0件。時刻・マニフェストを別ランナー46579119668で確認する。 [追加5件の生成](https://github.com/haji84/RACE-AI/actions/runs/46577225833) · [保存集計](dt-r1-late-forecast-1352.json) · [追加5件の読戻し](https://github.com/haji84/RACE-AI/actions/runs/46579119668)

13:55、先行する夜間6枠のCodex独自予想を別ランナーで全件読戻した。6件の暗号文・モデルSHA・時刻・元の資料索引を照合し、独立サーバー時刻を検証する長期保全に進めた。 [読戻し実行](https://github.com/haji84/RACE-AI/actions/runs/46577965619) · [固定集計](codex-night-readback-1355.json)

13:58、追加5件のDT-R1原本すべてを別ランナーで読戻した。長期保全46579942769を、mainの統合検査に続けて予約した。 [独立読戻し](dt-r1-late-readback-1358.json) · [追加5件の長期保全](https://github.com/haji84/RACE-AI/actions/runs/46579942769)

13:58、Codexの厳密な再現処理を、独立レビューと既存の保護チェックを経てmain `5daef813f8785bbe27347f581fea658bfe656275` に統合した。認証済み締切と枠から再試行順を固定し、保存された結果の有無に依存しない。修正版のLinux試験では、実測したAVX512からAVX2への切替で、架空原本との全体ハッシュの完全一致を確認した。レビュー済みコードのツリーをmainと照合し、その版を使う公式原本の採点46579661311を開始した。 [PR #590](https://github.com/haji84/RACE-AI/pull/590) · [Linux試験](https://github.com/haji84/RACE-AI/actions/runs/46579176768/job/142409121350) · [実原本採点](https://github.com/haji84/RACE-AI/actions/runs/46579661311)

14:00、朝の83原本は公開一致28件を採点。三連単1点4/28、4点11/28、二車単1点7/28。可変の三連単は10/28（採点済み28枠の買い目116点）。未照合55件で、公開の出走表未確認は0件。 [公開採点](https://github.com/haji84/RACE-AI/actions/runs/46579512429) · [固定集計](dt-r1-note-score-1400.json)

14:01、先行するCodex夜間6枠を長期保全し、暗号アーカイブの初回枠を読み戻した。DT-R1とCodexの初回枠が同じ35件であることを確認した。 [長期保全](https://github.com/haji84/RACE-AI/actions/runs/46579368129) · [固定集計](codex-night-retention-1401.json) · [暗号アーカイブ](https://github.com/haji84/RACE-AI/commit/ab42e4ff22b70f5c58b00f5cf21df4decfb32cbd)

14:07、追加5枠のDT-R1原本を独立サーバー時刻で認証して長期保全した。暗号アーカイブの初回枠はDT-R1が40件、Codexが35件で、共通35件。先行する夜間6枠は固定106特徴版の既存3枠と重複がないことを確認し、同じ公式事前資料と締切で固定106特徴版の上がり対照46580391819を開始した。 [追加保全](dt-r1-late-retention-1407.json) · [暗号アーカイブ](https://github.com/haji84/RACE-AI/commit/1cb905d76e8861a5a64d53eadfc043d78d1cee2d) · [夜間6枠の比較予想](https://github.com/haji84/RACE-AI/actions/runs/46580391819)

14:13、新しいmainでGitHub Actionsの保護採点が完了した。Codexの締切前原本は35件全て通常の演算で完全再現。実測はAVX512_SKX／SkylakeX 4スレッドで、代替演算の試行は0件。DT-R1を完全再現した19件は同じ事前資料と締切のCodex原本があり、うち公式結果が揃った7件を共通で採点した。DT-R1の三連単1点・二車単1点は各2/7、Codexは各0/7。標本と原本再現の保留を記録し、3モデルの比較には既存A/B各50%の真正な分布と先行原本を確認する。 [GitHub Actionsの実採点](https://github.com/haji84/RACE-AI/actions/runs/46579661311) · [固定集計](dt-r1-codex-official-primary-score-1413.json)

14:27 JST に、固定106特徴の夜間6件を、結果参照0の [予想保存](https://github.com/haji84/RACE-AI/actions/runs/46580391819)、[独立読戻し](https://github.com/haji84/RACE-AI/actions/runs/46582125500)、[長期保全](https://github.com/haji84/RACE-AI/actions/runs/46582592494) で確認した。公式上がり入力がそろった3件は追加版を封印し、3件は履歴不足を記録した。6件とも締切15分前までのサーバー時刻を確認し、保全コミットは `721520122c42f52b9fdc38f8be5ce86fa04b4891`。予想の比較採点は公式結果を確認後に実施する。

GitHub Actions の工程引継ぎを [PR #591](https://github.com/haji84/RACE-AI/pull/591)、[PR #592](https://github.com/haji84/RACE-AI/pull/592)、[PR #593](https://github.com/haji84/RACE-AI/pull/593) で保護されたmainへ統合した。Codex独自モデル追加5件の [予想保存](https://github.com/haji84/RACE-AI/actions/runs/46583292688) から [読戻し](https://github.com/haji84/RACE-AI/actions/runs/46584264554) は自動起動した。ボットの読戻し完了通知が届かなかったため、実行IDをGitHub内に通知する仕組みを導入して、既存の読戻しから [保全](https://github.com/haji84/RACE-AI/actions/runs/46585730546) をボットが起動した。5件とも締切15分前までのサーバー時刻を確認し、暗号原本をコミット `a729dcdc53a75e29ca6a95bc50cf4ef1de748d4b` に保全した。再通知 [46586507412](https://github.com/haji84/RACE-AI/actions/runs/46586507412) で保全の重複起動がないことを確認した。

15:14 JST、修正後のGitHub Actionsで固定106特徴の夜間5レースを通し確認した。[予想生成](https://github.com/haji84/RACE-AI/actions/runs/46585990971) は当日の結果参照0件で5件を暗号保存し、[読戻し](https://github.com/haji84/RACE-AI/actions/runs/46588142510) と [長期保全](https://github.com/haji84/RACE-AI/actions/runs/46588522438) は `github-actions[bot]` が自動起動した。前工程の完了から起動まで各21秒・20秒。読戻し完了の [専用通知](https://github.com/haji84/RACE-AI/actions/runs/46588485416) もボットが送信した。締切15分前のサーバー条件に全5件が適合し、GitHubの保全コミット `70f2721af57b2dd8df8deff0a2a976e08748458f` から5件の暗号ファイルを読戻してハッシュを照合した。公式上がりの対照を封印できたのは2件。公式結果後に同じ原本で採点する。

15:27 JST、朝の固定83原本と同じ暗号文集合・凍結モデルで [公開結果を追加採点](https://github.com/haji84/RACE-AI/actions/runs/46589982071) した。全83枠の出走表と原本を照合し、結果一致34枠、未保存48枠、保留1枠。固定点数では三連単1点4/34、2点9/34、4点12/34、9点16/34、12点17/34。二車単は1点8/34、2点11/34。可変1〜12点は計141点で11/34。同じモデル・同じ83原本を使った結果受付時点の更新を示す。公開結果は [サイト更新実行](https://github.com/haji84/RACE-AI/actions/runs/46589572938)、固定コミット `394bf29e5757282ffc0f63a39b041e1cec76e2a0`。

15:32 JST、[締切を過ぎた3枠の公式結果を観測](https://github.com/haji84/RACE-AI/actions/runs/46589695198)し、2枠の公式着順を保全した。公式着順の保全は8枠から10枠になり、索引 `54952173bf66eb7caa125e11cce809789a97bdd6` を確認。残る1枠では公式最終結果のリンクを確認できず保留。午前の固定106特徴候補3枠に結びつく公式結果は1枠で、同候補の追加採点は新しい公式結果を待つ。

15:42 JST、[35組の固定アーカイブ比較](https://github.com/haji84/RACE-AI/actions/runs/46590815573) を実施。前回と同じ予想・結果コミット `ab42e4ff22b70f5c58b00f5cf21df4decfb32cbd` と同じ登録59枠を使い、DT-R1の保存ハッシュ一致を19/35から35/35へ回復。通常演算で13件、実測したHaswell・AVX2・4スレッドの再試行22件全てで予測全体のハッシュが一致した。Codexは通常演算で35/35。公式共通7件の三連単・二車単1点はDT-R1各2/7、Codex各0/7で前回と一致。独立区間は両券種とも−34.8から+68.1パーセントポイント。モデル評価は同じ原本を使った7件の暫定結果として扱う。保護main `dc739e8198101c412849e47aa1786cd307d85f1b`、実行ジョブ10分16秒、[実装PR #594](https://github.com/haji84/RACE-AI/pull/594)。

15:58 JST、追加済みの公式着順を含むアーカイブ `54952173bf66eb7caa125e11cce809789a97bdd6` で [同条件の40組を比較](https://github.com/haji84/RACE-AI/actions/runs/46592636572)。DT-R1とCodexが両方とも40/40完全再現。登録59件のうち公式着順10件、両モデル共通の公式採点9件、共通原本で結果未保存31件。公式三連単1点・二車単1点はDT-R1各2/9、Codex各0/9。三連単の4点はDT-R1 3/9・Codex 2/9、12点は両方3/9。両1点の対応差は各+22.2パーセントポイント、名目95%区間は−30.4から+59.0パーセントポイント。履歴なし対照の通常演算一致7件、確率ハッシュ差13件、対照なし20件。履歴対照の実行は同じ保存版の [Actions 46594603286](https://github.com/haji84/RACE-AI/actions/runs/46594603286)。

16:11 JST、[選手履歴の独立対照](https://github.com/haji84/RACE-AI/actions/runs/46594603286) を、予想と公式結果の同一アーカイブ `54952173bf66eb7caa125e11cce809789a97bdd6` と保護main `694aba6564f07b3a48091e89a8b4bea66c53bf6f` で実施した。主予想40件を再現。確率ハッシュ差があった履歴なし対照13件は実測Haswell・AVX2・4スレッドで全件一致し、通常演算7件と合わせて20組。対照が保全されていない原本は20件。両対照に公式着順がある7件では、三連単1点・二車単1点は両版とも各1/7。履歴あり・なしの順に三連単2・4・9点はすべて各2/7、12点は2/7・3/7、二車単2点は1/7・2/7。両1点の名目95%対応区間は−41.8から+41.8ポイント。13組の公式結果を待って比較を継続する。 [実装・独立レビュー範囲](https://github.com/haji84/RACE-AI/pull/595)

16:14 JST、[同じ朝83原本を公開結果で追加採点](https://github.com/haji84/RACE-AI/actions/runs/46594774102)。37件採点、未保存44、保留2。三連単1・2・4・9・12点は順に5・11・14・18・19件、二車単1・2点は9・13件。可変1〜12点は151点で13/37。結果コミットは `fe5c264c0f2d9c1a1878c091540958855c927cb9`。

16:18 JST、[公式3枠を観測](https://github.com/haji84/RACE-AI/actions/runs/46595583864) し2枠を追加。公式結果は計12、公式事前原本は41。新着2枠についてDT-R1とCodex独自モデル双方の締切15分前原本の索引を照合し、2枠すべてで対応を確認。新しい固定アーカイブは `c5fddeb5360858ab388dddd2e0c9d8e206fd9804`。

16:38 JST、[同条件比較の再実行](https://github.com/haji84/RACE-AI/actions/runs/46597539953/attempts/2) は、コード `694aba6564f07b3a48091e89a8b4bea66c53bf6f`、予想と結果を同じ `c5fddeb5360858ab388dddd2e0c9d8e206fd9804` で固定して原本を両モデル40/40件再現。DT-R1の22件はHaswell・AVX2・4スレッドで保存ハッシュまで一致。公式着順12件、共通の締切前原本と公式着順のある11件、共通原本の結果未保存29件。三連単1点・二車単1点はDT-R1各2/11（18.18%）、Codex独自各0/11。両指標の対応差は+18.18ポイント、探索的95%区間は−26.98〜+51.95ポイント。正式な3モデル比較は0件。初回はGitHubランナーのネイティブCPU演算プロファイルが必要条件と異なり、着順読取と採点をせず停止した。条件を据え置き失敗ジョブだけ1回再実行し、実測SkylakeX・AVX512_SKX・4スレッドで完了。 [固定受領集計](dt-r1-codex-primary-avx2-40-1638.json)

16:41 JST、固定106特徴版の追加候補13件を、既存の462特徴の締切前原本に対応づけて暗号化保存。公式上がり直前履歴による対照候補6件、必要な上がり履歴が不足した枠7件。対象レースの結果読取、学習、本番採用は各0。13件の独立読戻しは保護された既存GitHub Actionsが自動起動した。 [候補固定](https://github.com/haji84/RACE-AI/actions/runs/46598372653) · [固定受領集計](dt-r1-order-half-lap-sealed-1641.json) · [自動起動](https://github.com/haji84/RACE-AI/actions/runs/46600391533) · [独立読戻し](https://github.com/haji84/RACE-AI/actions/runs/46600440757) · [保全](https://github.com/haji84/RACE-AI/actions/runs/46600863904)

16:47 JST、追加候補13件の独立読戻しと最初の原本の保全が完了。公式上がり候補6件を含み、締切は18:05〜23:18 JST。暗号Git履歴の `b49ba531ae5f1b0ce99777137016e5422fdd2bfd` で新規13件と従来14件の計27件を確認。新規13件が同じ462特徴の締切前原本に対応し、前回保全分はすべて保持されている。この追加分の公式着順採点は次の保存結果を待つ。 [保全とGitHub読戻し](dt-r1-order-half-lap-retained-1647.json)

16:47 JST、[公開83原本の結果照合](https://github.com/haji84/RACE-AI/actions/runs/46600855858) は2媒体一致42件、未保存41件、保留0。三連単1・2・4・9・12点は順に5・11・14・19・21/42、二車単1・2点は9・13/42。可変1〜12点は181点で14/42。予想読戻し前の当日結果読み取りは0件。 [結果固定レシート](dt-r1-note-score-1647.json)

16:55 JST、[同じ朝83原本の追加採点](https://github.com/haji84/RACE-AI/actions/runs/46601967195) は公開2媒体一致44件、未保存39件、保留0。三連単1・2・4・9・12点は順に5・11・14・20・22/44、二車単1・2点は9・13/44。可変1〜12点は186点で14/44。対象日結果を読む前に原本全83件を復号照合した。結果コミットは `6a04036064b15fd745d1a2b55a41775c4d5925bf`。 [固定受領集計](dt-r1-note-score-1655.json)

16:55 JST、公式暗号履歴の `ba55a0fa3b05b673050b0eaf5211fa78b7ee49d7` を読み戻し、発走前資料41件を維持して公式着順が12→14件になった。新着2件ともDT-R1・Codexの締切前原本があり、追加の固定106特徴版13件とは重ならない。同一の暗号索引を予想・結果に固定した [2モデルの採点](https://github.com/haji84/RACE-AI/actions/runs/46602568620) を開始。

16:59 JST、[公式2枠の限定観測](https://github.com/haji84/RACE-AI/actions/runs/46601309961) は2枠とも公式着順を認証・保存し、提供元拒否と保留は0件。結果の索引の公式着順14件と照合済み。 [固定受領集計](dt-r1-official-observation-1659.json)

17:10 JST、[公式同条件採点](https://github.com/haji84/RACE-AI/actions/runs/46602568620) は予想・結果を同じ暗号履歴 `ba55a0fa3b05b673050b0eaf5211fa78b7ee49d7` に固定して初回で完了。全40組の原本を再現。公式着順14件、共通の事前原本と公式着順のある13件、共通原本の公式着順未保存27件。三連単1点・二車単1点はDT-R1各2/13（15.38%）、Codex独自各0/13。両指標の探索的対応差は+15.38ポイント、95%区間−24.19〜+46.39ポイント。正式3者対戦は0件。新しい固定106候補13件は個別締切後の公式着順を待って評価する。 [固定集計](dt-r1-codex-primary-avx2-40-1710.json)

17:25 JST、[公開83原本の追加採点](https://github.com/haji84/RACE-AI/actions/runs/46606288137) が完了。2媒体一致46件、未保存37件、保留0。三連単1・2・4・9・12点は順に5・12・15・21・23/46、二車単1・2点は10・14/46。可変1〜12点は193点で15/46。採点前に原本83件を復号して照合した。 [固定集計](dt-r1-note-score-1725.json)

17:26 JST、[基準予想の事前固定専用入口 #596](https://github.com/haji84/RACE-AI/pull/596) を保護main `54bac802ac1bcddeae2af6ab657f27450997d02e` に統合。当日の公式結果を参照せず実時刻で基準予想を固定する。次の113特徴・最終バック3着補正は、最早の予想締切15分前までに暗号物が保存され、基準ジョブも完了したことを別ランナーで確認した原本を使う。修正前の過去監査は既存経路を使う。独立レビューと関連73テストを通過。今日の既知の締切超過を [保護ランナーで検証](https://github.com/haji84/RACE-AI/actions/runs/46607018204) する。

17:30 JST、前向き基準原本の [main保護実行](https://github.com/haji84/RACE-AI/actions/runs/46607018204) は、12月1日の締切後で `BLIND_DAY_BASELINE_T15` を返した。対象日の着順読取り0件、予想暗号artifact0件。公式事前資料が揃う次の適格日に基準保存・同一入力の候補・独立読戻しを実施する。 [固定保留レシート](dt-r1-prospective-baseline-t15-gate-1730.json)

17:43 JST、[公式履歴あり・なしの追加採点](https://github.com/haji84/RACE-AI/actions/runs/46607118184) は、予想・結果を同じ暗号索引 `ba55a0fa3b05b673050b0eaf5211fa78b7ee49d7` に固定し、主予想40件、履歴あり・なし20組を全件再現。公式共通は7→8件。三連単1点・二車単1点は両方式とも各1/8。履歴あり・なしの三連単12点は2/8・3/8、二車単2点は1/8・2/8。両1点の名目95%対応区間は−38.57〜+38.57ポイント。残り12組は公式着順未保存。再現した40件のうち20件に公式履歴を使い、対象278選手行のうち38行で履歴を確認した。 [固定結果](dt-r1-history-pairs-avx2-1743.json)

同実行の最終バック混合・直接比較は公式共通7件で三連単1点・二車単1点が両版各2/7。比較用の保存材料と再計算が一致しない22件を保留した。主予想の別演算プロファイルでの一致も22件だったが、個別枠の対応および最終バック側の不一致項目は未確認のため、原因を確定しない。8〜30日前の個人履歴追加は共通2件で両版とも両1点が各1/2。

17:47 JST、[朝83原本の追加採点](https://github.com/haji84/RACE-AI/actions/runs/46607952390) が完了。公開2媒体の一致47件、結果未保存35件、確定待ち1件。三連単1・2・4・9・12点は順に5・12・15・22・24/47、二車単1・2点は10・14/47。可変1〜12点は200点で15/47。予想原本の読戻し前の当日結果読取は0件。 [固定集計](dt-r1-note-score-1747.json)

18:00 JST、[最終バック比較の完全再現 #597](https://github.com/haji84/RACE-AI/pull/597) を保護main `18492080686654b41ee511749d304bcb13924906` に統合。親で認証した対戦・履歴資料だけを用い、数値部分の差に限り分離プロセスのHaswell・AVX2・4スレッドで、最大23件・40秒まで再実行する。保全済みV4全体への完全一致を要求。前回と同じ公式結果14枠の固定資料の [実行](https://github.com/haji84/RACE-AI/actions/runs/46612235056) を開始。

18:02 JST、[朝83原本の追加採点](https://github.com/haji84/RACE-AI/actions/runs/46612008809) が完了。公開2媒体一致49件、未保存33件、確定待ち1件。三連単1・2・4・9・12点は6・13・16・23・25/49、二車単1・2点は11・15/49。可変1〜12点は204点で16/49。予想の読戻し前には当日の結果を読んでいない。 [固定集計](dt-r1-note-score-1802.json)

18:17 JST、[最終バックの実原本を再現](https://github.com/haji84/RACE-AI/actions/runs/46612235056/attempts/2)。予想・結果を同じ `ba55a0fa3b05b673050b0eaf5211fa78b7ee49d7` で固定。通常演算で18組、主予想も別演算で復元した同じ22組を、実測Haswell・AVX2・4スレッドで保存材料まで完全一致させた。最終バック比較原本は18→40組、公式共通は7→13件、未保存の公式結果は27組。三連単1点・二車単1点は最終バック分布を使う方式と直接着順を予測する方式とも各2/13。探索的な両1点の差は0ポイント、名目95%区間は−27.87〜+27.87ポイント。最終バック先頭の公式ラベル13件の的中数は当日終了前のため公開基準未達。主予想40件と履歴対照20組も復元。初回ホスト差を検出した試行の公式着順読取・採点は各0件。 [固定集計](dt-r1-back-pairs-avx2-1816.json)

夜間固定106特徴候補の最初の18:05枠は、[限定公式観測](https://github.com/haji84/RACE-AI/actions/runs/46613079577) で `OFFICIAL_FORM_FINAL_DIGEST_URL_MISSING`。公式追加0、13候補の採点0。提供元による拒否はなく、公式リンクの確認条件で保留した。公開側で着順確定が確認できた時点または次の公式観測の新規保存を確認して進める。 [固定保留レシート](dt-r1-order-night-result-wait-1817.json)

18:20 JST、[朝83原本の追加採点](https://github.com/haji84/RACE-AI/actions/runs/46614301285) が完了。公開2媒体一致50件、未保存32件、確定待ち1件。三連単1・2・4・9・12点は6・13・16・23・25/50、二車単1・2点は11・15/50。可変1〜12点は207点で16/50。元の予想83件を読み戻してから結果を採点した。 [固定集計](dt-r1-note-score-1820.json)

18:32 JST、公開2媒体で新たに結果一致を確認した18:05枠を [公式限定観測](https://github.com/haji84/RACE-AI/actions/runs/46616728768) で照合し、公式着順1件を認証して保存した。公式暗号索引は `7969a9387f4510ea97e117504d5048f8f143adb4`。公式着順は全15件で、そのうち夜間の固定106候補13件に対応する着順は最初の1件。予想原本 `46598372653` を指定し、[公式追加採点](https://github.com/haji84/RACE-AI/actions/runs/46617565758) を起動。 [集計](dt-r1-official-observation-1832.json)

18:33 JST、[朝83原本の追加採点](https://github.com/haji84/RACE-AI/actions/runs/46617100114) が完了。結果コミット `43e1a8f5a264700649392597909f1db1ada4d4ed` の公開2媒体一致は52件、未保存31件。三連単1・2・4・9・12点は6・14・17・25・27/52、二車単1・2点は12・17/52。可変1〜12点は213点で17/52。予想原本を全件復号照合した時点までの当日結果読取りは0件。 [固定集計](dt-r1-note-score-1833.json)

18:51 JST、[同じ公開83原本の追加採点](https://github.com/haji84/RACE-AI/actions/runs/46620033192) が完了。公開2媒体一致53件、未保存29件、確定待ち1件。三連単1・2・4・9・12点は7・15・18・26・28/53、二車単1・2点は13・18/53。可変1〜12点は215点で18/53。読戻し前の当日結果読取り0件。結果コミットは `603852b2c621a96fc9b2df19606e493b12d86bfb`。新たに公開結果が一致した18:30枠は [公式限定観測](https://github.com/haji84/RACE-AI/actions/runs/46620460651) を開始した。 [固定集計](dt-r1-note-score-1851.json)

18:51 JST、[2候補のActions引継ぎ #598](https://github.com/haji84/RACE-AI/pull/598) を保護main `ebb3477c06f87379cea4ba708a7e5268b2d5650a` へ統合した。独立レビュー、ローカル149テスト、GitHubの対象チェック10件と全ファイル一致を確認。明示登録した公式基準から113特徴版と最終バック3着補正版の固定・別ジョブ読戻しを順につなぎ、GitHub上のT−15完了を検証する。初回の実レース通し確認は、公式事前資料が揃う次の適格日。12月2日の公式保存索引は現時点で未作成。

18:51 JST、[夜間固定106の公式採点](https://github.com/haji84/RACE-AI/actions/runs/46617565758) は索引 `37bcc8153ab095e885029e86af4c9b65b26137bc` で事前原本13組を確認。完全一致0組で公式採点を保留した。通常106版の数値差10、凍結版の数値差1、履歴なし対照の市場ハッシュ差2。既存の凍結版の再試行はHaswell・AVX2・4スレッドで14/14の一致を確認したが、処理上限で3試行が残り、106版と半周版の演算設定は未確定。保全済み原本に完全一致した組だけを採点対象とする。 [固定保留集計](dt-r1-order-night-score-hold-1851.json)

19:03 JST、[18:30枠の公式限定観測](https://github.com/haji84/RACE-AI/actions/runs/46620460651) が公式着順1件を追加し完了。公式暗号索引 `a38943f59ff8a885ba81440c86c5610227a640e0` で全16件、追加夜間候補13件に対応する着順は2件。公開側は [最新の取得](https://github.com/haji84/RACE-AI/actions/runs/46622241598) で一致54件。公開固定83原本の [追加採点](https://github.com/haji84/RACE-AI/actions/runs/46622804744) を開始。 [公式観測の固定集計](dt-r1-official-observation-1903.json)

19:06 JST、[固定83原本の公開採点](https://github.com/haji84/RACE-AI/actions/runs/46622804744) は公開2媒体で一致54件、未保存28件、確定待ち1件。三連単1・2・4・9・12点は8・16・19・27・29/54、二車単1・2点は14・19/54、可変1〜12点は219点で19/54。結果コミット `da4693c0fd24789d5d49afcb7e665353c8be9187`。原本読戻し前の当日結果読取りは0件。 [固定集計](dt-r1-note-score-1906.json)

19:06 JST、[実測Haswell・AVX2の固定原本再現 #599](https://github.com/haji84/RACE-AI/pull/599) を開いた。前向き半周採点の固定アーカイブ指定時だけ演算設定を切り替え、実効条件を原本取得前に検査する。試験134件と独立109件が成功。統合後に前回と同じアーカイブ `37bcc8153ab095e885029e86af4c9b65b26137bc` を指定して実レースの原本一致件数を検証する。既存の [着順を開かない原因診断](https://github.com/haji84/RACE-AI/actions/runs/46621472793) は公式限定観測の完了後に開始した。

19:09 JST、[固定原本の実測プロファイル再現 #599](https://github.com/haji84/RACE-AI/pull/599) を保護main `becb1fc440977b445cbe2a774993ae164f23cdd9` に統合し、必須チェックと検証対象PRの全ファイル一致を確認した。前回と同じ13組の事前原本・結果索引 `37bcc8153ab095e885029e86af4c9b65b26137bc` を使う [Haswell・AVX2の採点実行](https://github.com/haji84/RACE-AI/actions/runs/46623652748) を開始。19:11:54以降、この採点と従来の数値診断ジョブが別の実行で同時稼働することをGitHub上で確認した。

19:15 JST、[結果非参照の数値診断](https://github.com/haji84/RACE-AI/actions/runs/46621472793) が完了。通常のSkylakeX・AVX512_SKX・4スレッドで、凍結側の予想数値差7、履歴なし対照の市場ハッシュ差6。13組とも106候補の照合に進まず、対象着順読取り0。履歴なし対照の診断3件は、既存の通常・単一スレッド・AVX2単独・Haswell単独・Nehalem単独の各設定で保存ハッシュへの一致0。HaswellとAVX2の併用は同一索引を明示指定した別実行で調べる。 [固定診断集計](dt-r1-order-night-native-numerics-1915.json)

既存A/Bの [最新定期実行46622022210](https://github.com/haji84/RACE-AI/actions/runs/46622022210) は所有者確認済みの部分資料を取得し、PR71入力不足で `HOLD_OWNER_SOURCE_PARTIAL_NO_COMPLETE_PR71_INPUT`。復元確認用の新規原本はなく、既存A/B各50%の統合分布を含む3者の正式照合は引き続きその原本の確認を待つ。

19:19 JST、[同じ夜間13組の公式採点](https://github.com/haji84/RACE-AI/actions/runs/46623652748) が保護main `becb1fc440977b445cbe2a774993ae164f23cdd9` と前回と同じ暗号索引 `37bcc8153ab095e885029e86af4c9b65b26137bc` で完了。実測Haswell・AVX2・4スレッドで凍結462と固定106の原本を全13組完全再現した。凍結側の追加演算の試行は0、復元の保留は0。公式上がり追加版も対応する6組を完全再現。残る7組は締切前に使える上がり履歴がなかった。固定索引での公式共通は1組。凍結版・固定106版とも三連単1点0/1、二車単1点1/1。上がり追加版も両1点が同じで、三連単9点では固定106が0/1、上がり追加が1/1だった。1組の暫定集計を保存し、追加の公式結果で比較を継続する。安全な受領ZIP `15474872319` の実バイトSHA-256は `4d3c5c7f2e0ddeafe77069b9fd384c40c0c1731ca0d85e9275ed650ab14aa7a8`。 [固定集計](dt-r1-order-night-avx2-13-1919.json)

19:22 JST、公式暗号索引 `6bd3df49ad48a04a6a0cd0360931f4b3c51c6fa2` で着順全17件を確認した。夜間固定106の原本13組に対応する公式着順が3件に増加。同じ予想・実測Haswell・AVX2・4スレッドで、[新しい公式索引の追加採点](https://github.com/haji84/RACE-AI/actions/runs/46625973432) を起動した。

19:23 JST、[固定83原本の公開採点](https://github.com/haji84/RACE-AI/actions/runs/46625303019) は2媒体一致55件、未保存27件、確定待ち1件。三連単1・2・4・9・12点は8・16・19・28・30/55、二車単1・2点は14・20/55、可変1〜12点は221点で19/55。結果コミット `fecfc80a03ec365a296aa0f653b36721e075f21e`。原本読戻し完了までの当日結果読取り0件。 [固定集計](dt-r1-note-score-1923.json)

19:30 JST、[18:56枠の限定公式観測](https://github.com/haji84/RACE-AI/actions/runs/46625305993) は1件を保全し完了。公式暗号索引 `6bd3df49ad48a04a6a0cd0360931f4b3c51c6fa2` で全17件、夜間固定106候補13件に対応する着順は3件。 [公式観測の固定集計](dt-r1-official-observation-1930.json)

19:33 JST、[夜間13組の追加公式採点](https://github.com/haji84/RACE-AI/actions/runs/46625973432) が保護main `becb1fc440977b445cbe2a774993ae164f23cdd9` と同一の予想・結果索引 `6bd3df49ad48a04a6a0cd0360931f4b3c51c6fa2` で完了。実測Haswell・AVX2・4スレッドで13組完全再現、凍結側代替試行0。公式上がり追加版は事前に履歴が揃った6組を全件再現し、7組は履歴不足。通常の公式共通3組。三連単1点は凍結462が1/3、固定106が0/3、上がり追加が1/3。二車単1点は順に3/3・1/3・1/3。固定106と上がり追加の三連単1点差は+33.33ポイント、探索的95%区間は−57.58〜+82.50ポイント。三連単9点は固定106が2/3、上がり追加が3/3。上がり追加比較の残り3組は公式着順未保存。安全な受領ZIP `15477396277` はSHA-256 `162f642fc8a0055268074beeeacde8153d7e997f4612581df9452fe6a13edb3e` と一致。 [固定集計](dt-r1-order-night-avx2-3-official-1933.json)

19:36 JST、[公式着順17件の2モデル比較・試行1](https://github.com/haji84/RACE-AI/actions/runs/46626678086/attempts/1) は、実測Haswell・AVX2・4スレッドで所定のSkylakeX・AVX512_SKX・4スレッドを満たさず、公式着順読取り、公式照会、採点すべて0で保留した。保護main `becb1fc440977b445cbe2a774993ae164f23cdd9` と暗号索引 `6bd3df49ad48a04a6a0cd0360931f4b3c51c6fa2` を固定し、19:39 JSTに [失敗したジョブだけを再試行](https://github.com/haji84/RACE-AI/actions/runs/46626678086/attempts/2) した。 [試行1の固定受領](dt-r1-codex-primary-profile-hold-1936.json)

19:39 JST、[固定1点の確率監査 #600](https://github.com/haji84/RACE-AI/pull/600) を保護main `b8385321025f13fa818bcd4be78804fca9ae0d16` に統合。必須チェック成功後、PRとmainの全ファイル一致を確認した。既存の実測固定復元と主予想だけの監査を同一暗号索引で使い、90・80・60%の基準を適用する [公式12月1日監査46628820764](https://github.com/haji84/RACE-AI/actions/runs/46628820764) を起動。閾値別成績と個票は所有者向け暗号成果物に格納される。

19:40 JST、[公開固定83原本の結果照合](https://github.com/haji84/RACE-AI/actions/runs/46628030602) は2媒体一致57件、未保存26件、確定待ち0件。三連単1・2・4・9・12点は9・17・20・29・31/57、二車単1・2点は15・21/57、可変1〜12点は226点で20/57。結果コミット `1170beebfb4fdc8a4a995e9f61e837af8aac9468`。原本復号と照合の完了まで当日の結果読取り0件。 [固定集計](dt-r1-note-score-1940.json)

19:40 JST、[同じ予想・結果の2モデル比較の試行2](https://github.com/haji84/RACE-AI/actions/runs/46626678086/attempts/2) も実効Haswell・AVX2・4スレッドで必要プロファイル未達。試行1と同じ受領バイト列で、公式着順読取り、照会、採点各0。試行2の受領ZIP `15478151270` のSHAを確認。次の再現は前回完了証拠の再利用を検討する。19:43 JSTに [40組完全再現・公式13組採点を終えた旧実行](https://github.com/haji84/RACE-AI/actions/runs/46602568620) の固定索引と今回の公式17件索引で、DT-R1とCodexの暗号バッチ・最初のスロットの全Gitツリー、公式事前原本41件と台帳参照、旧公式着順14件の参照が一致することを確認した。 [GitHubの暗号原本比較](dt-r1-codex-pair-original-tree-1943.json)

19:43 JST、最新公式暗号索引 `86e76fde7cd885bab0737324a8e3f2efb03a99ac` で着順18件、夜間候補13件の対応結果4件を確認。固定106および公式上がり追加の [公式追加採点46629548046](https://github.com/haji84/RACE-AI/actions/runs/46629548046) を同じ予想原本と実測Haswell・AVX2で起動した。

19:46 JST、[旧実行46602568620の予想保全版](https://github.com/haji84/RACE-AI/actions/runs/46602568620) `ba55a0fa3b05b673050b0eaf5211fa78b7ee49d7` が公式18件の索引 `86e76fde7cd885bab0737324a8e3f2efb03a99ac` の直接比較で祖先になることをGitHub APIで検証。両モデル4個の暗号GitツリーID、公式事前原本41件、台帳、旧公式14件が一致。旧保護受領に結び付いた全40組の認証を再利用し、同じ暗号原本を復号・認証して全18件の結果を既存採点へ渡せるかを独立確認した。旧14件も同じ確定結果の認証を行う。MAC上の読み取り専用比較では着順・予想の個票を開いていない。 [固定のツリー比較](dt-r1-codex-pair-original-tree-1943.json)

19:47 JST、[公式19:22枠の観測](https://github.com/haji84/RACE-AI/actions/runs/46628033984) が公式着順1件を保存して完了。公式索引 `86e76fde7cd885bab0737324a8e3f2efb03a99ac` は全18件、夜間候補13組に対応する結果4件。 [限定観測の固定集計](dt-r1-official-observation-1947.json)

19:49 JST、[公開結果の更新](https://github.com/haji84/RACE-AI/actions/runs/46630035641) で公開2媒体の一致58件と結果コミット `ec5067df97d49289c94c63e47554724088414603` を確認し、[同じ83原本の公開追加採点46630404504](https://github.com/haji84/RACE-AI/actions/runs/46630404504) を登録した。採点集計が確定するまで、実照合済みは直前の57件を表示する。

19:55 JST、[固定1点の公式確率監査46628820764](https://github.com/haji84/RACE-AI/actions/runs/46628820764) は保護main `b8385321025f13fa818bcd4be78804fca9ae0d16` と予想・結果共通索引 `6bd3df49ad48a04a6a0cd0360931f4b3c51c6fa2` で完了。通常SkylakeX、補助Haswell・AVX2の22回すべてが完全一致し、主予想40件を完全再現。登録59件、通常公式結果17件のうち、締切前予想と結び付く16件を固定1点で監査した。履歴なし対照の市場ハッシュだけが異なった13件では主予想の再現を全件確認し、対照は確率監査に入れていない。90・80・60%の各閾値の成績と個票を既存所有者鍵に暗号化し、実行中の復号照合と、GitHubから読み戻した受領ZIP・暗号ZIP・暗号本体・受領ハッシュの一致を確認した。暗号本体SHA-256 `1e41eba7362c4af1821f7445a59d48995dfd109b0ef89523cb0dabb1ae34ec3b`。 [公開集計](dt-r1-fixed-one-probability-1955.json) · [所有者向け暗号成果物](dt-r1-fixed-one-probability-1955.sealed.json)

20:05 JST、[夜間候補の公式着順による追加採点46629548046](https://github.com/haji84/RACE-AI/actions/runs/46629548046) が完了。保護main `b8385321025f13fa818bcd4be78804fca9ae0d16`、同一の予想・結果固定版 `86e76fde7cd885bab0737324a8e3f2efb03a99ac`、実測Haswell・AVX2・4スレッドを使用。現行・通常106を13組とも再現し、上がり追加は履歴のある6組を再現した。公式共通4組の三連単1点は現行462が2/4、通常106が0/4、上がり追加が1/4。二車単1点は順に4/4、1/4、1/4。上がり追加の通常106比は三連単で+25ポイント（探索的95%区間−51.93〜+74.10）、二車単は差0。現行より改善したとは判定できない。公式未保存は13組のうち9組、上がり履歴のある6組のうち2組。 [ハッシュ照合済みの集計](dt-r1-order-night-avx2-4-official-2005.json)

20:08 JST、[固定83原本の公開結果照合46630404504](https://github.com/haji84/RACE-AI/actions/runs/46630404504) は公開2媒体で一致59件、未保存23件、結果待ち1件。結果コミットは `e2361a59d49f98229f4e58d0983001108abfe4f7`。三連単1・2・4・9・12点は9・17・20・29・31/59、二車単1・2点は15・21/59。可変1〜12点は231点で20/59。直前と同じ暗号原本83件を使い、全件を読み戻すまで当日結果の読取りは0件。 [ハッシュ照合済みの集計](dt-r1-note-score-2008.json)

20:07 JST、公開2媒体で19:48枠の一致を確認後、同じ候補13組から該当1組に絞り、[公式の確定結果取得46633484887](https://github.com/haji84/RACE-AI/actions/runs/46633484887) を既存ワークフローに登録。追加の公式着順が保存された後に採点分母を更新する。

20:17 JST、[PR #601](https://github.com/haji84/RACE-AI/pull/601) を保護main `3ee3bcdd4526b3f3ec2b19863bc41c7b42f715f0` に統合し、レビュー済みPRと同一の全ツリーを読戻し確認した。現行の40組を再現済みの成功受領 `46602568620` と結び付ける手順は、141件のローカル回帰試験と98件の独立レビュー試験、GitHubの必須チェックを通過。新索引 `3d752ad8de4da55a597d3995515ab83affef9a20` の19公式結果・出走原本41件・旧履歴の継承と、予想4ツリーの同一性をGitHubで確認し、[DT-R1・Codex実データ運用46635017810](https://github.com/haji84/RACE-AI/actions/runs/46635017810) を開始した。

20:18 JST、19:48枠の公式着順が同じ索引に保存されたことを確認。夜間の固定13組に対する [上がり追加の公式採点46635143944](https://github.com/haji84/RACE-AI/actions/runs/46635143944) を同じ候補原本と実測プロファイル指定で登録した。

20:19 JST、[確率監査の4日集計 #602](https://github.com/haji84/RACE-AI/pull/602) を登録。既存3日の公式111件に12月1日の16件を加え、同じ固定1点・90/80/60%と日別の固定コミットで照合する。4暗号ファイルのSHAを確認し、対象40試験が成功した。実データ集計は保護mainへの統合後に実行する。

20:20 JST、[公式観測46633484887](https://github.com/haji84/RACE-AI/actions/runs/46633484887) は14回の取得要求で登録した1件を保存し、公式着順19件となった。受領ZIPと集計のハッシュをGitHubから再確認した。 [公式観測集計](dt-r1-official-observation-2020.json)

20:22 JST、[確率監査の4日集計 #602](https://github.com/haji84/RACE-AI/pull/602) を必須チェック後に保護main `a67a73e3c428afa0efeca9062f8571a68cfaa318` に統合。レビューした全Gitツリーとの一致を確認し、[公式4日集計46635859854](https://github.com/haji84/RACE-AI/actions/runs/46635859854) を登録した。

20:23 JST、[公開結果の更新46635490189](https://github.com/haji84/RACE-AI/actions/runs/46635490189) の結果版 `4507cd452bd97642b4c5192a7119fceef0595c83` で2媒体一致60件、結果待ち1件を確認し、[固定83原本の追加採点46635906848](https://github.com/haji84/RACE-AI/actions/runs/46635906848) を登録。採点済みの分母は同実行の受領で確認する。

20:24 JST、[保護Actionsの2モデル比較46635017810](https://github.com/haji84/RACE-AI/actions/runs/46635017810) が完了。旧成功受領 `46602568620` と固定予想版 `ba55a0fa3b05b673050b0eaf5211fa78b7ee49d7` に結び付く締切前の40組を復元し、予想を再計算せず公式19件の固定版 `3d752ad8de4da55a597d3995515ab83affef9a20` を認証した。公式結果と両モデルの予想がある共通18件で、三連単1点はDT-R1 4/18、Codex 2/18、二車単1点は6/18、3/18。DT-R1の差は三連単+11.11ポイント（探索的95%区間−19.18〜+36.55）、二車単+16.67ポイント（−16.75〜+42.81）。どちらも区間は0を含む。残る共通22件は公式結果待ちで、公式19件のうち1件には比較対象の予想原本がない。正式な3者共通レースは0件。保護main `3ee3bcdd4526b3f3ec2b19863bc41c7b42f715f0` の受領ZIPと集計SHA-256を検索元から再照合した。 [固定集計](dt-r1-codex-prior-pair-2024.json)

20:35 JST、[夜間候補の公式採点46635143944](https://github.com/haji84/RACE-AI/actions/runs/46635143944) は予想13組を実測Haswell・AVX2・4スレッドですべて再現し、上がりタイムを使えた6組を個別に再現した。公式固定版 `3d752ad8de4da55a597d3995515ab83affef9a20` の共通5組の三連単1点は現行462が2/5、通常106が0/5、上がり追加が1/5。二車単1点は順に4/5、1/5、1/5。上がり追加の通常106比は三連単+20ポイント（探索的95%区間−47.15〜+67.10）、二車単差0。現行を上回る実証は得られていない。履歴のある6組中1組は公式着順未保存。受領ZIPと集計のハッシュをGitHubから確認した。 [固定集計](dt-r1-order-night-avx2-5-official-2035.json)

20:38 JST、[保護Actionsの固定1点4日監査46635859854](https://github.com/haji84/RACE-AI/actions/runs/46635859854) が完了。11月28日から12月1日に登録226件、復元153件、公式共通127件。日別の採点数31・51・29・16件を固定し、三連単1点の的中は14/127（11.02%）、二車単1点は24/127（18.90%）。平均生確率は9.64%と20.19%、Brierは0.093122と0.141516。三連単・二車単とも90・80・60%に達する原本は各0件。この4日では各閾値の信頼性を推定できない。日別入力コミット、集計ZIP、平文が集計項目だけであることをGitHubから読み戻して確認した。 [固定集計](dt-r1-fixed-one-four-day-rollup-2038.json)

20:41 JST、[固定83原本の公開結果照合46635906848](https://github.com/haji84/RACE-AI/actions/runs/46635906848) は保護main `a67a73e3c428afa0efeca9062f8571a68cfaa318` で固定した83予想を復元し、その後に [公開更新46638706281](https://github.com/haji84/RACE-AI/actions/runs/46638706281) の結果コミット `2a2f3384f40947bd971185c2089bdea9ab78b850` を採点。公開2媒体の一致は62件、未保存20件、結果待ち1件。三連単1・2・4・9・12点は9・17・20・29・31/62、二車単1・2点は15・21/62、可変1〜12点は252点で20/62。予想原本の集合ハッシュ、全件読戻し前の当日結果読取り0件、同実行ZIPと集計SHAを確認した。 [固定集計](dt-r1-note-score-2041.json)

20:51 JST、[保護Actionsの2モデル再照合46639270312](https://github.com/haji84/RACE-AI/actions/runs/46639270312) が保護main `a67a73e3c428afa0efeca9062f8571a68cfaa318` と公式結果版 `060cae47973ecc0d1674797bd7424db4ba9401fa` で完了。締切前の同一40組を復元し、予想再計算0件で公式20件を確認。両モデル共通19件の三連単1点はDT-R1 4/19、Codex 3/19。二車単1点は6/19、4/19。DT-R1の差は三連単+5.26ポイント（探索的95%区間−25.97〜+34.29）、二車単+10.53ポイント（−23.67〜+40.32）。共通21組は公式着順未保存、公式20件のうち1件に比較対象の予想原本がない。3モデル共通の正式採点は0件。 [ハッシュ確認済み集計](dt-r1-codex-prior-pair-2051.json)

21:16 JST、[固定83原本の公開結果照合46643956931](https://github.com/haji84/RACE-AI/actions/runs/46643956931) は公開結果版 `bbd85917d65e1bdc0cab7ac87fd4e982c9e0553b` の公開2媒体一致66件を採点した。未保存16件、結果待ち1件。三連単1・2・4・9・12点は9・17・22・31・33/66、二車単1・2点は15・21/66、可変1〜12点は276点で22/66。予想原本83件は早朝固定と同じ集合で、全件読戻し完了までは当日結果の読取り0件。 [ハッシュ確認済み集計](dt-r1-note-score-2116.json)

21:22 JST、[保護Actionsの公式三連単払戻照合46644077427](https://github.com/haji84/RACE-AI/actions/runs/46644077427) が保護main `f9403853f55498e1e46f53a46c89a989917e2dc3` で完了。11月28日から12月1日の固定1点監査と同じ公式結果版で、締切前の暗号原本と照合済みの127件を100円単位で再認証した。三連単1点は14/127的中、仮想投資12,700円、確定払戻8,670円、差引−4,030円、仮想回収率68.27%。公式払戻単位が確認できなかった件数は0。提供元への追加通信、新規予想、学習、状態書込みは各0件。出力は集計に限り、ZIPと受領のSHA-256を確認した。二車単の公式払戻と選定時点オッズの認証は残る。 [固定集計](dt-r1-fixed-one-official-payout-2122.json)

21:25 JST、予想83件を固定した版 `662251b728b78191ea084f96c688fd7d04399f8e` までの公開予想ブランチを確認。12月1日の `live-odds`、`odds`、`market-odds` の対象パスはいずれも存在せず、このGit履歴に固定時点のオッズ資料は確認できなかった。後日の公開更新にあるオッズは当初原本の比較から外す。予想と同時点のオッズを使う試験は、事前に両方を保全した適格日で継続する。 [固定版のオッズ保存照合](dt-r1-note-odds-at-origin-2125.json)

公式索引 `d9aea90e66874421d358ce57f30aa27179c9c07f` の着順は23件。旧20件の結果履歴、事前原本41件と台帳参照、両モデルの予想ツリーは同一。追加3件が両モデルの原本に対応するうち、1件は夜間候補13組に含まれる。 [夜間候補の追加採点46645238942](https://github.com/haji84/RACE-AI/actions/runs/46645238942) · [同じ40原本の追加採点46645243781](https://github.com/haji84/RACE-AI/actions/runs/46645243781)

21:33 JST、[公式上がり候補の追加採点46645238942](https://github.com/haji84/RACE-AI/actions/runs/46645238942) は公式固定索引 `d9aea90e66874421d358ce57f30aa27179c9c07f` と実測Haswell・AVX2で13組を再現。上がり履歴を使えた6組の公式着順が揃った。三連単1点は現行462が2/6、通常106が0/6、上がり追加が1/6。二車単1点は順に4/6、1/6、1/6。上がり追加の通常106との差は三連単+16.67ポイント（探索的95%区間−43.10〜+61.25）、二車単0ポイント。現行を上回る改善の実証は得られていない。 [固定集計](dt-r1-order-night-avx2-6-official-2133.json)

21:34 JST、[同じ予想保存実行46515175482](https://github.com/haji84/RACE-AI/actions/runs/46515175482) の実行ログで、すでに受理した出走資料から66件分の価格を暗号化したことを確認。予想の固定は06:21:18.065 JST、価格封筒は06:21:25.192 JST。価格暗号ファイルをGitから読み戻してSHA-256を確認した。カードのSHAと観測時刻が一致するかを所有者鍵と元予想で検証する。 [同一実行の価格暗号証拠](dt-r1-same-run-market-odds-2134.json)

21:40 JST、[保護Actionsの2モデル再照合46645243781](https://github.com/haji84/RACE-AI/actions/runs/46645243781) が保護main `f9403853f55498e1e46f53a46c89a989917e2dc3` と公式23件の固定版を使用して完了。既存の同じ40組から予想再計算0件で採点。公式結果と両予想がある共通22件の三連単1点はDT-R1 4/22、Codex 3/22、二車単1点は7/22と5/22。差は三連単+4.55ポイント（探索的95%区間−23.17〜+30.57）、二車単+9.09ポイント（−21.20〜+36.00）。共通18組は公式着順未保存、公式23件のうち1件は比較対象の原本未保存。正式3者比較0件。 [ハッシュ確認済み集計](dt-r1-codex-prior-pair-2140.json)

## GitHub Actions全面移行の着手

21:38 JSTの所有者指示を受領。公式取得、別ランナー読戻し、公開、照合は既存のGitHub実走で確認済み。Macの定期処理は6件、単発スリープ抑止は終了。独立な初回実用成果は、既存定期ワークフローでの公式監視の読取りと、公式事前資料を検出した締切前比較の自動初回固定。実装・確認の開始時見積もりは各30〜60分、監視については保護mainの次回定期実行、比較については次の適格開催日の公式原本とT−15前の別ランナー完了が依存条件。公式監視の書込み元の切替には、未確認dispatchも保持する運用証跡と別ランナー比較が必要。Mac運用表示の切替には、同じ表示先でGitHub集計を照合する必要がある。WINTICKET通常再生と独立レビューには既存の承認範囲と私有データの引渡しが必要で、所要時間は承認済み資料の入力に依存する。 [公式一連の実行](https://github.com/haji84/RACE-AI/actions/runs/46574755584) · [直近の公開結果実行](https://github.com/haji84/RACE-AI/actions/runs/46643503580)

21:48 JST、[PR #604](https://github.com/haji84/RACE-AI/pull/604) の保護main `c4f7244d848abcdf2d224d13cf5fb68b8ae8e71a` で [別ランナー46649183332](https://github.com/haji84/RACE-AI/actions/runs/46649183332) が83予想を復元。元の出走資料のSHA、URL、車番、観測時刻が予想計算前と一致した価格は66件、計算前に価格まで暗号保存された件数は0。固定1点で66/83、元の適応1〜12点は60/83で全ての価格があり、6/83は部分取得。元の全387点中262点の価格を確認した。結果閲覧、払戻評価、提供元通信、書込みは行っていない。 [ハッシュ確認済み集計](dt-r1-note-same-card-quote-2148.json)

22:05 JST、[PR #605](https://github.com/haji84/RACE-AI/pull/605) を保護main `8523b7f73c998900dcdc5b320a31bef0a37154f6` に統合。必須CIと全Gitツリーを照合した。[同版のHosted実行46652657523](https://github.com/haji84/RACE-AI/actions/runs/46652657523/job/142660682722) は標準Actionsトークンで正本GitHub JSONを7件取得し、実行中の公式SPと証跡未確認のGORIONEを保留。12月1日の締切前比較は公式結果が保存済みだったため保留。起動試行0件。定期実行の空白を考慮し、保護mainの公式取得・独立読戻し両ジョブの成功通知も入口に加えた。実際の公式取得成功46574755584を読取り検証し、取り消し46578504215は拒否した。次の適格開催日で自動起動と締切前の完了を確認する。 [固定集計](dt-r1-hosted-migration-2205.json)

22:14 JST、既に利用していた映像ラベル1レース6観測について、Macのフル入力SHA `8472bc0d0f863ff29f362d2b83eaf34f707b88afbefe6904b38db2ac5fb40ab3` を照合。承認済み数値の必要列への投影からエンジン固定版 `60fa772f788bee3c51e7c86269a494961c9b2515` で選手プロファイルと評価の従来出力をバイト単位で再現した。素材映像と画像を入れず、既存の所有者鍵で暗号化した4,258バイトを既存保管枝に追記し、暗号文SHAを独立に読み戻した。 [暗号書庫](https://github.com/haji84/RACE-AI/commit/5f40bc59ea314d0e0019f8e4b14d0b803630d2cd) · [保護実行PR #606](https://github.com/haji84/RACE-AI/pull/606)

22:22 JST、[保護実行46655190592](https://github.com/haji84/RACE-AI/actions/runs/46655190592/job/142671234746) は [#606](https://github.com/haji84/RACE-AI/pull/606) の保護main `5e521ae692e4496effc7deb7247ee8c2d81c2327` で完了。既存所有者鍵で承認済み1レース6観測を復号し、固定した学習処理からMacで保存されていた選手プロファイルと数値試験をSHAまで完全再現。提供元通信0、既存公開モデルへの昇格なし。暗号Git保存、別Hostedランナーの取得・復号・再計算、個票を含まない集計成果物を確認。 [固定集計](dt-r1-reviewed-video-actions-2222.json)

移行の残工程。公式監視はGitHubで判断を確認済み。起動の切替にはMacの直近公式試行の引渡しと同一条件での起動証明が残る。現行Macの最新試行は12月1日13:49:23 JSTに受理され、対応するGitHub実行46578504215の後続は取り消し。現行ガードはその後の起動を保留している。締切前比較の真正な初回は、次の適格開催日の公式原本保存と別ランナー確認を待つ。映像の通常再生・新規観測の独立確認、より大きい履歴研究の比較チェックポイントと承認済み入力の引渡し、Mac運用表示は残る。

21:38 JSTごろの移行着手から、保護Actionsの公式監視確認まで約27分、同じ映像数値の保護再現まで約44分。公式監視PRでは既存の旧経路テストが参照していた判断箇所を修正し、映像数値PRでは独立レビュー後に承認済み暗号入力と実行待機列を固定した。全面移行の受入時間および今回区間の全エージェントトークンは未確定。

22:41 JST、[公開更新46658117204](https://github.com/haji84/RACE-AI/actions/runs/46658117204) の結果版 `d054ed4431e2ae03411c7d4303e34b8b5a8aad5d` を、[保護Actions 46658425031](https://github.com/haji84/RACE-AI/actions/runs/46658425031/job/142682777388) で採点。朝に保存した83原本を一致する集合SHAで読み戻し、完了するまで当日結果を読んだ件数は0。公開2媒体で一致した76件の三連単1・2・4・9・12点は10・18・24・34・36/76、二車単1・2点は16・23/76、可変1〜12点は計350点で23/76。結果未保存6件、待ち1件。比較元の公式共通22件や正式3モデル対戦とは別の集計。集計SHA-256 `863059f4fae465c2f1e578d88cd582816308f1c48334bf71569ef94b3c5cec7b`、提供元通信と状態書込みは採点側では各0件。 [固定集計](dt-r1-note-score-2241.json)

### 公開結果からの自動採点を実データで確認

[PR #607](https://github.com/haji84/RACE-AI/pull/607) の保護main `3aacf74ebcf226d408f8a2c02f949210207c8038` で、[公開結果更新46665065642](https://github.com/haji84/RACE-AI/actions/runs/46665065642) の完了から5秒後に [採点46665331952](https://github.com/haji84/RACE-AI/actions/runs/46665331952/job/142705595311) が自動起動し36秒で完了した。採点の起点は承認済み `46515175482@1` の予想83件。前回との暗号原本集合SHAおよびモデルSHAが一致。照合した公開2媒体一致は結果版 `d9adced6ee98cebafb48175d1914dc4ad40bf14b` の80件、未保存2件、待ち1件。同一分母80で三連単1点11、二車単1点17、可変1〜12点24（369点）。採点ランナーの提供元通信と新規予想は各0件。実行成果物のZIP SHAをGitHubのdigestで照合し、同じ公開集計をGit版 `138af7fa88b1eb542f703d914eb156bdf108c500` と照合した。 [集計版](https://github.com/haji84/RACE-AI/blob/138af7fa88b1eb542f703d914eb156bdf108c500/measurements/dt-r1-note-score-2026-12-01.json) · [固定受領](dt-r1-actions-public-auto-score-2316.json)

新経路はGitの出走者表・結果オブジェクトを比較して変化を検出する。実結果枝をメタデータだけで取得した検査はダウンロード済み本文0件。原本の独立読戻し後に、同一コミットの2資料だけを採点に使う。関連183試験が通過。12月1日分を登録し、別の確定予想群は承認済み実行と試行番号を同じ設定に追加する。今回の担当開始22:55 JSTから実データの自動採点成功まで約21分。

23:20 JST、[復旧モードの実行46665638641](https://github.com/haji84/RACE-AI/actions/runs/46665638641/job/142708716090) が同じ結果版に対して `DT_R1_NOTE_AUTO_SCORE_NO_NEW_SNAPSHOT` を返した。保管枝は `138af7fa88b1eb542f703d914eb156bdf108c500` のまま。保護成果物のZIPと集計のSHAを照合した。同じ版の再採点・重複書込みを省略することを実環境で確認した。

公式取得と別ランナー確認を完了した定期実行は [46563768535](https://github.com/haji84/RACE-AI/actions/runs/46563768535) にあり、公式結果照合まで成功した実行は [46574755584](https://github.com/haji84/RACE-AI/actions/runs/46574755584)。#607後の公式側push [46665022113](https://github.com/haji84/RACE-AI/actions/runs/46665022113) は契約試験成功、準備確認で `HOLD_NATIONWIDE_AB_NOT_SELECTED`。提供元を使う公式取得への切替証拠は次の適格開催日の取得・独立読戻しから集める。旧Mac運用集計の公開履歴を保持し、Hostedの稼働数は既存Actionsの実行結果を使用する。新規映像の再生・観測は既存承認経路からの入力待ち。

### 12月2日 00:00 JST 固定127件の公式払戻監査

[PR #608](https://github.com/haji84/RACE-AI/pull/608) の保護main `573b070493e86e5ca08484d9bc7386ac7dcd8497` で [実行46672439050](https://github.com/haji84/RACE-AI/actions/runs/46672439050/job/142732822299) が成功。11/28〜12/01の固定1点・公式結果127件を同じ暗号原本と結果コミットで再検証した。三連単の127件、14的中、仮想投資12,700円、払戻8,670円と全額認証を [先行実行46644077427](https://github.com/haji84/RACE-AI/actions/runs/46644077427) と一致確認。二車単1点は24/127。公式払戻の対象データには標準欄の `RT3HaraiGakuDispItemSubData` と `RH3HaraiGakuDispItemSubData` が各127件存在し、確認できた二車単欄は0件。公式二車単の払戻認証は0/127で、回収率を保留した。提供元通信と状態書込みは各0件。保護成果物のZIPと集計のSHAを照合。 [固定受領](dt-r1-fixed-one-official-exacta-0000.json)

既存公開2媒体の結果版 `d9adced6ee98cebafb48175d1914dc4ad40bf14b` で、対応する4日分の車券価格を確認。公式結果索引と公開価格の競輪レース識別子が一致する候補は、固定127件中の下限124件、上限127件。固定原本、同一出走者、両締切後の時刻、公式上位3着の再照合と金額の集計を次に行う。公式二車単の払戻認証は保留のまま保持する。

12/02の公式原本索引は00:00 JST直後に未保存。過去7日のB印は公式ID・時刻の認証から既存の履歴へ投影できる。11/29は51枠中37、353選手行中170で確認、30走の履歴を確認した選手0人。単純なB率追加で打ち切った試験を繰り返さず、B先頭確率を3着へ反映する候補は統合済みの保護経路で次の適格日を待つ。 [履歴の実測](https://github.com/haji84/RACE-AI/actions/runs/46271794084) · [前向き試験条件](https://github.com/haji84/RACE-AI/blob/573b070493e86e5ca08484d9bc7386ac7dcd8497/research/chatgpt_dt_r1/evidence/20261201-back-third-transition/PROTOCOL.md)
