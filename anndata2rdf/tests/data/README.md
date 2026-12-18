# End-to-end test data (`tests/test_end_to_end.py`)

| File | What | Made by |
|---|---|---|
| `kidney_slim.h5ad` | obs/var/uns of "Single-nucleus RNA-seq of the Adult Human Kidney" v1.5 (dataset `a12ccb9b…`, version `08d1e00f…`), all 304,989 cells, no expression matrix | `build_fixture.py` |
| `sparql_cassette.json` | recorded Ubergraph answers to pandasaurus' queries | `PANDASAURUS_SPARQL=record` run |
| `expected_bitmaps.txt` | the 92 bitmap filenames the run must write | copied from a record run |

The test is offline by default (`PANDASAURUS_SPARQL=replay`). It blocks sockets and stubs both Census lookups:
- the Census version is pinned to `2025-11-08`;
- `soma_joinid` is the row number.

When the pinned list was made (2026-12-18), all 92 names and per-cluster cell counts matched the real bitmaps built for this dataset version during the pandasaurus-cxg 0.2.9 check (#113).

## On a pandasaurus-cxg (or pandasaurus) bump

Run all commands from `anndata2rdf/`.

1. Run the tests as they are: `uv run pytest tests/test_end_to_end.py`.
   - **They pass:** done.
   - **A "SPARQL query not in tests/data/sparql_cassette.json" error:** pandasaurus now sends different queries. Re-record the cassette:
     ```
     PANDASAURUS_SPARQL=record uv run pytest tests/test_end_to_end.py
     ```
     Re-recording also picks up current Ubergraph content. Review the cassette diff.
2. **The bitmap list changed:** the cluster nodes or their IRIs changed. That breaks the link between the KB and the existing bitmaps, so decide first whether that is intended. Only then re-pin the list:
   ```
   PANDASAURUS_SPARQL=record uv run pytest tests/test_end_to_end.py --basetemp=/tmp/e2e
   ls /tmp/e2e/e2e0/bitmaps | LC_ALL=C sort > tests/data/expected_bitmaps.txt
   ```
3. Live check against today's ontologies, without touching the cassette:
   ```
   PANDASAURUS_SPARQL=live uv run pytest tests/test_end_to_end.py
   ```

Rebuilding the fixture (`uv run python tests/data/build_fixture.py`, ~1 min) is only needed to change dataset version. If you do, update the IDs in `build_fixture.py` and in the test, then re-record and re-pin.
