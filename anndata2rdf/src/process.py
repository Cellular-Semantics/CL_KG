import glob
import logging
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field
from multiprocessing import get_context

from csv_parser import generate_author_cell_type_config, write_yaml_file
from generate_rdf import generate_rdf_graph
from pull_anndata import delete_file, get_dataset_dict, get_dataset_id_from_link

# A fixed name rather than __name__, which is "__mp_main__" in spawned workers.
logger = logging.getLogger("process")

PIPELINE_LOGGERS = (
    "process",
    "csv_parser",
    "pull_anndata",
    "generate_rdf",
    "bitmap_builder",
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_DIR = os.path.join(BASE_DIR, "config")
CURATED_DATA_DIR = os.path.join(BASE_DIR, "curated_data")
GRAPH_DIR = os.path.join(BASE_DIR, "graph")
BITMAP_DIR = os.path.join(BASE_DIR, "bitmaps")

CXG_AUTHOR_CELL_TYPE_CONFIG = "cxg_author_cell_type.yaml"

LOG_FORMAT = "%(asctime)s - %(dataset)s - %(name)s - %(levelname)s - %(message)s"
#: pandasaurus-cxg and pandasaurus each log through one logger, with their own handlers, and
#: don't propagate.
PANDASAURUS_LOGGERS = ("pandasaurus_cxg.utils.logging_config", "pandasaurus.utils.logging_config")

#: Datasets processed at once, each in its own process. 1 runs them one by one, in this process.
WORKERS_ENV = "ANNDATA2RDF_WORKERS"
DEFAULT_WORKERS = 4

#: The dataset being processed, added to every log record as %(dataset)s ("-" outside one).
_current_dataset = "-"
_record_factory_installed = False


def _install_dataset_record_factory() -> None:
    """Give every log record a 'dataset' attribute, whichever handler formats it."""
    global _record_factory_installed
    if _record_factory_installed:
        return
    previous_factory = logging.getLogRecordFactory()

    def factory(*args, **kwargs):
        record = previous_factory(*args, **kwargs)
        record.dataset = _current_dataset
        return record

    logging.setLogRecordFactory(factory)
    _record_factory_installed = True


def configure_logging() -> None:
    """Configure logging once for the whole pipeline, in the main process and in each worker.

    Third-party libraries stay at WARNING; this package's modules log at INFO. Every line
    names the dataset it belongs to, so lines from parallel workers can be told apart.
    """
    _install_dataset_record_factory()
    logging.basicConfig(level=logging.WARNING, format=LOG_FORMAT, stream=sys.stdout)
    for name in PIPELINE_LOGGERS:
        logging.getLogger(name).setLevel(logging.INFO)
    # pandasaurus-cxg's and pandasaurus' own handlers (added when they are imported) get the same
    # format, so their lines, such as what each remote read fetched, also name their dataset.
    for name in PANDASAURUS_LOGGERS:
        for handler in logging.getLogger(name).handlers:
            handler.setFormatter(logging.Formatter(LOG_FORMAT))


@dataclass(frozen=True)
class DatasetJob:
    """Everything needed to build one dataset's graph and bitmaps."""

    matrix_id: str
    dataset_url: str
    author_cell_types: list[str]
    dataset_metadata: dict = field(default_factory=dict)
    graph_dir: str = GRAPH_DIR
    bitmap_dir: str = BITMAP_DIR

    @property
    def rdf_output_path(self) -> str:
        """Graph path without the .owl extension: <matrix_id>__<download_id>."""
        download_id = get_dataset_id_from_link(self.dataset_url)
        return os.path.join(self.graph_dir, f"{self.matrix_id}__{download_id}")

    def graph_exists(self) -> bool:
        return os.path.exists(self.rdf_output_path + ".owl")


@dataclass(frozen=True)
class DatasetResult:
    matrix_id: str
    status: str  # "done", "skipped" or "failed"
    seconds: float = 0.0
    error: str = ""


def remove_stale_graphs(graph_dir: str, matrix_id: str, current_graph_path: str) -> None:
    """Delete every '<matrix_id>__*.owl' graph in graph_dir except current_graph_path.

    Called only after the current graph has been written, so a failed read or
    generation never leaves a dataset without a graph.
    """
    if not os.path.exists(current_graph_path):
        logger.warning(
            f"Expected RDF graph '{current_graph_path}' was not written; "
            f"keeping previous graph versions for {matrix_id}."
        )
        return
    current = os.path.abspath(current_graph_path)
    for path in glob.glob(os.path.join(graph_dir, f"{matrix_id}__*.owl")):
        if os.path.abspath(path) != current:
            delete_file(path)


def process_dataset(job: DatasetJob) -> DatasetResult:
    """Build one dataset's graph and bitmaps; never raises for a failure of the dataset.

    pandasaurus-cxg reads only obs, uns and the var index from the URL, over HTTP range
    requests, in memory: nothing is downloaded or written for the dataset except its graph
    and bitmaps. Runs in a worker process when datasets are processed in parallel.
    """
    global _current_dataset
    _current_dataset = job.matrix_id
    started = time.monotonic()
    try:
        rdf_output_path = job.rdf_output_path
        if job.graph_exists():
            logger.info(f"RDF graph '{rdf_output_path}' already exists. Skipping process.")
            return DatasetResult(job.matrix_id, "skipped")
        logger.info(rdf_output_path)
        generate_rdf_graph(
            job.dataset_url,
            job.author_cell_types,
            rdf_output_path,
            job.dataset_metadata,
            job.bitmap_dir,
        )
        remove_stale_graphs(job.graph_dir, job.matrix_id, rdf_output_path + ".owl")
        return DatasetResult(job.matrix_id, "done", time.monotonic() - started)
    except Exception as e:  # noqa: BLE001 - one failing dataset must not stop the others
        logger.exception(f"Failed to process dataset '{job.matrix_id}' ({job.dataset_url}).")
        error = f"{type(e).__name__}: {e}"[:500]
        return DatasetResult(job.matrix_id, "failed", time.monotonic() - started, error)
    finally:
        _current_dataset = "-"


def _log_progress(done: int, total: int, result: DatasetResult) -> None:
    logger.info(
        f"[{done}/{total}] {result.matrix_id} {result.status} {result.seconds:.1f} s"
        + (f": {result.error}" if result.error else "")
    )


def run_jobs(jobs: list[DatasetJob], workers: int) -> list[DatasetResult]:
    """Process jobs one by one (workers <= 1) or in a pool of spawned worker processes.

    Processes, not threads: h5py runs one read at a time per process, and remote reads in
    threads can deadlock on h5py's lock (pandasaurus_cxg#111). Datasets whose graph already
    exists are skipped here, without starting a worker for them.

    Raises:
        BrokenProcessPool: If a worker process dies (for example, killed for running out of
            memory). That is a problem with the run, not with one dataset.
    """
    results = []
    pending = []
    for job in jobs:
        if job.graph_exists():
            results.append(DatasetResult(job.matrix_id, "skipped"))
        else:
            pending.append(job)
    if results:
        logger.info(f"{len(results)} of {len(jobs)} graphs already exist; skipping them.")
    if not pending:
        return results

    total = len(pending)
    if workers <= 1:
        for done, job in enumerate(pending, 1):
            result = process_dataset(job)
            _log_progress(done, total, result)
            results.append(result)
        return results

    workers = min(workers, total)
    logger.info(f"Processing {total} datasets in {workers} worker processes.")
    with ProcessPoolExecutor(
        max_workers=workers, mp_context=get_context("spawn"), initializer=configure_logging
    ) as pool:
        futures = [pool.submit(process_dataset, job) for job in pending]
        for done, future in enumerate(as_completed(futures), 1):
            result = future.result()
            _log_progress(done, total, result)
            results.append(result)
    return results


def worker_count() -> int:
    """The number of worker processes, from ANNDATA2RDF_WORKERS (default 4, at least 1)."""
    value = os.environ.get(WORKERS_ENV, "").strip()
    if not value:
        return DEFAULT_WORKERS
    try:
        return max(1, int(value))
    except ValueError:
        raise SystemExit(f"{WORKERS_ENV} must be a whole number, not {value!r}.")


def log_summary(results: list[DatasetResult], seconds: float) -> None:
    counts = {status: 0 for status in ("done", "skipped", "failed")}
    for result in results:
        counts[result.status] += 1
    logger.info(
        f"Finished {len(results)} datasets in {seconds / 60:.1f} min: {counts['done']} built, "
        f"{counts['skipped']} skipped (graph exists), {counts['failed']} failed."
    )
    for result in results:
        if result.status == "failed":
            logger.error(f"Dataset {result.matrix_id} failed: {result.error}")
    if counts["failed"]:
        logger.error(
            f"{counts['failed']} dataset(s) failed and keep their previous graph and bitmaps, "
            "if any. See the errors above."
        )


def build_jobs(cxg_author_cell_type_yaml: list[dict]) -> list[DatasetJob]:
    jobs = []
    for matrix_id, dataset in get_dataset_dict(cxg_author_cell_type_yaml).items():
        jobs.append(
            DatasetJob(
                matrix_id=matrix_id,
                dataset_url=dataset.get("download_url"),
                author_cell_types=dataset.get("author_cell_type_list"),
                dataset_metadata={
                    "dataset_id": dataset.get("dataset_id"),
                    "dataset_version_id": dataset.get("dataset_version_id"),
                },
            )
        )
    return jobs


def main() -> int:
    """Build graphs and bitmaps for every configured dataset.

    Returns 0 even when some datasets fail: they keep their previous graph and bitmaps and
    are listed in the summary, so the rest of the pipeline can go on. Returns 1 only if the
    worker pool breaks.
    """
    configure_logging()
    started = time.monotonic()
    cxg_author_cell_type_yaml = generate_author_cell_type_config(CURATED_DATA_DIR)
    write_yaml_file(
        cxg_author_cell_type_yaml, os.path.join(CONFIG_DIR, CXG_AUTHOR_CELL_TYPE_CONFIG)
    )
    jobs = build_jobs(cxg_author_cell_type_yaml)
    try:
        results = run_jobs(jobs, worker_count())
    except BrokenProcessPool as e:
        logger.error(
            f"A worker process died ({e}); stopping. This is usually the machine running out "
            f"of memory: lower {WORKERS_ENV}."
        )
        return 1
    log_summary(results, time.monotonic() - started)
    return 0


if __name__ == "__main__":
    sys.exit(main())
