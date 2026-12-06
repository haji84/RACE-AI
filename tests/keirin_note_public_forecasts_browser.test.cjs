'use strict';

const { after, before, describe, test } = require('node:test');
const assert = require('node:assert/strict');
const { createHash } = require('node:crypto');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');

let chromium;
try { ({ chromium } = require('playwright')); } catch {}
if (!chromium && process.env.RACE_AI_NODE_PLAYWRIGHT) {
  ({ chromium } = require(process.env.RACE_AI_NODE_PLAYWRIGHT));
}
if (!chromium && process.env.RACE_AI_REQUIRE_PUBLIC_BROWSER === '1') {
  throw new Error('Public forecast browser checks require Playwright.');
}

const WEB = path.join(__dirname, '..', 'web');
const BASE = 'https://raw.githubusercontent.com/haji84/RACE-AI/state/keirin-public-forecasts/';
const RESULTS = 'https://raw.githubusercontent.com/haji84/RACE-AI/state/keirin-public-results/';
const TODAY = '2026-11-26';
const PAST = '2026-11-25';
const MISSING = '2026-11-24';
const INVALID = '2026-11-23';
const A = [[1, 2, 3], [1, 3, 2], [2, 1, 3], [2, 3, 1], [3, 1, 2], [3, 2, 1], [1, 4, 3], [1, 3, 4]];
const dayCalls = day => ['forecasts', 'references', 'research', 'dt-r1', 'reference-starters'].map(lane => BASE + lane + '/' + day + '.json')
  .concat(BASE + 'measurements/confidence-' + day + '.json', RESULTS + 'rosters/' + day + '.json', RESULTS + 'results/' + day + '.json');

function snapshot(day) {
  const raceDay = day.replaceAll('-', '');
  return {
    schema: 'RACE_AI_KEIRIN_PUBLIC_FORECASTS_V1', day, published_at: day + 'T12:35:00+09:00',
    races: [
      { race_id: raceDay + '2601', cutoff_at: day + 'T12:30:00+09:00', status: 'saved',
        saved_at: day + 'T12:25:13+09:00', a: A, b: A.slice().reverse() },
      { race_id: raceDay + '1102', cutoff_at: null, status: 'pending', saved_at: null, a: [], b: [] }
    ]
  };
}

const DT_TICKETS = [...A, [1, 4, 2], [2, 4, 1], [3, 4, 1], [4, 1, 2]];
const stamp = (day, time) => day + 'T' + time + ':00+09:00';
const raceId = (day, suffix) => day.replaceAll('-', '') + suffix;

function dtPacket(day, specs) {
  return {
    schema: 'RACE_AI_KEIRIN_PUBLIC_DT_R1_V1', day, model_id: 'chatgpt-dt-r1',
    model_sha256: '5e022092a35c0258954090c6f3d0f8fa14f03f22511b28d6aa9183f5a38c381c',
    policy: 'dt-r1-public-ranked-mass-v1', input_commit: 'c'.repeat(40),
    published_at: stamp(day, '12:35'),
    races: specs.map(({ suffix, cutoff = '12:45', selected = '12:25', tickets = DT_TICKETS, cars = [1, 2, 3, 4, 5] }) => ({
      race_id: raceId(day, suffix), cutoff_at: stamp(day, cutoff), selected_at: stamp(day, selected),
      source_at: stamp(day, '12:00'), starter_cars: cars, tickets: tickets.map(ticket => ticket.slice()), reason: 'MAX_POINTS',
    })),
  };
}

function matched(day, suffix, triple) {
  const id = raceId(day, suffix);
  return {
    race_id: id, state: 'matched', comparison: {
      race_id: id, observed_at: stamp(day, '13:01'), authority: 'cross_source_reference',
      comparison_scope: 'POST_CUTOFF_REFERENCE', winning_3t: triple, winning_2t: triple.slice(0, 2),
      payouts_100yen: { '2t': 140, '3t': 650 },
      sources: [
        { source_id: 'kdreams', url: 'https://keirin.kdreams.jp/fixture/racedetail/' +
          suffix.slice(0, 2) + day.replaceAll('-', '') + '0100' + suffix.slice(2) + '/?pageType=result', checked_at: stamp(day, '13:00') },
        { source_id: 'netkeirin', url: 'https://keirin.netkeiba.com/race/result/?race_id=' + id, checked_at: stamp(day, '13:01') },
      ],
    },
  };
}

const resultPacket = (day, rows) => ({
  schema: 'KEIRIN_PUBLISHED_RESULTS_V1', date: day, checked_at: stamp(day, '13:05'), races: rows,
});

function deadHeatFixture(day, races) {
  const rosters = races.map(({ suffix, cutoff = '12:45', cars = [1, 2, 3, 4, 5] }) => ({
    race_id: raceId(day, suffix), date: day, published_cutoff_at: stamp(day, cutoff),
    source_url: matched(day, suffix, [1, 2, 3]).comparison.sources[0].url.split('?')[0],
    observed_riders: cars.map(number => ({ number })),
  }));
  const sidecar = {
    schema: 'KEIRIN_PUBLISHED_DEAD_HEATS_V1', date: day, checked_at: stamp(day, '13:06'),
    races: rosters.map((roster, index) => {
      const base = matched(day, races[index].suffix, [1, 2, 3]).comparison;
      return {
        race_id: roster.race_id, observed_at: base.observed_at,
        published_cutoff_at: roster.published_cutoff_at, starter_cars: roster.observed_riders.map(rider => rider.number),
        winning_2t: [1, 2], payout_2t_100yen: 560,
        winning_trifectas: [{ cars: [1, 2, 3], payout_100yen: 1610 }, { cars: [1, 2, 4], payout_100yen: 1050 }],
        sources: base.sources.map((source, index) => ({ ...source, source_sha256: String(index + 1).repeat(64) })),
      };
    }),
  };
  return { rosters, sidecar };
}

describe('KEIRIN anonymous forecast page', { skip: !chromium }, () => {
  let browser;
  let server;
  let origin;
  before(async () => {
    const chrome = ['/usr/bin/chromium', '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'].find(fs.existsSync);
    browser = await chromium.launch({
      executablePath: process.env.RACE_AI_TEST_CHROMIUM || chrome,
      args: ['--no-sandbox']
    });
    server = http.createServer((request, response) => {
      const name = new URL(request.url, 'http://localhost').pathname.slice(1) || 'index.html';
      const suffix = path.extname(name);
      const type = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css' }[suffix];
      if (!type || name !== path.basename(name) || !fs.existsSync(path.join(WEB, name))) {
        response.writeHead(404).end();
        return;
      }
      let body = fs.readFileSync(path.join(WEB, name), 'utf8');
      if (name === 'index.html') {
        // Match the production shell's encrypted mode using an invented endpoint.
        body = body.replace('</head>', '<meta name="race-ai-encrypted-saved-view" content="./unused.json"></head>');
      }
      response.writeHead(200, { 'content-type': type + '; charset=utf-8' }).end(body);
    });
    await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
    origin = 'http://127.0.0.1:' + server.address().port;
  });
  after(async () => {
    await browser?.close();
    if (server) await new Promise(resolve => server.close(resolve));
  });

  async function open(t, hash, serve, autoRefresh = false) {
    const context = await browser.newContext({ viewport: { width: 360, height: 760 }, timezoneId: 'America/Los_Angeles' });
    const page = await context.newPage();
    const calls = [], errors = [];
    t.after(async () => {
      await context.close();
      assert.deepEqual(errors, []);
    });
    page.setDefaultTimeout(3000);
    page.on('pageerror', error => errors.push(error.message));
    const time = new Date('2026-11-26T04:00:00Z');
    if (autoRefresh) await page.clock.install({ time });
    else await page.clock.setFixedTime(time);
    await page.route('**/*', async route => {
      const request = route.request(), url = request.url();
      if (url.startsWith(origin + '/')) return route.continue();
      const source = url.startsWith(BASE) ? BASE : url.startsWith(RESULTS) ? RESULTS : null;
      if (!source) return route.abort();
      calls.push(url);
      const headers = await request.allHeaders();
      assert.equal(headers.authorization, undefined);
      assert.equal(headers.cookie, undefined);
      assert.equal(headers.referer, undefined);
      const path = url.slice(source.length, -5);
      const lane = path.slice(0, path.lastIndexOf('/')), day = path.slice(path.lastIndexOf('/') + 1);
      const result = lane === 'forecasts' ? await serve(day, route) : await serve.supplement?.(lane, day) ?? null;
      if (result !== undefined) await route.fulfill({
        status: result === null ? 404 : 200, json: result,
        headers: { 'access-control-allow-origin': '*' }
      });
    });
    await page.goto(origin + '/' + hash);
    return { page, calls };
  }

  test('direct anonymous route shows JST coverage, tickets and separate clocks on mobile', async t => {
    const { page, calls } = await open(t, '#keirin-public', snapshot);
    await page.getByRole('heading', { name: '競輪の公開予想', exact: true }).waitFor();
    assert.equal(await page.getByLabel('対象日（JST）').inputValue(), TODAY);
    const races = page.locator('#keirin-public-races');
    await races.getByText('西武園 1R', { exact: true }).waitFor();
    assert.deepEqual(calls.sort(), dayCalls(TODAY).sort());
    assert.match(await page.getByRole('status').filter({ visible: true }).innerText(), /1\s*\/\s*2\s*レース/);
    assert.match(await races.innerText(), /締切\s*12:30/);
    assert.match(await races.innerText(), /保存\s*12:25:13/);
    assert.match(await page.locator('#page-keirin-public').innerText(), /公開データ更新\s*2026\/11\/26\s*12:35:00/);
    assert.match(await races.innerText(), /函館 2R[\s\S]*未掲載/);
    assert.equal(await races.getByRole('listitem').count(), 16);
    assert.match(await races.getByRole('listitem').first().innerText(), /1.2.3/);
    assert.equal(await page.getByText('個人用 · 自動投票なし', { exact: true }).isVisible(), false);
    assert.equal(await page.getByRole('button', { name: '買い目' }).count(), 0);
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
    assert.equal(new URL(page.url()).hash, '#keirin-public');
  });

  test('shows the previous published dossiers while the new JST day is awaiting publication', async t => {
    let todayReady = false;
    const { page } = await open(t, '#keirin-public', day => day === TODAY && !todayReady ? null : snapshot(day));
    const date = page.getByLabel('対象日（JST）');
    const cards = page.locator('#keirin-public-races');
    await cards.getByRole('button', { name: '選手カルテ' }).first().waitFor();
    assert.equal(await date.inputValue(), PAST);
    assert.match(await page.locator('#keirin-public-status').innerText(), /2026-11-26.*掲載待ち.*2026-11-25/);
    todayReady = true;
    await page.getByRole('button', { name: '再読み込み' }).click();
    await cards.locator('[data-keirin-dossier="202611262601"]').waitFor();
    assert.equal(await date.inputValue(), TODAY);
  });

  test('lists and opens the checked public starters before any forecasts are published', async t => {
    const serve = () => null;
    serve.supplement = (lane, day) => lane !== 'reference-starters' ? null : {
      schema:'RACE_AI_KEIRIN_PUBLIC_REFERENCE_STARTERS_V1', day, published_at:stamp(day,'12:35'),
      races:[{race_id:raceId(day,'2601'), source_at:stamp(day,'12:00'), source_sha256:'a'.repeat(64),
        source_url:'https://keirin.kdreams.jp/seibuen/racecard/26'+day.replaceAll('-','')+'0100/',
        riders:[1,2,3,4,5].map(number => ({number,registration:null,name:'架空選手' + number,style:'逃'}))}],
    };
    const {page} = await open(t, '#keirin-public', serve);
    await page.getByRole('button', {name:'選手カルテ'}).click();
    await page.getByRole('heading', {name:'架空選手1'}).waitFor();
    assert.equal(await page.locator('.kd-rider-button').count(), 5);
    assert.match(await page.locator('#keirin-public-status').innerText(), /出走表.*1/);
    assert.equal(await page.locator('.kd-ranks meter').count(), 0);
    assert.match(await page.getByRole('dialog').innerText(), /今回のレースでの着順予測\s*未算出/);
    assert.doesNotMatch(await page.getByRole('dialog').innerText(), /資料待ち/);
  });

  test('the entry works on the existing shell and past dates distinguish saved, missing and invalid data', async t => {
    const { page, calls } = await open(t, '', day => {
      if (day === MISSING) return null;
      const saved = snapshot(day);
      if (day === PAST) saved.races[0].b = A.slice(0, 2);
      if (day === INVALID) saved.races[0].saved_at = saved.races[0].cutoff_at;
      return saved;
    });
    await page.getByRole('link', { name: '競輪の公開予想', exact: true }).click();
    await page.getByText('西武園 1R', { exact: true }).waitFor();
    assert.equal(new URL(page.url()).hash, '#keirin-public');
    const date = page.getByLabel('対象日（JST）');
    await date.fill(PAST);
    await page.getByText('2026/11/25 12:35:00', { exact: true }).waitFor();
    assert.equal(await page.locator('#keirin-public-races').getByRole('listitem').count(), 10);
    await date.fill(MISSING);
    await page.getByText('この日の公開予想は掲載されていません。', { exact: true }).waitFor();
    assert.equal(await page.getByText('西武園 1R', { exact: true }).count(), 0);
    await date.fill(INVALID);
    await page.getByText('公開データの形式を確認できません。', { exact: true }).waitFor();
    await date.fill('2026-11-27');
    await page.getByText('選択できる範囲の日付を入力してください。', { exact: true }).waitFor();
    assert.deepEqual(calls.sort(), [...dayCalls(TODAY), ...dayCalls(PAST), ...[MISSING, INVALID]
      .flatMap(day => ['forecasts', 'dt-r1', 'reference-starters'].map(lane => BASE + lane + '/' + day + '.json'))].sort());
    await page.goBack();
    await page.getByRole('heading', { name: '今日のレースを、確かなデータで。' }).waitFor();
    assert.equal(new URL(page.url()).hash, '');
  });

  test('a saved-view fragment stays private and survives a visit to the public page', async t => {
    const fragment = '#saved=' + 'a'.repeat(64) + '.' + 'x'.repeat(43);
    const { page, calls } = await open(t, fragment, snapshot);
    await page.getByRole('heading', { name: '今日のレースを、確かなデータで。' }).waitFor();
    assert.equal(await page.getByRole('heading', { name: '競輪の公開予想', exact: true }).count(), 0);
    assert.equal(new URL(page.url()).hash, fragment);
    assert.deepEqual(calls, []);
    await page.getByRole('link', { name: '競輪の公開予想', exact: true }).click();
    await page.getByText('西武園 1R', { exact: true }).waitFor();
    assert.equal(new URL(page.url()).hash, '#keirin-public');
    await page.goBack();
    await page.getByRole('heading', { name: '今日のレースを、確かなデータで。' }).waitFor();
    assert.equal(new URL(page.url()).hash, fragment);
    assert.deepEqual(calls.sort(), dayCalls(TODAY).sort());
  });

  test('fills registered gaps with labeled references and racecard candidates, keeping original A/B first', async t => {
    const serve = day => {
      const official = snapshot(day);
      official.races.push({ ...official.races[1], race_id: '202611268303' });
      official.races.push({ ...official.races[1], race_id: '202611268306', cutoff_at: day + 'T21:35:00+09:00' });
      return official;
    };
    serve.supplement = (lane, day) => {
      const ref = { cutoff_at: day + 'T21:00:00+09:00', saved_at: day + 'T12:00:00+09:00',
        a: [[4, 3, 2]], b: [[4, 2, 3]] };
      const research = { cutoff_at: day + 'T22:00:00+09:00', generated_at: day + 'T12:18:00+09:00',
        starter_cars: [1, 2, 3, 4, 5, 6, 7], a: [[7, 6, 5]], b: [] };
      return lane === 'references'
        ? { schema: 'RACE_AI_KEIRIN_PUBLIC_REFERENCE_FORECASTS_V1', day, published_at: day + 'T12:05:00+09:00',
          races: ['2601', '1102', '8304', '8306'].map(race => ({ ...ref, race_id: '20261126' + race })) }
        : { schema: 'RACE_AI_KEIRIN_PUBLIC_RESULT_UNREAD_AB_V1', day, published_at: day + 'T12:30:00+09:00',
          races: ['1102', '8303'].map(race => ({ ...research, race_id: '20261126' + race })) };
    };
    const { page } = await open(t, '#keirin-public', serve);
    await page.getByText('3 / 4', { exact: true }).waitFor();
    const official = page.locator('article').filter({ hasText: '西武園 1R' });
    const reference = page.locator('article').filter({ hasText: '函館 2R' });
    const research = page.locator('article').filter({ hasText: '久留米 3R' });
    assert.equal(await official.getByRole('listitem').count(), 16);
    assert.match(await reference.innerText(), /締切前の参考[\s\S]*4.3.2/);
    assert.match(await research.innerText(), /出走表の参考[\s\S]*7.6.5[\s\S]*B[\s\S]*保留/);
    assert.equal(await page.getByText('久留米 4R', { exact: true }).count(), 0);
    assert.match(await page.locator('article').filter({ hasText: '久留米 6R' }).innerText(), /未掲載[\s\S]*21:35/);
  });

  test('shows calibrated confidence and exact supporting counts for the matching model and points', async t => {
    const serve = day => {
      const packet = snapshot(day);
      packet.races[1] = { race_id: raceId(day, '1102'), cutoff_at: stamp(day, '12:40'),
        status: 'saved', saved_at: stamp(day, '12:24'), a: DT_TICKETS.slice(0, 11), b: A,
        market: { a: null, b: null, upset: ['a'] } };
      return packet;
    };
    serve.supplement = (lane) => lane !== 'measurements' ? null : {
      schema: 'RACE_AI_KEIRIN_PUBLIC_SHORTLIST_CONFIDENCE_V1',
      day: TODAY,
      assessed_at: TODAY + 'T10:00:00+09:00',
      archive_commit: 'b'.repeat(40),
      training_window: ['2026-11-16', '2026-11-22'],
      validation_window: ['2026-11-23', '2026-11-25'],
      rows: [
        { lane: 'official', arm: 'A', points: 8, state: 'GRADED', probability: .35, grade: 'LOW',
          fit: { hits: 14, n: 40, days: 4 }, validation: { hits: 30, n: 80, days: 3 }, ci95: [.2769, .4845] },
        { lane: 'official', arm: 'B', points: 8, state: 'HOLD_CALIBRATION_ERROR', probability: null, grade: null,
          fit: { hits: 2, n: 27, days: 4 }, validation: { hits: 30, n: 103, days: 3 }, ci95: [.2123, .3852] },
        { lane: 'official', arm: 'A', points: 11, state: 'HOLD_CALIBRATION_FIT_INSUFFICIENT',
          probability: null, grade: null, ci95: null,
          fit: { hits: 0, n: 0, days: 0 }, validation: { hits: 0, n: 0, days: 0 } },
      ],
    };
    try {
      const { page } = await open(t, '#keirin-public', serve);
      const official = page.locator('article').filter({ hasText: '西武園 1R' });
      await official.getByText(/的中確率\s*35\.0%/).waitFor();
      assert.match(await official.innerText(), /信頼度\s*低[\s\S]*8点[\s\S]*30\s*\/\s*80/);
      assert.match(await official.innerText(), /B[\s\S]*8点[\s\S]*検証実績 30 \/ 103件（29\.1%）/);
      assert.match(await official.innerText(), /校正用 2 \/ 27件[\s\S]*検証期間での差が大きい/);
      assert.doesNotMatch(await official.innerText(), /未校正|不明/);
      const wide = page.locator('article').filter({ hasText: '函館 2R' });
      assert.match(await wide.innerText(), /11点 · 検証実績 0件。校正用の件数が不足/);
      assert.doesNotMatch(await wide.innerText(), /的中確率/);
    } finally {
      delete serve.supplement;
    }
  });

  test('shows 12 DT-R1 tickets and distinguishes timely, late publication and retrospective result comparisons', async t => {
    const serve = day => snapshot(day);
    serve.supplement = (lane, day) => {
      if (lane === 'dt-r1') return dtPacket(day, [
        { suffix: '2601', cutoff: '12:30' }, { suffix: '1102' },
        { suffix: '8303', cutoff: '12:20', selected: '12:30', tickets: [[1, 2, 3]] },
        { suffix: '8304' }, { suffix: '8305' },
      ]);
      if (lane === 'rosters') return {
        schema: 'KEIRIN_PUBLIC_RESULT_ROSTER_V1', date: day, generated_at: stamp(day, '12:35'),
        forecast_asset_sha256: 'c'.repeat(64),
        races: [['2601', '12:30'], ['1102', '12:45'], ['8303', '12:20'], ['8304', '12:45'], ['8305', '12:45']]
          .map(([suffix, cutoff]) => ({
            race_id: raceId(day, suffix), date: day, published_cutoff_at: stamp(day, cutoff),
            source_url: matched(day, suffix, [1, 2, 3]).comparison.sources[0].url.split('?')[0],
            observed_riders: (suffix === '8305' ? [1, 2, 3, 4, 6] : [1, 2, 3, 4, 5])
              .map(number => ({ number })),
          })),
      };
      if (lane === 'results') return resultPacket(day, [
        matched(day, '2601', [4, 1, 2]), matched(day, '1102', [5, 3, 2]), matched(day, '8303', [1, 2, 3]),
        { race_id: raceId(day, '8304'), state: 'held', reason: 'special_result' }, matched(day, '8305', [1, 2, 3]),
      ]);
      return null;
    };
    const { page, calls } = await open(t, '#keirin-public', serve);
    const dt = course => page.locator('article').filter({ hasText: course }).locator('.keirin-public-dt-r1');
    const publishedLate = dt('西武園 1R'), timely = dt('函館 2R'), retrospective = dt('久留米 3R');
    await publishedLate.getByText('一致', { exact: true }).waitFor();
    assert.equal(await publishedLate.getByRole('listitem').count(), 12);
    assert.match(await publishedLate.innerText(), /締切後掲載[\s\S]*12点[\s\S]*公開結果（2媒体一致）/);
    assert.equal(await publishedLate.getByRole('listitem').last().innerText(), '4–1–2');
    assert.match(await timely.innerText(), /締切前掲載[\s\S]*公開結果（2媒体一致）[\s\S]*不一致/);
    assert.match(await retrospective.innerText(), /締切後の再計算[\s\S]*公開結果（2媒体一致）/);
    assert.equal(await retrospective.getByText('一致', { exact: true }).count(), 1);
    assert.match(await dt('久留米 4R').innerText(), /中止・返還・同着の確認待ち/);
    assert.match(await dt('久留米 5R').innerText(), /着順の照合を保留中/);
    const scoreboard = await page.locator('#keirin-public-scoreboard').innerText();
    assert.match(scoreboard, /DT-R1 当日照合[\s\S]*66\.7%（2 \/ 3）/);
    assert.equal(scoreboard.match(/DT-R1 /g)?.length, 1);
    assert.equal(await page.locator('article').filter({ hasText: '西武園 1R' })
      .getByRole('list', { name: 'Aの三連単（予想順）' }).getByRole('listitem').count(), 8);
    assert.match(await page.locator('#keirin-public-status').innerText(), /^掲載済み 1 \/ 2 レース/);
    assert.doesNotMatch((await page.locator('.keirin-public-dt-r1').allInnerTexts()).join('\n'), /的中|払戻/);
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
    assert.deepEqual(calls.sort(), dayCalls(TODAY).concat(RESULTS + 'results/dead-heats/' + TODAY + '.json').sort());
  });

  test('refresh replaces result revisions and keeps result exceptions distinct', async t => {
    const serve = day => snapshot(day);
    let revision = 0;
    serve.supplement = (lane, day) => {
      if (lane === 'dt-r1') return dtPacket(day, ['2601', '1102', '8303', '8304'].map(suffix => ({ suffix })));
      if (lane !== 'results') return null;
      const row = matched(day, '2601', revision === 0 ? [1, 2, 3] : [5, 3, 2]);
      if (revision === 2) row.comparison.sources[1].url = row.comparison.sources[1].url.replace('2601', '2602');
      return resultPacket(day, [
        row,
        { race_id: raceId(day, '1102'), state: 'held', reason: 'special_result' },
        { race_id: raceId(day, '8303'), state: 'held', reason: 'source_disagreement' },
        { race_id: raceId(day, '8304'), state: 'pending', reason: 'result_unpublished' },
      ]);
    };
    const { page } = await open(t, '#keirin-public', serve);
    const dt = course => page.locator('article').filter({ hasText: course }).locator('.keirin-public-dt-r1');
    await dt('西武園 1R').getByText('一致', { exact: true }).waitFor();
    assert.match(await page.locator('#keirin-public-scoreboard').innerText(), /DT-R1 当日照合[^\n]*照合待ち/);
    assert.match(await dt('函館 2R').innerText(), /中止・返還・同着の確認待ち/);
    assert.match(await dt('久留米 3R').innerText(), /出典間の相違を確認中/);
    assert.match(await dt('久留米 4R').innerText(), /結果待ち/);
    revision++;
    await page.getByRole('button', { name: '再読み込み' }).click();
    await dt('西武園 1R').getByText('不一致', { exact: true }).waitFor();
    assert.equal(await dt('西武園 1R').getByText('一致', { exact: true }).count(), 0);
    assert.match(await dt('西武園 1R').innerText(), /5–3–2/);
    revision++;
    await page.getByRole('button', { name: '再読み込み' }).click();
    await dt('西武園 1R').getByText('公開結果を確認できません', { exact: true }).waitFor();
    assert.equal(await dt('西武園 1R').getByText('不一致', { exact: true }).count(), 0);
  });

  test('counts a verified dead heat once per DT-R1 race and keeps the A/B tally on unique results', async t => {
    const races = [
      { suffix: '2601', tickets: [[1, 2, 3], [1, 2, 4]] },
      { suffix: '1102', tickets: [[1, 2, 4]] },
      { suffix: '8303', tickets: [[4, 2, 1]] },
    ];
    const serve = day => {
      const data = snapshot(day);
      data.races.push({ race_id: raceId(day, '8304'), cutoff_at: stamp(day, '12:45'), status: 'saved',
        saved_at: stamp(day, '12:25'), a: [[1, 2, 3]], b: [[2, 1, 3]] });
      return data;
    };
    serve.supplement = (lane, day) => {
      const { rosters, sidecar } = deadHeatFixture(day, [...races, { suffix: '8304' }]);
      if (lane === 'dt-r1') return dtPacket(day, races);
      if (lane === 'rosters') return { schema: 'KEIRIN_PUBLIC_RESULT_ROSTER_V1', date: day,
        generated_at: stamp(day, '12:30'), forecast_asset_sha256: 'c'.repeat(64), races: rosters };
      if (lane === 'results') return resultPacket(day, [
        ...races.map(({ suffix }) => ({ race_id: raceId(day, suffix), state: 'held', reason: 'special_result' })),
        matched(day, '8304', [1, 2, 3]),
      ]);
      if (lane === 'results/dead-heats') return { ...sidecar, races: sidecar.races.slice(0, 3) };
      return null;
    };
    const { page } = await open(t, '#keirin-public', serve);
    const card = course => page.locator('article').filter({ hasText: course });
    await card('西武園 1R').locator('.keirin-public-dt-r1').getByText('一致', { exact: true }).waitFor();
    assert.match(await card('西武園 1R').locator('.keirin-public-result').innerText(), /3着同着.*1–2–3.*1,610円.*1–2–4.*1,050円/);
    await card('函館 2R').locator('.keirin-public-dt-r1').getByText('一致', { exact: true }).waitFor();
    await card('久留米 3R').locator('.keirin-public-dt-r1').getByText('不一致', { exact: true }).waitFor();
    const scoreboard = await page.locator('#keirin-public-scoreboard').innerText();
    assert.match(scoreboard, /結果照合 4 \/ 4件/);
    assert.match(scoreboard, /DT-R1 当日照合[^\n]*66\.7%（2 \/ 3）/);
    assert.match(scoreboard, /A 100\.0%（1 \/ 1） · B 0\.0%（0 \/ 1）/);
    assert.equal(await card('西武園 1R').getByText('的中', { exact: true }).count(), 0);
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
  });

  test('refreshes a verified dead heat and discards it when the result changes to a disagreement', async t => {
    const races = [{ suffix: '2601', tickets: [[1, 2, 4]] }];
    let revision = 0;
    const serve = day => snapshot(day);
    serve.supplement = (lane, day) => {
      const { rosters, sidecar } = deadHeatFixture(day, races);
      if (lane === 'dt-r1') return dtPacket(day, races);
      if (lane === 'rosters') return { schema: 'KEIRIN_PUBLIC_RESULT_ROSTER_V1', date: day,
        generated_at: stamp(day, '12:30'), forecast_asset_sha256: 'c'.repeat(64), races: rosters };
      if (lane === 'results') return { ...resultPacket(day, [
        { race_id: raceId(day, '2601'), state: 'held', reason: revision === 3 ? 'source_disagreement' : 'special_result' },
      ]), checked_at: stamp(day, ['13:05', '13:05', '13:09', '13:10'][revision]) };
      if (lane === 'results/dead-heats' && (revision === 1 || revision === 3)) return sidecar;
      return null;
    };
    const { page } = await open(t, '#keirin-public', serve, true);
    const dt = page.locator('.keirin-public-dt-r1');
    await dt.getByText('中止・返還・同着の確認待ち', { exact: true }).waitFor();
    revision++;
    await page.clock.fastForward(61_000);
    await dt.getByText('一致', { exact: true }).waitFor();
    const scoreboard = page.locator('#keirin-public-scoreboard');
    assert.match(await scoreboard.innerText(), /DT-R1 当日照合[^\n]*100\.0%（1 \/ 1）/);
    revision++;
    await page.clock.fastForward(61_000);
    await scoreboard.getByText(/13:09:00/).waitFor();
    assert.match(await scoreboard.innerText(), /DT-R1 当日照合[^\n]*100\.0%（1 \/ 1）/);
    assert.equal(await dt.getByText('一致', { exact: true }).count(), 1);
    revision++;
    await page.clock.fastForward(61_000);
    await scoreboard.getByText(/13:10:00/).waitFor();
    await dt.getByText('出典間の相違を確認中', { exact: true }).waitFor({ timeout: 3000 });
    assert.equal(await page.getByText('3着同着', { exact: true }).count(), 0);
    assert.equal(await dt.getByText('一致', { exact: true }).count(), 0);
  });

  test('strict DT payload failure preserves A/B, and a date with DT only replaces the current race list', async t => {
    const serve = day => day === PAST ? null : snapshot(day);
    let malformed = row => { row.tickets = [[1, 2, 9]]; };
    serve.supplement = (lane, day) => {
      if (lane !== 'dt-r1') return null;
      if (day === PAST) {
        return dtPacket(day, [{ suffix: '8304', tickets: [[2, 1, 3]], cars: [1, 2, 3] }]);
      }
      const packet = dtPacket(day, [{ suffix: '2601' }]);
      malformed(packet.races[0], packet);
      return packet;
    };
    const { page, calls } = await open(t, '#keirin-public', serve);
    const races = page.locator('#keirin-public-races');
    const official = races.getByText('西武園 1R', { exact: true });
    const dtHeading = races.getByRole('heading', { name: 'DT-R1', exact: true });
    await official.waitFor();
    assert.equal(await dtHeading.count(), 0);
    for (const change of [
      row => { row.tickets.push([1, 2, 3]); },
      row => { row.tickets = [[1, 2, 3], [1, 2, 3]]; },
      row => { row.starter_cars = [1, 3, 2, 4, 5]; },
      row => { row.source_at = stamp(TODAY, '12:26'); },
      row => { row.cutoff_at = stamp(PAST, '12:45'); },
      row => { row.tickets = [[1, 2, 3]]; row.unknown = 'extra'; },
      (row, packet) => { packet.input_commit = 'untrusted'; },
    ]) {
      malformed = change;
      await page.getByRole('button', { name: '再読み込み' }).click();
      await official.waitFor();
      assert.equal(await dtHeading.count(), 0);
    }
    assert.ok(calls.filter(url => url.startsWith(RESULTS)).every(url => url.endsWith('/' + TODAY + '.json')));
    await page.getByLabel('対象日（JST）').fill(PAST);
    await dtHeading.waitFor();
    assert.equal(await official.count(), 0);
    assert.match(await races.innerText(), /久留米 4R[\s\S]*1点[\s\S]*2–1–3[\s\S]*結果待ち/);
  });

  test('shows replay estimates only for the exact pre-cutoff racecard A shortlist', async t => {
    const serve = day => {
      const official = snapshot(day);
      official.races.push(...['8303', '8304'].map(id => ({ ...official.races[1], race_id: '20261126' + id })));
      return official;
    };
    const research = { cutoff_at: TODAY + 'T22:00:00+09:00', generated_at: TODAY + 'T12:10:00+09:00',
      starter_cars: [1, 2, 3, 4, 5, 6, 7], a: A, b: [] };
    const ticketHash = createHash('sha256').update(JSON.stringify(A)).digest('hex');
    serve.supplement = (lane, key) => {
      if (lane === 'research') return {
        schema: 'RACE_AI_KEIRIN_PUBLIC_RESULT_UNREAD_AB_V1', day: TODAY, published_at: TODAY + 'T12:15:00+09:00',
        races: [{ ...research, race_id: '202611268303' }, { ...research, race_id: '202611268304', a: A.slice().reverse() }]
      };
      if (lane === 'measurements' && key === 'replay-confidence-' + TODAY) return {
        schema: 'RACE_AI_KEIRIN_PUBLIC_RACECARD_REPLAY_V1', scope: 'RETROSPECTIVE_REPLAY', day: TODAY,
        assessed_at: TODAY + 'T12:25:00+09:00', forecast_commit: 'a'.repeat(40), forecast_published_at: TODAY + 'T12:15:00+09:00',
        tree_sha256: 'b'.repeat(64), archive_sha256: 'c'.repeat(64), replay_window: ['2026-11-17', '2026-11-25'],
        bins: [{ lower: .15, upper: .25, n: 100, hits: 20, days: 9,
          mean_probability: .20, ci95: [.1333669333310325, .2888291655931589] }],
        races: ['2601', '8303', '8304'].map(id => ({ race_id: '20261126' + id,
          points: 8, probability: .205, ticket_sha256: ticketHash }))
      };
      return null;
    };
    const { page, calls } = await open(t, '#keirin-public', serve);
    const matched = page.locator('article').filter({ hasText: '久留米 3R' });
    await matched.getByText(/過去再現の推定的中率 20\.5%/).waitFor();
    assert.match(await matched.innerText(), /過去再現の推定的中率 20\.5%[\s\S]*8点[\s\S]*20 \/ 100件的中/);
    assert.equal(await page.getByText(/過去再現の推定的中率/).count(), 1);
    assert.equal(await page.getByText(/信頼度 低/).count(), 0);
    assert.ok(calls.includes(BASE + 'measurements/replay-confidence-' + TODAY + '.json'));
  });

  test('shows results, actual hit rates and the newly settled race after an automatic update', async t => {
    const raceIds = ['202611262601', '202611261102'];
    const before = TODAY + 'T12:20:00+09:00';
    const cutoff = TODAY + 'T12:30:00+09:00';
    const settled = TODAY + 'T12:45:00+09:00';
    const urls = ['https://keirin.kdreams.jp/seibuen/racedetail/2620261126010001/',
      'https://keirin.kdreams.jp/hakodate/racedetail/1120261126010002/'];
    const serve = day => {
      const forecasts = snapshot(day);
      forecasts.races[0].b = [[7, 6, 5]];
      if (next) forecasts.races[1] = { race_id: raceIds[1], status: 'saved', cutoff_at: cutoff,
        saved_at: before, a: [[7, 6, 5]], b: [[1, 2, 9]] };
      return forecasts;
    };
    let next = false;
    serve.supplement = (lane, day) => {
      if (lane === 'dt-r1') return dtPacket(day, [
        { suffix: '2601', cutoff: '12:30' },
        { suffix: '1102', cutoff: '12:40', cars: [1, 2, 3, 4, 5, 6, 7] },
      ]);
      if (lane === 'references') return { schema: 'RACE_AI_KEIRIN_PUBLIC_REFERENCE_FORECASTS_V1', day,
        published_at: before, races: [{ race_id: raceIds[1], saved_at: before, cutoff_at: cutoff, a: [[4, 3, 2]], b: [[1, 2, 9]] }] };
      if (lane === 'rosters') return { schema: 'KEIRIN_PUBLIC_RESULT_ROSTER_V1', date: day, generated_at: before,
        forecast_asset_sha256: 'c'.repeat(64), races: raceIds.map((race_id, index) => ({ race_id,
          date: day, venue: index === 0 ? '西武園' : '函館', race_no: index + 1,
          published_cutoff_at: index === 0 ? cutoff : stamp(day, '12:40'),
          source_url: urls[index], observed_riders: Array.from({ length: 7 }, (_, n) => ({ number: n + 1 })) })) };
      if (lane === 'results') return { schema: 'KEIRIN_PUBLISHED_RESULTS_V1', date: day,
        checked_at: next ? TODAY + 'T12:47:00+09:00' : settled,
        races: raceIds.map((race_id, index) => {
          const at = index === 1 && !next ? before : settled;
          const winning = index === 0 ? [1, 2, 3] : [7, 6, 5];
          return { race_id, state: 'matched', comparison: { race_id, observed_at: at, authority: 'cross_source_reference',
            comparison_scope: 'POST_CUTOFF_REFERENCE', winning_3t: winning, winning_2t: winning.slice(0, 2),
            payouts_100yen: { '2t': 830, '3t': 5620 }, sources: [
              { source_id: 'kdreams', url: urls[index] + '?pageType=result', checked_at: at },
              { source_id: 'netkeirin', url: 'https://keirin.netkeiba.com/race/result/?race_id=' + race_id, checked_at: at }
            ] } };
        }) };
      return null;
    };
    const { page, calls } = await open(t, '#keirin-public', serve, true);
    await page.getByText(/結果照合 1 \/ 2/).waitFor();
    const first = page.locator('article').filter({ hasText: '西武園 1R' });
    assert.match(await first.innerText(), /三連単 1.2.3[\s\S]*5,620円[\s\S]*的中[\s\S]*不的中/);
    assert.match(await first.locator('.keirin-public-dt-r1').innerText(), /着順の照合を保留中/);
    assert.match(await page.locator('#keirin-public-scoreboard').innerText(), /A 100\.0%（1 \/ 1）[\s\S]*B 0\.0%（0 \/ 1）/);
    assert.equal(await page.locator('article').filter({ hasText: '函館 2R' }).getByText('的中', { exact: true }).count(), 0);
    next = true;
    await page.clock.fastForward(61_000);
    await page.getByText(/結果照合 2 \/ 2/).waitFor();
    const second = page.locator('article').filter({ hasText: '函館 2R' });
    await second.getByText('的中', { exact: true }).waitFor();
    assert.equal(await second.getByText('出走車番の確認中', { exact: true }).count(), 1);
    assert.match(await page.locator('#keirin-public-scoreboard').innerText(), /締切前保存[\s\S]*A 100\.0%（2 \/ 2） · B 0\.0%（0 \/ 1）/);
    assert.match(await page.locator('#keirin-public-scoreboard').innerText(), /DT-R1 当日照合[^\n]*0\.0%（0 \/ 1）/);
    assert.equal(calls.filter(url => url.startsWith(BASE + 'forecasts/')).length, 2);
  });

  test('refreshes a selected rider with confirmed finishes while preserving the pre-race ranks', async t => {
    const race = raceId(TODAY, '2601');
    const riders = Array.from({ length: 7 }, (_, index) => ({ number: index + 1, name: '架空選手' + (index + 1),
      registration: String(123400 + index), style: index === 0 ? '両' : '追' }));
    const rate = [.13, .14, .17, .17, .15, .13, .11];
    const clock = value => stamp(TODAY, value);
    const serve = day => snapshot(day);
    const previousCounts = [0, 1, 0, 0, 0, 0, 0, 0, 0];
    const todayCounts = [0, 0, 1, 0, 0, 0, 0, 0, 0];
    const resultDay = (day, finish_counts) => ({
      schema: 'RACE_AI_KEIRIN_PUBLIC_RIDER_HISTORY_DAY_V1', day, source_sha256: '3'.repeat(64),
      archive_races: 1, verified_races: 1, riders: [{ registration: riders[1].registration, finish_counts }],
    });
    const priorDay = resultDay(PAST, previousCounts), todayDay = resultDay(TODAY, todayCounts);
    const receipt = packet => ({
      day: packet.day, archive_index: 'c'.repeat(40), sha256: createHash('sha256').update(JSON.stringify(packet)).digest('hex'),
      archive_races: 1, verified_races: 1, observed_count: 1,
    });
    let finished = false, checkedField = false;
    serve.supplement = (lane, day) => {
      const packet = { day, published_at: clock('13:00') };
      if (lane === 'starters') return { ...packet, schema: 'RACE_AI_KEIRIN_PUBLIC_STARTERS_V1',
        races: [{ race_id: race, source_at: clock('11:50'), riders }] };
      if (lane === 'rank-distributions') return { ...packet, schema: 'RACE_AI_KEIRIN_PUBLIC_RANK_DISTRIBUTION_V1',
        races: [{ race_id: race, cutoff_at: clock('12:30'), source_as_of: clock('11:50'), generated_at: clock('12:00'),
          frozen_at: clock('12:05'), witnessed_at: clock('12:06'), source_joint_sha256: '1'.repeat(64),
          model_sha256: '2'.repeat(64), scope: 'PROSPECTIVE_RESEARCH', premise: 'ALL_FINISH_NO_TIES',
          calibration_status: 'UNVALIDATED', riders: riders.map(({ style, ...rider }, index) => ({ ...rider,
            probabilities: rate.slice(index).concat(rate.slice(0, index)) })) }] };
      if (lane === 'rider-history' && day === PAST) return priorDay;
      if (lane === 'rider-history' && day === TODAY) return finished ? todayDay : null;
      if (lane === 'rider-history' && day === 'latest') return {
        schema: 'RACE_AI_KEIRIN_PUBLIC_RIDER_HISTORY_V1', base_history_end_day: '2026-11-22',
        base_sha256: 'b'.repeat(64), published_at: finished ? clock('13:00') : stamp(PAST, '13:00'),
        days: [receipt(priorDay), ...(finished ? [receipt(todayDay)] : [])],
        riders: [{ registration: riders[1].registration, finish_counts: finished ? [0, 1, 1, 0, 0, 0, 0, 0, 0] : previousCounts,
          first_observed_day: PAST, latest_observed_day: finished ? TODAY : PAST }],
      };
      if (lane === 'results/rider-finishes' && finished) return {
        schema: 'RACE_AI_KEIRIN_PUBLIC_REFERENCE_FINISHES_V1', day, published_at: clock('13:03'),
        races: [{ race_id: race, observed_at: clock('13:01'),
          sources: matched(day, '2601', [1,3,2]).comparison.sources.map(source =>
            ({...source, source_sha256:'a'.repeat(64)})),
          riders: riders.map(({style, ...rider}, index) => ({...rider, place: [1,3,2,4,5,6,7][index],
            registration: !checkedField && index === 1 ? '999999' : rider.registration})),
        }],
      };
      return null;
    };
    const { page, calls } = await open(t, '#keirin-public', serve, true);
    const card = page.locator('.keirin-public-race').filter({ hasText: '西武園 1R' });
    const opener = card.getByRole('button', { name: '選手カルテ' });
    await opener.click();
    const dialog = page.getByRole('dialog', { name: '西武園 1R 選手カルテ' });
    await dialog.getByRole('heading', { name: '架空選手1', exact: true }).waitFor();
    assert.doesNotMatch(await dialog.innerText(), /資料待ち|脚質確認待ち/);
    assert.match(await dialog.innerText(), /年間準決勝3連対率\s+0\.0%\s+0走/);
    assert.deepEqual(await dialog.locator('svg text').allTextContents(), ['先行力', '捲り', '瞬発力', '差し', '戦術対応力', '現在の調子']);
    assert.equal(await dialog.locator('meter').count(), 7);
    assert.match(await dialog.innerText(), /1着確率\s+13\.0%[\s\S]*2着以内\s+27\.0%[\s\S]*3着以内\s+44\.0%/);
    await dialog.getByRole('button', { name: /架空選手2/ }).click();
    await dialog.getByRole('heading', { name: '架空選手2', exact: true }).waitFor();
    assert.match(await dialog.innerText(), /1着確率\s+14\.0%/);
    assert.equal(await dialog.locator('svg [data-evidence-point]').count(), 1);
    await dialog.getByText('11/25 2着', {exact:true}).waitFor();
    assert.equal(await dialog.getByText('11/26 3着', {exact:true}).count(), 0);
    finished = true;
    await page.clock.fastForward(61_000);
    await dialog.getByText('11/26 3着', {exact:true}).waitFor();
    assert.match(await dialog.innerText(), /確認 2走[\s\S]*1着 0走 · 3着以内 2走/);
    assert.equal(await dialog.getByRole('button', { name: /架空選手2/ }).getAttribute('aria-pressed'), 'true');
    assert.match(await dialog.innerText(), /1着確率\s+14\.0%/);
    assert.equal(await dialog.getByText('このレースの確定着順').count(), 0);
    checkedField = true;
    // A stalled archive read cannot hide an independently confirmed finish.
    await page.route(BASE + 'rider-history/latest.json', () => {});
    await page.clock.fastForward(61_000);
    await dialog.getByText('このレースの確定着順').waitFor();
    assert.match(await dialog.innerText(), /このレースの確定着順\s*3着/);
    assert.match(await dialog.innerText(), /1着確率\s+14\.0%/);
    assert.ok(await dialog.evaluate(node => node.scrollWidth <= node.clientWidth + 1));
    await page.keyboard.press('Escape');
    await dialog.waitFor({ state: 'hidden' });
    assert.equal(await opener.evaluate(node => document.activeElement === node), true);
    assert.equal(calls.filter(url => url.endsWith('/rank-distributions/' + TODAY + '.json')).length, 1);
  });
});
