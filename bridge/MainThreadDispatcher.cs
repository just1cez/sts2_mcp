using System;
using System.Threading;
using System.Threading.Tasks;
using Godot;

namespace Sts2McpBridge;

/// <summary>
/// Marshals work from background HTTP threads onto Godot's main thread using
/// Callable.From(...).CallDeferred() so background threads never touch Godot or STS2 objects directly.
/// </summary>
public sealed class MainThreadDispatcher
{
    private int _mainThreadId = -1;
    private volatile bool _shuttingDown;

    public int DefaultTimeoutMs { get; }

    public MainThreadDispatcher(int defaultTimeoutMs = BridgeConfig.DefaultMainThreadTimeoutMs)
    {
        DefaultTimeoutMs = Math.Max(500, defaultTimeoutMs);
    }

    public bool IsOnMainThread =>
        _mainThreadId != -1 && System.Environment.CurrentManagedThreadId == _mainThreadId;

    /// <summary>
    /// Call from ModInitializer (which executes on Godot's main thread) to capture the main thread ID.
    /// </summary>
    public void CaptureMainThread()
    {
        _mainThreadId = System.Environment.CurrentManagedThreadId;
    }

    public void Shutdown()
    {
        _shuttingDown = true;
    }

    public Task<T> RunAsync<T>(
        Func<T> func,
        int? timeoutMs = null,
        CancellationToken cancellationToken = default)
    {
        if (func is null) throw new ArgumentNullException(nameof(func));
        if (_shuttingDown)
        {
            return Task.FromException<T>(new OperationCanceledException("Bridge dispatcher is shutting down."));
        }

        if (IsOnMainThread)
        {
            try
            {
                return Task.FromResult(func());
            }
            catch (Exception ex)
            {
                return Task.FromException<T>(ex);
            }
        }

        return DispatchDeferredAsync(func, timeoutMs ?? DefaultTimeoutMs, cancellationToken);
    }

    public Task RunAsync(
        Action action,
        int? timeoutMs = null,
        CancellationToken cancellationToken = default)
    {
        if (action is null) throw new ArgumentNullException(nameof(action));
        return RunAsync(() =>
        {
            action();
            return true;
        }, timeoutMs, cancellationToken);
    }

    /// <summary>
    /// Always schedules the function onto the next Godot deferred execution point,
    /// even if called from the main thread.
    /// </summary>
    public Task<T> RunDeferredAsync<T>(
        Func<T> func,
        int? timeoutMs = null,
        CancellationToken cancellationToken = default)
    {
        if (func is null) throw new ArgumentNullException(nameof(func));
        if (_shuttingDown)
        {
            return Task.FromException<T>(new OperationCanceledException("Bridge dispatcher is shutting down."));
        }

        return DispatchDeferredAsync(func, timeoutMs ?? DefaultTimeoutMs, cancellationToken);
    }

    /// <summary>
    /// Runs an async delegate whose synchronous start (and continuations if Godot sync context is installed)
    /// begins on Godot's main thread.
    /// </summary>
    public async Task<T> RunTaskAsync<T>(
        Func<Task<T>> asyncFunc,
        int? timeoutMs = null,
        CancellationToken cancellationToken = default)
    {
        if (asyncFunc is null) throw new ArgumentNullException(nameof(asyncFunc));
        var effectiveTimeout = timeoutMs ?? DefaultTimeoutMs;

        var innerTask = await RunAsync<Task<T>>(() => asyncFunc(), effectiveTimeout, cancellationToken)
            .ConfigureAwait(false);

        using var cts = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        cts.CancelAfter(effectiveTimeout);

        var completed = await Task.WhenAny(innerTask, Task.Delay(Timeout.Infinite, cts.Token))
            .ConfigureAwait(false);

        if (completed != innerTask)
        {
            cancellationToken.ThrowIfCancellationRequested();
            throw new TimeoutException($"Async main-thread operation timed out after {effectiveTimeout}ms.");
        }

        return await innerTask.ConfigureAwait(false);
    }

    public async Task RunTaskAsync(
        Func<Task> asyncFunc,
        int? timeoutMs = null,
        CancellationToken cancellationToken = default)
    {
        if (asyncFunc is null) throw new ArgumentNullException(nameof(asyncFunc));
        await RunTaskAsync<bool>(async () =>
        {
            await asyncFunc();
            return true;
        }, timeoutMs, cancellationToken).ConfigureAwait(false);
    }

    private async Task<T> DispatchDeferredAsync<T>(
        Func<T> func,
        int timeoutMs,
        CancellationToken cancellationToken)
    {
        var tcs = new TaskCompletionSource<T>(TaskCreationOptions.RunContinuationsAsynchronously);
        using var cts = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        cts.CancelAfter(timeoutMs);
        var token = cts.Token;

        using var reg = token.Register(() =>
        {
            if (cancellationToken.IsCancellationRequested)
            {
                tcs.TrySetCanceled(cancellationToken);
            }
            else
            {
                tcs.TrySetException(new TimeoutException(
                    $"Main-thread dispatch timed out after {timeoutMs}ms (Godot main loop may be blocked or shutting down)."));
            }
        });

        try
        {
            Callable.From(() =>
            {
                try
                {
                    if (tcs.Task.IsCompleted || _shuttingDown || token.IsCancellationRequested)
                    {
                        if (!tcs.Task.IsCompleted)
                        {
                            tcs.TrySetCanceled();
                        }

                        return;
                    }

                    if (_mainThreadId == -1)
                    {
                        _mainThreadId = System.Environment.CurrentManagedThreadId;
                    }

                    var result = func();
                    tcs.TrySetResult(result);
                }
                catch (Exception ex)
                {
                    tcs.TrySetException(ex);
                }
            }).CallDeferred();
        }
        catch (Exception ex)
        {
            tcs.TrySetException(new InvalidOperationException(
                "Failed to schedule work via Godot Callable.CallDeferred().", ex));
        }

        return await tcs.Task.ConfigureAwait(false);
    }
}
