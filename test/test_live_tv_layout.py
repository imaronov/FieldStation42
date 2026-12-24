"""Render the real Watch TV markup/styles in isolated Chromium viewports.

No running console, viewer credentials, media source, or network is needed.
The browser fixture substitutes presentation states only; the real player
state machine is tested separately by test_live_tv_browser.py.
"""

from html import escape, unescape
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


STATIC = Path(__file__).resolve().parents[1] / "fs42/fs42_server/static"
VIEWPORTS = (
    (320, 568, "phone-narrow", "stack", 1),
    (390, 844, "phone", "stack", 1),
    (844, 390, "phone-landscape", "rail", 1),
    (768, 1024, "tablet-portrait", "stack", 2),
    (1024, 1366, "tablet-large-portrait", "stack", 2),
    (1024, 768, "tablet-landscape", "rail", 1),
    (1440, 900, "desktop", "rail", 1),
    (1920, 1080, "tv-1080p", "rail", 1),
    (3840, 2160, "tv-4k", "rail", 1),
)


def find_chromium():
    configured = os.environ.get("FS42_TEST_CHROME")
    if configured:
        return configured
    for executable in ("chromium", "chromium-browser", "google-chrome", "chrome", "msedge"):
        if path := shutil.which(executable):
            return path
    if os.name == "nt":
        for path in (Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Google/Chrome/Application/chrome.exe",
                     Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Microsoft/Edge/Application/msedge.exe"):
            if path.is_file():
                return str(path)
    return None


def page_markup():
    html = (STATIC / "watch_tv.html").read_text(encoding="utf-8")
    for asset in ("themes/default.css", "watch_tv.css"):
        css = (STATIC / asset).read_text(encoding="utf-8")
        html = re.sub(r'<link\b[^>]*href="/static/' + re.escape(asset) + r'"[^>]*>',
                      lambda _: "<style>" + css + "</style>", html)
    # Exercise actual HTML/CSS without scripts issuing a viewer session.
    return re.sub(r'<script\b[^>]*src="/static/(?:watch_tv|remote_commands)\.js"[^>]*></script>', '', html)


def fixture_html(viewports=VIEWPORTS, *, populate=True, scale="auto"):
    html = page_markup().replace('<body class="watch-tv-page">', f'<body class="watch-tv-page" data-watch-scale="{scale}">')
    if scale != "auto":
        html = html.replace('aria-label="Appearance preferences" hidden', 'aria-label="Appearance preferences"')
    markup = escape(html, quote=True)
    frames = "".join(f'<iframe title="{name}" data-name="{name}" srcdoc="{markup}" '
                     f'style="width:{width}px;height:{height}px;display:block;border:0"></iframe>'
                     for width, height, name, _, _ in viewports)
    script = r"""
function measure(doc) {
    const q = selector => doc.querySelector(selector);
    const rect = node => {
        const r = node.getBoundingClientRect();
        return {x:r.x, y:r.y, right:r.right, bottom:r.bottom, width:r.width, height:r.height};
    };
    const player = q('.watch-tv-player'), rail = q('.watch-tv-channels'), list = q('#watch-tv-channel-list');
    const screen = q('#watch-tv-screen'), video = q('#watch-tv-video'), slate = q('#watch-tv-slate');
    const style = node => doc.defaultView.getComputedStyle(node);
    const root = doc.documentElement;
    return {
        width:root.clientWidth, scrollWidth:root.scrollWidth, player:rect(player), rail:rect(rail),
        screen:rect(screen), slate:rect(slate), video:rect(video), objectFit:style(video).objectFit,
        videoHidden:video.hidden, slateHidden:slate.hidden,
        columns:style(list).gridTemplateColumns.trim().split(/\s+/).length,
        list:rect(list), listClientHeight:list.clientHeight, listScrollHeight:list.scrollHeight,
        guide:rect(q('.watch-tv-guide')), guideFits:q('.watch-tv-guide').scrollWidth<=q('.watch-tv-guide').clientWidth+1,
        progress:rect(q('#watch-tv-progress')),
        listClientWidth:list.clientWidth, listScrollWidth:list.scrollWidth,
        overflowY:style(list).overflowY, fontSize:parseFloat(style(doc.body).fontSize),
        controls:Array.from(doc.querySelectorAll('.watch-tv-actions button, .watch-tv-channel-button, .watch-tv-home, #watch-tv-preferences-toggle, .watch-tv-preferences:not([hidden]) button'), rect),
        channelTextFits:Array.from(list.querySelectorAll('button')).every(button => {
            const range=doc.createRange(); range.selectNodeContents(button);
            const text=range.getBoundingClientRect(), bounds=button.getBoundingClientRect();
            return text.top>=bounds.top-1 && text.bottom<=bounds.bottom+1 &&
                text.left>=bounds.left-1 && text.right<=bounds.right+1;
        })
    };
}
function populate(doc) {
    const q = selector => doc.querySelector(selector), list = q('#watch-tv-channel-list');
    list.replaceChildren();
    for(let i=1;i<=36;i++) {
        const button=doc.createElement('button');
        button.type='button'; button.className='watch-tv-channel-button';
        button.textContent=i+'  '+(i===3?'Long international channel name with several additional words':i===8?'W'.repeat(95):'Channel '+i)+(i===9?' (locked)':'');
        button.setAttribute('aria-current', String(i===2)); list.append(button);
    }
    q('#watch-tv-channel-label').textContent='3 · Long international channel name with several additional words';
    q('#watch-tv-connect').disabled=true;
    q('#watch-tv-previous').disabled=false;
    q('#watch-tv-disconnect').disabled=false;
    q('#watch-tv-slate').hidden=true;
    q('#watch-tv-video').hidden=false;
    q('#watch-tv-status').dataset.status='playing';
    q('#watch-tv-status-label').textContent='Playback ready';
    q('#watch-tv-program-title').textContent='Long scheduled program title with multiple words and '+ 'W'.repeat(95);
    q('#watch-tv-progress-wrap').hidden=false;
    q('#watch-tv-progress').value=54;
    q('#watch-tv-progress-label').textContent='32 min elapsed | 28 min remaining';
    for(let i=1;i<=4;i++) {
        const row=doc.createElement('article'); row.className='watch-tv-guide-row';
        const heading=doc.createElement('h3'); heading.textContent='Channel '+i;
        const current=doc.createElement('p'); current.textContent='Now: '+ 'W'.repeat(95);
        const upcoming=doc.createElement('ul'), item=doc.createElement('li'); item.textContent='2026-12-23 12:00 - 13:00: Upcoming program';
        upcoming.append(item); row.append(heading,current,upcoming); q('#watch-tv-guide-list').append(row);
    }
}
window.addEventListener('load', () => {
    const results={};
    for(const frame of document.querySelectorAll('iframe')) {
        const doc=frame.contentDocument;
        const empty=measure(doc);
        if (POPULATE) populate(doc);
        const filled=measure(doc);
        const list=doc.querySelector('#watch-tv-channel-list');
        list.scrollTop=list.scrollHeight;
        const last=list.lastElementChild.getBoundingClientRect();
        const bottom=list.getBoundingClientRect().bottom;
        results[frame.dataset.name]={empty,filled,lastReachable:last.bottom<=bottom+1};
        list.scrollTop=0;
    }
    document.getElementById('results').textContent=JSON.stringify(results);
});
""".replace("POPULATE", "true" if populate else "false")
    return ('<!doctype html><html><head><meta charset="utf-8"><style>body{margin:0;background:#0d1117} '
            'pre{display:none}</style></head><body>' + frames + '<pre id="results"></pre><script>' + script + '</script></body></html>')


class WatchLayoutTests(unittest.TestCase):
    @unittest.skipUnless(find_chromium(), "Chromium executable required for rendered layout verification")
    def test_rendered_viewports_with_empty_and_populated_channel_lists(self):
        self.check_viewports("auto")

    @unittest.skipUnless(find_chromium(), "Chromium executable required for scaled layout verification")
    def test_extra_large_open_preferences_and_populated_layouts(self):
        self.check_viewports("extra-large")

    def check_viewports(self, scale):
        with tempfile.TemporaryDirectory(prefix="fs42-watch-layout-") as tmp:
            folder = Path(tmp)
            fixture = folder / "layout.html"
            fixture.write_text(fixture_html(scale=scale), encoding="utf-8")
            args = [find_chromium(), "--headless", "--disable-gpu", "--disable-background-networking",
                    "--no-first-run", "--disable-default-apps", f"--user-data-dir={folder / 'profile'}",
                    "--window-size=1024,768", "--dump-dom", "--virtual-time-budget=2000"]
            if os.environ.get("FS42_TEST_CHROME_NO_SANDBOX") == "1":
                args.append("--no-sandbox")
            result = subprocess.run([*args, fixture.as_uri()], capture_output=True, text=True,
                                    encoding="utf-8", errors="replace", timeout=90)
            self.assertEqual(0, result.returncode, result.stderr[-3000:])
            match = re.search(r'<pre id="results">(.*?)</pre>', result.stdout, re.DOTALL)
            self.assertIsNotNone(match, result.stderr[-3000:])
            results = json.loads(unescape(match.group(1)))

        for width, _, name, layout, columns in VIEWPORTS:
            with self.subTest(viewport=name):
                empty, filled = results[name]["empty"], results[name]["filled"]
                self.assertTrue(empty["videoHidden"])
                self.assertFalse(empty["slateHidden"])
                self.assertGreaterEqual(empty["slate"]["y"], empty["screen"]["y"] - 1)
                self.assertLessEqual(empty["slate"]["bottom"], empty["screen"]["bottom"] + 1)
                self.assertFalse(filled["videoHidden"])
                self.assertTrue(filled["slateHidden"])
                self.assertEqual("contain", filled["objectFit"])
                self.assertAlmostEqual(filled["video"]["width"], filled["screen"]["width"], delta=1)
                self.assertAlmostEqual(filled["video"]["height"], filled["screen"]["height"], delta=1)
                self.assertEqual(columns, filled["columns"])
                self.assertTrue(filled["guideFits"])
                self.assertGreaterEqual(filled["guide"]["y"], filled["player"]["bottom"])
                self.assertLessEqual(filled["progress"]["right"], filled["player"]["right"])
                for state in (empty, filled):
                    self.assertLessEqual(state["scrollWidth"], state["width"] + 1, state)
                    self.assertLessEqual(state["listScrollWidth"], state["listClientWidth"] + 1, state)
                    self.assertTrue(state["channelTextFits"], state)
                    for control in state["controls"]:
                        self.assertGreaterEqual(control["height"], 43.9, control)
                        self.assertGreaterEqual(control["x"], 0)
                        self.assertLessEqual(control["right"], state["width"] + 1)
                    if layout == "stack":
                        self.assertGreaterEqual(state["rail"]["y"], state["player"]["bottom"])
                        self.assertEqual("visible", state["overflowY"])
                    else:
                        self.assertGreaterEqual(state["rail"]["x"], state["player"]["right"])
                        self.assertAlmostEqual(state["rail"]["y"], state["player"]["y"], delta=1)
                        self.assertEqual("auto", state["overflowY"])
                if layout == "rail":
                    self.assertGreater(filled["listScrollHeight"], filled["listClientHeight"])
                    self.assertTrue(results[name]["lastReachable"])
                if name.startswith("tv-"):
                    self.assertGreaterEqual(filled["fontSize"], 20 if width == 1920 else 32)
                    self.assertGreaterEqual(filled["player"]["x"], width * 0.025)
                    self.assertGreaterEqual(min(c["height"] for c in filled["controls"]), 52)
