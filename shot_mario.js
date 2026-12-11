// 给 Mario 产物拍两张图（真实 Chrome），用来肉眼比质量。
// 用法: node shot_mario.js <file.html> <outPrefix>
const path = require('path');
const { chromium } = require('playwright');

(async () => {
  const html = path.resolve(process.argv[2]);
  const prefix = process.argv[3] || html.replace(/\.html$/i, '');
  const browser = await chromium.launch({ channel: 'chrome', headless: true });
  const page = await browser.newPage({ viewport: { width: 1000, height: 700 } });
  const errors = [];
  page.on('pageerror', e => errors.push(String(e)));
  page.on('console', m => { if (m.type() === 'error') errors.push('console: ' + m.text()); });
  await page.goto('file:///' + html.replace(/\\/g, '/'), { waitUntil: 'load', timeout: 30000 });
  await page.waitForTimeout(2500);
  await page.screenshot({ path: prefix + '-t0.png' });
  for (const sel of ['#start', 'button', '#overlay button']) {
    try {
      const el = await page.$(sel);
      if (el) { await el.click(); break; }
    } catch (e) { /* ignore */ }
  }
  for (let i = 0; i < 6; i++) {
    await page.keyboard.down('ArrowRight');
    await page.waitForTimeout(600);
    await page.keyboard.press('Space');
    await page.waitForTimeout(400);
  }
  await page.keyboard.up('ArrowRight');
  await page.waitForTimeout(1000);
  await page.screenshot({ path: prefix + '-played.png' });
  const txt = await page.evaluate('document.body.innerText');
  console.log('TEXT:', String(txt).replace(/\s+/g, ' ').slice(0, 400));
  console.log('ERRORS:', errors.length);
  errors.slice(0, 5).forEach(e => console.log('  ', e.slice(0, 200)));
  await browser.close();
})().catch(e => { console.error('SHOT_FAIL: ' + e.message); process.exit(1); });
