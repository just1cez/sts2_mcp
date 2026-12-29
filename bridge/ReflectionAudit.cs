using System;
using System.Collections.Generic;
using System.Reflection;
using MegaCrit.Sts2.Core.Multiplayer.Game;
using MegaCrit.Sts2.Core.Nodes.Combat;
using MegaCrit.Sts2.Core.Nodes.Debug;
using MegaCrit.Sts2.Core.Nodes.Events;
using MegaCrit.Sts2.Core.Nodes.Rewards;
using MegaCrit.Sts2.Core.Nodes.Rooms;
using MegaCrit.Sts2.Core.Nodes.Screens;
using MegaCrit.Sts2.Core.Nodes.Screens.CardSelection;
using MegaCrit.Sts2.Core.Nodes.Screens.GameOverScreen;
using MegaCrit.Sts2.Core.Nodes.Screens.MainMenu;
using MegaCrit.Sts2.Core.Nodes.Screens.TreasureRoomRelic;
using MegaCrit.Sts2.Core.Runs;

namespace Sts2McpBridge;

/// <summary>
/// Runtime self-check probe verifying that every BindingFlags.NonPublic reflection member
/// used by StateReader, ActionExecutor, SnapshotManager, and DevConsoleBridge resolves cleanly
/// against the loaded sts2.dll (with expected property mutability and method parameter counts).
/// Exposed via GET /mod/diagnose as `bridge_reflection_audit`.
/// </summary>
public static class ReflectionAudit
{
    private const BindingFlags NonPublicInstance = BindingFlags.Instance | BindingFlags.NonPublic;
    private const BindingFlags AnyInstance = BindingFlags.Instance | BindingFlags.NonPublic | BindingFlags.Public;

    public static Dictionary<string, object?> Run()
    {
        var missing = new List<Dictionary<string, object?>>();
        var checkedCount = 0;

        void CheckField(string owner, Type type, string fieldName, BindingFlags flags = NonPublicInstance)
        {
            checkedCount++;
            var fi = type.GetField(fieldName, flags);
            if (fi is null)
            {
                missing.Add(new Dictionary<string, object?>
                {
                    ["owner"] = owner,
                    ["kind"] = "field",
                    ["type"] = type.FullName ?? type.Name,
                    ["member"] = fieldName,
                    ["reason"] = "Field not found"
                });
            }
        }

        void CheckProperty(string owner, Type type, string propName, bool requireSetter = false, BindingFlags flags = AnyInstance)
        {
            checkedCount++;
            var pi = type.GetProperty(propName, flags);
            if (pi is null)
            {
                missing.Add(new Dictionary<string, object?>
                {
                    ["owner"] = owner,
                    ["kind"] = "property",
                    ["type"] = type.FullName ?? type.Name,
                    ["member"] = propName,
                    ["reason"] = "Property not found"
                });
                return;
            }

            if (requireSetter && pi.GetSetMethod(nonPublic: true) is null)
            {
                missing.Add(new Dictionary<string, object?>
                {
                    ["owner"] = owner,
                    ["kind"] = "property",
                    ["type"] = type.FullName ?? type.Name,
                    ["member"] = propName,
                    ["reason"] = "Property setter not found"
                });
            }
        }

        void CheckMethod(string owner, Type type, string methodName, int expectedParamCount, BindingFlags flags = NonPublicInstance)
        {
            checkedCount++;
            var mi = type.GetMethod(methodName, flags);
            if (mi is null)
            {
                missing.Add(new Dictionary<string, object?>
                {
                    ["owner"] = owner,
                    ["kind"] = "method",
                    ["type"] = type.FullName ?? type.Name,
                    ["member"] = methodName,
                    ["expected_params"] = expectedParamCount,
                    ["reason"] = "Method not found"
                });
                return;
            }

            var actualParams = mi.GetParameters().Length;
            if (actualParams != expectedParamCount)
            {
                missing.Add(new Dictionary<string, object?>
                {
                    ["owner"] = owner,
                    ["kind"] = "method",
                    ["type"] = type.FullName ?? type.Name,
                    ["member"] = methodName,
                    ["expected_params"] = expectedParamCount,
                    ["actual_params"] = actualParams,
                    ["reason"] = $"Expected {expectedParamCount} parameter(s), found {actualParams}"
                });
            }
        }

        // --- StateReader bindings ---
        CheckField("StateReader", typeof(NCardRewardAlternativeButton), "_optionName");
        CheckField("StateReader", typeof(NPlayerHand), "_prefs");
        CheckField("StateReader", typeof(NPlayerHand), "_selectedCards");
        CheckField("StateReader", typeof(NPlayerHand), "_selectModeConfirmButton");
        CheckField("StateReader", typeof(NPlayerHand), "_currentSelectionFilter");
        CheckField("StateReader", typeof(NGameOverScreen), "_history");
        CheckField("StateReader", typeof(NCardGridSelectionScreen), "_grid");
        CheckField("StateReader", typeof(NCardRewardSelectionScreen), "_extraOptions");
        CheckField("StateReader", typeof(NCardRewardSelectionScreen), "_rewardAlternativesContainer");
        CheckField("StateReader", typeof(NCardRewardSelectionScreen), "_cardRow");
        CheckField("StateReader", typeof(NChooseACardSelectionScreen), "_canSkip");
        CheckField("StateReader", typeof(NChooseACardSelectionScreen), "_skipButton");
        CheckField("StateReader", typeof(NTreasureRoom), "_chestButton");
        CheckField("StateReader", typeof(NTreasureRoom), "_hasChestBeenOpened");
        CheckField("StateReader", typeof(NTreasureRoom), "_isRelicCollectionOpen");
        CheckField("StateReader", typeof(NTreasureRoom), "_relicCollection");
        CheckField("StateReader", typeof(NTreasureRoomRelicCollection), "_holdersInUse");
        CheckField("StateReader", typeof(ActChangeSynchronizer), "_readyPlayers");

        // All 5 concrete NCardGridSelectionScreen subclasses' _prefs & _selectedCards
        Type[] gridSubclasses =
        [
            typeof(NSimpleCardSelectScreen),
            typeof(NDeckCardSelectScreen),
            typeof(NDeckUpgradeSelectScreen),
            typeof(NDeckTransformSelectScreen),
            typeof(NDeckEnchantSelectScreen)
        ];
        foreach (var screenType in gridSubclasses)
        {
            CheckField("StateReader", screenType, "_prefs");
            CheckField("StateReader", screenType, "_selectedCards");
        }

        // --- ActionExecutor bindings ---
        CheckProperty("ActionExecutor", typeof(NEventOptionButton), "Index", requireSetter: false, AnyInstance);
        CheckMethod("ActionExecutor", typeof(NPlayerHand), "CancelHandSelectionIfNecessary", expectedParamCount: 0, AnyInstance);
        CheckField("ActionExecutor", typeof(ActChangeSynchronizer), "_lastTransitioningActIndex");
        CheckField("ActionExecutor", typeof(NMainMenu), "_continueButton");
        CheckField("ActionExecutor", typeof(NChooseACardSelectionScreen), "_openedTicks");
        CheckField("ActionExecutor", typeof(NTreasureRoomRelicCollection), "_openedTicks");

        // Concrete NCardGridSelectionScreen confirm/preview/cancel button fields used by ActionExecutor
        CheckField("ActionExecutor", typeof(NSimpleCardSelectScreen), "_confirmButton");
        CheckField("ActionExecutor", typeof(NDeckCardSelectScreen), "_confirmButton");
        CheckField("ActionExecutor", typeof(NDeckCardSelectScreen), "_previewConfirmButton");
        CheckField("ActionExecutor", typeof(NDeckCardSelectScreen), "_previewCancelButton");
        CheckField("ActionExecutor", typeof(NDeckUpgradeSelectScreen), "_singlePreviewConfirmButton");
        CheckField("ActionExecutor", typeof(NDeckUpgradeSelectScreen), "_multiPreviewConfirmButton");
        CheckField("ActionExecutor", typeof(NDeckUpgradeSelectScreen), "_singlePreviewCancelButton");
        CheckField("ActionExecutor", typeof(NDeckUpgradeSelectScreen), "_multiPreviewCancelButton");
        CheckField("ActionExecutor", typeof(NDeckTransformSelectScreen), "_confirmButton");
        CheckField("ActionExecutor", typeof(NDeckTransformSelectScreen), "_previewConfirmButton");
        CheckField("ActionExecutor", typeof(NDeckTransformSelectScreen), "_previewCancelButton");
        CheckField("ActionExecutor", typeof(NDeckEnchantSelectScreen), "_confirmButton");
        CheckField("ActionExecutor", typeof(NDeckEnchantSelectScreen), "_singlePreviewConfirmButton");
        CheckField("ActionExecutor", typeof(NDeckEnchantSelectScreen), "_multiPreviewConfirmButton");
        CheckField("ActionExecutor", typeof(NDeckEnchantSelectScreen), "_singlePreviewCancelButton");
        CheckField("ActionExecutor", typeof(NDeckEnchantSelectScreen), "_multiPreviewCancelButton");

        // --- SnapshotManager bindings ---
        CheckProperty("SnapshotManager", typeof(RunManager), "State", requireSetter: true, AnyInstance);
        CheckMethod("SnapshotManager", typeof(RunManager), "InitializeShared", expectedParamCount: 8, NonPublicInstance);
        CheckMethod("SnapshotManager", typeof(RunManager), "InitializeRunLobby", expectedParamCount: 3, NonPublicInstance);
        CheckMethod("SnapshotManager", typeof(RunManager), "InitializeSavedRun", expectedParamCount: 1, NonPublicInstance);

        // --- DevConsoleBridge bindings ---
        CheckField("DevConsoleBridge", typeof(NDevConsole), "_devConsole", AnyInstance);

        return new Dictionary<string, object?>
        {
            ["ok"] = missing.Count == 0,
            ["checked_count"] = checkedCount,
            ["missing"] = missing
        };
    }
}
