(() => {
  'use strict';
  let state = JSON.parse(document.getElementById('playoff-initial-state').textContent);
  let mode = 'actual', selectedRound = state.active_round, manualRound = false, busy = false;
  const $ = id => document.getElementById(id);
  const el = (tag, cls, text) => { const node = document.createElement(tag); if (cls) node.className = cls; if (text !== undefined) node.textContent = text; return node; };
  const valid = value => typeof value === 'number' && Number.isFinite(value);
  const points = value => valid(value) ? value.toFixed(2) : '—';
  function teamRow(team, status = '', color = '', showScores = true) {
    const row = el('div', 'playoff-team' + (color ? ' is-' + color : ''));
    const fallback = el('span', 'playoff-avatar', (team.name || '?').slice(0, 1));
    if (/^https?:\/\//.test(team.logo_url || '')) {
      const img = el('img'); img.src = team.logo_url; img.alt = ''; img.loading = 'lazy';
      img.addEventListener('error', () => img.replaceWith(fallback), {once:true}); row.append(img);
    } else row.append(fallback);
    const identity = el('div'); identity.append(el('div', 'playoff-name', team.name), el('span', 'playoff-seed', `Seed ${team.seed}`)); row.append(identity);
    if (showScores) {
      const score = el('div', 'playoff-score', points(mode === 'projected' ? team.projected : team.score));
      score.append(el('small', '', `${mode === 'projected' ? 'Actual' : 'Proj'} ${points(mode === 'projected' ? team.score : team.projected)}`)); row.append(score);
    }
    if (status) row.append(el('div', 'playoff-status', status));
    return row;
  }
  function remainingTeams(rounds) {
    let remaining = 10;
    for (const round of rounds) {
      if (!round.final) break;
      remaining = round.week === 14 ? 8 : round.advance;
    }
    return remaining;
  }
  function render() {
    const remaining = remainingTeams(state.rounds);
    $('playoff-stakes').textContent = state.champion ? 'One champion. Mamba forever.' : `${remaining} teams${remaining < 10 ? ' remain' : ''}. 1 champion.`;
    $('playoff-seed-note').textContent = state.locked ? 'Seeds locked to the final Week 13 hybrid standings.' : `Seeding preview through Week ${state.seed_through_week}. Seeds lock when Week 13 is final.`;
    $('playoff-sort-note').textContent = mode === 'actual' ? 'Ordered by actual scores. Live projections appear below each score.' : 'Ordered by projected final scores from actual starting lineups. Only final actual results advance teams.';
    const date = new Date(state.updated * 1000).toLocaleString();
    $('playoff-updated').textContent = `Updated ${date} · Refreshes every 45 seconds while viewing`;
    $('playoff-header-status').textContent = `Updated ${new Date(state.updated * 1000).toLocaleTimeString()}`;
    $('playoff-warnings').replaceChildren(...state.warnings.map(w => el('p','playoff-warning',w)));
    document.querySelectorAll('[data-score-mode]').forEach(b => b.setAttribute('aria-pressed', String(b.dataset.scoreMode === mode)));
    document.querySelectorAll('[data-round]').forEach(b => {
      const week = Number(b.dataset.round), round = state.rounds.find(r => r.week === week);
      b.setAttribute('aria-pressed', String(week === selectedRound));
      b.classList.toggle('is-complete', Boolean(round && round.final));
      b.classList.toggle('is-current', week === state.active_round && !round?.final);
      b.setAttribute('aria-label', `Week ${week}, ${round?.title || ''}${round?.final ? ', completed' : week === state.active_round ? ', current round' : ', upcoming'}`);
    });
    const cards = state.rounds.map(round => {
      const card = el('article', `playoff-round${round.week === state.active_round ? ' is-current' : ''}${round.week === selectedRound ? ' is-selected' : ''}${round.week === 17 ? ' playoff-final' : ''}`);
      card.setAttribute('aria-label', `Week ${round.week} ${round.title}`);
      const header = el('header','playoff-round-header'), top = el('div');
      top.append(el('span','playoff-week',`Week ${round.week}`),el('span','playoff-state',round.status));
      header.append(top,el('h3','',round.title),el('p','',round.week === 14 ? '7 vs 10 · 8 vs 9 · winners advance' : round.week === 17 ? '2 teams · 1 champion' : `${round.count} teams · top ${round.advance} advance`)); card.append(header);
      const field = mode === 'projected' && !round.final ? 'projected' : 'score';
      const rows = [...round.rows].sort((a,b) => Number(!valid(a[field]))-Number(!valid(b[field])) || (valid(a[field]) && valid(b[field]) ? b[field]-a[field] : 0) || (valid(a[field]) && valid(b[field]) ? a.mamba_rank-b.mamba_rank : a.seed-b.seed));
      const complete = rows.length === round.count && rows.every(t => valid(t[field]));
      if (round.week === 14) {
        (round.matchups || []).forEach(matchup => {
          const link = el('a', 'playoff-playin-matchup');
          link.href = `/playoffs/matchup?season=${state.season}&seed=${matchup.seed}`;
          link.append(el('div', 'playoff-playin-label', `Seed ${matchup.seed} vs Seed ${17 - matchup.seed}`));
          const pair = matchup.teams;
          const ready = pair.length === 2 && pair.every(t => valid(t[field]));
          const leader = ready ? [...pair].sort((a,b) => b[field]-a[field] || a.mamba_rank-b.mamba_rank)[0].team_key : null;
          pair.forEach(team => {
            const won = matchup.winner === team.team_key;
            const status = round.final ? (won ? 'Advanced' : 'Eliminated') : !state.locked ? 'Provisional seed' : round.started && ready ? (leader === team.team_key ? (mode === 'projected' ? 'Projected winner' : 'Currently leading') : 'Currently trailing') : '';
            link.append(teamRow(team, status, round.final ? (won ? 'advancing' : 'eliminated') : ''));
          });
          link.append(el('div', 'playoff-playin-link', 'View lineup & player points →'));
          card.append(link);
        });
      } else rows.forEach((team,index) => {
        let status = '', color = '';
        if (round.final) { const won = round.winners.includes(team.team_key); status = won ? (round.week === 17 ? 'Champion' : 'Advanced') : (round.week === 17 ? 'Runner-up' : 'Eliminated'); color = won ? 'advancing' : 'eliminated'; }
        else if (round.started && complete) { const advancing = index < round.advance; status = advancing ? (mode === 'projected' ? 'Projected to advance' : 'Currently advancing') : 'Below the cut'; color = advancing ? 'advancing' : ''; }
        else if (!state.locked) status = 'Provisional seed';
        card.append(teamRow(team, status, color));
        if (index + 1 === round.advance && complete) card.append(el('div','playoff-cutoff',round.final ? (round.week === 17 ? 'Champion' : 'Advancement cutoff') : 'Advancement cutoff · ties favor better Mamba rank'));
      });
      if (round.missing_slots) card.append(el('div','playoff-placeholder',round.week === 15 ? '2 places reserved for the Week 14 qualifiers.' : `${round.missing_slots} places await the previous round’s final results.`));
      if (!state.locked && round.week === 14) card.append(el('p','playoff-round-note','This field can change until Week 13 is final.'));
      if (round.projection_error) card.append(el('p','playoff-round-note','Live projections are delayed or unavailable.'));
      if (round.stale) card.append(el('p','playoff-round-note','Showing the last available scores.'));
      return card;
    });
    $('playoff-rounds').replaceChildren(...cards);
    $('playoff-bye-teams').replaceChildren(...state.byes.map(t => teamRow(t, '', '', false)));
    $('playoff-outside-label').textContent = state.locked ? 'Did not qualify · seeds 11 and below' : 'Currently outside the playoff field';
    $('playoff-outside-teams').replaceChildren(...state.outside.map(t => teamRow(t, '', '', false)));
    $('playoff-champion').replaceChildren();
    if (state.champion) { const banner = el('div','playoff-champion-card'); banner.append(el('p','playoff-champion-eyebrow','THE TITLE IS CLAIMED'),el('h3','',`${state.season} Mamba Champion`),teamRow(state.champion,'Champion','advancing')); $('playoff-champion').append(banner); }
  }
  document.querySelectorAll('[data-score-mode]').forEach(b => b.addEventListener('click', () => {mode = b.dataset.scoreMode; render();}));
  document.querySelectorAll('[data-round]').forEach(b => b.addEventListener('click', () => {selectedRound = Number(b.dataset.round); manualRound = true; render();}));
  async function refresh() {
    if (busy || document.hidden) return;
    busy = true;
    try {
      const response = await fetch(`/api/playoffs?season=${state.season}`,{cache:'no-store'});
      if (!response.ok) throw new Error('Refresh failed');
      const next = await response.json();
      if (!Array.isArray(next.rounds)) throw new Error('Incomplete data');
      if (!manualRound || next.active_round !== state.active_round) {selectedRound = next.active_round; manualRound = false;}
      state = next; render();
    } catch (_) { $('playoff-updated').textContent = 'Refresh delayed · showing the last successful update. Retrying automatically.'; $('playoff-header-status').textContent = 'Scores temporarily delayed'; }
    finally {busy = false;}
  }
  render(); setInterval(refresh,45000);
  document.addEventListener('visibilitychange', () => {if (!document.hidden) refresh();});
})();
