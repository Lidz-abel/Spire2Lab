"""Browser validation of real round5 curriculum telemetry and comparison."""
import base64
import json
import time
from verify_dashboard import ROOT,request


def main():
    session=request('POST','/session',{'capabilities':{'alwaysMatch':{'browserName':'firefox','moz:firefoxOptions':{'binary':'/snap/firefox/8595/usr/lib/firefox/firefox','args':['-headless'],'prefs':{'network.proxy.type':0}}}}})
    base='/session/'+session['sessionId']
    def js(s):return request('POST',base+'/execute/sync',{'script':s,'args':[]})
    def wait(s):
        end=time.monotonic()+30
        while time.monotonic()<end:
            r=js(s)
            if r:return r
            time.sleep(.5)
        raise AssertionError(s)
    try:
        request('POST',base+'/window/rect',{'width':1440,'height':1100})
        request('POST',base+'/url',{'url':'http://127.0.0.1:8765'})
        wait('return document.getElementById("run").options.length>0')
        js('document.getElementById("run").value="a10-round5-smoke-chain_curriculum"; document.getElementById("run").dispatchEvent(new Event("change"));')
        wait('return document.getElementById("curriculumDetails").textContent.includes("boss2") && document.querySelectorAll("#curriculumCharts polyline").length>0')
        js('document.getElementById("compare").value="a10-round5-smoke-continue"; document.getElementById("compare").dispatchEvent(new Event("change"));')
        wait('return document.getElementById("legend").textContent.includes("a10-round5-smoke-continue")')
        assert js('return !Array.from(document.querySelectorAll("polyline")).some(x=>/NaN|Infinity/.test(x.getAttribute("points")))')
        assert js('return document.getElementById("rawconfig").textContent.includes("1024")')
        js('document.getElementById("curriculumCharts").scrollIntoView()')
        (ROOT/'artifacts/round5-monitor-desktop.png').write_bytes(base64.b64decode(request('GET',base+'/screenshot')))
        desktop=js('return {charts:document.querySelectorAll("#curriculumCharts svg").length,details:document.getElementById("curriculumDetails").textContent,width:innerWidth,bodyWidth:document.body.scrollWidth}')
        assert desktop['bodyWidth']<=desktop['width']
        request('POST',base+'/window/rect',{'width':500,'height':1000})
        assert js('return document.body.scrollWidth<=innerWidth')
        report={'state':'passed','time':time.time(),'checks':['real curriculum data rendered','two running arms compared','finite chart geometry','actual config visible','desktop/mobile no horizontal overflow'],'desktop':desktop}
        (ROOT/'artifacts/round5-monitor-validation.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
        print(json.dumps(report,ensure_ascii=False))
    finally:request('DELETE',base)

if __name__=='__main__':main()
