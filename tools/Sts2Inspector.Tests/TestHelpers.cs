using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Reflection.Emit;
using System.Runtime.Loader;
using System.Security.Cryptography;
using System.Text;
using Xunit;

namespace Sts2Inspector.Tests;

[CollectionDefinition("ConsoleCapture", DisableParallelization = true)]
public sealed class ConsoleCaptureCollection { }

internal sealed class TempDir : IDisposable
{
    public string Path { get; }

    public TempDir(string prefix = "sts2_inspector_test")
    {
        Path = System.IO.Path.Combine(System.IO.Path.GetTempPath(), $"{prefix}_{Guid.NewGuid():N}");
        Directory.CreateDirectory(Path);
    }

    public string Combine(params string[] parts)
    {
        var all = new string[parts.Length + 1];
        all[0] = Path;
        Array.Copy(parts, 0, all, 1, parts.Length);
        string full = System.IO.Path.Combine(all);
        string? dir = System.IO.Path.GetDirectoryName(full);
        if (!string.IsNullOrEmpty(dir)) Directory.CreateDirectory(dir);
        return full;
    }

    public void Dispose()
    {
        try
        {
            if (Directory.Exists(Path))
            {
                Directory.Delete(Path, recursive: true);
            }
        }
        catch
        {
            // Best-effort cleanup on Windows if a file handle is still finalizing
        }
    }
}

internal static class ConsoleCapture
{
    public static (int ExitCode, string StdOut, string StdErr) Run(Func<int> action)
    {
        var origOut = Console.Out;
        var origErr = Console.Error;
        using var outWriter = new StringWriter();
        using var errWriter = new StringWriter();
        Console.SetOut(outWriter);
        Console.SetError(errWriter);
        try
        {
            int code = action();
            outWriter.Flush();
            errWriter.Flush();
            return (code, outWriter.ToString(), errWriter.ToString());
        }
        finally
        {
            Console.SetOut(origOut);
            Console.SetError(origErr);
        }
    }
}

/// <summary>
/// Pure-C# synthetic Godot GDPC v2 and v3 PCK archive builder for game-free unit testing.
/// </summary>
internal static class SyntheticPckBuilder
{
    private const uint MagicGdpc = 0x43504447u; // "GDPC"

    public static string WritePckV2(
        string path,
        IEnumerable<(string Path, byte[] Data, uint EntryFlags)> entries,
        uint packFlags = 0x2u, // PackRelFileBaseFlag
        uint engineMajor = 4,
        uint engineMinor = 3,
        uint enginePatch = 0)
    {
        var list = entries.ToList();
        using var ms = new MemoryStream();
        using var bw = new BinaryWriter(ms, Encoding.UTF8, leaveOpen: true);

        // Header: magic(4), packVersion(4), major(4), minor(4), patch(4), packFlags(4), fileBase(8), reserved[16](64)
        bw.Write(MagicGdpc);
        bw.Write(2u);
        bw.Write(engineMajor);
        bw.Write(engineMinor);
        bw.Write(enginePatch);
        bw.Write(packFlags);
        long fileBasePos = ms.Position;
        bw.Write(0UL); // placeholder fileBase
        for (int i = 0; i < 16; i++) bw.Write(0u);

        // Directory starts immediately after reserved uint32s
        bw.Write((uint)list.Count);
        var relOffsetPositions = new List<long>(list.Count);
        foreach (var (entryPath, data, entryFlags) in list)
        {
            byte[] pathBytes = Encoding.UTF8.GetBytes(entryPath);
            int paddedLen = (pathBytes.Length + 3) & ~3;
            byte[] padded = new byte[paddedLen];
            Buffer.BlockCopy(pathBytes, 0, padded, 0, pathBytes.Length);

            bw.Write((uint)padded.Length);
            bw.Write(padded);
            relOffsetPositions.Add(ms.Position);
            bw.Write(0UL); // placeholder relOffset
            bw.Write((ulong)data.Length);
            bw.Write(MD5.HashData(data));
            bw.Write(entryFlags);
        }

        // Pad fileBase to 16-byte boundary
        while ((ms.Position & 15) != 0) bw.Write((byte)0);
        long fileBase = ms.Position;

        var dataOffsets = new List<ulong>(list.Count);
        foreach (var (_, data, _) in list)
        {
            dataOffsets.Add((ulong)(ms.Position - fileBase));
            bw.Write(data);
            while ((ms.Position & 15) != 0) bw.Write((byte)0);
        }

        // Patch fileBase & entry relative offsets
        ms.Position = fileBasePos;
        bw.Write((ulong)fileBase);
        for (int i = 0; i < list.Count; i++)
        {
            ms.Position = relOffsetPositions[i];
            bw.Write(dataOffsets[i]);
        }

        bw.Flush();
        File.WriteAllBytes(path, ms.ToArray());
        return path;
    }

    public static string WritePckV3(
        string path,
        IEnumerable<(string Path, byte[] Data, uint EntryFlags)> entries,
        uint packFlags = 0u,
        uint engineMajor = 4,
        uint engineMinor = 5,
        uint enginePatch = 1)
    {
        var list = entries.ToList();
        using var ms = new MemoryStream();
        using var bw = new BinaryWriter(ms, Encoding.UTF8, leaveOpen: true);

        // Header: magic(4), packVersion(4), major(4), minor(4), patch(4), packFlags(4), fileBase(8), dirOff(8), reserved[16](64)
        bw.Write(MagicGdpc);
        bw.Write(3u);
        bw.Write(engineMajor);
        bw.Write(engineMinor);
        bw.Write(enginePatch);
        bw.Write(packFlags);
        long fileBasePos = ms.Position;
        bw.Write(0UL); // placeholder fileBase
        long dirOffPos = ms.Position;
        bw.Write(0UL); // placeholder dirOff
        for (int i = 0; i < 16; i++) bw.Write(0u);

        while ((ms.Position & 15) != 0) bw.Write((byte)0);
        long fileBase = ms.Position;

        var relOffsets = new List<ulong>(list.Count);
        foreach (var (_, data, _) in list)
        {
            relOffsets.Add((ulong)(ms.Position - fileBase));
            bw.Write(data);
            while ((ms.Position & 15) != 0) bw.Write((byte)0);
        }

        long dirOff = ms.Position;
        bw.Write((uint)list.Count);
        for (int i = 0; i < list.Count; i++)
        {
            var (entryPath, data, entryFlags) = list[i];
            byte[] pathBytes = Encoding.UTF8.GetBytes(entryPath);
            int paddedLen = (pathBytes.Length + 3) & ~3;
            byte[] padded = new byte[paddedLen];
            Buffer.BlockCopy(pathBytes, 0, padded, 0, pathBytes.Length);

            bw.Write((uint)padded.Length);
            bw.Write(padded);
            bw.Write(relOffsets[i]);
            bw.Write((ulong)data.Length);
            bw.Write(MD5.HashData(data));
            bw.Write(entryFlags);
        }

        // Patch fileBase and dirOff
        ms.Position = fileBasePos;
        bw.Write((ulong)fileBase);
        ms.Position = dirOffPos;
        bw.Write((ulong)dirOff);

        bw.Flush();
        File.WriteAllBytes(path, ms.ToArray());
        return path;
    }

    public static byte[] Utf8(string text) => Encoding.UTF8.GetBytes(text);

    public static byte[] Utf8NulPadded(string text, int trailingNuls = 4)
    {
        byte[] raw = Encoding.UTF8.GetBytes(text);
        byte[] padded = new byte[raw.Length + trailingNuls];
        Buffer.BlockCopy(raw, 0, padded, 0, raw.Length);
        return padded;
    }
}

/// <summary>
/// Collectible AssemblyLoadContext for loading synthetic PersistedAssemblyBuilder DLLs
/// so dependent synthetic mod assemblies can reference real compiled types/members.
/// </summary>
internal sealed class TestAssemblyLoadContext : AssemblyLoadContext
{
    private readonly Dictionary<string, string> _knownPaths = new(StringComparer.OrdinalIgnoreCase);

    public TestAssemblyLoadContext() : base(isCollectible: true) { }

    public Assembly LoadAssemblyFile(string path)
    {
        string full = Path.GetFullPath(path);
        var asm = LoadFromAssemblyPath(full);
        string? name = asm.GetName().Name;
        if (!string.IsNullOrEmpty(name))
        {
            _knownPaths[name] = full;
        }
        return asm;
    }

    protected override Assembly? Load(AssemblyName assemblyName)
    {
        if (!string.IsNullOrEmpty(assemblyName.Name) && _knownPaths.TryGetValue(assemblyName.Name, out var path))
        {
            return LoadFromAssemblyPath(path);
        }
        return null;
    }
}

internal static class EmitHelpers
{
    public static void EmitDefaultCtor(TypeBuilder tb, ConstructorInfo? baseCtor = null)
    {
        var ctor = tb.DefineConstructor(
            MethodAttributes.Public | MethodAttributes.HideBySig | MethodAttributes.SpecialName | MethodAttributes.RTSpecialName,
            CallingConventions.Standard,
            Type.EmptyTypes);
        var il = ctor.GetILGenerator();
        il.Emit(OpCodes.Ldarg_0);
        il.Emit(OpCodes.Call, baseCtor ?? typeof(object).GetConstructor(Type.EmptyTypes)!);
        il.Emit(OpCodes.Ret);
    }

    public static void EmitReturnDefault(MethodBuilder mb, Type returnType)
    {
        var il = mb.GetILGenerator();
        if (returnType == typeof(void))
        {
            il.Emit(OpCodes.Ret);
            return;
        }
        if (returnType == typeof(int) || returnType == typeof(bool))
        {
            il.Emit(OpCodes.Ldc_I4_0);
            il.Emit(OpCodes.Ret);
            return;
        }
        if (returnType == typeof(string) || !returnType.IsValueType)
        {
            il.Emit(OpCodes.Ldnull);
            il.Emit(OpCodes.Ret);
            return;
        }
        var local = il.DeclareLocal(returnType);
        il.Emit(OpCodes.Ldloca_S, local);
        il.Emit(OpCodes.Initobj, returnType);
        il.Emit(OpCodes.Ldloc, local);
        il.Emit(OpCodes.Ret);
    }
}
