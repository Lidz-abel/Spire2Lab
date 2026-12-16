using System.Collections.Concurrent;
using System.Net.Http;
using System.Text;
using System.Text.Json;
using Godot;
using HarmonyLib;
using MegaCrit.Sts2.Core.Modding;
using Sts2Headless;

namespace StsLab;

[ModInitializer("Initialize")]
public static class Entry
{
    private static BridgeController? controller;
    public static void Initialize()
    {
        try
        {
            var directory = Path.GetDirectoryName(typeof(Entry).Assembly.Location)!;
            var settings = JsonSerializer.Deserialize<Dictionary<string, string>>(File.ReadAllText(Path.Combine(directory, "bridge-config.json")))!;
            string actual = LiveCapture.Hash(File.ReadAllBytes(typeof(MegaCrit.Sts2.Core.Models.ModelDb).Assembly.Location));
            if (actual != settings["game_assembly_sha256"]) throw new InvalidOperationException("Game DLL mismatch; v0.114.0 build required");
            foreach (var file in new[] { "vocab", "aliases", "no_downside_relics" })
                if (LiveCapture.Hash(File.ReadAllBytes(Path.Combine(directory, file + ".txt"))) != settings[file + "_sha256"])
                    throw new InvalidOperationException(file + " checksum mismatch");
            LiveCapture.Configure(directory);
            // Publicly observable draw-top tracking only; do not install headless/game-rule patches.
            Observation.DrawTop.Install(new Harmony("stslab.drawtop"));
            var tree = (SceneTree)Godot.Engine.GetMainLoop();
            controller = new BridgeController(settings, tree);
            controller.Start();
        }
        catch (Exception e) { LiveCapture.Close(); GD.PrintErr($"[STS Lab] Disabled: {e}"); }
    }
}

public sealed class BridgeController
{
    private readonly Dictionary<string, string> settings;
    private readonly SceneTree tree;
    private readonly DecisionGate gate = new();
    private readonly ConcurrentQueue<Action> completed = new();
    private readonly System.Net.Http.HttpClient http = new() { Timeout = TimeSpan.FromSeconds(8) };
    private PanelContainer panel = null!;
    private Label message = null!;
    private Label recommendation = null!;
    private Button automatic = null!;
    private Button tierButton = null!;
    private string tier = "fast";
    private readonly List<int> publicActions = new();
    private string? publicSeed;
    private LiveFrame? current;
    private string? requestedState;
    private bool pending;
    private object? observedRun;
    private readonly DispatchTracker dispatch = new();
    private readonly CaptureWatchdog captureWatchdog = new();
    private readonly string sessionId = Guid.NewGuid().ToString("N");
    private string? lastCaptureStatus;
    private double elapsed;
    private DateTime retryAfter = DateTime.MinValue;

    public BridgeController(Dictionary<string, string> settings, SceneTree tree)
    { this.settings = settings; this.tree = tree; }

    public void Start()
    {
        var canvas = new CanvasLayer { Layer = 100 };
        panel = new PanelContainer { Position = new Vector2(16, 72), CustomMinimumSize = new Vector2(390, 0) };
        canvas.AddChild(panel);
        var box = new VBoxContainer(); panel.AddChild(box);
        var title = new HBoxContainer(); box.AddChild(title);
        title.AddChild(new Label { Text = "STS Lab" });
        tierButton = new Button { Text = "Fast", Disabled = true }; title.AddChild(tierButton);
        tierButton.Pressed += () =>
        {
            tier = tier switch { "fast" => "balanced", "balanced" => "deep", _ => "fast" };
            tierButton.Text = tier switch { "balanced" => "Balanced (2s)", "deep" => "Deep (5s)", _ => "Fast" };
            Pause("Thinking mode changed. Requesting fresh advice.");
            retryAfter = DateTime.MinValue;
        };
        message = new Label { Text = "Advice only. F8: show/hide; Esc: pause.", AutowrapMode = TextServer.AutowrapMode.WordSmart };
        recommendation = new Label { Text = "Waiting for a supported decision", AutowrapMode = TextServer.AutowrapMode.WordSmart };
        box.AddChild(message); box.AddChild(recommendation);
        var buttons = new HBoxContainer(); box.AddChild(buttons);
        var refresh = new Button { Text = "Refresh" }; buttons.AddChild(refresh);
        refresh.Pressed += () =>
        {
            requestedState = null;
            retryAfter = DateTime.MinValue;
            if (tierButton.Disabled) _ = CheckSearchSupport();
        };
        var step = new Button { Text = "Step" }; buttons.AddChild(step);
        step.Pressed += () => { gate.ArmStep(); requestedState = null; retryAfter = DateTime.MinValue; };
        automatic = new Button { Text = "Auto: OFF" }; buttons.AddChild(automatic);
        automatic.Pressed += () => { if (gate.Automatic) Pause("Automatic play paused"); else { gate.StartAutomatic(); requestedState = null; retryAfter = DateTime.MinValue; } };
        var pause = new Button { Text = "Pause" }; buttons.AddChild(pause);
        pause.Pressed += () => Pause("Paused by player");
        // Explicit native signals avoid relying on Godot source-generated script
        // callbacks in this plain .NET Mod assembly.
        tree.Root.CallDeferred(Node.MethodName.AddChild, canvas);
        tree.ProcessFrame += Tick;
        tree.Root.WindowInput += OnInput;
        tree.Root.TreeExiting += Close;
        _ = CheckSearchSupport();
        Log("started", new { endpoint = settings["endpoint"], protocol = "stslab-policy-v1", game_version = "v0.114.0",
            checkpoint_sha256 = settings["checkpoint_sha256"], game_assembly_sha256 = settings["game_assembly_sha256"],
            vocab_sha256 = settings["vocab_sha256"], aliases_sha256 = settings["aliases_sha256"],
            no_downside_relics_sha256 = settings["no_downside_relics_sha256"],
            mod_sha256 = LiveCapture.Hash(File.ReadAllBytes(typeof(Entry).Assembly.Location)),
            supported = new[] { "combat", "rest_site", "card_select", "rewards", "card_reward", "bundle", "map", "event", "shop", "treasure", "minigame" } });
    }

    private async Task CheckSearchSupport()
    {
        try
        {
            var body = await http.GetStringAsync(settings["endpoint"].TrimEnd('/') + "/health");
            using var doc = JsonDocument.Parse(body);
            var health = doc.RootElement;
            bool available = health.GetProperty("checkpoint_sha256").GetString() == settings["checkpoint_sha256"]
                && health.GetProperty("search_enabled").GetBoolean()
                && health.TryGetProperty("search_budgets_ms", out var budgets)
                && budgets.GetProperty("balanced").GetInt32() == 2000 && budgets.GetProperty("deep").GetInt32() == 5000;
            completed.Enqueue(() => tierButton.Disabled = !available);
        }
        catch (Exception)
        {
            // The regular policy request handles connection errors. Refresh can retry this capability check.
            completed.Enqueue(() => tierButton.Disabled = true);
        }
    }

    private void OnInput(InputEvent e)
    {
        if (e is InputEventKey { Pressed: true, Echo: false, Keycode: Key.F8 })
        { panel.Visible = !panel.Visible; tree.Root.SetInputAsHandled(); return; }
        bool pressed = e is InputEventMouseButton { Pressed: true } || e is InputEventKey { Pressed: true, Echo: false }
                       || e is InputEventJoypadButton { Pressed: true }
                       || e is InputEventJoypadMotion motion && Math.Abs(motion.AxisValue) >= 0.4f;
        if (!pressed) return;
        if (e is InputEventMouseButton mouse && panel.Visible && panel.GetGlobalRect().HasPoint(mouse.Position)) return;
        // The client can't attest the resulting candidate index for a manually played action.
        if (current is { UiOnly: false }) publicSeed = null;
        Pause("Player input: automatic play paused");
    }

    private void Tick()
    {
        if (!panel.IsInsideTree()) return;
        double delta = tree.Root.GetProcessDeltaTime();
        while (completed.TryDequeue(out var action))
        {
            try { action(); }
            catch (Exception e) { pending = false; Pause("Invalid inference response: " + e.Message); retryAfter = DateTime.UtcNow.AddSeconds(5); }
        }
        foreach (var result in dispatch.Poll(DateTimeOffset.UtcNow))
        {
            Log("settlement", new { result.Id, result.Milliseconds, error = result.Error?.ToString(), result.PreviousRun });
            if (result.Error is not null && !result.PreviousRun)
            {
                publicSeed = null;
                Pause("Execution failed: " + result.Error.Message);
            }
        }
        elapsed += delta;
        if (elapsed < 0.25) return;
        elapsed = 0;
        try
        {
            var manager = MegaCrit.Sts2.Core.Runs.RunManager.Instance;
            object? run = manager.IsInProgress ? manager.DebugOnlyGetState() : null;
            if (!ReferenceEquals(run, observedRun))
            {
                observedRun = run;
                publicActions.Clear();
                publicSeed = run is MegaCrit.Sts2.Core.Runs.RunState { AscensionLevel: 10, TotalFloor: <= 1 } fresh
                    ? fresh.Rng.StringSeed : null;
                LiveCapture.NewRun();
                dispatch.NewRun();
                gate.Observe(null);
                Pause(run is null ? "Run ended" : "New run: advice only");
            }
            current = LiveCapture.Capture(out var status);
            if (lastCaptureStatus != status)
            {
                lastCaptureStatus = status;
                Log("capture_status", new { status, decision_kind = current?.Decision.Kind.ToString(), state_id = current?.StateId });
            }
            if (captureWatchdog.Observe(gate.Automatic || gate.Armed, current is not null, DateTimeOffset.UtcNow))
                Pause("No supported decision for 30 seconds: " + status);
            gate.Observe(current?.ControlId);
            bool waiting = dispatch.WaitingForChange(current?.ContentId);
            if (dispatch.TimedOut(DateTimeOffset.UtcNow) && (gate.Automatic || gate.Armed))
                Pause("No state change after dispatch; inspect the game before resuming");
            if (current is null)
            {
                recommendation.Text = status;
                requestedState = null;
                // Transient enemy-turn/animation waits retain auto; unsupported UI does not.
                if (gate.Automatic && status != "Waiting for combat settlement" && status != "Waiting for selection settlement"
                    && status != "Waiting for reward settlement" && status != "Waiting for map settlement"
                    && status != "Waiting for event settlement" && status != "Waiting for rest settlement"
                    && status != "Waiting for shop settlement" && status != "Waiting for treasure settlement"
                    && status != "Waiting for room transition") Pause(status);
                return;
            }
            if (waiting)
            {
                recommendation.Text = "Waiting for the previous action to settle";
                return;
            }
            automatic.Text = gate.Automatic ? "Auto: ON" : "Auto: OFF";
            if (gate.Recommended is null) recommendation.Text = pending ? "Computing recommendation..." : "Waiting for recommendation";
            var actionIndex = gate.Consume(current.ControlId, current.Decision.Choices.Count);
            if (actionIndex is int index) { Execute(current, index); return; }
            if (!pending && requestedState != current.ControlId && DateTime.UtcNow >= retryAfter) Request(current);
        }
        catch (Exception e) { Pause("Adapter error: " + e.Message); retryAfter = DateTime.UtcNow.AddSeconds(5); Log("capture_error", new { error = e.ToString() }); }
    }

    private void Pause(string reason)
    {
        captureWatchdog.Reset();
        gate.Pause(); requestedState = null;
        if (message is not null) message.Text = reason;
        if (automatic is not null) automatic.Text = "Auto: OFF";
        Log("pause", new { reason });
    }

    private void Request(LiveFrame frame)
    {
        var ticket = gate.Request();
        if (frame.UiOnly)
        {
            if (frame.Decision.Choices.Count != 1) throw new InvalidOperationException("UI continuation must be unambiguous");
            gate.Accept(ticket.requestId, ticket.revision, frame.ControlId, 0, 1);
            requestedState = frame.ControlId;
            recommendation.Text = (frame.DecisionSource == "default" ? "Protocol default: " : "UI continuation: ") + frame.Decision.Choices[0].Label;
            message.Text = frame.DecisionSource == "default" ? "Default collection from training protocol; no model decision" : "Interface confirmation; no model decision";
            Log("non_policy_step", new { request_id = ticket.requestId, state_id = frame.StateId, control_id = frame.ControlId,
                frame.UiIdentity, frame.DecisionSource, decision_kind = frame.Decision.Kind.ToString(),
                frame_base64 = Convert.ToBase64String(frame.Raw), label = frame.Decision.Choices[0].Label });
            return;
        }
        var requestedTier = tier;
        var payload = new Dictionary<string, object>
        {
            ["protocol"] = "stslab-policy-v1", ["game_version"] = "v0.114.0", ["tier"] = requestedTier,
            ["request_id"] = ticket.requestId, ["state_id"] = frame.StateId,
            ["frame_base64"] = Convert.ToBase64String(frame.Raw),
            ["vocab_sha256"] = settings["vocab_sha256"], ["aliases_sha256"] = settings["aliases_sha256"],
            ["game_assembly_sha256"] = settings["game_assembly_sha256"]
        };
        if (requestedTier != "fast" && publicSeed is not null)
            payload["search_context"] = new { seed = publicSeed, actions = publicActions.ToArray() };
        pending = true; requestedState = frame.ControlId;
        Log("observation", new { request_id = ticket.requestId, state_id = frame.StateId,
            control_id = frame.ControlId, content_id = frame.ContentId, decision_kind = frame.Decision.Kind.ToString(),
            candidate_count = frame.Decision.Choices.Count, frame.DecisionSource, frame.UiIdentity,
            tier = requestedTier, frame_base64 = payload["frame_base64"] });
        _ = Task.Run(async () =>
        {
            var timer = System.Diagnostics.Stopwatch.StartNew();
            try
            {
                using var body = new StringContent(JsonSerializer.Serialize(payload), Encoding.UTF8, "application/json");
                using var response = await http.PostAsync(settings["endpoint"].TrimEnd('/') + "/recommend", body);
                var text = await response.Content.ReadAsStringAsync();
                var roundTripMs = timer.Elapsed.TotalMilliseconds;
                var httpStatus = (int)response.StatusCode;
                if (!response.IsSuccessStatusCode) throw new InvalidOperationException($"Inference HTTP {(int)response.StatusCode}: {text}");
                using var doc = JsonDocument.Parse(text);
                var value = doc.RootElement.Clone();
                completed.Enqueue(() =>
                {
                    pending = false;
                    var reply = PolicyReply.Parse(value, settings["checkpoint_sha256"], frame.Decision.Choices.Count, requestedTier);
                    Log("request_result", new { request_id = ticket.requestId, state_id = frame.StateId,
                        round_trip_ms = roundTripMs, inference_ms = reply.InferenceMs, http_status = httpStatus });
                    if (reply.StateId != frame.StateId || !gate.Accept(reply.RequestId, ticket.revision, frame.ControlId, reply.Action, frame.Decision.Choices.Count))
                    {
                        Log("stale_response", new { reply.RequestId, reply.StateId });
                        // A bad reply for the still-current request must not leave
                        // Auto armed forever with no fresh request forthcoming.
                        if (gate.Revision == ticket.revision && gate.RequestId == ticket.requestId)
                            Pause("Inference response does not match the current request");
                        return;
                    }
                    recommendation.Text = frame.Decision.Choices[reply.Action].Label;
                    message.Text = $"{reply.Mode} advice ({reply.InferenceMs:0} ms).";
                    Log("recommendation", value);
                });
            }
            catch (Exception e)
            {
                var duration = timer.Elapsed.TotalMilliseconds;
                completed.Enqueue(() => {
                    pending = false;
                    Log("request_failed", new { request_id = ticket.requestId, state_id = frame.StateId,
                        elapsed_ms = duration, error = e.ToString() });
                    Pause("Inference unavailable: " + e.Message); retryAfter = DateTime.UtcNow.AddSeconds(5);
                });
            }
        });
    }

    private void Execute(LiveFrame frame, int index)
    {
        try
        {
            // Capture, Consume and dispatch run on the same Godot frame. A
            // pending parent task does not prevent subsequent nested choices.
            var started = DateTimeOffset.UtcNow;
            Task task;
            try { task = frame.Decision.Choices[index].Run(); }
            catch (Exception e) { task = Task.FromException(e); }
            long id = dispatch.Begin(frame.ContentId, task, started);
            if (!frame.UiOnly && publicSeed is not null)
            {
                if (publicActions.Count >= 6000 || task.IsCanceled || task.IsFaulted) publicSeed = null;
                else publicActions.Add(index);
            }
            LiveCapture.Steps++;
            Log("dispatch", new { dispatch_id = id, state_id = frame.StateId,
                request_id = gate.RequestId, control_id = frame.ControlId, content_id = frame.ContentId,
                decision_kind = frame.Decision.Kind.ToString(), action = index,
                label = frame.Decision.Choices[index].Label, frame.DecisionSource, frame.UiIdentity });
        }
        catch (Exception e) { publicSeed = null; Pause("Execution failed: " + e.Message); Log("execution_error", new { error = e.ToString() }); }
    }

    private void Log(string kind, object data)
    {
        try
        {
            var path = Path.Combine(OS.GetUserDataDir(), "sts-lab-bridge.jsonl");
            File.AppendAllText(path, JsonSerializer.Serialize(new { time = DateTimeOffset.UtcNow, session_id = sessionId, kind, data }) + "\n");
        }
        catch (Exception e) { GD.PrintErr("[STS Lab] Logging failed: " + e.Message); }
    }

    private void Close()
    {
        gate.Pause(); http.Dispose(); LiveCapture.Close();
        tree.ProcessFrame -= Tick;
        tree.Root.WindowInput -= OnInput;
        tree.Root.TreeExiting -= Close;
    }
}
