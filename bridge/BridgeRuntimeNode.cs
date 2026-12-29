using System;
using System.Threading.Tasks;
using Godot;
using MegaCrit.Sts2.Core.Nodes;

namespace Sts2McpBridge;

/// <summary>
/// Manages SceneTree pause and frame-accurate stepping using Godot's native SceneTree.ProcessFrame
/// event (which fires every frame regardless of SceneTree.Paused and requires no Godot source generators).
/// </summary>
public sealed class BridgeRuntimeNode
{
    private static readonly object InstanceLock = new();
    private static BridgeRuntimeNode? _instance;

    private readonly object _lock = new();
    private SceneTree? _attachedTree;
    private int _remainingStepFrames;
    private bool _pauseAfterStep;
    private bool _pauseOnNextFrame;
    private TaskCompletionSource<long>? _stepTcs;

    private BridgeRuntimeNode()
    {
    }

    public static BridgeRuntimeNode EnsureAttachedOnMainThread()
    {
        var tree = GetSceneTreeOnMainThread()
            ?? throw BridgeException.NotReady("Godot SceneTree is not initialized yet.");

        lock (InstanceLock)
        {
            _instance ??= new BridgeRuntimeNode();
            _instance.AttachTreeOnMainThread(tree);
            return _instance;
        }
    }

    public static void DetachGlobal()
    {
        lock (InstanceLock)
        {
            _instance?.Detach();
            _instance = null;
        }
    }

    public static SceneTree? GetSceneTreeOnMainThread()
    {
        try
        {
            var ngame = NGame.Instance;
            if (ngame is not null && GodotObject.IsInstanceValid(ngame))
            {
                var t = ngame.GetTree();
                if (t is not null && GodotObject.IsInstanceValid(t)) return t;
            }
        }
        catch
        {
            // Fallback below
        }

        var mainLoopTree = Engine.GetMainLoop() as SceneTree;
        return mainLoopTree is not null && GodotObject.IsInstanceValid(mainLoopTree)
            ? mainLoopTree
            : null;
    }

    private void AttachTreeOnMainThread(SceneTree tree)
    {
        if (ReferenceEquals(_attachedTree, tree) && GodotObject.IsInstanceValid(_attachedTree)) return;
        if (_attachedTree is not null)
        {
            if (GodotObject.IsInstanceValid(_attachedTree))
            {
                try { _attachedTree.ProcessFrame -= OnProcessFrame; } catch { }
            }
        }

        _attachedTree = tree;
        _attachedTree.ProcessFrame += OnProcessFrame;
    }

    private void Detach()
    {
        CancelPendingStep();
        if (_attachedTree is not null)
        {
            if (GodotObject.IsInstanceValid(_attachedTree))
            {
                try { _attachedTree.ProcessFrame -= OnProcessFrame; } catch { }
            }

            _attachedTree = null;
        }
    }

    private void OnProcessFrame()
    {
        try
        {
            CoopLobbyManager.Instance.Tick();
        }
        catch
        {
            // CoopLobbyManager.Tick handles and logs its own errors once; never disrupt frame stepping
        }

        TaskCompletionSource<long>? toComplete = null;
        var shouldPause = false;
        SceneTree? attachedTree = null;

        try
        {
            lock (_lock)
            {
                if (_pauseOnNextFrame)
                {
                    _pauseOnNextFrame = false;
                    shouldPause = true;
                    attachedTree = _attachedTree;
                }

                if (_remainingStepFrames > 0)
                {
                    _remainingStepFrames--;
                    if (_remainingStepFrames == 0)
                    {
                        shouldPause = shouldPause || _pauseAfterStep;
                        attachedTree = _attachedTree;
                        toComplete = _stepTcs;
                        _stepTcs = null;
                    }
                }
            }

            if (shouldPause)
            {
                var tree = (attachedTree is not null && GodotObject.IsInstanceValid(attachedTree))
                    ? attachedTree
                    : GetSceneTreeOnMainThread();
                if (tree is not null && GodotObject.IsInstanceValid(tree))
                {
                    tree.Paused = true;
                }
            }

            if (toComplete is not null)
            {
                var frameNumber = (long)Engine.GetProcessFrames();
                toComplete.TrySetResult(frameNumber);
            }
        }
        catch (Exception ex)
        {
            toComplete?.TrySetException(ex);
        }
    }

    /// <summary>
    /// Unpauses SceneTree for exactly <paramref name="frames"/> full game frames, then re-pauses it.
    /// Godot emits ProcessFrame BEFORE node _Process() and tweens, so we wait (clampedFrames + 1)
    /// ProcessFrame signals to guarantee <paramref name="frames"/> complete _Process ticks execute.
    /// Must be called on the main thread; returns a Task that completes once the frames finish.
    /// </summary>
    public Task<long> StartStepFramesOnMainThread(int frames, bool rePauseAfter = true)
    {
        var tree = (_attachedTree is not null && GodotObject.IsInstanceValid(_attachedTree))
            ? _attachedTree
            : GetSceneTreeOnMainThread();
        if (tree is null || !GodotObject.IsInstanceValid(tree))
        {
            throw BridgeException.NotReady("Godot SceneTree is unavailable.");
        }

        AttachTreeOnMainThread(tree);

        var clampedFrames = Math.Clamp(frames, 1, 120);
        TaskCompletionSource<long> tcs;
        lock (_lock)
        {
            if (_stepTcs is not null && !_stepTcs.Task.IsCompleted)
            {
                throw BridgeException.NotIdle("Another step_frames operation is already in progress.");
            }

            tcs = new TaskCompletionSource<long>(TaskCreationOptions.RunContinuationsAsynchronously);
            _stepTcs = tcs;
            _remainingStepFrames = clampedFrames + 1;
            _pauseAfterStep = rePauseAfter;
            _pauseOnNextFrame = false;
        }

        tree.Paused = false;
        return tcs.Task;
    }

    public void ClearPendingPause()
    {
        lock (_lock)
        {
            _pauseOnNextFrame = false;
        }
    }

    public void CancelPendingStep(bool pauseOnNextFrame = false)
    {
        TaskCompletionSource<long>? toCancel;
        lock (_lock)
        {
            _remainingStepFrames = 0;
            if (pauseOnNextFrame)
            {
                _pauseOnNextFrame = true;
            }

            toCancel = _stepTcs;
            _stepTcs = null;
        }

        toCancel?.TrySetCanceled();
    }
}
