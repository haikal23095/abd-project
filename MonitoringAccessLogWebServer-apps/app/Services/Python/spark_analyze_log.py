#!/usr/bin/env python3
"""
spark_analyze_log.py — Distributed Web Access Log Analyzer using Apache Spark
Features:
  - Distributed log parsing across Spark partitions & workers
  - Window-based request_rate calculation partitioned by IP & minute
  - Per-partition GeoIP mapping (GeoLite2-Country.mmdb) & Isolation Forest scoring (mapInPandas)
  - Partitioned Parquet output (partitionBy country_code) + Laravel-compatible JSON summary
"""

import argparse
from datetime import datetime, timezone
import json
import os
import time

from pyspark import SparkFiles
from pyspark.sql import SparkSession, Window
from pyspark.sql import functions as F
from pyspark.sql.types import (
    BooleanType,
    DoubleType,
    IntegerType,
    StringType,
    StructField,
    StructType,
)

COUNTRY_CENTROIDS = {
    "US": (37.0902, -95.7129),
    "IR": (32.4279, 53.6880),
    "FR": (46.6034, 1.8883),
    "DE": (51.1657, 10.4515),
    "RU": (61.5240, 105.3188),
    "CN": (35.8617, 104.1954),
    "GB": (55.3781, -3.4360),
    "JP": (36.2048, 138.2529),
    "BR": (-14.2350, -51.9253),
    "IN": (20.5937, 78.9629),
    "CA": (56.1304, -106.3468),
    "AU": (-25.2744, 133.7751),
    "NL": (52.1326, 5.2913),
    "KR": (35.9078, 127.7669),
    "SG": (1.3521, 103.8198),
    "ID": (-0.7893, 113.9213),
    "XX": (0.0, 0.0),
}

COUNTRY_NAMES = {
    "US": "United States", "IR": "Iran", "FR": "France",
    "DE": "Germany", "RU": "Russia", "CN": "China",
    "GB": "United Kingdom", "JP": "Japan", "BR": "Brazil",
    "IN": "India", "CA": "Canada", "AU": "Australia",
    "NL": "Netherlands", "KR": "South Korea", "SG": "Singapore",
    "ID": "Indonesia", "XX": "Unknown",
}

METHOD_MAP = {
    "GET": 0, "POST": 1, "PUT": 2, "DELETE": 3,
    "HEAD": 4, "OPTIONS": 5, "PATCH": 6,
}

LOG_REGEX = r'^(\S+)\s+\S+\s+\S+\s+\[([^\]]+)\]\s+"(\S+)\s+(\S+)\s+\S+"\s+(\d{3})\s+(\S+)\s+"[^"]*"\s+"([^"]*)"'
BOT_REGEX = r'(?i)(bot|crawl|spider|slurp|curl|wget|python|http-client|headless|scanner|nessus|nikto|sqlmap|postman)'


def build_enrich_schema() -> StructType:
    return StructType([
        StructField("ip", StringType(), False),
        StructField("timestamp", StringType(), False),
        StructField("date_str", StringType(), False),
        StructField("method", StringType(), False),
        StructField("url", StringType(), False),
        StructField("status_code", IntegerType(), False),
        StructField("bytes_sent", IntegerType(), False),
        StructField("user_agent", StringType(), False),
        StructField("is_bot", BooleanType(), False),
        StructField("request_rate", DoubleType(), False),
        StructField("method_code", IntegerType(), False),
        StructField("country_code", StringType(), False),
        StructField("country_name", StringType(), False),
        StructField("lat", DoubleType(), False),
        StructField("lng", DoubleType(), False),
        StructField("prediction", IntegerType(), False),
        StructField("anomaly_score", DoubleType(), False),
        StructField("is_anomaly", BooleanType(), False),
        StructField("cluster", StringType(), False),
    ])


def main():
    parser = argparse.ArgumentParser(description="Distributed Spark Web Access Log Analyzer")
    parser.add_argument("--log", default="/workspace/storage/logs/access.log")
    parser.add_argument("--mmdb", default="/workspace/storage/app/GeoLite2-Country.mmdb")
    parser.add_argument("--model", default="/workspace/app/Services/Python/model/anomaly_model.pkl")
    parser.add_argument("--partitions", type=int, default=4)
    parser.add_argument("--parquet-out", default="/workspace/storage/app/spark_output/parquet")
    parser.add_argument("--json-out", default="/workspace/storage/app/spark_output/analytics_spark.json")
    args = parser.parse_args()

    start_time = time.time()

    spark = (
        SparkSession.builder
        .appName("MonitoringAccessLog-IsolationForest-GeoIP")
        .config("spark.sql.execution.arrow.pyspark.enabled", "true")
        .config("spark.sql.shuffle.partitions", str(args.partitions))
        .getOrCreate()
    )
    spark.sparkContext.setLogLevel("WARN")

    # Distribute GeoIP DB & Isolation Forest model to all Spark Workers
    spark.sparkContext.addFile(args.mmdb)
    spark.sparkContext.addFile(args.model)
    mmdb_filename = os.path.basename(args.mmdb)
    model_filename = os.path.basename(args.model)

    # 1. Read raw log & distribute across partitions
    raw_df = spark.read.text(args.log).repartition(args.partitions)

    # 2. Parse Nginx/Apache log lines in parallel across workers
    parsed_df = (
        raw_df
        .withColumn("ip", F.regexp_extract("value", LOG_REGEX, 1))
        .withColumn("dt_raw", F.regexp_extract("value", LOG_REGEX, 2))
        .withColumn("method", F.upper(F.regexp_extract("value", LOG_REGEX, 3)))
        .withColumn("url", F.regexp_extract("value", LOG_REGEX, 4))
        .withColumn("status_code", F.regexp_extract("value", LOG_REGEX, 5).cast(IntegerType()))
        .withColumn("size_raw", F.regexp_extract("value", LOG_REGEX, 6))
        .withColumn("user_agent", F.regexp_extract("value", LOG_REGEX, 7))
        .filter(F.col("ip") != "")
        .withColumn("bytes_sent", F.when(F.col("size_raw").rlike("^[0-9]+$"), F.col("size_raw").cast(IntegerType())).otherwise(0))
        .withColumn("is_bot", F.col("user_agent").rlike(BOT_REGEX))
        .withColumn("parsed_ts", F.to_timestamp(F.split(F.col("dt_raw"), " ").getItem(0), "dd/MMM/yyyy:HH:mm:ss"))
        .withColumn("timestamp", F.date_format("parsed_ts", "yyyy-MM-dd HH:mm:ss"))
        .withColumn("date_str", F.date_format("parsed_ts", "yyyy-MM-dd"))
        .withColumn("minute_bucket", F.date_format("parsed_ts", "yyyy-MM-dd HH:mm"))
    )

    method_expr = F.lit(6)
    for m_name, m_code in METHOD_MAP.items():
        method_expr = F.when(F.col("method") == m_name, F.lit(m_code)).otherwise(method_expr)

    # 3. Compute request_rate per (ip, minute_bucket) via Spark Window (shuffled by IP & minute)
    ip_min_window = Window.partitionBy("ip", "minute_bucket")
    feature_df = (
        parsed_df
        .withColumn("request_rate", F.count("*").over(ip_min_window).cast(DoubleType()))
        .withColumn("method_code", method_expr)
        .select(
            "ip", "timestamp", "date_str", "method", "url",
            "status_code", "bytes_sent", "user_agent", "is_bot",
            "request_rate", "method_code"
        )
        .repartition(args.partitions)
    )

    # 4. Run GeoIP + Isolation Forest per partition in Workers using mapInPandas
    def enrich_partition(iterator):
        import geoip2.database
        import joblib
        import numpy as np
        import pandas as pd

        local_mmdb = SparkFiles.get(mmdb_filename)
        local_model = SparkFiles.get(model_filename)

        reader = geoip2.database.Reader(local_mmdb)
        model = joblib.load(local_model)

        try:
            for pdf in iterator:
                if pdf.empty:
                    continue

                # GeoIP lookup per unique IP in this partition
                ip_cache = {}
                cc_list, cname_list, lat_list, lng_list = [], [], [], []
                for ip_val in pdf["ip"]:
                    if ip_val not in ip_cache:
                        cc = "XX"
                        cname = "Unknown"
                        try:
                            resp = reader.country(ip_val)
                            if resp.country.iso_code:
                                cc = resp.country.iso_code
                            if resp.country.name:
                                cname = resp.country.name
                        except Exception:
                            pass
                        lat, lng = COUNTRY_CENTROIDS.get(cc, (0.0, 0.0))
                        ip_cache[ip_val] = (cc, COUNTRY_NAMES.get(cc, cname), float(lat), float(lng))
                    cc, cname, lat, lng = ip_cache[ip_val]
                    cc_list.append(cc)
                    cname_list.append(cname)
                    lat_list.append(lat)
                    lng_list.append(lng)

                pdf["country_code"] = cc_list
                pdf["country_name"] = cname_list
                pdf["lat"] = lat_list
                pdf["lng"] = lng_list

                # Isolation Forest batch prediction
                X = np.column_stack([
                    pdf["status_code"].to_numpy(dtype=float),
                    pdf["request_rate"].to_numpy(dtype=float),
                    pdf["bytes_sent"].to_numpy(dtype=float),
                    pdf["is_bot"].astype(int).to_numpy(dtype=float),
                    pdf["method_code"].to_numpy(dtype=float),
                ])

                import re

                preds = model.predict(X).copy()
                scores = model.decision_function(X).copy()

                # Sync hybrid rule with predict_anomaly.py: blatant probe URLs override normal
                suspicious_url_re = re.compile(
                    r'(\.(env|git|bak|sql|ini|conf)|wp-login|xmlrpc|phpmyadmin|admin|shell|cgi-bin|\.\./|\.\.\\|union\s+select|<script|alert\(|eval\()',
                    re.IGNORECASE,
                )
                for idx_row, url_val in enumerate(pdf["url"]):
                    if preds[idx_row] == 1 and suspicious_url_re.search(str(url_val)):
                        preds[idx_row] = -1
                        scores[idx_row] = min(float(scores[idx_row]), -0.15)

                pdf["prediction"] = preds.astype(int)
                pdf["anomaly_score"] = np.round(scores, 4)
                pdf["is_anomaly"] = preds == -1

                clusters = []
                for p, url_val, status_val, rate_val in zip(
                    preds, pdf["url"], pdf["status_code"], pdf["request_rate"]
                ):
                    if p != -1:
                        clusters.append("Cluster 0 · Normal Web Traffic")
                    elif any(k in str(url_val) for k in [".env", "wp-login", "xmlrpc", "../", "SELECT", "UNION"]):
                        clusters.append("Cluster -1 · Vulnerability Probe / Scanner")
                    elif int(status_val) == 429 or float(rate_val) >= 50.0:
                        clusters.append("Cluster -1 · Aggressive Scraper Bot")
                    elif int(status_val) in (401, 403):
                        clusters.append("Cluster -1 · Unauthorized / Credential Attack")
                    else:
                        clusters.append("Cluster -1 · Anomalous Traffic")
                pdf["cluster"] = clusters

                yield pdf
        finally:
            reader.close()

    enriched_df = feature_df.mapInPandas(enrich_partition, schema=build_enrich_schema()).cache()

    # 5. Write partitioned Parquet output (partitioned by country_code)
    os.makedirs(os.path.dirname(args.parquet_out), exist_ok=True)
    enriched_df.write.mode("overwrite").partitionBy("country_code").parquet(args.parquet_out)

    # 6. Compute aggregations for Laravel JSON summary
    summary_row = enriched_df.agg(
        F.count("*").alias("total_requests"),
        F.sum(F.when(F.col("is_bot"), 1).otherwise(0)).alias("bot_requests"),
        F.sum(F.when(F.col("is_anomaly"), 1).otherwise(0)).alias("anomaly_requests"),
        F.countDistinct("ip").alias("unique_ips"),
    ).collect()[0]

    total_requests = int(summary_row["total_requests"] or 0)
    bot_requests = int(summary_row["bot_requests"] or 0)
    human_requests = total_requests - bot_requests
    anomaly_requests = int(summary_row["anomaly_requests"] or 0)
    unique_ips = int(summary_row["unique_ips"] or 0)
    bot_ratio = round(bot_requests / total_requests, 4) if total_requests > 0 else 0.0

    peak_rps_row = enriched_df.groupBy("timestamp").count().agg(F.max("count").alias("peak_rps")).collect()[0]
    peak_rps = float(peak_rps_row["peak_rps"] or 0.0)

    geo_rows = (
        enriched_df
        .groupBy("country_code", "country_name", "lat", "lng")
        .agg(
            F.count("*").alias("request_count"),
            F.sum(F.when(F.col("is_anomaly"), 1).otherwise(0)).alias("anomaly_count"),
        )
        .orderBy(F.desc("request_count"))
        .collect()
    )
    geo_scatter = [
        {
            "country_code": r["country_code"],
            "country_name": r["country_name"],
            "lat": float(r["lat"]),
            "lng": float(r["lng"]),
            "request_count": int(r["request_count"]),
            "anomaly_count": int(r["anomaly_count"]),
        }
        for r in geo_rows
    ]

    top_url_rows = (
        enriched_df.groupBy("url").count().orderBy(F.desc("count")).limit(5).collect()
    )
    top_urls = [{"url": r["url"], "count": int(r["count"])} for r in top_url_rows]

    daily_rows = (
        enriched_df.groupBy("date_str").count().orderBy("date_str").collect()
    )
    daily_traffic = [{"date": r["date_str"], "requests": int(r["count"])} for r in daily_rows]

    sample_rows = (
        enriched_df
        .orderBy(F.asc("anomaly_score"), F.desc("timestamp"))
        .collect()
    )
    anomaly_samples = [
        {
            "id": f"REQ-{idx + 1:04d}",
            "timestamp": r["timestamp"],
            "ip": r["ip"],
            "countryCode": r["country_code"],
            "method": r["method"],
            "url": r["url"],
            "statusCode": int(r["status_code"]),
            "requestRate": int(r["request_rate"]),
            "bytesSent": int(r["bytes_sent"]),
            "userAgent": r["user_agent"],
            "prediction": int(r["prediction"]),
            "anomalyScore": float(r["anomaly_score"]),
            "cluster": r["cluster"],
        }
        for idx, r in enumerate(sample_rows)
    ]

    elapsed = round(time.time() - start_time, 2)
    sc = spark.sparkContext

    result = {
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(),
        "log_file": args.log,
        "engine": "apache-spark",
        "spark_info": {
            "master": sc.master,
            "app_name": sc.appName,
            "default_parallelism": sc.defaultParallelism,
            "configured_partitions": args.partitions,
            "parquet_partitions": enriched_df.rdd.getNumPartitions(),
            "elapsed_seconds": elapsed,
            "parquet_output": args.parquet_out,
        },
        "total_lines_parsed": total_requests,
        "parse_errors": 0,
        "metrics": {
            "total_requests": total_requests,
            "bot_requests": bot_requests,
            "human_requests": human_requests,
            "anomaly_requests": anomaly_requests,
            "bot_ratio": bot_ratio,
            "peak_rps": peak_rps,
            "unique_ips": unique_ips,
        },
        "geo_scatter": geo_scatter,
        "top_urls": top_urls,
        "daily_traffic": daily_traffic,
        "anomaly_samples": anomaly_samples,
    }

    os.makedirs(os.path.dirname(args.json_out), exist_ok=True)
    with open(args.json_out, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    print(json.dumps({
        "status": "success",
        "total_requests": total_requests,
        "anomaly_requests": anomaly_requests,
        "unique_ips": unique_ips,
        "countries": len(geo_scatter),
        "partitions": result["spark_info"]["parquet_partitions"],
        "elapsed_seconds": elapsed,
        "json_out": args.json_out,
        "parquet_out": args.parquet_out,
    }, indent=2))

    spark.stop()


if __name__ == "__main__":
    main()
