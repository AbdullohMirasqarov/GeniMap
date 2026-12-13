/* A transferable public venue pin, never authentication or location sharing. */
(function (root, factory) {
  const bridge = factory();
  if (typeof module === 'object' && module.exports) module.exports = bridge;
  else root.GeniMeeting = bridge;
})(globalThis, function () {
  'use strict';
  const DAY = 86400000;
  function miniAppBase(value) {
    try {
      const u = new URL(value);
      if (u.origin !== 'https://t.me' || u.username || u.password || u.hash ||
          !/^\/[A-Za-z][A-Za-z0-9_]{4,31}(?:\/[A-Za-z0-9_]{1,64})?\/?$/.test(u.pathname) ||
          (u.search !== '' && u.search !== '?startapp' && u.search !== '?startapp=')) return null;
      return u.origin + u.pathname.replace(/\/$/, '');
    } catch { return null; }
  }
  function coordinates(input) {
    let value = String(input).trim();
    if (value.startsWith('https://')) {
      let u; try { u = new URL(value); } catch { return null; }
      if (!['https://www.google.com','https://maps.google.com'].includes(u.origin) ||
          u.username || u.password || !/^\/maps(?:\/search)?\/?$/.test(u.pathname)) return null;
      value = u.searchParams.get('query') || u.searchParams.get('q') || '';
    }
    const m = value.match(/^([+-]?\d{1,3}(?:\.\d{1,12})?)\s*,\s*([+-]?\d{1,3}(?:\.\d{1,12})?)$/);
    if (!m) return null;
    const lat = Number(m[1]), lng = Number(m[2]);
    return Math.abs(lat) <= 85 && Math.abs(lng) <= 180 ? { lat, lng } : null;
  }
  function encode(pin, when, now = Date.now()) {
    if (!pin || !Number.isFinite(pin.lat) || !Number.isFinite(pin.lng) || !Number.isFinite(when) ||
        Math.abs(pin.lat) > 85 || Math.abs(pin.lng) > 180 ||
        when < Math.floor(now / 60000) * 60000 || when > now + 30 * DAY) return null;
    return 'gm1_' + [Math.round(pin.lat * 1e5), Math.round(pin.lng * 1e5), Math.floor(when / 60000)]
      .map(n => n.toString(36)).join('_');
  }
  function decode(token, now = Date.now()) {
    if (typeof token !== 'string' || token.length > 40 || !/^gm1_-?[0-9a-z]{1,6}_-?[0-9a-z]{1,6}_[0-9a-z]{1,7}$/.test(token)) return null;
    const [a,b,c] = token.slice(4).split('_').map(v => parseInt(v,36));
    if (Math.abs(a) > 8500000 || Math.abs(b) > 18000000) return null;
    if ([a,b,c].map(n=>n.toString(36)).join('_') !== token.slice(4)) return null;
    const when = c * 60000;
    if (when < Date.UTC(2025,0,1) || when > now + 31*DAY) return null;
    return {lat:a / 1e5,lng:b / 1e5,when,expired:now >= when + DAY};
  }
  function launchUrl(base, token) {
    const u = miniAppBase(base);
    return u && /^gm1_[a-z0-9_-]{5,35}$/.test(token) ? u+'?startapp='+token : null;
  }
  function meetingMessage(text, base, now = Date.now()) {
    const match = /^Uchrashuv joyi: ([^\r\n]{1,100})\n(https:\/\/t\.me\/[^\s]+)$/.exec(text);
    if (!match || !miniAppBase(base)) return null;
    let u; try { u = new URL(match[2]); } catch {return null;}
    const token = u.searchParams.get('startapp'), pin = decode(token,now);
    if (!pin || launchUrl(base,token) !== match[2]) return null;
    return {...pin, title:match[1], url:match[2], token};
  }
  function directions(pin) {
    return 'https://www.google.com/maps/search/?api=1&query='+encodeURIComponent(pin.lat+','+pin.lng);
  }
  function formatTime(when) {
    const parts = Object.fromEntries(new Intl.DateTimeFormat('en-GB',{
      timeZone:'Asia/Tashkent', day:'2-digit', month:'2-digit', year:'numeric',
      hour:'2-digit', minute:'2-digit', hourCycle:'h23'
    }).formatToParts(when).map(p=>[p.type,p.value]));
    return parts.day+'.'+parts.month+'.'+parts.year+' · '+parts.hour+':'+parts.minute+' (UZT)';
  }
  return {miniAppBase,coordinates,encode,decode,launchUrl,meetingMessage,directions,formatTime};
});
