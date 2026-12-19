import logging

import pytest

import process
from process import (
    DatasetJob,
    DatasetResult,
    process_dataset,
    remove_stale_graphs,
    run_jobs,
)


def _touch(directory, name):
    path = directory / name
    path.write_text("")
    return path


def test_removes_all_other_versions_of_the_dataset(tmp_path):
    old_1 = _touch(tmp_path, "m1__old1.owl")
    old_2 = _touch(tmp_path, "m1__old2.owl")
    current = _touch(tmp_path, "m1__new.owl")
    other_dataset = _touch(tmp_path, "m2__any.owl")

    remove_stale_graphs(str(tmp_path), "m1", str(current))

    assert not old_1.exists()
    assert not old_2.exists()
    assert current.exists()
    assert other_dataset.exists()


def test_keeps_previous_versions_when_current_graph_missing(tmp_path):
    old = _touch(tmp_path, "m1__old.owl")

    remove_stale_graphs(str(tmp_path), "m1", str(tmp_path / "m1__new.owl"))

    assert old.exists()


# --- processing datasets (CL_KG #149) ---------------------------------------------------

URL = "https://datasets.cellxgene.cziscience.com/{}.h5ad"
DOWNLOAD_ID = "08d1e00f-57d4-43ed-86d6-b6b63f54c244"
OTHER_ID = "11111111-2222-3333-4444-555555555555"


def _job(tmp_path, matrix_id="m1", download_id=DOWNLOAD_ID, url=None):
    return DatasetJob(
        matrix_id=matrix_id,
        dataset_url=url or URL.format(download_id),
        author_cell_types=["cell_type"],
        dataset_metadata={"dataset_id": "d", "dataset_version_id": download_id},
        graph_dir=str(tmp_path),
        bitmap_dir=str(tmp_path / "bitmaps"),
    )


def test_process_dataset_skips_existing_graph(tmp_path, monkeypatch):
    _touch(tmp_path, f"m1__{DOWNLOAD_ID}.owl")
    monkeypatch.setattr(process, "generate_rdf_graph", pytest.fail)

    assert process_dataset(_job(tmp_path)) == DatasetResult("m1", "skipped")


def test_process_dataset_reads_the_url_and_removes_stale_graphs(tmp_path, monkeypatch):
    stale = _touch(tmp_path, f"m1__{OTHER_ID}.owl")
    calls = []

    def fake_generate(path, author_cell_types, output_path, metadata, bitmap_dir):
        calls.append((path, author_cell_types, output_path, metadata, bitmap_dir))
        (tmp_path / f"{output_path}.owl").write_text("")

    monkeypatch.setattr(process, "generate_rdf_graph", fake_generate)
    job = _job(tmp_path)

    result = process_dataset(job)

    assert result.status == "done"
    assert calls == [
        (
            URL.format(DOWNLOAD_ID),  # the URL itself: nothing is downloaded
            ["cell_type"],
            str(tmp_path / f"m1__{DOWNLOAD_ID}"),
            job.dataset_metadata,
            str(tmp_path / "bitmaps"),
        )
    ]
    assert not stale.exists()


def test_process_dataset_reports_a_failure_without_raising(tmp_path, monkeypatch):
    stale = _touch(tmp_path, f"m1__{OTHER_ID}.owl")

    def failing_generate(*args):
        raise RuntimeError("Census is down")

    monkeypatch.setattr(process, "generate_rdf_graph", failing_generate)

    result = process_dataset(_job(tmp_path))

    assert result.status == "failed"
    assert result.error == "RuntimeError: Census is down"
    assert stale.exists()  # the previous graph is kept
    assert process._current_dataset == "-"


@pytest.mark.parametrize("workers", [1, 2])
def test_run_jobs_reports_every_dataset(tmp_path, workers):
    # No network: one graph already exists, and the other dataset's "URL" is a missing
    # local file, so it fails fast. With 2 workers this runs a real spawn pool.
    _touch(tmp_path, f"m1__{DOWNLOAD_ID}.owl")
    missing = tmp_path / f"{OTHER_ID}.h5ad"
    jobs = [_job(tmp_path), _job(tmp_path, "m2", OTHER_ID, url=str(missing))]

    results = {r.matrix_id: r for r in run_jobs(jobs, workers)}

    assert results["m1"] == DatasetResult("m1", "skipped")
    assert results["m2"].status == "failed"
    assert results["m2"].error
    assert not list(tmp_path.glob("m2__*.owl"))


def test_log_records_name_the_dataset(tmp_path, monkeypatch, caplog):
    process._install_dataset_record_factory()
    seen = []

    def fake_generate(*args):
        logging.getLogger("generate_rdf").warning("inside")
        seen.append(process._current_dataset)
        raise RuntimeError("stop")

    monkeypatch.setattr(process, "generate_rdf_graph", fake_generate)
    with caplog.at_level(logging.INFO):
        logging.getLogger("generate_rdf").warning("outside")
        process_dataset(_job(tmp_path, "m9"))

    datasets = {r.getMessage(): r.dataset for r in caplog.records}
    assert datasets["outside"] == "-"
    assert datasets["inside"] == "m9"
    assert seen == ["m9"]


def test_pandasaurus_log_lines_name_the_dataset(tmp_path, monkeypatch):
    import io

    from pandasaurus_cxg.utils.logging_config import configure_logger

    pandasaurus_logger = configure_logger()  # its own handlers, as in the pipeline
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    monkeypatch.setattr(pandasaurus_logger, "handlers", [handler])

    def fake_generate(*args):
        pandasaurus_logger.info("Read obs and uns")
        raise RuntimeError("stop")

    monkeypatch.setattr(process, "generate_rdf_graph", fake_generate)
    process.configure_logging()
    process_dataset(_job(tmp_path, "m7"))

    assert " - m7 - pandasaurus_cxg.utils.logging_config - INFO - Read obs and uns" in (
        stream.getvalue()
    )


@pytest.mark.parametrize("value, expected", [("", 4), ("1", 1), ("8", 8), ("0", 1)])
def test_worker_count(monkeypatch, value, expected):
    monkeypatch.setenv(process.WORKERS_ENV, value)

    assert process.worker_count() == expected


def test_worker_count_rejects_non_numbers(monkeypatch):
    monkeypatch.setenv(process.WORKERS_ENV, "four")

    with pytest.raises(SystemExit):
        process.worker_count()
