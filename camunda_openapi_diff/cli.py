from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console

from .core import DiffConfig, run_diff

app = typer.Typer(add_completion=False, no_args_is_help=True)
console = Console()


@app.command("diff")
def diff_command(
    out_dir: Path = typer.Option(
        Path("out"),
        "--out-dir",
        help="Directory to write outputs into.",
        dir_okay=True,
        file_okay=False,
    ),
    repo_dir: Path = typer.Option(
        Path(".cache/camunda"),
        "--repo-dir",
        help="Local checkout/cache of github.com/camunda/camunda.",
        dir_okay=True,
        file_okay=False,
    ),
    remote: str = typer.Option(
        "https://github.com/camunda/camunda.git",
        "--remote",
        help="Git remote to clone/fetch.",
    ),
    old_ref: str = typer.Option("stable/8.8", "--old-ref", help="Old git ref."),
    old_path: str = typer.Option(
        "zeebe/gateway-protocol/src/main/proto/rest-api.yaml",
        "--old-path",
        help="Old OpenAPI spec path (in repo).",
    ),
    new_ref: str = typer.Option("main", "--new-ref", help="New git ref."),
    new_dir: str = typer.Option(
        "zeebe/gateway-protocol/src/main/proto/v2",
        "--new-dir",
        help="Directory containing the new multi-part spec (in repo).",
    ),
    new_entry: Optional[str] = typer.Option(
        None,
        "--new-entry",
        help="Entry OpenAPI file within --new-dir. If omitted, auto-detected.",
    ),
    use_openapi_diff: bool = typer.Option(
        True,
        "--openapi-diff/--no-openapi-diff",
        help="Try to run OpenAPITools openapi-diff (local binary or Docker) for semantic diff outputs.",
    ),
    validate: bool = typer.Option(
        False,
        "--validate/--no-validate",
        help="Validate OpenAPI while resolving refs (can fail on vendor extensions).",
    ),
):
    """Compare Camunda Zeebe REST OpenAPI specs between two git refs."""

    cfg = DiffConfig(
        repo_dir=repo_dir,
        remote=remote,
        old_ref=old_ref,
        old_path=old_path,
        new_ref=new_ref,
        new_dir=new_dir,
        new_entry=new_entry,
        out_dir=out_dir,
        use_openapi_diff=use_openapi_diff,
        validate=validate,
    )

    result = run_diff(cfg)

    console.print("\nOutputs:")
    for p in result.outputs:
        console.print(f"- {p}")

    if result.warnings:
        console.print("\nWarnings:")
        for w in result.warnings:
            console.print(f"- {w}")


@app.command("version")
def version_command():
    console.print("camunda-openapi-diff 0.1.0")


def main() -> None:
    app()


if __name__ == "__main__":
    main()
