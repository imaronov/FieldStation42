"""Exercise the real Watch TV UI with browser DOM events and isolated viewer fixtures."""

from html import unescape
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

from test_live_tv_layout import STATIC, find_chromium, page_markup


VIEWPORTS = ((390, 844, 'phone'), (844, 390, 'landscape-phone'),
             (768, 1024, 'tablet'), (1440, 900, 'desktop'), (1920, 1080, 'tv'))


MOCK = r"""
const realTimeout = window.setTimeout.bind(window), timers = new Map();
let serial = 0, channel = null, previous = null, revision = 0, version = 0,
    names = Array.from({length:36}, (_,i)=>i+1), commands = [], guideVersion = 0,
    delayed = null, hold = false;
const viewer = 'viewer_nav', base = '/live-tv/v1/viewers/' + viewer;
const state = () => ({viewer_id:viewer, instance_id:'instance', playback_revision:revision,
    state_version:version, event_sequence:version, channel_number:channel,
    previous_channel_number:previous, locked:channel===8});
const response = (data,status=200) => ({ok:status<300,status,headers:{get:()=>null},json:async()=>data});
window.setTimeout = (fn,delay) => {timers.set(++serial,[fn,delay]);return serial;};
window.clearTimeout = id => timers.delete(id);
window.fetch = async (path, options) => {
    if(options.credentials!=='same-origin') throw Error('credentials');
    if(path==='/summary/features') return response({live_tv_enabled:true});
    if(path==='/live-tv/v1/viewers') return response({viewer_id:viewer,state:state(),heartbeat_interval_ms:10000},201);
    if(path===base+'/channels') return response({viewer_id:viewer,instance_id:'instance',playback_revision:revision,server_time_ms:1000,
        channels:names.map(n=>({channel_number:n,display_name:'Channel '+n,locked:n===8})),
        guide:names.map(n=>({channel_number:n,status:n===8?'locked':'available',current:null,
            upcoming:n===8?[]:[{title:'Upcoming '+guideVersion,start_local:'2026-12-23T12:00',end_local:'2026-12-23T13:00'}]}))});
    if(path===base+'/heartbeat') {version++;return response(state());}
    if(path===base+'/state') return response(state());
    if(path===base+'/commands') {
        const command=JSON.parse(options.body); commands.push(command);
        if(command.expected_playback_revision!==revision) throw Error('wrong revision');
        if(hold) await new Promise(resolve=>{delayed=resolve;});
        previous=channel;channel=command.args.channel_number;revision++;version++;return response({accepted:true});
    }
    if(path===base+'/recovery') return response({status:'off_air',playback_revision:revision,server_time_ms:1000,retry_after_ms:1000,plan:null});
    if(path===base && options.method==='DELETE') return response(null,204);
    throw Error('unexpected route: '+path);
};
"""

SCENARIO = r"""
const el = id=>document.getElementById('watch-tv-'+id);
const buttons = ()=>Array.from(el('channel-list').querySelectorAll('button'));
const cards = ()=>Array.from(el('guide-list').querySelectorAll('article'));
const checks=[];
function check(condition,label) {if(!condition) throw Error(label);checks.push(label);}
function key(target,k,extra={}) {
    const ev=new KeyboardEvent('keydown',{key:k,bubbles:true,cancelable:true,...extra});
    target.dispatchEvent(ev);return ev.defaultPrevented;
}
function tick(){return new Promise(resolve=>realTimeout(resolve,0));}
async function timer(delay) {
    const entry=[...timers].find(([id,[fn,ms]])=>ms===delay);
    if(entry){timers.delete(entry[0]);entry[1][0]();await tick();}
}
window.addEventListener('load',async()=>{
    try {
        check(commands.length===0,'no automatic tuning');
        check(key(document.body,'ArrowDown') && document.activeElement===el('connect'),'D-pad entry');
        check(!key(el('connect'),'Enter') && !key(el('connect'),' '),'native Enter and Space defaults');
        check(!key(el('connect'),'Tab') && !key(el('connect'),'Tab',{shiftKey:true}),'native Tab and Shift+Tab');
        check(!key(el('connect'),'ArrowDown',{ctrlKey:true}),'modified key untouched');
        el('connect').click();await tick();await timer(0);
        const first=buttons()[0];
        check(buttons().length===36 && cards().length===36 && document.activeElement===first,'connect focus handoff');
        check(getComputedStyle(first).outlineStyle!=='none','visible focus');
        check(el('connect').disabled && el('previous').disabled,'unavailable actions disabled');
        const columns=getComputedStyle(el('channel-list')).gridTemplateColumns.split(' ').length;
        if(columns===2){
            check(key(first,'ArrowRight') && document.activeElement===buttons()[1],'two-column right');
            check(key(buttons()[1],'ArrowLeft') && document.activeElement===first,'two-column left');
        }
        if(getComputedStyle(el('channel-list')).overflowY==='auto'){
            check(key(first,'ArrowLeft') && document.activeElement===el('disconnect'),'rail to player controls');
            check(key(el('disconnect'),'ArrowRight') && document.activeElement.dataset.watchNav==='channel','player controls to visible rail');
            first.focus();first.scrollIntoView({block:'nearest'});
        }
        check(key(first,'ArrowDown') && document.activeElement===buttons()[columns],'channel down');
        check(key(document.activeElement,'ArrowUp') && document.activeElement===first,'channel up');
        check(key(first,'Down') && document.activeElement===buttons()[columns],'legacy TV direction');
        check(key(document.activeElement,'Unidentified',{keyCode:38}) && document.activeElement===first,'legacy TV key code');
        check(commands.length===0,'directions never tune');
        // Repeated down navigation reaches offscreen items even in the narrow rail.
        for(let i=0;i<35;i++){
            const active=document.activeElement;
            if(active===buttons()[36-columns])break;
            key(active,'ArrowDown',{repeat:i>0});
        }
        const last=buttons()[36-columns];
        check(document.activeElement===last,'long channel list reachable');
        const rect=last.getBoundingClientRect(), list=el('channel-list').getBoundingClientRect();
        check(rect.top>=Math.max(0,list.top)-2 && rect.bottom<=Math.min(innerHeight,list.bottom)+2,'focused channel scrolled into view');
        // At a grid edge, move into the guide without activating a channel.
        key(last,'ArrowDown');
        check(document.activeElement.dataset.watchNav==='guide','guide directional entry');
        const card=document.activeElement;
        check(card.tabIndex===0 && document.getElementById(card.getAttribute('aria-labelledby'))!==null,'guide card accessible');
        check(!key(card,'Enter') && commands.length===0,'guide remains read-only');
        card.style.minHeight=(innerHeight*2)+'px';card.scrollIntoView({block:'start'});
        const guideTop=card.getBoundingClientRect().top;
        check(key(card,'ArrowDown') && document.activeElement===card && card.getBoundingClientRect().top<guideTop,'tall guide card scrolls without losing focus');
        card.style.minHeight='';
        guideVersion++;await timer(10000);
        check(document.activeElement===card && card.textContent.includes('Upcoming 1'),'guide focus retained during refresh');
        first.focus();guideVersion++;await timer(10000);
        check(document.activeElement===first && buttons()[0]===first,'channel focus and identity retained during refresh');
        hold=true;
        check(key(first,'OK'),'TV OK handled');await tick();
        check(commands.length===1 && document.activeElement===first && first.getAttribute('aria-disabled')==='true' && !first.disabled,'busy tune retains focus');
        check(key(first,'OK',{repeat:true}) && key(first,'Enter') && commands.length===1,'busy and repeat activation suppressed');
        delayed();hold=false;await tick();await timer(0);
        check(first===buttons()[0] && document.activeElement===first && first.getAttribute('aria-current')==='true','tune retains focus and selection');
        const second=buttons()[1];second.focus();
        check(second.dispatchEvent(new PointerEvent('pointerdown',{pointerType:'touch',bubbles:true,cancelable:true})) &&
              second.dispatchEvent(new PointerEvent('pointerup',{pointerType:'touch',bubbles:true,cancelable:true})) && commands.length===1,
              'touch gesture is not intercepted or tuned before click');
        second.click();await tick();await timer(0);
        check(commands.length===2 && commands[1].args.channel_number===2,'touch tap uses one native click');
        check(getComputedStyle(el('channel-list')).touchAction==='auto','native touch scrolling retained');
        const video=el('video');video.hidden=false;video.focus();
        check(document.activeElement===video,'native video focus available');
        check(!key(video,'ArrowLeft') && !key(video,'Enter') && !key(video,' '),'native media keys untouched');
        check(commands.length===2,'media keys never tune');
        // A disappeared focused channel selects an extant neighbor, not body.
        first.focus();names=names.filter(n=>n!==1);await timer(10000);
        check(document.activeElement===buttons()[0] && buttons()[0]===second,'removed channel focus fallback');
        el('disconnect').focus();el('disconnect').click();await tick();
        check(document.activeElement===el('connect') && buttons().length===0 && cards().length===0,'disconnect focus and cleanup');
        parent.postMessage({name:window.name,checks},'*');
    }catch(error){parent.postMessage({name:window.name,error:String(error),checks},'*');}
});
"""


def fixture():
    app = (STATIC / 'remote_commands.js').read_text(encoding='utf-8') + '\n' + (STATIC / 'watch_tv.js').read_text(encoding='utf-8')
    markup = page_markup().replace('</body>', '<script>' + MOCK + '</script><script>' + app +
                                  '</script><script>' + SCENARIO + '</script></body>')
    # One live browsing context at a time: competing iframes would steal each
    # other's real document focus during asynchronous viewer refreshes.
    source = json.dumps(markup).replace('<', '\\u003c')
    return ('<!doctype html><meta charset="utf-8"><pre id="results"></pre><script>'
            f'const markup={source}, viewports={json.dumps(VIEWPORTS)}, results={{}};let index=0, frame;'
            'function next(){if(frame)frame.remove();if(index===viewports.length)return;'
            'const [w,h,name]=viewports[index++];frame=document.createElement("iframe");'
            'frame.name=name;frame.title=name;frame.style=`display:block;width:${w}px;height:${h}px;border:0`;'
            'frame.srcdoc=markup;document.body.append(frame);}'
            'window.addEventListener("message",e=>{if(e.source!==frame.contentWindow)return;results[e.data.name]=e.data;'
            'document.getElementById("results").textContent=JSON.stringify(results);next();});next();</script>')


class WatchInputTests(unittest.TestCase):
    @unittest.skipUnless(find_chromium(), 'Chromium required for real DOM navigation test')
    def test_responsive_directional_focus_native_input_and_refresh(self):
        with tempfile.TemporaryDirectory(prefix='fs42-watch-input-') as temp:
            folder=Path(temp); html=folder/'input.html'; html.write_text(fixture(), encoding='utf-8')
            args=[find_chromium(),'--headless','--disable-gpu','--disable-background-networking',
                  '--no-first-run','--disable-default-apps',f'--user-data-dir={folder / "profile"}',
                  '--window-size=1024,768','--dump-dom','--virtual-time-budget=5000']
            if os.environ.get('FS42_TEST_CHROME_NO_SANDBOX')=='1': args.append('--no-sandbox')
            result=subprocess.run([*args,html.as_uri()],capture_output=True,text=True,encoding='utf-8',errors='replace',timeout=90)
            self.assertEqual(0,result.returncode,result.stderr[-3000:])
            match=re.search(r'<pre id="results">(.*?)</pre>',result.stdout,re.DOTALL)
            self.assertIsNotNone(match,result.stderr[-3000:])
            results=json.loads(unescape(match.group(1)))
            for _,_,name in VIEWPORTS:
                with self.subTest(viewport=name):
                    self.assertIn(name,results)
                    self.assertNotIn('error',results[name],results[name])
                    self.assertIn('disconnect focus and cleanup',results[name]['checks'])
