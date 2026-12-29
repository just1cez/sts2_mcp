using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Reflection.Metadata;
using System.Reflection.Metadata.Ecma335;
using System.Reflection.PortableExecutable;
using ICSharpCode.Decompiler;
using ICSharpCode.Decompiler.CSharp;
using ICSharpCode.Decompiler.Metadata;
using ICSharpCode.Decompiler.TypeSystem;
using Sts2Inspector;

if (args.Length == 0 || args[0] is "-h" or "--help")
{
    PrintUsage();
    return 0;
}

string? dllPath = null;
string? pckPath = null;
string? sts2OverridePath = null;
int argIndex = 0;

// Parse leading global options: --dll <path>, --pck <path>, or positional <file.dll> / <file.pck>
while (argIndex < args.Length)
{
    if (args[argIndex] == "--dll" && argIndex + 1 < args.Length)
    {
        dllPath = args[argIndex + 1];
        argIndex += 2;
    }
    else if (args[argIndex] == "--pck" && argIndex + 1 < args.Length)
    {
        pckPath = args[argIndex + 1];
        argIndex += 2;
    }
    else if (args[argIndex] == "--sts2" && argIndex + 1 < args.Length)
    {
        sts2OverridePath = args[argIndex + 1];
        argIndex += 2;
    }
    else if (argIndex == 0 && args[0].EndsWith(".dll", StringComparison.OrdinalIgnoreCase) && File.Exists(args[0]))
    {
        dllPath = args[0];
        argIndex = 1;
    }
    else if (argIndex == 0 && args[0].EndsWith(".pck", StringComparison.OrdinalIgnoreCase) && File.Exists(args[0]))
    {
        pckPath = args[0];
        argIndex = 1;
    }
    else
    {
        break;
    }
}

if (argIndex >= args.Length)
{
    PrintUsage();
    return 1;
}

string mode = args[argIndex].ToLowerInvariant();
string[] rawRest = args.Skip(argIndex + 1).ToArray();

// Also allow --pck / --sts2 / --dll after the mode for ergonomic invocation
var restList = new List<string>(rawRest.Length);
for (int i = 0; i < rawRest.Length; i++)
{
    if (rawRest[i] == "--pck" && i + 1 < rawRest.Length)
    {
        pckPath = rawRest[i + 1];
        i++;
    }
    else if (rawRest[i] == "--sts2" && i + 1 < rawRest.Length)
    {
        sts2OverridePath = rawRest[i + 1];
        i++;
    }
    else if (rawRest[i] == "--dll" && i + 1 < rawRest.Length)
    {
        dllPath = rawRest[i + 1];
        i++;
    }
    else
    {
        restList.Add(rawRest[i]);
    }
}
string[] rest = restList.ToArray();

// 1. Godot PCK audit mode (auto-discovers target/base PCKs and optionally inspects a mod DLL)
if (mode is "pck-audit" or "pck_audit")
{
    try
    {
        return PckAuditor.Run(pckPath, dllPath, rest);
    }
    catch (Exception ex)
    {
        Console.Error.WriteLine($"pck-audit error: {ex.Message}");
        return 1;
    }
}

// 1b. Godot PCK inspection modes (do not require sts2.dll)
if (mode is "pck-list" or "pck-search" or "pck-read" or "pck-loc")
{
    string? resolvedPck = pckPath ?? Discovery.DiscoverDefaultPckPath();
    if (string.IsNullOrWhiteSpace(resolvedPck) || !File.Exists(resolvedPck))
    {
        Console.Error.WriteLine($"PCK archive not found: {resolvedPck ?? "(auto-discovery failed)"}");
        Console.Error.WriteLine("Set STS2_PCK or STS2_GAME_DIR, or pass --pck <path-to-archive.pck>.");
        return 1;
    }

    try
    {
        return mode switch
        {
            "pck-list" => PckCommands.RunList(resolvedPck, rest),
            "pck-search" => PckCommands.RunSearch(resolvedPck, rest),
            "pck-read" => PckCommands.RunRead(resolvedPck, rest),
            "pck-loc" => PckCommands.RunLoc(resolvedPck, rest),
            _ => 1
        };
    }
    catch (Exception ex)
    {
        Console.Error.WriteLine($"PCK error: {ex.Message}");
        return 1;
    }
}

// 2. Offline Mod API-drift & Harmony patch verifier
if (mode is "api-check" or "api_check")
{
    string? modDll = rest.FirstOrDefault(a => !a.StartsWith("--", StringComparison.Ordinal));
    string? gameDll = sts2OverridePath;

    if (string.IsNullOrWhiteSpace(modDll))
    {
        // Support `Sts2Inspector --dll <mod.dll> api-check [--sts2 <sts2.dll>]`
        modDll = dllPath;
        gameDll ??= Discovery.DiscoverDefaultDllPath();
    }
    else
    {
        // Support `Sts2Inspector api-check <mod.dll> [--sts2 <sts2.dll>]`
        // and `Sts2Inspector --dll <sts2.dll> api-check <mod.dll>`
        gameDll ??= !string.IsNullOrWhiteSpace(dllPath) && !string.Equals(dllPath, modDll, StringComparison.OrdinalIgnoreCase)
            ? dllPath
            : Discovery.DiscoverDefaultDllPath();
    }

    if (string.IsNullOrWhiteSpace(modDll))
    {
        Console.Error.WriteLine("Usage: Sts2Inspector api-check <mod.dll> [--sts2 <sts2.dll>]");
        return 1;
    }
    if (string.IsNullOrWhiteSpace(gameDll))
    {
        Console.Error.WriteLine("Could not locate sts2.dll. Set STS2_DLL or STS2_GAME_DIR, or pass --sts2 <path>.");
        return 1;
    }

    try
    {
        return ApiChecker.Run(modDll, gameDll);
    }
    catch (Exception ex)
    {
        Console.Error.WriteLine($"api-check error: {ex.Message}");
        return 1;
    }
}

// 2b. Offline .NET Assembly semantic diff & mod impact analyzer
if (mode is "diff")
{
    try
    {
        return AssemblyDiffer.Run(rest, dllPath);
    }
    catch (Exception ex)
    {
        Console.Error.WriteLine($"diff error: {ex.Message}");
        return 1;
    }
}

// 3. .NET Assembly inspection modes
dllPath ??= Discovery.DiscoverDefaultDllPath();
if (string.IsNullOrWhiteSpace(dllPath) || !File.Exists(dllPath))
{
    Console.Error.WriteLine($"DLL not found: {dllPath ?? "(auto-discovery failed)"}");
    Console.Error.WriteLine("Set STS2_DLL or STS2_GAME_DIR, or pass --dll <path-to-sts2.dll>.");
    return 1;
}

string pattern = ExtractFirstPositional(rest);

switch (mode)
{
    case "find":
        RunFind(dllPath, pattern, rest.Any(a => a == "--all"), sts2OverridePath);
        return 0;
    case "subclasses":
        RunSubclasses(dllPath, pattern, sts2OverridePath);
        return 0;
    case "members":
    case "methods":
        RunMembers(dllPath, SplitTargets(rest), sts2OverridePath);
        return 0;
    case "decompile":
        RunDecompile(dllPath, SplitTargets(rest), sts2OverridePath);
        return 0;
    case "strings":
        RunSearchStrings(dllPath, pattern, ParseMaxArg(rest, 200));
        return 0;
    case "refs":
        RunSearchRefsBatch(dllPath, rest);
        return 0;
    case "callgraph":
        return CallGraph.Run(dllPath, rest);
    default:
        Console.Error.WriteLine($"Unknown mode: {mode}");
        PrintUsage();
        return 1;
}

static void PrintUsage()
{
    Console.WriteLine("""
    Sts2Inspector - Offline .NET assembly, Mod API-drift & Godot PCK inspection CLI for Slay the Spire 2

    Usage:
      Sts2Inspector [dllPath | --dll <path>] <mode> <args...>
      Sts2Inspector [--pck <path>] <pck-mode> <args...>

    Assembly Modes:
      find <pattern> [--all]                     List types whose FullName contains <pattern>
      subclasses <baseTypeName>                  List types inheriting from or implementing <baseTypeName>
      members <typeName...>                      Dump base types, attrs, fields, props, events, ctors, methods (supports comma/space batch)
      decompile <typeOrMember...>                Decompile type(s) or `Namespace.Type::Member` (supports comma/space batch)
      strings <pattern> [max=200]                Search IL ldstr string literals matching <pattern>
      refs <pattern...> [max=200]                Search IL member/method references (supports comma/space batch)
      callgraph <Type::Method> [options]         Traverse IL call graph (--direction callers|callees|both --depth 2 --max 100 [--json])
      api-check <mod.dll> [--sts2 <sts2.dll>]    Verify mod TypeRef/MemberRef & [HarmonyPatch] targets against sts2.dll (JSON)
      diff <old.dll> <new.dll> [options]         Compare .NET API surfaces & mod impact (--namespace, --filter, --mod, --include-private, --json, --max 200)

    Godot PCK Asset Modes (GDPC v1/v2/v3, standalone & embedded):
      pck-list [pattern] [max=200]               List virtual res:// paths and byte sizes in a .pck archive
      pck-search <pattern> [--ext ...] [max=100] Search text files inside .pck without extracting (--ext .json,.tscn,.gdshader)
      pck-read <res_path> [max_chars=40000]      Read a text/JSON/scene asset directly from .pck
      pck-loc <query> [--lang eng] [max=100]     Search localization/<lang>/*.json keys and SmartFormat values
      pck-audit [options]                        Static PCK integrity audit (--pck, --base-pck, --no-base-pck, --dll, --lang, --json, --max 100)

    Auto-discovery: STS2_DLL, STS2_PCK, STS2_GAME_DIR env vars, or Steam library installation.
    """);
}

static string ExtractFirstPositional(string[] rawArgs)
{
    for (int i = 0; i < rawArgs.Length; i++)
    {
        if (rawArgs[i] == "--max" && i + 1 < rawArgs.Length)
        {
            i++;
            continue;
        }
        if (rawArgs[i].StartsWith("--", StringComparison.Ordinal))
            continue;
        return rawArgs[i];
    }
    return "";
}

static string[] SplitTargets(string[] rawArgs)
{
    var result = new List<string>();
    foreach (var arg in rawArgs)
    {
        if (arg.StartsWith("--", StringComparison.Ordinal)) continue;
        foreach (var part in arg.Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries))
        {
            result.Add(part);
        }
    }
    return result.ToArray();
}

static int ParseMaxArg(string[] rawArgs, int defaultMax)
{
    for (int i = 0; i < rawArgs.Length; i++)
    {
        if (rawArgs[i] == "--max" && i + 1 < rawArgs.Length && int.TryParse(rawArgs[i + 1], out var m))
            return Math.Clamp(m, 1, 10000);
    }
    if (rawArgs.Length > 1 && int.TryParse(rawArgs[^1], out var trailing))
        return Math.Clamp(trailing, 1, 10000);
    return defaultMax;
}

static CSharpDecompiler CreateDecompiler(string dllPath, string? sts2OverridePath = null)
{
    var resolver = new UniversalAssemblyResolver(dllPath, false, null);
    var dir = Path.GetDirectoryName(dllPath);
    if (!string.IsNullOrEmpty(dir))
    {
        resolver.AddSearchDirectory(dir);
    }

    string? sts2Path = sts2OverridePath ?? Discovery.DiscoverDefaultDllPath();
    if (!string.IsNullOrEmpty(sts2Path))
    {
        var sts2Dir = Path.GetDirectoryName(sts2Path);
        if (!string.IsNullOrEmpty(sts2Dir) && Directory.Exists(sts2Dir) &&
            !string.Equals(sts2Dir, dir, StringComparison.OrdinalIgnoreCase))
        {
            resolver.AddSearchDirectory(sts2Dir);
        }
    }

    return new CSharpDecompiler(dllPath, resolver, new DecompilerSettings
    {
        ThrowOnAssemblyResolveErrors = false
    });
}

static string FormatType(IType type)
{
    if (type is ParameterizedType pt)
    {
        var args = string.Join(", ", pt.TypeArguments.Select(FormatType));
        return $"{pt.Name}<{args}>";
    }
    if (type is ArrayType at)
    {
        return $"{FormatType(at.ElementType)}[{new string(',', at.Dimensions - 1)}]";
    }
    if (type is ByReferenceType brt)
    {
        return $"ref {FormatType(brt.ElementType)}";
    }
    return type.Name;
}

static void RunFind(string dllPath, string pattern, bool includeGenerated, string? sts2OverridePath = null)
{
    var decompiler = CreateDecompiler(dllPath, sts2OverridePath);
    var types = decompiler.TypeSystem.MainModule.TypeDefinitions;
    foreach (var t in types
        .Where(t => string.IsNullOrEmpty(pattern) || t.FullName.Contains(pattern, StringComparison.OrdinalIgnoreCase))
        .Where(t => includeGenerated || (!t.FullName.Contains('<') && !t.Name.Equals("MethodName") && !t.Name.Equals("PropertyName") && !t.Name.Equals("SignalName")))
        .OrderBy(t => t.FullName, StringComparer.Ordinal))
    {
        Console.WriteLine($"{t.Kind.ToString().ToLowerInvariant(),-9} {t.FullName}");
    }
}

static void RunSubclasses(string dllPath, string basePattern, string? sts2OverridePath = null)
{
    var decompiler = CreateDecompiler(dllPath, sts2OverridePath);
    var types = decompiler.TypeSystem.MainModule.TypeDefinitions;
    var matches = new List<ITypeDefinition>();

    foreach (var t in types)
    {
        bool matched = t.GetAllBaseTypeDefinitions().Any(bt =>
            !bt.Equals(t) &&
            (bt.FullName.Equals(basePattern, StringComparison.OrdinalIgnoreCase) ||
             bt.Name.Equals(basePattern, StringComparison.OrdinalIgnoreCase)));
        if (matched)
        {
            matches.Add(t);
        }
    }

    foreach (var t in matches.OrderBy(t => t.FullName, StringComparer.Ordinal))
    {
        string mod = t.IsAbstract ? "abstract " : t.IsSealed ? "sealed " : "";
        Console.WriteLine($"{mod}{t.Kind.ToString().ToLowerInvariant(),-9} {t.FullName}");
    }
    Console.WriteLine($"--- Total: {matches.Count} ---");
}

static IEnumerable<ITypeDefinition> ResolveTypes(CSharpDecompiler decompiler, string query)
{
    var all = decompiler.TypeSystem.MainModule.TypeDefinitions;
    var exact = all.Where(t =>
        t.FullName.Equals(query, StringComparison.OrdinalIgnoreCase) ||
        t.ReflectionName.Equals(query, StringComparison.OrdinalIgnoreCase)).ToList();
    if (exact.Count > 0) return exact;

    return all.Where(t => t.Name.Equals(query, StringComparison.OrdinalIgnoreCase))
        .OrderBy(t => t.FullName, StringComparer.Ordinal)
        .ToList();
}

static void RunMembers(string dllPath, string[] queries, string? sts2OverridePath = null)
{
    if (queries.Length == 0)
    {
        Console.Error.WriteLine("Please provide at least one type name.");
        return;
    }

    var decompiler = CreateDecompiler(dllPath, sts2OverridePath);
    foreach (var query in queries)
    {
        var matches = ResolveTypes(decompiler, query).ToList();
        if (matches.Count == 0)
        {
            Console.WriteLine($"=== NOT FOUND: {query} ===");
            continue;
        }

        foreach (var t in matches)
        {
            var bases = string.Join(", ", t.DirectBaseTypes.Select(b => b.FullName));
            var attrs = string.Join(", ", t.GetAttributes().Select(a => a.AttributeType.Name));
            Console.WriteLine($"=== {t.Accessibility} {(t.IsStatic ? "static " : "")}{(t.IsAbstract && t.Kind == TypeKind.Class && !t.IsStatic ? "abstract " : "")}{t.Kind.ToString().ToLowerInvariant()} {t.FullName} : {bases} ===");
            if (!string.IsNullOrEmpty(attrs))
                Console.WriteLine($"  ATTRS: [{attrs}]");

            foreach (var nt in t.NestedTypes.OrderBy(x => x.Name))
                Console.WriteLine($"  NESTED: {nt.Accessibility} {nt.Kind.ToString().ToLowerInvariant()} {nt.FullName}");

            foreach (var f in t.Fields.Where(f => !f.Name.StartsWith("<", StringComparison.Ordinal)))
            {
                string mods = $"{(f.IsStatic ? "static " : "")}{(f.IsConst ? "const " : "")}{(f.IsReadOnly ? "readonly " : "")}";
                string val = f.IsConst && f.GetConstantValue() is object cv ? $" = {cv}" : "";
                Console.WriteLine($"  FIELD: {f.Accessibility} {mods}{FormatType(f.ReturnType)} {f.Name}{val}");
            }

            foreach (var p in t.Properties)
            {
                string mods = $"{(p.IsStatic ? "static " : "")}{(p.IsVirtual ? "virtual " : "")}{(p.IsOverride ? "override " : "")}";
                string acc = $"{(p.CanGet ? $"get({p.Getter?.Accessibility}); " : "")}{(p.CanSet ? $"set({p.Setter?.Accessibility}); " : "")}";
                Console.WriteLine($"  PROP: {p.Accessibility} {mods}{FormatType(p.ReturnType)} {p.Name} {{ {acc}}}");
            }

            foreach (var e in t.Events)
            {
                Console.WriteLine($"  EVENT: {e.Accessibility} {(e.IsStatic ? "static " : "")}{FormatType(e.ReturnType)} {e.Name}");
            }

            foreach (var c in t.Methods.Where(m => m.IsConstructor))
            {
                var ps = string.Join(", ", c.Parameters.Select(FormatParam));
                Console.WriteLine($"  CTOR: {c.Accessibility} {(c.IsStatic ? "static " : "")}{t.Name}({ps})");
            }

            foreach (var m in t.Methods.Where(m => !m.IsAccessor && !m.IsConstructor && !m.Name.StartsWith("<", StringComparison.Ordinal)))
            {
                string mods = $"{(m.IsStatic ? "static " : "")}{(m.IsAbstract ? "abstract " : "")}{(m.IsVirtual ? "virtual " : "")}{(m.IsOverride ? "override " : "")}";
                string tparams = m.TypeParameters.Count > 0 ? $"<{string.Join(", ", m.TypeParameters.Select(tp => tp.Name))}>" : "";
                var ps = string.Join(", ", m.Parameters.Select(FormatParam));
                Console.WriteLine($"  METHOD: {m.Accessibility} {mods}{FormatType(m.ReturnType)} {m.Name}{tparams}({ps})");
            }
        }
    }
}

static string FormatParam(IParameter x)
{
    string prefix = x.ReferenceKind switch
    {
        ReferenceKind.Ref => "ref ",
        ReferenceKind.Out => "out ",
        ReferenceKind.In => "in ",
        _ => ""
    };
    string def = x.IsOptional ? $" = {x.GetConstantValue() ?? "default"}" : "";
    return $"{prefix}{FormatType(x.Type)} {x.Name}{def}";
}

static void RunDecompile(string dllPath, string[] targets, string? sts2OverridePath = null)
{
    if (targets.Length == 0)
    {
        Console.Error.WriteLine("Please provide at least one type or Type::Member.");
        return;
    }

    var decompiler = CreateDecompiler(dllPath, sts2OverridePath);
    foreach (var target in targets)
    {
        int sep = target.IndexOf("::", StringComparison.Ordinal);
        if (sep > 0)
        {
            string typeQuery = target[..sep];
            string memberName = target[(sep + 2)..];
            var types = ResolveTypes(decompiler, typeQuery).ToList();
            if (types.Count == 0)
            {
                Console.WriteLine($"// NOT FOUND TYPE: {typeQuery}");
                continue;
            }

            foreach (var t in types)
            {
                var handles = new List<EntityHandle>();
                foreach (var m in t.Methods.Where(m => m.Name.Equals(memberName, StringComparison.OrdinalIgnoreCase)))
                    handles.Add(m.MetadataToken);
                foreach (var p in t.Properties.Where(p => p.Name.Equals(memberName, StringComparison.OrdinalIgnoreCase)))
                    handles.Add(p.MetadataToken);
                foreach (var e in t.Events.Where(e => e.Name.Equals(memberName, StringComparison.OrdinalIgnoreCase)))
                    handles.Add(e.MetadataToken);

                if (handles.Count == 0)
                {
                    Console.WriteLine($"// NOT FOUND MEMBER: {t.FullName}::{memberName}");
                    continue;
                }

                Console.WriteLine($"// ===== {t.FullName}::{memberName} =====");
                Console.WriteLine(decompiler.DecompileAsString(handles));
            }
        }
        else
        {
            var types = ResolveTypes(decompiler, target).ToList();
            if (types.Count == 0)
            {
                try
                {
                    Console.WriteLine(decompiler.DecompileTypeAsString(new FullTypeName(target)));
                }
                catch (Exception ex)
                {
                    Console.Error.WriteLine($"Failed to decompile '{target}': {ex.Message}");
                }
            }
            else
            {
                foreach (var t in types)
                {
                    Console.WriteLine($"// ===== {t.FullName} =====");
                    Console.WriteLine(decompiler.DecompileTypeAsString(t.FullTypeName));
                }
            }
        }
    }
}

static void RunSearchStrings(string dllPath, string pattern, int maxResults)
{
    using var fs = File.OpenRead(dllPath);
    using var peReader = new PEReader(fs);
    var md = peReader.GetMetadataReader();
    int hits = 0;

    foreach (var typeHandle in md.TypeDefinitions)
    {
        var typeDef = md.GetTypeDefinition(typeHandle);
        string typeName = IlHelper.GetTypeName(md, typeDef);

        foreach (var methodHandle in typeDef.GetMethods())
        {
            var methodDef = md.GetMethodDefinition(methodHandle);
            if (methodDef.RelativeVirtualAddress == 0) continue;

            var body = peReader.GetMethodBody(methodDef.RelativeVirtualAddress);
            var il = body.GetILBytes();
            if (il == null) continue;

            foreach (var token in IlHelper.ScanIlTokens(il, opcodeFilter: 0x72)) // ldstr
            {
                try
                {
                    var handle = MetadataTokens.UserStringHandle(token & 0x00FFFFFF);
                    string s = md.GetUserString(handle);
                    if (s.Contains(pattern, StringComparison.OrdinalIgnoreCase))
                    {
                        string methodName = md.GetString(methodDef.Name);
                        Console.WriteLine($"{typeName}::{methodName} => \"{s.Replace("\r", "\\r").Replace("\n", "\\n")}\"");
                        if (++hits >= maxResults)
                        {
                            Console.WriteLine($"--- Truncated at {maxResults} hits ---");
                            return;
                        }
                    }
                }
                catch { /* ignore malformed tokens */ }
            }
        }
    }
    Console.WriteLine($"--- Total hits: {hits} ---");
}

static void RunSearchRefsBatch(string dllPath, string[] rawArgs)
{
    int maxPerPattern = 200;
    var patterns = new List<string>();
    for (int i = 0; i < rawArgs.Length; i++)
    {
        if (rawArgs[i] == "--max" && i + 1 < rawArgs.Length && int.TryParse(rawArgs[i + 1], out var m))
        {
            maxPerPattern = Math.Clamp(m, 1, 10000);
            i++;
        }
        else if (i == rawArgs.Length - 1 && patterns.Count > 0 && int.TryParse(rawArgs[i], out var trailingMax))
        {
            maxPerPattern = Math.Clamp(trailingMax, 1, 10000);
        }
        else if (!rawArgs[i].StartsWith("--", StringComparison.Ordinal))
        {
            foreach (var part in rawArgs[i].Split(',', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries))
            {
                patterns.Add(part);
            }
        }
    }

    if (patterns.Count == 0)
    {
        Console.Error.WriteLine("Please provide at least one reference search pattern.");
        return;
    }

    using var fs = File.OpenRead(dllPath);
    using var peReader = new PEReader(fs);
    var md = peReader.GetMetadataReader();
    var resolvedCache = new Dictionary<int, string>();

    // Single pass over IL for all patterns!
    var results = patterns.Select(_ => new List<string>()).ToArray();
    var truncated = new bool[patterns.Count];

    foreach (var typeHandle in md.TypeDefinitions)
    {
        var typeDef = md.GetTypeDefinition(typeHandle);
        string typeName = IlHelper.GetTypeName(md, typeDef);

        foreach (var methodHandle in typeDef.GetMethods())
        {
            var methodDef = md.GetMethodDefinition(methodHandle);
            if (methodDef.RelativeVirtualAddress == 0) continue;

            var body = peReader.GetMethodBody(methodDef.RelativeVirtualAddress);
            var il = body.GetILBytes();
            if (il == null) continue;

            string? methodName = null;
            HashSet<string>?[] matchedPerPattern = new HashSet<string>?[patterns.Count];

            foreach (var token in IlHelper.ScanIlTokens(il, opcodeFilter: null))
            {
                if (!resolvedCache.TryGetValue(token, out var symbol))
                {
                    symbol = IlHelper.ResolveTokenName(md, token);
                    resolvedCache[token] = symbol;
                }
                if (string.IsNullOrEmpty(symbol)) continue;

                for (int p = 0; p < patterns.Count; p++)
                {
                    if (truncated[p]) continue;
                    if (!symbol.Contains(patterns[p], StringComparison.OrdinalIgnoreCase)) continue;

                    matchedPerPattern[p] ??= new HashSet<string>(StringComparer.Ordinal);
                    if (matchedPerPattern[p]!.Add(symbol))
                    {
                        methodName ??= md.GetString(methodDef.Name);
                        results[p].Add($"{typeName}::{methodName} -> {symbol}");
                        if (results[p].Count >= maxPerPattern)
                        {
                            truncated[p] = true;
                        }
                    }
                }
            }
        }

        if (truncated.All(x => x)) break;
    }

    for (int p = 0; p < patterns.Count; p++)
    {
        if (patterns.Count > 1)
        {
            Console.WriteLine($"=== Refs: {patterns[p]} ===");
        }
        foreach (var line in results[p])
        {
            Console.WriteLine(line);
        }
        Console.WriteLine(truncated[p]
            ? $"--- Truncated at {maxPerPattern} hits ---"
            : $"--- Total hits: {results[p].Count} ---");
    }
}
