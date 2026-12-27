# Guardian Dome — Real-Time Monitoring (Python + Prometheus + Grafana)

Stack monitoring real-time (scrape setiap **5 detik**) untuk memantau **trafik masuk** (`RPS`, `RPM`, subdomain, status code, human vs bot vs blocked vs maintenance 503), **serangan WAF**, **pengunjung unik 1-Device**, **uptime & SSL**, serta **kesehatan server cPanel & MySQL** di seluruh ekosistem `*.ilmuna.my.id`.

## Arsitektur

```
*.ilmuna.my.id (Guardian Dome WAF — counter trafik real-time traffic_counters.json)
        ↓
Guardian Control /api/metrics.php  (Token Auth: GC_METRICS_TOKEN)
        ↓ (scrape tiap 5 dtk)
guardian_exporter.py  (+ Active HTTP/TLS Probe tiap 15 dtk)
        ↓ /metrics (Prometheus 0.0.4)
Prometheus (:9090)  +  alert_rules.yml
        ↓
Grafana (:3000)  — Dashboard "Guardian Dome — Real-Time Traffic & SEC-OPS" (auto-refresh 5s)
```

## Persiapan di Server cPanel (Wajib 1x)

1. Tarik update **Guardian Control** via `deploy.php`:
   `https://guardian-dome.ilmuna.my.id/deploy.php?secret=guardian_control_deploy_2026`
2. Upload versi terbaru `guardian-dome-waf.php` dan `guardian-dome-purger.php` ke `/home/uofruaju/guardian-dome/` agar penghitung trafik masuk real-time (`traffic_counters.json`) aktif.
3. (Disarankan) Tambahkan `metrics_token` acak panjang ke `config.local.php` di server produksi:
   ```php
   'metrics_token' => 'TOKEN_ACAK_PANJANG_ANDA',
   ```
   *(Jika belum diisi, default menggunakan `cron_secret` di `config.local.php`.)*

## Cara 1 — Docker Compose (Paling Cepat: 1 Perintah)

```bash
cd monitoring
cp .env.example .env
# Edit .env dan isi GC_METRICS_TOKEN

docker compose up -d
```

Buka di browser:
- **Grafana Dashboard (Auto-Provisioned)**: `http://localhost:3000` (login: `admin` / `GuardianGrafana2026!`)
- **Prometheus**: `http://localhost:9090`
- **Python Exporter**: `http://localhost:9108/metrics` | `/live` | `/health`

## Cara 2 — Tanpa Docker (Windows / Linux)

`guardian_exporter.py` ditulis **100% murni Python stdlib** (tidak wajib `pip install` apa pun!).

```powershell
# Di Windows PowerShell:
cd "C:\laragon\www\guardian control\monitoring"
.\run-local.ps1
```

Atau uji 1 kali scrape langsung di terminal:

```bash
python guardian_exporter.py --selftest
```

Lalu arahkan Prometheus lokal/VPS Anda ke `localhost:9108` menggunakan `prometheus.yml` (ubah `guardian-exporter:9108` menjadi `localhost:9108`) dan import file `grafana/dashboards/guardian-dome-realtime.json` ke Grafana.

## Daftar Alert Bawaan (`alert_rules.yml`)
- **GuardianWebsiteDown**: Website down > 30 detik.
- **GuardianTrafficSpike**: Trafik masuk > 25 RPS atau > 1200 RPM (indikasi flood/DDoS).
- **GuardianWafAttackSpike**: ≥ 10 insiden WAF diblokir dalam 1 menit.
- **GuardianSslExpiringSoon**: Sisa SSL < 14 hari.
- **GuardianServerRamHigh**: RAM > 85%.
- **GuardianFimAlert**: File kritis berubah/hilang (SHA-256).
- **GuardianExporterApiDisconnected**: Koneksi exporter ke `/api/metrics.php` terputus.
