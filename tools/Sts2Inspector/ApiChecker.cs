using System;
using System.Collections.Generic;
using System.Collections.Immutable;
using System.IO;
using System.Linq;
using System.Reflection.Metadata;
using System.Reflection.PortableExecutable;
using System.Text.Encodings.Web;
using System.Text.Json;
using ICSharpCode.Decompiler;
using ICSharpCode.Decompiler.CSharp;
using ICSharpCode.Decompiler.Metadata;
using ICSharpCode.Decompiler.TypeSystem;

namespace Sts2Inspector;

internal sealed record ModFieldRef(
    string DeclaringType,
    string Name,
    string FieldType);

internal sealed record ModMethodRef(
    string DeclaringType,
    string Name,
    bool IsInstance,
    int GenericArity,
    string ReturnType,
    ImmutableArray<string> ParameterTypes,
    string FormattedSignature);

internal sealed record ModHarmonyPatchRef(
    string PatchClass,
    string? PatchMethod,
    string TargetType,
    string? TargetAssembly,
    string? RawMethodName,
    string? ExpectedClrName,
    int? MethodType,
    string MethodTypeName,
    List<string>? ArgumentTypes);

internal sealed record ModReferenceSet(
    HashSet<string> TypeRefs,
    List<ModFieldRef> FieldRefs,
    List<ModMethodRef> MethodRefs,
    List<ModHarmonyPatchRef> HarmonyPatches);

internal static class ApiChecker
{
    public static ModReferenceSet ExtractModReferences(string modDllPath, string targetAsmName, string? extraSearchDir = null)
    {
        var typeRefs = new HashSet<string>(StringComparer.Ordinal);
        var fieldRefs = new List<ModFieldRef>();
        var methodRefs = new List<ModMethodRef>();
        var harmonyPatches = new List<ModHarmonyPatchRef>();

        var seenFields = new HashSet<string>(StringComparer.Ordinal);
        var seenMethods = new HashSet<string>(StringComparer.Ordinal);

        using (var fs = File.OpenRead(modDllPath))
        using (var pe = new PEReader(fs))
        {
            var md = pe.GetMetadataReader();
            var sigProvider = new SigTypeNameProvider();

            var targetAsmRefs = new HashSet<AssemblyReferenceHandle>();
            foreach (var asmRefHandle in md.AssemblyReferences)
            {
                var asmRef = md.GetAssemblyReference(asmRefHandle);
                string refName = md.GetString(asmRef.Name);
                if (refName.Equals(targetAsmName, StringComparison.OrdinalIgnoreCase))
                {
                    targetAsmRefs.Add(asmRefHandle);
                }
            }

            foreach (var trHandle in md.TypeReferences)
            {
                if (!TargetsGameAssembly(md, trHandle, targetAsmRefs))
                    continue;
                typeRefs.Add(GetFullTypeRefName(md, trHandle));
            }

            foreach (var mrHandle in md.MemberReferences)
            {
                var mr = md.GetMemberReference(mrHandle);
                string? parentTypeName = ResolveParentIfGameType(md, mr.Parent, targetAsmRefs);
                if (string.IsNullOrEmpty(parentTypeName))
                    continue;

                typeRefs.Add(parentTypeName);
                string memberName = md.GetString(mr.Name);
                var kind = mr.GetKind();
                if (kind == MemberReferenceKind.Field)
                {
                    string fieldType = mr.DecodeFieldSignature(sigProvider, genericContext: null);
                    string key = $"F:{parentTypeName}::{fieldType} {memberName}";
                    if (seenFields.Add(key))
                    {
                        fieldRefs.Add(new ModFieldRef(parentTypeName, memberName, fieldType));
                    }
                }
                else if (kind == MemberReferenceKind.Method)
                {
                    var sig = mr.DecodeMethodSignature(sigProvider, genericContext: null);
                    string formattedSig = $"{(sig.Header.IsInstance ? "" : "static ")}{sig.ReturnType} {memberName}({string.Join(", ", sig.ParameterTypes)})";
                    string key = $"M:{parentTypeName}::{sig.GenericParameterCount}:{formattedSig}";
                    if (seenMethods.Add(key))
                    {
                        methodRefs.Add(new ModMethodRef(
                            parentTypeName,
                            memberName,
                            sig.Header.IsInstance,
                            sig.GenericParameterCount,
                            sig.ReturnType,
                            sig.ParameterTypes,
                            formattedSig));
                    }
                }
            }
        }

        var modDecompiler = CreateDecompiler(modDllPath, extraSearchDir);
        foreach (var modType in modDecompiler.TypeSystem.MainModule.TypeDefinitions)
        {
            if (modType.FullName.Contains('<')) continue;

            var classPatchAttrs = GetHarmonyPatchAttributes(modType.GetAttributes()).ToList();
            bool hasDynamicTarget = modType.Methods.Any(m =>
                m.GetAttributes().Any(a =>
                    a.AttributeType.Name is "HarmonyTargetMethod" or "HarmonyTargetMethodAttribute"
                        or "HarmonyTargetMethods" or "HarmonyTargetMethodsAttribute"));

            var classTargets = ExtractHarmonyTargets(classPatchAttrs);

            if (classTargets.Count > 0 && !hasDynamicTarget)
            {
                bool hasMethodSpecificPatches = modType.Methods.Any(m => GetHarmonyPatchAttributes(m.GetAttributes()).Any());
                bool hasPatchMethodUsingClassTarget = modType.Methods.Any(m =>
                    IsHarmonyPatchMethodRole(m) && !GetHarmonyPatchAttributes(m.GetAttributes()).Any());

                if (!hasMethodSpecificPatches || hasPatchMethodUsingClassTarget)
                {
                    foreach (var ct in classTargets)
                    {
                        AddHarmonyPatchRefIfValid(modType.ReflectionName, null, ct, harmonyPatches);
                    }
                }
            }

            foreach (var modMethod in modType.Methods)
            {
                var methodPatchAttrs = GetHarmonyPatchAttributes(modMethod.GetAttributes()).ToList();
                if (methodPatchAttrs.Count == 0) continue;

                var methodTargets = ExtractHarmonyTargets(methodPatchAttrs);
                var mergedTargets = new List<HarmonyTargetSpec>();
                if (classTargets.Count == 0)
                {
                    mergedTargets.AddRange(methodTargets);
                }
                else
                {
                    foreach (var mt in methodTargets)
                    {
                        if (!string.IsNullOrEmpty(mt.TargetType))
                        {
                            mergedTargets.Add(MergeHarmonyTarget(classTargets[0], mt));
                        }
                        else
                        {
                            foreach (var ct in classTargets)
                            {
                                mergedTargets.Add(MergeHarmonyTarget(ct, mt));
                            }
                        }
                    }
                }

                foreach (var merged in mergedTargets)
                {
                    AddHarmonyPatchRefIfValid(modType.ReflectionName, modMethod.Name, merged, harmonyPatches);
                }
            }
        }

        return new ModReferenceSet(typeRefs, fieldRefs, methodRefs, harmonyPatches);
    }

    private static void AddHarmonyPatchRefIfValid(
        string patchClass,
        string? patchMethod,
        HarmonyTargetSpec spec,
        List<ModHarmonyPatchRef> sink)
    {
        if (string.IsNullOrEmpty(spec.TargetType))
            return;

        int mt = spec.MethodType ?? 0;
        string? expectedClrName = mt switch
        {
            1 => string.IsNullOrEmpty(spec.MethodName) ? null : "get_" + spec.MethodName,
            2 => string.IsNullOrEmpty(spec.MethodName) ? null : "set_" + spec.MethodName,
            3 => ".ctor",
            4 => ".cctor",
            _ => spec.MethodName
        };

        var resolvedArgs = ApplyArgumentVariations(spec.ArgumentTypes, spec.ArgumentVariations);
        sink.Add(new ModHarmonyPatchRef(
            patchClass,
            patchMethod,
            spec.TargetType,
            spec.TargetAssembly,
            spec.MethodName,
            expectedClrName,
            spec.MethodType,
            FormatMethodType(spec.MethodType),
            resolvedArgs));
    }
    public static int Run(string modDllPath, string sts2DllPath)
    {
        if (!File.Exists(modDllPath))
        {
            Console.Error.WriteLine($"Mod DLL not found: {modDllPath}");
            return 1;
        }
        if (!File.Exists(sts2DllPath))
        {
            Console.Error.WriteLine($"Game sts2.dll not found: {sts2DllPath}");
            return 1;
        }

        var gameDecompiler = CreateDecompiler(sts2DllPath, Path.GetDirectoryName(modDllPath));
        string gameAsmName = gameDecompiler.TypeSystem.MainModule.AssemblyName;

        // Build lookup map of all TypeDefinitions in sts2.dll by reflection name
        var gameTypes = new Dictionary<string, ITypeDefinition>(StringComparer.Ordinal);
        foreach (var td in gameDecompiler.TypeSystem.MainModule.TypeDefinitions)
        {
            gameTypes[td.ReflectionName] = td;
        }

        var missingTypes = new List<object>();
        var missingTypeSet = new HashSet<string>(StringComparer.Ordinal);
        var missingMembers = new List<object>();
        var brokenHarmonyPatches = new List<object>();

        int checkedRefsCount = 0;
        int checkedHarmonyPatchesCount = 0;

        // 1. Scan TypeRef and MemberRef tables in mod.dll targeting gameAsmName
        using (var fs = File.OpenRead(modDllPath))
        using (var pe = new PEReader(fs))
        {
            var md = pe.GetMetadataReader();
            var sigProvider = new SigTypeNameProvider();

            var targetAsmRefs = new HashSet<AssemblyReferenceHandle>();
            foreach (var asmRefHandle in md.AssemblyReferences)
            {
                var asmRef = md.GetAssemblyReference(asmRefHandle);
                string refName = md.GetString(asmRef.Name);
                if (refName.Equals(gameAsmName, StringComparison.OrdinalIgnoreCase))
                {
                    targetAsmRefs.Add(asmRefHandle);
                }
            }

            // 1a. Check all TypeRefs scoped to sts2
            foreach (var trHandle in md.TypeReferences)
            {
                if (!TargetsGameAssembly(md, trHandle, targetAsmRefs))
                    continue;

                checkedRefsCount++;
                string fullName = GetFullTypeRefName(md, trHandle);
                if (!gameTypes.ContainsKey(fullName))
                {
                    if (missingTypeSet.Add(fullName))
                    {
                        missingTypes.Add(new
                        {
                            type = fullName,
                            assembly = gameAsmName,
                            reason = "type_not_found"
                        });
                    }
                }
            }

            // 1b. Check all MemberRefs whose parent targets sts2
            var seenMissingMembers = new HashSet<string>(StringComparer.Ordinal);
            foreach (var mrHandle in md.MemberReferences)
            {
                var mr = md.GetMemberReference(mrHandle);
                string? parentTypeName = ResolveParentIfGameType(md, mr.Parent, targetAsmRefs);
                if (string.IsNullOrEmpty(parentTypeName))
                    continue;

                checkedRefsCount++;
                string memberName = md.GetString(mr.Name);
                if (!gameTypes.TryGetValue(parentTypeName, out var gameType))
                {
                    // Missing declaring type already recorded under missing_types
                    if (missingTypeSet.Add(parentTypeName))
                    {
                        missingTypes.Add(new
                        {
                            type = parentTypeName,
                            assembly = gameAsmName,
                            reason = "type_not_found"
                        });
                    }
                    continue;
                }

                var kind = mr.GetKind();
                if (kind == MemberReferenceKind.Field)
                {
                    string fieldType = mr.DecodeFieldSignature(sigProvider, genericContext: null);
                    var (found, reason) = VerifyFieldInHierarchy(gameType, memberName, fieldType);
                    if (!found)
                    {
                        string key = $"F:{parentTypeName}::{fieldType} {memberName}";
                        if (seenMissingMembers.Add(key))
                        {
                            missingMembers.Add(new
                            {
                                declaring_type = parentTypeName,
                                member = memberName,
                                kind = "field",
                                signature = $"{fieldType} {memberName}",
                                reason
                            });
                        }
                    }
                }
                else if (kind == MemberReferenceKind.Method)
                {
                    var sig = mr.DecodeMethodSignature(sigProvider, genericContext: null);
                    string formattedSig = $"{(sig.Header.IsInstance ? "" : "static ")}{sig.ReturnType} {memberName}({string.Join(", ", sig.ParameterTypes)})";
                    var (found, reason, available) = VerifyMethodInHierarchy(
                        gameType,
                        memberName,
                        sig.Header.IsInstance,
                        sig.GenericParameterCount,
                        sig.ReturnType,
                        sig.ParameterTypes);

                    if (!found)
                    {
                        string key = $"M:{parentTypeName}::{formattedSig}";
                        if (seenMissingMembers.Add(key))
                        {
                            missingMembers.Add(new
                            {
                                declaring_type = parentTypeName,
                                member = memberName,
                                kind = "method",
                                signature = formattedSig,
                                reason,
                                available_overloads = available
                            });
                        }
                    }
                }
            }
        }

        // 2. Check [HarmonyPatch(...)] attributes in mod.dll
        var modDecompiler = CreateDecompiler(modDllPath, Path.GetDirectoryName(sts2DllPath));
        foreach (var modType in modDecompiler.TypeSystem.MainModule.TypeDefinitions)
        {
            if (modType.FullName.Contains('<')) continue;

            var classPatchAttrs = GetHarmonyPatchAttributes(modType.GetAttributes()).ToList();
            bool hasDynamicTarget = modType.Methods.Any(m =>
                m.GetAttributes().Any(a =>
                    a.AttributeType.Name is "HarmonyTargetMethod" or "HarmonyTargetMethodAttribute"
                        or "HarmonyTargetMethods" or "HarmonyTargetMethodsAttribute"));

            var classTargets = ExtractHarmonyTargets(classPatchAttrs);

            // Check class-level target(s) when there are no method-specific [HarmonyPatch] attributes
            // OR when any Harmony patch method (Prefix/Postfix/Transpiler/Finalizer) lacks its own method-specific target.
            if (classTargets.Count > 0 && !hasDynamicTarget)
            {
                bool hasMethodSpecificPatches = modType.Methods.Any(m => GetHarmonyPatchAttributes(m.GetAttributes()).Any());
                bool hasPatchMethodUsingClassTarget = modType.Methods.Any(m =>
                    IsHarmonyPatchMethodRole(m) && !GetHarmonyPatchAttributes(m.GetAttributes()).Any());

                if (!hasMethodSpecificPatches || hasPatchMethodUsingClassTarget)
                {
                    foreach (var ct in classTargets)
                    {
                        if (!string.IsNullOrEmpty(ct.TargetType) || !string.IsNullOrEmpty(ct.MethodName) || ct.MethodType != null)
                        {
                            checkedHarmonyPatchesCount++;
                            ValidateHarmonyPatchTarget(
                                modType.ReflectionName,
                                patchMethodName: null,
                                ct,
                                gameTypes,
                                gameAsmName,
                                brokenHarmonyPatches);
                        }
                    }
                }
            }

            // Check method-level [HarmonyPatch] attributes (merged with class-level defaults)
            foreach (var modMethod in modType.Methods)
            {
                var methodPatchAttrs = GetHarmonyPatchAttributes(modMethod.GetAttributes()).ToList();
                if (methodPatchAttrs.Count == 0) continue;

                var methodTargets = ExtractHarmonyTargets(methodPatchAttrs);
                var mergedTargets = new List<HarmonyTargetSpec>();
                if (classTargets.Count == 0)
                {
                    mergedTargets.AddRange(methodTargets);
                }
                else
                {
                    foreach (var mt in methodTargets)
                    {
                        if (!string.IsNullOrEmpty(mt.TargetType))
                        {
                            // Method specifies its own declaring type; do not duplicate across unrelated class targets
                            mergedTargets.Add(MergeHarmonyTarget(classTargets[0], mt));
                        }
                        else
                        {
                            foreach (var ct in classTargets)
                            {
                                mergedTargets.Add(MergeHarmonyTarget(ct, mt));
                            }
                        }
                    }
                }

                foreach (var merged in mergedTargets)
                {
                    checkedHarmonyPatchesCount++;
                    ValidateHarmonyPatchTarget(
                        modType.ReflectionName,
                        modMethod.Name,
                        merged,
                        gameTypes,
                        gameAsmName,
                        brokenHarmonyPatches);
                }
            }
        }

        bool compatible = missingTypes.Count == 0 && missingMembers.Count == 0 && brokenHarmonyPatches.Count == 0;
        var report = new
        {
            compatible,
            game_dll = Path.GetFullPath(sts2DllPath),
            mod_dll = Path.GetFullPath(modDllPath),
            game_assembly = gameAsmName,
            checked_refs_count = checkedRefsCount,
            checked_harmony_patches_count = checkedHarmonyPatchesCount,
            missing_types = missingTypes,
            missing_members = missingMembers,
            broken_harmony_patches = brokenHarmonyPatches
        };

        Console.WriteLine(JsonSerializer.Serialize(report, new JsonSerializerOptions
        {
            WriteIndented = true,
            Encoder = JavaScriptEncoder.UnsafeRelaxedJsonEscaping
        }));
        return 0;
    }

    private static CSharpDecompiler CreateDecompiler(string dllPath, string? extraSearchDir)
    {
        var resolver = new UniversalAssemblyResolver(dllPath, false, null);
        var dir = Path.GetDirectoryName(dllPath);
        if (!string.IsNullOrEmpty(dir)) resolver.AddSearchDirectory(dir);
        if (!string.IsNullOrEmpty(extraSearchDir) && Directory.Exists(extraSearchDir))
            resolver.AddSearchDirectory(extraSearchDir);

        return new CSharpDecompiler(dllPath, resolver, new DecompilerSettings
        {
            ThrowOnAssemblyResolveErrors = false
        });
    }

    private static bool TargetsGameAssembly(
        MetadataReader md,
        TypeReferenceHandle trHandle,
        HashSet<AssemblyReferenceHandle> targetAsmRefs)
    {
        var current = trHandle;
        for (int depth = 0; depth < 16; depth++)
        {
            var tr = md.GetTypeReference(current);
            var scope = tr.ResolutionScope;
            if (scope.Kind == HandleKind.AssemblyReference)
            {
                return targetAsmRefs.Contains((AssemblyReferenceHandle)scope);
            }
            if (scope.Kind == HandleKind.TypeReference)
            {
                current = (TypeReferenceHandle)scope;
                continue;
            }
            return false;
        }
        return false;
    }

    internal static string GetFullTypeRefName(MetadataReader md, TypeReferenceHandle trHandle)
    {
        var tr = md.GetTypeReference(trHandle);
        string name = md.GetString(tr.Name);
        if (tr.ResolutionScope.Kind == HandleKind.TypeReference)
        {
            string parent = GetFullTypeRefName(md, (TypeReferenceHandle)tr.ResolutionScope);
            return $"{parent}+{name}";
        }
        string ns = md.GetString(tr.Namespace);
        return string.IsNullOrEmpty(ns) ? name : $"{ns}.{name}";
    }

    private static string? ResolveParentIfGameType(
        MetadataReader md,
        EntityHandle parent,
        HashSet<AssemblyReferenceHandle> targetAsmRefs)
    {
        if (parent.Kind == HandleKind.TypeReference)
        {
            var trh = (TypeReferenceHandle)parent;
            return TargetsGameAssembly(md, trh, targetAsmRefs)
                ? GetFullTypeRefName(md, trh)
                : null;
        }

        if (parent.Kind == HandleKind.TypeSpecification)
        {
            var ts = md.GetTypeSpecification((TypeSpecificationHandle)parent);
            // Decode outer generic instantiation like SomeSts2Generic`1<int>;
            // returns empty string for non-game outer types such as Task<Sts2Generic<T>>.
            var baseTracker = new GenericBaseTypeFinder(targetAsmRefs);
            string decoded = ts.DecodeSignature(baseTracker, genericContext: null);
            return string.IsNullOrEmpty(decoded) ? null : decoded;
        }

        return null;
    }

    private static (bool Found, string Reason) VerifyFieldInHierarchy(ITypeDefinition type, string name, string refFieldType)
    {
        bool anyNamed = false;
        foreach (var bt in type.GetAllBaseTypes())
        {
            foreach (var f in bt.GetFields(null, GetMemberOptions.IgnoreInheritedMembers))
            {
                if (!f.Name.Equals(name, StringComparison.Ordinal))
                    continue;
                anyNamed = true;
                if (TypesCompatible(refFieldType, FormatITypeForCompare(f.ReturnType)))
                    return (true, "ok");
            }
        }
        return anyNamed ? (false, "field_type_mismatch") : (false, "field_not_found");
    }

    private static (bool Found, string Reason, List<string> Available) VerifyMethodInHierarchy(
        ITypeDefinition type,
        string methodName,
        bool isInstance,
        int genericArity,
        string refReturnType,
        ImmutableArray<string> refParamTypes)
    {
        bool isCtor = methodName is ".ctor" or ".cctor";
        var candidates = new List<IMethod>();

        if (isCtor)
        {
            candidates.AddRange(type.Methods.Where(m => m.Name.Equals(methodName, StringComparison.Ordinal)));
        }
        else
        {
            foreach (var bt in type.GetAllBaseTypes())
            {
                foreach (var m in bt.GetMethods(null, GetMemberOptions.IgnoreInheritedMembers))
                {
                    if (m.Name.Equals(methodName, StringComparison.Ordinal))
                    {
                        candidates.Add(m);
                    }
                }
                foreach (var acc in bt.GetAccessors(null, GetMemberOptions.IgnoreInheritedMembers))
                {
                    if (acc.Name.Equals(methodName, StringComparison.Ordinal))
                    {
                        candidates.Add(acc);
                    }
                }
            }
        }

        if (candidates.Count == 0)
        {
            return (false, "method_not_found", new List<string>());
        }

        foreach (var cand in candidates)
        {
            if (isInstance != !cand.IsStatic)
                continue;
            if (cand.TypeParameters.Count != genericArity)
                continue;
            if (cand.Parameters.Count != refParamTypes.Length)
                continue;
            if (!TypesCompatible(refReturnType, FormatReturnTypeForCompare(cand)))
                continue;

            bool allMatch = true;
            for (int i = 0; i < refParamTypes.Length; i++)
            {
                if (!TypesCompatible(refParamTypes[i], FormatParamTypeForCompare(cand.Parameters[i])))
                {
                    allMatch = false;
                    break;
                }
            }
            if (allMatch)
            {
                return (true, "ok", new List<string>());
            }
        }

        var available = candidates
            .Take(8)
            .Select(m => $"{(m.IsStatic ? "static " : "")}{FormatReturnTypeForCompare(m)} {m.Name}({string.Join(", ", m.Parameters.Select(FormatITypeParameter))})")
            .Distinct()
            .ToList();
        return (false, "signature_mismatch", available);
    }

    internal static bool TypesCompatible(string refTypeName, string candTypeName)
    {
        string a = refTypeName.Replace(" ", "");
        string b = candTypeName.Replace(" ", "");

        if (a.Equals(b, StringComparison.Ordinal))
            return true;

        // Trailing by-ref (&)
        bool aRef = a.EndsWith("&", StringComparison.Ordinal);
        bool bRef = b.EndsWith("&", StringComparison.Ordinal);
        if (aRef || bRef)
            return aRef && bRef && TypesCompatible(a[..^1], b[..^1]);

        // Trailing pointer (*)
        bool aPtr = a.EndsWith("*", StringComparison.Ordinal);
        bool bPtr = b.EndsWith("*", StringComparison.Ordinal);
        if (aPtr || bPtr)
            return aPtr && bPtr && TypesCompatible(a[..^1], b[..^1]);

        // Trailing array brackets ([], [,], ...)
        bool aArr = a.EndsWith("]", StringComparison.Ordinal);
        bool bArr = b.EndsWith("]", StringComparison.Ordinal);
        if (aArr || bArr)
        {
            if (!(aArr && bArr)) return false;
            int aOpen = a.LastIndexOf('[');
            int bOpen = b.LastIndexOf('[');
            if (aOpen <= 0 || bOpen <= 0) return false;
            if (!a[aOpen..].Equals(b[bOpen..], StringComparison.Ordinal)) return false;
            return TypesCompatible(a[..aOpen], b[..bOpen]);
        }

        // Generic parameters (!N for type params, !!N for method params):
        // require exact kind and index match; never wildcard against concrete types.
        bool aGenParam = a.StartsWith("!", StringComparison.Ordinal);
        bool bGenParam = b.StartsWith("!", StringComparison.Ordinal);
        if (aGenParam || bGenParam)
            return a.Equals(b, StringComparison.Ordinal);

        // Generic instantiations: Outer<Arg1,Arg2,...> — preserve and compare generic arguments recursively
        var (aOuter, aArgs) = SplitGenericInstantiation(a);
        var (bOuter, bArgs) = SplitGenericInstantiation(b);
        if (aArgs != null || bArgs != null)
        {
            if (aArgs == null || bArgs == null || aArgs.Count != bArgs.Count)
                return false;
            if (!OuterTypeNamesMatch(aOuter, bOuter))
                return false;
            for (int i = 0; i < aArgs.Count; i++)
            {
                if (!TypesCompatible(aArgs[i], bArgs[i]))
                    return false;
            }
            return true;
        }

        return OuterTypeNamesMatch(a, b);
    }

    private static bool OuterTypeNamesMatch(string a, string b)
    {
        if (a.Equals(b, StringComparison.Ordinal))
            return true;
        // Only fall back to short name when one side is unqualified (has no namespace)
        bool aHasNs = a.Contains('.');
        bool bHasNs = b.Contains('.');
        if (aHasNs != bHasNs)
        {
            return StripNamespace(a).Equals(StripNamespace(b), StringComparison.Ordinal);
        }
        return false;
    }

    private static (string Outer, List<string>? Args) SplitGenericInstantiation(string s)
    {
        int lt = s.IndexOf('<');
        if (lt <= 0 || !s.EndsWith(">", StringComparison.Ordinal))
            return (s, null);

        string outer = s[..lt];
        string inner = s[(lt + 1)..^1];
        var args = new List<string>();
        int depth = 0;
        int start = 0;
        for (int i = 0; i < inner.Length; i++)
        {
            char c = inner[i];
            if (c == '<') depth++;
            else if (c == '>') depth--;
            else if (c == ',' && depth == 0)
            {
                args.Add(inner[start..i]);
                start = i + 1;
            }
        }
        args.Add(inner[start..]);
        return (outer, args);
    }

    private static string FormatReturnTypeForCompare(IMethod m)
    {
        string baseName = FormatITypeForCompare(m.ReturnType);
        if (m.ReturnTypeIsRefReadOnly && !baseName.EndsWith("&", StringComparison.Ordinal))
        {
            baseName += "&";
        }
        return baseName;
    }

    private static string FormatParamTypeForCompare(IParameter p)
    {
        string baseName = FormatITypeForCompare(p.Type);
        if (p.ReferenceKind != ReferenceKind.None && !baseName.EndsWith("&", StringComparison.Ordinal))
        {
            baseName += "&";
        }
        return baseName;
    }

    private static string FormatITypeForCompare(IType t)
    {
        return t switch
        {
            ByReferenceType brt => FormatITypeForCompare(brt.ElementType) + "&",
            ArrayType at => FormatITypeForCompare(at.ElementType) + "[" + new string(',', at.Dimensions - 1) + "]",
            PointerType pt => FormatITypeForCompare(pt.ElementType) + "*",
            TupleType tt => FormatITypeForCompare(tt.UnderlyingType),
            ParameterizedType pt => pt.GenericType.ReflectionName + "<" + string.Join(",", pt.TypeArguments.Select(FormatITypeForCompare)) + ">",
            ITypeParameter tp => tp.OwnerType == SymbolKind.Method ? $"!!{tp.Index}" : $"!{tp.Index}",
            FunctionPointerType => "fnptr",
            _ when t.Kind == TypeKind.Dynamic => "System.Object",
            _ when t.Kind == TypeKind.NInt => "System.IntPtr",
            _ when t.Kind == TypeKind.NUInt => "System.UIntPtr",
            _ => t.ReflectionName
        };
    }

    private static string FormatITypeParameter(IParameter p)
    {
        string prefix = p.ReferenceKind switch
        {
            ReferenceKind.Ref => "ref ",
            ReferenceKind.Out => "out ",
            ReferenceKind.In => "in ",
            _ => ""
        };
        return prefix + p.Type.Name;
    }

    private static string StripNamespace(string s)
    {
        int dot = s.LastIndexOf('.');
        return dot >= 0 ? s[(dot + 1)..] : s;
    }

    private sealed record HarmonyTargetSpec(
        string? TargetType,
        string? TargetAssembly,
        string? MethodName,
        int? MethodType,
        List<string>? ArgumentTypes,
        List<int>? ArgumentVariations);

    private static IEnumerable<IAttribute> GetHarmonyPatchAttributes(IEnumerable<IAttribute> attrs)
    {
        return attrs.Where(a => a.AttributeType.Name is "HarmonyPatch" or "HarmonyPatchAttribute");
    }

    private static bool IsHarmonyPatchMethodRole(IMethod m)
    {
        if (m.GetAttributes().Any(a => a.AttributeType.Name is
            "HarmonyPrefix" or "HarmonyPrefixAttribute" or
            "HarmonyPostfix" or "HarmonyPostfixAttribute" or
            "HarmonyTranspiler" or "HarmonyTranspilerAttribute" or
            "HarmonyFinalizer" or "HarmonyFinalizerAttribute"))
        {
            return true;
        }
        return m.Name is "Prefix" or "Postfix" or "Transpiler" or "Finalizer";
    }

    private static (string TypeName, string? AssemblyName) ParseStringTargetType(string raw)
    {
        string trimmed = raw.Trim();
        int comma = trimmed.IndexOf(',');
        if (comma > 0)
        {
            string typePart = trimmed[..comma].Trim();
            string rest = trimmed[(comma + 1)..].Trim();
            int nextComma = rest.IndexOf(',');
            string asmPart = (nextComma >= 0 ? rest[..nextComma] : rest).Trim();
            return (typePart, string.IsNullOrEmpty(asmPart) ? null : asmPart);
        }
        return (trimmed, null);
    }

    private static HarmonyTargetSpec ExtractSingleHarmonyTarget(IAttribute attr)
    {
        string? targetType = null;
        string? targetAsm = null;
        string? methodName = null;
        int? methodType = null;
        List<string>? argTypes = null;
        List<int>? argVariations = null;

        // Positional args
        var fixedArgs = attr.FixedArguments;
        for (int i = 0; i < fixedArgs.Length; i++)
        {
            var arg = fixedArgs[i];
            if (arg.Type.ReflectionName == "System.Type" && arg.Value is IType t)
            {
                var def = t.GetDefinition();
                targetType = def?.ReflectionName ?? t.ReflectionName;
                targetAsm = def?.ParentModule?.AssemblyName;
            }
            else if (arg.Type.ReflectionName == "System.String" && arg.Value is string s)
            {
                // HarmonyPatch(string typeName, string methodName, ...) vs HarmonyPatch(Type, string methodName)
                if (i == 0 && fixedArgs.Length >= 2 && fixedArgs[1].Type.ReflectionName == "System.String")
                {
                    (targetType, targetAsm) = ParseStringTargetType(s);
                }
                else
                {
                    methodName = s;
                }
            }
            else if (arg.Type.Name == "MethodType" && arg.Value != null)
            {
                methodType = Convert.ToInt32(arg.Value);
            }
            else if (arg.Type is ArrayType at && at.ElementType.ReflectionName == "System.Type" && arg.Value is ImmutableArray<CustomAttributeTypedArgument<IType>> arr)
            {
                argTypes = arr
                    .Select(el => el.Value is IType et ? FormatITypeForCompare(et) : el.Value?.ToString() ?? "?")
                    .ToList();
            }
            else if (arg.Type is ArrayType vat && vat.ElementType.Name == "ArgumentType" && arg.Value is ImmutableArray<CustomAttributeTypedArgument<IType>> varArr)
            {
                argVariations = varArr
                    .Select(el => el.Value != null ? Convert.ToInt32(el.Value) : 0)
                    .ToList();
            }
        }

        // Named args (e.g. MethodType = ..., DeclaringType = ..., MethodName = ..., ArgumentTypes = ..., ArgumentVariations = ...)
        foreach (var named in attr.NamedArguments)
        {
            if (string.Equals(named.Name, "DeclaringType", StringComparison.OrdinalIgnoreCase) && named.Value is IType dt)
            {
                var def = dt.GetDefinition();
                targetType = def?.ReflectionName ?? dt.ReflectionName;
                targetAsm = def?.ParentModule?.AssemblyName;
            }
            else if (string.Equals(named.Name, "TypeName", StringComparison.OrdinalIgnoreCase) && named.Value is string tn)
            {
                (targetType, targetAsm) = ParseStringTargetType(tn);
            }
            else if (string.Equals(named.Name, "MethodName", StringComparison.OrdinalIgnoreCase) && named.Value is string mn)
            {
                methodName = mn;
            }
            else if (string.Equals(named.Name, "MethodType", StringComparison.OrdinalIgnoreCase) && named.Value != null)
            {
                methodType = Convert.ToInt32(named.Value);
            }
            else if (string.Equals(named.Name, "ArgumentTypes", StringComparison.OrdinalIgnoreCase) && named.Value is ImmutableArray<CustomAttributeTypedArgument<IType>> namedArgArr)
            {
                argTypes = namedArgArr
                    .Select(el => el.Value is IType et ? FormatITypeForCompare(et) : el.Value?.ToString() ?? "?")
                    .ToList();
            }
            else if (string.Equals(named.Name, "ArgumentVariations", StringComparison.OrdinalIgnoreCase) && named.Value is ImmutableArray<CustomAttributeTypedArgument<IType>> namedVarArr)
            {
                argVariations = namedVarArr
                    .Select(el => el.Value != null ? Convert.ToInt32(el.Value) : 0)
                    .ToList();
            }
        }

        return new HarmonyTargetSpec(targetType, targetAsm, methodName, methodType, argTypes, argVariations);
    }

    private static List<HarmonyTargetSpec> ExtractHarmonyTargets(IEnumerable<IAttribute> attrs)
    {
        var targets = new List<HarmonyTargetSpec>();
        HarmonyTargetSpec? current = null;

        foreach (var attr in attrs)
        {
            var part = ExtractSingleHarmonyTarget(attr);
            if (current == null)
            {
                current = part;
                continue;
            }

            // If this [HarmonyPatch] re-specifies a field already set on the current target,
            // it begins a distinct target rather than refining the same target.
            bool overlaps =
                (part.TargetType != null && current.TargetType != null) ||
                (part.MethodName != null && current.MethodName != null) ||
                (part.MethodType != null && current.MethodType != null) ||
                (part.ArgumentTypes != null && current.ArgumentTypes != null) ||
                (part.ArgumentVariations != null && current.ArgumentVariations != null);

            if (overlaps)
            {
                targets.Add(current);
                current = new HarmonyTargetSpec(
                    part.TargetType ?? current.TargetType,
                    part.TargetType != null ? part.TargetAssembly : current.TargetAssembly,
                    part.MethodName,
                    part.MethodType,
                    part.ArgumentTypes,
                    part.ArgumentVariations);
            }
            else
            {
                current = new HarmonyTargetSpec(
                    part.TargetType ?? current.TargetType,
                    part.TargetType != null ? part.TargetAssembly : current.TargetAssembly,
                    part.MethodName ?? current.MethodName,
                    part.MethodType ?? current.MethodType,
                    part.ArgumentTypes ?? current.ArgumentTypes,
                    part.ArgumentVariations ?? current.ArgumentVariations);
            }
        }

        if (current != null)
        {
            targets.Add(current);
        }

        return targets;
    }

    private static HarmonyTargetSpec MergeHarmonyTarget(HarmonyTargetSpec parent, HarmonyTargetSpec child)
    {
        bool overridesType = !string.IsNullOrEmpty(child.TargetType) &&
            !string.Equals(child.TargetType, parent.TargetType, StringComparison.Ordinal);
        bool overridesMethod = !string.IsNullOrEmpty(child.MethodName) &&
            !string.IsNullOrEmpty(parent.MethodName) &&
            !string.Equals(child.MethodName, parent.MethodName, StringComparison.Ordinal);

        if (overridesType)
        {
            return child;
        }

        return new HarmonyTargetSpec(
            child.TargetType ?? parent.TargetType,
            child.TargetType != null ? child.TargetAssembly : parent.TargetAssembly,
            child.MethodName ?? parent.MethodName,
            overridesMethod ? child.MethodType : (child.MethodType ?? parent.MethodType),
            overridesMethod ? child.ArgumentTypes : (child.ArgumentTypes ?? parent.ArgumentTypes),
            overridesMethod ? child.ArgumentVariations : (child.ArgumentVariations ?? parent.ArgumentVariations));
    }

    private static List<string>? ApplyArgumentVariations(List<string>? argTypes, List<int>? argVariations)
    {
        if (argTypes == null) return null;
        if (argVariations == null || argVariations.Count == 0) return argTypes;

        var resolved = new List<string>(argTypes.Count);
        for (int i = 0; i < argTypes.Count; i++)
        {
            string t = argTypes[i];
            int variation = i < argVariations.Count ? argVariations[i] : 0;
            // HarmonyLib.ArgumentType: 0 = Normal, 1 = Ref, 2 = Out, 3 = Pointer
            if ((variation == 1 || variation == 2) && !t.EndsWith("&", StringComparison.Ordinal))
            {
                t += "&";
            }
            else if (variation == 3 && !t.EndsWith("*", StringComparison.Ordinal))
            {
                t += "*";
            }
            resolved.Add(t);
        }
        return resolved;
    }

    private static void ValidateHarmonyPatchTarget(
        string patchClass,
        string? patchMethodName,
        HarmonyTargetSpec spec,
        Dictionary<string, ITypeDefinition> gameTypes,
        string gameAsmName,
        List<object> brokenHarmonyPatches)
    {
        if (string.IsNullOrEmpty(spec.TargetType))
        {
            return;
        }

        // Only validate targets that belong to sts2 (or string-typed names that look like MegaCrit.Sts2.* / unresolved)
        bool targetsGame =
            string.Equals(spec.TargetAssembly, gameAsmName, StringComparison.OrdinalIgnoreCase) ||
            (spec.TargetAssembly == null && (spec.TargetType.StartsWith("MegaCrit.Sts2.", StringComparison.Ordinal) || gameTypes.ContainsKey(spec.TargetType)));

        if (!targetsGame)
        {
            return;
        }

        if (!gameTypes.TryGetValue(spec.TargetType, out var targetType))
        {
            brokenHarmonyPatches.Add(new
            {
                patch_class = patchClass,
                patch_method = patchMethodName,
                target_type = spec.TargetType,
                target_method = spec.MethodName,
                method_type = FormatMethodType(spec.MethodType),
                reason = "target_type_not_found"
            });
            return;
        }

        // HarmonyLib.MethodType enum:
        // 0 = Normal, 1 = Getter, 2 = Setter, 3 = Constructor, 4 = StaticConstructor, 5 = Enumerator, 6 = Async
        int mt = spec.MethodType ?? 0;
        string? expectedClrName = mt switch
        {
            1 => string.IsNullOrEmpty(spec.MethodName) ? null : "get_" + spec.MethodName,
            2 => string.IsNullOrEmpty(spec.MethodName) ? null : "set_" + spec.MethodName,
            3 => ".ctor",
            4 => ".cctor",
            _ => spec.MethodName
        };

        if (string.IsNullOrEmpty(expectedClrName))
        {
            return;
        }

        var matchingMethods = targetType.Methods
            .Concat(targetType.GetAccessors())
            .Where(m => m.Name.Equals(expectedClrName, StringComparison.Ordinal))
            .ToList();

        if (matchingMethods.Count == 0 && mt is 0 or 1 or 2)
        {
            // Also check inherited methods/accessors if not declared directly
            matchingMethods = targetType.GetAllBaseTypes()
                .SelectMany(bt => bt.GetMethods(null, GetMemberOptions.IgnoreInheritedMembers)
                    .Concat(bt.GetAccessors(null, GetMemberOptions.IgnoreInheritedMembers)))
                .Where(m => m.Name.Equals(expectedClrName, StringComparison.Ordinal))
                .ToList();
        }

        if (matchingMethods.Count == 0)
        {
            brokenHarmonyPatches.Add(new
            {
                patch_class = patchClass,
                patch_method = patchMethodName,
                target_type = spec.TargetType,
                target_method = expectedClrName,
                method_type = FormatMethodType(spec.MethodType),
                reason = "target_method_not_found"
            });
            return;
        }

        var resolvedArgTypes = ApplyArgumentVariations(spec.ArgumentTypes, spec.ArgumentVariations);
        if (resolvedArgTypes != null)
        {
            bool argMatch = matchingMethods.Any(m =>
                m.Parameters.Count == resolvedArgTypes.Count &&
                m.Parameters.Select((p, idx) => TypesCompatible(resolvedArgTypes[idx], FormatParamTypeForCompare(p))).All(x => x));

            if (!argMatch)
            {
                brokenHarmonyPatches.Add(new
                {
                    patch_class = patchClass,
                    patch_method = patchMethodName,
                    target_type = spec.TargetType,
                    target_method = expectedClrName,
                    method_type = FormatMethodType(spec.MethodType),
                    expected_args = resolvedArgTypes,
                    available_overloads = matchingMethods
                        .Take(6)
                        .Select(m => $"{m.Name}({string.Join(", ", m.Parameters.Select(FormatITypeParameter))})")
                        .ToList(),
                    reason = "target_overload_not_found"
                });
            }
        }
    }

    private static string FormatMethodType(int? mt) => mt switch
    {
        null or 0 => "Normal",
        1 => "Getter",
        2 => "Setter",
        3 => "Constructor",
        4 => "StaticConstructor",
        5 => "Enumerator",
        6 => "Async",
        _ => mt.Value.ToString()
    };

    internal sealed class SigTypeNameProvider : ISignatureTypeProvider<string, object?>
    {
        public string GetPrimitiveType(PrimitiveTypeCode typeCode) => typeCode switch
        {
            PrimitiveTypeCode.Void => "System.Void",
            PrimitiveTypeCode.Boolean => "System.Boolean",
            PrimitiveTypeCode.Char => "System.Char",
            PrimitiveTypeCode.SByte => "System.SByte",
            PrimitiveTypeCode.Byte => "System.Byte",
            PrimitiveTypeCode.Int16 => "System.Int16",
            PrimitiveTypeCode.UInt16 => "System.UInt16",
            PrimitiveTypeCode.Int32 => "System.Int32",
            PrimitiveTypeCode.UInt32 => "System.UInt32",
            PrimitiveTypeCode.Int64 => "System.Int64",
            PrimitiveTypeCode.UInt64 => "System.UInt64",
            PrimitiveTypeCode.Single => "System.Single",
            PrimitiveTypeCode.Double => "System.Double",
            PrimitiveTypeCode.String => "System.String",
            PrimitiveTypeCode.IntPtr => "System.IntPtr",
            PrimitiveTypeCode.UIntPtr => "System.UIntPtr",
            PrimitiveTypeCode.Object => "System.Object",
            PrimitiveTypeCode.TypedReference => "System.TypedReference",
            _ => typeCode.ToString()
        };

        public string GetTypeFromDefinition(MetadataReader reader, TypeDefinitionHandle handle, byte rawTypeKind)
            => IlHelper.GetTypeName(reader, reader.GetTypeDefinition(handle));

        public string GetTypeFromReference(MetadataReader reader, TypeReferenceHandle handle, byte rawTypeKind)
            => GetFullTypeRefName(reader, handle);

        public string GetTypeFromSpecification(MetadataReader reader, object? genericContext, TypeSpecificationHandle handle, byte rawTypeKind)
            => reader.GetTypeSpecification(handle).DecodeSignature(this, genericContext);

        public string GetSZArrayType(string elementType) => elementType + "[]";
        public string GetArrayType(string elementType, ArrayShape shape) => elementType + "[" + new string(',', Math.Max(0, shape.Rank - 1)) + "]";
        public string GetByReferenceType(string elementType) => elementType + "&";
        public string GetPointerType(string elementType) => elementType + "*";
        public string GetPinnedType(string elementType) => elementType;
        public string GetModifiedType(string modifier, string unmodifiedType, bool isRequired) => unmodifiedType;
        public string GetGenericInstantiation(string genericType, ImmutableArray<string> typeArguments)
            => $"{genericType}<{string.Join(", ", typeArguments)}>";
        public string GetGenericMethodParameter(object? genericContext, int index) => $"!!{index}";
        public string GetGenericTypeParameter(object? genericContext, int index) => $"!{index}";
        public string GetFunctionPointerType(MethodSignature<string> signature) => "fnptr";
    }

    private sealed class GenericBaseTypeFinder : ISignatureTypeProvider<string, object?>
    {
        private readonly HashSet<AssemblyReferenceHandle> _targetAsmRefs;

        public GenericBaseTypeFinder(HashSet<AssemblyReferenceHandle> targetAsmRefs)
        {
            _targetAsmRefs = targetAsmRefs;
        }

        public string GetPrimitiveType(PrimitiveTypeCode typeCode) => "";
        public string GetTypeFromDefinition(MetadataReader reader, TypeDefinitionHandle handle, byte rawTypeKind) => "";
        public string GetTypeFromReference(MetadataReader reader, TypeReferenceHandle handle, byte rawTypeKind)
        {
            return TargetsGameAssembly(reader, handle, _targetAsmRefs) ? GetFullTypeRefName(reader, handle) : "";
        }
        public string GetTypeFromSpecification(MetadataReader reader, object? genericContext, TypeSpecificationHandle handle, byte rawTypeKind) => "";
        public string GetSZArrayType(string elementType) => "";
        public string GetArrayType(string elementType, ArrayShape shape) => "";
        public string GetByReferenceType(string elementType) => "";
        public string GetPointerType(string elementType) => "";
        public string GetPinnedType(string elementType) => "";
        public string GetModifiedType(string modifier, string unmodifiedType, bool isRequired) => unmodifiedType;
        public string GetGenericInstantiation(string genericType, ImmutableArray<string> typeArguments) => genericType;
        public string GetGenericMethodParameter(object? genericContext, int index) => "";
        public string GetGenericTypeParameter(object? genericContext, int index) => "";
        public string GetFunctionPointerType(MethodSignature<string> signature) => "";
    }
}
