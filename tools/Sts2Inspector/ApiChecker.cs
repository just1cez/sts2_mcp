using System;
using System.Collections.Generic;
using System.Collections.Immutable;
using System.IO;
using System.Linq;
using System.Reflection;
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
        var gameNamespaces = new HashSet<string>(StringComparer.Ordinal);
        foreach (var td in gameDecompiler.TypeSystem.MainModule.TypeDefinitions)
        {
            gameTypes[td.ReflectionName] = td;
            if (!string.IsNullOrEmpty(td.Namespace))
            {
                gameNamespaces.Add(td.Namespace);
            }
        }

        var missingTypes = new List<object>();
        var missingTypeSet = new HashSet<string>(StringComparer.Ordinal);
        var missingMembers = new List<object>();
        var brokenOverrides = new List<object>();
        var brokenHarmonyPatches = new List<object>();

        int checkedRefsCount = 0;
        int checkedOverridesCount = 0;
        int checkedHarmonyPatchesCount = 0;

        // 1. Scan TypeRef, MemberRef, and subclass override/abstract contracts in mod.dll targeting gameAsmName
        var modDecompiler = CreateDecompiler(modDllPath, Path.GetDirectoryName(sts2DllPath));
        bool ignoresAccessChecks = HasIgnoresAccessChecksTo(modDecompiler.TypeSystem.MainModule, gameAsmName);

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
                    var (found, reason) = VerifyFieldInHierarchy(gameType, memberName, fieldType, ignoresAccessChecks);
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
                        sig.ParameterTypes,
                        ignoresAccessChecks);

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

            // 1c. Check virtual/abstract override drift and unimplemented abstract/interface members
            CheckModOverridesAndAbstracts(
                md,
                sigProvider,
                targetAsmRefs,
                gameTypes,
                ignoresAccessChecks,
                brokenOverrides,
                ref checkedOverridesCount);
        }

        // 2. Check [HarmonyPatch(...)] attributes in mod.dll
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
                                gameNamespaces,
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
                        gameNamespaces,
                        gameAsmName,
                        brokenHarmonyPatches);
                }
            }
        }

        bool compatible = missingTypes.Count == 0 &&
                          missingMembers.Count == 0 &&
                          brokenOverrides.Count == 0 &&
                          brokenHarmonyPatches.Count == 0;
        var report = new
        {
            compatible,
            game_dll = Path.GetFullPath(sts2DllPath),
            mod_dll = Path.GetFullPath(modDllPath),
            game_assembly = gameAsmName,
            checked_refs_count = checkedRefsCount,
            checked_overrides_count = checkedOverridesCount,
            checked_harmony_patches_count = checkedHarmonyPatchesCount,
            missing_types = missingTypes,
            missing_members = missingMembers,
            broken_overrides = brokenOverrides,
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

    private static bool HasIgnoresAccessChecksTo(IModule modModule, string targetAsmName)
    {
        foreach (var attr in modModule.GetAssemblyAttributes())
        {
            if (attr.AttributeType.Name is not ("IgnoresAccessChecksToAttribute" or "IgnoresAccessChecksTo"))
                continue;
            foreach (var arg in attr.FixedArguments)
            {
                if (arg.Value is string s && s.Equals(targetAsmName, StringComparison.OrdinalIgnoreCase))
                    return true;
            }
        }
        return false;
    }

    private static bool IsExternallyAccessible(Accessibility accessibility, bool ignoresAccessChecks)
    {
        if (ignoresAccessChecks) return true;
        return accessibility is Accessibility.Public
            or Accessibility.Protected
            or Accessibility.ProtectedOrInternal;
    }

    private static (bool Found, string Reason) VerifyFieldInHierarchy(
        ITypeDefinition type,
        string name,
        string refFieldType,
        bool ignoresAccessChecks)
    {
        bool anyNamed = false;
        bool matchedInaccessible = false;
        foreach (var bt in type.GetAllBaseTypes())
        {
            foreach (var f in bt.GetFields(null, GetMemberOptions.IgnoreInheritedMembers))
            {
                if (!f.Name.Equals(name, StringComparison.Ordinal))
                    continue;
                anyNamed = true;
                if (TypesCompatible(refFieldType, FormatITypeForCompare(f.ReturnType)))
                {
                    if (IsExternallyAccessible(f.Accessibility, ignoresAccessChecks))
                        return (true, "ok");
                    matchedInaccessible = true;
                }
            }
        }
        if (matchedInaccessible) return (false, "field_inaccessible");
        return anyNamed ? (false, "field_type_mismatch") : (false, "field_not_found");
    }

    private static (bool Found, string Reason, List<string> Available) VerifyMethodInHierarchy(
        ITypeDefinition type,
        string methodName,
        bool isInstance,
        int genericArity,
        string refReturnType,
        ImmutableArray<string> refParamTypes,
        bool ignoresAccessChecks)
    {
        bool isCtor = methodName is ".ctor" or ".cctor";
        var candidates = new List<IMethod>();
        var seenTokens = new HashSet<(IModule?, EntityHandle)>();

        void AddCandidate(IMethod m)
        {
            if (seenTokens.Add((m.ParentModule, m.MetadataToken)))
            {
                candidates.Add(m);
            }
        }

        if (isCtor)
        {
            foreach (var m in type.Methods.Where(m => m.Name.Equals(methodName, StringComparison.Ordinal)))
                AddCandidate(m);
        }
        else
        {
            foreach (var bt in type.GetAllBaseTypes())
            {
                foreach (var m in bt.GetMethods(null, GetMemberOptions.IgnoreInheritedMembers))
                {
                    if (m.Name.Equals(methodName, StringComparison.Ordinal))
                        AddCandidate(m);
                }
                foreach (var acc in bt.GetAccessors(null, GetMemberOptions.IgnoreInheritedMembers))
                {
                    if (acc.Name.Equals(methodName, StringComparison.Ordinal))
                        AddCandidate(acc);
                }
            }
        }

        if (candidates.Count == 0)
        {
            return (false, "method_not_found", new List<string>());
        }

        bool matchedInaccessible = false;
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
                if (IsExternallyAccessible(cand.Accessibility, ignoresAccessChecks))
                {
                    return (true, "ok", new List<string>());
                }
                matchedInaccessible = true;
            }
        }

        var available = candidates
            .Take(8)
            .Select(m => $"{m.Accessibility.ToString().ToLowerInvariant()} {(m.IsStatic ? "static " : "")}{FormatReturnTypeForCompare(m)} {m.Name}({string.Join(", ", m.Parameters.Select(FormatITypeParameter))})")
            .Distinct()
            .ToList();
        return (false, matchedInaccessible ? "method_inaccessible" : "signature_mismatch", available);
    }

    private sealed record ModMethodDefInfo(
        string Name,
        MethodAttributes Attributes,
        int GenericArity,
        string ReturnType,
        ImmutableArray<string> ParameterTypes,
        string FormattedSignature)
    {
        public bool IsStatic => (Attributes & MethodAttributes.Static) != 0;
        public bool IsVirtual => (Attributes & MethodAttributes.Virtual) != 0;
        public bool IsNewSlot => (Attributes & MethodAttributes.NewSlot) != 0;
        public bool IsAbstract => (Attributes & MethodAttributes.Abstract) != 0;
        public bool IsFinal => (Attributes & MethodAttributes.Final) != 0;
        public bool IsPublic => (Attributes & MethodAttributes.MemberAccessMask) == MethodAttributes.Public;
    }

    private sealed record ModExplicitImplInfo(
        string DeclaringType,
        string MethodName,
        int? GenericArity,
        ImmutableArray<string>? ParameterTypes);

    private sealed record ModTypeDefInfo(
        TypeDefinitionHandle Handle,
        string FullName,
        bool IsInterface,
        bool IsAbstract,
        EntityHandle BaseTypeHandle,
        List<EntityHandle> InterfaceHandles,
        List<ModMethodDefInfo> Methods,
        List<ModExplicitImplInfo> ExplicitImpls);

    private static void CheckModOverridesAndAbstracts(
        MetadataReader md,
        SigTypeNameProvider sigProvider,
        HashSet<AssemblyReferenceHandle> targetAsmRefs,
        Dictionary<string, ITypeDefinition> gameTypes,
        bool ignoresAccessChecks,
        List<object> brokenOverrides,
        ref int checkedOverridesCount)
    {
        var modTypesByHandle = new Dictionary<TypeDefinitionHandle, ModTypeDefInfo>();
        var modTypesByName = new Dictionary<string, ModTypeDefInfo>(StringComparer.Ordinal);

        foreach (var tdHandle in md.TypeDefinitions)
        {
            var td = md.GetTypeDefinition(tdHandle);
            string rawName = md.GetString(td.Name);
            if (rawName == "<Module>") continue;

            string fullName = IlHelper.GetTypeName(md, td);
            bool isInterface = (td.Attributes & TypeAttributes.Interface) != 0;
            bool isAbstract = (td.Attributes & TypeAttributes.Abstract) != 0;

            var ifaceHandles = new List<EntityHandle>();
            foreach (var iiHandle in td.GetInterfaceImplementations())
            {
                ifaceHandles.Add(md.GetInterfaceImplementation(iiHandle).Interface);
            }

            var methods = new List<ModMethodDefInfo>();
            foreach (var mh in td.GetMethods())
            {
                var m = md.GetMethodDefinition(mh);
                string mName = md.GetString(m.Name);
                try
                {
                    var sig = m.DecodeSignature(sigProvider, genericContext: null);
                    string formattedSig = $"{((m.Attributes & MethodAttributes.Static) != 0 ? "static " : "")}{sig.ReturnType} {mName}({string.Join(", ", sig.ParameterTypes)})";
                    methods.Add(new ModMethodDefInfo(
                        mName,
                        m.Attributes,
                        sig.GenericParameterCount,
                        sig.ReturnType,
                        sig.ParameterTypes,
                        formattedSig));
                }
                catch
                {
                    // Skip methods with unparseable signatures
                }
            }

            var explicitImpls = new List<ModExplicitImplInfo>();
            foreach (var implHandle in td.GetMethodImplementations())
            {
                var impl = md.GetMethodImplementation(implHandle);
                if (impl.MethodDeclaration.Kind == HandleKind.MemberReference)
                {
                    var mr = md.GetMemberReference((MemberReferenceHandle)impl.MethodDeclaration);
                    string? declType = ResolveParentIfGameType(md, mr.Parent, targetAsmRefs);
                    if (!string.IsNullOrEmpty(declType))
                    {
                        string declName = md.GetString(mr.Name);
                        try
                        {
                            var sig = mr.DecodeMethodSignature(sigProvider, genericContext: null);
                            explicitImpls.Add(new ModExplicitImplInfo(declType, declName, sig.GenericParameterCount, sig.ParameterTypes));
                        }
                        catch
                        {
                            explicitImpls.Add(new ModExplicitImplInfo(declType, declName, null, null));
                        }
                    }
                }
            }

            var info = new ModTypeDefInfo(tdHandle, fullName, isInterface, isAbstract, td.BaseType, ifaceHandles, methods, explicitImpls);
            modTypesByHandle[tdHandle] = info;
            modTypesByName[fullName] = info;
        }

        foreach (var modType in modTypesByHandle.Values)
        {
            if (modType.IsInterface || modType.FullName.Contains('<'))
                continue;

            // Walk base class chain: intermediate mod base classes -> first sts2.dll base class (if any)
            var modBaseChain = new List<ModTypeDefInfo>();
            ITypeDefinition? gameBaseType = null;
            List<string>? gameBaseGenericArgs = null;

            var visitedHandles = new HashSet<TypeDefinitionHandle> { modType.Handle };
            EntityHandle curBase = modType.BaseTypeHandle;
            for (int depth = 0; depth < 32 && !curBase.IsNil; depth++)
            {
                if (curBase.Kind == HandleKind.TypeDefinition)
                {
                    var nextHandle = (TypeDefinitionHandle)curBase;
                    if (!visitedHandles.Add(nextHandle) || !modTypesByHandle.TryGetValue(nextHandle, out var baseMod))
                        break;
                    modBaseChain.Add(baseMod);
                    curBase = baseMod.BaseTypeHandle;
                }
                else
                {
                    var (gName, gArgs) = TryResolveGameTypeWithArgs(md, curBase, targetAsmRefs, sigProvider);
                    if (!string.IsNullOrEmpty(gName) && gameTypes.TryGetValue(gName, out var foundGameBase))
                    {
                        gameBaseType = foundGameBase;
                        gameBaseGenericArgs = gArgs;
                    }
                    break;
                }
            }

            // Collect all sts2.dll interfaces implemented by modType (direct, via mod bases, via game base, and base interfaces)
            var gameInterfaces = new List<(ITypeDefinition InterfaceDef, List<string>? TypeArgs)>();
            var seenInterfaces = new HashSet<string>(StringComparer.Ordinal);

            void CollectGameInterface(ITypeDefinition ifaceDef, List<string>? typeArgs)
            {
                string key = typeArgs is { Count: > 0 }
                    ? $"{ifaceDef.ReflectionName}<{string.Join(",", typeArgs)}>"
                    : ifaceDef.ReflectionName;
                if (!seenInterfaces.Add(key)) return;
                gameInterfaces.Add((ifaceDef, typeArgs));

                foreach (var baseIface in ifaceDef.DirectBaseTypes)
                {
                    var def = baseIface.GetDefinition();
                    if (def != null && def.Kind == TypeKind.Interface && gameTypes.ContainsKey(def.ReflectionName))
                    {
                        List<string>? subArgs = null;
                        if (baseIface is ParameterizedType pt)
                        {
                            subArgs = pt.TypeArguments
                                .Select(ta => SubstituteGenericTypeArgs(FormatITypeForCompare(ta), typeArgs))
                                .ToList();
                        }
                        CollectGameInterface(def, subArgs);
                    }
                }
            }

            foreach (var t in Enumerable.Repeat(modType, 1).Concat(modBaseChain))
            {
                foreach (var ih in t.InterfaceHandles)
                {
                    var (iName, iArgs) = TryResolveGameTypeWithArgs(md, ih, targetAsmRefs, sigProvider);
                    if (!string.IsNullOrEmpty(iName) && gameTypes.TryGetValue(iName, out var gIface) && gIface.Kind == TypeKind.Interface)
                    {
                        CollectGameInterface(gIface, iArgs);
                    }
                }
            }

            if (gameBaseType != null)
            {
                foreach (var bt in gameBaseType.GetAllBaseTypes())
                {
                    if (bt.Kind != TypeKind.Interface) continue;
                    var def = bt.GetDefinition();
                    if (def != null && gameTypes.ContainsKey(def.ReflectionName))
                    {
                        List<string>? iArgs = null;
                        if (bt is ParameterizedType pt)
                        {
                            iArgs = pt.TypeArguments
                                .Select(ta => SubstituteGenericTypeArgs(FormatITypeForCompare(ta), gameBaseGenericArgs))
                                .ToList();
                        }
                        CollectGameInterface(def, iArgs);
                    }
                }
            }

            if (gameBaseType == null && gameInterfaces.Count == 0)
                continue;

            // 1. Check virtual/abstract override drift on subclasses of sts2.dll types
            if (gameBaseType != null)
            {
                var baseHierarchyMethods = CollectNonInterfaceBaseMethods(gameBaseType);

                foreach (var m in modType.Methods)
                {
                    if (!m.IsVirtual || m.IsNewSlot || m.IsStatic || m.Name.Contains('<'))
                        continue;

                    checkedOverridesCount++;

                    if (IsSystemObjectVirtual(m))
                        continue;

                    // Check intermediate mod base classes first
                    bool matchedModBase = modBaseChain.Any(mb => mb.Methods.Any(bm =>
                        !bm.IsStatic &&
                        bm.IsVirtual &&
                        !bm.IsFinal &&
                        bm.Name.Equals(m.Name, StringComparison.Ordinal) &&
                        bm.GenericArity == m.GenericArity &&
                        bm.ParameterTypes.Length == m.ParameterTypes.Length &&
                        ReturnTypesOverrideCompatible(m.ReturnType, bm.ReturnType, gameTypes, modTypesByName) &&
                        ParametersCompatible(m.ParameterTypes, bm.ParameterTypes)));

                    if (matchedModBase)
                        continue;

                    var sameNameBase = baseHierarchyMethods
                        .Where(bm => !bm.IsStatic && bm.Name.Equals(m.Name, StringComparison.Ordinal))
                        .ToList();

                    if (sameNameBase.Count == 0)
                    {
                        brokenOverrides.Add(new
                        {
                            mod_type = modType.FullName,
                            base_type = gameBaseType.ReflectionName,
                            member = m.Name,
                            signature = m.FormattedSignature,
                            reason = "override_base_not_found",
                            available_overloads = new List<string>()
                        });
                        continue;
                    }

                    bool foundValid = false;
                    bool matchedNotVirtual = false;
                    bool matchedInaccessible = false;

                    foreach (var cand in sameNameBase)
                    {
                        if (cand.TypeParameters.Count != m.GenericArity)
                            continue;
                        if (cand.Parameters.Count != m.ParameterTypes.Length)
                            continue;

                        string candRet = SubstituteGenericTypeArgs(FormatReturnTypeForCompare(cand), gameBaseGenericArgs);
                        if (!ReturnTypesOverrideCompatible(m.ReturnType, candRet, gameTypes, modTypesByName))
                            continue;

                        bool paramsMatch = true;
                        for (int i = 0; i < m.ParameterTypes.Length; i++)
                        {
                            string candParam = SubstituteGenericTypeArgs(FormatParamTypeForCompare(cand.Parameters[i]), gameBaseGenericArgs);
                            if (!TypesCompatible(m.ParameterTypes[i], candParam))
                            {
                                paramsMatch = false;
                                break;
                            }
                        }
                        if (!paramsMatch)
                            continue;

                        bool isOverridable = (cand.IsVirtual || cand.IsAbstract || cand.IsOverride) && !cand.IsSealed;
                        if (!isOverridable)
                        {
                            matchedNotVirtual = true;
                            continue;
                        }

                        if (!IsExternallyAccessible(cand.Accessibility, ignoresAccessChecks))
                        {
                            matchedInaccessible = true;
                            continue;
                        }

                        foundValid = true;
                        break;
                    }

                    if (!foundValid)
                    {
                        string reason = matchedNotVirtual
                            ? "override_base_not_virtual"
                            : matchedInaccessible
                                ? "override_base_inaccessible"
                                : "override_signature_mismatch";

                        var available = sameNameBase
                            .Take(8)
                            .Select(bm => $"{bm.Accessibility.ToString().ToLowerInvariant()} {(bm.IsAbstract ? "abstract " : bm.IsVirtual || bm.IsOverride ? "virtual " : "")}{SubstituteGenericTypeArgs(FormatReturnTypeForCompare(bm), gameBaseGenericArgs)} {bm.Name}({string.Join(", ", bm.Parameters.Select(p => SubstituteGenericTypeArgs(FormatParamTypeForCompare(p), gameBaseGenericArgs)))})")
                            .Distinct()
                            .ToList();

                        brokenOverrides.Add(new
                        {
                            mod_type = modType.FullName,
                            base_type = gameBaseType.ReflectionName,
                            member = m.Name,
                            signature = m.FormattedSignature,
                            reason,
                            available_overloads = available
                        });
                    }
                }
            }

            // 2. Check concrete subclasses implement all abstract members of sts2.dll base types & interfaces
            if (!modType.IsAbstract)
            {
                var allModHierarchyTypes = Enumerable.Repeat(modType, 1).Concat(modBaseChain).ToList();

                // 2a. Abstract members from sts2.dll base class hierarchy
                if (gameBaseType != null)
                {
                    var unimplementedGameAbstracts = CollectUnimplementedAbstractBaseMethods(gameBaseType, gameBaseGenericArgs);
                    foreach (var (declTypeName, reqMethod, reqRet, reqParams) in unimplementedGameAbstracts)
                    {
                        checkedOverridesCount++;
                        bool implemented = allModHierarchyTypes.Any(mt => mt.Methods.Any(mm =>
                            !mm.IsAbstract &&
                            !mm.IsStatic &&
                            mm.IsVirtual &&
                            !mm.IsNewSlot &&
                            mm.Name.Equals(reqMethod.Name, StringComparison.Ordinal) &&
                            mm.GenericArity == reqMethod.TypeParameters.Count &&
                            mm.ParameterTypes.Length == reqParams.Length &&
                            ReturnTypesOverrideCompatible(mm.ReturnType, reqRet, gameTypes, modTypesByName) &&
                            ParametersCompatible(mm.ParameterTypes, reqParams)));

                        if (!implemented)
                        {
                            string reqSig = $"{reqRet} {reqMethod.Name}({string.Join(", ", reqParams)})";
                            brokenOverrides.Add(new
                            {
                                mod_type = modType.FullName,
                                base_type = declTypeName,
                                member = reqMethod.Name,
                                signature = reqSig,
                                reason = "unimplemented_abstract_member",
                                available_overloads = new List<string>()
                            });
                        }
                    }
                }

                // 2b. Abstract members from sts2.dll interfaces
                var gameBaseConcreteMethods = gameBaseType != null
                    ? CollectNonInterfaceBaseMethods(gameBaseType).Where(m => !m.IsAbstract).ToList()
                    : new List<IMethod>();

                foreach (var (ifaceDef, ifaceArgs) in gameInterfaces)
                {
                    var ifaceMethods = CollectDeclaredMethodsUnique(ifaceDef)
                        .Where(m => m.IsAbstract)
                        .ToList();

                    foreach (var im in ifaceMethods)
                    {
                        checkedOverridesCount++;
                        string reqRet = SubstituteGenericTypeArgs(FormatReturnTypeForCompare(im), ifaceArgs);
                        var reqParams = im.Parameters
                            .Select(p => SubstituteGenericTypeArgs(FormatParamTypeForCompare(p), ifaceArgs))
                            .ToImmutableArray();

                        // Implemented via explicit MethodImpl on mod class or mod base class
                        bool implExplicitMod = allModHierarchyTypes.Any(mt => mt.ExplicitImpls.Any(ei =>
                            ei.DeclaringType.Equals(ifaceDef.ReflectionName, StringComparison.Ordinal) &&
                            ei.MethodName.Equals(im.Name, StringComparison.Ordinal) &&
                            (!ei.GenericArity.HasValue || ei.GenericArity.Value == im.TypeParameters.Count) &&
                            (!ei.ParameterTypes.HasValue || ParametersCompatible(ei.ParameterTypes.Value, reqParams))));

                        // Implemented via public method on mod class or mod base class
                        bool implImplicitMod = !implExplicitMod && allModHierarchyTypes.Any(mt => mt.Methods.Any(mm =>
                            !mm.IsAbstract &&
                            mm.IsPublic &&
                            mm.IsStatic == im.IsStatic &&
                            mm.Name.Equals(im.Name, StringComparison.Ordinal) &&
                            mm.GenericArity == im.TypeParameters.Count &&
                            mm.ParameterTypes.Length == reqParams.Length &&
                            TypesCompatible(mm.ReturnType, reqRet) &&
                            ParametersCompatible(mm.ParameterTypes, reqParams)));

                        // Implemented by game base class (implicit public or explicit interface impl)
                        bool implGameBase = !implExplicitMod && !implImplicitMod && gameBaseConcreteMethods.Any(gm =>
                        {
                            if (gm.ExplicitlyImplementedInterfaceMembers.Any(e =>
                                e.Name.Equals(im.Name, StringComparison.Ordinal) &&
                                string.Equals(e.DeclaringTypeDefinition?.ReflectionName, ifaceDef.ReflectionName, StringComparison.Ordinal)))
                            {
                                return true;
                            }
                            if (gm.Accessibility != Accessibility.Public || gm.IsStatic != im.IsStatic)
                                return false;
                            if (!gm.Name.Equals(im.Name, StringComparison.Ordinal) ||
                                gm.TypeParameters.Count != im.TypeParameters.Count ||
                                gm.Parameters.Count != reqParams.Length)
                                return false;
                            string gmRet = SubstituteGenericTypeArgs(FormatReturnTypeForCompare(gm), gameBaseGenericArgs);
                            if (!TypesCompatible(gmRet, reqRet))
                                return false;
                            for (int i = 0; i < reqParams.Length; i++)
                            {
                                string gmParam = SubstituteGenericTypeArgs(FormatParamTypeForCompare(gm.Parameters[i]), gameBaseGenericArgs);
                                if (!TypesCompatible(gmParam, reqParams[i]))
                                    return false;
                            }
                            return true;
                        });

                        if (!implExplicitMod && !implImplicitMod && !implGameBase)
                        {
                            string reqSig = $"{(im.IsStatic ? "static " : "")}{reqRet} {im.Name}({string.Join(", ", reqParams)})";
                            brokenOverrides.Add(new
                            {
                                mod_type = modType.FullName,
                                base_type = ifaceDef.ReflectionName,
                                member = im.Name,
                                signature = reqSig,
                                reason = "unimplemented_interface_member",
                                available_overloads = new List<string>()
                            });
                        }
                    }
                }
            }
        }
    }

    private static (string? TypeName, List<string>? TypeArgs) TryResolveGameTypeWithArgs(
        MetadataReader md,
        EntityHandle handle,
        HashSet<AssemblyReferenceHandle> targetAsmRefs,
        SigTypeNameProvider sigProvider)
    {
        if (handle.Kind == HandleKind.TypeReference)
        {
            var trh = (TypeReferenceHandle)handle;
            return TargetsGameAssembly(md, trh, targetAsmRefs)
                ? (GetFullTypeRefName(md, trh), null)
                : (null, null);
        }

        if (handle.Kind == HandleKind.TypeSpecification)
        {
            var ts = md.GetTypeSpecification((TypeSpecificationHandle)handle);
            var baseFinder = new GenericBaseTypeFinder(targetAsmRefs);
            string baseName = ts.DecodeSignature(baseFinder, genericContext: null);
            if (string.IsNullOrEmpty(baseName))
                return (null, null);

            string fullSig = ts.DecodeSignature(sigProvider, genericContext: null);
            var (_, args) = SplitGenericInstantiation(fullSig.Replace(" ", ""));
            return (baseName, args);
        }

        return (null, null);
    }

    private static List<IMethod> CollectDeclaredMethodsUnique(IType type)
    {
        var list = new List<IMethod>();
        var seen = new HashSet<(IModule?, EntityHandle)>();
        if (type is ITypeDefinition td)
        {
            foreach (var m in td.Methods)
            {
                if (seen.Add((m.ParentModule, m.MetadataToken)))
                    list.Add(m);
            }
        }
        foreach (var m in type.GetMethods(null, GetMemberOptions.IgnoreInheritedMembers))
        {
            if (seen.Add((m.ParentModule, m.MetadataToken)))
                list.Add(m);
        }
        foreach (var c in type.GetConstructors(null, GetMemberOptions.IgnoreInheritedMembers))
        {
            if (seen.Add((c.ParentModule, c.MetadataToken)))
                list.Add(c);
        }
        foreach (var acc in type.GetAccessors(null, GetMemberOptions.IgnoreInheritedMembers))
        {
            if (seen.Add((acc.ParentModule, acc.MetadataToken)))
                list.Add(acc);
        }
        return list;
    }

    private static List<IMethod> CollectNonInterfaceBaseMethods(ITypeDefinition gameBaseType)
    {
        var list = new List<IMethod>();
        var seen = new HashSet<(IModule?, EntityHandle)>();
        foreach (var bt in gameBaseType.GetAllBaseTypes())
        {
            if (bt.Kind == TypeKind.Interface) continue;
            foreach (var m in CollectDeclaredMethodsUnique(bt))
            {
                if (seen.Add((m.ParentModule, m.MetadataToken)))
                    list.Add(m);
            }
        }
        return list;
    }

    private static List<(string DeclaringType, IMethod Method, string ReturnType, ImmutableArray<string> ParamTypes)>
        CollectUnimplementedAbstractBaseMethods(ITypeDefinition gameBaseType, List<string>? gameBaseGenericArgs)
    {
        // Walk from most-derived gameBaseType up to root; track concrete virtual overrides along the way.
        var nonIfaceBases = new List<IType>();
        var visited = new HashSet<string>(StringComparer.Ordinal);
        IType? current = gameBaseType;
        for (int depth = 0; depth < 32 && current != null; depth++)
        {
            if (!visited.Add(current.ReflectionName)) break;
            nonIfaceBases.Add(current);
            current = current.DirectBaseTypes.FirstOrDefault(bt => bt.Kind != TypeKind.Interface);
        }

        var concreteOverrides = new List<(string Name, int GenericArity, ImmutableArray<string> ParamTypes)>();
        var required = new List<(string DeclaringType, IMethod Method, string ReturnType, ImmutableArray<string> ParamTypes)>();
        var seenAbstractKeys = new HashSet<string>(StringComparer.Ordinal);

        foreach (var bt in nonIfaceBases)
        {
            foreach (var m in CollectDeclaredMethodsUnique(bt))
            {
                if (m.IsStatic) continue;
                var pTypes = m.Parameters
                    .Select(p => SubstituteGenericTypeArgs(FormatParamTypeForCompare(p), gameBaseGenericArgs))
                    .ToImmutableArray();

                if (!m.IsAbstract)
                {
                    if (m.IsVirtual || m.IsOverride)
                    {
                        concreteOverrides.Add((m.Name, m.TypeParameters.Count, pTypes));
                    }
                    continue;
                }

                bool alreadyImplemented = concreteOverrides.Any(co =>
                    co.Name.Equals(m.Name, StringComparison.Ordinal) &&
                    co.GenericArity == m.TypeParameters.Count &&
                    ParametersCompatible(co.ParamTypes, pTypes));

                if (!alreadyImplemented)
                {
                    string sigKey = $"{m.Name}|{m.TypeParameters.Count}|{string.Join(",", pTypes)}";
                    if (seenAbstractKeys.Add(sigKey))
                    {
                        string ret = SubstituteGenericTypeArgs(FormatReturnTypeForCompare(m), gameBaseGenericArgs);
                        string declName = bt.GetDefinition()?.ReflectionName ?? bt.ReflectionName;
                        required.Add((declName, m, ret, pTypes));
                    }
                }
            }
        }

        return required;
    }

    private static bool IsSystemObjectVirtual(ModMethodDefInfo m)
    {
        if (m.GenericArity != 0) return false;
        return (m.Name == "ToString" && m.ParameterTypes.Length == 0 && m.ReturnType == "System.String") ||
               (m.Name == "GetHashCode" && m.ParameterTypes.Length == 0 && m.ReturnType == "System.Int32") ||
               (m.Name == "Equals" && m.ParameterTypes.Length == 1 && m.ParameterTypes[0] == "System.Object" && m.ReturnType == "System.Boolean") ||
               (m.Name == "Finalize" && m.ParameterTypes.Length == 0 && m.ReturnType == "System.Void");
    }

    private static bool ParametersCompatible(ImmutableArray<string> left, ImmutableArray<string> right)
    {
        if (left.Length != right.Length) return false;
        for (int i = 0; i < left.Length; i++)
        {
            if (!TypesCompatible(left[i], right[i]))
                return false;
        }
        return true;
    }

    private static bool ReturnTypesOverrideCompatible(
        string overrideRet,
        string baseRet,
        Dictionary<string, ITypeDefinition> gameTypes,
        Dictionary<string, ModTypeDefInfo> modTypesByName)
    {
        if (TypesCompatible(overrideRet, baseRet))
            return true;

        // Support C# 9 covariant return types: override return type derives from or implements base return type
        string cleanOverride = overrideRet.Replace(" ", "");
        string cleanBase = baseRet.Replace(" ", "");
        if (gameTypes.TryGetValue(cleanOverride, out var overrideGameTd))
        {
            if (overrideGameTd.GetAllBaseTypes().Any(bt => TypesCompatible(bt.ReflectionName, cleanBase)))
                return true;
        }
        if (modTypesByName.ContainsKey(cleanOverride))
        {
            // Conservative acceptance for covariant return types declared inside the mod when base is reference type
            if (cleanBase == "System.Object")
                return true;
        }
        return false;
    }

    private static string SubstituteGenericTypeArgs(string typeName, List<string>? typeArgs)
    {
        if (typeArgs == null || typeArgs.Count == 0 || !typeName.Contains('!'))
            return typeName;

        string s = typeName.Replace(" ", "");
        if (s.EndsWith("&", StringComparison.Ordinal))
            return SubstituteGenericTypeArgs(s[..^1], typeArgs) + "&";
        if (s.EndsWith("*", StringComparison.Ordinal))
            return SubstituteGenericTypeArgs(s[..^1], typeArgs) + "*";
        if (s.EndsWith("]", StringComparison.Ordinal))
        {
            int open = s.LastIndexOf('[');
            if (open > 0)
                return SubstituteGenericTypeArgs(s[..open], typeArgs) + s[open..];
        }
        if (s.StartsWith("!", StringComparison.Ordinal) && !s.StartsWith("!!", StringComparison.Ordinal))
        {
            if (int.TryParse(s[1..], out int idx) && idx >= 0 && idx < typeArgs.Count)
                return typeArgs[idx];
            return s;
        }
        var (outer, args) = SplitGenericInstantiation(s);
        if (args != null)
        {
            return $"{outer}<{string.Join(",", args.Select(a => SubstituteGenericTypeArgs(a, typeArgs)))}>";
        }
        return s;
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

    private static bool LooksLikeStringTypeName(string raw)
    {
        string trimmed = raw.Trim();
        if (string.IsNullOrEmpty(trimmed)) return false;
        if (trimmed is ".ctor" or ".cctor") return false;
        return trimmed.Contains('.') || trimmed.Contains('+') || trimmed.Contains(',');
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
        int? positionalMethodType = null;
        for (int i = 0; i < fixedArgs.Length; i++)
        {
            if (fixedArgs[i].Type.Name == "MethodType" && fixedArgs[i].Value != null)
            {
                positionalMethodType = Convert.ToInt32(fixedArgs[i].Value);
            }
        }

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
                // Support all string-typed HarmonyPatch constructors:
                // - HarmonyPatch(string typeName, string methodName, ...)
                // - HarmonyPatch(string typeName) (1-arg namespace/assembly-qualified type name)
                // - HarmonyPatch(string typeName, MethodType methodType, ...) (incl. Constructor/StaticConstructor)
                // - vs HarmonyPatch(string methodName) / HarmonyPatch(string methodName, MethodType.Getter)
                bool isTypeNameArg = false;
                if (i == 0)
                {
                    if (fixedArgs.Length >= 2 && fixedArgs[1].Type.ReflectionName == "System.String")
                    {
                        isTypeNameArg = true;
                    }
                    else if (attr.Constructor?.Parameters.Count > 0 &&
                             attr.Constructor.Parameters[0].Name.Contains("type", StringComparison.OrdinalIgnoreCase))
                    {
                        isTypeNameArg = true;
                    }
                    else if (positionalMethodType is 3 or 4)
                    {
                        // Constructor / StaticConstructor never takes a method name
                        isTypeNameArg = true;
                    }
                    else if (LooksLikeStringTypeName(s))
                    {
                        isTypeNameArg = true;
                    }
                }

                if (isTypeNameArg)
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

    private static bool IsInGameNamespace(string typeName, HashSet<string> gameNamespaces)
    {
        int dot = typeName.LastIndexOf('.');
        if (dot <= 0) return false;
        string ns = typeName[..dot];
        if (gameNamespaces.Contains(ns)) return true;
        foreach (var gns in gameNamespaces)
        {
            if (ns.StartsWith(gns + ".", StringComparison.Ordinal))
                return true;
        }
        return false;
    }

    private static void ValidateHarmonyPatchTarget(
        string patchClass,
        string? patchMethodName,
        HarmonyTargetSpec spec,
        Dictionary<string, ITypeDefinition> gameTypes,
        HashSet<string> gameNamespaces,
        string gameAsmName,
        List<object> brokenHarmonyPatches)
    {
        if (string.IsNullOrEmpty(spec.TargetType))
        {
            return;
        }

        // Only validate targets that belong to sts2 (or string-typed names in MegaCrit.Sts2.* / game namespaces / gameTypes)
        bool targetsGame =
            string.Equals(spec.TargetAssembly, gameAsmName, StringComparison.OrdinalIgnoreCase) ||
            (spec.TargetAssembly == null && (
                spec.TargetType.StartsWith("MegaCrit.Sts2.", StringComparison.Ordinal) ||
                gameTypes.ContainsKey(spec.TargetType) ||
                IsInGameNamespace(spec.TargetType, gameNamespaces)));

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

        // Collect declared methods/accessors deduplicated by metadata token (so accessors aren't double-counted)
        var matchingMethods = CollectDeclaredMethodsUnique(targetType)
            .Where(m => m.Name.Equals(expectedClrName, StringComparison.Ordinal))
            .ToList();

        if (matchingMethods.Count == 0 && mt is 0 or 1 or 2)
        {
            // Also check inherited methods/accessors if not declared directly, stopping at first declaring base type
            // and deduplicating overrides by signature.
            var seenSigs = new HashSet<string>(StringComparer.Ordinal);
            foreach (var bt in targetType.GetAllBaseTypes())
            {
                if (bt.Equals(targetType)) continue;
                var baseMatches = CollectDeclaredMethodsUnique(bt)
                    .Where(m => m.Name.Equals(expectedClrName, StringComparison.Ordinal))
                    .ToList();
                foreach (var bm in baseMatches)
                {
                    string sigKey = $"{bm.TypeParameters.Count}|{string.Join(",", bm.Parameters.Select(FormatParamTypeForCompare))}";
                    if (seenSigs.Add(sigKey))
                    {
                        matchingMethods.Add(bm);
                    }
                }
                if (matchingMethods.Count > 0)
                    break;
            }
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
        else if (matchingMethods.Count > 1)
        {
            brokenHarmonyPatches.Add(new
            {
                patch_class = patchClass,
                patch_method = patchMethodName,
                target_type = spec.TargetType,
                target_method = expectedClrName,
                method_type = FormatMethodType(spec.MethodType),
                available_overloads = matchingMethods
                    .Take(8)
                    .Select(m => $"{m.Name}({string.Join(", ", m.Parameters.Select(FormatITypeParameter))})")
                    .ToList(),
                reason = "ambiguous_target_overload"
            });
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
