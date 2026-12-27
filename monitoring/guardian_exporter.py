#!/usr/bin/env python3
"""
==============================================================================
GUARDIAN DOME — REAL-TIME PYTHON PROMETHEUS EXPORTER & TRAFFIC MONITOR
==============================================================================
Berjalan real-time (100% Python stdlib — tidak wajib install package eksternal!)
dan mengekspor metrik ke Prometheus + Grafana melalui endpoint:
  - GET /metrics  (Prometheus Text Exposition Format 0.0.4)
  - GET /health   (Status health exporter)
  - GET /live     (Snapshot JSON real-time trafik & ancaman terbaru)

Fitur:
  1. Menarik telemetri real-time dari Guardian Control (`/api/metrics.php`):
     - Trafik masuk live (RPS 10s, RPM 60s, per subdomain, HTTP method, status
       code, traffic class: human/bot/blocked/maintenance, bytes in)
     - Pengunjung unik 1-Device (hari ini, pageviews, online 5m, per device)
     - Keamanan WAF (active bans, incidents total/24h/5m/1m, kategori serangan,
       AI scraper blocked, fake bot, verified SEO FCrDNS, status policy)
     - Kesehatan Server cPanel (RAM, Swap, CPU load 1m/5m/15m, Disk, OPcache,
       MySQL threads/slow queries/size per DB, Error Log aktif, FIM alerts)
     - Status Mode Maintenance per subdomain
  2. Live Active HTTP/TLS Prober paralel ke seluruh *.ilmuna.my.id:
     - Status HTTP, TTFB (ms), Total Latency (ms), Uptime (1/0), Sisa Hari SSL,
       dan jumlah Security Headers (HSTS/CSP/XFO/XCTO/RP)
  3. Zero External Dependency (murni Python 3.8+ stdlib; mendukung Windows/Linux/Docker)

Penggunaan:
  python guardian_exporter.py
  python guardian_exporter.py --selftest    (uji 1x scrape & cetak metrik)
==============================================================================
"""

import argparse
import concurrent.futures
import datetime
import json
import os
import signal
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple


# ==============================================================================
# 1. KONFIGURASI (ENV VAR / .env FILE)
# ==============================================================================
def load_dotenv(path: str) -> None:
    if not os.path.isfile(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key = key.strip()
                val = val.strip().strip('"').strip("'")
                if key and key not in os.environ:
                    os.environ[key] = val
    except OSError:
        pass


load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

GC_METRICS_URL = os.environ.get(
    "GC_METRICS_URL",
    "https://guardian-dome.ilmuna.my.id/api/metrics.php?format=json",
).strip()
GC_METRICS_TOKEN = os.environ.get("GC_METRICS_TOKEN", "").strip()
EXPORTER_HOST = os.environ.get("EXPORTER_HOST", "0.0.0.0").strip()
EXPORTER_PORT = int(os.environ.get("EXPORTER_PORT", "9108"))
SCRAPE_INTERVAL = max(2, int(os.environ.get("SCRAPE_INTERVAL", "5")))
PROBE_INTERVAL = max(5, int(os.environ.get("PROBE_INTERVAL", "15")))
REQUEST_TIMEOUT = max(2, int(os.environ.get("REQUEST_TIMEOUT", "8")))
VERIFY_TLS = os.environ.get("VERIFY_TLS", "true").lower() not in ("0", "false", "no")
ENABLE_ACTIVE_PROBE = os.environ.get("ENABLE_ACTIVE_PROBE", "true").lower() not in (
    "0",
    "false",
    "no",
)
TARGET_URLS_ENV = os.environ.get(
    "TARGET_URLS",
    ",".join(
        [
            "https://ilmuna.my.id/",
            "https://margo-one.ilmuna.my.id/login",
            "https://margo-one.ilmuna.my.id/api/sso/jwks.php",
            "https://learn.ilmuna.my.id/",
            "https://about.ilmuna.my.id/",
            "https://guardian-dome.ilmuna.my.id/login",
        ]
    ),
)
TARGET_URLS = [u.strip() for u in TARGET_URLS_ENV.split(",") if u.strip()]
USER_AGENT = "GuardianDome-PythonExporter/1.0 (+https://guardian-dome.ilmuna.my.id)"


# ==============================================================================
# 2. PROMETHEUS TEXT EXPOSITION BUILDER (ZERO DEPENDENCY)
# ==============================================================================
def _esc_label(val: Any) -> str:
    return (
        str(val)
        .replace("\\", "\\\\")
        .replace("\n", "\\n")
        .replace('"', '\\"')
    )


class PromRegistry:
    def __init__(self) -> None:
        self._lines: List[str] = []
        self._declared: set = set()

    def add(
        self,
        name: str,
        value: Any,
        help_text: str,
        metric_type: str = "gauge",
        labels: Optional[Dict[str, Any]] = None,
    ) -> None:
        if value is None:
            return
        try:
            num = float(value)
        except (TypeError, ValueError):
            return
        if num != num or num in (float("inf"), float("-inf")):
            return
        if name not in self._declared:
            self._declared.add(name)
            self._lines.append(f"# HELP {name} {help_text}")
            self._lines.append(f"# TYPE {name} {metric_type}")
        if labels:
            lstr = ",".join(f'{k}="{_esc_label(v)}"' for k, v in labels.items())
            val_str = str(int(num)) if num.is_integer() and metric_type == "counter" else f"{num:g}"
            self._lines.append(f"{name}{{{lstr}}} {val_str}")
        else:
            val_str = str(int(num)) if num.is_integer() and metric_type == "counter" else f"{num:g}"
            self._lines.append(f"{name} {val_str}")

    def render(self) -> str:
        return "\n".join(self._lines) + "\n"


# ==============================================================================
# 3. STATE & COLLECTOR ENGINE
# ==============================================================================
class GuardianMonitorState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.started_at = time.time()
        self.gc_data: Optional[Dict[str, Any]] = None
        self.gc_last_ok: float = 0.0
        self.gc_last_error: str = ""
        self.gc_scrape_duration_ms: float = 0.0
        self.gc_scrapes_total: int = 0
        self.gc_scrape_errors_total: int = 0

        self.probe_results: List[Dict[str, Any]] = []
        self.probe_last_run: float = 0.0
        self.probe_runs_total: int = 0
        self.probe_history_counts: Dict[str, int] = {}

        # Estimasi delta trafik antar scrape Python (untuk real-time rate)
        self._prev_req_total: Optional[int] = None
        self._prev_req_ts: Optional[float] = None
        self.live_calc_rps: float = 0.0

    def update_gc(self, data: Dict[str, Any], duration_ms: float) -> None:
        now = time.time()
        with self.lock:
            self.gc_data = data
            self.gc_last_ok = now
            self.gc_last_error = ""
            self.gc_scrape_duration_ms = round(duration_ms, 2)
            self.gc_scrapes_total += 1

            live = (data.get("traffic") or {}).get("live") or {}
            cur_total = int(live.get("requests_total") or 0)
            if self._prev_req_total is not None and self._prev_req_ts is not None:
                dt = max(0.5, now - self._prev_req_ts)
                delta = cur_total - self._prev_req_total
                if delta >= 0:
                    self.live_calc_rps = round(delta / dt, 3)
            self._prev_req_total = cur_total
            self._prev_req_ts = now

    def record_gc_error(self, msg: str, duration_ms: float) -> None:
        with self.lock:
            self.gc_last_error = msg[:220]
            self.gc_scrape_duration_ms = round(duration_ms, 2)
            self.gc_scrapes_total += 1
            self.gc_scrape_errors_total += 1

    def update_probes(self, results: List[Dict[str, Any]]) -> None:
        with self.lock:
            self.probe_results = results
            self.probe_last_run = time.time()
            self.probe_runs_total += 1
            for r in results:
                host = r["host"]
                self.probe_history_counts[host] = self.probe_history_counts.get(host, 0) + 1


STATE = GuardianMonitorState()


def _make_ssl_ctx(verify: bool = True) -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if not verify:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def fetch_guardian_control_metrics() -> None:
    if not GC_METRICS_TOKEN:
        STATE.record_gc_error(
            "GC_METRICS_TOKEN belum diset di .env / environment variable",
            0.0,
        )
        return

    t0 = time.perf_counter()
    req = urllib.request.Request(
        GC_METRICS_URL,
        headers={
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
            "X-Metrics-Token": GC_METRICS_TOKEN,
            "Authorization": f"Bearer {GC_METRICS_TOKEN}",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(
            req,
            timeout=REQUEST_TIMEOUT,
            context=_make_ssl_ctx(VERIFY_TLS),
        ) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
            dur_ms = (time.perf_counter() - t0) * 1000.0
            if not isinstance(data, dict) or not data.get("success", False):
                STATE.record_gc_error(
                    f"API error: {data.get('error', 'unknown response') if isinstance(data, dict) else 'invalid json'}",
                    dur_ms,
                )
                return
            STATE.update_gc(data, dur_ms)
    except urllib.error.HTTPError as exc:
        dur_ms = (time.perf_counter() - t0) * 1000.0
        STATE.record_gc_error(f"HTTP {exc.code}: {exc.reason}", dur_ms)
    except Exception as exc:
        dur_ms = (time.perf_counter() - t0) * 1000.0
        STATE.record_gc_error(f"{type(exc).__name__}: {exc}", dur_ms)


def _inspect_ssl_days_left(host: str) -> Tuple[Optional[float], str]:
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((host, 443), timeout=4) as sock:
            with ctx.wrap_socket(sock, server_hostname=host) as ssock:
                cert = ssock.getpeercert()
                if not cert:
                    return None, ""
                not_after = cert.get("notAfter")
                issuer_str = ""
                for rdn in cert.get("issuer", ()):
                    for k, v in rdn:
                        if k == "organizationName":
                            issuer_str = v
                            break
                if not_after:
                    exp = datetime.datetime.strptime(
                        not_after, "%b %d %H:%M:%S %Y %Z"
                    ).replace(tzinfo=datetime.timezone.utc)
                    now = datetime.datetime.now(datetime.timezone.utc)
                    return round((exp - now).total_seconds() / 86400.0, 2), issuer_str
    except Exception:
        pass
    return None, ""


_ssl_cache: Dict[str, Tuple[float, Optional[float], str]] = {}
_ssl_lock = threading.Lock()


def probe_single_target(url: str) -> Dict[str, Any]:
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or url).lower()
    t0 = time.perf_counter()
    http_code = 0
    is_up = 0
    err = ""
    sec_headers_count = 0
    waf_active = 0
    ttfb_ms = 0.0

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(
            req,
            timeout=REQUEST_TIMEOUT,
            context=_make_ssl_ctx(True),
        ) as resp:
            ttfb_ms = (time.perf_counter() - t0) * 1000.0
            http_code = int(getattr(resp, "status", 200))
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            for hk in (
                "strict-transport-security",
                "content-security-policy",
                "x-frame-options",
                "x-content-type-options",
                "referrer-policy",
            ):
                if hk in hdrs:
                    sec_headers_count += 1
            if any(k.startswith("x-guardian-dome") for k in hdrs):
                waf_active = 1
            is_up = 1 if 200 <= http_code < 400 else 0
            resp.read(1024)
    except urllib.error.HTTPError as exc:
        ttfb_ms = (time.perf_counter() - t0) * 1000.0
        http_code = int(exc.code)
        hdrs = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
        for hk in (
            "strict-transport-security",
            "content-security-policy",
            "x-frame-options",
            "x-content-type-options",
            "referrer-policy",
        ):
            if hk in hdrs:
                sec_headers_count += 1
        try:
            snippet = exc.read(1024).decode("utf-8", errors="ignore")
        except Exception:
            snippet = ""
        if http_code in (403, 503) and (
            "Guardian Dome" in snippet
            or any(k.startswith("x-guardian-dome") for k in hdrs)
        ):
            waf_active = 1
            is_up = 1
            err = f"WAF/Maintenance {http_code}"
        else:
            err = f"HTTP {http_code}"
    except Exception as exc:
        ttfb_ms = (time.perf_counter() - t0) * 1000.0
        err = f"{type(exc).__name__}: {exc}"[:140]

    total_ms = (time.perf_counter() - t0) * 1000.0

    # Cache SSL cert check 1 jam per host agar tidak boros handshake TLS
    ssl_days: Optional[float] = None
    ssl_issuer = ""
    if parsed.scheme == "https":
        now = time.time()
        with _ssl_lock:
            cached = _ssl_cache.get(host)
        if cached and (now - cached[0]) < 3600:
            ssl_days, ssl_issuer = cached[1], cached[2]
        else:
            ssl_days, ssl_issuer = _inspect_ssl_days_left(host)
            with _ssl_lock:
                _ssl_cache[host] = (now, ssl_days, ssl_issuer)

    return {
        "host": host,
        "url": url,
        "http_code": http_code,
        "is_up": is_up,
        "waf_active": waf_active,
        "ttfb_ms": round(ttfb_ms, 2),
        "latency_ms": round(total_ms, 2),
        "ssl_days_left": ssl_days,
        "ssl_issuer": ssl_issuer,
        "security_headers_score": sec_headers_count,
        "error": err,
        "checked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def run_active_probes() -> None:
    if not ENABLE_ACTIVE_PROBE or not TARGET_URLS:
        return
    results: List[Dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(TARGET_URLS))) as pool:
        futs = [pool.submit(probe_single_target, url) for url in TARGET_URLS]
        for fut in concurrent.futures.as_completed(futs):
            try:
                results.append(fut.result())
            except Exception:
                pass
    results.sort(key=lambda x: x["url"])
    STATE.update_probes(results)


# ==============================================================================
# 4. RENDER METRIK PROMETHEUS
# ==============================================================================
def build_prometheus_text() -> str:
    reg = PromRegistry()
    now = time.time()

    with STATE.lock:
        data = STATE.gc_data
        last_ok = STATE.gc_last_ok
        scrape_ms = STATE.gc_scrape_duration_ms
        scrapes_tot = STATE.gc_scrapes_total
        scrape_err_tot = STATE.gc_scrape_errors_total
        probes = list(STATE.probe_results)
        calc_rps = STATE.live_calc_rps
        uptime_sec = now - STATE.started_at
        probe_runs = STATE.probe_runs_total

    # Metrik Exporter Sendiri
    reg.add("gd_exporter_up", 1, "Status exporter Python Guardian Dome", "gauge")
    reg.add("gd_exporter_uptime_seconds", round(uptime_sec, 1), "Uptime proses Python exporter", "gauge")
    reg.add("gd_exporter_gc_api_up", 1 if (last_ok > 0 and (now - last_ok) < SCRAPE_INTERVAL * 4) else 0, "Status koneksi ke Guardian Control /api/metrics.php", "gauge")
    reg.add("gd_exporter_gc_scrape_duration_ms", scrape_ms, "Durasi scrape API Guardian Control (ms)", "gauge")
    reg.add("gd_exporter_gc_scrapes_total", scrapes_tot, "Total percobaan scrape Guardian Control", "counter")
    reg.add("gd_exporter_gc_scrape_errors_total", scrape_err_tot, "Total error scrape Guardian Control", "counter")
    reg.add("gd_exporter_active_probe_runs_total", probe_runs, "Total siklus probe HTTP/TLS aktif", "counter")

    # Metrik Live Active Probe (*.ilmuna.my.id)
    for p in probes:
        lbl = {"host": p["host"], "url": p["url"]}
        reg.add("gd_probe_up", p["is_up"], "Status ketersediaan website (1=UP/WAF, 0=DOWN)", "gauge", lbl)
        reg.add("gd_probe_http_status_code", p["http_code"], "Kode status HTTP respons probe", "gauge", lbl)
        reg.add("gd_probe_ttfb_ms", p["ttfb_ms"], "Time To First Byte (ms)", "gauge", lbl)
        reg.add("gd_probe_latency_ms", p["latency_ms"], "Total latency respons HTTP (ms)", "gauge", lbl)
        reg.add("gd_probe_waf_detected", p["waf_active"], "WAF Guardian Dome terdeteksi pada respons", "gauge", lbl)
        reg.add("gd_probe_security_headers_score", p["security_headers_score"], "Jumlah HTTP security headers (0-5)", "gauge", lbl)
        if p["ssl_days_left"] is not None:
            reg.add("gd_probe_ssl_days_left", p["ssl_days_left"], "Sisa masa berlaku sertifikat SSL (hari)", "gauge", {"host": p["host"], "issuer": p["ssl_issuer"]})

    if not data:
        return reg.render()

    # Engine & Policy Switches
    eng = data.get("engine") or {}
    for k in (
        "under_attack_mode",
        "preflight_scan",
        "shield_v3",
        "ai_scraper_block",
        "honeypot_form",
        "seo_adsense_pass",
        "maintenance_global",
    ):
        reg.add(f"gd_waf_policy_{k}", eng.get(k, 0), f"Status saklar kebijakan WAF {k}", "gauge")
    reg.add("gd_maintenance_active_sites", eng.get("maintenance_active", 0), "Jumlah website yang sedang Maintenance 503", "gauge")

    # Server Telemetry
    srv = data.get("server") or {}
    reg.add("gd_server_ram_total_mb", srv.get("ram_total_mb", 0), "Total RAM server (MB)", "gauge")
    reg.add("gd_server_ram_used_mb", srv.get("ram_used_mb", 0), "RAM server terpakai (MB)", "gauge")
    reg.add("gd_server_ram_usage_percent", srv.get("ram_pct", 0), "Persentase penggunaan RAM server", "gauge")
    reg.add("gd_server_swap_usage_percent", srv.get("swap_pct", 0), "Persentase penggunaan Swap server", "gauge")
    reg.add("gd_server_php_peak_mb", srv.get("php_peak_mb", 0), "Peak penggunaan memori PHP (MB)", "gauge")
    reg.add("gd_server_cpu_cores", srv.get("cpu_cores", 1), "Jumlah core CPU terdeteksi", "gauge")
    reg.add("gd_server_cpu_load_1m", srv.get("cpu_load_1m", 0), "CPU Load Average 1 menit", "gauge")
    reg.add("gd_server_cpu_load_5m", srv.get("cpu_load_5m", 0), "CPU Load Average 5 menit", "gauge")
    reg.add("gd_server_cpu_load_15m", srv.get("cpu_load_15m", 0), "CPU Load Average 15 menit", "gauge")
    reg.add("gd_server_cpu_saturation_percent", srv.get("cpu_saturation_pct", 0), "Saturasi CPU (%)", "gauge")
    reg.add("gd_server_disk_total_gb", srv.get("disk_total_gb", 0), "Total Disk server (GB)", "gauge")
    reg.add("gd_server_disk_used_gb", srv.get("disk_used_gb", 0), "Disk terpakai (GB)", "gauge")
    reg.add("gd_server_disk_free_gb", srv.get("disk_free_gb", 0), "Sisa Disk bebas (GB)", "gauge")
    reg.add("gd_server_disk_usage_percent", srv.get("disk_pct", 0), "Persentase penggunaan Disk server", "gauge")
    reg.add("gd_server_opcache_enabled", srv.get("opcache_enabled", 0), "Status PHP OPcache", "gauge")
    reg.add("gd_server_opcache_hit_rate_percent", srv.get("opcache_hit_rate", 0), "OPcache Hit Rate (%)", "gauge")
    reg.add("gd_server_mysql_threads_connected", srv.get("mysql_threads", 0), "Jumlah koneksi aktif MySQL", "gauge")
    reg.add("gd_server_mysql_slow_queries_total", srv.get("mysql_slow_queries", 0), "Total slow queries MySQL", "counter")

    for db in srv.get("mysql_databases") or []:
        db_name = db.get("db_name", "unknown")
        reg.add("gd_mysql_db_size_mb", db.get("size_mb", 0), "Ukuran database MySQL (MB)", "gauge", {"database": db_name})
        reg.add("gd_mysql_db_tables", db.get("table_count", 0), "Jumlah tabel per database", "gauge", {"database": db_name})
        reg.add("gd_mysql_db_overhead_mb", db.get("overhead_mb", 0), "Fragmentasi/overhead tabel MySQL (MB)", "gauge", {"database": db_name})

    # Incoming Traffic & Unique Visitors
    traf = data.get("traffic") or {}
    live = traf.get("live") or {}
    reg.add("gd_visitors_unique_today", traf.get("unique_today", 0), "Pengunjung unik hari ini (1 device = 1)", "gauge")
    reg.add("gd_visitors_pageviews_today", traf.get("pageviews_today", 0), "Total pageviews manusia hari ini", "gauge")
    reg.add("gd_visitors_online_5m", traf.get("online_5m", 0), "Pengunjung aktif dalam 5 menit terakhir", "gauge")

    reg.add("gd_traffic_requests_total", live.get("requests_total", 0), "Total request masuk tercatat di Guardian Dome WAF", "counter")
    reg.add("gd_traffic_bytes_in_total", live.get("bytes_in_total", 0), "Total bytes request masuk (Content-Length)", "counter")
    reg.add("gd_traffic_rps_10s", live.get("rps_10s", 0), "Incoming Request Per Second (rata-rata 10s)", "gauge")
    reg.add("gd_traffic_rps_calculated", calc_rps, "Incoming Request Per Second (delta antar scrape Python)", "gauge")
    reg.add("gd_traffic_rpm_60s", live.get("rpm_60s", 0), "Incoming Request Per Minute (60s terakhir)", "gauge")
    reg.add("gd_traffic_recent_visitors_1m", live.get("recent_visitors_1m", 0), "Hit pengunjung manusia 1 menit terakhir", "gauge")
    reg.add("gd_traffic_recent_visitors_5m", live.get("recent_visitors_5m", 0), "Hit pengunjung manusia 5 menit terakhir", "gauge")

    for dom, cnt in (live.get("by_domain") or {}).items():
        reg.add("gd_traffic_domain_requests_total", cnt, "Total request masuk per subdomain", "counter", {"domain": dom})
    for dom, cnt in (live.get("rpm_by_domain") or {}).items():
        reg.add("gd_traffic_domain_rpm_60s", cnt, "Incoming Request Per Minute per subdomain (60s)", "gauge", {"domain": dom})
    for mth, cnt in (live.get("by_method") or {}).items():
        reg.add("gd_traffic_method_requests_total", cnt, "Total request masuk per HTTP method", "counter", {"method": mth})
    for st, cnt in (live.get("by_status") or {}).items():
        reg.add("gd_traffic_status_requests_total", cnt, "Total request masuk per HTTP status code", "counter", {"status": st})
    for cls, cnt in (live.get("by_class") or {}).items():
        reg.add("gd_traffic_class_requests_total", cnt, "Total request masuk per kelas (human/bot/blocked/maintenance)", "counter", {"traffic_class": cls})
    for dc_key, cnt in (live.get("domain_class") or {}).items():
        if "|" in dc_key:
            dom, cls = dc_key.split("|", 1)
            reg.add("gd_traffic_domain_class_total", cnt, "Total request per subdomain dan kelas trafik", "counter", {"domain": dom, "traffic_class": cls})
    for ds_key, cnt in (live.get("domain_status") or {}).items():
        if "|" in ds_key:
            dom, st = ds_key.split("|", 1)
            reg.add("gd_traffic_domain_status_total", cnt, "Total request per subdomain dan HTTP status", "counter", {"domain": dom, "status": st})

    for dom, stats in (traf.get("by_domain_today") or {}).items():
        reg.add("gd_visitors_domain_unique_today", stats.get("unique_devices", 0), "Unique device hari ini per subdomain", "gauge", {"domain": dom})
        reg.add("gd_visitors_domain_pageviews_today", stats.get("pageviews", 0), "Pageviews hari ini per subdomain", "gauge", {"domain": dom})
        reg.add("gd_visitors_domain_online_5m", stats.get("online_5m", 0), "Pengunjung online 5m per subdomain", "gauge", {"domain": dom})

    for dev_type, cnt in (traf.get("by_device_today") or {}).items():
        reg.add("gd_visitors_device_today", cnt, "Unique device hari ini per tipe perangkat", "gauge", {"device_type": dev_type})

    for dom, on_flag in (traf.get("maintenance_domain") or {}).items():
        reg.add("gd_maintenance_site_active", on_flag, "Status mode maintenance 503 per subdomain (1=aktif)", "gauge", {"domain": dom})

    # Security / WAF Metrics
    sec = data.get("security") or {}
    reg.add("gd_waf_active_bans", sec.get("active_bans", 0), "Jumlah IP/CIDR terblokir aktif", "gauge")
    reg.add("gd_waf_incidents_total", sec.get("incidents_total", 0), "Total kumulatif insiden keamanan WAF", "counter")
    reg.add("gd_waf_incidents_24h", sec.get("incidents_24h", 0), "Insiden keamanan 24 jam terakhir", "gauge")
    reg.add("gd_waf_incidents_5m", sec.get("incidents_5m", 0), "Insiden keamanan 5 menit terakhir", "gauge")
    reg.add("gd_waf_incidents_1m", sec.get("incidents_1m", 0), "Insiden keamanan 1 menit terakhir", "gauge")
    reg.add("gd_waf_ai_scrapers_blocked_24h", sec.get("ai_blocked_24h", 0), "AI scraper diblokir 24 jam", "gauge")
    reg.add("gd_waf_fake_bots_blocked_24h", sec.get("fake_bots_24h", 0), "Fake bot ditolak 24 jam", "gauge")
    reg.add("gd_waf_verified_seo_bots", sec.get("verified_seo_bots", 0), "Bot SEO/AdSense terverifikasi FCrDNS", "gauge")
    reg.add("gd_errors_unresolved", sec.get("unresolved_errors", 0), "Jumlah error log belum selesai", "gauge")
    reg.add("gd_fim_alerts", sec.get("fim_alerts", 0), "Jumlah file berubah/hilang pada FIM SHA-256", "gauge")
    reg.add("gd_fim_ok", sec.get("fim_ok", 0), "Jumlah file utuh sesuai baseline FIM SHA-256", "gauge")

    for cat, cnt in (sec.get("incidents_by_category") or {}).items():
        reg.add("gd_waf_incidents_by_category_total", cnt, "Total insiden keamanan per kategori", "counter", {"category": cat})
    for dom, cnt in (sec.get("incidents_by_domain_24h") or {}).items():
        reg.add("gd_waf_incidents_domain_24h", cnt, "Insiden keamanan 24 jam per subdomain", "gauge", {"domain": dom})
    for err_row in sec.get("errors_by_source") or []:
        reg.add("gd_errors_unresolved_by_source", err_row.get("count", 0), "Error log aktif per aplikasi dan level", "gauge", {"source": err_row.get("source", "unknown"), "level": err_row.get("level", "other")})

    # Uptime dari DB cPanel (pendamping active probe)
    for u in data.get("uptime") or []:
        lbl = {"target": u.get("target_name", "unknown"), "url": u.get("target_url", "")}
        reg.add("gd_db_uptime_up", u.get("is_up", 0), "Status uptime terakhir dari cron cPanel", "gauge", lbl)
        reg.add("gd_db_uptime_latency_ms", u.get("latency_ms", 0), "Latency terakhir dari cron cPanel (ms)", "gauge", lbl)
        if u.get("ssl_days_left") is not None:
            reg.add("gd_db_uptime_ssl_days_left", u.get("ssl_days_left"), "Sisa SSL terakhir dari cron cPanel (hari)", "gauge", lbl)

    return reg.render()


# ==============================================================================
# 5. HTTP SERVER (/metrics, /health, /live)
# ==============================================================================
class ExporterHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        sys.stdout.write(f"[{ts}] {self.client_address[0]} - {fmt % args}\n")
        sys.stdout.flush()

    def _send(self, code: int, body: bytes, content_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        path = urllib.parse.urlparse(self.path).path.rstrip("/") or "/"
        if path == "/metrics":
            txt = build_prometheus_text().encode("utf-8")
            self._send(200, txt, "text/plain; version=0.0.4; charset=utf-8")
            return
        if path == "/health":
            with STATE.lock:
                ok = {
                    "status": "ok",
                    "gc_api_last_ok": STATE.gc_last_ok,
                    "gc_api_last_error": STATE.gc_last_error,
                    "gc_scrape_ms": STATE.gc_scrape_duration_ms,
                    "probes_count": len(STATE.probe_results),
                    "live_calc_rps": STATE.live_calc_rps,
                }
            self._send(200, json.dumps(ok, indent=2).encode("utf-8"), "application/json; charset=utf-8")
            return
        if path == "/live":
            with STATE.lock:
                snap = {
                    "gc_last_error": STATE.gc_last_error,
                    "gc_scrape_duration_ms": STATE.gc_scrape_duration_ms,
                    "live_calc_rps": STATE.live_calc_rps,
                    "probes": STATE.probe_results,
                    "data": STATE.gc_data,
                }
            self._send(200, json.dumps(snap, indent=2).encode("utf-8"), "application/json; charset=utf-8")
            return
        if path == "/":
            html = (
                "<!DOCTYPE html><html lang='id'><head><meta charset='utf-8'>"
                "<title>Guardian Dome Python Exporter</title>"
                "<style>body{font-family:system-ui,sans-serif;background:#0B192C;color:#E2E8F0;padding:40px;}"
                "a{color:#52B2DC;}code{background:#13273F;padding:3px 7px;border-radius:6px;color:#FBBF24;}</style></head>"
                "<body><h1>Guardian Dome — Real-Time Python Prometheus Exporter</h1>"
                "<p>Endpoint aktif:</p><ul>"
                "<li><a href='/metrics'><code>/metrics</code></a> — Prometheus Text Format (0.0.4)</li>"
                "<li><a href='/live'><code>/live</code></a> — Snapshot JSON trafik masuk &amp; probe aktif</li>"
                "<li><a href='/health'><code>/health</code></a> — Status exporter</li>"
                f"</ul><p>Scrape interval: <code>{SCRAPE_INTERVAL}s</code> · Probe interval: <code>{PROBE_INTERVAL}s</code></p>"
                "</body></html>"
            ).encode("utf-8")
            self._send(200, html, "text/html; charset=utf-8")
            return
        self._send(404, b"404 Not Found\n", "text/plain; charset=utf-8")


def start_background_loop(stop_event: threading.Event, interval: int, fn, name: str) -> threading.Thread:
    def _runner() -> None:
        while not stop_event.is_set():
            try:
                fn()
            except Exception as exc:
                print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] [{name}] Error: {exc}", flush=True)
            stop_event.wait(interval)

    t = threading.Thread(target=_runner, name=name, daemon=True)
    t.start()
    return t


def main() -> int:
    parser = argparse.ArgumentParser(description="Guardian Dome Real-Time Python Prometheus Exporter")
    parser.add_argument("--selftest", action="store_true", help="Jalankan 1x scrape + probe, cetak metrik, lalu keluar")
    parser.add_argument("--no-probe", action="store_true", help="Nonaktifkan active HTTP/TLS probe")
    args = parser.parse_args()

    global ENABLE_ACTIVE_PROBE
    if args.no_probe:
        ENABLE_ACTIVE_PROBE = False

    if args.selftest:
        print("[SELFTEST] Menarik metrik Guardian Control & menjalankan active probe...")
        if GC_METRICS_TOKEN:
            fetch_guardian_control_metrics()
        else:
            print("[SELFTEST] Info: GC_METRICS_TOKEN kosong, melewati API Guardian Control.")
        if ENABLE_ACTIVE_PROBE:
            run_active_probes()
        print(build_prometheus_text())
        return 0

    stop_event = threading.Event()
    if GC_METRICS_TOKEN:
        print(f"[INIT] Scraping Guardian Control: {GC_METRICS_URL} setiap {SCRAPE_INTERVAL}s", flush=True)
    else:
        print("[WARN] GC_METRICS_TOKEN belum diset! Exporter tetap menjalankan Active Probe HTTP/TLS *.ilmuna.my.id.", flush=True)
        print("       Isi GC_METRICS_TOKEN di file .env untuk mengaktifkan metrik WAF, Trafik, Server & MySQL.", flush=True)

    start_background_loop(stop_event, SCRAPE_INTERVAL, fetch_guardian_control_metrics, "gc-scraper")
    if ENABLE_ACTIVE_PROBE:
        print(f"[INIT] Active HTTP/TLS Probe ({len(TARGET_URLS)} target) setiap {PROBE_INTERVAL}s", flush=True)
        start_background_loop(stop_event, PROBE_INTERVAL, run_active_probes, "active-prober")

    server = ThreadingHTTPServer((EXPORTER_HOST, EXPORTER_PORT), ExporterHandler)

    def _shutdown(_signum: int, _frame: Any) -> None:
        print("\n[STOP] Menghentikan Guardian Dome Python Exporter...", flush=True)
        stop_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    display_host = "localhost" if EXPORTER_HOST in ("0.0.0.0", "::", "") else EXPORTER_HOST
    print(f"[READY] Prometheus Exporter aktif (bind {EXPORTER_HOST}:{EXPORTER_PORT})", flush=True)
    print(f"        -> Metrics : http://{display_host}:{EXPORTER_PORT}/metrics", flush=True)
    print(f"        -> Live    : http://{display_host}:{EXPORTER_PORT}/live", flush=True)
    print(f"        -> Health  : http://{display_host}:{EXPORTER_PORT}/health", flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
