using System;
using System.Threading.Tasks;
using MegaCrit.Sts2.Core.Logging;
using MegaCrit.Sts2.Core.Modding;

namespace Sts2McpBridge;

/// <summary>
/// STS2 ModInitializer entry point (Protocol v1.1).
/// Runs inside OneTimeInitialization.ExecuteVeryEarly() BEFORE ModelDb, LocManager, and NDevConsole exist.
/// Safely initializes LogBuffer, MainThreadDispatcher, and HttpBridgeServer without ever crashing the game.
/// </summary>
[ModInitializer(nameof(Initialize))]
public static class ModEntry
{
    private static readonly object InitLock = new();
    private static bool _initialized;

    private static BridgeConfig? _config;
    private static LogBuffer? _logBuffer;
    private static MainThreadDispatcher? _dispatcher;
    private static StateVersionTracker? _versionTracker;
    private static StateReader? _stateReader;
    private static CatalogReader? _catalogReader;
    private static SceneInspector? _sceneInspector;
    private static DevConsoleBridge? _devConsole;
    private static ActionExecutor? _actionExecutor;
    private static SnapshotManager? _snapshotManager;
    private static ModDiagnostics? _modDiagnostics;
    private static HttpBridgeServer? _httpServer;

    public static void Initialize()
    {
        lock (InitLock)
        {
            if (_initialized) return;
            _initialized = true;
        }

        try
        {
            _config = BridgeConfig.LoadFromEnvironment();
            _logBuffer = new LogBuffer(_config.LogBufferCapacity);
            _logBuffer.InstallGlobalExceptionHooks();
            _logBuffer.InstallSts2LogHook();

            _dispatcher = new MainThreadDispatcher(_config.MainThreadTimeoutMs);
            _dispatcher.CaptureMainThread();

            _versionTracker = new StateVersionTracker();
            _stateReader = new StateReader(_versionTracker);
            _catalogReader = new CatalogReader();
            _sceneInspector = new SceneInspector(_config, _logBuffer);
            _devConsole = new DevConsoleBridge(_dispatcher, _logBuffer, _versionTracker);
            _actionExecutor = new ActionExecutor(_dispatcher, _stateReader, _versionTracker, _logBuffer);
            _snapshotManager = new SnapshotManager(_config, _dispatcher, _stateReader, _actionExecutor, _versionTracker, _logBuffer);
            _modDiagnostics = new ModDiagnostics(_logBuffer);

            _httpServer = new HttpBridgeServer(_config, _logBuffer, () => _versionTracker.Current);
            RegisterRoutes(_httpServer);

            if (_httpServer.TryStart(out var startErr))
            {
                Log.Info($"[Sts2McpBridge] Initialized v{BridgeConfig.BridgeVersion} (protocol {BridgeConfig.ProtocolVersion}) on {_httpServer.Prefix}");
            }
            else
            {
                Log.Warn($"[Sts2McpBridge] Failed to start HTTP server on {_config.Prefix}: {startErr}");
            }

            AppDomain.CurrentDomain.ProcessExit += OnProcessExit;
        }
        catch (Exception ex)
        {
            // Defensive: NEVER allow bridge startup failure to crash Slay the Spire 2!
            try
            {
                _logBuffer?.Error("Sts2McpBridge initialization failed", ex, "ModEntry");
                Log.Error($"[Sts2McpBridge] Initialization failed: {ex}");
            }
            catch
            {
                // Last-resort swallow
            }
        }
    }

    private static void RegisterRoutes(HttpBridgeServer server)
    {
        // 4.1 GET /health — must stay fast even if main thread is busy loading/animating
        server.Map("GET", "/health", async ctx =>
        {
            try
            {
                var data = await _dispatcher!.RunAsync(
                    () => _stateReader!.ReadHealthOnMainThread(),
                    timeoutMs: 1500,
                    cancellationToken: ctx.CancellationToken).ConfigureAwait(false);
                return new RouteResult(data);
            }
            catch
            {
                return new RouteResult(_stateReader!.BuildCachedHealthFallback());
            }
        });

        // 4.2 GET /logs — lock-based ring buffer query (never blocks on main thread!)
        server.Map("GET", "/logs", ctx =>
        {
            var sinceSeq = ctx.GetQueryLong("since_seq", 0, min: 0);
            var limit = ctx.GetQueryInt("limit", 200, min: 1, max: 2000);
            var level = ctx.GetQuery("level");
            var contains = ctx.GetQuery("contains");
            var category = ctx.GetQuery("category");

            var result = _logBuffer!.Query(sinceSeq, limit, level, contains, category);
            return Task.FromResult(new RouteResult(result));
        });

        // 4.3 GET /state?detail=summary|standard|full
        server.Map("GET", "/state", async ctx =>
        {
            var detail = ctx.GetQuery("detail") ?? "standard";
            var normalized = detail.Trim().ToLowerInvariant();
            if (normalized is not ("summary" or "standard" or "full"))
            {
                throw BridgeException.InvalidArgument(
                    $"Invalid detail '{detail}'. Expected summary, standard, or full.");
            }

            var data = await _dispatcher!.RunAsync(
                () => _stateReader!.ReadStateOnMainThread(normalized),
                cancellationToken: ctx.CancellationToken).ConfigureAwait(false);
            return new RouteResult(data);
        });

        // 4.4 POST /act
        server.Map("POST", "/act", async ctx =>
        {
            var req = ctx.ParseJsonBody<ActRequest>(HttpBridgeServer.JsonOptions);
            var result = await _actionExecutor!.ExecuteAsync(req, ctx.CancellationToken).ConfigureAwait(false);
            return new RouteResult(result);
        });

        // 4.5 POST /debug/console
        server.Map("POST", "/debug/console", async ctx =>
        {
            var req = ctx.ParseJsonBody<DebugConsoleRequest>(HttpBridgeServer.JsonOptions);
            var result = await _devConsole!.ExecuteRawAsync(
                req.Command,
                req.WaitForIdle,
                req.TimeoutMs,
                (ms, ct) => _actionExecutor!.WaitForIdleAsync(ms, ct),
                ctx.CancellationToken).ConfigureAwait(false);
            return new RouteResult(result);
        });

        // 4.6 POST /debug/helper
        server.Map("POST", "/debug/helper", async ctx =>
        {
            var req = ctx.ParseJsonBody<DebugHelperRequest>(HttpBridgeServer.JsonOptions);
            var result = await _devConsole!.ExecuteHelperAsync(
                req.Helper,
                req.Params,
                req.WaitForIdle,
                req.TimeoutMs,
                (ms, ct) => _actionExecutor!.WaitForIdleAsync(ms, ct),
                ctx.CancellationToken).ConfigureAwait(false);
            return new RouteResult(result);
        });

        // 4.7 GET /catalog?kind=...&query=...&mod_only=false&character_id=...&limit=100&offset=0
        server.Map("GET", "/catalog", async ctx =>
        {
            var kind = ctx.GetQuery("kind");
            var query = ctx.GetQuery("query");
            var modOnly = ctx.GetQueryBool("mod_only", false);
            var characterId = ctx.GetQuery("character_id");
            var limit = ctx.GetQueryInt("limit", 100, min: 1, max: 1000);
            var offset = ctx.GetQueryInt("offset", 0, min: 0, max: 100000);

            var data = await _dispatcher!.RunAsync(
                () => _catalogReader!.Query(kind, query, modOnly, characterId, limit, offset),
                cancellationToken: ctx.CancellationToken).ConfigureAwait(false);
            return new RouteResult(data);
        });

        // 4.8 GET /scene?path=/root&max_depth=3&filter=...&visible_only=false&include_props=true&max_nodes=300
        server.Map("GET", "/scene", async ctx =>
        {
            var path = ctx.GetQuery("path") ?? "/root";
            var maxDepth = ctx.GetQueryInt("max_depth", 3, min: 0, max: 12);
            var filter = ctx.GetQuery("filter");
            var visibleOnly = ctx.GetQueryBool("visible_only", false);
            var includeProps = ctx.GetQueryBool("include_props", true);
            var maxNodes = ctx.GetQueryInt("max_nodes", 300, min: 1, max: 2000);

            var data = await _dispatcher!.RunAsync(
                () => _sceneInspector!.InspectTree(path, maxDepth, filter, visibleOnly, includeProps, maxNodes),
                cancellationToken: ctx.CancellationToken).ConfigureAwait(false);
            return new RouteResult(data);
        });

        // 4.9 POST /scene/set
        server.Map("POST", "/scene/set", async ctx =>
        {
            var req = ctx.ParseJsonBody<SceneSetRequest>(HttpBridgeServer.JsonOptions);
            var data = await _dispatcher!.RunAsync(
                () => _sceneInspector!.SetNodeProperty(req.Path, req.Property, req.Value),
                cancellationToken: ctx.CancellationToken).ConfigureAwait(false);
            return new RouteResult(data);
        });

        // 4.10 POST /screenshot (with v1.1 crop_node_path / crop_rect)
        server.Map("POST", "/screenshot", async ctx =>
        {
            var req = ctx.TryParseJsonBody<ScreenshotRequest>(HttpBridgeServer.JsonOptions) ?? new ScreenshotRequest();
            var data = await _dispatcher!.RunAsync(() =>
            {
                var (screen, _) = _stateReader!.DetectScreenOnMainThread();
                return _sceneInspector!.CaptureScreenshot(
                    req.Path,
                    req.ViewportPath,
                    req.MaxWidth,
                    req.CropNodePath,
                    req.CropRect,
                    req.IncludeBase64,
                    screen);
            }, cancellationToken: ctx.CancellationToken).ConfigureAwait(false);
            return new RouteResult(data);
        });

        // 4.11 Isolated Run Snapshots (v1.1)
        server.Map("POST", "/snapshot/save", async ctx =>
        {
            var req = ctx.ParseJsonBody<SnapshotSaveRequest>(HttpBridgeServer.JsonOptions);
            var data = await _snapshotManager!.SaveAsync(req, ctx.CancellationToken).ConfigureAwait(false);
            return new RouteResult(data);
        });

        server.Map("POST", "/snapshot/load", async ctx =>
        {
            var req = ctx.ParseJsonBody<SnapshotLoadRequest>(HttpBridgeServer.JsonOptions);
            var data = await _snapshotManager!.LoadAsync(req, ctx.CancellationToken).ConfigureAwait(false);
            return new RouteResult(data);
        });

        server.Map("GET", "/snapshot/list", ctx =>
        {
            var data = _snapshotManager!.List();
            return Task.FromResult(new RouteResult(data));
        });

        server.Map("DELETE", "/snapshot", ctx =>
        {
            var name = ctx.GetQuery("name");
            var data = _snapshotManager!.Delete(name);
            return Task.FromResult(new RouteResult(data));
        });

        // 4.12 Mod Diagnostics (v1.1)
        server.Map("GET", "/mod/diagnose", async ctx =>
        {
            var modId = ctx.GetQuery("mod_id");
            var includeVanilla = ctx.GetQueryBool("include_vanilla", false);
            var data = await _dispatcher!.RunAsync(
                () => _modDiagnostics!.DiagnoseOnMainThread(modId, includeVanilla),
                cancellationToken: ctx.CancellationToken).ConfigureAwait(false);
            return new RouteResult(data);
        });
    }

    private static void OnProcessExit(object? sender, EventArgs e)
    {
        try
        {
            _dispatcher?.Shutdown();
            _httpServer?.Dispose();
            _logBuffer?.UninstallSts2LogHook();
            _logBuffer?.UninstallGlobalExceptionHooks();
        }
        catch
        {
            // Ignore shutdown errors
        }
    }
}
