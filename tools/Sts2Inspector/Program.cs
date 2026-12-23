using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Reflection.Metadata;
using System.Reflection.Metadata.Ecma335;
using System.Reflection.PortableExecutable;
using System.Text;
using System.Text.RegularExpressions;
using ICSharpCode.Decompiler;
using ICSharpCode.Decompiler.CSharp;
using ICSharpCode.Decompiler.Metadata;
using ICSharpCode.Decompiler.TypeSystem;

if (args.Length == 0 || args[0] is "-h" or "--help")
{
    PrintUsage();
    return 0;
}

string? dllPath;
int argIndex = 0;

if (args[0] == "--dll" && args.Length >= 3)
{
    dllPath = args[1];
    argIndex = 2;
}
else if (args[0].EndsWith(".dll", StringComparison.OrdinalIgnoreCase) && File.Exists(args[0]))
{
    dllPath = args[0];
    argIndex = 1;
}
else
{
    dllPath = DiscoverDefaultDllPath();
}

if (argIndex >= args.Length)
{
    PrintUsage();
    return 1;
}

if (string.IsNullOrWhiteSpace(dllPath) || !File.Exists(dllPath))
{
    Console.Error.WriteLine($"DLL not found: {dllPath ?? "(auto-discovery failed)"}");
    Console.Error.WriteLine("Set STS2_DLL or STS2_GAME_DIR, or pass --dll <path-to-sts2.dll>.");
    return 1;
}

string mode = args[argIndex].ToLowerInvariant();
string[] rest = args.Skip(argIndex + 1).ToArray();
string pattern = rest.Length > 0 ? rest[0] : "";

switch (mode)
{
    case "find":
        RunFind(dllPath, pattern, rest.Any(a => a == "--all"));
        return 0;
    case "subclasses":
        RunSubclasses(dllPath, pattern);
        return 0;
    case "members":
    case "methods":
        RunMembers(dllPath, rest);
        return 0;
    case "decompile":
        RunDecompile(dllPath, rest);
        return 0;
    case "strings":
        RunSearchStrings(dllPath, pattern, rest.Length > 1 && int.TryParse(rest[1], out var smax) ? smax : 200);
        return 0;
    case "refs":
        RunSearchRefs(dllPath, pattern, rest.Length > 1 && int.TryParse(rest[1], out var rmax) ? rmax : 200);
        return 0;
    default:
        Console.Error.WriteLine($"Unknown mode: {mode}");
        PrintUsage();
        return 1;
}

static void PrintUsage()
{
    Console.WriteLine("""
    Sts2Inspector - .NET assembly inspection & decompilation CLI for Slay the Spire 2

    Usage:
      Sts2Inspector [dllPath | --dll <path>] <mode> <args...>

    Modes:
      find <pattern> [--all]          List types whose FullName contains <pattern> (omit --all to hide compiler/Godot boilerplate)
      subclasses <baseTypeName>       List types inheriting from or implementing <baseTypeName>
      members <typeName...>           Dump base types, attrs, fields, props, events, ctors, methods (alias: methods)
      decompile <typeOrMember...>     Decompile type(s) or specific member(s) (`Namespace.Type` or `Namespace.Type::MethodName`)
      strings <pattern> [max=200]     Search IL ldstr string literals matching <pattern>
      refs <pattern> [max=200]        Search IL member/method references matching <pattern>

    Default DLL: STS2_DLL env var, STS2_GAME_DIR env var, or auto-detected Steam library installation.
    """);
}

static string? DiscoverDefaultDllPath()
{
    var envDll = Environment.GetEnvironmentVariable("STS2_DLL");
    if (!string.IsNullOrWhiteSpace(envDll))
    {
        return envDll.Trim();
    }

    var envGameDir = Environment.GetEnvironmentVariable("STS2_GAME_DIR");
    if (!string.IsNullOrWhiteSpace(envGameDir))
    {
        return Path.Combine(envGameDir.Trim(), "data_sts2_windows_x86_64", "sts2.dll");
    }

    var candidates = new List<string>();
    var steamRoots = new[]
    {
        @"C:\Program Files (x86)\Steam",
        @"C:\Program Files\Steam"
    };

    foreach (var steamRoot in steamRoots)
    {
        candidates.Add(Path.Combine(steamRoot, "steamapps", "common", "Slay the Spire 2", "data_sts2_windows_x86_64", "sts2.dll"));
        var vdf = Path.Combine(steamRoot, "steamapps", "libraryfolders.vdf");
        if (File.Exists(vdf))
        {
            try
            {
                var text = File.ReadAllText(vdf);
                foreach (Match m in Regex.Matches(text, "\"path\"\\s+\"([^\"]+)\""))
                {
                    var libPath = m.Groups[1].Value.Replace(@"\\", @"\");
                    candidates.Add(Path.Combine(libPath, "steamapps", "common", "Slay the Spire 2", "data_sts2_windows_x86_64", "sts2.dll"));
                }
            }
            catch
            {
                // Ignore VDF read errors
            }
        }
    }

    foreach (var drive in DriveInfo.GetDrives().Where(d => d.DriveType == DriveType.Fixed && d.IsReady))
    {
        var root = drive.RootDirectory.FullName;
        candidates.Add(Path.Combine(root, "SteamLibrary", "steamapps", "common", "Slay the Spire 2", "data_sts2_windows_x86_64", "sts2.dll"));
        candidates.Add(Path.Combine(root, "Steam", "steamapps", "common", "Slay the Spire 2", "data_sts2_windows_x86_64", "sts2.dll"));
    }

    foreach (var candidate in candidates.Distinct(StringComparer.OrdinalIgnoreCase))
    {
        if (File.Exists(candidate))
        {
            return candidate;
        }
    }

    return @"C:\Program Files (x86)\Steam\steamapps\common\Slay the Spire 2\data_sts2_windows_x86_64\sts2.dll";
}

static CSharpDecompiler CreateDecompiler(string dllPath)
{
    var resolver = new UniversalAssemblyResolver(dllPath, false, null);
    var dir = Path.GetDirectoryName(dllPath);
    if (!string.IsNullOrEmpty(dir))
    {
        resolver.AddSearchDirectory(dir);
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

static void RunFind(string dllPath, string pattern, bool includeGenerated)
{
    var decompiler = CreateDecompiler(dllPath);
    var types = decompiler.TypeSystem.MainModule.TypeDefinitions;
    foreach (var t in types
        .Where(t => string.IsNullOrEmpty(pattern) || t.FullName.Contains(pattern, StringComparison.OrdinalIgnoreCase))
        .Where(t => includeGenerated || (!t.FullName.Contains('<') && !t.Name.Equals("MethodName") && !t.Name.Equals("PropertyName") && !t.Name.Equals("SignalName")))
        .OrderBy(t => t.FullName, StringComparer.Ordinal))
    {
        Console.WriteLine($"{t.Kind.ToString().ToLowerInvariant(),-9} {t.FullName}");
    }
}

static void RunSubclasses(string dllPath, string basePattern)
{
    var decompiler = CreateDecompiler(dllPath);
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

static void RunMembers(string dllPath, string[] queries)
{
    if (queries.Length == 0)
    {
        Console.Error.WriteLine("Please provide at least one type name.");
        return;
    }

    var decompiler = CreateDecompiler(dllPath);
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

static void RunDecompile(string dllPath, string[] targets)
{
    if (targets.Length == 0)
    {
        Console.Error.WriteLine("Please provide at least one type or Type::Member.");
        return;
    }

    var decompiler = CreateDecompiler(dllPath);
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
        string typeName = GetTypeName(md, typeDef);

        foreach (var methodHandle in typeDef.GetMethods())
        {
            var methodDef = md.GetMethodDefinition(methodHandle);
            if (methodDef.RelativeVirtualAddress == 0) continue;

            var body = peReader.GetMethodBody(methodDef.RelativeVirtualAddress);
            var il = body.GetILBytes();
            if (il == null) continue;

            foreach (var token in ScanIlTokens(il, opcodeFilter: 0x72)) // ldstr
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

static void RunSearchRefs(string dllPath, string pattern, int maxResults)
{
    using var fs = File.OpenRead(dllPath);
    using var peReader = new PEReader(fs);
    var md = peReader.GetMetadataReader();
    var resolvedCache = new Dictionary<int, string>();
    int hits = 0;

    foreach (var typeHandle in md.TypeDefinitions)
    {
        var typeDef = md.GetTypeDefinition(typeHandle);
        string typeName = GetTypeName(md, typeDef);

        foreach (var methodHandle in typeDef.GetMethods())
        {
            var methodDef = md.GetMethodDefinition(methodHandle);
            if (methodDef.RelativeVirtualAddress == 0) continue;

            var body = peReader.GetMethodBody(methodDef.RelativeVirtualAddress);
            var il = body.GetILBytes();
            if (il == null) continue;

            var matchedInMethod = new HashSet<string>(StringComparer.Ordinal);
            foreach (var token in ScanIlTokens(il, opcodeFilter: null))
            {
                if (!resolvedCache.TryGetValue(token, out var symbol))
                {
                    symbol = ResolveTokenName(md, token);
                    resolvedCache[token] = symbol;
                }

                if (!string.IsNullOrEmpty(symbol) &&
                    symbol.Contains(pattern, StringComparison.OrdinalIgnoreCase) &&
                    matchedInMethod.Add(symbol))
                {
                    string methodName = md.GetString(methodDef.Name);
                    Console.WriteLine($"{typeName}::{methodName} -> {symbol}");
                    if (++hits >= maxResults)
                    {
                        Console.WriteLine($"--- Truncated at {maxResults} hits ---");
                        return;
                    }
                }
            }
        }
    }
    Console.WriteLine($"--- Total hits: {hits} ---");
}

static string GetTypeName(MetadataReader md, TypeDefinition typeDef)
{
    string name = md.GetString(typeDef.Name);
    if (typeDef.IsNested)
    {
        var declaring = md.GetTypeDefinition(typeDef.GetDeclaringType());
        return $"{GetTypeName(md, declaring)}+{name}";
    }
    string ns = md.GetString(typeDef.Namespace);
    return string.IsNullOrEmpty(ns) ? name : $"{ns}.{name}";
}

static string ResolveTokenName(MetadataReader md, int token)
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
                return $"{GetTypeName(md, t)}::{md.GetString(m.Name)}";
            }
            case HandleKind.FieldDefinition:
            {
                var f = md.GetFieldDefinition((FieldDefinitionHandle)handle);
                var t = md.GetTypeDefinition(f.GetDeclaringType());
                return $"{GetTypeName(md, t)}::{md.GetString(f.Name)}";
            }
            case HandleKind.MemberReference:
            {
                var mr = md.GetMemberReference((MemberReferenceHandle)handle);
                string parent = mr.Parent.Kind switch
                {
                    HandleKind.TypeReference => FormatTypeRef(md, (TypeReferenceHandle)mr.Parent),
                    HandleKind.TypeDefinition => GetTypeName(md, md.GetTypeDefinition((TypeDefinitionHandle)mr.Parent)),
                    HandleKind.TypeSpecification => "<TypeSpec>",
                    _ => mr.Parent.Kind.ToString()
                };
                return $"{parent}::{md.GetString(mr.Name)}";
            }
            case HandleKind.MethodSpecification:
            {
                var ms = md.GetMethodSpecification((MethodSpecificationHandle)handle);
                return ResolveTokenName(md, MetadataTokens.GetToken(ms.Method));
            }
            case HandleKind.TypeDefinition:
                return GetTypeName(md, md.GetTypeDefinition((TypeDefinitionHandle)handle));
            case HandleKind.TypeReference:
                return FormatTypeRef(md, (TypeReferenceHandle)handle);
            default:
                return "";
        }
    }
    catch
    {
        return "";
    }
}

static string FormatTypeRef(MetadataReader md, TypeReferenceHandle handle)
{
    var tr = md.GetTypeReference(handle);
    string ns = md.GetString(tr.Namespace);
    string name = md.GetString(tr.Name);
    return string.IsNullOrEmpty(ns) ? name : $"{ns}.{name}";
}

static IEnumerable<int> ScanIlTokens(byte[] il, byte? opcodeFilter)
{
    // Minimal accurate IL instruction walker to extract 32-bit metadata/user-string tokens.
    int i = 0;
    while (i < il.Length)
    {
        byte op = il[i++];
        if (op == 0xFE)
        {
            if (i >= il.Length) yield break;
            byte op2 = il[i++];
            int size2 = op2 switch
            {
                0x06 or 0x07 or 0x15 or 0x16 or 0x1C => 4, // ldftn, ldvirtftn, initobj, constrained, sizeof
                0x09 or 0x0A or 0x0B or 0x0C or 0x0D or 0x0E => 2, // ldarg, ldarga, starg, ldloc, ldloca, stloc
                0x12 => 1, // unaligned.
                _ => 0
            };
            if (size2 == 4 && i + 4 <= il.Length)
            {
                if (opcodeFilter == null)
                    yield return BitConverter.ToInt32(il, i);
            }
            i += size2;
            continue;
        }

        if (op == 0x45) // switch
        {
            if (i + 4 > il.Length) yield break;
            int count = BitConverter.ToInt32(il, i);
            i += 4 + (count * 4);
            continue;
        }

        int operandSize = GetSingleByteOperandSize(op);
        if (operandSize == 4 && IsTokenOpcode(op) && i + 4 <= il.Length)
        {
            if (opcodeFilter == null || opcodeFilter.Value == op)
                yield return BitConverter.ToInt32(il, i);
        }
        i += operandSize;
    }
}

static bool IsTokenOpcode(byte op) => op is
    0x28 or 0x29 or 0x6F or 0x70 or 0x71 or 0x72 or 0x73 or 0x74 or 0x75 or
    0x79 or 0x7B or 0x7C or 0x7D or 0x7E or 0x7F or 0x80 or 0x81 or 0x8C or
    0x8D or 0xA3 or 0xA4 or 0xA5 or 0xC2 or 0xC6 or 0xD0;

static int GetSingleByteOperandSize(byte op) => op switch
{
    0x0E or 0x0F or 0x10 or 0x11 or 0x12 or 0x13 or 0x1F or
    0x2B or 0x2C or 0x2D or 0x2E or 0x2F or 0x30 or 0x31 or 0x32 or 0x33 or 0x34 or 0x35 or 0x36 or 0x37 or
    0xDE => 1,

    0x20 or 0x22 or 0x27 or 0x28 or 0x29 or
    0x38 or 0x39 or 0x3A or 0x3B or 0x3C or 0x3D or 0x3E or 0x3F or 0x40 or 0x41 or 0x42 or 0x43 or 0x44 or
    0x6F or 0x70 or 0x71 or 0x72 or 0x73 or 0x74 or 0x75 or 0x79 or 0x7B or 0x7C or 0x7D or 0x7E or 0x7F or 0x80 or 0x81 or
    0x8C or 0x8D or 0xA3 or 0xA4 or 0xA5 or 0xC2 or 0xC6 or 0xD0 or 0xDD => 4,

    0x21 or 0x23 => 8,

    _ => 0
};
