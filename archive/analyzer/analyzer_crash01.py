import argparse
import json
import os
import math
from datetime import datetime, timezone

import requests
from kubernetes import client, config

PROMETHEUS_URL = os.getenv(
    "PROMETHEUS_URL",
    "http://127.0.0.1:9090"
)

TIMEOUT = 15

def prometheus_query(query):
    response = requests.get(
        f"{PROMETHEUS_URL}/api/v1/query",
        params={"query": query},
        timeout=TIMEOUT,
    )
    response.raise_for_status()

    payload = response.json()
    if payload.get("status") != "success":
        raise RuntimeError(f"Prometheus query failed: {payload}")

    return payload["data"]["result"]

from datetime import timedelta

def prometheus_query_range(query, start, end, step="15s"):
    response = requests.get(
        f"{PROMETHEUS_URL}/api/v1/query_range",
        params={
            "query": query,
            "start": start.timestamp(),
            "end": end.timestamp(),
            "step": step,
        },
        timeout=TIMEOUT,
    )
    response.raise_for_status()

    payload = response.json()
    if payload.get("status") != "success":
        raise RuntimeError(payload)

    return payload["data"]["result"]

def metric_summary(query, start, end):
    series = prometheus_query_range(query, start, end)

    values = []
    for item in series:
        for _, value in item.get("values", []):
            try:
                number = float(value)
                if math.isfinite(number):
                    values.append(number)
            except (TypeError, ValueError):
                continue

    if not values:
        return None

    return {
        "min": min(values),
        "max": max(values),
        "avg": sum(values) / len(values),
        "last": values[-1],
        "samples": len(values),
    }

def get_metric(query):
    results = prometheus_query(query)

    if not results:
        return None

    try:
        value = float(results[0]["value"][1])
        return value if math.isfinite(value) else None
    except (KeyError, IndexError, TypeError, ValueError):
        return None

def get_pod_data(namespace, pod_name):
    api = client.CoreV1Api()
    pod = api.read_namespaced_pod(
        name=pod_name,
        namespace=namespace,
    )

    containers = []

    for container in pod.spec.containers:
        containers.append({
            "name": container.name,
            "image": container.image,
            "requests": dict(
                container.resources.requests or {}
            ),
            "limits": dict(
                container.resources.limits or {}
            ),
        })

    statuses = []

    for status in pod.status.container_statuses or []:
        statuses.append({
            "name": status.name,
            "ready": status.ready,
            "restart_count": status.restart_count,
            "state": status.state.to_dict()
            if status.state else None,
            "last_state": status.last_state.to_dict()
            if status.last_state else None,
        })

    return {
        "name": pod.metadata.name,
        "namespace": namespace,
        "node": pod.spec.node_name,
        "phase": pod.status.phase,
        "containers": containers,
        "container_statuses": statuses,
        "conditions": [
            {
                "type": condition.type,
                "status": condition.status,
                "reason": condition.reason,
                "message": condition.message,
            }
            for condition in (pod.status.conditions or [])
        ],
    }

def get_events(namespace, pod_name, start=None, end=None):
    api = client.CoreV1Api()

    events = api.list_namespaced_event(
        namespace=namespace,
        field_selector=f"involvedObject.name={pod_name}",
    )

    result = []

    for event in events.items:
        timestamp = (
            event.last_timestamp
            or event.event_time
            or event.first_timestamp
        )

        if timestamp is not None:
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=timezone.utc)

            if start is not None and timestamp < start:
                continue
            if end is not None and timestamp > end:
                continue

        result.append({
            "reason": event.reason,
            "message": event.message,
            "type": event.type,
            "count": event.count,
            "last_timestamp": (
                timestamp.isoformat() if timestamp else None
            ),
        })

    return result

def get_logs(namespace, pod_name, container, previous=False):
    api = client.CoreV1Api()

    try:
        logs = api.read_namespaced_pod_log(
            name=pod_name,
            namespace=namespace,
            container=container,
            previous=previous,
            tail_lines=100,
            timestamps=True,
            _request_timeout=TIMEOUT,
        )
        return logs.splitlines()
    except client.exceptions.ApiException as exc:
        return [f"Log collection failed: HTTP {exc.status}"]


def collect_metrics(namespace, pod_name, container):
    selector = (
        f'namespace="{namespace}",'
        f'pod="{pod_name}",'
        f'container="{container}"'
    )

    cpu = get_metric(
        "sum(rate(container_cpu_usage_seconds_total"
        f"{{{selector}}}[1m]))"
    )

    throttled = get_metric(
        "sum(rate(container_cpu_cfs_throttled_periods_total"
        f"{{{selector}}}[1m]))"
    )

    periods = get_metric(
        "sum(rate(container_cpu_cfs_periods_total"
        f"{{{selector}}}[1m]))"
    )

    memory = get_metric(
        "sum(container_memory_working_set_bytes"
        f"{{{selector}}})"
    )

    throttling_ratio = None
    if throttled is not None and periods is not None and periods > 0:
        throttling_ratio = throttled / periods

    return {
        "cpu_usage_cores": cpu,
        "cpu_throttling_period_ratio": throttling_ratio,
        "memory_working_set_bytes": memory,
        "measurement_window": "1m",
    }

def collect_historical_metrics(namespace, pod_name, container, start, end):
    selector = (
        f'namespace="{namespace}",'
        f'pod="{pod_name}",'
        f'container="{container}"'
    )

    cpu_query = (
        "sum(rate(container_cpu_usage_seconds_total"
        f"{{{selector}}}[1m]))"
    )

    throttled_query = (
        "sum(rate(container_cpu_cfs_throttled_periods_total"
        f"{{{selector}}}[1m]))"
    )

    periods_query = (
        "sum(rate(container_cpu_cfs_periods_total"
        f"{{{selector}}}[1m]))"
    )

    throttling_query = (
        f"{throttled_query} / ({periods_query} > 0)"
    )

    memory_query = (
        "sum(container_memory_working_set_bytes"
        f"{{{selector}}})"
    )
    
    latency_selector = (
		f'namespace="{namespace}",'
		f'pod="{pod_name}",'
		f'container="{container}",'
		f'exported_endpoint="/work"'
	)

    latency_p95_query = (
        "histogram_quantile(0.95, "
        "sum by (le) ("
        "rate(thesis_http_request_duration_seconds_bucket"
        f"{{{latency_selector}}}[2m])"
        "))"
    )

    latency_p95 = metric_summary(
        latency_p95_query, start, end
    )

    http_selector = (
        f'namespace="{namespace}",'
        f'pod="{pod_name}",'
        f'container="{container}"'
    )

    http_requests_query = (
        "sum(rate(thesis_http_requests_total"
        f"{{{http_selector}}}[2m]))"
    )

    http_errors_query = (
        "sum(rate(thesis_http_requests_total"
        f'{{{http_selector},status=~"5.."}}[2m]))'
        f" or (0 * {http_requests_query})"
    )

    http_error_rate_query = (
        f"100 * ({http_errors_query}) "
        f"/ ({http_requests_query} > 0)"
    )

    return {
        "window_start": start.isoformat(),
        "window_end": end.isoformat(),
        "cpu_usage_cores": metric_summary(
            cpu_query, start, end
        ),
        "cpu_throttling_period_ratio": metric_summary(
            throttling_query, start, end
        ),
        "memory_working_set_bytes": metric_summary(
            memory_query, start, end
        ),
        "http_latency_p95_seconds": latency_p95,
        "http_requests_per_second": metric_summary(
            http_requests_query, start, end
        ),
        "http_errors_per_second": metric_summary(
            http_errors_query, start, end
        ),
        "http_error_rate_percent": metric_summary(
            http_error_rate_query, start, end
        ),
    }

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--namespace", default="thesis-demo")
    parser.add_argument("--pod", required=True)
    parser.add_argument("--container", default="demo")
    parser.add_argument("--output", default="incident-context.json")
    parser.add_argument("--minutes", type=int, default=15)
    parser.add_argument("--end-time", default=None)
    args = parser.parse_args()
    if args.minutes < 1:
        parser.error("--minutes must be >= 1")

    end = (
        datetime.fromisoformat(
            args.end_time.replace("Z", "+00:00")
        )
        if args.end_time
        else datetime.now(timezone.utc)
    )

    if end.tzinfo is None:
        parser.error("--end-time must include timezone")

    start = end - timedelta(minutes=args.minutes)

    config.load_kube_config()

    context = {
        "collected_at": datetime.now(
            timezone.utc
        ).isoformat(),
        "target": {
            "namespace": args.namespace,
            "pod": args.pod,
            "container": args.container,
        },
        "pod": get_pod_data(args.namespace, args.pod),
        "metrics": collect_metrics(
            args.namespace,
            args.pod,
            args.container,
        ),
        "historical_metrics": collect_historical_metrics(
            args.namespace,
            args.pod,
            args.container,
            start,
            end,
        ),
        "events": get_events(
            args.namespace,
            args.pod,
            start,
            end,
        ),
        "logs": get_logs(
            args.namespace,
            args.pod,
            args.container,
        ),
        "previous_logs": get_logs(
            args.namespace,
            args.pod,
            args.container,
            previous=True,
        ),
    }

    with open(args.output, "w", encoding="utf-8") as file:
        json.dump(
            context,
            file,
            ensure_ascii=False,
            indent=2,
            default=str,
        )

    print(f"Context saved: {args.output}")
    print(json.dumps(
        context["metrics"],
        indent=2,
    ))


if __name__ == "__main__":
    main()

