using System;
using System.Collections.Generic;
using System.Linq;
using System.Reflection;
using System.Reflection.Emit;
using System.Text.Json;
using Xunit;

namespace Sts2Inspector.Tests;

[Collection("ConsoleCapture")]
public sealed class ApiCheckerTests
{
    private static string BuildFakeHarmony(string dllPath)
    {
        var ab = new PersistedAssemblyBuilder(new AssemblyName("0Harmony"), typeof(object).Assembly);
        var mb = ab.DefineDynamicModule("0Harmony");

        // HarmonyLib.MethodType enum
        var mtEnum = mb.DefineEnum("HarmonyLib.MethodType", TypeAttributes.Public, typeof(int));
        mtEnum.DefineLiteral("Normal", 0);
        mtEnum.DefineLiteral("Getter", 1);
        mtEnum.DefineLiteral("Setter", 2);
        mtEnum.DefineLiteral("Constructor", 3);
        mtEnum.DefineLiteral("StaticConstructor", 4);
        var mtType = mtEnum.CreateType()!;

        // HarmonyLib.HarmonyPatchAttribute
        var attrUsageCtor = typeof(AttributeUsageAttribute).GetConstructor(new[] { typeof(AttributeTargets) })!;
        var allowMultipleProp = typeof(AttributeUsageAttribute).GetProperty("AllowMultiple")!;
        var attrBuilder = new CustomAttributeBuilder(
            attrUsageCtor,
            new object[] { AttributeTargets.Class | AttributeTargets.Method },
            new[] { allowMultipleProp },
            new object[] { true });

        var hp = mb.DefineType("HarmonyLib.HarmonyPatch", TypeAttributes.Public | TypeAttributes.Class, typeof(Attribute));
        hp.SetCustomAttribute(attrBuilder);

        var attrBaseCtor = typeof(Attribute).GetConstructor(BindingFlags.Instance | BindingFlags.NonPublic, null, Type.EmptyTypes, null)!;
        void AddCtor(Type[] paramTypes, string[] paramNames)
        {
            var ctor = hp.DefineConstructor(MethodAttributes.Public | MethodAttributes.HideBySig | MethodAttributes.SpecialName | MethodAttributes.RTSpecialName, CallingConventions.Standard, paramTypes);
            for (int i = 0; i < paramNames.Length; i++)
                ctor.DefineParameter(i + 1, ParameterAttributes.None, paramNames[i]);
            var il = ctor.GetILGenerator();
            il.Emit(OpCodes.Ldarg_0);
            il.Emit(OpCodes.Call, attrBaseCtor);
            il.Emit(OpCodes.Ret);
        }

        AddCtor(new[] { typeof(Type), typeof(string) }, new[] { "declaringType", "methodName" });
        AddCtor(new[] { typeof(Type), typeof(string), typeof(Type[]) }, new[] { "declaringType", "methodName", "argumentTypes" });
        AddCtor(new[] { typeof(string) }, new[] { "methodName" });
        AddCtor(new[] { typeof(string), mtType }, new[] { "methodName", "methodType" });
        AddCtor(new[] { typeof(string), typeof(string), mtType }, new[] { "typeName", "methodName", "methodType" });

        hp.CreateType();
        ab.Save(dllPath);
        return dllPath;
    }

    private static string BuildGameV1(string dllPath)
    {
        var ab = new PersistedAssemblyBuilder(new AssemblyName("FakeSts2"), typeof(object).Assembly);
        var mb = ab.DefineDynamicModule("FakeSts2");

        // Interface
        var iHook = mb.DefineType("MegaCrit.Sts2.Core.Models.IHookListener", TypeAttributes.Public | TypeAttributes.Interface | TypeAttributes.Abstract);
        iHook.DefineMethod("OnTrigger", MethodAttributes.Public | MethodAttributes.Abstract | MethodAttributes.Virtual | MethodAttributes.NewSlot | MethodAttributes.HideBySig, typeof(void), Type.EmptyTypes);
        iHook.CreateType();

        // Vanishing type (removed in v2)
        var oldHelper = mb.DefineType("MegaCrit.Sts2.Core.Models.OldHelper", TypeAttributes.Public | TypeAttributes.Class);
        EmitHelpers.EmitDefaultCtor(oldHelper);
        var oldPing = oldHelper.DefineMethod("Ping", MethodAttributes.Public | MethodAttributes.Static | MethodAttributes.HideBySig, typeof(void), Type.EmptyTypes);
        EmitHelpers.EmitReturnDefault(oldPing, typeof(void));
        oldHelper.CreateType();

        // Base abstract CardModel
        var card = mb.DefineType("MegaCrit.Sts2.Core.Models.CardModel", TypeAttributes.Public | TypeAttributes.Abstract | TypeAttributes.Class);
        EmitHelpers.EmitDefaultCtor(card);

        // Public field (becomes internal in v2)
        card.DefineField("BaseCost", typeof(int), FieldAttributes.Public);
        // Public field (stays public in v2)
        card.DefineField("Rarity", typeof(int), FieldAttributes.Public);

        // Public method (becomes internal in v2)
        var internalInV2 = card.DefineMethod("SecretHelper", MethodAttributes.Public | MethodAttributes.HideBySig, typeof(int), Type.EmptyTypes);
        EmitHelpers.EmitReturnDefault(internalInV2, typeof(int));

        // Public method (stays public, single overload in v1, overloaded in v2!)
        var damage = card.DefineMethod("ApplyDamage", MethodAttributes.Public | MethodAttributes.HideBySig, typeof(void), new[] { typeof(int) });
        EmitHelpers.EmitReturnDefault(damage, typeof(void));

        // Protected virtual method (signature changes in v2!)
        var onPlay = card.DefineMethod("OnPlay", MethodAttributes.Family | MethodAttributes.Virtual | MethodAttributes.NewSlot | MethodAttributes.HideBySig, typeof(void), new[] { typeof(int) });
        EmitHelpers.EmitReturnDefault(onPlay, typeof(void));

        // Protected virtual method (stays stable in v2)
        var onDraw = card.DefineMethod("OnDraw", MethodAttributes.Family | MethodAttributes.Virtual | MethodAttributes.NewSlot | MethodAttributes.HideBySig, typeof(void), Type.EmptyTypes);
        EmitHelpers.EmitReturnDefault(onDraw, typeof(void));

        // Abstract method implemented by mod
        card.DefineMethod("GetTitle", MethodAttributes.Public | MethodAttributes.Abstract | MethodAttributes.Virtual | MethodAttributes.NewSlot | MethodAttributes.HideBySig, typeof(string), Type.EmptyTypes);

        card.CreateType();
        ab.Save(dllPath);
        return dllPath;
    }

    private static string BuildGameV2(string dllPath)
    {
        var ab = new PersistedAssemblyBuilder(new AssemblyName("FakeSts2"), typeof(object).Assembly);
        var mb = ab.DefineDynamicModule("FakeSts2");

        // Interface gains a new abstract member OnReset() -> concrete mod class fails to implement it!
        var iHook = mb.DefineType("MegaCrit.Sts2.Core.Models.IHookListener", TypeAttributes.Public | TypeAttributes.Interface | TypeAttributes.Abstract);
        iHook.DefineMethod("OnTrigger", MethodAttributes.Public | MethodAttributes.Abstract | MethodAttributes.Virtual | MethodAttributes.NewSlot | MethodAttributes.HideBySig, typeof(void), Type.EmptyTypes);
        iHook.DefineMethod("OnReset", MethodAttributes.Public | MethodAttributes.Abstract | MethodAttributes.Virtual | MethodAttributes.NewSlot | MethodAttributes.HideBySig, typeof(void), Type.EmptyTypes);
        iHook.CreateType();

        // OldHelper removed in v2!

        var card = mb.DefineType("MegaCrit.Sts2.Core.Models.CardModel", TypeAttributes.Public | TypeAttributes.Abstract | TypeAttributes.Class);
        EmitHelpers.EmitDefaultCtor(card);
        // Add a second constructor so [HarmonyPatch("MegaCrit.Sts2.Core.Models.CardModel", MethodType.Constructor)] becomes ambiguous!
        var ctor2 = card.DefineConstructor(MethodAttributes.Public | MethodAttributes.HideBySig | MethodAttributes.SpecialName | MethodAttributes.RTSpecialName, CallingConventions.Standard, new[] { typeof(int) });
        var ctorIl = ctor2.GetILGenerator();
        ctorIl.Emit(OpCodes.Ldarg_0);
        ctorIl.Emit(OpCodes.Call, typeof(object).GetConstructor(Type.EmptyTypes)!);
        ctorIl.Emit(OpCodes.Ret);

        // BaseCost narrowed to internal (Assembly) -> field_inaccessible!
        card.DefineField("BaseCost", typeof(int), FieldAttributes.Assembly);
        card.DefineField("Rarity", typeof(int), FieldAttributes.Public);

        // SecretHelper narrowed to internal -> method_inaccessible!
        var internalInV2 = card.DefineMethod("SecretHelper", MethodAttributes.Assembly | MethodAttributes.HideBySig, typeof(int), Type.EmptyTypes);
        EmitHelpers.EmitReturnDefault(internalInV2, typeof(int));

        // ApplyDamage now has TWO overloads -> HarmonyPatch without ArgumentTypes becomes ambiguous!
        var dmg1 = card.DefineMethod("ApplyDamage", MethodAttributes.Public | MethodAttributes.HideBySig, typeof(void), new[] { typeof(int) });
        EmitHelpers.EmitReturnDefault(dmg1, typeof(void));
        var dmg2 = card.DefineMethod("ApplyDamage", MethodAttributes.Public | MethodAttributes.HideBySig, typeof(void), new[] { typeof(int), typeof(bool) });
        EmitHelpers.EmitReturnDefault(dmg2, typeof(void));

        // OnPlay signature drifted: int -> string -> broken virtual override!
        var onPlay = card.DefineMethod("OnPlay", MethodAttributes.Family | MethodAttributes.Virtual | MethodAttributes.NewSlot | MethodAttributes.HideBySig, typeof(void), new[] { typeof(string) });
        EmitHelpers.EmitReturnDefault(onPlay, typeof(void));

        // OnDraw remains compatible
        var onDraw = card.DefineMethod("OnDraw", MethodAttributes.Family | MethodAttributes.Virtual | MethodAttributes.NewSlot | MethodAttributes.HideBySig, typeof(void), Type.EmptyTypes);
        EmitHelpers.EmitReturnDefault(onDraw, typeof(void));

        // Existing abstract + NEW abstract member GetCategory() -> unimplemented_abstract_member!
        card.DefineMethod("GetTitle", MethodAttributes.Public | MethodAttributes.Abstract | MethodAttributes.Virtual | MethodAttributes.NewSlot | MethodAttributes.HideBySig, typeof(string), Type.EmptyTypes);
        card.DefineMethod("GetCategory", MethodAttributes.Public | MethodAttributes.Abstract | MethodAttributes.Virtual | MethodAttributes.NewSlot | MethodAttributes.HideBySig, typeof(int), Type.EmptyTypes);

        card.CreateType();
        ab.Save(dllPath);
        return dllPath;
    }

    private static string BuildSampleMod(string modPath, string gameV1Path, string harmonyPath, bool includeBrokenStringPatch)
    {
        var alc = new TestAssemblyLoadContext();
        try
        {
            var gameAsm = alc.LoadAssemblyFile(gameV1Path);
            var harmonyAsm = alc.LoadAssemblyFile(harmonyPath);

            var cardType = gameAsm.GetType("MegaCrit.Sts2.Core.Models.CardModel")!;
            var oldHelperType = gameAsm.GetType("MegaCrit.Sts2.Core.Models.OldHelper")!;
            var iHookType = gameAsm.GetType("MegaCrit.Sts2.Core.Models.IHookListener")!;
            var hpAttrType = harmonyAsm.GetType("HarmonyLib.HarmonyPatch")!;
            var mtEnumType = harmonyAsm.GetType("HarmonyLib.MethodType")!;

            var hpTypeMethodCtor = hpAttrType.GetConstructor(new[] { typeof(Type), typeof(string) })!;
            var hpTypeMethodArgsCtor = hpAttrType.GetConstructor(new[] { typeof(Type), typeof(string), typeof(Type[]) })!;
            var hpStr1Ctor = hpAttrType.GetConstructor(new[] { typeof(string) })!;
            var hpStrMtCtor = hpAttrType.GetConstructor(new[] { typeof(string), mtEnumType })!;
            var hpStrStrMtCtor = hpAttrType.GetConstructor(new[] { typeof(string), typeof(string), mtEnumType })!;

            var ab = new PersistedAssemblyBuilder(new AssemblyName("SampleMod"), typeof(object).Assembly);
            var mb = ab.DefineDynamicModule("SampleMod");

            // 1. Concrete subclass of CardModel implementing IHookListener
            var myCard = mb.DefineType("SampleMod.IceBoltCard", TypeAttributes.Public | TypeAttributes.Class, cardType, new[] { iHookType });
            EmitHelpers.EmitDefaultCtor(myCard, cardType.GetConstructor(Type.EmptyTypes)!);

            // Override OnPlay(int) (Virtual, NO NewSlot -> ReuseSlot!)
            var ovOnPlay = myCard.DefineMethod("OnPlay", MethodAttributes.Family | MethodAttributes.Virtual | MethodAttributes.HideBySig, typeof(void), new[] { typeof(int) });
            var ilPlay = ovOnPlay.GetILGenerator();
            // Access BaseCost field & SecretHelper method & OldHelper.Ping()
            ilPlay.Emit(OpCodes.Ldarg_0);
            ilPlay.Emit(OpCodes.Ldfld, cardType.GetField("BaseCost")!);
            ilPlay.Emit(OpCodes.Pop);
            ilPlay.Emit(OpCodes.Ldarg_0);
            ilPlay.Emit(OpCodes.Call, cardType.GetMethod("SecretHelper")!);
            ilPlay.Emit(OpCodes.Pop);
            ilPlay.Emit(OpCodes.Call, oldHelperType.GetMethod("Ping")!);
            ilPlay.Emit(OpCodes.Ret);

            // Override OnDraw() (healthy in both v1 and v2)
            var ovOnDraw = myCard.DefineMethod("OnDraw", MethodAttributes.Family | MethodAttributes.Virtual | MethodAttributes.HideBySig, typeof(void), Type.EmptyTypes);
            EmitHelpers.EmitReturnDefault(ovOnDraw, typeof(void));

            // Implement abstract GetTitle()
            var ovTitle = myCard.DefineMethod("GetTitle", MethodAttributes.Public | MethodAttributes.Virtual | MethodAttributes.HideBySig, typeof(string), Type.EmptyTypes);
            EmitHelpers.EmitReturnDefault(ovTitle, typeof(string));

            // Implement IHookListener.OnTrigger()
            var implTrigger = myCard.DefineMethod("OnTrigger", MethodAttributes.Public | MethodAttributes.Virtual | MethodAttributes.NewSlot | MethodAttributes.Final | MethodAttributes.HideBySig, typeof(void), Type.EmptyTypes);
            EmitHelpers.EmitReturnDefault(implTrigger, typeof(void));

            myCard.CreateType();

            // 2. Harmony patch targeting ApplyDamage WITHOUT ArgumentTypes (healthy in v1, AMBIGUOUS in v2!)
            var patchAmb = mb.DefineType("SampleMod.ApplyDamagePatch", TypeAttributes.Public | TypeAttributes.Class);
            patchAmb.SetCustomAttribute(new CustomAttributeBuilder(hpTypeMethodCtor, new object[] { cardType, "ApplyDamage" }));
            var ambPrefix = patchAmb.DefineMethod("Prefix", MethodAttributes.Public | MethodAttributes.Static | MethodAttributes.HideBySig, typeof(void), Type.EmptyTypes);
            EmitHelpers.EmitReturnDefault(ambPrefix, typeof(void));
            patchAmb.CreateType();

            // 3. Harmony patch targeting ApplyDamage WITH explicit ArgumentTypes (healthy in BOTH v1 and v2!)
            var patchDisamb = mb.DefineType("SampleMod.ApplyDamageExactPatch", TypeAttributes.Public | TypeAttributes.Class);
            patchDisamb.SetCustomAttribute(new CustomAttributeBuilder(hpTypeMethodArgsCtor, new object[] { cardType, "ApplyDamage", new[] { typeof(int) } }));
            var disPrefix = patchDisamb.DefineMethod("Prefix", MethodAttributes.Public | MethodAttributes.Static | MethodAttributes.HideBySig, typeof(void), Type.EmptyTypes);
            EmitHelpers.EmitReturnDefault(disPrefix, typeof(void));
            patchDisamb.CreateType();

            // 4. 1-arg string-typed [HarmonyPatch("MegaCrit.Sts2.Core.Models.CardModel")] on class + [HarmonyPatch("OnDraw")] on method
            var patchStr1 = mb.DefineType("SampleMod.StringTypeOneArgPatch", TypeAttributes.Public | TypeAttributes.Class);
            patchStr1.SetCustomAttribute(new CustomAttributeBuilder(hpStr1Ctor, new object[] { "MegaCrit.Sts2.Core.Models.CardModel" }));
            var str1Method = patchStr1.DefineMethod("Prefix", MethodAttributes.Public | MethodAttributes.Static | MethodAttributes.HideBySig, typeof(void), Type.EmptyTypes);
            str1Method.SetCustomAttribute(new CustomAttributeBuilder(hpStr1Ctor, new object[] { "OnDraw" }));
            EmitHelpers.EmitReturnDefault(str1Method, typeof(void));
            patchStr1.CreateType();

            // 5. String-typed [HarmonyPatch("MegaCrit.Sts2.Core.Models.CardModel", MethodType.Constructor)] (healthy in v1, AMBIGUOUS in v2!)
            var patchStrCtor = mb.DefineType("SampleMod.StringCtorPatch", TypeAttributes.Public | TypeAttributes.Class);
            patchStrCtor.SetCustomAttribute(new CustomAttributeBuilder(hpStrMtCtor, new object[] { "MegaCrit.Sts2.Core.Models.CardModel", Enum.ToObject(mtEnumType, 3) }));
            var ctorPrefix = patchStrCtor.DefineMethod("Prefix", MethodAttributes.Public | MethodAttributes.Static | MethodAttributes.HideBySig, typeof(void), Type.EmptyTypes);
            EmitHelpers.EmitReturnDefault(ctorPrefix, typeof(void));
            patchStrCtor.CreateType();

            if (includeBrokenStringPatch)
            {
                // 6. String-typed HarmonyPatch pointing to a non-existent method on CardModel
                var patchBrokenStr = mb.DefineType("SampleMod.BrokenStringPatch", TypeAttributes.Public | TypeAttributes.Class);
                patchBrokenStr.SetCustomAttribute(new CustomAttributeBuilder(
                    hpStrStrMtCtor,
                    new object[] { "MegaCrit.Sts2.Core.Models.CardModel", "DoesNotExist", Enum.ToObject(mtEnumType, 0) }));
                var bPrefix = patchBrokenStr.DefineMethod("Prefix", MethodAttributes.Public | MethodAttributes.Static | MethodAttributes.HideBySig, typeof(void), Type.EmptyTypes);
                EmitHelpers.EmitReturnDefault(bPrefix, typeof(void));
                patchBrokenStr.CreateType();

                // 7. 1-arg string-typed HarmonyPatch pointing to a missing MegaCrit.Sts2 type
                var patchMissingType = mb.DefineType("SampleMod.MissingStringTypePatch", TypeAttributes.Public | TypeAttributes.Class);
                patchMissingType.SetCustomAttribute(new CustomAttributeBuilder(hpStr1Ctor, new object[] { "MegaCrit.Sts2.Core.Models.VanishedType" }));
                var mtPrefix = patchMissingType.DefineMethod("Prefix", MethodAttributes.Public | MethodAttributes.Static | MethodAttributes.HideBySig, typeof(void), Type.EmptyTypes);
                EmitHelpers.EmitReturnDefault(mtPrefix, typeof(void));
                patchMissingType.CreateType();
            }

            ab.Save(modPath);
            return modPath;
        }
        finally
        {
            alc.Unload();
        }
    }

    private static JsonDocument RunApiCheckJson(string modDll, string gameDll)
    {
        var (code, stdout, stderr) = ConsoleCapture.Run(() => ApiChecker.Run(modDll, gameDll));
        Assert.Equal(0, code);
        Assert.Equal("", stderr);
        return JsonDocument.Parse(stdout);
    }

    [Fact]
    public void ApiCheck_HealthyModAgainstGameV1_PassesCleanly()
    {
        using var tmp = new TempDir("apicheck_healthy");
        // Place 0Harmony.dll alongside FakeSts2.dll, matching real STS2 data_sts2_windows_x86_64 layout
        string harmony = BuildFakeHarmony(tmp.Combine("v1", "0Harmony.dll"));
        string gameV1 = BuildGameV1(tmp.Combine("v1", "FakeSts2.dll"));
        string modDll = BuildSampleMod(tmp.Combine("mod", "SampleMod.dll"), gameV1, harmony, includeBrokenStringPatch: false);

        using var doc = RunApiCheckJson(modDll, gameV1);
        var root = doc.RootElement;

        Assert.True(root.GetProperty("compatible").GetBoolean(), root.GetRawText());
        Assert.Empty(root.GetProperty("missing_types").EnumerateArray());
        Assert.Empty(root.GetProperty("missing_members").EnumerateArray());
        Assert.Empty(root.GetProperty("broken_overrides").EnumerateArray());
        Assert.Empty(root.GetProperty("broken_harmony_patches").EnumerateArray());
        Assert.True(root.GetProperty("checked_refs_count").GetInt32() > 0);
        Assert.True(root.GetProperty("checked_overrides_count").GetInt32() >= 4);
        Assert.Equal(4, root.GetProperty("checked_harmony_patches_count").GetInt32());
    }

    [Fact]
    public void ApiCheck_DriftedModAgainstGameV2_CatchesMissingTypesInaccessibleMembersOverrideDriftAndHarmonyErrors()
    {
        using var tmp = new TempDir("apicheck_drift");
        string harmonyV1 = BuildFakeHarmony(tmp.Combine("v1", "0Harmony.dll"));
        _ = BuildFakeHarmony(tmp.Combine("v2", "0Harmony.dll"));
        string gameV1 = BuildGameV1(tmp.Combine("v1", "FakeSts2.dll"));
        string gameV2 = BuildGameV2(tmp.Combine("v2", "FakeSts2.dll"));
        string modDll = BuildSampleMod(tmp.Combine("mod", "SampleMod.dll"), gameV1, harmonyV1, includeBrokenStringPatch: true);

        using var doc = RunApiCheckJson(modDll, gameV2);
        var root = doc.RootElement;

        Assert.False(root.GetProperty("compatible").GetBoolean());

        // 1. Missing TypeRef (OldHelper removed)
        var missingTypes = root.GetProperty("missing_types").EnumerateArray()
            .Select(e => e.GetProperty("type").GetString()).ToList();
        Assert.Contains("MegaCrit.Sts2.Core.Models.OldHelper", missingTypes);

        // 2. Inaccessible MemberRefs (BaseCost field & SecretHelper method became internal)
        var missingMembers = root.GetProperty("missing_members").EnumerateArray()
            .Select(e => (
                Member: e.GetProperty("member").GetString(),
                Kind: e.GetProperty("kind").GetString(),
                Reason: e.GetProperty("reason").GetString()))
            .ToList();
        Assert.Contains(("BaseCost", "field", "field_inaccessible"), missingMembers);
        Assert.Contains(("SecretHelper", "method", "method_inaccessible"), missingMembers);

        // 3. Broken virtual override + unimplemented abstract base member + unimplemented interface member
        var brokenOverrides = root.GetProperty("broken_overrides").EnumerateArray()
            .Select(e => (
                ModType: e.GetProperty("mod_type").GetString(),
                Member: e.GetProperty("member").GetString(),
                Reason: e.GetProperty("reason").GetString()))
            .ToList();
        Assert.Contains(("SampleMod.IceBoltCard", "OnPlay", "override_signature_mismatch"), brokenOverrides);
        Assert.Contains(("SampleMod.IceBoltCard", "GetCategory", "unimplemented_abstract_member"), brokenOverrides);
        Assert.Contains(("SampleMod.IceBoltCard", "OnReset", "unimplemented_interface_member"), brokenOverrides);

        // 4. Broken & ambiguous Harmony patches (including string-typed 1-arg & MethodType constructors)
        var brokenHarmony = root.GetProperty("broken_harmony_patches").EnumerateArray()
            .Select(e => (
                PatchClass: e.GetProperty("patch_class").GetString(),
                TargetType: e.GetProperty("target_type").GetString(),
                TargetMethod: e.GetProperty("target_method").ValueKind == JsonValueKind.Null ? null : e.GetProperty("target_method").GetString(),
                Reason: e.GetProperty("reason").GetString()))
            .ToList();

        // Ambiguous overload without ArgumentTypes (ApplyDamage now has 2 overloads)
        Assert.Contains(("SampleMod.ApplyDamagePatch", "MegaCrit.Sts2.Core.Models.CardModel", "ApplyDamage", "ambiguous_target_overload"), brokenHarmony);
        // Exact ArgumentTypes overload patch MUST NOT be reported as broken
        Assert.DoesNotContain(brokenHarmony, b => b.PatchClass == "SampleMod.ApplyDamageExactPatch");
        // String-typed 1-arg + method-level OnDraw patch MUST NOT be reported as broken
        Assert.DoesNotContain(brokenHarmony, b => b.PatchClass == "SampleMod.StringTypeOneArgPatch");
        // String-typed MethodType.Constructor patch is now ambiguous (2 ctors in v2)
        Assert.Contains(("SampleMod.StringCtorPatch", "MegaCrit.Sts2.Core.Models.CardModel", ".ctor", "ambiguous_target_overload"), brokenHarmony);
        // String-typed 3-arg missing method caught
        Assert.Contains(("SampleMod.BrokenStringPatch", "MegaCrit.Sts2.Core.Models.CardModel", "DoesNotExist", "target_method_not_found"), brokenHarmony);
        // String-typed 1-arg missing MegaCrit.Sts2 type caught
        Assert.Contains(("SampleMod.MissingStringTypePatch", "MegaCrit.Sts2.Core.Models.VanishedType", null, "target_type_not_found"), brokenHarmony);
    }

    [Fact]
    public void ApiCheck_WorksWhenGameDllHasRenamedFilename()
    {
        using var tmp = new TempDir("apicheck_renamed");
        string harmony = BuildFakeHarmony(tmp.Combine("v1", "0Harmony.dll"));
        string gameV1 = BuildGameV1(tmp.Combine("v1", "FakeSts2.dll"));
        string renamedV2 = BuildGameV2(tmp.Combine("v2_custom", "FakeSts2_snapshot_backup.dll"));
        _ = BuildFakeHarmony(tmp.Combine("v2_custom", "0Harmony.dll"));
        string modDll = BuildSampleMod(tmp.Combine("mod", "SampleMod.dll"), gameV1, harmony, includeBrokenStringPatch: false);

        using var doc = RunApiCheckJson(modDll, renamedV2);
        var root = doc.RootElement;
        Assert.False(root.GetProperty("compatible").GetBoolean());
        var brokenOverrides = root.GetProperty("broken_overrides").EnumerateArray()
            .Select(e => (e.GetProperty("member").GetString(), e.GetProperty("reason").GetString()))
            .ToList();
        Assert.Contains(("OnPlay", "override_signature_mismatch"), brokenOverrides);
        Assert.Contains(("GetCategory", "unimplemented_abstract_member"), brokenOverrides);
        Assert.Contains(("OnReset", "unimplemented_interface_member"), brokenOverrides);
    }
}
