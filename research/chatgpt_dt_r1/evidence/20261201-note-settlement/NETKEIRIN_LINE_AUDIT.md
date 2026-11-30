# DT-R1のNetkeirin並び資料監査

## 保存済み資料で確認した範囲

| 保存資料 | 件数 | 確認できた範囲 |
| --- | ---: | --- |
| Netkeirinの過去レース出走ページ | 2 | 両方のcanonicalが開催日・会場・レース番号を含む対象IDに一致。9車と7車の出走表に対し、それぞれ3組の並びが全車番と重複なく一致した。 |
| 11月28日のKdreams保存出走表 | 7 | 7件ともKdreamsの並びは未取得扱い。同じレースのNetkeirin原本と組にできた件数は0。 |
| 両方の取得時刻と出走車番を締切前の同一Note原本で確認できた実レース | 0 | Netkeirinの2件は開催後に保存されたため、ページ構造の確認に限った。 |

Netkeirin原本のSHA-256は `52cb4dc71c57d77a4f43676d13395038f57c79af4409ce72d4e9a39316360bc0` と `e9effa42c00820e503478cfcecb83585b5399b23a5b98c6e7a24c2b360db1a28`。両方のSHAを昇順に並べ改行でつないだ文字列のSHA-256は `f53ca32ebf41284509b8aed661753463e50eb28ef22e8d065f2fb8bc1c20d5bb`。Kdreams 7件の取得受領情報を含むファイルのSHA-256は `d02a2dc6951c64d82d158d7c66600f9cf2992dfbba3d110fede591f8bdd34389`。

## 独立監査の再現条件

同じ読戻し済みのNoteに結び付く私有の取得ディレクトリ、復元済みNote、そのGit索引エントリーと固定コミットを使用する。CLIには事前に検証済みの資料を渡す。

```sh
python -m scripts.keirin_dt_r1_note_forecast \
  --private-root <capture-directory> \
  --verified-note <note-json> \
  --verified-entry <index-entry-json> \
  --source-note-commit <commit-sha>
```

受領情報のSHA、ファイルの長さとSHA、同じ暗号化Noteに収録された私有アーカイブ内のファイルを照合する。Kdreamsで明示された締切より前に、同じ開催日の両出走表が取得されていることを確認する。Netkeirinは明示された並び欄の車番と区切りだけを読み、両出走表の出場車番と選手名の一致を私有メモリで確認する。Kdreamsの競り、並びの不一致とガールズは補完候補から外れる。出力は件数と照合先の識別子に限り、Noteの正当性は `source_note_trust=CALLER_VERIFIED` として呼び出し前の検証を明示する。

実データでの判断には、既存承認済みの取得で両資料を保存したNoteと、独立に確認できる取得受領情報が必要。一致した件数を数えてから、別の評価工程で予想性能への寄与を測る。今回の調査で提供元への通信、着順・払戻の取得、予想生成・公開、保存済み原本の更新は発生していない。
