r"""Steam Workshop packager & Mega Crit compliance auditor for `Sts2McpBridge`.

Stages ONLY `Sts2McpBridge.dll` and `Sts2McpBridge.json` into a clean workspace layout
compatible with `megacrit/sts2-mod-uploader`:
    dist/workshop/Sts2McpBridge/
      workshop.json
      preview.jpg             (optional, when --preview is provided)
      content/
        Sts2McpBridge.dll
        Sts2McpBridge.json

Before exiting 0, runs an automated Mega Crit Workshop Compliance Audit checking:
1. Strict file allowlist in `content/` (ONLY `.dll` and `.json`; zero `.exe`, `.pdb`,
   `.py`, `.ps1`, `.bat`, `.so`, `.dylib`, or unexpected files).
2. Valid manifest JSON (`id`, `name`, `author`, `version`, `min_game_version`,
   `has_pck == false`, `has_dll == true`, `affects_gameplay == false`).
3. Binary metadata scan on `Sts2McpBridge.dll` (via `Sts2Inspector refs` when built plus
   direct PE/.NET binary metadata scan) asserting ZERO `System.Diagnostics.Process`,
   `DllImportAttribute`, or `NativeLibrary` references.

Usage (from repository root):
    python scripts/package_workshop.py
    python scripts/package_workshop.py --dry-run --skip-build --json
    python scripts/package_workshop.py --preview path/to/thumbnail.png --output-dir dist/workshop
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT_DIR = REPO_ROOT / "dist" / "workshop"

_ALLOWED_CONTENT_EXTS = frozenset({".dll", ".json"})
_FORBIDDEN_CONTENT_EXTS = frozenset(
    {".exe", ".pdb", ".py", ".ps1", ".bat", ".cmd", ".sh", ".so", ".dylib", ".zip", ".pck"}
)
_REQUIRED_MANIFEST_STR_FIELDS = ("id", "name", "author", "version", "min_game_version")
_FORBIDDEN_API_SYMBOLS = (
    "System.Diagnostics.Process",
    "DllImportAttribute",
    "NativeLibrary",
)
_MAX_PREVIEW_BYTES = 1024 * 1024  # Steam Workshop 1 MB preview image limit
_VISIBILITY_MAP = {"public": 0, "friendsonly": 1, "friends_only": 1, "private": 2}


@dataclass
class AuditFinding:
    rule: str
    passed: bool
    message: str
    details: dict[str, Any] | None = None


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def run_bridge_build(repo_root: Path, *, game_dir: str | None = None) -> None:
    project = repo_root / "bridge" / "Sts2McpBridge.csproj"
    cmd = ["dotnet", "build", str(project), "-c", "Release"]
    if game_dir:
        cmd.append(f"-p:Sts2GameDir={game_dir}")
    proc = subprocess.run(cmd, cwd=str(repo_root), capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"dotnet build failed for Sts2McpBridge.csproj (exit {proc.returncode}):\n{detail}")


def resolve_inspector_cmd(repo_root: Path) -> list[str] | None:
    bin_dir = repo_root / "tools" / "Sts2Inspector" / "bin" / "Release" / "net9.0"
    exe_path = bin_dir / "Sts2Inspector.exe"
    dll_path = bin_dir / "Sts2Inspector.dll"
    if exe_path.is_file():
        return [str(exe_path)]
    if dll_path.is_file():
        return ["dotnet", str(dll_path)]
    return None


def audit_content_allowlist(content_files: list[Path]) -> AuditFinding:
    names = sorted(p.name for p in content_files)
    disallowed: list[str] = []
    forbidden_hits: list[str] = []

    for p in content_files:
        ext = p.suffix.lower()
        if ext in _FORBIDDEN_CONTENT_EXTS:
            forbidden_hits.append(p.name)
        if ext not in _ALLOWED_CONTENT_EXTS:
            disallowed.append(p.name)

    missing_required = [
        req for req in ("Sts2McpBridge.dll", "Sts2McpBridge.json") if req not in names
    ]
    unexpected_files = [
        n for n in names if n not in ("Sts2McpBridge.dll", "Sts2McpBridge.json")
    ]

    ok = not disallowed and not forbidden_hits and not missing_required and not unexpected_files
    if ok:
        msg = f"Content allowlist verified: {', '.join(names)}"
    else:
        parts = []
        if forbidden_hits:
            parts.append(f"forbidden files: {forbidden_hits}")
        if disallowed:
            parts.append(f"disallowed extensions: {disallowed}")
        if missing_required:
            parts.append(f"missing required files: {missing_required}")
        if unexpected_files:
            parts.append(f"unexpected files: {unexpected_files}")
        msg = "Content allowlist violation: " + "; ".join(parts)

    return AuditFinding(
        rule="content_file_allowlist",
        passed=ok,
        message=msg,
        details={
            "files": names,
            "forbidden": forbidden_hits,
            "disallowed": disallowed,
            "missing_required": missing_required,
            "unexpected": unexpected_files,
        },
    )


def audit_manifest_json(manifest_path: Path) -> tuple[AuditFinding, dict[str, Any]]:
    if not manifest_path.is_file():
        return (
            AuditFinding(
                rule="manifest_json_valid",
                passed=False,
                message=f"Manifest file not found: {manifest_path}",
            ),
            {},
        )

    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return (
            AuditFinding(
                rule="manifest_json_valid",
                passed=False,
                message=f"Failed to parse manifest JSON: {exc}",
            ),
            {},
        )

    if not isinstance(data, dict):
        return (
            AuditFinding(
                rule="manifest_json_valid",
                passed=False,
                message="Manifest JSON root must be an object.",
            ),
            {},
        )

    errors: list[str] = []
    for key in _REQUIRED_MANIFEST_STR_FIELDS:
        val = data.get(key)
        if not isinstance(val, str) or not val.strip():
            errors.append(f"'{key}' must be a non-empty string")

    if data.get("has_pck") is not False:
        errors.append(f"'has_pck' must be false (got {data.get('has_pck')!r})")
    if data.get("has_dll") is not True:
        errors.append(f"'has_dll' must be true (got {data.get('has_dll')!r})")
    if data.get("affects_gameplay") is not False:
        errors.append(f"'affects_gameplay' must be false (got {data.get('affects_gameplay')!r})")

    ok = len(errors) == 0
    msg = (
        f"Manifest valid (id={data.get('id')}, version={data.get('version')}, "
        f"min_game_version={data.get('min_game_version')}, has_dll=true, has_pck=false, affects_gameplay=false)"
        if ok
        else "Manifest validation failed: " + "; ".join(errors)
    )
    return (
        AuditFinding(
            rule="manifest_json_valid",
            passed=ok,
            message=msg,
            details={"errors": errors, "manifest": data},
        ),
        data,
    )


def _scan_dll_binary_strings(dll_path: Path) -> dict[str, list[str]]:
    """Direct PE/.NET binary metadata scan for forbidden API symbols (UTF-8 & UTF-16LE)."""
    raw = dll_path.read_bytes()
    hits: dict[str, list[str]] = {}
    for sym in _FORBIDDEN_API_SYMBOLS:
        found: list[str] = []
        utf8_bytes = sym.encode("utf-8")
        utf16_bytes = sym.encode("utf-16le")
        if utf8_bytes in raw:
            found.append("pe_utf8_metadata")
        if utf16_bytes in raw:
            found.append("pe_utf16_userstring")
        if found:
            hits[sym] = found
    return hits


def _scan_dll_with_inspector(repo_root: Path, dll_path: Path) -> tuple[bool, dict[str, list[str]], str | None]:
    """Run Sts2Inspector refs against the DLL when built; returns (ran, symbol_hits, error_msg)."""
    base_cmd = resolve_inspector_cmd(repo_root)
    if base_cmd is None:
        return False, {}, None

    query = ",".join(_FORBIDDEN_API_SYMBOLS)
    cmd = [*base_cmd, "--dll", str(dll_path), "refs", query]
    try:
        proc = subprocess.run(cmd, cwd=str(repo_root), capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, {}, f"Sts2Inspector invocation failed: {exc}"

    if proc.returncode != 0:
        return False, {}, f"Sts2Inspector exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()}"

    hits: dict[str, list[str]] = {}
    current_sym: str | None = None
    for line in proc.stdout.splitlines():
        stripped = line.strip()
        m = re.match(r"^=== Refs:\s*(.+?)\s*===$", stripped)
        if m:
            current_sym = m.group(1)
            continue
        if not stripped or stripped.startswith("---"):
            continue
        if "->" in stripped and current_sym:
            hits.setdefault(current_sym, []).append(stripped)
    return True, hits, None


def audit_binary_metadata(repo_root: Path, dll_path: Path) -> AuditFinding:
    if not dll_path.is_file():
        return AuditFinding(
            rule="binary_forbidden_apis",
            passed=False,
            message=f"Bridge DLL not found for binary scan: {dll_path}",
        )

    binary_hits = _scan_dll_binary_strings(dll_path)
    inspector_ran, inspector_hits, inspector_err = _scan_dll_with_inspector(repo_root, dll_path)

    combined: dict[str, dict[str, Any]] = {}
    for sym in _FORBIDDEN_API_SYMBOLS:
        b_h = binary_hits.get(sym, [])
        i_h = inspector_hits.get(sym, [])
        if b_h or i_h:
            combined[sym] = {"binary_matches": b_h, "inspector_il_refs": i_h}

    ok = len(combined) == 0
    if ok:
        method = "Sts2Inspector IL refs + PE metadata scan" if inspector_ran else "PE metadata scan"
        msg = (
            f"Zero forbidden references ({', '.join(_FORBIDDEN_API_SYMBOLS)}) in "
            f"{dll_path.name} ({method})."
        )
    else:
        msg = (
            f"Forbidden Workshop API reference(s) detected in {dll_path.name}: "
            f"{', '.join(sorted(combined.keys()))}"
        )

    return AuditFinding(
        rule="binary_forbidden_apis",
        passed=ok,
        message=msg,
        details={
            "checked_symbols": list(_FORBIDDEN_API_SYMBOLS),
            "inspector_ran": inspector_ran,
            "inspector_note": inspector_err,
            "violations": combined,
        },
    )


def build_workshop_template(
    manifest: dict[str, Any],
    *,
    visibility: str = "Private",
    change_note: str = "",
    published_file_id: str = "",
    preview_filename: str = "",
) -> dict[str, Any]:
    vis_key = visibility.strip().lower()
    vis_num = _VISIBILITY_MAP.get(vis_key, 2)
    version = str(manifest.get("version") or "0.4.1").strip()
    author = str(manifest.get("author") or "just1cez").strip()
    title = str(manifest.get("name") or "STS2 MCP Bridge").strip()
    desc = str(
        manifest.get("description")
        or "Local loopback (127.0.0.1:15526) HTTP bridge mod for Model Context Protocol (MCP) testing and automation."
    ).strip()

    return {
        "publishedFileId": published_file_id.strip(),
        "title": title,
        "author": author,
        "description": desc,
        "visibility": vis_num,
        "tags": ["Tool", "Library"],
        "changeNote": change_note.strip() or f"Release v{version} (Protocol v1.3)",
        "contentFolder": "content",
        "previewFile": preview_filename,
    }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Stage a clean Steam Workshop workspace for Sts2McpBridge and run the "
            "Mega Crit Workshop Compliance Audit."
        )
    )
    parser.add_argument(
        "--output-dir",
        default=str(DEFAULT_OUTPUT_DIR),
        help="Destination base directory (default: dist/workshop; stages into <output-dir>/Sts2McpBridge/).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate compliance and print planned staging without writing files to --output-dir.",
    )
    parser.add_argument(
        "--skip-build",
        action="store_true",
        help="Skip running `dotnet build` and use existing bridge/bin/Release/Sts2McpBridge.dll.",
    )
    parser.add_argument(
        "--game-dir",
        default=None,
        help="Optional Slay the Spire 2 game directory passed as -p:Sts2GameDir=... during build.",
    )
    parser.add_argument(
        "--preview",
        default=None,
        help="Optional preview thumbnail image (<= 1 MB) placed in the Workshop workspace.",
    )
    parser.add_argument(
        "--visibility",
        choices=["Public", "FriendsOnly", "Private"],
        default="Private",
        help="Initial Steam Workshop visibility written to workshop.json (default: Private).",
    )
    parser.add_argument(
        "--change-note",
        default="",
        help="Optional Steam Workshop changeNote string.",
    )
    parser.add_argument(
        "--published-file-id",
        default="",
        help="Optional existing Steam Workshop publishedFileId for updating an existing item.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    output_base = Path(args.output_dir).resolve()
    workspace_dir = output_base / "Sts2McpBridge"
    content_dir = workspace_dir / "content"

    src_dll = REPO_ROOT / "bridge" / "bin" / "Release" / "Sts2McpBridge.dll"
    src_manifest = REPO_ROOT / "bridge" / "Sts2McpBridge.json"

    try:
        if not args.skip_build:
            run_bridge_build(REPO_ROOT, game_dir=args.game_dir)

        if not src_dll.is_file():
            raise FileNotFoundError(
                f"Built bridge DLL not found: {src_dll}. Run without --skip-build (with STS2_GAME_DIR set)."
            )
        if not src_manifest.is_file():
            raise FileNotFoundError(f"Bridge manifest not found: {src_manifest}")

        preview_src: Path | None = None
        preview_filename = ""
        if args.preview:
            preview_src = Path(args.preview).resolve()
            if not preview_src.is_file():
                raise FileNotFoundError(f"Preview image not found: {preview_src}")
            if preview_src.stat().st_size > _MAX_PREVIEW_BYTES:
                raise ValueError(
                    f"Preview image '{preview_src.name}' is {preview_src.stat().st_size} bytes "
                    f"(exceeds Steam Workshop 1 MB limit of {_MAX_PREVIEW_BYTES} bytes)."
                )
            preview_filename = preview_src.name

        # Stage cleanly unless --dry-run
        if args.dry_run:
            staged_files = [src_dll, src_manifest]
            audit_dll = src_dll
            audit_manifest = src_manifest
        else:
            if content_dir.exists():
                shutil.rmtree(content_dir)
            content_dir.mkdir(parents=True, exist_ok=True)
            dst_dll = content_dir / "Sts2McpBridge.dll"
            dst_manifest = content_dir / "Sts2McpBridge.json"
            shutil.copy2(src_dll, dst_dll)
            shutil.copy2(src_manifest, dst_manifest)
            staged_files = sorted(p for p in content_dir.rglob("*") if p.is_file())
            audit_dll = dst_dll
            audit_manifest = dst_manifest

        # Run Mega Crit Workshop Compliance Audit
        findings: list[AuditFinding] = []
        findings.append(audit_content_allowlist(staged_files))
        manifest_finding, manifest_data = audit_manifest_json(audit_manifest)
        findings.append(manifest_finding)
        findings.append(audit_binary_metadata(REPO_ROOT, audit_dll))

        workshop_cfg = build_workshop_template(
            manifest_data,
            visibility=args.visibility,
            change_note=args.change_note,
            published_file_id=args.published_file_id,
            preview_filename=preview_filename,
        )

        workshop_json_path = workspace_dir / "workshop.json"
        if not args.dry_run:
            workshop_json_path.write_text(
                json.dumps(workshop_cfg, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
                newline="\n",
            )
            if preview_src is not None and preview_filename:
                preview_dst = (workspace_dir / preview_filename).resolve()
                if preview_src != preview_dst:
                    shutil.copy2(preview_src, preview_dst)

        all_passed = all(f.passed for f in findings)
        report = {
            "ok": all_passed,
            "dry_run": bool(args.dry_run),
            "workspace_dir": str(workspace_dir),
            "content_dir": str(content_dir),
            "workshop_json": str(workshop_json_path),
            "staged_files": [
                {
                    "name": p.name,
                    "size_bytes": p.stat().st_size,
                    "sha256": sha256_file(p),
                }
                for p in staged_files
            ],
            "workshop_template": workshop_cfg,
            "audit": [asdict(f) for f in findings],
        }

        if args.as_json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            mode_tag = "DRY-RUN" if args.dry_run else "STAGED"
            status_tag = "PASS" if all_passed else "FAIL"
            print(f"[workshop] {status_tag} ({mode_tag}) | workspace={workspace_dir}")
            for f in findings:
                print(f"  - [{'PASS' if f.passed else 'FAIL'}] {f.rule}: {f.message}")
            if not args.dry_run and all_passed:
                print(f"  - workshop.json -> {workshop_json_path}")
                print("  - Upload with Mega Crit sts2-mod-uploader: ModUploader.exe upload -w <workspace_dir>")

        return 0 if all_passed else 1

    except Exception as exc:
        if args.as_json:
            print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, indent=2))
        else:
            print(f"[workshop] ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
