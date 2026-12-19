"""build_cluster_bitmaps gives the same bitmaps as the original per-cluster lookup (#150)."""

import os
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

import bitmap_builder
from bitmap_builder import (
    ClusterBitmapRecord,
    build_cluster_bitmaps,
    resolve_cluster_observation_joinids,
    write_roaring_bitmap,
)

DATASET, OTHER_DATASET, VERSION = "dataset-a", "dataset-b", "2025-11-08"


def reference_build(obs, records, census_by_key, output_dir):
    """The per-cluster algorithm build_cluster_bitmaps used before #150, kept as the oracle."""
    os.makedirs(output_dir, exist_ok=True)
    for record in records:
        if record.author_label_column not in obs.columns:
            continue
        cluster_joinids = resolve_cluster_observation_joinids(
            obs, record.author_label_column, record.author_label_value
        )
        if cluster_joinids.empty:
            continue
        joinid_map = census_by_key[(record.census_dataset_id, record.census_version)]
        matched_joinids = cluster_joinids[cluster_joinids.isin(joinid_map.index)]
        if matched_joinids.empty:
            continue
        soma_joinids = joinid_map.loc[matched_joinids].astype("int64").tolist()
        write_roaring_bitmap(record.node_iri, record.census_version, soma_joinids, output_dir)


def _record(n, column, value, dataset=DATASET):
    return ClusterBitmapRecord(
        node_iri=f"http://example.org/cluster-{n}",
        cluster_label=f"cluster {n}",
        author_label_column=column,
        author_label_value=value,
        census_dataset_id=dataset,
        census_version=VERSION,
    )


def _census(joinids, soma_joinids):
    return pd.Series(np.asarray(soma_joinids, dtype="int64"), index=pd.Index(joinids).astype(str))


def _obs():
    n = 2_000
    rng = np.random.default_rng(150)
    cell_type = pd.Categorical(
        rng.choice(["T cell", "B cell", "NK cell", None], size=n),
        categories=["T cell", "B cell", "NK cell", "unused category"],
    )
    joinids = [f"j{i}" for i in range(n)]
    joinids[10] = joinids[11]  # a duplicate observation_joinid in obs
    return pd.DataFrame(
        {
            "observation_joinid": joinids,
            "cell_type": cell_type,
            "leiden": rng.integers(0, 12, size=n),
            "score_bin": rng.choice([0.5, 1.0, 2.0], size=n),
            "subtype": rng.choice(["x", "y"], size=n),
        }
    )


def _records():
    return [
        _record(1, "cell_type", "T cell"),
        _record(2, "cell_type", "B cell"),
        _record(3, "cell_type", "nan"),  # cells with a missing label, as str() spells them
        _record(4, "cell_type", "unused category"),  # no cells
        _record(5, "cell_type", "not a label"),  # no cells
        _record(6, "leiden", "3"),  # integer column
        _record(7, "leiden", "11"),
        _record(8, "score_bin", "1.0"),  # float column
        _record(9, "missing_column", "T cell"),
        _record(10, "subtype", "x", dataset=OTHER_DATASET),  # not in Census at all
        _record(11, "cell_type", "NK cell"),
    ]


def _run_both(obs, census_by_key, tmp_path, monkeypatch):
    records = _records()
    monkeypatch.setattr(bitmap_builder, "iter_cluster_bitmap_records", lambda graph, ns: records)
    calls = []

    def fake_resolve(dataset_id, version):
        calls.append((dataset_id, version))
        return census_by_key[(dataset_id, version)]

    monkeypatch.setattr(bitmap_builder, "resolve_soma_joinids", fake_resolve)
    aea = SimpleNamespace(enricher_manager=SimpleNamespace(anndata=SimpleNamespace(obs=obs)))
    gg = SimpleNamespace(graph=object())

    expected_dir, actual_dir = tmp_path / "expected", tmp_path / "actual"
    reference_build(obs, records, census_by_key, str(expected_dir))
    count = build_cluster_bitmaps(aea, gg, str(actual_dir))
    return expected_dir, actual_dir, count, calls


def _assert_same_files(expected_dir, actual_dir):
    expected = sorted(os.listdir(expected_dir))
    assert sorted(os.listdir(actual_dir)) == expected
    assert expected, "the reference wrote no bitmaps; the case tests nothing"
    for name in expected:
        assert (actual_dir / name).read_bytes() == (expected_dir / name).read_bytes(), name


@pytest.mark.parametrize("duplicate_in_census", [False, True], ids=["unique", "duplicate"])
def test_bitmaps_byte_identical_to_per_cluster_lookup(tmp_path, monkeypatch, duplicate_in_census):
    obs = _obs()
    # Census holds most cells, in another order, with its own soma_joinids.
    in_census = [j for i, j in enumerate(obs["observation_joinid"]) if i % 7]
    census_joinids = list(reversed(in_census))
    soma = [100_000 + 3 * i for i in range(len(census_joinids))]
    if duplicate_in_census:
        census_joinids.append(census_joinids[0])
        soma.append(999_999)
    census_by_key = {
        (DATASET, VERSION): _census(census_joinids, soma),
        (OTHER_DATASET, VERSION): pd.Series(dtype="int64"),
    }

    expected_dir, actual_dir, count, _ = _run_both(obs, census_by_key, tmp_path, monkeypatch)

    _assert_same_files(expected_dir, actual_dir)
    assert count == len(os.listdir(expected_dir))


def test_cluster_without_census_matches_is_skipped(tmp_path, monkeypatch):
    obs = _obs()
    # Only cells labelled "T cell" are in Census: every other cluster has no matches.
    t_cells = obs.loc[obs["cell_type"] == "T cell", "observation_joinid"]
    census_by_key = {
        (DATASET, VERSION): _census(t_cells, range(len(t_cells))),
        (OTHER_DATASET, VERSION): pd.Series(dtype="int64"),
    }

    expected_dir, actual_dir, _, _ = _run_both(obs, census_by_key, tmp_path, monkeypatch)

    _assert_same_files(expected_dir, actual_dir)


def test_census_queried_once_per_dataset_and_version(tmp_path, monkeypatch):
    obs = _obs()
    census_by_key = {
        (DATASET, VERSION): _census(obs["observation_joinid"], range(len(obs))),
        (OTHER_DATASET, VERSION): pd.Series(dtype="int64"),
    }

    _, _, _, calls = _run_both(obs, census_by_key, tmp_path, monkeypatch)

    assert sorted(calls) == [(DATASET, VERSION), (OTHER_DATASET, VERSION)]


def test_census_not_queried_when_no_cluster_has_cells(tmp_path, monkeypatch):
    obs = _obs()
    records = [_record(1, "cell_type", "not a label"), _record(2, "missing_column", "x")]
    monkeypatch.setattr(bitmap_builder, "iter_cluster_bitmap_records", lambda graph, ns: records)

    def fail(*args):
        raise AssertionError("Census should not be queried")

    monkeypatch.setattr(bitmap_builder, "resolve_soma_joinids", fail)
    aea = SimpleNamespace(enricher_manager=SimpleNamespace(anndata=SimpleNamespace(obs=obs)))

    assert build_cluster_bitmaps(aea, SimpleNamespace(graph=object()), str(tmp_path)) == 0
    assert os.listdir(tmp_path) == []
