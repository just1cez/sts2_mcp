r"""Standalone CLI runner for declarative STS2 Mod & Card Scenario Suites.

Executes one or more JSON/YAML scenario suite files (or directories containing suites),
delegating assertion execution and Markdown rendering to `sts2_mcp.scenario_runner`.
Always operates with `should_save: false` save-slot isolation.

Usage (PowerShell, from repository root):
    .\server\.venv\Scripts\python.exe .\scripts\mod_scenario_runner.py `
        .\examples\scenarios\vanilla_ironclad_basics.json --timescale 4.0 --launch --stop-on-exit

    .\server\.venv\Scripts\python.exe .\scripts\mod_scenario_runner.py `
        .\examples\scenarios --tag combat --fail-fast --output-dir reports/scenarios
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import re
import shutil
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVER_SRC = REPO_ROOT / "server" / "src"
if str(SERVER_SRC) not in sys.path:
    sys.path.insert(0, str(SERVER_SRC))

from sts2_mcp.bridge_client import BridgeClient
from sts2_mcp.config import ServerConfig
from sts2_mcp.process_manager import ProcessManager, is_pid_running
from sts2_mcp.scenario_runner import (
    load_scenario_suite,
    render_scenario_markdown,
    run_scenario_suite,
)

DEFAULT_OUTPUT_DIR = REPO_ROOT / "reports" / "scenarios"
_SCENARIO_EXTENSIONS = frozenset({".json", ".yaml", ".yml"})


def log_cli(tag: str, msg: str, *, quiet: bool = False) -> None:
    if quiet:
        return
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] [{tag}] {msg}", flush=True)


def discover_scenario_files(inputs: list[str]) -> list[Path]:
    """Expand file and directory paths into a sorted, deduplicated list of scenario suite files."""
    discovered: list[Path] = []
    seen: set[Path] = set()

    for raw in inputs:
        p = Path(raw)
        if not p.exists():
            raise FileNotFoundError(f"Scenario path not found: {p}")
        if p.is_file():
            resolved = p.resolve()
            if resolved not in seen:
                seen.add(resolved)
                discovered.append(resolved)
        elif p.is_dir():
            matched = sorted(
                cand.resolve()
                for cand in p.rglob("*")
                if cand.is_file() and cand.suffix.lower() in _SCENARIO_EXTENSIONS
            )
            for cand in matched:
                if cand not in seen:
                    seen.add(cand)
                    discovered.append(cand)

    return discovered


def filter_suite_by_tags(suite: dict[str, Any], tags: list[str]) -> dict[str, Any]:
    """Return a copy of `suite` keeping only cases matching at least one requested tag."""
    if not tags:
        return copy.deepcopy(suite)

    wanted = {t.strip().lower() for t in tags if t.strip()}
    if not wanted:
        return copy.deepcopy(suite)

    filtered = copy.deepcopy(suite)
    kept = []
    for case in filtered.get("cases") or []:
        case_tags = {str(t).strip().lower() for t in (case.get("tags") or [])}
        if case_tags & wanted:
            kept.append(case)
    filtered["cases"] = kept
    return filtered


async def execute_suite_with_options(
    bridge: BridgeClient,
    suite: dict[str, Any],
    *,
    fail_fast: bool,
    quiet: bool,
    tag_filtered: bool = False,
) -> dict[str, Any]:
    """Run a loaded suite (optionally stopping after the first failing case when --fail-fast)."""
    cases = list(suite.get("cases") or [])
    if not cases:
        return {
            "ok": True,
            "passed": bool(tag_filtered),
            "suite_name": suite.get("suite_name") or "unnamed_suite",
            "character": suite.get("character"),
            "seed": suite.get("seed"),
            "ascension": suite.get("ascension", 0),
            "mod_id": suite.get("mod_id"),
            "total_cases": 0,
            "passed_cases": 0,
            "failed_cases": 0,
            "skipped_by_tag_filter": bool(tag_filtered),
            "elapsed_ms": 0,
            "cases": [],
        }

    def _on_progress(idx: int, total: int, message: str) -> None:
        log_cli("SUITE", message, quiet=quiet)

    if not fail_fast:
        return await run_scenario_suite(bridge, suite, progress_callback=_on_progress)

    # --fail-fast: run one case at a time and halt immediately on first failure
    t0 = time.monotonic()
    collected_cases: list[dict[str, Any]] = []
    stopped_early = False

    for idx, case in enumerate(cases, start=1):
        single_suite = copy.deepcopy(suite)
        single_suite["cases"] = [case]
        case_name = str(case.get("name") or f"case_{idx}")
        log_cli("SUITE", f"[{idx}/{len(cases)}] Running '{case_name}' (--fail-fast)...", quiet=quiet)
        sub_res = await run_scenario_suite(bridge, single_suite)
        sub_cases = sub_res.get("cases") or []
        collected_cases.extend(sub_cases)
        case_passed = bool(sub_res.get("passed"))
        log_cli("SUITE", f"[{idx}/{len(cases)}] {case_name}: {'PASS' if case_passed else 'FAIL'}", quiet=quiet)
        if not case_passed:
            stopped_early = True
            break

    passed_cases = sum(1 for c in collected_cases if c.get("passed"))
    failed_cases = len(collected_cases) - passed_cases
    return {
        "ok": True,
        "passed": failed_cases == 0 and len(collected_cases) > 0,
        "suite_name": suite.get("suite_name") or "unnamed_suite",
        "character": suite.get("character"),
        "seed": suite.get("seed"),
        "ascension": suite.get("ascension", 0),
        "mod_id": suite.get("mod_id"),
        "total_cases": len(collected_cases),
        "passed_cases": passed_cases,
        "failed_cases": failed_cases,
        "stopped_early": stopped_early,
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
        "cases": collected_cases,
    }


async def run_cli(args: argparse.Namespace) -> int:
    quiet = bool(args.as_json)
    cfg = ServerConfig(bridge_url=args.bridge_url or "")
    proc_mgr = ProcessManager(cfg)
    bridge = BridgeClient(cfg.bridge_url, timeout_s=max(cfg.http_timeout_s, 25.0))

    raw_tags: list[str] = []
    for item in args.tag or []:
        raw_tags.extend(part.strip() for part in item.split(",") if part.strip())

    launched_by_script = False
    launched_pid: int | None = None
    timescale_changed = False

    try:
        scenario_files = discover_scenario_files(args.scenarios)
        if not scenario_files:
            msg = f"No scenario (.json/.yaml/.yml) files found in: {args.scenarios}"
            if args.as_json:
                print(json.dumps({"ok": False, "passed": False, "error": msg}, indent=2))
            else:
                print(f"[ERROR] {msg}", file=sys.stderr)
            return 2

        loaded_suites: list[tuple[Path, dict[str, Any]]] = []
        for sf in scenario_files:
            suite = load_scenario_suite(sf)
            suite = filter_suite_by_tags(suite, raw_tags)
            if args.timescale is not None:
                suite["timescale"] = float(args.timescale)
            loaded_suites.append((sf, suite))

        # Connect or launch STS2
        health = await bridge.health(timeout_s=2.5)
        if not (health.get("ok") and (health.get("data") or {}).get("ready")):
            if not args.launch:
                msg = f"STS2 bridge not reachable at {cfg.bridge_url}. Pass --launch to start SlayTheSpire2.exe."
                if args.as_json:
                    print(json.dumps({"ok": False, "passed": False, "error": msg}, indent=2))
                else:
                    print(f"[ERROR] {msg}", file=sys.stderr)
                return 2

            settings_path = cfg.resolve_settings_path()
            if settings_path.is_file():
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                shutil.copy2(settings_path, settings_path.with_name(f"{settings_path.name}.scenario_bak.{stamp}"))
                proc_mgr.ensure_mod_enabled(mod_id="Sts2McpBridge", source="mods_directory", enabled=True, backup=False)

            log_cli("LAUNCH", f"Launching SlayTheSpire2.exe (renderer={args.renderer})...", quiet=quiet)
            launch_res = proc_mgr.launch(renderer=args.renderer, windowed=True, skip_intro=True, width=1280, height=720)
            if not launch_res.get("ok"):
                log_cli("ERROR", f"Launch failed: {launch_res}", quiet=False)
                return 2
            launched_by_script = not bool(launch_res.get("already_running"))
            launched_pid = int(launch_res["pid"]) if launch_res.get("pid") else None
            health = await bridge.wait_for_health(
                timeout_s=args.launch_timeout,
                require_ready=True,
                is_process_alive=(lambda: is_pid_running(launched_pid)) if launched_pid else None,
            )
            if not health.get("ok"):
                log_cli("ERROR", f"Bridge failed to become ready: {health.get('error')}", quiet=False)
                return 2

        hdata = health.get("data") or {}
        log_cli(
            "INIT",
            f"Connected PID={hdata.get('pid')} | version={hdata.get('game_version')} | suites={len(loaded_suites)}",
            quiet=quiet,
        )

        if args.timescale is not None and abs(args.timescale - 1.0) > 1e-3:
            ts_res = await bridge.debug_helper("set_timescale", params={"scale": float(args.timescale)})
            if ts_res.get("ok"):
                timescale_changed = True

        t_all = time.monotonic()
        suite_reports: list[dict[str, Any]] = []
        markdown_sections: list[str] = []

        for sf, suite in loaded_suites:
            log_cli("RUN", f"Suite '{suite.get('suite_name')}' ({sf.name}) | cases={len(suite.get('cases') or [])}", quiet=quiet)
            suite_ts = suite.get("timescale")
            if suite_ts is not None and abs(float(suite_ts) - 1.0) > 1e-3 and (suite.get("cases") or []):
                timescale_changed = True
            res = await execute_suite_with_options(
                bridge,
                suite,
                fail_fast=args.fail_fast,
                quiet=quiet,
                tag_filtered=bool(raw_tags),
            )
            res["source_file"] = str(sf)
            suite_reports.append(res)
            markdown_sections.append(render_scenario_markdown(res))
            if args.fail_fast and not res.get("passed"):
                break

        total_cases = sum(int(r.get("total_cases", 0)) for r in suite_reports)
        passed_cases = sum(int(r.get("passed_cases", 0)) for r in suite_reports)
        failed_cases = sum(int(r.get("failed_cases", 0)) for r in suite_reports)
        all_skipped_by_tag = (
            bool(suite_reports)
            and total_cases == 0
            and all(bool(r.get("skipped_by_tag_filter")) for r in suite_reports)
        )
        all_passed = (
            failed_cases == 0
            and (total_cases > 0 or all_skipped_by_tag)
            and all(bool(r.get("passed")) for r in suite_reports)
        )

        combined_report = {
            "ok": True,
            "passed": all_passed,
            "skipped_by_tag_filter": all_skipped_by_tag,
            "generated_utc": datetime.now(timezone.utc).isoformat(),
            "game_version": hdata.get("game_version"),
            "tag_filter": raw_tags,
            "fail_fast": bool(args.fail_fast),
            "suites_executed": len(suite_reports),
            "total_cases": total_cases,
            "passed_cases": passed_cases,
            "failed_cases": failed_cases,
            "elapsed_ms": int((time.monotonic() - t_all) * 1000),
            "suites": suite_reports,
        }

        out_dir = Path(args.output_dir).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        slug = re.sub(
            r"[^A-Za-z0-9_-]+",
            "_",
            str(suite_reports[0].get("suite_name") if len(suite_reports) == 1 else "scenarios"),
        ).lower()
        json_path = out_dir / f"{slug}_{stamp}.json"
        md_path = out_dir / f"{slug}_{stamp}.md"
        combined_md = "\n\n---\n\n".join(markdown_sections) + "\n"
        json_path.write_text(json.dumps(combined_report, ensure_ascii=False, indent=2), encoding="utf-8")
        md_path.write_text(combined_md, encoding="utf-8")

        if args.as_json:
            print(json.dumps(combined_report, ensure_ascii=False, indent=2))
        else:
            print("\n" + combined_md, flush=True)
            print(
                f"OVERALL: {'PASS' if all_passed else 'FAIL'} | "
                f"suites={len(suite_reports)} | cases={passed_cases}/{total_cases} passed | "
                f"reports: {json_path.name}, {md_path.name}",
                flush=True,
            )

        return 0 if all_passed else 1

    except Exception as exc:
        if args.as_json:
            print(json.dumps({"ok": False, "passed": False, "error": f"{type(exc).__name__}: {exc}"}, indent=2))
        else:
            print(f"[FAIL] {type(exc).__name__}: {exc}", file=sys.stderr)
            traceback.print_exc()
        return 1

    finally:
        try:
            if timescale_changed and not args.stop_on_exit:
                await bridge.debug_helper("set_timescale", params={"scale": 1.0})
        except Exception:
            pass
        try:
            if not args.stop_on_exit:
                st = await bridge.state(detail="summary")
                if st.get("ok") and (st.get("data") or {}).get("in_run"):
                    await bridge.act(action="abandon_run", wait_for_idle=True, timeout_ms=12000, return_state="none")
        except Exception:
            pass
        await bridge.aclose()
        if args.stop_on_exit:
            try:
                await proc_mgr.stop(pid=launched_pid if launched_by_script else None, timeout_s=10.0)
            except Exception:
                pass


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Execute declarative JSON/YAML STS2 Mod & Card scenario test suites."
    )
    parser.add_argument(
        "scenarios",
        nargs="+",
        help="One or more scenario suite .json/.yaml files or directories containing suites.",
    )
    parser.add_argument("--bridge-url", default=None, help="Override STS2 bridge URL.")
    parser.add_argument(
        "--timescale",
        type=float,
        default=None,
        help="Override engine timescale during scenario execution (e.g. 4.0).",
    )
    parser.add_argument("--launch", action="store_true", help="Auto-launch SlayTheSpire2.exe if bridge is unreachable.")
    parser.add_argument("--stop-on-exit", action="store_true", help="Stop SlayTheSpire2.exe when finished.")
    parser.add_argument(
        "--renderer",
        choices=["vulkan", "d3d12", "opengl3"],
        default="vulkan",
        help="Godot renderer when --launch is used (default: vulkan).",
    )
    parser.add_argument("--launch-timeout", type=float, default=90.0, help="Seconds to wait for bridge readiness.")
    parser.add_argument(
        "--output-dir",
        default=str(DEFAULT_OUTPUT_DIR),
        help="Directory for JSON and Markdown reports (default: reports/scenarios).",
    )
    parser.add_argument(
        "--tag",
        action="append",
        default=[],
        help="Filter cases by tag (repeatable or comma-separated, e.g. --tag combat --tag debuff).",
    )
    parser.add_argument(
        "--fail-fast",
        action="store_true",
        help="Stop executing remaining cases/suites immediately after the first failure.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Print combined structured JSON report to stdout.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    return asyncio.run(run_cli(args))


if __name__ == "__main__":
    sys.exit(main())
