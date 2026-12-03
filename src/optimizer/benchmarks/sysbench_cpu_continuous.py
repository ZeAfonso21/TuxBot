"""Long-lived sysbench CPU execution with fresh periodic reports per window."""

from collections import deque
import json
from pathlib import Path
import re
import subprocess
import threading
import time

from ..benchmark import BenchmarkMetrics
from .sysbench import SysbenchBenchmark


CPU_REPORT = re.compile(r"\[\s*([\d.]+)s\s*\].*?\beps:\s*([\d.]+)")


class SysbenchCPUContinuousBenchmark(SysbenchBenchmark):
    """Start CPU work once; window calls only observe interval throughput."""

    def __init__(self, config):
        """Keep a bounded-by-consumption queue separate from the permanent raw log."""
        super().__init__(config)
        self.process = None
        self._reader = None
        self._samples = deque()
        self._lock = threading.Lock()
        self._reader_error = None

    def pre_execute(self):
        """Launch unlimited CPU work and continuously drain both output streams."""
        if self.process is not None:
            return self.process.poll() is None
        cmd = self._build_sysbench_command(0)
        cmd[-1:-1] = ["--events=0", "--report-interval=1"]
        log_path = Path(self.window_output_dir) / "sysbench_continuous.log"
        self._process_start = time.time()
        self.process = subprocess.Popen(
            ["stdbuf", "-oL", "-eL", *self._wrap_with_taskset(cmd)],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            start_new_session=True,
        )
        self._reader = threading.Thread(target=self._read_reports, args=(log_path,), daemon=True)
        self._reader.start()
        return True

    def _read_reports(self, log_path):
        """Archive all output while retaining timestamps and parsed interval rates."""
        try:
            with log_path.open("w") as log:
                for line in self.process.stdout:
                    log.write(line)
                    log.flush()
                    match = CPU_REPORT.search(line)
                    if match:
                        elapsed, eps = map(float, match.groups())
                        with self._lock:
                            self._samples.append({
                                "timestamp": self._process_start + elapsed,
                                "received_at": time.time(),
                                "throughput": eps,
                            })
        except Exception as exc:
            self._reader_error = exc

    def execute_window(self, window_number, duration):
        """Observe reports ending in this window; never restart the CPU process."""
        if self.process is None or self.process.poll() is not None:
            raise RuntimeError("Continuous sysbench CPU process is not running; inspect its raw log")
        start, end, deadline = self.measurement_window or (
            time.time(), time.time() + duration, time.monotonic() + duration,
        )
        self.start_system_measurement(window_number, duration)
        perf_info = self.collect_perf_metrics(window_number, duration)
        time.sleep(max(0, deadline - time.monotonic()))
        self.finalize_perf_metrics(window_number, perf_info)
        if self._reader_error:
            raise RuntimeError("Failed to read sysbench output") from self._reader_error
        if self.process.poll() is not None:
            raise RuntimeError("Sysbench CPU exited during measurement; inspect its raw log")
        with self._lock:
            samples = []
            while self._samples and self._samples[0]["timestamp"] <= end:
                sample = self._samples.popleft()
                if sample["timestamp"] > start:
                    samples.append(sample)
        if not samples:
            raise RuntimeError(f"No fresh sysbench CPU interval reports in window {window_number}")
        throughput = sum(sample["throughput"] for sample in samples) / len(samples)
        metrics = BenchmarkMetrics(throughput=throughput, goodput=throughput, extra_metrics={
            "window_start_time": start, "window_end_time": end,
            "intervals_aggregated": len(samples), "samples": samples,
        })
        self._populate_system_metrics(metrics, window_number, start, end)
        window_dir = Path(self.window_output_dir) / f"window_{window_number}"
        window_dir.mkdir(exist_ok=True)
        (window_dir / "metrics.json").write_text(json.dumps(metrics.__dict__, indent=2))
        return metrics

    def cleanup(self):
        """Reap the owned process and finish draining its output before returning."""
        if self.process is None:
            return
        self.process.terminate()
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=2)
        if self._reader:
            self._reader.join(timeout=5)
        if self.process.stdout:
            self.process.stdout.close()
        self.process = None
