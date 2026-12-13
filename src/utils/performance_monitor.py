import asyncio
import time
import logging
from functools import wraps
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

class PerformanceMonitor:
    """Performance monitoring class"""
    
    def __init__(self):
        self.latency_records: Dict[str, List[float]] = {}
        self.start_times: Dict[str, float] = {}
    
    def start_timer(self, operation: str) -> None:
        """Start a timer"""
        self.start_times[operation] = time.perf_counter()
    
    def end_timer(self, operation: str) -> Optional[float]:
        """Stop the timer and record latency"""
        started = self.start_times.pop(operation, None)
        if started is None:
            return None

        elapsed = time.perf_counter() - started
        self._record_latency(operation, elapsed)
        return elapsed

    def _record_latency(self, operation: str, elapsed: float) -> None:
        if operation not in self.latency_records:
            self.latency_records[operation] = []
        
        self.latency_records[operation].append(elapsed)
        
        # Keep only the most recent 100 entries
        if len(self.latency_records[operation]) > 100:
            self.latency_records[operation].pop(0)
        
    def get_average_latency(self, operation: str) -> Optional[float]:
        """Compute average latency"""
        if operation not in self.latency_records or not self.latency_records[operation]:
            return None
        
        return sum(self.latency_records[operation]) / len(self.latency_records[operation])
    
    def get_metrics(self) -> Dict[str, Dict[str, float]]:
        """Return all metrics"""
        metrics = {}
        for operation, latencies in self.latency_records.items():
            if latencies:
                metrics[operation] = {
                    'average': sum(latencies) / len(latencies),
                    'min': min(latencies),
                    'max': max(latencies),
                    'count': len(latencies)
                }
        return metrics
    
    def log_metrics(self) -> None:
        """Log metrics"""
        metrics = self.get_metrics()
        for operation, stats in metrics.items():
            logger.info(
                f"Performance metrics for {operation}: "
                f"avg={stats['average']:.3f}s, "
                f"min={stats['min']:.3f}s, "
                f"max={stats['max']:.3f}s, "
                f"count={stats['count']}"
            )

# Global instance
performance_monitor = PerformanceMonitor()

def measure_performance(operation_name: str):
    """Performance measurement decorator"""
    def decorator(func):
        @wraps(func)
        async def async_wrapper(*args, **kwargs):
            started = time.perf_counter()
            try:
                return await func(*args, **kwargs)
            finally:
                elapsed = time.perf_counter() - started
                performance_monitor._record_latency(operation_name, elapsed)
                logger.debug("%s took %.3fs", operation_name, elapsed)
        
        @wraps(func)
        def sync_wrapper(*args, **kwargs):
            started = time.perf_counter()
            try:
                return func(*args, **kwargs)
            finally:
                elapsed = time.perf_counter() - started
                performance_monitor._record_latency(operation_name, elapsed)
                logger.debug("%s took %.3fs", operation_name, elapsed)
        
        if asyncio.iscoroutinefunction(func):
            return async_wrapper
        else:
            return sync_wrapper
    
    return decorator
