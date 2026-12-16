const editor = $('lines');
const xyz = values => values ? values.map(v => v.toFixed(2)).join(', ') + ' mm' : '—';
let received = 0;
let sending = false;
let recent = [];
let historyKey = '';
let previewKey = '';
let previewTimer;
let previewRequest;
let preview;
let queueEnabled = false;

const windowSize = q => Math.floor(q.maxSeconds / q.minSeconds);

function draft() {
  return editor.value.split('\n').map(line => line.trim()).filter(Boolean);
}

function showPreview(queued) {
  if (!preview) return;
  const {seconds,endpoint,times,length,idle} = preview;
  let available = lastStatus.queue.maxSeconds - queued;
  let fits = 0;
  for (const time of times) {
    if (time > available + 1e-8) break;
    available -= time;
    fits++;
  }
  $('submit-batch').disabled = !queueEnabled || !fits;
  const text = [
    length + (length === 1 ? ' line' : ' lines') + ' · ' + seconds.toFixed(1) + ' s (est.)',
    'Draft end · ' + xyz(endpoint),
    idle ? 'From trial start' : '',
    fits < length ? fits + ' of ' + length + ' lines fit' : ''
  ].filter(Boolean).join('\n');
  if ($('batch-info').textContent !== text) $('batch-info').textContent = text;
}

function updatePreview(s, lines, bad) {
  const tail = s?.queue.pending.at(-1);
  const key = s && lines.length && bad < 0 && !s.queue.inspecting && s.trial !== 'stopping' ?
    JSON.stringify([editor.value,s.trial_token,s.trial,s.filament_id,tail?.id,tail?.lines.length,
                    s.queue.endpoint,tail ? null : s.retracted_mm]) : '';
  if (key && key === previewKey) return;
  previewKey = key;
  clearTimeout(previewTimer);
  previewRequest?.abort();
  preview = null;
  const info = $('batch-info');
  info.classList.toggle('invalid',bad >= 0);
  info.textContent = bad >= 0 ? 'Check movement ' + (bad+1) :
    lines.length ? lines.length + (lines.length === 1 ? ' line' : ' lines') : '';
  if (!key) return;
  const request = previewRequest = new AbortController();
  previewTimer = setTimeout(async () => {
    try {
      const response = await fetch('/action/preview', {
        method:'POST', body:JSON.stringify({lines}), signal:request.signal
      });
      const result = await response.json();
      if (request.signal.aborted) return;
      if (!result.ok) {
        info.classList.add('invalid');
        info.textContent = result.error;
        return;
      }
      preview = {...result, length:lines.length, idle:s.trial === 'idle'};
      updateBudget(true);
    } catch {
      if (!request.signal.aborted) info.textContent = 'Draft estimate unavailable';
    }
  }, 120);
}

function loadLines(lines) {
  editor.value = lines.join('\n');
  editor.focus({preventScroll: true});
  editor.setSelectionRange(0, 0);
  editor.scrollTop = 0;
  updateQueue();
}

function updateBudget(force = false) {
  const q = lastStatus?.queue;
  if (!q || (!force && !q.current)) return;
  const elapsed = Math.min(q.remaining, (performance.now() - received) / 1000);
  const seconds = Math.max(0, q.seconds - elapsed);
  showPreview(seconds);
  $('count').textContent = seconds ? seconds.toFixed(1) + ' / ' + q.maxSeconds + ' s queued (est.)' : '';
}

function history(q) {
  const batches = [...q.pending].reverse().concat(q.history);
  const key = JSON.stringify(batches.map(b => [b.id,b.index,b.lines.length,b.state]));
  if (key === historyKey) return;
  historyKey = key;
  recent = batches.filter(b => b.kind === 'Batch');
  $('recent').replaceChildren(new Option('History…', ''), ...recent.map(b =>
    new Option('#' + b.id + ' · ' + b.lines.length + ' lines · ' + b.state, b.id)));
  $('history').replaceChildren(...batches.map(b => {
    const row = document.createElement('div');
    const title = document.createElement('strong');
    title.textContent = b.kind + ' #' + b.id + ' · ' + b.state;
    row.append(title);
    b.lines.forEach((line, i) => {
      const item = document.createElement('div');
      const state = i < b.index ? 'sent' : q.pending.includes(b) ? 'queued' : 'unsent';
      item.textContent = (i+1) + ' · ' + line + ' · ' + state;
      row.append(item);
    });
    return row;
  }));
}

function updateQueue() {
  const s = lastStatus;
  const q = s?.queue;
  const connected = s?.connected && s.trial_token && !s.busy && !s.trial_error && !sending;
  const active = connected && !s.recovering;
  const lines = draft();
  const limit = q ? windowSize(q) : lines.length;
  const bad = lines.slice(0,limit).findIndex(line => {
    const [name,...args] = line.toLowerCase().split(/\s+/);
    const feed = name === 'extrude';
    return !['move','draw','extrude'].includes(name) || args.length !== (feed ? 1 : 3) ||
      args.some(v => !/^[+-]?(?:\d+\.?\d*|\.\d+)$/.test(v) || Math.abs(Number(v)) > (feed ? 20 : 180));
  });
  updatePreview(s, lines, bad);
  if (q) history(q);
  const available = active && !q.inspecting && q.seconds <= q.maxSeconds - q.minSeconds;
  const tail = q?.pending.at(-1);
  queueEnabled = available && lines.length > 0 && bad < 0;
  $('submit-batch').disabled = !queueEnabled;

  const latest = recent[0];
  $('repeat').disabled = !available || !latest || latest.id <= q.previousTrial ||
    ['Cancelled','Unconfirmed'].includes(latest.state);
  $('repeat').title = recent.length ? 'Repeat batch #' + recent[0].id + ' once' : 'No previous batch';
  $('load').disabled = $('recent').disabled = sending || !!lines.length || !recent.length;
  $('edit').disabled = !active || lines.length || !tail || tail.kind !== 'Batch' || tail.index === tail.lines.length;
  $('inspect').disabled = !active || q.pending.length || q.current || q.paused || s.trial !== 'ready';
  $('inspect').textContent = q?.inspecting ? 'Return' : 'Inspect';
  $('pause').disabled = !connected || (s.recovering && !s.can_resume);
  $('pause').textContent = q?.paused ? 'Resume' : 'Pause';
  $('clear').disabled = !active || !q.pending.some(b => b.index < b.lines.length);
  if (!q) {
    $('marker').textContent = 'Controller offline';
    return;
  }
  const c = q.current;
  const message = c ? '#' + c.id + ' · ' + c.number + '/' + c.total + ' · ' +
    (c.acknowledged ? 'Acknowledged' : 'Dispatched') + ' · moving (est.)\n' + c.line :
    q.pending.length ? 'Waiting · ' + s.trial : q.history.length ?
      '#' + q.history[0].id + ' · ' + q.history[0].state : '';
  $('marker').textContent = [q.paused && 'Paused', q.error || message].filter(Boolean).join(' · ');
  updateBudget(true);
}

async function act(name, args = {}) {
  if (sending && name !== 'end_trial') return;
  const edits = name === 'edit' || (name === 'batch' && args.partial);
  if (edits) editor.readOnly = true;
  sending = true;
  $('err').textContent = '';
  updateQueue();
  try {
    const response = await fetch('/action/' + name, {
      method:'POST', body:JSON.stringify({...args, trial_token:lastStatus?.trial_token}),
      signal:AbortSignal.timeout(5000)
    });
    const result = await response.json();
    if (!result.ok) throw new Error(result.error);
    renderStatus(result.snapshot);
    if (name === 'edit') loadLines(result.lines);
    if (name === 'batch' && args.partial) {
      const rest = draft().slice(result.accepted);
      loadLines(rest);
      if (rest.length) $('err').textContent = result.accepted + ' queued · ' + rest.length + ' still in editor';
    }
  } catch (error) {
    $('err').textContent = error.message + ' · check history before retrying';
  } finally {
    sending = false;
    if (edits) editor.readOnly = false;
    updateQueue();
  }
}

editor.oninput = () => {
  $('err').textContent = '';
  if (editor.selectionEnd === editor.value.length) editor.scrollTop = editor.scrollHeight;
  updateQueue();
};
editor.onkeydown = e => {
  if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) {
    e.preventDefault();
    if (!e.repeat) $('submit-batch').click();
  }
};
$('submit-batch').onclick = () => act('batch', {lines:draft().slice(0, windowSize(lastStatus.queue)),partial:true});
$('repeat').onclick = () => act('batch', {lines:recent[0].lines});
$('load').onclick = () => loadLines(recent[0].lines);
$('recent').onchange = e => {
  const batch = recent.find(b => b.id === Number(e.target.value));
  if (batch) loadLines(batch.lines);
  e.target.value = '';
};
$('pause').onclick = () => act('pause', {paused:!lastStatus.queue.paused});
$('clear').onclick = () => act('clear');
$('edit').onclick = () => act('edit', {id:lastStatus.queue.pending.at(-1).id});
$('inspect').onclick = () => act(lastStatus.queue.inspecting ? 'return' : 'inspect');
setInterval(updateBudget, 150);
