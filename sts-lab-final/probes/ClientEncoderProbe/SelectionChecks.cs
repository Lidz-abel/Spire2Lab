extern alias client;
using C = client::StsLab;
using M = client::Sts2Headless;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Nodes.Screens.CardSelection;
using System.Reflection;

internal static class SelectionChecks
{
    public static IReadOnlyList<string> Run()
    {
        var checks = new List<string>();
        void Check(bool ok, string name) { if (!ok) throw new Exception(name); checks.Add(name); }
        var cards = PileType.Deck.GetPile(Sts2Headless.RunSession.State.Players[0]).Cards.Take(3).ToList();
        CardModel? clicked = null;
        int confirms = 0, cancels = 0;
        var optional = new M.PendingCardChoice(cards, 0, 2, true, new M.SelectInfo("card_selection", "TO_REMOVE", "FromDeckGeneric", null));
        var d = C.LiveSelection.Build(optional, Array.Empty<int>(), c => clicked = c, () => confirms++, () => cancels++);
        Check(d.Choices.Count == 5, "optional selection exposes cards, confirm and cancel");
        d.Choices[1].Run().GetAwaiter().GetResult();
        Check(ReferenceEquals(clicked, cards[1]), "choice dispatch retains exact card identity");
        d.Choices[3].Run().GetAwaiter().GetResult();
        d.Choices[4].Run().GetAwaiter().GetResult();
        Check(confirms == 1 && cancels == 1, "confirm/cancel dispatch correct callbacks");
        d = C.LiveSelection.Build(optional, new[] { 1 }, _ => { }, () => { }, () => { });
        Check(d.Selected == 1 && d.Choices.Count == 3 && d.Choices.All(c => c.Kind != M.ActionKind.Leave), "selected cards excluded and cancellation disabled after partial selection");
        Check(d.Choices.All(c => !ReferenceEquals(c.A, cards[1])), "no duplicate card selection");
        var mandatory = new M.PendingCardChoice(cards, 2, 2, false);
        d = C.LiveSelection.Build(mandatory, new[] { 0 }, _ => { }, () => { }, () => { });
        Check(d.Choices.All(c => c.Kind == M.ActionKind.SelectCard), "minimum selection enforced");
        d = C.LiveSelection.Build(mandatory, new[] { 0, 1 }, _ => { }, () => { }, () => { });
        Check(d.Choices.Count == 1 && d.Choices[0].Kind == M.ActionKind.ConfirmSelection, "maximum selection requires confirmation only");
        var upgrade = new M.PendingCardChoice(cards, 0, 1, true, new M.SelectInfo("card_selection", "TO_UPGRADE", "FromDeckForUpgrade", null));
        d = C.LiveSelection.Build(upgrade, Array.Empty<int>(), _ => { }, () => { }, () => { });
        Check(d.Choices.Count == cards.Count && d.Choices.All(c => c.Kind == M.ActionKind.SelectCard && c.B is CardModel), "upgrade previews and trained no-cancel restriction preserved");
        Check(upgrade.Min == 0 && upgrade.Cancelable, "candidate restriction does not rewrite observed native prefs");
        d = C.LiveSelection.Build(optional, Array.Empty<int>(), _ => { }, null, null);
        Check(d.Choices.Count == cards.Count, "disabled UI confirmation/cancel not exposed");

        foreach (var t in new[] { typeof(NDeckCardSelectScreen), typeof(NDeckUpgradeSelectScreen), typeof(NDeckEnchantSelectScreen),
                     typeof(NDeckTransformSelectScreen), typeof(NCombatPileCardSelectScreen), typeof(NSimpleCardSelectScreen) })
        {
            Check(t.GetField("_prefs", BindingFlags.NonPublic | BindingFlags.Instance)?.FieldType == typeof(MegaCrit.Sts2.Core.CardSelection.CardSelectorPrefs), t.Name + " prefs contract");
            Check(t.GetField("_selectedCards", BindingFlags.NonPublic | BindingFlags.Instance)?.FieldType == typeof(HashSet<CardModel>), t.Name + " selected-card contract");
            Check(t.GetMethod("OnCardClicked", BindingFlags.NonPublic | BindingFlags.Instance, new[] { typeof(CardModel) }) is not null, t.Name + " native click callback contract");
        }
        var field = typeof(NCardGridSelectionScreen).GetField("_cards", BindingFlags.NonPublic | BindingFlags.Instance)!;
        Check(field.FieldType == typeof(IReadOnlyList<CardModel>), "grid exposes full model list independent of viewport virtualization");
        return checks;
    }
}
