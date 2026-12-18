"""End-to-end: slim kidney h5ad -> pandasaurus-cxg graph -> cluster bitmaps (CL_KG #127).

Runs the real path a pandasaurus-cxg upgrade can break, with no network access:
Ubergraph answers come from tests/data/sparql_cassette.json (see sparql_cassette.py), and
the two Census lookups are stubbed. On a pandasaurus-cxg bump, see tests/data/README.md.
"""
import socket
from pathlib import Path

import anndata as ad
import numpy as np
import pandas as pd
import pytest
from pandasaurus_cxg.graph_generator import graph_generator
from pyroaring import BitMap
from rdflib import DCTERMS, OWL, RDF, RDFS, Graph, Literal, URIRef
from sparql_cassette import SparqlCassette, get_mode

import bitmap_builder
from bitmap_builder import (
    CELL_CLUSTER_CLASS,
    DEFAULT_GRAPH_NS,
    bitmap_filename,
    iter_cluster_bitmap_records,
)
from generate_rdf import generate_rdf_graph

DATA = Path(__file__).parent / "data"
FIXTURE = DATA / "kidney_slim.h5ad"  # built by tests/data/build_fixture.py
CASSETTE = DATA / "sparql_cassette.json"
EXPECTED_BITMAPS = DATA / "expected_bitmaps.txt"

AUTHOR_COLUMNS = ["class", "subclass.l1", "subclass.l2"]
DATASET_ID = "a12ccb9b-4fbe-457d-8590-ac78053259ef"
DATASET_VERSION_ID = "08d1e00f-57d4-43ed-86d6-b6b63f54c244"
CENSUS_VERSION = "2025-11-08"
# generate_rdf_graph's metadata fields that this dataset has (it has no 'organism' column)
METADATA_FIELDS = {"tissue", "disease", "development_stage", "sex", "assay", "self_reported_ethnicity"}

NS = DEFAULT_GRAPH_NS


def _no_network(*args, **kwargs):
    raise OSError("end-to-end test must not use the network (replay mode)")


@pytest.fixture(scope="module")
def obs():
    return ad.read_h5ad(FIXTURE).obs


@pytest.fixture(scope="module")
def pipeline_run(obs, tmp_path_factory):
    """Run generate_rdf_graph once; return (graph, bitmap directory)."""
    out = tmp_path_factory.mktemp("e2e")
    graph_stem, bitmap_dir = out / "kidney", out / "bitmaps"
    mode = get_mode()
    cassette = SparqlCassette(mode, path=str(CASSETTE))
    # Census stand-in: every cell of the dataset, soma_joinid = row number.
    census = pd.Series(
        np.arange(len(obs), dtype="int64"), index=obs["observation_joinid"].astype(str).values
    )

    with pytest.MonkeyPatch.context() as mp:
        cassette.install(mp)
        if mode == "replay":
            mp.setattr(socket.socket, "connect", _no_network)
        mp.setattr(graph_generator, "get_census_version_cached", lambda *a, **k: CENSUS_VERSION)
        mp.setattr(
            bitmap_builder,
            "resolve_soma_joinids",
            lambda dataset_id, version: census if dataset_id == DATASET_ID else pd.Series(dtype="int64"),
        )
        generate_rdf_graph(
            str(FIXTURE),
            list(AUTHOR_COLUMNS),  # a copy: pandasaurus-cxg appends 'cell_type' to the list
            str(graph_stem),
            {"dataset_id": DATASET_ID, "dataset_version_id": DATASET_VERSION_ID},
            str(bitmap_dir),
        )
    cassette.save()
    return Graph().parse(f"{graph_stem}.owl", format="xml"), bitmap_dir


def _expected_bitmaps() -> list[str]:
    return EXPECTED_BITMAPS.read_text().split()


def test_bitmaps_written_match_pinned_list(pipeline_run):
    # Checked on disk: generate_rdf_graph logs and swallows bitmap build errors.
    _, bitmap_dir = pipeline_run
    assert sorted(p.name for p in bitmap_dir.iterdir()) == _expected_bitmaps()


def test_every_pinned_bitmap_has_a_cluster_record(pipeline_run):
    """Catches renamed or reshaped pandasaurus-cxg predicates that bitmap_builder relies on."""
    graph, _ = pipeline_run
    records = list(iter_cluster_bitmap_records(graph, NS))
    assert sorted(bitmap_filename(r.node_iri, r.census_version) for r in records) == (
        _expected_bitmaps()
    )
    assert {r.author_label_column for r in records} <= set(AUTHOR_COLUMNS)
    assert {r.census_dataset_id for r in records} == {DATASET_ID}


def test_dataset_node_metadata(pipeline_run):
    graph, _ = pipeline_run
    datasets = {graph.value(c, DCTERMS.source) for c in graph.subjects(RDF.type, CELL_CLUSTER_CLASS)}
    assert len(datasets) == 1
    dataset = datasets.pop()
    assert graph.value(dataset, NS.census_dataset_id) == Literal(DATASET_ID)
    assert graph.value(dataset, NS.dataset_id) == Literal(DATASET_ID)
    assert graph.value(dataset, NS.dataset_version_id) == Literal(DATASET_VERSION_ID)
    assert graph.value(dataset, NS.census_version_cached) == Literal(CENSUS_VERSION)


def test_cluster_nodes_have_labels_and_author_columns(pipeline_run):
    """Each author cluster gets a bitmap; clusters from CxG's own cell_type column do not."""
    graph, _ = pipeline_run
    clusters = list(graph.subjects(RDF.type, CELL_CLUSTER_CLASS))
    for cluster in clusters:
        assert graph.value(cluster, RDFS.label) is not None
    columns = [graph.value(c, NS.author_label_column) for c in clusters]
    author_columns = [str(c) for c in columns if c is not None]
    assert set(author_columns) == set(AUTHOR_COLUMNS)
    assert len(author_columns) == len(_expected_bitmaps())
    for cluster, column in zip(clusters, columns):
        if column is None:
            assert graph.value(cluster, NS.cell_type) is not None


def test_metadata_nodes_for_each_field(pipeline_run):
    graph, _ = pipeline_run
    annotated = {
        str(graph.value(axiom, OWL.annotatedProperty))
        for axiom in graph.subjects(RDF.type, OWL.Axiom)
    }
    assert {str(NS[field]) for field in METADATA_FIELDS} <= annotated


def test_bitmap_holds_exactly_the_cluster_cells(pipeline_run, obs):
    graph, bitmap_dir = pipeline_run
    record = next(
        r for r in iter_cluster_bitmap_records(graph, NS) if r.author_label_column == "subclass.l2"
    )
    path = bitmap_dir / bitmap_filename(record.node_iri, record.census_version)
    bitmap = BitMap.deserialize(path.read_bytes())
    expected_rows = np.flatnonzero(
        obs[record.author_label_column].astype(str).values == record.author_label_value
    )
    assert list(bitmap) == expected_rows.tolist()
    assert URIRef(record.node_iri) in set(graph.subjects(RDF.type, CELL_CLUSTER_CLASS))
