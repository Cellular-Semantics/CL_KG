"""Per-step result reporting.

Failures never stop the pipeline (every step is safe to re-run), but they must
be visible: each step returns a StepReport and pipeline_mapper logs a summary.
"""
import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field


@dataclass
class BatchResult:
    """Outcome of sending one SPARQL update batch."""

    statements: int = 0  # statements in the request that was sent
    skipped: int = 0  # invalid items dropped before sending
    error: str | None = None  # set when the request failed or was rejected


@dataclass
class StepReport:
    step: str
    batches_ok: int = 0
    statements_ok: int = 0
    skipped: int = 0
    failures: list[str] = field(default_factory=list)
    seconds: float = 0.0  # wall time of the whole step, set by pipeline_mapper
    phases: dict[str, float] = field(default_factory=dict)  # wall time per named phase

    @property
    def ok(self) -> bool:
        return not self.failures

    def add_batch(self, batch_no: int, result: BatchResult) -> None:
        self.skipped += result.skipped
        if result.error:
            self.failures.append(f"batch {batch_no}: {result.error}")
        elif result.statements:
            self.batches_ok += 1
            self.statements_ok += result.statements

    def fail(self, message: str) -> None:
        self.failures.append(message)

    @contextmanager
    def phase(self, name: str) -> Iterator[None]:
        """Time a block of the step; repeated names accumulate."""
        start = time.perf_counter()
        try:
            yield
        finally:
            self.phases[name] = self.phases.get(name, 0.0) + time.perf_counter() - start

    def log_summary(self, logger: logging.Logger) -> None:
        summary = (
            f"[{self.step}] {self.batches_ok} batch(es) / {self.statements_ok} "
            f"statement(s) written, {self.skipped} invalid item(s) skipped, "
            f"{len(self.failures)} failure(s) in {self.seconds:.1f} s"
        )
        if self.phases:
            summary += " (" + ", ".join(f"{k} {v:.1f} s" for k, v in self.phases.items()) + ")"
        if self.ok:
            logger.info(summary)
            return
        logger.error(summary)
        for failure in self.failures:
            logger.error(f"[{self.step}]   {failure}")
