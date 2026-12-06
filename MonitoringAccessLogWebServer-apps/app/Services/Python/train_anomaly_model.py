#!/usr/bin/env python3
"""
train_anomaly_model.py — Train Isolation Forest Model for Web Request Anomaly Detection
Trains from access.log (with fallback to synthetic data) and saves model to
app/Services/Python/model/anomaly_model.pkl
"""

import argparse
from collections import Counter
from datetime import datetime
import json
import os
import random
import re

try:
    import numpy as np
    from sklearn.ensemble import IsolationForest
    import joblib
    SKLEARN_AVAILABLE = True
except ImportError:
    SKLEARN_AVAILABLE = False


MODEL_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "model")
MODEL_PATH = os.path.join(MODEL_DIR, "anomaly_model.pkl")
META_PATH = os.path.join(MODEL_DIR, "model_meta.json")
DEFAULT_LOG_PATH = os.path.abspath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "storage", "logs", "access.log")
)

LOG_PATTERN = re.compile(
    r'(?P<ip>\S+)\s+'
    r'\S+\s+'
    r'\S+\s+'
    r'\[(?P<datetime>[^\]]+)\]\s+'
    r'"(?P<method>\S+)\s+'
    r'(?P<url>\S+)\s+'
    r'\S+"\s+'
    r'(?P<status>\d{3})\s+'
    r'(?P<size>\S+)\s+'
    r'"(?P<referer>[^"]*)"\s+'
    r'"(?P<user_agent>[^"]*)"'
)

BOT_REGEX = re.compile(
    r'(bot|crawl|spider|slurp|curl|wget|python|http-client|headless|scanner|nessus|nikto|sqlmap|postman)',
    re.IGNORECASE
)

METHOD_MAP = {
    "GET": 0,
    "POST": 1,
    "PUT": 2,
    "DELETE": 3,
    "HEAD": 4,
    "OPTIONS": 5,
    "PATCH": 6,
}


def get_method_code(method: str) -> int:
    return METHOD_MAP.get(str(method).upper(), 6)


def extract_features_from_log(log_path: str) -> list:
    """
    Parses access.log and extracts feature vectors:
    [status_code, request_rate, bytes_sent, is_bot, method_code]
    where request_rate is requests per minute for each IP.
    """
    parsed_rows = []
    ip_minute_counts = Counter()

    with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            m = LOG_PATTERN.match(line.strip())
            if not m:
                continue

            ip = m.group("ip")
            dt_raw = m.group("datetime").split()[0]
            try:
                dt = datetime.strptime(dt_raw, "%d/%b/%Y:%H:%M:%S")
                minute_bucket = dt.strftime("%Y-%m-%d %H:%M")
            except ValueError:
                minute_bucket = dt_raw[:17]

            status = int(m.group("status"))
            size_raw = m.group("size")
            bytes_sent = int(size_raw) if size_raw.isdigit() else 0
            is_bot = 1 if BOT_REGEX.search(m.group("user_agent")) else 0
            method_code = get_method_code(m.group("method"))

            ip_minute_counts[(ip, minute_bucket)] += 1
            parsed_rows.append((ip, minute_bucket, status, bytes_sent, is_bot, method_code))

    features = []
    for ip, minute_bucket, status, bytes_sent, is_bot, method_code in parsed_rows:
        rate = float(ip_minute_counts[(ip, minute_bucket)])
        features.append([status, rate, bytes_sent, is_bot, method_code])

    return features


def generate_synthetic_training_data(n_samples: int = 2000):
    """
    Generates realistic web traffic feature vectors for Isolation Forest training:
    Features: [status_code, request_rate, bytes_sent, is_bot, method_code]
    """
    features = []
    
    # 85% normal traffic
    n_normal = int(n_samples * 0.85)
    for _ in range(n_normal):
        status = random.choices([200, 301, 304, 404], weights=[0.85, 0.05, 0.05, 0.05])[0]
        rate = max(1.0, random.gauss(15.0, 8.0))       # ~5-30 req/min
        bytes_sent = max(100, int(random.gauss(4500, 2500)))
        bot = 1 if random.random() < 0.20 else 0
        method = random.choices([0, 1, 4], weights=[0.80, 0.18, 0.02])[0]
        features.append([status, rate, bytes_sent, bot, method])

    # 15% anomalies: scrapers, brute force, credential stuffing, scanning, DoS
    n_anomaly = n_samples - n_normal
    for _ in range(n_anomaly):
        scenario = random.choice(["scraper", "brute_force", "probe", "payload_bomb"])
        if scenario == "scraper":
            status = random.choice([429, 200, 403])
            rate = random.uniform(250.0, 700.0)         # high rate
            bytes_sent = random.randint(500, 2000)
            bot = 1
            method = 0
        elif scenario == "brute_force":
            status = random.choice([401, 403, 429])
            rate = random.uniform(150.0, 500.0)
            bytes_sent = random.randint(400, 1200)
            bot = random.choice([0, 1])
            method = 1
        elif scenario == "probe":
            status = random.choice([404, 403, 500])
            rate = random.uniform(60.0, 200.0)
            bytes_sent = random.randint(200, 800)
            bot = 1
            method = random.choice([0, 1, 2, 3])
        else: # payload bomb
            status = random.choice([413, 500, 200])
            rate = random.uniform(10.0, 50.0)
            bytes_sent = random.randint(50000, 2000000) # very large payload
            bot = 0
            method = 1

        features.append([status, rate, bytes_sent, bot, method])

    return features


def train_model(log_path: str = DEFAULT_LOG_PATH, contamination: float = 0.12):
    os.makedirs(MODEL_DIR, exist_ok=True)
    data_source = "synthetic"
    features = []

    if log_path and os.path.isfile(log_path):
        features = extract_features_from_log(log_path)
        if features:
            data_source = log_path
            print(f"Extracted {len(features)} feature vectors from: {log_path}")

    if not features:
        features = generate_synthetic_training_data(3000)
        print(f"Falling back to {len(features)} synthetic training samples.")

    if SKLEARN_AVAILABLE:
        X = np.array(features)
        model = IsolationForest(
            n_estimators=100,
            contamination=contamination,
            random_state=42,
            n_jobs=-1
        )
        model.fit(X)

        joblib.dump(model, MODEL_PATH)
        print(f"Scikit-learn Isolation Forest model successfully saved to: {MODEL_PATH}")
    else:
        # Create a lightweight fallback marker / heuristics parameters
        fallback_data = {
            "type": "heuristic_fallback",
            "weights": {
                "high_rate_threshold": 120.0,
                "critical_rate_threshold": 300.0,
                "suspicious_status_codes": [401, 403, 429, 500],
                "payload_threshold": 500000,
            }
        }
        with open(MODEL_PATH, "wb") as f:
            f.write(json.dumps(fallback_data).encode("utf-8"))
        print(f"Fallback model parameters saved to: {MODEL_PATH} (scikit-learn not installed)")

    # Save metadata
    meta = {
        "features": ["status_code", "request_rate", "bytes_sent", "is_bot", "method_code"],
        "contamination": contamination,
        "n_samples": len(features),
        "data_source": data_source,
        "sklearn_used": SKLEARN_AVAILABLE,
        "clusters": {
            "-1": [
                "Cluster -1 · Aggressive Scraper Bot",
                "Cluster -1 · Credential Stuffing Attack",
                "Cluster -1 · Vulnerability Probe / Scanner",
                "Cluster -1 · Rate Limit Exceeded (HTTP 429)",
            ],
            "0": "Cluster 0 · Normal Web Traffic",
            "1": "Cluster 1 · High-Volume API Polling (Authorized)"
        }
    }
    with open(META_PATH, "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2)

    print("Training finished successfully.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Train Isolation Forest anomaly model")
    parser.add_argument("--log", default=DEFAULT_LOG_PATH, help="Path to access.log")
    parser.add_argument("--contamination", type=float, default=0.12, help="Expected anomaly ratio")
    args = parser.parse_args()
    train_model(log_path=args.log, contamination=args.contamination)
