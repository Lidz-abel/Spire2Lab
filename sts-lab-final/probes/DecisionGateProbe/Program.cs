using StsLab;
using System.Text.Json;

var checks = new List<string>();
void Check(bool ok, string name) { if (!ok) throw new Exception(name); checks.Add(name); }
var g = new DecisionGate();
g.Observe("A");
var a = g.Request();
Check(g.Accept(a.requestId, a.revision, "A", 1, 3), "valid advice accepted");
Check(!g.Accept(a.requestId, a.revision, "A", 2, 3), "duplicate response cannot replace accepted advice");
Check(g.Consume("A", 3) is null, "advice alone never executes");
g.ArmStep();
Check(g.Consume("A", 3) == 1, "explicit single step executes");
Check(g.Consume("A", 3) is null, "duplicate execution rejected");
Check(!g.Accept(a.requestId, a.revision, "A", 1, 3), "duplicate response after dispatch rejected");
g.Observe("B"); var b = g.Request();
g.Observe("C");
Check(!g.Accept(b.requestId, b.revision, "B", 0, 3), "state change invalidates pending reply");
var c = g.Request();
g.StartAutomatic(); g.Pause();
Check(!g.Automatic, "manual input/disconnect pauses auto");
Check(!g.Accept(c.requestId, c.revision, "C", 0, 3), "pause invalidates reply without state change");
var d = g.Request(); var e = g.Request();
Check(!g.Accept(d.requestId, d.revision, "C", 0, 3), "out-of-order reply rejected");
Check(!g.Accept(e.requestId, e.revision, "C", -1, 3), "negative action rejected");
Check(!g.Accept(e.requestId, e.revision, "C", 3, 3), "out-of-range action rejected");
Check(g.Accept(e.requestId, e.revision, "C", 2, 3), "fresh advice after reconnect accepted");
Check(g.Consume("C", 3) is null, "reconnect does not resume auto");
g.StartAutomatic();
Check(g.Consume("different", 3) is null, "dispatch rechecks state identity");
Check(g.Consume("C", 2) is null, "dispatch rechecks legal action count");
Check(g.Consume("C", 3) == 2, "manual auto resume permits fresh action");
g.Observe(null);
Check(g.Recommended is null, "unsupported/transient state clears recommendation");
g.Observe("D");
g.ArmStep();
g.Observe("E");
var e2 = g.Request();
Check(!g.Armed, "single-step authorization does not transfer to another state");
g.Pause();
g.StartAutomatic();
Check(!g.Accept(e2.requestId, e2.revision, "E", 0, 1), "resume cannot revive a pre-pause response");
var e3 = g.Request();
Check(g.Accept(e3.requestId, e3.revision, "E", 0, 1), "resumed state accepts a newly issued response");
g.Observe(null); g.Pause(); g.Observe("E");
Check(!g.Accept(e3.requestId, e3.revision, "E", 0, 1), "identical observation in new run rejects old ticket");

var tracker = new DispatchTracker();
var now = DateTimeOffset.UtcNow;
var parent = new TaskCompletionSource();
tracker.Begin("combat", parent.Task, now);
Check(tracker.WaitingForChange("combat"), "unchanged game content blocks repeated dispatch");
Check(tracker.WaitingForChange(null), "animation alone does not clear dispatch guard");
Check(!tracker.TimedOut(now.AddSeconds(9)), "settlement below deadline may wait");
Check(tracker.TimedOut(now.AddSeconds(10)), "unchanged dispatch reaches timeout");
Check(!tracker.WaitingForChange("nested-selection"), "pending parent permits fresh nested choice");
Check(!parent.Task.IsCompleted, "nested choice does not require parent completion");
tracker.Begin("nested-selection", Task.CompletedTask, now.AddSeconds(11));
Check(tracker.Poll(now.AddSeconds(12)).Single().Error is null, "nested action settles independently");
parent.SetResult();
Check(tracker.Poll(now.AddSeconds(13)).Single().Error is null, "parent completion observed after child");
Check(!tracker.Poll(now.AddSeconds(14)).Any(), "completion reported exactly once");
var old = new TaskCompletionSource();
tracker.Begin("old", old.Task, now);
tracker.NewRun();
Check(!tracker.WaitingForChange("old"), "new run clears old settlement guard");
old.SetException(new InvalidOperationException("old action failed"));
var failure = tracker.Poll(now.AddSeconds(1)).Single();
Check(failure.PreviousRun && failure.Error?.Message == "old action failed", "old-run task failure observed but isolated");
tracker.Begin("failed", Task.FromException(new Exception("native failure")), now);
Check(tracker.Poll(now).Single().Error?.Message == "native failure", "native task failure exposed to pause control");
var payload = new Dictionary<string, object> { ["checkpoint_sha256"] = "frozen", ["tier"] = "fast",
    ["search_enabled"] = false, ["request_id"] = 2L, ["state_id"] = new string('a', 64), ["action"] = 0, ["inference_ms"] = 12.5 };
Check(PolicyReply.Parse(JsonSerializer.SerializeToElement(payload), "frozen", 1).Action == 0, "valid service reply parsed");
var searched = new Dictionary<string, object>(payload) {
    ["tier"] = "balanced", ["requested_tier"] = "balanced", ["search_enabled"] = true,
    ["policy_action"] = 1, ["search"] = new { reason = "searched", simulations = 8, action = 0, changed = true }
};
Check(PolicyReply.Parse(JsonSerializer.SerializeToElement(searched), "frozen", 2, "balanced").Action == 0,
    "searched action can differ from direct policy");
var fallback = new Dictionary<string, object>(payload) {
    ["requested_tier"] = "deep", ["policy_action"] = 0,
    ["search"] = new { reason = "timeout", simulations = 0, action = 0, changed = false }
};
Check(PolicyReply.Parse(JsonSerializer.SerializeToElement(fallback), "frozen", 2, "deep").Mode.Contains("timeout"),
    "valid direct fallback discloses the timeout");
foreach (var bad in new[] { searched, new Dictionary<string, object>(fallback) { ["policy_action"] = 1 },
                            new Dictionary<string, object>(fallback) { ["search_enabled"] = true } })
{
    bool rejected = false;
    try { PolicyReply.Parse(JsonSerializer.SerializeToElement(bad), "frozen", 2, "deep"); }
    catch (InvalidOperationException) { rejected = true; }
    Check(rejected, "stale tier or contradictory search response rejected");
}
foreach (var (key, value) in new (string, object)[] { ("checkpoint_sha256", "other"), ("tier", "deep"),
    ("search_enabled", true), ("request_id", -1), ("state_id", "bad"), ("action", 1), ("action", -1), ("inference_ms", -0.1) })
{
    var bad = new Dictionary<string, object>(payload) { [key] = value };
    bool rejected = false;
    try { PolicyReply.Parse(JsonSerializer.SerializeToElement(bad), "frozen", 1); }
    catch (InvalidOperationException) { rejected = true; }
    Check(rejected, $"invalid response rejected: {key}={value}");
}
var history = new ChoiceHistory<object>();
var room = new object(); var nextRoom = new object(); var choice = new object();
var pendingChoice = new TaskCompletionSource<bool>();
history.Poll(room); history.Track(room, choice, pendingChoice.Task);
Check(history.IsPending && history.Failed.Count == 0, "native pending choice blocks another purchase/rest choice");
pendingChoice.SetResult(false); history.Poll(room);
Check(!history.IsPending && history.Failed.Contains(choice), "canceled native choice suppresses retry in current room");
history.Track(room, new object(), Task.FromResult(true)); history.Poll(room);
Check(history.Failed.Count == 0 && history.HasSucceeded, "successful native choice restores previously failed alternatives");
history.Track(room, choice, Task.FromResult(false)); history.Poll(room); history.Poll(nextRoom);
Check(history.Failed.Count == 0 && !history.HasSucceeded, "new room resets failed choices and success metadata");
var oldChoice = new TaskCompletionSource<bool>(); history.Track(room, choice, oldChoice.Task);
Check(!history.IsPending, "previous-room pending choice cannot block new room");
oldChoice.SetException(new Exception("old room")); history.Poll(nextRoom);
Check(!history.IsPending && history.Failed.Count == 0, "previous-room failure is observed and isolated");
history.Track(nextRoom, choice, Task.FromException<bool>(new Exception("current room")));
bool currentFailed = false;
try { history.Poll(nextRoom); } catch (InvalidOperationException ex) { currentFailed = ex.InnerException?.Message == "current room"; }
Check(currentFailed, "current-room task failure reaches controller");
history.Track(nextRoom, choice, Task.FromCanceled<bool>(new CancellationToken(true)));
bool canceled = false;
try { history.Poll(nextRoom); } catch (TaskCanceledException) { canceled = true; }
Check(canceled, "current-room canceled task reaches controller");
var watchdog = new CaptureWatchdog();
Check(!watchdog.Observe(true, false, now), "automatic capture wait starts before any dispatch");
Check(!watchdog.Observe(true, false, now.AddSeconds(29)), "short native transition can settle");
Check(watchdog.Observe(true, false, now.AddSeconds(30)), "continuous missing decision reaches bounded timeout");
Check(!watchdog.Observe(true, true, now.AddSeconds(31)), "fresh nested or room decision resets capture wait");
Check(!watchdog.Observe(true, false, now.AddSeconds(60)), "new wait has independent deadline");
watchdog.Observe(false, false, now.AddSeconds(61));
Check(!watchdog.Observe(true, false, now.AddSeconds(120)), "pause and explicit resume reset capture deadline");
watchdog.Reset();
Check(!watchdog.Observe(true, false, now.AddSeconds(180)), "new run resets capture deadline");
Console.WriteLine(JsonSerializer.Serialize(new { passed = true, count = checks.Count, checks }));
