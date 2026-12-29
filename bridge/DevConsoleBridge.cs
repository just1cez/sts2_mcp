using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Linq;
using System.Reflection;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using Godot;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Commands;
using MegaCrit.Sts2.Core.Context;
using MegaCrit.Sts2.Core.DevConsole;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Entities.Creatures;
using MegaCrit.Sts2.Core.Entities.Players;
using MegaCrit.Sts2.Core.GameActions.Multiplayer;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Nodes;
using MegaCrit.Sts2.Core.Nodes.Debug;
using MegaCrit.Sts2.Core.Runs;
using MegaCrit.Sts2.Core.ValueProps;

namespace Sts2McpBridge;

/// <summary>
/// Programmatic interface to STS2's native DevConsole and high-level mod-testing debug helpers
/// (backed by direct *Cmd APIs for exact semantics and DevConsole for room/encounter cheats).
/// </summary>
public sealed class DevConsoleBridge
{
    private static readonly FieldInfo? DevConsoleField = typeof(NDevConsole)
        .GetField("_devConsole", BindingFlags.Instance | BindingFlags.NonPublic | BindingFlags.Public);

    private static readonly string[] SupportedHelperNames =
    [
        "set_timescale",
        "spawn_card",
        "spawn_relic",
        "spawn_potion",
        "set_hp",
        "set_gold",
        "set_energy",
        "set_block",
        "apply_power",
        "kill_all_enemies",
        "win_combat",
        "start_encounter",
        "open_room",
        "draw_cards",
        "heal_full",
        "pause_tree",
        "step_frames",
        "coop_host",
        "coop_join",
        "coop_ready",
        "coop_set_character",
        "coop_disconnect",
        "coop_status",
        "list_helpers"
    ];

    private readonly MainThreadDispatcher _dispatcher;
    private readonly LogBuffer _logBuffer;
    private readonly StateVersionTracker _versionTracker;
    private DevConsole? _fallbackConsole;

    public DevConsoleBridge(
        MainThreadDispatcher dispatcher,
        LogBuffer logBuffer,
        StateVersionTracker versionTracker)
    {
        _dispatcher = dispatcher;
        _logBuffer = logBuffer;
        _versionTracker = versionTracker;
    }

    public DevConsole GetOrCreateDevConsoleOnMainThread()
    {
        try
        {
            var node = NDevConsole.Instance;
            if (node is not null && GodotObject.IsInstanceValid(node) && DevConsoleField is not null)
            {
                if (DevConsoleField.GetValue(node) is DevConsole sharedConsole)
                {
                    return sharedConsole;
                }
            }
        }
        catch
        {
            // NDevConsole.Instance throws if accessed before GameStartup creates it; fall back below
        }

        GameHelpers.EnsureGameStartupComplete();
        _fallbackConsole ??= new DevConsole(shouldAllowDebugCommands: true);
        return _fallbackConsole;
    }

    public async Task<Dictionary<string, object?>> ExecuteRawAsync(
        string command,
        bool waitForIdle = true,
        int timeoutMs = 5000,
        Func<int, CancellationToken, Task<bool>>? waitIdleCallback = null,
        CancellationToken cancellationToken = default)
    {
        if (string.IsNullOrWhiteSpace(command))
        {
            throw BridgeException.InvalidArgument("'command' is required.");
        }

        timeoutMs = Math.Clamp(timeoutMs, 100, 60000);
        var trimmedCmd = command.Trim();
        var sw = Stopwatch.StartNew();
        var beforeSeq = _logBuffer.LatestSeq;

        CmdResult cmdResult;
        try
        {
            cmdResult = await _dispatcher.RunAsync(() =>
            {
                var console = GetOrCreateDevConsoleOnMainThread();
                return console.ProcessCommand(trimmedCmd);
            }, timeoutMs, cancellationToken).ConfigureAwait(false);
        }
        catch (BridgeException)
        {
            throw;
        }
        catch (TimeoutException)
        {
            throw BridgeException.Timeout($"DevConsole command '{trimmedCmd}' timed out after {timeoutMs}ms.");
        }
        catch (Exception ex)
        {
            throw BridgeException.ConsoleError(
                $"DevConsole command '{trimmedCmd}' threw {ex.GetType().Name}: {ex.Message}",
                new { command = trimmedCmd, exception_type = ex.GetType().FullName },
                ex);
        }

        var success = cmdResult.success;
        string? taskError = null;
        if (cmdResult.task is not null)
        {
            var remaining = Math.Max(100, timeoutMs - (int)sw.ElapsedMilliseconds);
            using var cts = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
            cts.CancelAfter(remaining);
            try
            {
                var completed = await Task.WhenAny(cmdResult.task, Task.Delay(Timeout.Infinite, cts.Token))
                    .ConfigureAwait(false);
                if (completed == cmdResult.task && cmdResult.task.IsFaulted && cmdResult.task.Exception is not null)
                {
                    var inner = cmdResult.task.Exception.GetBaseException();
                    success = false;
                    taskError = $"{inner.GetType().Name}: {inner.Message}";
                    _logBuffer.Error($"DevConsole async task failed for '{trimmedCmd}'", inner, "DevConsoleBridge");
                }
            }
            catch
            {
                // Non-fatal
            }
        }

        _versionTracker.Bump();

        if (waitForIdle && waitIdleCallback is not null)
        {
            var remaining = Math.Max(100, timeoutMs - (int)sw.ElapsedMilliseconds);
            try
            {
                await waitIdleCallback(remaining, cancellationToken).ConfigureAwait(false);
            }
            catch
            {
                // Non-fatal
            }
        }

        sw.Stop();

        var cleanedMsg = GameHelpers.CleanBbCode(cmdResult.msg);
        if (!string.IsNullOrWhiteSpace(taskError))
        {
            cleanedMsg = string.IsNullOrWhiteSpace(cleanedMsg)
                ? taskError
                : $"{cleanedMsg}\n{taskError}";
        }

        var recentLogs = _logBuffer.Query(sinceSeq: beforeSeq, limit: 50);
        var logLines = new List<string>();
        if (!string.IsNullOrWhiteSpace(cleanedMsg))
        {
            foreach (var line in cleanedMsg.Split('\n', StringSplitOptions.RemoveEmptyEntries))
            {
                logLines.Add(line.TrimEnd('\r'));
            }
        }

        foreach (var entry in recentLogs.Entries)
        {
            if (entry.Category == "HttpBridgeServer") continue;
            var formatted = $"[{entry.Category}] {entry.Message}";
            if (!logLines.Contains(formatted))
            {
                logLines.Add(formatted);
            }
        }

        return new Dictionary<string, object?>
        {
            ["command"] = trimmedCmd,
            ["success"] = success,
            ["output"] = cleanedMsg,
            ["log_lines"] = logLines,
            ["elapsed_ms"] = sw.ElapsedMilliseconds
        };
    }

    public async Task<Dictionary<string, object?>> ExecuteHelperAsync(
        string helper,
        Dictionary<string, JsonElement>? p,
        bool waitForIdle,
        int timeoutMs,
        Func<int, CancellationToken, Task<bool>>? waitIdleCallback,
        CancellationToken ct)
    {
        if (string.IsNullOrWhiteSpace(helper))
        {
            throw BridgeException.InvalidArgument("'helper' is required.");
        }

        timeoutMs = Math.Clamp(timeoutMs, 100, 60000);
        var name = helper.Trim().ToLowerInvariant();

        Dictionary<string, object?> result;
        switch (name)
        {
            case "list_helpers":
                return MakeHelperResult(
                    "list_helpers",
                    $"Bridge supports {SupportedHelperNames.Length} helpers.",
                    null,
                    null,
                    new Dictionary<string, object?> { ["helpers"] = SupportedHelperNames });

            case "set_timescale":
            {
                var scale = ParamHelpers.GetDouble(p, "scale")
                    ?? throw BridgeException.InvalidArgument("'params.scale' (float) is required.");
                var clamped = Math.Clamp(scale, 0.1, 10.0);
                var oldScale = await _dispatcher.RunAsync(() =>
                {
                    var prev = Engine.TimeScale;
                    Engine.TimeScale = clamped;
                    return prev;
                }, timeoutMs, ct).ConfigureAwait(false);

                result = MakeHelperResult(name,
                    $"Set Engine.TimeScale from {oldScale:0.##} to {clamped:0.##}.",
                    null, null,
                    new Dictionary<string, object?> { ["old_scale"] = oldScale, ["scale"] = clamped });
                break;
            }

            case "spawn_card":
            {
                var rawCardId = ParamHelpers.GetString(p, "card_id")
                    ?? throw BridgeException.InvalidArgument("'params.card_id' is required.");
                var pileRaw = (ParamHelpers.GetString(p, "pile") ?? "hand").Trim().ToLowerInvariant();
                var pileType = pileRaw switch
                {
                    "hand" => PileType.Hand,
                    "draw" => PileType.Draw,
                    "discard" => PileType.Discard,
                    "exhaust" => PileType.Exhaust,
                    "deck" => PileType.Deck,
                    _ => throw BridgeException.ValidationError($"Invalid pile '{pileRaw}'. Expected hand|draw|discard|exhaust|deck.")
                };
                var count = Math.Clamp(ParamHelpers.GetInt(p, "count") ?? 1, 1, 20);
                var upgraded = ParamHelpers.GetBool(p, "upgraded") ?? false;

                var spawnedId = await _dispatcher.RunTaskAsync<string>(async () =>
                {
                    var (rs, me) = RequireActiveRun();
                    var canonical = GameHelpers.ResolveModel<CardModel>(rawCardId, c => c.Title)
                        ?? throw BridgeException.NotFound($"Card '{rawCardId}' not found in ModelDb.");

                    var cs = CombatManager.Instance.IsInProgress ? CombatManager.Instance.DebugOnlyGetState() : null;
                    if (pileType != PileType.Deck && cs is null)
                    {
                        throw BridgeException.IllegalAction($"Cannot spawn card into '{pileRaw}' pile outside of combat (use pile='deck').");
                    }

                    for (var i = 0; i < count; i++)
                    {
                        var instance = pileType == PileType.Deck
                            ? rs.CreateCard(canonical, me)
                            : cs!.CreateCard(canonical, me);
                        if (upgraded && instance.IsUpgradable)
                        {
                            instance.UpgradeInternal();
                            instance.FinalizeUpgradeInternal();
                        }

                        await CardPileCmd.Add(instance, pileType);
                    }

                    return canonical.Id.ToString();
                }, timeoutMs, ct).ConfigureAwait(false);

                result = MakeHelperResult(name,
                    $"Spawned {count}x {spawnedId}{(upgraded ? "+" : "")} into {pileRaw}.",
                    null, null,
                    new Dictionary<string, object?>
                    {
                        ["card_id"] = spawnedId,
                        ["pile"] = pileRaw,
                        ["count"] = count,
                        ["upgraded"] = upgraded
                    });
                break;
            }

            case "spawn_relic":
            {
                var rawId = ParamHelpers.GetString(p, "relic_id")
                    ?? throw BridgeException.InvalidArgument("'params.relic_id' is required.");

                var grantedId = await _dispatcher.RunTaskAsync<string>(async () =>
                {
                    var (_, me) = RequireActiveRun();
                    var canonical = GameHelpers.ResolveModel<RelicModel>(rawId, r => GameHelpers.SafeLoc(r.Title, r.Id.Entry))
                        ?? throw BridgeException.NotFound($"Relic '{rawId}' not found in ModelDb.");
                    await RelicCmd.Obtain(canonical.ToMutable(), me);
                    return canonical.Id.ToString();
                }, timeoutMs, ct).ConfigureAwait(false);

                result = MakeHelperResult(name,
                    $"Granted relic {grantedId}.",
                    null, null,
                    new Dictionary<string, object?> { ["relic_id"] = grantedId });
                break;
            }

            case "spawn_potion":
            {
                var rawId = ParamHelpers.GetString(p, "potion_id")
                    ?? throw BridgeException.InvalidArgument("'params.potion_id' is required.");
                var slot = ParamHelpers.GetInt(p, "slot") ?? -1;

                var (grantedId, procureResult) = await _dispatcher.RunTaskAsync<(string, string)>(async () =>
                {
                    var (_, me) = RequireActiveRun();
                    var canonical = GameHelpers.ResolveModel<PotionModel>(rawId, pt => GameHelpers.SafeLoc(pt.Title, pt.Id.Entry))
                        ?? throw BridgeException.NotFound($"Potion '{rawId}' not found in ModelDb.");
                    var res = await PotionCmd.TryToProcure(canonical.ToMutable(), me, slotIndex: slot);
                    return (canonical.Id.ToString(), res.ToString() ?? string.Empty);
                }, timeoutMs, ct).ConfigureAwait(false);

                result = MakeHelperResult(name,
                    $"Procured potion {grantedId} ({procureResult}).",
                    null, null,
                    new Dictionary<string, object?> { ["potion_id"] = grantedId, ["slot"] = slot, ["result"] = procureResult });
                break;
            }

            case "set_hp":
            {
                var hp = ParamHelpers.GetInt(p, "hp")
                    ?? throw BridgeException.InvalidArgument("'params.hp' (int) is required.");
                var maxHp = ParamHelpers.GetInt(p, "max_hp");
                var target = (ParamHelpers.GetString(p, "target") ?? "player").Trim().ToLowerInvariant();
                var enemyIdx = ParamHelpers.GetInt(p, "enemy_index") ?? 0;

                var (finalHp, finalMaxHp) = await _dispatcher.RunTaskAsync<(int, int)>(async () =>
                {
                    var creature = ResolveTargetCreature(target, enemyIdx);
                    if (maxHp.HasValue && maxHp.Value > 0)
                    {
                        await CreatureCmd.SetMaxHp(creature, maxHp.Value);
                    }

                    await CreatureCmd.SetCurrentHp(creature, Math.Max(0, hp));
                    return (creature.CurrentHp, creature.MaxHp);
                }, timeoutMs, ct).ConfigureAwait(false);

                result = MakeHelperResult(name,
                    $"Set {target} HP to {finalHp}/{finalMaxHp}.",
                    null, null,
                    new Dictionary<string, object?> { ["target"] = target, ["hp"] = finalHp, ["max_hp"] = finalMaxHp });
                break;
            }

            case "set_gold":
            {
                var absGold = ParamHelpers.GetInt(p, "gold");
                var deltaGold = ParamHelpers.GetInt(p, "delta");
                if (!absGold.HasValue && !deltaGold.HasValue)
                {
                    throw BridgeException.InvalidArgument("Provide either 'params.gold' or 'params.delta'.");
                }

                var newGold = await _dispatcher.RunTaskAsync<int>(async () =>
                {
                    var (_, me) = RequireActiveRun();
                    if (absGold.HasValue)
                    {
                        await PlayerCmd.SetGold(Math.Max(0, absGold.Value), me);
                    }
                    else if (deltaGold!.Value >= 0)
                    {
                        await PlayerCmd.GainGold(deltaGold.Value, me);
                    }
                    else
                    {
                        await PlayerCmd.LoseGold(-deltaGold.Value, me);
                    }

                    return me.Gold;
                }, timeoutMs, ct).ConfigureAwait(false);

                result = MakeHelperResult(name,
                    $"Gold is now {newGold}.",
                    null, null,
                    new Dictionary<string, object?> { ["gold"] = newGold });
                break;
            }

            case "set_energy":
            {
                var energy = ParamHelpers.GetInt(p, "energy")
                    ?? throw BridgeException.InvalidArgument("'params.energy' (int) is required.");

                var finalEnergy = await _dispatcher.RunTaskAsync<int>(async () =>
                {
                    var (_, me, _) = RequireActiveCombat();
                    await PlayerCmd.SetEnergy(Math.Max(0, energy), me);
                    return me.PlayerCombatState?.Energy ?? energy;
                }, timeoutMs, ct).ConfigureAwait(false);

                result = MakeHelperResult(name,
                    $"Set player combat energy to {finalEnergy}.",
                    null, null,
                    new Dictionary<string, object?> { ["energy"] = finalEnergy });
                break;
            }

            case "set_block":
            {
                var block = ParamHelpers.GetInt(p, "block")
                    ?? throw BridgeException.InvalidArgument("'params.block' (int) is required.");
                var target = (ParamHelpers.GetString(p, "target") ?? "player").Trim().ToLowerInvariant();
                var enemyIdx = ParamHelpers.GetInt(p, "enemy_index") ?? 0;

                var finalBlock = await _dispatcher.RunTaskAsync<int>(async () =>
                {
                    var creature = ResolveTargetCreature(target, enemyIdx);
                    var delta = block - creature.Block;
                    if (delta > 0)
                    {
                        await CreatureCmd.GainBlock(creature, delta, ValueProp.Unpowered, cardPlay: null, fast: true);
                    }
                    else if (delta < 0)
                    {
                        await CreatureCmd.LoseBlock(new BlockingPlayerChoiceContext(), creature, -delta, remover: null);
                    }

                    return creature.Block;
                }, timeoutMs, ct).ConfigureAwait(false);

                result = MakeHelperResult(name,
                    $"Set {target} block to {finalBlock}.",
                    null, null,
                    new Dictionary<string, object?> { ["target"] = target, ["block"] = finalBlock });
                break;
            }

            case "apply_power":
            {
                var rawPower = ParamHelpers.GetString(p, "power_id")
                    ?? throw BridgeException.InvalidArgument("'params.power_id' is required.");
                var amount = ParamHelpers.GetInt(p, "amount")
                    ?? throw BridgeException.InvalidArgument("'params.amount' (int) is required.");
                var target = (ParamHelpers.GetString(p, "target") ?? "player").Trim().ToLowerInvariant();
                var enemyIdx = ParamHelpers.GetInt(p, "enemy_index") ?? 0;

                var appliedId = await _dispatcher.RunTaskAsync<string>(async () =>
                {
                    var (_, me, _) = RequireActiveCombat();
                    var creature = ResolveTargetCreature(target, enemyIdx);
                    var canonical = GameHelpers.ResolveModel<PowerModel>(rawPower, pw => GameHelpers.SafeLoc(pw.Title, pw.Id.Entry))
                        ?? throw BridgeException.NotFound($"Power '{rawPower}' not found in ModelDb.");
                    await PowerCmd.Apply(
                        new BlockingPlayerChoiceContext(),
                        canonical.ToMutable(),
                        creature,
                        amount,
                        applier: me.Creature,
                        cardSource: null);
                    return canonical.Id.ToString();
                }, timeoutMs, ct).ConfigureAwait(false);

                result = MakeHelperResult(name,
                    $"Applied {amount}x {appliedId} to {target}.",
                    null, null,
                    new Dictionary<string, object?> { ["power_id"] = appliedId, ["amount"] = amount, ["target"] = target });
                break;
            }

            case "draw_cards":
            {
                var count = Math.Clamp(ParamHelpers.GetInt(p, "count") ?? 1, 1, 20);
                var drawnCount = await _dispatcher.RunTaskAsync<int>(async () =>
                {
                    var (_, me, _) = RequireActiveCombat();
                    var drawn = await CardPileCmd.Draw(new BlockingPlayerChoiceContext(), count, me);
                    return drawn.Count();
                }, timeoutMs, ct).ConfigureAwait(false);

                result = MakeHelperResult(name,
                    $"Drew {drawnCount} card(s).",
                    null, null,
                    new Dictionary<string, object?> { ["requested"] = count, ["drawn"] = drawnCount });
                break;
            }

            case "heal_full":
            {
                var (hp, maxHp) = await _dispatcher.RunTaskAsync<(int, int)>(async () =>
                {
                    var (_, me) = RequireActiveRun();
                    var missing = me.Creature.MaxHp - me.Creature.CurrentHp;
                    if (missing > 0)
                    {
                        await CreatureCmd.Heal(me.Creature, missing);
                    }

                    return (me.Creature.CurrentHp, me.Creature.MaxHp);
                }, timeoutMs, ct).ConfigureAwait(false);

                result = MakeHelperResult(name,
                    $"Healed player to full HP ({hp}/{maxHp}).",
                    null, null,
                    new Dictionary<string, object?> { ["hp"] = hp, ["max_hp"] = maxHp });
                break;
            }

            case "kill_all_enemies":
            {
                const string cmd = "kill all";
                var res = await ExecuteRawAsync(cmd, waitForIdle, timeoutMs, waitIdleCallback, ct).ConfigureAwait(false);
                return BuildConsoleHelperResult(name, "Killed all enemies.", cmd, res, new Dictionary<string, object?>());
            }

            case "win_combat":
            {
                const string cmd = "win";
                var res = await ExecuteRawAsync(cmd, waitForIdle, timeoutMs, waitIdleCallback, ct).ConfigureAwait(false);
                return BuildConsoleHelperResult(name, "Won current combat.", cmd, res, new Dictionary<string, object?>());
            }

            case "start_encounter":
            {
                var rawId = ParamHelpers.GetString(p, "encounter_id")
                    ?? throw BridgeException.InvalidArgument("'params.encounter_id' is required.");
                var entry = await _dispatcher.RunAsync(() =>
                {
                    GameHelpers.EnsureGameStartupComplete();
                    var enc = GameHelpers.ResolveModel<EncounterModel>(rawId, e => GameHelpers.SafeLoc(e.Title, e.Id.Entry));
                    return enc?.Id.Entry ?? StripModelCategory(rawId, "ENCOUNTER");
                }, timeoutMs, ct).ConfigureAwait(false);
                var cmd = $"fight {entry}";
                var res = await ExecuteRawAsync(cmd, waitForIdle, timeoutMs, waitIdleCallback, ct).ConfigureAwait(false);
                return BuildConsoleHelperResult(name, $"Started encounter {entry}.", cmd, res,
                    new Dictionary<string, object?> { ["encounter_id"] = rawId, ["entry"] = entry });
            }

            case "open_room":
            {
                var roomType = ParamHelpers.GetString(p, "room_type")
                    ?? throw BridgeException.InvalidArgument("'params.room_type' is required.");
                var eventId = ParamHelpers.GetString(p, "event_id");
                var normalizedRoom = NormalizeRoomTypeArg(roomType);
                var cmd = !string.IsNullOrWhiteSpace(eventId)
                    ? $"event {StripModelCategory(eventId, "EVENT")}"
                    : $"room {normalizedRoom}";
                var res = await ExecuteRawAsync(cmd, waitForIdle, timeoutMs, waitIdleCallback, ct).ConfigureAwait(false);
                return BuildConsoleHelperResult(name, $"Opened room via '{cmd}'.", cmd, res,
                    new Dictionary<string, object?> { ["room_type"] = roomType, ["normalized_room_type"] = normalizedRoom, ["event_id"] = eventId });
            }

            case "pause_tree":
            {
                var paused = ParamHelpers.GetBool(p, "paused")
                    ?? throw BridgeException.InvalidArgument("'params.paused' (bool) is required.");

                var (oldPaused, frame) = await _dispatcher.RunAsync(() =>
                {
                    var runtimeNode = BridgeRuntimeNode.EnsureAttachedOnMainThread();
                    if (!paused)
                    {
                        runtimeNode.ClearPendingPause();
                    }

                    var tree = BridgeRuntimeNode.GetSceneTreeOnMainThread()
                        ?? throw BridgeException.NotReady("Godot SceneTree is not initialized yet.");
                    var prev = tree.Paused;
                    tree.Paused = paused;
                    return (prev, (long)Engine.GetProcessFrames());
                }, timeoutMs, ct).ConfigureAwait(false);

                return MakeHelperResult(
                    name,
                    paused ? "Paused Godot SceneTree." : "Resumed Godot SceneTree.",
                    null, null,
                    new Dictionary<string, object?>
                    {
                        ["previous_paused"] = oldPaused,
                        ["paused"] = paused,
                        ["frame"] = frame
                    });
            }

            case "step_frames":
            {
                var frames = Math.Clamp(ParamHelpers.GetInt(p, "frames") ?? 1, 1, 120);

                var (runtimeNode, stepTask) = await _dispatcher.RunAsync<(BridgeRuntimeNode, Task<long>)>(() =>
                {
                    var node = BridgeRuntimeNode.EnsureAttachedOnMainThread();
                    return (node, node.StartStepFramesOnMainThread(frames, rePauseAfter: true));
                }, timeoutMs, ct).ConfigureAwait(false);

                using var cts = CancellationTokenSource.CreateLinkedTokenSource(ct);
                cts.CancelAfter(timeoutMs);
                var completed = await Task.WhenAny(stepTask, Task.Delay(Timeout.Infinite, cts.Token))
                    .ConfigureAwait(false);
                if (completed != stepTask)
                {
                    // Cancel lock-protected pending step directly without a doomed main-thread dispatch
                    // (which would also time out if Godot's main thread is stalled) and schedule re-pause on next frame.
                    runtimeNode.CancelPendingStep(pauseOnNextFrame: true);
                    throw BridgeException.Timeout($"step_frames ({frames}) timed out after {timeoutMs}ms.");
                }

                var finalFrame = await stepTask.ConfigureAwait(false);
                return MakeHelperResult(
                    name,
                    $"Stepped {frames} frame(s) and re-paused SceneTree at frame {finalFrame}.",
                    null, null,
                    new Dictionary<string, object?>
                    {
                        ["frames_stepped"] = frames,
                        ["paused"] = true,
                        ["frame"] = finalFrame
                    });
            }

            case "coop_host":
            {
                var rawPort = ParamHelpers.GetInt(p, "port") ?? 33771;
                var port = (ushort)Math.Clamp(rawPort, 1024, 65535);
                var maxPlayers = Math.Clamp(ParamHelpers.GetInt(p, "max_players") ?? 4, 2, 4);
                var characterId = ParamHelpers.GetString(p, "character_id");
                var seed = ParamHelpers.GetString(p, "seed");
                var ascension = Math.Clamp(ParamHelpers.GetInt(p, "ascension") ?? 0, 0, 20);
                var shouldSave = ParamHelpers.GetBool(p, "should_save") ?? false;

                var lobbyState = await _dispatcher.RunAsync(
                    () => CoopLobbyManager.Instance.HostLobby(port, maxPlayers, characterId, seed, ascension, shouldSave),
                    timeoutMs,
                    ct).ConfigureAwait(false);

                return MakeHelperResult(
                    name,
                    $"Hosted Co-op ENet lobby on port {port} (max_players={maxPlayers}, should_save={shouldSave}).",
                    null, null,
                    lobbyState);
            }

            case "coop_join":
            {
                var host = ParamHelpers.GetString(p, "host") ?? "127.0.0.1";
                var rawPort = ParamHelpers.GetInt(p, "port") ?? 33771;
                var port = (ushort)Math.Clamp(rawPort, 1024, 65535);
                var netId = ParamHelpers.GetULong(p, "net_id") ?? 1001UL;
                var characterId = ParamHelpers.GetString(p, "character_id");
                var shouldSave = ParamHelpers.GetBool(p, "should_save") ?? false;

                // Give outer RunTaskAsync +2000ms headroom over JoinLobbyAsync's internal timeoutCts
                // so JoinFlow.CancelToken cancels and disconnects cleanly on timeout.
                var outerTimeoutMs = Math.Min(timeoutMs + 2000, 65000);
                var lobbyState = await _dispatcher.RunTaskAsync(
                    () => CoopLobbyManager.Instance.JoinLobbyAsync(host, port, netId, characterId, shouldSave, timeoutMs, ct),
                    outerTimeoutMs,
                    ct).ConfigureAwait(false);

                return MakeHelperResult(
                    name,
                    $"Joined Co-op ENet lobby at {host}:{port} (net_id={netId}).",
                    null, null,
                    lobbyState);
            }

            case "coop_ready":
            {
                var ready = ParamHelpers.GetBool(p, "ready") ?? true;
                var lobbyState = await _dispatcher.RunAsync(
                    () => CoopLobbyManager.Instance.SetReady(ready),
                    timeoutMs,
                    ct).ConfigureAwait(false);

                result = MakeHelperResult(
                    name,
                    ready ? "Marked local Co-op lobby player ready." : "Marked local Co-op lobby player not ready.",
                    null, null,
                    lobbyState);
                break;
            }

            case "coop_set_character":
            {
                var characterId = ParamHelpers.GetString(p, "character_id")
                    ?? throw BridgeException.InvalidArgument("'params.character_id' is required for coop_set_character.");

                var lobbyState = await _dispatcher.RunAsync(
                    () => CoopLobbyManager.Instance.SetCharacter(characterId),
                    timeoutMs,
                    ct).ConfigureAwait(false);

                return MakeHelperResult(
                    name,
                    $"Set local Co-op lobby character to '{characterId}'.",
                    null, null,
                    lobbyState);
            }

            case "coop_disconnect":
            {
                var lobbyState = await _dispatcher.RunAsync(
                    () => CoopLobbyManager.Instance.Disconnect(),
                    timeoutMs,
                    ct).ConfigureAwait(false);

                return MakeHelperResult(
                    name,
                    "Disconnected from Co-op lobby.",
                    null, null,
                    lobbyState);
            }

            case "coop_status":
            {
                var lobbyState = await _dispatcher.RunAsync(
                    () => CoopLobbyManager.Instance.GetState(),
                    timeoutMs,
                    ct).ConfigureAwait(false);

                return MakeHelperResult(
                    name,
                    CoopLobbyManager.Instance.IsActive
                        ? $"Co-op lobby active (role={lobbyState["role"]})."
                        : "No active Co-op lobby.",
                    null, null,
                    lobbyState);
            }

            default:
                throw BridgeException.InvalidArgument(
                    $"Unknown debug helper '{helper}'. Supported helpers: {string.Join(", ", SupportedHelperNames)}.");
        }

        _versionTracker.Bump();

        if (waitForIdle && waitIdleCallback is not null)
        {
            try
            {
                await waitIdleCallback(timeoutMs, ct).ConfigureAwait(false);
            }
            catch
            {
                // Non-fatal
            }
        }

        return result;
    }

    private static (RunState Run, Player Me) RequireActiveRun()
    {
        GameHelpers.EnsureGameStartupComplete();
        if (!RunManager.Instance.IsInProgress)
        {
            throw BridgeException.IllegalAction("Helper requires an active run.");
        }

        var rs = RunManager.Instance.DebugOnlyGetState()
            ?? throw BridgeException.IllegalAction("RunState is null.");
        var me = LocalContext.GetMe(rs)
            ?? throw BridgeException.IllegalAction("Local player not found.");
        return (rs, me);
    }

    private static (RunState Run, Player Me, CombatState Combat) RequireActiveCombat()
    {
        var (rs, me) = RequireActiveRun();
        if (!CombatManager.Instance.IsInProgress)
        {
            throw BridgeException.IllegalAction("Helper requires an active combat encounter.");
        }

        var cs = CombatManager.Instance.DebugOnlyGetState()
            ?? throw BridgeException.IllegalAction("CombatState is null.");
        return (rs, me, cs);
    }

    private static Creature ResolveTargetCreature(string target, int enemyIndex)
    {
        if (target is not ("player" or "enemy"))
        {
            throw BridgeException.ValidationError(
                $"Invalid target '{target}'. Expected 'player' or 'enemy'.");
        }

        if (target == "enemy")
        {
            var (_, _, cs) = RequireActiveCombat();
            if (enemyIndex < 0 || enemyIndex >= cs.Enemies.Count)
            {
                throw BridgeException.ValidationError(
                    $"enemy_index {enemyIndex} out of range (enemies count: {cs.Enemies.Count}).");
            }

            return cs.Enemies[enemyIndex];
        }

        var (_, me) = RequireActiveRun();
        return me.Creature;
    }

    private static Dictionary<string, object?> MakeHelperResult(
        string helper,
        string message,
        string? consoleCmd,
        string? consoleOut,
        Dictionary<string, object?> details) =>
        new()
        {
            ["helper"] = helper,
            ["message"] = message,
            ["console_command"] = consoleCmd,
            ["console_output"] = consoleOut,
            ["details"] = details
        };

    private static Dictionary<string, object?> BuildConsoleHelperResult(
        string helper,
        string message,
        string cmd,
        Dictionary<string, object?> rawResult,
        Dictionary<string, object?> details)
    {
        var success = rawResult.TryGetValue("success", out var sObj) && sObj is bool b && b;
        var output = rawResult.TryGetValue("output", out var oObj) ? oObj?.ToString() : null;
        if (!success)
        {
            throw BridgeException.ConsoleError(
                $"Helper '{helper}' failed running '{cmd}': {output}",
                new { helper, console_command = cmd, console_output = output });
        }

        return MakeHelperResult(helper, message, cmd, output, details);
    }

    private static string NormalizeRoomTypeArg(string raw)
    {
        var key = GameHelpers.NormalizeIdentifier(raw);
        return key switch
        {
            "rest" or "restsite" or "campfire" or "bonfire" => "RestSite",
            "shop" or "merchant" or "store" => "Shop",
            "treasure" or "chest" => "Treasure",
            "monster" or "combat" or "fight" or "enemy" => "Monster",
            "elite" => "Elite",
            "boss" => "Boss",
            "event" or "unknown" => "Event",
            "map" => "Map",
            _ => raw.Trim()
        };
    }

    public static string StripModelCategory(string rawId, string expectedCategory)
    {
        var trimmed = rawId.Trim();
        var prefix = expectedCategory + ".";
        if (trimmed.StartsWith(prefix, StringComparison.OrdinalIgnoreCase))
        {
            return trimmed.Substring(prefix.Length);
        }

        var dot = trimmed.IndexOf('.');
        if (dot > 0 && dot < trimmed.Length - 1)
        {
            return trimmed.Substring(dot + 1);
        }

        return trimmed;
    }
}
