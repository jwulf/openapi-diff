from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from html import escape as _html_escape
from io import StringIO
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Optional

from ruamel.yaml import YAML

yaml = YAML(typ="safe")


@dataclass(frozen=True)
class DiffConfig:
    repo_dir: Path
    remote: str
    old_ref: str
    old_path: str
    new_ref: str
    new_dir: str
    new_entry: Optional[str]
    out_dir: Path
    use_openapi_diff: bool
    validate: bool


@dataclass(frozen=True)
class DiffResult:
    outputs: list[Path]
    warnings: list[str]


def run_diff(cfg: DiffConfig) -> DiffResult:
    # Resolve paths early so subprocess cwd and clone destinations are stable
    repo_dir = cfg.repo_dir.expanduser().resolve()
    out_dir = cfg.out_dir.expanduser().resolve()

    out_dir.mkdir(parents=True, exist_ok=True)

    warnings: list[str] = []

    _ensure_repo(repo_dir, cfg.remote)
    fetch_cp = _git(repo_dir, ["fetch", "--all", "--tags", "--prune"], check=False)
    if fetch_cp.returncode != 0:
        warnings.append(f"git fetch reported errors: {fetch_cp.stderr.strip() or fetch_cp.stdout.strip()}")

    old_ref = _normalize_ref(repo_dir, cfg.old_ref)
    new_ref = _normalize_ref(repo_dir, cfg.new_ref)

    old_spec_dir = out_dir / "spec_old"
    new_spec_dir = out_dir / "spec_new"
    if old_spec_dir.exists():
        shutil.rmtree(old_spec_dir)
    if new_spec_dir.exists():
        shutil.rmtree(new_spec_dir)
    old_spec_dir.mkdir(parents=True)
    new_spec_dir.mkdir(parents=True)

    old_file = _export_file_from_git(
        repo_dir=repo_dir,
        git_ref=old_ref,
        repo_path=cfg.old_path,
        dest_dir=old_spec_dir,
    )

    new_entry_file = _export_dir_from_git(
        repo_dir=repo_dir,
        git_ref=new_ref,
        repo_dir_path=cfg.new_dir,
        dest_dir=new_spec_dir,
        entry_hint=cfg.new_entry,
    )

    outputs: list[Path] = []

    # Bundle/normalize both specs first so we can:
    # - run openapi-diff on fully resolved specs (avoids multi-file $ref issues)
    # - generate a git-style diff that is stable and reviewable
    old_json_path = out_dir / "old.bundled.json"
    new_json_path = out_dir / "new.bundled.json"

    try:
        old_bundled = _bundle_openapi(old_file, validate=cfg.validate)
        new_bundled = _bundle_openapi(new_entry_file, validate=cfg.validate)
        _write_canonical_json(old_json_path, old_bundled)
        _write_canonical_json(new_json_path, new_bundled)
        outputs.extend([old_json_path, new_json_path])

        unified_diff_path = out_dir / "openapi.unified.diff"
        diff_text = _unified_diff_text(old_json_path, new_json_path, fromfile=str(old_ref), tofile=str(new_ref))
        unified_diff_path.write_text(diff_text, encoding="utf-8")
        outputs.append(unified_diff_path)

        html_path = out_dir / "openapi.diff.html"
        html_path.write_text(_diff2html_page(diff_text), encoding="utf-8")
        outputs.append(html_path)
    except Exception as e:  # noqa: BLE001
        warnings.append(f"Failed to generate bundled git-style diff: {e}")

    # Semantic diff (OpenAPITools openapi-diff) if possible.
    # Use the exported multi-file specs so external $ref (paths/components) can resolve.
    if cfg.use_openapi_diff:
        semantic_outs, semantic_warns = _run_openapi_diff(old_file, new_entry_file, out_dir)
        outputs.extend(semantic_outs)
        warnings.extend(semantic_warns)

        # Enhance semantic HTML with collapsible YAML and YAML diffs.
        # This is a purely local post-process of the generated HTML.
        try:
            html_path = out_dir / "semantic.diff.html"
            if html_path.exists():
                enhanced = _enhance_semantic_diff_html(old_entry=old_file, new_entry=new_entry_file, html_path=html_path)
                if enhanced:
                    warnings.append(enhanced)
        except Exception as e:  # noqa: BLE001
            warnings.append(f"Failed to enhance semantic.diff.html: {e}")

    return DiffResult(outputs=outputs, warnings=warnings)


def _ensure_repo(repo_dir: Path, remote: str) -> None:
    if (repo_dir / ".git").exists():
        return
    repo_dir.parent.mkdir(parents=True, exist_ok=True)
    # Run from the parent directory and use the repo directory name as destination.
    _run(
        ["git", "clone", "--filter=blob:none", "--no-checkout", remote, repo_dir.name],
        cwd=repo_dir.parent,
    )


def _git(repo_dir: Path, args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    return _run(["git", *args], cwd=repo_dir, check=check)


def _run(cmd: list[str], cwd: Path, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=str(cwd), text=True, capture_output=True, check=check)


def _export_file_from_git(*, repo_dir: Path, git_ref: str, repo_path: str, dest_dir: Path) -> Path:
    dest_path = dest_dir / Path(repo_path).name
    content = _git_show(repo_dir, git_ref, repo_path)
    dest_path.write_text(content, encoding="utf-8")
    return dest_path


def _export_dir_from_git(
    *,
    repo_dir: Path,
    git_ref: str,
    repo_dir_path: str,
    dest_dir: Path,
    entry_hint: Optional[str],
) -> Path:
    files = _git_ls_tree(repo_dir, git_ref, repo_dir_path)
    if not files:
        raise RuntimeError(f"No files found at {repo_dir_path} in ref {git_ref}")

    for repo_file_path in files:
        rel = Path(repo_file_path).relative_to(Path(repo_dir_path))
        out_path = dest_dir / rel
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(_git_show(repo_dir, git_ref, repo_file_path), encoding="utf-8")

    if entry_hint:
        entry = dest_dir / entry_hint
        if not entry.exists():
            raise RuntimeError(f"--new-entry {entry_hint} does not exist under exported dir")
        return entry

    # Try common names first
    for candidate in [
        "rest-api.yaml",
        "rest-api.yml",
        "openapi.yaml",
        "openapi.yml",
        "api.yaml",
        "api.yml",
    ]:
        p = dest_dir / candidate
        if p.exists() and _looks_like_openapi(p):
            return p

    # Otherwise, scan for a single OpenAPI root file
    openapi_roots: list[Path] = []
    for p in dest_dir.rglob("*.y*ml"):
        if _looks_like_openapi(p):
            openapi_roots.append(p)

    if len(openapi_roots) == 1:
        return openapi_roots[0]
    if len(openapi_roots) == 0:
        raise RuntimeError("Could not auto-detect OpenAPI entry file in new spec dir; use --new-entry")

    names = ", ".join(str(p.relative_to(dest_dir)) for p in openapi_roots[:10])
    raise RuntimeError(
        f"Multiple possible OpenAPI entry files found ({len(openapi_roots)}). Use --new-entry. Examples: {names}"
    )


def _git_show(repo_dir: Path, git_ref: str, repo_path: str) -> str:
    cp = _git(repo_dir, ["show", f"{git_ref}:{repo_path}"])
    return cp.stdout


def _git_ls_tree(repo_dir: Path, git_ref: str, repo_dir_path: str) -> list[str]:
    cp = _git(repo_dir, ["ls-tree", "-r", "--name-only", git_ref, "--", repo_dir_path])
    return [line.strip() for line in cp.stdout.splitlines() if line.strip()]


def _normalize_ref(repo_dir: Path, ref: str) -> str:
    """Return a ref that exists locally.

    Users tend to pass branch names like `main` or `stable/8.8`, but in a fresh
    clone those are usually remote-tracking branches (`origin/main`, etc).
    """

    ref = ref.strip()
    if not ref:
        raise ValueError("Empty git ref")

    if _ref_exists(repo_dir, ref):
        return ref
    if _ref_exists(repo_dir, f"origin/{ref}"):
        return f"origin/{ref}"
    return ref


def _ref_exists(repo_dir: Path, ref: str) -> bool:
    cp = _git(repo_dir, ["rev-parse", "--verify", "--quiet", ref], check=False)
    return cp.returncode == 0


def _looks_like_openapi(p: Path) -> bool:
    try:
        text = p.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return False

    # Cheap heuristics first
    if "openapi:" in text[:5000] or re.search(r"^openapi\s*:\s*['\"]?3\.", text, re.MULTILINE):
        return True

    try:
        data = yaml.load(text)
    except Exception:  # noqa: BLE001
        return False

    return isinstance(data, dict) and ("openapi" in data or "swagger" in data) and ("paths" in data or "components" in data)


def _bundle_openapi(entry_file: Path, validate: bool) -> dict:
    # Bundle by resolving local $ref pointers without doing schema validation.
    # This is intended for creating a stable representation to diff.
    # The `validate` flag is currently ignored (kept for CLI/API compatibility).
    root = _load_spec(entry_file)
    if not isinstance(root, dict):
        raise RuntimeError("OpenAPI root is not an object")
    cache: dict[tuple[Path, str], Any] = {}
    resolving: set[tuple[Path, str]] = set()
    bundled = _resolve_refs(root, entry_file, cache=cache, resolving=resolving)
    if not isinstance(bundled, dict):
        raise RuntimeError("Unexpected bundled spec type")
    return bundled


def _load_spec(path: Path) -> Any:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json":
        return json.loads(text)
    return yaml.load(text)


def _resolve_refs(obj: Any, current_file: Path, *, cache: dict[tuple[Path, str], Any], resolving: set[tuple[Path, str]]) -> Any:
    if isinstance(obj, dict):
        if "$ref" in obj and isinstance(obj.get("$ref"), str):
            ref = obj["$ref"]
            resolved = _resolve_ref_string(ref, current_file, cache=cache, resolving=resolving)
            # If there are sibling keys, merge them (siblings override resolved).
            siblings = {k: v for k, v in obj.items() if k != "$ref"}
            if siblings and isinstance(resolved, dict):
                merged = dict(resolved)
                for k, v in siblings.items():
                    merged[k] = _resolve_refs(v, current_file, cache=cache, resolving=resolving)
                return merged
            return resolved

        return {k: _resolve_refs(v, current_file, cache=cache, resolving=resolving) for k, v in obj.items()}

    if isinstance(obj, list):
        return [_resolve_refs(v, current_file, cache=cache, resolving=resolving) for v in obj]

    return obj


def _resolve_ref_string(ref: str, current_file: Path, *, cache: dict[tuple[Path, str], Any], resolving: set[tuple[Path, str]]) -> Any:
    # Only resolve local file refs and in-document refs.
    # Leave URLs or unknown schemes untouched.
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", ref):
        return {"$ref": ref}

    file_part, pointer = _split_ref(ref)
    target_file = (current_file.parent / file_part).resolve() if file_part else current_file.resolve()

    cache_key = (target_file, pointer)
    if cache_key in cache:
        return cache[cache_key]
    if cache_key in resolving:
        # Cycle; keep as ref to avoid infinite recursion.
        return {"$ref": ref}

    resolving.add(cache_key)
    try:
        doc = _load_spec(target_file)
        target = _json_pointer_get(doc, pointer)
        resolved = _resolve_refs(target, target_file, cache=cache, resolving=resolving)
        cache[cache_key] = resolved
        return resolved
    finally:
        resolving.discard(cache_key)


def _split_ref(ref: str) -> tuple[str, str]:
    # Returns (file_part, pointer) where pointer is a JSON pointer string like "/components/schemas/X".
    if "#" not in ref:
        return ref, ""

    file_part, frag = ref.split("#", 1)
    # Normalize "#/..." to a JSON pointer "/..."; any other fragment types are ignored.
    return file_part, frag if frag.startswith("/") else ""


def _json_pointer_get(doc: Any, pointer: str) -> Any:
    if pointer in ("", "#"):
        return doc
    # pointer should start with '/'
    if pointer.startswith("#"):
        pointer = pointer[1:]
    if pointer == "":
        return doc
    if not pointer.startswith("/"):
        # Unknown fragment format; return doc
        return doc

    parts = pointer.split("/")[1:]
    cur: Any = doc
    for raw in parts:
        part = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(cur, list):
            idx = int(part)
            cur = cur[idx]
        elif isinstance(cur, dict):
            cur = cur[part]
        else:
            raise KeyError(f"Invalid JSON pointer segment {part}")
    return cur


def _write_canonical_json(path: Path, obj: dict) -> None:
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _unified_diff_text(old_path: Path, new_path: Path, *, fromfile: str, tofile: str) -> str:
    import difflib

    old_lines = old_path.read_text(encoding="utf-8").splitlines(keepends=True)
    new_lines = new_path.read_text(encoding="utf-8").splitlines(keepends=True)
    return "".join(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile=fromfile,
            tofile=tofile,
            n=3,
        )
    )


def _diff2html_page(unified_diff: str) -> str:
    # Uses diff2html in the browser to render a git-style diff.
    escaped = (
        unified_diff.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )

    return f"""<!doctype html>
<html lang=\"en\">
<head>
  <meta charset=\"utf-8\" />
  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\" />
  <title>OpenAPI Diff</title>
  <link rel=\"stylesheet\" href=\"https://unpkg.com/diff2html/bundles/css/diff2html.min.css\" />
  <style>
    body {{ margin: 0; padding: 12px; font-family: -apple-system, BlinkMacSystemFont, Segoe UI, Roboto, Helvetica, Arial, sans-serif; }}
    .meta {{ margin-bottom: 12px; }}
    .meta code {{ background: #f2f2f2; padding: 2px 6px; border-radius: 4px; }}
  </style>
</head>
<body>
  <div class=\"meta\">Rendered from a unified diff using <code>diff2html</code> (side-by-side).</div>
  <div id=\"diff\"></div>

  <script src=\"https://unpkg.com/diff2html/bundles/js/diff2html.min.js\"></script>
  <script>
    const diffString = `{escaped}`;
    const target = document.getElementById('diff');
    const html = Diff2Html.html(diffString, {{
      drawFileList: true,
      matching: 'lines',
      outputFormat: 'side-by-side'
    }});
    target.innerHTML = html;
  </script>
</body>
</html>
"""


def _run_openapi_diff(old_entry: Path, new_entry: Path, out_dir: Path) -> tuple[list[Path], list[str]]:
    """Attempt semantic diff using OpenAPITools openapi-diff.

    Prefers local `openapi-diff` binary if available; otherwise tries Docker.
    """

    outputs: list[Path] = []
    warnings: list[str] = []

    txt = out_dir / "semantic.diff.txt"
    md = out_dir / "semantic.diff.md"
    html = out_dir / "semantic.diff.html"
    jsn = out_dir / "semantic.diff.json"

    if shutil.which("openapi-diff"):
        cmd = [
            "openapi-diff",
            str(old_entry.resolve()),
            str(new_entry.resolve()),
            "--text",
            str(txt),
            "--markdown",
            str(md),
            "--html",
            str(html),
            "--json",
            str(jsn),
        ]
        # Some parsers resolve external $ref relative to CWD rather than the spec file.
        cp = subprocess.run(cmd, cwd=str(new_entry.parent), text=True, capture_output=True)
        if cp.returncode != 0:
            warnings.append(f"openapi-diff failed (binary): {cp.stderr.strip() or cp.stdout.strip()}")
        else:
            outputs.extend([txt, md, html, jsn])
            return outputs, warnings

    # Try Docker fallback
    if shutil.which("docker"):
        # Mount out_dir so the container can see the exported multi-file specs under
        # spec_old/ and spec_new/ (needed for relative $ref).
        mount_dir = out_dir.resolve()

        try:
            old_rel = old_entry.resolve().relative_to(mount_dir)
            new_rel = new_entry.resolve().relative_to(mount_dir)
        except ValueError:
            # Should not happen (we export into out_dir), but fall back to copying just in case.
            old_rel = Path("_old_entry.yaml")
            new_rel = Path("_new_entry.yaml")
            shutil.copyfile(old_entry, mount_dir / old_rel)
            shutil.copyfile(new_entry, mount_dir / new_rel)

        cmd = [
            "docker",
            "run",
            "--rm",
            "-v",
            f"{mount_dir}:/specs",
            "openapitools/openapi-diff:latest",
            f"/specs/{old_rel.as_posix()}",
            f"/specs/{new_rel.as_posix()}",
            "--text",
            "/specs/semantic.diff.txt",
            "--markdown",
            "/specs/semantic.diff.md",
            "--html",
            "/specs/semantic.diff.html",
            "--json",
            "/specs/semantic.diff.json",
        ]
        cp = subprocess.run(cmd, text=True, capture_output=True)
        if cp.returncode != 0:
            warnings.append(f"openapi-diff failed (docker): {cp.stderr.strip() or cp.stdout.strip()}")
        else:
            outputs.extend([txt, md, html, jsn])
        return outputs, warnings

    warnings.append("openapi-diff not available (no binary, no docker); only git-style bundled diff generated")
    return outputs, warnings


def _enhance_semantic_diff_html(*, old_entry: Path, new_entry: Path, html_path: Path) -> Optional[str]:
    """Inject collapsible YAML blocks into the OpenAPITools semantic diff HTML.

    - In "What's New": add a <details> showing the new endpoint YAML.
    - In "What's Changed": add a <details> showing a unified diff of endpoint YAML.

    YAML is extracted from the exported entry specs, resolving only /paths/* $ref
    so multi-file path definitions are expanded without inlining the entire
    component schema graph.
    """

    html = html_path.read_text(encoding="utf-8")
    if "data-camunda-openapi-diff=\"enhanced\"" in html:
        return None

    # Style: make collapsible anchors visually distinct, and highlight +/- lines in diffs.
    style_inject = """
<style>
    details.camunda-yaml{margin:6px 0 0 0}
    details.camunda-yaml > summary{
        display:inline-block;
        padding:3px 8px;
        border:1px solid #d0d7de;
        border-radius:6px;
        background:#f6f8fa;
        font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", "Courier New", monospace;
        font-size:12px;
        line-height:1.4;
        cursor:pointer;
        user-select:none;
    }
    details.camunda-yaml[open] > summary{background:#eef2f7}
    details.camunda-yaml pre{
        margin:6px 0 0 0;
        padding:10px 12px;
        border:1px solid #d0d7de;
        border-radius:8px;
        background:#ffffff;
        overflow-x:auto;
        white-space:pre;
        font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", "Courier New", monospace;
        font-size:12px;
        line-height:1.35;
    }
    /* Unified diff line highlighting */
    pre.camunda-diff span.camunda-diff-add{display:block;background:#e6ffed;}
    pre.camunda-diff span.camunda-diff-del{display:block;background:#ffeef0;}
    pre.camunda-diff span.camunda-diff-hdr{display:block;color:#57606a;}
</style>
""".strip()
    html = html.replace("</head>", f"{style_inject}</head>")
    html = html.replace("<body>", "<body data-camunda-openapi-diff=\"enhanced\">")

    def apply_within_section(html_text: str, section_title_entity: str, transform) -> str:
        # Sections are structured like:
        # <div><h2>What&#x27;s New</h2><hr><ol> ... </ol></div>
        pat = re.compile(
            rf"(<h2>{re.escape(section_title_entity)}</h2><hr><ol>)(.*?)(</ol>)",
            re.DOTALL,
        )

        def repl(m: re.Match[str]) -> str:
            return m.group(1) + transform(m.group(2)) + m.group(3)

        return pat.sub(repl, html_text, count=1)

    # Cache for selective /paths ref resolution.
    cache: dict[tuple[Path, str], Any] = {}
    resolving: set[tuple[Path, str]] = set()

    bundled_old: Optional[dict[str, Any]] = None
    bundled_new: Optional[dict[str, Any]] = None

    def load_bundled() -> tuple[Optional[dict[str, Any]], Optional[dict[str, Any]]]:
        nonlocal bundled_old, bundled_new
        if bundled_old is not None and bundled_new is not None:
            return bundled_old, bundled_new

        out_dir = html_path.parent
        old_path = out_dir / "old.bundled.json"
        new_path = out_dir / "new.bundled.json"
        if not old_path.exists() or not new_path.exists():
            bundled_old, bundled_new = None, None
            return None, None

        bundled_old = json.loads(old_path.read_text(encoding="utf-8"))
        bundled_new = json.loads(new_path.read_text(encoding="utf-8"))
        return bundled_old, bundled_new

    def concrete_diff_for_operation(method: str, path: str) -> str:
        old_b, new_b = load_bundled()
        if not old_b or not new_b:
            return "(Bundled specs not available for concrete diff.)"

        m = method.lower()
        try:
            old_op = old_b["paths"][path][m]
            new_op = new_b["paths"][path][m]
        except Exception:  # noqa: BLE001
            return "(Operation not found in bundled specs for concrete diff.)"

        # Focus on responses first; include description/operationId too for context.
        old_view = {
            "operationId": old_op.get("operationId"),
            "description": old_op.get("description"),
            "responses": old_op.get("responses", {}),
        }
        new_view = {
            "operationId": new_op.get("operationId"),
            "description": new_op.get("description"),
            "responses": new_op.get("responses", {}),
        }

        old_txt = json.dumps(old_view, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        new_txt = json.dumps(new_view, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        diff = unified_yaml_diff(old_txt, new_txt, fromfile="old (bundled)", tofile="new (bundled)")
        return diff or "(No concrete diff detected in bundled view.)"

    def should_resolve_paths_ref(ref: str) -> bool:
        file_part, pointer = _split_ref(ref)
        _ = file_part
        return pointer.startswith("/paths/")

    def extract_yaml_snippet(entry_file: Path, method: str, path: str) -> str:
        root = _load_spec(entry_file)
        if not isinstance(root, dict):
            return ""
        paths_obj = root.get("paths")
        if not isinstance(paths_obj, dict):
            return ""
        path_item = paths_obj.get(path)
        if path_item is None:
            return ""

        # Resolve only /paths/* refs so shared path fragments in other files become visible.
        path_item_resolved = _resolve_refs_selective(
            path_item,
            entry_file,
            cache=cache,
            resolving=resolving,
            should_resolve_ref=should_resolve_paths_ref,
        )

        if not isinstance(path_item_resolved, dict):
            return ""

        method_key = method.lower()
        filtered: dict[str, Any] = {}
        if "parameters" in path_item_resolved:
            filtered["parameters"] = path_item_resolved["parameters"]
        if method_key in path_item_resolved:
            filtered[method_key] = path_item_resolved[method_key]
        else:
            return ""

        snippet = {"paths": {path: filtered}}
        snippet = _canonicalize_component_refs(snippet)
        y = YAML(typ="safe")
        y.default_flow_style = False
        y.indent(mapping=2, sequence=4, offset=2)
        buf = StringIO()
        y.dump(snippet, buf)
        return buf.getvalue()

    def _render_pre_content(*, content: str, is_diff: bool) -> str:
        if not is_diff:
            return _html_escape(content)

        # Render unified diff with per-line spans for +/- highlighting.
        # We keep the exact text, but wrap each line to allow CSS backgrounds.
        out: list[str] = []
        for line in content.splitlines(keepends=True):
            if line.startswith("+++") or line.startswith("---") or line.startswith("@@"):
                cls = "camunda-diff-hdr"
            elif line.startswith("+") and not line.startswith("+++"):
                cls = "camunda-diff-add"
            elif line.startswith("-") and not line.startswith("---"):
                cls = "camunda-diff-del"
            else:
                cls = ""

            safe_line = _html_escape(line)
            if cls:
                out.append(f"<span class=\"{cls}\">{safe_line}</span>")
            else:
                out.append(safe_line)
        return "".join(out)

    def yaml_details_block(*, summary: str, content: str, is_diff: bool = False) -> str:
        safe_summary = _html_escape(summary)
        pre_class = "camunda-diff" if is_diff else ""
        rendered = _render_pre_content(content=content, is_diff=is_diff)
        return (
            "<details class=\"camunda-yaml\">"
            f"<summary>{safe_summary}</summary>"
            f"<pre class=\"{pre_class}\">{rendered}</pre>"
            "</details>"
        )

    def unified_yaml_diff(old_yaml: str, new_yaml: str, *, fromfile: str, tofile: str) -> str:
        import difflib

        old_lines = old_yaml.splitlines(keepends=True)
        new_lines = new_yaml.splitlines(keepends=True)
        return "".join(difflib.unified_diff(old_lines, new_lines, fromfile=fromfile, tofile=tofile, n=3))

    # --- What's New ---
    # Pattern in generated HTML:
    # <li><span class="POST">POST</span>/audit-logs/search <span>Search audit logs</span></li>
    # We inject between the path text and the summary <span> tag.
    new_li_re = re.compile(
        r"(<li><span class=\"(?P<m>[A-Z]+)\">(?P=m)</span>(?P<p>[^<]+?)\s*)(<span)",
    )

    def repl_new(m: re.Match[str]) -> str:
        method = m.group("m")
        path = m.group("p").strip()
        yaml_new = extract_yaml_snippet(new_entry, method, path)
        if not yaml_new:
            yaml_new = f"(YAML not found for {method} {path} in new spec entry)"
        details = yaml_details_block(summary="YAML", content=yaml_new, is_diff=False)
        return m.group(1) + details + m.group(4)

    html = apply_within_section(html, "What&#x27;s New", lambda s: new_li_re.sub(repl_new, s))

    # --- What's Changed ---
    # We inject between the summary <span>...</span> and the <ul class="detail">.
    changed_head_re = re.compile(
        r"(<li><span class=\"(?P<m>[A-Z]+)\">(?P=m)</span>(?P<p>[^<]+?)\s*<span>.*?</span>)(\s*<ul class=\"detail\">)",
        re.DOTALL,
    )

    def repl_changed(m: re.Match[str]) -> str:
        method = m.group("m")
        path = m.group("p").strip()
        old_yaml = extract_yaml_snippet(old_entry, method, path)
        new_yaml = extract_yaml_snippet(new_entry, method, path)
        if not old_yaml or not new_yaml:
            diff_text = f"(YAML not found for {method} {path} in {'old' if not old_yaml else ''}{'/' if (not old_yaml and not new_yaml) else ''}{'new' if not new_yaml else ''} spec entry)"
        else:
            diff_text = unified_yaml_diff(old_yaml, new_yaml, fromfile="old", tofile="new")

        blocks = [yaml_details_block(summary="YAML diff", content=diff_text or "(No endpoint-level YAML diff detected.)", is_diff=True)]

        # If the endpoint-level diff is empty, show a concrete diff from bundled JSON.
        if not diff_text:
            concrete = concrete_diff_for_operation(method, path)
            blocks.append(yaml_details_block(summary="Concrete diff", content=concrete, is_diff=True))

        return m.group(1) + "".join(blocks) + m.group(4)

    html = apply_within_section(html, "What&#x27;s Changed", lambda s: changed_head_re.sub(repl_changed, s))

    html_path.write_text(html, encoding="utf-8")
    return None


def _resolve_refs_selective(
    obj: Any,
    current_file: Path,
    *,
    cache: dict[tuple[Path, str], Any],
    resolving: set[tuple[Path, str]],
    should_resolve_ref,
) -> Any:
    """Resolve $ref selectively based on the provided predicate.

    This is used for producing per-endpoint YAML that expands multi-file path
    definitions (e.g. $ref into another file's /paths/*), while leaving schema
    references (typically /components/*) intact to avoid exploding output.
    """

    if isinstance(obj, dict):
        if "$ref" in obj and isinstance(obj.get("$ref"), str) and should_resolve_ref(obj["$ref"]):
            ref = obj["$ref"]
            resolved = _resolve_ref_string_selective(ref, current_file, cache=cache, resolving=resolving, should_resolve_ref=should_resolve_ref)
            siblings = {k: v for k, v in obj.items() if k != "$ref"}
            if siblings and isinstance(resolved, dict):
                merged = dict(resolved)
                for k, v in siblings.items():
                    merged[k] = _resolve_refs_selective(
                        v, current_file, cache=cache, resolving=resolving, should_resolve_ref=should_resolve_ref
                    )
                return merged
            return resolved

        return {
            k: _resolve_refs_selective(v, current_file, cache=cache, resolving=resolving, should_resolve_ref=should_resolve_ref)
            for k, v in obj.items()
        }

    if isinstance(obj, list):
        return [_resolve_refs_selective(v, current_file, cache=cache, resolving=resolving, should_resolve_ref=should_resolve_ref) for v in obj]

    return obj


def _resolve_ref_string_selective(
    ref: str,
    current_file: Path,
    *,
    cache: dict[tuple[Path, str], Any],
    resolving: set[tuple[Path, str]],
    should_resolve_ref,
) -> Any:
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", ref):
        return {"$ref": ref}

    file_part, pointer = _split_ref(ref)
    target_file = (current_file.parent / file_part).resolve() if file_part else current_file.resolve()

    cache_key = (target_file, pointer)
    if cache_key in cache:
        return cache[cache_key]
    if cache_key in resolving:
        return {"$ref": ref}

    resolving.add(cache_key)
    try:
        doc = _load_spec(target_file)
        target = _json_pointer_get(doc, pointer)
        resolved = _resolve_refs_selective(
            target,
            target_file,
            cache=cache,
            resolving=resolving,
            should_resolve_ref=should_resolve_ref,
        )
        cache[cache_key] = resolved
        return resolved
    finally:
        resolving.discard(cache_key)


def _canonicalize_component_refs(obj: Any) -> Any:
    """Normalize component $ref values to reduce diffs caused by file layout.

    Example:
      - `common-responses.yaml#/components/responses/InvalidData`
      - `#/components/responses/InvalidData`

    Both become `#/components/responses/InvalidData`.

    This keeps meaningful changes (different pointer) while ignoring ref file moves
    that happen during modularization.
    """

    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if k == "$ref" and isinstance(v, str):
                file_part, pointer = _split_ref(v)
                if pointer.startswith("/components/"):
                    out[k] = f"#{pointer}"  # strip any file part
                else:
                    out[k] = v
            else:
                out[k] = _canonicalize_component_refs(v)
        return out

    if isinstance(obj, list):
        return [_canonicalize_component_refs(v) for v in obj]

    return obj
