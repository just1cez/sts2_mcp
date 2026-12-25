# AGENTS.md

Repository guidelines for AI coding agents working on `sts2_mcp`.

## Public Repository & Sanitization Rules (Mandatory)

This is a **public, general-purpose** repository intended to work out of the box for any Slay the Spire 2 player or mod developer. Before staging, committing, or pushing any change, strictly follow these rules:

1. **No hardcoded local or personal paths**
   - Never commit machine-specific paths (local workspace paths, OS user directories such as `C:\Users\<name>\...`, Python/Conda install paths, or a single hardcoded Steam drive like `D:\...` / `E:\...`) in code, tests, scripts, or docs.
   - Always use environment variables (`STS2_GAME_DIR`, `STS2_DLL`, `STS2_PCK`, `STS2_APPDATA_DIR`, `STS2_SETTINGS_PATH`, `STS2_MCP_SCREENSHOT_DIR`, `STS2_MCP_SNAPSHOT_DIR`), Steam `libraryfolders.vdf` / registry auto-discovery (see `server/src/sts2_mcp/config.py`, `bridge/Sts2McpBridge.csproj`, `tools/Sts2Inspector/Program.cs`), or repository-relative paths.
   - In documentation and CLI examples, use generic placeholders such as `<PATH_TO_REPO>` and `<STS2_GAME_DIR>`.

2. **No references to locally installed or personal mods**
   - Never hardcode or mention locally installed third-party or personal mods (mod IDs, character IDs, card/relic/potion/power IDs, skin packs, Spine node names, or mod-specific file paths) anywhere in tracked source files, scripts, unit tests, or documentation.
   - Default all tests and scripts to vanilla Slay the Spire 2 content (e.g., `IRONCLAD`, `DEFECT`, `NECROBINDER`) or clearly fictional fixture names (`SampleMod`, `MyCharacterMod`, `CHARACTER.SAMPLE_HERO`, `CARD.SAMPLE_ICE_BOLT`).
   - Support testing arbitrary custom mods exclusively via runtime discovery (`ModelDb.All`) and explicit CLI arguments / parameters (`--mod`, `--character`).

3. **No personal identifiers or generated artifacts**
   - Never commit SteamIDs, OS usernames, `settings.save` files or backups, `.venv/`, `bin/`, `obj/`, `*.egg-info/`, `screenshots/`, `reports/`, `*.log`, or `*.png`. Keep `.gitignore` up to date if new output directories are added.

4. **Pre-commit sanitization check**
   - Before committing, inspect `git status` and `git diff --cached` to confirm no local paths, SteamIDs, usernames, personal mod names, or untracked build/test artifacts are staged.

## Development & Safety Conventions

- **Protocol alignment**: Keep `docs/protocol.md`, `bridge/` (C# `.NET 9`), and `server/src/sts2_mcp/` (Python FastMCP) strictly synchronized when adding or modifying HTTP routes or fields.
- **Save-slot isolation**: Live scripts and automated tests must default to `should_save: false` for `start_run` and store checkpoints exclusively in `STS2_MCP_SNAPSHOT_DIR` so real player saves are never overwritten.
- **Stdio cleanliness**: In `server/`, all logging must go strictly to `stderr`; `stdout` is reserved for MCP JSON-RPC frames.
- **Verification commands** (run from repository root):
  - Bridge build: `dotnet build .\bridge\Sts2McpBridge.csproj -c Release`
  - Inspector build: `dotnet build .\tools\Sts2Inspector\Sts2Inspector.csproj -c Release`
  - Server unit & stdio tests: `.\server\.venv\Scripts\pytest.exe .\server\tests -v`
  - Script syntax check: `.\server\.venv\Scripts\python.exe -W error -m py_compile (Get-ChildItem .\scripts\*.py | ForEach-Object FullName)`
