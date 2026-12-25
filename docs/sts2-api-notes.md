# Slay the Spire 2 (`v0.111.1`) `sts2.dll` Verified API Reference

> **Source:** Directly inspected and decompiled from `<STS2_GAME_DIR>\data_sts2_windows_x86_64\sts2.dll` (`.NET 9.0`, Godot 4.5.1 Mono) using `tools/Sts2Inspector`.
> **Rule:** Every namespace, type, member, enum value, and code snippet below is verified against `v0.111.1` `sts2.dll` — no guessed APIs.

---

## (a) Mod Loading, Manifest & `settings.save`

**Namespace:** `MegaCrit.Sts2.Core.Modding`, `MegaCrit.Sts2.Core.Saves`, `MegaCrit.Sts2.Core.Helpers`, `MegaCrit.Sts2.Core.Debug`

### Directory Scanning & Pure-DLL Mods
- `ModManager.Initialize(IModManagerFileIo fileIo, ModSettings? settings, SemanticVersion? gameVersion)` runs inside `OneTimeInitialization.ExecuteVeryEarly()`, called at the top of `NGame.GameStartup()`.
- It recursively scans `<GameDir>\mods\` (`ModSource.ModsDirectory`) and `<GameDir>\mods_STEAMTEST\` + Steam Workshop subscribed items (`ModSource.SteamWorkshop`) for `*.json` files.
- **Pure-DLL mods (`has_pck: false, has_dll: true`) are fully supported** and do NOT need a `.pck` file:
  - `ModManager.TryLoadMod(Mod mod)` resolves `<mod.path>\<manifest.id>.dll` when `manifest.hasDll && TestMode.IsOff`, loads it via `AssemblyLoadContext.GetLoadContext(Assembly.GetExecutingAssembly()).LoadFromAssemblyPath(dllPath)`, and skips `.pck` loading when `hasPck == false`.
  - **File naming requirement:** The DLL filename MUST match `<manifest.id>.dll` (e.g., `mods/Sts2McpBridge/Sts2McpBridge.json` + `mods/Sts2McpBridge/Sts2McpBridge.dll`).
  - `ModManager.HandleAssemblyResolveFailure` automatically redirects `sts2,*` and `0Harmony,*` assembly resolve requests to the running game's assemblies.

### `ModManifest` Schema (`MegaCrit.Sts2.Core.Modding.ModManifest`)
```json
{
  "id": "Sts2McpBridge",
  "name": "STS2 MCP Bridge",
  "author": "sts2_mcp",
  "description": "Local HTTP bridge for MCP automation and mod testing",
  "version": "0.4.0",
  "min_game_version": "0.111.1",
  "has_pck": false,
  "has_dll": true,
  "dependencies": [],
  "affects_gameplay": false
}
```
Exact JSON fields on `ModManifest`:
- `id` (`string?`, **required**), `name` (`string?`), `author` (`string?`), `description` (`string?`), `version` (`string?`, parsed by `SemanticVersion.TryFromString`)
- `has_pck` (`bool`), `has_dll` (`bool`)
- `dependencies` (`List<ModDependency>?` where each item has `id` and `min_version` — note: legacy string-array dependencies trigger an error popup!)
- `affects_gameplay` (`bool`, defaults to `true`; set `false` for non-gameplay dev/tooling mods)
- `min_game_version` (`string?`, compared against `ReleaseInfoManager.Instance.SemVer`)

### `ModInitializerAttribute` & Initialization Order
```csharp
using MegaCrit.Sts2.Core.Modding;

[ModInitializer(nameof(Initialize))]
public static class ModEntry
{
    public static void Initialize()
    {
        // Invoked via reflection:
        // initializerType.GetMethod(initializerMethod, BindingFlags.Static | BindingFlags.Public | BindingFlags.NonPublic)
        // method.Invoke(null, null);
    }
}
```
- `[AttributeUsage(AttributeTargets.Class, Inherited = false)]`
- If no type in the mod assembly has `[ModInitializer]`, `ModManager` falls back to `new Harmony($"{author ?? "unknown"}.{id}").PatchAll(assembly)`.
- **CRITICAL STARTUP TIMING (`NGame.GameStartup()`):**
  1. `OneTimeInitialization.ExecuteVeryEarly()` → loads `settings.save` → **`ModManager.Initialize(...)` (YOUR `[ModInitializer]` RUNS HERE!)** → `UserDataPathProvider.IsRunningModded = true` → `SentryService.DisableSentryIfModded()`.
  2. `NDevConsole.Create()` added as child of `NGame`.
  3. `OneTimeInitialization.ExecuteEssential()` → `LocManager.Initialize()` → `AssemblyInfo.Init()` → `ModelDb.Init()` → `ModelDb.InitIds()`.
  4. `SaveManager.Instance.InitProfileId()`, `InitProgressData()`, `InitPrefsData()`.
  5. `LaunchMainMenu(skipLogo)` → `OneTimeInitialization.ExecuteDeferred()` (background).
  6. `NGame.Instance.GameStartupComplete` (`Task`) completes!
- **Therefore:** Inside `ModEntry.Initialize()`, attach `Log.LogCallback` and start the HTTP listener thread, **but DO NOT** call `ModelDb`, `LocManager`, `NDevConsole.Instance`, or `AssemblyInfo` until `NGame.Instance != null && NGame.Instance.GameStartupComplete.IsCompleted`.

### `settings.save` & Environment Variables
Location: `%APPDATA%\SlayTheSpire2\steam\<SteamId>\settings.save` (`MegaCrit.Sts2.Core.Saves.SettingsSave`).
- `mod_settings.mods_enabled` (`ModSettings.PlayerAgreedToModLoading`): **MUST be `true`**, otherwise `ModManager.TryLoadMod` skips every mod with `ModLoadState.Disabled`.
- `mod_settings.mod_list` (`List<SettingsSaveMod>` with `id`, `source` (`"mods_directory"` / `"steam_workshop"`), `is_enabled`):
  - `ModSettings.IsModDisabled(string? id, ModSource source)` checks `ModList.Any(m => m.Id == id && m.Source == source && !m.IsEnabled)`.
  - A newly placed mod NOT yet in `mod_list` **defaults to enabled** and is automatically appended to `mod_list` on startup. Ensuring an explicit `{ "id": "Sts2McpBridge", "is_enabled": true, "source": "mods_directory" }` entry guarantees it wasn't previously disabled.
- Other useful `SettingsSave` keys:
  - `skip_intro_logo` (`bool`)
  - `full_console` (`bool`, serialized only when `true`; note `NDevConsole` ALREADY enables full debug commands whenever `ModManager.IsRunningModded()` is `true`)
- **Native env vars (`MegaCrit.Sts2.Core.Debug.DebugSettings`)**:
  - `STS2_DEV_WINDOWED` (any non-null value) → forces windowed mode regardless of `settings.save` `fullscreen`.
  - `STS2_DEV_SKIP` (any non-null value) → skips intro logo on startup.
  - CLI arg `-wpos <x> <y>` → forces windowed mode at `(x, y)` relative to current screen.

### Loaded Mods Enumeration
- `ModManager.Mods` (`IReadOnlyList<Mod>`), `ModManager.GetLoadedMods()` (`IEnumerable<Mod>` where `m.state == ModLoadState.Loaded`).
- `Mod` fields: `modSource`, `path`, `state` (`ModLoadState`), `manifest` (`ModManifest?`), `version` (`SemanticVersion?`), `assemblies` (`List<Assembly>`), `errors` (`List<LocString>?`), `workshopId` (`ulong?`).

---

## (b) Logging & Exceptions

**Namespace:** `MegaCrit.Sts2.Core.Logging`

### Built-in Global Log Event (No Harmony Patch Needed!)
```csharp
public static class Log
{
    public static event Action<LogLevel, string, int>? LogCallback;
    public static void InvokeGlobalLogCallback(LogLevel logLevel, string log, int skipFrames);
    public static void Load(string text, int skipFrames = 2);
    public static void Debug(string text, int skipFrames = 2);
    public static void VeryDebug(string text, int skipFrames = 2);
    public static void Info(string text, int skipFrames = 2);
    public static void Warn(string text, int skipFrames = 2);
    public static void Error(string text, int skipFrames = 2);
    public static void LogMessage(LogLevel level, LogType type, string text, int skipFrames = 1);
}

public enum LogLevel { VeryDebug, Load, Debug, Info, Warn, Error }
public enum LogType  { Generic, Network, Actions, GameSync, VisualSync }
```
- **How `Logger` wires into `Log.LogCallback`:** Every `new Logger(string? context, LogType logType)` constructor subscribes `this.LogCallback += Log.InvokeGlobalLogCallback;`. In `Logger.LogMessage(...)`:
  1. Formats `text2 = (Context != null) ? ("[" + Context + "] " + text) : text`.
  2. Checks `WillLog(level)` against `Logger.logLevelTypeMap[_logType]` / `Logger.GlobalLogLevel` (defaults to `LogLevel.Info`).
  3. Inside `lock (_lockObj)`, calls `_logPrinter.Print(...)` and `this.LogCallback?.Invoke(level, text2, skipFrames)`.
- **Bridge integration snippet:**
```csharp
Log.LogCallback += (LogLevel level, string message, int skipFrames) =>
{
    // Parse optional "[Context] " prefix into category.
    // IMPORTANT: Never call Log.* inside this callback (runs under Logger._lockObj).
    logBuffer.Append(level, message);
};
AppDomain.CurrentDomain.UnhandledException += (_, e) => logBuffer.AppendException(e.ExceptionObject as Exception);
TaskScheduler.UnobservedTaskException += (_, e) => logBuffer.AppendException(e.Exception);
```
- Note: To also capture `Debug` logs, `Logger.GlobalLogLevel` or `Logger.SetLogLevelForType(LogType.Actions, LogLevel.Debug)` can be adjusted, though `Info` is the clean default.

---

## (c) Godot Entry, Main Thread, SceneTree, Viewport & Spine

**Namespaces:** `MegaCrit.Sts2.Core.Nodes`, `MegaCrit.Sts2.Core.Bindings.MegaSpine`, `Godot`

### `NGame` (`MegaCrit.Sts2.Core.Nodes.NGame : Godot.Control`)
| Member | Type | Purpose |
| --- | --- | --- |
| `NGame.Instance` | `NGame?` | Global singleton set in `_EnterTree()` |
| `NGame.IsMainThread()` | `static bool` | True iff `Environment.CurrentManagedThreadId == _mainThreadId` |
| `NGame.GetGameVersion()` | `static string` | Returns `ReleaseInfoManager.Instance.ReleaseInfo?.Version ?? GitHelper.ShortCommitId ?? "UNKNOWN"` |
| `GameStartupComplete` | `Task` | Completes once `GameStartup()` (incl. `ModelDb`, `LocManager`, `SaveManager`, `MainMenu`) finishes |
| `RootSceneContainer` | `NSceneContainer` | Holds active root scene (`RootSceneContainer.CurrentScene`) |
| `MainMenu` | `NMainMenu?` | `RootSceneContainer.CurrentScene as NMainMenu` |
| `CurrentRunNode` | `NRun?` | `RootSceneContainer.CurrentScene as NRun` |
| `LogoAnimation` | `NLogoAnimation?` | `RootSceneContainer.CurrentScene as NLogoAnimation` |
| `Transition` | `NTransition` | Screen fade overlay (`Transition.InTransition` bool!) |
| `DebugSeedOverride` | `string?` | Seed override used by character select / AutoSlayer |
| `GetTree()` / `GetViewport()` | `SceneTree` / `Viewport` | Standard Godot `Node` methods (main thread only) |
| `ReturnToMainMenu()` | `Task` | Fades out, cleans up `RunManager`, loads `NMainMenu` |
| `Quit()` | `void` | Saves settings/profile and quits SceneTree |

### Main Thread Dispatch Pattern
- From background HTTP thread: if `NGame.IsMainThread()`, execute directly; otherwise dispatch via `Callable.From(() => ...).CallDeferred()` and await `TaskCompletionSource<T>` with cancellation/timeout.
- `Godot.Engine.GetMainLoop() as SceneTree` returns the `SceneTree`; its root is `tree.Root` (`/root`, `Window`). Note: The `NGame` node's path in the tree is `/root/Game` (seen in `AutoSlayer`: `/root/Game/RootSceneContainer/MainMenu`, `/root/Game/RootSceneContainer/Run/RoomContainer/...`).

### Timescale
- `Godot.Engine.TimeScale` (`double`, default `1.0`). STS2's own `NGame.DebugModifyTimescale` directly sets `Engine.TimeScale = value`.

### Focusless Viewport Screenshot Capture
Verified directly from `NFeedbackScreenOpener.OpenFeedbackScreen` and `GetLogsConsoleCmd.GrabLogs`:
```csharp
// Execute on Godot main thread:
Viewport vp = string.IsNullOrEmpty(viewportPath)
    ? NGame.Instance!.GetViewport()
    : NGame.Instance!.GetTree().Root.GetNodeOrNull<Viewport>(viewportPath)
      ?? throw new KeyNotFoundException($"Viewport not found: {viewportPath}");

using Image img = vp.GetTexture().GetImage();
if (maxWidth is > 0 && img.GetWidth() > maxWidth.Value)
{
    int newHeight = Math.Max(1, (int)Math.Round(img.GetHeight() * (maxWidth.Value / (double)img.GetWidth())));
    img.Resize(maxWidth.Value, newHeight, Image.Interpolation.Bilinear);
}
Error err = img.SavePng(outputPath); // or byte[] bytes = img.SavePngToBuffer();
```
- Completely focusless: reads directly from the GPU ViewportTexture without OS window capture. Always dispose `Image` (`using`) to prevent native memory leaks.

### Spine Visuals Inspection (`MegaCrit.Sts2.Core.Bindings.MegaSpine`)
STS2 uses GDExtension `SpineSprite` nodes wrapped by `MegaSprite` / `MegaAnimationState` / `MegaTrackEntry`:
```csharp
if (node.GetClass() == "SpineSprite")
{
    var sprite = new MegaSprite(Variant.From(node));
    if (sprite.IsAnimationStateReady())
    {
        var animState = sprite.TryGetAnimationState();
        string? currentAnim = animState?.GetCurrentAnimationName(0);
        IReadOnlyList<string> queued = animState?.GetQueuedAnimationNames(0) ?? Array.Empty<string>();
        // Note: Use value-only helpers (GetCurrentAnimationName / GetQueuedAnimationNames)
        // or dispose MegaTrackEntry via `using` on the main thread (PRG-6985 finalizer safety).
        // To play an animation safely:
        // animState?.SetAnimation(animName, loop: true, trackId: 0);
    }
}
```
- For standard Godot `AnimationPlayer`: `ap.CurrentAnimation`, `ap.IsPlaying()`, `ap.SpeedScale`, `ap.GetAnimationList()`, `ap.Play(name)`.
- For `AnimatedSprite2D`: `as2d.Animation`, `as2d.IsPlaying()`, `as2d.SpeedScale`, `as2d.Play(name)`.

---

## (d) DevConsole & Built-in Commands

**Namespaces:** `MegaCrit.Sts2.Core.DevConsole`, `MegaCrit.Sts2.Core.DevConsole.ConsoleCommands`, `MegaCrit.Sts2.Core.Nodes.Debug`

### Programmatic Execution & Output Capture
```csharp
public struct CmdResult
{
    public readonly bool success;
    public readonly string msg;
    public readonly Task? task;
}

// DevConsole public API:
public class DevConsole
{
    public DevConsole(bool shouldAllowDebugCommands);
    public CmdResult ProcessCommand(string inputValue);
    public CmdResult ProcessNetCommand(Player? player, string inputValue);
    public CompletionResult GetCompletionResults(string inputBuffer);
}
```
- `NDevConsole.Instance` (`NDevConsole : Panel`) is created during `NGame.GameStartup()` right after `ExecuteVeryEarly()`.
  - **Warning:** Accessing `NDevConsole.Instance` before creation throws `InvalidOperationException`. Check `NGame.Instance?.GameStartupComplete.IsCompleted == true` first (or catch).
  - In `NDevConsole._Ready()`:
    `bool shouldAllowDebugCommands = OS.HasFeature("editor") || TestMode.IsOn || ModManager.IsRunningModded() || SaveManager.Instance.SettingsSave.FullConsole;`
    Because our bridge mod makes `ModManager.IsRunningModded() == true`, debug commands are **automatically enabled**!
- **Recommended access pattern:** Grab `NDevConsole`'s private field `_devConsole` via `typeof(NDevConsole).GetField("_devConsole", BindingFlags.Instance | BindingFlags.NonPublic)` (so stateful commands like `godmode` and history are shared with the in-game console), falling back to a cached `new DevConsole(shouldAllowDebugCommands: true)`.
- **Calling & awaiting:**
```csharp
CmdResult result = devConsole.ProcessCommand(command);
// ProcessCommand already calls TaskHelper.RunSafely(result.task) if non-null,
// AND returns result.task so you can await it (with timeout) before returning!
if (result.task != null)
    await result.task.WaitAsync(timeout);
// result.success (bool), result.msg (string — note: may contain BBCode like [gold]...[/gold])
```
- Note: Some commands (like `relic`, `kill`) start work via `TaskHelper.RunSafely(...)` and leave `result.task == null`; waiting for idle or a couple of process frames covers those.

### Key Built-in Console Commands (39 total subclasses of `AbstractConsoleCmd`)
| Command | Exact Args | Description |
| --- | --- | --- |
| `help` | `[cmd]` | Lists all commands or help for one command |
| `card` | `<card-id> [Hand\|Draw\|Discard\|Exhaust\|Deck]` | Spawns card into pile (default `Hand`). Uses `ModelId.Entry` (`STRIKE_IRONCLAD`, etc.) |
| `remove_card` | `<card-id> [pileName]` | Removes card from Hand or Deck |
| `upgrade` | `<hand-index:int>` | Upgrades card at 0-based hand index |
| `draw` | `<count:int>` | Draws N cards |
| `relic` | `[add\|remove] <relic-id>` | Adds (default) or removes relic (supports exact/prefix/substring match on `Id.Entry`) |
| `potion` | `<potion-id>` | Adds potion to belt (`Id.Entry`) |
| `gold` | `<amount:int>` | Adds gold (positive int; for exact set/subtract use `PlayerCmd.SetGold`) |
| `heal` | `<amount:int> [ally-index:int]` | Heals player (or ally at index) |
| `damage` | `<amount:int> [creature-index:int]` | Damages all enemies, or creature at `combatState.Creatures[idx]` (`0` = player) |
| `block` | `<amount:int> [creature-index:int]` | Grants block to player or creature at index |
| `energy` | `<amount:int>` | Adds energy in combat (for exact set use `PlayerCmd.SetEnergy`) |
| `stars` | `<amount:int>` | Adds stars |
| `power` | `<power-id> <amount:int> <creature-index:int>` | Applies power to creature at `combatState.Creatures[idx]` |
| `kill` | `<enemy-index:int>\|all` | Kills enemy at index, all enemies (`all`), or first enemy |
| `win` | *(none)* | Removes enemy powers & kills all enemies to win combat immediately |
| `die` | *(none)* | Kills player |
| `godmode` | *(none)* | Toggles 999,999,999 Strength + Buffer + Regen every combat |
| `fight` | `<encounter-id>` | Jumps to a specific `EncounterModel` (`RunManager.Instance.EnterRoomDebug(RoomType.Monster, MapPointType.Unassigned, encounter)`) |
| `room` | `<room-type>` | Jumps to a room type |
| `event` | `<event-id>` | Jumps to a specific `EventModel` |
| `ancient` | `<ancient-id> <choice>` | Opens an ancient event |
| `act` | `<int\|act-id>` | Jumps to act index or replaces current act |
| `travel` | *(none)* | Enables free travel to any map node (`NMapScreen.Instance.SetDebugTravelEnabled(true)`) |
| `instant` | *(none)* | Sets `FastModeType.Instant` |

### Direct `*Cmd` APIs for Exact Helper Semantics (`MegaCrit.Sts2.Core.Commands`)
For `/debug/helper` operations where DevConsole only supports additive deltas (e.g., `set_hp`, `set_gold`, `set_energy`, `spawn_card` with `upgraded: true`):
- `CreatureCmd.SetCurrentHp(Creature creature, decimal amount)` / `CreatureCmd.SetMaxHp(Creature creature, decimal amount)` / `CreatureCmd.Heal(Creature creature, decimal amount)` / `CreatureCmd.GainBlock(Creature creature, decimal amount, ValueProp.Unpowered, cardPlay: null)` / `CreatureCmd.Kill(IReadOnlyCollection<Creature> creatures)`
- `PlayerCmd.SetGold(decimal amount, Player player)` / `PlayerCmd.GainGold(decimal amount, Player player)` / `PlayerCmd.LoseGold(decimal amount, Player player)`
- `PlayerCmd.SetEnergy(decimal amount, Player player)` / `PlayerCmd.GainEnergy(decimal amount, Player player)`
- `CardPileCmd.Add(CardModel card, PileType newPileType)` (after `cardScope.CreateCard(canonicalCard, player)` and optional `card.UpgradeInternal(); card.FinalizeUpgradeInternal();`!)
- `CardPileCmd.Draw(new BlockingPlayerChoiceContext(), count, player)`
- `RelicCmd.Obtain(canonicalRelic.ToMutable(), player)`
- `PotionCmd.TryToProcure(canonicalPotion.ToMutable(), player, slotIndex: -1)`
- `PowerCmd.Apply(new BlockingPlayerChoiceContext(), canonicalPower.ToMutable(), targetCreature, amount, applier: player.Creature, cardSource: null)`

---

## (e) Dynamic Entity Catalog (`ModelDb`)

**Namespaces:** `MegaCrit.Sts2.Core.Models`, `MegaCrit.Sts2.Core.Modding`, `MegaCrit.Sts2.Core.Localization`

### CRITICAL: Enumerating Vanilla + Modded Models (Custom / Library Mods)
- `ModelDb.AllCharacters` is a hardcoded 5-element vanilla array (`Ironclad, Silent, Regent, Necrobinder, Defect`) unless Harmony-patched by a third-party library mod.
- **ALWAYS enumerate via `ModelDb.All`** (`IEnumerable<AbstractModel>`, backed by `_contentById.Values` populated from `ModelDb.AllAbstractModelSubtypes` = vanilla + `ReflectionHelper.GetSubtypesInMods<AbstractModel>()` + `ModelDb.Inject(Type)`):
```csharp
var characters = ModelDb.All.OfType<CharacterModel>().Where(m => !m.IsMock);
var cards      = ModelDb.All.OfType<CardModel>().Where(m => !m.IsMock);
var relics     = ModelDb.All.OfType<RelicModel>().Where(m => !m.IsMock);
var potions    = ModelDb.All.OfType<PotionModel>().Where(m => !m.IsMock);
var powers     = ModelDb.All.OfType<PowerModel>().Where(m => !m.IsMock);
var encounters = ModelDb.All.OfType<EncounterModel>().Where(m => !m.IsMock);
var events     = ModelDb.All.OfType<EventModel>().Where(m => !m.IsMock);
var monsters   = ModelDb.All.OfType<MonsterModel>().Where(m => !m.IsMock);
var acts       = ModelDb.All.OfType<ActModel>().Where(m => !m.IsMock);
```
- **Identifying vanilla vs modded & `mod_id`:**
```csharp
// Ensure AssemblyInfo.ModMap != null (initialized during OneTimeInitialization.ExecuteEssential)
Mod? mod = AssemblyInfo.ModForType(model.GetType(), out bool isBaseGame);
bool isModded = !isBaseGame;
string? modId = mod?.manifest?.id ?? (isModded ? model.GetType().Assembly.GetName().Name : null);
```
- **Model Identifiers (`ModelId`):**
  - `model.Id.ToString()` → `"CATEGORY.ENTRY"` (e.g., `"CHARACTER.IRONCLAD"`, `"CARD.STRIKE_IRONCLAD"`).
  - `model.Id.Category` (e.g., `"CARD"`), `model.Id.Entry` (e.g., `"STRIKE_IRONCLAD"`).
  - Lookup by ID: `ModelDb.GetByIdOrNull<T>(ModelId id)`.

### Safe Localized Titles, Descriptions & Metadata
*(Always wrap `.GetFormattedText()` in a helper with fallback to `.GetRawText()` / `model.Id.Entry` because missing/dynamic vars in custom mods can throw SmartFormat exceptions!)*
- **`CharacterModel`**:
  - Name: `c.Title.GetFormattedText()` (or `c.CharacterSelectTitle`)
  - Stats: `c.StartingHp`, `c.StartingGold`, `c.MaxEnergy`, `c.CardPool?.Id.ToString()`, `c.StartingDeck`, `c.StartingRelics`
- **`CardModel`**:
  - Name: `card.Title` (`string`)
  - Description: `card.GetDescriptionForPile(card.Pile?.Type ?? PileType.None)` (works on canonical AND mutable cards!)
  - Cost: `card.EnergyCost.CostsX` (`bool`), `card.EnergyCost.GetWithModifiers(CostModifiers.All)` (`int`, `-1` if unplayable/no cost on canonical), `card.CurrentStarCost` (`int`), `card.HasStarCostX` (`bool`)
  - Metadata: `card.Type` (`CardType`), `card.Rarity` (`CardRarity`), `card.TargetType` (`TargetType`), `card.Pool?.Id.Entry`, `card.IsUpgraded`, `card.CurrentUpgradeLevel`, `card.Keywords`
- **`RelicModel`**:
  - Name: `r.Title.GetFormattedText()`
  - Description: `r.DynamicDescription.GetFormattedText()`
  - Metadata: `r.Rarity` (`RelicRarity`), `r.Pool?.Id.Entry`, `r.Status` (`RelicStatus`), `r.ShowCounter`, `r.DisplayAmount`
- **`PotionModel`**:
  - Name: `p.Title.GetFormattedText()`
  - Description: `p.DynamicDescription.GetFormattedText()`
  - Metadata: `p.Rarity` (`PotionRarity`), `p.Usage` (`PotionUsage`: `None, CombatOnly, AnyTime, Automatic`), `p.TargetType`, `p.Pool?.Id.Entry`
- **`PowerModel`**:
  - Name: `pw.Title.GetFormattedText()`
  - Description: **NOTE:** `pw.SmartDescription` does NOT populate variables! Use `pw.GetDumbHoverTip().Description` (populates variables cleanly) with fallback to `pw.Description.GetFormattedText()` / `GetRawText()`.
  - Metadata: `pw.Type` (`PowerType`), `pw.StackType` (`PowerStackType`), `pw.Amount`, `pw.DisplayAmount`, `pw.IsVisible`
- **`EncounterModel`**: `e.Title.GetFormattedText()`, `e.RoomType`, `e.IsWeak`, `e.AllPossibleMonsters`
- **`MonsterModel`**: `m.Title.GetFormattedText()`, `m.MinInitialHp`, `m.MaxInitialHp`
- **`EventModel`**: `ev.Title.GetFormattedText()`, `ev.Id`
- **`ActModel`**: `a.Title.GetFormattedText()`, `a.Index`, `a.IsDefault`

---

## (f) Run Lifecycle, Save Isolation & Screen Detection

**Namespaces:** `MegaCrit.Sts2.Core.Runs`, `MegaCrit.Sts2.Core.Saves`, `MegaCrit.Sts2.Core.Context`, `MegaCrit.Sts2.Core.Nodes`, `MegaCrit.Sts2.Core.Nodes.Screens.*`

### Programmatic Run Start (Skipping Menus + Save Isolation!)
Verified directly from `NGame.StartNewSingleplayerRun`, `NCharacterSelectScreen.StartNewSingleplayerRun`, and `ActModel.GetRandomList`:
```csharp
// 1. If a run is already active and force == true:
if (RunManager.Instance.IsInProgress)
{
    RunManager.Instance.CleanUp(); // cleanly clears ActionQueueSet, CombatManager, overlays, map, modals
}

// 2. Resolve CharacterModel from ModelDb.All.OfType<CharacterModel>() (matches Id, Id.Entry, Type.Name, or Title)
string seedStr = string.IsNullOrWhiteSpace(seed) ? SeedHelper.GetRandomSeed() : seed;
UnlockState unlockState = SaveManager.Instance.GenerateUnlockStateFromProgress();
List<ActModel> acts = ActModel.GetRandomList(
    new Rng(StringHelper.GetDeterministicHashCode(seedStr)),
    unlockState,
    isMultiplayer: false
).ToList(); // Or ActModel.GetDefaultList()

// 3. Start run directly — set shouldSave: false for COMPLETE SAVE ISOLATION!
// (Does not overwrite user's real current_run.save; RunManager.EnterAct(0, doTransition: false) handles Neow entry & FadeIn.)
NGame.Instance!.ReactionContainer.InitializeNetworking(new NetSingleplayerGameService());
RunState runState = await NGame.Instance.StartNewSingleplayerRun(
    character,
    shouldSave: false,
    acts,
    Array.Empty<ModifierModel>(),
    seedStr,
    GameMode.Standard,
    ascensionLevel: ascension
);
```
- **Save Isolation:**
  - Passing `shouldSave: false` to `NGame.Instance.StartNewSingleplayerRun` prevents overwriting the user's `current_run.save`.
  - Additionally, STS2 ALREADY isolates all modded saves into `AppData\Roaming\SlayTheSpire2\steam\<SteamId>\modded\profile<N>\` (`UserDataPathProvider.IsRunningModded == true`), leaving unmodded saves untouched!
  - Profile management APIs on `SaveManager.Instance`: `CurrentProfileId` (`1..3`), `SwitchProfileId(int profileId)`, `HasRunSave`, `DeleteCurrentRun()`.
- **Continue Run (from MainMenu):** Verified from `NMainMenu.OnContinueButtonPressedAsync`:
  - Call `SaveManager.Instance.LoadRunSave()` (or trigger `NMainMenu`'s `_continueButton.ForceClick()`), or mirror `OnContinueButtonPressedAsync`: `RunState.FromSerializable(save)` → `await RunManager.Instance.SetUpSavedSingleplayer(runState, save)` → `await NGame.Instance.LoadRun(runState, save.PreFinishedRoom)` → `await NGame.Instance.Transition.FadeIn()`.
- **Abandon Run:**
  - If in run: `RunManager.Instance.CleanUp(); await NGame.Instance.ReturnToMainMenu();` (instant, no save pollution when `shouldSave == false`), or `RunManager.Instance.Abandon()` for normal game-over flow.
  - If on main menu with saved run: `NGame.Instance.MainMenu.AbandonRun()`.

### Reading Active Run & Local Player
- `RunManager.Instance.IsInProgress` (`bool`)
- `RunState? runState = RunManager.Instance.DebugOnlyGetState();` (public, used everywhere by STS2 & AutoSlayer!)
- `Player? me = LocalContext.GetMe(runState);` (`MegaCrit.Sts2.Core.Context.LocalContext`)
- Key `RunState` properties:
  - `runState.Rng.StringSeed` (`string`), `runState.AscensionLevel` (`int`), `runState.CurrentActIndex` (`int`), `runState.Act` (`ActModel`), `runState.ActFloor` (`int`), `runState.TotalFloor` (`int`)
  - `runState.CurrentRoom` (`AbstractRoom?`, `.RoomType` is `RoomType`: `Unassigned, Monster, Elite, Boss, Treasure, Shop, Event, RestSite, Map`)
  - `runState.Map` (`ActMap`), `runState.CurrentMapCoord` (`MapCoord?` with `.col`, `.row`), `runState.CurrentMapPoint` (`MapPoint?` with `.coord`, `.PointType`, `.Children`), `runState.VisitedMapCoords` (`IReadOnlyList<MapCoord>`)
- Key `Player` properties:
  - `me.Character`, `me.Creature` (`CurrentHp`, `MaxHp`, `Block`), `me.Gold`, `me.MaxEnergy`
  - `me.Deck.Cards` (`IReadOnlyList<CardModel>`), `me.Relics` (`IReadOnlyList<RelicModel>`)
  - `me.PotionSlots` (`IReadOnlyList<PotionModel?>`, indexed `0..MaxPotionCount-1`, contains `null` for empty slots!), `me.Potions` (non-null potions only), `me.HasOpenPotionSlots`, `me.CanUseOrRemovePotions`

### Exact Screen & Overlay Detection Hierarchy
Check in this exact priority order (verified from `NGame`, `NRun`, `ScreenStateTracker`, and `AutoSlayer`):
1. **Booting:** `NGame.Instance == null || !NGame.Instance.GameStartupComplete.IsCompleted || NGame.Instance.LogoAnimation != null` → `"booting"`
2. **Main Menu / Character Select:** `NGame.Instance.MainMenu != null`:
   - If `NGame.Instance.MainMenu.GetNodeOrNull<Control>("Submenus/CharacterSelectScreen")?.Visible == true` → `"character_select"`
   - Else → `"main_menu"`
3. **Modal Popup:** `NModalContainer.Instance?.OpenModal != null` → `"overlay"` (modal, e.g. `NGenericPopup`, `NAbandonRunConfirmPopup`, `NErrorPopup`)
4. **Capstone Screen:** `NCapstoneContainer.Instance?.InUse == true` (`CurrentCapstoneScreen`, e.g., `NPauseMenu`, deck/pile viewer) → `"overlay"`
5. **Overlay Stack (`NOverlayStack.Instance?.Peek()`):**
   - `NGameOverScreen` → `"game_over"` (check `runState?.IsGameOver` / victory status)
   - `NCardRewardSelectionScreen` → `"card_reward"`
   - `NRewardsScreen { IsComplete: false }` → `"rewards"`
   - `NDeckCardSelectScreen`, `NDeckUpgradeSelectScreen`, `NDeckTransformSelectScreen`, `NDeckEnchantSelectScreen`, `NSimpleCardSelectScreen`, `NChooseACardSelectionScreen`, `NChooseABundleSelectionScreen`, `NChooseARelicSelection`, `NCrystalSphereScreen` → `"overlay"`
6. **In-Hand Card Selection (Combat):** `NPlayerHand.Instance?.IsInCardSelection == true` (`CurrentMode` is `Mode.SimpleSelect` or `Mode.UpgradeSelect`) → `"overlay"` (hand selection prompt, NOT in `NOverlayStack`!)
7. **Map Screen:** `NMapScreen.Instance?.IsOpen == true` (or `NMapScreen.Instance?.IsVisibleInTree() == true`) → `"map"`
8. **Active Room (`NRun.Instance` / `runState.CurrentRoom?.RoomType`):**
   - `CombatManager.Instance.IsInProgress` or `RoomType.Monster / Elite / Boss` → `"combat"`
   - `RoomType.Event` (or `NRun.Instance?.EventRoom != null`) → `"event"`
   - `RoomType.Shop` (or `NRun.Instance?.MerchantRoom != null`) → `"shop"`
   - `RoomType.RestSite` (or `NRun.Instance?.RestSiteRoom != null`) → `"rest_site"`
   - `RoomType.Treasure` (or `NRun.Instance?.TreasureRoom != null`) → `"treasure"`
   - `RoomType.Map` → `"map"`

### Available Map Nodes (`ActMap` / `NMapScreen`)
- Reachable coords:
  - If `runState.VisitedMapCoords.Count == 0`: `runState.Map.startMapPoints` (row 0) — or `NMapPoint`s in `NMapScreen.Instance` where `mp.IsEnabled`.
  - Else: `last = runState.VisitedMapCoords[^1]`; `runState.Map.GetPoint(last)?.Children` (each child has `child.coord.col`, `child.coord.row`, `child.PointType`).
  - If `NMapScreen.Instance?.IsDebugTravelEnabled == true`, any map point is reachable.
- **Traveling to a map node:**
  - Via UI (exact AutoSlayer pattern): find matching `NMapPoint` under `NMapScreen.Instance` with `mp.Point.coord.Equals(targetCoord)` and call `mp.ForceClick()`.
  - Or via native GameAction: `RunManager.Instance.ActionQueueSynchronizer.RequestEnqueue(new MoveToMapCoordAction(me, targetCoord));` (which invokes `await NMapScreen.Instance.TravelToMapCoord(targetCoord)`).

---

## (g) Combat State, Actions, Overlays & Idle Settlement

**Namespaces:** `MegaCrit.Sts2.Core.Combat`, `MegaCrit.Sts2.Core.Entities.Players`, `MegaCrit.Sts2.Core.Entities.Creatures`, `MegaCrit.Sts2.Core.Entities.Cards`, `MegaCrit.Sts2.Core.GameActions`, `MegaCrit.Sts2.Core.GameActions.Multiplayer`, `MegaCrit.Sts2.Core.MonsterMoves.Intents`, `MegaCrit.Sts2.Core.AutoSlay.Helpers`

### Reading Combat State
- Active check: `CombatManager.Instance.IsInProgress` (`bool`), `CombatState? cs = CombatManager.Instance.DebugOnlyGetState();`
- Round & turn:
  - `cs.RoundNumber` (`int`, 1-based), `cs.CurrentSide` (`CombatSide`: `None, Player, Enemy`)
  - `PlayerCombatState? pcs = me.PlayerCombatState;`
  - `pcs.TurnNumber` (`int`), `pcs.Phase` (`PlayerTurnPhase`: `None, Start, AutoPrePlay, Play, AutoPostPlay, End`)
  - Is player play phase: `cs.CurrentSide == CombatSide.Player && pcs?.Phase == PlayerTurnPhase.Play && !CombatManager.Instance.PlayerActionsDisabled`
- Player combat resources & piles:
  - `me.Creature.CurrentHp`, `me.Creature.MaxHp`, `me.Creature.Block`, `me.Creature.Powers`
  - `pcs.Energy`, `pcs.MaxEnergy`, `pcs.Stars`, `pcs.OrbQueue.Orbs`
  - Piles: `pcs.Hand.Cards`, `pcs.DrawPile.Cards`, `pcs.DiscardPile.Cards`, `pcs.ExhaustPile.Cards`, `pcs.PlayPile.Cards`
- Card playability & targeting:
  - `bool playable = card.CanPlay(out UnplayableReason reason, out AbstractModel? preventer);`
  - `card.TargetType` (`TargetType`: `None, Self, AnyEnemy, AllEnemies, RandomEnemy, AnyPlayer, AnyAlly, AllAllies, TargetedNoCreature, Osty`)
  - `card.IsValidTarget(Creature? target)` / `card.CanPlayTargeting(Creature? target)`
  - Dynamic cost: `card.EnergyCost.CostsX`, `card.EnergyCost.GetWithModifiers(CostModifiers.All)`
  - Dynamic description: `card.GetDescriptionForPile(PileType.Hand)`
- Enemies & Intents:
  - `IReadOnlyList<Creature> enemies = cs.Enemies;` (use index in `cs.Enemies` for `target_index`; note `cs.HittableEnemies` filters `e.IsHittable`)
  - Per enemy `Creature e`: `e.CombatId` (`uint?`), `e.Monster?.Id.ToString()` (or `e.ModelId`), `e.Name`, `e.CurrentHp`, `e.MaxHp`, `e.Block`, `e.IsAlive`, `e.IsHittable`, `e.IsPrimaryEnemy`, `e.Powers`
  - Intents (`e.Monster?.NextMove?.Intents` → `IReadOnlyList<AbstractIntent>`):
    - `intent.IntentType` (`IntentType`: `Attack, Buff, Debuff, DebuffStrong, Defend, Escape, Heal, Hidden, Summon, Sleep, Stun, StatusCard, CardDebuff, DeathBlow, Unknown`)
    - `intent.GetIntentLabel(cs.PlayerCreatures, e).GetFormattedText()`
    - If `intent is AttackIntent atk`: single-hit damage = `atk.GetSingleDamage(cs.PlayerCreatures, e)`, hits = `atk.Repeats`, total damage = `atk.GetTotalDamage(cs.PlayerCreatures, e)`!
- Potions:
  - Iterate `slot = 0 .. me.PotionSlots.Count - 1`; `PotionModel? p = me.PotionSlots[slot];`
  - Usability check: `p != null && !p.IsQueued && me.CanUseOrRemovePotions && p.PassesCustomUsabilityCheck && (p.Usage == PotionUsage.AnyTime || (p.Usage == PotionUsage.CombatOnly && CombatManager.Instance.IsInProgress && pcs?.Phase == PlayerTurnPhase.Play))`

### Executing Native Combat Actions
- **Play Card (respecting energy, hooks, animations & action queue):**
  ```csharp
  // CRITICAL: CardModel.IsValidTarget(target) ONLY accepts non-null target for TargetType.AnyEnemy and TargetType.AnyAlly!
  // Passing me.Creature for TargetType.Self / AnyPlayer / AllEnemies / Osty / None returns FALSE!
  Creature? target = card.TargetType switch
  {
      TargetType.AnyEnemy => cs.Enemies[targetIndex],
      TargetType.AnyAlly => cs.Allies[targetIndex],
      _ => null
  };
  bool enqueued = card.TryManualPlay(target);
  // Note: CardModel.TryManualPlay checks CanPlayTargeting(target) and calls EnqueueManualPlay(target) -> ActionQueueSynchronizer.RequestEnqueue(new PlayCardAction(card, target)).
  ```
- **Use Potion:**
  ```csharp
  // CRITICAL: Unlike CardModel, PotionModel.IsValidTarget(target) REQUIRES non-null target for Self (== Owner.Creature),
  // AnyPlayer (target.IsPlayer), AnyAlly (same side && target != Owner.Creature), and AnyEnemy (opposite side)!
  PotionModel potion = me.GetPotionAtSlotIndex(slot)!;
  Creature? target = potion.TargetType switch
  {
      TargetType.AnyEnemy => cs!.Enemies[targetIndex],
      TargetType.Self or TargetType.AnyPlayer => me.Creature,
      TargetType.AnyAlly => cs!.Allies.FirstOrDefault(a => a != me.Creature),
      _ => null
  };
  if (!potion.IsValidTarget(target)) { /* return ILLEGAL_ACTION */ }
  potion.EnqueueManualUse(target); // enqueues UsePotionAction via ActionQueueSynchronizer
  ```
- **Discard Potion:**
  ```csharp
  RunManager.Instance.ActionQueueSynchronizer.RequestEnqueue(
      new DiscardPotionGameAction(me, (uint)slot, CombatManager.Instance.IsInProgress)
  );
  ```
- **End Turn:**
  ```csharp
  // Either enqueue the native UI action:
  RunManager.Instance.ActionQueueSynchronizer.RequestEnqueue(
      new EndPlayerTurnAction(me, me.PlayerCombatState!.TurnNumber)
  );
  // Or direct (as AutoSlayer does):
  // PlayerCmd.EndTurn(me, canBackOut: false);
  ```

### Executing UI / Overlay / Room Choices (Verified from AutoSlayer Handlers)
Use `NClickableControl.ForceClick()` (bypasses focus/hover/pause checks — works headless/unfocused!).
- **Event Room (`NRun.Instance.EventRoom`):**
  - **Ancient Dialogue (e.g., Neow intro):** Check `UiHelper.FindFirst<NAncientEventLayout>(eventRoom)`; if no unlocked `NEventOptionButton`s yet, click `ancientLayout.GetNodeOrNull<NButton>("%DialogueHitbox")` via `EmitSignal(NClickableControl.SignalName.Released, hitbox)` until options appear!
  - **Options:** `UiHelper.FindAll<NEventOptionButton>(eventRoom)` → each has `btn.Option.Title.GetFormattedText()`, `btn.Option.Description.GetFormattedText()`, `!btn.Option.IsLocked`, `btn.Option.IsProceed`, `btn.Option.TextKey`. Choose via `btn.ForceClick()`.
  - **Custom FakeMerchant event:** Uses `UiHelper.FindFirst<NProceedButton>(fakeMerchant)`.
- **Rewards Screen (`NOverlayStack.Instance.Peek() as NRewardsScreen`):**
  - Options: `UiHelper.FindAll<NRewardButton>(screen)` where `b.IsEnabled` (`b.Reward.Description.GetFormattedText()`, `b.Reward` is `GoldReward` / `CardReward` / `RelicReward` / `PotionReward`). Click via `b.ForceClick()`.
  - Proceed: `UiHelper.FindFirst<NProceedButton>(screen)` → `proceedBtn.ForceClick()`.
- **Card Reward Selection (`NCardRewardSelectionScreen`):**
  - Cards: `UiHelper.FindAll<NCardHolder>(screen)` → each has `holder.CardModel`. Select via `holder.EmitSignal(NCardHolder.SignalName.Pressed, holder)`.
  - Skip / Alternatives: `UiHelper.FindAll<NCardRewardAlternativeButton>(screen)` (contains Skip button, Singing Bowl, etc.) → `altBtn.ForceClick()`.
- **Deck / Grid Card Selection (`NDeckCardSelectScreen`, `NDeckUpgradeSelectScreen`, `NDeckTransformSelectScreen`, `NDeckEnchantSelectScreen`, `NSimpleCardSelectScreen`):**
  - All 5 inherit `NCardGridSelectionScreen`: use `_grid.CurrentlyDisplayedCardHolders` (`NGridCardHolder`) and emit `_grid.EmitSignal(NCardGrid.SignalName.HolderPressed, holder)`. See **Section (i.2)** for exact per-screen `_confirmButton`, preview containers (`%PreviewContainer` vs `%UpgradeSinglePreviewContainer`/`%UpgradeMultiPreviewContainer` vs `%EnchantSinglePreviewContainer`/`%EnchantMultiPreviewContainer`), preview confirm buttons, and `_closeButton` (`%Close`).
- **In-Combat Choose-A-Card (`NChooseACardSelectionScreen`):**
  - `UiHelper.FindAll<NCardHolder>(screen)` → `holder.EmitSignal(NCardHolder.SignalName.Pressed, holder)` (**NOTE:** has a 350ms `_openedTicks` guard — see Section (i.3)!).
  - Skip: `UiHelper.FindFirst<NChoiceSelectionSkipButton>(screen)` → `skipBtn.ForceClick()`.
- **In-Combat Hand Card Selection (`NPlayerHand.Instance.IsInCardSelection`):**
  - Cards: `NPlayerHand.Instance.ActiveHolders` (`IReadOnlyList<NHandCardHolder>`, each has `holder.CardModel`). Capture holders upfront before clicking (clicking removes them from `ActiveHolders`!).
  - Select: emit `holder.EmitSignal(NCardHolder.SignalName.Pressed, holder)` (calls `NPlayerHand.OnHolderPressed`), then click `_selectModeConfirmButton.ForceClick()` (never auto-completes!). See **Section (i.1)**.
- **Choose-A-Relic (`NChooseARelicSelection`):** `UiHelper.FindAll<NRelicBasicHolder>(screen)` → `ForceClick()`; skip via `NChoiceSelectionSkipButton` (**NOTE:** vanilla bug sets `node.Name = "NChooseACardSelectionScreen"` — match by C# type!).
- **Choose-A-Bundle (`NChooseABundleSelectionScreen`):** `UiHelper.FindAll<NCardBundle>(screen)` → `bundle.Hitbox.ForceClick()`, then `UiHelper.FindFirst<NConfirmButton>(screen)?.ForceClick()`.
- **Rest Site (`NRun.Instance.RestSiteRoom`):**
  - Options: `UiHelper.FindAll<NRestSiteButton>(room)` → `btn.Option.OptionId`, `btn.Option.Title.GetFormattedText()`, `btn.Option.Description.GetFormattedText()`, `btn.Option.IsEnabled`. Click via `btn.ForceClick()`.
  - Proceed: `room.ProceedButton` (`NProceedButton`, check `IsEnabled`).
- **Shop (`NRun.Instance.MerchantRoom`):**
  - Slots are already initialized in `_Ready()` (`room.Inventory.GetAllSlots()`). Open UI via `room.OpenInventory()`. See **Section (i.4)** for `MerchantCardEntry.IsOnSale` and non-blocking purchase of `MerchantCardRemovalEntry` / overlay-spawning relics.
  - Leave/Proceed: if `room.Inventory.IsOpen`, click `UiHelper.FindFirst<NBackButton>(room.Inventory)`; then click `room.ProceedButton`.
- **Treasure Room (`NRun.Instance.TreasureRoom`):**
  - Chest: `room.GetNodeOrNull<NClickableControl>("%Chest")` (private `_chestButton`) → `ForceClick()`.
  - Relics: `UiHelper.FindAll<NTreasureRoomRelicHolder>(room)` where `h.IsEnabled && h.Visible` (`h.Relic.Model` for `RelicModel`) → `ForceClick()`. See **Section (i.4)**.
  - Proceed: `room.ProceedButton`.
- **Game Over (`NGameOverScreen`):**
  - `UiHelper.FindFirst<NGameOverContinueButton>(screen)` (when `IsEnabled`), then `UiHelper.FindFirst<NReturnToMainMenuButton>(screen)` (when `Visible && IsEnabled`), or direct `await NGame.Instance.ReturnToMainMenu()`. See **Section (i.4)**.

### Idle Settlement Detection (`is_idle` & `wait_for_idle`)
Verified from `ActionQueueSet`, `ActionExecutor`, `CombatManager`, `NTransition`, `NMapScreen`, `NPlayerHand`, and `NOverlayStack`:

A state is **idle (`is_idle == true`)** when ALL of the following hold on the Godot main thread:
1. `NGame.Instance != null && NGame.Instance.GameStartupComplete.IsCompleted`
2. `!(NGame.Instance.Transition?.InTransition ?? false)`
3. If `RunManager.Instance.IsInProgress`:
   - `!(NMapScreen.Instance?.IsTraveling ?? false)`
   - **Action queue check:**
     - `var executor = RunManager.Instance.ActionExecutor;`
     - `var queueSet = RunManager.Instance.ActionQueueSet;`
     - Note a **SUBTLETY** when a card/potion pauses for a player choice (e.g., Survivor / Headbutt / Attack Potion): `ActionQueueSet.IsEmpty` is **`false`** while the action is in `GameActionState.GatheringPlayerChoice`, while `ActionExecutor.IsRunning` becomes **`false`** and either `NOverlayStack.Instance.ScreenCount > 0` OR `NPlayerHand.Instance?.IsInCardSelection == true`!
     - Therefore:
       - If an interactive prompt is waiting for the player (`NOverlayStack.Instance?.ScreenCount > 0 || NModalContainer.Instance?.OpenModal != null || NPlayerHand.Instance?.IsInCardSelection == true`), the game IS idle/ready for the next user choice as long as `!(executor?.IsRunning ?? false)`!
       - Otherwise, require `!(executor?.IsRunning ?? false) && (queueSet?.IsEmpty ?? true)`.
   - **Combat turn/animation check** (when `CombatManager.Instance.IsInProgress` and no prompt overlay / hand-selection is open):
     - `!CombatManager.Instance.IsStarting`
     - `!CombatManager.Instance.IsEnding`
     - `!CombatManager.Instance.EndingPlayerTurnPhaseOne && !CombatManager.Instance.EndingPlayerTurnPhaseTwo`
     - `!CombatManager.Instance.PlayerActionsDisabled`
     - `!CombatManager.Instance.IsExecutingCardOrPotionEffect(me)`
     - `cs.CurrentSide == CombatSide.Player && me.PlayerCombatState?.Phase == PlayerTurnPhase.Play`
     - `!(NPlayerHand.Instance?.InCardPlay ?? false)`
- **`wait_for_idle` loop:** After dispatching an action, wait at least 2–3 Godot process frames (`await NGame.Instance.AwaitProcessFrame()` or `Task.Delay(50)` via main-thread poll) so async `GameAction`s / room transitions / rewards overlays have begun, then poll `IsIdle()` until it stays `true` for ~2 consecutive checks (~100ms stability window) or `timeout_ms` elapses.

---

## (h) Combat Richness: Orbs, Allies/Pets, Card Extras, Relic Status & Incoming Damage

**Namespaces:** `MegaCrit.Sts2.Core.Entities.Orbs`, `MegaCrit.Sts2.Core.Models`, `MegaCrit.Sts2.Core.Entities.Creatures`, `MegaCrit.Sts2.Core.Entities.Cards`, `MegaCrit.Sts2.Core.Entities.Relics`, `MegaCrit.Sts2.Core.Entities.Enchantments`, `MegaCrit.Sts2.Core.MonsterMoves.Intents`

### Orbs (Defect)
- `OrbQueue? oq = me.PlayerCombatState?.OrbQueue;`
  - `oq.Capacity` (`int`, max `10`), `oq.Orbs` (`IReadOnlyList<OrbModel>`).
- Per `OrbModel orb`:
  - `orb.Id` (`ModelId`), `orb.Title.GetFormattedText()`
  - `orb.PassiveVal` (`decimal`), `orb.EvokeVal` (`decimal`)
  - `orb.HasSmartDescription` (`bool`), `orb.SmartDescription` (`LocString`), `orb.Description` (`LocString`)
  - **Formatting active orb description** (exact pattern from `OrbModel.HoverTips` — `SmartDescription` does NOT pre-bind variables!):
    ```csharp
    LocString desc = (orb.HasSmartDescription && orb.IsMutable) ? orb.SmartDescription : orb.Description;
    if (orb.HasSmartDescription && orb.IsMutable)
    {
        desc.Add("energyPrefix", orb.Owner.Character.CardPool.Title);
        desc.Add("Passive", orb.PassiveVal);
        desc.Add("Evoke", orb.EvokeVal);
    }
    string text = desc.GetFormattedText();
    ```

### Allies & Pets (Necrobinder Osty / Summons)
- `CombatState.Allies` (`IReadOnlyList<Creature>`), `CombatState.PlayerCreatures` (`IReadOnlyList<Creature>`), `PlayerCombatState.Pets` (`IReadOnlyList<Creature>`).
- `Player`: `me.Osty` (`Creature?`), `me.IsOstyAlive` (`bool`), `me.IsOstyMissing` (`bool`).
- `Creature`: `c.IsPlayer` (`bool`), `c.IsMonster` (`bool`), `c.IsPet` (`bool`), `c.PetOwner` (`Player?`), `c.Pets` (`IReadOnlyList<Creature>`), `c.CombatId` (`uint?`), `c.ModelId` (`ModelId?`), `c.Name`, `c.CurrentHp`, `c.MaxHp`, `c.Block`, `c.IsAlive`, `c.IsHittable`, `c.Powers`.

### CardModel Extras (`StarCost`, `Keywords`, `Enchantment`, `Affliction`, `CanPlay`)
- **Star cost (Regent):** `card.CurrentStarCost` (`int`), `card.GetStarCostWithModifiers()` (`int`), `card.HasStarCostX` (`bool`).
- **Keywords:** `card.Keywords` (`IReadOnlySet<CardKeyword>` — `.Select(k => k.ToString())`).
- **Enchantment:** `EnchantmentModel? ench = card.Enchantment;`
  - `ench.Id`, `ench.Title.GetFormattedText()`, `ench.DynamicDescription.GetFormattedText()`, `ench.Amount` (`int`), `ench.DisplayAmount` (`int`), `ench.ShowAmount` (`bool`), `ench.Status` (`EnchantmentStatus`).
- **Affliction:** `AfflictionModel? aff = card.Affliction;`
  - `aff.Id`, `aff.Title.GetFormattedText()`, `aff.DynamicDescription.GetFormattedText()`, `aff.Amount` (`int`).
- **Playability & Preventer:**
  - `bool canPlay = card.CanPlay(out UnplayableReason reason, out AbstractModel? preventer);`
  - `preventer?.Id.ToString()` gives the exact card/power/relic/affliction blocking play (e.g. `POWER.ENTANGLED` or `RELIC.VELVET_CHOKER`).
- **`CardModel.IsValidTarget(Creature? target)` vs `PotionModel.IsValidTarget(Creature? target)`:**
  - `CardModel.IsValidTarget`:
    - If `target == null`: returns `TargetType != TargetType.AnyEnemy && TargetType != TargetType.AnyAlly`.
    - If `target != null`: ONLY returns `true` for `TargetType.AnyEnemy` (opposite side) or `TargetType.AnyAlly` (same side); returns **`false`** for `TargetType.Self`, `TargetType.AnyPlayer`, `TargetType.AllEnemies`, `TargetType.Osty`, `TargetType.None`!
  - `PotionModel.IsValidTarget`:
    - `TargetType.Self`: requires `target == Owner.Creature`.
    - `TargetType.AnyPlayer`: requires `target != null && target.IsPlayer`.
    - `TargetType.AnyAlly`: requires `target != null && target.Side == Owner.Creature.Side && target != Owner.Creature`.
    - `TargetType.AnyEnemy`: requires `target != null && target.Side != Owner.Creature.Side`.

### RelicModel Extras
- `relic.IsUsedUp` (`bool`), `relic.ShowCounter` (`bool`), `relic.DisplayAmount` (`int`), `relic.Status` (`RelicStatus`), `relic.IsWax` (`bool`), `relic.IsMelted` (`bool`), `relic.IsStackable` (`bool`).

### Incoming Damage Calculation (`combat.incoming_damage`)
- All enemy attacking intents (`SingleAttackIntent`, `MultiAttackIntent`, `DeathBlowIntent`) inherit `MegaCrit.Sts2.Core.MonsterMoves.Intents.AttackIntent`.
- `AttackIntent.GetSingleDamage(IEnumerable<Creature> targets, Creature owner)` already invokes `Hook.ModifyDamage(...)` (Strength, Weak, Vulnerable, Intangible, powers, relics), and `GetTotalDamage(targets, owner)` multiplies by `Repeats` on `MultiAttackIntent`:
  ```csharp
  int incomingDamage = 0;
  var targets = cs.PlayerCreatures;
  foreach (Creature enemy in cs.Enemies)
  {
      if (!enemy.IsAlive) continue;
      var intents = enemy.Monster?.NextMove?.Intents;
      if (intents == null) continue;
      foreach (var intent in intents)
          if (intent is AttackIntent atk)
              incomingDamage += atk.GetTotalDamage(targets, enemy);
  }
  ```

---

## (i) Complete Overlays, Hand Selection & Non-Combat Rooms (Exact Fields, Signals & Flows)

### 1. In-Combat Hand Selection (`NPlayerHand`)
- **Public state:** `NPlayerHand.Instance.IsInCardSelection` (`bool`), `CurrentMode` (`NPlayerHand.Mode`: `None=0, Play=1, SimpleSelect=2, UpgradeSelect=3`), `ActiveHolders` (`IReadOnlyList<NHandCardHolder>`).
- **Private fields (reflection):**
  - `_prefs` (`CardSelectorPrefs`: `Prompt` (`LocString`), `MinSelect` (`int`), `MaxSelect` (`int`), `RequireManualConfirmation` (`bool`), `Cancelable` (`bool`))
  - `_selectedCards` (`List<CardModel>`)
  - `_selectModeConfirmButton` (`NConfirmButton`, child node `"%SelectModeConfirmButton"`)
  - `_selectedHandCardContainer` (`NSelectedHandCardContainer`)
  - `_currentSelectionFilter` (`Func<CardModel, bool>?`)
- **Selection gotchas:**
  - Emitting `holder.EmitSignal(NCardHolder.SignalName.Pressed, holder)` calls `SelectCardInSimpleMode` or `SelectCardInUpgradeMode`, which **removes `holder` from `ActiveHolders`** into `_selectedHandCardContainer` (or upgrade preview), adds `holder.CardModel` to `_selectedCards`, and calls `RefreshSelectModeConfirmButton()`.
  - **Capture `NHandCardHolder` references upfront** before iterating indices, because each click mutates `ActiveHolders`!
  - Even when `_selectedCards.Count == _prefs.MaxSelect`, `NPlayerHand` does **NOT** auto-complete — you MUST click `_selectModeConfirmButton.ForceClick()` once `_selectedCards.Count >= _prefs.MinSelect`!
  - Canceling (when `_prefs.Cancelable`): call `CancelHandSelectionIfNecessary()` or check if `Cancel` button exists; note `_selectModeConfirmButton` is enabled when `MinSelect == 0` too (so confirming with 0 cards skips when `MinSelect == 0`).

### 2. All 5 Grid Card-Select Screens (`NCardGridSelectionScreen` Subclasses)
- **Shared base `NCardGridSelectionScreen` (protected fields):**
  - `_grid` (`NCardGrid`, node `"%CardGrid"`), `_cards` (`IReadOnlyList<CardModel>`), `_completionSource` (`TaskCompletionSource<IEnumerable<CardModel>>`).
  - `_grid.Connect(NCardGrid.SignalName.HolderPressed, h => OnCardClicked(h.CardModel))` — **ALL 5 screens** accept card clicks via **`_grid.EmitSignal(NCardGrid.SignalName.HolderPressed, holder)`** (where `holder` comes from `_grid.CurrentlyDisplayedCardHolders` — `IEnumerable<NGridCardHolder>`).
  - Every subclass stores private `_prefs` (`CardSelectorPrefs`) and private `_selectedCards` (`HashSet<CardModel>`).
- **Per-screen exact buttons & preview flow:**

| Screen | Main Confirm Field / Node | Preview Container(s) | Preview Confirm / Cancel | Close / Cancel (`_prefs.Cancelable`) | Auto-Advance Behavior |
|---|---|---|---|---|---|
| `NSimpleCardSelectScreen` | `_confirmButton` (`%Confirm`) | None | None | None (confirm 0 if `MinSelect==0`) | If `!_prefs.RequireManualConfirmation && _selectedCards.Count >= _prefs.MaxSelect`, completes immediately! |
| `NDeckCardSelectScreen` | `_confirmButton` (`%Confirm`, enabled iff `MinSelect != MaxSelect && count >= MinSelect` -> opens preview) | `_previewContainer` (`%PreviewContainer`) | `_previewConfirmButton` (`%PreviewConfirm`), `_previewCancelButton` (`%PreviewCancel`) | `_closeButton` (`%Close`) | Selecting `MaxSelect` auto-opens `_previewContainer`; click `_previewConfirmButton.ForceClick()` to finish. |
| `NDeckUpgradeSelectScreen` | None (only preview confirms!) | Single (`MaxSelect==1`): `_upgradeSinglePreviewContainer` (`%UpgradeSinglePreviewContainer`); Multi: `_upgradeMultiPreviewContainer` (`%UpgradeMultiPreviewContainer`) | Single: `_singlePreviewConfirmButton` (child `"Confirm"`), `_singlePreviewCancelButton` (`"Cancel"`); Multi: `_multiPreviewConfirmButton` (`"Confirm"`), `_multiPreviewCancelButton` (`"Cancel"`) | `_closeButton` (`%Close`) | Selecting `MaxSelect` auto-opens single or multi preview; click its Confirm button to finish. |
| `NDeckTransformSelectScreen` | `_confirmButton` (node `"Confirm"`, NOT `%Confirm`!) | `_previewContainer` (`%PreviewContainer`) | `_previewConfirmButton` (child `"Confirm"`), `_previewCancelButton` (child `"Cancel"`) | `_closeButton` (`%Close`) | Selecting `MaxSelect` auto-opens `_previewContainer`; clicking main `_confirmButton` opens preview if `RequireManualConfirmation`, else completes directly. |
| `NDeckEnchantSelectScreen` | `_confirmButton` (node `"Confirm"`, enabled iff `MinSelect != MaxSelect && count >= MinSelect` -> opens preview) | Single (`MaxSelect==1`): `_enchantSinglePreviewContainer` (`%EnchantSinglePreviewContainer`); Multi: `_enchantMultiPreviewContainer` (`%EnchantMultiPreviewContainer`) | Single: `_singlePreviewConfirmButton` (`"Confirm"`), `_singlePreviewCancelButton` (`"Cancel"`); Multi: `_multiPreviewConfirmButton` (`"Confirm"`), `_multiPreviewCancelButton` (`"Cancel"`) | `_closeButton` (`%Close`) | Selecting `MaxSelect` auto-opens single or multi preview; click its Confirm button to finish. |

### 3. Row Card / Relic Choice Overlays
- **`NCardRewardSelectionScreen`:**
  - Private fields: `_options` (`IReadOnlyList<CardCreationResult>`), `_extraOptions` (`IReadOnlyList<CardRewardAlternative>`), `_cardRow` (`UI/CardRow`), `_rewardAlternativesContainer` (`UI/RewardAlternatives`).
  - Cards: `_cardRow.GetChildren().OfType<NGridCardHolder>()` -> `holder.EmitSignal(NCardHolder.SignalName.Pressed, holder)`.
  - Alternatives (`CardRewardAlternative`): `OptionId` (`"Skip"`, `"REROLL"`, Singing Bowl, Pael's Wing, etc.), `Title.GetFormattedText()`, `AfterSelected` (`PostAlternateCardRewardAction`). Mapped 1:1 with `_rewardAlternativesContainer.GetChildren().OfType<NCardRewardAlternativeButton>()` -> click via `altBtn.ForceClick()`.
- **`NChooseACardSelectionScreen`** (in-combat card generators like Attack Potion / Discovery):
  - Private fields: `_cards` (`IReadOnlyList<CardModel>`), `_cardRow` (`"CardRow"`), `_skipButton` (`NChoiceSelectionSkipButton`, `"SkipButton"`), `_canSkip` (`bool`), `_openedTicks` (`ulong`).
  - **CRITICAL 350ms GUARD (`SelectHolder`):** Ignores `Pressed` while `Time.GetTicksMsec() - _openedTicks <= 350`! Wait until >350ms elapsed (or zero `_openedTicks` via reflection if needed) before emitting `holder.EmitSignal(NCardHolder.SignalName.Pressed, holder)`. Skip via `_skipButton.ForceClick()` when `_canSkip`.
- **`NChooseARelicSelection`** (out-of-combat relic choice, e.g. Jewelry Box):
  - **VANILLA BUG:** `ShowScreen` sets `node.Name = "NChooseACardSelectionScreen"`! Always inspect via C# type (`screen is NChooseARelicSelection`), NEVER node `.Name`!
  - `_relicRow` (`"RelicRow"`) holds `NRelicBasicHolder`s (`holder.Relic.Model`) connected to `NClickableControl.SignalName.Released` -> `holder.ForceClick()`. Skip via `_skipButton.ForceClick()`.

### 4. Non-Combat Rooms & Map / Game Over
- **`NMerchantRoom` & `NMerchantInventory`:**
  - `Inventory.Initialize(Room.GetLocalInventory(), _dialogue)` runs in `NMerchantRoom._Ready()`, so `room.Inventory.GetAllSlots()` works even BEFORE `room.OpenInventory()`.
  - `room.OpenInventory()` disables `ProceedButton` and `MerchantButton`, sets `Inventory.IsOpen = true`, enables `_backButton`.
  - `MerchantCardEntry.IsOnSale` (`bool`) marks half-off/discounted cards.
  - **Async purchase trap (`MerchantCardRemovalEntry` & overlay-spawning relics):** `slot.Entry.OnTryPurchaseWrapper(room.Inventory.Inventory)` awaits until the spawned card-select/reward overlay completes! Dispatch via `TaskHelper.RunSafely(...)` (or `Task.WhenAny` with overlay-opened check) rather than awaiting to completion on the HTTP request!
  - Leaving: if `room.Inventory.IsOpen`, click `_backButton` (`UiHelper.FindFirst<NBackButton>(room.Inventory)`), which emits `InventoryClosed` and re-enables `room.ProceedButton`; then click `room.ProceedButton.ForceClick()` (note: first time on a fresh profile may trigger `MerchantFtueCheck()`).
- **`NRestSiteRoom` & `RestSiteOption`:**
  - 9 built-in subclasses: `HealRestSiteOption` (`"HEAL"`), `SmithRestSiteOption` (`"SMITH"`), `DigRestSiteOption`, `LiftRestSiteOption`, `CloneRestSiteOption`, `CookRestSiteOption`, `HatchRestSiteOption`, `KindleRestSiteOption`, `MendRestSiteOption`.
  - `room.Options` (`IReadOnlyList<RestSiteOption>`), buttons are `NRestSiteButton` in `_choicesContainer` (`btn.Option`). Clicking `SMITH` pushes `NDeckUpgradeSelectScreen`. After selection VFX completes, `room.ProceedButton` becomes enabled -> `ForceClick()` opens `NMapScreen`.
- **`NTreasureRoom` & `NTreasureRoomRelicCollection`:**
  - Private fields on `NTreasureRoom`: `_chestButton` (`NTreasureButton`, node `"%Chest"`), `_relicCollection` (`NTreasureRoomRelicCollection`, `"%RelicCollection"`), `_hasChestBeenOpened` (`bool`), `_isRelicCollectionOpen` (`bool`).
  - Flow:
    1. Click `_chestButton.ForceClick()` (when `!_hasChestBeenOpened`).
    2. Wait until `_isRelicCollectionOpen` and `NTreasureRoomRelicHolder`s (`_relicCollection.SingleplayerRelicHolder` or `_holdersInUse` where `h.Visible && h.IsEnabled`) appear.
    3. Pick relic via `holder.ForceClick()` (or `RunManager.Instance.TreasureRoomRelicSynchronizer.PickRelicLocally(holder.Index)`).
    4. Once `room.ProceedButton.IsEnabled`, click `room.ProceedButton.ForceClick()` -> opens `NMapScreen`.
- **`NMapScreen` Open / Close:**
  - Open (exact `NTopBarMapButton.OnRelease` pattern):
    ```csharp
    NCapstoneContainer.Instance?.Close();
    NMapScreen.Instance?.Open(isOpenedFromTopBar: true);
    ```
    (Note: `Open()` pauses `CombatManager` in singleplayer and sets `NMapScreen.Instance.IsOpen = true`.)
  - Close: `NMapScreen.Instance?.Close(animateOut: false);` (unpauses `CombatManager` in singleplayer and sets `IsOpen = false`).
  - No `NBossTreasureRoom` or `NActTransition` screen classes exist in `v0.111.1`; act transitions run inside `RunManager.EnterNextAct()`.
- **`NGameOverScreen` (`game_over` / `victory`):**
  - Step 1: `_continueButton` (`NGameOverContinueButton`) -> `ForceClick()` calls `OpenSummaryScreen()` (runs summary animations).
  - Step 2: once `_mainMenuButton` (`NReturnToMainMenuButton`) is `Visible && IsEnabled`, `ForceClick()` calls `OnMainMenuButtonPressed()` (note: if new epochs were discovered it opens `NTimelineScreen` instead of main menu).
  - Direct clean exit to main menu (guaranteed no timeline detour): `await NGame.Instance.ReturnToMainMenu();` (fades out, preloads main menu assets, calls `RunManager.Instance.CleanUp()`, loads main menu).

---

## (j) Isolated Run Snapshots (Zero Writes to Real `current_run.save`)

**Namespaces:** `MegaCrit.Sts2.Core.Runs`, `MegaCrit.Sts2.Core.Saves`, `MegaCrit.Sts2.Core.Saves.Runs`, `MegaCrit.Sts2.Core.Multiplayer.Game`, `MegaCrit.Sts2.Core.Multiplayer.Game.Lobby`, `MegaCrit.Sts2.Core.Multiplayer.Game.PeerInput`

### Saving an Isolated Snapshot
```csharp
// Pass preFinishedRoom: null to snapshot at room-entry boundary (reloading restarts current room/combat from Turn 1 with exact HP, gold, deck, relics, potions, map & RNG).
// If currently in a post-combat/finished room where pre-finished state should be preserved, pass RunManager.Instance.DebugOnlyGetState()?.CurrentRoom if appropriate (or null to replay the room).
SerializableRun save = RunManager.Instance.ToSave(preFinishedRoom: null);
string json = JsonSerializationUtility.ToJson<SerializableRun>(save);
File.WriteAllText(snapshotPath, json);
```

### Loading an Isolated Snapshot (CRITICAL TRAP AVOIDED!)
- **DO NOT call `RunManager.Instance.SetUpSavedSingleplayer(state, save)`!** It calls `await SaveManager.Instance.IncrementNumReloads(save, NetGameType.Singleplayer)`, which **OVERWRITES THE USER'S REAL `current_run.save` ON DISK** and passes `shouldSave: true`!
- **Safe zero-disk-write reload sequence (on Godot main thread):**
  ```csharp
  string json = File.ReadAllText(snapshotPath);
  ReadSaveResult<SerializableRun> parsed = JsonSerializationUtility.FromJson<SerializableRun>(json);
  if (!parsed.Success || parsed.SaveData == null) throw new InvalidOperationException(parsed.ErrorMessage);
  SerializableRun save = parsed.SaveData;

  RunState runState = RunState.FromSerializable(save);
  RunManager rm = RunManager.Instance;
  rm.CleanUp();

  // Replicate SetUpSavedSingleplayer WITHOUT IncrementNumReloads and WITH shouldSave: false!
  var bf = BindingFlags.Instance | BindingFlags.NonPublic;
  typeof(RunManager).GetProperty("State", bf)!.SetValue(rm, runState);

  INetGameService net = new NetSingleplayerGameService();
  var sync = new PeerInputSynchronizer(net);
  typeof(RunManager).GetMethod("InitializeShared", bf)!.Invoke(rm, new object?[]
  {
      net, sync, /* shouldSave: */ false,
      save.DailyTime, save.StartTime, save.RunTime, save.WinTime, save.NumReloads
  });
  var lobbyPlayers = new List<RunLobbyPlayer>
  {
      new RunLobbyPlayer { id = net.NetId, isModded = net.LocalVersion.IsModded() }
  };
  typeof(RunManager).GetMethod("InitializeRunLobby", bf)!.Invoke(rm, new object[] { net, runState, lobbyPlayers });
  typeof(RunManager).GetMethod("InitializeSavedRun", bf)!.Invoke(rm, new object[] { save });

  NGame.Instance!.ReactionContainer.InitializeNetworking(new NetSingleplayerGameService());
  await NGame.Instance.LoadRun(runState, save.PreFinishedRoom);
  await NGame.Instance.Transition.FadeIn();
  ```
- **Exact behavior & caveat:** `NGame.LoadRun` calls `PreloadManager.LoadRunAssets`, `LoadActAssets`, `RunManager.Instance.Launch()`, `RootSceneContainer.SetCurrentScene(NRun.Create(runState))`, `GenerateMap()`, and `LoadIntoLatestMapCoord(AbstractRoom.FromSerializable(preFinishedRoom, runState))` (which calls `EnterMapCoordInternal(..., saveGame: false)`). Because `SerializableRun` does not store mid-combat hands/enemy HP, reloading a snapshot saved mid-combat restarts that combat room from Turn 1 with the exact saved player stats, deck, relics, potions, map, and RNG.

---

## (k) Spine Animation Listing & UI Bounds

**Namespaces:** `MegaCrit.Sts2.Core.Bindings.MegaSpine`, `Godot`

### GC-Safe Listing of All Available Spine Animations
- `MegaSprite` wraps a `GodotObject` (`SpineSprite`) via `MegaSpineBinding` (which calls `GC.KeepAlive(BoundObject)` on every native call).
- **Do NOT dispose** `MegaSprite`, `MegaSkeleton`, or `MegaSkeletonDataResource` — they wrap scene-owned Godot objects (only transient `MegaTrackEntry` instances are owned/disposable, and `GetCurrentAnimationName`/`GetQueuedAnimationNames` already handle that).
- **Exact listing snippet:**
  ```csharp
  var sprite = new MegaSprite(Variant.From(node));
  if (sprite.IsAnimationStateReady())
  {
      MegaSkeleton? skel = sprite.GetSkeleton();
      MegaSkeletonDataResource? data = skel?.GetData();
      IReadOnlyList<string> allAnimations = data?.GetAnimationNames() ?? Array.Empty<string>();
      string? currentAnim = sprite.GetCurrentAnimationName(0);
      IReadOnlyList<string> queuedAnims = sprite.GetQueuedAnimationNames(0);
      // Optional Spine bounding box: Rect2 bounds = skel.GetBounds();
      // Playing an animation safely:
      // if (data?.HasAnimation(animName) == true)
      //     sprite.TryGetAnimationState()?.SetAnimation(animName, loop: true, trackId: 0);
  }
  ```
  - Verified `MegaSkeletonDataResource` methods: `GetAnimationNames()` (`IReadOnlyList<string>`), `HasAnimation(string name)` (`bool`), `FindAnimation(string name)` (`MegaAnimation?`), `GetAnimations()` (`IEnumerable<MegaAnimation>`), `GetSkinNames()`, `GetSlotNames()`, `GetBoneNames()`.
- **UI Bounds for Cropped Screenshots:**
  - `Control c`: `Rect2 rect = c.GetGlobalRect();` -> `rect.Position.X`, `rect.Position.Y`, `rect.Size.X`, `rect.Size.Y` (in viewport pixel space matching `Viewport.GetTexture().GetImage()`).
  - `Node2D n2d`: `Vector2 pos = n2d.GlobalPosition;` (or `n2d.GetGlobalTransformWithCanvas().Origin` for viewport-space screen coordinates!).

---

## (l) Localization Validation & Mod Diagnostics

**Namespaces:** `MegaCrit.Sts2.Core.Localization`, `MegaCrit.Sts2.Core.Modding`

### `ModManager.Mods` & `Mod` Fields
- `ModManager.Mods` (`IReadOnlyList<Mod>`):
  - `mod.manifest` (`ModManifest`: `id`, `name`, `author`, `description`, `version`, `hasPck`, `hasDll`, `dependencies`, `affectsGameplay`)
  - `mod.state` (`ModLoadState`: `NotLoaded`, `Loaded`, `Failed`, `Disabled` — check `.ToString()`)
  - `mod.modSource` (`ModSource`), `mod.path` (`string`), `mod.version` (`SemanticVersion`)
  - `mod.assemblies` (`List<Assembly>`)
  - `mod.errors` (`List<LocString>?` — format each entry via `err.GetFormattedText()`!)
- `ModManager.State` (`ModManagerState`), `ModManager.GetLoadedMods()` (`IEnumerable<Mod>`).

### `LocManager`, `LocTable`, `LocString` & `LocValidator`
- `LocManager.Instance`:
  - `Language` (`string`, 3-letter locale code e.g. `"eng"`, `"zhs"`)
  - `ValidationErrors` (`IReadOnlyList<LocValidationError>`)
  - `GetTable(string tableName)` -> `LocTable`
- `LocTable`:
  - `HasEntry(string key)` (`bool` — checks current locale + English fallback)
  - `IsLocalKey(string key)` (`bool` — checks current locale ONLY, without English fallback!)
  - `GetRawText(string key)` (`string` — throws `LocException` if missing from both current locale and fallback!)
  - `Keys` (`IReadOnlyCollection<string>`)
- `LocString`:
  - `LocTable` (`string`), `LocEntryKey` (`string`), `Exists()` (`bool`), `GetRawText()` (`string`), `GetFormattedText()` (`string`).
- **CRITICAL SILENT-FAILURE BEHAVIOR in `LocManager.SmartFormat`:**
  - When `TestMode.IsOn == false` (normal game), `LocString.GetFormattedText()` catches `SmartFormat.Core.Formatting.FormattingException` and `SmartFormat.Core.Parsing.ParsingErrors`, logs `Log.Error("Localization formatting error! ...")`, and **silently returns raw unformatted text** instead of throwing!
- **3-Layer Localization Diagnostic Check (for `GET /mod/diagnose`):**
  1. **Missing key / fallback check:** `!locString.Exists()` -> `missing_key` error; `locString.Exists() && !LocManager.Instance.GetTable(locString.LocTable).IsLocalKey(locString.LocEntryKey)` -> optional `english_fallback` warning when language != `"eng"`.
  2. **SmartFormat syntax check:** `LocValidator.ValidateFormatString(rawText, out string? syntaxError)` (public static in `MegaCrit.Sts2.Core.Localization`!) -> catches malformed braces/selectors/pluralization syntax!
  3. **Runtime format check:** Inspect `LocManager.Instance.ValidationErrors`, AND capture `Log.Error` count (or check formatted output from `GetFormattedText()` / `card.GetDescriptionForPile(PileType.None)` / `relic.DynamicDescription.GetFormattedText()` / `power.GetDumbHoverTip().Description`) — if `rawText` contains `{` and `GetFormattedText()` either triggered a `"Localization formatting error!"` log or still contains unresolved `{Identifier}` tokens (outside BBCode `[...]`), report `format_error`!

---

## (m) v0.3.0 Bridge APIs: Event History, Co-op State, Godot 4.5.1 Perf & Harmony Introspection

**Namespaces:** `MegaCrit.Sts2.Core.Combat`, `MegaCrit.Sts2.Core.Combat.History`, `MegaCrit.Sts2.Core.Combat.History.Entries`, `MegaCrit.Sts2.Core.Runs`, `MegaCrit.Sts2.Core.Runs.History`, `MegaCrit.Sts2.Core.Context`, `Godot`, `HarmonyLib`

### 1. `CombatManager.Instance.History` (`CombatHistory` & 17 Entry Subclasses)
- `CombatManager.Instance.History` (`MegaCrit.Sts2.Core.Combat.History.CombatHistory`):
  - `public event Action Changed`
  - `public IEnumerable<CombatHistoryEntry> Entries { get; }` (backed by `private readonly List<CombatHistoryEntry> _entries`)
  - `public IEnumerable<CardPlayStartedEntry> CardPlaysStarted { get; }`
  - `public IEnumerable<CardPlayFinishedEntry> CardPlaysFinished { get; }`
  - **CRITICAL TRAP in `CombatHistory.Clear()`:** `Clear()` clears `_entries` AND invokes `Changed?.Invoke()`! Any incremental recorder tracking `_lastRecordedCount` MUST reset `_lastRecordedCount = 0` whenever `count < _lastRecordedCount` so entries in subsequent combats are never skipped!
- Base class `MegaCrit.Sts2.Core.Combat.History.CombatHistoryEntry` *(note: in `.History`, NOT `.History.Entries`!)*:
  - Public: `Creature Actor`, `CombatHistory History`, `string HumanReadableString`, `string Description`, `bool HappenedThisTurn(ICombatState state)`, `bool HappenedLastPlayerTurn(Player player)`.
  - **NOTE:** `RoundNumber` (`int`) and `CurrentSide` (`CombatSide`) are **`private` properties** on `CombatHistoryEntry`! Capture round/side live inside `Changed` from `CombatManager.Instance.DebugOnlyGetState()` (or via `BindingFlags.Instance | BindingFlags.NonPublic`).
- All **17 concrete subclasses** in `MegaCrit.Sts2.Core.Combat.History.Entries`:
  1. `BlockGainedEntry`: `int Amount`, `Creature Receiver`, `ValueProp Props`, `CardPlay? CardPlay`
  2. `CardAfflictedEntry`: `CardModel Card`, `AfflictionModel Affliction`
  3. `CardDiscardedEntry`: `CardModel Card`
  4. `CardDrawnEntry`: `CardModel Card`, `bool FromHandDraw`
  5. `CardExhaustedEntry`: `CardModel Card`
  6. `CardGeneratedEntry`: `CardModel Card`, `Player? Creator`
  7. `CardPlayStartedEntry`: `CardPlay CardPlay` (`Card`, `Player`, `Target`, `ResultPile`, `Resources`, `IsAutoPlay`, `PlayIndex`, `PlayCount`)
  8. `CardPlayFinishedEntry`: `CardPlay CardPlay`, `bool WasEthereal`
  9. `CreatureAttackedEntry`: `IReadOnlyList<DamageResult> DamageResults` (`DamageResult`: `Receiver`, `Props`, `BlockedDamage`, `UnblockedDamage`, `OverkillDamage`, `TotalDamage`, `WasBlockBroken`, `WasFullyBlocked`, `WasTargetKilled`)
  10. `DamageReceivedEntry`: `DamageResult Result`, `Creature Receiver`, `Creature? Dealer`, `CardModel? CardSource`
  11. `EnergySpentEntry`: `int Amount`
  12. `MonsterPerformedMoveEntry`: `MonsterModel Monster`, `MoveState Move`, `IEnumerable<Creature> Targets`
  13. `OrbChanneledEntry`: `OrbModel Orb`
  14. `PotionUsedEntry`: `PotionModel Potion`, `Creature? Target`
  15. `PowerReceivedEntry`: `PowerModel Power`, `decimal Amount`, `Creature? Applier`
  16. `StarsModifiedEntry`: `int Amount`
  17. `SummonedEntry`: `int Amount`

### 2. `CombatManager` Lifecycle Events (Exact Delegate Signatures)
- `public event Action<CombatState> CombatSetUp`
- `public event Action<CombatState> CombatBegan`
- `public event Action<CombatRoom> CombatEnded` *(parameter is `CombatRoom`, NOT `CombatState`!)*
- `public event Action<CombatRoom> CombatWon` *(parameter is `CombatRoom`, NOT `CombatState`!)*
- `public event Action<CombatState> CreaturesChanged`
- `public event Action<CombatState> TurnStarted`
- `public event Action<CombatState> TurnEnded`
- `public event Action<Player, bool> PlayerEndedTurn` *(2nd arg = `canBackOut`)*
- `public event Action<Player> PlayerUnendedTurn`
- `public event Action<CombatState> AboutToSwitchToEnemyTurn`
- `public event Action<CombatState> PlayerActionsDisabledChanged`
- Also `CombatManager.Instance.CurrentCombatId` (`CombatId?`).

### 3. `RunState.MapPointHistory` & Co-op `RunState.Players`
- `RunState.MapPointHistory`: `IReadOnlyList<IReadOnlyList<MapPointHistoryEntry>>` (outer index = act index, inner index = floor within act).
- `MapPointHistoryEntry` (`MegaCrit.Sts2.Core.Runs.History`):
  - `MapPointType MapPointType`, `List<MapPointRoomHistoryEntry> Rooms`, `List<PlayerMapPointHistoryEntry> PlayerStats`, `PlayerMapPointHistoryEntry GetEntry(ulong playerId)`.
- `MapPointRoomHistoryEntry` (`MegaCrit.Sts2.Core.Runs.History`):
  - `RoomType RoomType`, `ModelId? ModelId`, `List<ModelId> MonsterIds`, `int TurnsTaken`.
- `PlayerMapPointHistoryEntry` (`MegaCrit.Sts2.Core.Runs` — *note namespace!*):
  - `PlayerId`, `GoldGained`, `GoldSpent`, `GoldLost`, `CurrentGold`, `CurrentHp`, `MaxHp`, `DamageTaken`, `HpHealed`, `MaxHpGained`, `MaxHpLost`, `CardsGained`, `CardsRemoved`, `UpgradedCards`, `RestSiteChoices`, `BoughtRelics`, `BoughtPotions`, `BoughtColorless`, `EventChoices`, `CardChoices`, `RelicChoices`, `PotionChoices`, `PotionUsed`, `PotionDiscarded`.
- Co-op player state (`RunState.Players` — `IReadOnlyList<Player>`):
  - `bool isMultiplayer = runState.Players.Count > 1;`
  - `int localPlayerIndex = runState.GetPlayerSlotIndex(LocalContext.GetMe(runState));`
  - Per `Player p`: `p.NetId`, `p.Character.Id`, `p.Character.Title.GetFormattedText()`, `p.Creature.CurrentHp`, `p.Creature.MaxHp`, `p.Creature.Block`, `p.Creature.IsAlive`, `p.Gold`, `isLocal = LocalContext.IsMe(p)`, and during combat `endedTurn = CombatManager.Instance.IsInProgress && CombatManager.Instance.IsPlayerReadyToEndTurn(p)`.

### 4. Godot 4.5.1 `Performance.Monitor` & `SceneTree` Pause / Frame-Stepping
- `Godot.Performance.GetMonitor(Performance.Monitor monitor)` -> `double`:
  - Verified enum members: `TimeFps`, `TimeProcess` *(seconds -> `* 1000.0` for ms)*, `TimePhysicsProcess` *(seconds -> `* 1000.0` for ms)*, `MemoryStatic`, `MemoryStaticMax`, `ObjectCount`, `ObjectResourceCount`, `ObjectNodeCount`, `ObjectOrphanNodeCount`, `RenderTotalObjectsInFrame`, `RenderTotalPrimitivesInFrame`, `RenderTotalDrawCallsInFrame`, `RenderVideoMemUsed`, `RenderTextureMemUsed`, `RenderBufferMemUsed`.
- Pause / frame-stepping (`Godot.SceneTree` & `Godot.Node`):
  - `Node.ProcessModeEnum.Always` (`= 3`) — attach a helper `Node` with `ProcessMode = Node.ProcessModeEnum.Always` to `tree.Root` so `CallDeferred` / `_Process` continue executing when `tree.Paused = true`.
  - `SceneTree.Paused` (`bool`), `SceneTree.GetFrame()` (`long`), `SceneTree.SignalName.ProcessFrame` (`event Action ProcessFrame`).

### 5. `0Harmony.dll` Live Patch Introspection (`HarmonyLib`)
- `IEnumerable<MethodBase> methods = Harmony.GetAllPatchedMethods();`
- `Patches? info = Harmony.GetPatchInfo(method);`
- `HarmonyLib.Patches`:
  - Public readonly **fields**: `Prefixes`, `Postfixes`, `Transpilers`, `Finalizers`, `InnerPrefixes`, `InnerPostfixes` (`ReadOnlyCollection<Patch>`).
  - Public **property**: `Owners` (`ReadOnlyCollection<string>`).
- `HarmonyLib.Patch`:
  - Public readonly **fields**: `owner` (`string`), `priority` (`int`), `index` (`int`), `before` (`string[]`), `after` (`string[]`).
  - Public **property**: `PatchMethod` (`MethodInfo`).

---

## (n) v0.4.0 Co-op / Local ENet Lobby & Synchronizer APIs

**Namespaces:** `MegaCrit.Sts2.Core.Multiplayer`, `MegaCrit.Sts2.Core.Multiplayer.Connection`, `MegaCrit.Sts2.Core.Multiplayer.Game`, `MegaCrit.Sts2.Core.Multiplayer.Game.Lobby`, `MegaCrit.Sts2.Core.Entities.Multiplayer`, `MegaCrit.Sts2.Core.GameActions`

### 1. Local ENet Co-op Lobby Hosting & Joining (No Steam Lobby Required)
- **Host:**
  - `var netService = new NetHostGameService(PeerVersionInfo.LocalDefault());`
  - `NetErrorInfo? err = netService.StartENetHost(ushort port, int maxClients);` *(default test port `33771`, `maxClients: 2..4`)*
  - `var lobby = new StartRunLobby(GameMode.Standard, netService, IStartRunLobbyListener listener, int maxPlayers);`
  - `lobby.AddLocalHostPlayer(new UnlockState(SaveManager.Instance.Progress), SaveManager.Instance.Progress.MaxMultiplayerAscension);`
- **Client:**
  - `var initializer = new ENetClientConnectionInitializer(ulong netId, string ip, ushort port);`
  - `var joinFlow = new JoinFlow(new NetClientGameService(PeerVersionInfo.LocalDefault()));`
  - `JoinResult res = await joinFlow.Begin(initializer, tree);` *(must run on Godot main thread)*
  - When `res.sessionState == RunSessionState.InLobby`: `var lobby = new StartRunLobby(res.gameMode, joinFlow.NetService, listener, -1); lobby.InitializeFromMessage(res.joinResponse.Value);`
- **Lobby Controls & Frame Pumping:**
  - While the lobby is active (before `RunManager.Instance` takes ownership of `NetService`), pump `lobby.NetService.Update()` every frame from a `SceneTree.ProcessFrame` callback!
  - `lobby.SetLocalCharacter(CharacterModel)`, `lobby.SetSeed(string)`, `lobby.SyncAscensionChange(int)`, `lobby.SetReady(bool)`.
  - When all players call `SetReady(true)`, `IStartRunLobbyListener.BeginRun(string seed, List<ActModel> acts, IReadOnlyList<ModifierModel> modifiers)` triggers on both host and clients.
  - Embark cleanly with zero save-slot pollution:
    `await NGame.Instance.StartNewMultiplayerRun(lobby, shouldSave: false, acts, modifiers, seed, lobby.Ascension);`
    followed by `lobby.CleanUp(disconnectSession: false);`.

### 2. In-Run Co-op Synchronizers & Actions (`RunManager.Instance`)
- **Map Voting (`RunManager.Instance.MapSelectionSynchronizer`):**
  - Read: `MapVote? vote = RunManager.Instance.MapSelectionSynchronizer.GetVote(Player);` (`MapVote` fields: `MapCoord coord`, `int mapGenerationCount`).
  - Vote/Cancel: enqueue `new VoteForMapCoordAction(Player, new MapLocation(runState.CurrentMapCoord, runState.CurrentActIndex), MapVote? destination)` via `RunManager.Instance.ActionQueueSynchronizer.RequestEnqueue(...)` (`destination: null` cancels the active vote).
- **Shared Events (`RunManager.Instance.EventSynchronizer`):**
  - `bool IsShared` *(only safe when an event is active)*, `uint? GetPlayerVote(Player)`, `void ChooseLocalOption(int index)`.
- **Treasure Relic Voting (`RunManager.Instance.TreasureRoomRelicSynchronizer`):**
  - `IReadOnlyList<RelicModel> CurrentRelics`, `PlayerVote GetPlayerVote(Player)` (`bool voteReceived`, `int? index`), `void PickRelicLocally(int? index)`, `void SkipRelicLocally()`.
- **Act Transition Sync (`RunManager.Instance.ActChangeSynchronizer`):**
  - `bool IsWaitingForOtherPlayers()`, enqueue `new VoteToMoveToNextActAction(Player, runState.CurrentActIndex)`.
- **Combat End-Turn Ready & Undo (`CombatManager.Instance`):**
  - `bool IsPlayerReadyToEndTurn(Player)` — true when player pressed End Turn and is waiting for teammates.
  - Undo: enqueue `new UndoEndPlayerTurnAction(Player, int turnNumber)` via `RunManager.Instance.ActionQueueSynchronizer.RequestEnqueue(...)`, invoking `CombatManager.Instance.UndoReadyToEndTurn(player)`.



