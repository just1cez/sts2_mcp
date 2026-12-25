using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Reflection.Metadata;
using System.Reflection.Metadata.Ecma335;
using System.Reflection.PortableExecutable;
using System.Text.Encodings.Web;
using System.Text.Json;
using System.Text.RegularExpressions;

namespace Sts2Inspector;

internal static class CallGraph
{
    private static readonly Regex AsyncStateMachineRegex = new(@"^(.+)\+<([^>]+)>d__\d+(?:`\d+)?$", RegexOptions.Compiled);
    private static readonly Regex LambdaMethodRegex = new(@"^<([^>]+)>b__\d+", RegexOptions.Compiled);
    private static readonly Regex LocalFunctionRegex = new(@"^<([^>]+)>g__", RegexOptions.Compiled);

    public static int Run(string dllPath, string[] args)
    {
        string direction = "both";
        int maxDepth = 2;
        int maxNodes = 100;
        bool asJson = false;
        var rootQueries = new List<string>();

        for (int i = 0; i < args.Length; i++)
        {
            if (args[i] == "--direction" && i + 1 < args.Length)
            {
                direction = args[i + 1].Trim().ToLowerInvariant();
                i++;
            }
            else if (args[i] == "--depth" && i + 1 < args.Length && int.TryParse(args[i + 1], out var d))
            {
                maxDepth = Math.Clamp(d, 1, 6);
                i++;
            }
            else if (args[i] == "--max" && i + 1 < args.Length && int.TryParse(args[i + 1], out var m))
            {
                maxNodes = Math.Clamp(m, 1, 2000);
                i++;
            }
            else if (args[i] == "--json")
            {
                asJson = true;
            }
            else if (!args[i].StartsWith("--", StringComparison.Ordinal))
            {
                foreach (var part in args[i].Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries))
                {
                    rootQueries.Add(part);
                }
            }
        }

        if (rootQueries.Count == 0)
        {
            Console.Error.WriteLine("Usage: Sts2Inspector [--dll <path>] callgraph <Type::Method> [--direction callers|callees|both] [--depth 2] [--max 100]");
            return 1;
        }
        if (direction is not ("callers" or "callees" or "both"))
        {
            Console.Error.WriteLine($"Invalid --direction '{direction}'. Expected: callers, callees, or both.");
            return 1;
        }

        var (calleesMap, callersMap, allMethods) = BuildCallIndex(dllPath);

        // Resolve root query/queries against allMethods (exact match, then suffix/contains match)
        var resolvedRoots = new List<string>();
        foreach (var q in rootQueries)
        {
            var matched = ResolveRootMethods(allMethods, q);
            if (matched.Count == 0)
            {
                Console.Error.WriteLine($"No methods matched '{q}' in {Path.GetFileName(dllPath)}.");
            }
            else
            {
                foreach (var m in matched)
                {
                    if (!resolvedRoots.Contains(m, StringComparer.Ordinal))
                    {
                        resolvedRoots.Add(m);
                    }
                }
            }
        }

        if (resolvedRoots.Count == 0)
        {
            return 1;
        }

        var callerEdges = direction is "callers" or "both"
            ? Traverse(resolvedRoots, callersMap, maxDepth, maxNodes)
            : new List<(int Depth, string From, string To)>();

        var calleeEdges = direction is "callees" or "both"
            ? Traverse(resolvedRoots, calleesMap, maxDepth, maxNodes)
            : new List<(int Depth, string From, string To)>();

        if (asJson)
        {
            var payload = new
            {
                dll_path = Path.GetFullPath(dllPath),
                roots = resolvedRoots,
                direction,
                depth = maxDepth,
                max = maxNodes,
                callers = callerEdges.Select(e => new { depth = e.Depth, caller = e.To, target = e.From }),
                callees = calleeEdges.Select(e => new { depth = e.Depth, caller = e.From, callee = e.To })
            };
            Console.WriteLine(JsonSerializer.Serialize(payload, new JsonSerializerOptions
            {
                WriteIndented = true,
                Encoder = JavaScriptEncoder.UnsafeRelaxedJsonEscaping
            }));
            return 0;
        }

        Console.WriteLine($"=== CallGraph ({direction}, depth={maxDepth}, max={maxNodes}) ===");
        Console.WriteLine($"Roots ({resolvedRoots.Count}): {string.Join(", ", resolvedRoots.Take(10))}{(resolvedRoots.Count > 10 ? " ..." : "")}");

        if (direction is "callers" or "both")
        {
            Console.WriteLine($"--- Callers (incoming: {callerEdges.Count} edge(s)) ---");
            foreach (var e in callerEdges)
            {
                string indent = new string(' ', e.Depth * 2);
                Console.WriteLine($"{indent}[d{e.Depth}] {e.To} -> {e.From}");
            }
        }

        if (direction is "callees" or "both")
        {
            Console.WriteLine($"--- Callees (outgoing: {calleeEdges.Count} edge(s)) ---");
            foreach (var e in calleeEdges)
            {
                string indent = new string(' ', e.Depth * 2);
                Console.WriteLine($"{indent}[d{e.Depth}] {e.From} -> {e.To}");
            }
        }

        return 0;
    }

    private static (
        Dictionary<string, HashSet<string>> Callees,
        Dictionary<string, HashSet<string>> Callers,
        HashSet<string> AllMethods)
        BuildCallIndex(string dllPath)
    {
        var callees = new Dictionary<string, HashSet<string>>(StringComparer.Ordinal);
        var callers = new Dictionary<string, HashSet<string>>(StringComparer.Ordinal);
        var allMethods = new HashSet<string>(StringComparer.Ordinal);
        var tokenCache = new Dictionary<int, string>();

        using var fs = File.OpenRead(dllPath);
        using var peReader = new PEReader(fs);
        var md = peReader.GetMetadataReader();

        foreach (var typeHandle in md.TypeDefinitions)
        {
            var typeDef = md.GetTypeDefinition(typeHandle);
            string rawTypeName = IlHelper.GetTypeName(md, typeDef);

            foreach (var methodHandle in typeDef.GetMethods())
            {
                var methodDef = md.GetMethodDefinition(methodHandle);
                string rawMethodName = md.GetString(methodDef.Name);
                string logicalCaller = NormalizeLogicalMethod(rawTypeName, rawMethodName);
                allMethods.Add(logicalCaller);

                if (methodDef.RelativeVirtualAddress == 0) continue;

                var body = peReader.GetMethodBody(methodDef.RelativeVirtualAddress);
                var il = body.GetILBytes();
                if (il == null) continue;

                foreach (var token in IlHelper.ScanCallTokens(il))
                {
                    if (!tokenCache.TryGetValue(token, out var target))
                    {
                        target = ResolveCallTarget(md, token);
                        tokenCache[token] = target;
                    }
                    if (string.IsNullOrEmpty(target) || target == logicalCaller) continue;

                    // Fold compiler-generated async state machine MoveNext / lambda stubs into logical parent
                    if (IsCompilerNoiseTarget(target)) continue;

                    if (!callees.TryGetValue(logicalCaller, out var outSet))
                    {
                        outSet = new HashSet<string>(StringComparer.Ordinal);
                        callees[logicalCaller] = outSet;
                    }
                    outSet.Add(target);

                    if (!callers.TryGetValue(target, out var inSet))
                    {
                        inSet = new HashSet<string>(StringComparer.Ordinal);
                        callers[target] = inSet;
                    }
                    inSet.Add(logicalCaller);
                }
            }
        }

        return (callees, callers, allMethods);
    }

    private static string NormalizeLogicalMethod(string typeName, string methodName)
    {
        // Fold `<Foo>d__12::MoveNext` (including generic `<Foo>d__12`1`) into `DeclaringType::Foo` so async methods have true edges!
        var smMatch = AsyncStateMachineRegex.Match(typeName);
        if (smMatch.Success && methodName == "MoveNext")
        {
            return $"{smMatch.Groups[1].Value}::{smMatch.Groups[2].Value}";
        }

        // Fold display-class lambdas (`DeclaringType+<>c::<Foo>b__1_0`), instance lambdas (`DeclaringType::<Foo>b__1_0`),
        // and local functions (`DeclaringType::<Foo>g__Helper|1_0`) into `DeclaringType::Foo`
        int plusIdx = typeName.IndexOf("+<>", StringComparison.Ordinal);
        string ownerType = plusIdx > 0 ? typeName[..plusIdx] : typeName;

        var lm = LambdaMethodRegex.Match(methodName);
        if (lm.Success)
        {
            return $"{ownerType}::{lm.Groups[1].Value}";
        }

        var lf = LocalFunctionRegex.Match(methodName);
        if (lf.Success)
        {
            return $"{ownerType}::{lf.Groups[1].Value}";
        }

        return $"{typeName}::{methodName}";
    }

    private static bool IsCompilerNoiseTarget(string target)
    {
        return target.StartsWith("System.Runtime.", StringComparison.Ordinal) ||
               target.StartsWith("System.Threading.Tasks.", StringComparison.Ordinal) ||
               target.StartsWith("System.Collections.", StringComparison.Ordinal) ||
               target.StartsWith("System.Linq.", StringComparison.Ordinal) ||
               target.StartsWith("System.Object::", StringComparison.Ordinal) ||
               target.StartsWith("System.IDisposable::", StringComparison.Ordinal) ||
               target.StartsWith("System.Nullable", StringComparison.Ordinal) ||
               target.StartsWith("System.ValueType::", StringComparison.Ordinal) ||
               target.StartsWith("System.Action", StringComparison.Ordinal) ||
               target.StartsWith("System.Func", StringComparison.Ordinal) ||
               target.StartsWith("<Generic>::", StringComparison.Ordinal) ||
               target.Contains("+<", StringComparison.Ordinal);
    }

    private static string ResolveCallTarget(MetadataReader md, int token)
    {
        try
        {
            var handle = MetadataTokens.EntityHandle(token);
            switch (handle.Kind)
            {
                case HandleKind.MethodDefinition:
                {
                    var m = md.GetMethodDefinition((MethodDefinitionHandle)handle);
                    var t = md.GetTypeDefinition(m.GetDeclaringType());
                    return NormalizeLogicalMethod(IlHelper.GetTypeName(md, t), md.GetString(m.Name));
                }
                case HandleKind.MemberReference:
                {
                    var mr = md.GetMemberReference((MemberReferenceHandle)handle);
                    if (mr.GetKind() != MemberReferenceKind.Method) return "";
                    string parent = mr.Parent.Kind switch
                    {
                        HandleKind.TypeReference => IlHelper.FormatTypeRef(md, (TypeReferenceHandle)mr.Parent),
                        HandleKind.TypeDefinition => IlHelper.GetTypeName(md, md.GetTypeDefinition((TypeDefinitionHandle)mr.Parent)),
                        HandleKind.TypeSpecification => DecodeTypeSpecOuterName(md, (TypeSpecificationHandle)mr.Parent),
                        _ => ""
                    };
                    if (string.IsNullOrEmpty(parent)) return "";
                    return NormalizeLogicalMethod(parent, md.GetString(mr.Name));
                }
                case HandleKind.MethodSpecification:
                {
                    var ms = md.GetMethodSpecification((MethodSpecificationHandle)handle);
                    return ResolveCallTarget(md, MetadataTokens.GetToken(ms.Method));
                }
                default:
                    return "";
            }
        }
        catch
        {
            return "";
        }
    }

    private static string DecodeTypeSpecOuterName(MetadataReader md, TypeSpecificationHandle handle)
    {
        try
        {
            var ts = md.GetTypeSpecification(handle);
            var blob = md.GetBlobReader(ts.Signature);
            // ELEMENT_TYPE_GENERICINST (0x15), followed by CLASS (0x12) or VALUETYPE (0x11), followed by TypeDefOrRef coded index
            byte lead = blob.ReadByte();
            if (lead == 0x15)
            {
                _ = blob.ReadByte(); // class/valuetype
                var typeHandle = blob.ReadTypeHandle();
                if (typeHandle.Kind == HandleKind.TypeDefinition)
                    return IlHelper.GetTypeName(md, md.GetTypeDefinition((TypeDefinitionHandle)typeHandle));
                if (typeHandle.Kind == HandleKind.TypeReference)
                    return IlHelper.FormatTypeRef(md, (TypeReferenceHandle)typeHandle);
            }
        }
        catch { /* ignore malformed TypeSpec */ }
        return "";
    }

    private static List<string> ResolveRootMethods(HashSet<string> allMethods, string query)
    {
        var exact = allMethods.Where(m => m.Equals(query, StringComparison.OrdinalIgnoreCase)).OrderBy(m => m).ToList();
        if (exact.Count > 0) return exact;

        int sep = query.IndexOf("::", StringComparison.Ordinal);
        if (sep > 0)
        {
            string typeQ = query[..sep];
            string methodQ = query[(sep + 2)..];
            var suffixMatches = allMethods.Where(m =>
            {
                int ms = m.IndexOf("::", StringComparison.Ordinal);
                if (ms <= 0) return false;
                string mt = m[..ms];
                string mm = m[(ms + 2)..];
                bool typeOk = mt.Equals(typeQ, StringComparison.OrdinalIgnoreCase) ||
                              mt.EndsWith("." + typeQ, StringComparison.OrdinalIgnoreCase) ||
                              mt.EndsWith("+" + typeQ, StringComparison.OrdinalIgnoreCase);
                bool methOk = mm.Equals(methodQ, StringComparison.OrdinalIgnoreCase);
                return typeOk && methOk;
            }).OrderBy(m => m).ToList();
            if (suffixMatches.Count > 0) return suffixMatches;
        }

        // Fallback: substring match capped to avoid explosion
        return allMethods
            .Where(m => m.Contains(query, StringComparison.OrdinalIgnoreCase))
            .OrderBy(m => m)
            .Take(20)
            .ToList();
    }

    private static List<(int Depth, string From, string To)> Traverse(
        List<string> roots,
        Dictionary<string, HashSet<string>> adj,
        int maxDepth,
        int maxEdges)
    {
        var edges = new List<(int Depth, string From, string To)>();
        var visited = new HashSet<string>(roots, StringComparer.Ordinal);
        var queue = new Queue<(string Node, int Depth)>();
        foreach (var r in roots)
        {
            queue.Enqueue((r, 0));
        }

        while (queue.Count > 0 && edges.Count < maxEdges)
        {
            var (node, depth) = queue.Dequeue();
            if (depth >= maxDepth) continue;
            if (!adj.TryGetValue(node, out var neighbors)) continue;

            foreach (var next in neighbors.OrderBy(x => x, StringComparer.Ordinal))
            {
                edges.Add((depth + 1, node, next));
                if (edges.Count >= maxEdges) break;

                if (visited.Add(next))
                {
                    queue.Enqueue((next, depth + 1));
                }
            }
        }

        return edges;
    }
}
