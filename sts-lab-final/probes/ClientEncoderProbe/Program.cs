using System.Reflection;
using System.Runtime.CompilerServices;
using System.Text.Json;
using Sts2Headless;

GameAssemblies.Register();
Probe.Run(args);

static class Probe
{
    [MethodImpl(MethodImplOptions.NoInlining)]
    public static void Run(string[] args)
    {
        string root = Path.GetFullPath(args[0]);
        string output = Path.GetFullPath(args[1]);
        Directory.CreateDirectory(output);
        AppContext.SetData("Sts2Vocab", Path.Combine(root, "runtime/alphadefect-v0.114.0/engine/catalog/vocab.txt"));
        AppContext.SetData("Sts2NoDownsideRelics", Path.Combine(root, "runtime/alphadefect-v0.114.0/engine/catalog/no_downside_relics.txt"));
        Bootstrap.Init();
        Vocab.Load();
        Observation.FormatOverride = 29;
        Observation.RouteSummary = true;
        Observation.Privileged = false;
        var dll = Assembly.LoadFrom(Path.Combine(root, "client/StsLabMod/bin/Release/net9.0/StsLabMod.dll"));
        var capture = dll.GetType("StsLab.LiveCapture")!;
        capture.GetMethod("Configure")!.Invoke(null, new object[] { Path.Combine(root, "runtime/alphadefect-v0.114.0/engine/catalog") });
        // In the probe process the original tracker is installed by Bootstrap.
        // Install the Mod's separate public tracker too, to compare identical history.
        dll.GetType("Sts2Headless.Observation+DrawTop")!.GetMethod("Install")!.Invoke(null,
            new object[] { new HarmonyLib.Harmony("stslab.encoder-probe") });
        int combat = 0, rest = 0, selection = 0, rewardFrames = 0, mapFrames = 0, checkedFrames = 0;
        var kinds = new Dictionary<string, int>();
        var encode = capture.GetMethod("EncodeForValidation")!;
        IReadOnlyList<string> flowChecks;
        using (var fixture = RunSession.Start("IRONCLAD", 10, "STSLAB_CLIENT_FLOW_FIXTURES"))
            flowChecks = FlowChecks.Run(fixture);
        string seed = args.Length > 2 ? args[2] : "STSLAB_CLIENT_ENCODER_001";
        bool fullRun = args.Length > 3 && args[3] == "full-run";
        using var session = RunSession.Start("IRONCLAD", 10, seed);
        var selectionChecks = SelectionChecks.Run();
        string stoppedAt = "decision_limit";
        for (int i = 0; i < 800; i++)
        {
            var d = session.GetDecision();
            if (d.Kind is DecisionKind.GameOver or DecisionKind.Stuck || d.Choices.Count == 0)
            { stoppedAt = d.Kind.ToString(); break; }
            var expected = Observation.Build(session, d, true).Serialize();
            if (d.Kind is DecisionKind.Combat or DecisionKind.RestSite or DecisionKind.CardSelect or DecisionKind.Rewards or DecisionKind.CardReward or DecisionKind.Bundle or DecisionKind.Map or DecisionKind.Event or DecisionKind.Shop or DecisionKind.Minigame or DecisionKind.Treasure)
            {
                var actual = (byte[])encode.Invoke(null, new object[] { d, session.Steps, UiFlows.CombatsWon, session })!;
                // Unknown-key count is accumulated independently by the two vocabulary instances.
                Array.Clear(expected, 14 * 4, 4); Array.Clear(actual, 14 * 4, 4);
                if (!actual.SequenceEqual(expected))
                {
                    File.WriteAllBytes(Path.Combine(output, "mismatch-original.bin"), expected);
                    File.WriteAllBytes(Path.Combine(output, "mismatch-client.bin"), actual);
                    throw new Exception($"Encoder mismatch at step {i}: {d.Kind}");
                }
                File.WriteAllBytes(Path.Combine(output, $"frame-{checkedFrames:0000}-{d.Kind}.bin"), actual);
                checkedFrames++;
                kinds[d.Kind.ToString()] = kinds.GetValueOrDefault(d.Kind.ToString()) + 1;
                if (d.Kind == DecisionKind.Combat) combat++; else if (d.Kind == DecisionKind.RestSite) rest++; else if (d.Kind == DecisionKind.CardSelect) selection++;
                else if (d.Kind == DecisionKind.Map) mapFrames++;
                else if (d.Kind is DecisionKind.Rewards or DecisionKind.CardReward or DecisionKind.Bundle) rewardFrames++;
            }
            // The policy driver writes one integer per request on stdin. No heuristic teacher.
            Console.WriteLine(JsonSerializer.Serialize(new { frame = Convert.ToBase64String(expected), decision = d.Kind.ToString() }));
            string? line = Console.ReadLine();
            if (line is null) throw new Exception("Policy driver disconnected");
            int action = int.Parse(line);
            session.Choose(d, action);
            if (!fullRun && combat >= 24 && rest >= 1 && selection >= 1) break;
        }
        var result = new { passed = combat >= 24 && rest >= 1 && selection >= 1 && (!fullRun || stoppedAt == "GameOver"), combat, rest, selection, rewardFrames, mapFrames, checkedFrames, nativeCombatWins = UiFlows.CombatsWon,
            selectionChecks, flowChecks, kinds, seed, fullRun, stoppedAt,
            scope = "linked encoder parity on identical game objects, not live client capture or execution" };
        File.WriteAllText(Path.Combine(output, "encoder-audit.json"), JsonSerializer.Serialize(result, new JsonSerializerOptions { WriteIndented = true }));
        if (!result.passed) throw new Exception("Insufficient combat/rest coverage");
    }
}
