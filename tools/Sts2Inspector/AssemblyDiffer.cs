using System;
using System.Collections.Generic;
using System.Collections.Immutable;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Reflection.Metadata;
using System.Reflection.PortableExecutable;
using System.Text;
using System.Text.Encodings.Web;
using System.Text.Json;

namespace Sts2Inspector;

internal static class AssemblyDiffer
{
    private static readonly HashSet<string> HighlightTypeNames = new(StringComparer.Ordinal)
    {
        "CombatManager",
        "RunManager",
        "ModelDb",
        "CardModel",
        "RelicModel",
        "PowerModel",
        "MonsterModel",
        "EventModel",
        "NGame",
        "Hook"
    };

    private static readonly JsonSerializerOptions PrettyJson = new()
    {
        WriteIndented = true,
        Encoder = JavaScriptEncoder.UnsafeRelaxedJsonEscaping
    };

    public static int Run(string[] args, string? leadingDllPath = null)
    {
        string? oldDll = null;
        string? newDll = null;
        string? nsFilter = null;
        string? textFilter = null;
        string? modDll = null;
        bool includePrivate = false;
        bool asJson = false;
        int maxPerSection = 200;

        var positional = new List<string>();
        for (int i = 0; i < args.Length; i++)
        {
            string a = args[i];
            if (a == "--old" && i + 1 < args.Length)
            {
                oldDll = args[++i];
            }
            else if (a == "--new" && i + 1 < args.Length)
            {
                newDll = args[++i];
            }
            else if (a == "--namespace" && i + 1 < args.Length)
            {
                nsFilter = args[++i].Trim();
            }
            else if (a == "--filter" && i + 1 < args.Length)
            {
                textFilter = args[++i].Trim();
            }
            else if (a == "--mod" && i + 1 < args.Length)
            {
                modDll = args[++i];
            }
            else if (a == "--include-private")
            {
                includePrivate = true;
            }
            else if (a == "--json")
            {
                asJson = true;
            }
            else if (a == "--max" && i + 1 < args.Length && int.TryParse(args[i + 1], out var m))
            {
                maxPerSection = Math.Clamp(m, 1, 50000);
                i++;
            }
            else if (!a.StartsWith("--", StringComparison.Ordinal))
            {
                positional.Add(a);
            }
        }

        if (string.IsNullOrWhiteSpace(oldDll))
        {
            if (positional.Count >= 2)
            {
                oldDll = positional[0];
                newDll ??= positional[1];
            }
            else if (positional.Count == 1 && !string.IsNullOrWhiteSpace(leadingDllPath))
            {
                oldDll = leadingDllPath;
                newDll ??= positional[0];
            }
        }
        else if (string.IsNullOrWhiteSpace(newDll) && positional.Count >= 1)
        {
            newDll = positional[0];
        }

        if (string.IsNullOrWhiteSpace(oldDll) || string.IsNullOrWhiteSpace(newDll))
        {
            Console.Error.WriteLine(
                "Usage: Sts2Inspector diff <old_dll> <new_dll> [--namespace <prefix>] [--filter <substring>] [--mod <mod_dll>] [--include-private] [--json] [--max 200]");
            return 1;
        }

        if (!File.Exists(oldDll))
        {
            Console.Error.WriteLine($"Old DLL not found: {oldDll}");
            return 1;
        }
        if (!File.Exists(newDll))
        {
            Console.Error.WriteLine($"New DLL not found: {newDll}");
            return 1;
        }
        if (!string.IsNullOrWhiteSpace(modDll) && !File.Exists(modDll))
        {
            Console.Error.WriteLine($"Mod DLL not found: {modDll}");
            return 1;
        }

        var oldSnap = LoadSnapshot(oldDll);
        var newSnap = LoadSnapshot(newDll);

        // Compute complete diff across all visibilities so visibility-narrowing and private Harmony mod impacts are accurate
        var allRemovedTypes = new List<TypeDiffEntry>();
        var allAddedTypes = new List<TypeDiffEntry>();
        var allChangedTypes = new List<ChangedTypeEntry>();
        var allRemovedMembers = new List<MemberDiffEntry>();
        var allAddedMembers = new List<MemberDiffEntry>();
        var allChangedMembers = new List<ChangedMemberEntry>();

        var allTypeNames = new SortedSet<string>(oldSnap.Types.Keys, StringComparer.Ordinal);
        allTypeNames.UnionWith(newSnap.Types.Keys);

        foreach (var typeName in allTypeNames)
        {
            bool inOld = oldSnap.Types.TryGetValue(typeName, out var oldType);
            bool inNew = newSnap.Types.TryGetValue(typeName, out var newType);

            if (inOld && !inNew && oldType != null)
            {
                allRemovedTypes.Add(new TypeDiffEntry(
                    oldType.FullName,
                    oldType.Namespace,
                    oldType.Kind,
                    oldType.Visibility,
                    oldType.BaseType,
                    oldType.IsExternallyVisible));
            }
            else if (!inOld && inNew && newType != null)
            {
                allAddedTypes.Add(new TypeDiffEntry(
                    newType.FullName,
                    newType.Namespace,
                    newType.Kind,
                    newType.Visibility,
                    newType.BaseType,
                    newType.IsExternallyVisible));
            }
            else if (inOld && inNew && oldType != null && newType != null)
            {
                CompareTypes(
                    oldType,
                    newType,
                    allChangedTypes,
                    allRemovedMembers,
                    allAddedMembers,
                    allChangedMembers);
            }
        }

        // Filter helpers for display & summary
        bool MatchesTypeScope(string fullName, string ns, bool isVisible)
        {
            if (!includePrivate && !isVisible) return false;
            if (!MatchesNamespace(ns, nsFilter)) return false;
            if (!MatchesTextFilter(fullName, textFilter)) return false;
            return true;
        }

        bool MatchesMemberScope(string typeFullName, string ns, string memberName, string? sig1, string? sig2, bool isVisible)
        {
            if (!includePrivate && !isVisible) return false;
            if (!MatchesNamespace(ns, nsFilter)) return false;
            if (string.IsNullOrEmpty(textFilter)) return true;
            return typeFullName.Contains(textFilter, StringComparison.OrdinalIgnoreCase) ||
                   memberName.Contains(textFilter, StringComparison.OrdinalIgnoreCase) ||
                   $"{typeFullName}::{memberName}".Contains(textFilter, StringComparison.OrdinalIgnoreCase) ||
                   (sig1?.Contains(textFilter, StringComparison.OrdinalIgnoreCase) ?? false) ||
                   (sig2?.Contains(textFilter, StringComparison.OrdinalIgnoreCase) ?? false);
        }

        int typesOldCount = oldSnap.Types.Values.Count(t => MatchesTypeScope(t.FullName, t.Namespace, t.IsExternallyVisible));
        int typesNewCount = newSnap.Types.Values.Count(t => MatchesTypeScope(t.FullName, t.Namespace, t.IsExternallyVisible));

        var removedTypes = allRemovedTypes
            .Where(t => MatchesTypeScope(t.Type, t.Namespace, t.IsExternallyVisible))
            .OrderBy(t => t.Type, StringComparer.Ordinal)
            .ToList();

        var addedTypes = allAddedTypes
            .Where(t => MatchesTypeScope(t.Type, t.Namespace, t.IsExternallyVisible))
            .OrderBy(t => t.Type, StringComparer.Ordinal)
            .ToList();

        var changedTypes = allChangedTypes
            .Where(t => MatchesTypeScope(t.Type, t.Namespace, t.IsExternallyVisible))
            .OrderByDescending(t => t.Breaking)
            .ThenBy(t => t.Type, StringComparer.Ordinal)
            .ToList();

        var removedMembers = allRemovedMembers
            .Where(m => MatchesMemberScope(m.Type, m.Namespace, m.Member, m.Signature, null, m.IsExternallyVisible))
            .OrderBy(m => m.Type, StringComparer.Ordinal)
            .ThenBy(m => m.Member, StringComparer.Ordinal)
            .ToList();

        var addedMembers = allAddedMembers
            .Where(m => MatchesMemberScope(m.Type, m.Namespace, m.Member, m.Signature, null, m.IsExternallyVisible))
            .OrderBy(m => m.Type, StringComparer.Ordinal)
            .ThenBy(m => m.Member, StringComparer.Ordinal)
            .ToList();

        var changedMembers = allChangedMembers
            .Where(m => MatchesMemberScope(m.Type, m.Namespace, m.Member, m.OldSignature, m.NewSignature, m.IsExternallyVisible))
            .OrderByDescending(m => m.Breaking)
            .ThenBy(m => m.Type, StringComparer.Ordinal)
            .ThenBy(m => m.Member, StringComparer.Ordinal)
            .ToList();

        var highlights = BuildHighlights(
            removedTypes,
            addedTypes,
            changedTypes,
            removedMembers,
            addedMembers,
            changedMembers);

        // Compute mod impact (uses FULL all-visibility diff so private/internal Harmony patches are also caught!)
        var modImpacts = !string.IsNullOrWhiteSpace(modDll)
            ? ComputeModImpact(
                modDll,
                oldSnap,
                newSnap,
                allRemovedTypes,
                allChangedTypes,
                allRemovedMembers,
                allChangedMembers,
                nsFilter,
                textFilter)
            : new List<ModImpactEntry>();

        int breakingCount =
            removedTypes.Count +
            changedTypes.Count(t => t.Breaking) +
            removedMembers.Count +
            changedMembers.Count(m => m.Breaking) +
            addedMembers.Count(m => m.Breaking);

        int additionsCount = addedTypes.Count + addedMembers.Count;

        if (asJson)
        {
            WriteJsonReport(
                oldSnap,
                newSnap,
                modDll,
                nsFilter,
                textFilter,
                includePrivate,
                maxPerSection,
                breakingCount,
                additionsCount,
                typesOldCount,
                typesNewCount,
                removedTypes,
                addedTypes,
                changedTypes,
                removedMembers,
                addedMembers,
                changedMembers,
                highlights,
                modImpacts);
        }
        else
        {
            WriteMarkdownReport(
                oldSnap,
                newSnap,
                modDll,
                nsFilter,
                textFilter,
                includePrivate,
                maxPerSection,
                breakingCount,
                additionsCount,
                typesOldCount,
                typesNewCount,
                removedTypes,
                addedTypes,
                changedTypes,
                removedMembers,
                addedMembers,
                changedMembers,
                highlights,
                modImpacts);
        }

        return 0;
    }

    private static AssemblySnapshot LoadSnapshot(string dllPath)
    {
        using var fs = File.OpenRead(dllPath);
        using var pe = new PEReader(fs);
        var md = pe.GetMetadataReader();
        var sigProvider = new ApiChecker.SigTypeNameProvider();

        string asmName = md.IsAssembly
            ? md.GetString(md.GetAssemblyDefinition().Name)
            : Path.GetFileNameWithoutExtension(dllPath);

        var types = new Dictionary<string, TypeModel>(StringComparer.Ordinal);
        var visibilityCache = new Dictionary<TypeDefinitionHandle, bool>();

        foreach (var tdHandle in md.TypeDefinitions)
        {
            var td = md.GetTypeDefinition(tdHandle);
            string rawName = md.GetString(td.Name);
            if (rawName == "<Module>" || rawName.Contains('<') || rawName.Contains('>'))
                continue;

            string fullName = IlHelper.GetTypeName(md, td);
            if (fullName.Contains('<') || fullName.Contains('>'))
                continue;

            string outerNs = GetOuterNamespace(md, td);
            var attrs = td.Attributes;
            var (visName, visRank) = DecodeTypeVisibility(attrs);
            bool isExternallyVisible = IsTypeExternallyVisible(md, tdHandle, visibilityCache);

            string? baseType = DecodeEntityTypeName(md, td.BaseType, sigProvider);
            string kind = DetermineTypeKind(attrs, baseType);
            bool isAbstract = (attrs & TypeAttributes.Abstract) != 0;
            bool isSealed = (attrs & TypeAttributes.Sealed) != 0;
            bool isStatic = kind == "class" && isAbstract && isSealed;

            var interfaces = new SortedSet<string>(StringComparer.Ordinal);
            foreach (var ifaceHandle in td.GetInterfaceImplementations())
            {
                var iface = md.GetInterfaceImplementation(ifaceHandle);
                string? ifaceName = DecodeEntityTypeName(md, iface.Interface, sigProvider);
                if (!string.IsNullOrEmpty(ifaceName))
                {
                    interfaces.Add(ifaceName);
                }
            }

            var typeGenericParams = ReadGenericParameters(md, td.GetGenericParameters(), sigProvider);

            var accessorHandles = new HashSet<MethodDefinitionHandle>();
            var properties = new Dictionary<string, PropertyModel>(StringComparer.Ordinal);
            var events = new Dictionary<string, EventModel>(StringComparer.Ordinal);
            var fields = new Dictionary<string, FieldModel>(StringComparer.Ordinal);
            var enumMembers = new Dictionary<string, EnumMemberModel>(StringComparer.Ordinal);
            var methods = new List<MethodModel>();
            string? enumUnderlyingType = null;

            // 1. Properties (and mark getter/setter handles to skip from standalone methods)
            foreach (var propHandle in td.GetProperties())
            {
                var prop = md.GetPropertyDefinition(propHandle);
                string propName = md.GetString(prop.Name);
                var accessors = prop.GetAccessors();

                bool hasGetter = !accessors.Getter.IsNil;
                bool hasSetter = !accessors.Setter.IsNil;
                if (hasGetter) accessorHandles.Add(accessors.Getter);
                if (hasSetter) accessorHandles.Add(accessors.Setter);

                string? getterVis = null;
                int getterRank = -1;
                string? setterVis = null;
                int setterRank = -1;
                bool isPropStatic = false;
                bool getterAbstract = false;
                bool setterAbstract = false;

                if (hasGetter)
                {
                    var gm = md.GetMethodDefinition(accessors.Getter);
                    (getterVis, getterRank) = DecodeMemberVisibility(gm.Attributes);
                    isPropStatic |= (gm.Attributes & MethodAttributes.Static) != 0;
                    getterAbstract = (gm.Attributes & MethodAttributes.Abstract) != 0;
                }
                if (hasSetter)
                {
                    var sm = md.GetMethodDefinition(accessors.Setter);
                    (setterVis, setterRank) = DecodeMemberVisibility(sm.Attributes);
                    isPropStatic |= (sm.Attributes & MethodAttributes.Static) != 0;
                    setterAbstract = (sm.Attributes & MethodAttributes.Abstract) != 0;
                }

                string propType;
                ImmutableArray<string> indexParams;
                try
                {
                    var psig = prop.DecodeSignature(sigProvider, genericContext: null);
                    propType = psig.ReturnType;
                    indexParams = psig.ParameterTypes;
                }
                catch
                {
                    propType = "?";
                    indexParams = ImmutableArray<string>.Empty;
                }

                int effRank = Math.Max(getterRank, setterRank);
                string effVis = effRank >= 0 ? VisibilityNameFromRank(effRank) : "private";
                bool propExternallyVisible = isExternallyVisible && effRank >= 3;

                string key = indexParams.Length == 0
                    ? propName
                    : $"{propName}[{string.Join(", ", indexParams)}]";

                properties[key] = new PropertyModel(
                    key,
                    propName,
                    propType,
                    indexParams,
                    isPropStatic,
                    getterAbstract || setterAbstract,
                    getterAbstract,
                    setterAbstract,
                    hasGetter,
                    hasSetter,
                    getterVis,
                    getterRank,
                    setterVis,
                    setterRank,
                    effVis,
                    effRank,
                    propExternallyVisible);
            }

            // 2. Events
            foreach (var evHandle in td.GetEvents())
            {
                var ev = md.GetEventDefinition(evHandle);
                string evName = md.GetString(ev.Name);
                var accessors = ev.GetAccessors();

                if (!accessors.Adder.IsNil) accessorHandles.Add(accessors.Adder);
                if (!accessors.Remover.IsNil) accessorHandles.Add(accessors.Remover);
                if (!accessors.Raiser.IsNil) accessorHandles.Add(accessors.Raiser);

                string evVis = "private";
                int evRank = 0;
                bool evStatic = false;
                bool evAbstract = false;

                var primaryAccessor = !accessors.Adder.IsNil ? accessors.Adder : accessors.Remover;
                if (!primaryAccessor.IsNil)
                {
                    var am = md.GetMethodDefinition(primaryAccessor);
                    (evVis, evRank) = DecodeMemberVisibility(am.Attributes);
                    evStatic = (am.Attributes & MethodAttributes.Static) != 0;
                    evAbstract = (am.Attributes & MethodAttributes.Abstract) != 0;
                }
                if (!accessors.Remover.IsNil)
                {
                    evAbstract |= (md.GetMethodDefinition(accessors.Remover).Attributes & MethodAttributes.Abstract) != 0;
                }

                string evType = DecodeEntityTypeName(md, ev.Type, sigProvider) ?? "?";
                bool evExternallyVisible = isExternallyVisible && evRank >= 3;

                events[evName] = new EventModel(evName, evType, evStatic, evAbstract, evVis, evRank, evExternallyVisible);
            }

            // 3. Fields / Enum members
            foreach (var fieldHandle in td.GetFields())
            {
                var f = md.GetFieldDefinition(fieldHandle);
                string fName = md.GetString(f.Name);
                var fAttrs = f.Attributes;

                if (kind == "enum")
                {
                    if ((fAttrs & FieldAttributes.Static) == 0 && fName == "value__")
                    {
                        try { enumUnderlyingType = f.DecodeSignature(sigProvider, genericContext: null); }
                        catch { enumUnderlyingType = "System.Int32"; }
                    }
                    else if ((fAttrs & FieldAttributes.Literal) != 0)
                    {
                        string val = ReadConstantValue(md, f.GetDefaultValue()) ?? "?";
                        enumMembers[fName] = new EnumMemberModel(fName, val, isExternallyVisible);
                    }
                    continue;
                }

                if (fName.Contains('<') || fName.Contains('>'))
                    continue;
                if ((fAttrs & FieldAttributes.RTSpecialName) != 0 && fName == "value__")
                    continue;

                var (fVis, fRank) = DecodeFieldVisibility(fAttrs);
                bool fStatic = (fAttrs & FieldAttributes.Static) != 0;
                bool fReadOnly = (fAttrs & FieldAttributes.InitOnly) != 0;
                bool fConst = (fAttrs & FieldAttributes.Literal) != 0;
                string fType;
                try { fType = f.DecodeSignature(sigProvider, genericContext: null); }
                catch { fType = "?"; }

                string? constVal = fConst ? ReadConstantValue(md, f.GetDefaultValue()) : null;
                bool fExternallyVisible = isExternallyVisible && fRank >= 3;

                fields[fName] = new FieldModel(
                    fName,
                    fType,
                    fStatic,
                    fReadOnly,
                    fConst,
                    constVal,
                    fVis,
                    fRank,
                    fExternallyVisible);
            }

            // 4. Methods & Constructors
            foreach (var mHandle in td.GetMethods())
            {
                if (accessorHandles.Contains(mHandle))
                    continue;

                var m = md.GetMethodDefinition(mHandle);
                string mName = md.GetString(m.Name);
                if (mName.Contains('<') || mName.Contains('>'))
                    continue;

                var mAttrs = m.Attributes;
                var (mVis, mRank) = DecodeMemberVisibility(mAttrs);
                bool mStatic = (mAttrs & MethodAttributes.Static) != 0;
                bool mAbstract = (mAttrs & MethodAttributes.Abstract) != 0;
                bool mVirtual = (mAttrs & MethodAttributes.Virtual) != 0;
                bool mFinal = (mAttrs & MethodAttributes.Final) != 0;

                MethodSignature<string> mSig;
                try
                {
                    mSig = m.DecodeSignature(sigProvider, genericContext: null);
                }
                catch
                {
                    continue;
                }

                var paramModifiers = new string[mSig.ParameterTypes.Length];
                var paramNames = new string[mSig.ParameterTypes.Length];
                var paramHasDefault = new bool[mSig.ParameterTypes.Length];
                var paramDefaults = new string?[mSig.ParameterTypes.Length];
                foreach (var pHandle in m.GetParameters())
                {
                    var p = md.GetParameter(pHandle);
                    int idx = p.SequenceNumber - 1;
                    if (idx < 0 || idx >= mSig.ParameterTypes.Length) continue;

                    paramNames[idx] = md.GetString(p.Name);
                    if (mSig.ParameterTypes[idx].EndsWith("&", StringComparison.Ordinal))
                    {
                        bool isOut = (p.Attributes & ParameterAttributes.Out) != 0;
                        bool isIn = (p.Attributes & ParameterAttributes.In) != 0;
                        paramModifiers[idx] = isOut && !isIn ? "out" : (isIn && !isOut ? "in" : "ref");
                    }
                    else
                    {
                        paramModifiers[idx] = "";
                    }

                    bool isOptional = (p.Attributes & ParameterAttributes.Optional) != 0;
                    bool hasDefaultAttr = (p.Attributes & ParameterAttributes.HasDefault) != 0;
                    var defHandle = p.GetDefaultValue();
                    if (isOptional || hasDefaultAttr || !defHandle.IsNil)
                    {
                        paramHasDefault[idx] = true;
                        paramDefaults[idx] = !defHandle.IsNil ? (ReadConstantValue(md, defHandle) ?? "default") : "default";
                    }
                }

                var methodGenericParams = ReadGenericParameters(md, m.GetGenericParameters(), sigProvider);
                string mKind = mName is ".ctor" or ".cctor" ? "constructor" : "method";
                bool mExternallyVisible = isExternallyVisible && mRank >= 3;

                methods.Add(new MethodModel(
                    mName,
                    mKind,
                    mStatic,
                    mAbstract,
                    mVirtual,
                    mFinal,
                    mSig.GenericParameterCount,
                    methodGenericParams,
                    mSig.ReturnType,
                    mSig.ParameterTypes,
                    paramModifiers.ToImmutableArray(),
                    paramNames.ToImmutableArray(),
                    paramHasDefault.ToImmutableArray(),
                    paramDefaults.ToImmutableArray(),
                    mVis,
                    mRank,
                    mExternallyVisible));
            }

            types[fullName] = new TypeModel(
                fullName,
                outerNs,
                kind,
                visName,
                visRank,
                isExternallyVisible,
                isAbstract,
                isSealed,
                isStatic,
                baseType,
                interfaces,
                typeGenericParams,
                enumUnderlyingType,
                enumMembers,
                fields,
                properties,
                events,
                methods);
        }

        return new AssemblySnapshot(Path.GetFullPath(dllPath), asmName, types);
    }

    private static void CompareTypes(
        TypeModel oldType,
        TypeModel newType,
        List<ChangedTypeEntry> changedTypes,
        List<MemberDiffEntry> removedMembers,
        List<MemberDiffEntry> addedMembers,
        List<ChangedMemberEntry> changedMembers)
    {
        bool typeVisibleInEither = oldType.IsExternallyVisible || newType.IsExternallyVisible;

        // Type-level attribute / hierarchy changes
        var typeReasons = new List<string>();
        bool typeBreaking = false;

        if (!string.Equals(oldType.Kind, newType.Kind, StringComparison.Ordinal))
        {
            typeReasons.Add($"kind_changed ({oldType.Kind} -> {newType.Kind})");
            typeBreaking = true;
        }

        if (!string.Equals(oldType.BaseType ?? "", newType.BaseType ?? "", StringComparison.Ordinal))
        {
            typeReasons.Add($"base_type_changed ({oldType.BaseType ?? "none"} -> {newType.BaseType ?? "none"})");
            typeBreaking = true;
        }

        if (newType.VisibilityRank < oldType.VisibilityRank)
        {
            typeReasons.Add($"visibility_narrowed ({oldType.Visibility} -> {newType.Visibility})");
            typeBreaking = true;
        }
        else if (newType.VisibilityRank > oldType.VisibilityRank)
        {
            typeReasons.Add($"visibility_widened ({oldType.Visibility} -> {newType.Visibility})");
        }

        var removedIfaces = oldType.Interfaces.Except(newType.Interfaces, StringComparer.Ordinal).ToList();
        var addedIfaces = newType.Interfaces.Except(oldType.Interfaces, StringComparer.Ordinal).ToList();
        if (removedIfaces.Count > 0)
        {
            typeReasons.Add($"interfaces_removed ({string.Join(", ", removedIfaces)})");
            typeBreaking = true;
        }
        if (addedIfaces.Count > 0)
        {
            typeReasons.Add($"interfaces_added ({string.Join(", ", addedIfaces)})");
        }

        if (oldType.IsStatic != newType.IsStatic)
        {
            typeReasons.Add(newType.IsStatic ? "became_static" : "no_longer_static");
            typeBreaking = true;
        }
        else if (oldType.Kind == "class" && newType.Kind == "class")
        {
            if (!oldType.IsAbstract && newType.IsAbstract)
            {
                typeReasons.Add("became_abstract");
                typeBreaking = true;
            }
            else if (oldType.IsAbstract && !newType.IsAbstract)
            {
                typeReasons.Add("no_longer_abstract");
            }

            if (!oldType.IsSealed && newType.IsSealed)
            {
                typeReasons.Add("became_sealed");
                typeBreaking = true;
            }
            else if (oldType.IsSealed && !newType.IsSealed)
            {
                typeReasons.Add("no_longer_sealed");
            }
        }

        if (oldType.Kind == "enum" && newType.Kind == "enum" &&
            !string.Equals(oldType.EnumUnderlyingType ?? "", newType.EnumUnderlyingType ?? "", StringComparison.Ordinal))
        {
            typeReasons.Add($"enum_underlying_type_changed ({oldType.EnumUnderlyingType} -> {newType.EnumUnderlyingType})");
            typeBreaking = true;
        }

        CompareGenericParameters(
            oldType.GenericParameters,
            newType.GenericParameters,
            isVirtualOrAbstractMember: false,
            typeReasons,
            ref typeBreaking);

        if (typeReasons.Count > 0)
        {
            changedTypes.Add(new ChangedTypeEntry(
                oldType.FullName,
                oldType.Namespace,
                newType.Kind,
                typeBreaking,
                typeReasons,
                oldType.BaseType,
                newType.BaseType,
                oldType.Visibility,
                newType.Visibility,
                removedIfaces,
                addedIfaces,
                typeVisibleInEither));
        }

        // Enum members
        var allEnumKeys = new SortedSet<string>(oldType.EnumMembers.Keys, StringComparer.Ordinal);
        allEnumKeys.UnionWith(newType.EnumMembers.Keys);
        foreach (var k in allEnumKeys)
        {
            bool inOld = oldType.EnumMembers.TryGetValue(k, out var oe);
            bool inNew = newType.EnumMembers.TryGetValue(k, out var ne);
            if (inOld && !inNew && oe != null)
            {
                removedMembers.Add(new MemberDiffEntry(
                    oldType.FullName, oldType.Namespace, k, "enum_member",
                    $"{k} = {oe.Value}", oldType.Visibility, oe.IsExternallyVisible));
            }
            else if (!inOld && inNew && ne != null)
            {
                addedMembers.Add(new MemberDiffEntry(
                    newType.FullName, newType.Namespace, k, "enum_member",
                    $"{k} = {ne.Value}", newType.Visibility, ne.IsExternallyVisible));
            }
            else if (inOld && inNew && oe != null && ne != null && !string.Equals(oe.Value, ne.Value, StringComparison.Ordinal))
            {
                changedMembers.Add(new ChangedMemberEntry(
                    oldType.FullName, oldType.Namespace, k, "enum_member",
                    Breaking: true,
                    new List<string> { "enum_value_changed" },
                    $"{k} = {oe.Value}",
                    $"{k} = {ne.Value}",
                    oe.IsExternallyVisible || ne.IsExternallyVisible,
                    OldMethod: null));
            }
        }

        // Fields
        var allFieldKeys = new SortedSet<string>(oldType.Fields.Keys, StringComparer.Ordinal);
        allFieldKeys.UnionWith(newType.Fields.Keys);
        foreach (var k in allFieldKeys)
        {
            bool inOld = oldType.Fields.TryGetValue(k, out var of);
            bool inNew = newType.Fields.TryGetValue(k, out var nf);
            if (inOld && !inNew && of != null)
            {
                removedMembers.Add(new MemberDiffEntry(
                    oldType.FullName, oldType.Namespace, k, "field",
                    of.FormatSignature(), of.Visibility, of.IsExternallyVisible));
            }
            else if (!inOld && inNew && nf != null)
            {
                addedMembers.Add(new MemberDiffEntry(
                    newType.FullName, newType.Namespace, k, "field",
                    nf.FormatSignature(), nf.Visibility, nf.IsExternallyVisible));
            }
            else if (inOld && inNew && of != null && nf != null)
            {
                var reasons = new List<string>();
                bool breaking = false;

                if (!string.Equals(of.FieldType, nf.FieldType, StringComparison.Ordinal))
                {
                    reasons.Add("field_type_changed");
                    breaking = true;
                }
                if (of.IsStatic != nf.IsStatic)
                {
                    reasons.Add("static_changed");
                    breaking = true;
                }
                if (nf.VisibilityRank < of.VisibilityRank)
                {
                    reasons.Add($"visibility_narrowed ({of.Visibility} -> {nf.Visibility})");
                    breaking = true;
                }
                else if (nf.VisibilityRank > of.VisibilityRank)
                {
                    reasons.Add($"visibility_widened ({of.Visibility} -> {nf.Visibility})");
                }
                if (!of.IsReadOnly && nf.IsReadOnly && !nf.IsConst)
                {
                    reasons.Add("became_readonly");
                    breaking = true;
                }
                if (of.IsConst != nf.IsConst)
                {
                    reasons.Add(nf.IsConst ? "became_const" : "no_longer_const");
                    breaking = true;
                }
                else if (of.IsConst && nf.IsConst && !string.Equals(of.ConstValue, nf.ConstValue, StringComparison.Ordinal))
                {
                    reasons.Add("const_value_changed");
                    breaking = true;
                }

                if (reasons.Count > 0)
                {
                    changedMembers.Add(new ChangedMemberEntry(
                        oldType.FullName, oldType.Namespace, k, "field",
                        breaking, reasons, of.FormatSignature(), nf.FormatSignature(),
                        of.IsExternallyVisible || nf.IsExternallyVisible,
                        OldMethod: null));
                }
            }
        }

        // Properties
        var allPropKeys = new SortedSet<string>(oldType.Properties.Keys, StringComparer.Ordinal);
        allPropKeys.UnionWith(newType.Properties.Keys);
        foreach (var k in allPropKeys)
        {
            bool inOld = oldType.Properties.TryGetValue(k, out var op);
            bool inNew = newType.Properties.TryGetValue(k, out var np);
            if (inOld && !inNew && op != null)
            {
                removedMembers.Add(new MemberDiffEntry(
                    oldType.FullName, oldType.Namespace, op.Name, "property",
                    op.FormatSignature(), op.Visibility, op.IsExternallyVisible));
            }
            else if (!inOld && inNew && np != null)
            {
                bool propBreaking = (newType.Kind == "interface" || newType.IsAbstract) && np.IsAbstract;
                addedMembers.Add(new MemberDiffEntry(
                    newType.FullName, newType.Namespace, np.Name, "property",
                    np.FormatSignature(), np.Visibility, np.IsExternallyVisible,
                    Breaking: propBreaking,
                    Reasons: propBreaking ? new List<string> { "added_abstract_member" } : null));
            }
            else if (inOld && inNew && op != null && np != null)
            {
                var reasons = new List<string>();
                bool breaking = false;

                if (!string.Equals(op.PropertyType, np.PropertyType, StringComparison.Ordinal))
                {
                    reasons.Add("return_type_changed");
                    breaking = true;
                }
                if (op.IsStatic != np.IsStatic)
                {
                    reasons.Add("static_changed");
                    breaking = true;
                }
                if (!op.IsAbstract && np.IsAbstract)
                {
                    reasons.Add("became_abstract");
                    breaking = true;
                }
                if (op.HasGetter && !np.HasGetter)
                {
                    reasons.Add("getter_removed");
                    breaking = true;
                }
                else if (!op.HasGetter && np.HasGetter)
                {
                    if ((newType.Kind == "interface" || newType.IsAbstract) && np.GetterIsAbstract)
                    {
                        reasons.Add("abstract_getter_added");
                        breaking = true;
                    }
                    else
                    {
                        reasons.Add("getter_added");
                    }
                }
                else if (op.HasGetter && np.HasGetter && np.GetterRank < op.GetterRank)
                {
                    reasons.Add($"getter_visibility_narrowed ({op.GetterVisibility} -> {np.GetterVisibility})");
                    breaking = true;
                }

                if (op.HasSetter && !np.HasSetter)
                {
                    reasons.Add("setter_removed");
                    breaking = true;
                }
                else if (!op.HasSetter && np.HasSetter)
                {
                    if ((newType.Kind == "interface" || newType.IsAbstract) && np.SetterIsAbstract)
                    {
                        reasons.Add("abstract_setter_added");
                        breaking = true;
                    }
                    else
                    {
                        reasons.Add("setter_added");
                    }
                }
                else if (op.HasSetter && np.HasSetter && np.SetterRank < op.SetterRank)
                {
                    reasons.Add($"setter_visibility_narrowed ({op.SetterVisibility} -> {np.SetterVisibility})");
                    breaking = true;
                }

                if (np.VisibilityRank < op.VisibilityRank && !reasons.Any(r => r.Contains("visibility_narrowed", StringComparison.Ordinal)))
                {
                    reasons.Add($"visibility_narrowed ({op.Visibility} -> {np.Visibility})");
                    breaking = true;
                }
                else if (np.VisibilityRank > op.VisibilityRank)
                {
                    reasons.Add($"visibility_widened ({op.Visibility} -> {np.Visibility})");
                }

                if (reasons.Count > 0)
                {
                    changedMembers.Add(new ChangedMemberEntry(
                        oldType.FullName, oldType.Namespace, op.Name, "property",
                        breaking, reasons, op.FormatSignature(), np.FormatSignature(),
                        op.IsExternallyVisible || np.IsExternallyVisible,
                        OldMethod: null));
                }
            }
        }

        // Events
        var allEventKeys = new SortedSet<string>(oldType.Events.Keys, StringComparer.Ordinal);
        allEventKeys.UnionWith(newType.Events.Keys);
        foreach (var k in allEventKeys)
        {
            bool inOld = oldType.Events.TryGetValue(k, out var oev);
            bool inNew = newType.Events.TryGetValue(k, out var nev);
            if (inOld && !inNew && oev != null)
            {
                removedMembers.Add(new MemberDiffEntry(
                    oldType.FullName, oldType.Namespace, k, "event",
                    oev.FormatSignature(), oev.Visibility, oev.IsExternallyVisible));
            }
            else if (!inOld && inNew && nev != null)
            {
                bool evBreaking = (newType.Kind == "interface" || newType.IsAbstract) && nev.IsAbstract;
                addedMembers.Add(new MemberDiffEntry(
                    newType.FullName, newType.Namespace, k, "event",
                    nev.FormatSignature(), nev.Visibility, nev.IsExternallyVisible,
                    Breaking: evBreaking,
                    Reasons: evBreaking ? new List<string> { "added_abstract_member" } : null));
            }
            else if (inOld && inNew && oev != null && nev != null)
            {
                var reasons = new List<string>();
                bool breaking = false;

                if (!string.Equals(oev.EventType, nev.EventType, StringComparison.Ordinal))
                {
                    reasons.Add("event_type_changed");
                    breaking = true;
                }
                if (oev.IsStatic != nev.IsStatic)
                {
                    reasons.Add("static_changed");
                    breaking = true;
                }
                if (nev.VisibilityRank < oev.VisibilityRank)
                {
                    reasons.Add($"visibility_narrowed ({oev.Visibility} -> {nev.Visibility})");
                    breaking = true;
                }
                else if (nev.VisibilityRank > oev.VisibilityRank)
                {
                    reasons.Add($"visibility_widened ({oev.Visibility} -> {nev.Visibility})");
                }

                if (reasons.Count > 0)
                {
                    changedMembers.Add(new ChangedMemberEntry(
                        oldType.FullName, oldType.Namespace, k, "event",
                        breaking, reasons, oev.FormatSignature(), nev.FormatSignature(),
                        oev.IsExternallyVisible || nev.IsExternallyVisible,
                        OldMethod: null));
                }
            }
        }

        // Methods & Constructors (overload-aware matching)
        CompareMethods(oldType, newType, removedMembers, addedMembers, changedMembers);
    }

    private static void CompareMethods(
        TypeModel oldType,
        TypeModel newType,
        List<MemberDiffEntry> removedMembers,
        List<MemberDiffEntry> addedMembers,
        List<ChangedMemberEntry> changedMembers)
    {
        var oldByName = oldType.Methods.GroupBy(m => m.Name, StringComparer.Ordinal)
            .ToDictionary(g => g.Key, g => g.ToList(), StringComparer.Ordinal);
        var newByName = newType.Methods.GroupBy(m => m.Name, StringComparer.Ordinal)
            .ToDictionary(g => g.Key, g => g.ToList(), StringComparer.Ordinal);

        var allNames = new SortedSet<string>(oldByName.Keys, StringComparer.Ordinal);
        allNames.UnionWith(newByName.Keys);

        foreach (var name in allNames)
        {
            oldByName.TryGetValue(name, out var oldList);
            newByName.TryGetValue(name, out var newList);
            oldList ??= new List<MethodModel>();
            newList ??= new List<MethodModel>();

            var matchedOld = new bool[oldList.Count];
            var matchedNew = new bool[newList.Count];

            // Pass 1: exact signature match (static + generic arity + return type + parameter types + ref/out/in)
            for (int i = 0; i < oldList.Count; i++)
            {
                string key = oldList[i].ExactSignatureKey();
                for (int j = 0; j < newList.Count; j++)
                {
                    if (matchedNew[j]) continue;
                    if (key == newList[j].ExactSignatureKey())
                    {
                        matchedOld[i] = true;
                        matchedNew[j] = true;
                        EmitMethodModifierDiffIfAny(oldType, oldList[i], newList[j], changedMembers);
                        break;
                    }
                }
            }

            // Pass 2: same parameter signature (generic arity + param types) -> return type / static / ref-modifier changed
            for (int i = 0; i < oldList.Count; i++)
            {
                if (matchedOld[i]) continue;
                string pKey = oldList[i].ParamTypesKey();
                for (int j = 0; j < newList.Count; j++)
                {
                    if (matchedNew[j]) continue;
                    if (pKey == newList[j].ParamTypesKey())
                    {
                        matchedOld[i] = true;
                        matchedNew[j] = true;
                        EmitMethodSignatureChange(oldType, oldList[i], newList[j], sameParams: true, changedMembers);
                        break;
                    }
                }
            }

            // Pass 3: single unmatched overload in old and single unmatched overload in new -> signature_changed
            var remOldIdx = new List<int>();
            var remNewIdx = new List<int>();
            for (int i = 0; i < oldList.Count; i++) if (!matchedOld[i]) remOldIdx.Add(i);
            for (int j = 0; j < newList.Count; j++) if (!matchedNew[j]) remNewIdx.Add(j);

            if (remOldIdx.Count == 1 && remNewIdx.Count == 1)
            {
                EmitMethodSignatureChange(
                    oldType,
                    oldList[remOldIdx[0]],
                    newList[remNewIdx[0]],
                    sameParams: false,
                    changedMembers);
                continue;
            }

            // Pass 4: remaining removed and added overloads
            foreach (int i in remOldIdx)
            {
                var om = oldList[i];
                removedMembers.Add(new MemberDiffEntry(
                    oldType.FullName, oldType.Namespace, om.Name, om.Kind,
                    om.FormatSignature(), om.Visibility, om.IsExternallyVisible,
                    OldMethod: om));
            }
            foreach (int j in remNewIdx)
            {
                var nm = newList[j];
                bool methodBreaking = (newType.Kind == "interface" || newType.IsAbstract) && nm.IsAbstract;
                addedMembers.Add(new MemberDiffEntry(
                    newType.FullName, newType.Namespace, nm.Name, nm.Kind,
                    nm.FormatSignature(), nm.Visibility, nm.IsExternallyVisible,
                    Breaking: methodBreaking,
                    Reasons: methodBreaking ? new List<string> { "added_abstract_member" } : null));
            }
        }
    }

    private static void EmitMethodModifierDiffIfAny(
        TypeModel ownerType,
        MethodModel om,
        MethodModel nm,
        List<ChangedMemberEntry> changedMembers)
    {
        var reasons = new List<string>();
        bool breaking = false;

        if (nm.VisibilityRank < om.VisibilityRank)
        {
            reasons.Add($"visibility_narrowed ({om.Visibility} -> {nm.Visibility})");
            breaking = true;
        }
        else if (nm.VisibilityRank > om.VisibilityRank)
        {
            reasons.Add($"visibility_widened ({om.Visibility} -> {nm.Visibility})");
        }

        if (!om.IsAbstract && nm.IsAbstract)
        {
            reasons.Add("became_abstract");
            breaking = true;
        }
        else if (om.IsAbstract && !nm.IsAbstract)
        {
            reasons.Add("no_longer_abstract");
        }

        bool oldOverridable = om.IsVirtual && !om.IsFinal;
        bool newOverridable = nm.IsVirtual && !nm.IsFinal;
        if (oldOverridable && !newOverridable && ownerType.Kind == "class" && !ownerType.IsSealed)
        {
            reasons.Add("no_longer_virtual");
            breaking = true;
        }

        // Parameter renames (breaks Harmony parameter injection & named-argument callers)
        // and parameter default value removals/changes
        int paramCount = Math.Min(om.ParameterTypes.Length, nm.ParameterTypes.Length);
        for (int i = 0; i < paramCount; i++)
        {
            string oldName = i < om.ParameterNames.Length ? (om.ParameterNames[i] ?? "") : "";
            string newName = i < nm.ParameterNames.Length ? (nm.ParameterNames[i] ?? "") : "";
            if ((!string.IsNullOrEmpty(oldName) || !string.IsNullOrEmpty(newName)) &&
                !string.Equals(oldName, newName, StringComparison.Ordinal))
            {
                reasons.Add($"parameter_renamed ({(string.IsNullOrEmpty(oldName) ? $"arg{i}" : oldName)} -> {(string.IsNullOrEmpty(newName) ? $"arg{i}" : newName)})");
                breaking = true;
            }

            bool oldHasDef = i < om.ParameterHasDefault.Length && om.ParameterHasDefault[i];
            bool newHasDef = i < nm.ParameterHasDefault.Length && nm.ParameterHasDefault[i];
            string? oldDef = i < om.ParameterDefaults.Length ? om.ParameterDefaults[i] : null;
            string? newDef = i < nm.ParameterDefaults.Length ? nm.ParameterDefaults[i] : null;
            string pLabel = !string.IsNullOrEmpty(newName) ? newName : (!string.IsNullOrEmpty(oldName) ? oldName : $"arg{i}");

            if (oldHasDef && !newHasDef)
            {
                reasons.Add($"parameter_default_removed ({pLabel}: {oldDef ?? "default"})");
                breaking = true;
            }
            else if (oldHasDef && newHasDef && !string.Equals(oldDef, newDef, StringComparison.Ordinal))
            {
                reasons.Add($"parameter_default_changed ({pLabel}: {oldDef ?? "default"} -> {newDef ?? "default"})");
                breaking = true;
            }
            else if (!oldHasDef && newHasDef)
            {
                reasons.Add($"parameter_default_added ({pLabel} = {newDef ?? "default"})");
            }
        }

        CompareGenericParameters(
            om.GenericParameters,
            nm.GenericParameters,
            isVirtualOrAbstractMember: om.IsVirtual || om.IsAbstract || nm.IsVirtual || nm.IsAbstract,
            reasons,
            ref breaking);

        if (reasons.Count > 0)
        {
            changedMembers.Add(new ChangedMemberEntry(
                ownerType.FullName, ownerType.Namespace, om.Name, om.Kind,
                breaking, reasons, om.FormatSignature(), nm.FormatSignature(),
                om.IsExternallyVisible || nm.IsExternallyVisible,
                OldMethod: om));
        }
    }

    private static void EmitMethodSignatureChange(
        TypeModel ownerType,
        MethodModel om,
        MethodModel nm,
        bool sameParams,
        List<ChangedMemberEntry> changedMembers)
    {
        var reasons = new List<string>();
        if (!sameParams)
        {
            reasons.Add("signature_changed");
        }
        if (!string.Equals(om.ReturnType, nm.ReturnType, StringComparison.Ordinal))
        {
            reasons.Add("return_type_changed");
        }
        if (om.IsStatic != nm.IsStatic)
        {
            reasons.Add("static_changed");
        }
        if (sameParams && !om.ParameterModifiers.SequenceEqual(nm.ParameterModifiers))
        {
            reasons.Add("parameter_modifier_changed");
        }
        if (nm.VisibilityRank < om.VisibilityRank)
        {
            reasons.Add($"visibility_narrowed ({om.Visibility} -> {nm.Visibility})");
        }
        else if (nm.VisibilityRank > om.VisibilityRank)
        {
            reasons.Add($"visibility_widened ({om.Visibility} -> {nm.Visibility})");
        }
        if (reasons.Count == 0)
        {
            reasons.Add("signature_changed");
        }

        changedMembers.Add(new ChangedMemberEntry(
            ownerType.FullName, ownerType.Namespace, om.Name, om.Kind,
            Breaking: true,
            reasons,
            om.FormatSignature(),
            nm.FormatSignature(),
            om.IsExternallyVisible || nm.IsExternallyVisible,
            OldMethod: om));
    }

    private static bool IsHighlightType(string fullName, string ns)
    {
        if (ns.Equals("MegaCrit.Sts2.Core.Hooks", StringComparison.OrdinalIgnoreCase) ||
            ns.StartsWith("MegaCrit.Sts2.Core.Hooks.", StringComparison.OrdinalIgnoreCase) ||
            fullName.Contains(".Hooks.", StringComparison.OrdinalIgnoreCase))
        {
            return true;
        }

        // Extract top-level simple type name (strip namespace, nested '+...', and generic arity '`N')
        string afterNs = fullName;
        int dot = fullName.LastIndexOf('.');
        if (dot >= 0) afterNs = fullName[(dot + 1)..];
        int plus = afterNs.IndexOf('+');
        if (plus > 0) afterNs = afterNs[..plus];
        int tick = afterNs.IndexOf('`');
        if (tick > 0) afterNs = afterNs[..tick];

        return HighlightTypeNames.Contains(afterNs);
    }

    private static List<HighlightEntry> BuildHighlights(
        List<TypeDiffEntry> removedTypes,
        List<TypeDiffEntry> addedTypes,
        List<ChangedTypeEntry> changedTypes,
        List<MemberDiffEntry> removedMembers,
        List<MemberDiffEntry> addedMembers,
        List<ChangedMemberEntry> changedMembers)
    {
        var list = new List<HighlightEntry>();

        foreach (var t in removedTypes)
        {
            if (!IsHighlightType(t.Type, t.Namespace)) continue;
            list.Add(new HighlightEntry("removed_type", true, t.Type, null, t.Kind, t.SignatureSummary(), null, new List<string> { "type_removed" }));
        }
        foreach (var t in changedTypes)
        {
            if (!IsHighlightType(t.Type, t.Namespace)) continue;
            list.Add(new HighlightEntry("changed_type", t.Breaking, t.Type, null, t.Kind, null, null, t.Reasons));
        }
        foreach (var m in removedMembers)
        {
            if (!IsHighlightType(m.Type, m.Namespace)) continue;
            list.Add(new HighlightEntry("removed_member", true, m.Type, m.Member, m.Kind, m.Signature, null, new List<string> { "member_removed" }));
        }
        foreach (var m in changedMembers)
        {
            if (!IsHighlightType(m.Type, m.Namespace)) continue;
            list.Add(new HighlightEntry("changed_member", m.Breaking, m.Type, m.Member, m.Kind, m.OldSignature, m.NewSignature, m.Reasons));
        }
        foreach (var t in addedTypes)
        {
            if (!IsHighlightType(t.Type, t.Namespace)) continue;
            list.Add(new HighlightEntry("added_type", false, t.Type, null, t.Kind, null, t.SignatureSummary(), new List<string> { "type_added" }));
        }
        foreach (var m in addedMembers)
        {
            if (!IsHighlightType(m.Type, m.Namespace)) continue;
            list.Add(new HighlightEntry(
                "added_member",
                m.Breaking,
                m.Type,
                m.Member,
                m.Kind,
                null,
                m.Signature,
                m.Reasons is { Count: > 0 } ? m.Reasons : new List<string> { "member_added" }));
        }

        return list
            .OrderByDescending(h => h.Breaking)
            .ThenBy(h => h.Type, StringComparer.Ordinal)
            .ThenBy(h => h.Member ?? "", StringComparer.Ordinal)
            .ToList();
    }

    private static List<ModImpactEntry> ComputeModImpact(
        string modDllPath,
        AssemblySnapshot oldSnap,
        AssemblySnapshot newSnap,
        List<TypeDiffEntry> allRemovedTypes,
        List<ChangedTypeEntry> allChangedTypes,
        List<MemberDiffEntry> allRemovedMembers,
        List<ChangedMemberEntry> allChangedMembers,
        string? nsFilter,
        string? textFilter)
    {
        var modRefs = ApiChecker.ExtractModReferences(modDllPath, oldSnap.AssemblyName, Path.GetDirectoryName(oldSnap.DllPath));

        var removedTypeMap = allRemovedTypes.ToDictionary(t => t.Type, StringComparer.Ordinal);
        var breakingChangedTypeMap = allChangedTypes.Where(t => t.Breaking).ToDictionary(t => t.Type, StringComparer.Ordinal);
        var removedMembersByType = allRemovedMembers.GroupBy(m => m.Type, StringComparer.Ordinal)
            .ToDictionary(g => g.Key, g => g.ToList(), StringComparer.Ordinal);
        var breakingChangedMembersByType = allChangedMembers.Where(m => m.Breaking)
            .GroupBy(m => m.Type, StringComparer.Ordinal)
            .ToDictionary(g => g.Key, g => g.ToList(), StringComparer.Ordinal);

        var impacts = new List<ModImpactEntry>();
        var seen = new HashSet<string>(StringComparer.Ordinal);

        void TryAdd(ModImpactEntry entry)
        {
            if (!MatchesNamespace(entry.Namespace, nsFilter)) return;
            if (!string.IsNullOrEmpty(textFilter) &&
                !entry.Type.Contains(textFilter, StringComparison.OrdinalIgnoreCase) &&
                !(entry.Member?.Contains(textFilter, StringComparison.OrdinalIgnoreCase) ?? false))
            {
                return;
            }
            string dedup = $"{entry.ReferenceKind}|{entry.PatchClass}|{entry.PatchMethod}|{entry.ChangeType}|{entry.Type}|{entry.Member}|{entry.OldSignature}";
            if (seen.Add(dedup))
            {
                impacts.Add(entry);
            }
        }

        // 1. TypeRefs
        foreach (var tr in modRefs.TypeRefs.OrderBy(x => x, StringComparer.Ordinal))
        {
            if (removedTypeMap.TryGetValue(tr, out var rt))
            {
                TryAdd(new ModImpactEntry(
                    "TypeRef", null, null, "removed_type", rt.Type, rt.Namespace, null, rt.Kind,
                    new List<string> { "type_removed" }, rt.SignatureSummary(), null));
            }
            else if (breakingChangedTypeMap.TryGetValue(tr, out var ct))
            {
                TryAdd(new ModImpactEntry(
                    "TypeRef", null, null, "changed_type", ct.Type, ct.Namespace, null, ct.Kind,
                    ct.Reasons, ct.OldBaseType, ct.NewBaseType));
            }
        }

        // 2. FieldRefs
        foreach (var fr in modRefs.FieldRefs)
        {
            foreach (var owner in EnumerateHierarchyInSnapshot(oldSnap, fr.DeclaringType))
            {
                if (removedMembersByType.TryGetValue(owner, out var rList))
                {
                    var hit = rList.FirstOrDefault(m => m.Kind is "field" or "enum_member" && m.Member == fr.Name);
                    if (hit != null)
                    {
                        TryAdd(new ModImpactEntry(
                            "MemberRef", null, null, "removed_member", hit.Type, hit.Namespace, hit.Member, hit.Kind,
                            new List<string> { "member_removed" }, hit.Signature, null));
                        break;
                    }
                }
                if (breakingChangedMembersByType.TryGetValue(owner, out var cList))
                {
                    var hit = cList.FirstOrDefault(m => m.Kind is "field" or "enum_member" && m.Member == fr.Name);
                    if (hit != null)
                    {
                        TryAdd(new ModImpactEntry(
                            "MemberRef", null, null, "changed_member", hit.Type, hit.Namespace, hit.Member, hit.Kind,
                            hit.Reasons, hit.OldSignature, hit.NewSignature));
                        break;
                    }
                }
            }
        }

        // 3. MethodRefs (including property getters/setters and event add/remove!)
        foreach (var mr in modRefs.MethodRefs)
        {
            CheckMethodOrAccessorImpact(
                "MemberRef",
                patchClass: null,
                patchMethod: null,
                declaringType: mr.DeclaringType,
                clrMethodName: mr.Name,
                isInstance: mr.IsInstance,
                genericArity: mr.GenericArity,
                returnType: mr.ReturnType,
                paramTypes: mr.ParameterTypes.ToList(),
                oldSnap,
                removedMembersByType,
                breakingChangedMembersByType,
                TryAdd);
        }

        // 4. [HarmonyPatch] targets
        foreach (var hp in modRefs.HarmonyPatches)
        {
            bool targetsGame =
                string.Equals(hp.TargetAssembly, oldSnap.AssemblyName, StringComparison.OrdinalIgnoreCase) ||
                string.Equals(hp.TargetAssembly, newSnap.AssemblyName, StringComparison.OrdinalIgnoreCase) ||
                (hp.TargetAssembly == null &&
                 (hp.TargetType.StartsWith("MegaCrit.Sts2.", StringComparison.Ordinal) ||
                  oldSnap.Types.ContainsKey(hp.TargetType) ||
                  newSnap.Types.ContainsKey(hp.TargetType)));

            if (!targetsGame) continue;

            if (removedTypeMap.TryGetValue(hp.TargetType, out var rt))
            {
                TryAdd(new ModImpactEntry(
                    "HarmonyPatch", hp.PatchClass, hp.PatchMethod, "removed_type",
                    rt.Type, rt.Namespace, hp.ExpectedClrName, rt.Kind,
                    new List<string> { "target_type_removed" }, rt.SignatureSummary(), null));
                continue;
            }

            if (string.IsNullOrEmpty(hp.ExpectedClrName))
            {
                if (breakingChangedTypeMap.TryGetValue(hp.TargetType, out var ct))
                {
                    TryAdd(new ModImpactEntry(
                        "HarmonyPatch", hp.PatchClass, hp.PatchMethod, "changed_type",
                        ct.Type, ct.Namespace, null, ct.Kind,
                        ct.Reasons, ct.OldBaseType, ct.NewBaseType));
                }
                continue;
            }

            CheckMethodOrAccessorImpact(
                "HarmonyPatch",
                patchClass: hp.PatchClass,
                patchMethod: hp.PatchMethod,
                declaringType: hp.TargetType,
                clrMethodName: hp.ExpectedClrName,
                isInstance: null,
                genericArity: null,
                returnType: null,
                paramTypes: hp.ArgumentTypes,
                oldSnap,
                removedMembersByType,
                breakingChangedMembersByType,
                TryAdd);
        }

        return impacts
            .OrderBy(i => i.ReferenceKind, StringComparer.Ordinal)
            .ThenBy(i => i.Type, StringComparer.Ordinal)
            .ThenBy(i => i.Member ?? "", StringComparer.Ordinal)
            .ToList();
    }

    private static void CheckMethodOrAccessorImpact(
        string referenceKind,
        string? patchClass,
        string? patchMethod,
        string declaringType,
        string clrMethodName,
        bool? isInstance,
        int? genericArity,
        string? returnType,
        List<string>? paramTypes,
        AssemblySnapshot oldSnap,
        Dictionary<string, List<MemberDiffEntry>> removedMembersByType,
        Dictionary<string, List<ChangedMemberEntry>> breakingChangedMembersByType,
        Action<ModImpactEntry> emit)
    {
        bool isPropGet = clrMethodName.StartsWith("get_", StringComparison.Ordinal);
        bool isPropSet = clrMethodName.StartsWith("set_", StringComparison.Ordinal);
        bool isEventAdd = clrMethodName.StartsWith("add_", StringComparison.Ordinal);
        bool isEventRem = clrMethodName.StartsWith("remove_", StringComparison.Ordinal);
        string? propName = (isPropGet || isPropSet) ? clrMethodName[4..] : null;
        string? eventName = isEventAdd ? clrMethodName[4..] : (isEventRem ? clrMethodName[7..] : null);

        foreach (var owner in EnumerateHierarchyInSnapshot(oldSnap, declaringType))
        {
            if (removedMembersByType.TryGetValue(owner, out var rList))
            {
                foreach (var rm in rList)
                {
                    if (rm.Kind is "method" or "constructor" && rm.Member == clrMethodName)
                    {
                        if (rm.OldMethod == null || MethodRefMatchesModel(rm.OldMethod, isInstance, genericArity, returnType, paramTypes))
                        {
                            emit(new ModImpactEntry(
                                referenceKind, patchClass, patchMethod, "removed_member",
                                rm.Type, rm.Namespace, rm.Member, rm.Kind,
                                new List<string> { "member_removed" }, rm.Signature, null));
                            return;
                        }
                    }
                    else if (propName != null && rm.Kind == "property" && rm.Member == propName)
                    {
                        emit(new ModImpactEntry(
                            referenceKind, patchClass, patchMethod, "removed_member",
                            rm.Type, rm.Namespace, clrMethodName, "property",
                            new List<string> { "property_removed" }, rm.Signature, null));
                        return;
                    }
                    else if (eventName != null && rm.Kind == "event" && rm.Member == eventName)
                    {
                        emit(new ModImpactEntry(
                            referenceKind, patchClass, patchMethod, "removed_member",
                            rm.Type, rm.Namespace, clrMethodName, "event",
                            new List<string> { "event_removed" }, rm.Signature, null));
                        return;
                    }
                }
            }

            if (breakingChangedMembersByType.TryGetValue(owner, out var cList))
            {
                foreach (var cm in cList)
                {
                    if (cm.Kind is "method" or "constructor" && cm.Member == clrMethodName)
                    {
                        if (cm.OldMethod == null || MethodRefMatchesModel(cm.OldMethod, isInstance, genericArity, returnType, paramTypes))
                        {
                            emit(new ModImpactEntry(
                                referenceKind, patchClass, patchMethod, "changed_member",
                                cm.Type, cm.Namespace, cm.Member, cm.Kind,
                                cm.Reasons, cm.OldSignature, cm.NewSignature));
                            return;
                        }
                    }
                    else if (propName != null && cm.Kind == "property" && cm.Member == propName)
                    {
                        bool affectsAccessor =
                            cm.Reasons.Any(r => r.StartsWith("return_type", StringComparison.Ordinal) ||
                                                r.StartsWith("static_", StringComparison.Ordinal) ||
                                                r.StartsWith("visibility_narrowed", StringComparison.Ordinal)) ||
                            (isPropGet && cm.Reasons.Any(r => r.StartsWith("getter_", StringComparison.Ordinal))) ||
                            (isPropSet && cm.Reasons.Any(r => r.StartsWith("setter_", StringComparison.Ordinal)));

                        if (affectsAccessor)
                        {
                            emit(new ModImpactEntry(
                                referenceKind, patchClass, patchMethod, "changed_member",
                                cm.Type, cm.Namespace, clrMethodName, "property",
                                cm.Reasons, cm.OldSignature, cm.NewSignature));
                            return;
                        }
                    }
                    else if (eventName != null && cm.Kind == "event" && cm.Member == eventName)
                    {
                        emit(new ModImpactEntry(
                            referenceKind, patchClass, patchMethod, "changed_member",
                            cm.Type, cm.Namespace, clrMethodName, "event",
                            cm.Reasons, cm.OldSignature, cm.NewSignature));
                        return;
                    }
                }
            }
        }
    }

    private static bool MethodRefMatchesModel(
        MethodModel model,
        bool? isInstance,
        int? genericArity,
        string? returnType,
        List<string>? paramTypes)
    {
        if (isInstance.HasValue && isInstance.Value != !model.IsStatic)
            return false;
        if (genericArity.HasValue && genericArity.Value != model.GenericParamCount)
            return false;
        if (!string.IsNullOrEmpty(returnType) && !ApiChecker.TypesCompatible(returnType, model.ReturnType))
            return false;
        if (paramTypes != null)
        {
            if (paramTypes.Count != model.ParameterTypes.Length)
                return false;
            for (int i = 0; i < paramTypes.Count; i++)
            {
                if (!ApiChecker.TypesCompatible(paramTypes[i], model.ParameterTypes[i]))
                    return false;
            }
        }
        return true;
    }

    private static IEnumerable<string> EnumerateHierarchyInSnapshot(AssemblySnapshot snap, string startType)
    {
        var visited = new HashSet<string>(StringComparer.Ordinal);
        var queue = new Queue<string>();
        queue.Enqueue(StripGenericArgs(startType));

        int guard = 0;
        while (queue.Count > 0 && guard++ < 64)
        {
            string current = queue.Dequeue();
            if (!visited.Add(current)) continue;
            yield return current;

            if (!snap.Types.TryGetValue(current, out var tm)) continue;
            if (!string.IsNullOrEmpty(tm.BaseType))
            {
                queue.Enqueue(StripGenericArgs(tm.BaseType));
            }
            foreach (var iface in tm.Interfaces)
            {
                queue.Enqueue(StripGenericArgs(iface));
            }
        }
    }

    private static string StripGenericArgs(string typeName)
    {
        int lt = typeName.IndexOf('<');
        return lt > 0 ? typeName[..lt] : typeName;
    }

    private static void WriteJsonReport(
        AssemblySnapshot oldSnap,
        AssemblySnapshot newSnap,
        string? modDll,
        string? nsFilter,
        string? textFilter,
        bool includePrivate,
        int maxPerSection,
        int breakingCount,
        int additionsCount,
        int typesOldCount,
        int typesNewCount,
        List<TypeDiffEntry> removedTypes,
        List<TypeDiffEntry> addedTypes,
        List<ChangedTypeEntry> changedTypes,
        List<MemberDiffEntry> removedMembers,
        List<MemberDiffEntry> addedMembers,
        List<ChangedMemberEntry> changedMembers,
        List<HighlightEntry> highlights,
        List<ModImpactEntry> modImpacts)
    {
        var payload = new
        {
            old_dll = oldSnap.DllPath,
            new_dll = newSnap.DllPath,
            old_assembly = oldSnap.AssemblyName,
            new_assembly = newSnap.AssemblyName,
            mod_dll = string.IsNullOrWhiteSpace(modDll) ? null : Path.GetFullPath(modDll),
            options = new
            {
                @namespace = nsFilter,
                filter = textFilter,
                include_private = includePrivate,
                max = maxPerSection
            },
            summary = new
            {
                breaking_count = breakingCount,
                additions_count = additionsCount,
                types_old = typesOldCount,
                types_new = typesNewCount,
                mod_impacted_count = modImpacts.Count,
                removed_types_count = removedTypes.Count,
                added_types_count = addedTypes.Count,
                changed_types_count = changedTypes.Count,
                removed_members_count = removedMembers.Count,
                added_members_count = addedMembers.Count,
                changed_members_count = changedMembers.Count,
                highlights_count = highlights.Count
            },
            removed_types = removedTypes.Take(maxPerSection).Select(t => new
            {
                type = t.Type,
                kind = t.Kind,
                visibility = t.Visibility,
                base_type = t.BaseType
            }),
            added_types = addedTypes.Take(maxPerSection).Select(t => new
            {
                type = t.Type,
                kind = t.Kind,
                visibility = t.Visibility,
                base_type = t.BaseType
            }),
            changed_types = changedTypes.Take(maxPerSection).Select(t => new
            {
                type = t.Type,
                kind = t.Kind,
                breaking = t.Breaking,
                reasons = t.Reasons,
                old_base_type = t.OldBaseType,
                new_base_type = t.NewBaseType,
                old_visibility = t.OldVisibility,
                new_visibility = t.NewVisibility,
                removed_interfaces = t.RemovedInterfaces,
                added_interfaces = t.AddedInterfaces
            }),
            removed_members = removedMembers.Take(maxPerSection).Select(m => new
            {
                type = m.Type,
                member = m.Member,
                kind = m.Kind,
                visibility = m.Visibility,
                signature = m.Signature
            }),
            added_members = addedMembers.Take(maxPerSection).Select(m => new
            {
                type = m.Type,
                member = m.Member,
                kind = m.Kind,
                visibility = m.Visibility,
                signature = m.Signature,
                breaking = m.Breaking,
                reasons = m.Reasons ?? new List<string>()
            }),
            changed_members = changedMembers.Take(maxPerSection).Select(m => new
            {
                type = m.Type,
                member = m.Member,
                kind = m.Kind,
                breaking = m.Breaking,
                reasons = m.Reasons,
                old_signature = m.OldSignature,
                new_signature = m.NewSignature
            }),
            hook_and_core_highlights = highlights.Take(maxPerSection).Select(h => new
            {
                category = h.Category,
                breaking = h.Breaking,
                type = h.Type,
                member = h.Member,
                kind = h.Kind,
                old_signature = h.OldSignature,
                new_signature = h.NewSignature,
                reasons = h.Reasons
            }),
            mod_impact = modImpacts.Take(maxPerSection).Select(i => new
            {
                reference_kind = i.ReferenceKind,
                patch_class = i.PatchClass,
                patch_method = i.PatchMethod,
                change_type = i.ChangeType,
                type = i.Type,
                member = i.Member,
                kind = i.Kind,
                reasons = i.Reasons,
                old_signature = i.OldSignature,
                new_signature = i.NewSignature
            })
        };

        Console.WriteLine(JsonSerializer.Serialize(payload, PrettyJson));
    }

    private static void WriteMarkdownReport(
        AssemblySnapshot oldSnap,
        AssemblySnapshot newSnap,
        string? modDll,
        string? nsFilter,
        string? textFilter,
        bool includePrivate,
        int maxPerSection,
        int breakingCount,
        int additionsCount,
        int typesOldCount,
        int typesNewCount,
        List<TypeDiffEntry> removedTypes,
        List<TypeDiffEntry> addedTypes,
        List<ChangedTypeEntry> changedTypes,
        List<MemberDiffEntry> removedMembers,
        List<MemberDiffEntry> addedMembers,
        List<ChangedMemberEntry> changedMembers,
        List<HighlightEntry> highlights,
        List<ModImpactEntry> modImpacts)
    {
        var sb = new StringBuilder();
        sb.AppendLine($"# Assembly Diff: `{oldSnap.AssemblyName}` vs `{newSnap.AssemblyName}`");
        sb.AppendLine();
        sb.AppendLine($"- **Old DLL**: `{oldSnap.DllPath}`");
        sb.AppendLine($"- **New DLL**: `{newSnap.DllPath}`");
        if (!string.IsNullOrWhiteSpace(modDll))
            sb.AppendLine($"- **Mod DLL**: `{Path.GetFullPath(modDll)}`");
        if (!string.IsNullOrWhiteSpace(nsFilter))
            sb.AppendLine($"- **Namespace filter**: `{nsFilter}`");
        if (!string.IsNullOrWhiteSpace(textFilter))
            sb.AppendLine($"- **Substring filter**: `{textFilter}`");
        sb.AppendLine($"- **Scope**: {(includePrivate ? "All visibilities (including private/internal)" : "Public & protected API surface")}");
        sb.AppendLine();
        sb.AppendLine("## Summary");
        sb.AppendLine();
        sb.AppendLine("| Metric | Count |");
        sb.AppendLine("|---|---:|");
        sb.AppendLine($"| Types (Old -> New) | {typesOldCount} -> {typesNewCount} |");
        sb.AppendLine($"| Breaking Changes | {breakingCount} |");
        sb.AppendLine($"| Additions | {additionsCount} |");
        sb.AppendLine($"| Removed Types | {removedTypes.Count} |");
        sb.AppendLine($"| Added Types | {addedTypes.Count} |");
        sb.AppendLine($"| Changed Types | {changedTypes.Count} |");
        sb.AppendLine($"| Removed Members | {removedMembers.Count} |");
        sb.AppendLine($"| Added Members | {addedMembers.Count} |");
        sb.AppendLine($"| Changed Members | {changedMembers.Count} |");
        sb.AppendLine($"| Hook & Core Highlights | {highlights.Count} |");
        if (!string.IsNullOrWhiteSpace(modDll))
            sb.AppendLine($"| Mod Impacted References | {modImpacts.Count} |");
        sb.AppendLine();

        if (!string.IsNullOrWhiteSpace(modDll))
        {
            sb.AppendLine($"## Mod Impact ({modImpacts.Count})");
            if (modImpacts.Count == 0)
            {
                sb.AppendLine("- No referenced types, members, or Harmony patch targets were broken.");
            }
            else
            {
                foreach (var imp in modImpacts.Take(maxPerSection))
                {
                    string src = imp.ReferenceKind == "HarmonyPatch"
                        ? $"[HarmonyPatch] `{imp.PatchClass}{(string.IsNullOrEmpty(imp.PatchMethod) ? "" : "::" + imp.PatchMethod)}`"
                        : $"[{imp.ReferenceKind}]";
                    string target = string.IsNullOrEmpty(imp.Member) ? imp.Type : $"{imp.Type}::{imp.Member}";
                    sb.AppendLine($"- {src} -> `{target}` ({imp.ChangeType}: {string.Join(", ", imp.Reasons)})");
                    if (!string.IsNullOrEmpty(imp.OldSignature) && !string.IsNullOrEmpty(imp.NewSignature))
                        sb.AppendLine($"  - `{imp.OldSignature}` -> `{imp.NewSignature}`");
                    else if (!string.IsNullOrEmpty(imp.OldSignature))
                        sb.AppendLine($"  - Old: `{imp.OldSignature}`");
                }
                AppendTruncationNote(sb, modImpacts.Count, maxPerSection);
            }
            sb.AppendLine();
        }

        if (highlights.Count > 0)
        {
            sb.AppendLine($"## Hook & Core Highlights ({highlights.Count})");
            foreach (var h in highlights.Take(maxPerSection))
            {
                string tag = h.Breaking ? "[BREAKING]" : "[ADDED]";
                string target = string.IsNullOrEmpty(h.Member) ? h.Type : $"{h.Type}::{h.Member}";
                sb.AppendLine($"- {tag} `{target}` ({h.Category}: {string.Join(", ", h.Reasons)})");
            }
            AppendTruncationNote(sb, highlights.Count, maxPerSection);
            sb.AppendLine();
        }

        if (removedTypes.Count > 0)
        {
            sb.AppendLine($"## Removed Types ({removedTypes.Count})");
            foreach (var t in removedTypes.Take(maxPerSection))
                sb.AppendLine($"- `{t.Visibility} {t.Kind} {t.Type}`");
            AppendTruncationNote(sb, removedTypes.Count, maxPerSection);
            sb.AppendLine();
        }

        if (changedTypes.Count > 0)
        {
            sb.AppendLine($"## Changed Types ({changedTypes.Count})");
            foreach (var t in changedTypes.Take(maxPerSection))
                sb.AppendLine($"- {(t.Breaking ? "[BREAKING] " : "")}`{t.Type}`: {string.Join("; ", t.Reasons)}");
            AppendTruncationNote(sb, changedTypes.Count, maxPerSection);
            sb.AppendLine();
        }

        if (removedMembers.Count > 0)
        {
            sb.AppendLine($"## Removed Members ({removedMembers.Count})");
            foreach (var m in removedMembers.Take(maxPerSection))
                sb.AppendLine($"- `{m.Type}::{m.Member}` ({m.Kind}): `{m.Signature}`");
            AppendTruncationNote(sb, removedMembers.Count, maxPerSection);
            sb.AppendLine();
        }

        if (changedMembers.Count > 0)
        {
            sb.AppendLine($"## Changed Members ({changedMembers.Count})");
            foreach (var m in changedMembers.Take(maxPerSection))
            {
                sb.AppendLine($"- {(m.Breaking ? "[BREAKING] " : "")}`{m.Type}::{m.Member}` ({m.Kind}: {string.Join(", ", m.Reasons)})");
                sb.AppendLine($"  - `{m.OldSignature}` -> `{m.NewSignature}`");
            }
            AppendTruncationNote(sb, changedMembers.Count, maxPerSection);
            sb.AppendLine();
        }

        if (addedTypes.Count > 0)
        {
            sb.AppendLine($"## Added Types ({addedTypes.Count})");
            foreach (var t in addedTypes.Take(maxPerSection))
                sb.AppendLine($"- `{t.Visibility} {t.Kind} {t.Type}`");
            AppendTruncationNote(sb, addedTypes.Count, maxPerSection);
            sb.AppendLine();
        }

        if (addedMembers.Count > 0)
        {
            sb.AppendLine($"## Added Members ({addedMembers.Count})");
            foreach (var m in addedMembers.Take(maxPerSection))
                sb.AppendLine($"- {(m.Breaking ? "[BREAKING] " : "")}`{m.Type}::{m.Member}` ({m.Kind}): `{m.Signature}`");
            AppendTruncationNote(sb, addedMembers.Count, maxPerSection);
            sb.AppendLine();
        }

        if (breakingCount == 0 && additionsCount == 0 && changedTypes.Count == 0 && changedMembers.Count == 0)
        {
            sb.AppendLine("No API differences detected.");
        }

        Console.Write(sb.ToString());
    }

    private static void AppendTruncationNote(StringBuilder sb, int total, int max)
    {
        if (total > max)
        {
            sb.AppendLine($"- *... truncated ({max} of {total} shown; pass `--max <N>` to increase)*");
        }
    }

    private static bool MatchesNamespace(string ns, string? prefix)
    {
        if (string.IsNullOrEmpty(prefix)) return true;
        return ns.Equals(prefix, StringComparison.OrdinalIgnoreCase) ||
               ns.StartsWith(prefix + ".", StringComparison.OrdinalIgnoreCase);
    }

    private static bool MatchesTextFilter(string text, string? filter)
    {
        if (string.IsNullOrEmpty(filter)) return true;
        return text.Contains(filter, StringComparison.OrdinalIgnoreCase);
    }

    private static string GetOuterNamespace(MetadataReader md, TypeDefinition td)
    {
        var current = td;
        for (int depth = 0; depth < 32 && current.IsNested; depth++)
        {
            current = md.GetTypeDefinition(current.GetDeclaringType());
        }
        return md.GetString(current.Namespace);
    }

    private static bool IsTypeExternallyVisible(
        MetadataReader md,
        TypeDefinitionHandle handle,
        Dictionary<TypeDefinitionHandle, bool> cache)
    {
        if (cache.TryGetValue(handle, out bool cached))
            return cached;

        var td = md.GetTypeDefinition(handle);
        var vis = td.Attributes & TypeAttributes.VisibilityMask;
        bool result;
        if (!td.IsNested)
        {
            result = vis == TypeAttributes.Public;
        }
        else
        {
            bool nestedVisOk = vis is TypeAttributes.NestedPublic
                or TypeAttributes.NestedFamily
                or TypeAttributes.NestedFamORAssem;
            result = nestedVisOk && IsTypeExternallyVisible(md, td.GetDeclaringType(), cache);
        }

        cache[handle] = result;
        return result;
    }

    private static (string Name, int Rank) DecodeTypeVisibility(TypeAttributes attrs) =>
        (attrs & TypeAttributes.VisibilityMask) switch
        {
            TypeAttributes.Public or TypeAttributes.NestedPublic => ("public", 5),
            TypeAttributes.NestedFamORAssem => ("protected internal", 4),
            TypeAttributes.NestedFamily => ("protected", 3),
            TypeAttributes.NotPublic or TypeAttributes.NestedAssembly => ("internal", 2),
            TypeAttributes.NestedFamANDAssem => ("private protected", 1),
            _ => ("private", 0)
        };

    private static (string Name, int Rank) DecodeMemberVisibility(MethodAttributes attrs) =>
        (attrs & MethodAttributes.MemberAccessMask) switch
        {
            MethodAttributes.Public => ("public", 5),
            MethodAttributes.FamORAssem => ("protected internal", 4),
            MethodAttributes.Family => ("protected", 3),
            MethodAttributes.Assembly => ("internal", 2),
            MethodAttributes.FamANDAssem => ("private protected", 1),
            _ => ("private", 0)
        };

    private static (string Name, int Rank) DecodeFieldVisibility(FieldAttributes attrs) =>
        (attrs & FieldAttributes.FieldAccessMask) switch
        {
            FieldAttributes.Public => ("public", 5),
            FieldAttributes.FamORAssem => ("protected internal", 4),
            FieldAttributes.Family => ("protected", 3),
            FieldAttributes.Assembly => ("internal", 2),
            FieldAttributes.FamANDAssem => ("private protected", 1),
            _ => ("private", 0)
        };

    private static string VisibilityNameFromRank(int rank) => rank switch
    {
        5 => "public",
        4 => "protected internal",
        3 => "protected",
        2 => "internal",
        1 => "private protected",
        _ => "private"
    };

    private static string DetermineTypeKind(TypeAttributes attrs, string? baseType)
    {
        if ((attrs & TypeAttributes.Interface) != 0) return "interface";
        if (baseType == "System.Enum") return "enum";
        if (baseType == "System.ValueType") return "struct";
        if (baseType is "System.MulticastDelegate" or "System.Delegate") return "delegate";
        return "class";
    }

    private static string? DecodeEntityTypeName(
        MetadataReader md,
        EntityHandle handle,
        ApiChecker.SigTypeNameProvider sigProvider)
    {
        if (handle.IsNil) return null;
        try
        {
            return handle.Kind switch
            {
                HandleKind.TypeDefinition => IlHelper.GetTypeName(md, md.GetTypeDefinition((TypeDefinitionHandle)handle)),
                HandleKind.TypeReference => ApiChecker.GetFullTypeRefName(md, (TypeReferenceHandle)handle),
                HandleKind.TypeSpecification => md.GetTypeSpecification((TypeSpecificationHandle)handle)
                    .DecodeSignature(sigProvider, genericContext: null),
                _ => null
            };
        }
        catch
        {
            return null;
        }
    }

    private static string? ReadConstantValue(MetadataReader md, ConstantHandle handle)
    {
        if (handle.IsNil) return null;
        try
        {
            var constant = md.GetConstant(handle);
            var blob = md.GetBlobReader(constant.Value);
            return constant.TypeCode switch
            {
                ConstantTypeCode.Boolean => blob.ReadBoolean().ToString(),
                ConstantTypeCode.Char => $"'{blob.ReadChar()}'",
                ConstantTypeCode.SByte => blob.ReadSByte().ToString(CultureInfo.InvariantCulture),
                ConstantTypeCode.Byte => blob.ReadByte().ToString(CultureInfo.InvariantCulture),
                ConstantTypeCode.Int16 => blob.ReadInt16().ToString(CultureInfo.InvariantCulture),
                ConstantTypeCode.UInt16 => blob.ReadUInt16().ToString(CultureInfo.InvariantCulture),
                ConstantTypeCode.Int32 => blob.ReadInt32().ToString(CultureInfo.InvariantCulture),
                ConstantTypeCode.UInt32 => blob.ReadUInt32().ToString(CultureInfo.InvariantCulture),
                ConstantTypeCode.Int64 => blob.ReadInt64().ToString(CultureInfo.InvariantCulture),
                ConstantTypeCode.UInt64 => blob.ReadUInt64().ToString(CultureInfo.InvariantCulture),
                ConstantTypeCode.Single => blob.ReadSingle().ToString(CultureInfo.InvariantCulture),
                ConstantTypeCode.Double => blob.ReadDouble().ToString(CultureInfo.InvariantCulture),
                ConstantTypeCode.String => $"\"{blob.ReadUTF16(blob.Length)}\"",
                ConstantTypeCode.NullReference => "null",
                _ => null
            };
        }
        catch
        {
            return null;
        }
    }

    private static ImmutableArray<GenericParameterModel> ReadGenericParameters(
        MetadataReader md,
        GenericParameterHandleCollection handles,
        ApiChecker.SigTypeNameProvider sigProvider)
    {
        if (handles.Count == 0) return ImmutableArray<GenericParameterModel>.Empty;

        var list = new List<GenericParameterModel>(handles.Count);
        foreach (var gpHandle in handles)
        {
            var gp = md.GetGenericParameter(gpHandle);
            string name = md.GetString(gp.Name);
            var attrs = gp.Attributes;

            string variance = (attrs & GenericParameterAttributes.VarianceMask) switch
            {
                GenericParameterAttributes.Covariant => "out",
                GenericParameterAttributes.Contravariant => "in",
                _ => "invariant"
            };

            var special = new SortedSet<string>(StringComparer.Ordinal);
            if ((attrs & GenericParameterAttributes.ReferenceTypeConstraint) != 0)
                special.Add("class");
            if ((attrs & GenericParameterAttributes.NotNullableValueTypeConstraint) != 0)
                special.Add("struct");
            if ((attrs & GenericParameterAttributes.DefaultConstructorConstraint) != 0)
                special.Add("new()");
            if (((int)attrs & 0x0020) != 0) // GenericParameterAttributes.AllowByRefLike (.NET 9)
                special.Add("allows ref struct");

            var typeConstraints = new SortedSet<string>(StringComparer.Ordinal);
            foreach (var cHandle in gp.GetConstraints())
            {
                var c = md.GetGenericParameterConstraint(cHandle);
                string? cName = DecodeEntityTypeName(md, c.Type, sigProvider);
                if (!string.IsNullOrEmpty(cName))
                {
                    typeConstraints.Add(cName);
                }
            }

            list.Add(new GenericParameterModel(gp.Index, name, variance, special, typeConstraints));
        }

        list.Sort((a, b) => a.Index.CompareTo(b.Index));
        return list.ToImmutableArray();
    }

    private static void CompareGenericParameters(
        ImmutableArray<GenericParameterModel> oldParams,
        ImmutableArray<GenericParameterModel> newParams,
        bool isVirtualOrAbstractMember,
        List<string> reasons,
        ref bool breaking)
    {
        int count = Math.Min(oldParams.Length, newParams.Length);
        for (int i = 0; i < count; i++)
        {
            var og = oldParams[i];
            var ng = newParams[i];
            string gpLabel = !string.IsNullOrEmpty(ng.Name) ? ng.Name : (!string.IsNullOrEmpty(og.Name) ? og.Name : $"T{i}");

            if (!string.Equals(og.Variance, ng.Variance, StringComparison.Ordinal))
            {
                reasons.Add($"generic_variance_changed ({gpLabel}: {og.Variance} -> {ng.Variance})");
                breaking = true;
            }

            var addedSpecial = ng.SpecialConstraints.Except(og.SpecialConstraints, StringComparer.Ordinal).ToList();
            var removedSpecial = og.SpecialConstraints.Except(ng.SpecialConstraints, StringComparer.Ordinal).ToList();
            var addedTypes = ng.TypeConstraints.Except(og.TypeConstraints, StringComparer.Ordinal).ToList();
            var removedTypes = og.TypeConstraints.Except(ng.TypeConstraints, StringComparer.Ordinal).ToList();

            var allAdded = addedSpecial.Concat(addedTypes).ToList();
            var allRemoved = removedSpecial.Concat(removedTypes).ToList();

            if (allAdded.Count > 0)
            {
                reasons.Add($"generic_constraint_added ({gpLabel}: {string.Join(", ", allAdded)})");
                breaking = true;
            }
            if (allRemoved.Count > 0)
            {
                reasons.Add($"generic_constraint_removed ({gpLabel}: {string.Join(", ", allRemoved)})");
                if (isVirtualOrAbstractMember || removedSpecial.Contains("struct") || removedSpecial.Contains("class"))
                {
                    breaking = true;
                }
            }
        }
    }

    private sealed record GenericParameterModel(
        int Index,
        string Name,
        string Variance,
        SortedSet<string> SpecialConstraints,
        SortedSet<string> TypeConstraints);

    private sealed record AssemblySnapshot(
        string DllPath,
        string AssemblyName,
        Dictionary<string, TypeModel> Types);

    private sealed record TypeModel(
        string FullName,
        string Namespace,
        string Kind,
        string Visibility,
        int VisibilityRank,
        bool IsExternallyVisible,
        bool IsAbstract,
        bool IsSealed,
        bool IsStatic,
        string? BaseType,
        SortedSet<string> Interfaces,
        ImmutableArray<GenericParameterModel> GenericParameters,
        string? EnumUnderlyingType,
        Dictionary<string, EnumMemberModel> EnumMembers,
        Dictionary<string, FieldModel> Fields,
        Dictionary<string, PropertyModel> Properties,
        Dictionary<string, EventModel> Events,
        List<MethodModel> Methods);

    private sealed record EnumMemberModel(string Name, string Value, bool IsExternallyVisible);

    private sealed record FieldModel(
        string Name,
        string FieldType,
        bool IsStatic,
        bool IsReadOnly,
        bool IsConst,
        string? ConstValue,
        string Visibility,
        int VisibilityRank,
        bool IsExternallyVisible)
    {
        public string FormatSignature()
        {
            string mods = $"{Visibility} {(IsStatic && !IsConst ? "static " : "")}{(IsConst ? "const " : "")}{(IsReadOnly ? "readonly " : "")}";
            string val = IsConst && ConstValue != null ? $" = {ConstValue}" : "";
            return $"{mods}{FieldType} {Name}{val}";
        }
    }

    private sealed record PropertyModel(
        string Key,
        string Name,
        string PropertyType,
        ImmutableArray<string> IndexerParams,
        bool IsStatic,
        bool IsAbstract,
        bool GetterIsAbstract,
        bool SetterIsAbstract,
        bool HasGetter,
        bool HasSetter,
        string? GetterVisibility,
        int GetterRank,
        string? SetterVisibility,
        int SetterRank,
        string Visibility,
        int VisibilityRank,
        bool IsExternallyVisible)
    {
        public string FormatSignature()
        {
            string idx = IndexerParams.Length > 0 ? $"[{string.Join(", ", IndexerParams)}]" : "";
            string acc = $"{(HasGetter ? $"{GetterVisibility} get; " : "")}{(HasSetter ? $"{SetterVisibility} set; " : "")}".Trim();
            return $"{Visibility} {(IsStatic ? "static " : "")}{(IsAbstract ? "abstract " : "")}{PropertyType} {Name}{idx} {{ {acc} }}";
        }
    }

    private sealed record EventModel(
        string Name,
        string EventType,
        bool IsStatic,
        bool IsAbstract,
        string Visibility,
        int VisibilityRank,
        bool IsExternallyVisible)
    {
        public string FormatSignature() => $"{Visibility} {(IsStatic ? "static " : "")}{(IsAbstract ? "abstract " : "")}event {EventType} {Name}";
    }

    private sealed record MethodModel(
        string Name,
        string Kind,
        bool IsStatic,
        bool IsAbstract,
        bool IsVirtual,
        bool IsFinal,
        int GenericParamCount,
        ImmutableArray<GenericParameterModel> GenericParameters,
        string ReturnType,
        ImmutableArray<string> ParameterTypes,
        ImmutableArray<string> ParameterModifiers,
        ImmutableArray<string> ParameterNames,
        ImmutableArray<bool> ParameterHasDefault,
        ImmutableArray<string?> ParameterDefaults,
        string Visibility,
        int VisibilityRank,
        bool IsExternallyVisible)
    {
        public string ExactSignatureKey() =>
            $"{(IsStatic ? "S" : "I")}|{GenericParamCount}|{ReturnType}|{string.Join(",", ParameterTypes.Zip(ParameterModifiers, (t, m) => m + ":" + t))}";

        public string ParamTypesKey() =>
            $"{GenericParamCount}|{string.Join(",", ParameterTypes)}";

        public string FormatSignature()
        {
            string gen = GenericParamCount > 0 ? $"`{GenericParamCount}" : "";
            var ps = new List<string>(ParameterTypes.Length);
            for (int i = 0; i < ParameterTypes.Length; i++)
            {
                string mod = i < ParameterModifiers.Length && !string.IsNullOrEmpty(ParameterModifiers[i])
                    ? ParameterModifiers[i] + " "
                    : "";
                string typeDisplay = !string.IsNullOrEmpty(mod) && ParameterTypes[i].EndsWith("&", StringComparison.Ordinal)
                    ? ParameterTypes[i][..^1]
                    : ParameterTypes[i];
                string pName = i < ParameterNames.Length && !string.IsNullOrEmpty(ParameterNames[i])
                    ? " " + ParameterNames[i]
                    : "";
                string pDef = i < ParameterHasDefault.Length && ParameterHasDefault[i]
                    ? $" = {(i < ParameterDefaults.Length ? ParameterDefaults[i] ?? "default" : "default")}"
                    : "";
                ps.Add($"{mod}{typeDisplay}{pName}{pDef}");
            }
            return $"{Visibility} {(IsStatic ? "static " : "")}{(IsAbstract ? "abstract " : "")}{ReturnType} {Name}{gen}({string.Join(", ", ps)})";
        }
    }

    private sealed record TypeDiffEntry(
        string Type,
        string Namespace,
        string Kind,
        string Visibility,
        string? BaseType,
        bool IsExternallyVisible)
    {
        public string SignatureSummary() =>
            $"{Visibility} {Kind} {Type}{(string.IsNullOrEmpty(BaseType) ? "" : " : " + BaseType)}";
    }

    private sealed record ChangedTypeEntry(
        string Type,
        string Namespace,
        string Kind,
        bool Breaking,
        List<string> Reasons,
        string? OldBaseType,
        string? NewBaseType,
        string OldVisibility,
        string NewVisibility,
        List<string> RemovedInterfaces,
        List<string> AddedInterfaces,
        bool IsExternallyVisible);

    private sealed record MemberDiffEntry(
        string Type,
        string Namespace,
        string Member,
        string Kind,
        string Signature,
        string Visibility,
        bool IsExternallyVisible,
        MethodModel? OldMethod = null,
        bool Breaking = false,
        List<string>? Reasons = null);

    private sealed record ChangedMemberEntry(
        string Type,
        string Namespace,
        string Member,
        string Kind,
        bool Breaking,
        List<string> Reasons,
        string OldSignature,
        string NewSignature,
        bool IsExternallyVisible,
        MethodModel? OldMethod);

    private sealed record HighlightEntry(
        string Category,
        bool Breaking,
        string Type,
        string? Member,
        string Kind,
        string? OldSignature,
        string? NewSignature,
        List<string> Reasons);

    private sealed record ModImpactEntry(
        string ReferenceKind,
        string? PatchClass,
        string? PatchMethod,
        string ChangeType,
        string Type,
        string Namespace,
        string? Member,
        string Kind,
        List<string> Reasons,
        string? OldSignature,
        string? NewSignature);
}
