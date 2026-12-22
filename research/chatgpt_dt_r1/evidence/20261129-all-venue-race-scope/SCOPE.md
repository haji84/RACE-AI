# 2024〜2025年の全会場・全レース収集範囲

対象期間は**2024年1月1日〜2025年12月31日（日本時間、両日を含む）**。KEIRIN.JPの会場コード・名称と照合した全43会場を対象とする。グレード、クラス、男女、車立て、時間帯、観測の有無で対象を絞らない。欠車・中止・結果未確認も履歴に残す。 [KEIRIN.JPの会場一覧](https://www.keirin.jp/sp/jyolist)

| 対象 | 確認した範囲 |
| --- | --- |
| 従来の競輪 | 42会場の開催台帳55,241件。2024年27,783件、2025年27,458件 |
| 千葉の250競走（PIST6） | 84節・168日。2024年96日、2025年72日。標準編成に基づく2,016レース枠 |

従来の競輪は、両年731日の日別台帳と55,241件のレースIDが一致した。13件は中止を確認。7,277件は位置や動きの一部を確認済みで、47,951件は動きが未観測。収集対象には確定着順未確認分も保持する。 [過去の選手別照合](../20261129-rider-move-outcome/RESULTS.md)・[川崎の追加観測と中止訂正](../20261129-kawasaki-public-replay/RESULTS.md)

千葉は公式カレンダー24か月を照合し、開催ID 186〜269の84節を日付単位で登録。千葉市の12R編成に沿って各開催日の全枠を起票した。2024年9月4日と2025年9月28日は公開結果欄の各12Rを確認。2,016は予定枠で、各日の実施レース数と中止・欠車は個別照合待ち。2025年10〜12月は千葉市の休止期間に該当する。 [PIST6公式カレンダー](https://chiba.pist6.com/schedule)・[千葉市の編成資料](https://www.city.chiba.jp/keizainosei/keizai/koeijigyo/documents/r7-monitoring.pdf)・[結果欄](https://keirin.netkeiba.com/pist6/payback_list/)・[休止発表](https://www.city.chiba.jp/sogoseisaku/shichokoshitsu/hisho/hodo/documents/250826-2.pdf)

## 収集に使う記録

[会場別の集計](aggregate.json)で年別の対象と未観測を確認できる。[暗号化した全件一覧](all-venue-scope.sealed.json)には開催日・場・レース番号で結んだ対象行、確認済みの状態、追加資料の参照先を保存した。所有者の鍵で復号し、archive_b64 をBase64でデコードしてxzを展開するとUTF-8のJSONになる。

全編映像は提供元の受け取り経路待ち。千葉の映像は施行者側の提供経路で照合する。JCIの申請窓口の案内は千葉市を除く。 [JCIの取扱範囲](https://www.jc-infinity.co.jp/others/detail/20240531135713.html)
