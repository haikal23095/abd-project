#!/usr/bin/env python3
"""
generate_sample_log.py — Generates realistic sample Nginx access.log for testing
"""

import argparse
import os
import random
from datetime import datetime, timedelta

# Realistic public IP /24 prefixes mapped to diverse countries for GeoLite2-Country.mmdb
COUNTRY_PREFIXES = {
    'US': ['66.249.66', '34.120.45', '54.210.88', '199.16.156', '104.244.42', '172.217.14'],
    'ID': ['103.28.12', '118.97.95', '202.152.34', '180.244.128', '36.68.12'],
    'SG': ['103.11.140', '165.21.83', '203.116.1', '128.199.100'],
    'JP': ['133.130.96', '210.140.92', '126.15.20', '202.214.192'],
    'GB': ['51.140.10', '81.2.69', '185.40.232', '212.58.244'],
    'DE': ['85.214.132', '194.95.24', '144.76.88', '88.198.50'],
    'FR': ['51.15.89', '176.31.22', '212.129.5', '51.38.120'],
    'NL': ['145.97.39', '185.107.56', '95.97.10', '213.46.228'],
    'RU': ['185.220.101', '5.188.62', '95.173.136', '194.26.29'],
    'CN': ['114.119.160', '220.181.108', '123.125.71', '180.149.130'],
    'IN': ['103.21.124', '117.192.10', '49.36.128', '182.75.40'],
    'BR': ['177.67.80', '200.147.67', '189.38.95', '191.252.100'],
    'AU': ['1.120.10', '103.4.96', '203.2.218', '139.130.4'],
    'CA': ['24.114.10', '142.250.64', '192.206.151', '99.224.10'],
    'KR': ['175.223.10', '211.234.120', '121.134.50', '112.175.180'],
    'IR': ['5.255.231', '91.240.118', '185.143.232', '5.200.12'],
}

COUNTRY_WEIGHTS = {
    'US': 0.18, 'ID': 0.14, 'SG': 0.08, 'JP': 0.07, 'GB': 0.07,
    'DE': 0.07, 'FR': 0.05, 'NL': 0.04, 'RU': 0.06, 'CN': 0.06,
    'IN': 0.05, 'BR': 0.04, 'AU': 0.03, 'CA': 0.02, 'KR': 0.02, 'IR': 0.02,
}

urls = [
    ('/api/v1/auth/session', 'POST', 200, 1540),
    ('/assets/bundle.min.js', 'GET', 200, 142090),
    ('/api/v2/catalog/items', 'GET', 200, 8420),
    ('/robots.txt', 'GET', 200, 420),
    ('/wp-login.php', 'POST', 403, 1120),
    ('/.env', 'GET', 403, 512),
    ('/xmlrpc.php', 'POST', 403, 890),
    ('/checkout/summary', 'GET', 200, 4320),
    ('/healthz', 'GET', 200, 120),
    ('/sitemap.xml', 'GET', 200, 2400),
]

NORMAL_URLS = [u for u in urls if u[0] not in ('/wp-login.php', '/.env', '/xmlrpc.php')]
ATTACK_URLS = [u for u in urls if u[0] in ('/wp-login.php', '/.env', '/xmlrpc.php', '/api/v1/auth/session')]

uas = [
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.2 Safari/605.1.15',
    'Googlebot/2.1 (+http://www.google.com/bot.html)',
    'python-requests/2.31.0',
    'sqlmap/1.7.2#stable (https://sqlmap.org)',
    'Mozilla/5.0 (compatible; AhrefsBot/7.0; +http://ahrefs.com/robot/)',
    'curl/7.88.1',
]


def pick_ip(country: str) -> str:
    prefix = random.choice(COUNTRY_PREFIXES[country])
    last_octet = random.randint(2, 250)
    return f'{prefix}.{last_octet}'


def generate(output_path: str, count: int = 10000):
    base_time = datetime(2026, 11, 1, 0, 0, 0)
    lines = []

    countries = list(COUNTRY_WEIGHTS.keys())
    weights = list(COUNTRY_WEIGHTS.values())

    # Reserve ~12% of traffic for burst/anomalous scenarios (high request rate per IP)
    burst_count = int(count * 0.12)
    normal_count = count - burst_count

    for _ in range(normal_count):
        country = random.choices(countries, weights=weights)[0]
        ip = pick_ip(country)
        url_info = random.choice(NORMAL_URLS)
        ua = random.choices(uas[:4] + [uas[5]], weights=[0.52, 0.22, 0.12, 0.08, 0.06])[0]
        status = url_info[2]

        day_offset = random.randint(0, 9)
        second_offset = random.randint(0, 86399)
        cur_time = base_time + timedelta(days=day_offset, seconds=second_offset)
        time_str = cur_time.strftime('%d/%b/%Y:%H:%M:%S +0000')

        line = f'{ip} - - [{time_str}] "{url_info[1]} {url_info[0]} HTTP/1.1" {status} {url_info[3]} "-" "{ua}"'
        lines.append((cur_time, line))

    # Generate burst attack clusters so Isolation Forest can detect high request_rate
    remaining_burst = burst_count
    while remaining_burst > 0:
        cluster_size = min(remaining_burst, random.randint(80, 220))
        attacker_country = random.choice(['RU', 'CN', 'IR', 'US', 'NL', 'BR', 'DE'])
        attacker_ip = pick_ip(attacker_country)
        attack_ua = random.choice([uas[3], uas[4], uas[6]])
        burst_start = base_time + timedelta(days=random.randint(0, 9), seconds=random.randint(0, 86000))

        for i in range(cluster_size):
            url_info = random.choice(ATTACK_URLS)
            status = random.choice([401, 403, 404, 429])
            cur_time = burst_start + timedelta(seconds=random.randint(0, 59))
            time_str = cur_time.strftime('%d/%b/%Y:%H:%M:%S +0000')
            line = f'{attacker_ip} - - [{time_str}] "{url_info[1]} {url_info[0]} HTTP/1.1" {status} {url_info[3]} "-" "{attack_ua}"'
            lines.append((cur_time, line))

        remaining_burst -= cluster_size

    lines.sort(key=lambda x: x[0])

    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    with open(output_path, 'w', encoding='utf-8') as f:
        for _, l in lines:
            f.write(l + '\n')

    print(f"Generated {len(lines)} log lines into {output_path}")


if __name__ == "__main__":
    default_target = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "storage", "logs", "access.log")
    parser = argparse.ArgumentParser(description="Generate sample Nginx access log")
    parser.add_argument("--count", type=int, default=10000, help="Number of log lines to generate (default: 10000)")
    parser.add_argument("--output", default=default_target, help="Output access.log file path")
    args = parser.parse_args()
    generate(args.output, count=args.count)
