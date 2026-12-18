import logging

import requests

from utils.reporting import BatchResult, StepReport
from utils.sparql_terms import OIO_HAS_DBXREF, InvalidTermError, curie_iri, literal
from utils.translator_utils import (
    PREFIXES,
    QUERY_ERRORS,
    build_sparql_query,
    get_normalized_curies,
    post_sparql_update,
    run_query,
    uri_to_curie,
)

logger = logging.getLogger(__name__)


def build_gene_unify_statement(ensembl_curie: str, ncbigene_ids: list[str]) -> str:
    """
    Build one SPARQL update that moves all triples of an Ensembl gene node onto
    its primary NCBIGene node and records the old IDs as hasDbXref literals.

    The first element of ncbigene_ids is the primary node; the rest become
    additional hasDbXref values. Raises InvalidTermError for unusable IDs.
    """
    if not ncbigene_ids:
        raise InvalidTermError(f"No target identifiers for {ensembl_curie!r}")
    ensembl = curie_iri(ensembl_curie)
    primary = curie_iri(ncbigene_ids[0])
    xref_triples = "".join(
        f"\n    {primary} {OIO_HAS_DBXREF} {literal(xref)} ."
        for xref in [ensembl_curie, *ncbigene_ids[1:]]
    )
    return f"""DELETE {{
    {ensembl} ?p ?o .
    ?s2 ?p2 {ensembl} .
}}
INSERT {{
    {primary} ?p ?o .
    ?s2 ?p2 {primary} .{xref_triples}
}}
WHERE {{
    {{ {ensembl} ?p ?o . }}
    UNION
    {{ ?s2 ?p2 {ensembl} . }}
}}"""


def values_block(variables: str, rows: list[tuple[str, ...]]) -> str:
    """Render a SPARQL VALUES clause from already-serialized terms."""
    body = "\n        ".join("(" + " ".join(row) + ")" for row in rows)
    return f"VALUES ({variables}) {{\n        {body}\n    }}"


def build_gene_unify_update(update_dict: dict[str, list[str]]) -> tuple[str | None, int, int]:
    """
    Build one set-based SPARQL update for a batch of Ensembl -> NCBIGene mappings.

    Gives the same graph as running build_gene_unify_statement per item (except that a
    self-loop <ens> p <ens> becomes <new> p <new>), in three operations instead of one
    per gene:
      1. insert the hasDbXref literals on the primary node, for genes still in the store;
      2. move every triple with the Ensembl node as subject onto the primary node;
      3. the same for triples with the Ensembl node as object.
    Genes whose primary ID is their own Ensembl ID (no NCBIGene mapping) only get their
    xrefs: renaming them onto themselves changes nothing.

    Returns (update or None, items in the update, items skipped as invalid).
    """
    xref_rows: list[tuple[str, str, str]] = []
    rename_rows: list[tuple[str, str]] = []
    items = skipped = 0
    for ensembl_curie, ncbigene_ids in update_dict.items():
        try:
            if not ncbigene_ids:
                raise InvalidTermError(f"No target identifiers for {ensembl_curie!r}")
            ensembl = curie_iri(ensembl_curie)
            primary = curie_iri(ncbigene_ids[0])
            xrefs = [literal(x) for x in [ensembl_curie, *ncbigene_ids[1:]]]
        except InvalidTermError as e:
            logger.warning(f"Skipping gene node {ensembl_curie}: {e}")
            skipped += 1
            continue
        items += 1
        xref_rows.extend((ensembl, primary, xref) for xref in xrefs)
        if primary != ensembl:
            rename_rows.append((ensembl, primary))
    if not items:
        return None, 0, skipped

    operations = [
        f"""INSERT {{ ?new {OIO_HAS_DBXREF} ?xref }}
WHERE {{
    {values_block("?old ?new ?xref", xref_rows)}
    FILTER EXISTS {{ ?old ?anyp ?anyo }}
}}"""
    ]
    if rename_rows:
        renames = values_block("?old ?new", rename_rows)
        operations += [
            f"""DELETE {{ ?old ?p ?o }}
INSERT {{ ?new ?p ?o }}
WHERE {{
    {renames}
    ?old ?p ?o .
}}""",
            f"""DELETE {{ ?s ?p ?old }}
INSERT {{ ?s ?p ?new }}
WHERE {{
    {renames}
    ?s ?p ?old .
}}""",
        ]
    return " ;\n".join(operations), items, skipped


def has_chain(update_dict: dict[str, list[str]]) -> bool:
    """True if some gene's primary ID is another gene being renamed in the same batch.

    A set-based rename applies one hop; per-item statements chain in dict order.
    """
    sources = {ens for ens, ids in update_dict.items() if ids and ids[0] != ens}
    return any(ids and ids[0] != ens and ids[0] in sources for ens, ids in update_dict.items())


def update_gene_nodes_batch(update_dict: dict[str, list[str]]) -> BatchResult:
    """
    Unify a batch of Ensembl gene nodes onto their NCBIGene nodes in one request.

    Parameters:
      update_dict: A mapping of Ensembl identifiers to lists of NCBIGene identifiers
                          (the first element will be used for the primary update, the rest
                           will be inserted as additional hasDbXref values).
    """
    result = BatchResult()
    if has_chain(update_dict):
        # Never seen in practice: keep the old, order-dependent per-item behaviour.
        logger.warning("Chained gene mappings in batch; sending per-item updates.")
        update_statements = []
        for ensembl_id, ncbigene_ids in update_dict.items():
            try:
                update_statements.append(build_gene_unify_statement(ensembl_id, ncbigene_ids))
            except InvalidTermError as e:
                logger.warning(f"Skipping gene node {ensembl_id}: {e}")
                result.skipped += 1
        update = " ;\n".join(update_statements) or None
        result.statements = len(update_statements)
    else:
        update, result.statements, result.skipped = build_gene_unify_update(update_dict)
    if update is None:
        return result

    result.error = post_sparql_update(update)
    if result.error is None:
        logger.info(f"Successfully updated a batch of {result.statements} genes.")
    return result


def gene_node_unifier() -> StepReport:
    report = StepReport("gene_node_unifier")
    try:
        with report.phase("query"):
            ensembl_terms = run_query(build_sparql_query(PREFIXES["ensembl"]))
    except QUERY_ERRORS as e:
        report.fail(f"querying Ensembl gene nodes failed: {e}")
        return report
    ensembl_curie_list = uri_to_curie(ensembl_terms)

    # Process the curies in batches to avoid API limitations
    normalized_curie_dict = {}
    batch_size = 20000
    for start in range(0, len(ensembl_curie_list), batch_size):
        batch = ensembl_curie_list[start : start + batch_size]
        # Node Normalization lists equivalent_identifiers with the preferred ID first;
        # for genes that is the NCBIGene ID when a mapping exists, so [0] becomes the
        # primary node and every other equivalent ID (ENSEMBL, HGNC, OMIM, UMLS, ...)
        # is kept as a hasDbXref literal. Genes with no NCBIGene mapping get their own
        # Ensembl ID as [0] and only gain the xrefs. Pinned by
        # tests/test_gene_node_unifier_selection.py.
        try:
            with report.phase("normalize"):
                batch_result = get_normalized_curies(
                    batch, source_field="equivalent_identifiers"
                )
        except requests.exceptions.RequestException as e:
            report.fail(f"normalizing CURIEs {start}-{start + len(batch) - 1} failed: {e}")
            continue
        normalized_curie_dict.update(batch_result)

    # Batch the SPARQL updates into groups and send them together
    update_batch_size = 1000
    update_items = list(normalized_curie_dict.items())
    for batch_no, i in enumerate(range(0, len(update_items), update_batch_size), 1):
        batch_dict = dict(update_items[i : i + update_batch_size])
        with report.phase("update"):
            report.add_batch(batch_no, update_gene_nodes_batch(batch_dict))

    logger.info("Gene node unification process completed.")
    return report
