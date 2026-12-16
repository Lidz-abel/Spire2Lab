// Study example based on sts2-sim README's RunDriver example (MIT).
// This is an interface probe, not an RL environment or a trained policy.
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using Sts2Sim.Core.Combat;
using Sts2Sim.Core.Content;
using Sts2Sim.Core.Entities.Players;
using Sts2Sim.Core.Map;
using Sts2Sim.Core.Models;
using Sts2Sim.Core.Models.Characters;
using Sts2Sim.Core.Rl;
using Sts2Sim.Core.Runs;

var output = Console.Out;
Console.SetOut(Console.Error); // Keep library diagnostics out of the result stream.
try
{
    string seed = args.ElementAtOrDefault(0) ?? "STSLABSTUDY1";
    string policy = args.ElementAtOrDefault(1) ?? "end-turn";
    if (policy is not ("end-turn" or "first-legal"))
        throw new ArgumentException("Policy must be end-turn or first-legal.");
    ModelDb.Init(ContentRegistry.AllTypes);
    var run = new RunState(seed, ActDefinition.GetRandomList(seed), ascensionLevel: 0);
    run.AddPlayer(Player.CreateForNewRun(ModelDb.Character<Ironclad>(), run));
    var decisions = new ProbeDecisions(run, policy);
    RunDriver.Result result = await new RunDriver(run, decisions).RunAsync(maxFloors: 60);
    string trace = JsonSerializer.Serialize(decisions.Trace);
    output.WriteLine(JsonSerializer.Serialize(new
    {
        seed, policy, character = "IRONCLAD", ascension = 0,
        outcome = result.Outcome.ToString(), result.Won, result.Survived,
        result.Truncated, result.FloorsVisited, result.ActsCleared, result.FinalPlayerHp,
        result.MapExhaustedWithReachableChildren,
        map_decisions = decisions.Maps, combat_decisions = decisions.Combats,
        observed_trace_sha256 = Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(trace))),
        trace = decisions.Trace,
        scope = "Map/combat callbacks only; other choices use upstream defaults; no PPO or game parity claim."
    }));
    return 0;
}
catch (Exception error)
{
    output.WriteLine(JsonSerializer.Serialize(new { error = error.ToString() }));
    return 2;
}

sealed class ProbeDecisions(RunState run, string policy) : IRunDecisionSource
{
    public int Maps { get; private set; }
    public int Combats { get; private set; }
    public List<object> Trace { get; } = [];

    private int Pick(ObservationSnapshot observation, bool combat)
    {
        if (Maps + Combats > 5000)
            throw new InvalidOperationException("Probe decision limit exceeded; this is not a game loss.");
        int action = combat && policy == "end-turn"
            ? ActionSpaceLayout.EndTurnIndex
            : Enumerable.Range(0, observation.LegalActionMask.Count)
                .First(index => observation.LegalActionMask[index]);
        if (!observation.LegalActionMask[action])
            throw new InvalidOperationException("Chosen action is not legal.");
        Trace.Add(new { observation, action });
        return action;
    }

    public Task<MapPoint> ChooseMapPointAsync(IReadOnlyList<MapPoint> options)
    {
        Maps++;
        int action = Pick(ObservationEncoder.EncodeMapDecision(run, options), combat: false);
        return Task.FromResult(ActionDecoder.DecodeMapChoice(action, options));
    }

    public Task<CombatDecision> ChooseCombatActionAsync(CombatState state)
    {
        Combats++;
        int action = Pick(ObservationEncoder.EncodeCombatDecision(run, state), combat: true);
        return Task.FromResult(ActionDecoder.DecodeCombatChoice(action, state));
    }
}
