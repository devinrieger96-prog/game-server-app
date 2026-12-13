// Draws SVGs to PNG files with Chromium. Used by make_icons.py: node render_pngs.js jobs.json
const { chromium } = require('playwright');
const fs = require('fs');
(async () => {
  const jobs = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
  const browser = await chromium.launch();
  const page = await browser.newPage();
  for (const j of jobs) {
    await page.setViewportSize({ width: j.size, height: j.size });
    const src = 'data:image/svg+xml;base64,' + Buffer.from(j.svg).toString('base64');
    await page.setContent(`<html><body style="margin:0;background:transparent"><img src="${src}" width="${j.size}" height="${j.size}" style="display:block"></body></html>`);
    await page.waitForFunction(() => document.images[0].complete);
    await page.screenshot({ path: j.path, omitBackground: true });
  }
  await browser.close();
})();
