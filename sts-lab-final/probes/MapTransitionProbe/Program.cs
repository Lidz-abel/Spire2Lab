using System.Reflection;
using System.Runtime.CompilerServices;
using System.Text.Json;
using Sts2Headless;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Runs;
using MegaCrit.Sts2.Core.Rooms;

GameAssemblies.Register();
Probe.Run(args);

static class Probe
{
    static int Step;
    static StreamWriter? Events;
    static void Record(string name) => Events?.WriteLine(JsonSerializer.Serialize(new {
        step=Step, name, hp=RunSession.State.Players[0].Creature.CurrentHp,
        maxHp=RunSession.State.Players[0].Creature.MaxHp, inProgress=CombatManager.Instance.IsInProgress }));
    static void NativeLoss(MethodBase __originalMethod) => Record(__originalMethod.Name);
    static readonly BindingFlags Flags = BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic;
    static object? Describe(object? x)
    {
        if (x == null) return null;
        if (x is Task t)
        {
            var chain = typeof(RunSession).GetMethod("AwaitChain", BindingFlags.Static | BindingFlags.NonPublic)!;
            return new { type = x.GetType().Name, status = t.Status.ToString(), chain = chain.Invoke(null, new object[] {t}), error = t.Exception?.ToString() };
        }
        var tp = x.GetType();
        if (tp.IsPrimitive || tp.IsEnum || x is string || x is decimal) return x.ToString();
        return tp.FullName;
    }
    static Dictionary<string, object?> Dump(object? x)
    {
        var result = new Dictionary<string, object?>();
        if (x == null) return result;
        result["type"] = x.GetType().FullName;
        foreach (var f in x.GetType().GetFields(Flags))
            result[f.Name] = Describe(f.GetValue(x));
        foreach (var p in x.GetType().GetProperties(Flags).Where(p => p.GetIndexParameters().Length == 0))
            try { result[p.Name] = Describe(p.GetValue(x)); } catch { }
        return result;
    }
    [MethodImpl(MethodImplOptions.NoInlining)]
    public static void Run(string[] args)
    {
        string root = Path.GetFullPath(args[0]), output = Path.GetFullPath(args[1]);
        if (Directory.Exists(output)) throw new IOException("Refusing to overwrite probe evidence: " + output);
        Directory.CreateDirectory(output);
        AppContext.SetData("Sts2Vocab", Path.Combine(root, "runtime/alphadefect-v0.114.0/engine/catalog/vocab.txt"));
        AppContext.SetData("Sts2NoDownsideRelics", Path.Combine(root, "runtime/alphadefect-v0.114.0/engine/catalog/no_downside_relics.txt"));
        Bootstrap.Init(); Vocab.Load();
        using var events = new StreamWriter(Path.Combine(output,"events.jsonl")) { AutoFlush=true };
        Events=events;
        var harmony=new HarmonyLib.Harmony("stslab.map-diagnosis");
        foreach (string name in new[] {"LoseCombat","ProcessPendingLoss"})
            harmony.Patch(HarmonyLib.AccessTools.Method(typeof(CombatManager),name),
                prefix:new HarmonyLib.HarmonyMethod(typeof(Probe).GetMethod(nameof(NativeLoss),BindingFlags.NonPublic|BindingFlags.Static)));
        CombatManager.Instance.CombatWon += _ => Record("CombatWon");
        CombatManager.Instance.CombatEnded += _ => Record("CombatEnded");
        Observation.FormatOverride = 29; Observation.RouteSummary = true; Observation.Privileged = true;
        RunSession.LoopCut = true; RunSession.StallTurns = 8;
        if (args.Length > 2 && args[2] == "fixtures") { Fixtures(output); return; }
        var input = JsonDocument.Parse(File.ReadAllText(Path.Combine(root, "runs/a10-round3-control/stuck.jsonl"))).RootElement;
        var actions = input.GetProperty("actions").EnumerateArray().Select(x => x.GetInt32()).ToArray();
        using var session = RunSession.Start("IRONCLAD", 10, input.GetProperty("req").GetProperty("seed").GetString()!);
        RunSession.State.Players[0].Creature.CurrentHpChanged += (_,_) => { if(Step>=330) Record("HpChanged"); };
        using var trace = new StreamWriter(Path.Combine(output, "trace.jsonl"));
        for (int i = 0; i < 345; i++)
        {
            Step=i;
            var d = session.GetDecision();
            if (i >= 330)
            {
                var rm = RunManager.Instance; var s = RunSession.State;
                trace.WriteLine(JsonSerializer.Serialize(new { step=i, decision=d.Kind.ToString(), d.Context,
                    choices=d.Choices.Select(c=>c.Label).ToArray(), recordedOutcome=GameShim.LastRunVictory, session=Dump(session),
                    combat=Dump(CombatManager.Instance), executor=Dump(rm.ActionExecutor),
                    turnState=Dump(typeof(CombatManager).GetField("_turnState",Flags)!.GetValue(CombatManager.Instance)),
                    tracker=Dump(CombatManager.Instance.StateTracker),
                    queue=Dump(rm.ActionQueueSynchronizer), map=Dump(rm.MapSelectionSynchronizer),
                    state=Dump(s), room=Dump(s.CurrentRoom), player=Dump(s.Players[0].Creature),
                    rewards=RewardsFlow.Pending != null, terminalProceed=RewardsFlow.TerminalProceedRoom != null }));
                trace.Flush();
            }
            if (d.Kind is DecisionKind.GameOver or DecisionKind.Stuck || actions[i] >= d.Choices.Count) break;
            session.Choose(d, actions[i]);
        }
    }

    static void Fixtures(string output)
    {
        var results = new List<object>();
        foreach (var test in new[] {
            (name:"feed_lethal_thorns",card:"FEED",hp:1,fairy:false,chain:false,loss:true),
            (name:"feed_survives",card:"FEED",hp:40,fairy:false,chain:false,loss:false),
            (name:"ordinary_death",card:"STRIKE_IRONCLAD",hp:1,fairy:false,chain:false,loss:true),
            (name:"fairy_rescue",card:"FEED",hp:1,fairy:true,chain:false,loss:false),
            (name:"chain_loss_no_second_fight",card:"FEED",hp:1,fairy:false,chain:true,loss:true),
            (name:"chain_win_starts_second_fight",card:"FEED",hp:40,fairy:false,chain:true,loss:false)
        })
        {
            using var run = RunSession.StartCombat(new CombatSpec {
                Character="IRONCLAD",Ascension=10,Act=1,Encounter="SPINY_TOAD_NORMAL",
                Seed="MAP_REGRESSION_"+test.name,Hp=test.hp,MaxHp=80,
                Deck=Enumerable.Range(0,5).Select(_=>new CardSpec{Id=test.card}).ToList(),
                Potions=test.fairy ? new List<string>{"FAIRY_IN_A_BOTTLE"} : new List<string>(),
                NextEncounter=test.chain ? "SPINY_TOAD_NORMAL" : null
            });
            var d=run.GetDecision();
            if(d.Kind!=DecisionKind.Combat) throw new Exception("Fixture did not start combat: "+test.name);
            // The toad's first native turn applies five Thorns. Let it execute.
            run.Choose(d,d.Choices.FindIndex(c=>c.Label=="结束回合"));
            d=run.GetDecision();
            if(d.Kind!=DecisionKind.Combat) throw new Exception("Fixture did not reach turn two");
            foreach(var enemy in ((CombatRoom)RunSession.State.CurrentRoom!).Enemies)
                enemy.SetCurrentHpInternal(1); // Explicit diagnostic state, not a game-rule patch.
            d=run.GetDecision();
            int action=d.Choices.FindIndex(c=>c.Label.StartsWith("出 "+test.card));
            if(action<0) throw new Exception("Fixture attack missing");
            run.Choose(d,action);
            var next=run.GetDecision();
            bool pass=test.loss ? next.Kind==DecisionKind.GameOver && !run.IsVictory && run.Stage==0
                : test.chain ? next.Kind==DecisionKind.Combat && run.Stage==1
                : next.Kind==DecisionKind.GameOver && run.IsVictory;
            if(test.loss && test.card=="FEED") pass &= RunSession.State.Players[0].Creature.CurrentHp==3;
            if(test.fairy) pass &= !RunSession.State.Players[0].PotionSlots.Any(p=>p?.Id.Entry=="FAIRY_IN_A_BOTTLE");
            var result=new { test.name,pass,decision=next.Kind.ToString(),victory=run.IsVictory,
                stage=run.Stage,hp=RunSession.State.Players[0].Creature.CurrentHp,
                fairyRemaining=RunSession.State.Players[0].PotionSlots.Count(p=>p?.Id.Entry=="FAIRY_IN_A_BOTTLE") };
            results.Add(result);
            Console.WriteLine(JsonSerializer.Serialize(result));
            if(!pass) throw new Exception("Fixture failed: "+test.name);
        }
        using(var fresh=RunSession.Start("IRONCLAD",10,"MAP_REGRESSION_RESET"))
        {
            var d=fresh.GetDecision();
            bool pass=d.Kind!=DecisionKind.GameOver && d.Kind!=DecisionKind.Stuck && !fresh.IsOver;
            results.Add(new {name="new_run_clears_loss",pass});
            if(!pass) throw new Exception("Outcome leaked across sessions");
        }
        File.WriteAllText(Path.Combine(output,"fixtures.json"),JsonSerializer.Serialize(results,new JsonSerializerOptions{WriteIndented=true}));
    }
}
