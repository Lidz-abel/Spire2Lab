"""Dependency-free SVG/CSV exports when the optional plotting stack is unavailable."""
import csv
import html
import json
from pathlib import Path
import statistics
from xml.etree import ElementTree

ROOT=Path(__file__).resolve().parents[1]
OUT=ROOT/'artifacts/round7-review'
R=json.loads((OUT/'review.json').read_text())
COLORS=['#64748b','#2563eb','#059669']


def text(x,y,s,size=14,anchor='start',color='#172033'):
    return f'<text x="{x}" y="{y}" font-size="{size}" text-anchor="{anchor}" fill="{color}">{html.escape(str(s))}</text>'


def line(x1,y1,x2,y2,color='#cbd5e1',width=1):
    return f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{color}" stroke-width="{width}"/>'


def chart(x,y,w,h,title,labels,series,ymin,ymax,unit='',cis=None):
    parts=[text(x,y,title,17)];left=x+45;right=x+w-15;top=y+24;bottom=y+h-42
    xp=lambda i:left+(right-left)*i/max(1,len(labels)-1)
    yp=lambda v:bottom-(v-ymin)/(ymax-ymin)*(bottom-top)
    for i in range(5):
        v=ymin+(ymax-ymin)*i/4;yy=yp(v);parts.extend([line(left,yy,right,yy,'#e2e8f0'),text(left-8,yy+4,f'{v:.1f}{unit}',11,'end')])
    for i,label in enumerate(labels):parts.append(text(xp(i),bottom+22,label,12,'middle'))
    for j,(name,values) in enumerate(series):
        color=COLORS[j];coords=' '.join(f'{xp(i)},{yp(v)}' for i,v in enumerate(values))
        parts.append(f'<polyline points="{coords}" stroke="{color}" stroke-width="2.5" fill="none"/>')
        if len(values)<10:
            for i,v in enumerate(values):
                parts.append(f'<circle cx="{xp(i)}" cy="{yp(v)}" r="4" fill="{color}"/>')
                if cis:
                    lo,hi=cis[i];parts.extend([line(xp(i),yp(lo),xp(i),yp(hi),color,2),line(xp(i)-5,yp(lo),xp(i)+5,yp(lo),color,2),line(xp(i)-5,yp(hi),xp(i)+5,yp(hi),color,2)])
                parts.append(text(xp(i),yp(v)-10,f'{v:.2f}',12,'middle',color))
        parts.extend([line(left+j*145,bottom+37,left+18+j*145,bottom+37,color,3),text(left+23+j*145,bottom+41,name,12)])
    return ''.join(parts)


def write(name,width,height,parts):
    svg=f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" role="img"><rect width="100%" height="100%" fill="white"/><g font-family="DejaVu Sans,Arial,sans-serif">'+''.join(parts)+'</g></svg>'
    ElementTree.fromstring(svg)
    (OUT/name).write_text(svg)


vals=[R['evaluation'][k]['result'] for k in ['baseline','block1','block2']]
conf=[R['evaluation'][k]['result'] for k in ['parent-confirmation','selected-confirmation']]
parts=[text(30,35,'R7 retrospective | Ironclad A10 | 2026-12-07',24),text(30,63,'Same game engine; raw greedy policies. Error bars: Wilson 95% confidence intervals.',14)]
parts.append(chart(30,105,520,300,'Development: 512 matched seeds',['R6','R7 +20M','R7 +40M'],[('Win rate',[v['win_rate']*100 for v in vals])],0,15,'%',[[x*100 for x in v['wilson_95']] for v in vals]))
parts.append(chart(620,105,520,300,'Confirmation: 2048 NEW matched seeds',['R6 parent','R7 selected'],[('Win rate',[v['win_rate']*100 for v in conf])],0,15,'%',[[x*100 for x in v['wilson_95']] for v in conf]))
series=[]
for name,label in [('parent-confirmation','R6'),('selected-confirmation','R7')]:
    r=R['evaluation'][name];series.append((label,[r[k]/2048*100 for k in ['reach_act2','reach_act3','reach_first','reach_second','wins']]))
parts.append(chart(30,460,700,310,'Progression funnel (fraction of all 2048 runs)',['Act2','Act3','Boss1','Boss2','Win'],series,0,100,'%'))
parts.extend([text(785,495,'Paired confirmation',20),text(785,535,'191 vs 137 wins',20),text(785,570,'Net gain: +2.64 percentage points',16),text(785,602,'Paired bootstrap 95%: +1.17 to +4.10 pp',14),text(785,634,'Exact paired p = 0.000595',14),text(785,680,'Earlier survival declined;',16),text(785,708,'late-Boss completion improved.',16)])
write('results.svg',1190,810,parts)
logs=[]
for block in ['block1','block2']:
    rs=[json.loads(l) for l in (ROOT/f'runs/a10-round7-4090-{block}/log.jsonl').read_text().splitlines()];logs.append((block,rs))
metrics=[('loss_v','Value loss'),('approx_kl','Approximate KL'),('entropy','Action entropy'),('entropy_macro','Macro entropy'),('sps','Accepted decisions / second'),('run_win_rate','Training full-run win fraction (NOT evaluation)')]
parts=[text(30,35,'R7 learning curves',24),text(30,62,'Trailing 20-update mean. X-axis: cumulative accepted decisions (millions). Each block has 306 updates.',14)]
for idx,(key,label) in enumerate(metrics):
    x=30+(idx%2)*580;y=110+(idx//2)*310;w=530;h=260;left=x+55;right=x+w-10;top=y+25;bottom=y+h-35
    series=[]
    for name,rs in logs:
        series.append((name,[(rs[i]['total_steps']/1e6,statistics.mean(r[key] for r in rs[i-19:i+1])) for i in range(19,len(rs))]))
    values=[v for _,points in series for _,v in points];lo=min(values);hi=max(values);pad=max((hi-lo)*.1,.001);lo=max(0,lo-pad);hi+=pad
    xp=lambda v:left+(v-114.92)/(155.05-114.92)*(right-left)
    yp=lambda v:bottom-(v-lo)/(hi-lo)*(bottom-top)
    parts.append(text(x,y,label,16))
    for i in range(5):
        v=lo+(hi-lo)*i/4;parts.extend([line(left,yp(v),right,yp(v),'#e2e8f0'),text(left-6,yp(v)+4,f'{v:.3g}',11,'end')])
    for v in [115,125,135,145,155]:parts.append(text(xp(v),bottom+20,v,11,'middle'))
    for j,(name,points) in enumerate(series):
        coords=' '.join(f'{xp(a):.2f},{yp(b):.2f}' for a,b in points);parts.append(f'<polyline points="{coords}" fill="none" stroke="{COLORS[j+1]}" stroke-width="2"/>')
    parts.append(line(xp(134.98),top,xp(134.98),bottom,'#94a3b8'))
write('learning-curves.svg',1180,1040,parts)
with (OUT/'learning-curves.csv').open('w',newline='') as f:
    writer=csv.writer(f);writer.writerow(['block','version','total_steps']+[k for k,_ in metrics])
    for name,rs in logs:
        for r in rs:writer.writerow([name,r['version'],r['total_steps']]+[r[k] for k,_ in metrics])
print('Exported results.svg, learning-curves.svg, learning-curves.csv')
