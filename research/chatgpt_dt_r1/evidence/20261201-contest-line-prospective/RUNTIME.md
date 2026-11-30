# 競り比較の保護環境での読戻し

12月1日08:21 JSTに、main `9b343d3b8e0973149d073f4446ffebffc0a3c564` の保護実行が、サイト生成 `46515175482@1` の初回83原本をすべて復号して照合した。原本の追加コミット `662251b728b78191ea084f96c688fd7d04399f8e` と暗号文集合SHA `b640417e892947e31d7f18d7fcc6442f5c0ffd05f2c0381dfbc8fff512e0fe93` は先の読戻し記録と一致した。競りの印がある原本0件、保存された比較候補0件、結果の読取り0件。修正後の経路が、通常原本しかない実データを採点対象へ混ぜずに完了することを確認した。 [実行](https://github.com/haji84/RACE-AI/actions/runs/46535523201) · [固定受領集計](dec01-actual-original-readback.json)

受領集計SHA-256は `ac39b8fa2c78a9213ae9909a8944bee482ef5d201cf3ad4e204bfe7a79ea8fc3`。別の保存出走資料では、適格な42件の三連単9,726組と二車単1,848組の確率が旧比較と完全に一致した。次回は最初に実際の競りを明示した出走表から、比較候補の締切前保全と独立読戻しを行い、公式結果が届いた後に固定点数で比較する。 [実出走資料での計算一致](INPUT_PARITY.md) · [保護された比較手順](https://github.com/haji84/RACE-AI/blob/9b343d3b8e0973149d073f4446ffebffc0a3c564/research/chatgpt_dt_r1/evidence/20261201-contest-line-prospective/PROTOCOL.md)
