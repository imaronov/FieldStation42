"""Regression coverage for the legacy physical remote, without controlling hardware."""
import asyncio
from html import unescape
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from test_remote_commands import load_physical_api
from test_live_tv_layout import STATIC, find_chromium


class PhysicalRemoteContractTests(unittest.TestCase):
    def test_public_remote_asset_does_not_open_viewer_or_protected_commands(self):
        from fs42.fs42_server import auth
        from starlette.requests import Request
        from starlette.responses import Response

        async def next_handler(_):
            return Response("ok")

        key = "fixture-console-key"
        def status(path, method="GET", headers=()):
            request = Request({"type": "http", "path": path, "method": method,
                               "query_string": b"", "headers": list(headers)})
            return asyncio.run(auth.auth_middleware(request, next_handler)).status_code

        with patch.object(auth, "API_KEY_AUTH_ENABLED", True), patch.object(
            auth, "StationManager", return_value=SimpleNamespace(api_key=lambda: key)
        ):
            for path, method in (
                ("/static/remote.html", "GET"), ("/static/remote_commands.js", "GET"),
                ("/static/fs42_client.js", "GET"), ("/player/channels/7", "GET"),
                ("/player/channels/up", "GET"), ("/player/channels/down", "GET"),
                ("/player/channels/guide", "POST"), ("/player/web/key/NavLeft", "POST"),
                ("/player/volume/mute", "GET"), ("/player/parental/digit/7", "POST"),
                ("/player/parental/clear", "POST"), ("/ppv/7/control/play", "POST"),
            ):
                with self.subTest(path=path, method=method):
                    self.assertEqual(200, status(path, method))
            for path, method in (
                ("/static/remote_commands.js", "POST"), ("/static/remote_commands.js.extra", "GET"),
                ("/static/watch_tv.html", "GET"), ("/static/watch_tv.js", "GET"),
                ("/live-tv/v1/viewers", "POST"), ("/player/channels/previous", "POST"),
                ("/player/commands/stop", "POST"), ("/player/mpv/audio-tracks/1", "POST"),
            ):
                with self.subTest(path=path, method=method):
                    self.assertEqual(401, status(path, method))
                    self.assertEqual(200, status(path, method, [(b"x-api-key", key.encode())]))
            # The old physical Previous endpoint still accepts a console session.
            cookie = f"{auth.SESSION_COOKIE}={auth.session_token(key)}".encode()
            self.assertEqual(200, status("/player/channels/previous", "POST", [(b"cookie", cookie)]))
            # A viewer session credential is not a console credential.
            self.assertEqual(401, status("/player/channels/previous", "POST", [(b"x-fs42-session-token", b"viewer-token")]))

    def test_guide_navigation_parental_and_playback_keep_legacy_ipc_payloads(self):
        from fastapi import HTTPException
        from fs42.player_ipc import PlayerCommandClient, PlayerCommandReceiver
        player = load_physical_api()
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "channel.socket"
            client, receiver = PlayerCommandClient(path), PlayerCommandReceiver(path)
            request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(player_command_queue=client)))
            receiver.start()
            try:
                cases = [
                    (lambda: player.show_guide(request), {"command": "guide"}, {"status": "ok"}),
                    (lambda: player.player_stop(request), {"command": "exit"}, {"status": "stopped"}),
                    (lambda: player.parental_clear(request), {"command": "parental_clear"}, {"handled": True}),
                    (lambda: player.parental_digit(request, "7"), {"command": "parental_digit", "digit": "7"}, {"handled": True}),
                ]
                cases += [(lambda key=key: player.send_web_key(key, request),
                           {"command": "web_key", "key": key}, {"success": True, "key": key})
                          for key in sorted(player.WEB_KEYS)]
                for endpoint, action in (
                    (player.mpv_toggle_subtitles, "toggle_subtitles"),
                    (player.mpv_cycle_subtitles, "cycle_subtitles"),
                    (player.mpv_cycle_audio, "cycle_audio"),
                ):
                    cases.append((lambda endpoint=endpoint: endpoint(request),
                                  {"command": "mpv_command", "action": action},
                                  {"status": "ok", "command": "mpv_command", "action": action}))
                for call, expected, response in cases:
                    with self.subTest(command=expected):
                        self.assertEqual(response, asyncio.run(call()))
                        self.assertEqual(expected, receiver.queue.get(timeout=1))
                track_status = {"entry_id": 42, "tracks": [{"id": 3}], "selected_id": 3}
                with patch.object(player, "_mpv_tracks", AsyncMock(return_value=track_status)):
                    for call, action in (
                        (lambda: player.mpv_select_audio(request, 42, 3), "select_audio:42:3"),
                        (lambda: player.mpv_select_subtitle(request, 42), "select_subtitle:42:off"),
                    ):
                        asyncio.run(call())
                        self.assertEqual({"command": "mpv_command", "action": action}, receiver.queue.get(timeout=1))
                    for entry, track in ((41, 3), (42, 9)):
                        with self.assertRaises(HTTPException) as err:
                            asyncio.run(player.mpv_select_audio(request, entry, track))
                        self.assertEqual(409, err.exception.status_code)
                for call in (lambda: player.send_web_key("ArrowRight", request),
                             lambda: player.parental_digit(request, "12")):
                    with self.assertRaises(HTTPException) as err:
                        asyncio.run(call())
                    self.assertEqual(400, err.exception.status_code)
                self.assertTrue(receiver.queue.empty())
            finally:
                receiver.close()
            for call in (lambda: player.show_guide(request), lambda: player.parental_clear(request),
                         lambda: player.send_web_key("Enter", request), lambda: player.player_stop(request)):
                with self.assertRaises(HTTPException) as err:
                    asyncio.run(call())
                self.assertEqual(503, err.exception.status_code)
            self.assertFalse(path.exists())

    def test_volume_uses_existing_mixer_and_status_files_not_viewer_commands(self):
        player = load_physical_api()
        with tempfile.TemporaryDirectory() as temp:
            volume_file, mute_file = Path(temp)/"volume.socket", Path(temp)/"mute.socket"
            for route, action, volume, muted in (
                (player.volume_up, "up", "52%", False), (player.volume_down, "down", "50%", False),
                (player.volume_mute, "mute", "MUTED", True),
            ):
                with self.subTest(action=action), patch.object(player, "VOLUME_SOCKET", volume_file),                      patch.object(player, "MUTE_SOCKET", mute_file),                      patch.object(player.shutil, "which", side_effect=lambda cmd: cmd if cmd == "pactl" else None),                      patch.object(player, "_volume_pulseaudio", AsyncMock(return_value={"volume":volume})) as mixer,                      patch.object(player, "_get_pulseaudio_mute_status", AsyncMock(return_value=volume)):
                    response = asyncio.run(route())
                    mixer.assert_awaited_once_with(action)
                    self.assertEqual({"volume":volume, "muted":muted}, response)
                    self.assertEqual(response, json.loads(volume_file.read_text()))
                    self.assertEqual({"muted":muted}, json.loads(mute_file.read_text()))
                    self.assertEqual(response, asyncio.run(player.volume_status()))


# Execute the production markup, browser API client, shared remote adapter and
# real click handlers. Only network responses and unrelated console theme setup
# are substituted. No service/volume hardware is accessed.
MOCK = r"""
window.fs42Common={initTheme(){}};
const errors=[];const originalError=console.error;console.error=(...args)=>{errors.push(args.map(String).join(' '));originalError(...args);};
const requests=[], status={status:'playing',channel_number:7,network_name:'Fixture',
    title:'Fixture program',previous_channel_available:true,awaiting_pin:false,
    file_path:'/media/fixture.mp4',playback_duration:100,playback_position:25};
let mute=false, reject=null;
window.fetch=async (url,opts={})=>{
    const p=new URL(url).pathname, method=opts.method||'GET';
    requests.push([method,p]);
    if(p===reject) return {ok:false,status:401,json:async()=>({detail:'Unauthorized'})};
    let data;
    if(p==='/player/status') data={...status};
    else if(p==='/player/volume/status') data={volume:'50%',muted:mute};
    else if(p==='/stations') data={stations:[{channel_number:7,network_type:'web',
        web_url:'http://localhost:4242/static/ppv/ppv.html',content_dir:'/media'}]};
    else if(p==='/summary/channels') data={channels:[{channel_number:7,network_name:'Fixture'},
        {channel_number:8,network_name:'Other'}]};
    else if(p==='/player/volume/mute'){mute=!mute;data={volume:mute?'MUTED':'50%',muted:mute};}
    else if(p==='/player/volume/up'||p==='/player/volume/down') data={volume:'52%',muted:false};
    else if(/^\/player\/(?:channels\/(?:[0-9]+|up|down|previous|guide)|web\/key\/[A-Za-z0-9]+|parental\/(?:digit\/[0-9]|clear))$/.test(p)) data={status:'ok'};
    else if(/^\/ppv\/7\/control\/(?:rewind|play|pause|stop|fastForward)$/.test(p)) data={status:'ok',mode:'video'};
    else throw Error('Unexpected network request '+method+' '+p);
    return {ok:true,status:200,json:async()=>data};
};
"""
SCENARIO = r"""
window.addEventListener('load',async()=>{
    const output=document.getElementById('results'), checks=[];
    const check=(ok,label)=>{if(!ok)throw Error(label);checks.push(label);};
    const tick=()=>new Promise(resolve=>setTimeout(resolve,0));
    const btn=key=>document.querySelector('[data-key="'+key+'"]');
    const click=async key=>{btn(key).click();await tick();};
    const expect=async (key,method,path)=>{
        const start=requests.length;await click(key);
        check(JSON.stringify(requests.slice(start))===JSON.stringify([[method,path]]),key+' '+path);
    };
    try {
        stopStatusPolling();await tick();await pollPlayerStatus();await tick();
        check(!btn('ch_prev').disabled,'previous available from status');
        // Immediate three-digit tune and the station picker both reach the same legacy API.
        const start=requests.length;await click('0');await click('0');await click('8');
        check(JSON.stringify(requests.slice(start))===JSON.stringify([['GET','/player/channels/8']]),'numeric tune once');
        await expect('ch_up','GET','/player/channels/up');
        await expect('ch_down','GET','/player/channels/down');
        await expect('ch_prev','POST','/player/channels/previous');
        await expect('guide','POST','/player/channels/guide');
        await expect('stations','GET','/summary/channels');
        const picker=document.querySelector('#station-picker');
        check(picker.open,'station picker opens');
        const rows=picker.querySelectorAll('.station-picker-grid button');
        check(rows.length===2,'station list');
        const before=requests.length;rows[1].click();await tick();
        check(!picker.open && JSON.stringify(requests.slice(before))===JSON.stringify([['GET','/player/channels/8']]),'station picker tune');
        // Navigation controls keep web keys rather than sending viewer commands.
        await click('pad_toggle');
        check(!document.getElementById('nav-pad').hidden,'navigation pad visible');
        for(const [key,code] of [['nav_up','PageUp'],['nav_down','PageDown'],['nav_left','NavLeft'],['nav_right','NavRight'],['nav_back','Escape'],['nav_enter','Enter']])
            await expect(key,'POST','/player/web/key/'+code);
        await click('pad_toggle');
        if(document.getElementById('number-pad').hidden) await handleRemoteCommand('pad_toggle');
        // The physical player remains the authority for PIN mode.
        status.awaiting_pin=true;await pollPlayerStatus();
        check(btn('ch_prev').disabled,'locked previous disabled');
        await expect('7','POST','/player/parental/digit/7');
        check(display.textContent.includes('•'),'PIN masked');
        await expect('clear','POST','/player/parental/clear');
        const blocked=requests.length;await click('ch_prev');check(requests.length===blocked,'locked previous not sent');
        status.awaiting_pin=false;await pollPlayerStatus();
        await expect('vol_up','GET','/player/volume/up');await expect('vol_down','GET','/player/volume/down');
        await expect('mute','GET','/player/volume/mute');check(display.textContent==='MUTE','mute state');
        await expect('mute','GET','/player/volume/mute');
        check(!btn('playback_toggle').disabled,'PPV controls enabled');
        await expect('playback_prev','POST','/ppv/7/control/rewind');
        await expect('playback_toggle','POST','/ppv/7/control/pause');
        await expect('playback_toggle','POST','/ppv/7/control/play');
        await expect('playback_next','POST','/ppv/7/control/fastForward');
        await expect('playback_stop','POST','/ppv/7/control/stop');
        reject='/player/channels/previous';await expect('ch_prev','POST',reject);
        check(display.textContent==='ERROR'&&!btn('ch_prev').disabled,'auth rejection no retry and button restored');
        status.previous_channel_available=false;await pollPlayerStatus();
        check(btn('ch_prev').disabled,'unavailable previous disabled');
        check(requests.every(([,p])=>!p.startsWith('/live-tv/')),'no viewer endpoint called');
        output.textContent=JSON.stringify({checks});
    }catch(error){output.textContent=JSON.stringify({checks,error:String(error),requests,errors});}
});
"""


def fixture():
    html=(STATIC/"remote.html").read_text(encoding="utf-8")
    html=re.sub(r'<link\b[^>]*>', '', html)
    common='<script src="/static/common.js"></script>'
    assert common in html
    html=html.replace(common, '<script>'+MOCK+'</script>')
    for asset in ("fs42_client.js","remote_commands.js"):
        html=html.replace(f'<script src="/static/{asset}"></script>',
                          '<script>'+(STATIC/asset).read_text(encoding="utf-8")+'</script>')
    assert not re.search(r"<script\s+src=", html), "External scripts in fixture"
    return html.replace("</body>", '<pre id="results"></pre><script>'+SCENARIO+'</script></body>')


class PhysicalRemoteBrowserTests(unittest.TestCase):
    @unittest.skipUnless(find_chromium(), "Chromium required for physical remote DOM regression")
    def test_actual_remote_buttons_preserve_physical_routes(self):
        with tempfile.TemporaryDirectory(prefix="fs42-remote-compat-") as temp:
            folder=Path(temp); html=folder/"remote.html"; html.write_text(fixture(), encoding="utf-8")
            args=[find_chromium(),"--headless","--disable-gpu","--disable-background-networking",
                  "--no-first-run","--disable-default-apps",f"--user-data-dir={folder/'profile'}",
                  "--window-size=1024,768","--dump-dom","--virtual-time-budget=5000"]
            if os.environ.get("FS42_TEST_CHROME_NO_SANDBOX")=="1": args.append("--no-sandbox")
            result=subprocess.run([*args,html.as_uri()],capture_output=True,text=True,encoding="utf-8",
                                  errors="replace",timeout=90)
            self.assertEqual(0,result.returncode,result.stderr[-3000:])
            match=re.search(r'<pre id="results">(.*?)</pre>',result.stdout,re.DOTALL)
            self.assertIsNotNone(match,result.stderr[-3000:])
            outcome=json.loads(unescape(match.group(1)))
            self.assertNotIn("error",outcome,outcome)
            self.assertIn("no viewer endpoint called",outcome["checks"])
