import logging

import requests

from utils.reporting import BatchResult, StepReport
from utils.sparql_terms import InvalidTermError, curie_iri, iri
from utils.translator_utils import (
    BATCH_SIZE,
    PREFIXES,
    QUERY_ERRORS,
    RO_0003000,
    build_sparql_query,
    get_normalized_curies,
    post_sparql_update,
    run_query,
    uri_to_curie,
)

logger = logging.getLogger(__name__)

RDFS_SUBCLASS_OF = "http://www.w3.org/2000/01/rdf-schema#subClassOf"
OWL_RESTRICTION = "http://www.w3.org/2002/07/owl#Restriction"
OWL_ON_PROPERTY = "http://www.w3.org/2002/07/owl#onProperty"
OWL_SOME_VALUES_FROM = "http://www.w3.org/2002/07/owl#someValuesFrom"


def build_gene_protein_triple(gene_curie: str, uniprot_curie: str) -> str:
    """Return 'gene SubClassOf (RO:0003000 some protein)' (gene produces protein) as SPARQL triples.

    Genes and proteins are classes in the KG, so the link must be an existential restriction.
    A plain '<gene> RO:0003000 <protein>' triple through an object property is read in OWL as an
    assertion between individuals, which makes both classes NamedIndividuals too (CL_KG #92).
    neo4j2owl turns the restriction into the same `produces` edge.
    """
    return (
        f"{curie_iri(gene_curie)} {iri(RDFS_SUBCLASS_OF)} [ "
        f"a {iri(OWL_RESTRICTION)} ; "
        f"{iri(OWL_ON_PROPERTY)} {iri(RO_0003000)} ; "
        f"{iri(OWL_SOME_VALUES_FROM)} {curie_iri(uniprot_curie)} ] ."
    )


def insert_triples_in_batch(triples: list[str]) -> BatchResult:
    """Inserts a batch of RDF triples into the RDF4J repository."""
    result = BatchResult(statements=len(triples))
    if not triples:
        return result
    result.error = post_sparql_update(f"""INSERT DATA {{
    {' '.join(triples)}
}}""")
    if result.error is None:
        logger.info(f"Successfully inserted {len(triples)} triples.")
    return result


def uniprot_gene_mapper() -> StepReport:
    report = StepReport("uniprot_gene_mapper")
    try:
        with report.phase("query"):
            uniprot_terms = run_query(build_sparql_query(PREFIXES["uniprot"]))
            ensembl_terms = run_query(build_sparql_query(PREFIXES["ensembl"]))
            ncbigene_terms = run_query(build_sparql_query(PREFIXES["ncbigene"]))
    except QUERY_ERRORS as e:
        report.fail(f"querying protein/gene nodes failed: {e}")
        return report
    uniprot_curie_list = uri_to_curie(uniprot_terms)
    # A set: membership is checked for every gene ID of every protein.
    known_gene_curies = set(uri_to_curie(ensembl_terms) + uri_to_curie(ncbigene_terms))

    # Get mappings
    try:
        with report.phase("normalize"):
            normalized_curie_dict = get_normalized_curies(
                uniprot_curie_list,
                source_field="equivalent_identifiers",
                filter_keywords=["NCBIGene", "ENSEMBL"],
            )
    except requests.exceptions.RequestException as e:
        report.fail(f"normalizing UniProtKB CURIEs failed: {e}")
        return report

    triples_batch = []
    batch_no = 0
    ensembl_count = 0
    ncbigene_count = 0
    ensembl_missing_count = 0
    ncbigene_missing_count = 0

    for uni, gene_list in normalized_curie_dict.items():
        for gene_curie in gene_list:
            if gene_curie.startswith("ENSEMBL:"):
                ensembl_count += 1
            elif gene_curie.startswith("NCBIGene:"):
                ncbigene_count += 1

            if gene_curie in known_gene_curies:
                try:
                    triple = build_gene_protein_triple(gene_curie, uni)
                except InvalidTermError as e:
                    logger.warning(f"Skipping {gene_curie} -> {uni}: {e}")
                    report.skipped += 1
                    continue
                triples_batch.append(triple)

                # Insert in batches
                if len(triples_batch) >= BATCH_SIZE:
                    batch_no += 1
                    with report.phase("update"):
                        report.add_batch(batch_no, insert_triples_in_batch(triples_batch))
                    triples_batch = []

            elif gene_curie.startswith("ENSEMBL:"):
                ensembl_missing_count += 1
            elif gene_curie.startswith("NCBIGene:"):
                ncbigene_missing_count += 1

    # Insert remaining triples (if any)
    if triples_batch:
        batch_no += 1
        with report.phase("update"):
            report.add_batch(batch_no, insert_triples_in_batch(triples_batch))

    logger.info(f"Out of {ensembl_count} ENSEMBL IDs, {ensembl_missing_count} are missing")
    logger.info(f"Out of {ncbigene_count} NCBIGene IDs, {ncbigene_missing_count} are missing")
    return report
