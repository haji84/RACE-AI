# 2026年12月1日のDT-R1出走資料

00:44 JST、既存の公式取得ワークフローが開催表の最初のGETをHTTP 200で受理した。表示月が12月と一致せず、公式台帳と公式出走原本は各0件。00:44:56 JSTに公開参照の当日分もGitHub未保存だった。初回取得と、取得・照合の数を保った診断版の2実行を確認した。 [初回取得](official-source-readback.json) · [月不一致の固定集計](official-calendar-month-hold-readback.json) · [00:44の取得実行](https://github.com/haji84/RACE-AI/actions/runs/46452961245)

公開開催一覧では、玉野・奈良・小田原・四日市・豊橋・岐阜・広島・熊本・立川の9会場を確認した。開催一覧のリンク先の結果は開かなかった。公式台帳がないためDT-R1の当日予想は0件。月を指定する通信は現行の公式取得の許可条件に含まれない。通常の公式取得が12月の開催表を取得し、公式出走原本を固定した時点で対象を照合する。 [12月1日の公開開催一覧](https://keirin.kdreams.jp/kaisai/2026/12/01/) · [公式取得の許可条件](https://github.com/haji84/RACE-AI/blob/1e617fcf7bbf0c6a62afdc77a54605c85ce94956/docs/KEIRIN_OFFICIAL_SOURCE_CONTINUATION_20261121.md#許可する既存経路)

01:02:55 JSTの通常取得でも開催表の表示月不一致を確認した。公式開催表の1件の要求はHTTP 200、拒否なし。公式台帳・公式出走原本は各0件。01:03:32 JSTのGitHub公開参照は未保存。次は通常の取得が12月の公式台帳を保存した時点で再開する。 [01:02の取得実行](https://github.com/haji84/RACE-AI/actions/runs/46456861823) · [受領集計](official-calendar-month-hold-0100-readback.json)

01:10 JST、公式取得ワークフローが有効で、mainの定期設定が10分間隔であることをGitHubで照合した。実行履歴で最新の定期イベントは前日21:23 JSTで、公式取得ジョブは21:24 JSTに完了。当日の01:02 JSTの月不一致は既存の手動実行で確認した。次に実際に作られる定期取得の実行IDと、保存された当日台帳を確認する。 [定期実行の照合](official-capture-schedule-readback.json) · [最新定期実行](https://github.com/haji84/RACE-AI/actions/runs/46418099660)

01:48 JST、日付変更後の定期起動が記録されていなかったため、既存の公式取得を同じ権限で1回実行した。開催表1要求はHTTP 200、拒否なし。表示月不一致を再確認し、12月1日の公式台帳と出走原本は各0件だった。01:49:50 JSTのGitHub読戻しでも当日台帳・公開参照は未保存。次の通常取得で当日の公式出走原本が固定された枠から結果非参照予想に進む。 [取得実行](https://github.com/haji84/RACE-AI/actions/runs/46465605319) · [固定受領集計](official-calendar-month-hold-0148-readback.json)
