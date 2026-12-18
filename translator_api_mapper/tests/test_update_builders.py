import pytest
from rdflib.plugins.sparql.parser import parseUpdate

from gene_node_unifier import gene_node_unifier as gnu
from pr_uniprot_id_swapper import pr_uniprot_id_swapper as prs
from uniprot_gene_mapper import uniprot_gene_mapper as ugm
from utils import translator_utils
from utils.sparql_terms import InvalidTermError


class _Response:
    status_code = 204
    text = ""


@pytest.fixture
def sent(monkeypatch):
    """Capture SPARQL update bodies instead of POSTing them."""
    bodies = []

    def fake_post(url, data=None, **kwargs):
        bodies.append(data)
        return _Response()

    monkeypatch.setattr(translator_utils.SESSION, "post", fake_post)
    return bodies


def test_gene_unify_statement_is_valid_sparql_with_full_iris():
    stmt = gnu.build_gene_unify_statement(
        "ENSEMBL:ENSG00000141510", ["NCBIGene:7157", "NCBIGene:999"]
    )
    parseUpdate(stmt)
    assert "<http://identifiers.org/ensembl/ENSG00000141510>" in stmt
    assert "<http://identifiers.org/ncbigene/7157>" in stmt
    assert '"ENSEMBL:ENSG00000141510"' in stmt
    assert '"NCBIGene:999"' in stmt


@pytest.mark.parametrize("targets", [["HGNC:11998"], [], ["NCBIGene:1 2"]])
def test_gene_unify_statement_rejects_unusable_targets(targets):
    with pytest.raises(InvalidTermError):
        gnu.build_gene_unify_statement("ENSEMBL:ENSG00000141510", targets)


def test_gene_batch_skips_bad_item_and_sends_the_rest(sent):
    gnu.update_gene_nodes_batch(
        {
            "ENSEMBL:ENSG00000141510": ["NCBIGene:7157"],
            "ENSEMBL:ENSG00000000003": ["UMLS:C0079419"],  # unknown prefix
        }
    )
    assert len(sent) == 1
    parseUpdate(sent[0])
    assert "ENSG00000141510" in sent[0]
    assert "ENSG00000000003" not in sent[0]


def test_pr_swap_queries_are_valid_sparql():
    pr_iri, xref = "http://purl.obolibrary.org/obo/PR_P04637", "UniProtKB:P04637"
    parseUpdate(prs.generate_rename_query(pr_iri, xref))
    xref_query = prs.generate_xref_update_query(pr_iri, xref)
    parseUpdate(xref_query)
    assert '"UniProtKB:P04637"' in xref_query
    assert '"PR:P04637"' in xref_query


def test_pr_batch_skips_malformed_pair(sent):
    prs.update_triples_batch(
        [
            ("http://purl.obolibrary.org/obo/PR_P04637", "UniProtKB:P04637"),
            ("http://purl.obolibrary.org/obo/PR_bad>iri", "UniProtKB:P00000"),
        ]
    )
    assert len(sent) == 1
    parseUpdate(sent[0])
    assert "P00000" not in sent[0]


def test_gene_protein_triple_and_insert_are_valid_sparql(sent):
    triple = ugm.build_gene_protein_triple("NCBIGene:7157", "UniProtKB:P04637")
    assert triple == (
        "<http://identifiers.org/ncbigene/7157> "
        "<http://www.w3.org/2000/01/rdf-schema#subClassOf> [ "
        "a <http://www.w3.org/2002/07/owl#Restriction> ; "
        "<http://www.w3.org/2002/07/owl#onProperty> <http://purl.obolibrary.org/obo/RO_0003000> ; "
        "<http://www.w3.org/2002/07/owl#someValuesFrom> <https://identifiers.org/uniprot/P04637> ] ."
    )
    ugm.insert_triples_in_batch([triple])
    parseUpdate(sent[0])


def test_gene_protein_link_is_an_existential_restriction_not_an_assertion():
    """Genes and proteins are classes: the link must not make them individuals (CL_KG #92)."""
    from rdflib import BNode, Graph, URIRef
    from rdflib.namespace import OWL, RDFS

    gene = URIRef("http://identifiers.org/ncbigene/7157")
    protein = URIRef("https://identifiers.org/uniprot/P04637")
    produces = URIRef("http://purl.obolibrary.org/obo/RO_0003000")

    g = Graph()
    g.update(f"INSERT DATA {{ {ugm.build_gene_protein_triple('NCBIGene:7157', 'UniProtKB:P04637')} }}")

    assert (gene, produces, protein) not in g
    restrictions = list(g.objects(gene, RDFS.subClassOf))
    assert len(restrictions) == 1 and isinstance(restrictions[0], BNode)
    r = restrictions[0]
    assert (r, OWL.onProperty, produces) in g
    assert (r, OWL.someValuesFrom, protein) in g


ENS = "http://identifiers.org/ensembl/"
NCBI = "http://identifiers.org/ncbigene/"
EX = "http://example.org/"


def _gene_fixture_graph():
    from rdflib import Graph, Literal, URIRef
    from rdflib.namespace import OWL, RDF, RDFS

    g = Graph()
    for ens in ("ENSG1", "ENSG2", "ENSG3", "ENSG4"):
        node = URIRef(ENS + ens)
        g.add((node, RDF.type, OWL.Class))
        g.add((node, RDFS.label, Literal(ens)))
        g.add((URIRef(EX + "cell_" + ens), URIRef(EX + "expresses"), node))
    g.add((URIRef(NCBI + "100"), RDFS.label, Literal("already there")))
    g.add((URIRef(ENS + "ENSG1"), URIRef(EX + "near"), URIRef(ENS + "ENSG2")))
    return g


GENE_BATCH = {
    "ENSEMBL:ENSG1": ["NCBIGene:100", "ENSEMBL:ENSG1", "HGNC:1"],
    "ENSEMBL:ENSG2": ["NCBIGene:200", "ENSEMBL:ENSG2"],
    "ENSEMBL:ENSG3": ["ENSEMBL:ENSG3", "HGNC:3"],  # no NCBIGene: keeps its node
    "ENSEMBL:ENSG4": ["NCBIGene:100"],  # second Ensembl ID of the same gene
    "ENSEMBL:ENSG9": ["NCBIGene:900"],  # not in the store: nothing written
    "ENSEMBL:ENSG5": ["UMLS:C1"],  # invalid: skipped
}


def test_gene_batch_update_matches_per_item_statements():
    old, new = _gene_fixture_graph(), _gene_fixture_graph()
    for ens, ids in GENE_BATCH.items():
        try:
            old.update(gnu.build_gene_unify_statement(ens, ids))
        except InvalidTermError:
            pass
    update, items, skipped = gnu.build_gene_unify_update(GENE_BATCH)
    parseUpdate(update)
    new.update(update)
    assert (items, skipped) == (5, 1)
    assert set(old) == set(new)


def test_gene_batch_of_self_mappings_only_adds_xrefs():
    update, items, _ = gnu.build_gene_unify_update({"ENSEMBL:ENSG3": ["ENSEMBL:ENSG3", "HGNC:3"]})
    assert items == 1
    assert "DELETE" not in update


def test_gene_batch_with_chain_falls_back_to_per_item_statements(sent):
    batch = {"ENSEMBL:ENSG1": ["ENSEMBL:ENSG2"], "ENSEMBL:ENSG2": ["NCBIGene:200"]}
    assert gnu.has_chain(batch)
    result = gnu.update_gene_nodes_batch(batch)
    assert result.statements == 2
    assert "VALUES" not in sent[0]
    assert not gnu.has_chain(GENE_BATCH)


PR = "http://purl.obolibrary.org/obo/PR_"
UNI = "https://identifiers.org/uniprot/"
XREF = "http://www.geneontology.org/formats/oboInOwl#hasDbXref"


def _pr_fixture_graph():
    from rdflib import Graph, Literal, URIRef
    from rdflib.namespace import RDFS

    g = Graph()
    xref = URIRef(XREF)
    for pr, uniprot in [("P1", "P1"), ("Q1", "P1"), ("P2", "P2"), ("P3", "P3")]:
        node = URIRef(PR + pr)
        g.add((node, RDFS.label, Literal(pr)))
        g.add((node, xref, Literal("UniProtKB:" + uniprot)))
        g.add((URIRef(EX + "cell_" + pr), URIRef(EX + "has_marker"), node))
    g.add((URIRef(PR + "P3"), xref, Literal("UniProtKB:P33")))  # two UniProtKB xrefs
    return g


PR_PAIRS = [
    (PR + "P1", "UniProtKB:P1"),
    (PR + "Q1", "UniProtKB:P1"),  # second PR term for the same protein
    (PR + "P2", "UniProtKB:P2"),
    (PR + "P2", "UniProtKB:P2"),  # duplicate pair (both Ubergraph queries)
    (PR + "P3", "UniProtKB:P3"),
    (PR + "P3", "UniProtKB:P33"),  # same PR term, second protein
    (PR + "P9", "UniProtKB:P9"),  # not in the store
    (PR + "bad>iri", "UniProtKB:P0"),  # invalid: skipped
]


def test_pr_batch_update_matches_per_pair_queries():
    old, new = _pr_fixture_graph(), _pr_fixture_graph()
    for pr_iri, xref in PR_PAIRS:
        try:
            queries = [prs.generate_rename_query(pr_iri, xref), prs.generate_xref_update_query(pr_iri, xref)]
        except InvalidTermError:
            continue
        for query in queries:
            old.update(query)
    update, items, skipped = prs.build_swap_update(PR_PAIRS)
    parseUpdate(update)
    new.update(update)
    assert (items, skipped) == (7, 1)
    assert len(old) == len(_pr_fixture_graph())  # sanity: renames, not copies
    assert set(old) == set(new)
