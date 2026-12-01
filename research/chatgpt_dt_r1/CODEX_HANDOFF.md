# DT-R1 / Codex 開発担当引継ぎ

更新日 2026-12-01 JST。所有者の指示に従い、ChatGPTで作成してきたDT-R1を名称変更せずCodexに引き継いで開発を続ける。映像は常時追加する独立工程として継続する。

## 12月1日の再開地点

公開結果による固定予想の追加採点は、既存の公開結果ワークフロー成功後に保護mainで起動する。対象は `config/keirin-dt-r1-note-score.json` に反映した予想日の確定実行と試行番号。12月1日は `46515175482@1` の83件。公開結果と出走者表のGitオブジェクトが同じ場合、採点を省略する。結果本文は固定予想を別ランナーで認証した後、同一コミットから読む。集計と参照SHAは `state/keirin-public-forecasts` の `measurements/dt-r1-note-score-<JST日付>.json` に保存する。再開時は `KEIRIN result updates` の `dt-r1-note-score-auto` で同じ条件を確認できる。既存の二媒体照合を使う研究成績として扱う。 [移行状況と受入記録](https://github.com/haji84/RACE-AI/issues/67#issuecomment-7304280879)

現行の公開DT-R1は固定462特徴版。3着補正は11月30日の公式事前資料30件で重みの復号と90分布の再計算を確認した。次は最初の3適格開催日で同じ事前資料から比較を締切15分前に固定し、別ランナーの確認後に公式着順で採点する。1・2着の組ごとにB先頭を補正する追加実験は、7月の共通2,393件で三連単1点が前回の補正より4件減ったため終了した。 [保護監査](https://github.com/haji84/RACE-AI/blob/3c9ba1a4c0ce6b1c493f69b19970052c1701cb67/research/chatgpt_dt_r1/evidence/20261201-back-third-transition/OFFICIAL_READBACK.md) · [未来比較の条件](evidence/20261201-back-third-transition/PROTOCOL.md) · [追加実験](https://github.com/haji84/RACE-AI/blob/94a371e4ba2a353e182de646a4540f5ea338f3b5/research/chatgpt_dt_r1/evidence/20261201-back-scenario-posterior/RESULTS.md)

12月1日01:48 JSTの公式取得は開催表の表示月不一致で、当日の台帳と出走原本が各0件だった。02:12 JSTの既存Mac監視は公式取得を保留し、比較も当日の公式索引を待っている。次に公式出走原本が固定された枠から、対象日の着順を読まずに現行DT-R1の予想を固定する。 [公式取得の記録](https://github.com/haji84/RACE-AI/blob/19f182fb2ccc362289ae934de710bb1caabb570d/research/chatgpt_dt_r1/evidence/20261201-blind-day/RESULTS.md) · [Mac監視の受領集計](evidence/20261201-blind-day/official-watchdog-0214-readback.json)

残工程と実行IDは開発GOALの継続記録から確認する。 [最新の継続記録](https://github.com/haji84/RACE-AI/issues/67#issuecomment-7263956122)

## 11月30日の結果非参照一括予想

01:44:19 JSTに全国登録35レース中30レースの凍結DT-R1予想を暗号化して固定した。固定前の対象日結果の読取りは0件。奈良1R・9R、玉野9R、小倉3R・8Rは事前資料の並びを認証できず、登録分母に残して予想を保留した。三連単は1〜8点、平均4.37点。01:48 JSTに別ランナーが同じ原本の30予想を復元・確認し、公式着順は未到着だった。最も遅い予想済み枠の締切は20:27 JST。着順が揃った時点で、`dt-r1-official-blind-rescore` に当日と生成実行 `46284792196` を指定し、同じ原本を使って採点する。 [固定集計・暗号原本・再採点手順](evidence/20261130-blind-day/RESULTS.md)

05:31 JST、残り5枠の公式出走表を暗号登録簿から別ランナーで確認した。内訳は並びの分類と図の不一致3件、競り・多段表示2件。固定索引 `3a1ca30d9b4687d74f7ec188866433ee7c3cf5f1` と取得 `46306580255` を使い、当日の着順を読み込まない追補生成 `46307326639` を開始した。 [公式出走表の固定照合](evidence/20261130-blind-day/line-hold-source-capture.json) · [追加生成](https://github.com/haji84/RACE-AI/actions/runs/46307326639)

05:47:47 JST、追補5枠を同じ凍結DT-R1で暗号固定し、全国登録35枠すべてに結果非参照の予想が揃った。元の30枠の公式事前原本参照は完全一致。三連単は35枠合計177点、範囲1〜12点、平均5.06点。追補予想の対象日結果読取り0件。05:50 JSTに両原本から公開買い目を照合する保護実行 `46308755044` を開始した。採点は保存された結果が揃った枠から同じ原本を読み戻す。 [全枠の固定照合](evidence/20261130-blind-day/full-registry-coverage.json) · [追補原本](evidence/20261130-blind-day/line-hold-forecasts.sealed.json) · [公開実行](https://github.com/haji84/RACE-AI/actions/runs/46308755044)

## 11月30日の締切前検証の再開地点

07:20 JST、直近の公式上がりで1着確率を補正する候補を、同じ公式出走資料30件で独立読戻しした。上がりは199/206選手行にあり、固定106特徴の対照から三連単1点が1件、二車単1点が2件変わった。生成 `46315654528`・独立読戻し `46316983028` とも当日の着順読取り0件。着順の保全後に両IDを指定して採点する。後続開催日は元の公式事前予想の実行IDを先に記録し、同じ係数、登録分母、締切15分前の別ランナー認証で続ける。 [暗号原本・採点手順](evidence/20261130-past-half-lap-prospective/RESULTS.md)

06:25:37 JST、最終バックの補助学習を使う版と着順だけの版を、現行の凍結DT-R1と同じ公式事前資料30件で独立読戻しした。固定時の対象日結果読取りは0件。公式着順が保全された時点で、生成実行 `46311174179` と独立読戻し `46311814107` を指定して採点する。全国35件の公開照合経路も修正後の実行 `46312175535` で確認した。最早締切は11:02 JST、最終は20:27 JST。 [比較用原本の保全](https://github.com/haji84/RACE-AI/blob/08ab71406f5255643cfef6832bf90f1984102a8a/research/chatgpt_dt_r1/evidence/20261130-back-auxiliary-prospective/RESULTS.md) · [通常30件と追補5件の再開条件](https://github.com/haji84/RACE-AI/issues/67#issuecomment-7262898990)

06:36 JST、最終バックの先頭とゴールの勝者を結ぶ補正を2〜4月の6,682件で学習した。既使用の5月2,292件で、得点差を含む候補は固定106に比べ三連単1点268→267、二車単1点522→527、三連単Log Loss 4.201534→4.202645。B先頭と勝者の同時Log Lossは改善した。三連単1点とLog Lossの継続条件に従い、着順補正を終了した。 [データ・比較結果・暗号係数](evidence/20261130-back-finish-transition/RESULTS.md)

06:46 JST、5,916件・42,051選手行で相対上がりを学習した。既使用の3月2,242件で三連単1点は固定106が272件、直近実測による対照が274件、回帰による候補が272件。回帰による着順補正は事前条件に従い終了した。直近実測の着順補正は係数を固定し、同じ公式事前資料・同じ上がり履歴で固定106との別の前向き比較へ進める。11月30日公開予想で選定時点に全買い目のオッズが揃った件数は0/35件。 [上がり推定の学習・結果](evidence/20261130-half-lap-head/RESULTS.md) · [選定時点のオッズ資料](evidence/20261130-blind-day/public-odds-support.json)

00:43 JST、11月30日の登録35枠から凍結DT-R1最初の7枠を、独立読戻し `46279230168` とT−15保全 `46279587164` で認証した。保存先 `bb6a94418b7cddc373c3e7e51bf2f29e525a8a6c` から暗号文7件と初回参照を読戻し、最も厳しい枠でもサーバー証跡が締切より10時間24分3秒早かった。元の保護生成 `46277892836` で当日結果の読取りは0件、同じ事前原本の残り28枠は初回時点で資料未保存。上がり半周あり・なしの保護予想 `46279921722` は01:00 JSTに15分で中断し、比較原本と集計は未確認。 [11月30日の実行記録](evidence/20261130-prospective-readiness/RESULTS.md)

02:28 JST、公式履歴の重複認証を除いた保護生成 `46288235694` で同じ7レースの上がり半周あり・なしを固定した。暗号文の独立読戻し `46289253979`、初回原本の保全 `46289562803` と保存先からの暗号文照合は7/7。生成時の当日結果読取りは0件。最終締切は16:40 JST。公式着順の保存後に同じ生成IDを `dt-r1-order-half-lap-prospective-settle` で採点する。 [比較原本の固定照合](evidence/20261130-prospective-readiness/half-lap-archive-readback.json)

03:46 JST、保護確認 `46296019469` で着順の到着前に、半周あり・なしの7組をすべて完全再現した。7組で三連単・二車単の1点候補は一致し、公式着順は0件で採点保留。最終締切16:40 JSTの後、着順が揃ったら同じ生成46288235694を採点する。 [採点前の完全再現](evidence/20261130-prospective-readiness/half-lap-prospective-pre-score.json)

03:17:20 JST、凍結DT-R1の締切前原本23枠を追加保全し、先に保存した7枠も含めて登録35枠中30枠を確認した。追加時の当日結果読取りは0件。別ランナーで暗号文23件を確認し、保全索引の初回参照とハッシュを照合した。最終締切は20:27 JST。公式着順が揃ったら、結果非参照の30枠と締切前原本の30枠をそれぞれ元の原本から採点する。 [初回原本の固定照合](evidence/20261130-prospective-readiness/cumulative-dt-r1-first-originals.json)

02:08 JST、公式B履歴の1着補正候補を11月27日の55件で学習し、既使用の11月28日の共通51件で評価した。三連単1点は両方式2件、二車単1点は両方式9件。三連単1点の改善条件を満たさず、この候補の追加試験を終了した。 [B履歴の学習と比較](evidence/20261130-prospective-readiness/nov27-official-b-residual.json)

03:33 JST、相手の強さによる成績補正を公式着順55件で学習し、既使用の開発51件で採点した。凍結・補正なし・補正ありの三連単1点は各2件、二車単1点は各9件。改善条件を満たさず試験終了。15分で中断した初回と、22分枠で採点まで終えた再試行の証跡を保全した。 [学習・採点の固定集計](evidence/20261130-prospective-readiness/nov27-official-opponent-retry.json) · [初回の中断](evidence/20261130-prospective-readiness/nov27-official-opponent-timeout.json)

01:18 JST、11月29日の締切前原本は手動時間枠の修正後に全51件を完全再現し、公式着順51件を採点した。最終バック条件付きと直接方式の共通46件で三連単1点は両方9件、二車単1点は14対12件。条件付きの原本5件は完全再現できず比較を保留。初回の時間超過と修正後の差は実行記録に保存した。 [再採点の固定集計](evidence/20261130-prospective-readiness/nov29-exact-settlement-verified.json)

04:22 JST、保存した当日30予想の同じ資料・時刻で、公式登録番号付きの役割・連携履歴を実測した。同役割の履歴は131/206選手行、同じ前後順の連携は18/110組で、2回以上は2組。当日の結果読取りは0件。次は同役割の着順情報を共通の役割傾向へ縮小する方式を検証する。 [実行・集計](evidence/20261130-prospective-readiness/official-line-history-support.json)

04:35:49 JST、先行7件と追加23件で、凍結DT-R1とCodex独自の同じ公式事前資料・締切・入力ハッシュの30組の原本を保全した。別ランナーの証跡と、暗号索引上の両モデルの初回原本を照合した。公式結果が揃ったら `codex-settle` で採点する。A/B各50%モデルの真正な原本が揃った時点で正式3者対戦を行う。 [共通原本の固定照合](evidence/20261130-prospective-readiness/common-dt-r1-codex-first-originals.json)

04:48 JST、同役割の過去着順を集団の役割傾向へ縮約する候補をQ4の6,536件で学習し、既使用の5月共通2,292件で採点した。凍結106→同役割107で三連単1点268→269、二車単1点522→527。三連単Log Lossは4.201534→4.202316で継続条件を満たさず、現行凍結版を維持する。凍結版との差を順位別に再採点すると、主な悪化は1・2着が確定した条件での3着確率だった。候補の再調整を終了し、次の研究では1・2着と3着を分けて評価する。 [学習結果・採否・暗号保存](evidence/20261130-order-role-form/RESULTS.md)

05:07 JST、3〜4月の実レース4,565件から1・2着だけの同役割補正を学習し、条件付き3着は凍結した。既使用の6月共通2,244件で凍結106・役割なし・同役割の三連単1点は各216件、二車単1点は各511件。凍結版で二車単最上位を先に選ぶ既存ルールの三連単1点は224件だった。同役割補正は1点の改善条件を満たさず終了し、6月での再調整を行わない。 [固定集計と継続条件](evidence/20261130-prefix-role-residual/RESULTS.md)

05:20 JST、106特徴版の追加23枠を別ランナーとGitの暗号索引で確認した。先行7枠の初回参照と原本は同一で、累計30枠。後続生成 `46303930955` の対象結果読取りは0件。固定106特徴版の選定は、公式結果が揃い次第、先行・後続の各元原本を指定して採点する。 [初回原本の累計](evidence/20261130-prospective-readiness/cumulative-order-only-originals.json)

## 11月29日の締切前検証の再開地点

23:28 JST、固定した51予想・353選手行に対して、公式登録番号と保存時刻を照合した直前7日のB先頭率・観測回数を37枠・170行で算出できた。全ライン先頭の履歴が揃う競合入力は13枠・90行。過去30走のB印が揃う行は0、長期レーティング2列は保留。11/21〜29の公式暗号索引は結果原本248件、うち11/27までの学習候補最大145件。11/30 00:00 JST以降、11/29の締切前B混合と直接方式を追加の公式着順で採点する。次開催の公式資料と凍結初回原本が揃ったら、半周あり・なしを締切前に保全する。 [B履歴の実測](evidence/20261129-official-back-history/RESULTS.md) · [既存の締切前B採点](evidence/20261128-engine-history-followup/nov29-protected-replay-line-readiness.json)

22:55 JST、保存済み公式事前資料から元の51予想・353選手行の展開入力を照合した。出走表から計算する8列は全件、直前7日に数値着順を確認できたのは37枠・170行、同じバンクの公式上がりは28枠・148行。5列には認証済みの長期レーティング・B印が必要。着順だけの学習に最終バック先頭を補助教師として加えた比較では、再利用した開発期間の共通2,292レースで三連単1点207→208件、二車単1点466→470件。差は小さく、独立検証の結果を採否に使う。公式事前資料を使う次の締切前作業は、11月30日の当日台帳と初回保全が揃った枠で上がり半周の有無を保全すること。 [公式入力監査](evidence/20261129-official-tactics-input-audit/RESULTS.md) · [補助学習の開発比較](evidence/20261129-archive-back-leader-auxiliary/RESULTS.md)

22:26 JST、同じ暗号予想からの再採点 `46266991750` で、11月29日の事後検証を登録54枠、予想51枠、共通公式採点51枠に更新。三連単1点9/51、二車単1点12/51、台帳に残した未予想3枠は平塚4R・9R、奈良8R。次の実行は11月30日の公式資料・凍結初回原本が揃った時点で、別集計の上がり半周の締切前比較を開始する。 [実行](https://github.com/haji84/RACE-AI/actions/runs/46266991750) · [日別の固定集計](evidence/20261129-blind-day/final-official-score.json)

21:38 JST、所有者指定の11月29日全登録日の結果非参照検証。凍結DT-R1で登録54枠中51枠の予想を締切後21:36:59 JSTに暗号化し、対象日の着順を開く前に固定。通常の公式着順が揃った44枠で三連単1点6/44、二車単1点8/44、三連単の可変点数11/44。平塚4R・9R、奈良8Rは公式事前資料が未保存。予想済みで公式着順未保存の7枠は既存の公式結果確認を起動した。この事後検証は締切前の独立検証とは別の集計で保持する。 [実行と採点記録](evidence/20261129-blind-day/RESULTS.md) · [追加の公式結果確認](https://github.com/haji84/RACE-AI/actions/runs/46263404664)

20:58 JST、保護実行 `46259139577` で固定106特徴候補と凍結DT-R1の旧原本2枠を完全再現し、通常の公式着順2枠を照合。両枠とも半周版の締切前保全がないため、新しい比較は0枠で専用保留となった。今回の実測は旧原本の除外を確認したもので、半周による改善は次開催以降の検証を要する。次回の前向き採点には、両方式と公式着順が揃う枠について三連単・二車単の1点差と探索的95%区間を記録する。正式3モデル対戦は0件。 [保護実行](https://github.com/haji84/RACE-AI/actions/runs/46259139577) · [照合した固定集計](evidence/20261129-order-half-lap-gap/nov29-prospective-half-lap-legacy-guard.json)

[#505](https://github.com/haji84/RACE-AI/pull/505) をmain `d04f24fa38d9e26bf6326d42b24f4d4cb5581a0c` に統合した。同じ公式事前資料から固定106特徴の通常版・公式上がり半周版を生成し、同じ初回暗号原本を別ランナーで照合する。基準の凍結DT-R1は従来の原本を使う。20:48 JSTに固定索引 `35df701174ad33fe43b7a1f86c71836acbfb445c` で確認したところ、11月29日の事前原本51枠に未締切は0枠、11月30日の索引は未作成。11月30日00:00 JST以降に、既存の公式取得で当日台帳・事前資料・凍結版の初回保全が揃った枠を確認する。106特徴候補の初回生成は、半周あり・なしを保全するモードから開始する。 [main確認](https://github.com/haji84/RACE-AI/actions/runs/46258877223) · [締切前比較の手順](evidence/20261129-order-half-lap-gap/RESULTS.md#次の開催での締切前比較)

展開と着順を結ぶDraft #485の17入力を締切前資料と照合した。公式出走表から計算できる8列、認証済み直前7日の範囲で計算できるが学習時との一致が未確認の4列、同じ定義を再現できない5列。11月29日の保護実行では公式ライン順46/46枠・318/318選手行、7日履歴36/46枠・166/318選手行。5列のうち相手補正・連携相手補正には対象選手の範囲を越えた時系列レーティング、Bの率・件数と他ラインからの圧力には過去最大30走の認証済みB印が必要。公式結果で観測できたB印は現在の履歴投影に入らない。次の確認では既存保護再現の原本時刻を固定し、対象着順を開く前に同場の上がり・数値着順の支持件数を集計する。Draftの重みはこの入力監査に使用しない。 [固定したDraftの定義](https://github.com/haji84/RACE-AI/blob/fd899a694996c6c12654f1b332f7b62c2b8b191e/research/chatgpt_dt_r1/tactics_learning.py#L14) · [11月29日の入力集計](evidence/20261128-engine-history-followup/nov29-protected-replay-line-readiness.json) · [公式B印の観測集計](evidence/20261128-engine-history-followup/nov28-official-native-phase-observations.json)

20:18 JST、公式上がり半周の保護比較 `46255453257` で残る2原本を完全再現し、公式着順を採点した。同じ索引で先の3枠と重複なく、締切前に保全した選定規則の共通5枠は三連単1点が両方式1/5件。半周の事後比較は2枠で公式上がり6列が変わり、両方式とも三連単1点0/2件、二車単1点0/2件。独立した次開催では半周あり・なしを締切前に保全し、固定点数で確認する。正式3モデル対戦は0件。 [5枠の公式集計](evidence/20261129-trifecta-prefix-rule/nov29-five-policy-official-score.json) · [公式上がりの事後比較](evidence/20261129-order-half-lap-gap/nov29-second-policy-half-lap-official-score.json)

20:03 JST、保護数値診断 `46254613682` は、前に保留した2原本を同じ索引 `35df701174ad33fe43b7a1f86c71836acbfb445c` で完全再現した。同じ特徴・重みで履歴なし対照を計算し直し、既定と単一スレッドは各2/2一致、NumPyのAVX-512制限とOpenBLASの別方式は各0/2。対象着順の読取りは0件。前回保留時の方式は未計測。続いて同じ2原本を指定した公式上がり半周の保護比較 `46255453257` を開始した。 [数値診断の固定レシート](evidence/20261129-trifecta-prefix-rule/nov29-protected-numerical-diagnostic.json) · [半周の保護実行](https://github.com/haji84/RACE-AI/actions/runs/46255453257)

19:57 JST、直前7日の役割・連携7特徴を加えた113特徴候補を、固定106特徴版と同じ6,536件で学習した。5月の開発用共通2,292件で三連単1点268→269、二車単1点522→522、三連単Log Loss 4.201534→4.201682。事前条件を満たさず候補を終了し、固定106特徴版の公式検証を続ける。別の再採点で一致した。 [実データ比較](evidence/20261129-seven-day-line-relationships/RESULTS.md) · [独立再採点](evidence/20261129-seven-day-line-relationships/independent-recheck.json)

19:32 JST、17:34・18:26・18:52締切分の追加採点 `46252069612` は原本3枠と選定規則を完全再現し、三連単1点は両方式1/3件。二つの追加採点は同じ実行版・結果索引を使い、重複のない初回5原本のうち公式採点3枠、保留2枠。先行2枠の実測は当時の索引と実行版にひも付けたまま保全した。次の検証は同じ締切前資料と固定した計算環境で、履歴なし対照に限って分布ハッシュ差の発生箇所を調べる。正式3モデル対戦は0件。 [追加採点の固定集計](evidence/20261129-trifecta-prefix-rule/nov29-first-policy-protected-refresh.json) · [今回の独立突合](evidence/20261129-trifecta-prefix-rule/nov29-policy-official-settlement-refresh.json)

19:29 JST、保全5枠すべての公式結果が固定索引 `35df701174ad33fe43b7a1f86c71836acbfb445c` に保存されたことを確認した。公式監視 `46249524585` が18:52締切分を追加し、18:13・18:26締切分の改訂を追記した。先行採点2枠の改訂列は一致。18:00・18:13の再採点 `46251110056` は、2枠とも履歴なし対照の確率分布ハッシュが異なり保留。17:34・18:26・18:52の再採点 `46252069612` を同じmain `c0e2081779c959caed54cad5de33d7e15053f533` で開始した。 [公式索引・暗号文の照合](evidence/20261129-trifecta-prefix-rule/nov29-policy-all-official-ciphers-readback.json) · [18:00・18:13の保留集計](evidence/20261129-trifecta-prefix-rule/nov29-second-policy-protected-refresh.json) · [続く保護採点](https://github.com/haji84/RACE-AI/actions/runs/46252069612)

19:09 JST、残り3枠を対象にした公式監視 `46249900142` が終了し、保存結果は41→43件。新規三連単1点規則の18:13・18:26締切に公式着順が追加され、暗号文SHAと候補の初回参照を固定索引で確認した。17:34・18:00の先行採点の結果改訂列は同じ。18:52締切の1枠は最終結果の検査で保留。main確認 `46250513586` を経て、追加着順のあるバッチだけを採点する。 [監視の固定集計](evidence/20261129-trifecta-prefix-rule/nov29-final-policy-target-observer.json) · [当日索引の固定読戻し](evidence/20261129-trifecta-prefix-rule/nov29-last-policy-target-result-readback.json) · [追加公式暗号文の照合](evidence/20261129-trifecta-prefix-rule/nov29-prefix-additional-official-cipher-readback.json)

18:57 JST、別の3原本の上がり半周比較 `46248964995` は、半周側の計算より前に入力・資料の再現で3件保留。同じ版の通常採点ではその3原本を再現済み。入力の照合理由を既存の固定カテゴリで集計する。新規三連単1点規則の残り3枠は締切を過ぎ、公式監視 `46249900142` を開始した。 [半周比較の保留集計](evidence/20261129-order-half-lap-gap/nov29-alternative-protected-input-replay-hold.json) · [残り3枠の公式監視](https://github.com/haji84/RACE-AI/actions/runs/46249900142)

18:46 JST、第4対象の半周診断 `46248543761` の再現差2件は、候補順位と付帯情報が一致する1×10⁻¹²以下の数値差だった。既存の完全一致条件で保留。続いて、直前の公式着順照合で全3原本が完全再現できた三連単1点規則の初回バッチ `46240980432` を対象とし、半周6列の保護比較 `46248964995` を同じ固定コードで開始した。 [診断の固定集計](evidence/20261129-order-half-lap-gap/nov29-protected-study-replay-diagnostic.json) · [半周の保護比較](https://github.com/haji84/RACE-AI/actions/runs/46248964995)

18:41 JST、三連単1点規則の二つ目の保護採点 `46247696571` を確認。二つの実行で、同じ固定索引 `f43cadbc88238008dcaef27c56731869dac15e30` の初回原本5件を完全再現した。公式通常着順が揃った共通2件の三連単1点は両方式1/2件。3件の結果は未保存。第4対象の上がり半周は、同じmain `7e1de0da9183136701b70d46080eff766fa57bee` の分類付き保護実行 `46248543761` を開始した。 [共通2件の固定集計](evidence/20261129-trifecta-prefix-rule/nov29-two-policy-official-score.json) · [続く保護比較](https://github.com/haji84/RACE-AI/actions/runs/46248543761)

18:31 JST、[初回保護採点](https://github.com/haji84/RACE-AI/actions/runs/46246985755) で新規規則を封印した3枠を完全再現し、17:34締切の公式着順1件を採点した。三連単1点は同時確率首位と二車単首位から選ぶ方式が各1件的中。2枠は固定結果索引で未保存。18:00締切分の保護採点 `46247696571` を同じmainで開始した。 [初回公式採点の固定集計](evidence/20261129-trifecta-prefix-rule/nov29-first-policy-protected-official-score.json) · [続く採点](https://github.com/haji84/RACE-AI/actions/runs/46247696571)

先行の共通6件の固定成績と新規結果を集計する前に、現行の結果索引を確認した。第1対象の保存済み公式着順4件は同じ。第3対象は公式結果改訂1件、第4対象は保存着順の追加1件。旧集計は各回の固定原本で保持し、改訂または追加がある対象を優先して再採点する。 [公式結果改訂の固定照合](evidence/20261128-engine-history-followup/nov29-live-score-revision-coverage.json)

18:21 JST、新規三連単規則を保全した17:34・18:00締切の2枠で、公式結果の暗号文SHAと候補の初回原本参照を固定索引 `fc4c4b9373e611c20176b240c3101e5d2ff5fb27` で確認した。日全体の公式結果は38→41枠、対象の追加は2枠。最初の17:34締切分の採点 `46246985755` をmain `7e1de0da9183136701b70d46080eff766fa57bee` で開始した。終端後に18:00締切分の保全バッチを採点する。 [公式暗号文の照合](evidence/20261129-trifecta-prefix-rule/nov29-prefix-two-official-cipher-readback.json) · [監視の固定集計](evidence/20261129-trifecta-prefix-rule/nov29-prefix-two-official-target-observer.json) · [先に開始した採点](https://github.com/haji84/RACE-AI/actions/runs/46246985755)

18:12 JST、新しい三連単1点規則の17:34締切分について、固定暗号索引 `cb23b2729790ecb46b911678ec2ea4a96007c88d` で公式着順を確認した。日全体38→39枠。対象の公式結果暗号文SHAと当該候補の初回参照も照合した。17:34と18:00の対象公式監視 `46245795413` の終端とmain確認 `46246185881` の後、1点の二方式を保全済み原本から独立採点する。 [公式暗号文の固定照合](evidence/20261129-trifecta-prefix-rule/nov29-prefix-first-official-cipher-readback.json) · [公式監視](https://github.com/haji84/RACE-AI/actions/runs/46245795413) · [main確認](https://github.com/haji84/RACE-AI/actions/runs/46246185881)

18:08 JST、上がり半周の初回保護比較 `46245388005` は、半周入力を作る前に凍結DT-R1が2原本とも完全再現保留で共通採点0件。別の第2対象 `46244557530` も、固定106特徴側が3原本とも分布再現保留だった。同じ第4対象2原本が以前は完全再現されている。成功・失敗で公開依存版は一致し、演算設定などの実行条件は未確認。 [保護比較の固定保留集計](evidence/20261129-order-half-lap-gap/nov29-first-protected-study-hold.json) · [第2対象の固定保留集計](evidence/20261128-engine-history-followup/nov29-order-only-second-score-hold.json) · [診断 #500](https://github.com/haji84/RACE-AI/pull/500)

17:56 JST、上がり半周について、同じ締切前の公式入力・原本時計・固定106特徴モデルで6列だけを変える保護比較を [#499](https://github.com/haji84/RACE-AI/pull/499) のmain `52d259a6539788a703fa49699659ab876f3f5d89` に反映した。研究用 `dt-r1-order-half-lap-settle` は原本を完全再現した後に公式結果より先に半周対照を再計算し、共通の公式着順で採点する。main確認 `46244925026` の終端後、第4対象の保全2枠で実測する。これは同じ時点の資料の事後再現で、締切前に保存した半周対照の件数には加えない。 [main確認](https://github.com/haji84/RACE-AI/actions/runs/46244925026)

17:52 JST、新規三連単規則の最初の17:34締切分は、公式取得先の応答後に最終着順が確認できず保留。公式監視 `46243622652` では第4対象17:21分の公式着順を保存し、暗号索引は37→38枠。公式着順が既に3件揃った第2対象は保護採点 `46244557530` を開始した。新規規則の対象は18:00・18:13以降の保存結果も確認する。 [監視の固定集計](evidence/20261129-trifecta-prefix-rule/nov29-first-prefix-target-observer.json) · [暗号索引の固定照合](evidence/20261129-trifecta-prefix-rule/nov29-first-prefix-target-result-readback.json) · [第2対象の採点](https://github.com/haji84/RACE-AI/actions/runs/46244557530)

17:38 JST、新規三連単1点規則の追加生産3枠のうち、18:00・18:13は独立T−15認証を通過し、保全 `46243239274` で固定索引を読戻した。17:47は独立読戻し時刻で保留。新規規則の認証済みは累計5枠、固定106特徴原本は19枠。17:39以降に最初の17:34締切分と、以前の第2・第4対象の公式結果の保存状況を確認し、成熟した未保存枠だけを既存経路で観測する。 [追加の固定集計](evidence/20261129-trifecta-prefix-rule/nov29-second-protected-retention.json) · [追加保全](https://github.com/haji84/RACE-AI/actions/runs/46243239274)

17:34 JST、固定106特徴の6月共通2,244件で半周6列だけが欠損になる入力差を調べた。学習では延べ46,516選手行のうち35,760行で半周があり、正式な公式履歴投影では未入力だった。半周あり／なしの三連単1点は216／210件、二車単1点は511／503件。別の再計算で一致し、半周以外の特徴とペア特徴を固定した。次の研究入力は公式値を保存済み原本・登録番号・時計に結び、保護環境で確認する。 [半周の入力差](evidence/20261129-order-half-lap-gap/RESULTS.md)

同じ6月に先頭2車の分布を維持する3着条件付き温度も比較した。5月2,292件で単一係数を学習した後、6月の三連単1点は216件で変化0、三連単Log Lossは4.253637から4.254022。独立再計算が一致し、事前条件に従ってこの調整を終了した。 [学習と終了根拠](evidence/20261129-order-third-temperature/RESULTS.md)

17:22 JST、事前指定した三連単1点規則の初回3枠を保護生成 `46240980432`、独立読戻し `46241725382`、暗号保全 `46242000015` で確認した。最短15分30秒の余裕でT−15を満たし、候補の初回原本は17件。初回の公式着順は17:34締切分の確定後に確認する。追加対象は暗号索引で初回原本が未保全の凍結バッチ `46165414359` の17:47・18:00・18:13締切枠。公式着順を読む前に対象を記録し、保護生成 `46242305393` を同じmainで開始した。 [初回の固定保全レシート](evidence/20261129-trifecta-prefix-rule/nov29-first-protected-retention.json) · [追加対象の保護生成](https://github.com/haji84/RACE-AI/actions/runs/46242305393)

17:06 JST、固定106特徴候補と凍結版の第4対象を [保護採点](https://github.com/haji84/RACE-AI/actions/runs/46239996263) で2件とも完全再現し、公式通常着順1件を追加採点した。3対象の初回原本11件の重複がないことを暗号索引 `0f43479914067de99ef65e6a4126657cceb32d7e` で確認。公式着順が揃う共通6件で、凍結版／候補の三連単1点は0／0、二車単1点は2／2、三連単4点は1／2。採点対象内の公式着順未保存は5件、別の対象に3件。正式3者対戦は0件。 [共通6件の固定集計](evidence/20261128-engine-history-followup/nov29-order-only-disjoint-six-score.json) · [第4対象の固定集計](evidence/20261128-engine-history-followup/nov29-order-only-fourth-live-score.json)

第4対象16:30締切分は、別の公開結果ページで照合済み。観測時点の所有者向け暗号表示には対象結果が未反映で、公式暗号原本は保存済み。次は後続の固定表示索引で結果と暗号SHAを照合する。 [公開結果と暗号表示の独立照合](evidence/20261128-engine-history-followup/nov29-order-only-fourth-result-display-readback.json)

16:56 JST、第4対象の16:30締切分の公式着順1件を固定暗号索引 `0f43479914067de99ef65e6a4126657cceb32d7e` から照合した。当日公式着順は33→34枠、従来の事前原本51件を照合した。保護採点 `46239996263` を開始済み。 [暗号索引の固定照合](evidence/20261128-engine-history-followup/nov29-order-only-fourth-result-readback.json) · [保護採点](https://github.com/haji84/RACE-AI/actions/runs/46239996263)

16:55 JST、固定106候補の同一確率分布から三連単1点を選ぶ規則を、6月の共通開発資料2,244件で確認した。同時確率首位216件、二車単首位の2車を固定しその内で最も確率の高い3連単を選ぶ方式224件。二車単1点は両方式511件。独立再採点で一致した。新規の研究用暗号原本にはこの1点選択の対照を保全する。結果読取りより先に再現し、当時の選択原本が揃う対象だけを独立採点する。第1候補は凍結バッチ `46194900102` の17:34・18:26・18:52締切枠。見込みの改善差+0.36ポイントの探索的95%区間は−0.04〜+0.72で、正式な採否は未来の実結果を待つ。 [選定規則の固定集計](evidence/20261129-trifecta-prefix-rule/RESULTS.md)

16:43 JST、第3対象の公式着順1件を保護採点 `46238487666` で完了。締切前の両版原本2件を完全再現し、共通1件は両版とも三連単1〜12点・二車単1〜2点で不的中。第1対象と重複しない初回原本9件を固定暗号索引で確認して合算し、共通5件は三連単1点各0/5、二車単1点各1/5、三連単4点は候補1/5・凍結版0/5。候補原本の累計14件のうち、検証済みの2対象に9件、別の2対象に5件。第4対象の16:30締切分は公式監視 `46239106877` を開始した。 [共通5件の固定集計](evidence/20261128-engine-history-followup/nov29-order-only-disjoint-five-score.json) · [第3対象の固定集計](evidence/20261128-engine-history-followup/nov29-order-only-third-live-score.json) · [第4対象の公式監視](https://github.com/haji84/RACE-AI/actions/runs/46239106877)

第3対象16:12締切分の表示について、後続実行 `46237422086` の公式保全と所有者暗号表示の受領を確認した。対象は所有者の暗号表示索引に含まれ、公開結果の別系統でも照合済み。 [表示索引の固定照合](evidence/20261128-engine-history-followup/nov29-order-only-third-result-display-readback.json)

16:40 JST、同一アーカイブの直近8,969件を元のQ4に追加した候補と、直近だけで学習した候補を5月の共通2,292件で比較し、独立再採点で一致した。固定／Q4＋直近／直近のみの三連単1点は268／264／265件、二車単1点は522／529／530件。両候補とも三連単1点の事前条件を満たさず、締切前の比較は固定106特徴候補を使う。 [同一収録形式の学習幅比較](evidence/20261129-order-recency/RESULTS.md)

16:33 JST、第3対象の16:12締切分の公式着順を暗号索引 `607c734ea36ce6657f6dccfbccd1e4e797509f11` から読み戻した。当日全体は27→28枠。公式監視 `46237320647` の公開反映は保留だった。第3対象の両版を保全原本から再現する採点 `46238487666` を開始した。 [公式着順の固定照合](evidence/20261128-engine-history-followup/nov29-order-only-third-result-readback.json) · [公式監視の安全な集計](evidence/20261128-engine-history-followup/nov29-order-only-third-result-observer.json) · [第3対象の採点](https://github.com/haji84/RACE-AI/actions/runs/46238487666)

16:29 JST、106特徴の短期候補を再現し、役割欠損と直前7日の条件を固定したまま、2024年1月〜2025年9月の着順付き47,998件を追加して54,534件で学習した。同じ4月共通2,323件で三連単1点292→279、二車単1点593→564、三連単Log Loss 4.13661→4.15690。独立再採点は同じ結果。事前条件に従って旧資料の一律追加は打ち切り、固定106特徴候補の前向き検証を継続する。4月は既知の開発期間。 [旧資料追加の固定比較](evidence/20261129-order-history-extension/RESULTS.md) · [独立再採点](evidence/20261129-order-history-extension/independent-recheck.json)

16:18 JST、事前指定した第4対象は保護生成 `46236157999` の2件とも独立読戻し `46236822238` でT−15を認証し、保全 `46237086913` で暗号索引 `2a79ff793462503a67bb81640015edd3e593a01f` から読み戻した。対象の締切は16:30と17:21 JST、最も遅いサーバー証跡は16:14:10 JST。最短15分50秒の余裕を照合し、候補初回原本は累計14件。第3対象の16:12締切分は、公式着順監視 `46237320647` を開始済み。対象着順を暗号索引で確認した後、第3対象の生成 `46233283514` を指定して保全原本を採点する。 [第4対象の固定集計](evidence/20261128-engine-history-followup/nov29-order-only-fourth-retention.json) · [第4対象の暗号保全](https://github.com/haji84/RACE-AI/actions/runs/46237086913) · [第3対象の公式着順監視](https://github.com/haji84/RACE-AI/actions/runs/46237320647)

16:02 JST、保護採点 `46235502860` で第1対象の両版を7件とも完全再現し、通常の公式着順が揃った共通4件を累積採点した。三連単1点は両版0/4、二車単1点は両版1/4、三連単4点は106特徴候補1/4・凍結版0/4。公式着順未保存3件を保全原本の分母に残した。比較の固定暗号索引は `d9b75c28878d5059b0d230d183f5b83489b249cc`、再現と採点は6分41秒。両券種の1点差は0で、優位性は追加の前向きデータ待ち。正式3者対戦は0件。第4対象は事前指定した凍結バッチ `46200504248` の16:30・17:21締切枠で、候補の保護生成 `46236157999` を開始済み。 [前向き4件の固定集計](evidence/20261128-engine-history-followup/nov29-order-only-cumulative-live-score.json) · [保護採点](https://github.com/haji84/RACE-AI/actions/runs/46235502860) · [第4対象の保護生成](https://github.com/haji84/RACE-AI/actions/runs/46236157999)

15:54 JST、対象指定の公式監視 `46234594116` が完了した。前後の固定暗号索引を比較し、14:52・15:06・15:34締切の3枠すべてに公式着順が保存されたことを確認した。全体の着順は23→27枠。対象3枠分の改訂5件を含め、新規暗号文6件を固定索引 `d9b75c28878d5059b0d230d183f5b83489b249cc` から読み戻した。保護監視の公開受領は2件、終了時点の保留コードは0件。第1対象の両版を同じ原本から累積採点する `46235502860` を開始した。 [暗号索引の固定照合](evidence/20261128-engine-history-followup/nov29-order-only-scoped-result-readback.json) · [公式監視の安全な固定集計](evidence/20261128-engine-history-followup/nov29-order-only-scoped-result-observer.json) · [累積採点](https://github.com/haji84/RACE-AI/actions/runs/46235502860)

15:42 JST、理由を記録できる対象指定の公式監視 `46234594116` を [#495](https://github.com/haji84/RACE-AI/pull/495) のmain `fdfe0fad8cf29b8b9bcf879208e6ca70f8dac688` で開始した。14:52・15:06・15:34締切の3枠について、開始時点の公式着順は0/3。実行の終了後、暗号索引と公式結果の保留理由を確認し、追加着順があれば第1対象の保全済み原本から累積採点する。 [公式着順の再照合](https://github.com/haji84/RACE-AI/actions/runs/46234594116)

15:38 JST、凍結基準バッチ `46204839211` に対応する第3対象を生成 `46233283514`、独立読戻し `46233876887`、暗号保全 `46234105298` で検証した。生成3件のうち、16:12と19:31締切の2件をT−15認証して保全した。最も遅いサーバー証跡は15:34:15 JSTで、最短の余裕は37分45秒。15:49締切の1件は独立時刻の条件で保留となった。固定暗号索引 `b98e2492aab51dfc7e8999b0ddcd0aebf0684e25` の候補初回原本は累計12件。 [第3対象の固定集計](evidence/20261128-engine-history-followup/nov29-order-only-third-retention.json) · [保全実行](https://github.com/haji84/RACE-AI/actions/runs/46234105298)

15:23 JST、15:06締切分も公式ページの応答を受けた後、最終結果の検証で保留となった。固定暗号索引 `e9fe9c57fd6c3d99020319d9d3d6bd055910ad5e` の事前資料51件と結果23件は同実行前と一致し、前向き採点は共通1件。対象を指定した手動監視で、確定前・締切不一致・選手照合などを既存パーサーの定義済み理由コードで確認する。締切時刻で事前指定した第3対象の候補生成 `46233283514` は同時に進行中。 [15:06締切分の固定照合](evidence/20261128-engine-history-followup/nov29-order-only-third-result-hold.json) · [第3対象の候補生成](https://github.com/haji84/RACE-AI/actions/runs/46233283514)

15:11 JST、14:52締切分の公式観測は7回で公式結果の検証段階が保留。固定暗号索引 `1910849fb5be3d24b9b4996bee07b99519a1ccb9` で当該着順の未保存を確認し、前向き採点済みを共通1件のまま保った。15:06締切分の保護監視 `46232337355` を起動済み。同実行の終了と対象着順の暗号索引追加を確認し、保全済みの第1対象を累積採点する。 [14:52締切分の照合](evidence/20261128-engine-history-followup/nov29-order-only-second-result-hold.json) · [15:06締切分の監視](https://github.com/haji84/RACE-AI/actions/runs/46232337355)

4月の実データ共通2,323件で、役割タグなしの同じ入力から106特徴候補と462特徴凍結版を直接比較した。三連単1点は凍結版278件・候補292件で、二車単1点は579件・593件。等重みの組み合わせは三連単1点293件、二車単1点581件で、二車単1点の事前条件を満たさず研究を打ち切った。4月は凍結版の学習期間に含まれ、少点数の差の日単位95%区間はどちらも0を含む。106特徴候補の締切前原本10件の前向き比較を続ける。 [固定集計](evidence/20261128-engine-history-followup/fixed-order-frozen-april-comparison.json)

14:50 JST、初回の未来レースの保護採点 `46230265954` が6分45秒で成功。第1対象の締切前原本7件を候補・凍結DT-R1とも完全再現し、通常の公式着順が揃った共通1件を採点した。三連単1点は各0/1、二車単1点は各1/1。三連単4点は並び順候補1/1、凍結DT-R1 0/1。未保存着順6件を同じ原本の分母に保つ。次は14:52・15:06 JST締切枠の公式着順追加を確認して累積採点する。公開情報は固定点数の集計。実レース1件、正式3者0件の時点で、予想能力の優位性は引き続き検証する。 [実レースの固定集計](evidence/20261128-engine-history-followup/nov29-order-only-first-live-score.json) · [保護採点](https://github.com/haji84/RACE-AI/actions/runs/46230265954)

14:42 JST、第1対象の最初の公式着順を認証済み結果索引で確認した。観測時刻は14:38:17 JST。固定暗号索引 `3459bc1dee7fc4edc296b38aaf855f95c4b9dde5` で新規暗号文を検証し、従来20件の着順改訂と既存事前資料51件を照合した。登録済み公式着順は21件。候補と凍結版の前向き採点を `46230265954` に投入した。 [公式着順の固定照合](evidence/20261128-engine-history-followup/nov29-order-only-first-official-result-readback.json) · [14件から20件への固定照合](evidence/20261128-engine-history-followup/nov29-twenty-official-result-readback.json) · [実レース採点](https://github.com/haji84/RACE-AI/actions/runs/46230265954)

14:19 JST、第2対象の候補3件を `46227342793` で生成し、`46228155398` で独立読戻し、`46228395819` で保全した。最も遅いサーバー証跡14:15:33 JST、対象締切16:42〜17:08 JST。固定暗号索引 `5b35bf7379ce0c200d0ac2b513faf0e96ee91556` で追加3件の暗号文を照合し、先の候補7件と元の2モデルの原本を保全した。候補の初回原本は合計10件。第1対象の最早締切14:25 JST以降、初回の公式着順の暗号索引追加を確認する。 [第2対象の固定集計](evidence/20261128-engine-history-followup/nov29-order-only-second-retention.json) · [第2対象の保全](https://github.com/haji84/RACE-AI/actions/runs/46228395819)

14:01 JST、最初の前向き比較の保護再現 `46226408856` で、候補と凍結DT-R1の初回原本を7/7件とも完全再現した。保留0件。公式着順は7件とも保存前で、実レース採点は0件。復元は8分32秒。初回の最早締切は14:25 JST。公式着順が暗号索引へ追加された後、同じ原本で採点する。再現結果を確認して、事前に指定した第2対象の凍結バッチ `46162009617` で候補の保護生成 `46227342793` を開始した。 [7件の固定再現集計](evidence/20261128-engine-history-followup/nov29-first-prospective-replay-preflight.json) · [最初の保護再現](https://github.com/haji84/RACE-AI/actions/runs/46226408856) · [第2対象の保護生成](https://github.com/haji84/RACE-AI/actions/runs/46227342793)

13:48 JST、並び順候補の生成 `46225123304`、独立読戻し `46225927837`、暗号保全 `46226126667` を終えた。登録54枠のうち最初の前向き比較に選んだ凍結DT-R1バッチ `46170584446` の7枠を、候補の初回原本として認証・保全した。最も遅いサーバー証跡は13:44:06 JST、最早公式締切14:25 JSTまで40分54秒。固定暗号索引 `87eef9ec83289ae39b5e327a1f354929739556da` の7件を読み戻し、元のDT-R1・Codex独自の原本ツリーの一致を確認した。候補対象の締切は14:25〜19:44 JST。保護採点経路は [#492](https://github.com/haji84/RACE-AI/pull/492) で統合し、最初の復元照合 `46226408856` を起動済み。比較成績は原本の完全再現と公式着順が揃った枠から記録する。 [認証・保全の固定集計](evidence/20261128-engine-history-followup/nov29-order-only-first-retention.json) · [復元照合](https://github.com/haji84/RACE-AI/actions/runs/46226408856)

13:21 JST、並び順候補の最初の前向き比較に、凍結DT-R1の保全済みバッチ `46170584446` を選んだ。対象の選定は事前資料と締切に基づく。候補7枠のうち確認時点で全7枠が60分超先の締切。最早締切14:25 JST、候補の独立した読戻しの最早期限14:10 JST。候補を別のモデルSHAで封印し、独立読戻し・保全の実行IDを確認する。 [固定凍結バッチ](https://github.com/haji84/RACE-AI/actions/runs/46170584446) · [前向き比較の保全方法](FUTURE_SHADOW.md#order-only-research-forecasts)

13:11 JST、定期監視 `46221258911` の公式着順ジョブは15分の上限で終了。固定暗号索引 `f5d3cf143132e478747f0bcd295675c18da4ee2e` から追加1件の暗号文を照合した。保全済み着順は14件、既存13件の改訂履歴、公式事前資料51件、両モデルの締切前原本ツリーは一致。既存の採点は公式通常13件・共通9件まで。 [定期監視](https://github.com/haji84/RACE-AI/actions/runs/46221258911) · [固定索引の照合](evidence/20261128-engine-history-followup/nov29-fourteen-official-result-readback.json)

13:04 JST、公式入力で欠損していた掲載役割4列を学習時から欠損させる候補を、2025年10〜12月の同じ実レース6,536件で学習した。両モデルに同じ役割欠損入力と直前7 JST日の履歴を渡した4月の共通2,323件で、三連単1点281→292、二車単1点586→593、三連単Log Loss 4.17209→4.13661、Brier 0.95905→0.95624。事前条件を通過した。三連単の1点差+0.47ポイントの日単位95%区間は−0.30〜+1.29ポイント。二車単2点は908→899。研究候補 `293e3a99dc6a870cc38ec22b57aec3853c77fca3064df81e5bcddcee79d13ac0` を固定し、次は凍結462特徴版と同じ認証済み資料・同じ締切条件で未使用データ及び将来レースを検証する。 [事前登録](https://github.com/haji84/RACE-AI/issues/67#issuecomment-7244060730) · [学習・評価集計](evidence/20261128-engine-history-followup/line-order-only-aggregate.json) · [固定候補](evidence/20261128-engine-history-followup/line-order-only-candidate.json)

12:56 JST、保護採点 `46221226104` の採点・集計保全・一時平文削除が成功した。ランナー終了処理が実行上限に達し、ジョブ全体は取消。固定コード `944e1cdf28dd140975b98627aabde19cbf2fff38` と索引 `d899f5f324f1a34b1f3a3c499e111845ddfcc6c2`、保存ZIPと集計のSHA-256を照合した。登録54枠の締切前原本は各51、完全再現はDT-R1 46、Codex独自47、共通42。公式通常着順13枠のうち各11、共通9を採点した。三連単1点は各1/9、二車単1点はDT-R1 1/9・Codex独自2/9。差の探索的95%区間は三連単−35.8〜+35.8ポイント、二車単−48.4〜+34.2ポイント。 [保護採点](https://github.com/haji84/RACE-AI/actions/runs/46221226104) · [固定集計](evidence/20261128-engine-history-followup/nov29-protected-replay-line-readiness.json)

完全再現したDT-R1 46件・延べ318選手全行で認証済みの並び順を確認した。現行の公式入力が投影した掲載役割は0件。46件のうち公式7日履歴を利用できたのは36件。7日履歴の有無の10件、8〜30日履歴追加の10件、最終バック混合の11件では両券種の1点差が0。着順PDCAは11件、展開PDCAと正式3者対戦は0件。 [公式入力の監査](evidence/20261128-engine-history-followup/nov29-protected-replay-line-readiness.json)

並び学習の次の候補は公式入力で取得できた並び順に揃え、掲載役割を学習・検証の両方で欠損として扱う。過去資料で役割以外の特徴と時系列を揃え、未使用期間を調整から隔離する。既存の定期結果監視 `46221258911` は先の採点終了後に開始。次の照合はその実行の保護レシートと新しい固定結果索引の両方から確認する。 [定期結果監視](https://github.com/haji84/RACE-AI/actions/runs/46221258911)

12:37 JST、公式取得と出走表公開は成功した。取得レシートの時刻は12:16:10 JST、公式アクセス26回、拒否なし、取得枠の積み残し0件。続く公式着順照合は15分の上限で中断し、集計の出力前に終了した。固定暗号索引 `d899f5f324f1a34b1f3a3c499e111845ddfcc6c2` から新規着順3件の暗号文を読み戻した。公式結果は13件になり、従来の10件、公式事前資料51件、両モデルの締切前原本ツリーは一致した。公式取得の監視は `HOLD_CAPTURE_JOB_FAILED`。暗号索引だけを読む保護採点 `46221226104` に投入済み。既存の日程による別の結果監視 `46221258911` は12:38 JSTに受付され、保護採点と同じ同時実行グループで待機中。 [公式取得](https://github.com/haji84/RACE-AI/actions/runs/46219319812) · [暗号保全の固定集計](evidence/20261128-engine-history-followup/nov29-thirteen-official-result-readback.json) · [保護採点](https://github.com/haji84/RACE-AI/actions/runs/46221226104) · [定期結果監視](https://github.com/haji84/RACE-AI/actions/runs/46221258911)

12:43 JST、同じ固定暗号索引で、公式着順照合のアクセス予約の開始記録を確認した。有効期限は12:46:25 JST。終了記録とアクセス件数の確定は保存されていなかった。次の自動取得判断は既存の公式アクセス条件に従い、定期実行から確認できた結果だけを加える。 [アクセス予約の固定照合](evidence/20261128-engine-history-followup/nov29-thirteen-official-result-readback.json)

12:22 JST、[Draft #485](https://github.com/haji84/RACE-AI/pull/485) の並びあり106特徴モデルで、6月1日の保存資料92レースの役割特徴4列だけを欠損時の値へ切り替えた。84件で確率が変わり、最上位の三連単が14件、二車単が9件で変わった。公式入力で認証した並び順と掲載役割を別々に数えたうえで、候補の欠損時の扱いを前向き比較前に固定する。実証には候補と凍結版の締切前原本、独立読戻し、公式採点が必要。 [固定重みの入力差検証](evidence/20261128-engine-history-followup/archive-line-role-sensitivity-aggregate.json) · [保護監査 #488](https://github.com/haji84/RACE-AI/pull/488)

12:19 JST、[Draft #485](https://github.com/haji84/RACE-AI/pull/485) の106特徴の並びあり研究モデルを確認した。過去成績の対照は同じ106特徴のラインなし版。候補には4種の役割特徴の学習済み重みがあり、現行の公式入力は並び順を渡し、掲載役割は欠損として扱う。次の保護採点で認証済み並び順の使用件数と役割の取り込み件数を別々に数える。候補と凍結462特徴版の比較には、欠損時の扱いを固定し、同じ事前資料から双方の原本を締切15分前までに保全して別ランナーで照合する必要がある。 [Draftの固定版](https://github.com/haji84/RACE-AI/tree/163775147defa63883836dc1f5c743f1d3f9cc5e/research/chatgpt_dt_r1/evidence/20261129-archive-line-training)

12:09 JST、直前7日の数値着順が揃った選手の割合で履歴あり・なしの重みを変える候補を実レース6,857件で設定した。三連単1点は、6月が233件（凍結7日223、固定50%227）、7月が257件（凍結7日252、固定50%259）。両月で固定率を上回る基準を7月に満たさず、この候補の追加探索を打ち切った。 [学習と評価の集計](evidence/20261128-engine-history-followup/history-support-mix-aggregate.json) · [検証条件](evidence/20261128-engine-history-followup/RESULTS.md#履歴が揃った出走選手の割合による混合)

11:58 JST、保護採点 `46217006422` が14分42秒で終了した。登録54、締切前原本は各51、両モデルを同資料で完全再現できたのは42枠。保存済み公式通常着順10件のうちDT-R1は8、Codex独自は9、共通は7件。共通固定点数は三連単1点が両モデルとも1/7、二車単1点はDT-R1が1/7、Codex独自が2/7。DT-R1からCodex独自を引いた差の探索的95%区間は、三連単−41.8〜+41.8ポイント、二車単−56.3〜+39.7ポイント。7日履歴、8〜30日履歴、最終バック混合の各対照は8件で両券種の1点差0。公式B印8件、着順PDCA8件、展開PDCA採点0件。[保護採点](https://github.com/haji84/RACE-AI/actions/runs/46217006422) · [固定集計](evidence/20261128-engine-history-followup/nov29-protected-replay-followup.json)

再現保留9枠は引き続き、DT-R1とCodex独自の微小数値差各4と、DT-R1の履歴なし対照の1枠。履歴なし対照では特徴量指紋と封印された上位買い目が一致し、市場分布のハッシュだけが異なることを [#483](https://github.com/haji84/RACE-AI/pull/483) の診断で確認した。差を生んだ計算条件は未特定。既存の完全一致判定で登録分母を維持する。正式3者は既存統合A/B各50%の両市場の元分布と共通締切前原本が揃うまで0件。[3者対戦の受入契約](PROSPECTIVE_CONTEST_INTEGRATION.md)

次の承認済み公式取得は、直近取得の11:26:21 JSTから45分を過ぎる12:11:21 JST以降が候補。読み取り専用の監視判定は直近取得の待機を示した。新しい実行IDと公式結果の暗号索引が確認できた時点で次の照合を行う。[既存監視の判定条件](../../scripts/keirin_official_sp_watchdog.py)

11:48 JST、採用条件を満たさなかった3着補正の固定重みを再計算した。三連単1点が変わったのは6月297件、7月346件。1・2着まで変わった枠の的中の純増は両月とも−1件。3着だけが変わった枠は6月−2件、7月+5件だった。二車単の各候補の確率を維持しても、三連単全体の最上位に出る1・2着は条件付き3着確率によって変わることを確認した。[固定重みの集計](evidence/20261128-engine-history-followup/third-residual-failure-audit.json)

11:42 JST、承認済みの公式取得 `46215556103` が正常に終了し、暗号保全された公式結果を6→10件へ追加した。最終索引 `21023600aec89cda9c212806164599c162ace427` で新規4件を読み戻し、旧6結果と事前資料51件の参照の一致を確認した。履歴なし対照の診断を追加した [#483](https://github.com/haji84/RACE-AI/pull/483) の版で、同じ先行原本の採点を [実行 46217006422](https://github.com/haji84/RACE-AI/actions/runs/46217006422) に投入。次は公式結果との一致数、再現保留内訳、実行時間を同じ固定版で確認する。[公式取得](https://github.com/haji84/RACE-AI/actions/runs/46215556103) · [暗号保全の固定集計](evidence/20261128-engine-history-followup/nov29-ten-official-result-readback.json)

11:23 JST、承認済みの監視が次の公式取得 `46215556103` を起動した。新規結果が固定索引に保存された時点で、保全済みの予想原本を同じ点数で採点する。再現差の切り分けでは、保存資料の92件で凍結版の行列積の計算方法だけを変え、両券種とも買い目の順位を維持したまま約 `1e-16` の確率差が出ることを確認した。保護ランナーの8件で数値差を生じた条件の照合は継続する。[次の公式取得](https://github.com/haji84/RACE-AI/actions/runs/46215556103) · [再現差の集計](evidence/20261128-engine-history-followup/nov29-arithmetic-sensitivity-aggregate.json)

11:18 JST、時間短縮版 `5f117743cd9e891b4cd42760c7bfcb5ce6bf692f` の保護採点が14分30秒で完了した。登録54枠、両モデルの締切前原本各51枠、完全再現はDT-R1 46枠・Codex独自47枠、共通42枠。公式通常着順が揃った共通6件で三連単1点、二車単1点とも両モデル各1/6だった。1点的中率差の探索的95%区間は両券種とも−45.6〜+45.6ポイント。7日履歴の有無、8〜30日履歴の追加、最終バック混合も各6件で両券種の1点成績差は0。公式B印6件、着順PDCA6件、展開PDCAの採点0件。[保護採点](https://github.com/haji84/RACE-AI/actions/runs/46213829846) · [固定集計](evidence/20261128-engine-history-followup/nov29-protected-replay-and-official-scoring.json)

共通再現を保留した9枠の内訳は、DT-R1とCodex独自で各4枠の微小な数値差と、DT-R1の履歴なし対照の再現差1枠。微小な数値差8枠では、予想のメタデータ・買い目の集合と順位が一致し、各数値の絶対差が `1e-12` 以下だった。差を生んだ計算条件は未特定。締切前原本の完全一致を引き続き採点条件とする。次は公式結果の追加を同じ原本で採点し、再現差を元の計算条件と照合する。正式3者は、両市場の元分布からA/B各50%を計算できる第三の締切前原本が揃うまで0件。[3者対戦の受入契約](PROSPECTIVE_CONTEST_INTEGRATION.md)

11:07 JST、1・2着の同時分布を固定し、3着だけを補正する候補1本を実レース6,857件で学習した。三連単1点は6月2,244件で223→220、7月2,393件で252→256。二車単の1点・2点の的中件数は両月で一致。両月とも三連単1点が改善する条件を満たさず、この候補の調整と採用を打ち切った。締切前原本の次の実データ照合は時間短縮版 `5f117743cd9e891b4cd42760c7bfcb5ce6bf692f` で起動した。[実学習の結果](evidence/20261128-engine-history-followup/RESULTS.md#12着の同時分布を固定した3着補正) · [保護採点](https://github.com/haji84/RACE-AI/actions/runs/46213829846)

10:57 JST、再現差を分類する保護ランナーの初回実行は、Codex独自の復元後、DT-R1の復元中に15分上限に達した。ジョブ自体は15分16秒、集計は0バイトで、9枠の再現差の内訳は確定していない。所有者RSA鍵の読み込みを実行内で共用する #481 で、公式結果6件を保全した後の採点を行う。[上限で停止した実行](https://github.com/haji84/RACE-AI/actions/runs/46212136110/job/141188882913) · [固定レシート](evidence/20261128-engine-history-followup/nov29-replay-diagnostics-timeout.json)

10:49 JST、定期取得は公式結果を2→6件へ追加した。10:53 JSTまでに固定索引 `1503ba3248252113ac1f8e9766555cf1a49945b0` から新規4件の暗号文を読み戻した。先に読み戻した中間索引 `b529b6d3f9c977548cf1572b2e7726dc245c3552` の公式結果4件と、公式事前資料51件の参照が一致した。再現差の分類を加えた [#480](https://github.com/haji84/RACE-AI/pull/480) を同日の保護実行に投入した。[公式取得](https://github.com/haji84/RACE-AI/actions/runs/46211630981) · [暗号保全の固定集計](evidence/20261128-engine-history-followup/nov29-six-official-result-readback.json) · [再現差の保護採点](https://github.com/haji84/RACE-AI/actions/runs/46212136110)

15分の実行上限に向けて、[#481](https://github.com/haji84/RACE-AI/pull/481) で同じ保護採点内の暗号原本の読込みに、公開鍵指紋を確認した所有者RSA鍵を再利用する。各暗号文の認証と予想の完全一致を維持する。合成暗号文12件では2.186秒から0.218秒で復号結果が一致した。対象79件と独立レビューを通過。実稼働では保全済みの公式結果が増えた後の採点で所要時間と原本再現件数を確認する。

10:22 JST、修正版を保護ランナーで14分54秒実行し、両モデルの締切前原本がそろう公式通常着順2件を採点した。三連単1点と二車単1点は両モデルとも0/2。同日登録54枠、各モデルの保全51枠、完全再現はDT-R1 46枠・Codex独自47枠、同じ公式資料で両方を完全再現できたのは42枠。DT-R1は入力または資料の再現差1件と予想分布の再現差4件、Codex独自は予想分布の再現差4件を保留した。次は原本と照合条件を固定して再現差の種類を切り分ける。公式最終バックの観測は2件。7日履歴の有無、8〜30日個人履歴の追加、最終バック混合と直接方式は、いずれもこの2件で両券種の1点成績に差がなかった。[保護採点の実行](https://github.com/haji84/RACE-AI/actions/runs/46209393414) · [日全体と共通枠の固定集計](evidence/20261128-engine-history-followup/nov29-initial-two-pair-official-settlement.json)

10:03 JST、DT-R1とCodex独自の共通締切前原本を51/54枠に更新した。追加5枠は同じ公式資料で独立に生成し、別ランナーの読戻しとT−15認証を完了。両モデルの旧46枠の参照は維持した。両モデルの固定索引は `4b8359be14c53f9d235d71a1d7b5f8eefeb86321`。保存済み公式結果は共通2枠で、2件目の追加前後で初回結果の参照も一致した。[共通51枠の固定証跡](evidence/20261128-engine-history-followup/nov29-51-same-source-first-originals.json) · [追加枠の最終保全](https://github.com/haji84/RACE-AI/actions/runs/46209044542) · [後続の公式結果取得](https://github.com/haji84/RACE-AI/actions/runs/46207567146)

最初の保護採点はCodex独自の復元後、DT-R1の復元中に15分上限に達した。原本1件の中で照合要求と公式資料の固定索引が一致する場合に限り、独立に認証済みの資料レシートを再利用する修正を [#478](https://github.com/haji84/RACE-AI/pull/478) で統合。対象回帰では、認証呼出しが3〜4回から2回になり、締切前原本の分布は完全に再現された。同日・共通51枠の実データ採点を修正版で起動済み。[初回の上限記録](evidence/20261128-engine-history-followup/nov29-first-paired-settlement-timeout.json) · [修正版の採点](https://github.com/haji84/RACE-AI/actions/runs/46209393414)

09:20 JST、最初の共通対象の公式着順を暗号保存し、固定索引 `f37e0f904f75a13d786dbcd321c0e14f12dffa9b` から暗号文を読み戻した。初回観測は公式ページの受信後の着順検証で保留となった。公式スマートフォン版が09:05 JSTに更新された後の再観測で保存できた。保留した項目は特定していない。先に保全した共通46枠から `codex-settle` で最初の公式着順を照合する。追加5枠のDT-R1生成は認証済みで、再生成せず独立読戻しから再開する。最早T−15は10:59 JST。[初回観測の保留](evidence/20261128-engine-history-followup/nov29-first-official-observation-held.json) · [公式結果の暗号文読戻し](evidence/20261128-engine-history-followup/nov29-first-official-result-git-readback.json) · [採点](https://github.com/haji84/RACE-AI/actions/runs/46206025147)

3〜5月の実レース6,857件で凍結モデルの条件付き2着確率を補正した。三連単1点は6月2,244件で223→219、7月2,393件で252→251。両券種のLog Lossは改善した。事前条件に従い今回の補正を打ち切った。[実学習の成績](evidence/20261128-engine-history-followup/RESULTS.md#凍結版の条件付き2着確率への勾配ブースティング補正)

08:57 JST、#474を含む定期取得の別ランナー読戻しで、公式事前資料を51/54枠に更新した。「先行一車」3件と「コマ切れ」2件を追加し、旧46件のGit参照を保持。公式資料の固定索引は `ab68fc51486ed245f72a6769335e998039d4dd11`。残りは競りまたは多段、組数不一致、選手資料不一致の各1件。追加5枠の最早T−15は10:59 JST。初回共通枠の公式結果の保護取得を08:54 JSTに開始した。保全済み共通46枠の結果照合と、新規5枠の両モデル原本の生成・独立読戻しを進める。[公式資料51枠の固定証跡](evidence/20261128-engine-history-followup/nov29-official-source-51-readback.json) · [定期取得](https://github.com/haji84/RACE-AI/actions/runs/46203442631) · [初回対象の結果取得](https://github.com/haji84/RACE-AI/actions/runs/46203825537)

08:40 JST、登録54枠のうちDT-R1・Codex独自の共通締切前原本を46枠にした。両モデルで旧41枠のGit参照が一致し、追加5枠は同じ公式資料を使って生成し、別ランナー読戻しとT−15認証を通過した。両モデルの固定索引は `f5903b766ef50796914323efcfeadaac9e870278`。最初の共通対象は08:47 JST締切の1枠。認証可能な公式着順を暗号保存した後に `codex-settle` で照合する。[共通46枠と実行証跡](evidence/20261128-engine-history-followup/nov29-46-same-source-first-originals.json) · [固定索引](https://github.com/haji84/RACE-AI/commit/f5903b766ef50796914323efcfeadaac9e870278)

08:26 JSTの再確認は46枠の公式資料を保持し、新規0件。残り8枠の保留は並び表記5、競りまたは多段1、組数不一致1、出走表と選手資料の不一致1。公式出走表で「先行一車」3件と「コマ切れ」2件の一列配置を読み、[PR #474](https://github.com/haji84/RACE-AI/pull/474) を main `90bf1a5d1a3b05ebd8d97ca41bde038abf363106` に統合した。単独の複数選手グループを含む配置と4組の配置を資料・車番・位置の認証付きで扱う。次の既存監視による承認済み取得で、実カードからの追加保存と別ランナー読戻しを確認する。[公式資料の再確認](evidence/20261128-engine-history-followup/nov29-official-source-recheck-46-readback.json) · [公式競輪ガイド](https://keirin.jp/pc/static/beginner/basics/lines.html)

映像の独立工程は08:26 JSTにMacの起動114回、最終終了コード0を確認。08:23 JSTの集計は連続映像1レース、適格観測3、新規録画0。追加取得は承認済み範囲の確認で保留している。[映像工程 #409](https://github.com/haji84/RACE-AI/pull/409)

08:12 JST、DT-R1・Codex独自の共通先行原本を36→41枠へ追加した。両モデルで旧36枠のGit参照の一致を確認し、追加5枠は同じ公式資料・締切で生成、別ランナー読戻し、T−15認証を完了した。両モデルの固定索引は `1ad8d3b780aa4841147e8093268a9b1ccd5f1f21`。公式事前資料はさらに5枠を独立読戻し済みで46/54。追加5枠の最早の原本期限は12:00 JST。残り8枠の資料は取得上限待ち5、ライン数・表記・選手資料の照合保留が各1。最初の共通公式締切08:47 JSTの1枠から、結果を暗号保全して照合する。[共通41枠の固定証跡](evidence/20261128-engine-history-followup/nov29-41-same-source-first-originals.json) · [公式資料46枠の読戻し](evidence/20261128-engine-history-followup/nov29-official-source-46-readback.json) · [Codex独自の保全](https://github.com/haji84/RACE-AI/actions/runs/46200237000)

07:43 JST、11月28日の追補採点が完了。登録78枠、公式通常着順51件、DT-R1の採点31件、DT-R1とCodex独自の共通採点8件。三連単1点はDT-R1 1/8・Codex独自2/8、二車単1点は両方3/8。三連単1点差の探索的95%区間は−52.1〜+36.7ポイントだった。[共通対戦の再認証](https://github.com/haji84/RACE-AI/actions/runs/46197091400) · [共通8枠の固定集計](evidence/20261128-engine-history-followup/nov28-eight-pair-official-settlement.json)

07:33 JST、次の公式取得で事前資料5件を追加し、別ランナーの暗号文読戻しを確認した。公式事前資料は36→41枠。残り13枠は取得上限待ち10・ライン表記確認3。41枠の固定公式索引は `9cc627f937f13999a91ce40c8ea11ac880c10c69`。新しい5枠の最早の原本期限は10:47 JST。追補採点の終了後にDT-R1の追加5枠の生成を開始し、別ランナー保全と同資料のCodex独自原本へ進める。[公式取得と独立読戻し](https://github.com/haji84/RACE-AI/actions/runs/46196569952) · [固定集計](evidence/20261128-engine-history-followup/nov29-official-source-41-readback.json) · [DT-R1の追加予想](https://github.com/haji84/RACE-AI/actions/runs/46198056193)

07:31 JST、登録54枠のうちDT-R1・Codex独自それぞれ36枠の締切前原本を共通資料で固定した。追加5枠の別ランナー読戻しとT−15の条件を確認し、両モデルで既存31原本のGit参照が同じバイトを指すことを照合した。公式事前資料の固定索引は `14107b2babfff624c93c08ac50f60839f252e0c8`、両モデルの固定索引は `4fd4541417e635e892d53958f6edee35132c5b32`。最早の原本期限は08:32 JST、締切は08:47 JST。公式結果を暗号保存した枠から採点する。[固定した共通36枠](evidence/20261128-engine-history-followup/nov29-36-same-source-first-originals.json) · [DT-R1保全](https://github.com/haji84/RACE-AI/actions/runs/46195960401) · [Codex独自保全](https://github.com/haji84/RACE-AI/actions/runs/46196822316)

07:04 JST、単騎の扱いを反映した公式取得で事前資料5件を新たに保存し、全件の暗号文と固定索引を別ランナーで照合した。登録54枠中、公式事前資料は31→36件。取得上限の待機15、ライン確認の保留3は競り・多段表示1、グループ数の不一致1、表記未確認1。[公式取得と独立読戻し](https://github.com/haji84/RACE-AI/actions/runs/46194030111) · [固定集計](evidence/20261128-engine-history-followup/nov29-official-line-source-readback.json)

11月28日の認証済み公式通常着順51件を再現し、全件で公式最終バック先頭を示すB印を一意に確認した。公式上がりは51件・延べ354選手。保存済みの同日のDT-R1原本は着順を31件採点できた。最終バック先頭を締切前に保全した対照は11月29日の31組で、結果が保存された枠から採点する。[公式実測の保護実行](https://github.com/haji84/RACE-AI/actions/runs/46193569251) · [固定集計](evidence/20261128-engine-history-followup/nov28-official-native-phase-observations.json)

11月21〜22日の未使用公式期間で1着補正候補を照合した。登録125件、公式通常着順22件、認証済み事前資料との共通21件、過去履歴を使えた5件。三連単1点は凍結版・補正版とも0/21、二車単1点はともに3/21。この候補の採用を見送り、同じ期間での追加調整を打ち切った。最終バックと直接着順の当日比較は、新しい公式結果の保存後に実行する。[保護採点](https://github.com/haji84/RACE-AI/actions/runs/46193048925) · [公式集計](evidence/20261128-engine-history-followup/nov21-22-winner-residual-official-holdout.json)

1着確率の補正候補は2026年3〜5月の6,857件で学習し、6月の固定条件を通過した。校正にも使った7月の2,393件では三連単1点252→251、二車単1点522→528。固定重みを92レースで復元した。[実データの学習・比較](evidence/20261128-engine-history-followup/RESULTS.md#凍結版の1着確率への勾配ブースティング補正)

7月の開発用2,393件で、凍結7日版の三連単1点252件・二車単1点522件を再現した。三連単の外れ2,141件中1,395件（65.16%）で1着が異なった。1着まで一致した外れは472件、1・2着まで一致した外れは274件。次は最終バック混合候補と直接着順の共通原本を、当日の公式結果で固定点数比較する。[実レースの集計と再現](evidence/20261128-engine-history-followup/RESULTS.md#三連単1点の外れを着順別に確認)

06:25 JSTの公式資料取得は登録54枠、保全31枠、追加0枠。取得上限の順番待ち15枠、公式ラインの保留8枠の内訳は図と表記のグループ数不一致7、表記未認識1。取得レシートSHA256は `bbc85cd2cd6b68b3b76e139589a5a27ca5dfe255996db2dc437b66341e1ef02c`。[公式取得](https://github.com/haji84/RACE-AI/actions/runs/46191263810)

公式用語では単騎はラインを形成しない。公式図の1段配置、全車番、競りの有無を確認し、単騎を保持したうえで分戦表記が複数選手のライン数とも一致する場合を読めるようにした。次の公式取得と独立読戻しで実データの保全増を確認する。[公式用語集](https://keirin.jp/pc/static/beginner/keirin-glossary/ta-to.html) · [公式のライン解説](https://keirin.jp/pc/static/beginner/basics/lines.html)

06:06 JSTの項目調査では、11月28日の認証済み公式着順50件すべてで `agari` 欄とB形式の値を持つ欄を確認した。50件が参照する公式結果レンダラーは、着順行の `back` と `agari` を各表示欄に結び付けている。確認したレンダラーのSHA256は `97bcd07542bbad2d4d9432cd9a4c39122d888a5a7aa43ad3d4305d01d9cb3009`。[項目調査の保護実行](https://github.com/haji84/RACE-AI/actions/runs/46188746926) · [SHA固定の項目調査](evidence/20261128-engine-history-followup/nov28-official-phase-field-audit.json) · [公式結果レンダラー](https://keirin.jp/sp/static/js/SJ0326_v.js) · [公式上がりの定義](https://keirin.jp/pc/dfw/portal/guest/guide/question/race.html)

単一のB印が確認できた公式通常着順を、締切前に保全済みの最終バック先頭予測と照合する。先頭予測は暗号原本に封印した確率分布のダイジェストが一致した場合に採点する。公開する的中集計は、開催日を過ぎて保全済みの比較がすべて確定し、的中・不的中が各2件以上ある集団に限る。早期の実行では照合可能件数を確認する。11月29日の採点は最早08:47 JSTの締切枠の公式結果保存から再開する。[公式記号の定義](https://keirin.jp/pc/static/beginner/basics/racecard.html)

05:55 JSTの公式資料取得は登録54枠、保全31枠、追加0枠。取得上限の順番待ちは15枠、公式ラインの保留8枠は図と表記のグループ数不一致4、表記未認識4。[公式取得](https://github.com/haji84/RACE-AI/actions/runs/46188591945)

6局面の教師に使える資料として、SHAを照合した過去DB2本の結果192,473行と25,869行を確認した。保存された周回記号はS、B、SB、空欄で、最終ホーム先頭に対応するHは両資料とも0件だった。公式着順原本では、結果のSHAと公式登録番号・車番を照合したあと、固定リストの項目名・表示スクリプトとS・H・B形式の値を集計する。公式表示と結び付いた記号を展開の実測として評価する。[公式の記号定義](https://keirin.jp/pc/static/beginner/basics/racecard.html)

05:29 JST、履歴再利用版 `1405e6d4fed174888dbe5e78b806576dd29912a6` を所有者鍵付きの保護ランナーで実行し、DT-R1・Codex独自それぞれ31枠の原本を11分39秒で再現した。保全済みの両モデルの参照は前の固定索引と同じで、対象31枠は公式事前資料と締切も一致する。7日履歴の有無26組、長期個人履歴18組（公式の過去着順延べ481件）、最終バック混合と直接着順31組を復元した。公式結果は0枠のため、GitHubの終了表示は採点保留時の終了コード2。公式着順保存後に `codex-settle` で固定点数を採点する。最早の締切は08:47 JST。既存統合A/B各50%の同条件原本が揃った時点で正式な三者比較を行う。[保護run](https://github.com/haji84/RACE-AI/actions/runs/46185268642) · [SHA固定の再現集計](evidence/20261128-engine-history-followup/nov29-31-pair-prerace-replay.json) · [当日の公式資料索引](https://github.com/haji84/RACE-AI/commit/9173af36e9597c624f3d7a792e4ef5c77ef673b6)

05:23 JSTの公式資料取得は登録54枠、保全31枠、追加0枠。取得上限による順番待ち15枠、公式ラインの保留8枠は図と表記のグループ数不一致7、競りまたは複数段表示1。次の既存取得の独立読戻しで新規資料が確定した枠を、締切前に追加する。[直近の公式取得](https://github.com/haji84/RACE-AI/actions/runs/46185935639)

05:00 JST、3回目の保護復元は公式事前資料の一括取得を04:46:28、Codex独自の復元を04:48:12に終え、DT-R1の復元中に15分の上限に達した。31枠が参照する6つのアーカイブで、過去7日分・188件の公式結果の改訂と対応する事前原本のGitツリーが一致した。135件の条件付きレシートの親コミットが6つの全てで祖先にあることも照合した。DT-R1は一致を確認できたアーカイブ間で検証済みの履歴を再利用し、各予想の締切前時点・公式登録番号・結果改訂・予想ハッシュを個別に確認する。次は同じ31枠を保護ランナーで再現し、復元完了と所要時間を計測する。[工程別の実行ログ](https://github.com/haji84/RACE-AI/actions/runs/46182490418/job/141096027716) · [詳細と再開地点 #67](https://github.com/haji84/RACE-AI/issues/67#issuecomment-7244060730)

04:53 JSTの公式資料取得は登録54枠、保全31枠、追加0枠。取得順番待ち15枠、公式ライン確認8枠の内訳は図と表記のグループ数不一致7、表記未認識1。新規資料の独立読戻しと、最早08:47 JST締切枠の公式結果保存を待つ。[直近の公式取得](https://github.com/haji84/RACE-AI/actions/runs/46183238677)

04:33 JST、予想の固定参照と暗号原本を一括取得する版でも、11月29日の共通31枠の復元は15分で停止した。次の版では復元に使う公式事前資料も固定SHAで取得する。保護ランナーのログにアーカイブ取得、公式資料の取得、CodexとDT-R1の復元、公式結果照合の各終了時刻を残し、同一31枠を再検証する。[一括取得の追加版での実行](https://github.com/haji84/RACE-AI/actions/runs/46180068956/job/141088499682) · [再開地点 #67](https://github.com/haji84/RACE-AI/issues/67#issuecomment-7244060730)

04:22 JSTの公式資料取得は登録54枠、保全31枠、追加0枠。取得順番待ち15枠。公式ライン確認8枠の内訳は表記未認識4、ライン図と表記のグループ数不一致3、競りまたは複数段表示1。次の取得で独立読戻しまで揃った新規資料を締切前の予想に追加する。最初の公式結果は08:47 JSTの締切枠から公表を待つ。[新しい保留内訳を実データで確認した取得](https://github.com/haji84/RACE-AI/actions/runs/46180576029)

04:06 JST、共通31枠の一括復元がGitHub保護ジョブの15分上限に達した。11月28日の共通7枠による採点は13分16秒で完了済み。11月29日の復元では、固定参照と暗号化された予想ファイルが初回に個別取得されることを確認した。先に固定SHAで該当するGitオブジェクトをまとめて取得してから、既存の独立証跡・内容・時刻の照合を行うよう修正した。次は保存済みの同じ31枠を同じ15分上限で復元し、実行時間、再現件数、公式結果の有無を確認する。[上限に達した保護実行](https://github.com/haji84/RACE-AI/actions/runs/46177830661/job/141081150282) · [検証の続き](https://github.com/haji84/RACE-AI/issues/67#issuecomment-7244060730)

03:51 JSTに完了した追加の公式取得では登録54枠、暗号原本の保全31枠。追加は0枠で、取得上限の待機が15枠、公式ライン図と表記の照合待ちが8枠。直前の03:23 JSTの定期取得も同じ内訳だった。取得レシートは以後、ライン図から読めるグループ数が未対応か、公式表記が未確認か、両方のグループ数が食い違うかを固定コードと件数で示す。別ランナーで読戻しを完了した新規資料を後続予想に使う。[直近の公式取得](https://github.com/haji84/RACE-AI/actions/runs/46177874117)

03:46 JSTに11月28日の固定点数差を保護ランナーで再現した。公式通常着順50件、DT-R1の採点30件、DT-R1とCodex独自の共通で採点できた7件。三連単1点はDT-R1 1/7とCodex独自2/7、二車単1点は2/7と3/7。いずれも差は−14.3ポイントで、探索的な名目95%区間は−56.3〜+39.7ポイント。保護ジョブは13分16秒で完了した。11月29日の31枠は結果の公表前に一括再現を実行している。[11月28日の保護採点](https://github.com/haji84/RACE-AI/actions/runs/46176110726) · [SHA固定の集計](evidence/20261128-engine-history-followup/nov28-paired-one-point-official-settlement.json) · [11月29日の一括再現](https://github.com/haji84/RACE-AI/actions/runs/46177830661) · [GOALの最新記録](https://github.com/haji84/RACE-AI/issues/67#issuecomment-7244060730)

03:24 JSTまでに追加の公式事前資料3枠で、DT-R1とCodex独自の締切前予想を生成した。モデルごとに別ランナーの暗号文読戻しと締切15分前の時刻確認を経て、登録54枠のうち同じ31枠をGitHubに暗号保全した。両モデルで以前の28枠の参照が同一であることと、追加3枠が両モデルで一致することをGitの固定索引で照合した。追加のDT-R1予想では公式7日履歴を延べ10レース分使用した。[公式資料の追加と読戻し](https://github.com/haji84/RACE-AI/actions/runs/46172359439) · [DT-R1保全](evidence/20261128-engine-history-followup/nov29-sixth-dt-r1-prospective-retention.json) · [Codex保全](evidence/20261128-engine-history-followup/nov29-sixth-codex-prospective-retention.json) · [共通31枠の固定索引](https://github.com/haji84/RACE-AI/commit/f03dd43795f5a457037cdf072570a6eb3910dbb7)

この予想で参照した公式資料の固定索引には事前原本31件、公式結果0件がある。残る23枠の内訳は公式取得上限による保留18枠と、公式ライン表記の確認待ち5枠。既存Mac監視が次回の取得を起動し、その独立読戻しで新規資料を確認したら締切前に後続予想を保全する。最早08:47 JST締切枠の公式結果が暗号索引に保存されたら、同じ原本を `codex-settle` で採点する。三連単と二車単の1点的中率差と探索的な名目95%区間は、公式7日履歴、長期個人履歴、最終バック候補、Codex独自との共通枠で記録する。まず11月28日の保存済み実レースを使い、集計差が各方式の的中数と一致することを保護runnerで検証する。[公式資料31件の固定索引](https://github.com/haji84/RACE-AI/commit/7c654c3bbfec1a71e66fa9ba091a99d648e6c3cb) · [採点の規則](PROSPECTIVE_CONTEST_INTEGRATION.md)

02:52 JSTまでにDT-R1とCodex独自の同じ7枠を追加した。独立読戻しとT−15認証後、両モデルそれぞれで既存21枠の参照バイトを維持し、同じ28枠をGitHubに暗号保全した。新規7予想でDT-R1が参照した公式7日履歴は延べ21レース。登録54件のうち現時点の公式事前資料28件に予想原本が揃い、公式結果は0件。独立した所有者鍵での先行再現は初回7組を確認済み。後続21組は公式着順が保存された後の保護採点で再現する。[DT-R1保全レシート](evidence/20261128-engine-history-followup/nov29-fifth-dt-r1-prospective-retention.json) · [Codex保全レシート](evidence/20261128-engine-history-followup/nov29-fifth-codex-prospective-retention.json) · [共通28枠の固定索引](https://github.com/haji84/RACE-AI/commit/0a47c14d5969c011af92f26ff3fb40f68a289620)

次の再開信号は二つある。02:47 JSTに既存Mac監視が前回の公式取得と20分の間隔を確認し、次の公式取得をGitHubへ起動した。その取得と別ランナーの独立読戻しが終わり、新規事前資料があれば締切前に後続予想を保全する。正式採点は最早08:47 JST締切枠の公式着順が暗号索引に保存された時点で開始する。定期結果監視の設定は08:02〜23:57 JSTの5分ごと。必要時は公表後に現在の保全枠を対象に観測する。[次の公式取得run](https://github.com/haji84/RACE-AI/actions/runs/46172359439) · [既存の監視条件](../../scripts/keirin_official_sp_watchdog.py)

映像の独立工程は02:30 JSTにMac実機で15分間隔の登録と起動90回、最終終了コード0を確認した。02:16 JSTの集計は連続映像1レース、適格観測3、新規録画0。取得は既存の承認範囲の検査で保留。非映像の事前対照と保護採点は各自の入力条件で進める。[映像工程 #409](https://github.com/haji84/RACE-AI/pull/409)

02:25 JSTにDT-R1とCodex独自へ同じ3枠を追加し、別ランナーの読戻しとT−15認証を経て保全した。両モデルの既存18枠の参照バイトと追加3枠の一致を照合し、同じ21枠を固定した。公式事前資料は登録54件中28件に増え、追加7件を別ランナーで確認した。まだ公式事前原本のない26件の内訳は取得上限25、公式ライン表記の確認1。追加7枠の最早締切は14:25 JST。新しい保護予想を起動した。公式結果の暗号索引は0件。[DT-R1保全](evidence/20261128-engine-history-followup/nov29-fourth-dt-r1-prospective-retention.json) · [Codex保全](evidence/20261128-engine-history-followup/nov29-fourth-codex-prospective-retention.json) · [共通21枠の固定索引](https://github.com/haji84/RACE-AI/commit/f1d4ae84769d263c7b05f9c9e24d8f6ee067117a) · [後続7枠の公式取得と読戻し](https://github.com/haji84/RACE-AI/actions/runs/46169622187) · [保護予想](https://github.com/haji84/RACE-AI/actions/runs/46170584446)

01:58 JSTまでにDT-R1とCodex独自で同じ7枠を追加し、別ランナーで読戻しとT−15を認証した。最初の11枠のGit参照バイトをモデルごとに照合し、両モデルの同じ18枠が保全済みであることを確認。DT-R1は追加7予想全体で公式7日履歴を延べ30レース参照した。後続の再現と着順採点は公式結果を保存した後の保護runで行う。DT-R1生成中にmainの選手カルテ更新が入ったため、該当する予想・読戻し・保存経路のソース差分を確認し、保存済みの生成runから先を続行した。[DT-R1保全レシート](evidence/20261128-engine-history-followup/nov29-third-dt-r1-prospective-retention.json) · [Codex保全レシート](evidence/20261128-engine-history-followup/nov29-third-codex-prospective-retention.json) · [共通18枠の固定索引](https://github.com/haji84/RACE-AI/commit/703970ddfc54b422cfd6000818bffdaa1f9cd807)

最新の公式事前資料は登録54件のうち21件。追加3件すべての暗号文と条件付き公式原本を別ランナーで確認し、最早10:52 JSTの後続3枠で予想を起動した。未取得33枠の内訳は取得上限28、公式ライン表記の確認5。公式結果はこの時点で0件。結果監視の定期設定は08:02〜23:57 JSTの5分ごと。最早08:47 JST締切枠の公式結果が暗号索引へ保存されたら、同じ締切前原本を `codex-settle` で比較する。定期監視で未保存の場合は、その公表を確認して既存の対象限定観測を使う。[追加公式資料の取得と読戻し](https://github.com/haji84/RACE-AI/actions/runs/46166904605) · [追加3枠のDT-R1予想](https://github.com/haji84/RACE-AI/actions/runs/46168218584)

01:25 JSTまでに後続4枠をDT-R1とCodex独自で同じ公式資料から予想し、別ランナーの読戻しとT−15認証を経て保全した。両モデルそれぞれで初回7枠の参照バイトを維持し、同じ4枠が追加されたことをGit索引で確認した。各モデルで同じ11枠を独立保全済み。締切前の所有者鍵による完全再現は初回7組で確認済み。[DT-R1保全](evidence/20261128-engine-history-followup/nov29-second-dt-r1-prospective-retention.json) · [Codex保全](evidence/20261128-engine-history-followup/nov29-second-codex-prospective-retention.json) · [両モデルの固定索引](https://github.com/haji84/RACE-AI/commit/881260332be810a697ec27aa9f22926fd2dba525)

同じ索引では別の公式資料取得で旧11件を維持して7件を追加し、全18件のうち追加7件の暗号文を別ランナーで確認した。追加の条件付き原本は3件。登録54件、未取得は上限35件、ライン表記確認1件、公式結果0件。追加7件の最早締切は10:10 JSTで、DT-R1の次の保護予想を起動した。次は新規暗号原本の読戻し、保全、同資料のCodex独自予想を確認する。初回枠の08:47 JST締切後に公式結果の保存を確認して固定点数採点へ進む。01:23 JST時点では11月29日分の定期取得・定期結果監視は未確認で、必要時は既存の対象限定観測を使う。[追加公式取得と読戻し](https://github.com/haji84/RACE-AI/actions/runs/46164160999) · [追加7件のDT-R1保護予想](https://github.com/haji84/RACE-AI/actions/runs/46165414359)

11月29日00:05 JSTに、公式台帳と08:47締切の事前原本1件を認証対象の暗号索引で確認した。00:09 JSTには公式台帳54件、暗号化した条件付き事前原本4件、公式結果0件を確認。4件は別ランナーの読戻しを完了した。公式7日履歴・長期個人履歴・最終バック候補を締切前に封印するため、両候補を指定したDT-R1保護予想を起動した。[11月29日の公式取得と独立読戻し](https://github.com/haji84/RACE-AI/actions/runs/46157669832) · [事前原本4件の固定索引](https://github.com/haji84/RACE-AI/commit/3df259d066e1f4cb540bf269a33175a04d945d9f) · [11月29日のDT-R1保護予想](https://github.com/haji84/RACE-AI/actions/runs/46158390698)

00:23 JSTに、別の公式取得で4件を追加した。最初の4件の参照を維持し、追加分も別ランナーで暗号文を確認した。登録54件、条件付き事前原本8件、公式結果0件。残る46枠は取得上限で42枠、公式ライン表記の確認で4枠が保留だった。[追加取得と独立読戻し](https://github.com/haji84/RACE-AI/actions/runs/46158826290) · [事前原本8件の固定索引](https://github.com/haji84/RACE-AI/commit/4a40d3d85161fa7ccaba352d504aefc9a7c1278f)

00:27 JSTに、公式7日履歴を読み込んだDT-R1保護予想で、対象54件のうち資料を確認できた7件の締切前暗号原本を生成した。履歴参照は7予想全体で延べ29レース分。長期個人履歴と最終バック候補を指定した。00:32 JSTの別ランナーで7件の暗号文・T−15を確認し、00:35 JSTにGitHubの既存暗号保全先へ7件の初回原本参照を固定した。最早締切は08:47 JST。事前資料8件のうち後着の1枠は16:42締切で後続予想の対象に含む。Codex独自で同じ事前資料7件を参照する予想を起動した。長期個人履歴と最終バック候補の件数は所有者鍵で再現して確認する。[生成run](https://github.com/haji84/RACE-AI/actions/runs/46158390698) · [生成レシート](evidence/20261128-engine-history-followup/nov29-first-dt-r1-prospective-producer.json) · [独立読戻し](https://github.com/haji84/RACE-AI/actions/runs/46160061579) · [保全run](https://github.com/haji84/RACE-AI/actions/runs/46160441451) · [固定した暗号原本の参照](https://github.com/haji84/RACE-AI/commit/487f3f322f050f8a76158f46c2619d64e228ff9d) · [保全レシート](evidence/20261128-engine-history-followup/nov29-first-dt-r1-prospective-retention.json) · [Codex独自の同資料予想](https://github.com/haji84/RACE-AI/actions/runs/46160765411)

00:46 JSTにCodex独自も別ランナーの暗号検証とT−15認証を経て、7件の初回参照を独立したモデルの保存先へ固定した。両参照の対象7枠のハッシュと、予想生成で使用した公式資料の固定索引を照合した。[Codex生成レシート](evidence/20261128-engine-history-followup/nov29-first-codex-prospective-producer.json) · [独立読戻し](https://github.com/haji84/RACE-AI/actions/runs/46161119879) · [Codex保全](https://github.com/haji84/RACE-AI/actions/runs/46161391594) · [固定したCodex原本の参照](https://github.com/haji84/RACE-AI/commit/5ac378b28f3ab2f20c534c4893c9e08bbbbd6f6a) · [Codex保全レシート](evidence/20261128-engine-history-followup/nov29-first-codex-prospective-retention.json)

00:49 JSTに条件付き公式事前資料を3件追加し、独立読戻しを確認した。旧8件の参照を維持し、登録54件、公式事前資料11件、公式結果0件。資料取得の保留は上限38件、公式ライン表記の確認5件。初回7枠の原本を維持したまま未予想の4枠を対象に、DT-R1の後続比較予想を起動した。後続対象の最早締切は09:49 JST。[公式取得と読戻し](https://github.com/haji84/RACE-AI/actions/runs/46161182694) · [事前資料11件の固定索引](https://github.com/haji84/RACE-AI/commit/9ee2d1714bd044bc69a911fe59640df01111b696) · [後続のDT-R1保護予想](https://github.com/haji84/RACE-AI/actions/runs/46162009617)

00:57 JSTに所有者保護ランナーでDT-R1・Codex独自の7原本をそれぞれ復元し、共通の公式入力を7組で確認した。DT-R1の締切前対照は公式7日履歴あり・なし6組、8〜30日前の個人着順追加6組（公式先行着順延べ155件）、最終バック候補と同じ学習集団の直接モデル7組を完全再現した。保全索引の公式結果は0件で、実行は `HOLD_NO_VERIFIED_PREDICTED_RESULT` を返した。最初の08:47 JST締切枠の公式結果が保存された時点で同じ原本を固定点数で採点する。最終バックの先頭実測と正式三者対戦は未充足。[保護再現run](https://github.com/haji84/RACE-AI/actions/runs/46161753603) · [採点前の再現レシート](evidence/20261128-engine-history-followup/nov29-first-prospective-prereplay.json)

11月28日の暗号索引は夜の50件から51件へ増加し、従来の50件の改訂を照合した。追加1件は22:47 JST締切のDT-R1保存原本に対応し、Codexとの共通8枠は公式結果7件のまま。11月29日00:18 JSTの保護採点で、11月28日登録78件、原本再現32件、通常の公式着順50件、共通採点30件。DT-R1の三連単1・2・4・9・12点は1・5・6・10・11件、二車単1・2点は4・9件だった。追加で照合した1件は両券種とも1点では不的中。着順PDCA30件、展開採点0件。[追加した公式取得](https://github.com/haji84/RACE-AI/actions/runs/46156145028) · [採点時点の固定索引](https://github.com/haji84/RACE-AI/commit/0f1eb5fc16937f09bc82b916480a38f5c6b9a980) · [追加分の保護採点](https://github.com/haji84/RACE-AI/actions/runs/46158070405) · [集計レシート](evidence/20261128-engine-history-followup/official-added-result-settlement-20261128.json)

保存済み公式結果の型と一次資料の独立確認で、車番と登録番号を公式着順に結び付け、公式表示の `back` 欄を確認した。最終バックを周辺化した候補と同じ学習集団の直接モデルは通常公式着順で比較する。先頭予測は公式着順原本で一意に確認したB印を使う。[公式結果の読取り](../../race_ai/keirin_official_form_history.py) · [最終バック候補の当日比較手順](FUTURE_SHADOW.md)

固定点数の対戦に限っても、既存統合A/B各50%の順位を公式原本から作る既存規則と、同資料・締切前の統合原本は確認できなかった。公式AとBの個別順位、研究を含む配分、所有サイトの表示と金額配分は、それぞれ保存する。正式対戦には所有者が指定した既存統合モデルの原本と順位根拠を認証する必要がある。[公式A/Bの研究配分](../../race_ai/keirin_official_condition_trial.py) · [同条件対戦の契約](PROSPECTIVE_CONTEST_INTEGRATION.md)

本命敗北の逆算は、定数補正と事前ライン情報を加える補正を実レースで学習した。3〜5月の学習6,857件、6月の共通選定2,244件。凍結7日版・定数補正・ライン補正の順に三連単1点223・221・222件、二車単1点516・514・514件。両補正の確率指標は改善したが、少点数の採用基準を通過しなかった。選定後に一度集計した7月の開発用2,393件でも、各1点成績差の日単位95%区間はゼロを含む。今回は凍結版を選定し、両補正の追加調整を打ち切った。[方法・比較結果](evidence/20261128-engine-history-followup/RESULTS.md#本命敗北の確率補正) · [集計レシート](evidence/20261128-engine-history-followup/favorite-failure-aggregate.json)


## 予想能力抜本強化の再開地点（2026-11-28 23:52 JST）

所有者の追加GOALは、DT-R1の予想エンジン改善を最優先にする。[新しい要求、固定基準と開始時の工数幅](requests/20261128-prediction-strength.md)。この下の復元・保存・公開・当日照合の実績を保持し、最新HEADと既存 #67 の作業に接続する。

23:52 JSTの保護採点で、DT-R1とCodex独自の同資料8組中7組を公式着順で採点した。三連単1点はDT-R1が1/7・Codex独自が2/7、二車単1点は2/7・3/7。残る1組は公式最終結果の検査で保留。全日登録78、公式通常着順49、DT-R1原本再現32、原本と結果が揃った29件の三連単1点は1/29、二車単1点は4/29。7日履歴の締切前対照は10組で、三連単1点は履歴あり1/10・なし2/10、二車単1点は各2/10。長期個人履歴の事後比較8組では両条件とも三連単1点1/8、二車単1点2/8。少点数改善の実証と正式三者対戦は未達。[当日の保護採点](https://github.com/haji84/RACE-AI/actions/runs/46155753431) · [最新の集計レシート](evidence/20261128-engine-history-followup/official-endday-combined-settlement-2352-20261128.json)

公開結果は23:39 JSTに全78枠の状態を読み戻し、2媒体一致75件と確認保留3件を確認した。次の優先工程は、新規適格枠の公式事前資料が暗号索引に到着した時点で、7日対照・長期個人履歴・最終バック候補を締切前に独立保全すること。11月29日の公式事前索引は23:51 JST時点で未保存。11月28日の共通1枠は認証できる公式結果が追加された時点で採点し、固定点数の分母を更新する。既存統合A/B各50%は真正な両元分布と締切前原本の確認が必要。[公開結果の読戻し](https://github.com/haji84/RACE-AI/blob/f82ceb0876bcf9bdf41d384f2c2f427ae404d03e/results/2026-11-28.json) · [締切前の比較手順](FUTURE_SHADOW.md#保護runner間の原本保存と同日の再開)

23:27 JSTの最終締切後、共通8枠の未保存5件に限定して公式結果を観測した。既存索引46件の改訂を維持し、新規4件を暗号保存。共通8枠のうち7件に公式索引があり、残る1件は公式最終結果の確認段階で保留となった。23:39 JSTに更新分の保護採点と公開画面用の結果更新を起動した。[対象限定の公式観測](https://github.com/haji84/RACE-AI/actions/runs/46154730861) · [固定索引](https://github.com/haji84/RACE-AI/commit/205f8e85bf110463d71d87c7982144052d11b6c1) · [観測レシート](evidence/20261128-engine-history-followup/official-codex-targeted-observer-2327-20261128.json) · [追加分の保護採点](https://github.com/haji84/RACE-AI/actions/runs/46155753431) · [公開結果の更新](https://github.com/haji84/RACE-AI/actions/runs/46155753006)

23:24 JSTに公式結果46件の保護採点が完了。登録78、DT-R1原本再現32、通常着順45、共通採点25。三連単1点1/25、二車単1点3/25。DT-R1とCodex独自の同資料対戦は8組中3組を採点し、両モデルの三連単1点・二車単1点はそれぞれ1/3。長期個人履歴を加えた事後比較は9組中4組を採点し、7日版と長期追加版の両指標はそれぞれ1/4。独立実レースでの長期履歴の事前比較、3者対戦、少点数での改善の実証は残る。共通8枠の最終締切は23:27 JST。残る公式結果を対象限定で確認する。[保護採点](https://github.com/haji84/RACE-AI/actions/runs/46152951926) · [当日・共通枠・履歴対照の集計](evidence/20261128-engine-history-followup/official-late-combined-settlement-2324-20261128.json)

23:05 JSTに既存の定期観測が、22:27締切のDT-R1原本に対応する結果を暗号索引へ追加した。旧45件の改訂を維持し、日全体46件。Codex共通8枠の公式結果は3件。定期観測ジョブは追加保存後に15分の実行上限で終了し、13分40秒の別手動取得は公式結果の確認段階で保留、新しく保存できた結果は0件だった。追加分は保護採点で再認証し、長期個人履歴を加えた事後比較も同じ結果索引で更新する。11月29日の公式事前索引は23:08 JSTに未保存を確認。次の新規適格枠で長期履歴と最終バック候補を締切前に保全する。[定期観測](https://github.com/haji84/RACE-AI/actions/runs/46150681589) · [手動取得](https://github.com/haji84/RACE-AI/actions/runs/46151210327) · [固定索引](https://github.com/haji84/RACE-AI/commit/ad524acfa4cc1ae46d6f7dcba9cd88bdb83e9a07) · [追加分の保護採点](https://github.com/haji84/RACE-AI/actions/runs/46152951926)

22:50 JSTに、一括取得を反映した保護採点が同じ公式結果の固定状態で完了した。初回採点のレシートとは実行ID・コードSHA以外の全項目が一致し、共通3組の的中と日全体の分母を再現した。保護ジョブの同一索引での実測は11分06秒→9分18秒。22:37 JST締切以降の新しい結果は、22:45 JST起動の全国公式取得で確認する。共通枠の追加結果を保全できた時点で同じ点数で採点する。[一括取得後の保護実行](https://github.com/haji84/RACE-AI/actions/runs/46150654388) · [再現レシート](evidence/20261128-engine-history-followup/codex-same-source-prefetch-replay-20261128.json) · [後続の全国公式取得](https://github.com/haji84/RACE-AI/actions/runs/46151210327)

22:35 JSTにDT-R1とCodex独自モデルの初回実対戦を採点した。両原本の資料・入力・締切が同じ8組を再現し、通常の公式着順が保全された3組を固定点数で比較。三連単1・2・4・9・12点、二車単1・2点の全指標が両モデルとも1/3。共通5組は結果待ち。この日全体は登録78・公式通常着順44。DT-R1の共通採点24件は三連単1点1/24、二車単1点3/24。7日履歴の有無を締切前に封印した11対照のうち6組を採点し、両方式の三連単1点と二車単1点は各1/6。両モデルの優劣は未判定で、既存統合A/B各50%の真正な元分布と三者の正式対戦を残す。次は既存の一括取得を反映した保護採点を再現し、その後の新規公式結果を同一の採点条件で追加する。[初回実対戦の保護採点](https://github.com/haji84/RACE-AI/actions/runs/46149314017) · [同資料対戦の結果](evidence/20261128-engine-history-followup/codex-same-source-first-official-score-20261128.json)

22:23 JSTに全国公式取得で新規4件を暗号保全した。旧41件の改訂を照合し、日全体45件、同じ資料で予想したDT-R1とCodex独自の共通8枠への追加3件を確認した。正式着順と的中の再認証は、22:22 JSTに起動した初回共通採点で行う。[全国公式取得](https://github.com/haji84/RACE-AI/actions/runs/46148099275) · [確定した暗号索引](https://github.com/haji84/RACE-AI/commit/96648795017fe9f25f0b48cfed143cc18ebf1152) · [初回共通採点](https://github.com/haji84/RACE-AI/actions/runs/46149314017)

保護採点の時間制約を調べ、固定した時点の結果暗号43件を検査した。個別取得43.028秒、一括取得12.203秒で、すべての暗号文が索引SHAと一致した。全予想原本の再認証を終えてから、結果の最新暗号文を固定コミットから一括取得する経路を追加。同じ公式結果の状態で保護ランナーを起動し、成績と分母の一致および所要時間を確認する。[時間測定と検査条件](evidence/20261128-engine-history-followup/RESULTS.md#公式結果の暗号文取得時間) · [一括取得を反映した保護実行](https://github.com/haji84/RACE-AI/actions/runs/46150654388)

22:15 JSTにDT-R1の保護採点が完了した。登録78・原本再現32・認証済み通常着順40・共通採点20。三連単1・2・4・9・12点は0・3・4・8・9件、二車単1・2点は2・7件。7日履歴の締切前対照は保全11組中3組を同じ結果で採点し、両条件とも三連単1点・二車単1点0件。8〜30日前の着順を加えた事後研究は再現9組中の初回1組を採点し、両条件とも三連単12点まで・二車単2点まで不的中。次の適格枠で長期履歴とB候補を締切前に封印し、独立した実結果で効果を検証する。全国公式結果の別経路は22:08 JSTに起動済みで、共通8枠の公式結果が新たに保存された時点で `codex-settle` を実行する。[公式着順の保護採点](https://github.com/haji84/RACE-AI/actions/runs/46147510799) · [採点レシート](evidence/20261128-engine-history-followup/official-personal-settlement-2215-20261128.json) · [全国公式取得](https://github.com/haji84/RACE-AI/actions/runs/46148099275)

22:00 JSTに共通8枠の公式結果観測を終えた。締切済み2枠は未公表1、公式最終結果の検査段階で保留1で、書き込み0件。暗号索引の日全体は41件。21:11 JSTの保護採点後に別経路で追加された公式結果2件を使うDT-R1の保護再採点を22:01 JSTに起動した。7日履歴あり・なしの事前対照と、8〜30日前の個人着順を加える事後研究を区別して集計する。共通8枠の次の締切は22:07 JST。共通枠の公式結果を保存してから `codex-settle` で初回の実対戦を採点する。[対象観測](https://github.com/haji84/RACE-AI/actions/runs/46146484099) · [観測レシート](evidence/20261128-engine-history-followup/official-codex-targeted-observer-2148-20261128.json) · [固定索引](https://github.com/haji84/RACE-AI/commit/8bc46bf51e4a8ff9904addb40e35802e50700402) · [DT-R1の保護再採点](https://github.com/haji84/RACE-AI/actions/runs/46147510799)

3者対戦の準備として、Codex独立凍結モデルを同じ公式事前資料で別に推論し、独立して保全する経路を追加した。両モデルで公式アーカイブ、登録、入力のSHAを照合し、三連単の全分布と同じ分布の二車単を保存する。正式対戦には既存統合A/B各50%の真正な完全分布が必要。[対戦接続契約](PROSPECTIVE_CONTEST_INTEGRATION.md#codex独立モデルの締切前保全)

[#439](https://github.com/haji84/RACE-AI/pull/439) と [#440](https://github.com/haji84/RACE-AI/pull/440) を統合した。Codexの保護予想は21:18 JSTに完了。DT-R1後続13件の同じ公式資料から8件を独立モデルで計算し、対象結果の読込みなしで暗号化した。登録78件の保留70件はT−15不足5、対照になるDT-R1事前原本不足39、元の公式事前原本不足26。別ランナーは21:21:58 JSTに8件を照合。最短でも締切25分02秒前。21:25 JSTの保全runで8件すべての初回原本を、既存暗号化履歴のCodexモデル用の場所に追加し、DT-R1の原本とは分けて保全した。最初の共通枠締切は21:47 JST、最後は23:27 JST。次は両モデルの原本を所有者環境で復元し、公式結果が揃うごとに同じ点数で採点する。[生成](https://github.com/haji84/RACE-AI/actions/runs/46143663895) · [独立読戻し](https://github.com/haji84/RACE-AI/actions/runs/46144051204) · [保全commit](https://github.com/haji84/RACE-AI/commit/c72ef90c122ec630dd4856372a8370f45666e954) · [生成レシート](evidence/20261128-engine-history-followup/codex-same-source-producer-20261128.json) · [保全レシート](evidence/20261128-engine-history-followup/codex-same-source-retention-20261128.json)

21:42 JST、`codex-settle` の保護実行でCodex独立原本8件とDT-R1原本32件を再現した。8件すべてで、独立保全された両原本の資料・入力・締切の一致を確認した。固定した結果索引では8件とも結果未保存で、両モデルの共通採点は0件。DT-R1の日全体の共通採点は18件。所有者環境での採点ジョブは14分21秒。次の保護採点は21:47 JST締切以降の共通枠の公式結果を保存したうえで、登録全体と共通枠の分母を出す。8〜30日前の長期履歴対照は、新規適格日で別に締切前実行する。既存統合A/B各50%の真正な元分布と正式三者対戦は未達。[所有者復元と採点run](https://github.com/haji84/RACE-AI/actions/runs/46144606080) · [復元・採点レシート](evidence/20261128-engine-history-followup/codex-same-source-settlement-20261128.json)

20:58 JSTの暗号化索引で公式結果が37→39件になり、DT-R1の後続保全13件との重なりが3→4件に増えた。未再生の追加分を、公式結果の保護採点にかける。Codex独立モデルの最初の対象は、後続13件を生成した本番保護runと同じ資料を使う。各レースの実締切から15分前までに別ランナーの読戻しを終えたものを保全する。[最新結果索引](https://github.com/haji84/RACE-AI/commit/c64c6b455a28a38b2ec0f0d800dcc4d67d2e10e8) · [DT-R1事前資料の保護run](https://github.com/haji84/RACE-AI/actions/runs/46123924131)

21:11 JSTの保護採点では、登録78件、保全済み原本32件、認証済み通常着順38件、共通採点18件。三連単1・2・4・9・12点は0・2・3・7・8件、二車単1・2点は2・6件。事前に封印した公式7日履歴あり・なしは11組中2組を採点し、両方式の三連単・二車単の1点は0/2。個人着順の事後再現9組は引き続き結果待ち。新たに保存された2件はどちらも通常着順で、前回の上位3着が一意に定まらなかった1件は別計上を維持した。[追加の保護採点](https://github.com/haji84/RACE-AI/actions/runs/46142424603) · [採点レシート](evidence/20261128-engine-history-followup/official-history-settlement-2111-20261128.json)

21:39 JSTには公式取得runが別経路で追加結果2件を暗号保存し、索引39→41件、DT-R1後続13件との重なり4→5件を確認した。追加2件の採点は次の保護実行で行う。[公式取得run](https://github.com/haji84/RACE-AI/actions/runs/46144219604) · [最新結果索引](https://github.com/haji84/RACE-AI/commit/c2aa832e68b564da39c202df173b212ba4484d5e)

映像は別工程として22:15 JSTにMac実機を照合した。既存の15分間隔ジョブは起動74回で最終終了コード0。22:11 JSTの集計は連続映像1レース、適格観測3、新規記録0。新規取得は既存の取得承認範囲の検査で保留。6局面を採点できる新規観測は確認できていない。[映像工程 #409](https://github.com/haji84/RACE-AI/pull/409)

少点数を狙う学習目的も実データで比較した。3〜5月の6,857件で対数尤度のみと順位損失を加えた補正を学習し、6月の固定条件で凍結版を選んだ。7月の共通2,393件では、凍結版、尤度のみ、順位損失ありの順に三連単1点252・254・234件、二車単1点522・523・521件。順位損失の三連単1点は尤度のみより0.84ポイント下がり、今の設定は打ち切った。7月の成績は開発用として記録し、採用判断の再調整には使っていない。[学習目的の比較](evidence/20261128-engine-history-followup/RESULTS.md#三連単1点を重視した学習目的)

正式予想32件で上がりが推論に渡らない箇所を特定した。公式結果の着順を認証した後、DT-R1の履歴投影で半周タイムが欠測になる。保存データの7月共通2,393件で上がり半周だけを追加すると、三連単1点251→245、二車単1点516→515。両方の95%区間はゼロを含み、採用を見送った。この方式を未知データで比較する前提は、既存の保護環境で公式配信の半周・秒の項目を、選手登録番号と予想時点までに保存された時刻へ結べること。[上がり単独の比較と資料確認](evidence/20261128-engine-history-followup/RESULTS.md#上がり半周だけを追加した比較)

長期履歴候補を締切前に比較できるようにした。公式7日履歴と8〜30日前の公式個人着順を重ねた候補を、同じ凍結モデル・入力時刻で計算し、最初の暗号原本に同時保存する。別ランナーのT−15認証を通った原本の両候補を再現した後、共通の公式結果を固定点数で採点する。合成原本で暗号化・再現・採点と、追加候補の保留時に通常採点を続ける経路を検証。次の実証は公式事前原本が揃う新規枠で `dt-r1-shadow` の `dt_r1_compare_personal=true` から独立読戻し、Git保全、公式結果採点まで進める。長期履歴の締切前の実測と精度改善は未確認。[保護runnerでの比較手順](FUTURE_SHADOW.md#保護runner間の原本保存と同日の再開)

[#437](https://github.com/haji84/RACE-AI/pull/437) の初回CIでは、Macで得た合成特徴量のSHAとLinuxで作ったSHAが一致しなかった。テストは各実行環境で同じ入力を再現した値の完全一致と分布の整合性を検査するよう修正し、LinuxのCIに合格した。保存原本を再現するときのSHAの照合は従来どおり適用する。[初回CIの記録](https://github.com/haji84/RACE-AI/actions/runs/46139526644/job/140962147898)

新法則の探索では、上位着順とライン内の順序・役割・条件付き確率を組み合わせた852パターンを実レース6,857件で学習した。7月の開発用2,393件では、補正後の三連単1点252→252、二車単1点522→517、三連単4点641→631だった。確率評価は改善したが、固定した優先指標の1点成績に改善がなく、今回の方式は打ち切った。[探索と比較の実記録](evidence/20261128-engine-history-followup/RESULTS.md#上位着順とラインの組み合わせの探索)

展開と着順の結合では、保存レースに記載された決まり手の学習11,250件を使った。6月の選定で追加効果が出ず、決まり手を着順へ反映しない凍結版を残した。7月の開発用2,393件で決まり手を全面反映すると、三連単1点252→238、二車単1点522→519。決まり手の分類だけは全体頻度の対照より+1.72ポイントだった。初周・打鐘・最終ホーム・4角の実観測精度は未測定。[学習・着順・分類の実記録](evidence/20261128-engine-history-followup/RESULTS.md#レース結果の決まり手を使った着順候補)

20:14〜20:25 JSTの対象限定観測で公式結果1件を追加した。観測範囲は保全済み13件。締切を過ぎた4件のうち公式結果と結べる暗号索引は計3件、残る1件は公式最終結果の検査段階で保留。公式結果索引は36→37件で、最新改訂の保護採点を別runで開始した。保存済み52件の公式事前原本と保全済み枠を照合し、11月28日に長期履歴を新たに封印できる対象はなかった。次の保全済み枠の締切は21:17 JST、最終締切は23:27 JST。[対象観測 run](https://github.com/haji84/RACE-AI/actions/runs/46138906114) · [結果の暗号化保存](https://github.com/haji84/RACE-AI/commit/f550bb5e26df9753b87c482345d0a95f81b4c5c0) · [観測レシート](evidence/20261128-engine-history-followup/official-targeted-observer-2014-20261128.json)

20:42 JSTに保護採点が完了した。登録78件中、締切前原本32件を復元し、通常着順を再認証した36件との共通16件を採点した。追加の公式結果1件は上位3着が一意に定まらないため別計上。共通16件の三連単1・2・4・9・12点は0・2・3・7・8件、二車単1・2点は2・5件。7日履歴あり・なしを事前封印した11組のうち採点可能な1組は両方式不的中、個人着順の事後再現9組は全件公式結果待ち。所有者鍵を使った採点ジョブは10分14秒。次の公式結果を保全後、同じ分母と採点条件で更新する。長期履歴とB候補を同時に保存・復元する経路は合成検査済みで、新規適格レースでの締切前封印、独立結果、複数日運転、三者対戦は引き続き実証する。[最新保護採点](https://github.com/haji84/RACE-AI/actions/runs/46139974212) · [公式結果の固定状態](https://github.com/haji84/RACE-AI/commit/a6b3cbc4e9f150369dc0e492dadf4ceb7f29d8ba) · [採点レシート](evidence/20261128-engine-history-followup/official-history-settlement-2042-20261128.json)

[公式原本の互換復元 #426](https://github.com/haji84/RACE-AI/pull/426) の統合後、11月28日17:07〜17:16 JSTの保護実行は、締切までの条件を満たした公式事前原本13件をすべて再認証し、13レースの予想をT−15までに暗号化保存した。公式履歴を延べ55レース分利用し、対象日の結果は未参照。登録78件の残り65件は保全済み19・締切不足20・保存公式原本不足26。13件すべてが別ランナーでの読戻しとGitHub時計の検査を通り、専用Git履歴に追加された。最初の締切は18:52 JST。[予想レシート](evidence/20261128-engine-history-followup/official-history-producer.json) · [保全レシート](evidence/20261128-engine-history-followup/official-history-retention.json) · [独立読戻し](https://github.com/haji84/RACE-AI/actions/runs/46125156927)

17:45 JSTの保護採点で、以前の19件と新しい13件の32原本すべてを所有者鍵で復号し、元の入力と予想を完全再現した。新規13件のうち公式履歴を使った11件は、同じ事前資料で履歴なし対照も再現した。18:16 JSTの入力監査は32件すべてに成功し、凍結版の462列中、レース内で変化する列は87、線形順位計算への寄与が確認できた列は78。調整原本24件では期限内に認証した公式の前走資料があり、8〜30日前の数値着順は162選手行に延べ639件。保存公式結果27件のうち旧原本7件を採点し、履歴対照11組の対象結果は未保存。最初の新規原本の締切18:52 JST以降に公式結果が保存された時点で、同じ11組を採点する。[所有者復号・再現レシート](evidence/20261128-engine-history-followup/official-history-owner-replay.json) · [正式入力監査レシート](evidence/20261128-engine-history-followup/official-feature-audit-20261128.json) · [保護実行](https://github.com/haji84/RACE-AI/actions/runs/46128881399)

既存最終評価より後の11月23〜27日を固定し、登録408件、T−15の資料が揃う対照123件、公式結果との共通採点119件を確認した。同一アーカイブ・モデル・4方式の11月23〜26日64件と27日55件を合算した三連単1点は、履歴なし15・7日履歴15・25%混合16・50%混合16。二車単1点は35・35・34・34。改善判定は保留し、公式履歴を使う締切前原本の独立採点を進める。11月28日の新規対象の締切に合わせ既存公式結果observerを18:52に起動した。[5日分の同条件集計](evidence/20261128-engine-history-followup/RESULTS.md#事前資料を固定した追加の過去検証) · [23〜26日の実行](https://github.com/haji84/RACE-AI/actions/runs/46131979327) · [11月28日の結果観測](https://github.com/haji84/RACE-AI/actions/runs/46132472734)

18:52 JST起動の全体観測は15分上限で中断し、公式の暗号化結果を途中で27→34件へ保存した。19:29 JSTの保護採点でこれを再認証し、締切前原本32件を再現、公式着順と共通する14件を採点した。三連単1点0/14、4点3/14、12点8/14、二車単1点2/14。公式7日履歴を使う原本対照11組は同一予想を再現し、結果の保存待ちは11組。次の結果観測は [#434](https://github.com/haji84/RACE-AI/pull/434) の公式経路を使い、当日・保全済みのDT-R1対象13件に限定する。最初の3締切は18:52、19:31、19:44 JST。[公式結果の暗号化保存](https://github.com/haji84/RACE-AI/commit/8f2eba93ae48f2dd5e91e7495e1fdd2fe1070303) · [保護精算レシート](evidence/20261128-engine-history-followup/official-personal-replay-20261128.json)

対象を絞った公式観測は19:42〜19:51 JSTの9分21秒で完了。保全対象13件のうち締切済み3件から、原本と結べる公式結果2件を暗号アーカイブに追加した。残る1件は観測時に公式結果の公表待ち。20:04 JSTの保護採点で、登録78件、締切前原本32件、公式結果36件、両方が揃った16件を確認。新しい2件のうち、公式7日履歴あり・なしを同時に封印した1組を初めて採点し、両条件とも三連単・二車単の固定点数は不的中。履歴対照の残り10組と個人着順の研究9組は公式結果待ち。この1件で改善を判定せず、次の締切20:12 JST以降の結果を既存の対象観測から保存し、同じ分母で採点する。保全済み13件の最終締切は23:27 JST。[対象限定の観測](https://github.com/haji84/RACE-AI/actions/runs/46136260033) · [観測レシート](evidence/20261128-engine-history-followup/official-targeted-observer-20261128.json) · [初回履歴対照の保護採点](https://github.com/haji84/RACE-AI/actions/runs/46136603778) · [実レシート](evidence/20261128-engine-history-followup/official-first-history-pair-20261128.json)

公式結果と同等の項目に制限した開発用7月の共通2,393レースで、同じ凍結版を履歴7日と30日で比較した。三連単1点は251→256、二車単1点は516→539、三連単4点は647→675、三連単Log Lossは4.24788→4.20144。両券種の1点差の日単位95%区間はゼロを含む。選手の複合IDと過去結果の入手時刻は未認証。次の技術工程は、正式監査で確認した公式番号付きの前走着順を個人履歴として追加し、固定7日と同じ時点・レースで30日の候補を検証すること。個人別の掲載結果を使う場合、掲載されていない対戦相手や展開は未知のまま保持する。[履歴日数の集計](evidence/20261128-engine-history-followup/history-window-aggregate.json)

8〜30日前の個人着順を追加する [#431](https://github.com/haji84/RACE-AI/pull/431) の研究を保護環境の実データで確認した。公式7日履歴付き原本11件のうち、9件で延べ230件の前走を追加した分布を再現。2件は入手時刻を認証できる選手プロフィールが不足し、対象結果はまだ0件。出走間隔・出走数・事故率・同級班は7日版の値を使い、上がり・ライン・局面と未掲載の相手は未観測。結果保存後に同じ原本で採点する。採用判定には新規枠での締切前封印と独立結果が必要。[個人着順研究の実行](https://github.com/haji84/RACE-AI/actions/runs/46133851436) · [実レシート](evidence/20261128-engine-history-followup/official-personal-replay-20261128.json)

展開研究では、発走直後に誘導選手の後ろに付いたSと、最終バック先頭のBを両方記録した1〜6月の12,833件を学習した。7月の共通2,277件で、実際のSを伏せて予測したS分布を使うと、B先頭の1位的中は直接方式の1,387件から1,379件。日単位95%区間がゼロを含み、今回の追加方式は打ち切りとした。初周の全順序・打鐘・最終ホーム・4角は未観測。保全済みB候補の別の実レース比較は継続する。[S→Bの実データ集計](evidence/20261128-engine-history-followup/start-back-aggregate.json) · [SとBの公式定義](https://keirin.jp/pc/static/beginner/basics/racecard.html)

現在の最初の対象は、公式登録番号で対応を証明した過去レースの結果を、実際の入力時刻までの履歴として正式未来予想へ接続すること。2026-11-23〜27の公式結果123件を選手・着順まで読戻した既存実行を確認した。対象日以前の固定アーカイブ、結果改訂、入力時刻、採用の根拠を暗号化原本から再現できる構成にする。既存の履歴なし原本を別の条件で再現しない。[各日付の資料を検証した既存run](https://github.com/haji84/RACE-AI/actions/runs/46108580400)

学習期間20,253件と候補選定期間2,416件について、462列の分散・重複・実際の予想への寄与を監査した。7月の共通2,393件で、履歴なし→ありは実質寄与48→153列、三連単1点261→275件、二車単1点533→547件、三連単4点673→702件。1点の差はどちらも日単位95%区間がゼロをまたぐ。公開予想・正式未来の時点付き入力比較は継続し、過去の最終評価を今回の候補選定に戻さない。[履歴の除去比較・462列監査](evidence/20261128-engine-input-audit/RESULTS.md)

公式7日履歴を接続する研究経路を [#424](https://github.com/haji84/RACE-AI/pull/424) で統合した。最初の保護実行では候補14件すべてが事前資料の復元で保留され、履歴利用・新規封印ともに0件。次は保護実行で失敗した検査を特定し、同じ入力時計と凍結モデルで履歴あり・なしを同時に封印し、公式結果で揃った分母を採点する。公開78予想も元の入力SHAと候補を再現し、当日の公開経路には公式IDで結んだ履歴が0件だった。[最初の保護実行](https://github.com/haji84/RACE-AI/actions/runs/46121242528) · [公開入力の監査・実学習と候補比較](evidence/20261128-engine-history-followup/RESULTS.md)

7月の共通2,393件で、三連単1点は履歴なし261件、7日履歴のみ252件、少点数優先で選んだ履歴25%混合262件、学習済み非線形候補254件。混合は確率の評価を改善したが1点の改善は未確認。三連単4点が下がった非線形の1着候補は見送り。次は公式IDで遡れる履歴日数と効果の関係、5機能の除去比較、独立未来との照合。凍結モデル、既存の原本と本番採用条件を継承する。[選定手順・成績・不採用理由](evidence/20261128-engine-history-followup/RESULTS.md)

同じ7月で5機能の除去比較を完了した。相互作用の除去は三連単4点を長期履歴702→396件、7日履歴641→351件に減らした。本命敗北の逆算は予想後の診断で、凍結重みや買い目順位に反映されていない。7日履歴で消耗を除くと確率評価が改善した一方、二車単1点は522→517件。未知データを使う採用判定は保留し、凍結版を対照に維持する。正式な未来予想の対照実行と、公式ID付きの長期履歴の資料確認を次に進める。[5機能の除去結果](evidence/20261128-engine-history-followup/RESULTS.md#5機能の除去比較)

7日履歴の共通2,393レースで462列を個別に調べ、152列の除去を実測、310列は係数ゼロかレース内の値一定により上位3着の確率差ゼロと確認した。診断付きの2回目の保護実行は13件がA/B原本の復号・再計算段階で保留。作成時のPython 3.11と読戻し時の3.12で加算に差が出るため、公式SP復元にだけ既存の3.11の加算順を適用し、両腕と予想SHAの完全一致を検査する。次は対応後の保護実行と別runnerでの読戻し、結果の保存後の同一レース採点。[個別の除去結果](evidence/20261128-engine-history-followup/feature-ablation-aggregate.json) · [保護実行の診断と再現条件](evidence/20261128-engine-history-followup/RESULTS.md#公開画面と正式未来の入力差)

選手別の潜在能力について、保存レースから先着432,285組を学習し、相手補正を7月の共通2,393件で検証した。凍結7日版に対し三連単1点252→254件、二車単1点522→525件で、どちらの差も日単位95%区間がゼロを含む。複合選手キーと温度を用いた研究候補として保存し、採用は見送った。公式ID歴を使った検証では、温度のみを変えた対照も揃える。[選手別対戦相手補正の学習集計](evidence/20261128-engine-history-followup/rider-strength-aggregate.json)

## Codex受領・開始時点の記録（2026-11-28 10:07 JST）

所有者の依頼を受け、DT-R1の開発を既存の [Draft PR #412](https://github.com/haji84/RACE-AI/pull/412) で引き継いだ。RACE-AI全体の [GOAL #67](https://github.com/haji84/RACE-AI/issues/67) に従い、下記のDT-R1固有の受入条件を適用する。本体・B候補・Codex独自モデルの既存学習、保存、復元を確認済みの工程として継承する。

受領時点で main は `c4d4c25ffdb93faf5d9921a2336dc2f05c4b4324`、#412 は `8818ecd2eb1527cb2d8a6e84f3c35395c708591b`。同HEADの[研究契約CI](https://github.com/haji84/RACE-AI/actions/runs/46089663184)と[結果更新CI](https://github.com/haji84/RACE-AI/actions/runs/46089663162)は成功。独立レビューは受領後に実施する。mainの有効な保護rulesetは最新baseの `unit` とレビュー指摘の解決を要求する。#327と#409は各既存工程の作業先。

初回対象の保存時点の公式SP索引はA/B原本40・結果0。受領時に確認した [state `8711d19d`](https://github.com/haji84/RACE-AI/commit/8711d19d0c158d97ddab9483d8d2e66cf568ce1e) にはA/B原本44・結果レース4・結果改訂4がある。この時点ではDT-R1のT−15候補との重なりや実復号後の採点可能件数は未計測。最初のActions証跡は2026-12-19 08:31 JST頃から順に期限を迎える。保存原本18ファイルとは別に、独立検証の長期再現に必要な証跡を既存暗号化履歴へ保全する。


### 受領後の認証と採点経路（10:14 JST）

- GitHubのproducerと独立readerの実artifactを認証クライアントで読み、server完了時刻 08:36:34 JST、T−15適格16件・超過1件を確認。2026-11-28の登録78件の内訳は、T−15適格16・超過1・保存済み公式原本不足38・取得元未認証23。保存時点と [state `b3383934`](https://github.com/haji84/RACE-AI/commit/b338393457cdba5b1702a3eedc33b9db0e193593) のmanifest＋暗号原本18ファイル（1,476,673 bytes）を認証済みartifactと実バイト照合。同stateの保存済み公式結果4件のうち1件がT−15適格枠に一致した。ここでの照合は鍵を使わない索引とartifactの照合。実owner復号・公式パーサーでの採点は保護runnerで行う。
- 独立レビューで、初回pinの追加commit [`a0ea5db4`](https://github.com/haji84/RACE-AI/commit/a0ea5db4eec5938c2716c5d7950a43df98723f35) の親が予定どおり `15dd3260` であることを確認。採点経路で系譜とpinを照合し、締切超過・原本不足・取得元未認証・再現失敗を登録分母に保持。公式原本不足と結果待ちを区別し、最新の改訂に失敗すれば保留する。逐次更新の公開集計は固定点数の的中数と分母を出し、個別の確率を差分から推定できる対数損失等は出力対象から外した。少数の実成績で重みを変えない。
- 独立レビューでは、実RSA/AESと凍結462列推論による合成原本の再現、公式結果パーサーによる合成採点、最新改訂が壊れた場合の停止を確認。変更後、対象の原本・結果・workflowの回帰検査46件に成功。Macの合成検査と実owner runnerでの復元・採点は別の証拠。
- 三者対戦の入力調査では、公式SPのAは順位付き候補、Bは順位付き候補と未校正の展開重みを保持。現行原本にはA/B両市場の完全な同時分布がない。#404の研究用配分は別仕様。取得できる原資料を確認しつつ、v2にA/B各50%の明示的な契約を追加する。撮影・映像の進捗に依存しない。


### 初回公式採点の実行と次の再開地点（2026-11-28 10:24 JST以降）

- #412を独立レビュー、最新 `49d90e45` のCI、通常保護ルールを経てmain `6a90a13c603bba925df05e349ba1d2ca4b38d112` に統合。[保護された実行 46092416614](https://github.com/haji84/RACE-AI/actions/runs/46092416614/job/140817296175) は10:24:17 JSTに成功。独立レビューでGitHub artifact `15241629217` のZIPのSHAと [保存レシート](evidence/20261128-nonvideo/first-official-settlement.json) の内容を照合した。
- 対象78件。T−15適格16件を所有者鍵で復号し、公式資料・462列・凍結分布を16件すべて再現。[結果state `b3383934`](https://github.com/haji84/RACE-AI/commit/b338393457cdba5b1702a3eedc33b9db0e193593) から公式結果4件を照合し、2件を認証、うちDT-R1原本と重なる1件を採点。原本のない認証済み1件を全対象の分母に保持した。三連単4点0/1、9点1/1、二車単2点1/1。結果保留76件は、保存結果待ち42・公式SP原本不足32・最新結果再現失敗2。正式三者対戦0件。初回の採点経路の実証であり、全国運転・精度向上の受入は未達。
- 次の変更は既存分類器への採点接続。凍結時の展開原本がないこの群は、認証できた着順を4点で採点し、展開評価不能のEにする。結果改訂の時系列と既存の再現失敗理由を保留集計に追加し、最新の結果を検証できないときは停止する。実行時に追加指標を確認する。
- 初回の取得元未認証23件を再調査。関連する公式SPの9実行で別runnerが初回DT予測開始前に完了していた。そのうち21件は現在、公式A/B暗号文とActions証跡の認証を通過した。再検査時の残り2件はGitHubの取得エラー各1件。初回の23件に同じ原因を割り当てる根拠はない。次のDT実行では原本の復号・再構築・GitHub証跡のどの段階で停止したか、個別データを含まない件数で確認する。
- 三者対戦v2は `official-ab-equal-weight-v1` を既存統合モデル枠に加えた。A/B各50%・研究配分0と旧研究配分は別ID。実入力調査では公式SPのA/Bは順位付き候補が中心で、両者の完全な正規分布を確認できていない。別の過去研究のdisplay各50%は異なる部品の未校正支持値を正規化した参照であり、公式SP原本の分布ではない。既存契約・実市場・同時点の原本を確認できるまで三者対戦は保留。[対戦の接続仕様](PROSPECTIVE_CONTEST_INTEGRATION.md)
- 次の実作業は保護runnerでPDCA接続と結果保留の内訳を検証し、次に同じ日の未保存枠を追加できる初回原本の固定・復旧と、公式結果更新への接続を進める。B候補と5機能の未見データ比較、映像の独立継続、オッズ・信頼度、正式な全国運転は引き続き各条件で検証する。
- このセッションの確認済み開始チェック時刻10:07:49 JSTから最初の実用成果10:24:17まで16分28秒。全工程の完了時刻、利用トークン、受領前の工数は未計測。長期保全と日次自動化の工数は下記の初回見積もりを保持し、次の実稼働後に更新する。


### 全国運用の再開地点（2026-11-28 10:41 JST）

- [#413](https://github.com/haji84/RACE-AI/pull/413) を通常保護で main `d8f8c8d843243e4a55ee31297e06b27e2b09d9fc` に統合。着順PDCA・結果の保留内訳を追加した [実行 46093827841](https://github.com/haji84/RACE-AI/actions/runs/46093827841/job/140821746784) が10:41:53 JSTに成功。16原本を再現し、DT-R1の着順を照合できた1件を既存PDCAでE（着順照合済み・展開評価不能）と分類した。採点可能な公式結果2、DT原本との照合1、結果再現保留2。保留の詳細は既存の分類に該当せず、原因未特定。[実レシート](evidence/20261128-nonvideo/first-placing-pdca.json)。同じ締切前原本を使った実証で、予想・学習件数は増えていない。
- 10:05開始の既存公式SP継続が[実ジョブ](https://github.com/haji84/RACE-AI/actions/runs/46091324464/job/140815198911)で `RESULT_ARCHIVE_FETCH / ENCRYPTED_ARCHIVE_FETCH_TIMEOUT` を報告。処理は0 provider要求・0結果追加で保留。保護された観測とsource gateは維持し、既存のblobless Git取得を結果処理の索引・原本確認に利用し、同じcommitの索引で表示復旧を行う。Macの読み取りで実Git履歴 `2ce6e6e7` の対象8日と11月28日の存在を4.91秒で確認。GitHub側での公式結果追加は別に確認する。
- DTの保護producerの処理順を公式締切順に修正。同じ締切はID順。8,000,000 byteの読戻し上限に合わせてmanifest・ZIPの余裕を確保し、暗号原本が収まらない場合はファイルを書かず保留にする。日の登録分母は全件維持。合成78枠の暗号化と保留を検証。次は最初にT−15を満たした枠を日・レース・モデル別に固定し、未保存と保留の枠だけを次のbatchへ渡す。追加batchの保持と別runner・結果処理への接続は未実証。
- 映像は [#409](https://github.com/haji84/RACE-AI/pull/409) の系列を継続。Mac実機で既存15分のlaunchd登録、起動履歴28回、最終終了コード0を照合。継承済みの学習適格3観測を水増しする新規録画は確認していない。映像以外の工程は並行継続。


### 後続バッチの保全準備

- [#414](https://github.com/haji84/RACE-AI/pull/414) をmain `800b37e8de07a8b182496fd7a795811726f1c04c` に統合。既存公式結果observerの[初回実行 46095302744](https://github.com/haji84/RACE-AI/actions/runs/46095302744) を起動し、取得タイムアウトの解消と実結果の収録を確認する。
- `dt-r1-retain` を既存の保護jobに追加。実producer・別runの読戻し・T−15を検証し、既存暗号化アーカイブに日／モデル／枠ごとの初回参照と対応するmanifest・読戻し証跡・暗号文を保存する。従来の初回バッチも固定pinで認証して、次回の同日producerは11月28日の採用済み枠と新形式の採用済み枠をスキップする。Git競合、書換え、欠損、別の系譜は同じ原本を再確認するか保留する。[保護jobと再開の手順](FUTURE_SHADOW.md#保護runner間の原本保存と同日の再開)
- 次の実作業は後続の未保存枠でproducer→独立読戻し→Git保全を実行し、初回原本を維持して新規追加できることを確認する。結果更新と日・batch一般化を接続し、複数日の全国分母と原因別欠損を検証する。現行の初回採点はそのまま再現可能。


### 公式結果処理の再開と後続バッチの実行

- [#414統合後の結果observer](https://github.com/haji84/RACE-AI/actions/runs/46095302744/job/140825673137) は11:09:12 JSTに完了。公式SPの正規経路で29要求、2件配信、ソース拒否・停止・lease終了失敗はいずれも観測なし。原本・結果検証での保留は各3件。前のタイムアウトで0要求・0追加だった工程を、この実行で通過した。[実レシート](evidence/20261128-nonvideo/official-result-recovery.json)
- [#415](https://github.com/haji84/RACE-AI/pull/415) を最新基準 `1c084f8afe2fab8fd1e193dc68caa9f9919eed23` のCIと独立レビュー後にmain `6fe2b1e671c9038491bc0774f6ec84ddd6a11a38` へ統合した。初回追加後の関連ファイル差し替え、参照削除、履歴欠損に対し保留する検査を追加。
- 11:02 JSTに確認した既存の公式原本は47件、保存結果は7件。元の16件に含まれず締切まで25分以上ある公式原本は22件。この時計と索引は予想が採用された証拠ではない。[後続producer 46096681677](https://github.com/haji84/RACE-AI/actions/runs/46096681677) を使用し、初回の適格原本の再生成回避と、新規暗号原本の別runによるT−15認証および保全を確認する。

### 後続原本3件の保全・次の採点対象（2026-11-28 11:23 JST以降）

- [後続producer](https://github.com/haji84/RACE-AI/actions/runs/46096681677/job/140830532715) は全78枠を保持し、適格原本16件をスキップ。3件を暗号化し、公式原本不足31件、締切前時間不足9件、公式原本の再構築で未認証19件を記録した。19件は `OFFICIAL_SOURCE_RECONSTRUCTION_FAILED` まで特定しており、失敗した内部検査は未特定。
- [独立読戻し](https://github.com/haji84/RACE-AI/actions/runs/46097280343/job/140832057615) の完了は11:19:41 JST。3件ともT−15を満たした。[保全run](https://github.com/haji84/RACE-AI/actions/runs/46097577984/job/140832946238) は11:23:24 JSTに完了し、[既存stateのcommit](https://github.com/haji84/RACE-AI/commit/5b5cac73a58035a5ae311d56ec5fa0db79cce4b4) に8ファイルを追加。別環境で実Actions証跡とGit暗号文を照合し、初回16件と重複しない合計19件を確認した。[実レシート](evidence/20261128-nonvideo/later-batch-readback-and-retention.json)
- 独立レビューが固定した [state `6b122fb4`](https://github.com/haji84/RACE-AI/commit/6b122fb43f774bf2094f1fe397dac92d20e8101a) では公式原本47件、保存結果10件。DT-R1原本に対応する保存結果の索引は初回2件、後続0件。最新改訂の実採点は別工程。初回に保留した2結果は索引上の改訂順・原本参照・暗号文SHAが一致し、既存安全レシートから内部失敗は特定できなかった。
- 日付指定の保護採点経路で全登録枠を保持し、初回16件と後続3件を一緒に復元して最新公式結果・着順PDCAを検証する。日付なしの初回検証も維持。次の観測点は実owner復号の件数と、後続の公式結果が保存された時点の実採点。全国自動化は既存タイマーの起動条件・GitHub時計・複数日の全登録分母を別途満たす。

### 日単位の採点経路を統合（2026-11-28 11:37 JST）

- [#417](https://github.com/haji84/RACE-AI/pull/417) を最新baseに合わせ、独立レビューと同HEADの9チェックを通過してmain `c57aef9c66bd1faf44909c9af9bdadafe2ce502a` に統合。日付指定で最新公式台帳から全登録枠と網羅状態を復元し、日・モデルのGit履歴にある初回原本が台帳から消えていれば処理を保留する。元の採点経路は日付省略で再現できる。
- [11月28日の保護採点](https://github.com/haji84/RACE-AI/actions/runs/46099016873) を起動。11:34 JSTに独立照合した [state `0b1fc3f6`](https://github.com/haji84/RACE-AI/commit/0b1fc3f624d70be85ae31321c2dad4cf86e7eee1) に保存結果は10件。後続3件の最初の公式締切は21:27 JSTで、この時点では公式結果の索引なし。後続の実採点は公式結果が保存されてから行う。
- 全国取得の既存定期実行 [46059033926](https://github.com/haji84/RACE-AI/actions/runs/46059033926) は11月28日JSTに78件を登録し、A/B原本2件を保存して別runnerで認証。[46096926571](https://github.com/haji84/RACE-AI/actions/runs/46096926571) も78件を登録し、新規原本0件。今回確認できた同日の定期結果監視 [46023401139](https://github.com/haji84/RACE-AI/actions/runs/46023401139) は00:25 JSTに完了し配信0件。設定された5分周期での実行を実測できていない。
- 次の全国運用の試験は、既存タイマーの別run間で `producer → readback → retain` を順に進め、保全済み枠を公式結果更新で採点する。今のDT-R1モードは保護された手動実行に限定されている。既存の権限・秘密・source gateで、別runの独立時刻とT−15を満たす運用を複数日に実測する。後続3件の実採点、再構築保留19件の具体的な失敗分類、証跡artifact期限後の再検証がP6の残工程。

### 日単位の実復元・公式採点を確認（2026-11-28 11:45 JST）

- [保護実行 46099016873](https://github.com/haji84/RACE-AI/actions/runs/46099016873/job/140838176354) が11:45:06 JSTに完了。使用stateは [`0b1fc3f6`](https://github.com/haji84/RACE-AI/commit/0b1fc3f624d70be85ae31321c2dad4cf86e7eee1)。この日付の公式台帳は78件、未取得会場0。初回16件・後続3件の暗号原本をすべて所有者鍵で開き、元の公式入力、462列、凍結された確率を19件すべて再現。残る59枠は公式原本不足31・適格な保全原本なし27・独立時計の締切超過1。[認証済み実レシート](evidence/20261128-nonvideo/registered-day-settlement.json)
- 保存結果10件のうち公式結果3件を認証し、DT-R1原本が重なる2レースで着順PDCAを実行。固定成績は三連単4点0/2・9点2/2、二車単2点1/2。展開資料が揃わない2件はE。保存結果7件は `OFFICIAL_RESULT_REPLAY_FAILED` で保留。精度向上、展開一致、三者対戦の優劣は判定保留。
- この実行は先行jobを待ち、採点job自体は2分22秒。受領時点から日単位の実復元と最初の複数着順照合まで1時間37分17秒。全国運用の見積もりは初回値を表に残し、次の更新は後続3件の実結果、保留7件と取得元の保留19件の原因、複数日における既存タイマーの実測が揃った時点。
- 次の実作業は後続3件に関する公式結果がstateに追加された後の日単位採点。これと並行して、既存公式パーサーの結果再現で保留した7件を固定の安全な検査段階に分け、登録分母と最新改訂を維持して再検証する。5機能とB候補は既存の凍結モデルを対照として、公式IDで時点を追える未使用データと未来レースで検証する。三者対戦はA/B各50%を計算できる真正な両市場の元分布と、同一未来レースの3つの先行原本が必要。#409の映像工程は独立継続。

### 公開画面の可変点数と結果照合（2026-11-28 13:24 JST受領）

- 所有者が今日のDT-R1候補の公開、結果照合、三連単1〜12点の選択を指示。13:17 JSTの78レースのDT-R1計算を、同じ凍結モデル・入力SHAから再現し、全件で元の三連単上位4候補・二車単上位2候補が一致してから可変点数を決めた。出走資料は公式SPの保存資料49件、保存済み公開出走表27件、当日確認した2件。19件の暗号化原本と今回の公開候補はそれぞれの来歴を保持。
- 公開候補の点数は、順位上位のモデル内確率の合計が20%に達する最少点。達しないレースは上限まで候補を出す。締切と選択前に確認できた本命オッズには既存の2・4・9・12点上限を適用。今回の候補にはモデル順位の参考ルールを採用し、信頼度の校正値や全分布は公開しない。候補2〜12点、12点17件。13:31 JSTの選択時点で締切前52件、再計算26件。[公開データ `e81c8366`](https://github.com/haji84/RACE-AI/blob/e81c8366872f5423856d77eba7ceea33c8932835/dt-r1/2026-11-28.json)
- 既存の[公開結果実行 46106083216](https://github.com/haji84/RACE-AI/actions/runs/46106083216) が、11月28日の出走車番が一部欠けたため日全体を保留した。公開DT-R1の事前資料にそろった車番を不足枠だけに利用し、既存の開催・レース番号・2媒体一致の要件で結果を照合する。画面は締切後掲載・再計算・結果待ち・特殊結果を区別し、今回の公開照合を正式な独立精度集計へ加えない。
- 工数は仕掛かり後の観測から記録。受領から最初の公開データ確認は約8分。残る保護CI・Pages配信・既存結果runnerの所要は同じ日の既存実行で数分単位。完成判定は実際のPagesで78件、点数範囲、実結果との一致・不一致、結果待ちを確認した時点。

### 2026年1〜10月の再検証と11月28日の当日照合

- 所有者指定の1月1日〜10月31日を、凍結DT-R1と元学習のソースを使い196.018秒で再計算した。出走表22,482件のうち公開結果資料と車番・着順が一致した22,032件を採点。10月は1,834件、三連単1点219件（11.94%）、4点514件（28.03%）、12点874件（47.66%）、二車単2点701件（38.22%）。10月は既存最終評価の一部。開催当時の締切前公開時刻は未認証。[月別集計・欠損と再現条件](evidence/20261128-jan-oct/RESULTS.md)
- 11月28日の公開画面では、所有者指示に従い、同日で出走車番と2媒体結果を照合できたDT-R1の三連単を、締切前掲載と締切後の掲載・再計算を含めて当日照合として合算する。各レースの時刻区分は表示で確認できる。正式な未来原本の採点は既存のP6の記録で追跡する。

### 開始前の工程見積もり

工数は計画上の幅（短い場合／標準／慎重）。公式結果、将来のレース、資料アクセスの待ち時間を含まない。最初の実用成果は、初回原本の実復元・認証を経た公式結果採点と、78登録を追跡できる集計。

| 残工程 | 担当・依存 | 計画工数と根拠 |
|---|---|---|
| 初回の公式採点 | Codex＋独立レビュー。既存 #412、既存保護runner、保存済み公式結果を使用 | 25／55／100分。既存CIは約2分。ソース再構築、別runnerの成功時刻と一致、保護下の実行を確認。確度中 |
| A/B各50%と三者の未来検証 | Codex。両市場の完全分布、固定3環境、共通資料、原本、独立読戻し、将来の公式結果に依存 | 120／260／480分。既存v2契約と各推論を接続。未確認市場と実行時刻を最初に検査。確度低 |
| 5機能・B候補と公式選手履歴 | Codex。時点を証明できる公式ID履歴と未使用期間に依存 | 120／240／480分。保存重みを使った同条件比較、入力欠損の調査から開始。候補の採用に独立した未来群が必要。確度低 |
| 全国予想・結果改訂・自動PDCA | Codex。初回採点、公式SPの取得／認証不足の切り分け、既存GitHub運用に依存 | 180／360／720分。日付・分割への一般化、証跡保全、確率集計・結果のみのレースを含む分母、再実行と復旧を確認。確度低 |
| 信頼度・オッズ・払戻・採否 | Codex。新規未来群、提示時点のオッズと公式払戻、採用時の既存承認に依存 | 90／180／360分。既存校正と固定点数を維持して新規データで確認。確度低 |
| 映像と6局面 | 既存Mac工程 #409。正規取得できた動画と確認済み選手ID、観測時刻に依存 | 初回のログ・資料照合は15／25／45分。追加取得・継続学習の全所要は確定不可。他の工程の前提にしない |

完了予定日は、公式資料の取得範囲、独立評価期間とrunner実績から更新する。GitHubの実測値と実行IDを工程ごとに追記する。受領前の開発工数、利用トークン、同範囲の手戻りは未計測。

## GOAL・絶対に維持するモデル識別

- 正式名 DT-R1 (Digital Twin Racing Model)、内部ID chatgpt-dt-r1、正本 haji84/RACE-AI、実装ルート research/chatgpt_dt_r1/。名前・モデルの由来・既存学習成果・研究履歴を維持する。開発担当の移管であって、新規モデル作成・ゼロからの作り直し・既存Codexモデルとの合体ではない。
- Codexは本指示以後、DT-R1の実装・特徴設計・学習・予測精度改善・運用・検証の続きを担当する。必要なら新しい学習候補を作るが、同じDT-R1の系譜として旧model SHA・重み・原本を保持し、候補ごとに新しいSHAを記録する。
- 最終比較は (1) 所有者指定の既存A/B各50%統合、(2) Codex独自 keirin-conditional-order-trees-v1、(3) DT-R1 の三者。別々のモデル、学習履歴、特徴/重み、評価契約を維持。他モデルの予測出力や学習済み重みをDT-R1へ流用しない。共通の正規資料、入力基盤、評価・暗号化基盤の再利用は可。
- #404のA=.25/B=.25/研究=.50および#405の学習配分はA/B各50%と異なる。名称で同一視しない。A/B各50%の実装とmanifestを確認し、未実装なら既存A/B分布から正しく再構成して固定する。ランキングだけしかない場合は架空の確率を付けない。必要な分布が存在しない市場はHOLD。
- 開発・学習・改善・実証を継続し、必要な本番採用/権限変更の所有者承認は既存ルールどおり。手順書だけ、コードだけ、CIだけで完成としない。

## 1. 最初に読む正本と再開場所

1. [AGENTS.md](../../AGENTS.md)、[開発受入基準](../../docs/KEIRIN_DEVELOPMENT_ACCEPTANCE_20261125.md)、[詳細仕様](../../docs/KEIRIN_DETAILED_DEVELOPMENT_SPEC_20261125.md)、[共同開発継続](../../docs/KEIRIN_JOINT_FORECAST_CONTINUATION_20261125.md)。
2. [NONVIDEO_CONTINUATION_20261128.md](NONVIDEO_CONTINUATION_20261128.md) が最新の優先順位・初回未来原本・採点実装の説明。[CONTINUATION_20261128.md](CONTINUATION_20261128.md) が完了済みの保存・復元・再学習の正本。[HANDOFF_20261128.md](HANDOFF_20261128.md) が元の仕様と学習成績。古い未達表記は後続証拠で上書きして解釈する。
3. 本書先頭の最新実行と未完工程を照合して再開する。引継ぎ元の [PR #412](https://github.com/haji84/RACE-AI/pull/412) は現在mainに統合済み。引継ぎ文書直前のコードHEADは 9dec502ddd1b1ea9f332ec8ea725aff43b3d6271、当時のmainは c4d4c25ffdb93faf5d9921a2336dc2f05c4b4324。モデル保存・復元を実証した #408・#410 も統合済み。
4. 9dec502ddd1b1ea9f332ec8ea725aff43b3d6271 の最新check-runsは確認時点で成功9、skip12、失敗・実行中なし。contracts [46088128162](https://github.com/haji84/RACE-AI/actions/runs/46088128162)、result-live [46088128167](https://github.com/haji84/RACE-AI/actions/runs/46088128167)、unit job 140802443042。これはコードHEADのCIであり採点実行ではない。文書追加後の最新HEAD・CI・独立レビューを別途確認する。
5. 開始時は git fetch、作業コピーのdirty状態、最新main/PR head、PR差分、Actions、state履歴、公式結果の現在状態を読み、他作業の変更を失わず未完から再開。古いSHAへの強制巻戻しや重複PRはしない。

## 2. 完了済みで再実行不要な実績

- 実DB登録30,713レース、学習20,253、tune2,416、confidence calibration2,350、audit2,186、最終3,508（採点可能3,480）。元資料・SHA・分割は元HANDOFFに記載。最新凍結モデル: model SHA 5e022092a35c0258954090c6f3d0f8fa14f03f22511b28d6aa9183f5a38c381c、公開モデルfile SHA dab8c7f014c41ac18e4fed1ae28ac9b36e994611d1fcf5992f8b06e31a4c618b。462列、固定推論ソースと会場sidecar。元の実学習 [run 46049489264](https://github.com/haji84/RACE-AI/actions/runs/46049489264)。
- 直接学習の24ファイル（7校正を含む）をowner暗号化し既存 state/keirin-encrypted-history commit 410596da678beddcef6f8ca645cdc4e970f2d0fb に永続保存。manifest SHA 497154664f90725024836fbfe7cc84def152ccadb13868ccae0edb7b14c8cc4f。別runner [46076680144](https://github.com/haji84/RACE-AI/actions/runs/46076680144) で12公開/暗号ファイル照合、実owner鍵 [46080603797](https://github.com/haji84/RACE-AI/actions/runs/46080603797) で復元済み。
- B展開候補は公式B先頭を教師として20,041レース学習。初回pilotで最終バック先頭2211/3503=63.12%、共通着順3480。失われていた重みを保全するため1回だけ再fit [46078387927](https://github.com/haji84/RACE-AI/actions/runs/46078387927)、最終期間再採点なし。tune採点2393、直接→B: 3連単1点275→278、2車単1点553→564、Log Loss 4.1797597827→4.1525927148。候補の暗号化2ファイル state b33be58a4b0920003f40fd75157ecbd79272c9ad、manifest SHA 36952b78e652c0c5acb74ca6aeb38f882b3e8bab77121dee6071f50c9f2c8682。別runner [46080045742](https://github.com/haji84/RACE-AI/actions/runs/46080045742) と上記owner復元成功。再学習・復元を進捗稼ぎに繰り返さない。Bは候補であり、本体への自動採用不可。
- Codex独自凍結モデルも上記owner復元成功。model_id keirin-conditional-order-trees-v1、sealed_model SHA ba14eb787dca7d0a6b94af4e322f5a1b85ea9e5e90d4fae84d23ed7bdca87386、tree SHA 17d8fddfbe4f6ba25871c9e869175e5ca5e7475e96ab5f5b6a19e1bf0d7c6。#406/#407は事後評価、未来対戦ではない。DT直接・DT B候補・Codexの3部品復元を正式3モデル対戦と混同しない。
- 最新直接版の過去3,480件: 3連単1/2/4/9/12点=420/675/997/1494/1671、2車単1/2点=854/1321、top3 Log Loss=4.1678686261。初期版3連単1点421を超えていない。
- [46077103288](https://github.com/haji84/RACE-AI/actions/runs/46077103288) の11/23-26後続期間329登録・326共通採点: 初期→5機能版の3連単1点36→40、2点64→70、4点111→109、9点158→156、12点173→171、2車単1点76→79、2点124→125。改善/悪化混在。モデル凍結時刻より前の対象なので本番未来検証ではない。旧最終期間もこの参照済み期間も新候補の独立最終試験には使わない。

## 3. 再開する最初の実作業: 初回未来レースの採点

- [producer 46082459814](https://github.com/haji84/RACE-AI/actions/runs/46082459814) は11/28登録78、17新規暗号予測、38原本不足、23 source確認不足。[reader 46083220254](https://github.com/haji84/RACE-AI/actions/runs/46083220254) は17暗号原本読戻し。server実完了08:36:34 JST。T-15を満たす16候補、1件時間超過。16は原本の完全認証・公式結果採点済みではない。
- 予想17とmanifestの18ファイルはstate commit ad17c6edccaa2dc05497fc99c7c653a08fd37cf2 で実バイト照合済み。保存パス research/chatgpt-dt-r1/future/20261128/5e022092a35c0258954090c6f3d0f8fa14f03f22511b28d6aa9183f5a38c381c/。first-accepted.json外部SHA 093c8d02779a33b46f516d475e3d5549654eadb18c3b62f208c4a865b8cc3c4a、manifest SHA 90b275d6b0fafd1fd69983a7c17e3efe5d4d64ea0f31eb1baa8b1b1703305ba2。既存原本を上書きしない。
- #412には future_retention_gate.py と scripts/keirin_dt_r1_future_settle.py、既存 .github/workflows/keirin-result-live.yml の手動 dt-r1-settle、研究テストとworkflowテストを実装済み。初回batch専用。最新HEADで独立レビューを行い、byte/lineage、owner復号、公式入力再構築、凍結分布一致、結果を開く順序、全対象分母、最新結果改訂、T-15、秘密/ログ、既存テストを点検。欠陥は修正。保護ルール・必要承認を守り通常マージし、既存main限定owner jobを実行する。実際の公式結果がまだなければ待ち/未取得を記録して、別の可能工程に進む。未来レースの時刻を作らない。
- 公式原本未取得/認証不足61件を現行の公式SP取得・独立読戻し経路で分析し、遅れ/取得/認証を別集計。新規shadowは同じday/race/modelの最初の適格原本を保存する。初回batchの再生成で16件を増やしたことにしない。全国最大件数のartifact上限・runner予算に合わせて安全な分割を設計し、全予定分母を維持する。
- 初回単独採点から日付・batch一般化、改訂追跡、既存結果/PDCA/UIへの接続、停止復旧・冪等・別runnerまで進める。単独実証と3モデル実証を分離。

## 4. 秘密兵器5つと残開発順序

5機能の実装はあるが真の効果は未達。既存 abilities.py、agari.py、phases.py、model.py、back_candidate.py を利用する。予想本体の改善を担当移管後も続ける。
- ① 潜在能力: 公式上がり、バンク適性、脚質、ライン位置、対戦相手と走行実績から、現在の着順・得点に表れにくい能力を分離。本人IDに確実に接続できる履歴を優先。
- ② 消耗: 連戦/休養、先行争い、ライン遮蔽、走行条件、風などの代理特徴と最終バック・終盤の失速モデル。実測がない物理量・速度は作らない。
- ③ 相互作用: ライン間競合、番手、強い選手同士の共倒れ、第三ライン浮上、複数展開の条件付き分布を学習。単純な得点順予想に退化させない。
- ④ 敗北逆算: 本命が負ける条件、勝者別の確率、展開別の敗北条件を検証。感度分析を因果と呼ばない。
- ⑤ 新法則発見: 既存66候補/12選択を出発点に、学習/選択/校正/独立監査/未来試験を分離。探索で見つけた特徴が新しい期間で効いたか、除去比較で検証。
- 公式選手ID: 過去DB延べ218,529選手行で公式登録番号なしの監査がある。名前だけの接続禁止。公式資料で本人IDを確認できる過去履歴から既存 official_inputs._history / verifier へ接続し、時点を証明する。履歴や気象の欠損は欠損のまま扱う。
- 初周→打鐘→最終ホーム→最終バック→最終4角→ゴールの6局面。公式Bを先行着手。最終1周タイムは除外、公式上がり（最終バックからゴールの半周）を使用。観測できない局面の正解を捏造しない。
- 映像: 既存Mac PR #409 / launchdで正規取得と学習を逐次追加する。現状新規保存0・学習適格3観測（既存映像398フレーム再解析の報告）。録画許可失効を迂回しない。映像なしの他工程を止めない。映像あり/なしは同一未見対象で別候補比較し、効果が出た版だけ採用候補とする。

## 5. 対戦・成績・完成条件

- P0 既存モデルの恒久保存・独立読戻し・所有者鍵復元: 完了。P1 B候補学習と保存: 完了、未来の効果は未達。P2-P3 実映像と6局面: 独立継続、実証未達。P4 5機能の精度改善: 未達。P5 三者対戦: 未達。P6 初回実採点と同日原本の追加保全: 実証済み、複数日の全国自動完走は未達。P7 信頼度・オッズ・払戻: 未達。P8 自動改善・正式採用: 未達。
- 3モデルの実model/policy/schema/source/runner pinを固定し、同じ事前資料（共通snapshot SHA）と実締切・同一レース・固定点数で独立生成。別々の実予測・暗号保存・独立runner時計を記録。A/Bの既存生成時刻を新モデルへ流用しない。prospective_contest.py / comparison.pyを再利用し、A/B各50% recipeを受け入れられるよう既存v2契約の研究比率必須条件を安全に更新・テスト。対戦3者の出力と重みを独立させる。DTとCodexの依存バージョン差も固定環境で維持。
- 3連単固定1/2/4/9/12、2車単1/2、全対象と共通予想対象、確率Log Loss/Brier、信頼度校正、条件別、日単位の対応比較と不確実性。未予測、結果未取得、中止、返還、同着を別集計。都合のよいレースだけを選ばない。実測のない90%達成、利益を保証しない。
- 変動点数は元HANDOFFの10/20/100倍境界を維持。信頼度は激アツ90%以上、高80以上90未満、中60以上80未満、低60未満。三連単の信頼度評価は最大上位4組を重視し、2車単は上位2組。実際の提示集合と校正の対象を一致させる。証拠不足はHOLD。固定点数を増やしたことや閾値を緩めたことを精度向上としない。検証済み同時点オッズ・公式100円払戻に基づく仮想成績を別集計、購入しない。
- 完成判定: 同一実未来レースの予定→締切15分前まで生成・暗号保存→別runner SHA/時刻照合→公式結果→採点→PDCA/表示を実証し、全国分母と網羅率を記録。候補改善は新期間/未来で検証してから判断。競合の勝敗は公平な三者共通対象の結果が揃うまで保留。正式pin変更は所有者承認・保護レビュー後のみ。

## 6. 継続開発の運用

GitHubを唯一の正本にする。既存main保護、認証・source gate、秘密、RSA/AES暗号化、既存state、既存原本、コストを保持。Cloudflare/Vercel、新規外部保存、新規課金、新しい鍵、権限拡張、無断schedule追加、無断マージ、本番昇格、購入は禁止。未許可の資料取得を迂回しない。

Codexは手元の既存開発環境と認証、共通開発設定を利用できる範囲で、作業を実装・独立レビュー・テスト・実データ検証に分解し進める。競合する書き込みは分離し、同じ実験を重複実行しない。必要な承認や本物の未来結果が不足しているなら、理由を明記し、可能な別工程を実行する。無意味なループや、完了済みの再検査だけで終わらない。

各工程終了・コンテキスト切替前にこの CODEX_HANDOFF.md の先頭へ最新作業記録を追記するか、同じディレクトリの継続証拠へリンクを追加: latest HEAD/PR, 変更ファイル, run/job/artifact/state SHA, 実データ件数・成績, 完了/未達/障害, 次に実行する具体的な未完タスク。元の証拠は消さない。次セッションはGitHubから再開。文書作成のみを実行済み開発と数えない。

受領前の採点・学習実績と、受領後のCodexによる採点・保全・運用の作業記録は上記を参照する。

### 2026-11-29 09:20:47 JSTの開発計測

- 開始から17時間12分47秒。主担当と子エージェント8件の記録済み小計は1,066,065,890トークン。主担当862,252,166、子エージェント203,813,724。合計の内訳はキャッシュ済み入力1,053,244,800、未キャッシュ入力10,912,780、出力1,908,310。追加の所有者指示はAGENTS.mdの改訂4件。全要求の受入とその時点での累計は未確定。
- 前回以降に確認できた修正・再作業は3件。独立レビューによるライン表記の受理条件の絞り込み、ローカル計測の一時ディレクトリ設定の修正、PR作成前のコミット作成者情報の修正。初回の保護観測は9分15秒で保存0件となり、公式ページの更新を確認して対象を固定した再観測を行った。再観測は既存の同時実行制御で追加予想の完了を5分48秒待機した。採点待ちの間は実学習を進めた。[初回の観測](https://github.com/haji84/RACE-AI/actions/runs/46203825537) · [再観測](https://github.com/haji84/RACE-AI/actions/runs/46205140492)

### 2026-11-29 10:57 JSTの開発計測

- 開始から18時間49分。主担当と子エージェント8件の記録済み小計は1,134,836,958トークン。主担当925,338,083、子エージェント209,498,875。内訳はキャッシュ済み入力1,121,188,864、未キャッシュ入力11,611,401、出力2,036,693。追加の所有者指示はAGENTS.mdの改訂4件。全要求の受入とその時点の累計は未確定。
- 再現差の調査開始後の修正・再作業は3件。テスト入口を既存の `unittest` に修正、暗号読込みを渡す試験用関数の引数を修正、暗号索引の結果改訂配列の読戻しを修正。前回の保護採点で15分の実行上限まで6秒だったため、今回の採点を待つ間に [#481](https://github.com/haji84/RACE-AI/pull/481) の効果と認証維持を対象試験で確認した。

### 2026-11-29 14:50:37 JSTの開発計測

- GOAL開始から22時間42分37秒で、この並び順候補の最初の未来実レースを両モデルで採点した。固定時点の主担当・子エージェント8件の記録済み小計は1,334,297,487トークン。主担当1,081,079,740、子エージェント253,217,747。内訳はキャッシュ済み入力1,317,316,608、未キャッシュ入力14,563,310、出力2,417,569。追加の所有者指示はAGENTS.md改訂4件。全条件の受入所要時間と累計は未確定。
- 公式着順の観測は14:38:17 JSTで、先に原本7件を完全再現した。最初の対象だけに絞った公式結果監視で入力を保全し、保護採点の実行時間6分45秒で共通1件を採点した。追加対象3件の保全を並行し、待機と実行時間を区別して記録した。 [最初の公式着順](evidence/20261128-engine-history-followup/nov29-order-only-first-official-result-readback.json) · [保護採点の固定集計](evidence/20261128-engine-history-followup/nov29-order-only-first-live-score.json)

### 2026-11-29 13:40:49 JSTの開発計測

- 開始から21時間32分49秒。主担当と子エージェント8件の記録済み小計は1,294,338,366トークン。主担当1,041,120,619、子エージェント253,217,747。内訳はキャッシュ済み入力1,277,466,368、未キャッシュ入力14,510,135、出力2,361,863。所有者の追加指示はAGENTS.mdの改訂4件。全受入の所要時間と累計は未確定。
- 並び順候補を同条件の実データで学習・採点した所要時間は31.147秒。前向き保全の検証では、専用の実行状態、暗号アップロード先の列挙検査、採点の結果読取り順、少数集計における非公開確率の扱い、CIへの採点試験追加を修正した。前向き生成の最早締切に向けて、保全の審査と公表後の採点コードを並行に進めた。 [学習の固定集計](evidence/20261128-engine-history-followup/line-order-only-aggregate.json) · [前向き保全 #491](https://github.com/haji84/RACE-AI/pull/491) · [前向き採点 #492](https://github.com/haji84/RACE-AI/pull/492)

### 2026-11-29 12:46:25 JSTの開発計測

- 開始から20時間38分25秒。主担当と子エージェント8件の記録済み小計は1,234,919,376トークン。主担当1,001,640,833、子エージェント233,278,543。内訳はキャッシュ済み入力1,219,511,552、未キャッシュ入力13,172,413、出力2,235,411。所有者の追加指示はAGENTS.mdの改訂4件。受入完了時の所要時間と累計は未確定。
- この区間で確認した修正は、鍵再利用の検査で一時ディレクトリを既存の実パス条件に合わせたことと、公式アクセス予約のディレクトリ一覧を配列として読み戻したこと。履歴充足度による混合の実学習と評価は114.068秒。公式着順の取得ジョブは15分上限で中断し、着順3件の保存と原本の保持を別に検証した。 [履歴混合の実験](evidence/20261128-engine-history-followup/history-support-mix-aggregate.json) · [中断後の保存照合](evidence/20261128-engine-history-followup/nov29-thirteen-official-result-readback.json)

### 2026-11-29 11:50 JSTの開発計測

- 開始から19時間42分。主担当と子エージェント8件の記録済み小計は1,177,066,607トークン。主担当956,806,660、子エージェント220,259,947。内訳はキャッシュ済み入力1,162,466,688、未キャッシュ入力12,473,398、出力2,126,521。追加の所有者指示はAGENTS.mdの改訂4件。全要求の受入とその時点での累計は未確定。
- 確認できた追加の再作業は2件。診断テストの配置の修正と、3着の監査集計を読む階層の修正。後続公式取得の着順ジョブは12分50秒、公式6件を照合した保護採点は14分30秒。1回の追加取得から採点まではこの実測とCIを合わせて30分程度が計画値。承認済みの取得間隔と公式公表待ちは別にかかる。[後続公式取得](https://github.com/haji84/RACE-AI/actions/runs/46215556103) · [公式6件の採点](https://github.com/haji84/RACE-AI/actions/runs/46213829846)
- 条件付き2着補正は実レース6,857件で74.009秒、6月・7月の三連単1点の継続条件を満たさず終了。公式資料は定期取得で51/54枠を確認し、共通46枠の締切前原本を保存済み。最初の共通公式結果1件の暗号文を読み戻した。少点数改善の独立再現、正式三者対戦、全国運用の受入は進行中。[実学習の成績](evidence/20261128-engine-history-followup/second-residual-aggregate.json) · [公式資料の固定証跡](evidence/20261128-engine-history-followup/nov29-official-source-51-readback.json)

### 2026-11-29 07:44:30 JSTの開発計測

- ネイティブGOALの記録開始は11月28日16:08 JST。ここまでの経過は15時間36分30秒。全要求の受入は進行中で、完了までの実測時間は確定後に記録する。
- 主担当と子エージェント7件の既存セッションログを、GOAL作成時点から計測時点まで集計した。累積カウンタの差は主担当774,180,854、子エージェント計195,679,698、合計969,860,552トークン。合計の内訳はキャッシュ済み入力958,395,008、未キャッシュ入力9,727,395、出力1,738,149。計測時点までに記録された値の小計。
- 追加の所有者指示は4件。いずれも現行GOALの開始後に受領したAGENTS.mdの改訂。内部の継続通知と作業環境通知は別種のイベントとして確認した。
- 実装・検証の手戻りで原因と修正が確認できた小計は3件。保護採点の時刻型、候補学習の出力領域の初期化、単騎判定で意味が変わった既存テストの各修正。実行のやり直しの確認済み小計は4件。共通原本の復元が15分枠に達した3実行は、取得の一括化と認証済み履歴の再利用で改善した。最終バック観測の1実行は、同じGitHub同時実行グループで開始前に取り消され、既存実行の終端を確認して再実行した。全工程の手戻り総数は未集計。[復元上限の記録](https://github.com/haji84/RACE-AI/actions/runs/46182490418) · [待機枠の取消](https://github.com/haji84/RACE-AI/actions/runs/46191172981)
- 実測した品質・性能・精度は、1着補正の実レース6,857件の学習67.291秒、未使用公式21件の両1点成績の同数、11月28日共通8件の保護採点9分06秒、11月29日の共通先行36枠の原本保持。三連単1点の改善、未来レースでの改善再現、正式な三者対戦、全国運用の受入は未達。[実データの学習と評価](evidence/20261128-engine-history-followup/RESULTS.md) · [同資料の締切前原本](evidence/20261128-engine-history-followup/nov29-36-same-source-first-originals.json)
