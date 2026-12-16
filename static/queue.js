const capacity = 16;
const waiting = [];
let sending = null;
let pacing = null;
let ending = false;

function entry(name, args) {
  const row = document.createElement('div');
  const values = Object.entries(args).map(([k, v]) => k.slice(1) + ' ' + v);
  row.textContent = name.replace('_', ' ') + (values.length ? '  ' + values.join('  ') + ' mm' : '');
  return row;
}

function log(row, state) {
  const list = $('history');
  row.textContent += ' · ' + state;
  list.prepend(row);
  if (list.childElementCount > 150) list.lastElementChild.remove();
  list.scrollTop = 0;
}

function resetQueue() {
  clearTimeout(pacing);
  pacing = null;
  clearQueue();
}

function clearQueue() {
  for (const item of waiting.splice(0)) log(item.row, 'cancelled');
  updateQueue();
}

function active(s) {
  return s?.connected && s.trial_token && !s.busy && !s.trial_error &&
    !ending && ['heating', 'reheating', 'ready'].includes(s.trial);
}

function updateQueue() {
  updateBatch();
  const full = waiting.length >= capacity;
  const enabled = active(lastStatus) && !full;
  document.querySelectorAll('.g').forEach(b => b.disabled = !enabled);
  $('clear').disabled = !waiting.length;
  $('count').textContent = waiting.length + ' / ' + capacity + ' queued';
  $('marker').textContent = sending ? 'sending' : pacing ? 'in motion (est.)' :
    waiting.length ? 'waiting for printer' : 'now';
}

async function request(name, args) {
  const response = await fetch('/action/' + name, {
    method: 'POST', body: JSON.stringify(args), signal: AbortSignal.timeout(5000)
  });
  const result = await response.json();
  if (!result.ok) throw new Error(result.error);
  return result.seconds;
}

async function drain() {
  if (sending || pacing || !waiting.length || !active(lastStatus) || lastStatus.trial !== 'ready') return;
  const item = waiting.shift();
  sending = item;
  $('waiting').scrollTop = 0;
  updateQueue();
  try {
    const seconds = await request(item.name, {...item.args, trial_token: item.token});
    log(item.row, 'sent');
    if (!active(lastStatus) || item.token !== lastStatus.trial_token) return;
    pacing = setTimeout(() => {
      pacing = null;
      updateQueue();
      drain();
    }, Math.max(100, seconds * 1000));
  } catch (error) {
    log(item.row, 'unconfirmed');
    $('err').textContent = error.message + ' · check the printer before continuing';
    clearQueue();
  } finally {
    sending = null;
    updateQueue();
  }
}

function enqueue(name, args) {
  if (!active(lastStatus) || waiting.length >= capacity) return;
  if (!Object.values(args).every(Number.isFinite)) {
    $('err').textContent = 'Enter a number for each distance.';
    return;
  }
  $('err').textContent = '';
  const row = entry(name, args);
  waiting.push({name, args, row, token: lastStatus.trial_token});
  $('waiting').append(row);
  updateQueue();
  drain();
}

async function act(name, args = {}) {
  $('err').textContent = '';
  if (name === 'end_trial') {
    ending = true;
    resetQueue();
  }
  const row = entry(name, {});
  try {
    await request(name, args);
    log(row, 'sent');
  } catch (error) {
    log(row, 'unconfirmed');
    $('err').textContent = error.message;
  } finally {
    if (name === 'end_trial') ending = false;
    updateQueue();
  }
}

$('clear').onclick = clearQueue;
window.addEventListener('pagehide', clearQueue);

function showBatch(open) {
  $('single').hidden = open;
  $('batch').hidden = !open;
  $('single-mode').setAttribute('aria-pressed', String(!open));
  $('batch-mode').setAttribute('aria-pressed', String(open));
  if (open) $('lines').focus();
}

function parseBatch(text) {
  const actions = [];
  for (const [index, line] of text.split('\n').entries()) {
    if (!line.trim()) continue;
    const [name, ...fields] = line.trim().toLowerCase().split(/\s+/);
    const prefix = 'Line ' + (index + 1) + ' · ';
    if (!['move', 'draw', 'extrude'].includes(name)) {
      throw new Error(prefix + 'Use move, draw or extrude.');
    }
    const feed = name === 'extrude';
    if (fields.length !== (feed ? 1 : 3)) {
      throw new Error(prefix + (feed ? 'Enter E.' : 'Enter X, Y and Z.'));
    }
    const limit = feed ? 20 : 180;
    if (fields.some(v => !/^[+-]?(?:\d+\.?\d*|\.\d+)$/.test(v) || Math.abs(Number(v)) > limit)) {
      throw new Error(prefix + 'Enter distances within ±' + limit + ' mm.');
    }
    const [dx, dy, dz] = fields.map(Number);
    actions.push({name, args: feed ? {de: dx} : {dx, dy, dz}});
    if (actions.length > capacity) throw new Error('Maximum ' + capacity + ' movements.');
  }
  return actions;
}

function updateBatch() {
  const info = $('batch-info');
  const draft = $('lines').value;
  $('edit').disabled = !waiting.length || !!draft.trim();
  $('edit').title = draft.trim() ? 'Submit or empty the batch editor first' : 'Return unsent movements to the editor';
  $('submit-batch').disabled = true;
  try {
    const actions = parseBatch(draft);
    const available = capacity - waiting.length;
    if (actions.length > available) throw new Error('Only ' + available + ' queue slots free.');
    info.classList.remove('invalid');
    info.textContent = actions.length + ' / ' + capacity + ' lines';
    $('submit-batch').disabled = !actions.length || !active(lastStatus);
    return actions;
  } catch (error) {
    info.classList.add('invalid');
    info.textContent = error.message;
    return [];
  }
}

$('single-mode').onclick = () => showBatch(false);
$('batch-mode').onclick = () => showBatch(true);
$('lines').oninput = updateBatch;
$('submit-batch').onclick = () => {
  const actions = updateBatch();
  if (!active(lastStatus) || !actions.length) return;
  $('lines').value = '';
  for (const {name, args} of actions) enqueue(name, args);
};
$('edit').onclick = () => {
  if (!waiting.length || $('lines').value.trim()) return;
  $('lines').value = waiting.splice(0).map(({name, args, row}) => {
    row.remove();
    return [name, ...Object.values(args)].join(' ');
  }).join('\n');
  updateQueue();
  showBatch(true);
};
