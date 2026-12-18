# 日本国内IPリレー（WINTICKET / netkeirin / オッズパーク対応）

GitHub Actions の標準ランナーは米国IPのため、WINTICKET（403）・netkeirin（503）・オッズパーク（403）から弾かれます。
以下のどちらかを設定するだけで、**WINTICKET からのライン予想・選手コメント・結果照合・全出走表フォールバック**が自動で有効になります。

---

## 方法A（おすすめ・PC電源不要・無料枠）：Google Cloud Run（東京 `asia-northeast1`）

1. Google Cloud の Cloud Shell（ブラウザ右上 `>_` ボタン）で以下を実行（1分）：
```bash
git clone --depth 1 https://github.com/haji84/RACE-AI.git
cd RACE-AI/scripts/jp_relay
SECRET=$(openssl rand -hex 24)
echo "JP_RELAY_SECRET=$SECRET"
gcloud run deploy keirin-jp-relay \
  --source . \
  --region asia-northeast1 \
  --allow-unauthenticated \
  --set-env-vars "JP_RELAY_SECRET=$SECRET" \
  --memory 128Mi --cpu 1 --max-instances 2
```
2. 表示された `Service URL`（例: `https://keirin-jp-relay-xxxx-an.a.run.app`）と `JP_RELAY_SECRET` を、GitHub リポジトリの
   **Settings → Secrets and variables → Actions → New repository secret** に登録：
   - `JP_RELAY_URL` = 上記の `Service URL`
   - `JP_RELAY_SECRET` = 上記の `$SECRET`
3. 登録後、次の自動更新（または手動実行）から **WINTICKET + netkeirin + オッズパーク** がすべて東京IP経由で自動有効化されます。

---

## 方法B（クラウド登録不要）：ご自宅のPC/Macで Self-Hosted Runner を使う

1. GitHub リポジトリの **Settings → Actions → Runners → New self-hosted runner** の手順を実行し、ラベルに `jp` を付与。
2. ワークフロー（`.github/workflows/keirin-v36-site-daily.yml`）の `runs-on` を `[self-hosted, jp]` に切り替えるだけで、`JP_RELAY_URL` なしで WINTICKET に直接接続できます。
