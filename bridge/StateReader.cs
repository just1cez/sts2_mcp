using System;
using System.Collections.Generic;
using System.Diagnostics.CodeAnalysis;
using System.Linq;
using System.Reflection;
using System.Text;
using Godot;
using MegaCrit.Sts2.Core.CardSelection;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Context;
using MegaCrit.Sts2.Core.Entities.CardRewardAlternatives;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Entities.Creatures;
using MegaCrit.Sts2.Core.Entities.Merchant;
using MegaCrit.Sts2.Core.Entities.Players;
using MegaCrit.Sts2.Core.Entities.Potions;
using MegaCrit.Sts2.Core.Map;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.MonsterMoves.Intents;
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
using MegaCrit.Sts2.Core.Nodes.Screens.Map;
using MegaCrit.Sts2.Core.Nodes.Screens.Overlays;
using MegaCrit.Sts2.Core.Nodes.Screens.Shops;
using MegaCrit.Sts2.Core.Nodes.Screens.TreasureRoomRelic;
using MegaCrit.Sts2.Core.Rewards;
using MegaCrit.Sts2.Core.Rooms;
using MegaCrit.Sts2.Core.Runs;
using MegaCrit.Sts2.Core.Saves;

namespace Sts2McpBridge;

/// <summary>
/// Reads complete STS2 runtime game state (protocol v1.3: screen, coop_lobby, run & multiplayer sync,
/// combat richness incl. orbs/allies/incoming_damage/card extras, map, accurate overlays &
/// CardSelectorPrefs, legal_actions incl. undo_end_turn, and is_idle) and updates StateVersionTracker.
/// </summary>
public sealed class StateReader
{
    private const BindingFlags PrivateInstance = BindingFlags.Instance | BindingFlags.NonPublic;

    private static readonly FieldInfo? AltButtonOptionNameField =
        typeof(NCardRewardAlternativeButton).GetField("_optionName", PrivateInstance);

    private static readonly FieldInfo? HandPrefsField =
        typeof(NPlayerHand).GetField("_prefs", PrivateInstance);
    private static readonly FieldInfo? HandSelectedCardsField =
        typeof(NPlayerHand).GetField("_selectedCards", PrivateInstance);
    private static readonly FieldInfo? HandSelectConfirmButtonField =
        typeof(NPlayerHand).GetField("_selectModeConfirmButton", PrivateInstance);
    private static readonly FieldInfo? HandSelectionFilterField =
        typeof(NPlayerHand).GetField("_currentSelectionFilter", PrivateInstance);

    private static readonly FieldInfo? GameOverHistoryField =
        typeof(NGameOverScreen).GetField("_history", PrivateInstance);

    private static readonly FieldInfo? GridScreenGridField =
        typeof(NCardGridSelectionScreen).GetField("_grid", PrivateInstance);

    private static readonly FieldInfo? CardRewardExtraOptionsField =
        typeof(NCardRewardSelectionScreen).GetField("_extraOptions", PrivateInstance);
    private static readonly FieldInfo? CardRewardAltContainerField =
        typeof(NCardRewardSelectionScreen).GetField("_rewardAlternativesContainer", PrivateInstance);
    private static readonly FieldInfo? CardRewardCardRowField =
        typeof(NCardRewardSelectionScreen).GetField("_cardRow", PrivateInstance);

    private static readonly FieldInfo? ChooseACardCanSkipField =
        typeof(NChooseACardSelectionScreen).GetField("_canSkip", PrivateInstance);
    private static readonly FieldInfo? ChooseACardSkipButtonField =
        typeof(NChooseACardSelectionScreen).GetField("_skipButton", PrivateInstance);

    private static readonly FieldInfo? TreasureChestButtonField =
        typeof(NTreasureRoom).GetField("_chestButton", PrivateInstance);
    private static readonly FieldInfo? TreasureHasOpenedField =
        typeof(NTreasureRoom).GetField("_hasChestBeenOpened", PrivateInstance);
    private static readonly FieldInfo? TreasureIsRelicCollectionOpenField =
        typeof(NTreasureRoom).GetField("_isRelicCollectionOpen", PrivateInstance);
    private static readonly FieldInfo? TreasureRelicCollectionField =
        typeof(NTreasureRoom).GetField("_relicCollection", PrivateInstance);
    private static readonly FieldInfo? TreasureRelicHoldersInUseField =
        typeof(NTreasureRoomRelicCollection).GetField("_holdersInUse", PrivateInstance);

    private static readonly FieldInfo? ActChangeReadyPlayersField =
        typeof(ActChangeSynchronizer).GetField("_readyPlayers", PrivateInstance);

    private readonly StateVersionTracker _versionTracker;
    private readonly EventRecorder? _eventRecorder;
    private readonly DateTimeOffset _startTimeUtc = DateTimeOffset.UtcNow;

    private volatile string _cachedScreen = "booting";
    private volatile bool _cachedReady;
    private volatile bool _cachedIsIdle;
    private volatile bool _cachedIsPaused;
    private volatile bool _cachedInRun;
    private volatile bool _cachedInCombat;
    private volatile string _cachedGameVersion = "unknown";
    private volatile IReadOnlyList<string> _cachedLoadedMods = Array.Empty<string>();

    public StateReader(StateVersionTracker versionTracker, EventRecorder? eventRecorder = null)
    {
        _versionTracker = versionTracker;
        _eventRecorder = eventRecorder;
    }

    public long CurrentStateVersion => _versionTracker.Current;

    public Dictionary<string, object?> BuildCachedHealthFallback()
    {
        return new Dictionary<string, object?>
        {
            ["bridge_version"] = BridgeConfig.BridgeVersion,
            ["protocol_version"] = BridgeConfig.ProtocolVersion,
            ["game_version"] = _cachedGameVersion,
            ["pid"] = System.Environment.ProcessId,
            ["uptime_ms"] = (long)(DateTimeOffset.UtcNow - _startTimeUtc).TotalMilliseconds,
            ["screen"] = _cachedScreen,
            ["ready"] = _cachedReady,
            ["is_idle"] = _cachedIsIdle,
            ["is_paused"] = _cachedIsPaused,
            ["in_run"] = _cachedInRun,
            ["in_combat"] = _cachedInCombat,
            ["loaded_mods"] = _cachedLoadedMods,
            ["state_version"] = _versionTracker.Current
        };
    }

    public Dictionary<string, object?> ReadHealthOnMainThread()
    {
        var ready = GameHelpers.IsGameStartupComplete();
        if (ready)
        {
            _eventRecorder?.EnsureSubscribedOnMainThread();
        }

        var (screen, _) = DetectScreenOnMainThread();
        _eventRecorder?.RecordScreenTransition(screen);

        var isIdle = IsIdleOnMainThread();
        var isPaused = SafeIsTreePaused();
        var inRun = ready && SafeRunInProgress();
        var inCombat = inRun && SafeCombatInProgress();
        var gameVersion = GameHelpers.SafeGetGameVersion();
        var loadedMods = GameHelpers.SafeGetLoadedModIds().ToArray();

        _cachedScreen = screen;
        _cachedReady = ready;
        _cachedIsIdle = isIdle;
        _cachedIsPaused = isPaused;
        _cachedInRun = inRun;
        _cachedInCombat = inCombat;
        _cachedGameVersion = gameVersion;
        _cachedLoadedMods = loadedMods;

        return new Dictionary<string, object?>
        {
            ["bridge_version"] = BridgeConfig.BridgeVersion,
            ["protocol_version"] = BridgeConfig.ProtocolVersion,
            ["game_version"] = gameVersion,
            ["pid"] = System.Environment.ProcessId,
            ["uptime_ms"] = (long)(DateTimeOffset.UtcNow - _startTimeUtc).TotalMilliseconds,
            ["screen"] = screen,
            ["ready"] = ready,
            ["is_idle"] = isIdle,
            ["is_paused"] = isPaused,
            ["in_run"] = inRun,
            ["in_combat"] = inCombat,
            ["loaded_mods"] = loadedMods,
            ["state_version"] = _versionTracker.Current
        };
    }

    public string? ReadActiveOverlayTypeOnMainThread()
    {
        var (screen, _) = DetectScreenOnMainThread();
        var inRun = GameHelpers.IsGameStartupComplete() && SafeRunInProgress();
        var rs = inRun ? RunManager.Instance.DebugOnlyGetState() : null;
        var me = rs is not null ? LocalContext.GetMe(rs) : null;
        var ov = BuildOverlayDto(screen, rs, me, "summary");
        return ov?["type"]?.ToString();
    }

    public bool IsIdleOnMainThread()
    {
        try
        {
            if (!GameHelpers.IsGameStartupComplete()) return false;
            var ngame = NGame.Instance;
            if (!IsValid(ngame)) return false;
            if (IsValid(ngame.LogoAnimation)) return false;
            if (IsValid(ngame.Transition) && ngame.Transition.InTransition) return false;

            if (!RunManager.Instance.IsInProgress)
            {
                return !CoopLobbyManager.Instance.IsBeginningRun;
            }

            if (CoopLobbyManager.Instance.IsBeginningRun) return false;

            var mapScreen = NMapScreen.Instance;
            if (IsValid(mapScreen) && mapScreen.IsTraveling) return false;

            var executor = RunManager.Instance.ActionExecutor;
            var queueSet = RunManager.Instance.ActionQueueSet;

            var overlayStack = NOverlayStack.Instance;
            var overlayCount = IsValid(overlayStack) ? overlayStack.ScreenCount : 0;
            var modalContainer = NModalContainer.Instance;
            var openModal = IsValid(modalContainer) ? modalContainer.OpenModal as GodotObject : null;
            var playerHand = NPlayerHand.Instance;

            // When a card/potion pauses for player choice (GatheringPlayerChoice), ActionQueueSet.IsEmpty
            // stays false while ActionExecutor.IsRunning becomes false and an overlay/modal/hand-selection is active.
            var hasInteractivePrompt =
                overlayCount > 0 ||
                IsValid(openModal) ||
                (IsValid(playerHand) && playerHand.IsInCardSelection);

            if (hasInteractivePrompt)
            {
                return !(executor?.IsRunning ?? false);
            }

            if (executor?.IsRunning == true) return false;
            if (queueSet is not null && !queueSet.IsEmpty) return false;

            if (CombatManager.Instance.IsInProgress)
            {
                var cm = CombatManager.Instance;
                if (cm.IsStarting || cm.IsEnding) return false;
                if (cm.EndingPlayerTurnPhaseOne || cm.EndingPlayerTurnPhaseTwo) return false;

                var rs = RunManager.Instance.DebugOnlyGetState();
                var me = rs is not null ? LocalContext.GetMe(rs) : null;
                var cs = cm.DebugOnlyGetState();

                // In Co-op, ending turn locally sets PlayerActionsDisabled = true while waiting for teammates.
                // Treat that waiting state as idle so end_turn does not hang and undo_end_turn can run.
                var waitingForTeammatesEndTurn =
                    (rs?.Players?.Count ?? 1) > 1 &&
                    me is not null &&
                    cs is not null &&
                    cs.CurrentSide == CombatSide.Player &&
                    cm.IsPlayerReadyToEndTurn(me) &&
                    !cm.AllPlayersReadyToEndTurn();

                if (cm.PlayerActionsDisabled && !waitingForTeammatesEndTurn) return false;
                if (me is not null && cm.IsExecutingCardOrPotionEffect(me)) return false;

                if (cs is not null && cs.CurrentSide != CombatSide.Player) return false;
                if (me?.PlayerCombatState is not null && me.PlayerCombatState.Phase != PlayerTurnPhase.Play) return false;
                if (IsValid(playerHand) && playerHand.InCardPlay) return false;
            }
            else
            {
                // Right after killing the last enemy, CombatManager.IsInProgress flips false briefly before
                // NRewardsScreen is pushed onto NOverlayStack (and before ProceedFromTerminalRewardsScreen
                // enables map travel). Keep is_idle = false so wait_for_idle cleanly awaits NRewardsScreen!
                var currentRunState = RunManager.Instance.DebugOnlyGetState();
                if (currentRunState?.CurrentRoom is CombatRoom &&
                    overlayCount == 0 &&
                    !(IsValid(mapScreen) && mapScreen.IsOpen) &&
                    !(IsValid(mapScreen) && mapScreen.IsTravelEnabled))
                {
                    return false;
                }

                // While NTreasureRoom.OpenChest() is awaiting DoNormalRewards/DoExtraRewardsIfNeeded
                // (before _relicCollection.InitializeRelics() & _isRelicCollectionOpen = true), OR while
                // AnimateRelicAwards() is running after CurrentRelics has been cleared, keep is_idle = false
                // so callers cleanly wait for relic holders or the Proceed button to settle.
                if (currentRunState?.CurrentRoom is TreasureRoom &&
                    overlayCount == 0 &&
                    !(IsValid(mapScreen) && mapScreen.IsOpen))
                {
                    var treasureRoom = IsValid(NRun.Instance) ? NRun.Instance.TreasureRoom : null;
                    if (IsValid(treasureRoom))
                    {
                        var hasOpened = TreasureHasOpenedField?.GetValue(treasureRoom) is bool ho && ho;
                        var isCollectionOpen = IsTreasureRelicCollectionOpen(treasureRoom);
                        var chestBtn = GetTreasureChestButton(treasureRoom);
                        var chestMidOpen = !hasOpened && !isCollectionOpen && IsValid(chestBtn) && !chestBtn.IsEnabled;
                        var syncRelics = RunManager.Instance.TreasureRoomRelicSynchronizer?.CurrentRelics;
                        var awardingRelics = isCollectionOpen && (syncRelics is null || syncRelics.Count == 0);
                        if (chestMidOpen || awardingRelics)
                        {
                            return false;
                        }
                    }
                }
            }

            return true;
        }
        catch
        {
            return false;
        }
    }

    public (string Screen, string ScenePath) DetectScreenOnMainThread()
    {
        try
        {
            var ngame = NGame.Instance;
            if (!IsValid(ngame) ||
                ngame.GameStartupComplete is not { IsCompleted: true } ||
                IsValid(ngame.LogoAnimation))
            {
                return ("booting", SafeNodePath(IsValid(ngame) ? ngame.RootSceneContainer?.CurrentScene : null));
            }

            var currentScenePath = SafeNodePath(ngame.RootSceneContainer?.CurrentScene);

            if (IsValid(ngame.MainMenu))
            {
                if (CoopLobbyManager.Instance.IsActive && !SafeRunInProgress())
                {
                    return ("coop_lobby", SafeNodePath(ngame.MainMenu));
                }

                var charSelect = ngame.MainMenu.GetNodeOrNull<Control>("Submenus/CharacterSelectScreen");
                if (IsValid(charSelect) && charSelect.Visible)
                {
                    return ("character_select", SafeNodePath(charSelect));
                }

                return ("main_menu", SafeNodePath(ngame.MainMenu));
            }

            var modalContainer = NModalContainer.Instance;
            if (IsValid(modalContainer) && modalContainer.OpenModal is Node modalNode && IsValid(modalNode))
            {
                return ("overlay", SafeNodePath(modalNode));
            }

            var capstone = NCapstoneContainer.Instance;
            if (IsValid(capstone) && capstone.InUse)
            {
                var capScreen = capstone.CurrentCapstoneScreen;
                if (capScreen is Node capNode && IsValid(capNode))
                {
                    return ("overlay", SafeNodePath(capNode) is { Length: > 0 } cp ? cp : currentScenePath);
                }

                if (capScreen is not null && capScreen is not GodotObject)
                {
                    return ("overlay", currentScenePath);
                }
            }

            // STS2's NOverlayStack sets StackIsCovered = true whenever NMapScreen.IsOpen == true
            // (hiding any pushed overlay behind the map), so NMapScreen MUST precede NOverlayStack!
            var mapScreen = NMapScreen.Instance;
            if (IsValid(mapScreen) && mapScreen.IsOpen)
            {
                return ("map", SafeNodePath(mapScreen));
            }

            var overlayStack = NOverlayStack.Instance;
            var topOverlay = IsValid(overlayStack) ? overlayStack.Peek() : null;
            if (topOverlay is not null && (topOverlay is not GodotObject topObj || IsValid(topObj)))
            {
                var overlayPath = SafeNodePath(topOverlay as Node);
                switch (topOverlay)
                {
                    case NGameOverScreen gameOverScreen:
                    {
                        var isVictory = IsGameOverScreenVictory(gameOverScreen);
                        return (isVictory ? "victory" : "game_over", overlayPath);
                    }
                    case NCardRewardSelectionScreen:
                        return ("card_reward", overlayPath);
                    case NRewardsScreen:
                        return ("rewards", overlayPath);
                    default:
                        return ("overlay", overlayPath);
                }
            }

            var playerHand = NPlayerHand.Instance;
            if (IsValid(playerHand) && playerHand.IsInCardSelection)
            {
                return ("overlay", SafeNodePath(playerHand));
            }

            if (RunManager.Instance.IsInProgress)
            {
                var nrun = NRun.Instance;
                var validRun = IsValid(nrun) ? nrun : null;
                var rs = RunManager.Instance.DebugOnlyGetState();
                if (CombatManager.Instance.IsInProgress)
                {
                    return ("combat", SafeNodePath(validRun?.CombatRoom) is { Length: > 0 } p ? p : currentScenePath);
                }

                var roomType = rs?.CurrentRoom?.RoomType;
                if (roomType is RoomType.Monster or RoomType.Elite or RoomType.Boss)
                {
                    return ("combat", SafeNodePath(validRun?.CombatRoom) is { Length: > 0 } p ? p : currentScenePath);
                }

                if (roomType == RoomType.Event || IsValid(validRun?.EventRoom))
                {
                    return ("event", SafeNodePath(validRun?.EventRoom) is { Length: > 0 } p ? p : currentScenePath);
                }

                if (roomType == RoomType.Shop || IsValid(validRun?.MerchantRoom))
                {
                    return ("shop", SafeNodePath(validRun?.MerchantRoom) is { Length: > 0 } p ? p : currentScenePath);
                }

                if (roomType == RoomType.RestSite || IsValid(validRun?.RestSiteRoom))
                {
                    return ("rest_site", SafeNodePath(validRun?.RestSiteRoom) is { Length: > 0 } p ? p : currentScenePath);
                }

                if (roomType == RoomType.Treasure || IsValid(validRun?.TreasureRoom))
                {
                    return ("treasure", SafeNodePath(validRun?.TreasureRoom) is { Length: > 0 } p ? p : currentScenePath);
                }

                if (roomType == RoomType.Map)
                {
                    return ("map", SafeNodePath(mapScreen) is { Length: > 0 } p ? p : currentScenePath);
                }
            }

            if (CoopLobbyManager.Instance.IsActive && !SafeRunInProgress())
            {
                return ("coop_lobby", currentScenePath);
            }

            return ("unknown", currentScenePath);
        }
        catch
        {
            return ("unknown", string.Empty);
        }
    }

    public Dictionary<string, object?> ReadStateOnMainThread(string detail = "standard")
    {
        var normalizedDetail = NormalizeDetail(detail);
        var ready = GameHelpers.IsGameStartupComplete();
        if (ready)
        {
            _eventRecorder?.EnsureSubscribedOnMainThread();
        }

        var (screen, scenePath) = DetectScreenOnMainThread();
        _eventRecorder?.RecordScreenTransition(screen);
        var isIdle = IsIdleOnMainThread();
        var isPaused = SafeIsTreePaused();
        var inRun = ready && SafeRunInProgress();
        var inCombat = inRun && SafeCombatInProgress();

        _cachedScreen = screen;
        _cachedReady = ready;
        _cachedIsIdle = isIdle;
        _cachedIsPaused = isPaused;
        _cachedInRun = inRun;
        _cachedInCombat = inCombat;

        RunState? runState = null;
        Player? me = null;
        if (inRun)
        {
            runState = RunManager.Instance.DebugOnlyGetState();
            if (runState is not null)
            {
                me = LocalContext.GetMe(runState);
            }
        }

        CombatState? combatState = inCombat ? CombatManager.Instance.DebugOnlyGetState() : null;

        var runDict = (runState is not null && me is not null)
            ? BuildRunDto(runState, me, normalizedDetail)
            : null;

        var combatDict = (combatState is not null && me is not null)
            ? BuildCombatDto(combatState, me, normalizedDetail)
            : null;

        var mapDict = (runState is not null && (screen == "map" || normalizedDetail == "full"))
            ? BuildMapDto(runState, includeAllNodes: normalizedDetail == "full")
            : null;

        var overlayDict = BuildOverlayDto(screen, runState, me, normalizedDetail);

        var coopLobbyDict = CoopLobbyManager.Instance.IsActive
            ? CoopLobbyManager.Instance.GetState()
            : null;

        var legalActions = BuildLegalActions(screen, isIdle, inRun, runState, me, combatState, mapDict, overlayDict);

        var digest = ComputeStateDigest(screen, inRun, inCombat, runState, me, combatState, overlayDict, coopLobbyDict, legalActions.Count);
        _versionTracker.ObserveDigest(digest);

        var state = new Dictionary<string, object?>
        {
            ["screen"] = screen,
            ["scene_path"] = scenePath,
            ["is_idle"] = isIdle,
            ["in_run"] = inRun,
            ["in_combat"] = inCombat,
            ["timescale"] = Engine.TimeScale,
            ["run"] = runDict,
            ["combat"] = combatDict,
            ["map"] = mapDict,
            ["overlay"] = overlayDict,
            ["legal_actions"] = legalActions
        };

        if (coopLobbyDict is not null)
        {
            state["coop_lobby"] = coopLobbyDict;
        }

        return state;
    }

    // -----------------------------------------------------------------------
    // Run / Combat / Map builders
    // -----------------------------------------------------------------------

    private static Dictionary<string, object?> BuildRunDto(RunState rs, Player me, string detail)
    {
        var includeDesc = detail != "summary";

        var relics = new List<Dictionary<string, object?>>();
        foreach (var r in me.Relics)
        {
            relics.Add(new Dictionary<string, object?>
            {
                ["id"] = r.Id.ToString(),
                ["name"] = GameHelpers.SafeLoc(r.Title, r.Id.Entry),
                ["description"] = includeDesc ? SafeRelicDesc(r) : null,
                ["counter"] = r.ShowCounter ? r.DisplayAmount : (int?)null,
                ["status"] = GameHelpers.ToSnakeCase(r.Status.ToString()),
                ["is_used_up"] = r.IsUsedUp
            });
        }

        var potions = new List<Dictionary<string, object?>>();
        var inCombat = SafeCombatInProgress();
        var pcs = me.PlayerCombatState;
        for (var slot = 0; slot < me.PotionSlots.Count; slot++)
        {
            var p = me.PotionSlots[slot];
            if (p is null) continue;
            var canUse = CanUsePotion(p, me, inCombat, pcs);
            potions.Add(new Dictionary<string, object?>
            {
                ["slot"] = slot,
                ["id"] = p.Id.ToString(),
                ["name"] = GameHelpers.SafeLoc(p.Title, p.Id.Entry),
                ["description"] = includeDesc ? SafePotionDesc(p) : null,
                ["can_use"] = canUse,
                ["target_type"] = GameHelpers.ToSnakeCase(p.TargetType.ToString())
            });
        }

        List<Dictionary<string, object?>>? deck = null;
        if (detail == "full")
        {
            deck = new List<Dictionary<string, object?>>();
            for (var i = 0; i < me.Deck.Cards.Count; i++)
            {
                deck.Add(BuildCardDto(me.Deck.Cards[i], i, PileType.Deck, includePlayability: false, includeDescription: true));
            }
        }

        var playersDto = new List<Dictionary<string, object?>>();
        var localPlayerIndex = 0;
        try
        {
            localPlayerIndex = rs.GetPlayerSlotIndex(me);
        }
        catch { }

        if (rs.Players is not null)
        {
            for (var pi = 0; pi < rs.Players.Count; pi++)
            {
                var p = rs.Players[pi];
                var isLocal = LocalContext.IsMe(p);
                if (isLocal) localPlayerIndex = pi;

                var endedTurn = false;
                try
                {
                    endedTurn = inCombat && CombatManager.Instance.IsPlayerReadyToEndTurn(p);
                }
                catch { }

                playersDto.Add(new Dictionary<string, object?>
                {
                    ["index"] = pi,
                    ["net_id"] = p.NetId,
                    ["character_id"] = p.Character.Id.ToString(),
                    ["character_name"] = GameHelpers.SafeLoc(p.Character.Title, p.Character.Id.Entry),
                    ["hp"] = p.Creature.CurrentHp,
                    ["max_hp"] = p.Creature.MaxHp,
                    ["block"] = p.Creature.Block,
                    ["gold"] = p.Gold,
                    ["is_local"] = isLocal,
                    ["is_alive"] = p.Creature.IsAlive,
                    ["ended_turn"] = endedTurn
                });
            }
        }

        var netService = RunManager.Instance.NetService;
        var isMultiplayer = (rs.Players?.Count ?? 1) > 1 ||
            (netService is not null && netService.Type != NetGameType.Singleplayer && netService.Type != NetGameType.None);

        var runDict = new Dictionary<string, object?>
        {
            ["character_id"] = me.Character.Id.ToString(),
            ["character_name"] = GameHelpers.SafeLoc(me.Character.Title, me.Character.Id.Entry),
            ["seed"] = rs.Rng?.StringSeed ?? string.Empty,
            ["ascension"] = rs.AscensionLevel,
            ["act_index"] = rs.CurrentActIndex,
            ["act_name"] = rs.Act is not null ? GameHelpers.SafeLoc(rs.Act.Title, rs.Act.Id.Entry) : string.Empty,
            ["floor"] = rs.TotalFloor,
            ["act_floor"] = rs.ActFloor,
            ["hp"] = me.Creature.CurrentHp,
            ["max_hp"] = me.Creature.MaxHp,
            ["gold"] = me.Gold,
            ["room_type"] = rs.CurrentRoom is not null ? GameHelpers.ToSnakeCase(rs.CurrentRoom.RoomType.ToString()) : "unassigned",
            ["deck_count"] = me.Deck.Cards.Count,
            ["max_potion_slots"] = me.PotionSlots.Count,
            ["is_multiplayer"] = isMultiplayer,
            ["local_player_index"] = localPlayerIndex,
            ["players"] = playersDto,
            ["relics"] = relics,
            ["potions"] = potions,
            ["deck"] = deck
        };

        if (isMultiplayer)
        {
            runDict["multiplayer"] = BuildMultiplayerDto(rs, me, localPlayerIndex, inCombat);
        }

        return runDict;
    }

    private static Dictionary<string, object?> BuildMultiplayerDto(
        RunState rs,
        Player me,
        int localPlayerIndex,
        bool inCombat)
    {
        var rm = RunManager.Instance;
        var netService = rm.NetService;
        var netType = netService?.Type.ToString() ?? NetGameType.Singleplayer.ToString();
        var localNetId = netService?.NetId ?? LocalContext.NetId ?? me.NetId;

        var connectedPlayerIds = new List<ulong>();
        try
        {
            if (rm.RunLobby is { } runLobby)
            {
                connectedPlayerIds.AddRange(runLobby.PlayerIds);
            }
            else if (netService is NetHostGameService hostSvc)
            {
                connectedPlayerIds.Add(hostSvc.NetId);
                foreach (var peer in hostSvc.ConnectedPeers)
                {
                    if (!connectedPlayerIds.Contains(peer.peerId))
                    {
                        connectedPlayerIds.Add(peer.peerId);
                    }
                }
            }
            else if (rs.Players is not null)
            {
                foreach (var p in rs.Players)
                {
                    connectedPlayerIds.Add(p.NetId);
                }
            }
        }
        catch { }

        var mapVotes = new List<Dictionary<string, object?>>();
        var mapSync = rm.MapSelectionSynchronizer;
        if (mapSync is not null && rs.Players is not null)
        {
            for (var pi = 0; pi < rs.Players.Count; pi++)
            {
                var p = rs.Players[pi];
                try
                {
                    var vote = mapSync.GetVote(p);
                    if (vote.HasValue)
                    {
                        mapVotes.Add(new Dictionary<string, object?>
                        {
                            ["player_index"] = pi,
                            ["net_id"] = p.NetId,
                            ["col"] = vote.Value.coord.col,
                            ["row"] = vote.Value.coord.row
                        });
                    }
                }
                catch { }
            }
        }

        var eventIsShared = false;
        var eventVotes = new List<Dictionary<string, object?>>();
        var eventSync = rm.EventSynchronizer;
        if (eventSync is not null && rs.CurrentRoom is EventRoom && eventSync.Events is { Count: > 0 })
        {
            try
            {
                eventIsShared = eventSync.IsShared;
            }
            catch { }

            if (rs.Players is not null)
            {
                for (var pi = 0; pi < rs.Players.Count; pi++)
                {
                    var p = rs.Players[pi];
                    try
                    {
                        var vote = eventSync.GetPlayerVote(p);
                        if (vote.HasValue)
                        {
                            eventVotes.Add(new Dictionary<string, object?>
                            {
                                ["player_index"] = pi,
                                ["net_id"] = p.NetId,
                                ["option_index"] = (int)vote.Value
                            });
                        }
                    }
                    catch { }
                }
            }
        }

        var treasureVotes = new List<Dictionary<string, object?>>();
        var treasureSync = rm.TreasureRoomRelicSynchronizer;
        if (treasureSync is not null && treasureSync.CurrentRelics is { Count: > 0 } && rs.Players is not null)
        {
            for (var pi = 0; pi < rs.Players.Count; pi++)
            {
                var p = rs.Players[pi];
                try
                {
                    var vote = treasureSync.GetPlayerVote(p);
                    treasureVotes.Add(new Dictionary<string, object?>
                    {
                        ["player_index"] = pi,
                        ["net_id"] = p.NetId,
                        ["vote_received"] = vote?.voteReceived ?? false,
                        ["relic_index"] = vote?.index
                    });
                }
                catch { }
            }
        }

        var actChangeWaiting = false;
        var actSync = rm.ActChangeSynchronizer;
        if (actSync is not null)
        {
            try
            {
                var readyPlayers = ActChangeReadyPlayersField?.GetValue(actSync) as List<bool>;
                if (readyPlayers is not null && localPlayerIndex >= 0 && localPlayerIndex < readyPlayers.Count)
                {
                    actChangeWaiting = readyPlayers[localPlayerIndex] && actSync.IsWaitingForOtherPlayers();
                }
                else
                {
                    var inBossOrVictory = rs.CurrentRoom is { RoomType: RoomType.Boss } or { IsVictoryRoom: true };
                    actChangeWaiting = inBossOrVictory && actSync.IsWaitingForOtherPlayers();
                }
            }
            catch { }
        }

        var combatReadyList = new List<Dictionary<string, object?>>();
        var localEndedTurn = false;
        var allEndedTurn = false;
        if (inCombat && rs.Players is not null)
        {
            try { allEndedTurn = CombatManager.Instance.AllPlayersReadyToEndTurn(); } catch { }
            for (var pi = 0; pi < rs.Players.Count; pi++)
            {
                var p = rs.Players[pi];
                var ended = false;
                try { ended = CombatManager.Instance.IsPlayerReadyToEndTurn(p); } catch { }
                if (LocalContext.IsMe(p)) localEndedTurn = ended;

                combatReadyList.Add(new Dictionary<string, object?>
                {
                    ["player_index"] = pi,
                    ["net_id"] = p.NetId,
                    ["ended_turn"] = ended
                });
            }
        }

        var waitingForTeammatesEndTurn = inCombat && localEndedTurn && !allEndedTurn;

        return new Dictionary<string, object?>
        {
            ["net_type"] = netType,
            ["local_net_id"] = localNetId,
            ["connected_player_ids"] = connectedPlayerIds,
            ["map_votes"] = mapVotes,
            ["event_is_shared"] = eventIsShared,
            ["event_votes"] = eventVotes,
            ["treasure_votes"] = treasureVotes,
            ["act_change_waiting"] = actChangeWaiting,
            ["combat_ready_to_end_turn"] = combatReadyList,
            ["waiting_for_teammates_end_turn"] = waitingForTeammatesEndTurn
        };
    }

    private static Dictionary<string, object?> BuildCombatDto(CombatState cs, Player me, string detail)
    {
        var pcs = me.PlayerCombatState;
        var isPlayPhase =
            cs.CurrentSide == CombatSide.Player &&
            pcs?.Phase == PlayerTurnPhase.Play &&
            !CombatManager.Instance.PlayerActionsDisabled;

        var includeDesc = detail != "summary";

        var playerPowers = BuildPowersList(me.Creature.Powers, includeDesc);
        var orbsDto = BuildOrbsDto(pcs, includeDesc);

        var playerDto = new Dictionary<string, object?>
        {
            ["hp"] = me.Creature.CurrentHp,
            ["max_hp"] = me.Creature.MaxHp,
            ["block"] = me.Creature.Block,
            ["energy"] = pcs?.Energy ?? 0,
            ["max_energy"] = pcs?.MaxEnergy ?? me.MaxEnergy,
            ["stars"] = pcs?.Stars ?? 0,
            ["orbs"] = orbsDto,
            ["powers"] = playerPowers
        };

        // Non-local-player allies & pets (e.g. Necrobinder Osty)
        var alliesList = BuildAlliesList(cs, me, includeDesc);

        var handList = new List<Dictionary<string, object?>>();
        if (pcs?.Hand?.Cards is not null)
        {
            for (var i = 0; i < pcs.Hand.Cards.Count; i++)
            {
                handList.Add(BuildCardDto(
                    pcs.Hand.Cards[i],
                    i,
                    PileType.Hand,
                    includePlayability: true,
                    includeDescription: includeDesc));
            }
        }

        List<Dictionary<string, object?>>? drawList = null;
        List<Dictionary<string, object?>>? discardList = null;
        List<Dictionary<string, object?>>? exhaustList = null;

        if (detail == "full" && pcs is not null)
        {
            drawList = pcs.DrawPile.Cards
                .Select((c, i) => BuildCardDto(c, i, PileType.Draw, false, true)).ToList();
            discardList = pcs.DiscardPile.Cards
                .Select((c, i) => BuildCardDto(c, i, PileType.Discard, false, true)).ToList();
            exhaustList = pcs.ExhaustPile.Cards
                .Select((c, i) => BuildCardDto(c, i, PileType.Exhaust, false, true)).ToList();
        }

        var pilesDto = new Dictionary<string, object?>
        {
            ["draw_count"] = pcs?.DrawPile.Cards.Count ?? 0,
            ["discard_count"] = pcs?.DiscardPile.Cards.Count ?? 0,
            ["exhaust_count"] = pcs?.ExhaustPile.Cards.Count ?? 0,
            ["draw"] = drawList,
            ["discard"] = discardList,
            ["exhaust"] = exhaustList
        };

        var enemies = new List<Dictionary<string, object?>>();
        var incomingDamage = 0;
        for (var i = 0; i < cs.Enemies.Count; i++)
        {
            var e = cs.Enemies[i];
            if (e.IsAlive)
            {
                incomingDamage += ComputeEnemyIncomingDamage(cs, e);
            }

            enemies.Add(new Dictionary<string, object?>
            {
                ["index"] = i,
                ["id"] = e.Monster?.Id.ToString() ?? e.ModelId?.ToString() ?? $"ENEMY_{i}",
                ["name"] = e.Name ?? e.Monster?.Id.Entry ?? $"Enemy {i}",
                ["hp"] = e.CurrentHp,
                ["max_hp"] = e.MaxHp,
                ["block"] = e.Block,
                ["is_alive"] = e.IsAlive,
                ["is_targetable"] = e.IsHittable,
                ["intent"] = BuildEnemyIntentDto(cs, e),
                ["powers"] = BuildPowersList(e.Powers, includeDesc)
            });
        }

        return new Dictionary<string, object?>
        {
            ["round"] = cs.RoundNumber,
            ["turn"] = pcs?.TurnNumber ?? cs.RoundNumber,
            ["side"] = GameHelpers.ToSnakeCase(cs.CurrentSide.ToString()),
            ["is_play_phase"] = isPlayPhase,
            ["incoming_damage"] = incomingDamage,
            ["player"] = playerDto,
            ["allies"] = alliesList,
            ["hand"] = handList,
            ["piles"] = pilesDto,
            ["enemies"] = enemies
        };
    }

    private static Dictionary<string, object?>? BuildOrbsDto(PlayerCombatState? pcs, bool includeDesc)
    {
        try
        {
            var oq = pcs?.OrbQueue;
            if (oq is null || (oq.Capacity <= 0 && oq.Orbs.Count == 0))
            {
                return null;
            }

            var items = new List<Dictionary<string, object?>>(oq.Orbs.Count);
            for (var i = 0; i < oq.Orbs.Count; i++)
            {
                var orb = oq.Orbs[i];
                items.Add(new Dictionary<string, object?>
                {
                    ["index"] = i,
                    ["id"] = orb.Id.ToString(),
                    ["name"] = GameHelpers.SafeLoc(orb.Title, orb.Id.Entry),
                    ["passive_value"] = (int)orb.PassiveVal,
                    ["evoke_value"] = (int)orb.EvokeVal,
                    ["description"] = includeDesc ? FormatOrbDescription(orb) : null
                });
            }

            return new Dictionary<string, object?>
            {
                ["capacity"] = oq.Capacity,
                ["items"] = items
            };
        }
        catch
        {
            return null;
        }
    }

    private static string FormatOrbDescription(OrbModel orb)
    {
        try
        {
            var desc = (orb.HasSmartDescription && orb.IsMutable) ? orb.SmartDescription : orb.Description;
            if (orb.HasSmartDescription && orb.IsMutable && orb.Owner is not null)
            {
                try { desc.Add("energyPrefix", orb.Owner.Character.CardPool.Title); } catch { }
                desc.Add("Passive", orb.PassiveVal);
                desc.Add("Evoke", orb.EvokeVal);
            }

            return GameHelpers.SafeLoc(desc, string.Empty);
        }
        catch
        {
            return GameHelpers.SafeLoc(orb.Description, string.Empty);
        }
    }

    private static List<Dictionary<string, object?>> BuildAlliesList(CombatState cs, Player me, bool includeDesc)
    {
        var list = new List<Dictionary<string, object?>>();
        var seen = new HashSet<Creature>();

        void AddCreature(Creature c)
        {
            if (c == me.Creature || !seen.Add(c)) return;
            list.Add(new Dictionary<string, object?>
            {
                ["index"] = list.Count,
                ["id"] = c.Player?.Character?.Id.ToString() ?? c.Monster?.Id.ToString() ?? c.ModelId?.ToString() ?? $"ALLY_{list.Count}",
                ["name"] = c.Name ?? c.Player?.Character?.Id.Entry ?? c.Monster?.Id.Entry ?? $"Ally {list.Count}",
                ["hp"] = c.CurrentHp,
                ["max_hp"] = c.MaxHp,
                ["block"] = c.Block,
                ["is_alive"] = c.IsAlive,
                ["is_pet"] = c.IsPet,
                ["pet_owner"] = c.PetOwner?.Character?.Id.ToString(),
                ["powers"] = BuildPowersList(c.Powers, includeDesc)
            });
        }

        try
        {
            foreach (var ally in cs.Allies)
            {
                AddCreature(ally);
            }

            if (me.PlayerCombatState?.Pets is not null)
            {
                foreach (var pet in me.PlayerCombatState.Pets)
                {
                    AddCreature(pet);
                }
            }

            if (me.Osty is not null)
            {
                AddCreature(me.Osty);
            }
        }
        catch
        {
            // Ignore ally read errors
        }

        return list;
    }

    private static int ComputeEnemyIncomingDamage(CombatState cs, Creature enemy)
    {
        try
        {
            var intents = enemy.Monster?.NextMove?.Intents;
            if (intents is null || intents.Count == 0) return 0;

            var total = 0;
            foreach (var intent in intents)
            {
                if (intent is AttackIntent atk)
                {
                    total += Math.Max(0, atk.GetTotalDamage(cs.PlayerCreatures, enemy));
                }
            }

            return total;
        }
        catch
        {
            return 0;
        }
    }

    private static Dictionary<string, object?> BuildCardDto(
        CardModel card,
        int index,
        PileType pile,
        bool includePlayability,
        bool includeDescription)
    {
        bool playable = false;
        string? unplayableReason = null;
        string? unplayablePreventer = null;
        if (includePlayability)
        {
            try
            {
                playable = card.CanPlay(out var reason, out var preventer);
                if (!playable)
                {
                    if (reason != UnplayableReason.None)
                    {
                        unplayableReason = GameHelpers.ToSnakeCase(reason.ToString());
                    }

                    unplayablePreventer = preventer?.Id.ToString();
                }
            }
            catch
            {
                playable = false;
            }
        }

        var cost = -1;
        var costX = false;
        try
        {
            costX = card.EnergyCost.CostsX;
            cost = card.EnergyCost.GetWithModifiers(CostModifiers.All);
        }
        catch { }

        var starCost = 0;
        try { starCost = card.GetStarCostWithModifiers(); } catch { }

        var keywords = new List<string>();
        try
        {
            foreach (var kw in card.Keywords)
            {
                keywords.Add(GameHelpers.ToSnakeCase(kw.ToString()));
            }
        }
        catch { }

        Dictionary<string, object?>? enchantmentDto = null;
        try
        {
            if (card.Enchantment is { } ench)
            {
                enchantmentDto = new Dictionary<string, object?>
                {
                    ["id"] = ench.Id.ToString(),
                    ["name"] = GameHelpers.SafeLoc(ench.Title, ench.Id.Entry),
                    ["amount"] = ench.ShowAmount ? ench.DisplayAmount : (int?)null,
                    ["description"] = includeDescription ? GameHelpers.SafeLoc(ench.DynamicDescription, string.Empty) : null
                };
            }
        }
        catch { }

        Dictionary<string, object?>? afflictionDto = null;
        try
        {
            if (card.Affliction is { } aff)
            {
                afflictionDto = new Dictionary<string, object?>
                {
                    ["id"] = aff.Id.ToString(),
                    ["name"] = GameHelpers.SafeLoc(aff.Title, aff.Id.Entry),
                    ["description"] = includeDescription ? GameHelpers.SafeLoc(aff.DynamicDescription, string.Empty) : null
                };
            }
        }
        catch { }

        string title;
        try { title = card.Title ?? card.Id.Entry; } catch { title = card.Id.Entry; }

        return new Dictionary<string, object?>
        {
            ["index"] = index,
            ["instance_id"] = GameHelpers.GetCardInstanceId(card),
            ["id"] = card.Id.ToString(),
            ["name"] = title,
            ["type"] = GameHelpers.ToSnakeCase(card.Type.ToString()),
            ["rarity"] = GameHelpers.ToSnakeCase(card.Rarity.ToString()),
            ["cost"] = cost,
            ["cost_x"] = costX,
            ["star_cost"] = starCost,
            ["upgraded"] = card.IsUpgraded,
            ["upgrade_level"] = card.CurrentUpgradeLevel,
            ["target_type"] = GameHelpers.ToSnakeCase(card.TargetType.ToString()),
            ["playable"] = playable,
            ["unplayable_reason"] = unplayableReason,
            ["unplayable_preventer"] = unplayablePreventer,
            ["keywords"] = keywords,
            ["enchantment"] = enchantmentDto,
            ["affliction"] = afflictionDto,
            ["description"] = includeDescription ? GameHelpers.SafeCardDescription(card, pile) : null
        };
    }

    private static List<Dictionary<string, object?>> BuildPowersList(IReadOnlyList<PowerModel>? powers, bool includeDesc)
    {
        var list = new List<Dictionary<string, object?>>();
        if (powers is null) return list;

        foreach (var pw in powers)
        {
            if (!pw.IsVisible) continue;
            list.Add(new Dictionary<string, object?>
            {
                ["id"] = pw.Id.ToString(),
                ["name"] = GameHelpers.SafeLoc(pw.Title, pw.Id.Entry),
                ["amount"] = pw.Amount,
                ["description"] = includeDesc ? GameHelpers.SafePowerDescription(pw) : null
            });
        }

        return list;
    }

    private static Dictionary<string, object?>? BuildEnemyIntentDto(CombatState cs, Creature enemy)
    {
        try
        {
            var intents = enemy.Monster?.NextMove?.Intents;
            if (intents is null || intents.Count == 0)
            {
                return null;
            }

            var types = intents.Select(i => GameHelpers.ToSnakeCase(i.IntentType.ToString())).ToList();
            var labels = new List<string>();
            int? damage = null;
            int? hits = null;

            foreach (var intent in intents)
            {
                try
                {
                    var lbl = GameHelpers.SafeLoc(intent.GetIntentLabel(cs.PlayerCreatures, enemy));
                    if (!string.IsNullOrWhiteSpace(lbl))
                    {
                        labels.Add(lbl);
                    }
                }
                catch { }

                if (intent is AttackIntent atk)
                {
                    try
                    {
                        damage = atk.GetSingleDamage(cs.PlayerCreatures, enemy);
                        hits = atk.Repeats;
                    }
                    catch { }
                }
            }

            var combinedType = string.Join("+", types.Distinct());
            var combinedLabel = labels.Count > 0 ? string.Join(" + ", labels) : combinedType;

            return new Dictionary<string, object?>
            {
                ["type"] = combinedType,
                ["label"] = combinedLabel,
                ["damage"] = damage,
                ["hits"] = hits
            };
        }
        catch
        {
            return null;
        }
    }

    private static Dictionary<string, object?> BuildMapDto(RunState rs, bool includeAllNodes)
    {
        var availablePoints = GetAvailableMapPoints(rs);
        var availableDtos = new List<Dictionary<string, object?>>();
        for (var i = 0; i < availablePoints.Count; i++)
        {
            var pt = availablePoints[i];
            var typeName = GameHelpers.ToSnakeCase(pt.PointType.ToString());
            availableDtos.Add(new Dictionary<string, object?>
            {
                ["index"] = i,
                ["col"] = pt.coord.col,
                ["row"] = pt.coord.row,
                ["type"] = typeName,
                ["label"] = $"{pt.PointType} ({pt.coord.col}, {pt.coord.row})"
            });
        }

        List<Dictionary<string, object?>>? allNodes = null;
        if (includeAllNodes && rs.Map is not null)
        {
            allNodes = new List<Dictionary<string, object?>>();
            foreach (var pt in rs.Map.GetAllMapPoints())
            {
                allNodes.Add(new Dictionary<string, object?>
                {
                    ["col"] = pt.coord.col,
                    ["row"] = pt.coord.row,
                    ["type"] = GameHelpers.ToSnakeCase(pt.PointType.ToString()),
                    ["children"] = pt.Children.Select(c => new Dictionary<string, int>
                    {
                        ["col"] = c.coord.col,
                        ["row"] = c.coord.row
                    }).ToList()
                });
            }
        }

        Dictionary<string, int>? currentCoord = rs.CurrentMapCoord is { } cc
            ? new Dictionary<string, int> { ["col"] = cc.col, ["row"] = cc.row }
            : null;

        var mapScreen = NMapScreen.Instance;
        return new Dictionary<string, object?>
        {
            ["current_coord"] = currentCoord,
            ["is_open"] = IsValid(mapScreen) && mapScreen.IsOpen,
            ["is_travel_enabled"] = IsMapTravelEnabled(),
            ["available_nodes"] = availableDtos,
            ["nodes"] = allNodes
        };
    }

    public static bool IsMapTravelEnabled()
    {
        var mapScreen = NMapScreen.Instance;
        return IsValid(mapScreen) && (mapScreen.IsTravelEnabled || mapScreen.IsDebugTravelEnabled);
    }

    public static List<MapPoint> GetAvailableMapPoints(RunState rs)
    {
        var points = new List<MapPoint>();
        if (rs.Map is null) return points;

        var mapScreen = NMapScreen.Instance;
        if (!IsValid(mapScreen) || (!mapScreen.IsTravelEnabled && !mapScreen.IsDebugTravelEnabled))
        {
            return points;
        }

        if (mapScreen.IsDebugTravelEnabled)
        {
            points.AddRange(rs.Map.GetAllMapPoints());
            return points.OrderBy(p => p.coord.row).ThenBy(p => p.coord.col).ToList();
        }

        if (mapScreen.IsOpen)
        {
            var enabledUiPoints = GameHelpers.FindAll<NMapPoint>(mapScreen)
                .Where(mp => mp.IsEnabled && mp.Point is not null)
                .Select(mp => mp.Point!)
                .ToList();
            if (enabledUiPoints.Count > 0)
            {
                return enabledUiPoints.OrderBy(p => p.coord.row).ThenBy(p => p.coord.col).ToList();
            }
        }

        if (rs.VisitedMapCoords.Count == 0)
        {
            if (rs.Map.startMapPoints is not null)
            {
                points.AddRange(rs.Map.startMapPoints);
            }
        }
        else
        {
            var last = rs.VisitedMapCoords[^1];
            var lastPt = rs.Map.GetPoint(last);
            if (lastPt?.Children is not null)
            {
                points.AddRange(lastPt.Children);
            }
        }

        return points.OrderBy(p => p.coord.row).ThenBy(p => p.coord.col).ToList();
    }

    // -----------------------------------------------------------------------
    // Overlay / Interactive Screen builder (v1.2)
    // -----------------------------------------------------------------------

    private static Dictionary<string, object?>? BuildOverlayDto(
        string screen,
        RunState? rs,
        Player? me,
        string detail)
    {
        // 1. Modal popup
        var modalContainer = NModalContainer.Instance;
        if (IsValid(modalContainer) && modalContainer.OpenModal is Node modalNode && IsValid(modalNode))
        {
            var buttons = GameHelpers.FindAll<NClickableControl>(modalNode)
                .Where(b => b.IsVisibleInTree() && b.IsEnabled)
                .ToList();
            var opts = new List<Dictionary<string, object?>>();
            for (var i = 0; i < buttons.Count; i++)
            {
                var label = ExtractNodeText(buttons[i]) ?? buttons[i].Name.ToString();
                opts.Add(MakeOption(i, buttons[i].Name.ToString(), label, string.Empty, "modal_button", null, true));
            }

            return MakeOverlay("modal", modalNode.GetType().Name, ExtractNodeText(modalNode) ?? string.Empty,
                minSelect: 1, maxSelect: 1, canSkip: false, canProceed: false, options: opts);
        }

        // 2. Capstone screen (e.g. pause menu)
        var capstone = NCapstoneContainer.Instance;
        if (IsValid(capstone) && capstone.InUse && capstone.CurrentCapstoneScreen is Node capNode && IsValid(capNode))
        {
            var buttons = GameHelpers.FindAll<NClickableControl>(capNode)
                .Where(b => b.IsVisibleInTree() && b.IsEnabled)
                .Take(20)
                .ToList();
            var opts = new List<Dictionary<string, object?>>();
            for (var i = 0; i < buttons.Count; i++)
            {
                var label = ExtractNodeText(buttons[i]) ?? buttons[i].Name.ToString();
                opts.Add(MakeOption(i, buttons[i].Name.ToString(), label, string.Empty, "capstone_button", null, true));
            }

            var backBtn = GameHelpers.FindFirst<NBackButton>(capNode);
            var hasBack = IsValid(backBtn) && backBtn.IsEnabled;
            return MakeOverlay("capstone", capNode.GetType().Name, string.Empty, 0, 1, hasBack, false, opts, canCancel: hasBack);
        }

        // 2b. Map screen covers NOverlayStack (StackIsCovered == true when IsOpen)
        var openMap = NMapScreen.Instance;
        if (IsValid(openMap) && openMap.IsOpen)
        {
            return null;
        }

        // 3. Overlay stack screens
        var overlayStack = NOverlayStack.Instance;
        var topOverlay = IsValid(overlayStack) ? overlayStack.Peek() : null;
        if (topOverlay is not null && (topOverlay is not GodotObject topObj || IsValid(topObj)))
        {
            return BuildOverlayFromStackScreen(topOverlay, detail);
        }

        // 4. In-combat hand card selection (not on NOverlayStack!)
        var playerHand = NPlayerHand.Instance;
        if (IsValid(playerHand) && playerHand.IsInCardSelection)
        {
            return BuildHandSelectOverlay(playerHand, detail);
        }

        // 5. Room-level interactive choices (Event, RestSite, Shop, Treasure)
        return screen switch
        {
            "event" => BuildEventRoomOverlay(detail),
            "rest_site" => BuildRestSiteOverlay(detail),
            "shop" => BuildShopOverlay(detail),
            "treasure" => BuildTreasureOverlay(),
            _ => null
        };
    }

    public static CardSelectorPrefs? GetHandSelectionPrefs(NPlayerHand hand)
    {
        return HandPrefsField?.GetValue(hand) is CardSelectorPrefs prefs ? prefs : null;
    }

    public static List<NHandCardHolder> GetSelectableHandHolders(NPlayerHand hand)
    {
        var filter = HandSelectionFilterField?.GetValue(hand) as Func<CardModel, bool>;
        var isPeeking = hand.PeekButton is { } peek && IsValid(peek) && peek.IsPeeking;
        var result = new List<NHandCardHolder>();

        foreach (var holder in hand.ActiveHolders)
        {
            if (!IsValid(holder)) continue;
            var card = holder.CardModel;
            if (card is null) continue;
            if (!isPeeking && !holder.Visible) continue;
            if (filter is not null)
            {
                try
                {
                    if (!filter(card)) continue;
                }
                catch
                {
                    continue;
                }
            }

            result.Add(holder);
        }

        return result;
    }

    private static Dictionary<string, object?> BuildHandSelectOverlay(NPlayerHand hand, string detail)
    {
        var holders = GetSelectableHandHolders(hand);
        var opts = new List<Dictionary<string, object?>>();
        for (var i = 0; i < holders.Count; i++)
        {
            var card = holders[i].CardModel!;
            opts.Add(MakeOption(
                i,
                card.Id.ToString(),
                card.Title ?? card.Id.Entry,
                detail == "summary" ? string.Empty : GameHelpers.SafeCardDescription(card, PileType.Hand),
                "hand_card",
                null,
                true,
                new Dictionary<string, object?> { ["upgraded"] = card.IsUpgraded }));
        }

        var minSelect = 1;
        var maxSelect = Math.Max(1, opts.Count);
        var prompt = string.Empty;
        var canCancel = false;
        if (GetHandSelectionPrefs(hand) is { } prefs)
        {
            minSelect = prefs.MinSelect;
            maxSelect = prefs.MaxSelect;
            prompt = GameHelpers.SafeLoc(prefs.Prompt, string.Empty);
            canCancel = prefs.Cancelable;
        }

        var selectedCount = (HandSelectedCardsField?.GetValue(hand) as ICollection<CardModel>)?.Count ?? 0;
        var confirmBtn = HandSelectConfirmButtonField?.GetValue(hand) as NConfirmButton;

        var effectivePrompt = selectedCount > 0
            ? (string.IsNullOrWhiteSpace(prompt)
                ? $"Selected {selectedCount} card(s)."
                : $"{prompt} (selected: {selectedCount})")
            : prompt;

        // NPlayerHand removes selected cards from ActiveHolders, so remaining options are unselected.
        // Return selected_indices: [] to avoid pointing at unselected or out-of-bounds options, and report selected_count separately.
        var overlay = MakeOverlay(
            "hand_select",
            "Select Card(s) from Hand",
            effectivePrompt,
            minSelect: minSelect,
            maxSelect: maxSelect,
            canSkip: canCancel || minSelect == 0,
            canProceed: IsValid(confirmBtn) && confirmBtn.IsEnabled,
            options: opts,
            selectedIndices: [],
            requireConfirmation: true, // NPlayerHand NEVER auto-completes; confirm button is always required
            canCancel: canCancel);
        overlay["selected_count"] = selectedCount;
        return overlay;
    }

    private static Dictionary<string, object?> BuildOverlayFromStackScreen(IOverlayScreen screen, string detail)
    {
        var includeDesc = detail != "summary";

        switch (screen)
        {
            case NRewardsScreen rewardsScreen:
            {
                var buttons = GameHelpers.FindAll<NRewardButton>(rewardsScreen)
                    .Where(b => b.IsVisibleInTree() && b.IsEnabled)
                    .ToList();
                var opts = new List<Dictionary<string, object?>>();
                for (var i = 0; i < buttons.Count; i++)
                {
                    var reward = buttons[i].Reward;
                    var desc = reward is not null ? GameHelpers.SafeLoc(reward.Description, reward.GetType().Name) : "Reward";
                    var kind = reward switch
                    {
                        GoldReward => "gold_reward",
                        CardReward => "card_reward",
                        RelicReward => "relic_reward",
                        PotionReward => "potion_reward",
                        _ => "reward"
                    };
                    opts.Add(MakeOption(i, $"reward_{i}", desc, string.Empty, kind, null, true));
                }

                var proceedBtn = GameHelpers.FindFirst<NProceedButton>(rewardsScreen);
                return MakeOverlay(
                    "rewards",
                    "Rewards",
                    "Claim rewards or proceed.",
                    0, 1,
                    canSkip: false,
                    canProceed: IsValid(proceedBtn) && proceedBtn.IsEnabled,
                    options: opts);
            }

            case NCardRewardSelectionScreen cardRewardScreen:
            {
                var cardRow = CardRewardCardRowField?.GetValue(cardRewardScreen) as Node;
                var holders = (IsValid(cardRow)
                        ? GameHelpers.FindAll<NCardHolder>(cardRow)
                        : GameHelpers.FindAll<NCardHolder>(cardRewardScreen))
                    .Where(h => h.CardModel is not null && h.IsVisibleInTree())
                    .ToList();

                var opts = new List<Dictionary<string, object?>>();
                for (var i = 0; i < holders.Count; i++)
                {
                    var card = holders[i].CardModel!;
                    opts.Add(MakeOption(
                        i,
                        card.Id.ToString(),
                        card.Title ?? card.Id.Entry,
                        includeDesc ? GameHelpers.SafeCardDescription(card, PileType.None) : string.Empty,
                        "card_reward",
                        null,
                        true,
                        new Dictionary<string, object?>
                        {
                            ["card_type"] = GameHelpers.ToSnakeCase(card.Type.ToString()),
                            ["rarity"] = GameHelpers.ToSnakeCase(card.Rarity.ToString()),
                            ["cost"] = SafeCardCost(card),
                            ["upgraded"] = card.IsUpgraded
                        }));
                }

                var extraOptions = CardRewardExtraOptionsField?.GetValue(cardRewardScreen) as IReadOnlyList<CardRewardAlternative>;
                var altContainer = CardRewardAltContainerField?.GetValue(cardRewardScreen) as Node;
                var altButtons = (IsValid(altContainer)
                        ? altContainer.GetChildren().OfType<NCardRewardAlternativeButton>()
                        : GameHelpers.FindAll<NCardRewardAlternativeButton>(cardRewardScreen))
                    .Where(b => IsValid(b) && b.IsVisibleInTree())
                    .ToList();

                var alternatives = new List<Dictionary<string, object?>>();
                for (var a = 0; a < altButtons.Count; a++)
                {
                    var btn = altButtons[a];
                    var altModel = (extraOptions is not null && a < extraOptions.Count) ? extraOptions[a] : null;
                    var rawOptionId = altModel?.OptionId ?? (AltButtonOptionNameField?.GetValue(btn) as string) ?? $"ALT_{a}";
                    var altId = rawOptionId.StartsWith("ALT_", StringComparison.OrdinalIgnoreCase)
                        ? rawOptionId.ToUpperInvariant()
                        : "ALT_" + rawOptionId.ToUpperInvariant();
                    var altLabel = altModel is not null
                        ? GameHelpers.SafeLoc(altModel.Title, rawOptionId)
                        : (ExtractNodeText(btn) ?? rawOptionId);
                    var optIdx = opts.Count;
                    var enabled = btn.IsEnabled;

                    alternatives.Add(new Dictionary<string, object?>
                    {
                        ["index"] = a,
                        ["option_index"] = optIdx,
                        ["id"] = altId,
                        ["label"] = altLabel,
                        ["description"] = $"Card reward alternative: {altLabel}",
                        ["enabled"] = enabled
                    });

                    opts.Add(MakeOption(
                        optIdx,
                        altId,
                        altLabel,
                        $"Card reward alternative: {altLabel}",
                        "card_reward_alternative",
                        null,
                        enabled,
                        new Dictionary<string, object?>
                        {
                            ["alt_index"] = a,
                            ["option_id"] = rawOptionId
                        }));
                }

                var hasSkip = altButtons.Any(b => b.IsEnabled);
                return MakeOverlay(
                    "card_reward",
                    "Choose a Card",
                    "Select 1 card or choose an alternative.",
                    1, 1,
                    canSkip: hasSkip,
                    canProceed: false,
                    options: opts,
                    alternatives: alternatives);
            }

            case NChooseACardSelectionScreen chooseCardScreen:
            {
                var holders = GameHelpers.FindAll<NCardHolder>(chooseCardScreen)
                    .Where(h => h.CardModel is not null && h.IsVisibleInTree())
                    .ToList();
                var opts = new List<Dictionary<string, object?>>();
                for (var i = 0; i < holders.Count; i++)
                {
                    var card = holders[i].CardModel!;
                    opts.Add(MakeOption(
                        i,
                        card.Id.ToString(),
                        card.Title ?? card.Id.Entry,
                        includeDesc ? GameHelpers.SafeCardDescription(card, PileType.None) : string.Empty,
                        "card_choice",
                        null,
                        true));
                }

                var canSkipField = ChooseACardCanSkipField?.GetValue(chooseCardScreen) is bool csb && csb;
                var skipBtn = ChooseACardSkipButtonField?.GetValue(chooseCardScreen) as NChoiceSelectionSkipButton
                    ?? GameHelpers.FindFirst<NChoiceSelectionSkipButton>(chooseCardScreen);
                return MakeOverlay(
                    "card_select",
                    "Choose a Card",
                    string.Empty,
                    1, 1,
                    canSkip: canSkipField || (IsValid(skipBtn) && skipBtn.IsEnabled),
                    canProceed: false,
                    options: opts);
            }

            case NCardGridSelectionScreen gridScreen:
                return BuildGridSelectionOverlay(gridScreen, includeDesc);

            // NOTE: Always match by C# type — vanilla STS2 sets NChooseARelicSelection.Name = "NChooseACardSelectionScreen"!
            case NChooseARelicSelection relicScreen:
            {
                var holders = GameHelpers.FindAll<NRelicBasicHolder>(relicScreen)
                    .Where(h => h.IsVisibleInTree())
                    .ToList();
                var opts = new List<Dictionary<string, object?>>();
                for (var i = 0; i < holders.Count; i++)
                {
                    var model = holders[i].Relic?.Model;
                    opts.Add(MakeOption(
                        i,
                        model?.Id.ToString() ?? $"relic_{i}",
                        model is not null ? GameHelpers.SafeLoc(model.Title, model.Id.Entry) : $"Relic {i}",
                        includeDesc && model is not null ? SafeRelicDesc(model) : string.Empty,
                        "relic_choice",
                        null,
                        true));
                }

                var skipBtn = GameHelpers.FindFirst<NChoiceSelectionSkipButton>(relicScreen);
                return MakeOverlay("overlay", "Choose a Relic", string.Empty, 1, 1, IsValid(skipBtn) && skipBtn.IsEnabled, false, opts);
            }

            case NChooseABundleSelectionScreen bundleScreen:
            {
                var bundles = GameHelpers.FindAll<NCardBundle>(bundleScreen)
                    .Where(b => b.IsVisibleInTree())
                    .ToList();
                var opts = new List<Dictionary<string, object?>>();
                for (var i = 0; i < bundles.Count; i++)
                {
                    opts.Add(MakeOption(i, $"bundle_{i}", $"Card Bundle {i + 1}", string.Empty, "card_bundle", null, true));
                }

                var confirmBtn = GameHelpers.FindFirst<NConfirmButton>(bundleScreen);
                return MakeOverlay("overlay", "Choose a Card Bundle", string.Empty, 1, 1, false, IsValid(confirmBtn) && confirmBtn.IsEnabled, opts);
            }

            case NGameOverScreen gameOverScreen:
            {
                var isVictory = IsGameOverScreenVictory(gameOverScreen);
                return MakeOverlay(
                    isVictory ? "victory" : "game_over",
                    isVictory ? "Victory" : "Run Ended",
                    "Proceed to return to main menu.",
                    0, 0,
                    canSkip: false,
                    canProceed: true,
                    options: []);
            }

            default:
            {
                var node = screen as Node;
                var opts = new List<Dictionary<string, object?>>();
                if (IsValid(node))
                {
                    var btns = GameHelpers.FindAll<NClickableControl>(node)
                        .Where(b => b.IsVisibleInTree() && b.IsEnabled)
                        .Take(20)
                        .ToList();
                    for (var i = 0; i < btns.Count; i++)
                    {
                        opts.Add(MakeOption(i, btns[i].Name.ToString(), ExtractNodeText(btns[i]) ?? btns[i].Name.ToString(),
                            string.Empty, "overlay_button", null, true));
                    }
                }

                return MakeOverlay("overlay", screen.GetType().Name, string.Empty, 0, 1, false, false, opts);
            }
        }
    }

    private static Dictionary<string, object?> BuildGridSelectionOverlay(NCardGridSelectionScreen gridScreen, bool includeDesc)
    {
        var holders = GetDisplayedGridHolders(gridScreen);

        // Reflect private _prefs & _selectedCards from the concrete subclass (all 5 subclasses define them!)
        var screenType = gridScreen.GetType();
        var minSelect = 1;
        var maxSelect = Math.Max(1, holders.Count);
        var prompt = string.Empty;
        var requireConfirmation = true;
        var canCancel = false;

        var prefsField = screenType.GetField("_prefs", PrivateInstance);
        if (prefsField?.GetValue(gridScreen) is CardSelectorPrefs prefs)
        {
            minSelect = prefs.MinSelect;
            maxSelect = prefs.MaxSelect;
            prompt = GameHelpers.SafeLoc(prefs.Prompt, string.Empty);
            requireConfirmation = prefs.RequireManualConfirmation;
            canCancel = prefs.Cancelable;
        }

        var selectedSet = screenType.GetField("_selectedCards", PrivateInstance)?.GetValue(gridScreen) as IEnumerable<CardModel>;
        var selectedLookup = selectedSet is not null ? new HashSet<CardModel>(selectedSet) : null;
        var selectedIndices = new List<int>();

        var opts = new List<Dictionary<string, object?>>(holders.Count);
        for (var i = 0; i < holders.Count; i++)
        {
            var card = holders[i].CardModel!;
            var isSelected = selectedLookup is not null && selectedLookup.Contains(card);
            if (isSelected) selectedIndices.Add(i);

            opts.Add(MakeOption(
                i,
                card.Id.ToString(),
                card.Title ?? card.Id.Entry,
                includeDesc ? GameHelpers.SafeCardDescription(card, PileType.Deck) : string.Empty,
                "deck_card",
                null,
                true,
                new Dictionary<string, object?>
                {
                    ["upgraded"] = card.IsUpgraded,
                    ["selected"] = isSelected
                }));
        }

        var hasEnabledConfirm = GameHelpers.FindAll<NConfirmButton>(gridScreen)
            .Any(b => b.IsVisibleInTree() && b.IsEnabled);
        var hasCloseBtn = GameHelpers.FindAll<NBackButton>(gridScreen)
            .Any(b => b.IsVisibleInTree() && b.IsEnabled);

        return MakeOverlay(
            "card_select",
            screenType.Name,
            prompt,
            minSelect: minSelect,
            maxSelect: maxSelect,
            canSkip: canCancel || hasCloseBtn || minSelect == 0,
            canProceed: hasEnabledConfirm,
            options: opts,
            selectedIndices: selectedIndices,
            requireConfirmation: requireConfirmation,
            canCancel: canCancel || hasCloseBtn);
    }

    public static CardSelectorPrefs? GetGridSelectionPrefs(NCardGridSelectionScreen gridScreen)
    {
        var prefsField = gridScreen.GetType().GetField("_prefs", PrivateInstance);
        return prefsField?.GetValue(gridScreen) is CardSelectorPrefs prefs ? prefs : null;
    }

    public static int GetGridSelectedCount(NCardGridSelectionScreen gridScreen)
    {
        var selected = gridScreen.GetType().GetField("_selectedCards", PrivateInstance)?.GetValue(gridScreen)
            as IEnumerable<CardModel>;
        return selected?.Count() ?? 0;
    }

    private static bool IsGameOverScreenVictory(NGameOverScreen gameOverScreen)
    {
        try
        {
            if (GameOverHistoryField?.GetValue(gameOverScreen) is RunHistory screenHistory)
            {
                return screenHistory.Win;
            }
        }
        catch { }

        try
        {
            if (RunManager.Instance.History is { } runHistory)
            {
                return runHistory.Win;
            }
        }
        catch { }

        try
        {
            var rs = RunManager.Instance.DebugOnlyGetState();
            if (rs?.CurrentRoom?.IsVictoryRoom == true)
            {
                return true;
            }

            return rs is not null && !rs.IsGameOver;
        }
        catch
        {
            return false;
        }
    }

    public static List<NGridCardHolder> GetDisplayedGridHolders(NCardGridSelectionScreen gridScreen)
    {
        if (GridScreenGridField?.GetValue(gridScreen) is NCardGrid grid && GodotObject.IsInstanceValid(grid))
        {
            var displayed = grid.CurrentlyDisplayedCardHolders
                .Where(h => h is not null && GodotObject.IsInstanceValid(h) && h.CardModel is not null)
                .ToList();
            if (displayed.Count > 0) return displayed;
        }

        return GameHelpers.FindAll<NGridCardHolder>(gridScreen)
            .Where(h => h.CardModel is not null && h.IsVisibleInTree())
            .ToList();
    }

    private static Dictionary<string, object?>? BuildEventRoomOverlay(string detail)
    {
        var nrun = NRun.Instance;
        var eventRoom = IsValid(nrun) ? nrun.EventRoom : null;
        if (!IsValid(eventRoom)) return null;

        var includeDesc = detail != "summary";
        var optionButtons = GameHelpers.FindAll<NEventOptionButton>(eventRoom)
            .Where(b => b.IsVisibleInTree())
            .ToList();

        var opts = new List<Dictionary<string, object?>>();
        var canProceed = false;
        var overlayType = "event";

        if (optionButtons.Count > 0)
        {
            for (var i = 0; i < optionButtons.Count; i++)
            {
                var opt = optionButtons[i].Option;
                var title = opt is not null ? GameHelpers.SafeLoc(opt.Title, opt.TextKey ?? $"Option {i}") : $"Option {i}";
                var desc = includeDesc && opt is not null ? GameHelpers.SafeLoc(opt.Description, string.Empty) : string.Empty;
                var enabled = optionButtons[i].IsEnabled && !(opt?.IsLocked ?? false);
                var isProceed = opt?.IsProceed ?? false;
                if (isProceed && enabled) canProceed = true;

                opts.Add(MakeOption(
                    i,
                    opt?.TextKey ?? $"event_option_{i}",
                    title,
                    desc,
                    isProceed ? "event_proceed" : "event_option",
                    null,
                    enabled,
                    new Dictionary<string, object?> { ["is_proceed"] = isProceed }));
            }
        }
        else
        {
            var ancientLayout = GameHelpers.FindFirst<NAncientEventLayout>(eventRoom);
            var dialogueHitbox = IsValid(ancientLayout) ? ancientLayout.GetNodeOrNull<NButton>("%DialogueHitbox") : null;
            if (IsValid(dialogueHitbox) && dialogueHitbox.IsVisibleInTree())
            {
                overlayType = "dialogue";
                canProceed = true;
                opts.Add(MakeOption(0, "dialogue_advance", "Advance Dialogue", "Click to continue ancient dialogue.", "dialogue", null, true));
            }

            var proceedBtn = GameHelpers.FindFirst<NProceedButton>(eventRoom);
            if (IsValid(proceedBtn) && proceedBtn.IsEnabled && proceedBtn.IsVisibleInTree())
            {
                canProceed = true;
            }
        }

        var eventTitle = "Event";
        try
        {
            var rs = RunManager.Instance.DebugOnlyGetState();
            if (rs?.CurrentRoom is EventRoom er && er.CanonicalEvent is not null)
            {
                eventTitle = GameHelpers.SafeLoc(er.CanonicalEvent.Title, er.CanonicalEvent.Id.Entry);
            }
        }
        catch { }

        return MakeOverlay(overlayType, eventTitle, string.Empty, 1, 1, false, canProceed, opts);
    }

    private static Dictionary<string, object?>? BuildRestSiteOverlay(string detail)
    {
        var nrun = NRun.Instance;
        var room = IsValid(nrun) ? nrun.RestSiteRoom : null;
        if (!IsValid(room)) return null;

        var includeDesc = detail != "summary";
        var buttons = GameHelpers.FindAll<NRestSiteButton>(room)
            .Where(b => b.IsVisibleInTree())
            .ToList();
        var opts = new List<Dictionary<string, object?>>();

        for (var i = 0; i < buttons.Count; i++)
        {
            var opt = buttons[i].Option;
            var id = opt?.OptionId ?? $"rest_{i}";
            var label = opt is not null ? GameHelpers.SafeLoc(opt.Title, id) : id;
            var desc = includeDesc && opt is not null ? GameHelpers.SafeLoc(opt.Description, string.Empty) : string.Empty;
            var enabled = buttons[i].IsEnabled && (opt?.IsEnabled ?? true);
            opts.Add(MakeOption(i, id, label, desc, "rest_option", null, enabled));
        }

        var canProceed = IsValid(room.ProceedButton) && room.ProceedButton.IsEnabled && room.ProceedButton.IsVisibleInTree();
        return MakeOverlay("rest_site", "Rest Site", "Choose a rest site option or proceed.", 0, 1, false, canProceed, opts);
    }

    private static Dictionary<string, object?>? BuildShopOverlay(string detail)
    {
        var nrun = NRun.Instance;
        var room = IsValid(nrun) ? nrun.MerchantRoom : null;
        if (!IsValid(room)) return null;

        var includeDesc = detail != "summary";
        var opts = new List<Dictionary<string, object?>>();
        var inventoryValid = IsValid(room.Inventory);

        if (inventoryValid)
        {
            var slots = room.Inventory!.GetAllSlots().Where(s => IsValid(s) && s.Entry is { IsStocked: true }).ToList();
            for (var i = 0; i < slots.Count; i++)
            {
                var entry = slots[i].Entry!;
                string id;
                string label;
                string desc = string.Empty;
                string kind;
                var meta = new Dictionary<string, object?> { ["inventory_open"] = room.Inventory.IsOpen };

                switch (entry)
                {
                    case MerchantCardEntry cardEntry when cardEntry.CreationResult?.Card is { } card:
                        id = card.Id.ToString();
                        label = card.Title ?? card.Id.Entry;
                        desc = includeDesc ? GameHelpers.SafeCardDescription(card, PileType.None) : string.Empty;
                        kind = "shop_card";
                        meta["is_on_sale"] = cardEntry.IsOnSale;
                        break;
                    case MerchantRelicEntry relicEntry when relicEntry.Model is { } relic:
                        id = relic.Id.ToString();
                        label = GameHelpers.SafeLoc(relic.Title, relic.Id.Entry);
                        desc = includeDesc ? SafeRelicDesc(relic) : string.Empty;
                        kind = "shop_relic";
                        break;
                    case MerchantPotionEntry potionEntry when potionEntry.Model is { } potion:
                        id = potion.Id.ToString();
                        label = GameHelpers.SafeLoc(potion.Title, potion.Id.Entry);
                        desc = includeDesc ? SafePotionDesc(potion) : string.Empty;
                        kind = "shop_potion";
                        break;
                    case MerchantCardRemovalEntry:
                        id = "CARD_REMOVAL";
                        label = "Card Removal Service";
                        desc = "Remove a card from your deck.";
                        kind = "shop_card_removal";
                        break;
                    default:
                        id = $"shop_slot_{i}";
                        label = entry.GetType().Name;
                        kind = "shop_item";
                        break;
                }

                var enabled = entry.IsStocked && entry.EnoughGold;
                if (entry is MerchantCardRemovalEntry rem && rem.Used) enabled = false;

                opts.Add(MakeOption(i, id, label, desc, kind, entry.Cost, enabled, meta));
            }
        }

        var canProceed = (IsValid(room.ProceedButton) && room.ProceedButton.IsEnabled) ||
                         (inventoryValid && room.Inventory!.IsOpen);
        return MakeOverlay("shop", "Merchant", "Purchase items or proceed to leave.", 0, 1, false, canProceed, opts);
    }

    private static Dictionary<string, object?>? BuildTreasureOverlay()
    {
        var nrun = NRun.Instance;
        var room = IsValid(nrun) ? nrun.TreasureRoom : null;
        if (!IsValid(room)) return null;

        var opts = new List<Dictionary<string, object?>>();
        var hasOpened = TreasureHasOpenedField?.GetValue(room) is bool ho && ho;
        var isCollectionOpen = IsTreasureRelicCollectionOpen(room);
        var syncRelics = RunManager.Instance.TreasureRoomRelicSynchronizer?.CurrentRelics;
        var relicHolders = isCollectionOpen ? GetActiveTreasureRelicHolders(room) : [];
        var hasRelics = isCollectionOpen && relicHolders.Count > 0 && syncRelics is { Count: > 0 };

        if (hasRelics)
        {
            for (var i = 0; i < relicHolders.Count; i++)
            {
                var model = relicHolders[i].Relic?.Model;
                opts.Add(MakeOption(
                    i,
                    model?.Id.ToString() ?? $"treasure_relic_{i}",
                    model is not null ? GameHelpers.SafeLoc(model.Title, model.Id.Entry) : $"Treasure Relic {i}",
                    model is not null ? SafeRelicDesc(model) : string.Empty,
                    "treasure_relic",
                    null,
                    true));
            }
        }
        else if (!hasOpened && !isCollectionOpen)
        {
            var chest = GetTreasureChestButton(room);
            if (IsValid(chest) && chest.IsVisibleInTree() && chest.IsEnabled)
            {
                opts.Add(MakeOption(0, "open_chest", "Open Chest", "Open the treasure chest.", "treasure_chest", null, true));
            }
        }

        var isMultiplayer = (RunManager.Instance.DebugOnlyGetState()?.Players?.Count ?? 1) > 1;
        var canProceed = IsValid(room.ProceedButton) && room.ProceedButton.IsEnabled && room.ProceedButton.IsVisibleInTree();
        var canSkip = hasRelics && (isMultiplayer || (canProceed && room.ProceedButton.IsSkip));
        return MakeOverlay("treasure", "Treasure Room", string.Empty, 0, 1, canSkip, canProceed, opts);
    }

    public static bool IsTreasureRelicCollectionOpen(NTreasureRoom room)
    {
        return IsValid(room) && TreasureIsRelicCollectionOpenField?.GetValue(room) is bool open && open;
    }

    public static bool IsTreasureRelicCollectionReady(NTreasureRoom room)
    {
        if (!IsTreasureRelicCollectionOpen(room)) return false;
        var syncRelics = RunManager.Instance.TreasureRoomRelicSynchronizer?.CurrentRelics;
        if (syncRelics is not { Count: > 0 }) return false;
        return GetActiveTreasureRelicHolders(room).Count > 0;
    }

    public static NClickableControl? GetTreasureChestButton(NTreasureRoom room)
    {
        if (TreasureChestButtonField?.GetValue(room) is NClickableControl fieldBtn && GodotObject.IsInstanceValid(fieldBtn))
        {
            return fieldBtn;
        }

        return room.GetNodeOrNull<NClickableControl>("%Chest")
            ?? room.GetNodeOrNull<NClickableControl>("Chest");
    }

    public static List<NTreasureRoomRelicHolder> GetActiveTreasureRelicHolders(NTreasureRoom room)
    {
        var list = new List<NTreasureRoomRelicHolder>();
        if (TreasureRelicCollectionField?.GetValue(room) is NTreasureRoomRelicCollection coll &&
            GodotObject.IsInstanceValid(coll) && coll.IsVisibleInTree())
        {
            if (TreasureRelicHoldersInUseField?.GetValue(coll) is List<NTreasureRoomRelicHolder> inUse)
            {
                foreach (var h in inUse)
                {
                    if (h is not null && GodotObject.IsInstanceValid(h) && h.IsVisibleInTree() && h.IsEnabled && !list.Contains(h))
                    {
                        list.Add(h);
                    }
                }
            }

            if (list.Count == 0 && coll.SingleplayerRelicHolder is { } sp &&
                GodotObject.IsInstanceValid(sp) && sp.IsVisibleInTree() && sp.IsEnabled)
            {
                list.Add(sp);
            }
        }

        if (list.Count == 0)
        {
            list.AddRange(GameHelpers.FindAll<NTreasureRoomRelicHolder>(room)
                .Where(h => h.IsVisibleInTree() && h.IsEnabled));
        }

        return list;
    }

    // -----------------------------------------------------------------------
    // Legal Actions generator
    // -----------------------------------------------------------------------

    private static List<Dictionary<string, object?>> BuildLegalActions(
        string screen,
        bool isIdle,
        bool inRun,
        RunState? rs,
        Player? me,
        CombatState? cs,
        Dictionary<string, object?>? mapDict,
        Dictionary<string, object?>? overlayDict)
    {
        var actions = new List<Dictionary<string, object?>>();
        if (screen == "booting") return actions;

        if (screen == "coop_lobby")
        {
            if (!isIdle)
            {
                actions.Add(MakeLegalAction("wait_idle", "Wait for Co-op run startup to settle", new Dictionary<string, object?>()));
            }

            return actions;
        }

        if (screen is "main_menu" or "character_select")
        {
            actions.Add(MakeLegalAction("start_run", "Start a new seeded run", new Dictionary<string, object?>
            {
                ["character_id"] = "<character_id>"
            }));
            try
            {
                if (SaveManager.Instance.HasRunSave)
                {
                    actions.Add(MakeLegalAction("continue_run", "Continue saved run", new Dictionary<string, object?>()));
                }
            }
            catch { }

            return actions;
        }

        if (overlayDict is not null)
        {
            var overlayType = overlayDict["type"]?.ToString() ?? "overlay";
            var isCardSelect = overlayType is "card_reward" or "card_select" or "hand_select";

            if (overlayDict.TryGetValue("options", out var optsObj) && optsObj is List<Dictionary<string, object?>> opts)
            {
                foreach (var opt in opts)
                {
                    if (opt.TryGetValue("enabled", out var en) && en is bool b && !b) continue;
                    var idx = opt["index"];
                    var label = opt["label"]?.ToString() ?? $"Option {idx}";
                    var kind = opt["kind"]?.ToString() ?? string.Empty;

                    if (isCardSelect && kind != "card_reward_alternative")
                    {
                        actions.Add(MakeLegalAction("choose_cards", $"Select {label}", new Dictionary<string, object?>
                        {
                            ["indices"] = new[] { idx }
                        }));
                    }
                    else
                    {
                        actions.Add(MakeLegalAction("choose_option", $"Choose {label}", new Dictionary<string, object?>
                        {
                            ["index"] = idx
                        }));
                    }
                }
            }

            if (overlayDict.TryGetValue("can_skip", out var skipObj) && skipObj is bool canSkip && canSkip)
            {
                actions.Add(MakeLegalAction("skip", "Skip", new Dictionary<string, object?>()));
            }

            if (overlayDict.TryGetValue("can_proceed", out var procObj) && procObj is bool canProceed && canProceed)
            {
                actions.Add(MakeLegalAction("proceed", "Proceed", new Dictionary<string, object?>()));
            }

            return actions;
        }

        if (screen == "map" && mapDict is not null)
        {
            var travelEnabled = IsMapTravelEnabled();
            if (travelEnabled &&
                mapDict.TryGetValue("available_nodes", out var nodesObj) &&
                nodesObj is List<Dictionary<string, object?>> nodes)
            {
                foreach (var node in nodes)
                {
                    actions.Add(MakeLegalAction(
                        "map_move",
                        $"Travel to {node["label"]}",
                        new Dictionary<string, object?>
                        {
                            ["index"] = node["index"],
                            ["col"] = node["col"],
                            ["row"] = node["row"]
                        }));
                }
            }

            if (rs is not null && rs.Players.Count > 1 && me is not null)
            {
                try
                {
                    if (RunManager.Instance.MapSelectionSynchronizer?.GetVote(me).HasValue == true)
                    {
                        actions.Add(MakeLegalAction(
                            "map_move",
                            "Cancel Map Vote",
                            new Dictionary<string, object?> { ["cancel_vote"] = true }));
                    }
                }
                catch { }
            }

            var mapScreen = NMapScreen.Instance;
            if (IsValid(mapScreen) && mapScreen.IsOpen)
            {
                actions.Add(MakeLegalAction("close_map", "Close Map", new Dictionary<string, object?>()));
            }

            return actions;
        }

        if (screen == "combat" && cs is not null && me is not null)
        {
            var cm = CombatManager.Instance;
            var pcs = me.PlayerCombatState;
            var isReadyToEndTurn = false;
            try { isReadyToEndTurn = cm.IsPlayerReadyToEndTurn(me); } catch { }

            if (isReadyToEndTurn &&
                cs.CurrentSide == CombatSide.Player &&
                !cm.EndingPlayerTurnPhaseOne &&
                !cm.EndingPlayerTurnPhaseTwo &&
                !cm.AllPlayersReadyToEndTurn())
            {
                actions.Add(MakeLegalAction("undo_end_turn", "Undo End Turn", new Dictionary<string, object?>()));
            }

            var canAct = cs.CurrentSide == CombatSide.Player &&
                         pcs?.Phase == PlayerTurnPhase.Play &&
                         !cm.PlayerActionsDisabled &&
                         !isReadyToEndTurn;

            if (canAct && pcs is not null)
            {
                for (var i = 0; i < pcs.Hand.Cards.Count; i++)
                {
                    var card = pcs.Hand.Cards[i];
                    if (!card.CanPlay(out _, out _)) continue;
                    var cardName = card.Title ?? card.Id.Entry;

                    if (card.TargetType == TargetType.AnyEnemy)
                    {
                        for (var ei = 0; ei < cs.Enemies.Count; ei++)
                        {
                            var enemy = cs.Enemies[ei];
                            if (!enemy.IsHittable) continue;
                            if (!card.IsValidTarget(enemy)) continue;
                            actions.Add(MakeLegalAction(
                                "play_card",
                                $"Play {cardName} -> {enemy.Name}",
                                new Dictionary<string, object?>
                                {
                                    ["card_index"] = i,
                                    ["target_index"] = ei
                                }));
                        }
                    }
                    else
                    {
                        actions.Add(MakeLegalAction(
                            "play_card",
                            $"Play {cardName}",
                            new Dictionary<string, object?>
                            {
                                ["card_index"] = i
                            }));
                    }
                }

                for (var slot = 0; slot < me.PotionSlots.Count; slot++)
                {
                    var p = me.PotionSlots[slot];
                    if (p is null || !CanUsePotion(p, me, true, pcs)) continue;
                    var pName = GameHelpers.SafeLoc(p.Title, p.Id.Entry);

                    if (p.TargetType == TargetType.AnyEnemy)
                    {
                        for (var ei = 0; ei < cs.Enemies.Count; ei++)
                        {
                            var enemy = cs.Enemies[ei];
                            if (!enemy.IsHittable) continue;
                            actions.Add(MakeLegalAction(
                                "use_potion",
                                $"Use {pName} -> {enemy.Name}",
                                new Dictionary<string, object?>
                                {
                                    ["slot"] = slot,
                                    ["target_index"] = ei
                                }));
                        }
                    }
                    else
                    {
                        actions.Add(MakeLegalAction(
                            "use_potion",
                            $"Use {pName}",
                            new Dictionary<string, object?>
                            {
                                ["slot"] = slot
                            }));
                    }
                }

                actions.Add(MakeLegalAction("end_turn", "End Turn", new Dictionary<string, object?>()));
            }
        }

        var mapForOpen = NMapScreen.Instance;
        if (inRun && screen != "map" && !(screen == "combat" && cs is null) && IsValid(mapForOpen) && !mapForOpen.IsOpen)
        {
            actions.Add(MakeLegalAction("open_map", "Open Map", new Dictionary<string, object?>()));
        }

        if (!isIdle)
        {
            actions.Add(MakeLegalAction("wait_idle", "Wait for animations/actions to settle", new Dictionary<string, object?>()));
        }

        return actions;
    }

    // -----------------------------------------------------------------------
    // Helpers
    // -----------------------------------------------------------------------

    public static bool CanUsePotion(PotionModel p, Player me, bool inCombat, PlayerCombatState? pcs)
    {
        try
        {
            if (p.IsQueued || !me.CanUseOrRemovePotions || !p.PassesCustomUsabilityCheck) return false;
            if (p.Usage == PotionUsage.AnyTime) return true;
            if (p.Usage == PotionUsage.CombatOnly)
            {
                return inCombat && pcs?.Phase == PlayerTurnPhase.Play && !CombatManager.Instance.PlayerActionsDisabled;
            }

            return false;
        }
        catch
        {
            return false;
        }
    }

    private static string ComputeStateDigest(
        string screen,
        bool inRun,
        bool inCombat,
        RunState? rs,
        Player? me,
        CombatState? cs,
        Dictionary<string, object?>? overlay,
        Dictionary<string, object?>? coopLobby,
        int legalActionCount)
    {
        var sb = new StringBuilder(192);
        sb.Append(screen).Append('|').Append(inRun ? '1' : '0').Append('|').Append(inCombat ? '1' : '0');
        if (coopLobby is not null)
        {
            var readyCount = 0;
            var playerCount = 0;
            if (coopLobby.TryGetValue("players", out var lpObj) && lpObj is List<Dictionary<string, object?>> lps)
            {
                playerCount = lps.Count;
                foreach (var lp in lps)
                {
                    if (lp.TryGetValue("is_ready", out var rObj) && rObj is bool rb && rb) readyCount++;
                }
            }

            var beginning = coopLobby.TryGetValue("is_beginning_run", out var bObj) && bObj is bool bb && bb;
            sb.Append("|cl=").Append(playerCount).Append('/').Append(readyCount).Append('/').Append(beginning ? '1' : '0');
        }

        if (rs is not null && me is not null)
        {
            sb.Append("|f=").Append(rs.TotalFloor)
              .Append("|hp=").Append(me.Creature.CurrentHp).Append('/').Append(me.Creature.MaxHp)
              .Append("|g=").Append(me.Gold)
              .Append("|d=").Append(me.Deck.Cards.Count)
              .Append("|r=").Append(me.Relics.Count)
              .Append("|p=").Append(me.Potions.Count());

            if (rs.Players is { Count: > 1 })
            {
                var mv = 0;
                var et = 0;
                for (var pi = 0; pi < rs.Players.Count; pi++)
                {
                    var pl = rs.Players[pi];
                    try
                    {
                        if (RunManager.Instance.MapSelectionSynchronizer?.GetVote(pl).HasValue == true) mv++;
                    }
                    catch { }

                    try
                    {
                        if (inCombat && CombatManager.Instance.IsPlayerReadyToEndTurn(pl)) et |= (1 << pi);
                    }
                    catch { }
                }

                sb.Append("|mp=").Append(mv).Append('/').Append(et);
            }
        }

        if (cs is not null && me?.PlayerCombatState is { } pcs)
        {
            sb.Append("|rnd=").Append(cs.RoundNumber)
              .Append("|side=").Append((int)cs.CurrentSide)
              .Append("|ph=").Append((int)pcs.Phase)
              .Append("|e=").Append(pcs.Energy)
              .Append("|b=").Append(me.Creature.Block)
              .Append("|h=").Append(pcs.Hand.Cards.Count)
              .Append("|o=").Append(pcs.OrbQueue?.Orbs.Count ?? 0);
            foreach (var enemy in cs.Enemies)
            {
                sb.Append("|en=").Append(enemy.CurrentHp).Append('/').Append(enemy.Block);
            }
        }

        if (overlay is not null)
        {
            sb.Append("|ov=").Append(overlay["type"]);
        }

        sb.Append("|la=").Append(legalActionCount);
        return sb.ToString();
    }

    private static Dictionary<string, object?> MakeOverlay(
        string type,
        string title,
        string prompt,
        int minSelect,
        int maxSelect,
        bool canSkip,
        bool canProceed,
        List<Dictionary<string, object?>> options,
        List<int>? selectedIndices = null,
        bool requireConfirmation = false,
        bool canCancel = false,
        List<Dictionary<string, object?>>? alternatives = null)
    {
        return new Dictionary<string, object?>
        {
            ["type"] = type,
            ["title"] = title,
            ["prompt"] = prompt,
            ["min_select"] = minSelect,
            ["max_select"] = maxSelect,
            ["selected_indices"] = selectedIndices ?? [],
            ["require_confirmation"] = requireConfirmation,
            ["can_cancel"] = canCancel,
            ["can_skip"] = canSkip,
            ["can_proceed"] = canProceed,
            ["options"] = options,
            ["alternatives"] = alternatives ?? []
        };
    }

    private static Dictionary<string, object?> MakeOption(
        int index,
        string id,
        string label,
        string description,
        string kind,
        int? cost,
        bool enabled,
        Dictionary<string, object?>? metadata = null)
    {
        return new Dictionary<string, object?>
        {
            ["index"] = index,
            ["id"] = id,
            ["label"] = label,
            ["description"] = description,
            ["kind"] = kind,
            ["cost"] = cost,
            ["enabled"] = enabled,
            ["metadata"] = metadata ?? new Dictionary<string, object?>()
        };
    }

    private static Dictionary<string, object?> MakeLegalAction(string action, string label, Dictionary<string, object?> parameters) =>
        new()
        {
            ["action"] = action,
            ["label"] = label,
            ["params"] = parameters
        };

    private static string NormalizeDetail(string? detail)
    {
        return (detail ?? "standard").Trim().ToLowerInvariant() switch
        {
            "summary" => "summary",
            "full" => "full",
            _ => "standard"
        };
    }

    private static bool SafeRunInProgress()
    {
        try { return RunManager.Instance.IsInProgress; } catch { return false; }
    }

    private static bool SafeCombatInProgress()
    {
        try { return CombatManager.Instance.IsInProgress; } catch { return false; }
    }

    private static bool SafeIsTreePaused()
    {
        try { return BridgeRuntimeNode.GetSceneTreeOnMainThread()?.Paused ?? false; } catch { return false; }
    }

    private static bool IsValid([NotNullWhen(true)] GodotObject? obj) =>
        obj is not null && GodotObject.IsInstanceValid(obj);

    private static string SafeNodePath(Node? node)
    {
        try
        {
            return IsValid(node)
                ? node.GetPath().ToString()
                : string.Empty;
        }
        catch
        {
            return string.Empty;
        }
    }

    private static string SafeRelicDesc(RelicModel r)
    {
        try { return GameHelpers.SafeLoc(r.DynamicDescription, string.Empty); }
        catch { return string.Empty; }
    }

    private static string SafePotionDesc(PotionModel p)
    {
        try { return GameHelpers.SafeLoc(p.DynamicDescription, string.Empty); }
        catch { return string.Empty; }
    }

    private static int SafeCardCost(CardModel card)
    {
        try { return card.EnergyCost.GetWithModifiers(CostModifiers.All); }
        catch { return -1; }
    }

    internal static string? ExtractNodeText(Node node)
    {
        if (!IsValid(node)) return null;
        if (node is Label l && !string.IsNullOrWhiteSpace(l.Text)) return GameHelpers.CleanBbCode(l.Text);
        if (node is RichTextLabel rtl && !string.IsNullOrWhiteSpace(rtl.Text)) return GameHelpers.CleanBbCode(rtl.Text);
        if (node is Button b && !string.IsNullOrWhiteSpace(b.Text)) return GameHelpers.CleanBbCode(b.Text);

        var childLabel = GameHelpers.FindFirst<Label>(node);
        if (IsValid(childLabel) && !string.IsNullOrWhiteSpace(childLabel.Text))
            return GameHelpers.CleanBbCode(childLabel.Text);

        var childRtl = GameHelpers.FindFirst<RichTextLabel>(node);
        if (IsValid(childRtl) && !string.IsNullOrWhiteSpace(childRtl.Text))
            return GameHelpers.CleanBbCode(childRtl.Text);

        if (node is NCardRewardAlternativeButton altBtn)
        {
            var optName = AltButtonOptionNameField?.GetValue(altBtn) as string;
            if (!string.IsNullOrWhiteSpace(optName)) return optName;
        }

        return null;
    }
}
