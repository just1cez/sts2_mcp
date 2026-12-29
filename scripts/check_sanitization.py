r"""Public repository sanitization and cross-component version-sync checker.

Enforces the mandatory public-repository rules in `AGENTS.md`:
1. No hardcoded OS user home paths (`C:\Users\<real>`, `/home/<real>`, `/Users/<real>`).
2. No local workspace, Conda, or user-specific Python installation paths.
3. No 17-digit Steam64 IDs or accidentally committed secrets/keys.
4. No forbidden generated/local artifacts tracked in git (`*.png`, `*.log`, `settings.save*`,
   `*.bak*`, `reports/`, `screenshots/`, `snapshots/`, `bin/`, `obj/`, `.venv/`).
5. Synchronized versions across Bridge, Python Server, Sts2Inspector, and Protocol docs.

Usage (from repository root):
    python scripts/check_sanitization.py
    python scripts/check_sanitization.py --skip-version-check
    python scripts/check_sanitization.py --json
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent

# Allowed generic placeholder usernames inside documentation/examples
_ALLOWED_PLACEHOLDER_USERS = frozenset(
    {
        "name",
        "user",
        "username",
        "yourname",
        "your_name",
        "your-name",
        "youruser",
        "your_user",
        "your-user",
        "example",
        "alice",
        "bob",
        "public",
        "default",
        "runner",
        "runneradmin",
        "github",
    }
)

_FORBIDDEN_DIR_SEGMENTS = frozenset(
    {
        "reports",
        "screenshots",
        "snapshots",
        "bin",
        "obj",
        ".venv",
        "venv",
        "dist",
        "build",
        "__pycache__",
        ".pytest_cache",
    }
)

_FORBIDDEN_EXTENSIONS = frozenset({".png", ".log", ".dll", ".exe", ".pck", ".zip", ".whl", ".pdb"})

_WALK_SKIP_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "bin",
        "obj",
        "__pycache__",
        ".pytest_cache",
        "dist",
        "build",
        "screenshots",
        "reports",
        "snapshots",
    }
)

# Regexes assembled cleanly so this script passes its own scan cleanly.
_SEP = r"(?:\\{1,2}|/)"
_USER_SEG = r"(?:<[^>\s]+>|[A-Za-z0-9._$%{}-]+)"
_WIN_HOME_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:" + _SEP + "Users" + _SEP + r"(" + _USER_SEG + r")", re.IGNORECASE)
_LINUX_HOME_RE = re.compile(r"(?<![A-Za-z0-9_.:/-])/" + "home" + r"/(" + _USER_SEG + r")")
_MAC_HOME_RE = re.compile(r"(?<![A-Za-z0-9_.:/-])/" + "Users" + r"/(" + _USER_SEG + r")")

_WORKSPACE_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z]:" + _SEP + r"(?:workspace|workspaces|projects|code|repos|dev)" + _SEP + r"[A-Za-z0-9._\\/-]+",
    re.IGNORECASE,
)
_STEAM_DRIVE_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:[A-Za-z]:" + _SEP + "SteamLibrary" + _SEP + r"[^\s'\"`<>|]+|[D-Zd-z]:" + _SEP + "Steam" + _SEP + r"steamapps[^\s'\"`<>|]*)",
    re.IGNORECASE,
)
_CONDA_PATH_RE = re.compile(
    r"(?:[A-Za-z]:" + _SEP + r"|/(?:opt|usr|home|Users)/)[A-Za-z0-9._\\/-]*(?:anaconda3?|miniconda3?|miniforge3?|mambaforge)(?:\\{1,2}|/|\b)",
    re.IGNORECASE,
)
_PYTHON_USER_INSTALL_RE = re.compile(
    r"(?:[A-Za-z]:" + _SEP + r"Python\d{2,3}" + _SEP + r"|[A-Za-z]:" + _SEP + "Users" + _SEP + _USER_SEG + _SEP + r"AppData" + _SEP + r"Local" + _SEP + r"Programs" + _SEP + r"Python)",
    re.IGNORECASE,
)
_STEAM64_RE = re.compile(r"\b7656119" + r"\d{10}\b")
_PRIVATE_KEY_RE = re.compile(r"-----BEGIN " + r"(?:RSA |EC |DSA |OPENSSH )?PRIVATE KEY-----")
_GH_PAT_RE = re.compile(r"\bgh[pousr]_" + r"[A-Za-z0-9]{36}\b")
_OPENAI_KEY_RE = re.compile(r"\bsk-" + r"(?:proj-)?[A-Za-z0-9_-]{32,}\b")


@dataclass
class Violation:
    rule: str
    path: str
    line: int | None
    message: str
    severity: str = "error"


def _is_placeholder_user(token: str) -> bool:
    cleaned = token.strip().rstrip(".,;:)]}")
    if not cleaned:
        return True
    if cleaned.startswith("<") and ">" in cleaned:
        return True
    if cleaned.startswith(("{", "$", "%")):
        return True
    lower = cleaned.strip("<>").lower()
    if lower in _ALLOWED_PLACEHOLDER_USERS:
        return True
    if lower.startswith(("example", "your-", "your_", "placeholder")):
        return True
    return False


def _is_binary_bytes(sample: bytes) -> bool:
    return b"\x00" in sample


def collect_files(repo_root: Path) -> tuple[list[Path], str]:
    """Collect git-tracked files via `git ls-files`, or fall back to a repo walk."""
    if (repo_root / ".git").exists():
        try:
            proc = subprocess.run(
                ["git", "ls-files", "-z"],
                cwd=str(repo_root),
                capture_output=True,
                timeout=15,
                check=False,
            )
            if proc.returncode == 0:
                paths: list[Path] = []
                for raw in proc.stdout.split(b"\x00"):
                    if not raw:
                        continue
                    rel = raw.decode("utf-8", errors="replace")
                    full = repo_root / rel
                    if full.is_file():
                        paths.append(full)
                return sorted(paths), "git ls-files"
        except (OSError, subprocess.SubprocessError):
            pass

    paths = []
    for root, dirs, files in os.walk(repo_root):
        dirs[:] = [
            d
            for d in sorted(dirs)
            if d not in _WALK_SKIP_DIRS and not d.endswith(".egg-info")
        ]
        for fname in sorted(files):
            paths.append(Path(root) / fname)
    return paths, "directory walk (no .git)"


def check_forbidden_path(rel_posix: str) -> list[Violation]:
    violations: list[Violation] = []
    parts = rel_posix.split("/")
    lower_parts = [p.lower() for p in parts]
    filename = parts[-1]
    lower_name = filename.lower()

    for seg in lower_parts[:-1]:
        if seg in _FORBIDDEN_DIR_SEGMENTS or seg.endswith(".egg-info"):
            violations.append(
                Violation(
                    rule="forbidden_artifact_dir",
                    path=rel_posix,
                    line=None,
                    message=f"Tracked file inside forbidden artifact directory '{seg}/'.",
                )
            )
            break

    suffix = Path(filename).suffix.lower()
    if suffix in _FORBIDDEN_EXTENSIONS:
        violations.append(
            Violation(
                rule="forbidden_artifact_ext",
                path=rel_posix,
                line=None,
                message=f"Tracked file has forbidden extension '{suffix}'.",
            )
        )

    if lower_name.startswith("settings.save") or ".bak" in lower_name:
        violations.append(
            Violation(
                rule="forbidden_save_or_backup",
                path=rel_posix,
                line=None,
                message=f"Tracked save/backup file '{filename}' must not be committed.",
            )
        )

    return violations


def scan_file_content(full_path: Path, rel_posix: str) -> list[Violation]:
    try:
        raw = full_path.read_bytes()
    except OSError as exc:
        return [
            Violation(
                rule="io_error",
                path=rel_posix,
                line=None,
                message=f"Could not read file: {exc}",
            )
        ]

    if _is_binary_bytes(raw[:4096]):
        return []

    text = raw.decode("utf-8", errors="replace")
    violations: list[Violation] = []

    for lineno, line in enumerate(text.splitlines(), start=1):
        # 1. OS user home paths
        for label, rx in (
            ("windows_user_path", _WIN_HOME_RE),
            ("linux_home_path", _LINUX_HOME_RE),
            ("macos_user_path", _MAC_HOME_RE),
        ):
            for match in rx.finditer(line):
                user_token = match.group(1)
                if not _is_placeholder_user(user_token):
                    violations.append(
                        Violation(
                            rule=label,
                            path=rel_posix,
                            line=lineno,
                            message=f"Hardcoded OS user home path detected: '{match.group(0)}'",
                        )
                    )

        # 2. Local workspace paths
        for match in _WORKSPACE_PATH_RE.finditer(line):
            violations.append(
                Violation(
                    rule="local_workspace_path",
                    path=rel_posix,
                    line=lineno,
                    message=f"Hardcoded local workspace path detected: '{match.group(0)}'",
                )
            )

        # 2b. Hardcoded non-workspace Steam drive paths (allow multi-drive MSBuild Exists() probes in Sts2McpBridge.csproj)
        if not (rel_posix == "bridge/Sts2McpBridge.csproj" and "Condition=" in line and "Exists(" in line):
            for match in _STEAM_DRIVE_PATH_RE.finditer(line):
                violations.append(
                    Violation(
                        rule="hardcoded_steam_path",
                        path=rel_posix,
                        line=lineno,
                        message=f"Hardcoded Steam library drive path detected: '{match.group(0)}'",
                    )
                )

        # 3. Conda / Python user-install paths
        for match in _CONDA_PATH_RE.finditer(line):
            violations.append(
                Violation(
                    rule="local_conda_path",
                    path=rel_posix,
                    line=lineno,
                    message=f"Hardcoded Conda installation path detected: '{match.group(0)}'",
                )
            )

        for match in _PYTHON_USER_INSTALL_RE.finditer(line):
            matched_str = match.group(0)
            win_u = _WIN_HOME_RE.search(matched_str)
            if win_u and _is_placeholder_user(win_u.group(1)):
                continue
            violations.append(
                Violation(
                    rule="local_python_path",
                    path=rel_posix,
                    line=lineno,
                    message=f"Hardcoded local Python path detected: '{matched_str}'",
                )
            )

        # 4. 17-digit Steam64 IDs
        for match in _STEAM64_RE.finditer(line):
            violations.append(
                Violation(
                    rule="steam64_id",
                    path=rel_posix,
                    line=lineno,
                    message=f"17-digit Steam64 ID detected: '{match.group(0)}'",
                )
            )

        # 5. Accidental secrets / keys
        if _PRIVATE_KEY_RE.search(line):
            violations.append(
                Violation(
                    rule="private_key",
                    path=rel_posix,
                    line=lineno,
                    message="Private key block header detected.",
                )
            )
        if _GH_PAT_RE.search(line):
            violations.append(
                Violation(
                    rule="github_token",
                    path=rel_posix,
                    line=lineno,
                    message="Potential GitHub personal access token detected.",
                )
            )
        for match in _OPENAI_KEY_RE.finditer(line):
            tok = match.group(0).lower()
            if not any(p in tok for p in ("xxxx", "placeholder", "example", "your_key", "dummy", "test")):
                violations.append(
                    Violation(
                        rule="api_key",
                        path=rel_posix,
                        line=lineno,
                        message="Potential API secret key detected.",
                    )
                )

    return violations


def _extract_regex(path: Path, pattern: str) -> str | None:
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8", errors="replace")
    match = re.search(pattern, text, re.MULTILINE)
    return match.group(1).strip() if match else None


def check_version_sync(repo_root: Path) -> tuple[dict[str, Any], list[Violation]]:
    """Verify synchronized package & protocol versions across all 7 canonical files."""
    violations: list[Violation] = []

    bridge_csproj = repo_root / "bridge" / "Sts2McpBridge.csproj"
    bridge_json = repo_root / "bridge" / "Sts2McpBridge.json"
    bridge_config = repo_root / "bridge" / "BridgeConfig.cs"
    server_pyproject = repo_root / "server" / "pyproject.toml"
    server_init = repo_root / "server" / "src" / "sts2_mcp" / "__init__.py"
    inspector_csproj = repo_root / "tools" / "Sts2Inspector" / "Sts2Inspector.csproj"
    protocol_md = repo_root / "docs" / "protocol.md"

    json_ver: str | None = None
    if bridge_json.is_file():
        try:
            manifest = json.loads(bridge_json.read_text(encoding="utf-8"))
            raw_v = manifest.get("version")
            json_ver = str(raw_v).strip() if raw_v is not None else None
        except (OSError, json.JSONDecodeError) as exc:
            violations.append(
                Violation(
                    rule="version_parse_error",
                    path="bridge/Sts2McpBridge.json",
                    line=None,
                    message=f"Failed to parse JSON: {exc}",
                )
            )

    component_versions: dict[str, str | None] = {
        "bridge/Sts2McpBridge.csproj": _extract_regex(bridge_csproj, r"<Version>([^<]+)</Version>"),
        "bridge/Sts2McpBridge.json": json_ver,
        "bridge/BridgeConfig.cs (BridgeVersion)": _extract_regex(
            bridge_config, r'BridgeVersion\s*=\s*"([^"]+)"'
        ),
        "server/pyproject.toml": _extract_regex(server_pyproject, r'^\s*version\s*=\s*"([^"]+)"'),
        "server/src/sts2_mcp/__init__.py (__version__)": _extract_regex(
            server_init, r'^\s*__version__\s*=\s*"([^"]+)"'
        ),
        "tools/Sts2Inspector/Sts2Inspector.csproj": _extract_regex(
            inspector_csproj, r"<Version>([^<]+)</Version>"
        ),
    }

    protocol_versions: dict[str, str | None] = {
        "bridge/BridgeConfig.cs (ProtocolVersion)": _extract_regex(
            bridge_config, r'ProtocolVersion\s*=\s*"([^"]+)"'
        ),
        "server/src/sts2_mcp/__init__.py (__protocol_version__)": _extract_regex(
            server_init, r'^\s*__protocol_version__\s*=\s*"([^"]+)"'
        ),
        "docs/protocol.md (Protocol Version:)": _extract_regex(
            protocol_md, r"Protocol Version:\*{0,2}\s*`?([0-9]+\.[0-9]+(?:\.[0-9]+)?)`?"
        ),
    }

    for label, val in component_versions.items():
        if not val:
            violations.append(
                Violation(
                    rule="version_missing",
                    path=label.split(" ")[0],
                    line=None,
                    message=f"Could not extract component version from {label}.",
                )
            )

    unique_comp = {v for v in component_versions.values() if v}
    if len(unique_comp) > 1:
        summary = ", ".join(f"{k}={v}" for k, v in component_versions.items())
        violations.append(
            Violation(
                rule="version_mismatch",
                path="version_sync",
                line=None,
                message=f"Component versions are out of sync: {summary}",
            )
        )

    for label, val in protocol_versions.items():
        if not val:
            violations.append(
                Violation(
                    rule="protocol_version_missing",
                    path=label.split(" ")[0],
                    line=None,
                    message=f"Could not extract protocol version from {label}.",
                )
            )

    unique_proto = {v for v in protocol_versions.values() if v}
    if len(unique_proto) > 1:
        summary = ", ".join(f"{k}={v}" for k, v in protocol_versions.items())
        violations.append(
            Violation(
                rule="protocol_version_mismatch",
                path="protocol_sync",
                line=None,
                message=f"Protocol versions are out of sync: {summary}",
            )
        )

    info = {
        "component_versions": component_versions,
        "protocol_versions": protocol_versions,
        "component_version_synced": len(unique_comp) == 1 and all(component_versions.values()),
        "protocol_version_synced": len(unique_proto) == 1 and all(protocol_versions.values()),
        "resolved_version": next(iter(unique_comp), None) if len(unique_comp) == 1 else None,
        "resolved_protocol_version": next(iter(unique_proto), None) if len(unique_proto) == 1 else None,
    }
    return info, violations


def run_checks(
    repo_root: Path,
    *,
    strict: bool = True,
    skip_version_check: bool = False,
) -> dict[str, Any]:
    files, source_mode = collect_files(repo_root)
    violations: list[Violation] = []

    for full_path in files:
        try:
            rel_posix = full_path.relative_to(repo_root).as_posix()
        except ValueError:
            rel_posix = full_path.as_posix()
        violations.extend(check_forbidden_path(rel_posix))
        violations.extend(scan_file_content(full_path, rel_posix))

    version_info: dict[str, Any] | None = None
    if not skip_version_check:
        version_info, ver_violations = check_version_sync(repo_root)
        violations.extend(ver_violations)

    error_count = sum(1 for v in violations if v.severity == "error")
    passed = (len(violations) == 0) if strict else (error_count == 0)

    return {
        "ok": passed,
        "strict": strict,
        "repo_root": str(repo_root),
        "scan_source": source_mode,
        "files_scanned": len(files),
        "version_check_skipped": skip_version_check,
        "versions": version_info,
        "violation_count": len(violations),
        "violations": [asdict(v) for v in violations],
    }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Verify STS2 MCP public-repo sanitization rules (AGENTS.md) and version synchronization."
    )
    parser.add_argument(
        "--repo-root",
        default=str(REPO_ROOT),
        help="Repository root directory (default: auto-detected from script location).",
    )
    parser.add_argument(
        "--strict",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Fail on any sanitization or version-sync violation (default: --strict).",
    )
    parser.add_argument(
        "--skip-version-check",
        action="store_true",
        help="Skip cross-component version synchronization check.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Print machine-readable JSON output.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    report = run_checks(
        Path(args.repo_root).resolve(),
        strict=args.strict,
        skip_version_check=args.skip_version_check,
    )

    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        status = "PASS" if report["ok"] else "FAIL"
        ver_str = ""
        if report["versions"]:
            rv = report["versions"].get("resolved_version") or "MISMATCH"
            rp = report["versions"].get("resolved_protocol_version") or "MISMATCH"
            ver_str = f" | version={rv} protocol={rp}"
        print(
            f"[sanitization] {status} | scanned={report['files_scanned']} files "
            f"({report['scan_source']}){ver_str} | violations={report['violation_count']}"
        )
        for v in report["violations"]:
            loc = f"{v['path']}:{v['line']}" if v.get("line") else v["path"]
            print(f"  - [{v['rule']}] {loc}: {v['message']}")

    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
