using System;
using System.Collections.Generic;
using System.Linq;
using System.Threading;
using System.Threading.Tasks;
using Godot;
using MegaCrit.Sts2.Core.Entities.Multiplayer;
using MegaCrit.Sts2.Core.Helpers;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Multiplayer;
using MegaCrit.Sts2.Core.Multiplayer.Connection;
using MegaCrit.Sts2.Core.Multiplayer.Game;
using MegaCrit.Sts2.Core.Multiplayer.Game.Lobby;
using MegaCrit.Sts2.Core.Nodes;
using MegaCrit.Sts2.Core.Runs;
using MegaCrit.Sts2.Core.Saves;
using MegaCrit.Sts2.Core.Unlocks;

namespace Sts2McpBridge;

/// <summary>
/// Thread-safe singleton managing local ENet Co-op StartRunLobby sessions (v0.4.0 / Protocol v1.3).
/// Pumps StartRunLobby.NetService.Update() every frame via BridgeRuntimeNode until RunManager
/// takes ownership of the NetService during NGame.StartNewMultiplayerRun.
/// </summary>
public sealed class CoopLobbyManager : IStartRunLobbyListener
{
    public static CoopLobbyManager Instance { get; } = new();

    private readonly object _lock = new();
    private LogBuffer? _logBuffer;
    private StateVersionTracker? _versionTracker;

    private StartRunLobby? _lobby;
    private long _lobbyGeneration;
    private string _role = "none";
    private ushort? _port;
    private string? _host;
    private ulong? _netId;
    private bool _shouldSave;
    private bool _isBeginningRun;
    private string? _lastError;
    private bool _tickErrorLogged;

    private CoopLobbyManager()
    {
    }

    public void Configure(LogBuffer? logBuffer, StateVersionTracker? versionTracker)
    {
        lock (_lock)
        {
            _logBuffer = logBuffer;
            _versionTracker = versionTracker;
        }
    }

    public bool IsActive
    {
        get
        {
            lock (_lock)
            {
                return _lobby is not null || _isBeginningRun;
            }
        }
    }

    public bool IsBeginningRun
    {
        get
        {
            lock (_lock)
            {
                return _isBeginningRun;
            }
        }
    }

    public int PlayerCount
    {
        get
        {
            StartRunLobby? lobby;
            lock (_lock)
            {
                lobby = _lobby;
            }

            if (lobby is null) return 0;
            try
            {
                return lobby.Players?.Count ?? 0;
            }
            catch
            {
                return 0;
            }
        }
    }

    /// <summary>
    /// Hosts a local ENet Co-op lobby on Godot's main thread.
    /// Defaults shouldSave=false so real player save slots are never overwritten.
    /// </summary>
    public Dictionary<string, object?> HostLobby(
        ushort port = 33771,
        int maxPlayers = 4,
        string? characterId = null,
        string? seed = null,
        int ascension = 0,
        bool shouldSave = false)
    {
        GameHelpers.EnsureGameStartupComplete();
        if (RunManager.Instance.IsInProgress)
        {
            throw BridgeException.IllegalAction(
                "A run is already in progress. Abandon the active run before hosting a Co-op lobby.");
        }

        var clampedMaxPlayers = Math.Clamp(maxPlayers, 2, 4);
        var clampedAscension = Math.Clamp(ascension, 0, 20);
        var resolvedCharacter = ResolveOptionalCharacter(characterId);

        // Cleanly disconnect any existing lobby before opening a new one
        DisconnectInternal(clearLastError: true);

        // Ensure per-frame SceneTree.ProcessFrame tick is attached to pump NetService.Update()
        BridgeRuntimeNode.EnsureAttachedOnMainThread();

        var netService = new NetHostGameService(PeerVersionInfo.LocalDefault());
        var startError = netService.StartENetHost(port, clampedMaxPlayers);
        if (startError.HasValue)
        {
            var errMsg = FormatNetError(startError.Value);
            lock (_lock)
            {
                _lastError = errMsg;
            }

            throw BridgeException.ActionFailed(
                $"Failed to start ENet Co-op host on port {port}: {errMsg}",
                new { port, max_players = clampedMaxPlayers, net_error = errMsg });
        }

        try
        {
            var lobby = new StartRunLobby(GameMode.Standard, netService, this, clampedMaxPlayers);
            var progress = SaveManager.Instance.Progress;
            var unlockState = new UnlockState(progress);
            lobby.AddLocalHostPlayer(unlockState, progress.MaxMultiplayerAscension);

            lock (_lock)
            {
                _lobbyGeneration++;
                _lobby = lobby;
                _role = "host";
                _port = port;
                _host = "0.0.0.0";
                _netId = netService.NetId;
                _shouldSave = shouldSave;
                _isBeginningRun = false;
                _lastError = null;
                _tickErrorLogged = false;
            }

            InitializeMultiplayerContainers(lobby);

            if (resolvedCharacter is not null)
            {
                lobby.SetLocalCharacter(resolvedCharacter);
            }

            if (!string.IsNullOrWhiteSpace(seed))
            {
                lobby.SetSeed(seed.Trim());
            }

            if (clampedAscension != lobby.Ascension)
            {
                lobby.SyncAscensionChange(clampedAscension);
            }

            _logBuffer?.Info(
                $"Hosted ENet Co-op lobby on port {port} (max_players={clampedMaxPlayers}, net_id={netService.NetId}, should_save={shouldSave}).",
                "CoopLobbyManager");
            _versionTracker?.Bump();

            return GetState();
        }
        catch
        {
            try
            {
                if (netService.IsConnected)
                {
                    netService.Disconnect(NetError.InternalError, now: true);
                }
            }
            catch { }

            DisconnectInternal(clearLastError: false);
            throw;
        }
    }

    /// <summary>
    /// Connects to a local/remote ENet Co-op host lobby via JoinFlow.
    /// Must be initiated on Godot's main thread (continuations resume on main thread via GodotSynchronizationContext).
    /// </summary>
    public async Task<Dictionary<string, object?>> JoinLobbyAsync(
        string host = "127.0.0.1",
        ushort port = 33771,
        ulong netId = 1001,
        string? characterId = null,
        bool shouldSave = false,
        int timeoutMs = 15000,
        CancellationToken ct = default)
    {
        GameHelpers.EnsureGameStartupComplete();
        if (RunManager.Instance.IsInProgress)
        {
            throw BridgeException.IllegalAction(
                "A run is already in progress. Abandon the active run before joining a Co-op lobby.");
        }

        var normalizedHost = string.IsNullOrWhiteSpace(host) ? "127.0.0.1" : host.Trim();
        var resolvedCharacter = ResolveOptionalCharacter(characterId);
        var tree = BridgeRuntimeNode.GetSceneTreeOnMainThread()
            ?? throw BridgeException.NotReady("Godot SceneTree is not initialized yet.");

        DisconnectInternal(clearLastError: true);
        BridgeRuntimeNode.EnsureAttachedOnMainThread();

        var netService = new NetClientGameService(PeerVersionInfo.LocalDefault());
        var joinFlow = new JoinFlow(netService);
        var initializer = new ENetClientConnectionInitializer(netId, normalizedHost, port);

        using var timeoutCts = CancellationTokenSource.CreateLinkedTokenSource(ct);
        timeoutCts.CancelAfter(Math.Clamp(timeoutMs, 500, 60000));
        using var cancelReg = timeoutCts.Token.Register(() =>
        {
            try { joinFlow.CancelToken.Cancel(); } catch { }
        });

        JoinResult joinResult;
        try
        {
            // Intentionally omit ConfigureAwait(false) so continuations resume on Godot's main thread.
            joinResult = await joinFlow.Begin(initializer, tree);
        }
        catch (ClientConnectionFailedException cfex)
        {
            var errMsg = FormatNetError(cfex.info);
            lock (_lock) { _lastError = errMsg; }
            SafeDisconnectService(joinFlow.NetService, NetError.CancelledJoin);
            throw BridgeException.ActionFailed(
                $"Failed to join Co-op lobby at {normalizedHost}:{port}: {errMsg}",
                new { host = normalizedHost, port, net_id = netId, net_error = errMsg },
                null,
                cfex);
        }
        catch (OperationCanceledException oce)
        {
            SafeDisconnectService(joinFlow.NetService, NetError.CancelledJoin);
            if (!ct.IsCancellationRequested)
            {
                var errMsg = $"Timed out joining Co-op lobby at {normalizedHost}:{port} after {timeoutMs}ms.";
                lock (_lock) { _lastError = errMsg; }
                throw BridgeException.Timeout(errMsg, new { host = normalizedHost, port, net_id = netId });
            }

            throw new OperationCanceledException("Co-op lobby join cancelled.", oce, ct);
        }
        catch (Exception ex)
        {
            var errMsg = $"{ex.GetType().Name}: {ex.Message}";
            lock (_lock) { _lastError = errMsg; }
            SafeDisconnectService(joinFlow.NetService, NetError.InternalError);
            throw BridgeException.ActionFailed(
                $"Failed to join Co-op lobby at {normalizedHost}:{port}: {ex.Message}",
                new { host = normalizedHost, port, net_id = netId },
                null,
                ex);
        }

        if (joinResult.sessionState != RunSessionState.InLobby || !joinResult.joinResponse.HasValue)
        {
            var errMsg = $"Host session is not in a joinable lobby (session_state={joinResult.sessionState}).";
            lock (_lock) { _lastError = errMsg; }
            SafeDisconnectService(joinFlow.NetService, NetError.InvalidJoin);
            throw BridgeException.IllegalAction(errMsg, new { session_state = joinResult.sessionState?.ToString() });
        }

        try
        {
            var lobby = new StartRunLobby(joinResult.gameMode, joinFlow.NetService, this, maxPlayers: -1);

            lock (_lock)
            {
                _lobbyGeneration++;
                _lobby = lobby;
                _role = "client";
                _port = port;
                _host = normalizedHost;
                _netId = joinFlow.NetService.NetId;
                _shouldSave = shouldSave;
                _isBeginningRun = false;
                _lastError = null;
                _tickErrorLogged = false;
            }

            lobby.InitializeFromMessage(joinResult.joinResponse.Value);
            InitializeMultiplayerContainers(lobby);

            if (resolvedCharacter is not null)
            {
                lobby.SetLocalCharacter(resolvedCharacter);
            }

            _logBuffer?.Info(
                $"Joined ENet Co-op lobby at {normalizedHost}:{port} (net_id={joinFlow.NetService.NetId}, players={lobby.Players.Count}).",
                "CoopLobbyManager");
            _versionTracker?.Bump();

            return GetState();
        }
        catch
        {
            DisconnectInternal(clearLastError: false);
            throw;
        }
    }

    public Dictionary<string, object?> SetReady(bool ready = true)
    {
        var lobby = RequireActiveLobby();
        lobby.SetReady(ready);
        _versionTracker?.Bump();
        return GetState();
    }

    public Dictionary<string, object?> SetCharacter(string characterId)
    {
        if (string.IsNullOrWhiteSpace(characterId))
        {
            throw BridgeException.InvalidArgument("'params.character_id' is required.");
        }

        var lobby = RequireActiveLobby();
        var character = ResolveOptionalCharacter(characterId)!;
        lobby.SetLocalCharacter(character);
        _versionTracker?.Bump();
        return GetState();
    }

    public Dictionary<string, object?> Disconnect()
    {
        DisconnectInternal(clearLastError: false);
        _versionTracker?.Bump();
        return GetState();
    }

    /// <summary>
    /// Called every frame on Godot's main thread from BridgeRuntimeNode.OnProcessFrame().
    /// Pumps StartRunLobby.NetService.Update() while the lobby owns the NetService.
    /// </summary>
    public void Tick()
    {
        StartRunLobby? lobby;
        lock (_lock)
        {
            lobby = _lobby;
        }

        if (lobby is null) return;

        try
        {
            // Once NRun is in the scene tree and RunManager owns this NetService, NRun._Process pumps it.
            var nrun = NRun.Instance;
            var runNodeActive = nrun is not null && GodotObject.IsInstanceValid(nrun) && nrun.IsInsideTree();
            if (runNodeActive && ReferenceEquals(RunManager.Instance.NetService, lobby.NetService))
            {
                return;
            }

            if (!lobby.NetService.IsConnected)
            {
                return;
            }

            lobby.NetService.Update();
        }
        catch (Exception ex)
        {
            var shouldLog = false;
            lock (_lock)
            {
                if (!_tickErrorLogged)
                {
                    _tickErrorLogged = true;
                    shouldLog = true;
                }

                _lastError = $"{ex.GetType().Name}: {ex.Message}";
            }

            if (shouldLog)
            {
                _logBuffer?.Error("CoopLobbyManager.Tick encountered error pumping NetService.Update()", ex, "CoopLobbyManager");
            }
        }
    }

    public Dictionary<string, object?> GetState()
    {
        StartRunLobby? lobby;
        string role;
        ushort? port;
        string? host;
        ulong? netId;
        bool shouldSave;
        bool isBeginningRun;
        string? lastError;

        lock (_lock)
        {
            lobby = _lobby;
            role = _role;
            port = _port;
            host = _host;
            netId = _netId;
            shouldSave = _shouldSave;
            isBeginningRun = _isBeginningRun;
            lastError = _lastError;
        }

        var players = new List<Dictionary<string, object?>>();
        string? seed = null;
        var ascension = 0;

        if (lobby is not null)
        {
            try
            {
                seed = lobby.Seed;
                ascension = lobby.Ascension;
                var localNetId = lobby.NetService?.NetId ?? netId;
                netId = localNetId;

                if (lobby.Players is not null)
                {
                    foreach (var p in lobby.Players)
                    {
                        var charId = p.character?.Id.ToString() ?? string.Empty;
                        var charName = p.character is not null
                            ? GameHelpers.SafeLoc(p.character.Title, p.character.Id.Entry)
                            : string.Empty;
                        players.Add(new Dictionary<string, object?>
                        {
                            ["net_id"] = p.id,
                            ["slot_id"] = p.slotId,
                            ["character_id"] = charId,
                            ["character_name"] = charName,
                            ["is_ready"] = p.isReady,
                            ["is_local"] = localNetId.HasValue && p.id == localNetId.Value
                        });
                    }
                }
            }
            catch
            {
                // Keep snapshot safe even during teardown transitions
            }
        }

        return new Dictionary<string, object?>
        {
            ["active"] = lobby is not null || isBeginningRun,
            ["role"] = role,
            ["port"] = port.HasValue ? (int)port.Value : null,
            ["host"] = host,
            ["net_id"] = netId,
            ["seed"] = seed,
            ["ascension"] = ascension,
            ["should_save"] = shouldSave,
            ["is_beginning_run"] = isBeginningRun,
            ["last_error"] = lastError,
            ["players"] = players
        };
    }

    // -----------------------------------------------------------------------
    // IStartRunLobbyListener (exact 9 methods verified against sts2.dll)
    // -----------------------------------------------------------------------

    public void PlayerConnected(StartRunLobbyPlayer player)
    {
        _logBuffer?.Info(
            $"Co-op lobby player connected: net_id={player.id}, slot={player.slotId}, char={player.character?.Id}",
            "CoopLobbyManager");
        _versionTracker?.Bump();
    }

    public void PlayerChanged(StartRunLobbyPlayer player, bool isRandomCharacterResolution)
    {
        _logBuffer?.Debug(
            $"Co-op lobby player changed: net_id={player.id}, char={player.character?.Id}, ready={player.isReady}",
            "CoopLobbyManager");
        _versionTracker?.Bump();
    }

    public void AscensionChanged()
    {
        _versionTracker?.Bump();
    }

    public void SeedChanged()
    {
        _versionTracker?.Bump();
    }

    public void ModifiersChanged()
    {
        _versionTracker?.Bump();
    }

    public void MaxAscensionChanged()
    {
        _versionTracker?.Bump();
    }

    public void RemotePlayerDisconnected(StartRunLobbyPlayer player)
    {
        _logBuffer?.Warn(
            $"Co-op lobby remote player disconnected: net_id={player.id}, slot={player.slotId}",
            "CoopLobbyManager");
        _versionTracker?.Bump();
    }

    public void BeginRun(string seed, List<ActModel> acts, IReadOnlyList<ModifierModel> modifiers)
    {
        StartRunLobby? lobby;
        bool shouldSave;
        long generation;
        lock (_lock)
        {
            lobby = _lobby;
            shouldSave = _shouldSave;
            if (lobby is null || _isBeginningRun)
            {
                return;
            }

            _isBeginningRun = true;
            _lastError = null;
            generation = _lobbyGeneration;
        }

        _logBuffer?.Info(
            $"Co-op lobby BeginRun triggered (seed={seed}, players={lobby.Players.Count}, ascension={lobby.Ascension}, should_save={shouldSave}).",
            "CoopLobbyManager");
        _versionTracker?.Bump();

        TaskHelper.RunSafely(BeginRunInternalAsync(lobby, generation, shouldSave, seed, acts, modifiers));
    }

    public void LocalPlayerDisconnected(NetErrorInfo info)
    {
        var errMsg = FormatNetError(info);
        _logBuffer?.Warn($"Co-op lobby local player disconnected: {errMsg}", "CoopLobbyManager");

        StartRunLobby? lobby;
        lock (_lock)
        {
            _lobbyGeneration++;
            lobby = _lobby;
            _lobby = null;
            _role = "none";
            _port = null;
            _host = null;
            _netId = null;
            _isBeginningRun = false;
            _lastError = errMsg;
            _tickErrorLogged = false;
        }

        if (lobby is not null)
        {
            try
            {
                lobby.CleanUp(disconnectSession: false);
            }
            catch
            {
                // Already disconnected
            }
        }

        _versionTracker?.Bump();
    }

    // -----------------------------------------------------------------------
    // Private helpers
    // -----------------------------------------------------------------------

    private async Task BeginRunInternalAsync(
        StartRunLobby lobby,
        long generation,
        bool shouldSave,
        string seed,
        List<ActModel> acts,
        IReadOnlyList<ModifierModel> modifiers)
    {
        try
        {
            lock (_lock)
            {
                if (_lobbyGeneration != generation || !ReferenceEquals(_lobby, lobby))
                {
                    _logBuffer?.Info("Aborted stale Co-op BeginRun (lobby was disconnected or replaced).", "CoopLobbyManager");
                    return;
                }
            }

            if (lobby.NetService is null || !lobby.NetService.IsConnected)
            {
                lock (_lock)
                {
                    if (_lobbyGeneration == generation)
                    {
                        _isBeginningRun = false;
                        _lastError = "Co-op lobby NetService disconnected before run start.";
                    }
                }

                return;
            }

            var ngame = NGame.Instance
                ?? throw new InvalidOperationException("NGame.Instance is null during Co-op BeginRun.");

            try { ngame.ReactionContainer?.InitializeNetworking(lobby.NetService); } catch { }

            await ngame.StartNewMultiplayerRun(
                lobby,
                shouldSave: shouldSave,
                acts,
                modifiers,
                seed,
                lobby.Ascension);

            bool superseded;
            lock (_lock)
            {
                superseded = _lobbyGeneration != generation || !ReferenceEquals(_lobby, lobby);
                if (!superseded)
                {
                    _lobby = null;
                    _role = "none";
                    _port = null;
                    _host = null;
                    _netId = null;
                    _tickErrorLogged = false;
                    _isBeginningRun = false;
                }
            }

            if (superseded)
            {
                _logBuffer?.Warn("Co-op lobby was disconnected while StartNewMultiplayerRun was in flight; cleaning up superseded run.", "CoopLobbyManager");
                try { lobby.CleanUp(disconnectSession: false); } catch { }
                try
                {
                    if (RunManager.Instance.IsInProgress && ReferenceEquals(RunManager.Instance.NetService, lobby.NetService))
                    {
                        RunManager.Instance.CleanUp();
                    }
                }
                catch { }

                _versionTracker?.Bump();
                return;
            }

            lobby.CleanUp(disconnectSession: false);

            _logBuffer?.Info($"Co-op multiplayer run started (seed={seed}).", "CoopLobbyManager");
            _versionTracker?.Bump();
        }
        catch (Exception ex)
        {
            var isCurrent = false;
            lock (_lock)
            {
                isCurrent = _lobbyGeneration == generation;
                if (isCurrent)
                {
                    if (ReferenceEquals(_lobby, lobby))
                    {
                        _lobby = null;
                        _role = "none";
                        _port = null;
                        _host = null;
                        _netId = null;
                        _tickErrorLogged = false;
                    }

                    _isBeginningRun = false;
                    _lastError = $"{ex.GetType().Name}: {ex.Message}";
                }
            }

            if (isCurrent)
            {
                _logBuffer?.Error("Failed to start Co-op multiplayer run", ex, "CoopLobbyManager");
                try
                {
                    lobby.CleanUp(disconnectSession: true, NetError.InternalError);
                }
                catch { }
            }
            else
            {
                _logBuffer?.Warn($"Superseded Co-op BeginRun failed after disconnect: {ex.Message}", "CoopLobbyManager");
            }

            _versionTracker?.Bump();
        }
    }

    private StartRunLobby RequireActiveLobby()
    {
        GameHelpers.EnsureGameStartupComplete();
        StartRunLobby? lobby;
        lock (_lock)
        {
            lobby = _lobby;
        }

        if (lobby is null)
        {
            throw BridgeException.IllegalAction("Not currently in an active Co-op lobby.");
        }

        return lobby;
    }

    private void DisconnectInternal(bool clearLastError)
    {
        StartRunLobby? lobby;
        bool wasBeginningRun;
        lock (_lock)
        {
            _lobbyGeneration++;
            lobby = _lobby;
            wasBeginningRun = _isBeginningRun;
            _lobby = null;
            _role = "none";
            _port = null;
            _host = null;
            _netId = null;
            _isBeginningRun = false;
            _tickErrorLogged = false;
            if (clearLastError)
            {
                _lastError = null;
            }
        }

        if (wasBeginningRun)
        {
            _logBuffer?.Info("Disconnect called while Co-op BeginRun was in flight; invalidated stale run start.", "CoopLobbyManager");
        }

        if (lobby is not null)
        {
            try
            {
                lobby.CleanUp(disconnectSession: true, NetError.Quit);
            }
            catch (Exception ex)
            {
                _logBuffer?.Warn($"CoopLobbyManager disconnect cleanup warning: {ex.Message}", "CoopLobbyManager");
            }
        }
    }

    private static void InitializeMultiplayerContainers(StartRunLobby lobby)
    {
        var ngame = NGame.Instance;
        if (ngame is null || !GodotObject.IsInstanceValid(ngame)) return;

        try
        {
            ngame.RemoteCursorContainer?.Initialize(
                lobby.InputSynchronizer,
                lobby.Players.Select(p => p.id));
        }
        catch { }

        try
        {
            ngame.ReactionContainer?.InitializeNetworking(lobby.NetService);
        }
        catch { }

        try
        {
            ngame.TimeoutOverlay?.Initialize(lobby.NetService, isGameLevel: true);
        }
        catch { }
    }

    private static CharacterModel? ResolveOptionalCharacter(string? characterId)
    {
        if (string.IsNullOrWhiteSpace(characterId)) return null;

        var character = GameHelpers.ResolveModel<CharacterModel>(
            characterId,
            c => GameHelpers.SafeLoc(c.Title, c.Id.Entry));
        if (character is null)
        {
            var available = ModelDb.All.OfType<CharacterModel>()
                .Where(m => !m.IsMock)
                .Select(m => m.Id.ToString())
                .ToList();
            throw BridgeException.NotFound(
                $"Character '{characterId}' not found in ModelDb.",
                new { requested = characterId, available_characters = available });
        }

        return character;
    }

    private static void SafeDisconnectService(INetGameService? netService, NetError reason)
    {
        if (netService is null) return;
        try
        {
            if (netService.IsConnected)
            {
                netService.Disconnect(reason, now: true);
            }
        }
        catch { }
    }

    private static string FormatNetError(NetErrorInfo info)
    {
        try
        {
            var s = info.GetErrorString();
            if (!string.IsNullOrWhiteSpace(s) && s != "<null>")
            {
                return s.Trim();
            }
        }
        catch { }

        return info.GetReason().ToString();
    }
}
