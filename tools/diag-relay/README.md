# nx2ohos Diagnostic Relay (Opt-In P2)

Optional lightweight Cloudflare Worker + R2 relay that implements the exact same `POST /report` / `GET /report/D-XXXX` API as `nx2ohos/nxnative/dm/tools/pack_server.py`.

## Privacy & Design
- **Strictly opt-in & user-initiated**: The HarmonyOS app never auto-uploads anything in the background. Users must configure the relay URL in **设置 → 诊断与反馈** and explicitly tap **上传获取诊断码**.
- **Saves are opt-in**: Players can uncheck **附带存档** in `ReportSheet` before uploading.
- **24 MB hard cap** and recommended **14-day R2 object lifecycle expiration**.

## Deploy
```bash
wrangler r2 bucket create nx2ohos-diag-reports
# Configure a 14-day lifecycle expiry rule on the bucket in Cloudflare Dashboard.
wrangler secret put ADMIN_TOKEN   # enables authenticated GET /reports listing
wrangler deploy
```

> **China mainland reachability**: bind a custom domain (Cloudflare Proxied CNAME) to the Worker instead of using `*.workers.dev`, and set that HTTPS URL in the app under **设置 → 诊断与反馈**.

## List & Fetch Reports on PC
```powershell
# List uploaded reports (requires ADMIN_TOKEN):
curl -H "Authorization: Bearer <ADMIN_TOKEN>" https://<your-domain>/reports

# Fetch & inspect a single report:
$env:PYTHONUTF8 = '1'
python scripts\nxreport.py fetch D-A7K2 --relay https://<your-domain>
python scripts\nxreport.py show .tmp\reports\D-A7K2.nxreport.zip
python scripts\nxreport.py symbols .tmp\reports\D-A7K2.nxreport.zip
```
