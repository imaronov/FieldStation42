"""Execute the browser player state machine without media hardware."""

from pathlib import Path
import shutil
import subprocess
import unittest


class BrowserTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js required")
    def test_connect_tune_recovery_and_disconnect(self):
        js = Path(__file__).resolve().parents[1] / "fs42/fs42_server/static/watch_tv.js"
        harness = r"""
const assert = require('node:assert/strict'), vm = require('node:vm'), fs = require('node:fs');
class Element {
    constructor() { this.dataset = {}; this.children = []; this.events = {}; this.currentTime = 0; this.paused = true; }
    addEventListener(name, fn) { this.events[name] = fn; }
    append(child) { this.children.push(child); }
    replaceChildren(...children) { this.children = children; }
    setAttribute(k, v) { this[k] = v; }
    removeAttribute(k) { delete this[k]; }
    querySelectorAll() { return []; }
    pause() { this.paused = true; }
    load() {}
    canPlayType() { return ''; }
    play() { this.paused = false; return Promise.resolve(); }
}
const elements = {}, document = {readyState:'complete', getElementById: id => elements[id] ||= new Element(), createElement: () => new Element()};
const events = {}, window = {addEventListener: (name, handler) => events[name] = handler};
let timerId = 0, timers = new Map(), calls = [], channel = null, revision = 0, foreign = false, monotonic = 0;
const viewer = 'viewer_A', base = '/live-tv/v1/viewers/' + viewer;
const state = () => ({viewer_id: viewer, instance_id: 'instance', playback_revision: revision, state_version: revision, event_sequence: revision, channel_number: channel, previous_channel_number: null, locked: false});
const response = (data, status=200) => ({ok:status<300,status,headers:{get:()=>null},json:async()=>data});
async function fetch(path, options) {
    calls.push([path, options.method, options.body && JSON.parse(options.body)]);
    assert.equal(options.credentials, 'same-origin');
    if(path === '/summary/features') return response({live_tv_enabled:true});
    if(path === '/live-tv/v1/viewers') return response({viewer_id:viewer,state:state(),heartbeat_interval_ms:10000},201);
    if(path === base + '/channels') return response({viewer_id:viewer,instance_id:'instance',playback_revision:revision,server_time_ms:1000,
        channels:[{channel_number:7,display_name:'Seven'}, {channel_number:8,display_name:'Eight'}],
        guide:[7,8].map(n=>({channel_number:n,status:'available',current:{title:'Scheduled '+n,program_start_ms:-4000,program_end_ms:21000,start_local:'2026-01-01T12:00',end_local:'2026-01-01T12:01'},upcoming:[{title:'Next '+n,start_local:'2026-01-01T12:01',end_local:'2026-01-01T12:30'}]}))});
    if(path === base + '/heartbeat' || path === base + '/state') return response(state());
    if(path === base + '/commands') { const command=JSON.parse(options.body); assert.equal(command.expected_playback_revision,revision); channel=command.args.channel_number; revision++; return response({accepted:true}); }
    if(path === base + '/recovery') return response({status:'playing',playback_revision:revision,server_time_ms:1000,retry_after_ms:1000,attempted_delivery:'progressive',program:{title:'Playing '+channel,program_start_ms:-4000,program_end_ms:21000,schedule_revision:'revision'},plan:{mode:'direct',media_url:foreign?'/live-tv/v1/viewers/other/media/x':base+'/media/x',valid_until_ms:21000,source_start_ms:0,source_end_ms:30000,seek_ms:5000}});
    if(path === base && options.method === 'DELETE') return response(null,204);
    throw Error('unexpected endpoint ' + path);
}
vm.runInNewContext(fs.readFileSync(process.argv[2],'utf8')+'\n'+fs.readFileSync(process.argv[1],'utf8'),{window,document,fetch,crypto:require('node:crypto').webcrypto,AbortController,Uint8Array,performance:{now:()=>monotonic},setTimeout:(f,d)=>{timers.set(++timerId,[f,d]);return timerId;},clearTimeout:id=>timers.delete(id)});
const el = suffix => elements['watch-tv-'+suffix];
const flush = () => new Promise(resolve=>setImmediate(resolve));
async function runImmediate() { for(let i=0;i<10;i++){const entry=[...timers].find(([id,[f,d]])=>d===0);if(!entry)break;timers.delete(entry[0]);entry[1][0]();await flush();} }
(async()=>{
    assert.equal(calls.length,0);
    await el('connect').events.click(); await flush(); await runImmediate();
    assert.equal(el('channel-list').children.length,2);
    assert.equal(el('guide-list').children.length,2);
    assert.match(el('guide-list').children[0].children[2].children[0].textContent,/Next 7/);
    await el('channel-list').children[0].events.click(); await flush(); await runImmediate();
    assert.equal(el('video').src,base+'/media/x');
    el('video').events.loadedmetadata(); assert.equal(el('video').currentTime,5);
    assert.equal(el('program-title').textContent,'Playing 7');
    assert.equal(el('progress').value,20);
    monotonic=5000;
    const pulse=[...timers].find(([id,[fn,delay]])=>delay===1000);
    timers.delete(pulse[0]); pulse[1][0]();
    assert.equal(el('progress').value,40); // scheduled progress is independent of video position
    assert.equal(calls.find(c=>c[0].endsWith('/recovery'))[2].delivery,'progressive');
    foreign=true;
    await el('channel-list').children[1].events.click(); await flush(); await runImmediate();
    assert.equal(el('video').src,undefined); // foreign viewer URL rejected
    assert.equal(el('program-title').textContent,'Scheduled: Scheduled 8');
    await el('disconnect').events.click(); await flush();
    assert.equal(calls.at(-1)[1],'DELETE'); assert.equal(timers.size,0);
    assert.equal(el('progress-wrap').hidden,true); assert.equal(el('guide-list').children.length,0);
    assert.ok(calls.every(c=>!c[0].startsWith('/player')&&!c[0].startsWith('/internal')));
})().catch(e=>{console.error(e);process.exitCode=1});
"""
        result = subprocess.run([shutil.which("node"), "-e", harness, str(js), str(js.with_name("remote_commands.js"))], capture_output=True, text=True, timeout=15)
        self.assertEqual(0, result.returncode, result.stderr)
