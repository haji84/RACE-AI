(function () {
  'use strict';

  const state = {
    data: null,
    activeTab: 'priority',
    statusFilter: 'all',
    venueFilter: 'all',
  };

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function formatYen(value) {
    if (value === null || value === undefined || Number.isNaN(Number(value))) return '—';
    return `${Number(value).toLocaleString('ja-JP')}円`;
  }

  function formatSignedYen(value) {
    if (value === null || value === undefined || Number.isNaN(Number(value))) return '—';
    const num = Number(value);
    const sign = num > 0 ? '+' : '';
    return `${sign}${num.toLocaleString('ja-JP')}円`;
  }

  function formatPct(value) {
    if (value === null || value === undefined || Number.isNaN(Number(value))) return '—';
    return `${Number(value).toFixed(1)}%`;
  }

  function styleClass(styleCode) {
    if (styleCode === 'SOLID_SUJI') return 'badge-style-solid';
    if (styleCode === 'TACTICAL_UPSET') return 'badge-style-upset';
    return 'badge-style-balance';
  }

  function resultBadgeClass(card) {
    if (card.hit === true) return 'badge-result-hit';
    if (card.hit === false) return 'badge-result-miss';
    return 'badge-result-open';
  }

  function renderCarBalls(cars) {
    const wrap = el('span', 'pick-cars');
    cars.forEach((car, idx) => {
      if (idx > 0) wrap.appendChild(el('span', 'car-sep', '-'));
      wrap.appendChild(el('span', `car-ball car-${car}`, String(car)));
    });
    return wrap;
  }

  function renderRaceCard(card) {
    const article = el('article', `race-card${card.state_code === 'skipped' ? ' is-skipped' : ''}`);

    const header = el('div', 'card-header');
    const left = el('div', 'race-meta-left');
    const titleRow = el('div', 'race-title-row');
    titleRow.appendChild(el('span', 'race-name', card.race_label));
    titleRow.appendChild(el('span', 'race-sub', `${card.grade_ja}・${card.race_title}（${card.field_label}）`));
    left.appendChild(titleRow);
    left.appendChild(el('div', 'cutoff-time', `締切 ${card.cutoff_time_jst}`));
    header.appendChild(left);

    const statusBadge = el('span', `badge ${resultBadgeClass(card)}`, card.result_badge);
    header.appendChild(statusBadge);
    article.appendChild(header);

    const badges = el('div', 'badge-row');
    badges.appendChild(el('span', `badge badge-rank-${card.rank}`, `${card.rank_label}・${card.rank_title}`));
    badges.appendChild(el('span', `badge ${styleClass(card.style_code)}`, `${card.style_badge}（${card.style_detail}）`));
    article.appendChild(badges);

    const lineBox = el('div', 'line-box');
    lineBox.appendChild(el('span', 'line-caption', '並び予想'));
    lineBox.appendChild(el('div', 'line-text', card.line_text));
    article.appendChild(lineBox);

    const metrics = el('div', 'metric-grid');
    const m1 = el('div', 'metric-item');
    m1.appendChild(el('span', 'metric-label', '推定的中率'));
    m1.appendChild(el('strong', 'metric-val', card.hit_prob_text));
    metrics.appendChild(m1);

    const m2 = el('div', 'metric-item');
    m2.appendChild(el('span', 'metric-label', '期待値'));
    m2.appendChild(el('strong', 'metric-val', card.ev_text));
    metrics.appendChild(m2);

    const m3 = el('div', 'metric-item');
    m3.appendChild(el('span', 'metric-label', '推奨配分'));
    m3.appendChild(el('strong', 'metric-val', card.total_stake_text));
    metrics.appendChild(m3);
    article.appendChild(metrics);

    if (card.winning_combo) {
      const resultLine = el('p', 'reason-text', `確定着順：${card.winning_combo}${card.payout_yen ? `／払戻 ${formatYen(card.payout_yen)}` : ''}`);
      article.appendChild(resultLine);
    }

    if (card.reason_ja) {
      article.appendChild(el('p', 'reason-text', card.reason_ja));
    }

    if (card.safety_note_ja) {
      article.appendChild(el('p', 'safety-note', card.safety_note_ja));
    }

    if (card.picks && card.picks.length > 0) {
      const picksWrap = el('div', 'picks-wrap');
      const pHead = el('div', 'picks-header');
      pHead.appendChild(el('span', null, `推奨買い目（3連単 ${card.ticket_count}点）`));
      pHead.appendChild(el('span', null, `合成オッズ ${card.synthetic_odds_text}`));
      picksWrap.appendChild(pHead);

      const ul = el('ul', 'pick-list');
      card.picks.forEach((p) => {
        const isWinner = card.winning_combo && p.ticket === card.winning_combo;
        const li = el('li', `pick-row${isWinner ? ' is-winner' : ''}`);
        const leftBox = el('div', 'pick-left');
        leftBox.appendChild(renderCarBalls(p.cars));
        if (p.weight_label_ja) {
          leftBox.appendChild(el('span', `weight-pill weight-${p.weight_tier || 'core'}`, p.weight_label_ja));
        }
        li.appendChild(leftBox);

        const figs = el('div', 'pick-figures');
        figs.appendChild(el('span', null, p.odds_text));
        figs.appendChild(el('span', 'pick-stake', p.stake_text));
        li.appendChild(figs);
        ul.appendChild(li);
      });
      picksWrap.appendChild(ul);
      article.appendChild(picksWrap);
    }

    return article;
  }

  function renderPriorityTab() {
    const container = document.getElementById('priority-list');
    container.innerHTML = '';
    const races = state.data.priority_races || [];
    if (!races.length) {
      container.appendChild(el('div', 'empty-state', '本日のS・Aランク勝負レースはまだありません。'));
      return;
    }
    races.forEach((card) => container.appendChild(renderRaceCard(card)));
  }

  function renderVenueChips() {
    const row = document.getElementById('venue-filters');
    row.innerHTML = '';
    const venues = ['all', ...(state.data.venues || [])];
    venues.forEach((v) => {
      const btn = el(
        'button',
        `filter-chip${state.venueFilter === v ? ' is-active' : ''}`,
        v === 'all' ? '全開催場' : v
      );
      btn.type = 'button';
      btn.addEventListener('click', () => {
        state.venueFilter = v;
        renderVenueChips();
        renderAllRacesTab();
      });
      row.appendChild(btn);
    });
  }

  function renderAllRacesTab() {
    const container = document.getElementById('all-races-list');
    container.innerHTML = '';
    const filtered = (state.data.all_races || []).filter((c) => {
      const okStatus = state.statusFilter === 'all' || c.state_code === state.statusFilter;
      const okVenue = state.venueFilter === 'all' || c.venue_name === state.venueFilter;
      return okStatus && okVenue;
    });
    if (!filtered.length) {
      container.appendChild(el('div', 'empty-state', '条件に一致するレースがありません。'));
      return;
    }
    filtered.forEach((card) => container.appendChild(renderRaceCard(card)));
  }

  function renderKpiBlock(title, summary) {
    const card = el('div', 'analytics-card');
    card.appendChild(el('h3', null, title));
    const grid = el('div', 'kpi-grid');

    const items = [
      { label: '投資額', val: formatYen(summary.stake_yen), cls: '' },
      { label: '回収額', val: formatYen(summary.payout_yen), cls: '' },
      {
        label: '収支・回収率',
        val: `${formatSignedYen(summary.net_yen)}（${formatPct(summary.roi_pct)}）`,
        cls: summary.net_yen > 0 ? 'is-plus' : summary.net_yen < 0 ? 'is-minus' : '',
      },
      {
        label: '的中率',
        val: `${formatPct(summary.hit_rate_pct)}（${summary.hits}/${summary.settled_races}）`,
        cls: '',
      },
    ];
    items.forEach((it) => {
      const tile = el('div', 'kpi-tile');
      tile.appendChild(el('span', 'kpi-label', it.label));
      tile.appendChild(el('strong', `kpi-value ${it.cls}`, it.val));
      grid.appendChild(tile);
    });
    card.appendChild(grid);
    return card;
  }

  function renderAnalyticsTab() {
    const a = state.data.analytics;
    const kpiWrap = document.getElementById('analytics-kpi');
    kpiWrap.innerHTML = '';
    kpiWrap.appendChild(renderKpiBlock('本日の収支サマリー', a.today));
    kpiWrap.appendChild(renderKpiBlock('累計の収支サマリー', a.cumulative));

    const rankWrap = document.getElementById('analytics-rank');
    rankWrap.innerHTML = '';
    const rankCard = el('div', 'analytics-card');
    rankCard.appendChild(el('h3', null, 'ランク別実績（S〜D）'));
    (a.by_rank || []).forEach((r) => {
      const row = el('div', 'stat-row');
      const top = el('div', 'stat-top');
      top.appendChild(el('span', 'stat-title', `${r.rank_label}（${r.rank_title}）`));
      top.appendChild(
        el(
          'span',
          'stat-nums',
          `${r.total_races}件／的中 ${formatPct(r.hit_rate_pct)}／回収 ${formatPct(r.roi_pct)}`
        )
      );
      row.appendChild(top);
      const track = el('div', 'bar-track');
      const fill = el('div', 'bar-fill');
      fill.style.width = `${Math.min(100, Math.max(0, Number(r.hit_rate_pct || 0)))}%`;
      track.appendChild(fill);
      row.appendChild(track);
      rankCard.appendChild(row);
    });
    rankWrap.appendChild(rankCard);

    const styleWrap = document.getElementById('analytics-style');
    styleWrap.innerHTML = '';
    const styleCard = el('div', 'analytics-card');
    styleCard.appendChild(el('h3', null, '戦術スタイル別実績'));
    (a.by_style || []).forEach((s) => {
      const row = el('div', 'stat-row');
      const top = el('div', 'stat-top');
      top.appendChild(el('span', 'stat-title', `${s.style_label}（${s.style_detail}）`));
      top.appendChild(
        el(
          'span',
          'stat-nums',
          `${s.total_races}件／的中 ${formatPct(s.hit_rate_pct)}／回収 ${formatPct(s.roi_pct)}`
        )
      );
      row.appendChild(top);
      styleCard.appendChild(row);
    });
    styleWrap.appendChild(styleCard);

    const dailyWrap = document.getElementById('analytics-daily');
    dailyWrap.innerHTML = '';
    const dailyCard = el('div', 'analytics-card');
    dailyCard.appendChild(el('h3', null, '日別推移'));
    (a.daily_history || []).forEach((d) => {
      const row = el('div', 'stat-row');
      const top = el('div', 'stat-top');
      top.appendChild(el('span', 'stat-title', d.day_ja));
      top.appendChild(
        el(
          'span',
          'stat-nums',
          `的中 ${d.hits}/${d.races}・投資 ${formatYen(d.stake_yen)}・回収 ${formatPct(d.roi_pct)}`
        )
      );
      row.appendChild(top);
      dailyCard.appendChild(row);
    });
    dailyWrap.appendChild(dailyCard);
  }

  function switchTab(tabKey) {
    state.activeTab = tabKey;
    document.querySelectorAll('.nav-btn').forEach((btn) => {
      const active = btn.dataset.tab === tabKey;
      btn.classList.toggle('is-active', active);
      btn.setAttribute('aria-selected', String(active));
    });
    ['priority', 'all', 'analytics'].forEach((name) => {
      const panel = document.getElementById(`panel-${name}`);
      const active = name === tabKey;
      panel.hidden = !active;
      panel.classList.toggle('is-active', active);
    });
    window.scrollTo({ top: 0, behavior: 'smooth' });
  }

  function bindControls() {
    document.querySelectorAll('.nav-btn').forEach((btn) => {
      btn.addEventListener('click', () => switchTab(btn.dataset.tab));
    });
    document.querySelectorAll('#status-filters .filter-chip').forEach((btn) => {
      btn.addEventListener('click', () => {
        state.statusFilter = btn.dataset.status;
        document.querySelectorAll('#status-filters .filter-chip').forEach((b) => {
          b.classList.toggle('is-active', b === btn);
        });
        renderAllRacesTab();
      });
    });
  }

  function renderAll(data) {
    state.data = data;
    document.getElementById('app-title').textContent = data.app_title;
    document.getElementById('day-label').textContent = data.day_label_ja;
    document.getElementById('updated-at').textContent = data.updated_at_ja;
    document.getElementById('count-priority').textContent = `${data.counts.priority}件`;
    document.getElementById('count-open').textContent = `${data.counts.open}件`;
    document.getElementById('count-settled').textContent = `${data.counts.settled}件`;
    document.getElementById('count-skipped').textContent = `${data.counts.skipped}件`;

    renderPriorityTab();
    renderVenueChips();
    renderAllRacesTab();
    renderAnalyticsTab();
  }

  async function init() {
    bindControls();
    try {
      const res = await fetch('./data/latest.json', { cache: 'no-store' });
      if (!res.ok) throw new Error('取得失敗');
      const data = await res.json();
      renderAll(data);
    } catch (_err) {
      document.getElementById('priority-list').innerHTML =
        '<div class="empty-state">データの読み込みに失敗しました。しばらく経ってから再読み込みしてください。</div>';
    }
  }

  document.addEventListener('DOMContentLoaded', init);
})();
