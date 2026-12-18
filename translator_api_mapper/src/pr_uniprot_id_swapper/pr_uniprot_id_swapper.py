import logging
from concurrent.futures import ThreadPoolExecutor

from SPARQLWrapper import JSON, SPARQLWrapper

from utils.reporting import BatchResult, StepReport
from utils.sparql_terms import OIO_HAS_DBXREF, InvalidTermError, curie_iri, iri, literal
from utils.translator_utils import (
    QUERY_ERRORS,
    QUERY_TIMEOUT_SECONDS,
    post_sparql_update,
)

logger = logging.getLogger(__name__)

UBERGRAPH_ENDPOINT = "https://ubergraph.apps.renci.org/sparql"

FIRST_QUERY = """
PREFIX obo: <http://purl.obolibrary.org/obo/>
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>

SELECT DISTINCT ?pr ?mpr (STR(?mxref) AS ?uniprot)
WHERE {
  GRAPH <http://reasoner.renci.org/ontology> {
    ?pr rdfs:isDefinedBy obo:pr.owl .
    ?cell rdfs:isDefinedBy obo:cl.owl .
  }
  GRAPH <http://reasoner.renci.org/nonredundant> {
    ?cell ?r ?pr .
    ?mpr rdfs:subClassOf ?pr .
  }
  GRAPH <http://reasoner.renci.org/redundant> {
    { ?mpr obo:RO_0002160 obo:NCBITaxon_9606 }  # Human
    UNION
    { ?mpr obo:RO_0002160 obo:NCBITaxon_10090 } # Mouse
  }
  GRAPH <http://reasoner.renci.org/ontology> {
    ?mpr <http://www.geneontology.org/formats/oboInOwl#hasDbXref> ?mxref .
    FILTER(STRSTARTS(STR(?mxref), "UniProtKB:"))
  }
}
ORDER BY ?pr ?mpr
"""

SECOND_QUERY = """
PREFIX obo: <http://purl.obolibrary.org/obo/>
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>

SELECT DISTINCT ?pr (STR(?xref) AS ?uniprot)
WHERE {
  ?pr rdfs:isDefinedBy obo:pr.owl .
  ?cell rdfs:isDefinedBy obo:cl.owl .
  ?cell ?r ?pr .
  ?pr <http://www.geneontology.org/formats/oboInOwl#hasDbXref> ?xref .
  FILTER(STRSTARTS(STR(?xref), "UniProtKB"))
}
ORDER BY ?pr
"""


def run_query(query: str):
    sparql = SPARQLWrapper(UBERGRAPH_ENDPOINT)
    sparql.setReturnFormat(JSON)
    sparql.setTimeout(QUERY_TIMEOUT_SECONDS)
    sparql.setQuery(query)
    response = sparql.query().convert()
    return response["results"]["bindings"]


def extract_tuples(bindings, key_pr="pr", key_uniprot="uniprot"):
    """
    From a list of SPARQL bindings, extract (pr, uniprot) pairs.
    """
    return [
        (b[key_pr]["value"], b[key_uniprot]["value"])
        for b in bindings
        if key_pr in b and key_uniprot in b
    ]


def generate_rename_query(pr_iri: str, xref_curie: str) -> str:
    """
    Generates a SPARQL UPDATE that:
      - deletes all triples for <pr_iri>
      - reinserts them under the new UniProtKB IRI
    Raises InvalidTermError for unusable values.
    """
    pr = iri(pr_iri)
    uniprot = curie_iri(xref_curie)
    return f"""DELETE {{
    {pr} ?p ?o .
}}
INSERT {{
    {uniprot} ?p ?o .
}}
WHERE {{
    {pr} ?p ?o .
}}"""


def generate_xref_update_query(pr_iri: str, xref_curie: str) -> str:
    """
    Generates a SPARQL UPDATE that:
      - deletes the old oio:hasDbXref "<xref_curie>"
      - reinserts it as oio:hasDbXref "PR:<suffix>"
    Raises InvalidTermError for unusable values.
    """
    uniprot = curie_iri(xref_curie)
    old_xref = literal(xref_curie)
    new_xref = literal(f"PR:{pr_iri.rsplit('_', 1)[-1]}")
    return f"""DELETE {{
    {uniprot} {OIO_HAS_DBXREF} {old_xref} .
}}
INSERT {{
    {uniprot} {OIO_HAS_DBXREF} {new_xref} .
}}
WHERE {{
    {uniprot} {OIO_HAS_DBXREF} {old_xref} .
}}"""


def values_block(variables: str, rows: list[tuple[str, ...]]) -> str:
    """Render a SPARQL VALUES clause from already-serialized terms."""
    body = "\n        ".join("(" + " ".join(row) + ")" for row in rows)
    return f"VALUES ({variables}) {{\n        {body}\n    }}"


def build_swap_update(pairs: list[tuple[str, str]]) -> tuple[str | None, int, int]:
    """
    Build one set-based SPARQL update that renames PR nodes to their UniProtKB IRIs and
    rewrites the matching xref, giving the same graph as running generate_rename_query and
    generate_xref_update_query for each pair in order.

    Sequentially, a PR node's triples move to the first UniProtKB IRI it is paired with and
    later renames of the same node find nothing, so only the first pair per PR node renames.

    Returns (update or None, pairs in the update, pairs skipped as invalid).
    """
    rename_rows: list[tuple[str, str]] = []
    xref_rows: list[tuple[str, str, str]] = []
    renamed: set[str] = set()
    items = skipped = 0
    for pr_iri, xref_curie in pairs:
        try:
            pr = iri(pr_iri)
            uniprot = curie_iri(xref_curie)
            old_xref = literal(xref_curie)
            new_xref = literal(f"PR:{pr_iri.rsplit('_', 1)[-1]}")
        except InvalidTermError as e:
            logger.warning(f"Skipping {pr_iri} -> {xref_curie}: {e}")
            skipped += 1
            continue
        items += 1
        if pr not in renamed:
            renamed.add(pr)
            rename_rows.append((pr, uniprot))
        xref_rows.append((uniprot, old_xref, new_xref))
    if not items:
        return None, 0, skipped

    update = f"""DELETE {{ ?pr ?p ?o }}
INSERT {{ ?uniprot ?p ?o }}
WHERE {{
    {values_block("?pr ?uniprot", rename_rows)}
    ?pr ?p ?o .
}} ;
DELETE {{ ?uniprot {OIO_HAS_DBXREF} ?old_xref }}
INSERT {{ ?uniprot {OIO_HAS_DBXREF} ?new_xref }}
WHERE {{
    {values_block("?uniprot ?old_xref ?new_xref", xref_rows)}
    ?uniprot {OIO_HAS_DBXREF} ?old_xref .
}}"""
    return update, items, skipped


def update_triples_batch(pairs: list[tuple[str, str]]) -> BatchResult:
    """
    Renames PR nodes to their UniProtKB IRIs and rewrites the matching xref.
    Pairs with unusable values are skipped individually.
    """
    result = BatchResult()
    update, result.statements, result.skipped = build_swap_update(pairs)
    if update is None:
        return result

    result.error = post_sparql_update(update)
    if result.error is None:
        logger.info(f"Successfully updated a batch of {result.statements} updates.")
    return result


def pr_uniprot_id_swapper() -> StepReport:
    report = StepReport("pr_uniprot_id_swapper")
    try:
        with report.phase("ubergraph"), ThreadPoolExecutor(max_workers=2) as pool:
            first_future = pool.submit(run_query, FIRST_QUERY)
            second_future = pool.submit(run_query, SECOND_QUERY)
            first = extract_tuples(first_future.result(), key_pr="mpr")
            second = extract_tuples(second_future.result())
    except QUERY_ERRORS as e:
        report.fail(f"querying Ubergraph for PR/UniProtKB pairs failed: {e}")
        return report
    all_tuples = first + second

    update_batch_size = 1000
    for batch_no, i in enumerate(range(0, len(all_tuples), update_batch_size), 1):
        batch_list = all_tuples[i : i + update_batch_size]
        with report.phase("update"):
            report.add_batch(batch_no, update_triples_batch(batch_list))
    return report
