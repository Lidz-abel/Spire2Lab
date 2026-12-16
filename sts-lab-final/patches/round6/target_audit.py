"""Read-only statistics on the exact selected production PPO value targets."""
import numpy as np


def summarize_targets(targets, use, modes, macro, low, high):
    targets=np.asarray(targets);use=np.asarray(use);modes=np.asarray(modes);macro=np.asarray(macro)
    if targets.ndim!=1 or modes.shape!=targets.shape or macro.shape!=targets.shape:
        raise ValueError('Misaligned target metadata')
    if use.ndim!=1 or use.dtype.kind not in 'iu' or len(np.unique(use))!=len(use):
        raise ValueError('Selected indices must be unique integers')
    if len(use) and (use.min()<0 or use.max()>=len(targets)):
        raise ValueError('Selected indices outside target array')
    if not np.isfinite([low,high]).all() or low>=high:
        raise ValueError('Invalid categorical support')
    y=targets[use];run=modes[use]==1;mac=macro[use].astype(bool)
    masks={'all':np.ones(len(y),bool),'run':run,'practice':~run,'macro':mac,'combat':~mac,
           'run_macro':run&mac,'run_combat':run&~mac,'practice_macro':~run&mac,'practice_combat':~run&~mac}
    groups={}
    for name,mask in masks.items():
        values=y[mask];finite=np.isfinite(values);f=values[finite].astype(np.float64)
        below=int((f<low).sum());above=int((f>high).sum())
        groups[name]={'n':len(values),'nonfinite':int((~finite).sum()),
            'min':float(f.min()) if len(f) else None,'max':float(f.max()) if len(f) else None,
            'quantiles':dict(zip(['p01','p50','p95','p99'],map(float,np.quantile(f,[.01,.5,.95,.99])))) if len(f) else {},
            'below':below,'above':above,'outside_fraction':(below+above)/len(f) if len(f) else None}
    return {'schema':1,'scope':'Exact selected PPO targets after production GAE/macro/fight-end centering; before optimization',
            'support':[float(low),float(high)],'groups':groups}
