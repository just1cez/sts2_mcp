r"""Local release artifact packager for STS2 MCP.

Builds (unless `--no-build`) and packages distributable ZIP archives into `dist/release/`:
- `Sts2McpBridge-v<ver>.zip`  (`Sts2McpBridge.dll`, `Sts2McpBridge.json`, `README.txt`)
- `Sts2Inspector-v<ver>-net9.zip` (`tools/Sts2Inspector/bin/Release/net9.0/*`, excluding `.pdb` unless `--include-pdb`)
- `SHA256SUMS.txt` covering all packaged archives in the output directory.

Why local packaging?
`Sts2McpBridge.dll` links against proprietary `sts2.dll`, `GodotSharp.dll`, and `0Harmony.dll`
from a local Slay the Spire 2 installation, so GitHub Actions cannot compile it in CI.
Maintainers run this script locally and attach `Sts2McpBridge-v<ver>.zip` to GitHub Releases.

Usage (from repository root):
    python scripts/package_release.py
    python scripts/package_release.py --no-build --include-pdb
    python scripts/package_release.py --skip-bridge --output-dir dist/release
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT_DIR = REPO_ROOT / "dist" / "release"


def detect_repo_version(repo_root: Path) -> str:
    """Detect package version from bridge manifest or server pyproject.toml."""
    manifest = repo_root / "bridge" / "Sts2McpBridge.json"
    if manifest.is_file():
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
            ver = str(data.get("version") or "").strip()
            if ver:
                return ver
        except (OSError, json.JSONDecodeError):
            pass

    pyproject = repo_root / "server" / "pyproject.toml"
    if pyproject.is_file():
        m = re.search(r'^\s*version\s*=\s*"([^"]+)"', pyproject.read_text(encoding="utf-8"), re.MULTILINE)
        if m:
            return m.group(1).strip()

    raise RuntimeError("Could not auto-detect version from bridge/Sts2McpBridge.json or server/pyproject.toml.")


def detect_protocol_version(repo_root: Path) -> str:
    init_py = repo_root / "server" / "src" / "sts2_mcp" / "__init__.py"
    if init_py.is_file():
        m = re.search(r'__protocol_version__\s*=\s*"([^"]+)"', init_py.read_text(encoding="utf-8"))
        if m:
            return m.group(1).strip()
    return "1.3"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def run_dotnet_build(
    project: Path,
    *,
    configuration: str = "Release",
    extra_props: dict[str, str] | None = None,
) -> None:
    cmd = ["dotnet", "build", str(project), "-c", configuration]
    for k, v in (extra_props or {}).items():
        cmd.append(f"-p:{k}={v}")
    print(f"[build] {' '.join(cmd)}", flush=True)
    proc = subprocess.run(cmd, cwd=str(REPO_ROOT), check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"dotnet build failed for {project.name} (exit code {proc.returncode}).")


def build_bridge_readme(version: str, protocol_version: str) -> str:
    return (
        f"Sts2McpBridge v{version} (HTTP Protocol v{protocol_version})\n"
        "====================================================\n\n"
        "Installation\n"
        "------------\n"
        "1. Extract this archive into:\n"
        "     <STS2_GAME_DIR>/mods/\n"
        "   The archive already contains a top-level `Sts2McpBridge/` folder so\n"
        "   `Sts2McpBridge.dll` and `Sts2McpBridge.json` land side-by-side inside\n"
        "   `<STS2_GAME_DIR>/mods/Sts2McpBridge/`.\n\n"
        "2. Enable mods in Slay the Spire 2 (or run `sts2-mcp setup` / `sts2-mcp doctor`).\n\n"
        "3. Launch Slay the Spire 2. The bridge binds strictly to localhost loopback\n"
        "   (default: http://127.0.0.1:15526, configurable via STS2_MCP_PORT).\n\n"
        "Safety Notes\n"
        "------------\n"
        "- The HTTP bridge only listens on loopback addresses and rejects cross-origin requests.\n"
        "- Automated runs default to `should_save: false` and isolated snapshots so player\n"
        "  save slots are not overwritten.\n"
    )


def package_bridge(
    repo_root: Path,
    output_dir: Path,
    *,
    version: str,
    protocol_version: str,
    include_pdb: bool,
) -> Path:
    release_dir = repo_root / "bridge" / "bin" / "Release"
    dll_path = release_dir / "Sts2McpBridge.dll"
    pdb_path = release_dir / "Sts2McpBridge.pdb"
    manifest_path = repo_root / "bridge" / "Sts2McpBridge.json"

    if not dll_path.is_file():
        raise FileNotFoundError(
            f"Missing built bridge DLL: {dll_path}. Run without --no-build (with STS2_GAME_DIR set)."
        )
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Missing bridge manifest: {manifest_path}")

    zip_path = output_dir / f"Sts2McpBridge-v{version}.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        zf.write(dll_path, "Sts2McpBridge/Sts2McpBridge.dll")
        zf.write(manifest_path, "Sts2McpBridge/Sts2McpBridge.json")
        if include_pdb and pdb_path.is_file():
            zf.write(pdb_path, "Sts2McpBridge/Sts2McpBridge.pdb")
        zf.writestr("Sts2McpBridge/README.txt", build_bridge_readme(version, protocol_version))

    return zip_path


def package_inspector(
    repo_root: Path,
    output_dir: Path,
    *,
    version: str,
    include_pdb: bool,
) -> Path:
    bin_dir = repo_root / "tools" / "Sts2Inspector" / "bin" / "Release" / "net9.0"
    if not bin_dir.is_dir():
        raise FileNotFoundError(
            f"Missing Sts2Inspector Release output directory: {bin_dir}. Run without --no-build."
        )

    files = sorted(p for p in bin_dir.rglob("*") if p.is_file())
    if not include_pdb:
        files = [p for p in files if p.suffix.lower() != ".pdb"]
    if not files:
        raise FileNotFoundError(f"No build artifacts found under {bin_dir}.")

    zip_path = output_dir / f"Sts2Inspector-v{version}-net9.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for fpath in files:
            rel = fpath.relative_to(bin_dir).as_posix()
            zf.write(fpath, f"Sts2Inspector/{rel}")

    return zip_path


def _matches_release_version(name: str, version: str) -> bool:
    """Return True if an archive filename belongs strictly to the specified release version."""
    v = re.escape(version.lstrip("v").strip())
    return bool(
        re.fullmatch(rf"Sts2McpBridge-v{v}\.zip", name)
        or re.fullmatch(
            rf"Sts2Inspector-v{v}-(?:net\d+|win-x64|win-arm64|linux-x64|osx-x64|osx-arm64)\.zip",
            name,
        )
        or re.fullmatch(rf"sts2[_-]mcp-{v}(?:\.tar\.gz|-[^.]+\.whl)", name)
    )


def write_sha256sums(
    output_dir: Path,
    artifact_paths: list[Path],
    *,
    version: str | None = None,
) -> Path:
    """Write SHA256SUMS.txt covering only the current release version's archives in output_dir."""
    norm_ver = version.lstrip("v").strip() if version else None
    discovered = [
        p
        for p in output_dir.iterdir()
        if p.is_file()
        and p.name != "SHA256SUMS.txt"
        and (
            p.name.endswith(".zip")
            or p.name.endswith(".whl")
            or p.name.endswith(".tar.gz")
        )
        and (norm_ver is None or _matches_release_version(p.name, norm_ver))
    ]
    all_archives = sorted(
        {
            *(p.resolve() for p in artifact_paths if p.is_file()),
            *(p.resolve() for p in discovered),
        },
        key=lambda p: p.name,
    )
    lines = [f"{sha256_file(p)}  {p.name}" for p in all_archives]
    sums_path = output_dir / "SHA256SUMS.txt"
    sums_path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8", newline="\n")
    return sums_path


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Build and package local STS2 MCP release ZIP archives and SHA256SUMS.txt."
    )
    parser.add_argument(
        "--output-dir",
        default=str(DEFAULT_OUTPUT_DIR),
        help="Destination directory for release archives (default: dist/release).",
    )
    parser.add_argument(
        "--version",
        default=None,
        help="Override release version string without leading 'v' (default: auto-detected).",
    )
    parser.add_argument(
        "--no-build",
        action="store_true",
        help="Skip running `dotnet build` and package existing Release build outputs.",
    )
    parser.add_argument(
        "--include-pdb",
        action="store_true",
        help="Include .pdb debug symbol files inside packaged archives.",
    )
    parser.add_argument(
        "--skip-bridge",
        action="store_true",
        help="Skip building/packaging Sts2McpBridge (useful in CI without sts2.dll).",
    )
    parser.add_argument(
        "--skip-inspector",
        action="store_true",
        help="Skip building/packaging Sts2Inspector.",
    )
    parser.add_argument(
        "--game-dir",
        default=None,
        help="Optional Slay the Spire 2 game directory passed as -p:Sts2GameDir=... when building bridge.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    output_dir = Path(args.output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    try:
        version = (args.version or detect_repo_version(REPO_ROOT)).lstrip("v").strip()
        protocol_version = detect_protocol_version(REPO_ROOT)

        if not args.no_build:
            if not args.skip_bridge:
                props = {"Sts2GameDir": args.game_dir} if args.game_dir else None
                run_dotnet_build(REPO_ROOT / "bridge" / "Sts2McpBridge.csproj", extra_props=props)
            if not args.skip_inspector:
                run_dotnet_build(REPO_ROOT / "tools" / "Sts2Inspector" / "Sts2Inspector.csproj")

        produced: list[Path] = []
        if not args.skip_bridge:
            produced.append(
                package_bridge(
                    REPO_ROOT,
                    output_dir,
                    version=version,
                    protocol_version=protocol_version,
                    include_pdb=args.include_pdb,
                )
            )
        if not args.skip_inspector:
            produced.append(
                package_inspector(
                    REPO_ROOT,
                    output_dir,
                    version=version,
                    include_pdb=args.include_pdb,
                )
            )

        if not produced:
            print("[package] Nothing selected to package.", file=sys.stderr)
            return 1

        sums_path = write_sha256sums(output_dir, produced, version=version)

        print(f"\n[package] Release v{version} artifacts written to: {output_dir}")
        for artifact in produced:
            size_kb = artifact.stat().st_size / 1024.0
            print(f"  - {artifact.name:36s} {size_kb:8.1f} KB  sha256={sha256_file(artifact)[:16]}...")
        print(f"  - {sums_path.name}")
        return 0
    except Exception as exc:
        print(f"[package] ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
