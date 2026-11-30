"""
Clean-up for the docs-hugo repository (docs.arango.ai).

The docs are Markdown with Hugo front matter and shortcodes. This turns them
into plain Markdown an LLM reads well, and expands the shortcodes that pull
reference tables from data files (startup options, metrics, error codes, exit
codes, optimizer rules) so those references are searchable too.
"""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

import yaml

# Admonitions -> a bold label at the start of a quote block.
_ADMONITIONS = {"info": "Note", "tip": "Tip", "warning": "Warning", "danger": "Danger", "security": "Security"}

# Shortcodes that render something visual only.
_DROP = (
    "image", "icon", "youtube", "youtube-playlist", "embed-svg", "diagram", "cloudbanner",
    "cards", "/cards", "tabs", "/tabs", "steps", "/steps", "/step", "/card", "/tab", "/details",
)


def lifecycles_from_versions_file(path: Path) -> dict[str, dict]:
    """
    {version name: {"lifecycle": ..., "release": "3.12.13", "alias": "stable"}} from site/data/versions.yaml.
    """
    if not path.is_file():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    result = {}
    for product_versions in data.values():
        for v in product_versions or []:
            if v.get("inDevelopment"):
                lifecycle = "planned"
            elif v.get("deprecated"):
                lifecycle = "deprecated"
            else:
                lifecycle = "released"
            result[str(v.get("name"))] = {
                "lifecycle": lifecycle,
                "release": str(v.get("version", "")),
                "alias": str(v.get("alias", "")),
                "label": str(v.get("label", "")),
            }
    return result


def url_for(rel_path: str, base_url: str, content_root: str = "site/content") -> str:
    """docs.arango.ai URL for a content file: site/content/a/b/c.md -> <base>/a/b/c/"""
    rel = rel_path
    if rel.startswith(content_root.rstrip("/") + "/"):
        rel = rel[len(content_root.rstrip("/")) + 1 :]
    rel = re.sub(r"\.md$", "", rel)
    if rel.endswith("_index"):
        rel = rel[: -len("_index")]
    rel = rel.strip("/")
    return base_url.rstrip("/") + "/" + (rel + "/" if rel else "")


# Shortcodes that render a table from site/data/<version>/ (render_data_shortcode).
DATA_SHORTCODE_RE = re.compile(r"\{\{%\s*(program-options|error-codes|exit-codes|metrics|optimizer-rules)\s*([^%]*?)%\}\}")


def data_version(rel_path: str) -> str | None:
    """"3.12" for site/data/3.12/errors.yaml: the version whose data-driven pages it feeds."""
    match = re.match(r"^site/data/([^/]+)/", rel_path)
    return match.group(1) if match else None


def clean(text: str, repo_root: Path, version: str) -> str:
    """Hugo Markdown body (front matter already removed) -> plain Markdown."""

    # Example blocks start with their own little front matter (name, description). Drop it.
    text = re.sub(r"(```[a-zA-Z]*\n)---\n.*?\n---\n", r"\1", text, flags=re.S)

    # Comments are for doc writers only.
    text = re.sub(r"\{\{<\s*comment\s*>\}\}.*?\{\{<\s*/comment\s*>\}\}", "", text, flags=re.S)

    # Data-driven reference tables.
    def expand(match: re.Match) -> str:
        name, args = match.group(1), match.group(2) or ""
        try:
            return render_data_shortcode(name, args, repo_root, version)
        except Exception as exc:  # a missing data file must not stop the sync
            return f"\n*(Reference table `{name}` could not be expanded: {exc})*\n"

    text = DATA_SHORTCODE_RE.sub(expand, text)

    def shortcode(match: re.Match) -> str:
        name = match.group(1)
        args = match.group(2).strip()
        quoted = re.findall(r'"([^"]*)"', args)
        if name in _ADMONITIONS:
            return f"\n**{_ADMONITIONS[name]}:** "
        if name.startswith("/") and name[1:] in _ADMONITIONS:
            return "\n"
        if name == "endpoint" and len(quoted) >= 2:
            return f"`{quoted[0]} {quoted[1]}`"
        if name == "tag" and quoted:
            return f"*Applies to: {', '.join(quoted)}*"
        if name == "tab" and quoted:
            return f"\n**{quoted[0]}:**\n"
        if name == "step":
            return "\n"
        if name == "card":
            title = re.search(r'title="([^"]*)"', args)
            link = re.search(r'link="([^"]*)"', args)
            return f"\n**{title.group(1) if title else ''}** ({link.group(1) if link else ''}): "
        if name == "details":
            summary = re.search(r'summary="([^"]*)"', args)
            return f"\n**{summary.group(1) if summary else 'Details'}:**\n"
        if name == "kbd":
            return f"`{quoted[0]}`" if quoted else ""
        if name == "full-version":
            return quoted[0] if quoted else version
        if name in _DROP or name.lstrip("/") in _DROP:
            return ""
        return ""

    # Arguments can contain single braces (URLs like /v1/{id}), never a newline.
    text = re.sub(r"\{\{[<%]\s*(/?[a-zA-Z_-]+)([^\n]*?)\s*[%>]\}\}", shortcode, text)
    # Visual shortcodes whose arguments span several lines (diagrams).
    text = re.sub(r"\{\{<\s*(?:diagram|image|embed-svg)\b.*?>\}\}", "", text, flags=re.S)

    # Images are not useful to a text model.
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
    # Relative links: keep the link text, the URL is noise.
    text = re.sub(r"\[([^\]]+)\]\((?!https?://)[^)]*\)", r"\1", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip() + "\n"


# ---------------------------------------------------------------------------- data shortcodes
@lru_cache(maxsize=64)
def _load(path: Path):
    if path.suffix == ".json":
        return json.loads(path.read_text(encoding="utf-8"))
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _data_dir(repo_root: Path, version: str) -> Path:
    return repo_root / "site" / "data" / (version or "")


def render_data_shortcode(name: str, args: str, repo_root: Path, version: str) -> str:
    data_dir = _data_dir(repo_root, version)
    if name == "program-options":
        program = re.search(r'name="([^"]+)"', args).group(1)
        return render_program_options(program, _load(data_dir / f"{program}.json"))
    if name == "error-codes":
        return render_error_codes(_load(data_dir / "errors.yaml"))
    if name == "exit-codes":
        return render_error_codes(_load(data_dir / "exitcodes.yaml"))
    if name == "metrics":
        return render_metrics(_load(data_dir / "allMetrics.yaml"))
    if name == "optimizer-rules":
        return render_optimizer_rules(_load(data_dir / "optimizer-rules.json"))
    return ""


def _versions(value) -> str:
    if not value:
        return ""
    if isinstance(value, list):
        return ", ".join(str(v) for v in value)
    return str(value)


def render_program_options(program: str, options: dict) -> str:
    lines = [f"\n### All `{program}` startup options\n"]
    for option, spec in sorted(options.items()):
        if spec.get("hidden"):
            continue
        parts = [f"- `--{option}`"]
        details = [spec.get("type", "")]
        if spec.get("default") not in (None, "", []):
            details.append(f"default: `{spec['default']}`")
        if spec.get("enterpriseOnly"):
            details.append("Enterprise Edition")
        if spec.get("experimental"):
            details.append("experimental")
        if spec.get("introducedIn"):
            details.append(f"introduced in {_versions(spec['introducedIn'])}")
        if spec.get("deprecatedIn"):
            details.append(f"deprecated in {_versions(spec['deprecatedIn'])}")
        if spec.get("obsolete"):
            details.append("obsolete (no effect)")
        parts.append(f"({', '.join(d for d in details if d)})")
        description = (spec.get("description") or "").strip().replace("\n", " ")
        parts.append(f": {description}")
        lines.append(" ".join(parts))
    return "\n".join(lines) + "\n"


def render_error_codes(entries: list) -> str:
    lines = []
    for entry in entries or []:
        if "group" in entry:
            lines.append(f"\n### {entry['group']}\n")
            continue
        desc = (entry.get("desc") or "").strip().replace("\n", " ")
        lines.append(f"- **{entry.get('code')}** `{entry.get('name')}`: {entry.get('text', '')}. {desc}")
    return "\n".join(lines) + "\n"


def render_metrics(entries: list) -> str:
    lines = ["\n### All metrics\n"]
    for entry in entries or []:
        details = [entry.get("type", ""), entry.get("unit", "")]
        if entry.get("introducedIn"):
            details.append(f"introduced in {entry['introducedIn']}")
        if entry.get("deprecatedIn"):
            details.append(f"deprecated in {entry['deprecatedIn']}")
        help_text = (entry.get("help") or "").strip().replace("\n", " ")
        lines.append(f"- `{entry.get('name')}` ({', '.join(d for d in details if d)}): {help_text}")
    return "\n".join(lines) + "\n"


def render_optimizer_rules(entries: list) -> str:
    lines = ["\n### All optimizer rules\n"]
    for entry in entries or []:
        flags = [k for k, v in (entry.get("flags") or {}).items() if v and k != "hidden"]
        desc = (entry.get("description") or "").strip().replace("\n", " ")
        lines.append(f"- `{entry.get('name')}`{' (' + ', '.join(flags) + ')' if flags else ''}: {desc}")
    return "\n".join(lines) + "\n"
