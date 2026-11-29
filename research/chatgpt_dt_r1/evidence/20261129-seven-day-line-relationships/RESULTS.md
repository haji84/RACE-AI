# 直前7日の役割・ライン連携特徴を加えた比較

Draft #485の選手×役割、同ライン組、有向の隣接組を表す7特徴を、対象日より前の7 JST日だけで集計した。固定106特徴候補と同じ2025年10〜12月の6,536レースを学習し、新しい113特徴候補を1つ凍結した。基礎106列とライン内の相互作用入力は両方式で一致した。掲載役割のテキスト特徴を欠損にし、掲載順と既存の資料受理条件を共通で使った。 [事前登録](https://github.com/haji84/RACE-AI/issues/67#issuecomment-7244060730) · [元の特徴定義](https://github.com/haji84/RACE-AI/blob/c3b2e80d0a72ad58a6c2371846d8a671ed796e5b/research/chatgpt_dt_r1/rider_line_history.py)

5月の開発資料は登録2,312件、着順保留20件、共通2,292件。両方式の予測入力から対象日の着順を除いた。判定条件は三連単1点増加、二車単1点非悪化、三連単Log Loss非悪化として、評価前に固定した。追加7特徴の履歴照合にはアーカイブの氏名・期別・府県ハッシュを使用した。公式登録番号・公式公表時刻での前向き検証は未実施。 [固定集計](aggregate.json)

| 指標 | 固定106特徴 | 直前7日の113特徴 |
| --- | ---: | ---: |
| 三連単1点 | 268 | 269 |
| 二車単1点 | 522 | 522 |
| 三連単2点 | 433 | 424 |
| 三連単4点 | 637 | 630 |
| 二車単2点 | 843 | 838 |
| 三連単 Log Loss | 4.201534 | 4.201682 |

三連単1点の差は+0.044ポイント、JST日単位の探索的95%区間は−0.308〜+0.432ポイント。三連単Log Lossが+0.000148悪化したため、事前条件を満たさず、この候補の次段の採用検証は終了した。

別に固定重みで再採点し、6,536件の学習入力指紋、5月に共通する2,292件、全的中件数を照合した。確率指標と日単位の差・区間は絶対差1×10⁻¹²以内で一致した。 [独立再採点](independent-recheck.json)

5月の16,296選手行のうち、役割別の履歴が8,244行、同ラインで組んだ履歴が2,642行、同じ前後順で隣接した履歴が1,831行にあった。レース単位では各1,937件、901件、686件。学習は5.119秒、準備から集計まで33.219秒。研究重みは既存の所有者公開鍵で暗号化し、外包と暗号文SHAを確認した。所有者鍵での復号は未実施。 [暗号モデル](seven-day-role-model.sealed.json) · [暗号文の照合](model-seal-readback.json)

## 再計算

実行版 `c5faf597822cc6022d25ce682017e35acdf1bad0`、固定アーカイブ `keirin.db` SHA-256 `1bdad22b9744c9c5563f7bb1af31875170a3e6b7f4b0dd73fba8f98d645d8fc4`。元の2モジュールも既存Draftの固定版から取り出し、実行時にSHAを照合する。 `$archive` は当該データベースの絶対パス。 [実行コード](run_trial.py)

```sh
work=$(mktemp -d)
cp research/chatgpt_dt_r1/evidence/20261129-seven-day-line-relationships/run_trial.py "$work/trial.py"
draft=c3b2e80d0a72ad58a6c2371846d8a671ed796e5b
for module in rider_line_history netkeirin_archive_lineup; do
  git show "$draft:research/chatgpt_dt_r1/$module.py" > "$work/$module.py"
done
PYTHONPATH="$PWD" OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 \
  python "$work/trial.py" "$archive"
```
