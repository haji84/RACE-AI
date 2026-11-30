# DT-R1とGORIONEの公式比較

2026年12月1日から、従来版DT-R1と改善を続けるGORIONEを正式な比較対象とする。A・Bも公開画面に表示する。採点はJSTの日付と固定したモデル版に結び付ける。

| 表示名 | 初期の固定モデルSHA | 学習・運用 |
| --- | --- | --- |
| DT-R1 | 5e022092a35c0258954090c6f3d0f8fa14f03f22511b28d6aa9183f5a38c381c | 従来の462特徴版 |
| GORIONE | 3b44ca6740b3f4656a2a6052569927150abe6c1f19311ae4c180a8e42712639d | 並び1,333件を補完した2026年11月30日の再学習版。今後の候補もモデル版と発効日を控えて比較する |

初期版は過去の同一3,503レースで、三連単1点がDT-R1 425件、GORIONE 410件だった。改善の判定は、12月1日以降に両モデルの原本を締切前に固定できた同じレースで行う。事後再現の数字は日々の実績に加算しない。 [固定検証](https://github.com/haji84/RACE-AI/blob/178f88bab433ce728c9116271f6aba6e5aea982f/docs/evidence/keirin-rolling-study-20261129/line-retrain-study-20261130.json)

## 日付別の保持と採点

既存の公式取得で作成した出走表とDT-R1の凍結原本を使う。同じ出走表、同じ462特徴、同じレースでGORIONEを計算する。GORIONEの重みは固定ファイルSHAを検証したうえで、既存の所有者RSAで保護した暗号文から読む。

1. 公式台帳と出走表の取得後、既存の `dt-r1-official-blind-day` 実行を完了させる。
2. 保護された `keirin-result-live.yml` の `gorione-freeze` に同じ日付と `dt_r1_blind_base_run` を渡す。
3. 別実行の `gorione-readback` に同じ基準実行IDと `dt_r1_producer_run` を渡す。GitHubの時刻、元予想のSHA、同じ入力での予想再現を確認する。
4. `gorione-publish` には `dt_r1_readback_run` も渡す。締切前の独立確認が揃ったレースの三連単と二車単だけを、既存の公開ブランチの `gorione/<JST日付>.json` に追記する。DT-R1も同じレースの買い目を併載する。
5. 結果が届いた後、同じ3実行IDで `gorione-score` を実行する。判定に使った結果版とモデル版を保存する。サイトの当日結果欄から、照合済みの分母、三連単1点と掲載点の結果を確認できる。

サイトの定期読込みは既存GitHubの公開予想・結果を参照する。[公開サイト](https://keirin-20261119-race-note.chankuma.chatgpt.site/#results)

## 映像からの改善

既存のMac再生ワーカーで新しい開催日を優先する。同じ日の処理順、失敗時の扱いと既存の履歴を維持する。認証済みの車番・局面から選手の直近の変化を追加する場合、予想日より前の観測だけを対象とし、新旧モデルの比較区間を分ける。 [最新優先の実装](https://github.com/haji84/RACE-AI/commit/92dfc6f15bb90ef3ce5c807610c4c9417068e781)
