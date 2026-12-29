using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Text.Json;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Context;
using MegaCrit.Sts2.Core.Entities.Multiplayer;
using MegaCrit.Sts2.Core.Multiplayer;
using MegaCrit.Sts2.Core.Multiplayer.Game;
using MegaCrit.Sts2.Core.Multiplayer.Game.Lobby;
using MegaCrit.Sts2.Core.Multiplayer.Game.PeerInput;
using MegaCrit.Sts2.Core.Nodes;
using MegaCrit.Sts2.Core.Runs;
using MegaCrit.Sts2.Core.Saves;
using MegaCrit.Sts2.Core.Saves.Runs;

namespace Sts2McpBridge;

/// <summary>
/// Manages isolated run snapshots in STS2_MCP_SNAPSHOT_DIR (default <temp>/sts2_mcp_snapshots).
/// NEVER touches SaveManager's real current_run.save or calls SetUpSavedSingleplayer (which writes to disk).
/// </summary>
public sealed class SnapshotManager
{
    private static readonly Regex ValidNameRegex = new(@"^[A-Za-z0-9_-]{1,64}$", RegexOptions.Compiled);

    private const BindingFlags NonPublicInstance = BindingFlags.Instance | BindingFlags.NonPublic;

    private readonly BridgeConfig _config;
    private readonly MainThreadDispatcher _dispatcher;
    private readonly StateReader _stateReader;
    private readonly ActionExecutor _actionExecutor;
    private readonly StateVersionTracker _versionTracker;
    private readonly LogBuffer _logBuffer;

    public SnapshotManager(
        BridgeConfig config,
        MainThreadDispatcher dispatcher,
        StateReader stateReader,
        ActionExecutor actionExecutor,
        StateVersionTracker versionTracker,
        LogBuffer logBuffer)
    {
        _config = config;
        _dispatcher = dispatcher;
        _stateReader = stateReader;
        _actionExecutor = actionExecutor;
        _versionTracker = versionTracker;
        _logBuffer = logBuffer;
    }

    public async Task<Dictionary<string, object?>> SaveAsync(SnapshotSaveRequest req, CancellationToken ct)
    {
        if (req is null)
        {
            throw BridgeException.InvalidArgument("Request body is required.");
        }

        var name = ValidateSnapshotName(req.Name);
        var snapshotDir = EnsureSnapshotDir();
        var path = GetSnapshotPath(snapshotDir, name);
        var metaPath = GetMetaPath(snapshotDir, name);

        if (!req.Overwrite && File.Exists(path))
        {
            throw BridgeException.AlreadyExists(
                $"Snapshot '{name}' already exists and overwrite is false.",
                new { name, path });
        }

        var snapshot = await _dispatcher.RunAsync(() =>
        {
            GameHelpers.EnsureGameStartupComplete();
            if (!RunManager.Instance.IsInProgress)
            {
                throw BridgeException.IllegalAction("Cannot save snapshot: no run is currently in progress.");
            }

            var rs = RunManager.Instance.DebugOnlyGetState()
                ?? throw BridgeException.IllegalAction("RunState is null.");
            var netService = RunManager.Instance.NetService;
            if (rs.Players.Count > 1 ||
                (netService is not null && netService.Type != NetGameType.Singleplayer && netService.Type != NetGameType.None))
            {
                throw BridgeException.IllegalAction(
                    "Cannot save isolated run snapshot during a multiplayer run.");
            }

            var me = LocalContext.GetMe(rs)
                ?? throw BridgeException.IllegalAction("Local player not found.");

            // Pass the real pre-finished room (e.g. finished CombatRoom or finished Ancient EventRoom)
            // matching RunManager/SaveManager semantics so reloading restores the exact room state.
            var preFinishedRoom = rs.CurrentRoom is { IsPreFinished: true } currentRoom ? currentRoom : null;
            var save = RunManager.Instance.ToSave(preFinishedRoom);
            var json = JsonSerializationUtility.ToJson(save);
            var inCombat = CombatManager.Instance.IsInProgress;

            return (
                Json: json,
                CharacterId: me.Character.Id.ToString(),
                ActIndex: rs.CurrentActIndex,
                Floor: rs.TotalFloor,
                Hp: me.Creature.CurrentHp,
                MaxHp: me.Creature.MaxHp,
                Gold: me.Gold,
                Seed: rs.Rng?.StringSeed ?? string.Empty,
                InCombat: inCombat
            );
        }, cancellationToken: ct).ConfigureAwait(false);

        var tmpPath = $"{path}.{Guid.NewGuid():N}.tmp";
        try
        {
            await File.WriteAllTextAsync(tmpPath, snapshot.Json, ct).ConfigureAwait(false);
            File.Move(tmpPath, path, overwrite: req.Overwrite);
        }
        catch (IOException) when (!req.Overwrite && File.Exists(path))
        {
            try { if (File.Exists(tmpPath)) File.Delete(tmpPath); } catch { }
            throw BridgeException.AlreadyExists(
                $"Snapshot '{name}' already exists and overwrite is false.",
                new { name, path });
        }
        catch
        {
            try { if (File.Exists(tmpPath)) File.Delete(tmpPath); } catch { }
            throw;
        }

        var createdUtc = DateTimeOffset.UtcNow.ToString("O");
        var bytes = new FileInfo(path).Length;

        var metadata = new Dictionary<string, object?>
        {
            ["name"] = name,
            ["path"] = path,
            ["bytes"] = bytes,
            ["created_utc"] = createdUtc,
            ["character_id"] = snapshot.CharacterId,
            ["act_index"] = snapshot.ActIndex,
            ["floor"] = snapshot.Floor,
            ["hp"] = snapshot.Hp,
            ["max_hp"] = snapshot.MaxHp,
            ["gold"] = snapshot.Gold,
            ["seed"] = snapshot.Seed,
            ["in_combat"] = snapshot.InCombat
        };

        try
        {
            var metaJson = JsonSerializer.Serialize(metadata, HttpBridgeServer.JsonOptions);
            var metaTmpPath = $"{metaPath}.{Guid.NewGuid():N}.tmp";
            try
            {
                await File.WriteAllTextAsync(metaTmpPath, metaJson, ct).ConfigureAwait(false);
                File.Move(metaTmpPath, metaPath, overwrite: true);
            }
            catch
            {
                try { if (File.Exists(metaTmpPath)) File.Delete(metaTmpPath); } catch { }
                throw;
            }
        }
        catch (Exception ex)
        {
            _logBuffer.Warn($"Failed writing snapshot sidecar metadata for '{name}': {ex.Message}", "SnapshotManager");
        }

        return metadata;
    }

    public async Task<Dictionary<string, object?>> LoadAsync(SnapshotLoadRequest req, CancellationToken ct)
    {
        if (req is null)
        {
            throw BridgeException.InvalidArgument("Request body is required.");
        }

        var name = ValidateSnapshotName(req.Name);
        var snapshotDir = EnsureSnapshotDir();
        var path = GetSnapshotPath(snapshotDir, name);

        if (!File.Exists(path))
        {
            throw BridgeException.NotFound($"Snapshot '{name}' does not exist.", new { name, path });
        }

        var timeoutMs = Math.Clamp(req.TimeoutMs, 100, 60000);
        var returnState = (req.ReturnState ?? "standard").Trim().ToLowerInvariant();
        if (returnState is not ("none" or "summary" or "standard" or "full"))
        {
            throw BridgeException.InvalidArgument($"Invalid return_state '{req.ReturnState}'. Expected none|summary|standard|full.");
        }

        var json = await File.ReadAllTextAsync(path, ct).ConfigureAwait(false);

        var loadTask = await _dispatcher.RunAsync<Task>(() =>
        {
            GameHelpers.EnsureGameStartupComplete();
            var ngame = NGame.Instance!;

            var parsed = JsonSerializationUtility.FromJson<SerializableRun>(json);
            if (!parsed.Success || parsed.SaveData is null)
            {
                throw BridgeException.ActionFailed(
                    $"Failed to deserialize snapshot '{name}': {parsed.ErrorMessage}");
            }

            var save = parsed.SaveData;
            if (save.Players is { Count: > 1 })
            {
                throw BridgeException.IllegalAction(
                    "Cannot load a multiplayer snapshot via isolated singleplayer snapshot loader.");
            }

            var rm = RunManager.Instance;
            if (rm.IsInProgress)
            {
                var activeRs = rm.DebugOnlyGetState();
                var activeNet = rm.NetService;
                if ((activeRs?.Players?.Count ?? 1) > 1 ||
                    (activeNet is not null && activeNet.Type != NetGameType.Singleplayer && activeNet.Type != NetGameType.None))
                {
                    throw BridgeException.IllegalAction(
                        "Cannot load isolated run snapshot during an active multiplayer run. Abandon the multiplayer run first.");
                }
            }

            var runState = RunState.FromSerializable(save);

            // Validate all 4 required RunManager reflection members BEFORE cleaning up any active run
            // so a missing member never leaves the active run destroyed before throwing.
            var rmType = typeof(RunManager);
            var stateProp = rmType.GetProperty("State", NonPublicInstance | BindingFlags.Public)
                ?? throw new InvalidOperationException("RunManager.State property not found.");
            var initShared = rmType.GetMethod("InitializeShared", NonPublicInstance)
                ?? throw new InvalidOperationException("RunManager.InitializeShared method not found.");
            var initLobby = rmType.GetMethod("InitializeRunLobby", NonPublicInstance)
                ?? throw new InvalidOperationException("RunManager.InitializeRunLobby method not found.");
            var initSaved = rmType.GetMethod("InitializeSavedRun", NonPublicInstance)
                ?? throw new InvalidOperationException("RunManager.InitializeSavedRun method not found.");

            // Cleanly disconnect any active Co-op lobby before switching to a singleplayer snapshot
            if (CoopLobbyManager.Instance.IsActive)
            {
                CoopLobbyManager.Instance.Disconnect();
            }

            // Clean up any currently active run first
            rm.CleanUp();

            // CRITICAL: Replicate SetUpSavedSingleplayer WITHOUT SaveManager.IncrementNumReloads
            // and WITH shouldSave = false so the user's real current_run.save is NEVER touched!
            // Clean up RunManager.State if any initialization step throws so partial state is never leaked.
            try
            {
                stateProp.SetValue(rm, runState);

                INetGameService net = new NetSingleplayerGameService();
                var sync = new PeerInputSynchronizer(net);

                initShared.Invoke(rm, new object?[]
                {
                    net,
                    sync,
                    false, // shouldSave: false -> complete save isolation!
                    save.DailyTime,
                    save.StartTime,
                    save.RunTime,
                    save.WinTime,
                    save.NumReloads
                });

                var lobbyPlayers = new List<RunLobbyPlayer>
                {
                    new()
                    {
                        id = net.NetId,
                        isModded = net.LocalVersion.IsModded()
                    }
                };

                initLobby.Invoke(rm, new object?[] { net, runState, lobbyPlayers });
                initSaved.Invoke(rm, new object?[] { save });

                ngame.ReactionContainer.InitializeNetworking(new NetSingleplayerGameService());
                return FinishLoadRunAsync(ngame, runState, save.PreFinishedRoom, stateProp);
            }
            catch
            {
                CleanupPartialLoad(rm, stateProp);
                throw;
            }
        }, timeoutMs, ct).ConfigureAwait(false);

        using var cts = CancellationTokenSource.CreateLinkedTokenSource(ct);
        cts.CancelAfter(timeoutMs);
        var completed = await Task.WhenAny(loadTask, Task.Delay(Timeout.Infinite, cts.Token)).ConfigureAwait(false);
        if (completed != loadTask)
        {
            throw BridgeException.Timeout($"Loading snapshot '{name}' timed out after {timeoutMs}ms.");
        }

        await loadTask.ConfigureAwait(false);
        _versionTracker.Bump();

        var settled = true;
        if (req.WaitForIdle)
        {
            settled = await _actionExecutor.WaitForIdleAsync(timeoutMs, ct).ConfigureAwait(false);
        }

        var isIdle = await _dispatcher.RunAsync(() => _stateReader.IsIdleOnMainThread(), 3000, ct)
            .ConfigureAwait(false);

        object? statePayload = null;
        if (returnState != "none")
        {
            statePayload = await _dispatcher.RunAsync(
                () => _stateReader.ReadStateOnMainThread(returnState),
                Math.Min(timeoutMs, 8000),
                ct).ConfigureAwait(false);
        }

        return new Dictionary<string, object?>
        {
            ["name"] = name,
            ["path"] = path,
            ["loaded"] = true,
            ["settled"] = settled && isIdle,
            ["is_idle"] = isIdle,
            ["state"] = statePayload
        };
    }

    public Dictionary<string, object?> List()
    {
        var dir = EnsureSnapshotDir();
        var files = Directory.GetFiles(dir, "*.json")
            .Where(f => !f.EndsWith(".meta.json", StringComparison.OrdinalIgnoreCase))
            .OrderByDescending(f => File.GetLastWriteTimeUtc(f))
            .ToList();

        var items = new List<Dictionary<string, object?>>(files.Count);
        foreach (var file in files)
        {
            var name = Path.GetFileNameWithoutExtension(file);
            var fi = new FileInfo(file);
            var metaPath = GetMetaPath(dir, name);
            var entry = new Dictionary<string, object?>
            {
                ["name"] = name,
                ["path"] = file,
                ["bytes"] = fi.Length,
                ["modified_utc"] = fi.LastWriteTimeUtc.ToString("O"),
                ["character_id"] = null,
                ["act_index"] = null,
                ["floor"] = null,
                ["hp"] = null,
                ["max_hp"] = null,
                ["gold"] = null,
                ["seed"] = null
            };

            if (File.Exists(metaPath))
            {
                try
                {
                    using var doc = JsonDocument.Parse(File.ReadAllText(metaPath));
                    var root = doc.RootElement;
                    CopyIfPresent(root, entry, "character_id");
                    CopyIfPresent(root, entry, "act_index");
                    CopyIfPresent(root, entry, "floor");
                    CopyIfPresent(root, entry, "hp");
                    CopyIfPresent(root, entry, "max_hp");
                    CopyIfPresent(root, entry, "gold");
                    CopyIfPresent(root, entry, "seed");
                }
                catch
                {
                    // Non-fatal; fallback to basic file metadata
                }
            }

            items.Add(entry);
        }

        return new Dictionary<string, object?>
        {
            ["directory"] = dir,
            ["count"] = items.Count,
            ["snapshots"] = items
        };
    }

    public Dictionary<string, object?> Delete(string? rawName)
    {
        var name = ValidateSnapshotName(rawName);
        var dir = EnsureSnapshotDir();
        var path = GetSnapshotPath(dir, name);
        var metaPath = GetMetaPath(dir, name);

        if (!File.Exists(path))
        {
            throw BridgeException.NotFound($"Snapshot '{name}' does not exist.", new { name, path });
        }

        File.Delete(path);
        if (File.Exists(metaPath))
        {
            try { File.Delete(metaPath); } catch { }
        }

        return new Dictionary<string, object?>
        {
            ["name"] = name,
            ["deleted"] = true,
            ["path"] = path
        };
    }

    private static async Task FinishLoadRunAsync(
        NGame ngame,
        RunState runState,
        SerializableRoom? preFinishedRoom,
        PropertyInfo stateProp)
    {
        try
        {
            await ngame.LoadRun(runState, preFinishedRoom);
            if (ngame.Transition is not null)
            {
                await ngame.Transition.FadeIn();
            }
        }
        catch
        {
            CleanupPartialLoad(RunManager.Instance, stateProp);
            throw;
        }
    }

    private static void CleanupPartialLoad(RunManager rm, PropertyInfo stateProp)
    {
        try
        {
            rm.CleanUp();
        }
        catch
        {
            // Ignore cleanup errors on partially initialized run
        }

        try
        {
            stateProp.SetValue(rm, null);
        }
        catch
        {
            // Ignore fallback State reset errors
        }
    }

    private string EnsureSnapshotDir()
    {
        var dir = _config.DefaultSnapshotDir;
        Directory.CreateDirectory(dir);
        return dir;
    }

    private static string ValidateSnapshotName(string? name)
    {
        if (string.IsNullOrWhiteSpace(name))
        {
            throw BridgeException.InvalidArgument("'name' is required.");
        }

        var trimmed = name.Trim();
        if (!ValidNameRegex.IsMatch(trimmed))
        {
            throw BridgeException.InvalidArgument(
                $"Invalid snapshot name '{trimmed}'. Must match ^[A-Za-z0-9_-]{{1,64}}$.");
        }

        return trimmed;
    }

    private static string GetSnapshotPath(string dir, string name) => Path.Combine(dir, name + ".json");
    private static string GetMetaPath(string dir, string name) => Path.Combine(dir, name + ".meta.json");

    private static void CopyIfPresent(JsonElement root, Dictionary<string, object?> target, string key)
    {
        if (!root.TryGetProperty(key, out var el)) return;
        target[key] = el.ValueKind switch
        {
            JsonValueKind.String => el.GetString(),
            JsonValueKind.Number when el.TryGetInt32(out var i) => i,
            JsonValueKind.Number => el.GetDouble(),
            JsonValueKind.True => true,
            JsonValueKind.False => false,
            _ => null
        };
    }
}
