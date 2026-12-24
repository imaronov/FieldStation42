/* Shared remote tuning interface. The caller explicitly supplies its target
 * transport; adapters never discover sessions or fall back to physical control. */
(function () {
    'use strict';
    function physical(api) {
        return Object.freeze({
            tune: channel => api.get(`player/channels/${channel}`),
            channelUp: () => api.get('player/channels/up'),
            channelDown: () => api.get('player/channels/down'),
            previous: () => api.post('player/channels/previous'),
            // Guide remains a physical-only capability until viewer support exists.
            guide: () => api.post('player/channels/guide')
        });
    }
    function viewer(send) {
        return Object.freeze({
            tune: channel => send('tune', {channel_number: channel}),
            channelUp: () => send('channel_up', {}),
            channelDown: () => send('channel_down', {}),
            previous: () => send('previous', {})
        });
    }
    window.fs42RemoteCommands = Object.freeze({physical, viewer});
})();
