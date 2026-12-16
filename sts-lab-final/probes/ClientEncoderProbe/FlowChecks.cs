extern alias client;
using C = client::StsLab;
using M = client::Sts2Headless;
using Sts2Headless;
using System.Reflection;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Entities.Merchant;
using MegaCrit.Sts2.Core.Entities.RestSite;
using MegaCrit.Sts2.Core.Entities.CardRewardAlternatives;
using MegaCrit.Sts2.Core.Rewards;
using MegaCrit.Sts2.Core.Runs;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Nodes.Rooms;
using MegaCrit.Sts2.Core.Nodes.Screens;
using MegaCrit.Sts2.Core.Nodes.Screens.Shops;
using MegaCrit.Sts2.Core.Nodes.Screens.TreasureRoomRelic;
using MegaCrit.Sts2.Core.Events.Custom.CrystalSphereEvent;

internal static class FlowChecks
{
    public static IReadOnlyList<string> Run(RunSession session)
    {
        var checks = new List<string>();
        void Check(bool ok, string name) { if (!ok) throw new Exception(name); checks.Add(name); }
        const BindingFlags priv = BindingFlags.NonPublic | BindingFlags.Instance;
        const BindingFlags stat = BindingFlags.NonPublic | BindingFlags.Static;
        void Parity(Decision expected, M.Decision actual, string name)
        {
            Check(actual.Choices.Count == expected.Choices.Count, name + " candidate count");
            for (int i = 0; i < expected.Choices.Count; i++)
            {
                var a = actual.Choices[i]; var e = expected.Choices[i];
                if ((int)a.Kind != (int)e.Kind || !ReferenceEquals(a.A, e.A) || !ReferenceEquals(a.B, e.B)
                    || a.Key != e.Key || a.F0 != e.F0 || a.F1 != e.F1 || a.F2 != e.F2)
                    throw new Exception(name + " candidate mismatch at " + i);
                actual.Choices[i] = a with { Label = e.Label };
            }
            var original = Observation.Build(session, expected, true).Serialize();
            var encoded = M.Observation.Build(new M.RunSession { Steps = session.Steps }, actual, true).Serialize();
            Array.Clear(original, 14 * 4, 4); Array.Clear(encoded, 14 * 4, 4);
            Check(original.SequenceEqual(encoded), name + " public encoder parity");
        }
        var player = RunSession.State.Players[0];
        var cards = PileType.Deck.GetPile(player).Cards.Take(4).ToList();
        IReadOnlyList<IReadOnlyList<CardModel>> bundles = new[] { cards.Take(2).ToList(), cards.Skip(2).ToList() };
        int pickedBundle = -1;
        var bundle = C.LiveRewards.BuildBundles(bundles, i => pickedBundle = i);
        var upstreamBundle = (Decision)typeof(RunSession).GetMethod("BundleDecision", stat)!.Invoke(null, new object[] { new PendingBundle(bundles) })!;
        Parity(upstreamBundle, bundle, "two complete card bundles");
        bundle.Choices[1].Run().GetAwaiter().GetResult();
        Check(pickedBundle == 1 && bundle.Shown.Count == cards.Count, "bundle dispatch preserves index and exposes all cards");
        var rewards = cards.Select(c => new CardCreationResult(c)).ToList();
        var alternatives = new[] { new CardRewardAlternative("SKIP", default(MegaCrit.Sts2.Core.Entities.Rewards.PostAlternateCardRewardAction)),
            new CardRewardAlternative("SINGING_BOWL", default(MegaCrit.Sts2.Core.Entities.Rewards.PostAlternateCardRewardAction)) };
        int alternative = -1; CardModel? pickedCard = null;
        var cardReward = C.LiveRewards.BuildCards(rewards, alternatives, c => pickedCard = c, i => alternative = i);
        Parity((Decision)typeof(RunSession).GetMethod("CardRewardDecision", stat)!.Invoke(null, new object[] { new PendingCardReward(rewards, alternatives) })!, cardReward,
            "card rewards with multiple alternatives");
        cardReward.Choices[2].Run().GetAwaiter().GetResult(); cardReward.Choices[cards.Count + 1].Run().GetAwaiter().GetResult();
        Check(ReferenceEquals(pickedCard, cards[2]) && alternative == 1, "reward alternatives dispatch by option order after card offers");

        var relics = new RelicModel[] { ModelDb.Relic<MegaCrit.Sts2.Core.Models.Relics.BurningBlood>(), ModelDb.Relic<MegaCrit.Sts2.Core.Models.Relics.Anchor>() };
        RelicModel? pickedRelic = null; int skipped = 0;
        var treasure = C.LiveTreasure.Build(relics, r => pickedRelic = r, () => skipped++, outsidePotions: false);
        Check(treasure.Choices.Count == 3 && treasure.Choices[2].Kind == M.ActionKind.SkipRelic, "relic selection preserves all offers and optional skip");
        treasure.Choices[1].Run().GetAwaiter().GetResult(); treasure.Choices[2].Run().GetAwaiter().GetResult();
        Check(ReferenceEquals(pickedRelic, relics[1]) && skipped == 1, "relic choice and skip dispatch independently");
        Check(C.LiveTreasure.Build(relics, _ => { }, null, false).Choices.Count == 2, "disabled skip is not an executable relic candidate");

        var sphere = new CrystalSphereMinigame(player, new MegaCrit.Sts2.Core.Random.Rng(100UL), 4);
        var originalSphere = typeof(FakeScreens).GetProperty("CrystalSphere")!;
        originalSphere.SetValue(null, sphere); M.FakeScreens.CrystalSphere = sphere;
        try
        {
            (int x, int y, int tool)? cell = null;
            var minigame = C.LiveEvents.BuildSphere(sphere, (x, y, tool) => { cell = (x, y, tool); return Task.CompletedTask; });
            var upstreamSphere = (Decision)typeof(RunSession).GetMethod("CrystalSphereDecision", stat)!.Invoke(null, new object[] { sphere })!;
            Parity(upstreamSphere, minigame, "crystal sphere tools and coordinates");
            minigame.Choices[1].Run().GetAwaiter().GetResult();
            var firstHidden = sphere.cells.Cast<CrystalSphereCell>().First(c => c.IsHidden);
            Check(cell == (firstHidden.X, firstHidden.Y, 1), "large divination dispatch retains coordinates and tool");
            Check(minigame.Choices.Count == 2 * sphere.cells.Cast<CrystalSphereCell>().Count(c => c.IsHidden), "revealed sphere cells cannot be selected again");
        }
        finally { originalSphere.SetValue(null, null); M.FakeScreens.CrystalSphere = null; }

        var inventory = MerchantInventory.CreateForNormalMerchant(player);
        inventory.Setup();
        var upstreamFailed = (HashSet<object>)typeof(RunSession).GetField("_failed", priv)!.GetValue(session)!;
        var failed = new HashSet<MerchantEntry>();
        Decision Stock()
        {
            var d = new Decision(DecisionKind.Shop);
            typeof(RunSession).GetMethod("AddShopEntries", priv)!.Invoke(session, new object[] { d, inventory });
            d.Add(ActionKind.Leave, "Leave", () => { });
            typeof(RunSession).GetMethod("AddPotionActions", stat)!.Invoke(null, new object[] { d });
            return d;
        }
        var stock = C.LiveShop.Build(inventory, failed, _ => Task.CompletedTask, () => { });
        Parity(Stock(), stock, "shop stocked affordable and locked entries");
        var affordable = inventory.AllEntries.First(e => e.IsStocked && e.EnoughGold);
        failed.Add(affordable); upstreamFailed.Add(affordable);
        stock = C.LiveShop.Build(inventory, failed, _ => Task.CompletedTask, () => { });
        Parity(Stock(), stock, "shop canceled purchase mask");
        Check(!stock.Choices.Any(c => ReferenceEquals(c.A, C.LiveShop.EntryObject(affordable))), "failed purchase is not immediately offered again");
        upstreamFailed.Clear();
        failed.Clear();
        while (player.HasOpenPotionSlots)
            player.AddPotionInternal(ModelDb.Potion<MegaCrit.Sts2.Core.Models.Potions.FirePotion>().ToMutable(), silent: true);
        player.Gold = 1000;
        stock = C.LiveShop.Build(inventory, failed, _ => Task.CompletedTask, () => { });
        Check(!stock.Choices.Any(c => c.Kind == M.ActionKind.Buy && c.A is PotionModel), "full potion slots suppress potion purchases");
        Check(stock.Choices.Count(c => c.Kind == M.ActionKind.DiscardPotion) == player.PotionSlots.Count, "affordable stocked potions expose every occupied discard slot");
        Check(stock.Shown.Count == inventory.PotionEntries.Count(e => e.IsStocked), "unavailable stocked potions remain publicly visible");
        var rewardSet = new RewardsSet(player, RunManager.Instance.RewardsSetSynchronizer);
        var offeredPotion = new PotionReward(ModelDb.Potion<MegaCrit.Sts2.Core.Models.Potions.FirePotion>().ToMutable(), player);
        var offeredGold = new GoldReward(12, player);
        rewardSet.Rewards.Add(offeredPotion); rewardSet.Rewards.Add(offeredGold);
        var pendingRewards = new M.PendingRewards(rewardSet, new HashSet<Reward>());
        Reward? taken = null;
        var rewardDecision = C.LiveRewards.BuildRewards(pendingRewards, r => () => taken = r, () => { });
        Check(!rewardDecision.Choices.Any(c => ReferenceEquals(c.A, offeredPotion)) && rewardDecision.Shown.Any(s => ReferenceEquals(s.Item1, offeredPotion)),
            "full-slot potion reward is visible without an impossible claim action");
        rewardDecision.Choices.Single(c => ReferenceEquals(c.A, offeredGold)).Run().GetAwaiter().GetResult();
        Check(ReferenceEquals(taken, offeredGold), "reward claim retains native reward identity");
        var attempted = new M.PendingRewards(rewardSet, new HashSet<Reward> { offeredGold });
        Check(!attempted.Available.Contains(offeredGold), "skipped native reward omitted from available claims");

        var restOptions = new RestSiteOption[] { new HealRestSiteOption(player), new SmithRestSiteOption(player) };
        var failedRest = new HashSet<RestSiteOption> { restOptions[1] };
        RestSiteOption? restPicked = null; int restLeft = 0;
        var rest = C.LiveRest.Build(restOptions, failedRest, o => restPicked = o, () => restLeft++);
        Check(rest.Choices.All(c => !ReferenceEquals(c.A, restOptions[1])) && rest.Choices.Any(c => c.Kind == M.ActionKind.Leave),
            "repeat rest permits leaving while suppressing failed option");
        rest.Choices.Single(c => c.Kind == M.ActionKind.RestOption).Run().GetAwaiter().GetResult();
        rest.Choices.Single(c => c.Kind == M.ActionKind.Leave).Run().GetAwaiter().GetResult();
        Check(ReferenceEquals(restPicked, restOptions[0]) && restLeft == 1, "repeat rest dispatch separates option from departure");
        Check(C.LiveRest.Build(restOptions, new HashSet<RestSiteOption>(), _ => { }, null).Choices.All(c => c.Kind != M.ActionKind.Leave),
            "initial rest does not offer departure without native permission");

        Check(typeof(NMerchantSlot).GetMethod("get_IsInitialized", priv)?.ReturnType == typeof(bool), "merchant protected initialization getter contract");
        Check(typeof(NMerchantSlot).GetMethod("OnSelected", priv)?.ReturnType == typeof(Task), "merchant native purchase callback task contract");
        Check(typeof(NChooseARelicSelection).GetField("_relics", priv)?.FieldType == typeof(IReadOnlyList<RelicModel>), "relic overlay full model list contract");
        Check(typeof(NChooseARelicSelection).GetField("_screenComplete", priv)?.FieldType == typeof(bool), "relic overlay completion guard contract");
        Check(typeof(NTreasureRoom).GetField("_isRelicCollectionOpen", priv)?.FieldType == typeof(bool), "treasure reveal gate contract");
        Check(typeof(NTreasureRoomRelicCollection).GetField("_openedTicks", priv)?.FieldType == typeof(ulong), "treasure native click delay contract");
        Check(typeof(NTreasureRoomRelicCollection).GetMethod("PickRelic", priv, new[] { typeof(NTreasureRoomRelicHolder) }) is not null, "treasure native holder dispatch contract");
        Check(typeof(NCombatRoom).GetProperty("ProceedButton") is not null, "post-combat native continuation contract");
        return checks;
    }
}
