"""
Metrics collection system for comprehensive system observability.

This module provides centralized metrics collection, aggregation, and export
capabilities for monitoring system performance and health.
"""

import time
import asyncio
import logging
from typing import Dict, Any, List, Optional, Union, Callable
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
import json

logger = logging.getLogger(__name__)

class MetricType(Enum):
    """Types of metrics that can be collected."""
    COUNTER = "counter"
    GAUGE = "gauge"
    HISTOGRAM = "histogram"
    SUMMARY = "summary"

@dataclass
class MetricValue:
    """Individual metric value with metadata."""
    value: Union[int, float]
    timestamp: datetime
    labels: Dict[str, str] = field(default_factory=dict)
    
    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for serialization."""
        return {
            "value": self.value,
            "timestamp": self.timestamp.isoformat(),
            "labels": self.labels
        }

class Counter:
    """Counter metric - monotonically increasing values."""
    
    def __init__(self, name: str, description: str = ""):
        self.name = name
        self.description = description
        self.value = 0
        self.created_at = datetime.utcnow()
        self._lock = asyncio.Lock()
    
    async def increment(self, amount: Union[int, float] = 1, labels: Optional[Dict[str, str]] = None):
        """Increment counter by amount."""
        async with self._lock:
            self.value += amount
    
    async def get_value(self) -> MetricValue:
        """Get current counter value."""
        async with self._lock:
            return MetricValue(
                value=self.value,
                timestamp=datetime.utcnow(),
                labels={"metric_type": "counter"}
            )
    
    async def reset(self):
        """Reset counter to zero."""
        async with self._lock:
            self.value = 0

class Gauge:
    """Gauge metric - values that can go up and down."""
    
    def __init__(self, name: str, description: str = ""):
        self.name = name
        self.description = description
        self.value = 0.0
        self.created_at = datetime.utcnow()
        self._lock = asyncio.Lock()
    
    async def set(self, value: Union[int, float], labels: Optional[Dict[str, str]] = None):
        """Set gauge to specific value."""
        async with self._lock:
            self.value = value
    
    async def increment(self, amount: Union[int, float] = 1):
        """Increment gauge by amount."""
        async with self._lock:
            self.value += amount
    
    async def decrement(self, amount: Union[int, float] = 1):
        """Decrement gauge by amount."""
        async with self._lock:
            self.value -= amount
    
    async def get_value(self) -> MetricValue:
        """Get current gauge value."""
        async with self._lock:
            return MetricValue(
                value=self.value,
                timestamp=datetime.utcnow(),
                labels={"metric_type": "gauge"}
            )

class Histogram:
    """Histogram metric - distribution of values."""
    
    def __init__(self, name: str, description: str = "", buckets: Optional[List[float]] = None):
        self.name = name
        self.description = description
        self.buckets = buckets or [0.1, 0.5, 1.0, 2.5, 5.0, 10.0, 25.0, 50.0, 100.0]
        self.bucket_counts = {bucket: 0 for bucket in self.buckets}
        self.bucket_counts["inf"] = 0
        self.count = 0
        self.sum = 0.0
        self.created_at = datetime.utcnow()
        self._lock = asyncio.Lock()
    
    async def observe(self, value: Union[int, float], labels: Optional[Dict[str, str]] = None):
        """Observe a value for the histogram."""
        async with self._lock:
            self.count += 1
            self.sum += value
            
            # Update bucket counts
            for bucket in self.buckets:
                if value <= bucket:
                    self.bucket_counts[bucket] += 1
            
            # Always increment infinity bucket
            self.bucket_counts["inf"] += 1
    
    async def get_value(self) -> Dict[str, Any]:
        """Get histogram statistics."""
        async with self._lock:
            return {
                "count": self.count,
                "sum": self.sum,
                "buckets": self.bucket_counts.copy(),
                "avg": self.sum / self.count if self.count > 0 else 0.0,
                "timestamp": datetime.utcnow().isoformat()
            }

class Summary:
    """Summary metric - quantiles over sliding time window."""
    
    def __init__(self, name: str, description: str = "", max_age: int = 600):
        self.name = name
        self.description = description
        self.max_age = max_age  # seconds
        self.values = deque()
        self.created_at = datetime.utcnow()
        self._lock = asyncio.Lock()
    
    async def observe(self, value: Union[int, float], labels: Optional[Dict[str, str]] = None):
        """Observe a value for the summary."""
        async with self._lock:
            now = time.time()
            self.values.append((now, value))
            
            # Remove old values
            cutoff = now - self.max_age
            while self.values and self.values[0][0] < cutoff:
                self.values.popleft()
    
    async def get_value(self) -> Dict[str, Any]:
        """Get summary statistics."""
        async with self._lock:
            if not self.values:
                return {
                    "count": 0,
                    "sum": 0.0,
                    "quantiles": {},
                    "timestamp": datetime.utcnow().isoformat()
                }
            
            values = [v[1] for v in self.values]
            values.sort()
            
            count = len(values)
            total = sum(values)
            
            # Calculate quantiles
            quantiles = {}
            for q in [0.5, 0.9, 0.95, 0.99]:
                index = int(q * count)
                if index < count:
                    quantiles[f"q{q}"] = values[index]
            
            return {
                "count": count,
                "sum": total,
                "quantiles": quantiles,
                "min": min(values),
                "max": max(values),
                "avg": total / count,
                "timestamp": datetime.utcnow().isoformat()
            }

class MetricsCollector:
    """Central metrics collection and management system."""
    
    def __init__(self, namespace: str = "agentflow"):
        self.namespace = namespace
        self.metrics: Dict[str, Union[Counter, Gauge, Histogram, Summary]] = {}
        self.custom_metrics: Dict[str, Any] = {}
        self._lock = asyncio.Lock()
        
        # Built-in system metrics
        self._setup_system_metrics()
        
        logger.info(f"MetricsCollector initialized for namespace: {namespace}")
    
    def _setup_system_metrics(self):
        """Setup built-in system metrics."""
        # Execution metrics
        self.execution_counter = Counter("executions_total", "Total number of executions")
        self.execution_duration = Histogram("execution_duration_seconds", "Execution duration in seconds")
        self.execution_errors = Counter("execution_errors_total", "Total number of execution errors")
        
        # LLM metrics
        self.llm_requests = Counter("llm_requests_total", "Total number of LLM requests")
        self.llm_tokens = Counter("llm_tokens_total", "Total number of LLM tokens used")
        self.llm_cost = Counter("llm_cost_total", "Total LLM cost in USD")
        
        # System metrics
        self.active_connections = Gauge("active_connections", "Number of active connections")
        self.memory_usage = Gauge("memory_usage_bytes", "Memory usage in bytes")
        self.cpu_usage = Gauge("cpu_usage_percent", "CPU usage percentage")
        
        # Register built-in metrics
        self.metrics.update({
            "executions_total": self.execution_counter,
            "execution_duration_seconds": self.execution_duration,
            "execution_errors_total": self.execution_errors,
            "llm_requests_total": self.llm_requests,
            "llm_tokens_total": self.llm_tokens,
            "llm_cost_total": self.llm_cost,
            "active_connections": self.active_connections,
            "memory_usage_bytes": self.memory_usage,
            "cpu_usage_percent": self.cpu_usage
        })
    
    async def create_counter(self, name: str, description: str = "") -> Counter:
        """Create a new counter metric."""
        async with self._lock:
            if name in self.metrics:
                raise ValueError(f"Metric '{name}' already exists")
            
            counter = Counter(name, description)
            self.metrics[name] = counter
            return counter
    
    async def create_gauge(self, name: str, description: str = "") -> Gauge:
        """Create a new gauge metric."""
        async with self._lock:
            if name in self.metrics:
                raise ValueError(f"Metric '{name}' already exists")
            
            gauge = Gauge(name, description)
            self.metrics[name] = gauge
            return gauge
    
    async def create_histogram(self, name: str, description: str = "", buckets: Optional[List[float]] = None) -> Histogram:
        """Create a new histogram metric."""
        async with self._lock:
            if name in self.metrics:
                raise ValueError(f"Metric '{name}' already exists")
            
            histogram = Histogram(name, description, buckets)
            self.metrics[name] = histogram
            return histogram
    
    async def create_summary(self, name: str, description: str = "", max_age: int = 600) -> Summary:
        """Create a new summary metric."""
        async with self._lock:
            if name in self.metrics:
                raise ValueError(f"Metric '{name}' already exists")
            
            summary = Summary(name, description, max_age)
            self.metrics[name] = summary
            return summary
    
    async def get_metric(self, name: str) -> Optional[Union[Counter, Gauge, Histogram, Summary]]:
        """Get a metric by name."""
        async with self._lock:
            return self.metrics.get(name)
    
    async def record_execution(self, duration: float, success: bool, error_type: Optional[str] = None):
        """Record execution metrics."""
        await self.execution_counter.increment()
        await self.execution_duration.observe(duration)
        
        if not success:
            await self.execution_errors.increment()
    
    async def record_llm_usage(self, tokens: int, cost: float):
        """Record LLM usage metrics."""
        await self.llm_requests.increment()
        await self.llm_tokens.increment(tokens)
        await self.llm_cost.increment(cost)
    
    async def set_custom_metric(self, name: str, value: Any, labels: Optional[Dict[str, str]] = None):
        """Set a custom metric value."""
        async with self._lock:
            self.custom_metrics[name] = {
                "value": value,
                "labels": labels or {},
                "timestamp": datetime.utcnow().isoformat()
            }
    
    async def get_all_metrics(self) -> Dict[str, Any]:
        """Get all metric values."""
        async with self._lock:
            result = {}
            
            # Get built-in metrics
            for name, metric in self.metrics.items():
                if isinstance(metric, (Counter, Gauge)):
                    result[name] = (await metric.get_value()).to_dict()
                elif isinstance(metric, (Histogram, Summary)):
                    result[name] = await metric.get_value()
            
            # Add custom metrics
            result.update(self.custom_metrics)
            
            return {
                "namespace": self.namespace,
                "metrics": result,
                "timestamp": datetime.utcnow().isoformat()
            }
    
    async def export_prometheus(self) -> str:
        """Export metrics in Prometheus format."""
        lines = []
        
        async with self._lock:
            for name, metric in self.metrics.items():
                if isinstance(metric, Counter):
                    value = await metric.get_value()
                    lines.append(f"# HELP {name} {metric.description}")
                    lines.append(f"# TYPE {name} counter")
                    lines.append(f"{name} {value.value}")
                
                elif isinstance(metric, Gauge):
                    value = await metric.get_value()
                    lines.append(f"# HELP {name} {metric.description}")
                    lines.append(f"# TYPE {name} gauge")
                    lines.append(f"{name} {value.value}")
                
                elif isinstance(metric, Histogram):
                    data = await metric.get_value()
                    lines.append(f"# HELP {name} {metric.description}")
                    lines.append(f"# TYPE {name} histogram")
                    
                    for bucket, count in data["buckets"].items():
                        if bucket == "inf":
                            lines.append(f"{name}_bucket{{le=\"+Inf\"}} {count}")
                        else:
                            lines.append(f"{name}_bucket{{le=\"{bucket}\"}} {count}")
                    
                    lines.append(f"{name}_count {data['count']}")
                    lines.append(f"{name}_sum {data['sum']}")
        
        return "\n".join(lines)
    
    async def export_json(self) -> str:
        """Export metrics in JSON format."""
        metrics = await self.get_all_metrics()
        return json.dumps(metrics, indent=2)
    
    async def reset_all_metrics(self):
        """Reset all metrics."""
        async with self._lock:
            for metric in self.metrics.values():
                if isinstance(metric, Counter):
                    await metric.reset()
            
            self.custom_metrics.clear()
            logger.info("All metrics reset")
    
    def list_metrics(self) -> List[str]:
        """List all metric names."""
        return list(self.metrics.keys()) + list(self.custom_metrics.keys())

# Global metrics collector instance
global_metrics_collector = MetricsCollector()

# Convenience functions
async def record_execution_metrics(duration: float, success: bool, error_type: Optional[str] = None):
    """Record execution metrics globally."""
    await global_metrics_collector.record_execution(duration, success, error_type)

async def record_llm_metrics(tokens: int, cost: float):
    """Record LLM metrics globally."""
    await global_metrics_collector.record_llm_usage(tokens, cost)

async def set_custom_metric(name: str, value: Any, labels: Optional[Dict[str, str]] = None):
    """Set custom metric globally."""
    await global_metrics_collector.set_custom_metric(name, value, labels)

async def get_all_metrics() -> Dict[str, Any]:
    """Get all metrics globally."""
    return await global_metrics_collector.get_all_metrics()

async def export_prometheus() -> str:
    """Export metrics in Prometheus format globally."""
    return await global_metrics_collector.export_prometheus()

async def export_json() -> str:
    """Export metrics in JSON format globally."""
    return await global_metrics_collector.export_json() 