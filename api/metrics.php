<?php
/**
 * ==============================================================================
 * GUARDIAN CONTROL API — REAL-TIME PROMETHEUS & PYTHON EXPORTER ENDPOINT
 * ==============================================================================
 * Autentikasi:
 *   - Header `Authorization: Bearer <GC_METRICS_TOKEN>`
 *   - Header `X-Metrics-Token: <GC_METRICS_TOKEN>`
 *   - Query  `?token=<GC_METRICS_TOKEN>`
 *
 * Format:
 *   - `?format=json` (default) -> JSON lengkap untuk Python Exporter
 *   - `?format=prometheus`     -> Prometheus Text Exposition Format 0.0.4
 *
 * 100% Kompatibel PHP 7.4 - 8.3 Native.
 * ==============================================================================
 */
require_once dirname(__DIR__) . '/config.php';
require_once BASE_PATH . '/database.php';
require_once BASE_PATH . '/includes/waf-bridge.php';
require_once BASE_PATH . '/includes/server-collector.php';

function gc_extract_metrics_token()
{
    if (!empty($_SERVER['HTTP_X_METRICS_TOKEN'])) {
        return trim((string)$_SERVER['HTTP_X_METRICS_TOKEN']);
    }
    $auth = '';
    if (!empty($_SERVER['HTTP_AUTHORIZATION'])) {
        $auth = (string)$_SERVER['HTTP_AUTHORIZATION'];
    } elseif (!empty($_SERVER['REDIRECT_HTTP_AUTHORIZATION'])) {
        $auth = (string)$_SERVER['REDIRECT_HTTP_AUTHORIZATION'];
    }
    if ($auth !== '' && preg_match('/^Bearer\s+(.+)$/i', trim($auth), $m)) {
        return trim($m[1]);
    }
    if (isset($_GET['token']) && is_string($_GET['token'])) {
        return trim($_GET['token']);
    }
    return '';
}

$providedToken = gc_extract_metrics_token();
if ($providedToken === '' || !hash_equals(GC_METRICS_TOKEN, $providedToken)) {
    gc_json_response([
        'success' => false,
        'error'   => 'Akses ditolak. Token metrik Prometheus tidak valid.',
    ], 401);
}

$pdo = getDBConnection();

// Sinkronisasi ringan inkremental (aman dipanggil setiap 5-10 detik)
$syncInc = 0;
$syncVis = 0;
try {
    $syncInc = gc_waf_sync_incidents_to_db($pdo);
    $syncVis = gc_waf_sync_visitors_to_db($pdo);
} catch (Throwable $e) {
    // Non-fatal
}

// 1. Server Telemetry (Native PHP, tanpa exec/shell_exec)
$ram   = gc_collect_ram_stats();
$cpu   = gc_collect_cpu_stats();
$disk  = gc_collect_disk_stats();
$php   = gc_collect_php_opcache_stats();
$mysql = gc_collect_mysql_stats($pdo);

// 2. WAF Policy & Engine Status
$policy     = gc_waf_read_policy();
$engine     = gc_waf_get_engine_info();
$bannedLive = gc_waf_read_banned_ips();
$maint      = gc_waf_read_maintenance();
$rdnsCache  = gc_waf_read_rdns_cache();
$liveTraf   = gc_waf_read_live_traffic();

$verifiedSeoCount = 0;
foreach ($rdnsCache as $rc) {
    if (!empty($rc['verified'])) {
        $verifiedSeoCount++;
    }
}

// 3. Database Security & Traffic Aggregates
$dbBans = (int)$pdo->query(
    "SELECT COUNT(*) FROM gc_ip_rules WHERE rule_type = 'blacklist' AND is_active = 1 AND (expires_at IS NULL OR expires_at > NOW())"
)->fetchColumn();

$incidentsTotal = (int)$pdo->query("SELECT COUNT(*) FROM gc_incidents")->fetchColumn();
$incidents24h   = (int)$pdo->query("SELECT COUNT(*) FROM gc_incidents WHERE occurred_at >= DATE_SUB(NOW(), INTERVAL 24 HOUR)")->fetchColumn();
$incidents5m    = (int)$pdo->query("SELECT COUNT(*) FROM gc_incidents WHERE occurred_at >= DATE_SUB(NOW(), INTERVAL 5 MINUTE)")->fetchColumn();
$incidents1m    = (int)$pdo->query("SELECT COUNT(*) FROM gc_incidents WHERE occurred_at >= DATE_SUB(NOW(), INTERVAL 1 MINUTE)")->fetchColumn();

$incByCatRows = $pdo->query(
    "SELECT category, COUNT(*) AS cnt FROM gc_incidents GROUP BY category"
)->fetchAll(PDO::FETCH_ASSOC);
$incByCat = [];
foreach ($incByCatRows as $r) {
    $incByCat[(string)$r['category']] = (int)$r['cnt'];
}

$incByDomRows = $pdo->query(
    "SELECT domain, COUNT(*) AS cnt FROM gc_incidents WHERE occurred_at >= DATE_SUB(NOW(), INTERVAL 24 HOUR) GROUP BY domain"
)->fetchAll(PDO::FETCH_ASSOC);
$incByDom24h = [];
foreach ($incByDomRows as $r) {
    $incByDom24h[(string)$r['domain']] = (int)$r['cnt'];
}

$aiBlocked24h = (int)$pdo->query(
    "SELECT COUNT(*) FROM gc_incidents WHERE category = 'ai_scraper' AND occurred_at >= DATE_SUB(NOW(), INTERVAL 24 HOUR)"
)->fetchColumn();
$fakeBots24h = (int)$pdo->query(
    "SELECT COUNT(*) FROM gc_incidents WHERE category = 'fake_bot' AND occurred_at >= DATE_SUB(NOW(), INTERVAL 24 HOUR)"
)->fetchColumn();

$visSummary = $pdo->query(
    "SELECT COUNT(DISTINCT device_hash) AS uniq, COALESCE(SUM(hits_count), 0) AS hits
     FROM gc_unique_visitors WHERE visit_date = CURDATE()"
)->fetch(PDO::FETCH_ASSOC);
$online5m = (int)$pdo->query(
    "SELECT COUNT(DISTINCT device_hash) FROM gc_unique_visitors WHERE last_seen_at >= DATE_SUB(NOW(), INTERVAL 5 MINUTE)"
)->fetchColumn();

$visByDomRows = $pdo->query(
    "SELECT domain,
            COUNT(DISTINCT device_hash) AS unique_devices,
            COALESCE(SUM(hits_count), 0) AS pageviews,
            COUNT(DISTINCT CASE WHEN last_seen_at >= DATE_SUB(NOW(), INTERVAL 5 MINUTE) THEN device_hash END) AS online_5m
     FROM gc_unique_visitors
     WHERE visit_date = CURDATE()
     GROUP BY domain"
)->fetchAll(PDO::FETCH_ASSOC);
$visByDom = [];
foreach ($visByDomRows as $r) {
    $visByDom[(string)$r['domain']] = [
        'unique_devices' => (int)$r['unique_devices'],
        'pageviews'      => (int)$r['pageviews'],
        'online_5m'      => (int)$r['online_5m'],
    ];
}

$visByDevRows = $pdo->query(
    "SELECT device_type, COUNT(DISTINCT device_hash) AS cnt
     FROM gc_unique_visitors WHERE visit_date = CURDATE() GROUP BY device_type"
)->fetchAll(PDO::FETCH_ASSOC);
$visByDev = [];
foreach ($visByDevRows as $r) {
    $visByDev[(string)$r['device_type']] = (int)$r['cnt'];
}

$errTotalActive = (int)$pdo->query("SELECT COUNT(*) FROM gc_error_snapshots WHERE is_resolved = 0")->fetchColumn();
$errBySrcRows = $pdo->query(
    "SELECT app_source, level, COUNT(*) AS cnt
     FROM gc_error_snapshots WHERE is_resolved = 0
     GROUP BY app_source, level"
)->fetchAll(PDO::FETCH_ASSOC);
$errBySrc = [];
foreach ($errBySrcRows as $r) {
    $errBySrc[] = [
        'source' => (string)$r['app_source'],
        'level'  => (string)$r['level'],
        'count'  => (int)$r['cnt'],
    ];
}

$fimAlerts = (int)$pdo->query("SELECT COUNT(*) FROM gc_fim_hashes WHERE status IN ('modified','missing')")->fetchColumn();
$fimOk     = (int)$pdo->query("SELECT COUNT(*) FROM gc_fim_hashes WHERE status = 'ok'")->fetchColumn();

// 4. Uptime & SSL Terbaru dari DB
$uptimeRows = $pdo->query(
    "SELECT u1.target_name, u1.target_url, u1.http_code, u1.latency_ms, u1.ssl_days_left, u1.is_up, u1.checked_at
     FROM gc_uptime_checks u1
     INNER JOIN (
         SELECT target_name, MAX(id) AS max_id
         FROM gc_uptime_checks
         GROUP BY target_name
     ) u2 ON u1.id = u2.max_id"
)->fetchAll(PDO::FETCH_ASSOC);

$maintByDomain = [];
$globalMaintOn = !empty($maint['global_enabled']);
$nowTs = time();
if (isset($maint['sites']) && is_array($maint['sites'])) {
    foreach ($maint['sites'] as $mHost => $mCfg) {
        $siteOn = $globalMaintOn || !empty($mCfg['enabled']);
        if (!$globalMaintOn && $siteOn && !empty($mCfg['auto_end']) && !empty($mCfg['eta'])) {
            $etaTs = strtotime((string)$mCfg['eta']);
            if ($etaTs !== false && $etaTs <= $nowTs) {
                $siteOn = false;
            }
        }
        $maintByDomain[(string)$mHost] = $siteOn ? 1 : 0;
    }
}

$payload = [
    'success'      => true,
    'timestamp'    => $nowTs,
    'server_time'  => date('Y-m-d H:i:s'),
    'synced'       => ['incidents' => $syncInc, 'visitors' => $syncVis],
    'engine'       => [
        'patch_code'         => (string)($engine['patch_code'] ?? 'unknown'),
        'policy_live'        => !empty($engine['policy_live']),
        'under_attack_mode'  => !empty($policy['under_attack_mode']) ? 1 : 0,
        'preflight_scan'     => !empty($policy['enable_preflight_scan']) ? 1 : 0,
        'shield_v3'          => !empty($policy['enable_shield_v3']) ? 1 : 0,
        'ai_scraper_block'   => !empty($policy['enable_ai_scraper_block']) ? 1 : 0,
        'honeypot_form'      => !empty($policy['enable_honeypot_form']) ? 1 : 0,
        'seo_adsense_pass'   => !empty($policy['enable_seo_adsense_pass']) ? 1 : 0,
        'maintenance_global' => $globalMaintOn ? 1 : 0,
        'maintenance_active' => gc_waf_count_maintenance_active(),
    ],
    'server'       => [
        'ram_total_mb'       => (float)($ram['total_mb'] ?? 0),
        'ram_used_mb'        => (float)($ram['used_mb'] ?? 0),
        'ram_pct'            => (float)($ram['used_pct'] ?? 0),
        'swap_pct'           => (float)($ram['swap_pct'] ?? 0),
        'php_peak_mb'        => (float)($ram['php_peak_mb'] ?? 0),
        'cpu_cores'          => (int)($cpu['cores'] ?? 1),
        'cpu_load_1m'        => (float)($cpu['load_1m'] ?? 0),
        'cpu_load_5m'        => (float)($cpu['load_5m'] ?? 0),
        'cpu_load_15m'       => (float)($cpu['load_15m'] ?? 0),
        'cpu_saturation_pct' => (float)($cpu['saturation_pct'] ?? 0),
        'disk_total_gb'      => (float)($disk['total_gb'] ?? 0),
        'disk_used_gb'       => (float)($disk['used_gb'] ?? 0),
        'disk_free_gb'       => (float)($disk['free_gb'] ?? 0),
        'disk_pct'           => (float)($disk['used_pct'] ?? 0),
        'opcache_enabled'    => !empty($php['opcache']['enabled']) ? 1 : 0,
        'opcache_hit_rate'   => (float)($php['opcache']['hit_rate'] ?? 0),
        'mysql_threads'      => (int)($mysql['threads_connected'] ?? 0),
        'mysql_slow_queries' => (int)($mysql['slow_queries'] ?? 0),
        'mysql_databases'    => isset($mysql['databases']) && is_array($mysql['databases']) ? $mysql['databases'] : [],
    ],
    'security'     => [
        'active_bans'            => max(count($bannedLive), $dbBans),
        'banned_live_count'      => count($bannedLive),
        'db_bans_count'          => $dbBans,
        'incidents_total'        => $incidentsTotal,
        'incidents_24h'          => $incidents24h,
        'incidents_5m'           => $incidents5m,
        'incidents_1m'           => $incidents1m,
        'incidents_by_category'  => $incByCat,
        'incidents_by_domain_24h'=> $incByDom24h,
        'ai_blocked_24h'         => $aiBlocked24h,
        'fake_bots_24h'          => $fakeBots24h,
        'verified_seo_bots'      => $verifiedSeoCount,
        'unresolved_errors'      => $errTotalActive,
        'errors_by_source'       => $errBySrc,
        'fim_alerts'             => $fimAlerts,
        'fim_ok'                 => $fimOk,
    ],
    'traffic'      => [
        'unique_today'       => (int)($visSummary['uniq'] ?? 0),
        'pageviews_today'    => (int)($visSummary['hits'] ?? 0),
        'online_5m'          => $online5m,
        'by_domain_today'    => $visByDom,
        'by_device_today'    => $visByDev,
        'live'               => $liveTraf,
        'maintenance_domain' => $maintByDomain,
    ],
    'uptime'       => $uptimeRows,
];

$format = strtolower(trim((string)($_GET['format'] ?? 'json')));
if ($format === 'prometheus' || $format === 'prom') {
    if (!headers_sent()) {
        http_response_code(200);
        header('Content-Type: text/plain; version=0.0.4; charset=utf-8');
        header('Cache-Control: no-store, no-cache, must-revalidate, max-age=0');
    }
    $esc = function ($v) {
        return str_replace(['\\', "\n", '"'], ['\\\\', '\\n', '\\"'], (string)$v);
    };
    $lines = [];
    $emit = function ($name, $help, $type, array $samples) use (&$lines, $esc) {
        $lines[] = "# HELP {$name} {$help}";
        $lines[] = "# TYPE {$name} {$type}";
        foreach ($samples as $s) {
            $lbl = '';
            if (!empty($s['labels'])) {
                $parts = [];
                foreach ($s['labels'] as $k => $v) {
                    $parts[] = $k . '="' . $esc($v) . '"';
                }
                $lbl = '{' . implode(',', $parts) . '}';
            }
            $lines[] = $name . $lbl . ' ' . $s['value'];
        }
    };

    $emit('gd_server_ram_usage_percent', 'Penggunaan RAM server (%)', 'gauge', [['value' => $payload['server']['ram_pct']]]);
    $emit('gd_server_ram_used_megabytes', 'RAM terpakai (MB)', 'gauge', [['value' => $payload['server']['ram_used_mb']]]);
    $emit('gd_server_cpu_load_1m', 'CPU load average 1 menit', 'gauge', [['value' => $payload['server']['cpu_load_1m']]]);
    $emit('gd_server_disk_usage_percent', 'Penggunaan Disk (%)', 'gauge', [['value' => $payload['server']['disk_pct']]]);
    $emit('gd_server_mysql_threads_connected', 'Koneksi aktif MySQL', 'gauge', [['value' => $payload['server']['mysql_threads']]]);
    $emit('gd_server_mysql_slow_queries_total', 'Total slow query MySQL', 'counter', [['value' => $payload['server']['mysql_slow_queries']]]);
    $emit('gd_server_opcache_hit_rate_percent', 'OPcache hit rate (%)', 'gauge', [['value' => $payload['server']['opcache_hit_rate']]]);

    $emit('gd_traffic_requests_total', 'Total request masuk tercatat di Guardian Dome WAF', 'counter', [['value' => $liveTraf['requests_total']]]);
    $emit('gd_traffic_bytes_in_total', 'Total bytes request masuk (Content-Length)', 'counter', [['value' => $liveTraf['bytes_in_total']]]);
    $emit('gd_traffic_rps_10s', 'Request per detik (rata-rata 10 detik terakhir)', 'gauge', [['value' => $liveTraf['rps_10s']]]);
    $emit('gd_traffic_rpm_60s', 'Request per menit (60 detik terakhir)', 'gauge', [['value' => $liveTraf['rpm_60s']]]);
    $emit('gd_visitors_unique_today', 'Unique device hari ini (1 device = 1)', 'gauge', [['value' => $payload['traffic']['unique_today']]]);
    $emit('gd_visitors_pageviews_today', 'Total pageview manusia hari ini', 'gauge', [['value' => $payload['traffic']['pageviews_today']]]);
    $emit('gd_visitors_online_5m', 'Pengunjung aktif 5 menit terakhir', 'gauge', [['value' => $online5m]]);

    $domSamples = [];
    foreach ($liveTraf['by_domain'] as $d => $c) {
        $domSamples[] = ['labels' => ['domain' => $d], 'value' => (int)$c];
    }
    if (!empty($domSamples)) {
        $emit('gd_traffic_domain_requests_total', 'Total request masuk per subdomain', 'counter', $domSamples);
    }

    $stSamples = [];
    foreach ($liveTraf['by_status'] as $st => $c) {
        $stSamples[] = ['labels' => ['status' => $st], 'value' => (int)$c];
    }
    if (!empty($stSamples)) {
        $emit('gd_traffic_status_total', 'Total request masuk per HTTP status code', 'counter', $stSamples);
    }

    $clsSamples = [];
    foreach ($liveTraf['by_class'] as $cl => $c) {
        $clsSamples[] = ['labels' => ['class' => $cl], 'value' => (int)$c];
    }
    if (!empty($clsSamples)) {
        $emit('gd_traffic_class_total', 'Total request masuk per kelas trafik', 'counter', $clsSamples);
    }

    $emit('gd_waf_active_bans', 'Jumlah IP/CIDR terblokir aktif', 'gauge', [['value' => $payload['security']['active_bans']]]);
    $emit('gd_waf_incidents_total', 'Total insiden keamanan WAF', 'counter', [['value' => $incidentsTotal]]);
    $emit('gd_waf_incidents_24h', 'Insiden keamanan 24 jam terakhir', 'gauge', [['value' => $incidents24h]]);
    $emit('gd_waf_ai_scrapers_blocked_24h', 'AI scraper diblokir 24 jam', 'gauge', [['value' => $aiBlocked24h]]);
    $emit('gd_waf_verified_seo_bots', 'Bot SEO/AdSense terverifikasi FCrDNS', 'gauge', [['value' => $verifiedSeoCount]]);
    $emit('gd_errors_unresolved', 'Jumlah error log belum selesai', 'gauge', [['value' => $errTotalActive]]);
    $emit('gd_fim_alerts', 'Jumlah peringatan integritas file FIM', 'gauge', [['value' => $fimAlerts]]);
    $emit('gd_maintenance_active_sites', 'Jumlah website sedang mode maintenance 503', 'gauge', [['value' => $payload['engine']['maintenance_active']]]);

    echo implode("\n", $lines) . "\n";
    exit;
}

gc_json_response($payload);
