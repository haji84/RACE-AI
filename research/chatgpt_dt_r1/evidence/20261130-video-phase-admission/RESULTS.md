# WINTICKETリプレイの局面データ受入状況

11月30日12:23 JST、Macで稼働している承認済みリプレイ解析の保存記録を監査した。稼働モジュールのバイト列はDraft PR #409の固定コミット `af50c65e89394fd9eb486f6f9c9cdd5a74c71101` と一致した。レース単位の記録298件のうち293件で再生時刻に対応する明るさ・画像変化の数値を確認し、5件は再生できなかった。位置追跡の候補は既存の武雄1件。独立確認済みの局面ラベルを学習に使える新規記録は0件。 [取得コード](https://github.com/haji84/RACE-AI/blob/af50c65e89394fd9eb486f6f9c9cdd5a74c71101/scripts/keirin_video_replay_analysis.py) · [実機の固定集計](local-replay-audit.json)

現在の承認範囲で残る数値は再生確認に使える。初周・打鐘・最終ホーム・最終4コーナーの位置を学習するには、局面時刻と全出走者の対応を独立確認した観測が必要。次の照合では同じ局面の位置を別に確認できる資料を対象にする。保存済みの公式最終バックとゴールの研究は進行中。 [既存の映像研究記録](https://github.com/haji84/RACE-AI/blob/af50c65e89394fd9eb486f6f9c9cdd5a74c71101/docs/evidence/keirin-rolling-study-20261129/dt-r1-winticket-replay-receipt.json)
