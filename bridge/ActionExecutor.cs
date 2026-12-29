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
using MegaCrit.Sts2.Core.Context;
using MegaCrit.Sts2.Core.Entities.CardRewardAlternatives;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Entities.Creatures;
using MegaCrit.Sts2.Core.Entities.Merchant;
using MegaCrit.Sts2.Core.Entities.Players;
using MegaCrit.Sts2.Core.GameActions;
using MegaCrit.Sts2.Core.Helpers;
using MegaCrit.Sts2.Core.Map;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Multiplayer;
using MegaCrit.Sts2.Core.Multiplayer.Game;
using MegaCrit.Sts2.Core.Nodes;
using MegaCrit.Sts2.Core.Nodes.Cards;
using MegaCrit.Sts2.Core.Nodes.Cards.Holders;
using MegaCrit.Sts2.Core.Nodes.Combat;
using MegaCrit.Sts2.Core.Nodes.CommonUi;
using MegaCrit.Sts2.Core.Nodes.Events;
using MegaCrit.Sts2.Core.Nodes.GodotExtensions;
using MegaCrit.Sts2.Core.Nodes.Relics;
using MegaCrit.Sts2.Core.Nodes.RestSite;
using MegaCrit.Sts2.Core.Nodes.Rewards;
using MegaCrit.Sts2.Core.Nodes.Rooms;
using MegaCrit.Sts2.Core.Nodes.Screens;
using MegaCrit.Sts2.Core.Nodes.Screens.Capstones;
using MegaCrit.Sts2.Core.Nodes.Screens.CardSelection;
using MegaCrit.Sts2.Core.Nodes.Screens.GameOverScreen;
using MegaCrit.Sts2.Core.Nodes.Screens.MainMenu;
using MegaCrit.Sts2.Core.Nodes.Screens.Map;
using MegaCrit.Sts2.Core.Nodes.Screens.Overlays;
using MegaCrit.Sts2.Core.Nodes.Screens.Shops;
using MegaCrit.Sts2.Core.Nodes.Screens.TreasureRoomRelic;
using MegaCrit.Sts2.Core.Random;
using MegaCrit.Sts2.Core.Rooms;
using MegaCrit.Sts2.Core.Runs;
using MegaCrit.Sts2.Core.Saves;

namespace Sts2McpBridge;

/// <summary>
/// Executes native STS2 game actions on Godot's main thread (protocol v1.3: 18 actions incl. Co-op
/// undo_end_turn, vote_next_act, map_move voting/cancel, shared events & treasure voting),
/// enforces expected_state_version, handles all 5 grid card-select screens + hand_select +
/// rooms + overlays cleanly, and waits for ActionQueue / animations to settle.
/// </summary>
public sealed class ActionExecutor
{
    private sealed record ActionDispatchResult(
        string Message,
        bool ShouldBumpVersion,
        bool ShouldWaitIdle,
        object? Details = null);

    private const BindingFlags PrivateInstance = BindingFlags.Instance | BindingFlags.NonPublic;

    private static readonly PropertyInfo? EventOptionButtonIndexProp =
        typeof(NEventOptionButton).GetProperty("Index", PrivateInstance | BindingFlags.Public);

    private static readonly FieldInfo? HandSelectConfirmButtonField =
        typeof(NPlayerHand).GetField("_selectModeConfirmButton", PrivateInstance);
    private static readonly FieldInfo? HandSelectedCardsField =
        typeof(NPlayerHand).GetField("_selectedCards", PrivateInstance);
    private static readonly MethodInfo? HandCancelSelectionMethod =
        typeof(NPlayerHand).GetMethod("CancelHandSelectionIfNecessary", PrivateInstance | BindingFlags.Public);

    private static readonly FieldInfo? ActChangeReadyPlayersField =
        typeof(ActChangeSynchronizer).GetField("_readyPlayers", PrivateInstance);
    private static readonly FieldInfo? ActChangeLastTransitionField =
        typeof(ActChangeSynchronizer).GetField("_lastTransitioningActIndex", PrivateInstance);

    private static readonly FieldInfo? MainMenuContinueButtonField =
        typeof(NMainMenu).GetField("_continueButton", PrivateInstance);

    private static readonly FieldInfo? GridScreenGridField =
        typeof(NCardGridSelectionScreen).GetField("_grid", PrivateInstance);

    private static readonly FieldInfo? CardRewardCardRowField =
        typeof(NCardRewardSelectionScreen).GetField("_cardRow", PrivateInstance);
    private static readonly FieldInfo? CardRewardExtraOptionsField =
        typeof(NCardRewardSelectionScreen).GetField("_extraOptions", PrivateInstance);
    private static readonly FieldInfo? CardRewardAltContainerField =
        typeof(NCardRewardSelectionScreen).GetField("_rewardAlternativesContainer", PrivateInstance);
    private static readonly FieldInfo? AltButtonOptionNameField =
        typeof(NCardRewardAlternativeButton).GetField("_optionName", PrivateInstance);

    private static readonly FieldInfo? ChooseACardOpenedTicksField =
        typeof(NChooseACardSelectionScreen).GetField("_openedTicks", PrivateInstance);
    private static readonly FieldInfo? ChooseACardSkipButtonField =
        typeof(NChooseACardSelectionScreen).GetField("_skipButton", PrivateInstance);

    private static readonly FieldInfo? TreasureRelicCollectionField =
        typeof(NTreasureRoom).GetField("_relicCollection", PrivateInstance);
    private static readonly FieldInfo? TreasureRelicOpenedTicksField =
        typeof(NTreasureRoomRelicCollection).GetField("_openedTicks", PrivateInstance);

    private readonly MainThreadDispatcher _dispatcher;
    private readonly StateReader _stateReader;
    private readonly StateVersionTracker _versionTracker;
    private readonly LogBuffer _logBuffer;
    private readonly EventRecorder? _eventRecorder;
    private readonly SceneInspector? _sceneInspector;

    public ActionExecutor(
        MainThreadDispatcher dispatcher,
        StateReader stateReader,
        StateVersionTracker versionTracker,
        LogBuffer logBuffer,
        EventRecorder? eventRecorder = null,
        SceneInspector? sceneInspector = null)
    {
        _dispatcher = dispatcher;
        _stateReader = stateReader;
        _versionTracker = versionTracker;
        _logBuffer = logBuffer;
        _eventRecorder = eventRecorder;
        _sceneInspector = sceneInspector;
    }

    public async Task<ActResponseDto> ExecuteAsync(ActRequest request, CancellationToken ct)
    {
        if (request is null)
        {
            throw BridgeException.InvalidArgument("Request body is required.");
        }

        var hasSingle = !string.IsNullOrWhiteSpace(request.Action);
        var hasBatch = request.Actions is { Count: > 0 };
        if (hasSingle && hasBatch)
        {
            throw BridgeException.InvalidArgument("Provide either 'action' or 'actions', not both.");
        }

        if (!hasSingle && !hasBatch)
        {
            throw BridgeException.InvalidArgument("Either 'action' or a non-empty 'actions' array is required.");
        }

        var items = hasSingle
            ? new List<ActionItemRequest> { new() { Action = request.Action!, Params = request.Params } }
            : request.Actions!;

        var timeoutMs = Math.Clamp(request.TimeoutMs, 100, 60000);
        var returnState = (request.ReturnState ?? "standard").Trim().ToLowerInvariant();
        if (returnState is not ("none" or "summary" or "standard" or "full"))
        {
            throw BridgeException.InvalidArgument($"Invalid return_state '{request.ReturnState}'. Expected none|summary|standard|full.");
        }

        if (request.ExpectedStateVersion.HasValue)
        {
            var actual = _versionTracker.Current;
            if (actual != request.ExpectedStateVersion.Value)
            {
                throw BridgeException.StateVersionMismatch(request.ExpectedStateVersion.Value, actual);
            }
        }

        var results = new List<ActionExecutionItemResult>(items.Count);
        var overallSettled = true;
        var batchSw = Stopwatch.StartNew();

        for (var i = 0; i < items.Count; i++)
        {
            var item = items[i];
            var actionName = (item.Action ?? string.Empty).Trim().ToLowerInvariant();
            var itemSw = Stopwatch.StartNew();
            var remainingBudget = Math.Max(200, timeoutMs - (int)batchSw.ElapsedMilliseconds);

            try
            {
                var dispatch = await ExecuteSingleActionAsync(actionName, item.Params, remainingBudget, request.WaitForIdle, ct)
                    .ConfigureAwait(false);

                if (dispatch.ShouldBumpVersion)
                {
                    _versionTracker.Bump();
                }

                if (request.WaitForIdle && dispatch.ShouldWaitIdle)
                {
                    var idleRemaining = Math.Max(150, timeoutMs - (int)batchSw.ElapsedMilliseconds);
                    var settled = await WaitForIdleAsync(idleRemaining, ct).ConfigureAwait(false);
                    if (!settled)
                    {
                        overallSettled = false;
                    }
                }

                itemSw.Stop();
                results.Add(new ActionExecutionItemResult(i, actionName, true, dispatch.Message, itemSw.ElapsedMilliseconds, null, dispatch.Details));
            }
            catch (BridgeException bex)
            {
                itemSw.Stop();
                var errDto = new BridgeErrorDto(bex.ErrorCode, bex.Message, bex.Details);
                results.Add(new ActionExecutionItemResult(i, actionName, false, bex.Message, itemSw.ElapsedMilliseconds, errDto));

                if (items.Count == 1)
                {
                    throw;
                }

                if (request.StopOnError)
                {
                    var currentIdle = await SafeCheckIdleAsync(ct).ConfigureAwait(false);
                    var errState = await SafeReadReturnStateAsync(returnState, ct).ConfigureAwait(false);
                    var partial = new ActResponseDto(results, false, currentIdle, errState);
                    throw new BridgeException(bex.StatusCode, bex.ErrorCode, bex.Message, bex.Details, partial, bex);
                }
            }
            catch (OperationCanceledException)
            {
                throw;
            }
            catch (TimeoutException tex)
            {
                itemSw.Stop();
                var errDto = new BridgeErrorDto("TIMEOUT", tex.Message);
                results.Add(new ActionExecutionItemResult(i, actionName, false, tex.Message, itemSw.ElapsedMilliseconds, errDto));

                if (items.Count == 1)
                {
                    throw BridgeException.Timeout(tex.Message, new { action = actionName });
                }

                if (request.StopOnError)
                {
                    var currentIdle = await SafeCheckIdleAsync(ct).ConfigureAwait(false);
                    var errState = await SafeReadReturnStateAsync(returnState, ct).ConfigureAwait(false);
                    var partial = new ActResponseDto(results, false, currentIdle, errState);
                    throw new BridgeException(504, "TIMEOUT", tex.Message, new { index = i, action = actionName }, partial, tex);
                }
            }
            catch (Exception ex)
            {
                itemSw.Stop();
                _logBuffer.Error($"Action '{actionName}' failed", ex, "ActionExecutor");
                var errDto = new BridgeErrorDto("ACTION_FAILED", $"{ex.GetType().Name}: {ex.Message}");
                results.Add(new ActionExecutionItemResult(i, actionName, false, ex.Message, itemSw.ElapsedMilliseconds, errDto));

                if (items.Count == 1)
                {
                    throw BridgeException.ActionFailed($"Action '{actionName}' failed: {ex.Message}",
                        new { action = actionName, exception_type = ex.GetType().FullName }, null, ex);
                }

                if (request.StopOnError)
                {
                    var currentIdle = await SafeCheckIdleAsync(ct).ConfigureAwait(false);
                    var errState = await SafeReadReturnStateAsync(returnState, ct).ConfigureAwait(false);
                    var partial = new ActResponseDto(results, false, currentIdle, errState);
                    throw BridgeException.ActionFailed($"Batch stopped at action #{i} ('{actionName}'): {ex.Message}",
                        new { index = i, action = actionName }, partial, ex);
                }
            }
        }

        var finalIdle = await SafeCheckIdleAsync(ct).ConfigureAwait(false);
        object? statePayload = null;
        if (returnState != "none")
        {
            statePayload = await _dispatcher.RunAsync(
                () => _stateReader.ReadStateOnMainThread(returnState),
                Math.Min(timeoutMs, 8000),
                ct).ConfigureAwait(false);
        }

        return new ActResponseDto(results, overallSettled && finalIdle, finalIdle, statePayload);
    }

    public async Task<bool> WaitForIdleAsync(int timeoutMs, CancellationToken ct)
    {
        var sw = Stopwatch.StartNew();
        await Task.Delay(80, ct).ConfigureAwait(false);

        var consecutiveIdle = 0;
        while (sw.ElapsedMilliseconds < timeoutMs && !ct.IsCancellationRequested)
        {
            var idle = await SafeCheckIdleAsync(ct).ConfigureAwait(false);
            if (idle)
            {
                consecutiveIdle++;
                if (consecutiveIdle >= 2)
                {
                    return true;
                }
            }
            else
            {
                consecutiveIdle = 0;
            }

            var remaining = timeoutMs - (int)sw.ElapsedMilliseconds;
            if (remaining <= 0) break;
            await Task.Delay(Math.Min(50, remaining), ct).ConfigureAwait(false);
        }

        return await SafeCheckIdleAsync(ct).ConfigureAwait(false);
    }

    private async Task<bool> SafeCheckIdleAsync(CancellationToken ct)
    {
        try
        {
            return await _dispatcher.RunAsync(() => _stateReader.IsIdleOnMainThread(), 3000, ct)
                .ConfigureAwait(false);
        }
        catch
        {
            return false;
        }
    }

    private async Task<object?> SafeReadReturnStateAsync(string returnState, CancellationToken ct)
    {
        if (returnState == "none") return null;
        try
        {
            return await _dispatcher.RunAsync(() => _stateReader.ReadStateOnMainThread(returnState), 5000, ct)
                .ConfigureAwait(false);
        }
        catch
        {
            return null;
        }
    }

    private async Task<ActionDispatchResult> ExecuteSingleActionAsync(
        string action,
        Dictionary<string, JsonElement>? p,
        int timeoutMs,
        bool waitForIdle,
        CancellationToken ct)
    {
        switch (action)
        {
            case "wait_idle":
            {
                var waitTimeout = Math.Clamp(ParamHelpers.GetInt(p, "timeout_ms") ?? timeoutMs, 100, 60000);
                var settled = await WaitForIdleAsync(waitTimeout, ct).ConfigureAwait(false);
                return new ActionDispatchResult(
                    settled ? "Game is idle." : $"Timed out waiting for idle after {waitTimeout}ms.",
                    ShouldBumpVersion: false,
                    ShouldWaitIdle: false);
            }

            case "wait_for":
                return new ActionDispatchResult(
                    await ExecuteWaitForAsync(p, timeoutMs, ct).ConfigureAwait(false),
                    ShouldBumpVersion: false,
                    ShouldWaitIdle: false);

            case "start_run":
                return new ActionDispatchResult(
                    await ExecuteStartRunAsync(p, timeoutMs, ct).ConfigureAwait(false),
                    ShouldBumpVersion: true,
                    ShouldWaitIdle: true);

            case "abandon_run":
                return new ActionDispatchResult(
                    await ExecuteAbandonRunAsync(p, timeoutMs, ct).ConfigureAwait(false),
                    ShouldBumpVersion: true,
                    ShouldWaitIdle: true);

            case "continue_run":
                return new ActionDispatchResult(
                    await ExecuteContinueRunAsync(timeoutMs, ct).ConfigureAwait(false),
                    ShouldBumpVersion: true,
                    ShouldWaitIdle: true);

            case "play_card":
                return new ActionDispatchResult(
                    await _dispatcher.RunAsync(() => ExecutePlayCardOnMainThread(p), timeoutMs, ct).ConfigureAwait(false),
                    ShouldBumpVersion: true,
                    ShouldWaitIdle: true);

            case "use_potion":
                return new ActionDispatchResult(
                    await _dispatcher.RunAsync(() => ExecuteUsePotionOnMainThread(p), timeoutMs, ct).ConfigureAwait(false),
                    ShouldBumpVersion: true,
                    ShouldWaitIdle: true);

            case "discard_potion":
                return new ActionDispatchResult(
                    await _dispatcher.RunAsync(() => ExecuteDiscardPotionOnMainThread(p), timeoutMs, ct).ConfigureAwait(false),
                    ShouldBumpVersion: true,
                    ShouldWaitIdle: true);

            case "end_turn":
                return await ExecuteEndTurnAsync(timeoutMs, waitForIdle, ct).ConfigureAwait(false);

            case "undo_end_turn":
                return await ExecuteUndoEndTurnAsync(timeoutMs, waitForIdle, ct).ConfigureAwait(false);

            case "vote_next_act":
                return await _dispatcher.RunAsync(ExecuteVoteNextActOnMainThread, timeoutMs, ct).ConfigureAwait(false);

            case "choose_option":
                return await ExecuteChooseOptionAsync(p, timeoutMs, ct).ConfigureAwait(false);

            case "choose_cards":
                return new ActionDispatchResult(
                    await ExecuteChooseCardsAsync(p, timeoutMs, ct).ConfigureAwait(false),
                    ShouldBumpVersion: true,
                    ShouldWaitIdle: true);

            case "proceed":
                return new ActionDispatchResult(
                    await ExecuteProceedAsync(timeoutMs, ct).ConfigureAwait(false),
                    ShouldBumpVersion: true,
                    ShouldWaitIdle: true);

            case "skip":
                return await _dispatcher.RunAsync(ExecuteSkipOnMainThread, timeoutMs, ct).ConfigureAwait(false);

            case "map_move":
                return await ExecuteMapMoveAsync(p, timeoutMs, waitForIdle, ct).ConfigureAwait(false);

            case "open_map":
                return new ActionDispatchResult(
                    await _dispatcher.RunAsync(ExecuteOpenMapOnMainThread, timeoutMs, ct).ConfigureAwait(false),
                    ShouldBumpVersion: true,
                    ShouldWaitIdle: true);

            case "close_map":
                return new ActionDispatchResult(
                    await _dispatcher.RunAsync(ExecuteCloseMapOnMainThread, timeoutMs, ct).ConfigureAwait(false),
                    ShouldBumpVersion: true,
                    ShouldWaitIdle: true);

            default:
                throw BridgeException.InvalidArgument(
                    $"Unknown action '{action}'. Supported: start_run, abandon_run, continue_run, play_card, use_potion, discard_potion, end_turn, undo_end_turn, vote_next_act, choose_option, choose_cards, proceed, skip, map_move, open_map, close_map, wait_idle, wait_for.");
        }
    }

    private async Task<string> ExecuteWaitForAsync(Dictionary<string, JsonElement>? p, int defaultTimeoutMs, CancellationToken ct)
    {
        var wantScreen = ParamHelpers.GetString(p, "screen")?.Trim();
        var wantOverlayType = ParamHelpers.GetString(p, "overlay_type")?.Trim();
        var wantInCombat = ParamHelpers.GetBool(p, "in_combat");
        var wantRoundGte = ParamHelpers.GetInt(p, "round_gte");
        var wantStateVersionGt = ParamHelpers.GetLong(p, "state_version_gt");
        var wantIsIdle = ParamHelpers.GetBool(p, "is_idle");
        var wantLogContains = ParamHelpers.GetString(p, "log_contains");
        var wantEventKind = ParamHelpers.GetString(p, "event_kind")?.Trim();
        var wantNodePath = ParamHelpers.GetString(p, "node_path")?.Trim();
        var wantLobbyPlayerCountGte = ParamHelpers.GetInt(p, "lobby_player_count_gte");
        var wantInRun = ParamHelpers.GetBool(p, "in_run");
        var wantAllPlayersReadyEndTurn = ParamHelpers.GetBool(p, "all_players_ready_end_turn");
        var wantTeammateEndedTurn = ParamHelpers.GetBool(p, "teammate_ended_turn");
        var wantMapVotesCountGte = ParamHelpers.GetInt(p, "map_votes_count_gte");
        var explicitSinceSeq = ParamHelpers.GetLong(p, "since_seq");
        var fresh = ParamHelpers.GetBool(p, "fresh") ?? false;

        var hasPredicate =
            !string.IsNullOrWhiteSpace(wantScreen) ||
            !string.IsNullOrWhiteSpace(wantOverlayType) ||
            wantInCombat.HasValue ||
            wantRoundGte.HasValue ||
            wantStateVersionGt.HasValue ||
            wantIsIdle.HasValue ||
            !string.IsNullOrWhiteSpace(wantLogContains) ||
            !string.IsNullOrWhiteSpace(wantEventKind) ||
            !string.IsNullOrWhiteSpace(wantNodePath) ||
            wantLobbyPlayerCountGte.HasValue ||
            wantInRun.HasValue ||
            wantAllPlayersReadyEndTurn.HasValue ||
            wantTeammateEndedTurn.HasValue ||
            wantMapVotesCountGte.HasValue;

        if (!hasPredicate)
        {
            throw BridgeException.InvalidArgument(
                "wait_for requires at least one predicate (screen, overlay_type, in_combat, round_gte, state_version_gt, is_idle, log_contains, event_kind, node_path, lobby_player_count_gte, in_run, all_players_ready_end_turn, teammate_ended_turn, map_votes_count_gte).");
        }

        var pollMs = Math.Clamp(ParamHelpers.GetInt(p, "poll_interval_ms") ?? 50, 20, 1000);
        var waitTimeoutMs = Math.Clamp(ParamHelpers.GetInt(p, "timeout_ms") ?? defaultTimeoutMs, 100, 60000);
        var sw = Stopwatch.StartNew();

        if (!string.IsNullOrWhiteSpace(wantEventKind) && _eventRecorder is { IsSubscribed: false })
        {
            try
            {
                await _dispatcher.RunAsync(
                    () => _eventRecorder.EnsureSubscribedOnMainThread(),
                    Math.Min(2000, waitTimeoutMs),
                    ct).ConfigureAwait(false);
            }
            catch
            {
                // Will retry inside the poll loop once startup finishes
            }
        }

        long eventSinceSeq;
        long logSinceSeq;
        if (explicitSinceSeq.HasValue)
        {
            eventSinceSeq = Math.Max(0, explicitSinceSeq.Value);
            logSinceSeq = Math.Max(0, explicitSinceSeq.Value);
        }
        else if (fresh)
        {
            eventSinceSeq = _eventRecorder?.LatestSeq ?? 0;
            logSinceSeq = _logBuffer.LatestSeq;
        }
        else
        {
            eventSinceSeq = 0;
            logSinceSeq = 0;
        }

        List<string> lastFailed = [];
        Dictionary<string, object?> lastObserved = new();

        while (!ct.IsCancellationRequested)
        {
            var snapshot = await _dispatcher.RunAsync(() =>
            {
                if (!string.IsNullOrWhiteSpace(wantEventKind))
                {
                    _eventRecorder?.EnsureSubscribedOnMainThread();
                }

                var startupComplete = GameHelpers.IsGameStartupComplete();
                var (screen, _) = _stateReader.DetectScreenOnMainThread();
                var inRun = startupComplete && RunManager.Instance.IsInProgress;
                var inCombat = inRun && CombatManager.Instance.IsInProgress;
                var round = inCombat ? CombatManager.Instance.DebugOnlyGetState()?.RoundNumber : null;
                var isIdle = _stateReader.IsIdleOnMainThread();
                var overlayType = !string.IsNullOrWhiteSpace(wantOverlayType)
                    ? _stateReader.ReadActiveOverlayTypeOnMainThread()
                    : null;

                var lobbyPlayerCount = CoopLobbyManager.Instance.PlayerCount;
                var allPlayersReadyEndTurn = false;
                var teammateEndedTurn = false;
                var mapVotesCount = 0;

                if (inRun)
                {
                    var rs = RunManager.Instance.DebugOnlyGetState();
                    if (rs?.Players is not null)
                    {
                        if (inCombat)
                        {
                            try { allPlayersReadyEndTurn = CombatManager.Instance.AllPlayersReadyToEndTurn(); } catch { }
                            foreach (var pl in rs.Players)
                            {
                                try
                                {
                                    if (!LocalContext.IsMe(pl) && CombatManager.Instance.IsPlayerReadyToEndTurn(pl))
                                    {
                                        teammateEndedTurn = true;
                                        break;
                                    }
                                }
                                catch { }
                            }
                        }

                        var mapSync = RunManager.Instance.MapSelectionSynchronizer;
                        if (mapSync is not null)
                        {
                            foreach (var pl in rs.Players)
                            {
                                try
                                {
                                    if (mapSync.GetVote(pl).HasValue) mapVotesCount++;
                                }
                                catch { }
                            }
                        }
                    }
                }

                bool? nodeExists = null;
                if (!string.IsNullOrWhiteSpace(wantNodePath))
                {
                    var root = _sceneInspector?.GetRootNode() ?? BridgeRuntimeNode.GetSceneTreeOnMainThread()?.Root;
                    if (root is not null)
                    {
                        var rel = wantNodePath.StartsWith("/root/", StringComparison.Ordinal)
                            ? wantNodePath.Substring("/root/".Length)
                            : wantNodePath;
                        var found = wantNodePath is "/root" or "/" ? root : root.GetNodeOrNull(rel);
                        nodeExists = found is not null && GodotObject.IsInstanceValid(found);
                    }
                    else
                    {
                        nodeExists = false;
                    }
                }

                return (screen, overlayType, inRun, inCombat, round, isIdle, nodeExists, lobbyPlayerCount, allPlayersReadyEndTurn, teammateEndedTurn, mapVotesCount);
            }, Math.Min(3000, waitTimeoutMs), ct).ConfigureAwait(false);

            var currentVersion = _versionTracker.Current;
            var failed = new List<string>();

            if (!string.IsNullOrWhiteSpace(wantScreen) &&
                !string.Equals(snapshot.screen, wantScreen, StringComparison.OrdinalIgnoreCase))
            {
                failed.Add($"screen (expected '{wantScreen}', got '{snapshot.screen}')");
            }

            if (!string.IsNullOrWhiteSpace(wantOverlayType) &&
                !string.Equals(snapshot.overlayType ?? "none", wantOverlayType, StringComparison.OrdinalIgnoreCase))
            {
                failed.Add($"overlay_type (expected '{wantOverlayType}', got '{snapshot.overlayType ?? "none"}')");
            }

            if (wantInRun.HasValue && snapshot.inRun != wantInRun.Value)
            {
                failed.Add($"in_run (expected {wantInRun.Value}, got {snapshot.inRun})");
            }

            if (wantInCombat.HasValue && snapshot.inCombat != wantInCombat.Value)
            {
                failed.Add($"in_combat (expected {wantInCombat.Value}, got {snapshot.inCombat})");
            }

            if (wantRoundGte.HasValue && (!snapshot.round.HasValue || snapshot.round.Value < wantRoundGte.Value))
            {
                failed.Add($"round_gte (expected >= {wantRoundGte.Value}, got {snapshot.round?.ToString() ?? "null"})");
            }

            if (wantStateVersionGt.HasValue && currentVersion <= wantStateVersionGt.Value)
            {
                failed.Add($"state_version_gt (expected > {wantStateVersionGt.Value}, got {currentVersion})");
            }

            if (wantIsIdle.HasValue && snapshot.isIdle != wantIsIdle.Value)
            {
                failed.Add($"is_idle (expected {wantIsIdle.Value}, got {snapshot.isIdle})");
            }

            if (wantLobbyPlayerCountGte.HasValue && snapshot.lobbyPlayerCount < wantLobbyPlayerCountGte.Value)
            {
                failed.Add($"lobby_player_count_gte (expected >= {wantLobbyPlayerCountGte.Value}, got {snapshot.lobbyPlayerCount})");
            }

            if (wantAllPlayersReadyEndTurn.HasValue && snapshot.allPlayersReadyEndTurn != wantAllPlayersReadyEndTurn.Value)
            {
                failed.Add($"all_players_ready_end_turn (expected {wantAllPlayersReadyEndTurn.Value}, got {snapshot.allPlayersReadyEndTurn})");
            }

            if (wantTeammateEndedTurn.HasValue && snapshot.teammateEndedTurn != wantTeammateEndedTurn.Value)
            {
                failed.Add($"teammate_ended_turn (expected {wantTeammateEndedTurn.Value}, got {snapshot.teammateEndedTurn})");
            }

            if (wantMapVotesCountGte.HasValue && snapshot.mapVotesCount < wantMapVotesCountGte.Value)
            {
                failed.Add($"map_votes_count_gte (expected >= {wantMapVotesCountGte.Value}, got {snapshot.mapVotesCount})");
            }

            bool? logMatched = null;
            if (!string.IsNullOrWhiteSpace(wantLogContains))
            {
                var logHits = _logBuffer.Query(sinceSeq: logSinceSeq, limit: 1, containsText: wantLogContains);
                logMatched = logHits.Entries.Count > 0;
                if (!logMatched.Value)
                {
                    failed.Add($"log_contains ('{wantLogContains}' not found)");
                }
            }

            bool? eventMatched = null;
            if (!string.IsNullOrWhiteSpace(wantEventKind))
            {
                eventMatched = _eventRecorder?.HasEventMatching(sinceSeq: eventSinceSeq, wantEventKind) ?? false;
                if (!eventMatched.Value)
                {
                    failed.Add($"event_kind ('{wantEventKind}' not observed)");
                }
            }

            if (!string.IsNullOrWhiteSpace(wantNodePath) && snapshot.nodeExists != true)
            {
                failed.Add($"node_path ('{wantNodePath}' not found)");
            }

            lastFailed = failed;
            lastObserved = new Dictionary<string, object?>
            {
                ["screen"] = snapshot.screen,
                ["overlay_type"] = snapshot.overlayType,
                ["in_run"] = snapshot.inRun,
                ["in_combat"] = snapshot.inCombat,
                ["round"] = snapshot.round,
                ["state_version"] = currentVersion,
                ["is_idle"] = snapshot.isIdle,
                ["lobby_player_count"] = snapshot.lobbyPlayerCount,
                ["all_players_ready_end_turn"] = snapshot.allPlayersReadyEndTurn,
                ["teammate_ended_turn"] = snapshot.teammateEndedTurn,
                ["map_votes_count"] = snapshot.mapVotesCount,
                ["log_matched"] = logMatched,
                ["event_matched"] = eventMatched,
                ["node_exists"] = snapshot.nodeExists
            };

            if (failed.Count == 0)
            {
                return $"wait_for predicates satisfied in {sw.ElapsedMilliseconds}ms.";
            }

            var remaining = waitTimeoutMs - (int)sw.ElapsedMilliseconds;
            if (remaining <= 0)
            {
                break;
            }

            await Task.Delay(Math.Min(pollMs, remaining), ct).ConfigureAwait(false);
        }

        throw BridgeException.Timeout(
            $"wait_for timed out after {waitTimeoutMs}ms ({lastFailed.Count} predicate(s) unsatisfied).",
            new
            {
                elapsed_ms = sw.ElapsedMilliseconds,
                failed_predicates = lastFailed,
                last_observed = lastObserved
            });
    }

    // -----------------------------------------------------------------------
    // Run lifecycle actions
    // -----------------------------------------------------------------------

    private async Task<string> ExecuteStartRunAsync(Dictionary<string, JsonElement>? p, int timeoutMs, CancellationToken ct)
    {
        var charQuery = ParamHelpers.GetString(p, "character_id")
            ?? throw BridgeException.InvalidArgument("'params.character_id' is required for start_run.");
        var seedInput = ParamHelpers.GetString(p, "seed");
        var ascension = Math.Clamp(ParamHelpers.GetInt(p, "ascension") ?? 0, 0, 20);
        var shouldSave = ParamHelpers.GetBool(p, "should_save") ?? false;
        var force = ParamHelpers.GetBool(p, "force") ?? false;

        var startTask = await _dispatcher.RunAsync<Task<string>>(() =>
        {
            GameHelpers.EnsureGameStartupComplete();
            var ngame = NGame.Instance!;

            if (RunManager.Instance.IsInProgress && !force)
            {
                throw BridgeException.IllegalAction(
                    "A run is already in progress. Pass force=true or call abandon_run first.");
            }

            var character = GameHelpers.ResolveModel<CharacterModel>(
                charQuery,
                c => GameHelpers.SafeLoc(c.Title, c.Id.Entry));
            if (character is null)
            {
                var available = ModelDb.All.OfType<CharacterModel>()
                    .Where(m => !m.IsMock)
                    .Select(m => m.Id.ToString())
                    .ToList();
                throw BridgeException.NotFound(
                    $"Character '{charQuery}' not found in ModelDb.",
                    new { requested = charQuery, available_characters = available });
            }

            if (CoopLobbyManager.Instance.IsActive)
            {
                CoopLobbyManager.Instance.Disconnect();
            }

            if (RunManager.Instance.IsInProgress)
            {
                RunManager.Instance.CleanUp();
            }

            var seedStr = string.IsNullOrWhiteSpace(seedInput) ? SeedHelper.GetRandomSeed() : seedInput.Trim();
            var unlockState = SaveManager.Instance.GenerateUnlockStateFromProgress();
            var acts = ActModel.GetRandomList(
                new Rng(StringHelper.GetDeterministicHashCode(seedStr)),
                unlockState,
                isMultiplayer: false).ToList();

            ngame.ReactionContainer.InitializeNetworking(new NetSingleplayerGameService());
            return StartRunInternalAsync(ngame, character, acts, seedStr, ascension, shouldSave);
        }, timeoutMs, ct).ConfigureAwait(false);

        using var cts = CancellationTokenSource.CreateLinkedTokenSource(ct);
        cts.CancelAfter(timeoutMs);
        var done = await Task.WhenAny(startTask, Task.Delay(Timeout.Infinite, cts.Token)).ConfigureAwait(false);
        if (done != startTask)
        {
            throw BridgeException.Timeout($"start_run did not complete within {timeoutMs}ms.");
        }

        return await startTask.ConfigureAwait(false);
    }

    private static async Task<string> StartRunInternalAsync(
        NGame ngame,
        CharacterModel character,
        List<ActModel> acts,
        string seedStr,
        int ascension,
        bool shouldSave)
    {
        await ngame.StartNewSingleplayerRun(
            character,
            shouldSave: shouldSave,
            acts,
            Array.Empty<ModifierModel>(),
            seedStr,
            GameMode.Standard,
            ascensionLevel: ascension);

        return $"Started new singleplayer run as {character.Id} (seed={seedStr}, ascension={ascension}, should_save={shouldSave}).";
    }

    private async Task<string> ExecuteAbandonRunAsync(Dictionary<string, JsonElement>? p, int timeoutMs, CancellationToken ct)
    {
        var deleteSave = ParamHelpers.GetBool(p, "delete_save") ?? false;

        var task = await _dispatcher.RunAsync<Task<string>>(() =>
        {
            GameHelpers.EnsureGameStartupComplete();
            var ngame = NGame.Instance!;

            if (RunManager.Instance.IsInProgress)
            {
                if (CoopLobbyManager.Instance.IsActive)
                {
                    CoopLobbyManager.Instance.Disconnect();
                }

                RunManager.Instance.CleanUp();
                return AbandonToMainMenuAsync(ngame);
            }

            if (ngame.MainMenu is not null && GodotObject.IsInstanceValid(ngame.MainMenu))
            {
                if (!SaveManager.Instance.HasRunSave)
                {
                    throw BridgeException.IllegalAction("No active or saved run to abandon.");
                }

                if (!deleteSave)
                {
                    throw BridgeException.IllegalAction(
                        "No active run is in progress, and abandoning from the main menu would permanently delete the saved run. Pass params.delete_save=true to confirm.");
                }

                ngame.MainMenu.AbandonRun();
                return Task.FromResult("Abandoned saved run from main menu.");
            }

            throw BridgeException.IllegalAction("No active run to abandon.");
        }, timeoutMs, ct).ConfigureAwait(false);

        using var cts = CancellationTokenSource.CreateLinkedTokenSource(ct);
        cts.CancelAfter(timeoutMs);
        var completed = await Task.WhenAny(task, Task.Delay(Timeout.Infinite, cts.Token)).ConfigureAwait(false);
        if (completed != task)
        {
            throw BridgeException.Timeout($"abandon_run timed out after {timeoutMs}ms.");
        }

        return await task.ConfigureAwait(false);
    }

    private static async Task<string> AbandonToMainMenuAsync(NGame ngame)
    {
        await ngame.ReturnToMainMenu();
        return "Abandoned active run and returned to main menu.";
    }

    private async Task<string> ExecuteContinueRunAsync(int timeoutMs, CancellationToken ct)
    {
        var task = await _dispatcher.RunAsync<Task<string>>(() =>
        {
            GameHelpers.EnsureGameStartupComplete();
            var ngame = NGame.Instance!;
            if (RunManager.Instance.IsInProgress)
            {
                throw BridgeException.IllegalAction("A run is already in progress.");
            }

            if (!SaveManager.Instance.HasRunSave)
            {
                throw BridgeException.IllegalAction("No saved run available to continue.");
            }

            if (CoopLobbyManager.Instance.IsActive)
            {
                CoopLobbyManager.Instance.Disconnect();
            }

            if (ngame.MainMenu is not null && GodotObject.IsInstanceValid(ngame.MainMenu))
            {
                if (MainMenuContinueButtonField?.GetValue(ngame.MainMenu) is NClickableControl continueBtn &&
                    GodotObject.IsInstanceValid(continueBtn) && continueBtn.IsEnabled)
                {
                    continueBtn.ForceClick();
                    return Task.FromResult("Triggered continue run on main menu.");
                }
            }

            return ContinueSavedRunDirectAsync(ngame);
        }, timeoutMs, ct).ConfigureAwait(false);

        using var cts = CancellationTokenSource.CreateLinkedTokenSource(ct);
        cts.CancelAfter(timeoutMs);
        var completed = await Task.WhenAny(task, Task.Delay(Timeout.Infinite, cts.Token)).ConfigureAwait(false);
        if (completed != task)
        {
            throw BridgeException.Timeout($"continue_run timed out after {timeoutMs}ms.");
        }

        return await task.ConfigureAwait(false);
    }

    private static async Task<string> ContinueSavedRunDirectAsync(NGame ngame)
    {
        var readResult = SaveManager.Instance.LoadRunSave();
        if (!readResult.Success || readResult.SaveData is null)
        {
            throw BridgeException.ActionFailed("Failed to load saved run data.");
        }

        var save = readResult.SaveData;
        var runState = RunState.FromSerializable(save);
        ngame.ReactionContainer.InitializeNetworking(new NetSingleplayerGameService());
        await RunManager.Instance.SetUpSavedSingleplayer(runState, save);
        await ngame.LoadRun(runState, save.PreFinishedRoom);
        if (ngame.Transition is not null)
        {
            await ngame.Transition.FadeIn();
        }

        return "Loaded and continued saved run.";
    }

    // -----------------------------------------------------------------------
    // Combat actions
    // -----------------------------------------------------------------------

    private static string ExecutePlayCardOnMainThread(Dictionary<string, JsonElement>? p)
    {
        var (_, me, cs, pcs) = RequirePlayerPlayPhase();

        var cardIndex = ParamHelpers.GetInt(p, "card_index");
        var instanceId = ParamHelpers.GetString(p, "instance_id");
        var cardId = ParamHelpers.GetString(p, "card_id");
        var targetIndex = ParamHelpers.GetInt(p, "target_index");

        CardModel? card = null;
        var hand = pcs.Hand.Cards;

        if (cardIndex.HasValue)
        {
            if (cardIndex.Value < 0 || cardIndex.Value >= hand.Count)
            {
                throw BridgeException.ValidationError(
                    $"card_index {cardIndex.Value} out of range (hand size {hand.Count}).");
            }

            card = hand[cardIndex.Value];
        }
        else if (!string.IsNullOrWhiteSpace(instanceId))
        {
            card = hand.FirstOrDefault(c =>
                string.Equals(GameHelpers.GetCardInstanceId(c), instanceId, StringComparison.OrdinalIgnoreCase));
        }
        else if (!string.IsNullOrWhiteSpace(cardId))
        {
            card = hand.FirstOrDefault(c =>
                string.Equals(c.Id.ToString(), cardId, StringComparison.OrdinalIgnoreCase) ||
                string.Equals(c.Id.Entry, cardId, StringComparison.OrdinalIgnoreCase) ||
                string.Equals(c.Title, cardId, StringComparison.OrdinalIgnoreCase));
        }
        else
        {
            throw BridgeException.InvalidArgument("play_card requires 'card_index', 'instance_id', or 'card_id'.");
        }

        if (card is null)
        {
            throw BridgeException.NotFound("Specified card was not found in hand.");
        }

        if (!card.CanPlay(out var reason, out var preventer))
        {
            throw BridgeException.IllegalAction(
                $"Card '{card.Title ?? card.Id.Entry}' is not playable right now ({reason}).",
                new { card_id = card.Id.ToString(), reason = reason.ToString(), preventer = preventer?.Id.ToString() });
        }

        // Verified from CardModel.IsValidTarget in sts2.dll (differs from PotionModel!):
        // CardModel expects target == null for TargetType.Self / AnyPlayer / AllEnemies / None,
        // and non-null ONLY for TargetType.AnyEnemy and TargetType.AnyAlly.
        Creature? target = null;
        if (card.TargetType == TargetType.AnyEnemy)
        {
            target = ResolveEnemyTarget(cs, targetIndex);
        }
        else if (card.TargetType == TargetType.AnyAlly)
        {
            target = me.Creature;
        }

        if (!card.CanPlayTargeting(target))
        {
            throw BridgeException.IllegalAction(
                $"Card '{card.Title ?? card.Id.Entry}' cannot target '{target?.Name ?? "none"}'.");
        }

        var enqueued = card.TryManualPlay(target);
        if (!enqueued)
        {
            throw BridgeException.IllegalAction(
                $"TryManualPlay returned false for card '{card.Title ?? card.Id.Entry}'.");
        }

        return target is not null
            ? $"Played {card.Title ?? card.Id.Entry} targeting {target.Name}."
            : $"Played {card.Title ?? card.Id.Entry}.";
    }

    private static string ExecuteUsePotionOnMainThread(Dictionary<string, JsonElement>? p)
    {
        GameHelpers.EnsureGameStartupComplete();
        if (!RunManager.Instance.IsInProgress)
        {
            throw BridgeException.IllegalAction("Cannot use potion: no active run.");
        }

        var slot = ParamHelpers.GetInt(p, "slot")
            ?? throw BridgeException.InvalidArgument("'params.slot' (0-based int) is required for use_potion.");
        var targetIndex = ParamHelpers.GetInt(p, "target_index");

        var rs = RunManager.Instance.DebugOnlyGetState()
            ?? throw BridgeException.IllegalAction("RunState is null.");
        var me = LocalContext.GetMe(rs)
            ?? throw BridgeException.IllegalAction("Local player not found.");

        if (slot < 0 || slot >= me.PotionSlots.Count)
        {
            throw BridgeException.ValidationError($"Potion slot {slot} out of range (slots: {me.PotionSlots.Count}).");
        }

        var potion = me.PotionSlots[slot];
        if (potion is null)
        {
            throw BridgeException.IllegalAction($"Potion slot {slot} is empty.");
        }

        var inCombat = CombatManager.Instance.IsInProgress;
        if (!StateReader.CanUsePotion(potion, me, inCombat, me.PlayerCombatState))
        {
            throw BridgeException.IllegalAction($"Potion '{potion.Id}' in slot {slot} cannot be used right now.");
        }

        // Verified from PotionModel.IsValidTarget in sts2.dll:
        // Self/AnyPlayer require me.Creature; AnyAlly requires same-side alive creature != Owner.Creature.
        Creature? target = null;
        if (potion.TargetType == TargetType.AnyEnemy)
        {
            var cs = CombatManager.Instance.DebugOnlyGetState()
                ?? throw BridgeException.IllegalAction("Enemy-targeted potion requires active combat.");
            target = ResolveEnemyTarget(cs, targetIndex);
        }
        else if (potion.TargetType is TargetType.Self or TargetType.AnyPlayer)
        {
            target = me.Creature;
        }
        else if (potion.TargetType == TargetType.AnyAlly)
        {
            var cs = CombatManager.Instance.DebugOnlyGetState();
            target = cs?.Allies.FirstOrDefault(c => c.IsAlive && c != me.Creature);
        }

        if (!potion.IsValidTarget(target))
        {
            throw BridgeException.IllegalAction($"Invalid target for potion '{potion.Id}'.");
        }

        potion.EnqueueManualUse(target);
        var name = GameHelpers.SafeLoc(potion.Title, potion.Id.Entry);
        return target is not null
            ? $"Used potion {name} (slot {slot}) targeting {target.Name}."
            : $"Used potion {name} (slot {slot}).";
    }

    private static string ExecuteDiscardPotionOnMainThread(Dictionary<string, JsonElement>? p)
    {
        GameHelpers.EnsureGameStartupComplete();
        if (!RunManager.Instance.IsInProgress)
        {
            throw BridgeException.IllegalAction("Cannot discard potion: no active run.");
        }

        var slot = ParamHelpers.GetInt(p, "slot")
            ?? throw BridgeException.InvalidArgument("'params.slot' (0-based int) is required for discard_potion.");

        var rs = RunManager.Instance.DebugOnlyGetState()
            ?? throw BridgeException.IllegalAction("RunState is null.");
        var me = LocalContext.GetMe(rs)
            ?? throw BridgeException.IllegalAction("Local player not found.");

        if (slot < 0 || slot >= me.PotionSlots.Count)
        {
            throw BridgeException.ValidationError($"Potion slot {slot} out of range.");
        }

        if (me.PotionSlots[slot] is null)
        {
            throw BridgeException.IllegalAction($"Potion slot {slot} is already empty.");
        }

        RunManager.Instance.ActionQueueSynchronizer.RequestEnqueue(
            new DiscardPotionGameAction(me, (uint)slot, CombatManager.Instance.IsInProgress));
        return $"Discarded potion in slot {slot}.";
    }

    private async Task<ActionDispatchResult> ExecuteEndTurnAsync(int timeoutMs, bool waitForIdle, CancellationToken ct)
    {
        var (turnNumber, roundNumber, isMultiplayer) = await _dispatcher.RunAsync(() =>
        {
            var (rs, me, cs, pcs) = RequirePlayerPlayPhase();
            if (CombatManager.Instance.IsPlayerReadyToEndTurn(me))
            {
                throw BridgeException.IllegalAction("Local player has already ended their turn.");
            }

            var turn = pcs.TurnNumber;
            var round = cs.RoundNumber;
            var mp = rs.Players.Count > 1;
            RunManager.Instance.ActionQueueSynchronizer.RequestEnqueue(new EndPlayerTurnAction(me, turn));
            return (turn, round, mp);
        }, timeoutMs, ct).ConfigureAwait(false);

        if (!isMultiplayer)
        {
            return new ActionDispatchResult(
                $"Ended player turn {turnNumber}.",
                ShouldBumpVersion: true,
                ShouldWaitIdle: true,
                Details: new Dictionary<string, object?>
                {
                    ["turn_number"] = turnNumber,
                    ["waiting_for_teammates"] = false
                });
        }

        if (!waitForIdle)
        {
            var waitingNow = await _dispatcher.RunAsync(() =>
            {
                if (!CombatManager.Instance.IsInProgress) return false;
                var rs = RunManager.Instance.DebugOnlyGetState();
                var me = rs is not null ? LocalContext.GetMe(rs) : null;
                return me is not null &&
                       CombatManager.Instance.IsPlayerReadyToEndTurn(me) &&
                       !CombatManager.Instance.AllPlayersReadyToEndTurn();
            }, Math.Min(2000, timeoutMs), ct).ConfigureAwait(false);

            return new ActionDispatchResult(
                waitingNow
                    ? $"Ended player turn {turnNumber} (waiting for teammates)."
                    : $"Ended player turn {turnNumber}.",
                ShouldBumpVersion: true,
                ShouldWaitIdle: false,
                Details: new Dictionary<string, object?>
                {
                    ["turn_number"] = turnNumber,
                    ["waiting_for_teammates"] = waitingNow
                });
        }

        // In Co-op: wait until local player is marked ready-to-end-turn (if waiting for teammates,
        // stop immediately without hanging!) OR if all players ended turn, wait for enemy turn/next turn to settle.
        var sw = Stopwatch.StartNew();
        await Task.Delay(60, ct).ConfigureAwait(false);

        var waitingForTeammates = false;
        while (sw.ElapsedMilliseconds < timeoutMs && !ct.IsCancellationRequested)
        {
            var probe = await _dispatcher.RunAsync(() =>
            {
                if (!CombatManager.Instance.IsInProgress)
                {
                    // Wait until post-combat transition settles (e.g., NRewardsScreen or NGameOverScreen
                    // pushed onto NOverlayStack) rather than settling prematurely mid-transition.
                    return (Done: _stateReader.IsIdleOnMainThread(), WaitingForTeammates: false);
                }

                var rs = RunManager.Instance.DebugOnlyGetState();
                var me = rs is not null ? LocalContext.GetMe(rs) : null;
                var cs = CombatManager.Instance.DebugOnlyGetState();
                var pcs = me?.PlayerCombatState;
                if (me is null || cs is null)
                {
                    return (Done: _stateReader.IsIdleOnMainThread(), WaitingForTeammates: false);
                }

                var turnAdvanced = cs.RoundNumber > roundNumber || (pcs is not null && pcs.TurnNumber > turnNumber);
                if (turnAdvanced)
                {
                    return (Done: _stateReader.IsIdleOnMainThread(), WaitingForTeammates: false);
                }

                var localReady = CombatManager.Instance.IsPlayerReadyToEndTurn(me);
                var allReady = CombatManager.Instance.AllPlayersReadyToEndTurn();
                var executorRunning = RunManager.Instance.ActionExecutor?.IsRunning ?? false;

                if (localReady && !allReady && !executorRunning)
                {
                    return (Done: true, WaitingForTeammates: true);
                }

                return (Done: false, WaitingForTeammates: localReady && !allReady);
            }, Math.Min(3000, timeoutMs), ct).ConfigureAwait(false);

            waitingForTeammates = probe.WaitingForTeammates;
            if (probe.Done)
            {
                break;
            }

            var remaining = timeoutMs - (int)sw.ElapsedMilliseconds;
            if (remaining <= 0) break;
            await Task.Delay(Math.Min(50, remaining), ct).ConfigureAwait(false);
        }

        return new ActionDispatchResult(
            waitingForTeammates
                ? $"Ended player turn {turnNumber} (waiting for teammates)."
                : $"Ended player turn {turnNumber}.",
            ShouldBumpVersion: true,
            ShouldWaitIdle: false,
            Details: new Dictionary<string, object?>
            {
                ["turn_number"] = turnNumber,
                ["waiting_for_teammates"] = waitingForTeammates
            });
    }

    private async Task<ActionDispatchResult> ExecuteUndoEndTurnAsync(int timeoutMs, bool waitForIdle, CancellationToken ct)
    {
        var (turnNumber, roundNumber) = await _dispatcher.RunAsync(() =>
        {
            GameHelpers.EnsureGameStartupComplete();
            if (!RunManager.Instance.IsInProgress || !CombatManager.Instance.IsInProgress)
            {
                throw BridgeException.IllegalAction("undo_end_turn requires an active combat encounter.");
            }

            var rs = RunManager.Instance.DebugOnlyGetState()
                ?? throw BridgeException.IllegalAction("RunState is null.");
            var me = LocalContext.GetMe(rs)
                ?? throw BridgeException.IllegalAction("Local player not found.");
            var cs = CombatManager.Instance.DebugOnlyGetState()
                ?? throw BridgeException.IllegalAction("CombatState is null.");
            var pcs = me.PlayerCombatState
                ?? throw BridgeException.IllegalAction("PlayerCombatState is null.");

            var cm = CombatManager.Instance;
            if (!cm.IsPlayerReadyToEndTurn(me))
            {
                throw BridgeException.IllegalAction("Cannot undo_end_turn: local player has not ended their turn.");
            }

            if (cs.CurrentSide != CombatSide.Player || cm.EndingPlayerTurnPhaseOne || cm.EndingPlayerTurnPhaseTwo)
            {
                throw BridgeException.IllegalAction("Cannot undo_end_turn: turn end is already in progress.");
            }

            var turn = pcs.TurnNumber;
            RunManager.Instance.ActionQueueSynchronizer.RequestEnqueue(new UndoEndPlayerTurnAction(me, turn));
            return (turn, cs.RoundNumber);
        }, timeoutMs, ct).ConfigureAwait(false);

        var undone = true;
        if (waitForIdle)
        {
            var sw = Stopwatch.StartNew();
            await Task.Delay(50, ct).ConfigureAwait(false);

            while (sw.ElapsedMilliseconds < timeoutMs && !ct.IsCancellationRequested)
            {
                var probe = await _dispatcher.RunAsync(() =>
                {
                    if (!CombatManager.Instance.IsInProgress)
                    {
                        return (Done: true, Undone: false);
                    }

                    var rs = RunManager.Instance.DebugOnlyGetState();
                    var me = rs is not null ? LocalContext.GetMe(rs) : null;
                    var cs = CombatManager.Instance.DebugOnlyGetState();
                    var pcs = me?.PlayerCombatState;
                    if (me is null || cs is null || pcs is null)
                    {
                        return (Done: true, Undone: false);
                    }

                    if (cs.RoundNumber > roundNumber || pcs.TurnNumber > turnNumber)
                    {
                        return (Done: true, Undone: false);
                    }

                    var stillReady = CombatManager.Instance.IsPlayerReadyToEndTurn(me);
                    if (!stillReady && !CombatManager.Instance.PlayerActionsDisabled)
                    {
                        return (Done: true, Undone: true);
                    }

                    return (Done: false, Undone: !stillReady);
                }, Math.Min(3000, timeoutMs), ct).ConfigureAwait(false);

                undone = probe.Undone;
                if (probe.Done) break;

                var remaining = timeoutMs - (int)sw.ElapsedMilliseconds;
                if (remaining <= 0) break;
                await Task.Delay(Math.Min(50, remaining), ct).ConfigureAwait(false);
            }
        }

        return new ActionDispatchResult(
            undone
                ? $"Undid end turn for turn {turnNumber}."
                : $"undo_end_turn submitted for turn {turnNumber}, but turn already advanced.",
            ShouldBumpVersion: true,
            ShouldWaitIdle: false,
            Details: new Dictionary<string, object?>
            {
                ["undone"] = undone,
                ["turn_number"] = turnNumber
            });
    }

    private static ActionDispatchResult ExecuteVoteNextActOnMainThread()
    {
        GameHelpers.EnsureGameStartupComplete();
        if (!RunManager.Instance.IsInProgress)
        {
            throw BridgeException.IllegalAction("Cannot vote_next_act: no active run.");
        }

        if (CombatManager.Instance.IsInProgress)
        {
            throw BridgeException.IllegalAction("Cannot vote_next_act while combat is still in progress.");
        }

        var rs = RunManager.Instance.DebugOnlyGetState()
            ?? throw BridgeException.IllegalAction("RunState is null.");
        var me = LocalContext.GetMe(rs)
            ?? throw BridgeException.IllegalAction("Local player not found.");

        // Match NRewardsScreen.OnProceedButtonPressed + ActChangeSynchronizer:
        // Only allow act transition vote after a boss room has completed (and not the first boss
        // of a double-boss act) or in a non-final-act victory room.
        var currentRoom = rs.CurrentRoom;
        var isCompletedBoss = currentRoom is CombatRoom { RoomType: RoomType.Boss, IsPreFinished: true };
        var isFirstOfDoubleBoss =
            rs.Map?.SecondBossMapPoint is not null &&
            rs.CurrentMapCoord == rs.Map.BossMapPoint?.coord;
        var isNonFinalVictoryRoom =
            currentRoom is { IsVictoryRoom: true } &&
            rs.CurrentActIndex < rs.Acts.Count - 1;

        if ((!isCompletedBoss || isFirstOfDoubleBoss) && !isNonFinalVictoryRoom)
        {
            throw BridgeException.IllegalAction(
                "Cannot vote_next_act: no act transition is available in the current room.",
                new
                {
                    act_index = rs.CurrentActIndex,
                    room_type = currentRoom?.RoomType.ToString(),
                    is_pre_finished = currentRoom?.IsPreFinished ?? false
                });
        }

        var actSync = RunManager.Instance.ActChangeSynchronizer
            ?? throw BridgeException.IllegalAction("ActChangeSynchronizer is not available.");

        var actIndex = rs.CurrentActIndex;
        if (!(currentRoom?.IsVictoryRoom ?? false) &&
            ActChangeLastTransitionField?.GetValue(actSync) is int lastTransitionIdx &&
            actIndex <= lastTransitionIdx)
        {
            throw BridgeException.IllegalAction(
                $"Act transition from act index {actIndex} has already been triggered.");
        }

        if (ActChangeReadyPlayersField?.GetValue(actSync) is List<bool> readyPlayers)
        {
            var slotIdx = rs.GetPlayerSlotIndex(me);
            if (slotIdx >= 0 && slotIdx < readyPlayers.Count && readyPlayers[slotIdx])
            {
                throw BridgeException.IllegalAction(
                    $"Local player has already voted to move to the next act from act index {actIndex}.");
            }
        }

        RunManager.Instance.ActionQueueSynchronizer.RequestEnqueue(new VoteToMoveToNextActAction(me, actIndex));

        var waiting = false;
        try
        {
            waiting = actSync.IsWaitingForOtherPlayers();
        }
        catch { }

        return new ActionDispatchResult(
            waiting
                ? $"Voted to move to next act from act index {actIndex} (waiting for other players)."
                : $"Voted to move to next act from act index {actIndex}.",
            ShouldBumpVersion: true,
            ShouldWaitIdle: true,
            Details: new Dictionary<string, object?>
            {
                ["act_index"] = actIndex,
                ["waiting_for_other_players"] = waiting
            });
    }

    // -----------------------------------------------------------------------
    // Overlay / Room / Map actions (v1.2 hardened)
    // -----------------------------------------------------------------------

    private async Task<ActionDispatchResult> ExecuteChooseOptionAsync(Dictionary<string, JsonElement>? p, int timeoutMs, CancellationToken ct)
    {
        var index = ParamHelpers.GetInt(p, "index");
        var id = ParamHelpers.GetString(p, "id");
        var label = ParamHelpers.GetString(p, "label");

        if (!index.HasValue && string.IsNullOrWhiteSpace(id) && string.IsNullOrWhiteSpace(label))
        {
            throw BridgeException.InvalidArgument("choose_option requires 'index', 'id', or 'label'.");
        }

        var pendingTask = await _dispatcher.RunAsync<Task<ActionDispatchResult>?>(() =>
        {
            GameHelpers.EnsureGameStartupComplete();

            // 1. Modal popup
            var modalContainer = NModalContainer.Instance;
            if (modalContainer is not null && GodotObject.IsInstanceValid(modalContainer) &&
                modalContainer.OpenModal is Node modalNode && GodotObject.IsInstanceValid(modalNode))
            {
                var btns = GameHelpers.FindAll<NClickableControl>(modalNode)
                    .Where(b => b.IsVisibleInTree() && b.IsEnabled)
                    .ToList();
                var chosen = PickOption(btns, index, id, label,
                    b => b.Name.ToString(),
                    b => StateReader.ExtractNodeText(b) ?? b.Name.ToString());
                chosen.ForceClick();
                return Task.FromResult(new ActionDispatchResult($"Clicked modal button '{chosen.Name}'.", true, true));
            }

            // 2. Capstone screen
            var capstone = NCapstoneContainer.Instance;
            if (capstone is not null && GodotObject.IsInstanceValid(capstone) &&
                capstone.InUse && capstone.CurrentCapstoneScreen is Node capNode && GodotObject.IsInstanceValid(capNode))
            {
                var btns = GameHelpers.FindAll<NClickableControl>(capNode)
                    .Where(b => b.IsVisibleInTree() && b.IsEnabled)
                    .ToList();
                var chosen = PickOption(btns, index, id, label,
                    b => b.Name.ToString(),
                    b => StateReader.ExtractNodeText(b) ?? b.Name.ToString());
                chosen.ForceClick();
                return Task.FromResult(new ActionDispatchResult($"Clicked capstone button '{chosen.Name}'.", true, true));
            }

            // 2b. Map screen covers overlays and room controls (StackIsCovered == true)
            if (NMapScreen.Instance is { IsOpen: true } openMap && GodotObject.IsInstanceValid(openMap))
            {
                throw BridgeException.IllegalAction(
                    "Cannot choose_option while the map screen is open and covering overlays/rooms. Call close_map or map_move first.");
            }

            // 3. Overlay stack screens
            var topOverlay = NOverlayStack.Instance?.Peek();
            if (topOverlay is not null && (topOverlay is not GodotObject topOverlayObj || GodotObject.IsInstanceValid(topOverlayObj)))
            {
                switch (topOverlay)
                {
                    case NRewardsScreen rewardsScreen:
                    {
                        var btns = GameHelpers.FindAll<NRewardButton>(rewardsScreen)
                            .Where(b => b.IsVisibleInTree() && b.IsEnabled)
                            .ToList();
                        var chosen = PickOption(btns, index, id, label,
                            (b, i) => $"reward_{i}",
                            (b, _) => b.Reward is not null ? GameHelpers.SafeLoc(b.Reward.Description) : "");
                        chosen.ForceClick();
                        return Task.FromResult(new ActionDispatchResult($"Claimed reward '{GameHelpers.SafeLoc(chosen.Reward?.Description, "reward")}'.", true, true));
                    }

                    case NCardRewardSelectionScreen cardRewardScreen:
                    {
                        var cardRow = CardRewardCardRowField?.GetValue(cardRewardScreen) as Node;
                        var holders = (cardRow is not null
                                ? GameHelpers.FindAll<NCardHolder>(cardRow)
                                : GameHelpers.FindAll<NCardHolder>(cardRewardScreen))
                            .Where(h => h.CardModel is not null && h.IsVisibleInTree())
                            .ToList();

                        var extraOptions = CardRewardExtraOptionsField?.GetValue(cardRewardScreen) as IReadOnlyList<CardRewardAlternative>;
                        var altContainer = CardRewardAltContainerField?.GetValue(cardRewardScreen) as Node;
                        var altBtns = (altContainer is not null
                                ? altContainer.GetChildren().OfType<NCardRewardAlternativeButton>()
                                : GameHelpers.FindAll<NCardRewardAlternativeButton>(cardRewardScreen))
                            .Where(b => b.IsVisibleInTree())
                            .ToList();

                        // Unified list matching StateReader's options ordering: cards [0..holders-1], then alternatives [holders..]
                        var combined = new List<(string Id, string Label, Action Click)>();
                        foreach (var h in holders)
                        {
                            var localH = h;
                            combined.Add((
                                localH.CardModel!.Id.ToString(),
                                localH.CardModel!.Title ?? localH.CardModel!.Id.Entry,
                                () => localH.EmitSignal(NCardHolder.SignalName.Pressed, localH)));
                        }

                        for (var a = 0; a < altBtns.Count; a++)
                        {
                            var localBtn = altBtns[a];
                            var altModel = (extraOptions is not null && a < extraOptions.Count) ? extraOptions[a] : null;
                            var rawOptId = altModel?.OptionId ?? (AltButtonOptionNameField?.GetValue(localBtn) as string) ?? $"ALT_{a}";
                            var altId = rawOptId.StartsWith("ALT_", StringComparison.OrdinalIgnoreCase)
                                ? rawOptId.ToUpperInvariant()
                                : "ALT_" + rawOptId.ToUpperInvariant();
                            var altLabel = altModel is not null ? GameHelpers.SafeLoc(altModel.Title, rawOptId) : rawOptId;

                            combined.Add((
                                altId,
                                altLabel,
                                () =>
                                {
                                    if (!localBtn.IsEnabled)
                                    {
                                        throw BridgeException.IllegalAction($"Card reward alternative '{altLabel}' is disabled.");
                                    }

                                    localBtn.ForceClick();
                                }));
                        }

                        var chosen = PickOption(combined, index, id, label, x => x.Id, x => x.Label);
                        chosen.Click();
                        return Task.FromResult(new ActionDispatchResult($"Selected card reward option '{chosen.Label}'.", true, true));
                    }

                    case NChooseARelicSelection relicScreen:
                    {
                        var holders = GameHelpers.FindAll<NRelicBasicHolder>(relicScreen)
                            .Where(h => h.IsVisibleInTree())
                            .ToList();
                        var chosen = PickOption(holders, index, id, label,
                            h => h.Relic?.Model?.Id.ToString() ?? "",
                            h => h.Relic?.Model is { } m ? GameHelpers.SafeLoc(m.Title, m.Id.Entry) : "");
                        if (chosen is NClickableControl clickable)
                        {
                            clickable.ForceClick();
                        }
                        else
                        {
                            var innerClickable = GameHelpers.FindFirst<NClickableControl>(chosen);
                            if (innerClickable is not null) innerClickable.ForceClick();
                            else chosen.EmitSignal(NClickableControl.SignalName.Released, chosen);
                        }

                        return Task.FromResult(new ActionDispatchResult($"Selected relic '{chosen.Relic?.Model?.Id}'.", true, true));
                    }

                    case NChooseABundleSelectionScreen bundleScreen:
                    {
                        var bundles = GameHelpers.FindAll<NCardBundle>(bundleScreen)
                            .Where(b => b.IsVisibleInTree())
                            .ToList();
                        var chosen = PickOption(bundles, index, id, label,
                            (_, idx) => $"bundle_{idx}",
                            (_, idx) => $"Card Bundle {idx + 1}");
                        chosen.Hitbox.ForceClick();
                        GameHelpers.FindFirst<NConfirmButton>(bundleScreen)?.ForceClick();
                        return Task.FromResult(new ActionDispatchResult("Selected card bundle.", true, true));
                    }

                    case NGameOverScreen:
                        throw BridgeException.IllegalAction(
                            "Cannot choose_option on game_over/victory screen; call 'proceed' to return to main menu.");

                    case NCardGridSelectionScreen or NChooseACardSelectionScreen:
                        throw BridgeException.IllegalAction(
                            $"Active card selection overlay '{topOverlay.GetType().Name}' requires 'choose_cards', 'skip', or 'proceed', not 'choose_option'.");

                    default:
                    {
                        // Match StateReader's default overlay_button listing; NEVER fall through to room controls underneath!
                        if (topOverlay is Node overlayNode && GodotObject.IsInstanceValid(overlayNode))
                        {
                            var btns = GameHelpers.FindAll<NClickableControl>(overlayNode)
                                .Where(b => b.IsVisibleInTree() && b.IsEnabled)
                                .Take(20)
                                .ToList();
                            if (btns.Count > 0)
                            {
                                var chosen = PickOption(btns, index, id, label,
                                    b => b.Name.ToString(),
                                    b => StateReader.ExtractNodeText(b) ?? b.Name.ToString());
                                chosen.ForceClick();
                                return Task.FromResult(new ActionDispatchResult(
                                    $"Clicked overlay button '{chosen.Name}' on {topOverlay.GetType().Name}.",
                                    true, true));
                            }
                        }

                        throw BridgeException.IllegalAction(
                            $"Active overlay '{topOverlay.GetType().Name}' has no selectable buttons for choose_option.");
                    }
                }
            }

            // 3b. In-combat hand card selection must never fall through to room controls
            if (NPlayerHand.Instance is { IsInCardSelection: true } activeHand && GodotObject.IsInstanceValid(activeHand))
            {
                throw BridgeException.IllegalAction(
                    "Cannot choose_option while hand card selection is active; use 'choose_cards', 'skip', or 'proceed'.");
            }

            // 4. Event Room (Co-op shared event voting via EventSynchronizer.ChooseLocalOption)
            var eventRoom = NRun.Instance?.EventRoom;
            if (eventRoom is not null && GodotObject.IsInstanceValid(eventRoom))
            {
                var optBtns = GameHelpers.FindAll<NEventOptionButton>(eventRoom)
                    .Where(b => b.IsVisibleInTree())
                    .ToList();
                if (optBtns.Count > 0)
                {
                    var chosen = PickOption(optBtns, index, id, label,
                        b => b.Option?.TextKey ?? "",
                        b => b.Option is not null ? GameHelpers.SafeLoc(b.Option.Title) : "");
                    if (!chosen.IsEnabled || (chosen.Option?.IsLocked ?? false))
                    {
                        throw BridgeException.IllegalAction("Selected event option is locked or disabled.");
                    }

                    var eventTitle = GameHelpers.SafeLoc(chosen.Option?.Title, "option");
                    var isProceed = chosen.Option?.IsProceed ?? false;
                    var eventSync = RunManager.Instance.EventSynchronizer;
                    var isShared = false;
                    if (!isProceed && eventSync is not null && eventSync.Events is { Count: > 0 })
                    {
                        try { isShared = eventSync.IsShared; } catch { }
                    }

                    if (isShared && eventSync is not null)
                    {
                        var optIdx = EventOptionButtonIndexProp?.GetValue(chosen) is int rawIdx
                            ? rawIdx
                            : optBtns.IndexOf(chosen);
                        eventSync.ChooseLocalOption(optIdx);
                        return Task.FromResult(new ActionDispatchResult(
                            $"Voted for shared event option '{eventTitle}' (index {optIdx}).",
                            ShouldBumpVersion: true,
                            ShouldWaitIdle: true,
                            Details: new Dictionary<string, object?>
                            {
                                ["is_shared"] = true,
                                ["option_index"] = optIdx,
                                ["voted"] = true
                            }));
                    }

                    chosen.ForceClick();
                    return Task.FromResult(new ActionDispatchResult($"Chose event option '{eventTitle}'.", true, true));
                }

                var ancientLayout = GameHelpers.FindFirst<NAncientEventLayout>(eventRoom);
                var dialogueHitbox = ancientLayout?.GetNodeOrNull<NButton>("%DialogueHitbox");
                if (dialogueHitbox is not null && dialogueHitbox.IsVisibleInTree())
                {
                    dialogueHitbox.EmitSignal(NClickableControl.SignalName.Released, dialogueHitbox);
                    return Task.FromResult(new ActionDispatchResult("Advanced ancient dialogue.", true, true));
                }
            }

            // 5. Rest Site Room
            var restRoom = NRun.Instance?.RestSiteRoom;
            if (restRoom is not null && GodotObject.IsInstanceValid(restRoom))
            {
                var restBtns = GameHelpers.FindAll<NRestSiteButton>(restRoom)
                    .Where(b => b.IsVisibleInTree())
                    .ToList();
                var chosen = PickOption(restBtns, index, id, label,
                    b => b.Option?.OptionId ?? "",
                    b => b.Option is not null ? GameHelpers.SafeLoc(b.Option.Title) : "");
                if (!chosen.IsEnabled || !(chosen.Option?.IsEnabled ?? true))
                {
                    throw BridgeException.IllegalAction($"Rest site option '{chosen.Option?.OptionId}' is disabled.");
                }

                chosen.ForceClick();
                return Task.FromResult(new ActionDispatchResult($"Chose rest site option '{GameHelpers.SafeLoc(chosen.Option?.Title, chosen.Option?.OptionId ?? "")}'.", true, true));
            }

            // 6. Merchant / Shop Room
            var shopRoom = NRun.Instance?.MerchantRoom;
            if (shopRoom is not null && GodotObject.IsInstanceValid(shopRoom))
            {
                if (shopRoom.Inventory is null || !GodotObject.IsInstanceValid(shopRoom.Inventory))
                {
                    throw BridgeException.IllegalAction("Merchant inventory is not available.");
                }

                if (!shopRoom.Inventory.IsOpen)
                {
                    shopRoom.OpenInventory();
                }

                var slots = shopRoom.Inventory.GetAllSlots()
                    .Where(s => s.Entry is { IsStocked: true })
                    .ToList();
                var chosen = PickOption(slots, index, id, label,
                    s => s.Entry switch
                    {
                        MerchantCardEntry ce => ce.CreationResult?.Card?.Id.ToString() ?? "",
                        MerchantRelicEntry re => re.Model?.Id.ToString() ?? "",
                        MerchantPotionEntry pe => pe.Model?.Id.ToString() ?? "",
                        MerchantCardRemovalEntry => "CARD_REMOVAL",
                        _ => ""
                    },
                    s => s.Entry switch
                    {
                        MerchantCardEntry ce => ce.CreationResult?.Card?.Title ?? "",
                        MerchantRelicEntry re => re.Model is not null ? GameHelpers.SafeLoc(re.Model.Title) : "",
                        MerchantPotionEntry pe => pe.Model is not null ? GameHelpers.SafeLoc(pe.Model.Title) : "",
                        MerchantCardRemovalEntry => "Card Removal Service",
                        _ => ""
                    });

                var entry = chosen.Entry!;
                if (entry is MerchantCardRemovalEntry rem && rem.Used)
                {
                    throw BridgeException.IllegalAction("Card removal service has already been used.");
                }

                if (!entry.EnoughGold)
                {
                    throw BridgeException.IllegalAction($"Not enough gold to purchase shop item (cost {entry.Cost}).");
                }

                // Launch non-blocking (CardRemoval / Orrery / Cauldron open overlays while task awaits)
                var purchaseTask = entry.OnTryPurchaseWrapper(shopRoom.Inventory.Inventory);
                TaskHelper.RunSafely(purchaseTask);
                return WaitForPurchaseOrOverlayAsync(purchaseTask, entry.Cost, timeoutMs, ct);
            }

            // 7. Treasure Room (supports Co-op relic voting via TreasureRoomRelicSynchronizer.PickRelicLocally)
            var treasureRoom = NRun.Instance?.TreasureRoom;
            if (treasureRoom is not null && GodotObject.IsInstanceValid(treasureRoom))
            {
                // Gate relic picking strictly on _isRelicCollectionOpen && initialized _holdersInUse && CurrentRelics > 0
                // so PickRelicLocally is NEVER invoked before NTreasureRoom.OpenChest() finishes InitializeRelics().
                if (StateReader.IsTreasureRelicCollectionReady(treasureRoom))
                {
                    var treasureSync = RunManager.Instance.TreasureRoomRelicSynchronizer;
                    var relicHolders = StateReader.GetActiveTreasureRelicHolders(treasureRoom);

                    if (TreasureRelicCollectionField?.GetValue(treasureRoom) is NTreasureRoomRelicCollection coll &&
                        TreasureRelicOpenedTicksField is not null)
                    {
                        TreasureRelicOpenedTicksField.SetValue(coll, 0UL);
                    }

                    var chosen = PickOption(relicHolders, index, id, label,
                        h => h.Relic?.Model?.Id.ToString() ?? "",
                        h => h.Relic?.Model is { } m ? GameHelpers.SafeLoc(m.Title, m.Id.Entry) : "");
                    var relicIndex = chosen.Index;
                    var relicId = chosen.Relic?.Model?.Id.ToString() ?? $"treasure_relic_{relicIndex}";

                    var isMp = (RunManager.Instance.DebugOnlyGetState()?.Players?.Count ?? 1) > 1;
                    if (treasureSync is not null && treasureSync.CurrentRelics is { Count: > 0 })
                    {
                        treasureSync.PickRelicLocally(relicIndex);
                        return Task.FromResult(new ActionDispatchResult(
                            isMp
                                ? $"Voted for treasure relic '{relicId}' (index {relicIndex})."
                                : $"Claimed treasure relic '{relicId}'.",
                            ShouldBumpVersion: true,
                            ShouldWaitIdle: true,
                            Details: isMp
                                ? new Dictionary<string, object?> { ["voted"] = true, ["relic_index"] = relicIndex, ["relic_id"] = relicId }
                                : null));
                    }

                    chosen.ForceClick();
                    return Task.FromResult(new ActionDispatchResult($"Claimed treasure relic '{relicId}'.", true, true));
                }

                var chest = StateReader.GetTreasureChestButton(treasureRoom);
                if (chest is not null && chest.IsVisibleInTree() && chest.IsEnabled)
                {
                    chest.ForceClick();
                    return Task.FromResult(new ActionDispatchResult("Opened treasure chest.", true, true));
                }

                if (!StateReader.IsTreasureRelicCollectionOpen(treasureRoom) && chest is not null && !chest.IsEnabled)
                {
                    throw BridgeException.NotIdle(
                        "Treasure chest is currently opening; wait for relic collection to finish initializing.");
                }
            }

            throw BridgeException.IllegalAction("No active option screen found for choose_option.");
        }, timeoutMs, ct).ConfigureAwait(false);

        if (pendingTask is null)
        {
            return new ActionDispatchResult("Option selected.", true, true);
        }

        return await pendingTask.ConfigureAwait(false);
    }

    private async Task<ActionDispatchResult> WaitForPurchaseOrOverlayAsync(
        Task<bool> purchaseTask,
        int cost,
        int timeoutMs,
        CancellationToken ct)
    {
        var sw = Stopwatch.StartNew();
        while (sw.ElapsedMilliseconds < timeoutMs && !ct.IsCancellationRequested)
        {
            if (purchaseTask.IsCompleted)
            {
                var ok = await purchaseTask.ConfigureAwait(false);
                if (!ok)
                {
                    throw BridgeException.IllegalAction("Shop purchase failed.");
                }

                return new ActionDispatchResult($"Purchased shop item for {cost} gold.", true, true);
            }

            var overlayOpened = await _dispatcher.RunAsync(
                () => (NOverlayStack.Instance?.ScreenCount ?? 0) > 0,
                2000, ct).ConfigureAwait(false);
            if (overlayOpened)
            {
                return new ActionDispatchResult($"Initiated shop purchase ({cost} gold); selection overlay opened.", true, true);
            }

            await Task.Delay(50, ct).ConfigureAwait(false);
        }

        return new ActionDispatchResult($"Shop purchase ({cost} gold) still pending.", true, true);
    }

    private async Task<string> ExecuteChooseCardsAsync(Dictionary<string, JsonElement>? p, int timeoutMs, CancellationToken ct)
    {
        var cancel = ParamHelpers.GetBool(p, "cancel") ?? false;
        if (cancel)
        {
            return await _dispatcher.RunAsync(ExecuteCancelCardSelectionOnMainThread, timeoutMs, ct)
                .ConfigureAwait(false);
        }

        var indices = ParamHelpers.GetIntList(p, "indices")
            ?? throw BridgeException.InvalidArgument("'params.indices' (int[]) is required for choose_cards (unless cancel=true).");
        if (indices.Count != indices.Distinct().Count())
        {
            throw BridgeException.ValidationError(
                "Duplicate indices are not allowed in choose_cards.",
                new { indices });
        }

        var confirm = ParamHelpers.GetBool(p, "confirm") ?? true;

        var (message, needsConfirm) = await _dispatcher.RunAsync(() =>
        {
            GameHelpers.EnsureGameStartupComplete();

            if (NMapScreen.Instance is { IsOpen: true } openMap && GodotObject.IsInstanceValid(openMap))
            {
                throw BridgeException.IllegalAction(
                    "Cannot choose_cards while the map screen is open and covering card selection overlays. Call close_map first.");
            }

            // 1. In-combat hand card selection (not on NOverlayStack!)
            // CRITICAL: Capture selectable NHandCardHolder references UPFRONT (honoring holder.Visible
            // and _currentSelectionFilter) because each click removes the holder from ActiveHolders!
            if (NPlayerHand.Instance is { IsInCardSelection: true } hand && GodotObject.IsInstanceValid(hand))
            {
                var holders = StateReader.GetSelectableHandHolders(hand);
                var chosenHolders = new List<NHandCardHolder>(indices.Count);
                foreach (var idx in indices)
                {
                    if (idx < 0 || idx >= holders.Count)
                    {
                        throw BridgeException.ValidationError($"Hand card index {idx} out of range (selectable count {holders.Count}).");
                    }

                    chosenHolders.Add(holders[idx]);
                }

                foreach (var h in chosenHolders)
                {
                    if (GodotObject.IsInstanceValid(h))
                    {
                        h.EmitSignal(NCardHolder.SignalName.Pressed, h);
                    }
                }

                return ($"Selected {chosenHolders.Count} card(s) from hand.", true);
            }

            var topOverlay = NOverlayStack.Instance?.Peek();
            if (topOverlay is null)
            {
                throw BridgeException.IllegalAction("No active card selection screen.");
            }

            // 2. Card reward / choose-a-card (single click picks immediately — no confirm step!)
            if (topOverlay is NCardRewardSelectionScreen or NChooseACardSelectionScreen)
            {
                var node = (Node)topOverlay;
                if (topOverlay is NChooseACardSelectionScreen && ChooseACardOpenedTicksField is not null)
                {
                    // Bypass the 350ms _openedTicks guard so fast automated selection never drops clicks
                    ChooseACardOpenedTicksField.SetValue(topOverlay, 0UL);
                }

                var searchRoot = topOverlay is NCardRewardSelectionScreen
                    ? (CardRewardCardRowField?.GetValue(topOverlay) as Node ?? node)
                    : node;
                var holders = GameHelpers.FindAll<NCardHolder>(searchRoot)
                    .Where(h => h.CardModel is not null && h.IsVisibleInTree())
                    .ToList();

                if (indices.Count == 0)
                {
                    throw BridgeException.ValidationError("indices cannot be empty for card reward selection.");
                }

                var idx = indices[0];
                if (idx < 0 || idx >= holders.Count)
                {
                    throw BridgeException.ValidationError($"Card index {idx} out of range (count {holders.Count}).");
                }

                var h = holders[idx];
                h.EmitSignal(NCardHolder.SignalName.Pressed, h);
                return ($"Selected card '{h.CardModel!.Title ?? h.CardModel!.Id.Entry}'.", false);
            }

            // 3. ALL 5 NCardGridSelectionScreen subclasses (Simple, DeckCard, DeckUpgrade, DeckTransform, DeckEnchant)
            // Verified in sts2.dll: ALL 5 connect NCardGrid.SignalName.HolderPressed to OnCardClicked!
            if (topOverlay is NCardGridSelectionScreen gridScreen)
            {
                var grid = GridScreenGridField?.GetValue(gridScreen) as NCardGrid
                    ?? GameHelpers.FindFirst<NCardGrid>(gridScreen)
                    ?? throw BridgeException.ActionFailed($"NCardGrid not found in {gridScreen.GetType().Name}.");

                var holders = StateReader.GetDisplayedGridHolders(gridScreen);
                var chosenHolders = new List<NGridCardHolder>(indices.Count);
                foreach (var idx in indices)
                {
                    if (idx < 0 || idx >= holders.Count)
                    {
                        throw BridgeException.ValidationError($"Card index {idx} out of range (count {holders.Count}).");
                    }

                    chosenHolders.Add(holders[idx]);
                }

                foreach (var h in chosenHolders)
                {
                    if (GodotObject.IsInstanceValid(h))
                    {
                        grid.EmitSignal(NCardGrid.SignalName.HolderPressed, h);
                    }
                }

                return ($"Selected {chosenHolders.Count} card(s) on {gridScreen.GetType().Name}.", true);
            }

            throw BridgeException.IllegalAction($"Active overlay '{topOverlay.GetType().Name}' does not support choose_cards.");
        }, timeoutMs, ct).ConfigureAwait(false);

        if (confirm && needsConfirm)
        {
            await Task.Delay(80, ct).ConfigureAwait(false);
            await TryConfirmActiveCardSelectionAsync(timeoutMs, ct).ConfigureAwait(false);
        }

        return message;
    }

    private static string ExecuteCancelCardSelectionOnMainThread()
    {
        GameHelpers.EnsureGameStartupComplete();

        if (NMapScreen.Instance is { IsOpen: true } openMap && GodotObject.IsInstanceValid(openMap))
        {
            throw BridgeException.IllegalAction(
                "Cannot cancel card selection while the map screen is open and covering overlays. Call close_map first.");
        }

        if (NPlayerHand.Instance is { IsInCardSelection: true } hand && GodotObject.IsInstanceValid(hand))
        {
            var canCancel = StateReader.GetHandSelectionPrefs(hand)?.Cancelable ?? false;
            if (!canCancel)
            {
                throw BridgeException.IllegalAction(
                    "Active hand card selection cannot be cancelled (_prefs.Cancelable is false).");
            }

            HandCancelSelectionMethod?.Invoke(hand, null);
            return "Cancelled hand card selection.";
        }

        if (NOverlayStack.Instance?.Peek() is Node screenNode && GodotObject.IsInstanceValid(screenNode))
        {
            // Close preview first if open
            var previewCancel = FindVisiblePreviewCancelButton(screenNode);
            if (previewCancel is not null)
            {
                previewCancel.ForceClick();
                return "Cancelled card preview.";
            }

            var closeBtn = screenNode.GetNodeOrNull<NClickableControl>("%Close")
                ?? GameHelpers.FindAll<NBackButton>(screenNode).FirstOrDefault(b => b.IsVisibleInTree() && b.IsEnabled);
            if (closeBtn is { IsEnabled: true } && closeBtn.IsVisibleInTree())
            {
                closeBtn.ForceClick();
                return "Cancelled card selection screen.";
            }
        }

        throw BridgeException.IllegalAction("Active card selection screen cannot be cancelled.");
    }

    private async Task TryConfirmActiveCardSelectionAsync(int timeoutMs, CancellationToken ct)
    {
        // Up to 3 steps handles main Confirm -> PreviewContainer -> PreviewConfirm cleanly!
        for (var attempt = 0; attempt < 3; attempt++)
        {
            var clicked = await _dispatcher.RunAsync(() =>
            {
                if (NPlayerHand.Instance?.IsInCardSelection == true)
                {
                    var handConfirm = HandSelectConfirmButtonField?.GetValue(NPlayerHand.Instance) as NConfirmButton;
                    if (handConfirm is not null && GodotObject.IsInstanceValid(handConfirm) && handConfirm.IsEnabled)
                    {
                        handConfirm.ForceClick();
                        return true;
                    }

                    return false;
                }

                if (NOverlayStack.Instance?.Peek() is Node screenNode && GodotObject.IsInstanceValid(screenNode))
                {
                    var confirmBtn = FindBestEnabledConfirmButton(screenNode);
                    if (confirmBtn is not null)
                    {
                        confirmBtn.ForceClick();
                        return true;
                    }
                }

                return false;
            }, timeoutMs, ct).ConfigureAwait(false);

            if (!clicked) break;
            await Task.Delay(90, ct).ConfigureAwait(false);
        }
    }

    /// <summary>
    /// Handles ALL 5 NCardGridSelectionScreen confirm/preview layouts verified in sts2.dll §(i.2):
    /// - NSimpleCardSelectScreen: %Confirm
    /// - NDeckCardSelectScreen: %PreviewContainer/%PreviewConfirm, %Confirm
    /// - NDeckUpgradeSelectScreen: %UpgradeSinglePreviewContainer/Confirm, %UpgradeMultiPreviewContainer/Confirm
    /// - NDeckTransformSelectScreen: %PreviewContainer/Confirm, Confirm
    /// - NDeckEnchantSelectScreen: %EnchantSinglePreviewContainer/Confirm, %EnchantMultiPreviewContainer/Confirm, Confirm
    /// </summary>
    private static NConfirmButton? FindBestEnabledConfirmButton(Node screenNode)
    {
        // 1. Check any visible preview container's Confirm button first
        string[] previewContainerPaths =
        [
            "%PreviewContainer",
            "%UpgradeSinglePreviewContainer",
            "%UpgradeMultiPreviewContainer",
            "%EnchantSinglePreviewContainer",
            "%EnchantMultiPreviewContainer"
        ];

        foreach (var path in previewContainerPaths)
        {
            var container = screenNode.GetNodeOrNull<Control>(path);
            if (container is null || !GodotObject.IsInstanceValid(container) || !container.IsVisibleInTree())
            {
                continue;
            }

            var previewConfirm =
                container.GetNodeOrNull<NConfirmButton>("%PreviewConfirm") ??
                container.GetNodeOrNull<NConfirmButton>("Confirm") ??
                GameHelpers.FindAll<NConfirmButton>(container).FirstOrDefault(b => b.IsVisibleInTree() && b.IsEnabled);

            if (previewConfirm is not null && GodotObject.IsInstanceValid(previewConfirm) &&
                previewConfirm.IsVisibleInTree() && previewConfirm.IsEnabled)
            {
                return previewConfirm;
            }
        }

        // 2. Check reflected private confirm button fields (covers all 5 concrete screen classes)
        string[] confirmFieldNames =
        [
            "_singlePreviewConfirmButton",
            "_multiPreviewConfirmButton",
            "_previewConfirmButton",
            "_confirmButton"
        ];
        var type = screenNode.GetType();
        foreach (var fieldName in confirmFieldNames)
        {
            if (type.GetField(fieldName, PrivateInstance)?.GetValue(screenNode) is NConfirmButton fieldBtn &&
                GodotObject.IsInstanceValid(fieldBtn) && fieldBtn.IsVisibleInTree() && fieldBtn.IsEnabled)
            {
                return fieldBtn;
            }
        }

        // 3. Fallback node search (%Confirm, Confirm, or any visible enabled NConfirmButton)
        var direct = screenNode.GetNodeOrNull<NConfirmButton>("%Confirm")
            ?? screenNode.GetNodeOrNull<NConfirmButton>("Confirm");
        if (direct is not null && GodotObject.IsInstanceValid(direct) && direct.IsVisibleInTree() && direct.IsEnabled)
        {
            return direct;
        }

        return GameHelpers.FindAll<NConfirmButton>(screenNode)
            .FirstOrDefault(b => b.IsVisibleInTree() && b.IsEnabled);
    }

    private static NClickableControl? FindVisiblePreviewCancelButton(Node screenNode)
    {
        string[] cancelFieldNames =
        [
            "_singlePreviewCancelButton",
            "_multiPreviewCancelButton",
            "_previewCancelButton"
        ];
        var type = screenNode.GetType();
        foreach (var fieldName in cancelFieldNames)
        {
            if (type.GetField(fieldName, PrivateInstance)?.GetValue(screenNode) is NClickableControl btn &&
                GodotObject.IsInstanceValid(btn) && btn.IsVisibleInTree() && btn.IsEnabled)
            {
                return btn;
            }
        }

        return null;
    }

    private async Task<string> ExecuteProceedAsync(int timeoutMs, CancellationToken ct)
    {
        // Check if we're on NGameOverScreen or MerchantRoom (both benefit from clean async orchestration)
        var outcome = await _dispatcher.RunAsync<Task<string>>(() =>
        {
            GameHelpers.EnsureGameStartupComplete();

            if (NMapScreen.Instance is { IsOpen: true } openMap && GodotObject.IsInstanceValid(openMap))
            {
                throw BridgeException.IllegalAction(
                    "Cannot proceed while the map screen is open and covering overlays/rooms. Call close_map or map_move first.");
            }

            // 1. Hand selection confirm
            if (NPlayerHand.Instance is { IsInCardSelection: true } hand && GodotObject.IsInstanceValid(hand))
            {
                var confirmBtn = HandSelectConfirmButtonField?.GetValue(hand) as NConfirmButton;
                if (confirmBtn is not null && GodotObject.IsInstanceValid(confirmBtn) && confirmBtn.IsEnabled)
                {
                    confirmBtn.ForceClick();
                    return Task.FromResult("Confirmed hand card selection.");
                }
            }

            // 2. Overlay stack proceed / confirm / game_over return to main menu
            var topOverlay = NOverlayStack.Instance?.Peek();
            if (topOverlay is NGameOverScreen)
            {
                // Guaranteed clean return to main menu without epoch/timeline detour (verified §(i.4))
                return ReturnToMainMenuAsync(NGame.Instance!);
            }

            if (topOverlay is Node overlayNode && GodotObject.IsInstanceValid(overlayNode))
            {
                var confirmBtn = FindBestEnabledConfirmButton(overlayNode);
                if (confirmBtn is not null)
                {
                    confirmBtn.ForceClick();
                    return Task.FromResult("Clicked confirm button on overlay.");
                }

                var proceedBtn = GameHelpers.FindAll<NProceedButton>(overlayNode)
                    .FirstOrDefault(b => b.IsVisibleInTree() && b.IsEnabled);
                if (proceedBtn is not null)
                {
                    proceedBtn.ForceClick();
                    return Task.FromResult("Clicked proceed button on overlay.");
                }
            }

            // 3. Shop room (if inventory open, close inventory then leave cleanly)
            var shopRoom = NRun.Instance?.MerchantRoom;
            if (shopRoom is not null && GodotObject.IsInstanceValid(shopRoom))
            {
                if (shopRoom.Inventory is not null && GodotObject.IsInstanceValid(shopRoom.Inventory) && shopRoom.Inventory.IsOpen)
                {
                    var back = GameHelpers.FindFirst<NBackButton>(shopRoom.Inventory)
                        ?? GameHelpers.FindFirst<NBackButton>(shopRoom);
                    if (back is not null && GodotObject.IsInstanceValid(back) && back.IsEnabled)
                    {
                        back.ForceClick();
                        return CloseShopAndProceedAsync(shopRoom);
                    }
                }

                if (shopRoom.ProceedButton is not null && GodotObject.IsInstanceValid(shopRoom.ProceedButton) && shopRoom.ProceedButton.IsEnabled)
                {
                    shopRoom.ProceedButton.ForceClick();
                    return Task.FromResult("Left merchant room.");
                }
            }

            // 4. Event room (proceed option, dialogue hitbox, or proceed button)
            var eventRoom = NRun.Instance?.EventRoom;
            if (eventRoom is not null && GodotObject.IsInstanceValid(eventRoom))
            {
                var proceedOpt = GameHelpers.FindAll<NEventOptionButton>(eventRoom)
                    .FirstOrDefault(b => b.IsVisibleInTree() && b.IsEnabled && (b.Option?.IsProceed ?? false));
                if (proceedOpt is not null)
                {
                    proceedOpt.ForceClick();
                    return Task.FromResult("Clicked event proceed option.");
                }

                var ancientLayout = GameHelpers.FindFirst<NAncientEventLayout>(eventRoom);
                var dialogueHitbox = ancientLayout?.GetNodeOrNull<NButton>("%DialogueHitbox");
                if (dialogueHitbox is not null && dialogueHitbox.IsVisibleInTree())
                {
                    dialogueHitbox.EmitSignal(NClickableControl.SignalName.Released, dialogueHitbox);
                    return Task.FromResult("Advanced ancient dialogue.");
                }

                var evProceed = GameHelpers.FindFirst<NProceedButton>(eventRoom);
                if (evProceed is { IsEnabled: true } && evProceed.IsVisibleInTree())
                {
                    evProceed.ForceClick();
                    return Task.FromResult("Clicked proceed button in event room.");
                }
            }

            // 5. Rest Site & Treasure proceed buttons
            var restProceed = NRun.Instance?.RestSiteRoom?.ProceedButton;
            if (restProceed is not null && GodotObject.IsInstanceValid(restProceed) && restProceed.IsEnabled && restProceed.IsVisibleInTree())
            {
                restProceed.ForceClick();
                return Task.FromResult("Left rest site room.");
            }

            var treasProceed = NRun.Instance?.TreasureRoom?.ProceedButton;
            if (treasProceed is not null && GodotObject.IsInstanceValid(treasProceed) && treasProceed.IsEnabled && treasProceed.IsVisibleInTree())
            {
                treasProceed.ForceClick();
                return Task.FromResult("Left treasure room.");
            }

            throw BridgeException.IllegalAction("No enabled proceed/confirm button found on current screen.");
        }, timeoutMs, ct).ConfigureAwait(false);

        using var cts = CancellationTokenSource.CreateLinkedTokenSource(ct);
        cts.CancelAfter(timeoutMs);
        var done = await Task.WhenAny(outcome, Task.Delay(Timeout.Infinite, cts.Token)).ConfigureAwait(false);
        if (done != outcome)
        {
            throw BridgeException.Timeout($"proceed timed out after {timeoutMs}ms.");
        }

        return await outcome.ConfigureAwait(false);
    }

    private async Task<string> CloseShopAndProceedAsync(NMerchantRoom shopRoom)
    {
        await Task.Delay(120).ConfigureAwait(false);
        return await _dispatcher.RunAsync(() =>
        {
            if (GodotObject.IsInstanceValid(shopRoom) &&
                shopRoom.ProceedButton is not null &&
                GodotObject.IsInstanceValid(shopRoom.ProceedButton) &&
                shopRoom.ProceedButton.IsEnabled)
            {
                shopRoom.ProceedButton.ForceClick();
                return "Closed shop inventory and left merchant room.";
            }

            return "Closed shop inventory.";
        }, 3000).ConfigureAwait(false);
    }

    private static async Task<string> ReturnToMainMenuAsync(NGame ngame)
    {
        await ngame.ReturnToMainMenu();
        return "Returned from game over screen to main menu.";
    }

    private static ActionDispatchResult ExecuteSkipOnMainThread()
    {
        GameHelpers.EnsureGameStartupComplete();

        var capstone = NCapstoneContainer.Instance;
        if (capstone is not null && GodotObject.IsInstanceValid(capstone) &&
            capstone.InUse && capstone.CurrentCapstoneScreen is Node capNode && GodotObject.IsInstanceValid(capNode))
        {
            var capBack = GameHelpers.FindFirst<NBackButton>(capNode);
            if (capBack is not null && GodotObject.IsInstanceValid(capBack) && capBack.IsEnabled)
            {
                capBack.ForceClick();
                return new ActionDispatchResult("Closed capstone screen.", true, true);
            }
        }

        if (NMapScreen.Instance is { IsOpen: true } openMap && GodotObject.IsInstanceValid(openMap))
        {
            throw BridgeException.IllegalAction(
                "Cannot skip while the map screen is open and covering overlays. Call close_map first.");
        }

        var topOverlay = NOverlayStack.Instance?.Peek();
        if (topOverlay is NCardRewardSelectionScreen cardRewardScreen)
        {
            var extraOptions = CardRewardExtraOptionsField?.GetValue(cardRewardScreen) as IReadOnlyList<CardRewardAlternative>;
            var altContainer = CardRewardAltContainerField?.GetValue(cardRewardScreen) as Node;
            var allAltBtns = (altContainer is not null && GodotObject.IsInstanceValid(altContainer)
                    ? altContainer.GetChildren().OfType<NCardRewardAlternativeButton>()
                    : GameHelpers.FindAll<NCardRewardAlternativeButton>(cardRewardScreen))
                .Where(b => GodotObject.IsInstanceValid(b))
                .ToList();

            if (allAltBtns.Count > 0)
            {
                // Pair extraOptions with unfiltered altBtns first before checking visibility/enabled state
                NCardRewardAlternativeButton? skipBtn = null;
                if (extraOptions is not null)
                {
                    for (var i = 0; i < Math.Min(extraOptions.Count, allAltBtns.Count); i++)
                    {
                        if (string.Equals(extraOptions[i].OptionId, "Skip", StringComparison.OrdinalIgnoreCase) &&
                            allAltBtns[i].IsVisibleInTree() && allAltBtns[i].IsEnabled)
                        {
                            skipBtn = allAltBtns[i];
                            break;
                        }
                    }
                }

                skipBtn ??= allAltBtns.LastOrDefault(b => b.IsVisibleInTree() && b.IsEnabled);
                if (skipBtn is not null)
                {
                    skipBtn.ForceClick();
                    return new ActionDispatchResult("Skipped card reward.", true, true);
                }
            }
        }

        if (topOverlay is Node overlayNode && GodotObject.IsInstanceValid(overlayNode))
        {
            var skipBtn = (topOverlay is NChooseACardSelectionScreen
                    ? ChooseACardSkipButtonField?.GetValue(topOverlay) as NChoiceSelectionSkipButton
                    : null)
                ?? GameHelpers.FindFirst<NChoiceSelectionSkipButton>(overlayNode);
            if (skipBtn is { IsEnabled: true } && skipBtn.IsVisibleInTree())
            {
                skipBtn.ForceClick();
                return new ActionDispatchResult("Clicked skip button.", true, true);
            }

            var closeBtn = overlayNode.GetNodeOrNull<NClickableControl>("%Close")
                ?? GameHelpers.FindFirst<NBackButton>(overlayNode);
            if (closeBtn is { IsEnabled: true } && closeBtn.IsVisibleInTree())
            {
                closeBtn.ForceClick();
                return new ActionDispatchResult("Clicked back/cancel button.", true, true);
            }

            // NSimpleCardSelectScreen (and any NCardGridSelectionScreen with MinSelect == 0 and no close/skip button):
            // skipping confirms 0 selected cards via the enabled confirm button.
            if (topOverlay is NCardGridSelectionScreen gridScreen)
            {
                var prefs = StateReader.GetGridSelectionPrefs(gridScreen);
                var selectedCount = StateReader.GetGridSelectedCount(gridScreen);
                if (prefs is { MinSelect: 0 } && selectedCount == 0)
                {
                    var confirmBtn = FindBestEnabledConfirmButton(gridScreen);
                    if (confirmBtn is not null)
                    {
                        confirmBtn.ForceClick();
                        return new ActionDispatchResult(
                            $"Skipped card selection (confirmed 0 cards on {gridScreen.GetType().Name}).",
                            true, true);
                    }
                }
            }
        }

        // In-combat hand card selection skip (matches legal_actions: minSelect == 0 or canCancel)
        if (NPlayerHand.Instance is { IsInCardSelection: true } hand && GodotObject.IsInstanceValid(hand))
        {
            var prefs = StateReader.GetHandSelectionPrefs(hand);
            var selectedCount = (HandSelectedCardsField?.GetValue(hand) as ICollection<CardModel>)?.Count ?? 0;

            if (prefs is { MinSelect: 0 } && selectedCount == 0)
            {
                var confirmBtn = HandSelectConfirmButtonField?.GetValue(hand) as NConfirmButton;
                if (confirmBtn is not null && GodotObject.IsInstanceValid(confirmBtn) && confirmBtn.IsEnabled)
                {
                    confirmBtn.ForceClick();
                    return new ActionDispatchResult("Skipped hand card selection (confirmed 0 cards).", true, true);
                }
            }

            if (prefs is { Cancelable: true })
            {
                HandCancelSelectionMethod?.Invoke(hand, null);
                return new ActionDispatchResult("Cancelled hand card selection.", true, true);
            }

            throw BridgeException.IllegalAction(
                "Active hand card selection cannot be skipped or cancelled.");
        }

        // Treasure Room relic skip (Co-op & singleplayer via TreasureRoomRelicSynchronizer.SkipRelicLocally)
        // Strictly gated on IsTreasureRelicCollectionReady so SkipRelicLocally never races OpenChest().
        var treasureRoom = NRun.Instance?.TreasureRoom;
        var treasureSync = RunManager.Instance.TreasureRoomRelicSynchronizer;
        if (treasureRoom is not null && GodotObject.IsInstanceValid(treasureRoom) &&
            treasureSync is not null && StateReader.IsTreasureRelicCollectionReady(treasureRoom))
        {
            var isMp = (RunManager.Instance.DebugOnlyGetState()?.Players?.Count ?? 1) > 1;
            treasureSync.SkipRelicLocally();
            if (!isMp)
            {
                NMapScreen.Instance?.SetTravelEnabled(enabled: true);
                TaskHelper.RunSafely(RunManager.Instance.ProceedFromTerminalRewardsScreen());
            }

            return new ActionDispatchResult(
                isMp ? "Voted to skip treasure relic." : "Skipped treasure relic.",
                ShouldBumpVersion: true,
                ShouldWaitIdle: true,
                Details: isMp
                    ? new Dictionary<string, object?> { ["voted"] = true, ["skipped"] = true, ["relic_index"] = null }
                    : null);
        }

        throw BridgeException.IllegalAction("No skip/cancel button available on current screen.");
    }

    private async Task<ActionDispatchResult> ExecuteMapMoveAsync(
        Dictionary<string, JsonElement>? p,
        int timeoutMs,
        bool waitForIdle,
        CancellationToken ct)
    {
        var cancelVote = ParamHelpers.GetBool(p, "cancel_vote") ?? false;

        var submission = await _dispatcher.RunAsync(() =>
        {
            GameHelpers.EnsureGameStartupComplete();
            if (!RunManager.Instance.IsInProgress)
            {
                throw BridgeException.IllegalAction("Cannot move on map: no active run.");
            }

            var rs = RunManager.Instance.DebugOnlyGetState()
                ?? throw BridgeException.IllegalAction("RunState is null.");
            var me = LocalContext.GetMe(rs)
                ?? throw BridgeException.IllegalAction("Local player not found.");

            var netService = RunManager.Instance.NetService;
            var isMultiplayer = rs.Players.Count > 1 ||
                (netService is not null && netService.Type != NetGameType.Singleplayer && netService.Type != NetGameType.None);
            var startCoord = rs.CurrentMapCoord;
            var startFloor = rs.TotalFloor;

            if (cancelVote)
            {
                if (!isMultiplayer)
                {
                    throw BridgeException.IllegalAction(
                        "map_move(cancel_vote=true) is only valid in multiplayer runs.");
                }

                var hasActiveVote = RunManager.Instance.MapSelectionSynchronizer?.GetVote(me).HasValue == true;
                if (!StateReader.IsMapTravelEnabled() && !hasActiveVote)
                {
                    throw BridgeException.IllegalAction(
                        "Cannot cancel map vote: map travel is not enabled and no active map vote exists.");
                }

                var source = new MapLocation(rs.CurrentMapCoord, rs.CurrentActIndex);
                RunManager.Instance.ActionQueueSynchronizer.RequestEnqueue(
                    new VoteForMapCoordAction(me, source, null));

                if (NMapScreen.Instance is { } mapScreenCancel && GodotObject.IsInstanceValid(mapScreenCancel))
                {
                    try
                    {
                        mapScreenCancel.PlayerVoteDictionary[me] = null;
                        mapScreenCancel.RefreshAllMapPointVotes();
                    }
                    catch { }
                }

                return (
                    Cancelled: true,
                    IsMultiplayer: isMultiplayer,
                    TargetCoord: (MapCoord?)null,
                    TargetType: string.Empty,
                    StartCoord: startCoord,
                    StartFloor: startFloor,
                    Message: "Cancelled map vote.");
            }

            if (!StateReader.IsMapTravelEnabled())
            {
                throw BridgeException.IllegalAction(
                    "Cannot move on map: map travel is not enabled right now (finish the current room/combat first).");
            }

            var col = ParamHelpers.GetInt(p, "col");
            var row = ParamHelpers.GetInt(p, "row");
            var index = ParamHelpers.GetInt(p, "index");

            var available = StateReader.GetAvailableMapPoints(rs);
            MapPoint? target = null;

            if (col.HasValue && row.HasValue)
            {
                target = available.FirstOrDefault(pt => pt.coord.col == col.Value && pt.coord.row == row.Value);
                if (target is null && NMapScreen.Instance?.IsDebugTravelEnabled == true)
                {
                    target = rs.Map?.GetPoint(col.Value, row.Value);
                }
            }
            else if (index.HasValue)
            {
                if (index.Value < 0 || index.Value >= available.Count)
                {
                    throw BridgeException.ValidationError(
                        $"Map node index {index.Value} out of range (available_nodes: {available.Count}).");
                }

                target = available[index.Value];
            }
            else
            {
                throw BridgeException.InvalidArgument("map_move requires either ('col' and 'row'), 'index', or 'cancel_vote=true'.");
            }

            if (target is null)
            {
                throw BridgeException.IllegalAction(
                    "Requested map node is not reachable from current position.",
                    new { available_count = available.Count });
            }

            if (isMultiplayer)
            {
                var mapScreenMp = NMapScreen.Instance;
                var usedMapUi = false;
                if (mapScreenMp is not null && GodotObject.IsInstanceValid(mapScreenMp) && mapScreenMp.IsOpen)
                {
                    var uiPoint = GameHelpers.FindAll<NMapPoint>(mapScreenMp)
                        .FirstOrDefault(mp => mp.Point is not null && mp.Point.coord.Equals(target.coord));
                    if (uiPoint is not null &&
                        (!mapScreenMp.PlayerVoteDictionary.TryGetValue(me, out var existingUiVote) ||
                         existingUiVote != target.coord))
                    {
                        mapScreenMp.OnMapPointSelectedLocally(uiPoint);
                        usedMapUi = true;
                    }
                }

                if (!usedMapUi)
                {
                    var source = new MapLocation(rs.CurrentMapCoord, rs.CurrentActIndex);
                    var vote = new MapVote
                    {
                        coord = target.coord,
                        mapGenerationCount = RunManager.Instance.MapSelectionSynchronizer.MapGenerationCount
                    };
                    RunManager.Instance.ActionQueueSynchronizer.RequestEnqueue(
                        new VoteForMapCoordAction(me, source, vote));

                    if (mapScreenMp is not null && GodotObject.IsInstanceValid(mapScreenMp))
                    {
                        try
                        {
                            mapScreenMp.PlayerVoteDictionary[me] = target.coord;
                            mapScreenMp.RefreshAllMapPointVotes();
                        }
                        catch { }
                    }
                }

                return (
                    Cancelled: false,
                    IsMultiplayer: true,
                    TargetCoord: (MapCoord?)target.coord,
                    TargetType: target.PointType.ToString(),
                    StartCoord: startCoord,
                    StartFloor: startFloor,
                    Message: $"Voted for map node ({target.coord.col}, {target.coord.row}) [{target.PointType}].");
            }

            if (NMapScreen.Instance is { IsOpen: true } mapScreen && GodotObject.IsInstanceValid(mapScreen))
            {
                var uiPoint = GameHelpers.FindAll<NMapPoint>(mapScreen)
                    .FirstOrDefault(mp => mp.Point is not null && mp.Point.coord.Equals(target.coord) && mp.IsEnabled);
                if (uiPoint is not null)
                {
                    uiPoint.ForceClick();
                    return (
                        Cancelled: false,
                        IsMultiplayer: false,
                        TargetCoord: (MapCoord?)target.coord,
                        TargetType: target.PointType.ToString(),
                        StartCoord: startCoord,
                        StartFloor: startFloor,
                        Message: $"Moved to map node ({target.coord.col}, {target.coord.row}) [{target.PointType}].");
                }
            }

            RunManager.Instance.ActionQueueSynchronizer.RequestEnqueue(new MoveToMapCoordAction(me, target.coord));
            return (
                Cancelled: false,
                IsMultiplayer: false,
                TargetCoord: (MapCoord?)target.coord,
                TargetType: target.PointType.ToString(),
                StartCoord: startCoord,
                StartFloor: startFloor,
                Message: $"Enqueued MoveToMapCoordAction to ({target.coord.col}, {target.coord.row}) [{target.PointType}].");
        }, timeoutMs, ct).ConfigureAwait(false);

        if (!submission.IsMultiplayer)
        {
            return new ActionDispatchResult(
                submission.Message,
                ShouldBumpVersion: true,
                ShouldWaitIdle: !submission.Cancelled,
                Details: submission.Cancelled ? new Dictionary<string, object?> { ["cancelled"] = true } : null);
        }

        if (submission.Cancelled)
        {
            if (waitForIdle)
            {
                var sw = Stopwatch.StartNew();
                await Task.Delay(50, ct).ConfigureAwait(false);
                while (sw.ElapsedMilliseconds < Math.Min(timeoutMs, 3000) && !ct.IsCancellationRequested)
                {
                    var cleared = await _dispatcher.RunAsync(() =>
                    {
                        var rs = RunManager.Instance.DebugOnlyGetState();
                        var me = rs is not null ? LocalContext.GetMe(rs) : null;
                        if (me is null) return true;
                        return !RunManager.Instance.MapSelectionSynchronizer.GetVote(me).HasValue;
                    }, 1500, ct).ConfigureAwait(false);

                    if (cleared) break;
                    await Task.Delay(50, ct).ConfigureAwait(false);
                }
            }

            return new ActionDispatchResult(
                submission.Message,
                ShouldBumpVersion: true,
                ShouldWaitIdle: false,
                Details: new Dictionary<string, object?> { ["cancelled"] = true });
        }

        // Multiplayer map vote: settle when either the room transition completes OR our vote is recorded & idle
        var transitioned = false;
        if (waitForIdle && submission.TargetCoord.HasValue)
        {
            var targetCoord = submission.TargetCoord.Value;
            var sw = Stopwatch.StartNew();
            await Task.Delay(60, ct).ConfigureAwait(false);

            while (sw.ElapsedMilliseconds < timeoutMs && !ct.IsCancellationRequested)
            {
                var probe = await _dispatcher.RunAsync(() =>
                {
                    var rs = RunManager.Instance.DebugOnlyGetState();
                    var me = rs is not null ? LocalContext.GetMe(rs) : null;
                    if (rs is null || me is null)
                    {
                        return (Done: true, Transitioned: false);
                    }

                    var moved = rs.TotalFloor > submission.StartFloor ||
                                (rs.CurrentMapCoord.HasValue && rs.CurrentMapCoord != submission.StartCoord);
                    var mapTraveling = NMapScreen.Instance is { IsTraveling: true } ms && GodotObject.IsInstanceValid(ms);
                    var idle = _stateReader.IsIdleOnMainThread();

                    if (moved)
                    {
                        return (Done: idle && !mapTraveling, Transitioned: true);
                    }

                    var vote = RunManager.Instance.MapSelectionSynchronizer?.GetVote(me);
                    var allVoted = rs.Players.All(pl => RunManager.Instance.MapSelectionSynchronizer?.GetVote(pl).HasValue == true);
                    if (vote.HasValue && vote.Value.coord.Equals(targetCoord) && !allVoted && !mapTraveling && idle)
                    {
                        return (Done: true, Transitioned: false);
                    }

                    return (Done: false, Transitioned: false);
                }, Math.Min(3000, timeoutMs), ct).ConfigureAwait(false);

                transitioned = probe.Transitioned;
                if (probe.Done) break;

                var remaining = timeoutMs - (int)sw.ElapsedMilliseconds;
                if (remaining <= 0) break;
                await Task.Delay(Math.Min(50, remaining), ct).ConfigureAwait(false);
            }
        }

        var tc = submission.TargetCoord!.Value;
        return new ActionDispatchResult(
            transitioned
                ? $"Moved to map node ({tc.col}, {tc.row}) [{submission.TargetType}]."
                : $"Voted for map node ({tc.col}, {tc.row}) [{submission.TargetType}] (waiting for teammates).",
            ShouldBumpVersion: true,
            ShouldWaitIdle: false,
            Details: new Dictionary<string, object?>
            {
                ["col"] = tc.col,
                ["row"] = tc.row,
                ["voted"] = true,
                ["transitioned"] = transitioned
            });
    }

    private static string ExecuteOpenMapOnMainThread()
    {
        GameHelpers.EnsureGameStartupComplete();
        if (!RunManager.Instance.IsInProgress)
        {
            throw BridgeException.IllegalAction("Cannot open map: no active run.");
        }

        if (NMapScreen.Instance is null || !GodotObject.IsInstanceValid(NMapScreen.Instance))
        {
            throw BridgeException.IllegalAction("Map screen is not available.");
        }

        NCapstoneContainer.Instance?.Close();
        NMapScreen.Instance.Open(isOpenedFromTopBar: true);
        return "Opened Act map.";
    }

    private static string ExecuteCloseMapOnMainThread()
    {
        GameHelpers.EnsureGameStartupComplete();
        if (!RunManager.Instance.IsInProgress)
        {
            throw BridgeException.IllegalAction("Cannot close map: no active run.");
        }

        if (NMapScreen.Instance is null || !GodotObject.IsInstanceValid(NMapScreen.Instance))
        {
            throw BridgeException.IllegalAction("Map screen is not available.");
        }

        NMapScreen.Instance.Close(animateOut: false);
        return "Closed Act map.";
    }

    // -----------------------------------------------------------------------
    // Helpers
    // -----------------------------------------------------------------------

    private static (RunState Run, Player Me, CombatState Combat, PlayerCombatState Pcs) RequirePlayerPlayPhase()
    {
        GameHelpers.EnsureGameStartupComplete();
        if (!RunManager.Instance.IsInProgress || !CombatManager.Instance.IsInProgress)
        {
            throw BridgeException.IllegalAction("Action requires an active combat encounter.");
        }

        var rs = RunManager.Instance.DebugOnlyGetState()
            ?? throw BridgeException.IllegalAction("RunState is null.");
        var me = LocalContext.GetMe(rs)
            ?? throw BridgeException.IllegalAction("Local player not found.");
        var cs = CombatManager.Instance.DebugOnlyGetState()
            ?? throw BridgeException.IllegalAction("CombatState is null.");
        var pcs = me.PlayerCombatState
            ?? throw BridgeException.IllegalAction("PlayerCombatState is null.");

        if (cs.CurrentSide != CombatSide.Player || pcs.Phase != PlayerTurnPhase.Play || CombatManager.Instance.PlayerActionsDisabled)
        {
            throw BridgeException.NotIdle(
                $"Not currently in player play phase (side={cs.CurrentSide}, phase={pcs.Phase}, disabled={CombatManager.Instance.PlayerActionsDisabled}).");
        }

        return (rs, me, cs, pcs);
    }

    private static Creature ResolveEnemyTarget(CombatState cs, int? targetIndex)
    {
        if (targetIndex.HasValue)
        {
            if (targetIndex.Value < 0 || targetIndex.Value >= cs.Enemies.Count)
            {
                throw BridgeException.ValidationError(
                    $"target_index {targetIndex.Value} out of range (enemies count: {cs.Enemies.Count}).");
            }

            var chosen = cs.Enemies[targetIndex.Value];
            if (!chosen.IsHittable)
            {
                throw BridgeException.IllegalAction($"Enemy at index {targetIndex.Value} ('{chosen.Name}') is not targetable.");
            }

            return chosen;
        }

        var hittable = cs.Enemies.Where(e => e.IsHittable).ToList();
        if (hittable.Count == 1)
        {
            return hittable[0];
        }

        if (hittable.Count == 0)
        {
            throw BridgeException.IllegalAction("No targetable enemies remain.");
        }

        throw BridgeException.InvalidArgument(
            $"'target_index' is required when multiple targetable enemies exist ({hittable.Count} alive).");
    }

    private static T PickOption<T>(
        List<T> items,
        int? index,
        string? id,
        string? label,
        Func<T, string> getId,
        Func<T, string> getLabel)
    {
        return PickOption(items, index, id, label, (x, _) => getId(x), (x, _) => getLabel(x));
    }

    private static T PickOption<T>(
        List<T> items,
        int? index,
        string? id,
        string? label,
        Func<T, int, string> getId,
        Func<T, int, string> getLabel)
    {
        if (items.Count == 0)
        {
            throw BridgeException.IllegalAction("No options are currently available.");
        }

        if (index.HasValue)
        {
            if (index.Value < 0 || index.Value >= items.Count)
            {
                throw BridgeException.ValidationError($"Option index {index.Value} out of range (available: {items.Count}).");
            }

            return items[index.Value];
        }

        if (!string.IsNullOrWhiteSpace(id))
        {
            var q = id.Trim();
            for (var i = 0; i < items.Count; i++)
            {
                if (string.Equals(getId(items[i], i), q, StringComparison.OrdinalIgnoreCase))
                    return items[i];
            }

            for (var i = 0; i < items.Count; i++)
            {
                if (getId(items[i], i).Contains(q, StringComparison.OrdinalIgnoreCase))
                    return items[i];
            }
        }

        if (!string.IsNullOrWhiteSpace(label))
        {
            var q = label.Trim();
            for (var i = 0; i < items.Count; i++)
            {
                if (string.Equals(getLabel(items[i], i), q, StringComparison.OrdinalIgnoreCase))
                    return items[i];
            }

            for (var i = 0; i < items.Count; i++)
            {
                if (getLabel(items[i], i).Contains(q, StringComparison.OrdinalIgnoreCase))
                    return items[i];
            }
        }

        throw BridgeException.NotFound($"No matching option found (id='{id}', label='{label}').");
    }
}
