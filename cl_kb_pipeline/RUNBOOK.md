# CL_KG build runbook

How to run the whole CL_KG pipeline in one go on a server and check the result.

## Why tmux

The steps are chained with `depends_on` conditions in `docker-compose.yml` (for example, dumps starts only when the mapper has *completed successfully*). Those conditions are enforced by the `docker compose` command itself, not by the Docker daemon. If that command dies, for instance because the SSH connection drops, the step that is running finishes but **the next step is never started**. This happens with `docker compose up -d` too.

Running `docker compose` inside tmux keeps it alive after you disconnect, so the whole chain runs to the end.

## Order of the steps

```
anndata2rdf → collectdata → updatetriplestore → pipeline-mapper → dumps ─┬→ obask-kb (Neo4j) → updateprod → make-kb-readonly
                                                                          └→ updatesolr (needs solr)
services: triplestore (8081), bitmap-query-service (8010), graph-query-service (8011),
          obask-kb / Neo4j (7475 HTTP, 7688 Bolt), solr (8994), ontology-search (8008)
```

Timings of a clean run on vm115 (2026-12-20, release 1.4.4), with every anndata2rdf graph and bitmap rebuilt from scratch: about 1 h in all. anndata2rdf ~16 min (a few minutes when all graphs already exist), collectdata ~5 min, updatetriplestore ~2 min, mapper ~35 s, dumps ~31 min (~3 h before pipeline-dumps 1.1.1, when neo4j2owl alone took ~2 h 40 min), updateprod ~4 min, updatesolr ~3 min (alongside updateprod).

## Before a run

```sh
cd ~/CL_KG
git pull                                  # keep local edits in mind: git status
cd cl_kb_pipeline
docker compose pull                       # fresh images for every step
```

### Starting from a clean state (optional)

Old data in the volumes is **not** replaced, it is added to: Neo4j relationship properties accumulate values and Solr keeps documents that are no longer in the data. For a clean release, remove the containers and every volume **except** the bitmaps:

```sh
docker compose down                       # containers + network; volumes are kept
docker rm -f cl_kb_pipeline-obask-kb-1    # only needed once, after a run made before this change (see below)
docker volume rm cl_kb_pipeline_obask_data cl_kb_pipeline_obask_neo4j_data \
                 cl_kb_pipeline_solr_data cl_kb_pipeline_triplestore_data
```

- Keep `cl_kb_pipeline_clkg_bitmap_data` and `config/collectdata/local_ontologies/`: they hold the anndata2rdf output (bitmaps and one OWL file per dataset). anndata2rdf skips every dataset whose graph already exists, so keeping them saves about 15 min.
- To rebuild the anndata2rdf output as well, also remove the bitmaps volume and the graphs. The graphs are owned by root (the container writes them), so delete them from a container:
  ```sh
  docker volume rm cl_kb_pipeline_clkg_bitmap_data
  docker run --rm -v "$PWD/config/collectdata/local_ontologies:/g" --entrypoint sh \
    ghcr.io/cellular-semantics/cl_kg/anndata2rdf:latest -c 'rm -f /g/*.owl'
  ```
- anndata2rdf reads each dataset's `obs` and `uns` straight from its CELLxGENE URL, over HTTP range requests (pandasaurus-cxg ≥ 0.4.0). Nothing is downloaded or written to disk for a dataset.
- It builds `ANNDATA2RDF_WORKERS` datasets at a time, each in its own process (default 4; `1` builds them one by one).
  - **Timing:** rebuilding all 186 datasets from scratch on vm115 takes about 16 min with 4 workers (release 1.4.4, 2026-12-20). Before release 1.4.4 it took 1 h 35 min with 4 workers, most of it one dataset's bitmaps (CL_KG #150), and about 4 h 45 min one at a time with full downloads.
  - **Memory:** peak memory with 4 workers was about 15 GB, while the largest datasets were read at the same time; the median was under 6 GB.
- **Failed datasets:** a dataset that fails is logged and keeps its previous graph and bitmaps, and the run still completes, so the rest of the pipeline goes on. Look for `failed` in the run's final `Finished … datasets` line, and for the `Dataset … failed:` lines above it. Every log line names its dataset.
- Builds made before the read-only step used compose (2026-12) left a read-only Neo4j container that `docker compose down` does not remove, so `docker volume rm` reports the Neo4j volume "in use". Remove that container with `docker rm -f cl_kb_pipeline-obask-kb-1` once; from then on `docker compose down` removes it.
- **Never use `docker compose down -v`**: it deletes all volumes, including the bitmaps.
- Other projects on the same server have their own containers (`solr`, `obask-kb`, `triplestore` …). Only touch the ones whose names start with `cl_kb_pipeline-`.

## Run it

```sh
tmux new -s clkg                          # or: tmux attach -t clkg, if it already exists
cd ~/CL_KG/cl_kb_pipeline
docker compose up -d 2>&1 | tee ~/clkg_run_$(date +%F).log
```

`docker compose up -d` waits for each step to finish before starting the next, and returns once the last step (`obask-make-kb-readonly`) has been started. It prints container states only; the step logs are read with `docker compose logs` (below).

Then **detach** and log out whenever you like:

- `Ctrl-b`, release both keys, then `d`. The session and the run continue.
- If `Ctrl-b` does nothing (some terminals, e.g. the VS Code terminal, take it), run `tmux detach-client -s clkg` from another SSH session, or just close the terminal.
- Do **not** press `Ctrl-c` in the session while it runs: that stops the pipeline.

## Check on it (e.g. the next day)

```sh
ssh <you>@<server>
tmux ls                                   # is the session still there?
tmux attach -t clkg                       # back to the run (scroll: Ctrl-b [ , quit scroll: q)

cd ~/CL_KG/cl_kb_pipeline
docker compose ps -a                      # Up / Exited (0) / Exited (non-zero) per step
docker compose logs -f --tail 50 obask-dumps        # follow one step
docker compose logs obask-dumps 2>&1 | grep -E "sec$" | grep -v INFO   # neo4j2owl phase timings
```

neo4j2owl prints each phase name when the phase **starts**, with the time elapsed since the start of the run.

The run is finished when `obask-make-kb-readonly` shows `Exited (0)`. Close the tmux session afterwards: `tmux kill-session -t clkg`.

## Check the result

1. **Every step exited with 0:**
   ```sh
   docker compose ps -a
   ```
2. **updateprod exits 0 even when some Neo4j transactions fail.** Look for failures:
   ```sh
   docker compose logs obask-updateprod 2>&1 | grep -E "ERROR|transaction\(s\) failed"
   ```
   The clean run of 2026-12-20 had none. (`relationship_depiction.csv` used to fail here; fixed by OBASKTools/pipeline-dumps#17.)
3. **Solr** has documents:
   ```sh
   curl -s "localhost:8994/solr/ontology/select?q=*:*&rows=0" | grep -o '"numFound":[0-9]*'
   ```
4. **Neo4j** (read-only after the run: `obask-make-kb-readonly` recreates `obask-kb` with `KB_READ_ONLY=true`; any later `docker compose up` without it makes it writable again; user/password from `NEO4J_AUTH` in `docker-compose.yml`):
   ```sh
   curl -s -u neo4j:neo -H "Content-Type: application/json" localhost:7475/db/neo4j/tx/commit \
     -d '{"statements":[{"statement":"MATCH (n) RETURN count(n)"},{"statement":"MATCH ()-[r]->() RETURN count(r)"}]}'
   ```
   Compare with the previous build. Reference (clean run from scratch, 2026-12-20, release 1.4.4): 281,227 nodes, 1,355,823 relationships (+8 `Image` nodes and +35 `depiction` edges since CL_KG #136), Solr 280,612 documents; 186 dataset graphs and 13,147 bitmaps.

   Builds before release 1.4.1 had ~1.41M relationships. The difference is on protein and gene nodes:
   - Genes and proteins are no longer also typed as individuals (CL_KG #92), which removed ~37k `INSTANCEOF` edges.
   - Each protein now has one `SUBCLASSOF` edge (to `Homo sapiens protein` or `Mus musculus protein`). Older builds had two to `protein`, left over from runs that did not start clean.

   Protein nodes (~30k) and gene→protein `produces` edges (~11k) are unchanged.
5. **Depiction edges** (CL figures, `(:Cell)-[:depiction]->(:Image)`) loaded. Without `construct_Image.sparql` in `DUMPS_PDB` every row of `relationship_depiction.csv` is skipped silently (CL_KG #136):
   ```sh
   docker compose exec -T obask-kb cypher-shell -u neo4j -p neo "MATCH (:Image)<-[r:depiction]-() RETURN count(DISTINCT startNode(r)) AS terms, count(r) AS edges"
   ```
   Expect one edge per distinct (term, image) pair in `relationship_depiction.csv`; a pair listed twice is merged into one edge. Test run of 2026-12-23: 8 images, 24 terms, 35 edges (the CSV has 36 records).

## Re-running a single step

To redo one step without starting the steps before it (e.g. dumps after a new pipeline-dumps release):

```sh
docker compose pull obask-dumps
docker compose up -d --no-deps obask-dumps
```

`--no-deps` does not wait for or start anything else, so start later steps yourself, one at a time, once the previous one has exited with 0 (`docker compose ps -a`). Run this inside tmux as well if you chain several steps.
