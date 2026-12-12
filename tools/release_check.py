"""Offline release checks: packaging, private-file exclusions and skill metadata.

This is a bounded secret-pattern scan, not a guarantee against every secret.
"""
from pathlib import Path
import json
import os
import re
import sys
import tomllib

ROOT = Path(__file__).resolve().parents[1]
IGNORED = {".git", "__pycache__", ".test-tmp", ".venv", "build", "dist"}
DENIED = {"auth.json", "machine.json", "harness-machine.json", ".env"}
PATTERNS = {
    "github_token": r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})\b",
    "openai_token": r"\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{32,}\b",
    "private_key": r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----",
    "credential_url": r"https?://[^\s/@:]+:[^\s/@]+@",
    "local_machine_path": r"(?:[CE]:[/\\](?:Users|Projects|Codex)[/\\])",
}


def skill_errors(path):
    text = path.read_text(encoding="utf-8-sig")
    errors = []
    match = re.match(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", text, re.S)
    if not match:
        return [f"{path.relative_to(ROOT)}: missing YAML frontmatter"]
    # Intentionally a small supported subset, not an implementation of YAML.
    header = match[1]
    fields = {}
    for line in header.splitlines():
        row = re.fullmatch(r"(name|description):\s*(.+)", line)
        if row:
            if row[1] in fields:
                errors.append(f"{path.parent.name}: duplicate {row[1]}")
            fields[row[1]] = row[2].strip().strip('"\'')
    name = fields.get("name", "")
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name) or len(name) > 64:
        errors.append(f"{path.parent.name}: invalid name")
    if name != path.parent.name:
        errors.append(f"{path.parent.name}: folder/name mismatch")
    if not fields.get("description"):
        errors.append(f"{path.parent.name}: description missing")
    for marker in ("TODO", "[TODO", "TBD"):
        if marker in text:
            errors.append(f"{path.parent.name}: unfinished scaffold marker {marker}")
    return errors


def main():
    errors = []
    files = []
    # Do not descend into Cargo's potentially large generated build directory.
    for directory, dirs, names in os.walk(ROOT, followlinks=False):
        base = Path(directory)
        dirs[:] = [name for name in dirs if name not in IGNORED and not name.endswith(".egg-info")
                   and base / name != ROOT / "native" / "target"]
        for name in dirs:
            if (base / name).is_symlink():
                errors.append(f"{(base / name).relative_to(ROOT)}: symlink directory")
        # Linked worktrees use a machine-local .git pointer file instead of a
        # directory. Git metadata is never part of the portable distribution.
        files.extend(base / name for name in names if name != ".git")
    sys.path.insert(0, str(ROOT / "src"))
    from agent_harness import __version__
    from agent_harness.installation import VERSION
    from build_release import native_bundles
    from build_native import source_files
    native_binaries = set()
    if any(path.is_dir() or path.is_symlink() for path in (ROOT / "bin").glob("*")):
        try:
            sources = {path.relative_to(ROOT).as_posix(): (path.read_bytes(), 0o100644)
                       for path in source_files()}
            for notice in (ROOT / "native/third_party").glob("lua-src-*/LUA-LICENSE"):
                sources[notice.relative_to(ROOT).as_posix()] = (notice.read_bytes(), 0o100644)
            additions, _ = native_bundles(ROOT, sources, __version__)
            native_binaries = {ROOT / name for name, (_, mode) in additions.items() if mode == 0o100755}
        except (OSError, ValueError, KeyError) as error:
            errors.append(f"native bundle: {error}")
    for path in files:
        rel = path.relative_to(ROOT).as_posix()
        if path.is_symlink() or path.name in DENIED or rel.startswith(("private/", "runs/", "backups/", "adapters/projects/")):
            errors.append(f"{rel}: private or nonportable file")
        if path in native_binaries:
            continue
        try:
            text = path.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError:
            errors.append(f"{rel}: unreviewed binary")
            continue
        for name, pattern in PATTERNS.items():
            if re.search(pattern, text):
                errors.append(f"{rel}: {name}")
        if path.suffix == ".json":
            try:
                json.loads(text)
            except ValueError:
                errors.append(f"{rel}: invalid JSON")
        if path.suffix == ".toml":
            try:
                tomllib.loads(text)
            except ValueError:
                errors.append(f"{rel}: invalid TOML")
        if path.suffix == ".md":
            for target in re.findall(r"\[[^\]]*\]\(([^)]+)\)", text):
                if re.match(r"https?://|mailto:|#", target):
                    continue
                dest = (path.parent / target.split("#")[0]).resolve()
                if not dest.is_relative_to(ROOT) or not dest.exists():
                    errors.append(f"{rel}: broken/outside link {target}")
    skills = sorted([*(ROOT / "skills").glob("*/SKILL.md"), *(ROOT / "plugins").glob("*/skills/*/SKILL.md")])
    for path in skills:
        errors.extend(skill_errors(path))
    required = ["skills/harness-skill-creator/SKILL.md", "skills/harness-token-economy/SKILL.md", "skills/harness-integrations/SKILL.md", "integrations/README.md", "adapters/codex/SKILL.md", "policies/global.md"]
    project_version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    if tuple(map(int, project_version.split(".")[:2])) >= (1, 8):
        required.append("skills/harness-mode/SKILL.md")
    errors.extend(f"missing {name}" for name in required if not (ROOT / name).is_file())
    native_version = tomllib.loads((ROOT / "native/Cargo.toml").read_text(encoding="utf-8"))["package"]["version"]
    if len({__version__, VERSION, project_version, native_version}) != 1:
        errors.append("package/installer/project/native version mismatch")
    print(json.dumps({"status": "failed" if errors else "passed", "files_checked": len(files), "skills_checked": len(skills), "errors": errors}, ensure_ascii=False, indent=2))
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
