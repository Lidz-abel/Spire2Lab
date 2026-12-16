using System.Text.Json;

namespace StsLab;

public sealed record PolicyReply(long RequestId, string StateId, int Action, double InferenceMs, string Mode)
{
    public static PolicyReply Parse(JsonElement value, string checkpoint, int legalCount, string requestedTier = "fast")
    {
        if (value.GetProperty("checkpoint_sha256").GetString() != checkpoint)
            throw new InvalidOperationException("Checkpoint mismatch");
        string? tier = value.GetProperty("tier").GetString();
        bool searched = value.GetProperty("search_enabled").GetBoolean();
        long request = value.GetProperty("request_id").GetInt64();
        string state = value.GetProperty("state_id").GetString() ?? "";
        int action = value.GetProperty("action").GetInt32();
        double ms = value.GetProperty("inference_ms").GetDouble();
        if (request < 0 || state.Length != 64 || !state.All(Uri.IsHexDigit) || action < 0 || action >= legalCount
            || !double.IsFinite(ms) || ms < 0)
            throw new InvalidOperationException("Malformed recommendation");
        if (requestedTier == "fast")
        {
            if (tier != "fast" || searched) throw new InvalidOperationException("Unexpected inference mode");
            return new(request, state, action, ms, "Fast");
        }
        if (requestedTier is not ("balanced" or "deep")
            || value.GetProperty("requested_tier").GetString() != requestedTier
            || tier != (searched ? requestedTier : "fast"))
            throw new InvalidOperationException("Unexpected search mode");
        var search = value.GetProperty("search");
        string? reason = search.GetProperty("reason").GetString();
        int policy = value.GetProperty("policy_action").GetInt32();
        if (string.IsNullOrEmpty(reason) || searched != (reason == "searched")
            || policy < 0 || policy >= legalCount || (!searched && action != policy)
            || search.GetProperty("action").GetInt32() != action
            || search.GetProperty("changed").GetBoolean() != (action != policy)
            || (searched && search.GetProperty("simulations").GetInt32() <= 0))
            throw new InvalidOperationException("Inconsistent search result");
        return new(request, state, action, ms, searched ? requestedTier : $"Fast ({reason})");
    }
}
