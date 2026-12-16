// DOM-stub logic tests only; not a browser layout/screenshot test. No fixture reaches the live server.
const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const html=fs.readFileSync('monitor/index.html','utf8'),elements=new Map();
function el(id){if(!elements.has(id))elements.set(id,{value:({axis:'total_steps',smooth:'10'})[id]||'',innerHTML:'',textContent:'',addEventListener(){}});return elements.get(id)}
const fixture={id:'plan-smoke',label:'待启动 · smoke',state:'尚未开始训练',logs:[],config:{lr:.0003,model:{d:256}},events:[],evaluations:[],alerts:[],deaths:{},bosses:{},resources:{},config_kind:'计划配置',runs:[{id:'plan-smoke',label:'待启动 · smoke'}],generated_at:1,window_limit:2000};
const ctx=vm.createContext({document:{getElementById:el},console,setInterval(){},fetch:async()=>({ok:true,json:async()=>fixture}),fixture});
vm.runInContext(html.split('<script>')[1].split('</script>')[0],ctx);
(async()=>{
 await new Promise(resolve=>setImmediate(resolve));
 assert.match(el('alerts').innerHTML,/尚无 PPO/);
 assert.match(el('learning').innerHTML,/等待训练数据/);
 fixture.logs=[{version:1,total_steps:8192,time:1,loss_pi:0,loss_v:2,run_win_rate:0},{version:2,total_steps:16384,time:2,loss_pi:-.03,loss_v:1,run_win_rate:.1}];
 fixture.events=[{time:1,version:1,total_steps:8192,changed:['lr'],resume:true}];
 fixture.evaluations=[{name:'evaluation',version:2,asc:10,runs:8,expected:8,win_rate:.25,ci_low:.07,ci_high:.59,floor_mean:22,state:'completed'}];
 vm.runInContext('current=fixture;render()',ctx);
 assert.match(el('learning').innerHTML,/<polyline/);
 assert.match(el('learning').innerHTML,/stroke-dasharray/);
 assert.match(el('evalcharts').innerHTML,/<polyline/);
 assert.match(el('eval').innerHTML,/25%/);
 el('axis').value='elapsed';vm.runInContext('render()',ctx);
 assert.ok(!el('learning').innerHTML.includes('NaN'));
 el('filter').value='model';vm.runInContext('config()',ctx);assert.match(el('config').innerHTML,/model.d/);
 assert.equal(vm.runInContext("esc('<img onerror=1>')",ctx),'&lt;img onerror=1&gt;');
 console.log('PASS: empty state, real zero, curves, event markers, evaluation, axis switch, filter, escaping');
})().catch(e=>{console.error(e);process.exitCode=1});
