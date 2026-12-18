import logging
import os
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

import requests
from SPARQLWrapper import JSON, SPARQLWrapper
from SPARQLWrapper.SPARQLExceptions import SPARQLWrapperException

if TYPE_CHECKING:
    from utils.reporting import StepReport

logger = logging.getLogger(__name__)

# One connection pool for the triplestore and Node Normalization.
SESSION = requests.Session()
# Concurrent Node Normalization requests: enough to overlap round-trips,
# few enough to stay polite to a shared public service.
NORMALIZATION_WORKERS = 3

# The http/https mix is intentional: these IRIs must match the KG export mapping in
# cl_kb_pipeline/config/dumps/neo4j2owl-config.yaml (NCBIGene, ensembl, UniProtKB).
# Changing one here alone breaks lookups of existing nodes; change both together.
PREFIXES = {
    "uniprot": "https://identifiers.org/uniprot/",
    "ensembl": "http://identifiers.org/ensembl/",
    "ncbigene": "http://identifiers.org/ncbigene/",
}
# Node Normalization Endpoint
NODE_NORMALIZATION_URL = "https://nodenormalization-sri.renci.org/get_normalized_nodes"
# RDF4J local endpoint configuration
# ENDPOINT_URL = os.getenv(
#     "ENDPOINT_URL", "http://triplestore:8080/rdf4j-server/repositories/obask"
# )
ENDPOINT_URL = os.getenv(
    "ENDPOINT_URL", "http://localhost:8081/rdf4j-server/repositories/obask"
)
# RO Relation: Gene produces Protein
RO_0003000 = "http://purl.obolibrary.org/obo/RO_0003000"

BATCH_SIZE = 1000

# (connect, read) seconds. Reads are generous: large update batches and
# 20k-CURIE normalization requests can take minutes.
REQUEST_TIMEOUT = (10, 300)
QUERY_TIMEOUT_SECONDS = 300


def build_sparql_query(*prefixes: str) -> str:
    """SELECT every typed subject whose IRI starts with any of the given namespaces."""
    condition = " || ".join(f'STRSTARTS(STR(?s), "{prefix}")' for prefix in prefixes)
    return f"""
    SELECT DISTINCT ?s
    WHERE {{
      ?s a ?o . FILTER({condition})
    }}
    """


# Errors a SPARQL SELECT can raise: network/timeouts (OSError incl. URLError),
# endpoint errors (SPARQLWrapperException) and malformed results.
QUERY_ERRORS = (OSError, SPARQLWrapperException, ValueError, KeyError)


def run_query(query: str) -> list[str]:
    """Executes a SPARQL SELECT query and returns the results as a list of URIs.

    Errors propagate: callers must tell "query failed" apart from "no results".
    """
    sparql = SPARQLWrapper(ENDPOINT_URL)
    sparql.setReturnFormat(JSON)
    sparql.setTimeout(QUERY_TIMEOUT_SECONDS)
    sparql.setQuery(query)
    results = sparql.query().convert()
    return [result["s"]["value"] for result in results["results"]["bindings"]]


def run_prefixed_subjects(prefixes: list[str]) -> dict[str, list[str]]:
    """Find the typed subjects of several namespaces with one store scan.

    Returns the subject IRIs per namespace (namespaces must not prefix each other).
    """
    grouped: dict[str, list[str]] = {prefix: [] for prefix in prefixes}
    for uri in run_query(build_sparql_query(*prefixes)):
        for prefix in prefixes:
            if uri.startswith(prefix):
                grouped[prefix].append(uri)
                break
    return grouped


def post_sparql_update(update: str) -> str | None:
    """POST a SPARQL update to the RDF4J repository.

    Returns None on success, otherwise a short error description.
    """
    try:
        response = SESSION.post(
            f"{ENDPOINT_URL}/statements",
            data=update,
            headers={"Content-Type": "application/sparql-update"},
            timeout=REQUEST_TIMEOUT,
        )
    except requests.exceptions.RequestException as e:
        return f"request failed: {e}"
    if response.status_code != 204:
        return f"HTTP {response.status_code}: {response.text[:500]}"
    return None


def uri_to_curie(uri_list: list[str]) -> list[str]:
    """Converts RDF URIs to CURIEs for use with the Translator API."""
    curie_list = []
    for uri in uri_list:
        if uri.startswith(PREFIXES["uniprot"]):
            curie_list.append(f"UniProtKB:{uri.replace(PREFIXES['uniprot'], '')}")
        elif uri.startswith(PREFIXES["ensembl"]):
            curie_list.append(f"ENSEMBL:{uri.replace(PREFIXES['ensembl'], '')}")
        elif uri.startswith(PREFIXES["ncbigene"]):
            curie_list.append(f"NCBIGene:{uri.replace(PREFIXES['ncbigene'], '')}")
    return curie_list


def get_normalized_curies(
    curie_list: list[str],
    source_field: str,
    filter_keywords: list[str] | None = None,
) -> dict[str, list[str]]:
    """
    Retrieves normalized CURIEs for a given list of CURIEs using a specified field in the API response,
    and (optionally) filters them by any of the provided keywords.

    Parameters:
      curie_list: List of CURIEs to normalize.
      source_field: The key from the API response to extract identifiers from
                    (e.g., 'id' for a single identifier or 'equivalent_identifiers' for a list).
      filter_keywords: Optional list of substrings to filter the identifier values.
                       For example:
                         ['ENSEMBL', 'HGNC', 'UMLS', 'OMIM', 'UniProtKB', 'PR']
                       If None or empty, no filtering is applied.

    Raises:
      requests.RequestException if the service fails or returns an error status.

    Returns:
      A dictionary mapping each input CURIE to a list of normalized identifier strings
      that contain *any* of the filter_keywords (or all identifiers if no keywords given).
    """
    normalized_curies: dict[str, list[str]] = {}
    response = SESSION.post(
        NODE_NORMALIZATION_URL, json={"curies": curie_list}, timeout=REQUEST_TIMEOUT
    )
    response.raise_for_status()
    result_json = response.json()

    def identifier_allowed(identifier: str) -> bool:
        # If no filter list provided, accept everything
        if not filter_keywords:
            return True
        # Otherwise keep if any keyword matches
        return any(kw in identifier for kw in filter_keywords)

    for curie in curie_list:
        info = result_json.get(curie, {})
        if info is None or source_field not in info:
            continue

        data = info[source_field]

        if isinstance(data, dict):
            ident = data.get("identifier", "")
            if identifier_allowed(ident):
                normalized_curies[curie] = [ident]
        elif isinstance(data, list):
            for id_dict in data:
                ident = id_dict.get("identifier", "")
                if identifier_allowed(ident):
                    normalized_curies.setdefault(curie, []).append(ident)

    return normalized_curies


def normalize_in_batches(
    curie_list: list[str],
    batch_size: int,
    report: "StepReport",
    label: str,
    **kwargs,
) -> dict[str, list[str]]:
    """Run get_normalized_curies over batches of curie_list, a few at a time.

    A failed batch is recorded on the report and the others are kept. Results are
    merged in input order, as a sequential loop would.
    """
    batches = [
        (start, curie_list[start : start + batch_size])
        for start in range(0, len(curie_list), batch_size)
    ]
    normalized: dict[str, list[str]] = {}
    with ThreadPoolExecutor(max_workers=NORMALIZATION_WORKERS) as pool:
        futures = [
            (start, batch, pool.submit(get_normalized_curies, batch, **kwargs))
            for start, batch in batches
        ]
        for start, batch, future in futures:
            try:
                normalized.update(future.result())
            except requests.exceptions.RequestException as e:
                report.fail(
                    f"normalizing {label} CURIEs {start}-{start + len(batch) - 1} failed: {e}"
                )
    return normalized
