// Post library items to Instagram and manage their ad budgets (server side: publish.py, publish_routes.py).
// The library page calls wmvPublish.button(item) for each card; this file adds the post dialog.
// The Post & Ads page (publish.html) calls wmvPublish.mountPage(root) for the full view: create, posts, boosts.
(() => {
  const POLL_MS = 4000;
  const STATUS_TEXT = { queued: 'Starting…', uploading: 'Uploading to Instagram…', processing: 'Instagram is processing it…',
    published: 'Posted', failed: 'Not posted' };
  let state = null;
  const buttons = new Map(); // item key → [refresh functions]

  const css = `
  .pb-btn { font:inherit; font-size:12px; font-weight:700; letter-spacing:.04em; background:var(--pb-btn,var(--live,#fc4024)); color:var(--pb-btn-text,#fff); border:0; padding:6px 11px; min-height:30px; cursor:pointer; }
  .pb-link { font:inherit; font-size:12px; font-weight:600; color:var(--ok,#1fa86e); }
  .pb-btn.done { background:none; color:var(--ok,#1fa86e); border:1px solid var(--ok,#1fa86e); }
  .pb-btn:disabled { opacity:.5; cursor:default; }
  .pb-open { margin-left:auto; font:inherit; font-size:12px; font-weight:600; background:none; color:var(--text,#f2f2ef); border:1px solid var(--border-2,rgba(226,227,225,.4)); padding:6px 12px; cursor:pointer; }
  dialog.pb { background:var(--surface,#141412); color:var(--text,#f2f2ef); border:1px solid var(--border-2,rgba(226,227,225,.4)); padding:0; margin:auto; width:min(680px,calc(100vw - 24px)); max-height:calc(100vh - 24px); overflow:auto; }
  dialog.pb::backdrop { background:rgba(0,0,0,.72); }
  .pb-in { padding:18px; display:flex; flex-direction:column; gap:12px; font-size:14px; line-height:1.5; }
  .pb-in h3 { font-family:var(--serif,Georgia,serif); font-weight:400; font-size:26px; line-height:1.1; }
  .pb-in h4 { font-size:13px; font-weight:700; letter-spacing:.06em; text-transform:uppercase; color:var(--dim,#a9aaa6); }
  .pb-in p.dim, .pb-in .dim { color:var(--dim,#a9aaa6); font-size:13px; }
  .pb-in label { display:flex; flex-direction:column; gap:4px; font-size:12px; color:var(--dim,#a9aaa6); }
  .pb-in textarea, .pb-in input, .pb-in select { font:inherit; font-size:14px; background:var(--bg,#0b0b0b); color:var(--text,#f2f2ef); border:1px solid var(--border-2,rgba(226,227,225,.4)); padding:8px 10px; min-width:0; }
  .pb-in textarea { min-height:170px; resize:vertical; }
  .pb-row { display:flex; flex-wrap:wrap; gap:10px; align-items:flex-end; }
  .pb-row label { flex:1 1 130px; }
  .pb-msg { font-size:13px; min-height:18px; }
  .pb-msg.err { color:var(--live,#fc4024); } .pb-msg.ok { color:var(--ok,#1fa86e); }
  .pb-in a { color:var(--text,#f2f2ef); }
  .pb-camp { border-top:1px solid var(--border,rgba(226,227,225,.13)); padding-top:12px; display:flex; flex-direction:column; gap:8px; }
  .pb-camp b.n { font-size:14px; }
  .pb-chip { font-family:var(--mono,monospace); font-size:10px; letter-spacing:.08em; text-transform:uppercase; padding:2px 7px; border:1px solid var(--border-2,rgba(226,227,225,.4)); }
  .pb-chip.on { color:var(--ok,#1fa86e); border-color:var(--ok,#1fa86e); } .pb-chip.warn { color:var(--live,#fc4024); border-color:var(--live,#fc4024); }
  .pb-stats { font-family:var(--mono,monospace); font-size:12px; color:var(--dim,#a9aaa6); }
  .pb-small { width:92px; }
  .pb-chip.sched { color:var(--cyan,#3bb3c9); border-color:var(--cyan,#3bb3c9); }
  .pb-check { flex-direction:row !important; align-items:center; gap:8px !important; color:var(--text,#f2f2ef) !important; font-size:13px !important; cursor:pointer; }
  .pb-check input { width:16px; height:16px; padding:0; }
  .pb-page { display:flex; flex-direction:column; gap:26px; }
  .pb-page .pb-in { padding:0; }
  .pb-sec { background:var(--surface,#141412); border:1px solid var(--border,rgba(226,227,225,.13)); padding:16px; display:flex; flex-direction:column; gap:12px; font-size:14px; line-height:1.5; min-width:0; }
  .pb-sec > h3 { font-family:var(--serif,Georgia,serif); font-weight:400; font-size:28px; line-height:1.1; }
  .pb-sum { display:grid; grid-template-columns:repeat(auto-fit,minmax(150px,1fr)); gap:12px; }
  .pb-sum div { background:var(--surface,#141412); border:1px solid var(--border,rgba(226,227,225,.13)); padding:14px; display:flex; flex-direction:column; gap:4px; }
  .pb-sum b { font-family:var(--slab,sans-serif); font-weight:900; font-size:28px; line-height:1; font-variant-numeric:tabular-nums; }
  .pb-sum span { font-family:var(--mono,monospace); font-size:10px; letter-spacing:.12em; text-transform:uppercase; color:var(--faint,#75766f); }
  .pb-grid { display:grid; grid-template-columns:repeat(auto-fill,minmax(min(100%,420px),1fr)); gap:14px; }
  .pb-grid .pb-camp { border:1px solid var(--border,rgba(226,227,225,.13)); padding:12px; background:var(--bg,#0b0b0b); min-width:0; }
  .pb-post { display:flex; flex-direction:column; gap:6px; border-top:1px solid var(--border,rgba(226,227,225,.13)); padding-top:10px; }
  .pb-post .t { font-weight:600; overflow-wrap:anywhere; }
  .pb-prev { width:120px; aspect-ratio:9/16; object-fit:cover; background:#000; border:1px solid var(--border,rgba(226,227,225,.13)); }
  .pb-create { display:grid; grid-template-columns:auto minmax(0,1fr); gap:16px; align-items:start; }
  @media (max-width:560px){ .pb-create { grid-template-columns:1fr; } .pb-prev { width:96px; } }`;

  function el(tag, attrs, ...kids) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v == null || v === false) continue;
      if (k === 'class') node.className = v; else if (k === 'text') node.textContent = v; else if (k.startsWith('on')) node[k] = v; else node.setAttribute(k, v);
    }
    for (const kid of kids.flat()) if (kid != null) node.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
    return node;
  }

  async function call(path, opts = {}) {
    const res = await fetch('api/publish/' + path, { credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, ...opts });
    let body = null;
    try { body = await res.json(); } catch (e) { /* no JSON body */ }
    if (!res.ok) {
      const err = new Error(body && typeof body.detail === 'string' ? body.detail : 'Something went wrong (HTTP ' + res.status + ').');
      err.status = res.status;
      throw err;
    }
    return body;
  }
  const send = (path, method, data) => call(path, { method, body: JSON.stringify(data) });
  const rupees = (n) => '₹' + Number(n).toLocaleString('en-IN', { maximumFractionDigits: 2 });
  // Boost times are entered and shown in the audience city's own clock.
  const ZONES = { dubai: { offset: '+04:00', tz: 'Asia/Dubai', label: 'Dubai time' }, bangalore: { offset: '+05:30', tz: 'Asia/Kolkata', label: 'India time' } };
  const zoneFor = (audienceKey) => {
    const a = state && state.audiences.find((x) => x.key === audienceKey);
    return ZONES[a && a.cities.length === 1 ? a.cities[0] : 'bangalore'] || ZONES.bangalore;
  };
  const when = (iso, zone) => iso ? new Date(iso).toLocaleString('en-IN', { timeZone: zone.tz, weekday: 'short', day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }) + ' ' + zone.label : '';
  // "Tomorrow 09:00" in the zone, as the value of a datetime-local input.
  const tomorrowNine = (zone) => new Date(Date.now() + 864e5).toLocaleDateString('en-CA', { timeZone: zone.tz }) + 'T09:00';
  const TRIAL_TEXT = { manual: 'Trial reel · you share it', auto: 'Trial reel · auto-share' };
  const itemKey = (item) => item.kind + ':' + item.key;

  async function loadState() {
    try { state = await call('state'); } catch (e) { state = null; }
    buttons.forEach((list) => list.forEach((fn) => fn()));
  }

  function dialog(title) {
    const body = el('div', { class: 'pb-in' });
    const box = el('dialog', { class: 'pb' }, body);
    const close = el('button', { class: 'pb-open', type: 'button', text: 'Close', onclick: () => box.close() });
    body.append(el('div', { class: 'pb-row' }, el('h3', { text: title }), close));
    box.addEventListener('close', () => box.remove());
    document.body.append(box);
    box.showModal();
    return { box, body };
  }

  // Asks for the WMV password when posting is locked. Resolves once unlocked.
  function unlock(body) {
    if (state && state.unlocked) return Promise.resolve();
    return new Promise((resolve) => {
      const input = el('input', { type: 'password', autocomplete: 'current-password' });
      const msg = el('div', { class: 'pb-msg', 'aria-live': 'polite' });
      const go = el('button', { class: 'pb-btn', type: 'button', text: 'Unlock' });
      const wrap = el('div', { class: 'pb-row' }, el('label', {}, 'WMV password (needed to post or change budgets)', input), go);
      const section = el('div', {}, wrap, msg);
      body.append(section);
      const attempt = async () => {
        go.disabled = true; msg.className = 'pb-msg'; msg.textContent = 'Checking…';
        try {
          await send('login', 'POST', { password: input.value });
          state.unlocked = true; section.remove(); resolve();
        } catch (e) { msg.className = 'pb-msg err'; msg.textContent = e.message; go.disabled = false; }
      };
      go.onclick = attempt;
      input.onkeydown = (e) => { if (e.key === 'Enter') attempt(); };
      input.focus();
    });
  }

  function boostForm(mediaId, postId, title, onDone) {
    const lim = state.limits;
    const audience = el('select', {}, state.audiences.map((a) => el('option', { value: a.key, text: `${a.label} (${a.ages[0]}–${a.ages[1]})` })));
    const daily = el('input', { type: 'number', class: 'pb-small', min: lim.min_daily_inr, max: lim.max_daily_inr, step: '10', value: lim.min_daily_inr });
    const days = el('input', { type: 'number', class: 'pb-small', min: '1', max: lim.max_days, value: '3' });
    const total = el('div', { class: 'dim' });
    const msg = el('div', { class: 'pb-msg', 'aria-live': 'polite' });
    const startMode = el('select', {}, el('option', { value: 'now', text: 'As soon as it is switched on' }), el('option', { value: 'later', text: 'At a set time' }));
    const startAt = el('input', { type: 'datetime-local' });
    const startLabel = el('label', { hidden: '' }, 'Start time', startAt);
    const activate = el('input', { type: 'checkbox' });
    const go = el('button', { class: 'pb-btn', type: 'button' });
    const startIso = () => (startMode.value === 'later' && startAt.value ? startAt.value + ':00' + zoneFor(audience.value).offset : '');
    const draw = () => {
      const a = state.audiences.find((x) => x.key === audience.value);
      const zone = zoneFor(audience.value);
      startLabel.hidden = startMode.value !== 'later';
      startLabel.firstChild.textContent = `Start time (${zone.label})`;
      if (startMode.value === 'later' && !startAt.value) startAt.value = tomorrowNine(zone);
      const from = startIso() ? `Starts ${when(startIso(), zone)}, runs ${days.value} day(s).` : `Runs ${days.value} day(s) from when it is switched on.`;
      total.textContent = `Up to ${rupees(daily.value * days.value)} in total. ${from} The button on the ad opens ${a.link.replace('https://', '')}.`;
      go.textContent = activate.checked ? (startIso() ? 'Schedule boost' : 'Create boost and switch on') : 'Create boost (paused)';
    };
    [audience, daily, days, startMode, startAt, activate].forEach((n) => { n.oninput = draw; n.onchange = draw; });
    draw();
    go.onclick = async () => {
      if (startMode.value === 'later' && !startAt.value) { msg.className = 'pb-msg err'; msg.textContent = 'Pick a start time.'; return; }
      if (activate.checked && !confirm(`Switch this boost on? It spends up to ${rupees(daily.value * days.value)} in total${startIso() ? ', starting ' + when(startIso(), zoneFor(audience.value)) : ', starting now'}.`)) return;
      go.disabled = true; msg.className = 'pb-msg'; msg.textContent = 'Creating the campaign…';
      try {
        const boost = await send('boosts', 'POST', { ig_media_id: mediaId, post_id: postId, title, audience: audience.value,
          daily_inr: Number(daily.value), days: Number(days.value), start_at: startIso(), activate: activate.checked });
        const where = 'Manage it under Boosts on the Post & Ads page.';
        msg.className = 'pb-msg ok';
        msg.textContent = boost.status === 'active' ? (startIso() ? 'Boost scheduled and switched on. ' : 'Boost created and switched on. ') + where
          : boost.status === 'ready' ? (boost.error || 'Boost created and paused.') + ' ' + where
          : 'Campaign and audience created, paused. Meta did not attach the ad: ' + (boost.error || 'no reason given') + '. Ask Claude to attach it.';
        if (onDone) onDone(boost);
      } catch (e) { msg.className = 'pb-msg err'; msg.textContent = e.message; go.disabled = false; }
    };
    return el('div', { class: 'pb-camp' }, el('h4', { text: 'Boost this post' }),
      el('div', { class: 'pb-row' }, el('label', {}, 'Audience', audience), el('label', {}, 'Per day (₹)', daily), el('label', {}, 'Days', days)),
      el('div', { class: 'pb-row' }, el('label', {}, 'Start', startMode), startLabel),
      el('label', { class: 'pb-check' }, activate, 'Switch it on now (it starts spending at the start time)'),
      total, el('div', { class: 'pb-row' }, go), msg);
  }

  async function openPost(item) {
    const { body } = dialog('Post to Instagram');
    postForm(item, body);
  }

  // The caption box, trial choice, Post button and (once posted) the boost form for one item, drawn into `body`.
  function postForm(item, body, onChange) {
    if (!state || !state.configured) { body.append(el('p', { class: 'dim', text: 'Posting is not set up on this server yet.' })); return; }
    const earlier = state.posts[itemKey(item)];
    const sel = item.selection ? item.selection() : {};
    const what = item.kind === 'carousel'
      ? `Carousel “${item.title}” · ${sel.city} · ${sel.style} · cover ${String(sel.hook).toUpperCase()} (still slides)`
      : `Reel “${item.title}”`;
    body.append(el('p', { class: 'dim', text: what + ' → @wheres.my.vibe' }));
    if (earlier && earlier.status === 'published') {
      body.append(el('p', {}, 'Already posted: ', el('a', { href: earlier.permalink, target: '_blank', rel: 'noopener', text: earlier.permalink || 'on Instagram' })),
        boostForm(earlier.ig_media_id, earlier.id, item.title, onChange));
    }
    const caption = el('textarea', { maxlength: state.limits.caption_chars });
    caption.value = item.caption() || '';
    const count = el('span', { class: 'dim' });
    const drawCount = () => { count.textContent = `${caption.value.length} / ${state.limits.caption_chars}`; };
    caption.oninput = drawCount; drawCount();
    const again = earlier && earlier.status === 'published';
    const go = el('button', { class: 'pb-btn', type: 'button', text: again ? 'Post it again' : 'Post now' });
    const msg = el('div', { class: 'pb-msg', 'aria-live': 'polite' });
    const after = el('div');
    const trial = el('select', {}, el('option', { value: '', text: 'Normal reel (followers and everyone)' }),
      el('option', { value: 'manual', text: 'Trial reel: non-followers first, I share it myself later' }),
      el('option', { value: 'auto', text: 'Trial reel: Instagram shares it if it does well' }));
    body.append(el('label', {}, 'Caption', caption),
      item.kind === 'video' ? el('label', {}, 'Post as', trial) : null,
      item.kind === 'video' ? el('p', { class: 'dim', text: 'A trial reel is shown to people who do not follow you and stays off your profile grid until it is shared. Whether Meta lets a trial reel be boosted has not been tried yet.' }) : null,
      el('div', { class: 'pb-row' }, go, count), msg, after);
    go.disabled = true;
    unlock(body).then(() => { go.disabled = false; });

    const watch = async (id) => {
      for (;;) {
        const post = await call('posts/' + id);
        msg.className = 'pb-msg' + (post.status === 'failed' ? ' err' : post.status === 'published' ? ' ok' : '');
        msg.textContent = STATUS_TEXT[post.status] + (post.status === 'failed' ? ': ' + post.error : post.quality ? ` (${post.quality})` : '');
        if (post.status === 'published') {
          state.posts[itemKey(item)] = post;
          msg.append(' · ', el('a', { href: post.permalink, target: '_blank', rel: 'noopener', text: 'open on Instagram' }));
          after.replaceChildren(boostForm(post.ig_media_id, post.id, item.title, onChange));
          (buttons.get(itemKey(item)) || []).forEach((fn) => fn());
          if (onChange) onChange(post);
          return;
        }
        if (post.status === 'failed') { go.disabled = false; return; }
        await new Promise((r) => setTimeout(r, POLL_MS));
      }
    };
    go.onclick = async () => {
      const kind = item.kind === 'carousel' ? 'carousel' : trial.value ? 'trial reel' : 'reel';
      if (!confirm(`Post this ${kind} to @wheres.my.vibe now? It is public as soon as it goes up.`)) return;
      go.disabled = true; msg.className = 'pb-msg'; msg.textContent = 'Starting…';
      try {
        const post = await send('posts', 'POST', { kind: item.kind, key: item.key, title: item.title, caption: caption.value, again: Boolean(again),
          trial: item.kind === 'video' ? trial.value : '', ...sel });
        await watch(post.id);
      } catch (e) { msg.className = 'pb-msg err'; msg.textContent = e.message; go.disabled = false; }
    };
  }

  function campaignCard(c, reload) {
    const phase = c.phase || (c.effective_status === 'ACTIVE' ? 'running' : 'paused');
    const zone = zoneFor(c.audience) || ZONES.bangalore;
    const chips = [el('span', { class: 'pb-chip' + (phase === 'running' ? ' on' : phase === 'scheduled' ? ' sched' : ''), text: phase })];
    if (!['ACTIVE', 'PAUSED'].includes(c.effective_status)) chips.push(el('span', { class: 'pb-chip', text: c.effective_status.replace(/_/g, ' ').toLowerCase() }));
    if (c.needs_ad) chips.push(el('span', { class: 'pb-chip warn', text: 'needs ad' }));
    c.ads.forEach((a) => { if (a.effective_status !== c.effective_status) chips.push(el('span', { class: 'pb-chip', text: 'ad: ' + a.effective_status.replace(/_/g, ' ').toLowerCase() })); });
    const msg = el('div', { class: 'pb-msg', 'aria-live': 'polite' });
    const run = async (label, action) => {
      msg.className = 'pb-msg'; msg.textContent = label;
      try { await action(); await reload(); } catch (e) { msg.className = 'pb-msg err'; msg.textContent = e.message; }
    };
    const node = el('div', { class: 'pb-camp' }, el('div', { class: 'pb-row' }, el('b', { class: 'n', text: c.name }), chips),
      el('div', { class: 'pb-stats', text: `${rupees(c.spend_inr)} spent · ${c.impressions.toLocaleString('en-IN')} impressions · ${c.reach.toLocaleString('en-IN')} reached · ${c.link_clicks} link clicks${c.link_clicks ? ' · ' + rupees((c.spend_inr / c.link_clicks).toFixed(2)) + ' a click' : ''}` }));
    c.adsets.forEach((s) => {
      const daily = el('input', { type: 'number', class: 'pb-small', min: state.limits.min_daily_inr, max: state.limits.max_daily_inr, step: '10', value: Math.round(s.daily_inr) });
      const days = el('input', { type: 'number', class: 'pb-small', min: '1', max: state.limits.max_days, placeholder: 'days' });
      const ends = s.end_time ? when(s.end_time, zone) : 'no end date';
      const starts = s.start_time ? when(s.start_time, zone) : '';
      const notStarted = s.start_time && new Date(s.start_time) > new Date();
      const moveAt = el('input', { type: 'datetime-local' });
      const move = el('button', { class: 'pb-open', type: 'button', text: 'Move start', onclick: () => {
        if (!moveAt.value) { msg.className = 'pb-msg'; msg.textContent = 'Pick the new start time.'; return; }
        const iso = moveAt.value + ':00' + zone.offset;
        if (confirm(`Start “${s.name}” at ${when(iso, zone)} instead? It keeps its length.`)) run('Saving…', () => send('adsets/' + s.id, 'PATCH', { start_at: iso }));
      } });
      const save = el('button', { class: 'pb-open', type: 'button', text: 'Save', onclick: () => {
        const change = {};
        if (Number(daily.value) !== Math.round(s.daily_inr)) change.daily_inr = Number(daily.value);
        if (days.value) change.end_in_days = Number(days.value);
        if (!Object.keys(change).length) { msg.className = 'pb-msg'; msg.textContent = 'Nothing changed.'; return; }
        const text = [change.daily_inr ? `daily budget ${rupees(change.daily_inr)}` : '', change.end_in_days ? `ending ${change.end_in_days} day(s) from now` : ''].filter(Boolean).join(' and ');
        if (confirm(`Set “${s.name}” to ${text}?`)) run('Saving…', () => send('adsets/' + s.id, 'PATCH', change));
      } });
      node.append(el('div', { class: 'pb-row' }, el('span', { class: 'dim', text: `${s.name} · ${notStarted ? 'starts' : 'started'} ${starts} · ${phase === 'finished' ? 'ended' : 'ends'} ${ends}` })));
      if (phase === 'finished') return;
      node.append(el('div', { class: 'pb-row' }, el('label', {}, 'Per day (₹)', daily), el('label', {}, 'End in (days from now)', days), save));
      if (notStarted) node.append(el('div', { class: 'pb-row' }, el('label', {}, `New start (${zone.label})`, moveAt), move));
    });
    const sum = c.adsets.reduce((t, s) => t + s.daily_inr, 0);
    if (phase === 'finished') { node.append(msg); return node; }
    const toggle = c.status === 'ACTIVE'
      ? el('button', { class: 'pb-open', type: 'button', text: 'Pause', onclick: () => run('Pausing…', () => send(`campaigns/${c.id}/status`, 'POST', { active: false })) })
      : el('button', { class: 'pb-btn', type: 'button', text: 'Switch on', disabled: c.needs_ad ? '' : null, onclick: () => {
        if (confirm(`Switch on “${c.name}”? It spends up to ${rupees(sum)} a day until it ends or you pause it.`)) run('Switching on…', () => send(`campaigns/${c.id}/status`, 'POST', { active: true }));
      } });
    node.append(el('div', { class: 'pb-row' }, toggle, c.needs_ad ? el('span', { class: 'dim', text: 'Paused with no ad in it. Ask Claude to attach the ad, then switch it on.' }) : null), msg);
    return node;
  }

  async function openBudgets() {
    const { body } = dialog('Posts & budgets');
    if (!state || !state.ads_configured) { body.append(el('p', { class: 'dim', text: 'Ad budgets are not set up on this server yet.' })); return; }
    await unlock(body);
    const posts = Object.values(state.posts).filter((p) => p.status === 'published').reverse();
    const postsBox = el('div', { class: 'pb-camp' }, el('h4', { text: 'Posted from the library' }),
      posts.length ? posts.map((p) => {
        const slot = el('div');
        return el('div', {}, el('div', { class: 'pb-row' }, el('a', { href: p.permalink, target: '_blank', rel: 'noopener', text: p.title || p.item_key }),
          el('button', { class: 'pb-open', type: 'button', text: 'Boost', onclick: () => slot.replaceChildren(boostForm(p.ig_media_id, p.id, p.title || p.item_key)) })), slot);
      }) : el('p', { class: 'dim', text: 'Nothing posted from here yet.' }));
    const list = el('div');
    const reload = async () => {
      list.replaceChildren(el('p', { class: 'dim', text: 'Loading campaigns…' }));
      try {
        const { campaigns } = await call('campaigns');
        list.replaceChildren(el('h4', { text: 'Campaigns in the ad account' }),
          ...(campaigns.length ? campaigns.map((c) => campaignCard(c, reload)) : [el('p', { class: 'dim', text: 'No campaigns.' })]));
      } catch (e) { list.replaceChildren(el('p', { class: 'pb-msg err', text: e.message })); }
    };
    body.append(postsBox, list);
    reload();
  }

  // item: { kind: 'video'|'carousel', key, title, caption(): string, selection?(): { city, style, hook } }
  function button(item) {
    const node = el('button', { class: 'pb-btn', type: 'button', onclick: () => openPost(item) });
    const draw = () => {
      const post = state && state.posts[itemKey(item)];
      const done = post && post.status === 'published';
      node.className = 'pb-btn' + (done ? ' done' : '');
      node.textContent = done ? 'Posted ✓ · boost' : post && ['queued', 'uploading', 'processing'].includes(post.status) ? 'Posting…' : 'Post to Instagram';
      node.hidden = Boolean(state) && !state.configured;
    };
    const list = buttons.get(itemKey(item)) || [];
    list.push(draw); buttons.set(itemKey(item), list);
    draw();
    return node;
  }

  // ── The Post & Ads page ──
  const PHASES = [['scheduled', 'Scheduled', 'Switched on, waiting for the start time. Nothing is spent yet.'], ['running', 'Running', 'Delivering and spending now.'],
    ['paused', 'Paused', 'Switched off. Nothing is spent until you switch one on.'], ['finished', 'Finished', 'Past the end date.']];

  function createSection(wall, refresh) {
    const items = [];
    (wall.videos || []).filter((v) => v.url && v.exists !== false).forEach((v) => items.push({ kind: 'video', key: v.file, title: v.title || v.file,
      label: `${v.code || v.legacy_code || ''} · ${v.title || v.file}${v.hook ? ' · hook ' + v.hook : ''} · ${v.file.replace(/^WMV_|\.mp4$/g, '')}`, poster: v.poster, caption: () => v.caption || '' }));
    (wall.carousels || []).forEach((c) => items.push({ kind: 'carousel', key: c.id, title: c.title || c.id, label: `${c.code || c.number_label || ''} · carousel · ${c.title || c.id}`, carousel: c }));
    const pick = el('input', { type: 'search', list: 'pb-items', placeholder: 'Type a number or a name, e.g. 17.2', autocomplete: 'off' });
    const list = el('datalist', { id: 'pb-items' }, items.map((i) => el('option', { value: i.label })));
    const kindSel = el('select', {}, el('option', { value: '', text: 'Videos and carousels' }), el('option', { value: 'video', text: 'Videos only' }), el('option', { value: 'carousel', text: 'Carousels only' }));
    const form = el('div', { class: 'pb-in' });
    const prev = el('div');
    const show = () => {
      const item = items.find((i) => i.label === pick.value);
      form.replaceChildren(); prev.replaceChildren();
      if (!item) { form.append(el('p', { class: 'dim', text: pick.value ? 'Pick one from the list.' : 'Choose what to post. Its caption comes from the Library and can be edited here before it goes up.' })); return; }
      if (item.kind === 'video') {
        if (item.poster) prev.append(el('img', { class: 'pb-prev', src: item.poster, alt: '' }));
        postForm(item, form, refresh);
        return;
      }
      const c = item.carousel;
      const city = el('select', {}, Object.keys(c.cities || {}).map((k) => el('option', { value: k, text: k[0].toUpperCase() + k.slice(1) })));
      const style = el('select');
      const hook = el('select');
      const box = el('div', { class: 'pb-in' });
      const drawPost = () => {
        const d = c.cities[city.value] || {};
        const cover = ((d.slides || {})[style.value] || [])[0];
        prev.replaceChildren(cover ? el('img', { class: 'pb-prev', style: 'aspect-ratio:4/5', src: cover, alt: '' }) : '');
        box.replaceChildren();
        postForm({ kind: 'carousel', key: c.id, title: item.title, selection: () => ({ city: city.value, style: style.value, hook: hook.value }),
          caption: () => [c.caption || d.caption || '', (d.hashtags || []).map((t) => '#' + String(t).replace(/^#/, '')).join(' ')].filter(Boolean).join('\n\n') }, box, refresh);
      };
      const drawCity = () => {
        const d = c.cities[city.value] || {};
        style.replaceChildren(...(d.styles || []).map((s) => el('option', { value: s, text: s, selected: s === c.style ? '' : null })));
        hook.replaceChildren(...(d.hooks || []).map((h) => el('option', { value: h.id, text: `Cover ${String(h.id).toUpperCase()}: ${h.cover}` })));
        drawPost();
      };
      city.onchange = drawCity; style.onchange = drawPost; hook.onchange = drawPost;
      form.append(el('div', { class: 'pb-row' }, el('label', {}, 'City', city), el('label', {}, 'Style', style), el('label', {}, 'Cover', hook)), box);
      drawCity();
    };
    kindSel.onchange = () => { list.replaceChildren(...items.filter((i) => !kindSel.value || i.kind === kindSel.value).map((i) => el('option', { value: i.label }))); };
    pick.oninput = show; pick.onchange = show;
    show();
    return el('section', { class: 'pb-sec', id: 'create' }, el('h3', { text: 'Create a post' }),
      el('div', { class: 'pb-in' }, el('div', { class: 'pb-row' }, el('label', { style: 'flex:3 1 260px' }, 'What to post', pick, list), el('label', {}, 'Show', kindSel))),
      el('div', { class: 'pb-create' }, prev, form));
  }

  function postsSection(posts, refresh) {
    const rows = posts.map((p) => {
      const slot = el('div');
      const chips = [el('span', { class: 'pb-chip' + (p.status === 'published' ? ' on' : p.status === 'failed' ? ' warn' : ''), text: STATUS_TEXT[p.status] || p.status })];
      if (p.trial) chips.push(el('span', { class: 'pb-chip sched', text: TRIAL_TEXT[p.trial] || 'trial' }));
      if (p.kind === 'carousel') chips.push(el('span', { class: 'pb-chip', text: 'carousel' }));
      const made = new Date(p.created_at * 1000).toLocaleString('en-IN', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
      return el('div', { class: 'pb-post' },
        el('div', { class: 'pb-row' }, el('span', { class: 't', text: p.title || p.item_key }), chips),
        el('div', { class: 'pb-stats', text: `${made} · ${p.item_key}${p.boosts.length ? ' · ' + p.boosts.length + ' boost(s)' : ''}` }),
        p.status === 'failed' ? el('div', { class: 'pb-msg err', text: p.error }) : null,
        p.status === 'published' ? el('div', { class: 'pb-row' },
          p.permalink ? el('a', { class: 'pb-link', href: p.permalink, target: '_blank', rel: 'noopener', text: 'Open on Instagram' }) : null,
          el('button', { class: 'pb-open', style: 'margin-left:0', type: 'button', text: 'Boost', onclick: () => slot.replaceChildren(boostForm(p.ig_media_id, p.id, p.title || p.item_key, refresh)) })) : null,
        slot);
    });
    return el('section', { class: 'pb-sec', id: 'posts' }, el('h3', { text: 'Posts' }),
      el('p', { class: 'dim', text: 'Everything posted to @wheres.my.vibe from this site, newest first. Posts made in the Instagram app are not listed.' }),
      rows.length ? el('div', { class: 'pb-in' }, rows) : el('p', { class: 'dim', text: 'Nothing posted from here yet.' }));
  }

  function boostsSection(campaigns, refresh) {
    const sec = el('section', { class: 'pb-sec', id: 'boosts' }, el('h3', { text: 'Boosts' }));
    if (!campaigns.length) sec.append(el('p', { class: 'dim', text: 'No campaigns in the ad account.' }));
    PHASES.forEach(([key, title, note]) => {
      const mine = campaigns.filter((c) => c.phase === key);
      if (!mine.length) return;
      sec.append(el('div', { class: 'pb-in' }, el('h4', { text: `${title} (${mine.length})` }), el('p', { class: 'dim', text: note }),
        el('div', { class: 'pb-grid' }, mine.map((c) => campaignCard(c, refresh)))));
    });
    return sec;
  }

  function summary(posts, campaigns) {
    const month = new Date().toISOString().slice(0, 7);
    const week = Date.now() / 1000 - 7 * 86400;
    const count = (phase) => campaigns.filter((c) => c.phase === phase).length;
    const cell = (value, label) => el('div', {}, el('b', { text: value }), el('span', { text: label }));
    return el('div', { class: 'pb-sum' },
      cell(rupees(campaigns.reduce((t, c) => t + c.spend_inr, 0).toFixed(0)), 'Spent, all listed boosts'),
      cell(rupees(campaigns.filter((c) => (c.created_time || '').startsWith(month)).reduce((t, c) => t + c.spend_inr, 0).toFixed(0)), 'Spent, boosts made this month'),
      cell(count('running'), 'Running now'), cell(count('scheduled'), 'Scheduled'),
      cell(posts.filter((p) => p.status === 'published' && p.created_at > week).length, 'Posts in 7 days'));
  }

  async function mountPage(root) {
    root.className = 'pb-page';
    root.replaceChildren(el('p', { class: 'dim', text: 'Loading…' }));
    await loadState();
    if (!state || !state.configured) { root.replaceChildren(el('p', { class: 'dim', text: 'Posting is not set up on this server yet.' })); return; }
    if (!state.unlocked) {
      const gate = el('section', { class: 'pb-sec' }, el('h3', { text: 'Unlock posting and budgets' }));
      root.replaceChildren(gate);
      await unlock(gate);
    }
    const top = el('div'); const posts = el('div'); const boosts = el('div');
    let wall = { videos: [], carousels: [] };
    try { const res = await fetch('api/library/wall', { credentials: 'same-origin' }); if (res.ok) wall = await res.json(); } catch (e) { /* the create list stays empty */ }
    const refresh = async () => {
      try {
        const [p, c] = await Promise.all([call('posts'), state.ads_configured ? call('campaigns') : Promise.resolve({ campaigns: [] })]);
        top.replaceChildren(summary(p.posts, c.campaigns));
        posts.replaceChildren(postsSection(p.posts, refresh));
        boosts.replaceChildren(boostsSection(c.campaigns, refresh));
      } catch (e) { boosts.replaceChildren(el('p', { class: 'pb-msg err', text: e.message })); }
    };
    root.replaceChildren(top, createSection(wall, refresh), boosts, posts);
    await refresh();
  }

  document.head.append(el('style', { text: css }));
  document.addEventListener('DOMContentLoaded', () => {
    if (document.querySelector('[data-pb-page]')) return; // the Post & Ads page mounts itself
    const header = document.querySelector('[data-pb-header]') || document.querySelector('header');
    if (header) header.append(el('a', { class: 'pb-open', href: 'publish', style: 'text-decoration:none', text: 'Post & Ads' }));
    loadState();
  });
  window.wmvPublish = { button, openBudgets, mountPage };
})();
