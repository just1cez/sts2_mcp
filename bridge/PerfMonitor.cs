using System;
using System.Collections.Generic;
using System.Diagnostics;
using Godot;

namespace Sts2McpBridge;

/// <summary>
/// Reads live Godot 4.5.1 Performance.GetMonitor telemetry, orphan-node counts, and .NET GC/memory stats,
/// with optional in-memory baseline snapshot and delta calculation for leak detection (GET /perf, protocol v1.2).
/// MUST be invoked on Godot's main thread.
/// </summary>
public sealed class PerfMonitor
{
    private sealed record PerfBaseline(
        DateTimeOffset TimestampUtc,
        long OrphanNodeCount,
        long NodeCount,
        long ObjectCount,
        long MemoryStaticBytes,
        long GcHeapBytes,
        long WorkingSetBytes
    );

    private readonly object _baselineLock = new();
    private PerfBaseline? _baseline;

    public Dictionary<string, object?> ReadPerfOnMainThread(bool resetBaseline = false, bool diffBaseline = true)
    {
        var now = DateTimeOffset.UtcNow;

        var fps = SafeMonitor(Performance.Monitor.TimeFps);
        var processMs = SafeMonitor(Performance.Monitor.TimeProcess) * 1000.0;
        var physicsMs = SafeMonitor(Performance.Monitor.TimePhysicsProcess) * 1000.0;
        var memStatic = (long)SafeMonitor(Performance.Monitor.MemoryStatic);
        var memStaticMax = (long)SafeMonitor(Performance.Monitor.MemoryStaticMax);
        var objectCount = (long)SafeMonitor(Performance.Monitor.ObjectCount);
        var nodeCount = (long)SafeMonitor(Performance.Monitor.ObjectNodeCount);
        var orphanNodeCount = (long)SafeMonitor(Performance.Monitor.ObjectOrphanNodeCount);
        var drawCalls = (long)SafeMonitor(Performance.Monitor.RenderTotalDrawCallsInFrame);
        var videoMem = (long)SafeMonitor(Performance.Monitor.RenderVideoMemUsed);

        var gcHeapBytes = GC.GetTotalMemory(forceFullCollection: false);
        var gcGen0 = GC.CollectionCount(0);
        var gcGen1 = GC.CollectionCount(1);
        var gcGen2 = GC.CollectionCount(2);
        long workingSetBytes = 0;
        try
        {
            using var proc = Process.GetCurrentProcess();
            workingSetBytes = proc.WorkingSet64;
        }
        catch { }

        var isPaused = false;
        try
        {
            isPaused = BridgeRuntimeNode.GetSceneTreeOnMainThread()?.Paused ?? false;
        }
        catch { }

        PerfBaseline? activeBaseline;
        lock (_baselineLock)
        {
            if (resetBaseline)
            {
                _baseline = new PerfBaseline(
                    now, orphanNodeCount, nodeCount, objectCount, memStatic, gcHeapBytes, workingSetBytes);
            }

            activeBaseline = _baseline;
        }

        Dictionary<string, object?>? delta = null;
        if (diffBaseline && activeBaseline is not null)
        {
            delta = new Dictionary<string, object?>
            {
                ["elapsed_ms"] = (long)(now - activeBaseline.TimestampUtc).TotalMilliseconds,
                ["orphan_node_delta"] = orphanNodeCount - activeBaseline.OrphanNodeCount,
                ["node_delta"] = nodeCount - activeBaseline.NodeCount,
                ["object_delta"] = objectCount - activeBaseline.ObjectCount,
                ["memory_static_delta_bytes"] = memStatic - activeBaseline.MemoryStaticBytes,
                ["gc_heap_delta_bytes"] = gcHeapBytes - activeBaseline.GcHeapBytes,
                ["working_set_delta_bytes"] = workingSetBytes - activeBaseline.WorkingSetBytes
            };
        }

        return new Dictionary<string, object?>
        {
            ["timestamp_utc"] = now.ToString("O"),
            ["fps"] = Math.Round(fps, 2),
            ["process_ms"] = Math.Round(processMs, 3),
            ["physics_ms"] = Math.Round(physicsMs, 3),
            ["memory_static_bytes"] = memStatic,
            ["memory_static_max_bytes"] = memStaticMax,
            ["object_count"] = objectCount,
            ["node_count"] = nodeCount,
            ["orphan_node_count"] = orphanNodeCount,
            ["draw_calls"] = drawCalls,
            ["video_mem_bytes"] = videoMem,
            ["gc_heap_bytes"] = gcHeapBytes,
            ["gc_gen0"] = gcGen0,
            ["gc_gen1"] = gcGen1,
            ["gc_gen2"] = gcGen2,
            ["working_set_bytes"] = workingSetBytes,
            ["is_paused"] = isPaused,
            ["baseline_set"] = activeBaseline is not null,
            ["baseline_timestamp_utc"] = activeBaseline?.TimestampUtc.ToString("O"),
            ["delta"] = delta
        };
    }

    private static double SafeMonitor(Performance.Monitor monitor)
    {
        try
        {
            return Performance.GetMonitor(monitor);
        }
        catch
        {
            return 0.0;
        }
    }
}
