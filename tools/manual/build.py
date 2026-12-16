# SPDX-License-Identifier: Apache-2.0
"""Render repository Markdown and generated references into a Zensical manual.

Every repository-specific value lives in ``tools/manual/manual.json``; this file is
the shared template and stays byte-identical across the repositories that use it.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import posixpath
import re
import shutil
import stat
import subprocess
import sys
import tomllib
from importlib.metadata import version as installed_version
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit, urlunsplit

import yaml

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "artifacts/manual"
STAGED_BRAND_CSS = OUT / "brand.css"
CONFIG = json.loads((ROOT / "tools/manual/manual.json").read_text())
REPO_NAME = CONFIG["repository"]
REPO_URL = f"https://github.com/Living-Proof-Labs/{REPO_NAME}"
SITE_TITLE = CONFIG["title"]
KIND = CONFIG["kind"]
DOCS_HOME = "https://docs.livingprooflabs.com/"
UV_RUN = ("uv", "run", "--locked", "--no-python-downloads")
GENERATED_PAGES = ("commands.md", "contracts.md", "tasks.md", "related.md", "help.md", "version.md")
DEFAULT_STATIC_DIR = "docs/static"
RESERVED_STATIC_TOP_LEVEL = frozenset(
    {
        "pr",
        "docs",
        "assets",
        "index.html",
        "overview.html",
        "commands.html",
        "contracts.html",
        "tasks.html",
        "related.html",
        "help.html",
        "version.html",
        "api.html",
        "inputs.html",
        "agents.html",
        "license.html",
        "404.html",
        "build.json",
        "search.json",
        "sitemap.xml",
        "sitemap.xml.gz",
        ".nojekyll",
    }
)
STATIC_IMAGE_EXTENSIONS = frozenset(
    {
        ".avif",
        ".bmp",
        ".gif",
        ".ico",
        ".jpeg",
        ".jpg",
        ".png",
        ".svg",
        ".tif",
        ".tiff",
        ".webp",
    }
)


def run(*args: str) -> str:
    return subprocess.check_output(args, cwd=ROOT, text=True).strip()


def load_brand_css() -> bytes:
    staged = Path(os.environ.get("DOCS_BRAND_CSS") or STAGED_BRAND_CSS)
    if not staged.is_file():
        raise FileNotFoundError(
            f"Missing staged brand.css at {staged}; stage it via build-manual or set DOCS_BRAND_CSS"
        )
    data = staged.read_bytes()
    if not data.strip():
        raise ValueError(f"Staged brand.css at {staged} is empty")
    return data


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _normalize_static_rel(rel: str) -> str:
    raw = rel.strip()
    if not raw or _has_control_chars(rel) or "\\" in raw:
        raise ValueError(f"Invalid static directory path: {rel!r}")
    if raw.startswith("/"):
        raise ValueError(f"Static directory path must be relative: {rel!r}")
    trimmed = raw.rstrip("/")
    if not trimmed:
        raise ValueError(f"Invalid static directory path: {rel!r}")
    parts = PurePosixPath(trimmed).parts
    if not parts:
        raise ValueError(f"Invalid static directory path: {rel!r}")
    for part in parts:
        if not part or part in {".", ".."} or part.startswith("."):
            raise ValueError(f"Unsafe static directory segment in {rel!r}: {part!r}")
    top = parts[0].lower()
    if top == "docs" and len(parts) == 1:
        raise ValueError(
            f"Static directory {rel!r} collides with reserved manual directory 'docs'; "
            "use a subdirectory such as 'docs/static' or 'docs/reports'"
        )
    if top != "docs" and top in RESERVED_STATIC_TOP_LEVEL:
        raise ValueError(
            f"Static directory {rel!r} collides with reserved manual path {parts[0]!r}"
        )
    return "/".join(parts)


def _check_no_ancestor_symlinks(path: Path, anchor: Path) -> None:
    anchor_resolved = anchor.resolve()
    rel = path.relative_to(anchor)
    current = anchor
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"Static path must not traverse a symlink: {current}")
    if path.exists() and not path.resolve().is_relative_to(anchor_resolved):
        raise ValueError(f"Static path escapes anchor {anchor}: {path}")


def _validate_static_source(src: Path, workspace: Path) -> None:
    if src.is_symlink():
        raise ValueError(f"Static directory must not be a symlink: {src}")
    _check_no_ancestor_symlinks(src, workspace)
    if not src.exists() or not src.is_dir():
        raise ValueError(f"Static directory does not exist or is not a directory: {src}")
    for item in sorted(src.rglob("*")):
        info = item.lstat()
        if stat.S_ISLNK(info.st_mode):
            raise ValueError(f"Static directory contains a symlink: {item}")
        if stat.S_ISDIR(info.st_mode):
            continue
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Static directory contains unsupported file type: {item}")
        if info.st_nlink != 1:
            raise ValueError(f"Static directory contains a hard link: {item}")


def _copy_static_tree(src: Path, html_root: Path, dest_rel: str) -> None:
    _validate_static_source(src, ROOT)
    if html_root.is_symlink():
        raise ValueError(f"Built manual HTML directory must not be a symlink: {html_root}")
    html_lex = Path(os.path.abspath(html_root))
    ws_lex = Path(os.path.abspath(ROOT))
    if html_lex.is_relative_to(ws_lex):
        _check_no_ancestor_symlinks(html_lex, ws_lex)
    if not html_root.exists() or not html_root.is_dir():
        raise ValueError(f"Built manual HTML directory does not exist: {html_root}")
    html_resolved = html_root.resolve()
    dest_root = (html_resolved / dest_rel).resolve()
    if dest_root == html_resolved or not dest_root.is_relative_to(html_resolved):
        raise ValueError(f"Static destination escapes HTML directory: {dest_rel!r}")
    current = html_root
    for part in PurePosixPath(dest_rel).parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"Refusing to traverse symlink in HTML destination: {current}")
        if current.exists() and not current.is_dir():
            raise ValueError(f"Static destination collides with existing file: {current}")
    dest_root.mkdir(parents=True, exist_ok=True)
    for item in sorted(src.rglob("*")):
        target = dest_root / item.relative_to(src)
        if target.is_symlink():
            raise ValueError(f"Refusing to traverse symlink in HTML destination: {target}")
        if not target.parent.resolve().is_relative_to(html_resolved):
            raise ValueError(f"Static target escapes HTML directory: {target}")
        if item.is_dir():
            if target.exists() and not target.is_dir():
                raise ValueError(f"Static directory collides with file: {target}")
            target.mkdir(parents=True, exist_ok=True)
        else:
            if target.exists():
                if target.is_dir():
                    raise ValueError(f"Static file collides with directory: {target}")
                if target.lstat().st_nlink != 1:
                    raise ValueError(f"Refusing hard link in HTML destination: {target}")
                if target.read_bytes() != item.read_bytes():
                    raise ValueError(
                        f"Refusing to overwrite existing manual file with different bytes: {target}"
                    )
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(item, target)


def _stage_static_images(src: Path, source_root: Path, dest_rel: str) -> None:
    """Copy non-hidden static image assets into Zensical source_dir so strict image checks pass."""
    source_resolved = source_root.resolve()
    dest_root = (source_resolved / dest_rel).resolve()
    if dest_root == source_resolved or not dest_root.is_relative_to(source_resolved):
        raise ValueError(f"Static destination escapes Zensical source directory: {dest_rel!r}")
    for item in sorted(src.rglob("*")):
        if not item.is_file():
            continue
        rel = item.relative_to(src)
        if any(part.startswith(".") for part in rel.parts):
            continue
        if item.suffix.lower() not in STATIC_IMAGE_EXTENSIONS:
            continue
        target = dest_root / rel
        if target.is_symlink() or not target.parent.resolve().is_relative_to(source_resolved):
            raise ValueError(f"Static image target escapes source directory: {target}")
        if target.exists():
            if target.is_dir():
                raise ValueError(f"Static image collides with source directory: {target}")
            if target.lstat().st_nlink != 1:
                raise ValueError(f"Refusing hard link in source directory: {target}")
            if target.read_bytes() != item.read_bytes():
                raise ValueError(f"Static image collides with source file: {target}")
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(item, target)


def _check_prefix_conflicts(existing: list[str], candidate: str) -> None:
    cand_lower = candidate.lower()
    for prev in existing:
        if prev == candidate:
            continue
        prev_lower = prev.lower()
        if prev_lower == cand_lower:
            raise ValueError(f"Case-colliding static directories: {prev!r} vs {candidate!r}")
        if cand_lower.startswith(prev_lower + "/") or prev_lower.startswith(cand_lower + "/"):
            raise ValueError(f"Overlapping static directories: {prev!r} vs {candidate!r}")


def discover_static_dirs() -> tuple[list[tuple[Path, str]], list[str]]:
    """Return (copy_specs, static_prefixes) from docs/static, manual.json, and env."""
    copy_specs: list[tuple[Path, str]] = []
    copy_seen: set[str] = set()
    prefixes: list[str] = []

    def add_prefix(rel: str) -> None:
        _check_prefix_conflicts(prefixes, rel)
        if rel not in prefixes:
            prefixes.append(rel)

    def maybe_add_copy(rel: str) -> None:
        candidate = ROOT / rel
        if candidate.is_symlink() or candidate.exists():
            _validate_static_source(candidate, ROOT)
            add_prefix(rel)
            if rel not in copy_seen:
                copy_seen.add(rel)
                copy_specs.append((candidate, rel))

    maybe_add_copy(DEFAULT_STATIC_DIR)

    configured = CONFIG.get("static_dirs")
    if configured is not None:
        if not isinstance(configured, list) or not all(isinstance(x, str) for x in configured):
            raise ValueError("tools/manual/manual.json static_dirs must be a list of strings")
        for item in configured:
            rel = _normalize_static_rel(item)
            add_prefix(rel)
            maybe_add_copy(rel)

    env_raw = os.environ.get("MANUAL_STATIC_DIRS", "").strip()
    if env_raw:
        parsed = json.loads(env_raw)
        if not isinstance(parsed, list) or not all(isinstance(x, str) for x in parsed):
            raise ValueError("MANUAL_STATIC_DIRS must be a JSON array of relative paths")
        for item in parsed:
            rel = _normalize_static_rel(item)
            add_prefix(rel)
            maybe_add_copy(rel)

    return copy_specs, prefixes


def cell(text: object) -> str:
    return str(text if text is not None else "").replace("|", "\\|").replace("\n", " ").strip()


def readme_section(heading: str) -> str:
    """Return one ``## heading`` section of README.md, demoted one level."""
    lines = (ROOT / "README.md").read_text().splitlines()
    out: list[str] = []
    inside = fence = False
    for line in lines:
        if line.startswith("```"):
            fence = not fence
        if not fence and line.startswith("## "):
            if inside:
                break
            inside = line[3:].strip() == heading
            if inside:
                out.append("### " + heading)
            continue
        if inside:
            out.append(("#" + line) if (not fence and line.startswith("### ")) else line)
    if not out:
        raise ValueError(f"README.md has no '## {heading}' section")
    return "\n".join(out).rstrip() + "\n"


def render_tasks() -> str:
    if not (ROOT / "Taskfile.yml").exists():
        return "# Tasks\n\nNo `Taskfile.yml` is configured in this repository.\n"
    raw = run("task", "--list", "--json")
    tasks = json.loads(raw).get("tasks", [])
    lines = [
        "# Tasks",
        "",
        "Generated from `Taskfile.yml` using `task --list --json`.",
        "",
        "| Task | Description |",
        "| --- | --- |",
    ]
    for item in tasks:
        lines.append(f"| `{item.get('name', '')}` | {cell(item.get('desc'))} |")
    lines.append("")
    return "\n".join(lines)


def click_help(path: list[str]) -> str:
    return run(*UV_RUN, *path, "--help")


def click_subcommands(text: str) -> list[str]:
    names: list[str] = []
    inside = False
    for line in text.splitlines():
        if line.strip() == "Commands:":
            inside = True
            continue
        if inside:
            match = re.match(r"^  (\S+)", line)
            if match:
                names.append(match[1])
            elif line and not line.startswith(" "):
                inside = False
    return names


def load_action() -> dict:
    return yaml.safe_load((ROOT / CONFIG["action"]).read_text())


def render_commands() -> str:
    if KIND == "cli":
        program = CONFIG["program"]
        lines = [
            "# Commands",
            "",
            (
                f"Generated from the real Click help: `{program} … --help`, run through the "
                "locked project environment at build time. Nothing here is hand-copied."
            ),
            "",
        ]
        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
        dispatch = pyproject.get("project", {}).get("entry-points", {}).get("livingproof.commands")
        if dispatch:
            names = ", ".join(f"`livingproof {name}`" for name in sorted(dispatch))
            lines += [
                (
                    f"The same group is also available as {names} through the "
                    "`livingproof.commands` entry point in `pyproject.toml`."
                ),
                "",
            ]
        queue = [[program]]
        while queue:
            path = queue.pop(0)
            text = click_help(path)
            lines += [f"## `{' '.join(path)}`", "", "```text", text, "```", ""]
            queue += [path + [name] for name in click_subcommands(text)]
        return "\n".join(lines)
    action = load_action()
    lines = [
        "# Commands",
        "",
        (
            f"Generated from `{CONFIG['action']}`. This is a `{action['runs']['using']}` action "
            "with no console script of its own; these are the steps it runs, in order."
        ),
        "",
        "| Step | id | Runs |",
        "| --- | --- | --- |",
    ]
    for step in action["runs"].get("steps", []):
        runs = f"`{cell(step['run'])}`" if "run" in step else f"`uses: {cell(step.get('uses'))}`"
        lines.append(f"| {cell(step.get('name'))} | `{cell(step.get('id'))}` | {runs} |")
    lines.append("")
    return "\n".join(lines)


def schema_summary(rel: str) -> list[str]:
    schema = json.loads((ROOT / rel).read_text())
    lines = [
        f"### `{posixpath.basename(rel)}`",
        "",
        f"Generated from [`{rel}`]({rel}).",
        "",
    ]
    for key in ("$schema", "$id", "title", "description"):
        if key in schema:
            lines.append(f"- {key.lstrip('$')}: {cell(schema[key])}")
    required = set(schema.get("required", []))
    props = schema.get("properties", {})
    if props:
        lines += ["", "| Property | Required | Type | Description |", "| --- | --- | --- | --- |"]
        for name, spec in props.items():
            kind = spec.get("type") or ("const" if "const" in spec else spec.get("$ref", ""))
            if "const" in spec:
                kind = f"const `{cell(spec['const'])}`"
            lines.append(
                f"| `{name}` | {'yes' if name in required else 'no'} | {cell(kind)} | "
                f"{cell(spec.get('description'))} |"
            )
    lines.append("")
    return lines


def render_contracts() -> str:
    sources = []
    if CONFIG.get("contract_sections"):
        sources.append("the `README.md` sections listed below")
    if CONFIG.get("schemas"):
        sources.append("the shipped JSON Schemas")
    if KIND == "action":
        sources.append(f"the `outputs` of `{CONFIG['action']}`")
    lines = [
        "# Contracts",
        "",
        "Generated from "
        + (", ".join(sources[:-1]) + " and " + sources[-1] if len(sources) > 1 else sources[0])
        + ". Edit those sources, not this page.",
        "",
    ]
    if KIND == "action":
        outputs = load_action().get("outputs") or {}
        lines += ["## Action outputs", ""]
        if outputs:
            lines += ["| Output | Description |", "| --- | --- |"]
            lines += [f"| `{k}` | {cell(v.get('description'))} |" for k, v in outputs.items()]
        else:
            lines.append(f"`{CONFIG['action']}` declares no outputs.")
        lines.append("")
    if CONFIG.get("contract_sections"):
        lines += ["## From the README", ""]
        for heading in CONFIG["contract_sections"]:
            lines += [readme_section(heading), ""]
    if CONFIG.get("schemas"):
        lines += ["## Schemas", ""]
        for rel in CONFIG["schemas"]:
            lines += schema_summary(rel)
    if CONFIG.get("contract_see_also"):
        lines += ["## Owned elsewhere", ""]
        lines += [
            f"- [{item['title']}]({item['url']}): {item['scope']}"
            for item in CONFIG["contract_see_also"]
        ]
        lines.append("")
    return "\n".join(lines)


def signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    returns = f" -> {ast.unparse(node.returns)}" if node.returns else ""
    return f"{node.name}({ast.unparse(node.args)}){returns}"


def render_api() -> str:
    lines = [
        "# API",
        "",
        (
            "Generated from the docstrings and signatures of the modules below, read with "
            "Python's `ast` module at build time. Only public (non-underscore) names are listed."
        ),
        "",
    ]
    for rel in CONFIG["api_modules"]:
        tree = ast.parse((ROOT / rel).read_text())
        lines += [f"## `{rel}`", "", ast.get_docstring(tree) or "", ""]
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if node.name.startswith("_"):
                continue
            if isinstance(node, ast.ClassDef):
                bases = ", ".join(ast.unparse(b) for b in node.bases)
                head = f"class {node.name}({bases})" if bases else f"class {node.name}"
            else:
                head = signature(node)
            doc = ast.get_docstring(node) or "No docstring."
            lines += [f"### `{node.name}`", "", "```python", head, "```", "", doc, ""]
    return "\n".join(lines)


def render_inputs() -> str:
    action = load_action()
    lines = [
        "# Inputs and outputs",
        "",
        f"Generated from `{CONFIG['action']}`.",
        "",
        f"{cell(action.get('description'))}",
        "",
        "## Inputs",
        "",
        "| Input | Required | Default | Description |",
        "| --- | --- | --- | --- |",
    ]
    for name, spec in (action.get("inputs") or {}).items():
        default = spec.get("default")
        shown = "" if default is None else f"`{cell(default)}`" if default != "" else '`""`'
        lines.append(
            f"| `{name}` | {'yes' if spec.get('required') else 'no'} | {shown} | "
            f"{cell(spec.get('description'))} |"
        )
    lines += ["", "## Outputs", ""]
    outputs = action.get("outputs") or {}
    if outputs:
        lines += ["| Output | Description |", "| --- | --- |"]
        lines += [f"| `{k}` | {cell(v.get('description'))} |" for k, v in outputs.items()]
    else:
        lines.append("This action declares no outputs.")
    lines.append("")
    for heading in CONFIG.get("example_sections", []):
        lines += ["## Workflow example (from the README)", "", readme_section(heading), ""]
    return "\n".join(lines)


def related_list() -> list[str]:
    return [f"- [{item['title']}]({item['url']}): {item['scope']}" for item in CONFIG["related"]]


def render_related() -> str:
    return "\n".join(
        [
            "# Related manuals",
            "",
            (
                f"Generated from `tools/manual/manual.json`. All manuals are listed at the "
                f"[documentation home]({DOCS_HOME})."
            ),
            "",
            *related_list(),
            "",
        ]
    )


def render_help() -> str:
    return "\n".join(
        [
            "# Help",
            "",
            (
                f"- Ask a question or report a bug in [{REPO_NAME} issues]({REPO_URL}/issues). "
                "Search open and closed issues first."
            ),
            (
                f"- Open a [new issue]({REPO_URL}/issues/new) with the version from "
                "[Version and source](version.md), what you ran, and what happened."
            ),
            "- Do not put sensitive security reports in public issues.",
            "- To change the code or this manual, see [Contribute](docs/contribute.md).",
            (
                f"- Other Living Proof manuals: [Related manuals](related.md) and the "
                f"[documentation home]({DOCS_HOME})."
            ),
            "",
        ]
    )


def nav(has_license: bool) -> str:
    reference = ["      - Commands: commands.md", "      - Contracts: contracts.md"]
    reference.append(
        "      - API: api.md" if KIND == "cli" else "      - Inputs and outputs: inputs.md"
    )
    reference.append("      - Tasks: tasks.md")
    lines = [
        "nav:",
        f"  - Documentation home: {DOCS_HOME}",
        "  - Start here: index.md",
        "  - Guides:",
        "      - Repository overview: overview.md",
        "  - Reference:",
        *reference,
        "  - Related manuals: related.md",
        "  - Contribute: docs/contribute.md",
        "  - Version and source: version.md",
        "  - Help: help.md",
    ]
    if has_license:
        lines.append("  - License: LICENSE.md")
    return "\n".join(lines) + "\n"


def build() -> None:
    commit = os.environ.get("SOURCE_COMMIT") or run("git", "rev-parse", "HEAD")
    dirty = bool(run("git", "status", "--porcelain"))
    version = os.environ.get("MANUAL_VERSION") or None
    edition = "release" if version else "development"
    docs_label = f"Docs: v{version}" if version else "Docs: development"
    copy_specs, static_prefixes = discover_static_dirs()

    source = OUT / "source"
    if source.exists():
        shutil.rmtree(source)
    source.mkdir(parents=True)

    paths = ["README.md"]
    if (ROOT / "AGENTS.md").exists():
        paths.append("AGENTS.md")
    if (ROOT / "LICENSE").exists():
        paths.append("LICENSE")
    paths += [p.relative_to(ROOT).as_posix() for p in sorted((ROOT / "docs").glob("*.md"))]

    mapping = {p: p for p in paths}
    mapping["README.md"] = "overview.md"
    mapping["docs/index.md"] = "index.md"
    if "LICENSE" in mapping:
        mapping["LICENSE"] = "LICENSE.md"

    # Generated pages are link targets too, so docs/*.md can link e.g. ../help.md.
    targets = dict(mapping)
    for name in GENERATED_PAGES + ("api.md" if KIND == "cli" else "inputs.md",):
        targets.setdefault(name, name)

    record = {
        "repository": REPO_NAME,
        "source_commit": commit,
        "source_dirty": dirty,
        "version": version,
        "edition": edition,
        "docs_label": docs_label,
        "generator": "zensical==" + installed_version("zensical"),
        "sources": {},
    }
    if static_prefixes:
        record["static_dirs"] = static_prefixes

    def rewrite_links(text: str, path: str, destination: str) -> str:
        def rewrite(match: re.Match[str]) -> str:
            target = match[1]
            title = match[2]
            url = urlsplit(target)
            if url.scheme or url.netloc or url.path.startswith("/"):
                return match[0]
            if not url.path:
                if path == "README.md" and destination != "overview.md" and url.fragment:
                    return f"](overview.md#{url.fragment}{title})"
                return match[0]
            resolved = posixpath.normpath(posixpath.join(posixpath.dirname(path), url.path))
            if resolved in targets:
                relative = posixpath.relpath(
                    targets[resolved], posixpath.dirname(destination) or "."
                )
                return "](" + urlunsplit(("", "", relative, url.query, url.fragment)) + title + ")"
            if not url.path.lower().endswith(".md") and any(
                resolved == prefix or resolved.startswith(prefix + "/")
                for prefix in static_prefixes
            ):
                relative = posixpath.relpath(resolved, posixpath.dirname(destination) or ".")
                if url.path.endswith("/") and relative != ".":
                    relative += "/"
                return "](" + urlunsplit(("", "", relative, url.query, url.fragment)) + title + ")"
            return (
                "]("
                + REPO_URL
                + "/blob/"
                + commit
                + "/"
                + resolved
                + (("#" + url.fragment) if url.fragment else "")
                + title
                + ")"
            )

        return re.sub(r'\]\(([^)\s]+)((?:\s+(?:"[^"]*"|\'[^\']*\'))?)\)', rewrite, text)

    for path, destination in mapping.items():
        text = (ROOT / path).read_text()
        record["sources"][path] = hashlib.sha256(text.encode()).hexdigest()
        rendered = rewrite_links(text, path, destination)
        if destination == "index.md":
            rendered = rendered.rstrip() + "\n\n## Related manuals\n\n"
            rendered += "\n".join(related_list()) + "\n"
        dest_file = source / destination
        dest_file.parent.mkdir(parents=True, exist_ok=True)
        dest_file.write_text(rendered)

    generated = {
        "commands.md": render_commands(),
        "contracts.md": render_contracts(),
        "tasks.md": render_tasks(),
        "related.md": render_related(),
        "help.md": render_help(),
    }
    if KIND == "cli":
        generated["api.md"] = render_api()
    else:
        generated["inputs.md"] = render_inputs()
    for name, text in generated.items():
        (source / name).write_text(rewrite_links(text, "README.md", name))
    (source / "version.md").write_text(
        "\n".join(
            [
                "# Version and source",
                "",
                f"- Repository: [{REPO_NAME}]({REPO_URL})",
                f"- Source commit: `{commit}`",
                f"- Edition: `{edition}` ({docs_label})",
                f"- Generator: `{record['generator']}`",
                "",
            ]
        )
    )

    assets = source / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    (assets / "brand.css").write_bytes(load_brand_css())
    for src, dest_rel in copy_specs:
        _stage_static_images(src, source, dest_rel)

    mkdocs_yml = (ROOT / "tools/manual/mkdocs.yml").read_text()
    if "\nnav:" in mkdocs_yml:
        raise ValueError("tools/manual/mkdocs.yml must not set nav; build.py generates it")
    config_file = OUT / "mkdocs.yml"
    config_file.write_text(mkdocs_yml.rstrip() + "\n" + nav("LICENSE" in mapping))

    html = OUT / "html"
    if html.exists():
        shutil.rmtree(html)

    zensical_bin = Path(sys.executable).parent / "zensical"
    subprocess.run(
        [
            str(zensical_bin),
            "build",
            "-f",
            str(config_file),
            "--clean",
        ],
        cwd=OUT,
        check=True,
    )
    site_dir = OUT / "site"
    if site_dir.exists() and not html.exists():
        site_dir.rename(html)
    for src, dest_rel in copy_specs:
        _copy_static_tree(src, html, dest_rel)
    (html / "build.json").write_text(json.dumps(record, indent=2) + "\n")


if __name__ == "__main__":
    build()
