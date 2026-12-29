using System;
using System.Collections.Generic;
using System.Linq;
using System.Reflection;
using System.Reflection.Emit;
using System.Text.Json;
using Xunit;

namespace Sts2Inspector.Tests;

[Collection("ConsoleCapture")]
public sealed class AssemblyDifferTests
{
    private static void BuildGameV1(string dllPath)
    {
        var ab = new PersistedAssemblyBuilder(new AssemblyName("SampleGame"), typeof(object).Assembly);
        var mb = ab.DefineDynamicModule("SampleGame");

        // 1. Type that will be removed in v2
        var removedType = mb.DefineType("SampleGame.Core.RemovedModel", TypeAttributes.Public | TypeAttributes.Class);
        EmitHelpers.EmitDefaultCtor(removedType);
        removedType.CreateType();

        // 2. Class with member removals, visibility narrowing, signature change, param rename, default changes
        var cardType = mb.DefineType("SampleGame.Core.CardModel", TypeAttributes.Public | TypeAttributes.Abstract | TypeAttributes.Class);
        EmitHelpers.EmitDefaultCtor(cardType);

        var removedField = cardType.DefineField("OldCost", typeof(int), FieldAttributes.Public);
        var narrowedMethod = cardType.DefineMethod("ApplyEffect", MethodAttributes.Public | MethodAttributes.HideBySig, typeof(void), new[] { typeof(int) });
        narrowedMethod.DefineParameter(1, ParameterAttributes.None, "amount");
        EmitHelpers.EmitReturnDefault(narrowedMethod, typeof(void));

        var sigChangeMethod = cardType.DefineMethod("CalculateDamage", MethodAttributes.Public | MethodAttributes.HideBySig, typeof(int), new[] { typeof(int) });
        sigChangeMethod.DefineParameter(1, ParameterAttributes.None, "baseDamage");
        EmitHelpers.EmitReturnDefault(sigChangeMethod, typeof(int));

        // Parameter rename target (Harmony injection breaks when parameter name changes!)
        var renameMethod = cardType.DefineMethod("OnPlay", MethodAttributes.Public | MethodAttributes.Virtual | MethodAttributes.NewSlot | MethodAttributes.HideBySig, typeof(void), new[] { typeof(int), typeof(string) });
        renameMethod.DefineParameter(1, ParameterAttributes.None, "damage");
        renameMethod.DefineParameter(2, ParameterAttributes.None, "targetId");
        EmitHelpers.EmitReturnDefault(renameMethod, typeof(void));

        // Default value removal & change target
        var defaultMethod = cardType.DefineMethod("Upgrade", MethodAttributes.Public | MethodAttributes.HideBySig, typeof(void), new[] { typeof(int), typeof(bool) });
        var p1 = defaultMethod.DefineParameter(1, ParameterAttributes.Optional | ParameterAttributes.HasDefault, "levels");
        p1.SetConstant(1);
        var p2 = defaultMethod.DefineParameter(2, ParameterAttributes.Optional | ParameterAttributes.HasDefault, "silent");
        p2.SetConstant(false);
        EmitHelpers.EmitReturnDefault(defaultMethod, typeof(void));

        // Generic method whose constraint will tighten in v2
        var genMethod = cardType.DefineMethod("Resolve", MethodAttributes.Public | MethodAttributes.HideBySig);
        var gmParams = genMethod.DefineGenericParameters("TItem");
        genMethod.SetParameters(gmParams[0]);
        genMethod.SetReturnType(typeof(void));
        EmitHelpers.EmitReturnDefault(genMethod, typeof(void));

        cardType.CreateType();

        // 3. Interface that will get a newly added abstract member in v2
        var iface = mb.DefineType("SampleGame.Core.IPlayable", TypeAttributes.Public | TypeAttributes.Interface | TypeAttributes.Abstract);
        iface.DefineMethod("Play", MethodAttributes.Public | MethodAttributes.Abstract | MethodAttributes.Virtual | MethodAttributes.HideBySig | MethodAttributes.NewSlot, typeof(void), Type.EmptyTypes);
        iface.CreateType();

        // 4. Generic interface whose variance & constraints will change in v2
        var covIface = mb.DefineType("SampleGame.Core.IProducer`1", TypeAttributes.Public | TypeAttributes.Interface | TypeAttributes.Abstract);
        var tParam = covIface.DefineGenericParameters("T")[0];
        tParam.SetGenericParameterAttributes(GenericParameterAttributes.Covariant);
        covIface.DefineMethod("Get", MethodAttributes.Public | MethodAttributes.Abstract | MethodAttributes.Virtual | MethodAttributes.HideBySig | MethodAttributes.NewSlot, tParam, Type.EmptyTypes);
        covIface.CreateType();

        ab.Save(dllPath);
    }

    private static void BuildGameV2(string dllPath)
    {
        var ab = new PersistedAssemblyBuilder(new AssemblyName("SampleGame"), typeof(object).Assembly);
        var mb = ab.DefineDynamicModule("SampleGame");

        // RemovedModel intentionally omitted in v2

        var cardType = mb.DefineType("SampleGame.Core.CardModel", TypeAttributes.Public | TypeAttributes.Abstract | TypeAttributes.Class);
        EmitHelpers.EmitDefaultCtor(cardType);

        // OldCost field intentionally removed in v2

        // ApplyEffect visibility narrowed: public -> internal
        var narrowedMethod = cardType.DefineMethod("ApplyEffect", MethodAttributes.Assembly | MethodAttributes.HideBySig, typeof(void), new[] { typeof(int) });
        narrowedMethod.DefineParameter(1, ParameterAttributes.None, "amount");
        EmitHelpers.EmitReturnDefault(narrowedMethod, typeof(void));

        // CalculateDamage signature changed: int -> float
        var sigChangeMethod = cardType.DefineMethod("CalculateDamage", MethodAttributes.Public | MethodAttributes.HideBySig, typeof(int), new[] { typeof(float) });
        sigChangeMethod.DefineParameter(1, ParameterAttributes.None, "baseDamage");
        EmitHelpers.EmitReturnDefault(sigChangeMethod, typeof(int));

        // OnPlay parameter renamed: damage -> powerAmount
        var renameMethod = cardType.DefineMethod("OnPlay", MethodAttributes.Public | MethodAttributes.Virtual | MethodAttributes.NewSlot | MethodAttributes.HideBySig, typeof(void), new[] { typeof(int), typeof(string) });
        renameMethod.DefineParameter(1, ParameterAttributes.None, "powerAmount");
        renameMethod.DefineParameter(2, ParameterAttributes.None, "targetId");
        EmitHelpers.EmitReturnDefault(renameMethod, typeof(void));

        // Upgrade: param 1 default value removed, param 2 default value changed (false -> true)
        var defaultMethod = cardType.DefineMethod("Upgrade", MethodAttributes.Public | MethodAttributes.HideBySig, typeof(void), new[] { typeof(int), typeof(bool) });
        defaultMethod.DefineParameter(1, ParameterAttributes.None, "levels");
        var p2 = defaultMethod.DefineParameter(2, ParameterAttributes.Optional | ParameterAttributes.HasDefault, "silent");
        p2.SetConstant(true);
        EmitHelpers.EmitReturnDefault(defaultMethod, typeof(void));

        // Generic method Resolve<TItem> now requires class + new() constraint
        var genMethod = cardType.DefineMethod("Resolve", MethodAttributes.Public | MethodAttributes.HideBySig);
        var gmParams = genMethod.DefineGenericParameters("TItem");
        gmParams[0].SetGenericParameterAttributes(
            GenericParameterAttributes.ReferenceTypeConstraint | GenericParameterAttributes.DefaultConstructorConstraint);
        genMethod.SetParameters(gmParams[0]);
        genMethod.SetReturnType(typeof(void));
        EmitHelpers.EmitReturnDefault(genMethod, typeof(void));

        // Newly added abstract method on abstract class -> BREAKING!
        cardType.DefineMethod(
            "MustImplementInV2",
            MethodAttributes.Public | MethodAttributes.Abstract | MethodAttributes.Virtual | MethodAttributes.NewSlot | MethodAttributes.HideBySig,
            typeof(int),
            Type.EmptyTypes);

        // Newly added concrete virtual method on abstract class -> NON-BREAKING!
        var nonBreakingAdd = cardType.DefineMethod(
            "OptionalHook",
            MethodAttributes.Public | MethodAttributes.Virtual | MethodAttributes.NewSlot | MethodAttributes.HideBySig,
            typeof(void),
            Type.EmptyTypes);
        EmitHelpers.EmitReturnDefault(nonBreakingAdd, typeof(void));

        cardType.CreateType();

        // Interface IPlayable adds a new abstract method -> BREAKING!
        var iface = mb.DefineType("SampleGame.Core.IPlayable", TypeAttributes.Public | TypeAttributes.Interface | TypeAttributes.Abstract);
        iface.DefineMethod("Play", MethodAttributes.Public | MethodAttributes.Abstract | MethodAttributes.Virtual | MethodAttributes.HideBySig | MethodAttributes.NewSlot, typeof(void), Type.EmptyTypes);
        iface.DefineMethod("CanPlay", MethodAttributes.Public | MethodAttributes.Abstract | MethodAttributes.Virtual | MethodAttributes.HideBySig | MethodAttributes.NewSlot, typeof(bool), Type.EmptyTypes);
        iface.CreateType();

        // Generic interface IProducer<T> loses `out` variance and gains `class` constraint -> BREAKING!
        var covIface = mb.DefineType("SampleGame.Core.IProducer`1", TypeAttributes.Public | TypeAttributes.Interface | TypeAttributes.Abstract);
        var tParam = covIface.DefineGenericParameters("T")[0];
        tParam.SetGenericParameterAttributes(GenericParameterAttributes.ReferenceTypeConstraint);
        covIface.DefineMethod("Get", MethodAttributes.Public | MethodAttributes.Abstract | MethodAttributes.Virtual | MethodAttributes.HideBySig | MethodAttributes.NewSlot, tParam, Type.EmptyTypes);
        covIface.CreateType();

        ab.Save(dllPath);
    }

    private static JsonDocument RunDiffJson(string oldDll, string newDll)
    {
        var (code, stdout, stderr) = ConsoleCapture.Run(() =>
            AssemblyDiffer.Run(new[] { oldDll, newDll, "--json" }));
        Assert.Equal(0, code);
        Assert.Equal("", stderr);
        return JsonDocument.Parse(stdout);
    }

    [Fact]
    public void Diff_SelfDiff_ReportsZeroBreakingAndZeroAdditions()
    {
        using var tmp = new TempDir("diff_self");
        string v1 = tmp.Combine("SampleGame.dll");
        BuildGameV1(v1);

        using var doc = RunDiffJson(v1, v1);
        var summary = doc.RootElement.GetProperty("summary");
        Assert.Equal(0, summary.GetProperty("breaking_count").GetInt32());
        Assert.Equal(0, summary.GetProperty("additions_count").GetInt32());
        Assert.Equal(0, summary.GetProperty("changed_types_count").GetInt32());
        Assert.Equal(0, summary.GetProperty("changed_members_count").GetInt32());
    }

    [Fact]
    public void Diff_DetectsAllBreakingChangesIncludingAbstractAddsParamRenamesDefaultsAndGenerics()
    {
        using var tmp = new TempDir("diff_v1_v2");
        string v1 = tmp.Combine("v1", "SampleGame.dll");
        string v2 = tmp.Combine("v2", "SampleGame.dll");
        BuildGameV1(v1);
        BuildGameV2(v2);

        using var doc = RunDiffJson(v1, v2);
        var root = doc.RootElement;
        var summary = root.GetProperty("summary");

        // 1. Removed type
        var removedTypes = root.GetProperty("removed_types").EnumerateArray()
            .Select(e => e.GetProperty("type").GetString()).ToList();
        Assert.Contains("SampleGame.Core.RemovedModel", removedTypes);

        // 2. Removed member
        var removedMembers = root.GetProperty("removed_members").EnumerateArray()
            .Select(e => (e.GetProperty("type").GetString(), e.GetProperty("member").GetString())).ToList();
        Assert.Contains(("SampleGame.Core.CardModel", "OldCost"), removedMembers);

        // 3. Added abstract members on interface & abstract class MUST be marked breaking; concrete virtual add is NOT breaking
        var addedMembers = root.GetProperty("added_members").EnumerateArray().ToList();
        var addedAbstractOnClass = addedMembers.Single(e => e.GetProperty("member").GetString() == "MustImplementInV2");
        Assert.True(addedAbstractOnClass.GetProperty("breaking").GetBoolean());

        var addedAbstractOnIface = addedMembers.Single(e => e.GetProperty("member").GetString() == "CanPlay");
        Assert.True(addedAbstractOnIface.GetProperty("breaking").GetBoolean());

        var addedConcreteOnClass = addedMembers.Single(e => e.GetProperty("member").GetString() == "OptionalHook");
        Assert.False(addedConcreteOnClass.GetProperty("breaking").GetBoolean());

        // 4. Changed members: narrowed visibility, signature change, param rename, default removal/change, generic constraint
        var changedMembers = root.GetProperty("changed_members").EnumerateArray().ToList();

        var narrowed = changedMembers.Single(e => e.GetProperty("member").GetString() == "ApplyEffect");
        Assert.True(narrowed.GetProperty("breaking").GetBoolean());
        Assert.Contains(narrowed.GetProperty("reasons").EnumerateArray().Select(r => r.GetString()!),
            r => r.StartsWith("visibility_narrowed", StringComparison.Ordinal));

        var sigChanged = changedMembers.Single(e => e.GetProperty("member").GetString() == "CalculateDamage");
        Assert.True(sigChanged.GetProperty("breaking").GetBoolean());
        Assert.Contains(sigChanged.GetProperty("reasons").EnumerateArray().Select(r => r.GetString()!),
            r => r == "signature_changed");

        var renamed = changedMembers.Single(e => e.GetProperty("member").GetString() == "OnPlay");
        Assert.True(renamed.GetProperty("breaking").GetBoolean());
        Assert.Contains(renamed.GetProperty("reasons").EnumerateArray().Select(r => r.GetString()!),
            r => r.Contains("parameter_renamed", StringComparison.Ordinal) && r.Contains("damage") && r.Contains("powerAmount"));

        var defChanged = changedMembers.Single(e => e.GetProperty("member").GetString() == "Upgrade");
        Assert.True(defChanged.GetProperty("breaking").GetBoolean());
        var defReasons = defChanged.GetProperty("reasons").EnumerateArray().Select(r => r.GetString()!).ToList();
        Assert.Contains(defReasons, r => r.StartsWith("parameter_default_removed", StringComparison.Ordinal));
        Assert.Contains(defReasons, r => r.StartsWith("parameter_default_changed", StringComparison.Ordinal));

        var genMethod = changedMembers.Single(e => e.GetProperty("member").GetString() == "Resolve");
        Assert.True(genMethod.GetProperty("breaking").GetBoolean());
        Assert.Contains(genMethod.GetProperty("reasons").EnumerateArray().Select(r => r.GetString()!),
            r => r.StartsWith("generic_constraint_added", StringComparison.Ordinal));

        // 5. Changed types: generic variance & constraint changes on IProducer`1
        var changedTypes = root.GetProperty("changed_types").EnumerateArray().ToList();
        var producer = changedTypes.Single(e => e.GetProperty("type").GetString() == "SampleGame.Core.IProducer`1");
        Assert.True(producer.GetProperty("breaking").GetBoolean());
        var prodReasons = producer.GetProperty("reasons").EnumerateArray().Select(r => r.GetString()!).ToList();
        Assert.Contains(prodReasons, r => r.StartsWith("generic_variance_changed", StringComparison.Ordinal));
        Assert.Contains(prodReasons, r => r.StartsWith("generic_constraint_added", StringComparison.Ordinal));

        // Breaking count must include the 2 added abstract members as well
        int expectedBreaking =
            removedTypes.Count +
            changedTypes.Count(t => t.GetProperty("breaking").GetBoolean()) +
            removedMembers.Count +
            changedMembers.Count(m => m.GetProperty("breaking").GetBoolean()) +
            addedMembers.Count(m => m.GetProperty("breaking").GetBoolean());
        Assert.Equal(expectedBreaking, summary.GetProperty("breaking_count").GetInt32());
        Assert.True(expectedBreaking >= 10);
    }
}
