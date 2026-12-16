"""Real Firefox acceptance through local geckodriver's WebDriver endpoint."""
import base64
import json
from pathlib import Path
import time
import urllib.request
import urllib.error

ROOT = Path(__file__).resolve().parents[1]
http = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def request(method, path, body=None):
    req = urllib.request.Request('http://127.0.0.1:4444'+path,
        data=json.dumps(body).encode() if body is not None else None,
        headers={'Content-Type':'application/json'}, method=method)
    try:
        with http.open(req, timeout=45) as response:
            return json.load(response)['value']
    except urllib.error.HTTPError as exc:
        raise RuntimeError(exc.read().decode()) from exc


def main():
    session = request('POST', '/session', {'capabilities':{'alwaysMatch':{
        'browserName':'firefox', 'moz:firefoxOptions':{
            'binary':'/snap/firefox/8595/usr/lib/firefox/firefox',
            'args':['-headless'], 'prefs':{'network.proxy.type':0}}}}})
    base = '/session/'+session['sessionId']
    def js(script):
        return request('POST',base+'/execute/sync',{'script':'const $=id=>document.getElementById(id); '+script,'args':[]})
    def until(script):
        end = time.monotonic()+25
        while time.monotonic()<end:
            result = js(script)
            if result: return result
            time.sleep(.25)
        raise AssertionError(script)
    try:
        request('POST',base+'/window/rect',{'width':1440,'height':1000})
        request('POST',base+'/url',{'url':'http://127.0.0.1:8765'})
        until('return $("run").value === "ironclad-start" && document.querySelectorAll("svg polyline").length>0')
        js('$("compare").value="ironclad-smoke"; $("compare").dispatchEvent(new Event("change"));')
        until('return $("legend").textContent.includes("ironclad-smoke")')
        assert js('return document.querySelectorAll("svg polyline").length>20')
        js('$("filter").value="muon_lr"; $("filter").dispatchEvent(new Event("input"));')
        assert js('return $("config").textContent.includes("0.0006")')
        js('$("filter").value=""; $("filter").dispatchEvent(new Event("input"));')
        first = js('return {stamp:$("stamp").textContent,resource:$("resources").textContent}')
        until('return $("stamp").textContent !== '+json.dumps(first['stamp']))
        until('return $("resources").textContent !== '+json.dumps(first['resource']))
        assert js('return !Array.from(document.querySelectorAll("polyline")).some(x=>/NaN|Infinity/.test(x.getAttribute("points")))')
        assert js('return $("eval").textContent.includes("64 / 64") && $("eval").textContent.includes("completed")')
        assert js('return $("alerts").textContent.includes("stall_turns")')
        desktop = js('return {width:innerWidth,bodyWidth:document.body.scrollWidth,charts:document.querySelectorAll("svg").length,state:$("state").textContent,cards:$("cards").textContent,evaluations:$("eval").textContent}')
        assert desktop['bodyWidth']<=desktop['width']
        for name,width in [('final-desktop',1440),('final-mobile',500)]:
            request('POST',base+'/window/rect',{'width':width,'height':1000})
            assert js('return document.body.scrollWidth<=innerWidth')
            (ROOT/f'artifacts/monitor-{name}.png').write_bytes(base64.b64decode(request('GET',base+'/screenshot')))
        report={'status':'passed','time':time.time(),'browser':session['capabilities']['browserVersion'],
                'checks':['real training curves','two real experiment comparison','configuration filter',
                          'automatic data refresh','automatic resource refresh','completed 64-run evaluation',
                          'engine rule truncation alert',
                          'finite SVG geometry','desktop and mobile no horizontal overflow'],
                'desktop':desktop,'screenshots':['artifacts/monitor-final-desktop.png','artifacts/monitor-final-mobile.png']}
        (ROOT/'artifacts/monitor-final-browser-validation.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
        print(json.dumps(report,ensure_ascii=False))
    finally:
        request('DELETE',base)


if __name__=='__main__':main()
