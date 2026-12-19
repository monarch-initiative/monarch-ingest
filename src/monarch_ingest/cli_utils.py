import csv
import glob
import os
import sqlite3
import subprocess
import sys
import tarfile
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from functools import lru_cache
from pathlib import Path
from typing import Optional

import duckdb
import pandas
import pystow
import requests
import sh
import yaml
from biolink_model.datamodel import model  # import the pythongen biolink model to get the version
from linkml_runtime import SchemaView
from linkml.utils.helpers import convert_to_snake_case

from koza.graph_operations import (
    closurize_graph,
    compute_information_content,
    merge_graphs,
    prepare_merge_config_from_paths,
    generate_qc_report,
)
from koza.graph_operations.graph_schema import export_schema
from koza.model.graph_operations import ClosurizeConfig, QCReportConfig, KGXFormat, InformationContentConfig

from koza.runner import KozaRunner
from koza.model.formats import OutputFormat
from linkml_runtime.utils.formatutils import camelcase

from monarch_ingest.utils.ingest_utils import (
    ingest_output_exists,
    file_exists,
    get_ingests,
    get_release_metadata_sources,
    ingest_urls,
    is_metadata_only,
)
from monarch_ingest.utils.log_utils import get_logger
from monarch_ingest.utils.source_filters import SOURCE_FILTERS
from monarch_ingest.utils.export_utils import export


OUTPUT_DIR = "output"
GENOTYPE_TO_PHENOTYPE = "biolink:GenotypeToPhenotypicFeatureAssociation"

# URLs for model files from monarch-app
MODEL_YAML_URL = "https://raw.githubusercontent.com/monarch-initiative/monarch-app/main/backend/src/monarch_py/datamodels/model.yaml"
SIMILARITY_YAML_URL = "https://raw.githubusercontent.com/monarch-initiative/monarch-app/main/backend/src/monarch_py/datamodels/similarity.yaml"


def connect_duckdb(database, read_only: bool = False) -> duckdb.DuckDBPyConnection:
    """`duckdb.connect`, capped by DUCKDB_MEMORY_LIMIT (e.g. "20GB") and
    DUCKDB_THREADS (e.g. "4") from the environment, when set.

    DuckDB defaults to 80% of RAM and one thread per core; steps like
    prepare-solr (which materializes every denormalized edge) reach that on a
    small host. Under a cap DuckDB spills to disk instead, and fewer threads
    keep its working set closer to the cap. koza reads DUCKDB_MEMORY_LIMIT too.
    """
    conn = duckdb.connect(str(database), read_only=read_only)
    if limit := os.environ.get("DUCKDB_MEMORY_LIMIT"):
        conn.execute("SET memory_limit = '{}'".format(limit.replace("'", "''")))
    if threads := os.environ.get("DUCKDB_THREADS"):
        conn.execute(f"SET threads = {int(threads)}")
    return conn


def ensure_model_files(force: bool = True) -> tuple[Path, Path]:
    """
    Download model.yaml and similarity.yaml files to current directory using pystow.
    Returns tuple of (model_yaml_path, similarity_yaml_path)

    Args:
        force: If True (default), always re-download files from source
    """
    import shutil

    # Use pystow to download and cache files
    module = pystow.module("monarch-ingest")
    cached_model_path = module.ensure("model.yaml", url=MODEL_YAML_URL, force=force)
    cached_similarity_path = module.ensure("similarity.yaml", url=SIMILARITY_YAML_URL, force=force)

    # Copy to current directory for backward compatibility
    local_model_path = Path("model.yaml")
    local_similarity_path = Path("similarity.yaml")

    if force or not local_model_path.exists() or local_model_path.stat().st_mtime < cached_model_path.stat().st_mtime:
        shutil.copy2(cached_model_path, local_model_path)

    if (
        force
        or not local_similarity_path.exists()
        or local_similarity_path.stat().st_mtime < cached_similarity_path.stat().st_mtime
    ):
        shutil.copy2(cached_similarity_path, local_similarity_path)

    return local_model_path, local_similarity_path


def transform_one(
    ingest: Optional[str] = None,
    output_dir: str = OUTPUT_DIR,
    row_limit: Optional[int] = None,
    force: Optional[bool] = False,
    verbose: Optional[bool] = None,
    log: bool = False,
):
    logger = get_logger(name=ingest if log else None, verbose=verbose)

    ingests = get_ingests()

    if ingest not in ingests:
        # if log: logger.removeHandler(fh)
        raise ValueError(f"{ingest} is not a valid ingest - see ingests.yaml for a list of options")

    if is_metadata_only(ingests[ingest]):
        raise ValueError(
            f"{ingest} is a metadata-only entry (contributes to the build receipt but is not a transform)"
        )

    logger.info(f"Running ingest: {ingest}")
    # If urls can be resolved (url-style or kozahub repo-style), just download and copy.
    urls = ingest_urls(ingests[ingest])
    if urls:
        logger.info(
            f"{ingest} has been found to be modular, downloading provided urls to {output_dir}/transform_output"
        )
        save_as_map = ingests[ingest].get("save_as", {})
        # A filtered entry downloads to data/<ingest>/ and the filter writes transform_output.
        source_filter = ingests[ingest].get("filter")
        download_dir = f"data/{ingest}" if source_filter else f"{output_dir}/transform_output"
        for url in urls:
            filename = url.split("/")[-1]
            filename = save_as_map.get(filename, filename)
            # Creates/checks existance of the download directory
            os.makedirs(download_dir, exist_ok=True)
            if Path(f"{download_dir}/{filename}").is_file() and not force:
                logger.info(f"{ingest}: {url} already found at {download_dir}/{filename}")
                continue

            response = requests.get(url, allow_redirects=True)
            response.raise_for_status()  # Raise an exception for HTTP error status codes (4xx, 5xx)
            with open(f"{download_dir}/{filename}", "wb") as f:
                f.write(response.content)
                logger.info(f"{ingest}: {url} downloaded to {download_dir}/{filename}")
        if source_filter:
            logger.info(f"{ingest}: applying the {source_filter} filter")
            SOURCE_FILTERS[source_filter](
                Path(download_dir), Path(f"{output_dir}/transform_output"), Path(f"{output_dir}/qc")
            )
        return

    source_file = Path(Path(__file__).parent, ingests[ingest]["config"])

    if not Path(source_file).is_file():
        # if log: logger.removeHandler(fh)
        raise ValueError(f"Source file {source_file} does not exist")

    if ingest_output_exists(ingest, f"{output_dir}/transform_output") and not force:
        logger.info(f"Transformed output exists - skipping ingest: {ingest} - To run this ingest anyway, use --force")
        # if log: logger.removeHandler(fh)
        return

    config, runner = KozaRunner.from_config_file(
        config_filename=source_file.as_posix(),
        output_dir=f"{output_dir}/transform_output",
        output_format=OutputFormat.tsv,
        row_limit=row_limit,
        show_progress=verbose or False,
    )
    runner.run()

    if not ingest_output_exists(ingest, f"{output_dir}/transform_output"):
        # if log: logger.removeHandler(fh)
        raise FileNotFoundError(f"Ingest {ingest} did not produce the the expected output")

    # if log: logger.removeHandler(fh)


def transform_phenio(
    output_dir: str = OUTPUT_DIR,
    force: bool = False,
    verbose: Optional[bool] = False,
    log: bool = False,
):
    # if log: fh = add_log_fh(logger, "logs/phenio.log")
    logger = get_logger(name="phenio" if log else None, verbose=verbose)

    phenio_tar = "data/monarch/kg-phenio.tar.gz"
    if not Path(phenio_tar).is_file():
        # if log: logger.removeHandler(fh)
        raise FileNotFoundError("data/monarch/kg-phenio.tar.gz")

    # TODO: can this be fetched from a purl?
    biolink_model_schema = SchemaView(
        f"https://raw.githubusercontent.com/biolink/biolink-model/v{model.version}/biolink-model.yaml"
    )

    nodefile = "merged-kg_nodes.tsv"
    edgefile = "merged-kg_edges.tsv"

    tar = tarfile.open(phenio_tar)
    tar.extract(nodefile, "data/monarch")
    tar.extract(edgefile, "data/monarch")

    Path(f"{output_dir}/transform_output").mkdir(parents=True, exist_ok=True)

    nodes = f"{output_dir}/transform_output/phenio_nodes.tsv"
    edges = f"{output_dir}/transform_output/phenio_edges.tsv"

    if (force is False) and file_exists(nodes) and file_exists(edges):
        logger.info(f"Transformed output exists - skipping ingest: Phenio - To run this ingest anyway, use --force")
        # if log: logger.removeHandler(fh)
        return

    nodes_df = pandas.read_csv(
        f"data/monarch/{nodefile}", sep="\t", dtype="string", quoting=csv.QUOTE_NONE, lineterminator="\n"
    )
    nodes_df = nodes_df[~nodes_df["id"].str.contains("omim.org|hgnc_id")]
    nodes_df = nodes_df[~nodes_df["id"].str.startswith("MGI:")]

    # kg-phenio publishes Drosophila and C. elegans anatomy nodes with
    # all-uppercase prefixes (FBBT:, WBBT:) instead of the canonical OBO
    # Foundry mixed-case form (FBbt:, WBbt:) that the Alliance gene-expression
    # ingest (and other consumers) use. ~28k FBBT nodes and ~7.5k WBBT nodes
    # in kg-phenio, all under the wrong case. Without this normalization,
    # every Drosophila and C. elegans alliance_gene_to_expression edge goes
    # dangling (~503k edges, the bulk of that ingest's anatomy side).
    #
    # Short-term workaround. Tracking upstream fix in kg-phenio (the
    # IRI->CURIE conversion in their OWL-to-TSV step uppercases the prefix);
    # once that lands this block becomes a no-op and can be removed.
    #
    # (The previous `obo_prefixes_to_repair = ["FBbt","WBbt","ZFA","XAO"]`
    # block that rewrote `OBO:X_xxx -> X:xxx` is removed: the current
    # kg-phenio release has 0 nodes / 0 edges of that shape for any of the
    # four prefixes, so the block was unreachable. If `OBO:`-shaped IDs
    # reappear in some future kg-phenio output, restore as needed.)
    case_normalizations = {"FBBT:": "FBbt:", "WBBT:": "WBbt:"}
    for old, new in case_normalizations.items():
        nodes_df["id"] = nodes_df["id"].str.replace(old, new, regex=False)

    # These bring in nodes necessary for other ingests, but won't capture the same_as / equivalentClass
    # associations that we'll also need
    exclude_prefixes = ["HGNC", "FlyBase", "http", "biolink"]

    Path(f"{output_dir}/qc/").mkdir(parents=True, exist_ok=True)
    excluded_nodes = nodes_df[nodes_df["id"].str.startswith(tuple(exclude_prefixes))]
    nodes_df = nodes_df[~nodes_df["id"].str.startswith(tuple(exclude_prefixes))]

    # Drop phenio Gene nodes for taxa already covered by the per-species
    # ncbi_gene ingest (its TSVs are the authoritative source). Other taxa
    # phenio carries (cat, sheep, horse, rabbit, macaque, marmoset, hamster,
    # goat, quail, medaka, etc.) have no other ingest, so we keep them.
    ncbi_gene_covered_taxa = {
        "NCBITaxon:9031",  # Gallus gallus (chicken)
        "NCBITaxon:9615",  # Canis lupus familiaris (dog)
        "NCBITaxon:9823",  # Sus scrofa (pig)
        "NCBITaxon:9913",  # Bos taurus (cow)
        "NCBITaxon:227321",  # Neurospora crassa
    }
    gene_mask = nodes_df["category"] == "biolink:Gene"
    duplicate_gene_mask = gene_mask & nodes_df["in_taxon"].isin(ncbi_gene_covered_taxa)
    if duplicate_gene_mask.any():
        excluded_nodes = pandas.concat([excluded_nodes, nodes_df[duplicate_gene_mask]])
        logger.info(
            f"Removing {int(duplicate_gene_mask.sum())} phenio Gene nodes for taxa already covered by ncbi_gene"
        )
        nodes_df = nodes_df[~duplicate_gene_mask]

    # Drop Gene-category rows with no in_taxon. They're a handful of orphan
    # NCBIGene stubs (one is literally `NCBIGene:None`, the rest have empty
    # name/description/xref) — without a taxon we can't responsibly include
    # them under the cross-species expansion rationale.
    gene_mask = nodes_df["category"] == "biolink:Gene"
    empty_taxon_gene_mask = gene_mask & nodes_df["in_taxon"].fillna("").eq("")
    if empty_taxon_gene_mask.any():
        excluded_nodes = pandas.concat([excluded_nodes, nodes_df[empty_taxon_gene_mask]])
        logger.info(
            f"Removing {int(empty_taxon_gene_mask.sum())} phenio Gene nodes with empty in_taxon"
        )
        nodes_df = nodes_df[~empty_taxon_gene_mask]

    # Replace biolink:Occurrent category with biolink:BiologicalProcessOrActivity as a fallback to rescue
    # GO nodes that are getting a mixin category of Occurrent that we don't want to exclude all of
    nodes_df["category"] = nodes_df["category"].str.replace("biolink:Occurrent", "biolink:BiologicalProcessOrActivity")

    valid_node_categories = {
        f"biolink:{camelcase(cat)}" for cat in biolink_model_schema.class_descendants("named thing")
    }
    phenio_node_categories = set(nodes_df["category"].unique())
    invalid_node_categories = phenio_node_categories - valid_node_categories
    if invalid_node_categories:
        logger.error(f"Invalid node categories: {invalid_node_categories}")
        invalid_node_categories_df = nodes_df[nodes_df["category"].isin(invalid_node_categories)]
        excluded_nodes = pandas.concat([excluded_nodes, invalid_node_categories_df])
        logger.error(f"Removing {len(invalid_node_categories_df)} nodes with invalid categories")
        nodes_df = nodes_df[~nodes_df["category"].isin(invalid_node_categories)]

    excluded_nodes.to_csv(f"{output_dir}/qc/excluded_phenio_nodes.tsv", sep="\t", index=False)

    nodes_df.to_csv(nodes, sep="\t", index=False)

    edges_df = pandas.read_csv(
        f"data/monarch/{edgefile}", sep="\t", dtype="string", quoting=csv.QUOTE_NONE, lineterminator="\n"
    )
    edges_df.drop(
        edges_df.columns.difference(
            [
                "id",
                "subject",
                "predicate",
                "object",
                "category",
                "primary_knowledge_source",
                "aggregator_knowledge_source",
                "knowledge_level",
                "agent_type",
                "original_predicate",
            ]
        ),
        axis=1,
        inplace=True,
    )

    # if knowledge level doesn't exist, add it and assign to knowledge_assertion
    if "knowledge_level" not in edges_df.columns:
        edges_df["knowledge_level"] = "knowledge_assertion"
    # same for agent_type, setting it to manual_agent
    if "agent_type" not in edges_df.columns:
        edges_df["agent_type"] = "manual_agent"

    # prepend infores:monarchinitiative to the aggregator_knowledge_source column for edges that don't have it
    edges_df["aggregator_knowledge_source"] = edges_df["aggregator_knowledge_source"].apply(
        lambda x: f"infores:monarchinitiative|{x}" if not x.startswith("infores:monarchinitiative") else x
    )

    edges_df = edges_df[edges_df["predicate"].str.contains(":")]

    # assign level association category if edge category is empty
    edges_df["category"] = edges_df["category"].fillna("biolink:Association")

    # Match the node-side FBBT/WBBT -> FBbt/WBbt case normalization so
    # phenio's internal anatomy-anatomy edges (subClassOf, part_of, etc.)
    # also use the canonical OBO Foundry prefix and don't break under the
    # node renaming above. Short-term workaround; remove once kg-phenio
    # emits canonical-case prefixes.
    for old, new in case_normalizations.items():
        for field in ["subject", "object"]:
            edges_df[field] = edges_df[field].str.replace(old, new, regex=False)

    # Edge-side prefix exclusions are narrower than node-side: HGNC edges
    # need a finer carve-out (see below), so they're handled separately.
    edge_exclude_prefixes = [p for p in exclude_prefixes if p != "HGNC"]
    edges_df = edges_df[
        ~edges_df["subject"].str.startswith(tuple(edge_exclude_prefixes))
        & ~edges_df["object"].str.startswith(tuple(edge_exclude_prefixes))
    ]

    # HGNC-incident edges: drop the `biolink:subclass_of` typing-axiom
    # shape (e.g. `HGNC:X subclass_of biolink:Gene`). That's pure clutter —
    # gene typing already comes from hgnc_gene's `category` column. Keep
    # the rest, crucially the ~6k disease→gene assertions whose
    # `original_predicate` is RO:0004003 ("has material basis in germline
    # mutation in") and a small RO:0004020 / RO:0004004 tail. They flatten
    # to `biolink:related_to` in the biolink mapping but the specific RO
    # term (preserved as original_predicate, see 0f0ee6e) is the signal —
    # OMIM/Orphanet germline disease-gene calls aggregated by phenio.
    hgnc_typing_mask = (
        (edges_df["subject"].str.startswith("HGNC:") | edges_df["object"].str.startswith("HGNC:"))
        & (edges_df["predicate"] == "biolink:subclass_of")
    )
    if hgnc_typing_mask.any():
        logger.info(
            f"Removing {int(hgnc_typing_mask.sum())} HGNC-incident biolink:subclass_of typing-axiom edges"
        )
        edges_df = edges_df[~hgnc_typing_mask]

    # Remove edges where the subject or object is NA
    edges_df = edges_df[~edges_df["subject"].isna() & ~edges_df["object"].isna()]

    valid_predicates = {
        f"biolink:{convert_to_snake_case(pred)}" for pred in biolink_model_schema.slot_descendants("related to")
    }
    phenio_predicates = set(edges_df["predicate"].unique())
    invalid_predicates = phenio_predicates - valid_predicates
    if invalid_predicates:
        logger.error(f"Invalid predicates found in Phenio associations: {invalid_predicates}")
        invalid_edges_df = edges_df[edges_df["predicate"].isin(invalid_predicates)]
        logger.error(f"Removing {invalid_edges_df.shape[0]} edges with invalid predicates")
        edges_df = edges_df[~edges_df["predicate"].isin(invalid_predicates)]

    valid_edge_categories = {
        f"biolink:{camelcase(cat)}" for cat in biolink_model_schema.class_descendants("association")
    }
    phenio_edge_categories = set(edges_df["category"].unique())
    invalid_edge_categories = phenio_edge_categories - valid_edge_categories
    if invalid_edge_categories:
        logger.error(f"Invalid edge categories: {invalid_edge_categories}")
        invalid_edge_categories_df = edges_df[edges_df["category"].isin(invalid_edge_categories)]
        logger.error(f"Removing {len(invalid_edge_categories_df)} edges with invalid categories")
        edges_df = edges_df[~edges_df["category"].isin(invalid_edge_categories)]

    edges_df.to_csv(edges, sep="\t", index=False)
    Path(f"data/monarch/{nodefile}").unlink()
    Path(f"data/monarch/{edgefile}").unlink()

    if not file_exists(nodes) or not file_exists(edges):
        # if log: logger.removeHandler(fh)
        raise FileNotFoundError("Phenio transform did not produce the expected output")

    # if log: logger.removeHandler(fh)


def transform_all(
    output_dir: str = OUTPUT_DIR,
    row_limit: Optional[int] = None,
    force: bool = False,
    verbose: Optional[bool] = None,
    log: bool = False,
):
    # if log: fh = add_log_fh(logger, Path(f"logs/all_ingests.log"))
    logger = get_logger(name="all_ingests" if log else None, verbose=verbose)

    # TODO:
    # - check for data - download if missing (maybe y/n prompt?)
    # - check for difference in data? maybe implement in kghub downloder instead?

    try:
        transform_phenio(output_dir=output_dir, force=force)
    except Exception as e:
        logger.error(f"Error running Phenio ingest: {e}")

    ingests = {k: v for k, v in get_ingests().items() if not is_metadata_only(v)}

    # Determine optimal number of workers based on CPU cores
    # Use min of (cpu_count, number_of_ingests, 8) to avoid overwhelming the system
    max_workers = min(os.cpu_count() or 4, len(ingests), 8)
    logger.info(f"Running {len(ingests)} ingests with {max_workers} parallel workers")
    
    start_time = time.time()
    completed_count = 0
    
    # Run ingests in parallel using ProcessPoolExecutor for true CPU parallelism
    with ProcessPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(
                transform_one,
                ingest,
                output_dir,
                row_limit,
                force,
                verbose,
                log,
            ): ingest
            for ingest in ingests
        }
        
        for future in as_completed(futures):
            ingest = futures[future]
            try:
                future.result()
                completed_count += 1
                elapsed = time.time() - start_time
                logger.info(f"Completed ingest: {ingest} ({completed_count}/{len(ingests)}) - {elapsed:.1f}s elapsed")
            except Exception as e:
                completed_count += 1
                elapsed = time.time() - start_time
                logger.error(f"Error running ingest {ingest} ({completed_count}/{len(ingests)}) - {elapsed:.1f}s elapsed: {e}")
    
    total_time = time.time() - start_time
    logger.info(f"Completed all {len(ingests)} ingests in {total_time:.2f} seconds using {max_workers} parallel workers")

    # if log: logger.removeHandler(fh)


def download_release_metadata(
    sources: Optional[list] = None,
    output_dir: str = "data/release-metadata",
):
    """Fetch each kozahub repo's `release-metadata.yaml`.

    `sources` is a list of `(repo, url)` tuples; defaults to whatever
    `ingests.yaml` declares (`metadata_url:` override, otherwise the standard
    GitHub-releases asset URL). Missing or unreachable files log a warning
    and are skipped. Returns the list of repos for which a file was written.
    """
    logger = get_logger()
    if sources is None:
        sources = get_release_metadata_sources()

    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)

    written = []
    for repo, url in sources:
        try:
            resp = requests.get(url, allow_redirects=True, timeout=30)
        except requests.RequestException as e:
            logger.warning(f"release-metadata.yaml fetch failed for {repo}: {e}")
            continue
        if resp.status_code == 404:
            logger.warning(f"release-metadata.yaml not found for {repo} (skipping)")
            continue
        if not resp.ok:
            logger.warning(
                f"release-metadata.yaml fetch returned {resp.status_code} for {repo} (skipping)"
            )
            continue
        (out / f"{repo}.yaml").write_bytes(resp.content)
        written.append(repo)
        logger.info(f"Fetched release-metadata.yaml for {repo}")

    logger.info(f"Wrote release-metadata for {len(written)}/{len(sources)} repos to {output_dir}")
    return written


def get_release_version():
    import datetime

    return datetime.datetime.now().strftime("%Y-%m-%d")


def merge_files(
    name: str = "monarch-kg",
    input_dir: str = f"{OUTPUT_DIR}/transform_output",
    output_dir: str = OUTPUT_DIR,
    verbose: Optional[bool] = None,
):
    """
    Merge KGX files using koza graph operations.

    Args:
        name: Name of the output KG
        input_dir: Directory containing node/edge TSV files
        output_dir: Directory for output files
        verbose: Verbosity level
    """
    _merge_files_koza(name=name, input_dir=input_dir, output_dir=output_dir, verbose=verbose)


def _merge_files_koza(
    name: str = "monarch-kg",
    input_dir: str = f"{OUTPUT_DIR}/transform_output",
    output_dir: str = OUTPUT_DIR,
    verbose: Optional[bool] = None,
):
    """
    Merge KGX files using koza graph operations.

    Pipeline: join → normalize → prune
    """
    logger = get_logger(None, verbose)

    # Discover node and edge files
    node_files = glob.glob(f"{input_dir}/*_nodes.tsv") + glob.glob(f"{input_dir}/*_nodes.jsonl")
    edge_files = glob.glob(f"{input_dir}/*_edges.tsv") + glob.glob(f"{input_dir}/*_edges.jsonl")

    logger.info(f"Found {len(node_files)} node files, {len(edge_files)} edge files")

    # Collect SSSOM mapping files
    mapping_files = glob.glob("data/monarch/*.sssom.tsv")
    logger.info(f"Found {len(mapping_files)} SSSOM mapping files")

    # Prepare output database path
    database_path = Path(output_dir) / f"{name}.duckdb"

    # Run merge pipeline (join → normalize → prune)
    logger.info("Running koza merge pipeline (join → normalize → prune)...")

    config = prepare_merge_config_from_paths(
        node_files=[Path(f) for f in node_files],
        edge_files=[Path(f) for f in edge_files],
        mapping_files=[Path(f) for f in mapping_files],
        output_database=database_path,
        skip_normalize=False,
        skip_prune=False,
        keep_singletons=True,
        quiet=not verbose if verbose is not None else True,
        show_progress=verbose or False,
        # Export as tar.gz archive for GitHub releases
        export_final=True,
        export_directory=Path(output_dir),
        archive=True,
        compress=True,
        graph_name=name,
        output_format=KGXFormat.TSV,
        # Require primary_knowledge_source on all edges (issue #1276)
        required_edge_fields=["primary_knowledge_source"],
        # Collapse to a single value on both nodes and edges. koza >=2.6 preserves
        # Biolink-multivalued slots, which flips several slots monarch treats as
        # scalar from a string to a list. category, in_taxon, and type are
        # `Optional[str]` in the monarch-app model (and Solr / the QC report SQL /
        # the similarity engine all assume scalar) — keep the historical scalar
        # convention for exactly those. Everything genuinely multivalued (xref,
        # synonym, publications, has_evidence, aggregator_knowledge_source, ...)
        # stays a list.
        force_single_valued=["category", "in_taxon", "type"],
    )

    result = merge_graphs(config)

    if not result.success:
        raise RuntimeError(f"Merge failed: {result.errors}")

    logger.info(f"Merge completed: {result.final_stats.nodes:,} nodes, {result.final_stats.edges:,} edges")

    # Log exported archive
    if result.exported_files:
        for exported_file in result.exported_files:
            logger.info(f"Exported archive: {exported_file}")

    # Group by provided_by. Koza's merge currently overrides both provided_by
    # and file_source to the per-TSV name, so the two are functionally identical
    # here, but provided_by is the semantically correct axis (qc_expect.yaml
    # keys are organized under `provided_by:`).
    logger.info("Generating QC report...")
    qc_config = QCReportConfig(
        database_path=database_path,
        output_file=Path(output_dir) / "qc_report.yaml",
        group_by="provided_by",
        quiet=not verbose if verbose is not None else True,
    )
    generate_qc_report(qc_config)

    # Create information_resource table from infores catalog
    logger.info("Creating information_resource table...")
    db = connect_duckdb(str(database_path))
    db.execute(
        "create or replace table information_resource as select * from read_json('data/infores/infores_catalog.jsonl')"
    )
    db.close()


def apply_closure(
    name: str = "monarch-kg",
    closure_file: str = f"data/monarch/phenio-relation-filtered.tsv",
    output_dir: str = OUTPUT_DIR,
):
    """Closurize the merged KG in place and export its schema.

    Expands `subject` / `object` / `disease_context_qualifier` along the phenio
    closure relation, decorates the other qualifier fields with their
    `_label` / `_category` / `_namespace` properties, and rolls up phenotype
    evidence into grouped aggregates. After closurize, writes
    `<output_dir>/<name>-schema.yaml` — the canonical KG-shape artifact
    monarch-app imports and lsolr loads from.
    """
    database_path = Path(output_dir) / f"{name}.duckdb"

    result = closurize_graph(
        ClosurizeConfig(
            database_path=database_path,
            closure_file=Path(closure_file),
            # full closure expansion for these fields
            edge_fields=["subject", "object", "disease_context_qualifier"],
            # just populate _label, _category, _namespace properties for these fields
            edge_fields_to_label=[
                "species_context_qualifier",
                "stage_qualifier",
                "sex_qualifier",
                "onset_qualifier",
                "frequency_qualifier",
            ],
            node_fields=["has_phenotype"],
            evidence_fields=["has_evidence", "publications"],
            # `e` is the closurize edges alias for the side-table constraint.
            additional_node_constraints="e.negated IS NULL OR e.negated = false OR e.negated = 'False'",
            grouping_fields=["subject", "negated", "predicate", "object"],
        )
    )
    if not result.success:
        raise RuntimeError(f"Closurize failed: {result.errors}")

    schema_yaml_path = Path(output_dir) / f"{name}-schema.yaml"
    conn = connect_duckdb(str(database_path), read_only=True)
    try:
        schema_yaml_path.write_text(export_schema(conn, project_denormalized=True))
    finally:
        conn.close()
    logger = get_logger()
    logger.info(f"Schema artifact written to {schema_yaml_path}")


def prepare_solr(
    name: str = "monarch-kg",
    output_dir: str = OUTPUT_DIR,
):
    """Materialize `_solr_edges` in the merged DuckDB ahead of the Solr load.

    `_solr_edges` is `denormalized_edges` plus `frequency_computed_sortable_float`
    — the field the Solr UI sorts phenotypes by prevalence on. Previously a
    per-doc Nashorn JS update processor on the association core handled this
    during indexing; doing it once, vectorised in DuckDB, is dramatically
    faster. Mapping mirrors HPO's frequency sub-ontology
    (HP:0040280..HP:0040285); rows without a quotient or known frequency
    qualifier get 0.0, matching the legacy processor.

    Split out as its own step because the Jenkinsfile fans the post-merge work
    out across parallel stages (kgx-graph-summary, connectivity-report, solr,
    kgx-transforms, neo4j-dump, sqlite) — all of which need to open the same
    duckdb. If the solr stage takes a write lock for this CREATE TABLE, every
    other stage races on the file lock. Running this sequentially before the
    fan-out lets every parallel reader use `read_only=True`.
    """
    database_path = Path(output_dir) / f"{name}.duckdb"
    logger = get_logger()
    logger.info(f"Materializing _solr_edges in {database_path}...")
    conn = connect_duckdb(str(database_path))
    # Row order of _solr_edges doesn't matter (Solr indexes by id), and keeping
    # it forces DuckDB to buffer the whole view: on a 31 GB host the untuned
    # CREATE TABLE passed 22 GB RSS under a 20 GB memory_limit.
    conn.execute("SET preserve_insertion_order = false")
    try:
        conn.execute(
            """
            CREATE OR REPLACE TABLE _solr_edges AS
            SELECT *,
                   CASE
                     WHEN has_quotient IS NOT NULL THEN CAST(has_quotient AS DOUBLE)
                     WHEN frequency_qualifier = 'HP:0040280' THEN 1.0
                     WHEN frequency_qualifier = 'HP:0040281' THEN 0.8
                     WHEN frequency_qualifier = 'HP:0040282' THEN 0.3
                     WHEN frequency_qualifier = 'HP:0040283' THEN 0.05
                     WHEN frequency_qualifier = 'HP:0040284' THEN 0.01
                     WHEN frequency_qualifier = 'HP:0040285' THEN 0.0
                     ELSE 0.0
                   END AS frequency_computed_sortable_float
            FROM denormalized_edges
            """
        )
    finally:
        conn.close()
    logger.info("Materialized _solr_edges")


def apply_information_content(
    name: str = "monarch-kg",
    output_dir: str = OUTPUT_DIR,
):
    """Compute the semantic-similarity precompute tables on the merged KG via koza.

    Builds `information_content` (term -> information content) and `closure_size`
    (entity -> #distinct closure subsumers of its phenotypes) into
    `<output_dir>/<name>.duckdb`. monarch-app's in-process similarity engine
    reads these straight from the KG artifact instead of rebuilding them per
    worker at startup (which was the source of the api memory spike).

    Run after `closure` (it reads the `closure` table closurize produces) and,
    like `prepare_solr`, before the parallel post-merge stages so it takes the
    write lock while every other stage can still open the duckdb read-only.

    `closure_size` covers every entity with has_phenotype associations (genes,
    diseases, genotypes and anything else), so the API can search any of them
    (monarch-app#1498). `information_content` comes from the closure alone, so
    widening the associations doesn't change it. The closure predicate
    (rdfs:subClassOf) and the unfiltered association categories match koza's
    defaults; they're passed explicitly so the Monarch contract is visible at
    the call site and independent of koza's defaults.
    """
    database_path = Path(output_dir) / f"{name}.duckdb"
    logger = get_logger()
    logger.info(f"Building information-content precompute tables in {database_path}...")
    result = compute_information_content(
        InformationContentConfig(
            database_path=database_path,
            closure_predicates=["rdfs:subClassOf"],
            association_categories=None,
            association_predicate="biolink:has_phenotype",
            include_negated=False,
        )
    )
    if not result.success:
        raise RuntimeError(f"information-content failed: {result.errors}")
    logger.info(
        f"Built information_content ({result.ic_term_count:,} terms) and "
        f"closure_size ({result.closure_size_entity_count:,} entities)"
    )

    # Annotation-based IC for the phenotype comparison release (corpora MONDO->HP,
    # MGI->MP, ZFIN->ZP, as rows of annotation_information_content). Written here,
    # in the sequential stage, so the parallel `pheno-comparisons` stage can open
    # the KG read-only.
    from pheno_comparisons import compute_information_content_tables

    for row in compute_information_content_tables(database_path):
        logger.info(
            f"Built annotation IC {row['corpus']} ({row['term_count']:,} terms, {row['entity_count']:,} entities)"
        )

    # Annotation IC for the Monarch API's other phenotype search groups (#1475 in monarch-app),
    # as more corpora of the same tables, so the API finds every corpus one way.
    for row in compute_search_annotation_ic(database_path):
        logger.info(
            f"Built annotation IC {row['corpus']} ({row['term_count']:,} terms, {row['entity_count']:,} entities)"
        )


def search_annotation_corpora() -> list:
    """Annotation corpora the Monarch API's phenotype search needs beyond the Exomiser comparison
    corpora pheno_comparisons builds (mondo_hp, mgi_mp, zfin_zp): one per remaining search group.

    The gene corpora use gene-to-phenotype edges only. A handful of HGNC -> HP edges carry the
    disease-to-phenotype category instead (monarch-app#1490); they're left out until that is fixed
    upstream.

    The genotype corpora (monarch-app#1498) use genotype-to-phenotype edges only, so a genotype
    corpus and a gene corpus can share a subject prefix (MGI, ZFIN, RGD) without mixing. MMRRC
    strains are genotypes under their own prefix.

    The API must pick a corpus by search group, not by prefix, before a KG with these corpora
    is served: an older API picks the first corpus that matches a prefix, which for MGI is now
    mgi_genotype_mp.
    """
    from pheno_comparisons.spec import GENE_TO_PHENOTYPE, Corpus

    return [
        Corpus(
            key=key,
            categories=[category],
            subject_prefixes=[subject_prefix],
            object_prefixes=[object_prefix],
            description=description,
        )
        for key, description, category, subject_prefix, object_prefix in (
            ("hgnc_hp", "human genes (HGNC) -> HP", GENE_TO_PHENOTYPE, "HGNC", "HP"),
            ("rgd_mp", "rat genes (RGD) -> MP", GENE_TO_PHENOTYPE, "RGD", "MP"),
            ("wb_wbphenotype", "C. elegans genes (WB) -> WBPhenotype", GENE_TO_PHENOTYPE, "WB", "WBPhenotype"),
            ("mgi_genotype_mp", "mouse genotypes (MGI) -> MP", GENOTYPE_TO_PHENOTYPE, "MGI", "MP"),
            ("mmrrc_mp", "mouse strains (MMRRC) -> MP", GENOTYPE_TO_PHENOTYPE, "MMRRC", "MP"),
            ("zfin_genotype_zp", "zebrafish genotypes (ZFIN) -> ZP", GENOTYPE_TO_PHENOTYPE, "ZFIN", "ZP"),
            ("rgd_genotype_mp", "rat genotypes (RGD) -> MP", GENOTYPE_TO_PHENOTYPE, "RGD", "MP"),
        )
    ]


def compute_search_annotation_ic(database_path: Path) -> list:
    """Write the annotation IC of each remaining search group into the KG's shared annotation-IC
    table and register it in the corpus table the API reads to map a search group to its corpus.

    Uses pheno_comparisons' own corpus code, so the filters, the registry schema and the
    rerun behaviour (only these corpora's rows are replaced) are the same as for its corpora.
    Needs write access to the KG, so it belongs in the sequential `information-content` stage.
    """
    from pheno_comparisons import CORPORA, compute_information_content_tables

    corpora = search_annotation_corpora()
    clash = sorted({c.key for c in corpora} & set(CORPORA))
    if clash:
        raise ValueError(f"search corpora {clash} clash with pheno_comparisons' own corpora")
    return compute_information_content_tables(database_path, corpora=corpora)


def build_pheno_comparisons(
    kg_version: str,
    name: str = "monarch-kg",
    output_dir: str = OUTPUT_DIR,
    metadata_dir: str = "data/release-metadata",
    memory_limit: Optional[str] = None,
    threads: Optional[int] = None,
):
    """Build the phenotype comparison tarballs into `<output_dir>/pheno-comparisons/`.

    These are the HP-HP / HP-MP / HP-ZP tables Exomiser uses for cross-species
    phenotype matching. Reads `<output_dir>/<name>.duckdb` read-only, so it runs in the parallel
    post-merge stage; needs the annotation-IC tables `information-content`
    writes. PHENIO / HP / MP / ZP versions for the logs come from the per-ingest
    release metadata (the kg-phenio entry). The tarballs upload with the rest of
    `output/` in the release step.
    """
    from pheno_comparisons import build_release, ontology_versions

    from monarch_ingest.release_metadata import load_per_ingest_metadata

    logger = get_logger()
    versions = ontology_versions(load_per_ingest_metadata(metadata_dir)) if Path(metadata_dir).is_dir() else {}
    logger.info(f"Building phenotype comparisons for KG {kg_version} (versions: {versions})")
    tarballs = build_release(
        Path(output_dir) / f"{name}.duckdb",
        Path(output_dir) / "pheno-comparisons",
        kg_version,
        versions=versions,
        work_dir=Path("data") / "pheno-comparisons-work",
        memory_limit=memory_limit,
        threads=threads,
    )
    for t in tarballs:
        logger.info(f"Wrote {t}")


#     sh.mv(database, f"{output_dir}/")


def sqlite_select_list(con, table: str) -> str:
    """SELECT list for copying `table` to SQLite: nested columns (see
    `is_nested_column_type`) become JSON text, everything else is copied as-is."""
    parts = []
    for name, col_type, *_ in con.execute(f"DESCRIBE {table}").fetchall():
        if is_nested_column_type(col_type):
            parts.append(f'to_json("{name}")::VARCHAR AS "{name}"')
        else:
            parts.append(f'"{name}"')
    return ", ".join(parts)


def load_sqlite():
    """
    Load data from DuckDB to SQLite using DuckDB's SQLite extension.
    Creates monarch-kg.db.
    """
    logger = get_logger()

    # Remove existing SQLite database
    sqlite_db_path = Path("output/monarch-kg.db")
    if sqlite_db_path.exists():
        sqlite_db_path.unlink()

    logger.info("Loading data from DuckDB to SQLite...")

    # Create empty SQLite database first so DuckDB can attach to it
    sqlite3.connect('output/monarch-kg.db').close()

    # Connect to the DuckDB database
    con = connect_duckdb('output/monarch-kg.duckdb', read_only=True)

    try:
        # Install and load SQLite extension
        con.execute("INSTALL sqlite")
        con.execute("LOAD sqlite")

        # Attach the SQLite database (now it exists)
        con.execute("ATTACH 'output/monarch-kg.db' AS sqlite_db (TYPE SQLITE, READ_ONLY FALSE)")

        # Copy tables from DuckDB to SQLite
        logger.info("Loading nodes...")
        con.execute(f"CREATE TABLE sqlite_db.nodes AS SELECT {sqlite_select_list(con, 'nodes')} FROM nodes")

        logger.info("Loading edges...")
        con.execute(f"CREATE TABLE sqlite_db.edges AS SELECT {sqlite_select_list(con, 'edges')} FROM edges")

        logger.info("Loading denormalized_nodes...")
        con.execute(f"CREATE TABLE sqlite_db.denormalized_nodes AS SELECT {sqlite_select_list(con, 'denormalized_nodes')} FROM denormalized_nodes")

        logger.info("Loading denormalized_edges...")
        con.execute(f"CREATE TABLE sqlite_db.denormalized_edges AS SELECT {sqlite_select_list(con, 'denormalized_edges')} FROM denormalized_edges")

        # Load closure from TSV file
        logger.info("Loading closure...")
        con.execute("CREATE TABLE sqlite_db.closure (subject TEXT, predicate TEXT, object TEXT)")
        con.execute(
            "COPY sqlite_db.closure FROM 'data/monarch/phenio-relation-graph.tsv' (FORMAT CSV, DELIMITER '\t', HEADER false)"
        )

        # Load dangling edges if QC table exists
        logger.info("Loading dangling edges...")
        try:
            con.execute("CREATE TABLE sqlite_db.dangling_edges AS SELECT * FROM dangling_edges WHERE 1=0")
            con.execute("INSERT INTO sqlite_db.dangling_edges SELECT * FROM dangling_edges")
        except Exception as e:
            logger.warning(f"Could not load dangling_edges table: {e}")

        # Detach SQLite database
        con.execute("DETACH sqlite_db")

    finally:
        con.close()

    # Create indices using Python sqlite3
    logger.info("Creating indices...")
    sqlite_con = sqlite3.connect('output/monarch-kg.db')
    try:
        sqlite_con.execute("CREATE INDEX IF NOT EXISTS edges_subject_index ON edges (subject)")
        sqlite_con.execute("CREATE INDEX IF NOT EXISTS edges_object_index ON edges (object)")
        sqlite_con.execute("CREATE INDEX IF NOT EXISTS closure_subject_index ON closure (subject)")
        sqlite_con.execute(
            "CREATE INDEX IF NOT EXISTS denormalized_edges_subject_index ON denormalized_edges (subject)"
        )
        sqlite_con.execute("CREATE INDEX IF NOT EXISTS denormalized_edges_object_index ON denormalized_edges (object)")
        sqlite_con.commit()
    finally:
        sqlite_con.close()

    # Compress databases
    logger.info("Compressing databases...")
    subprocess.run(["pigz", "--force", "output/monarch-kg.db"], check=False)

    logger.info("SQLite database loading completed.")


def load_solr():
    sh.bash("scripts/load_solr.sh", _out=sys.stdout, _err=sys.stderr)


@lru_cache(maxsize=1)
def get_biolink_ancestor_df():
    biolink_model = SchemaView(
        f"https://raw.githubusercontent.com/biolink/biolink-model/v{model.version}/biolink-model.yaml"
    )

    class_ancestor_dict = {}
    for c in biolink_model.all_classes().values():
        class_ancestor_dict[f"biolink:{camelcase(c.name)}"] = [
            f"biolink:{camelcase(a)}" for a in biolink_model.class_ancestors(c.name)
        ]
    all_slot_names = biolink_model.all_slots().keys()

    class_ancestor_df = pandas.DataFrame(list(class_ancestor_dict.items()), columns=['classname', 'ancestors'])

    return class_ancestor_df, all_slot_names, biolink_model


@lru_cache(maxsize=1)
def get_monarch_schema() -> SchemaView:
    model_yaml_path, _ = ensure_model_files()
    return SchemaView(str(model_yaml_path))


def load_jsonl():
    db = connect_duckdb('output/monarch-kg.duckdb')

    class_ancestor_df, all_slot_names, biolink_model = get_biolink_ancestor_df()

    def slot_is_multi_valued(slot_name: str) -> bool:
        slot_name = slot_name.lower().replace("_", " ")
        if slot_name not in all_slot_names:
            return False
        return biolink_model.get_slot(slot_name).multivalued

    db.sql(
        f"""
    copy (
      select nodes.* replace (ancestors as category) 
      from nodes
        join class_ancestor_df on category = classname  
    ) to 'output/monarch-kg_nodes.jsonl' (FORMAT JSON);
    """
    )

    db.sql(
        f"""
    copy (
      select edges.* replace (ancestors as category, cast(negated as boolean) as negated),  
      from edges
        join class_ancestor_df on category = classname  
    ) to 'output/monarch-kg_edges.jsonl' (FORMAT JSON);
    """
    )

    jsonl_tar = tarfile.open("output/monarch-kg.jsonl.tar.gz", "w:gz")
    jsonl_tar.add("output/monarch-kg_nodes.jsonl", arcname="monarch-kg_nodes.jsonl")
    jsonl_tar.add("output/monarch-kg_edges.jsonl", arcname="monarch-kg_edges.jsonl")
    jsonl_tar.close()

    os.remove("output/monarch-kg_nodes.jsonl")
    os.remove("output/monarch-kg_edges.jsonl")


def slot_is_multi_valued(slot_name: str) -> bool:

    sv = get_monarch_schema()
    if slot_name not in sv.all_slots():
        return False

    if slot_name not in sv.all_slots():
        return False
    return sv.get_slot(slot_name).multivalued


def slot_is_boolean(slot_name: str) -> bool:

    sv = get_monarch_schema()
    if slot_name not in sv.all_slots():
        return False

    induced_slot = sv.induced_slot(slot_name)
    if induced_slot is None:
        return False
    # There could be way more logic here to check for class ranges etc, but that's not how boolean shows up in biolink model
    if induced_slot.range is not None and induced_slot.range == "boolean":
        return True
    else:
        return False


def slot_is_integer(slot_name: str) -> bool:

    sv = get_monarch_schema()

    if slot_name not in sv.all_slots():
        return False

    induced_slot = sv.induced_slot(slot_name)
    if induced_slot is None:
        return False
    # There could be way more logic here to check for class ranges etc, but that's not how integer shows up in biolink model
    if induced_slot.range is not None and induced_slot.range == "integer":
        return True
    else:
        return False


def slot_is_float(slot_name: str) -> bool:

    sv = get_monarch_schema()

    if slot_name not in sv.all_slots():
        return False

    induced_slot = sv.induced_slot(slot_name)
    if induced_slot is None:
        return False
    # There could be way more logic here to check for class ranges etc, but that's not how float shows up in biolink model
    if induced_slot.range is not None and induced_slot.range == "double":
        return True
    else:
        return False


def get_neo4j_column(field: str) -> str:
    """
    Convert a field name to a column specification with Neo4j type annotations.
    Handles multi-valued fields as string[] and applies appropriate type annotations.
    Does not handle special Neo4j import columns (:ID, :LABEL, :START_ID, :TYPE, :END_ID).
    """
    if slot_is_integer(field):
        return f'{field} as "{field}:long"'
    if slot_is_float(field):
        return f'{field} as "{field}:float"'
    if slot_is_boolean(field):
        return f'{field} as "{field}:boolean"'
    if slot_is_multi_valued(field):
        return f"""array_to_string({field}, ';') as "{field}:string[]" """
    return field


def is_nested_column_type(col_type: str) -> bool:
    """Whether a DuckDB column holds records (STRUCT / MAP, or lists of them),
    e.g. Biolink `sources`. Neo4j properties and SQLite columns can't hold
    those natively, so exports write them as JSON text."""
    upper = (col_type or "").upper()
    return "STRUCT(" in upper or "MAP(" in upper


def get_neo4j_column_from_db(field: str, column_types: dict) -> str:
    """
    Convert a field name to a column specification with Neo4j type annotations.

    Derives the Neo4j type entirely from the actual DuckDB column type. This is
    self-contained — it does not consult the LinkML schema — so neo4j export
    works on whatever the merge produced and doesn't depend on a downloadable
    monarch model schema being resolvable (see get_monarch_schema /
    ensure_model_files, which couldn't resolve `monarch_kg_schema.yaml`).
    """
    col_type = column_types.get(field, "VARCHAR").upper()
    if is_nested_column_type(col_type):
        # Neo4j properties can't be maps. One JSON string keeps the records
        # intact; a string[] would be split on the ';' array delimiter, which
        # URLs inside the records can contain. Decode with apoc.convert.fromJsonList.
        return f'to_json({field})::VARCHAR as "{field}:string"'
    is_array = col_type.endswith("[]")
    base = col_type[:-2] if is_array else col_type

    integer_types = {"BIGINT", "INTEGER", "HUGEINT", "SMALLINT", "TINYINT",
                     "UBIGINT", "UINTEGER", "USMALLINT", "UTINYINT"}
    float_types = {"DOUBLE", "FLOAT", "REAL", "DECIMAL"}

    # Arrays keep their element type (long[], float[], ...); Neo4j splits them on ';'.
    value = f"array_to_string({field}, ';')" if is_array else field
    suffix = "[]" if is_array else ""
    if base in integer_types:
        return f'{value} as "{field}:long{suffix}"'
    if base in float_types or base.startswith("DECIMAL"):
        return f'{value} as "{field}:float{suffix}"'
    if base == "BOOLEAN":
        return f'{value} as "{field}:boolean{suffix}"'
    if is_array:
        return f"""{value} as "{field}:string[]" """
    return field


def load_neo4j_csv():
    """
    Create CSV files for Neo4j import from the DuckDB database.
    This function exports nodes and edges to CSV files in the output directory.
    """
    db = connect_duckdb('output/monarch-kg.duckdb', read_only=True)

    # Get column names and types from database
    node_info = db.sql("DESCRIBE nodes").df()
    node_columns = node_info["column_name"].to_list()
    node_column_types = dict(zip(node_info["column_name"], node_info["column_type"]))

    edge_info = db.sql("DESCRIBE edges").df()
    edge_columns = edge_info["column_name"].to_list()
    edge_column_types = dict(zip(edge_info["column_name"], edge_info["column_type"]))

    class_ancestor_df, all_slot_names, biolink_model = get_biolink_ancestor_df()

    # Build node column selection with special handling for id and category
    node_select_parts = []
    for col in node_columns:
        if not col:
            continue
        if col == "id":
            node_select_parts.append('id as ":ID"')
            node_select_parts.append(get_neo4j_column_from_db(col, node_column_types))
        elif col == "category":
            # Use ancestors for Neo4j :LABEL and category property (always treat as array for Neo4j)
            node_select_parts.append("array_to_string(ancestors, ';') as ':LABEL'")
            node_select_parts.append(""" array_to_string(ancestors, ';') as "category:string[]" """)
        else:
            node_select_parts.append(get_neo4j_column_from_db(col, node_column_types))
    node_select = ",\n".join(node_select_parts)

    # Build edge column selection with special handling for subject, predicate, object
    edge_select_parts = []
    for col in edge_columns:
        if not col:
            continue
        if col == "category":
            # Use ancestors for category property (always treat as array for Neo4j)
            edge_select_parts.append(""" array_to_string(ancestors, ';') as "category:string[]" """)
        elif col == "subject":
            # Duplicate subject: one for Neo4j :START_ID, one as regular property
            edge_select_parts.append('subject as ":START_ID"')
            edge_select_parts.append(col)
        elif col == "predicate":
            # Duplicate predicate: one for Neo4j :TYPE, one as regular property
            edge_select_parts.append('predicate as ":TYPE"')
            edge_select_parts.append(col)
        elif col == "object":
            # Duplicate object: one for Neo4j :END_ID, one as regular property
            edge_select_parts.append('object as ":END_ID"')
            edge_select_parts.append(col)
        else:
            edge_select_parts.append(get_neo4j_column_from_db(col, edge_column_types))
    edge_select = ",\n".join(edge_select_parts)

    # also write to neo4j csv format
    edges_query = f"""
    copy (
        select
            {edge_select}
        from edges
          join class_ancestor_df on category = classname  
    ) to 'output/monarch-kg_edges.neo4j.csv'
    """
    db.sql(edges_query)

    nodes_query = f"""
    copy (
        select
            {node_select}
        from nodes
          join class_ancestor_df on category = classname
    ) to 'output/monarch-kg_nodes.neo4j.csv'
    """
    db.sql(nodes_query)

    print(edges_query)
    print(nodes_query)


def create_qc_reports():
    database_file = "output/monarch-kg.duckdb"
    # error if the database exists but needs to be gunzipped
    if Path(database_file + ".gz").is_file():
        raise FileExistsError(database_file + ".gz", "Database exists but needs to be decompressed")
    # error if the database doesn't exist
    if not Path(database_file).is_file():
        raise FileNotFoundError(database_file, "Database not found")

    qc_sql = Path("scripts/generate_reports.sql")
    if not qc_sql.is_file():
        raise FileNotFoundError(qc_sql, "generate_reports.sql QC SQL script not found")
    sql = qc_sql.read_text()

    con = connect_duckdb('output/monarch-kg.duckdb', read_only=True)
    con.execute(sql)


def generate_graph_stats(
    input_db: str = "output/monarch-kg.duckdb",
    output_file: str = "output/merged_graph_stats.yaml",
    backend: str = "koza",
):
    """
    Generate graph statistics from a merged KG database.

    Args:
        input_db: Path to the input DuckDB database
        output_file: Path to the output YAML file
        backend: Backend to use - 'koza' or 'kgx'
    """
    from pathlib import Path

    input_path = Path(input_db)
    output_path = Path(output_file)

    # Validate input database exists
    if not input_path.exists():
        raise FileNotFoundError(f"Database not found: {input_db}")

    if backend == "koza":
        _generate_graph_stats_koza(input_path, output_path)
    elif backend == "kgx":
        _generate_graph_stats_kgx(input_path, output_path)
    else:
        raise ValueError(f"Unknown graph-stats backend: {backend}. Use 'koza' or 'kgx'")


def _generate_graph_stats_koza(input_db: Path, output_file: Path):
    """Generate graph stats using koza backend."""
    from koza.graph_operations import generate_graph_stats as koza_generate_graph_stats
    from koza.model.graph_operations import GraphStatsConfig

    print(f"📈 Generating graph statistics with koza backend...")
    print(f"   Input: {input_db}")
    print(f"   Output: {output_file}")

    config = GraphStatsConfig(
        database_path=input_db,
        output_file=output_file,
        quiet=False,
    )

    result = koza_generate_graph_stats(config)

    print(f"✓ Graph statistics generated successfully")
    print(f"   Total nodes: {result.stats_report.node_stats.total_nodes:,}")
    print(f"   Total edges: {result.stats_report.edge_stats.total_edges:,}")
    print(f"   Time: {result.total_time_seconds:.2f}s")


def _generate_graph_stats_kgx(input_db: Path, output_file: Path):
    """Generate graph stats using kgx backend."""
    import subprocess

    print(f"📈 Generating graph statistics with kgx backend...")
    print(f"   Input: {input_db}")
    print(f"   Output: {output_file}")

    cmd = [
        "kgx", "graph-summary",
        "-i", "duckdb",
        "--node-facet-properties", "provided_by",
        "--edge-facet-properties", "provided_by",
        str(input_db),
        "-o", str(output_file),
    ]

    print(f"   Running: {' '.join(cmd)}")
    result = subprocess.run(cmd, capture_output=True, text=True)

    if result.returncode != 0:
        print(f"❌ kgx graph-summary failed:")
        print(result.stderr)
        raise RuntimeError(f"kgx graph-summary failed with return code {result.returncode}")

    print(f"✓ Graph statistics generated successfully")
    if result.stdout:
        print(result.stdout)


def generate_connectivity_report(
    input_db: str = "output/monarch-kg.duckdb",
    output_file: str = "output/connectivity_summary.yaml",
):
    from koza.graph_operations.connectivity import generate_connectivity_report as koza_generate_connectivity_report
    from koza.model.graph_operations import ConnectivityReportConfig

    input_path = Path(input_db)
    if not input_path.exists():
        raise FileNotFoundError(f"Database not found: {input_db}")

    config = ConnectivityReportConfig(
        database_path=input_path,
        output_file=Path(output_file),
        graph_name="monarch-kg",
    )
    koza_generate_connectivity_report(config)


def export_tsv():
    export()


def do_release(dir: str = OUTPUT_DIR, kghub: bool = False):

    # ensure that files that should be compressed are

    with open(f"{dir}/metadata.yaml", "r") as f:
        receipt = yaml.load(f, Loader=yaml.FullLoader)

    release_ver = receipt["version"]

    logger = get_logger()
    logger.info(f"Creating dated release: {release_ver}...")

    try:
        logger.debug(f"Uploading release to Google bucket...")
        sh.touch(f"{dir}/{release_ver}")

        # copy data to monarch-archive bucket
        sh.gsutil(*f"-q -m cp -r data/* gs://monarch-archive/monarch-ingest-data-cache/{release_ver}".split(" "))

        # copy to monarch-archive bucket
        sh.gsutil(*f"-q -m cp -r {dir}/* gs://monarch-archive/monarch-kg-dev/{release_ver}".split(" "))

        # gsutil auto-detects *.tsv.gz as text/tab-separated-values (from the .tsv part),
        # which makes browsers render the gzip inline instead of downloading it. Set the
        # correct type here; all downstream GCS->GCS copies inherit it.
        sh.gsutil(
            *"-q -m setmeta -h".split(" "),
            "Content-Type:application/gzip",
            f"gs://monarch-archive/monarch-kg-dev/{release_ver}/tsv/**/*.tsv.gz",
        )

        # gsutil serves *.yaml as application/octet-stream, which makes browsers
        # download them instead of rendering. Serve as text/plain so they're
        # viewable inline; all downstream GCS->GCS copies inherit it.
        sh.gsutil(
            *"-q -m setmeta -h".split(" "),
            "Content-Type:text/plain; charset=utf-8",
            f"gs://monarch-archive/monarch-kg-dev/{release_ver}/*.yaml",
        )

        # copy to data-public bucket
        sh.gsutil(
            *"-q -m cp -r".split(" "),
            f"gs://monarch-archive/monarch-kg-dev/{release_ver}",
            f"gs://data-public-monarchinitiative/monarch-kg-dev/{release_ver}",
        )

        # update "latest"
        sh.gsutil(*"-q -m rm -rf gs://data-public-monarchinitiative/monarch-kg-dev/latest".split(" "))
        sh.gsutil(
            *"-q -m cp -r".split(" "),
            f"gs://data-public-monarchinitiative/monarch-kg-dev/{release_ver}",
            "gs://data-public-monarchinitiative/monarch-kg-dev/latest",
        )

        # copy data to monarch-archive bucket only, so that we don't keep so many copies of the same huge files
        sh.gsutil(*f"-q -m cp -r data/* gs://monarch-archive/monarch-kg-dev/{release_ver}/data".split(" "))

        # index and upload to kghub s3 bucket
        if kghub:
            kghub_release_ver = str(release_ver).replace("-", "")
            logger.info(f"Uploading to kghub: {kghub_release_ver}...")

            # index files locally and upload to s3
            sh.multi_indexer(
                *f"-v --directory {dir} --prefix https://kghub.io/kg-monarch/{kghub_release_ver} -x -u".split(" ")
            )
            kg_hub_files = f"{dir}/monarch-kg.tar.gz {dir}/rdf/ {dir}/merged_graph_stats.yaml"
            sh.gsutil(
                *f"-q -m cp -r -a public-read {kg_hub_files} s3://kg-hub-public-data/kg-monarch/{kghub_release_ver}".split(
                    " "
                )
            )
            sh.gsutil(
                *f"-q -m cp -r -a public-read {kg_hub_files} s3://kg-hub-public-data/kg-monarch/current".split(" ")
            )
            # index files on s3 after upload
            sh.multi_indexer(
                *f"-v --prefix https://kghub.io/kg-monarch/ -b kg-hub-public-data -r kg-monarch -x".split(" ")
            )
            sh.gsutil(*f"-q -m cp -a public-read ./index.html s3://kg-hub-public-data/kg-monarch".split(" "))

        logger.debug("Cleaning up files...")
        sh.rm(f"output/{release_ver}")

        logger.info(f"Successfuly uploaded release!")
    except BaseException as e:
        exc_type, exc_obj, exc_tb = sys.exc_info()
        fname = os.path.split(exc_tb.tb_frame.f_code.co_filename)[1]
        logger.error(f"Oh no! Something went wrong:\n{fname}:{exc_tb.tb_lineno} - {exc_type} - {exc_obj}")
        logger.error(f"Traceback: \n{e.stderr}")
