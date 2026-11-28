import sys
import time
from typing import List, Optional
from pathlib import Path
import yaml

from monarch_ingest.utils.log_utils import get_logger
from monarch_ingest.utils.ingest_utils import validate_qc_counts

import typer

typer_app = typer.Typer()

OUTPUT_DIR = "output"


@typer_app.callback(invoke_without_command=True)
def callback(version: Optional[bool] = typer.Option(None, "--version", is_eager=True)):
    if version:
        from monarch_ingest import __version__

        typer.echo(f"monarch_ingest version: {__version__}")
        raise typer.Exit()


@typer_app.command()
def download(
    ingest: str = typer.Option(None, "--ingest", "-i", help="Run a single ingest (see download.yaml for a list)"),
    ingests: Optional[List[str]] = typer.Option(None, "--ingests", help="Which ingests to download data for"),
    ingest_file: Path = typer.Option(
        None, "--ingest_file", help="A yaml file which has a newline seperated list of ingests to perform."
    ),
    all: bool = typer.Option(True, help="Download all ingest datasets"),
):
    """Downloads data defined in download.yaml and runs post-download processing"""
    from kghub_downloader.download_utils import download_from_yaml

    if ingest:
        ingests = [ingest]
    if ingest_file:
        ingests = yaml.safe_load(open(ingest_file))

    if ingests:
        download_from_yaml(
            yaml_file="src/monarch_ingest/download.yaml",
            output_dir=".",
            tags=ingests,
        )
    else:
        download_from_yaml(yaml_file="src/monarch_ingest/download.yaml", output_dir=".")

    # Run post-download processing (prefix repairs, phenio filtering, etc.)
    after_download_script = Path("scripts/after_download.sh")
    if after_download_script.exists():
        import subprocess

        logger = get_logger()
        logger.info("Running post-download processing...")
        result = subprocess.run(["sh", str(after_download_script)], capture_output=True, text=True)
        if result.returncode != 0:
            logger.error(f"after_download.sh failed: {result.stderr}")
        else:
            logger.info("Post-download processing complete.")


@typer_app.command("download-release-metadata")
def download_release_metadata_cmd(
    output_dir: str = typer.Option(
        "data/release-metadata",
        "--output-dir",
        "-o",
        help="Directory to write per-repo release-metadata.yaml files",
    ),
):
    """Fetch `release-metadata.yaml` from each ingest repo's latest GitHub release."""
    from monarch_ingest.cli_utils import download_release_metadata

    download_release_metadata(output_dir=output_dir)


@typer_app.command("build-receipt")
def build_receipt_cmd(
    input_dir: str = typer.Option(
        "data/release-metadata",
        "--input-dir",
        "-i",
        help="Directory of per-ingest release-metadata.yaml files",
    ),
    output_dir: str = typer.Option(OUTPUT_DIR, "--output-dir", "-o", help="Directory to write metadata.yaml"),
    kg_name: str = typer.Option("monarch-kg", "--kg-name", help="Name of the KG being built"),
    kg_version: str = typer.Option(None, "--kg-version", help="Version tag (defaults to today's date)"),
):
    """Aggregate per-ingest release-metadata.yaml files into output/metadata.yaml."""
    from importlib.metadata import version as pkg_version, PackageNotFoundError

    from monarch_ingest.cli_utils import get_release_version
    from monarch_ingest.release_metadata import (
        aggregate,
        collect_attributions,
        collect_kg_artifacts,
        write_notice,
        write_receipt,
    )
    from monarch_ingest.utils.ingest_utils import get_ingests

    logger = get_logger()

    packages = {}
    for pkg in ("biolink-model", "koza", "monarch-ingest"):
        try:
            packages[pkg.replace("-model", "")] = pkg_version(pkg)
        except PackageNotFoundError:
            pass

    artifacts = collect_kg_artifacts(
        output_dir,
        [
            f"{kg_name}.tar.gz",
            "merged_graph_stats.yaml",
            "qc_report.yaml",
            "connectivity_summary.yaml",
            f"{kg_name}_schema_report.yaml",
        ],
    )

    receipt = aggregate(
        input_dir=input_dir,
        kg_name=kg_name,
        kg_version=kg_version or get_release_version(),
        packages=packages,
        artifacts=artifacts,
    )

    # sources whose terms require attribution, from their downloaded KGX metadata
    license_urls = {
        name: entry["license_url"]
        for name, entry in get_ingests().items()
        if isinstance(entry, dict) and entry.get("license_url")
    }
    attributions = collect_attributions(Path("data").glob("*/*kgx_metadata.yaml"), license_urls)
    if attributions:
        receipt["attributions"] = attributions
        write_notice(attributions, Path(output_dir) / "NOTICE.md")
        logger.info(f"Wrote NOTICE.md with {len(attributions)} attribution notice(s)")

    out_path = Path(output_dir) / "metadata.yaml"
    write_receipt(receipt, out_path)

    n_sources = len(receipt.get("sources") or [])
    n_disagreements = len(receipt.get("disagreements") or [])
    n_drift = len(receipt.get("version_drift") or [])
    logger.info(
        f"Wrote build receipt for {kg_name} {receipt['version']} "
        f"to {out_path} ({n_sources} ingest sources, "
        f"{n_disagreements} disagreement(s), {n_drift} drift)"
    )

    for d in receipt.get("disagreements") or []:
        logger.warning(f"version disagreement on {d['id']}: {d['by_ingest']}")
    for d in receipt.get("version_drift") or []:
        logger.warning(f"rolling-source drift on {d['id']}: {d['by_ingest']}")


@typer_app.command("release-notes")
def release_notes_cmd(
    output_dir: str = typer.Option(
        OUTPUT_DIR,
        "--output-dir",
        "-o",
        help="Directory holding metadata.yaml/qc_report.yaml and where release-notes.md is written",
    ),
    previous_url: str = typer.Option(
        None,
        "--previous-url",
        help="Base URL of the previous release to diff against (defaults to the published production monarch-kg/latest/)",
    ),
    previous_dir: str = typer.Option(
        None,
        "--previous-dir",
        help="Local directory of the previous release (metadata.yaml/qc_report.yaml); overrides --previous-url",
    ),
    no_previous: bool = typer.Option(
        False, "--no-previous", help="Skip diffing against a previous release (first-release layout)"
    ),
):
    """Render output/release-notes.md from the build receipt + QC report.

    Diffs the current build against the previous production release (fetched
    from the published monarch-kg/latest/ by default) to report source version
    changes and per-provider count deltas. Run after `build-receipt`.
    """
    from monarch_ingest.release_notes import (
        load_previous_release,
        render_release_notes,
        write_release_notes,
    )

    logger = get_logger()
    out = Path(output_dir)

    receipt_path = out / "metadata.yaml"
    if not receipt_path.is_file():
        logger.error(f"No build receipt at {receipt_path}; run `ingest build-receipt` first.")
        raise typer.Exit(code=1)
    receipt = yaml.safe_load(receipt_path.read_text())

    qc_path = out / "qc_report.yaml"
    qc_report = yaml.safe_load(qc_path.read_text()) if qc_path.is_file() else None
    if qc_report is None:
        logger.warning(f"No {qc_path}; release notes will omit count deltas.")

    prev_receipt = prev_qc = None
    if not no_previous:
        prev_receipt, prev_qc = load_previous_release(
            base_url=previous_url,
            previous_dir=previous_dir,
            kg_name=receipt.get("id", "monarch-kg"),
        )
        if prev_receipt is None:
            logger.warning("Previous release not available; writing first-release notes.")

    markdown = render_release_notes(receipt, qc_report, prev_receipt, prev_qc)
    notes_path = out / "release-notes.md"
    write_release_notes(markdown, notes_path)
    logger.info(f"Wrote release notes to {notes_path}")


@typer_app.command()
def transform(
    # data_dir: str = typer.Option('data', help='Path to data to ingest),
    output_dir: str = typer.Option(OUTPUT_DIR, "--output-dir", "-o", help="Directory to output data"),
    ingest: str = typer.Option(None, "--ingest", "-i", help="Run a single ingest (see ingests.yaml for a list)"),
    ingests: Optional[List[str]] = typer.Option(None, "--ingests", help="Which ingests to download data for"),
    ingest_file: Path = typer.Option(
        None, "--ingest_file", help="A yaml file which has a newline seperated list of ingests to perform."
    ),
    phenio: bool = typer.Option(False, help="Run the phenio transform"),
    all: bool = typer.Option(False, "--all", "-a", help="Ingest all sources"),
    force: bool = typer.Option(
        False, "--force", "-f", help="Force ingest, even if output exists (on by default for single ingests)"
    ),
    verbose: Optional[bool] = typer.Option(
        None,
        "--debug/--quiet",
        "-d/-q",
        help="Use --quiet to suppress log output, --debug for verbose, including Koza logs",
    ),
    log: bool = typer.Option(False, "--log", "-l", help="Write DEBUG level logs to ./logs/ for each ingest"),
    row_limit: int = typer.Option(None, "--row-limit", "-n", help="Number of rows to process"),
    # parallel: int = typer.Option(None, "--parallel", "-p", help="Utilize Dask to perform multiple ingests in parallel"),
):
    """Run Koza transformation on specified Monarch ingests"""
    from monarch_ingest.cli_utils import transform_one, transform_phenio, transform_all

    if ingest == None and ingests == None and ingest_file == None and all == False and phenio == False:
        raise ValueError(
            'Bad "ingest transform" cli config. A flag must be provided for one of --ingest/-i, --ingests, --ingest_file, --all, or --phenio. None of these flags are provided.'
        )
    # The following checks that *exactly* one of ingest, ingests, ingest_file, all, or phenio is set (i.e. has a value other than None).
    # If this isn't the case, we need to fail.
    if ((ingest != None) + (ingests != None) + (ingest_file != None) + (all != False) + (phenio != False)) != 1:
        raise ValueError(
            f'Bad "ingest transform" cli config. Exactly one flag can to be provided for the following options"--ingest/-i"'
            + f'"--ingests", "--ingest_file", "--phenio", "--all". We were provided "--ingest/-i"={ingest}, "--ingests"={ingests}, "--ingest_file"={ingest_file},"--all"={all},"--phenio"={phenio}.'
        )

    if ingest:
        ingests = [ingest]
    if ingest_file:
        ingests = yaml.safe_load(open(ingest_file))

    if phenio:
        transform_phenio(output_dir=output_dir, force=force, verbose=verbose)
    elif ingests:
        for ingest in ingests:
            transform_one(
                ingest=ingest,
                output_dir=output_dir,
                row_limit=row_limit,
                force=True if force is None else force,
                verbose=verbose,
                log=log,
            )
    elif all:
        transform_all(
            output_dir=output_dir,
            row_limit=row_limit,
            force=force,
            verbose=verbose,
            log=log,
        )


@typer_app.command()
def merge(
    input_dir: str = typer.Option(
        f"{OUTPUT_DIR}/transform_output",
        help="Directory with nodes and edges to be merged",
    ),
    output_dir: str = typer.Option(f"{OUTPUT_DIR}", help="Directory to output data"),
    verbose: Optional[bool] = typer.Option(
        None, "--debug/--quiet", "-d/-q", help="Use --quiet to suppress log output, --debug for verbose"
    ),
    closure: bool = typer.Option(False, help="Apply closure to merged graph"),
    kg_name: str = typer.Option(
        "monarch-kg",
        "--kg-name",
        "--kg_name",
        help="The name of the kg being produced. Merge artificat will be ultimately be stored in output/$KG_NAME.tar.gz",
    ),
):
    """Merge nodes and edges into kg"""
    from monarch_ingest.cli_utils import apply_closure, merge_files

    logger = get_logger(None, verbose)
    start_time = time.time()
    merge_files(name=kg_name, input_dir=input_dir, output_dir=output_dir, verbose=verbose)
    merge_duration = time.time() - start_time

    # load qc_report.yaml from output_dir
    qc_report = yaml.safe_load(open(f"{output_dir}/qc_report.yaml"))
    if kg_name == "monarch-kg":
        expected_counts = yaml.safe_load(open(f"src/monarch_ingest/qc_expect.yaml"))
    else:
        expected_counts = yaml.safe_load(open(f"src/monarch_ingest/{kg_name}_qc_expect.yaml"))

    error = validate_qc_counts(qc_report, expected_counts, logger=logger)

    closure_duration = None
    if closure:
        closure_start = time.time()
        apply_closure()
        closure_duration = time.time() - closure_start

    logger.info(f"Merge step took {merge_duration:.2f} seconds")
    if closure_duration is not None:
        logger.info(f"Closure step took {closure_duration:.2f} seconds")

    if error:
        sys.exit(1)


@typer_app.command()
def closure():
    from monarch_ingest.cli_utils import apply_closure

    apply_closure()


@typer_app.command("prepare-solr")
def prepare_solr_cmd():
    """Materialize `_solr_edges` (denormalized_edges + frequency_computed_sortable_float).

    Run sequentially after `merge`/`closure` and before the parallel post-merge
    stages so the solr stage doesn't take a write lock on the duckdb while
    other readers (kgx-graph-summary, kgx-transforms, neo4j-dump, sqlite,
    connectivity) are running.
    """
    from monarch_ingest.cli_utils import prepare_solr

    prepare_solr()


@typer_app.command("information-content")
def information_content_cmd():
    """Compute semantic-similarity precompute tables (information_content, closure_size).

    Run after `closure` and, like `prepare-solr`, sequentially before the
    parallel post-merge stages — it takes a write lock on monarch-kg.duckdb so
    the read-only fan-out (solr, connectivity, sqlite, ...) doesn't race it.
    The api's in-process similarity engine reads these tables from the KG
    artifact instead of rebuilding them per worker. Also writes the
    annotation-IC tables the `pheno-comparisons` stage reads.
    """
    from monarch_ingest.cli_utils import apply_information_content

    apply_information_content()


@typer_app.command("pheno-comparisons")
def pheno_comparisons_cmd(
    kg_version: str = typer.Option(None, "--kg-version", help="KG version tag (defaults to today's date)"),
    memory_limit: str = typer.Option(None, "--memory-limit", help="DuckDB memory limit, e.g. 32GB"),
    threads: int = typer.Option(None, "--threads", help="DuckDB threads"),
):
    """Build the HP-HP / HP-MP / HP-ZP phenotype comparison tarballs into output/pheno-comparisons/.

    These are Exomiser's cross-species phenotype similarity tables. Reads monarch-kg.duckdb read-only, so it can run in the parallel post-merge
    stage; run after `information-content`, which writes the annotation-IC tables.
    """
    from datetime import date

    from monarch_ingest.cli_utils import build_pheno_comparisons

    build_pheno_comparisons(kg_version or date.today().isoformat(), memory_limit=memory_limit, threads=threads)


@typer_app.command()
def jsonl():
    from monarch_ingest.cli_utils import load_jsonl

    load_jsonl()


@typer_app.command()
def neo4j_csv():
    from monarch_ingest.cli_utils import load_neo4j_csv

    load_neo4j_csv()


@typer_app.command()
def sqlite():
    from monarch_ingest.cli_utils import load_sqlite

    load_sqlite()


@typer_app.command()
def solr():
    from monarch_ingest.cli_utils import load_solr

    load_solr()


@typer_app.command()
def export():
    from monarch_ingest.cli_utils import export_tsv

    export_tsv()


@typer_app.command()
def report():
    """Run Koza QC on specified Monarch ingests"""
    from monarch_ingest.cli_utils import create_qc_reports

    create_qc_reports()


@typer_app.command()
def graph_stats(
    input_db: str = typer.Option(
        f"{OUTPUT_DIR}/monarch-kg.duckdb",
        "--input-db",
        "-i",
        help="Path to input DuckDB database",
    ),
    output_file: str = typer.Option(
        f"{OUTPUT_DIR}/merged_graph_stats.yaml",
        "--output",
        "-o",
        help="Output YAML file path",
    ),
    backend: str = typer.Option(
        "koza",
        "--backend",
        "-b",
        help="Backend to use: 'koza' (new) or 'kgx' (legacy)",
    ),
):
    """Generate graph statistics from merged KG database"""
    from monarch_ingest.cli_utils import generate_graph_stats

    generate_graph_stats(
        input_db=input_db,
        output_file=output_file,
        backend=backend,
    )


@typer_app.command()
def connectivity(
    input_db: str = typer.Option(
        f"{OUTPUT_DIR}/monarch-kg.duckdb",
        "--input-db",
        "-i",
        help="Path to input DuckDB database",
    ),
    output_file: str = typer.Option(
        f"{OUTPUT_DIR}/connectivity_summary.yaml",
        "--output",
        "-o",
        help="Output YAML summary path",
    ),
):
    """Generate connectivity (connected component) report from merged KG database"""
    from monarch_ingest.cli_utils import generate_connectivity_report

    generate_connectivity_report(input_db=input_db, output_file=output_file)


@typer_app.command()
def release(
    dir: str = typer.Option(f"{OUTPUT_DIR}", help="Directory with kg to be released"),
    kghub: bool = typer.Option(False, help="Also release to kghub S3 bucket"),
):
    """Copy data to Monarch GCP data buckets"""
    from monarch_ingest.cli_utils import do_release

    do_release(dir, kghub)


#######################################################

if __name__ == "__main__":
    typer_app()
