const capacity = 8;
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
  const follow = list.scrollHeight - list.clientHeight - list.scrollTop < 4;
  row.textContent += ' · ' + state;
  list.append(row);
  if (list.childElementCount > 150) list.firstElementChild.remove();
  if (follow) list.scrollTop = list.scrollHeight;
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
