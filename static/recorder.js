const $ = id => document.getElementById(id);
const phone = $('phone') || document.createElement('video');
const retry = $('retry') || document.createElement('button');
const media = navigator.mediaDevices;
const cameraSize = {width: {ideal: 1920}, height: {ideal: 1080}};
let connecting = false;
const stop = stream => stream?.getTracks().forEach(track => track.stop());

async function connectCamera(cycle = false) {
  if (connecting) return;
  connecting = true;
  retry.disabled = true;
  retry.textContent = 'connecting camera…';
  let probe;
  try {
    if (!media?.getUserMedia) throw new Error('camera unavailable in this browser');
    const cameras = async () => (await media.enumerateDevices()).filter(d => d.kind === 'videoinput');
    let list = await cameras();
    if (!list.some(d => d.label)) {
      probe = await media.getUserMedia({video: cameraSize});
      list = await cameras();
    }
    const cams = list.filter(d => !/facetime|built-in|macbook|desk view/i.test(d.label));
    const current = phone.srcObject?.getVideoTracks()[0]?.getSettings().deviceId;
    const name = (phone.dataset.cameraName || __CAMERA_NAME__).trim().toLowerCase();
    const preferred = (name && cams.find(d => d.label.toLowerCase() === name))
      || cams.find(d => d.deviceId === localStorage.cam)
      || cams.find(d => /iphone/i.test(d.label)) || cams[0];
    if (!preferred) throw new Error('iPhone camera not detected');
    const next = cycle ? cams[(cams.findIndex(d => d.deviceId === current) + 1) % cams.length] : preferred;
    if (current !== next.deviceId || !phone.srcObject?.active) {
      stop(phone.srcObject);
      if (probe?.getVideoTracks()[0]?.getSettings().deviceId === next.deviceId) {
        phone.srcObject = probe;
        probe = null;
      } else {
        stop(probe);
        phone.srcObject = await media.getUserMedia({video: {...cameraSize, deviceId: {exact: next.deviceId}}});
      }
      phone.srcObject.getVideoTracks()[0].onended = () => {
        retry.textContent = 'camera disconnected · retry';
        retry.hidden = false;
      };
    }
    if ($('phone')) {
      await phone.play();
      phone.title = `${phone.videoWidth} × ${phone.videoHeight}`;
    }
    if (cycle) localStorage.cam = next.deviceId;
    retry.hidden = true;
  } catch (err) {
    stop(phone.srcObject);
    phone.srcObject = null;
    const message = {NotAllowedError: 'allow camera access', NotReadableError: 'camera busy', NotFoundError: 'camera not found'};
    retry.textContent = (message[err.name] || err.message) + ' · retry';
    retry.hidden = false;
  } finally {
    stop(probe);
    retry.disabled = false;
    connecting = false;
  }
}

const label = $('record-status');
const button = $('record');

function setRecording(active, pending = false) {
  button.disabled = pending;
  if ($('switch-camera')) $('switch-camera').disabled = active || pending;
  button.title = active ? 'Stop recording' : 'Start recording both cameras';
  button.setAttribute('aria-label', button.title);
  button.setAttribute('aria-pressed', String(active));
}
const visible = Boolean($('phone'));

let recorder = null;
let shared = null;
let ownId = null;
let starting = false;

function syncRecording(state) {
  const previous = shared;
  shared = state;
  if (starting) return;
  if (recorder) {
    if (state?.id === ownId && state.stopping && recorder.state === 'recording') {
      setRecording(true, true);
      recorder.stop();
    }
    return;
  }
  if (shared) {
    label.textContent = shared.stopping ? 'Stopping recording…' : 'Recording in another tab';
    setRecording(true, shared.stopping);
  } else if (previous) {
    if (!label.querySelector('a')) label.textContent = '';
    setRecording(false);
  }
}

window.addEventListener('recording-state', e => syncRecording(e.detail));
if (lastStatus) syncRecording(lastStatus.recording);

if (visible) {
  retry.onclick = () => connectCamera();
  $('switch-camera').onclick = () => {
    if (!phone.closest(".expanded") && !button.disabled && !recorder) connectCamera(true);
  };
  media?.addEventListener('devicechange', () => {
    if (retry.hidden && !connecting && !button.disabled && !recorder) connectCamera();
  });
  connectCamera();
}

async function request(action, body, token = '') {
  const response = await fetch('/record/' + action, {
    method: 'POST', headers: {'X-Session': token}, body, signal: AbortSignal.timeout(20000)
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error);
  return result;
}

function release() {
  starting = false;
  ownId = null;
  if (!visible) {
    stop(phone.srcObject);
    phone.srcObject = null;
  }
  recorder = null;
  setRecording(false);
}

async function startRecording() {
  starting = true;
  setRecording(false, true);
  label.textContent = 'Connecting cameras…';
  let token;
  try {
    if (connecting) throw new Error('Camera still connecting');
    if (!phone.srcObject?.active) await connectCamera();
    if (!phone.srcObject?.active) throw new Error(retry.textContent);
    const mimeType = ['video/mp4;codecs=avc1.42E028', 'video/webm;codecs=vp8', 'video/mp4'].find(type => MediaRecorder.isTypeSupported(type));
    if (!mimeType) throw new Error('Video recording unavailable');
    const video = new MediaRecorder(phone.srcObject, {mimeType});
    const session = await request('start', mimeType.includes('mp4') ? 'mp4' : 'webm');
    token = session.token;
    ownId = session.id;
    const watching = new AbortController();
    let uploads = Promise.resolve();
    let failure;
    const fail = error => {
      failure = error;
      if (video.state !== 'inactive') video.stop();
    };
    video.onerror = event => fail(event.error);
    video.stream.getVideoTracks()[0].addEventListener('ended', () => {
      fail(new Error('Camera disconnected'));
    }, {once: true, signal: watching.signal});
    video.ondataavailable = event => {
      if (!event.data.size) return;
      uploads = uploads.then(() => failure || request('chunk', event.data, token)).catch(fail);
    };
    video.onstop = async () => {
      watching.abort();
      setRecording(true, true);
      label.textContent = 'Saving to Downloads…';
      try {
        await uploads;
        const result = await request('stop', '', token);
        if (failure) throw failure;
        label.textContent = 'Saved ✓ Downloads';
        for (const file of result.files) {
          const link = document.createElement('a');
          link.href = file.url;
          link.title = file.name;
          link.target = '_blank';
          link.textContent = file.camera;
          label.append(link);
        }
      } catch (err) {
        label.textContent = err.message;
      } finally {
        release();
      }
    };
    video.start(1000);
    recorder = video;
    starting = false;
    const started = performance.now();
    label.textContent = 'Recording';
    const timer = setInterval(() => {
      const seconds = Math.floor((performance.now() - started) / 1000);
      label.textContent = 'Recording · ' + Math.floor(seconds / 60) + ':' + String(seconds % 60).padStart(2, '0');
    }, 1000);
    video.addEventListener('stop', () => clearInterval(timer), {once:true});
    setRecording(true);
    syncRecording(shared);
  } catch (err) {
    if (token) await request('stop', '', token).catch(() => {});
    label.textContent = err.message;
    release();
  }
}

button.onclick = async () => {
  if (!recorder && shared) {
    setRecording(true, true);
    try {
      await request('request-stop', shared.id);
    } catch (err) {
      setRecording(Boolean(shared));
      label.textContent = err.message;
    }
  } else if (!recorder) startRecording();
  else if (recorder.state === 'recording') {
    setRecording(true, true);
    recorder.stop();
  }
};
window.addEventListener('beforeunload', event => {
  if (recorder || starting) {
    event.preventDefault();
    event.returnValue = true;
  }
});
