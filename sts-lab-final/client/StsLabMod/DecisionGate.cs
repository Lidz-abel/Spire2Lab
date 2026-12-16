namespace StsLab;

// No Godot dependency: tested separately with stale/duplicate responses and input interruption.
public sealed class DecisionGate
{
    public long Revision { get; private set; }
    public string? StateId { get; private set; }
    public bool Automatic { get; private set; }
    public bool Armed { get; private set; }
    public int? Recommended { get; private set; }
    public long RequestId { get; private set; }
    private bool consumed;
    private bool accepted;

    public void Observe(string? stateId)
    {
        if (stateId == StateId) return;
        StateId = stateId;
        Revision++;
        Recommended = null;
        consumed = false;
        Armed = false;
    }

    public (long requestId, long revision, string stateId) Request()
    {
        if (StateId is null || consumed) throw new InvalidOperationException("No fresh decision");
        accepted = false;
        Recommended = null;
        return (++RequestId, Revision, StateId);
    }

    public bool Accept(long requestId, long revision, string stateId, int action, int count)
    {
        if (requestId != RequestId || revision != Revision || stateId != StateId || consumed || accepted || action < 0 || action >= count)
            return false;
        accepted = true;
        Recommended = action;
        return true;
    }

    public void ArmStep() => Armed = true;
    public void StartAutomatic() => Automatic = true;
    public void Pause()
    {
        Automatic = false;
        Armed = false;
        Recommended = null;
        Revision++; // Invalidate requests issued before the interruption, even if the state looks identical.
    }

    public int? Consume(string currentId, int legalCount)
    {
        if ((!Armed && !Automatic) || consumed || currentId != StateId || Recommended is not int i || i >= legalCount)
            return null;
        consumed = true; // Mark BEFORE dispatch: a duplicate cannot repeat an action even if dispatch throws.
        Armed = false;
        Recommended = null;
        return i;
    }
}
