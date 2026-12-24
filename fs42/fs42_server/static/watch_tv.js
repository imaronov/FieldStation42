/* Watch TV: one authorized viewer per page, with server-authoritative playback. */
(function () {
    'use strict';

    // The status names match ViewerState in the version 1 service contract.
    const labels = Object.freeze({
        tuning: 'Tuning',
        playing: 'Playback ready',
        buffering: 'Buffering',
        building_schedule: 'Building schedule',
        off_air: 'Off air',
        locked: 'Channel locked',
        unsupported: 'Unsupported channel',
        technical_difficulty: 'Technical difficulty',
        disconnected: 'Not connected'
    });

    function renderStatus(status) {
        const value = typeof status === 'string' && Object.prototype.hasOwnProperty.call(labels, status)
            ? status : 'disconnected';
        const indicator = document.getElementById('watch-tv-status');
        const label = document.getElementById('watch-tv-status-label');
        if (indicator && label) {
            indicator.dataset.status = value;
            label.textContent = labels[value];
        }
    }

    function initialize() {
        renderStatus('disconnected');
        setupPreferences();
        const video = document.getElementById('watch-tv-video');
        if (video) setupPlayer(video);
    }

    // Match the console's theme contract; only these two presentation keys
    // are read or written. No viewer, credentials, channel or playback state.
    function setupPreferences() {
        const toggle = document.getElementById('watch-tv-preferences-toggle');
        const panel = document.getElementById('watch-tv-preferences');
        if (!toggle || !panel || !document.body || !panel.querySelectorAll) return;
        const themeLink = document.getElementById('theme-css');
        const themes = ['default', 'default_alt', 'default_clean', 'default_retro'];
        const scales = ['auto', 'small', 'large', 'extra-large'];
        const themeKey = 'fs42-theme', scaleKey = 'fs42-watch-tv-scale';
        const themeButtons = Array.from(panel.querySelectorAll('[data-watch-theme]'));
        const scaleButtons = Array.from(panel.querySelectorAll('[data-watch-scale]'));
        const read = key => {
            try { return window.localStorage.getItem(key); } catch (_) { return null; }
        };
        const save = (key, value) => {
            try { window.localStorage.setItem(key, value); } catch (_) { /* Page-local fallback. */ }
        };
        function applyTheme(value, persist = false) {
            const theme = themes.includes(value) ? value : 'default';
            document.body.dataset.watchTheme = theme;
            if (themeLink) themeLink.setAttribute('href', '/static/themes/' + theme + '.css');
            themeButtons.forEach(button => button.setAttribute('aria-pressed', String(button.dataset.watchTheme === theme)));
            if (persist) save(themeKey, theme);
        }
        function applyScale(value, persist = false) {
            const scale = scales.includes(value) ? value : 'auto';
            document.body.dataset.watchScale = scale;
            scaleButtons.forEach(button => button.setAttribute('aria-pressed', String(button.dataset.watchScale === scale)));
            if (persist) save(scaleKey, scale);
        }
        function setExpanded(expanded) {
            panel.hidden = !expanded;
            toggle.setAttribute('aria-expanded', String(expanded));
        }
        applyTheme(read(themeKey));
        applyScale(read(scaleKey));
        toggle.addEventListener('click', () => setExpanded(panel.hidden));
        themeButtons.forEach(button => button.addEventListener('click', () => applyTheme(button.dataset.watchTheme, true)));
        scaleButtons.forEach(button => button.addEventListener('click', () => applyScale(button.dataset.watchScale, true)));
        panel.addEventListener('keydown', event => {
            if (event.key === 'Escape' && !event.defaultPrevented && !event.isComposing) {
                event.preventDefault();
                setExpanded(false);
                toggle.focus();
            }
        });
    }

    function setupPlayer(video) {
        const byId = id => document.getElementById('watch-tv-' + id);
        const connectButton = byId('connect'), previousButton = byId('previous'),
            disconnectButton = byId('disconnect'), list = byId('channel-list');
        const remote = window.fs42RemoteCommands.viewer(tune);
        const prefix = '/live-tv/v1/viewers';
        const opaque = /^[A-Za-z0-9_-]{1,128}$/;
        const nativeHls = Boolean(video.canPlayType('application/vnd.apple.mpegurl'));
        let viewer = null, state = null, channels = [], heartbeatMs = 10000,
            heartbeatTimer, recoveryTimer, boundaryTimer, stallTimer, recoveryController,
            generation = 0, playbackGeneration = 0, busy = false, connected = false,
            plan = null, planClock = 0, planServerTime = 0, recoveryBlocked = false,
            delivery = nativeHls ? 'hls' : 'progressive';
        let guide = [], guideClock = 0, guideServerTime = 0, guideRevision = null,
            guideController = null, programTimer = null, playingProgram = null;
        const channelButtons = new Map(), guideRows = new Map();

        // Navigation is local UI state only; activation still goes through the
        // native button/link click handlers and the existing viewer commands.
        function navigable(element) {
            return element && element.dataset.watchNav !== undefined && !element.disabled && element.getAttribute('aria-disabled') !== 'true' &&
                element.getClientRects().length > 0;
        }
        function focusControl(element, scroll = true) {
            if (!navigable(element)) return false;
            element.focus({preventScroll: true});
            if (scroll) element.scrollIntoView({block: 'nearest', inline: 'nearest'});
            return true;
        }
        function preferredControl() {
            const selected = channelButtons.get(state?.channel_number);
            return [selected, ...channelButtons.values(), connectButton, disconnectButton, previousButton]
                .find(navigable);
        }
        function syncNodes(container, nodes) {
            const old = Array.from(container.children);
            if (old.length === nodes.length && old.every((node, i) => node === nodes[i])) return;
            const active = document.activeElement, index = old.indexOf(active);
            container.replaceChildren(...nodes);
            if (index < 0) return; // Never steal focus from video or another region.
            if (nodes.includes(active) && !active.disabled) { active.focus({preventScroll: true}); return; }
            const nearest = nodes[Math.min(index, nodes.length - 1)];
            if (!focusControl(nearest)) focusControl(preferredControl());
        }
        function directionalTarget(origin, candidates, key, alignedOnly = false) {
            const start = origin.getBoundingClientRect();
            const horizontal = key === 'ArrowLeft' || key === 'ArrowRight';
            const sign = key === 'ArrowLeft' || key === 'ArrowUp' ? -1 : 1;
            let best = null, bestScore = Infinity;
            const axes = r => horizontal ? [r.left, r.right, r.top, r.bottom] : [r.top, r.bottom, r.left, r.right];
            const [a, b, c, d] = axes(start);
            for (const candidate of candidates) {
                if (candidate === origin) continue;
                const [x, y, u, v] = axes(candidate.getBoundingClientRect());
                const forward = sign * ((x + y) - (a + b)) / 2;
                if (forward <= 1) continue;
                const gap = Math.max(0, sign > 0 ? x - b : a - y);
                const crossGap = Math.max(0, u - d, c - v);
                if (alignedOnly && crossGap > 0) continue;
                const crossCenter = Math.abs((u + v) - (c + d)) / 2;
                // Favor nearby controls that overlap the movement axis; allow
                // diagonals when a responsive row or neighboring panel ends.
                const score = gap + crossGap * 3 + crossCenter * 0.25 + forward * 0.1;
                if (score < bestScore) { bestScore = score; best = candidate; }
            }
            return best;
        }
        function navigate(event) {
            if (event.defaultPrevented || event.isComposing || event.altKey || event.ctrlKey ||
                event.metaKey || event.shiftKey || document.fullscreenElement || document.webkitFullscreenElement) return;
            const origin = event.target === document || event.target === window ? document.activeElement : event.target;
            const onControl = origin?.dataset?.watchNav !== undefined;
            const fromPage = origin === document.body || origin === document.documentElement;
            // Native video (including retargeted shadow controls), editable
            // elements, ordinary links outside Watch TV and Tab stay untouched.
            if (!onControl && !fromPage) return;
            const legacy = {37:'ArrowLeft', 38:'ArrowUp', 39:'ArrowRight', 40:'ArrowDown', 13:'Enter'};
            const aliases = {Left:'ArrowLeft', Up:'ArrowUp', Right:'ArrowRight', Down:'ArrowDown'};
            const key = aliases[event.key] || ((!event.key || event.key === 'Unidentified') ? legacy[event.keyCode] : event.key);
            if (onControl && (key === 'Enter' || key === ' ' || key === 'Spacebar' || key === 'OK' || key === 'Select')) {
                // Standard Enter/Space keep native browser activation; TV OK
                // aliases use the same click once, never a second tune path.
                if (event.repeat || !navigable(origin)) { event.preventDefault(); return; }
                if (key === 'OK' || key === 'Select' || (key === 'Enter' && event.key !== 'Enter')) {
                    if (origin.tagName === 'BUTTON' || origin.tagName === 'A') { event.preventDefault(); origin.click(); }
                }
                return;
            }
            if (!['ArrowLeft','ArrowRight','ArrowUp','ArrowDown'].includes(key)) return;
            const candidates = Array.from(document.querySelectorAll('[data-watch-nav]')).filter(navigable);
            // A tall read-only guide card may contain more than one screen of
            // programs. Let the D-pad reveal its remaining text before leaving it.
            if (onControl && origin.dataset.watchNav === 'guide' && (key === 'ArrowDown' || key === 'ArrowUp')) {
                const rect = origin.getBoundingClientRect(), height = window.innerHeight;
                const distance = key === 'ArrowDown' ? rect.bottom - height : -rect.top;
                if (rect.height > height && distance > 2) {
                    event.preventDefault();
                    window.scrollBy(0, (key === 'ArrowDown' ? 1 : -1) * Math.min(distance, height * 0.8));
                    return;
                }
            }
            // Prefer same-row/column movement within a channel or guide grid,
            // including items outside the visible scroll rail. At its edge,
            // allow movement to adjacent page regions.
            const sameGrid = onControl && ['channel', 'guide'].includes(origin.dataset.watchNav)
                ? candidates.filter(candidate => candidate.dataset.watchNav === origin.dataset.watchNav) : [];
            // Clipped rail entries are valid for moving within the rail, but
            // must not appear to sit over another panel when entering it.
            const railRect = list.getBoundingClientRect();
            const crossRegion = candidates.filter(candidate => {
                if (candidate.dataset.watchNav !== 'channel') return true;
                const rect = candidate.getBoundingClientRect();
                return rect.bottom > railRect.top && rect.top < railRect.bottom;
            });
            // When leaving a side rail toward the player, prefer its actions
            // over header preferences; Up still reaches the header normally.
            const playerActions = [connectButton, disconnectButton, previousButton].filter(navigable);
            const towardPlayer = onControl && origin.dataset.watchNav === 'channel' &&
                key === 'ArrowLeft' && playerActions.some(control => control.getBoundingClientRect().right <= railRect.left);
            const target = fromPage ? preferredControl() || candidates[0] :
                directionalTarget(origin, sameGrid, key, true) ||
                (towardPlayer && directionalTarget(origin, playerActions, key)) ||
                directionalTarget(origin, crossRegion, key);
            if (target || onControl) event.preventDefault();
            if (target) focusControl(target);
        }

        async function api(path, method = 'GET', body, signal) {
            const options = {method, credentials: 'same-origin', cache: 'no-store', signal};
            if (body !== undefined) {
                options.headers = {'Content-Type': 'application/json'};
                options.body = JSON.stringify(body);
            }
            const response = await fetch(path, options);
            if (response.status === 204) return null;
            const data = await response.json().catch(() => ({}));
            if (!response.ok) {
                const error = new Error('Live TV request failed');
                error.status = response.status;
                error.code = data.code;
                error.retryMs = data.retry_after_ms || Number(response.headers.get('Retry-After')) * 1000;
                throw error;
            }
            return data;
        }

        function path(suffix = '') { return prefix + '/' + viewer + suffix; }
        function currentAt(program, now) {
            return program && typeof program.title === 'string' &&
                Number.isFinite(program.program_start_ms) && Number.isFinite(program.program_end_ms) &&
                program.program_start_ms <= now && now < program.program_end_ms;
        }
        function guideNow() { return guideServerTime + (performance.now() - guideClock); }
        function minutes(ms, remaining = false) { return `${Math.max(0, (remaining ? Math.ceil : Math.floor)(ms / 60000))} min`; }
        function renderProgram() {
            clearTimeout(programTimer); programTimer = null;
            const locked = state?.locked || channels.some(c => c.channel_number === state?.channel_number && c.locked);
            const unlocked = connected && state && !locked && state.channel_number != null && !recoveryBlocked;
            const scheduled = unlocked && guideRevision === state.playback_revision && !busy
                ? guide.find(row => row.channel_number === state.channel_number)?.current : null;
            const actual = unlocked && plan && currentAt(playingProgram, serverNow());
            const now = actual ? serverNow() : guideNow();
            const program = actual ? playingProgram : currentAt(scheduled, now) ? scheduled : null;
            byId('progress-wrap').hidden = !program;
            byId('progress').value = 0;
            byId('progress-label').textContent = '';
            byId('program-title').textContent = program ? `${actual ? '' : 'Scheduled: '}${program.title}` :
                !connected || state?.channel_number == null ? 'Choose a channel to see programming.' :
                locked ? 'Channel locked.' : 'Program information unavailable.';
            if (program) {
                const elapsed = now - program.program_start_ms, duration = program.program_end_ms - program.program_start_ms;
                byId('progress').value = Math.max(0, Math.min(100, elapsed / duration * 100));
                byId('progress-label').textContent = `${minutes(elapsed)} elapsed · ${minutes(program.program_end_ms - now, true)} remaining`;
                programTimer = setTimeout(() => {
                    renderProgram();
                    if (!currentAt(program, actual ? serverNow() : guideNow())) { renderGuide(); refreshGuide(); }
                }, Math.min(1000, program.program_end_ms - now));
            }
        }
        function renderGuide() {
            const container = byId('guide-list'), nodes = [];
            const visible = new Set(channels.map(c => c.channel_number));
            for (const number of guideRows.keys()) if (!visible.has(number)) guideRows.delete(number);
            for (const channel of channels) {
                const row = guide.find(item => item.channel_number === channel.channel_number);
                const headingText = `${channel.channel_number}  ${channel.display_name || channel.network_name}`;
                const currentText = channel.locked || row?.status === 'locked' ? 'Channel locked.' :
                    currentAt(row?.current, guideNow()) ? `Now: ${row.current.title} (${row.current.start_local.replace('T', ' ')} – ${row.current.end_local.replace('T', ' ')})` : 'Current program unavailable.';
                const upcomingText = [];
                if (!channel.locked && row?.status === 'available' && Array.isArray(row.upcoming) && row.upcoming.length) {
                    for (const program of row.upcoming.slice(0, 12)) {
                        if (typeof program.title !== 'string' || typeof program.start_local !== 'string' || typeof program.end_local !== 'string') continue;
                        upcomingText.push(`${program.start_local.replace('T', ' ')} – ${program.end_local.replace('T', ' ')}: ${program.title}`);
                    }
                }
                let cached = guideRows.get(channel.channel_number);
                if (!cached) {
                    const article = document.createElement('article'); article.className = 'watch-tv-guide-row';
                    article.tabIndex = 0; article.dataset.watchNav = 'guide';
                    article.setAttribute('aria-labelledby', `watch-tv-guide-channel-${channel.channel_number}`);
                    cached = {article, signature: null}; guideRows.set(channel.channel_number, cached);
                }
                const signature = JSON.stringify([headingText, currentText, upcomingText]);
                if (cached.signature !== signature) {
                    const heading = document.createElement('h3'); heading.id = `watch-tv-guide-channel-${channel.channel_number}`;
                    heading.textContent = headingText;
                    const current = document.createElement('p'); current.textContent = currentText;
                    cached.article.replaceChildren(heading, current);
                    if (upcomingText.length) {
                        const upcoming = document.createElement('ul');
                        for (const text of upcomingText) {
                            const item = document.createElement('li'); item.textContent = text; upcoming.append(item);
                        }
                        cached.article.append(upcoming);
                    }
                    cached.signature = signature;
                }
                nodes.push(cached.article);
            }
            syncNodes(container, nodes);
            byId('guide-status').textContent = !connected ? 'Connect to see current and upcoming programs.' :
                !guide.length ? 'Program information unavailable.' : 'Current and upcoming programs (station server local time).';
        }
        function clearGuide() {
            if (guideController) guideController.abort();
            guideController = null; guide = []; guideRevision = null;
            renderGuide(); renderProgram();
        }
        async function refreshGuide() {
            if (!connected || !state || guideController) return;
            const epoch = generation, revision = state.playback_revision;
            const controller = new AbortController(); guideController = controller;
            try {
                const data = await api(path('/channels'), 'GET', undefined, controller.signal);
                if (epoch !== generation || controller !== guideController || revision !== state.playback_revision) return;
                // Legacy discovery remains usable for tuning, but is not a guide snapshot.
                if (data.viewer_id != null && (data.viewer_id !== viewer || data.instance_id !== state.instance_id ||
                    data.playback_revision !== revision)) return;
                channels = Array.isArray(data.channels) ? data.channels.filter(c => Number.isInteger(c.channel_number) && !c.hidden) : [];
                guide = data.viewer_id === viewer && Number.isFinite(data.server_time_ms) && Array.isArray(data.guide)
                    ? data.guide.filter(row => channels.some(c => c.channel_number === row.channel_number && !c.locked) || row.status === 'locked') : [];
                guideRevision = revision; guideClock = performance.now(); guideServerTime = data.server_time_ms || 0;
                renderChannels(); renderGuide(); renderProgram();
            } catch (_) {
                if (epoch === generation && controller === guideController) {
                    guide = []; guideRevision = null; renderGuide(); renderProgram();
                }
            } finally { if (controller === guideController) guideController = null; }
        }
        function slate(status, message) {
            renderStatus(status);
            byId('slate').hidden = false;
            byId('slate-title').textContent = labels[status] || labels.disconnected;
            byId('slate-message').textContent = message || '';
        }
        function clearMedia() {
            const videoWasFocused = document.activeElement === video;
            playbackGeneration++;
            clearTimeout(recoveryTimer); clearTimeout(boundaryTimer); clearTimeout(stallTimer);
            recoveryTimer = boundaryTimer = stallTimer = null;
            if (recoveryController) recoveryController.abort();
            recoveryController = null;
            plan = null; playingProgram = null; renderProgram();
            video.pause();
            video.removeAttribute('src');
            for (const track of video.querySelectorAll('track')) track.remove();
            video.load();
            video.hidden = true;
            if (videoWasFocused) focusControl(preferredControl());
        }
        function renderChannels() {
            const focused = document.activeElement, nodes = [];
            const visible = new Set(channels.map(c => c.channel_number));
            for (const number of channelButtons.keys()) if (!visible.has(number)) channelButtons.delete(number);
            for (const channel of channels) {
                let button = channelButtons.get(channel.channel_number);
                if (!button) {
                    button = document.createElement('button');
                    button.type = 'button'; button.className = 'watch-tv-channel-button';
                    button.dataset.watchNav = 'channel';
                    button.addEventListener('click', () => remote.tune(channel.channel_number));
                    channelButtons.set(channel.channel_number, button);
                }
                const label = `${channel.channel_number}  ${channel.display_name || channel.network_name}${channel.locked ? ' (locked)' : ''}`;
                if (button.textContent !== label) button.textContent = label;
                button.setAttribute('aria-current', String(state?.channel_number === channel.channel_number));
                // Busy buttons remain focusable so an in-flight tune cannot
                // blur the current channel. The existing tune guard rejects activation.
                button.disabled = !connected;
                button.setAttribute('aria-disabled', String(!connected || busy));
                nodes.push(button);
            }
            if (!channels.length) {
                const empty = document.createElement('p');
                empty.className = 'watch-tv-empty';
                empty.textContent = connected ? 'No visible supported channels.' : 'Connect to browse channels.';
                nodes.push(empty);
            }
            const channel = channels.find(c => c.channel_number === state?.channel_number);
            byId('channel-label').textContent = channel ? `${channel.channel_number} · ${channel.display_name || channel.network_name}` : 'No channel selected';
            connectButton.disabled = connected && (!busy || focused !== connectButton);
            connectButton.setAttribute('aria-disabled', String(connected || busy));
            disconnectButton.disabled = !connected;
            previousButton.disabled = !connected || state?.previous_channel_number == null;
            previousButton.setAttribute('aria-disabled', String(previousButton.disabled || busy));
            syncNodes(list, nodes);
            if ([connectButton, previousButton, disconnectButton].includes(focused) && focused.disabled) {
                focusControl(preferredControl());
            }
        }

        function applyState(next) {
            if (!next || next.viewer_id !== viewer || !Number.isSafeInteger(next.playback_revision) ||
                (state && next.instance_id !== state.instance_id)) throw new Error('Invalid viewer state');
            if (state && (next.playback_revision < state.playback_revision || next.state_version < state.state_version)) return;
            const changed = !state || next.playback_revision !== state.playback_revision || next.channel_number !== state.channel_number || next.locked !== state.locked;
            state = next;
            renderChannels();
            if (changed) {
                recoveryBlocked = false;
                clearGuide();
                clearMedia();
                if (state.locked) slate('locked', 'This channel is locked.');
                else if (state.channel_number == null) slate('tuning', 'Choose a channel.');
                else { slate('tuning', 'Preparing live playback…'); scheduleRecovery('retry', 0); }
            }
        }

        async function open(channelNumber) {
            if (busy || connected) return;
            const epoch = ++generation;
            busy = true; renderChannels(); slate('tuning', 'Connecting to Live TV…');
            try {
                const flags = await api('/summary/features');
                if (flags.live_tv_enabled !== true) throw new Error('Live TV disabled');
                const body = {capabilities: {hls: nativeHls, range: true}};
                if (Number.isInteger(channelNumber)) body.channel_number = channelNumber;
                const result = await api(prefix, 'POST', body);
                if (!opaque.test(result.viewer_id || '')) throw new Error('Invalid viewer identifier');
                if (epoch !== generation) { api(prefix + '/' + result.viewer_id, 'DELETE').catch(() => {}); return; }
                viewer = result.viewer_id; connected = true;
                heartbeatMs = Math.max(100, Math.min(15000, result.heartbeat_interval_ms || 10000));
                applyState(result.state);
                scheduleHeartbeat(0);
                await refreshGuide();
            } catch (error) {
                if (epoch !== generation) return;
                if (viewer) await disconnect();
                slate('disconnected', error.status === 401 ? 'Sign in to the console, then connect again.' : 'Live TV is unavailable. Try connecting again.');
            } finally {
                if (epoch === generation) { busy = false; renderChannels(); renderProgram(); }
            }
        }

        async function disconnect() {
            const old = viewer;
            generation++; connected = false; busy = false; viewer = null; state = null; channels = [];
            clearTimeout(heartbeatTimer); clearMedia(); clearGuide(); renderChannels(); slate('disconnected', 'Connect to watch TV.');
            if (old) await api(prefix + '/' + old, 'DELETE').catch(() => {});
        }

        function scheduleHeartbeat(delay = heartbeatMs) {
            clearTimeout(heartbeatTimer);
            if (connected) heartbeatTimer = setTimeout(heartbeat, delay);
        }
        async function heartbeat() {
            const epoch = generation;
            try {
                const next = await api(path('/heartbeat'), 'POST', {playback_revision: state.playback_revision, last_event_sequence: state.event_sequence});
                if (epoch !== generation) return;
                applyState(next);
                refreshGuide();
                if (!plan && !recoveryBlocked && !recoveryController && !recoveryTimer && !busy && !state.locked && state.channel_number != null) scheduleRecovery('retry', 0);
                scheduleHeartbeat();
            } catch (error) {
                if (epoch !== generation) return;
                if (error.status === 401 || error.status === 410) {
                    const channel = state?.channel_number;
                    await disconnect();
                    open(channel); // new credential, new live-edge plan, never replay a command
                } else {
                    clearMedia(); clearGuide(); slate('disconnected', 'Connection interrupted. Reconnecting…');
                    scheduleHeartbeat(Math.min(15000, heartbeatMs));
                }
            }
        }

        async function tune(action, args) {
            if (!connected || busy || !state) return;
            const epoch = generation;
            busy = true; recoveryBlocked = false; clearMedia(); clearGuide(); renderChannels(); slate('tuning', 'Changing channel…');
            try {
                const bytes = new Uint8Array(16); crypto.getRandomValues(bytes);
                const command_id = Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('');
                await api(path('/commands'), 'POST', {command_id, expected_playback_revision: state.playback_revision, action, args});
            } catch (_) { /* Never replay; refresh authoritative state below. */ }
            try {
                const next = await api(path('/state'));
                if (epoch !== generation) return;
                applyState(next);
                if (!state.locked && state.channel_number != null && !plan) scheduleRecovery('retry', 0);
            } catch (_) { if (epoch === generation) slate('disconnected', 'Waiting for viewer state…'); }
            finally { if (epoch === generation) { busy = false; renderChannels(); renderProgram(); refreshGuide(); } }
        }

        function scheduleRecovery(reason, delay) {
            clearTimeout(recoveryTimer);
            recoveryTimer = setTimeout(() => { recoveryTimer = null; recover(reason); }, Math.max(0, delay));
        }
        function safeMedia(url, kind) {
            if (typeof url !== 'string' || !url.startsWith(path('/'))) return false;
            const suffix = url.slice(path('/').length);
            return kind === 'subtitle' ? /^subtitles\/[A-Za-z0-9_-]{1,128}$/.test(suffix) :
                /^(media\/[A-Za-z0-9_-]{1,128}|hls\/[A-Za-z0-9_-]{1,128}\/index\.m3u8)$/.test(suffix);
        }
        function serverNow() { return planServerTime + (performance.now() - planClock); }
        async function recover(reason) {
            if (!connected || !state || state.locked || state.channel_number == null || recoveryController || recoveryBlocked) return;
            clearMedia();
            const epoch = generation, serial = playbackGeneration, revision = state.playback_revision;
            const controller = new AbortController(); recoveryController = controller;
            slate('buffering', 'Preparing current live media…');
            try {
                const result = await api(path('/recovery'), 'POST', {playback_revision: revision, reason, delivery}, controller.signal);
                if (epoch !== generation || serial !== playbackGeneration || revision !== state.playback_revision) return;
                if (result.playback_revision !== revision) return scheduleRecovery('stale_plan', 1000);
                const next = result.plan;
                if (!next || !safeMedia(next.media_url) || (next.mode === 'hls' && !nativeHls)) {
                    delivery = nativeHls && result.attempted_delivery === 'hls' ? 'hls' : 'progressive';
                    slate(next ? 'unsupported' : result.status, next ? 'Trying a compatible media format…' : 'Waiting for current programming…');
                    scheduleRecovery('retry', Math.max(1000, result.retry_after_ms || 1000));
                    return;
                }
                if (![result.server_time_ms, next.valid_until_ms, next.seek_ms, next.source_start_ms, next.source_end_ms].every(Number.isFinite)) throw new Error('Invalid plan');
                if (next.valid_until_ms <= result.server_time_ms) return scheduleRecovery('stale_plan', 1000);
                plan = next; planClock = performance.now(); planServerTime = result.server_time_ms;
                playingProgram = currentAt(result.program, result.server_time_ms) ? result.program : null;
                renderProgram();
                delivery = next.mode === 'hls' ? 'hls' : 'progressive';
                video.src = next.media_url;
                if (safeMedia(next.subtitle_url, 'subtitle')) {
                    const track = document.createElement('track'); track.kind = 'subtitles'; track.src = next.subtitle_url; track.default = true; video.append(track);
                }
                video.hidden = false; byId('slate').hidden = true; video.load();
                boundaryTimer = setTimeout(() => recover('stale_plan'), Math.max(0, next.valid_until_ms - serverNow()));
            } catch (error) {
                if (epoch !== generation || serial !== playbackGeneration || error.name === 'AbortError') return;
                if (error.status === 401 || error.status === 403 || error.status === 409) {
                    if (error.status !== 409) {
                        recoveryBlocked = true;
                        clearGuide();
                        slate('disconnected', 'Playback authorization lost. Waiting for viewer state.');
                    }
                    try {
                        const next = await api(path('/state'));
                        if (epoch === generation && serial === playbackGeneration) applyState(next);
                    } catch (_) { /* heartbeat handles expiration */ }
                    if (epoch === generation && !state?.locked && error.status === 409) scheduleRecovery('stale_plan', 1000);
                } else {
                    slate('technical_difficulty', 'Playback unavailable. Retrying…');
                    scheduleRecovery('retry', Math.min(30000, Math.max(1000, error.retryMs || 2000)));
                }
            } finally { if (recoveryController === controller) recoveryController = null; }
        }

        video.addEventListener('loadedmetadata', () => {
            if (!plan) return;
            const seek = (plan.seek_ms + Math.max(0, serverNow() - planServerTime)) / 1000;
            if (serverNow() >= plan.valid_until_ms || seek >= (plan.source_end_ms - plan.source_start_ms) / 1000) return recover('stale_plan');
            try { video.currentTime = seek; } catch (_) { recover('media_error'); return; }
            video.play().catch(() => { if (plan) renderStatus('playing'); }); // native play control handles autoplay restrictions
        });
        function syncLivePosition() {
            if (!plan || video.seeking) return;
            const seek = (plan.seek_ms + Math.max(0, serverNow() - planServerTime)) / 1000;
            if (serverNow() >= plan.valid_until_ms || seek >= (plan.source_end_ms - plan.source_start_ms) / 1000) {
                recover('stale_plan'); return;
            }
            // Native controls may seek or resume a pause; remain on the server's
            // current entry, not a client-selected historical playback position.
            if (Math.abs(video.currentTime - seek) > 5) {
                try { video.currentTime = seek; } catch (_) { recover('media_error'); }
            }
        }
        video.addEventListener('playing', () => { clearTimeout(stallTimer); if (plan) { renderStatus('playing'); syncLivePosition(); } });
        video.addEventListener('seeked', syncLivePosition);
        video.addEventListener('timeupdate', () => { if (!video.paused) syncLivePosition(); });
        video.addEventListener('waiting', () => {
            if (!plan) return;
            renderStatus('buffering'); clearTimeout(stallTimer);
            stallTimer = setTimeout(() => { if (plan && !video.paused) recover(nativeHls ? 'buffering' : 'media_error'); }, 5000);
        });
        video.addEventListener('error', () => { if (plan) recover('media_error'); });
        video.addEventListener('ended', () => { if (plan) recover('ended'); });
        connectButton.addEventListener('click', () => open());
        previousButton.addEventListener('click', () => remote.previous());
        disconnectButton.addEventListener('click', disconnect);
        window.addEventListener('keydown', navigate);
        window.addEventListener('pagehide', () => {
            if (viewer) fetch(path(), {method: 'DELETE', credentials: 'same-origin', keepalive: true}).catch(() => {});
            generation++; connected = false; viewer = null; state = null; channels = []; busy = false;
            clearTimeout(heartbeatTimer); clearMedia(); clearGuide();
        });
        window.addEventListener('pageshow', () => { if (!connected) { renderChannels(); slate('disconnected', 'Connect to watch TV.'); } });
        renderChannels(); renderGuide(); renderProgram();
    }

    // Keep the shell's existing presentation hook; session credentials are not exposed.
    window.fs42WatchTV = Object.freeze({ renderStatus });
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', initialize, { once: true });
    } else {
        initialize();
    }
}());
