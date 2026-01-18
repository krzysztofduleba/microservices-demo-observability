#!/usr/bin/env python3
"""
Trace Validator - Tool for validating distributed tracing context propagation
across services written in different languages.

This tool queries traces from Jaeger/Tempo and validates:
- Context propagation (trace_id consistency)
- Parent-child span relationships
- Service participation in traces
- Timing consistency

Exposes Prometheus metrics for monitoring trace quality.
"""

import argparse
import json
import os
import sys
import time
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional
from urllib.parse import urljoin

import requests
from prometheus_client import (
    Counter,
    Gauge,
    Histogram,
    start_http_server,
    REGISTRY,
)


# =============================================================================
# Prometheus Metrics Definitions
# =============================================================================

# Basic validation metrics
TRACES_TOTAL = Counter(
    "trace_validator_traces_total",
    "Total number of traces analyzed",
    ["status"],  # valid, invalid
)

ISSUES_TOTAL = Counter(
    "trace_validator_issues_total",
    "Total number of issues detected by type",
    ["type"],  # missing_service, broken_context, timing_error, orphan_span, multiple_roots, error_status
)

VALIDITY_RATE = Gauge(
    "trace_validator_validity_rate",
    "Current percentage of valid traces (0-100)",
)

# Context propagation metrics
PROPAGATION_TOTAL = Counter(
    "trace_validator_propagation_total",
    "Context propagation between service pairs",
    ["source", "target", "status"],  # status: success, failed
)

SERVICE_COVERAGE = Gauge(
    "trace_validator_service_coverage",
    "Whether a service appears in traces (1=present, 0=missing)",
    ["service"],
)

MISSING_SERVICE_TOTAL = Counter(
    "trace_validator_missing_service_total",
    "Number of times a service was missing from traces",
    ["service"],
)

# Trace quality metrics
SPANS_PER_TRACE = Histogram(
    "trace_validator_spans_per_trace",
    "Distribution of spans per trace",
    buckets=[1, 2, 5, 10, 20, 50, 100, 200, 500],
)

SERVICES_PER_TRACE = Histogram(
    "trace_validator_services_per_trace",
    "Distribution of unique services per trace",
    buckets=[1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 15, 20],
)

TRACE_DEPTH = Histogram(
    "trace_validator_trace_depth",
    "Depth of span tree in traces",
    buckets=[1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 15, 20],
)

# Operational metrics
RUN_DURATION = Histogram(
    "trace_validator_run_duration_seconds",
    "Duration of validation runs",
    buckets=[0.1, 0.5, 1, 2, 5, 10, 30, 60, 120],
)

LAST_RUN_TIMESTAMP = Gauge(
    "trace_validator_last_run_timestamp",
    "Unix timestamp of last validation run",
)

BACKEND_ERRORS_TOTAL = Counter(
    "trace_validator_backend_errors_total",
    "Errors communicating with tracing backend",
    ["error_type"],  # connection_error, timeout, parse_error, http_error
)

TRACES_FETCHED = Gauge(
    "trace_validator_traces_fetched",
    "Number of traces fetched in last run",
)

WARNINGS_TOTAL = Counter(
    "trace_validator_warnings_total",
    "Total number of warnings detected by type",
    ["type"],
)


# =============================================================================
# Data Classes
# =============================================================================

@dataclass
class Span:
    trace_id: str
    span_id: str
    parent_span_id: Optional[str]
    operation_name: str
    service_name: str
    start_time: int  # microseconds
    duration: int  # microseconds
    status_code: Optional[str] = None
    attributes: dict = field(default_factory=dict)


@dataclass
class Trace:
    trace_id: str
    spans: list[Span] = field(default_factory=list)

    @property
    def services(self) -> set[str]:
        return {span.service_name for span in self.spans}

    @property
    def root_span(self) -> Optional[Span]:
        for span in self.spans:
            if not span.parent_span_id:
                return span
        return None

    def calculate_depth(self) -> int:
        """Calculate the maximum depth of the span tree."""
        if not self.spans:
            return 0

        span_map = {span.span_id: span for span in self.spans}
        children_map: dict[str, list[str]] = {span.span_id: [] for span in self.spans}

        for span in self.spans:
            if span.parent_span_id and span.parent_span_id in span_map:
                children_map[span.parent_span_id].append(span.span_id)

        def get_depth(span_id: str) -> int:
            children = children_map.get(span_id, [])
            if not children:
                return 1
            return 1 + max(get_depth(child) for child in children)

        root_spans = [s for s in self.spans if not s.parent_span_id]
        if not root_spans:
            return 1

        return max(get_depth(root.span_id) for root in root_spans)


@dataclass
class ValidationResult:
    trace_id: str
    is_valid: bool
    issues: list[str] = field(default_factory=list)
    issue_types: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    warning_types: list[str] = field(default_factory=list)
    services_found: set[str] = field(default_factory=set)
    span_count: int = 0
    depth: int = 0


# =============================================================================
# Trace Validator
# =============================================================================

class TraceValidator:
    def __init__(self, backend_url: str, backend_type: str = "jaeger"):
        self.backend_url = backend_url.rstrip("/")
        self.backend_type = backend_type
        self.session = requests.Session()

    def fetch_traces(
        self,
        service: Optional[str] = None,
        operation: Optional[str] = None,
        limit: int = 20,
        lookback_minutes: int = 60,
    ) -> list[Trace]:
        """Fetch traces from the tracing backend."""
        try:
            if self.backend_type == "jaeger":
                return self._fetch_jaeger_traces(service, operation, limit, lookback_minutes)
            elif self.backend_type == "tempo":
                return self._fetch_tempo_traces(service, limit, lookback_minutes)
            else:
                raise ValueError(f"Unsupported backend type: {self.backend_type}")
        except requests.exceptions.ConnectionError as e:
            BACKEND_ERRORS_TOTAL.labels(error_type="connection_error").inc()
            print(f"Connection error: {e}", file=sys.stderr)
            return []
        except requests.exceptions.Timeout as e:
            BACKEND_ERRORS_TOTAL.labels(error_type="timeout").inc()
            print(f"Timeout error: {e}", file=sys.stderr)
            return []
        except requests.exceptions.HTTPError as e:
            BACKEND_ERRORS_TOTAL.labels(error_type="http_error").inc()
            print(f"HTTP error: {e}", file=sys.stderr)
            return []
        except Exception as e:
            BACKEND_ERRORS_TOTAL.labels(error_type="unknown").inc()
            print(f"Unknown error fetching traces: {e}", file=sys.stderr)
            return []

    def _fetch_jaeger_traces(
        self,
        service: Optional[str],
        operation: Optional[str],
        limit: int,
        lookback_minutes: int,
    ) -> list[Trace]:
        """Fetch traces from Jaeger API."""
        end_time = int(time.time() * 1_000_000)  # microseconds
        start_time = end_time - (lookback_minutes * 60 * 1_000_000)

        params = {
            "limit": limit,
            "start": start_time,
            "end": end_time,
        }

        if service:
            params["service"] = service
        if operation:
            params["operation"] = operation

        url = f"{self.backend_url}/api/traces"

        response = self.session.get(url, params=params, timeout=30)
        response.raise_for_status()
        data = response.json()

        traces = []
        for trace_data in data.get("data", []):
            trace = self._parse_jaeger_trace(trace_data)
            if trace:
                traces.append(trace)

        return traces

    def _parse_jaeger_trace(self, trace_data: dict) -> Optional[Trace]:
        """Parse Jaeger trace format."""
        try:
            trace_id = trace_data.get("traceID", "")
            spans = []

            # Build process map for service names
            processes = trace_data.get("processes", {})

            for span_data in trace_data.get("spans", []):
                process_id = span_data.get("processID", "")
                service_name = processes.get(process_id, {}).get("serviceName", "unknown")

                # Get parent span ID from references
                parent_span_id = None
                for ref in span_data.get("references", []):
                    if ref.get("refType") == "CHILD_OF":
                        parent_span_id = ref.get("spanID")
                        break

                # Extract status from tags
                status_code = None
                attributes = {}
                for tag in span_data.get("tags", []):
                    if tag.get("key") == "otel.status_code":
                        status_code = tag.get("value")
                    attributes[tag.get("key")] = tag.get("value")

                span = Span(
                    trace_id=trace_id,
                    span_id=span_data.get("spanID", ""),
                    parent_span_id=parent_span_id,
                    operation_name=span_data.get("operationName", ""),
                    service_name=service_name,
                    start_time=span_data.get("startTime", 0),
                    duration=span_data.get("duration", 0),
                    status_code=status_code,
                    attributes=attributes,
                )
                spans.append(span)

            return Trace(trace_id=trace_id, spans=spans)
        except Exception as e:
            BACKEND_ERRORS_TOTAL.labels(error_type="parse_error").inc()
            print(f"Error parsing trace: {e}", file=sys.stderr)
            return None

    def _fetch_tempo_traces(
        self,
        service: Optional[str],
        limit: int,
        lookback_minutes: int,
    ) -> list[Trace]:
        """Fetch traces from Tempo API using TraceQL."""
        end_time = int(time.time())
        start_time = end_time - (lookback_minutes * 60)

        # Build TraceQL query
        if service:
            query = f'{{resource.service.name="{service}"}}'
        else:
            query = "{}"

        params = {
            "q": query,
            "limit": limit,
            "start": start_time,
            "end": end_time,
        }

        url = f"{self.backend_url}/api/search"

        response = self.session.get(url, params=params, timeout=30)
        response.raise_for_status()
        data = response.json()

        traces = []
        for trace_meta in data.get("traces", []):
            trace_id = trace_meta.get("traceID", "")
            if trace_id:
                trace = self._fetch_tempo_trace_by_id(trace_id)
                if trace:
                    traces.append(trace)

        return traces

    def _fetch_tempo_trace_by_id(self, trace_id: str) -> Optional[Trace]:
        """Fetch a single trace from Tempo by ID."""
        url = f"{self.backend_url}/api/traces/{trace_id}"

        try:
            response = self.session.get(url, timeout=30)
            response.raise_for_status()
            data = response.json()
        except requests.RequestException as e:
            BACKEND_ERRORS_TOTAL.labels(error_type="http_error").inc()
            print(f"Error fetching trace {trace_id}: {e}", file=sys.stderr)
            return None

        # Tempo returns data in OTLP or Jaeger format
        if "batches" in data:
            return self._parse_otlp_trace(trace_id, data)
        else:
            # Fallback to Jaeger format
            return self._parse_jaeger_trace(data)

    def _parse_otlp_trace(self, trace_id: str, data: dict) -> Optional[Trace]:
        """Parse OTLP trace format from Tempo."""
        try:
            spans = []

            for batch in data.get("batches", []):
                resource = batch.get("resource", {})
                service_name = "unknown"

                for attr in resource.get("attributes", []):
                    if attr.get("key") == "service.name":
                        service_name = attr.get("value", {}).get("stringValue", "unknown")
                        break

                for scope_span in batch.get("scopeSpans", []):
                    for span_data in scope_span.get("spans", []):
                        span = Span(
                            trace_id=trace_id,
                            span_id=span_data.get("spanId", ""),
                            parent_span_id=span_data.get("parentSpanId") or None,
                            operation_name=span_data.get("name", ""),
                            service_name=service_name,
                            start_time=int(span_data.get("startTimeUnixNano", 0)) // 1000,
                            duration=(int(span_data.get("endTimeUnixNano", 0)) -
                                     int(span_data.get("startTimeUnixNano", 0))) // 1000,
                            status_code=span_data.get("status", {}).get("code"),
                            attributes={},
                        )
                        spans.append(span)

            return Trace(trace_id=trace_id, spans=spans)
        except Exception as e:
            BACKEND_ERRORS_TOTAL.labels(error_type="parse_error").inc()
            print(f"Error parsing OTLP trace: {e}", file=sys.stderr)
            return None

    def validate_trace(
        self,
        trace: Trace,
        expected_services: Optional[set[str]] = None,
    ) -> ValidationResult:
        """Validate a single trace for consistency."""
        result = ValidationResult(
            trace_id=trace.trace_id,
            is_valid=True,
            services_found=trace.services,
            span_count=len(trace.spans),
            depth=trace.calculate_depth(),
        )

        # Check 1: Verify all spans have the same trace_id
        for span in trace.spans:
            if span.trace_id != trace.trace_id:
                result.issues.append(
                    f"Span {span.span_id} has inconsistent trace_id: "
                    f"{span.trace_id} != {trace.trace_id}"
                )
                result.issue_types.append("broken_context")
                result.is_valid = False

        # Check 2: Verify parent-child relationships
        span_ids = {span.span_id for span in trace.spans}
        for span in trace.spans:
            if span.parent_span_id and span.parent_span_id not in span_ids:
                result.warnings.append(
                    f"Span {span.span_id} ({span.service_name}/{span.operation_name}) "
                    f"references missing parent span {span.parent_span_id}"
                )
                result.warning_types.append("orphan_span")

        # Check 3: Verify timing consistency
        span_map = {span.span_id: span for span in trace.spans}
        for span in trace.spans:
            if span.parent_span_id and span.parent_span_id in span_map:
                parent = span_map[span.parent_span_id]
                # Child should start after or at the same time as parent
                if span.start_time < parent.start_time:
                    result.warnings.append(
                        f"Span {span.span_id} ({span.service_name}) starts before "
                        f"parent span {parent.span_id} ({parent.service_name})"
                    )
                    result.warning_types.append("timing_error")
                # Child should end before or at the same time as parent ends
                child_end = span.start_time + span.duration
                parent_end = parent.start_time + parent.duration
                if child_end > parent_end + 1000:  # 1ms tolerance
                    result.warnings.append(
                        f"Span {span.span_id} ({span.service_name}) ends after "
                        f"parent span {parent.span_id} ({parent.service_name})"
                    )
                    result.warning_types.append("timing_error")

        # Check 4: Verify expected services are present
        if expected_services:
            missing = expected_services - trace.services
            if missing:
                result.issues.append(
                    f"Missing expected services in trace: {', '.join(sorted(missing))}"
                )
                result.issue_types.append("missing_service")
                result.is_valid = False
                # Track which services are missing
                for svc in missing:
                    MISSING_SERVICE_TOTAL.labels(service=svc).inc()

        # Check 5: Verify there's exactly one root span
        root_spans = [s for s in trace.spans if not s.parent_span_id]
        if len(root_spans) == 0:
            result.issues.append("No root span found (all spans have parents)")
            result.issue_types.append("orphan_span")
            result.is_valid = False
        elif len(root_spans) > 1:
            result.warnings.append(
                f"Multiple root spans found: {[s.span_id for s in root_spans]}"
            )
            result.warning_types.append("multiple_roots")

        # Check 6: Verify no error status codes
        for span in trace.spans:
            if span.status_code == "ERROR" or span.status_code == 2:  # 2 is ERROR in OTLP
                result.warnings.append(
                    f"Span {span.span_id} ({span.service_name}/{span.operation_name}) "
                    f"has ERROR status"
                )
                result.warning_types.append("error_status")

        return result

    def validate_cross_service_propagation(
        self,
        traces: list[Trace],
        expected_services: Optional[set[str]] = None,
    ) -> dict:
        """Validate context propagation across multiple services."""
        report = {
            "total_traces": len(traces),
            "valid_traces": 0,
            "invalid_traces": 0,
            "service_coverage": {},
            "propagation_matrix": {},
            "issues_summary": {},
            "trace_results": [],
        }

        all_services = set()
        service_pair_counts = {}
        failed_propagations = {}

        for trace in traces:
            result = self.validate_trace(trace, expected_services)

            # Record trace-level metrics
            SPANS_PER_TRACE.observe(result.span_count)
            SERVICES_PER_TRACE.observe(len(result.services_found))
            TRACE_DEPTH.observe(result.depth)

            if result.is_valid:
                report["valid_traces"] += 1
                TRACES_TOTAL.labels(status="valid").inc()
            else:
                report["invalid_traces"] += 1
                TRACES_TOTAL.labels(status="invalid").inc()

            # Record issue metrics
            for issue_type in result.issue_types:
                ISSUES_TOTAL.labels(type=issue_type).inc()

            # Record warning metrics
            for warning_type in result.warning_types:
                WARNINGS_TOTAL.labels(type=warning_type).inc()

            # Track service coverage
            all_services.update(result.services_found)
            for service in result.services_found:
                report["service_coverage"][service] = (
                    report["service_coverage"].get(service, 0) + 1
                )

            # Build propagation matrix (which services call which)
            span_map = {span.span_id: span for span in trace.spans}
            for span in trace.spans:
                if span.parent_span_id and span.parent_span_id in span_map:
                    parent = span_map[span.parent_span_id]
                    if parent.service_name != span.service_name:
                        pair = f"{parent.service_name} -> {span.service_name}"
                        service_pair_counts[pair] = service_pair_counts.get(pair, 0) + 1

                        # Record successful propagation
                        PROPAGATION_TOTAL.labels(
                            source=parent.service_name,
                            target=span.service_name,
                            status="success"
                        ).inc()

            # Check for failed propagations (orphan spans from different services)
            for span in trace.spans:
                if span.parent_span_id and span.parent_span_id not in span_map:
                    # This might indicate failed propagation
                    PROPAGATION_TOTAL.labels(
                        source="unknown",
                        target=span.service_name,
                        status="failed"
                    ).inc()

            # Collect issues
            for issue in result.issues:
                report["issues_summary"][issue] = (
                    report["issues_summary"].get(issue, 0) + 1
                )

            report["trace_results"].append({
                "trace_id": result.trace_id,
                "is_valid": result.is_valid,
                "span_count": result.span_count,
                "depth": result.depth,
                "services": sorted(result.services_found),
                "issues": result.issues,
                "warnings": result.warnings,
            })

        report["propagation_matrix"] = service_pair_counts
        report["all_services"] = sorted(all_services)

        # Update validity rate gauge
        if report["total_traces"] > 0:
            validity_rate = (report["valid_traces"] / report["total_traces"]) * 100
            VALIDITY_RATE.set(validity_rate)
        else:
            VALIDITY_RATE.set(0)

        # Update service coverage gauges
        if expected_services:
            for service in expected_services:
                if service in all_services:
                    SERVICE_COVERAGE.labels(service=service).set(1)
                else:
                    SERVICE_COVERAGE.labels(service=service).set(0)

        # Update traces fetched gauge
        TRACES_FETCHED.set(len(traces))

        return report


# =============================================================================
# Output Formatting
# =============================================================================

def print_report(report: dict, verbose: bool = False):
    """Print validation report to console."""
    print("\n" + "=" * 60)
    print("TRACE VALIDATION REPORT")
    print("=" * 60)

    print(f"\nTotal traces analyzed: {report['total_traces']}")
    print(f"Valid traces: {report['valid_traces']}")
    print(f"Invalid traces: {report['invalid_traces']}")

    if report['total_traces'] > 0:
        validity_rate = (report['valid_traces'] / report['total_traces']) * 100
        print(f"Validity rate: {validity_rate:.1f}%")

    print(f"\nServices discovered: {', '.join(report.get('all_services', []))}")

    print("\n--- Service Coverage ---")
    for service, count in sorted(
        report.get("service_coverage", {}).items(),
        key=lambda x: -x[1]
    ):
        print(f"  {service}: {count} traces")

    print("\n--- Context Propagation Matrix ---")
    if report.get("propagation_matrix"):
        for pair, count in sorted(
            report["propagation_matrix"].items(),
            key=lambda x: -x[1]
        ):
            print(f"  {pair}: {count} spans")
    else:
        print("  No cross-service propagation detected")

    if report.get("issues_summary"):
        print("\n--- Issues Summary ---")
        for issue, count in sorted(
            report["issues_summary"].items(),
            key=lambda x: -x[1]
        ):
            print(f"  [{count}x] {issue}")

    if verbose:
        print("\n--- Individual Trace Results ---")
        for tr in report.get("trace_results", []):
            status = "VALID" if tr["is_valid"] else "INVALID"
            print(f"\n  Trace {tr['trace_id'][:16]}... [{status}]")
            print(f"    Spans: {tr['span_count']}, Depth: {tr['depth']}")
            print(f"    Services: {', '.join(tr['services'])}")
            if tr["issues"]:
                print(f"    Issues:")
                for issue in tr["issues"]:
                    print(f"      - {issue}")
            if tr["warnings"]:
                print(f"    Warnings:")
                for warning in tr["warnings"]:
                    print(f"      - {warning}")

    print("\n" + "=" * 60)


# =============================================================================
# Main
# =============================================================================

def main():
    parser = argparse.ArgumentParser(
        description="Validate distributed tracing context propagation"
    )
    parser.add_argument(
        "--backend-url",
        default=os.environ.get("TRACING_BACKEND_URL", "http://localhost:16686"),
        help="URL of the tracing backend (Jaeger/Tempo)",
    )
    parser.add_argument(
        "--backend-type",
        choices=["jaeger", "tempo"],
        default=os.environ.get("TRACING_BACKEND_TYPE", "jaeger"),
        help="Type of tracing backend",
    )
    parser.add_argument(
        "--service",
        help="Filter traces by service name",
    )
    parser.add_argument(
        "--expected-services",
        nargs="+",
        help="List of services expected in each trace",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=int(os.environ.get("TRACE_LIMIT", "20")),
        help="Maximum number of traces to fetch",
    )
    parser.add_argument(
        "--lookback",
        type=int,
        default=int(os.environ.get("LOOKBACK_MINUTES", "60")),
        help="Lookback period in minutes",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Show detailed trace results",
    )
    parser.add_argument(
        "--output",
        "-o",
        choices=["text", "json"],
        default="text",
        help="Output format",
    )
    parser.add_argument(
        "--continuous",
        action="store_true",
        help="Run continuously with interval",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=int(os.environ.get("VALIDATION_INTERVAL", "60")),
        help="Interval in seconds for continuous mode",
    )
    parser.add_argument(
        "--metrics-port",
        type=int,
        default=int(os.environ.get("METRICS_PORT", "8080")),
        help="Port for Prometheus metrics endpoint",
    )
    parser.add_argument(
        "--no-metrics",
        action="store_true",
        help="Disable Prometheus metrics server",
    )

    args = parser.parse_args()

    # Start Prometheus metrics server
    if not args.no_metrics:
        print(f"Starting metrics server on port {args.metrics_port}...")
        start_http_server(args.metrics_port)

    validator = TraceValidator(args.backend_url, args.backend_type)

    expected_services = set(args.expected_services) if args.expected_services else None

    def run_validation():
        start_time = time.time()
        LAST_RUN_TIMESTAMP.set(start_time)

        print(f"\n[{datetime.now().isoformat()}] Fetching traces from {args.backend_url}...")
        traces = validator.fetch_traces(
            service=args.service,
            limit=args.limit,
            lookback_minutes=args.lookback,
        )

        if not traces:
            print("No traces found.")
            TRACES_FETCHED.set(0)
            VALIDITY_RATE.set(0)
            duration = time.time() - start_time
            RUN_DURATION.observe(duration)
            return {"total_traces": 0, "valid_traces": 0, "invalid_traces": 0}

        print(f"Found {len(traces)} traces. Validating...")

        report = validator.validate_cross_service_propagation(
            traces,
            expected_services=expected_services,
        )

        duration = time.time() - start_time
        RUN_DURATION.observe(duration)

        if args.output == "json":
            print(json.dumps(report, indent=2, default=str))
        else:
            print_report(report, verbose=args.verbose)

        print(f"\nValidation completed in {duration:.2f}s")
        print(f"Metrics available at http://localhost:{args.metrics_port}/metrics")

        return report

    if args.continuous:
        print(f"Running in continuous mode (interval: {args.interval}s)")
        print(f"Metrics endpoint: http://localhost:{args.metrics_port}/metrics")
        while True:
            try:
                run_validation()
                time.sleep(args.interval)
            except KeyboardInterrupt:
                print("\nStopped.")
                break
    else:
        report = run_validation()
        # Keep running for metrics scraping if not in no-metrics mode
        if not args.no_metrics:
            print("\nKeeping metrics server running. Press Ctrl+C to exit.")
            try:
                while True:
                    time.sleep(3600)
            except KeyboardInterrupt:
                print("\nStopped.")
        # Exit with error code if there are invalid traces
        if report.get("invalid_traces", 0) > 0:
            sys.exit(1)


if __name__ == "__main__":
    main()
