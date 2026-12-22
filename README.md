<div align="center">

# 🧫 CL_KG

### A data-linked knowledge graph for the Cell Ontology

[![Docs](https://img.shields.io/badge/docs-cellular--semantics.github.io-blue)](https://cellular-semantics.github.io/CL_KG/)
[![Release](https://img.shields.io/github/v/release/Cellular-Semantics/CL_KG)](https://github.com/Cellular-Semantics/CL_KG/releases)
[![Tests](https://github.com/Cellular-Semantics/CL_KG/actions/workflows/tests.yaml/badge.svg)](https://github.com/Cellular-Semantics/CL_KG/actions/workflows/tests.yaml)
[![License](https://img.shields.io/github/license/Cellular-Semantics/CL_KG)](LICENSE)

[Documentation](https://cellular-semantics.github.io/CL_KG/) · [Access guide](https://cellular-semantics.github.io/CL_KG/access_guide/) · [Query guide](https://cellular-semantics.github.io/CL_KG/query_guide/) · [Schema](https://cellular-semantics.github.io/CL_KG/schema/) · [Summary report](docs/reports/clkg-summary.md)

</div>

---

CL_KG integrates the [Cell Ontology](https://obofoundry.org/ontology/cl.html) and the ontologies it links to with the cell type annotations of single-cell transcriptomics datasets from [CELLxGENE](https://cellxgene.cziscience.com/). Every author-annotated cell cluster becomes a node, connected to its Cell Ontology cell type, to the clusters it belongs to, to its dataset and publication, and to the tissues, diseases and development stages of its cells.

Its main use today is as a **semantic layer for querying annotations on CELLxGENE**. Future plans include cell type markers, with evidence and confidence from multiple sources, and GO annotations for the GO terms used to define cell types. See the [schema and roadmap](https://docs.google.com/document/d/1CIvy_NV1poK1wK-lY9E_sksOIRDxMyyBc-ZZLzD8OrM/edit#heading=h.vq3lz7r6domf).

## ✨ What you can ask it

- 🔎 **Find every cluster annotated with a cell type**, or with any of its subtypes in the Cell Ontology.
- 🧩 **Compare author labels with CL terms**: which author clusters are finer-grained than the CL annotation they were given.
- 🫁 **Check an annotation against its cells**: what share of a cluster's cells comes from each tissue or disease.
- 📚 **Trace clusters back to their source**: dataset, CELLxGENE collection and publication.
- 🧮 **Get the cells of a cluster**: per-cluster bitmaps of CELLxGENE Census cell IDs, served by the bitmap query service.

## 🚀 Try it

The graph is served by a public Neo4j instance; no account is needed.

1. Open the Neo4j browser at **https://cellular-semantics.sanger.ac.uk/browser/**
2. Enter `cl-kg-neo4j-db.cellgeni.sanger.ac.uk:443` as the **Connect URL** and click **Connect**, with no credentials.
3. Run a query, for example: *what share of the cells in a gut atlas' "Enterocyte" cluster, annotated as "enterocyte of colon", comes from each tissue?*

```cypher
MATCH (cc:Cell_cluster)-[:has_source]->(ds {publication: ['https://doi.org/10.1038/s41586-021-03852-1']})
MATCH p=(c:Cell {label: 'enterocyte of colon'})<-[:composed_primarily_of]
        -(cc:Cell_cluster {label: 'Enterocyte'})-[t:tissue]->(anat)
RETURN anat.label, t.percentage[0]
```

More than 97% of these cells come from the small intestine, so the annotation is doubtful. The [query guide](https://cellular-semantics.github.io/CL_KG/query_guide/) has more patterns, and the [access guide](https://cellular-semantics.github.io/CL_KG/access_guide/) walks through connecting, with screenshots.

## 🏗️ How it is built

```mermaid
flowchart LR
    cxg[("CELLxGENE<br/>datasets")] --> a2r["anndata2rdf<br/><sub>pandasaurus-cxg</sub>"]
    onto[("Cell Ontology<br/>and linked ontologies")] --> collect
    a2r -- "one OWL graph<br/>per dataset" --> collect["collectdata"]
    a2r -- "cluster bitmaps" --> bqs["bitmap query service"]
    collect --> ts[("triplestore")]
    ts --> mapper["pipeline mapper<br/><sub>gene / protein nodes</sub>"]
    mapper --> dumps["dumps"]
    dumps --> neo[("Neo4j<br/>knowledge graph")]
    dumps --> solr[("Solr<br/>ontology search")]
    neo --> gqs["graph query service"]
```

The whole pipeline runs with Docker Compose, using [OBASK](https://github.com/OBASKTools/obask). A clean build of every dataset takes about an hour; the [runbook](cl_kb_pipeline/RUNBOOK.md) covers running it on a server and checking the result.

## 📁 Repository layout

| Folder | What it does |
|---|---|
| [`anndata2rdf`](anndata2rdf) | Reads each curated CELLxGENE dataset straight from its URL, without downloading it, and builds its RDF graph with [pandasaurus-cxg](https://github.com/INCATools/pandasaurus_cxg), plus a bitmap of cells for each cluster. |
| [`cl_kb_pipeline`](cl_kb_pipeline) | The OBASK pipeline: Docker Compose setup, configuration and [runbook](cl_kb_pipeline/RUNBOOK.md). |
| [`translator_api_mapper`](translator_api_mapper) | Pipeline step that unifies gene and protein nodes using UniProt and PR mappings. |
| [`bitmap_query_service`](bitmap_query_service) | FastAPI service returning the cells of a `Cell_cluster` from its bitmap. |
| [`graph_query_service`](graph_query_service) | FastAPI service resolving cell labels to `Cell_cluster` manifests from Neo4j. |
| [`docs`](docs) | The [documentation site](https://cellular-semantics.github.io/CL_KG/), dataset curation guidelines and reports. |

## 📖 Documentation

| | |
|---|---|
| 🔑 [Access guide](https://cellular-semantics.github.io/CL_KG/access_guide/) | Connect to the public Neo4j instance |
| 🧭 [Query guide](https://cellular-semantics.github.io/CL_KG/query_guide/) | Cypher patterns and worked examples |
| 🗂️ [Schema](https://cellular-semantics.github.io/CL_KG/schema/) | Links to the schema and roadmap, and to the OWL-to-Neo4j mapping |
| 🧮 [Bitmap query service](https://cellular-semantics.github.io/CL_KG/bitmap-query-service/) | Cells of a cluster, as Census IDs |
| 📝 [Dataset curation guidelines](https://cellular-semantics.github.io/CL_KG/dataset_curation_guidelines/) | How to curate a dataset and where its files go |
| 📊 [Summary report](docs/reports/clkg-summary.md) | Node and relation counts, top tissues, diseases and datasets |

## 📄 License

[Apache License 2.0](LICENSE)
