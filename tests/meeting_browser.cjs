/* npm install leaflet@1.9.4 playwright; npx playwright install chromium; node tests/meeting_browser.cjs */
'use strict';
const assert = require('node:assert/strict');
const path = require('node:path');
const fs = require('node:fs');
const { chromium } = require('playwright');
const root = path.join(__dirname, '..');
const leaflet = path.dirname(require.resolve('leaflet/dist/leaflet.js'));
const bridge = require('../templates/meeting-bridge.js');
const gm2 = 'gm2_' + 'm'.repeat(24);
const gml = 'gml_' + 'p'.repeat(24);
const when = Date.now() + 60000;
const tile = '<svg xmlns="http://www.w3.org/2000/svg" width="256" height="256"><rect width="256" height="256" fill="#17212b"/></svg>';

(async () => {
  const browser = await chromium.launch({
    executablePath: process.env.CHROMIUM_PATH || undefined, args: ['--no-sandbox']
  });
  try {
    const ctx = await browser.newContext({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });
    ctx.setDefaultTimeout(10000);
    let start = gm2, loggedIn = true;
    let status = {
      title: 'Kutubxona', when, lat: 41.31, lng: 69.24, version: 5, map_available: true,
      self_arrived: false, partner_arrived: false, confirmed: true, can_arrive: true, can_friend: false
    };
    let arrivalStale = true;
    const actions = [], bad = [];
    await ctx.addInitScript(() => {
      window.gpsCalls = 0;
      Object.defineProperty(navigator, 'geolocation', { value: {
        getCurrentPosition() { ++window.gpsCalls; }, watchPosition() { ++window.gpsCalls; }
      }});
    });
    await ctx.route('**/*', async route => {
      const url = new URL(route.request().url()), endpoint = url.pathname;
      const json = (obj, status = 200) => route.fulfill({ status, json: obj });
      if (url.hostname === 'map.test') {
        if (endpoint === '/') return route.fulfill({ contentType:'text/html', path: path.join(root,'templates/index.html') });
        if (endpoint === '/meeting-bridge.js') return route.fulfill({ path: path.join(root,'templates/meeting-bridge.js') });
        if (endpoint === '/map_config') return json({ provider:'carto',
          tile_url:'https://tiles.test/dark/{z}/{x}/{y}.png',
          attribution:'Test basemap', max_zoom:20 });
        if (endpoint === '/meet_bridge') {
          const body = route.request().postDataJSON();
          assert.equal(body.token, start);
          assert.equal(body.init_data, 'signed mock ' + start);
          actions.push(body);
          if (body.action === 'pair') return json({ code: '00420073' });
          if (body.action === 'arrive') {
            if (arrivalStale) {
              arrivalStale = false;
              assert.equal(body.version, 5);
              status = { ...status, version: 6 };
              return json({ detail: 'Uchrashuv yangilandi.' }, 409);
            }
            assert.equal(body.version, 6);
            status = { ...status, self_arrived: true, can_arrive: false };
          }
          if (body.action === 'friend') return json({ status:'pending' });
          return json(status);
        }
        bad.push(endpoint);
      }
      if (url.hostname === 'telegram.org') return route.fulfill({contentType:'application/javascript',
        body:'window.Telegram={WebApp:{initData:'+JSON.stringify(loggedIn?'signed mock '+start:'')+
             ',initDataUnsafe:{start_param:'+JSON.stringify(loggedIn?start:'')+
             '},ready(){},expand(){},setHeaderColor(){},setBackgroundColor(){}}};'});
      if (url.hostname === 'unpkg.com') {
        const file = endpoint.match(/\/(leaflet\.(?:js|css)|images\/[\w-]+\.png)$/)?.[1];
        if(file) return route.fulfill({ path: path.join(leaflet, file) });
      }
      if (url.hostname === 'tiles.test') return route.fulfill({ contentType:'image/svg+xml', body:tile });
      return route.abort();
    });

    const page = await ctx.newPage();
    const errors = [];
    page.on('pageerror', err => errors.push(err.message));
    const load = () => page.goto('https://map.test/?tgWebAppStartParam='+start);
    await load();
    await page.getByRole('heading',{name:'Kutubxona'}).waitFor();
    await page.locator('#gm-meeting-map img.leaflet-tile-loaded[src*="/dark/"]').first().waitFor();
    await page.getByRole('button',{name:'Yetib keldim'}).click();
    await page.getByText('Uchrashuv yangilandi.').waitFor();
    await page.getByRole('button',{name:'Yetib keldim'}).click();
    await page.getByText('✓ Siz yetib keldingiz').waitFor();
    await page.getByText('Kelganingiz GeniMeet suhbatida ko‘rinadi.').waitFor();
    assert.equal(await page.locator('#gm-meeting-arrive').isVisible(),false);
    status = { ...status, partner_arrived:true, can_friend:true, map_available:false, lat:null, lng:null };
    // An already-open view receives partner arrival and expired-map state via polling.
    await page.getByText('✓ Sherigingiz yetib keldi').waitFor();
    assert.equal(await page.locator('#gm-meeting-map').isVisible(),false);
    assert.equal(await page.locator('#gm-meeting-directions').isVisible(),false);
    await page.getByRole('button',{name:'Do‘stlik so‘rovi'}).click();
    await page.getByText(/maxfiylik sozlamalariga muvofiq/).waitFor();
    assert.equal(actions.filter(e=>e.action==='friend').length,0);
    await page.getByRole('button',{name:'Bekor qilish'}).click();
    await page.getByRole('button',{name:'Do‘stlik so‘rovi'}).click();
    await page.getByRole('button',{name:'So‘rov yuborish'}).click();
    await page.getByText(/Sherigingiz uni.*So‘rovlar/).waitFor();
    assert.equal(actions.filter(e=>e.action==='friend').length,1);

    start = gml;
    await load();
    await page.getByRole('heading',{name:'Hisoblarni bog‘lash'}).waitFor();
    await page.locator('#gm-pair-code').waitFor();
    assert.equal(await page.locator('#gm-pair-code').inputValue(),'00420073');
    assert.equal(await page.locator('#gm-meeting-arrive').isVisible(),false);
    assert.equal(await page.evaluate(()=>window.gpsCalls),0);
    assert.equal(actions.filter(e=>e.action==='pair').length,1);

    start = gm2;
    loggedIn = false;
    const previousCalls = actions.length;
    await load();
    await page.getByText(/Havolani Telegram ichida/).waitFor();
    assert.equal(actions.length,previousCalls);
    start = bridge.encode({lat:41.31,lng:69.24}, when);
    await load();
    await page.locator('#gm-meeting-map .gm-meeting-dot').waitFor();
    assert.equal(actions.length,previousCalls);
    assert.equal(await page.evaluate(()=>window.gpsCalls),0);
    assert.deepEqual(bad,[]);
    assert.deepEqual(errors,[]);
    console.log('PASS: GeniMap mobile pairing, signed-launch flow, stale arrival retry, partner polling, expired pin, explicit friendship, v2 and GPS isolation.');
  } finally {
    await browser.close();
  }
})().catch(err => { console.error(err); process.exitCode = 1; });
