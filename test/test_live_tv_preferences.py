"""Browser verification of locally scoped Watch TV appearance preferences."""
from html import unescape
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

from test_live_tv_layout import STATIC, find_chromium, page_markup


SCENARIO = r"""
const checks=[], check=(ok,label)=>{if(!ok)throw Error(label);checks.push(label);};
const q=s=>document.querySelector(s), body=document.body, theme=()=>body.dataset.watchTheme,
    scale=()=>body.dataset.watchScale, toggle=q('#watch-tv-preferences-toggle'), panel=q('#watch-tv-preferences'),
    choice=(key,value)=>panel.querySelector('[data-watch-'+key+'="'+value+'"]'),
    font=()=>parseFloat(getComputedStyle(body).fontSize),
    key=(node,k)=>!node.dispatchEvent(new KeyboardEvent('keydown',{key:k,bubbles:true,cancelable:true}));
const style=q('#theme-css'), set=style.setAttribute.bind(style);
style.setAttribute=(name,value)=>{
    set(name,value);
    if(name==='href'){
        if(!Object.hasOwn(THEMES,value))throw Error('Unexpected stylesheet '+value);
        style.textContent=THEMES[value];
    }
};
const store=parent.prefStore, mode=window.name, reads=[], writes=[];
let network=0;
Object.defineProperty(window,'localStorage',{get(){
    if(mode==='blocked')throw Error('storage blocked');
    return {getItem(k){reads.push(k);return store[k]??null;},
        setItem(k,v){writes.push([k,v]);if(mode==='readonly')throw Error('write blocked');store[k]=v;}};
}});
window.fetch=()=>{network++;throw Error('Unexpected fetch');};
window.addEventListener('error',event=>parent.postMessage({name:mode,error:event.message},'*'));
window.addEventListener('DOMContentLoaded',()=>{
    // Run after the app's DOMContentLoaded handler.
    setTimeout(()=>{try{
        const allowed=new Set(['fs42-theme','fs42-watch-tv-scale']);
        const expected=mode==='reload'?['default_retro','extra-large']:['default','auto'];
        check(theme()===expected[0] && scale()===expected[1],'restored validated preferences');
        check(style.getAttribute('href')==='/static/themes/'+theme()+'.css','console stylesheet path');
        check(panel.hidden && toggle.getAttribute('aria-expanded')==='false','closed by default');
        toggle.focus();check(key(toggle,'OK') && !panel.hidden,'TV OK opens preferences');
        check(toggle.getAttribute('aria-expanded')==='true','expanded accessible');
        const first=choice('theme','default');first.focus();
        check(key(first,'ArrowRight') && document.activeElement!==first,'directional focus moves');
        const baseline=font(), backgrounds=new Set();
        for(const t of ['default','default_alt','default_clean','default_retro']){
            const button=choice('theme',t);button.focus();check(key(button,'OK'),'TV OK theme '+t);
            check(theme()===t && button.getAttribute('aria-pressed')==='true','selected theme '+t);
            check(panel.querySelectorAll('[data-watch-theme][aria-pressed=true]').length===1,'single theme selection');
            backgrounds.add(getComputedStyle(body).backgroundColor);
            check(style.getAttribute('href')==='/static/themes/'+t+'.css','allowed asset '+t);
        }
        check(backgrounds.size===4,'four distinct palettes');
        const auto=choice('scale','auto');auto.click();const base=font();
        for(const [s,f] of [['small',.85],['large',1.25],['extra-large',1.5]]){
            const button=choice('scale',s);
            button.dispatchEvent(new PointerEvent('pointerdown',{pointerType:'touch',bubbles:true}));
            button.dispatchEvent(new PointerEvent('pointerup',{pointerType:'touch',bubbles:true}));
            button.click();
            check(scale()===s && Math.abs(font()-base*f)<.1,'touch scale '+s);
            check(button.getAttribute('aria-pressed')==='true','accessible scale '+s);
            check(panel.querySelectorAll('[data-watch-scale][aria-pressed=true]').length===1,'single scale selection');
        }
        check(document.documentElement.scrollWidth<=document.documentElement.clientWidth+1,'no horizontal overflow');
        const video=q('#watch-tv-video');
        check(video.hidden && !video.hasAttribute('src') && network===0,'no session or playback effects');
        const last=choice('scale','extra-large');last.focus();check(key(last,'Escape') && panel.hidden && document.activeElement===toggle,'escape restores focus');
        check(reads.every(k=>allowed.has(k)) && writes.every(([k])=>allowed.has(k)),'only appearance keys accessed');
        check(mode==='blocked'?reads.length===0&&writes.length===0:reads.length===2&&writes.length===8,'storage access count');
        check(store['viewer-secret']==='untouched','unrelated storage untouched');
        if(mode==='initial'||mode==='reload')check(store['fs42-theme']==='default_retro'&&store['fs42-watch-tv-scale']==='extra-large','preferences persisted');
        parent.postMessage({name:mode,checks},'*');
    }catch(error){parent.postMessage({name:mode,error:String(error),checks},'*');}},0);
});
"""


def fixture():
    themes = {'/static/themes/'+name+'.css': (STATIC/'themes'/f'{name}.css').read_text(encoding='utf-8')
              for name in ('default','default_alt','default_clean','default_retro')}
    markup = page_markup().replace('<style>', '<style id="theme-css">', 1)
    # Apply real console styles without external file/network dependencies.
    scenario = 'const THEMES='+json.dumps(themes)+';'+SCENARIO
    app = (STATIC/'remote_commands.js').read_text(encoding='utf-8') + '\n' + (STATIC/'watch_tv.js').read_text(encoding='utf-8')
    markup = markup.replace('</body>', '<script>'+scenario+'</script><script>'+app+'</script></body>')
    source = json.dumps(markup).replace('<', '\\u003c')
    return ('<!doctype html><meta charset="utf-8"><pre id="results"></pre><script>'
            f'const markup={source};'
            'window.prefStore={"viewer-secret":"untouched","fs42-theme":"../../bad","fs42-watch-tv-scale":"9999"};'
            'const modes=["initial","reload","readonly","blocked"], results={};let i=0,frame;'
            'function next(){if(frame)frame.remove();if(i===modes.length)return;const mode=modes[i++];'
            'if(mode==="readonly"){delete prefStore["fs42-theme"];delete prefStore["fs42-watch-tv-scale"];}'
            'frame=document.createElement("iframe");frame.name=mode;frame.style="width:390px;height:844px;border:0";'
            'frame.srcdoc=markup;document.body.append(frame);}'
            'window.addEventListener("message",e=>{if(e.source!==frame.contentWindow)return;results[e.data.name]=e.data;'
            'document.getElementById("results").textContent=JSON.stringify(results);next();});next();</script>')


class WatchPreferencesTests(unittest.TestCase):
    @unittest.skipUnless(find_chromium(), 'Chromium required for appearance verification')
    def test_preferences_persist_validate_and_fail_safely(self):
        with tempfile.TemporaryDirectory(prefix='fs42-watch-preferences-') as temp:
            folder=Path(temp); html=folder/'preferences.html'; html.write_text(fixture(), encoding='utf-8')
            args=[find_chromium(),'--headless','--disable-gpu','--disable-background-networking',
                  '--no-first-run','--disable-default-apps',f'--user-data-dir={folder/"profile"}',
                  '--window-size=1024,768','--dump-dom','--virtual-time-budget=5000']
            if os.environ.get('FS42_TEST_CHROME_NO_SANDBOX')=='1': args.append('--no-sandbox')
            result=subprocess.run([*args,html.as_uri()],capture_output=True,text=True,encoding='utf-8',errors='replace',timeout=90)
            self.assertEqual(0,result.returncode,result.stderr[-3000:])
            match=re.search(r'<pre id="results">(.*?)</pre>',result.stdout,re.DOTALL)
            self.assertIsNotNone(match,result.stderr[-3000:])
            results=json.loads(unescape(match.group(1)))
            for mode in ('initial','reload','readonly','blocked'):
                with self.subTest(storage=mode):
                    self.assertIn(mode,results)
                    self.assertNotIn('error',results[mode],results[mode])
