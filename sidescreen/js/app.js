/* F90M SideScreen phone app. Strict ES5 for KaiOS 2.5 / Gecko 48.
 *
 * Live keys:
 *   D-pad / 2,4,6,8  move mouse (hold to accelerate)
 *   Enter / 5        left click
 *   SoftRight        right click
 *   1 / 3            scroll up / down
 *   7                fit <-> crop        9  mirror <-> extend
 *   #                rotate portrait/landscape
 *   0                type text on PC     *  HUD on/off
 *   SoftLeft         back to connect screen
 *   VolumeUp         maximise focused window (on its monitor)
 *   VolumeDown/Call  send focused window to the phone monitor
 */
(function () {
  'use strict';

  var MODES = [
    { id: 'extend', label: 'EXTEND', desc: '2nd monitor desktop' },
    { id: 'mirror', label: 'MIRROR', desc: 'show PC screen here' }
  ];
  var QUALITIES = [
    { id: 'low', label: 'LOW', desc: 'fastest, soft' },
    { id: 'med', label: 'MED', desc: 'balanced' },
    { id: 'high', label: 'HIGH', desc: 'sharp, slower' }
  ];

  var state = {
    screen: 'connect', // connect | live
    server: '', pin: '',
    modeIdx: 0, qualityIdx: 1,
    orientation: 'landscape', fit: 'fit', hud: true,
    seq: 0, pumping: false, failures: 0,
    frames: 0, fpsTs: 0,
    focusIdx: 0,
    moveTimer: null, moveDir: null, moveStep: 6,
    typing: false, wakeLock: null
  };

  var els = {};
  function id(n) { return document.getElementById(n); }

  function store(k, v) {
    try { window.localStorage.setItem('sidescreen.' + k, v); } catch (e) {}
  }
  function load(k) {
    try { return window.localStorage.getItem('sidescreen.' + k) || ''; }
    catch (e) { return ''; }
  }

  function setStatus(msg, isErr) {
    els.status.textContent = msg;
    els.status.className = 'status' + (isErr ? ' err' : '');
  }

  /* ---------- HTTP helpers ---------- */
  function api(path, body, cb) {
    var xhr = new XMLHttpRequest();
    xhr.open(body ? 'POST' : 'GET', state.server + path, true);
    xhr.setRequestHeader('X-Pin', state.pin);
    if (body) { xhr.setRequestHeader('Content-Type', 'application/json'); }
    xhr.timeout = 6000;
    xhr.onload = function () {
      var data = null;
      try { data = JSON.parse(xhr.responseText); } catch (e) {}
      cb(xhr.status, data);
    };
    xhr.onerror = function () { cb(0, null); };
    xhr.ontimeout = function () { cb(0, null); };
    xhr.send(body ? JSON.stringify(body) : null);
  }

  /* ---------- connect screen ---------- */
  function focusables() {
    return [els.url, els.pin, els.modeField, els.qualityField, els.connectBtn];
  }
  function applyFocus() {
    var list = focusables();
    var i;
    for (i = 0; i < list.length; i++) {
      if (i === state.focusIdx) {
        list[i].className += (list[i].className.indexOf('focused') < 0 ? ' focused' : '');
        if (list[i].focus) { list[i].focus(); }
      } else {
        list[i].className = list[i].className.replace(/\s*focused/g, '');
      }
    }
  }
  function renderChoices() {
    els.modeValue.textContent = MODES[state.modeIdx].label;
    els.modeDesc.textContent = MODES[state.modeIdx].desc;
    els.qualityValue.textContent = QUALITIES[state.qualityIdx].label;
    els.qualityDesc.textContent = QUALITIES[state.qualityIdx].desc;
  }
  function normalizeServer(raw) {
    var s = (raw || '').replace(/^\s+|\s+$/g, '').replace(/\/+$/, '');
    if (s && s.indexOf('http') !== 0) { s = 'http://' + s; }
    if (s && !/:\d+$/.test(s.replace(/^https?:\/\//, ''))) { s += ':8090'; }
    return s;
  }

  function connect() {
    state.server = normalizeServer(els.url.value);
    state.pin = els.pin.value.replace(/\s/g, '');
    if (!state.server) {
      setStatus('Enter the server address shown on your PC.', true);
      state.focusIdx = 0; applyFocus();
      return;
    }
    els.url.value = state.server;
    store('server', state.server);
    store('pin', state.pin);
    store('mode', MODES[state.modeIdx].id);
    store('quality', QUALITIES[state.qualityIdx].id);
    setStatus('Connecting to ' + state.server + ' ...');
    api('/status', null, function (code, data) {
      if (code === 401) {
        setStatus('Wrong PIN. Check the PIN printed on the PC.', true);
        state.focusIdx = 1; applyFocus();
        return;
      }
      if (code !== 200 || !data) {
        setStatus('Cannot reach the PC. Same Wi-Fi? Companion running? ' +
                  'Address right?', true);
        return;
      }
      var mode = MODES[state.modeIdx].id;
      api('/mode', { mode: mode }, function (code2, data2) {
        if (code2 !== 200) {
          setStatus('Mode failed: ' + ((data2 && data2.error) ||
                    (data2 && data2.virtual && data2.virtual.note) ||
                    'see PC terminal'), true);
          return;
        }
        api('/view', {
          orientation: state.orientation, fit: state.fit,
          quality: QUALITIES[state.qualityIdx].id
        }, function (code3, data3) { goLive(mode, data3 || data2); });
      });
    });
  }

  /* ---------- live screen ---------- */
  function keepAwake(on) {
    try {
      if (on && navigator.requestWakeLock && !state.wakeLock) {
        state.wakeLock = navigator.requestWakeLock('screen');
      } else if (!on && state.wakeLock) {
        state.wakeLock.unlock();
        state.wakeLock = null;
      }
    } catch (e) { state.wakeLock = null; }
  }

  function goLive(mode, status) {
    state.screen = 'live';
    state.seq = 0;
    state.failures = 0;
    state.frames = 0;
    state.fpsTs = Date.now();
    els.connect.className = 'hidden';
    els.live.className = state.orientation;
    els.hudMode.textContent = mode.toUpperCase();
    els.hudState.textContent = hintFor(status);
    els.liveMsg.className = 'hidden';
    keepAwake(true);
    pump();
  }

  function hintFor(status) {
    if (status && status.virtual && status.virtual.kind === 'xvfb') {
      return 'xvfb: launch from dashboard';
    }
    if (status && status.virtual && status.virtual.kind === 'xrandr') {
      return 'drag windows right';
    }
    return 'live';
  }

  function leaveLive(msg) {
    state.screen = 'connect';
    state.pumping = false;
    stopMove();
    keepAwake(false);
    els.live.className = 'hidden';
    els.connect.className = '';
    if (msg) { setStatus(msg, true); }
    applyFocus();
  }

  function pump() {
    if (state.screen !== 'live') { return; }
    state.pumping = true;
    var xhr = new XMLHttpRequest();
    xhr.open('GET', state.server + '/frame.jpg?after=' + state.seq, true);
    xhr.setRequestHeader('X-Pin', state.pin);
    xhr.responseType = 'blob';
    xhr.timeout = 8000;
    xhr.onload = function () {
      if (state.screen !== 'live') { return; }
      if (xhr.status === 200 && xhr.response) {
        state.failures = 0;
        var seq = parseInt(xhr.getResponseHeader('X-Frame-Seq') || '0', 10);
        if (seq) { state.seq = seq; }
        var url = URL.createObjectURL(xhr.response);
        var old = els.screen.src;
        els.screen.src = url;
        if (old && old.indexOf('blob:') === 0) {
          setTimeout(function () { URL.revokeObjectURL(old); }, 400);
        }
        els.liveMsg.className = 'hidden';
        state.frames++;
        var now = Date.now();
        if (now - state.fpsTs >= 1000) {
          els.hudFps.textContent = state.frames + ' fps';
          state.frames = 0;
          state.fpsTs = now;
        }
        pump();
      } else if (xhr.status === 401) {
        leaveLive('PIN rejected by the PC. Re-enter it.');
      } else {
        retry();
      }
    };
    xhr.onerror = function () { if (state.screen === 'live') { retry(); } };
    xhr.ontimeout = function () { if (state.screen === 'live') { retry(); } };
    xhr.send();
  }

  function retry() {
    state.failures++;
    els.hudState.textContent = 'reconnecting';
    if (state.failures === 3) {
      els.liveMsg.textContent =
        'Lost the PC. Check Wi-Fi and that the companion is still running.';
      els.liveMsg.className = '';
    }
    if (state.failures > 25) {
      leaveLive('Connection lost. Is the companion still running on the PC?');
      return;
    }
    setTimeout(pump, 600);
  }

  /* ---------- input to PC ---------- */
  function sendInput(evt) {
    api('/input', evt, function (code, data) {
      if (code === 409 && data && data.msg) {
        els.hudState.textContent = data.msg;
      }
    });
  }
  function startMove(dx, dy) {
    stopMove();
    state.moveDir = [dx, dy];
    state.moveStep = 6;
    var tick = function () {
      sendInput({ type: 'move',
                  dx: state.moveDir[0] * state.moveStep,
                  dy: state.moveDir[1] * state.moveStep });
      state.moveStep = Math.min(42, state.moveStep + 4);
      state.moveTimer = setTimeout(tick, 110);
    };
    tick();
  }
  function stopMove() {
    if (state.moveTimer) { clearTimeout(state.moveTimer); }
    state.moveTimer = null;
    state.moveDir = null;
  }

  function windowAction(action) {
    api('/window', { action: action }, function (code, data) {
      els.hudState.textContent = code === 200 ? action
        : ((data && data.msg) || 'window action failed');
    });
  }
  function toggleMode() {
    state.modeIdx = (state.modeIdx + 1) % MODES.length;
    var mode = MODES[state.modeIdx].id;
    els.hudMode.textContent = mode.toUpperCase();
    els.hudState.textContent = 'switching';
    renderChoices();
    store('mode', mode);
    api('/mode', { mode: mode }, function (code, data) {
      els.hudState.textContent = code === 200 ? hintFor(data)
        : ((data && data.error) || 'mode failed');
    });
  }
  function toggleFit() {
    state.fit = state.fit === 'fit' ? 'crop' : 'fit';
    els.hudState.textContent = state.fit;
    api('/view', { fit: state.fit }, function () {});
  }
  function toggleRotate() {
    state.orientation =
      state.orientation === 'landscape' ? 'portrait' : 'landscape';
    els.live.className = state.orientation;
    api('/view', { orientation: state.orientation }, function () {});
  }
  function toggleHud() {
    state.hud = !state.hud;
    els.hud.style.display = state.hud ? '' : 'none';
  }

  /* ---------- keys ---------- */
  function isSoftLeft(e) { return e.key === 'SoftLeft' || e.key === 'F1'; }
  function isSoftRight(e) { return e.key === 'SoftRight' || e.key === 'F2'; }

  function onKeyDown(e) {
    var key = e.key || '';
    if (state.screen === 'connect') {
      if (key === 'ArrowDown') {
        e.preventDefault();
        state.focusIdx = Math.min(focusables().length - 1, state.focusIdx + 1);
        applyFocus();
      } else if (key === 'ArrowUp') {
        e.preventDefault();
        state.focusIdx = Math.max(0, state.focusIdx - 1);
        applyFocus();
      } else if (key === 'ArrowLeft' || key === 'ArrowRight') {
        var d = key === 'ArrowRight' ? 1 : -1;
        if (state.focusIdx === 2) {
          e.preventDefault();
          state.modeIdx = (state.modeIdx + d + MODES.length) % MODES.length;
          renderChoices();
        } else if (state.focusIdx === 3) {
          e.preventDefault();
          state.qualityIdx = (state.qualityIdx + d + QUALITIES.length) %
                             QUALITIES.length;
          renderChoices();
        }
      } else if (key === 'Enter' || isSoftRight(e)) {
        e.preventDefault();
        if (state.focusIdx === 2) {
          state.modeIdx = (state.modeIdx + 1) % MODES.length;
          renderChoices();
        } else if (state.focusIdx === 3) {
          state.qualityIdx = (state.qualityIdx + 1) % QUALITIES.length;
          renderChoices();
        } else {
          connect();
        }
      } else if (isSoftLeft(e)) {
        e.preventDefault();
        if (window.close) { window.close(); }
      }
      return;
    }

    /* live */
    if (state.typing) {
      if (key === 'Enter') {
        e.preventDefault();
        var text = els.typeInput.value;
        state.typing = false;
        els.typeBox.className = 'hidden';
        if (text) { sendInput({ type: 'type', text: text }); }
      } else if (isSoftLeft(e)) {
        e.preventDefault();
        state.typing = false;
        els.typeBox.className = 'hidden';
      }
      return;
    }
    var move = null;
    if (key === 'ArrowUp' || key === '2') { move = [0, -1]; }
    else if (key === 'ArrowDown' || key === '8') { move = [0, 1]; }
    else if (key === 'ArrowLeft' || key === '4') { move = [-1, 0]; }
    else if (key === 'ArrowRight' || key === '6') { move = [1, 0]; }
    if (move) {
      e.preventDefault();
      if (!state.moveDir || state.moveDir[0] !== move[0] ||
          state.moveDir[1] !== move[1]) {
        startMove(move[0], move[1]);
      }
      return;
    }
    if (key === 'Enter' || key === '5') {
      e.preventDefault();
      sendInput({ type: 'click', button: 'left' });
    } else if (isSoftRight(e)) {
      e.preventDefault();
      sendInput({ type: 'click', button: 'right' });
    } else if (isSoftLeft(e)) {
      e.preventDefault();
      leaveLive('');
    } else if (key === '1') {
      sendInput({ type: 'scroll', dy: -1 });
    } else if (key === '3') {
      sendInput({ type: 'scroll', dy: 1 });
    } else if (key === '7') {
      toggleFit();
    } else if (key === '9') {
      toggleMode();
    } else if (key === '#') {
      toggleRotate();
    } else if (key === '*') {
      toggleHud();
    } else if (key === '0') {
      state.typing = true;
      els.typeInput.value = '';
      els.typeBox.className = '';
      els.typeInput.focus();
    } else if (key === 'VolumeUp') {
      e.preventDefault();
      windowAction('maximize');
    } else if (key === 'VolumeDown' || key === 'Call') {
      e.preventDefault();
      windowAction('send-to-phone');
    } else if (key === 'Backspace') {
      e.preventDefault();
      sendInput({ type: 'key', key: 'BackSpace' });
    }
  }

  function onKeyUp(e) {
    var key = e.key || '';
    if (key.indexOf('Arrow') === 0 ||
        key === '2' || key === '4' || key === '6' || key === '8') {
      stopMove();
    }
  }

  /* ---------- boot ---------- */
  function init() {
    els.connect = id('connect');
    els.live = id('live');
    els.url = id('url-input');
    els.pin = id('pin-input');
    els.modeField = id('mode-field');
    els.qualityField = id('quality-field');
    els.modeValue = id('mode-value');
    els.modeDesc = id('mode-desc');
    els.qualityValue = id('quality-value');
    els.qualityDesc = id('quality-desc');
    els.connectBtn = id('connect-btn');
    els.status = id('connect-status');
    els.screen = id('screen');
    els.hud = id('hud');
    els.hudMode = id('hud-mode');
    els.hudFps = id('hud-fps');
    els.hudState = id('hud-state');
    els.liveMsg = id('live-msg');
    els.typeBox = id('type-box');
    els.typeInput = id('type-input');

    els.url.value = load('server');
    els.pin.value = load('pin');
    var i;
    for (i = 0; i < MODES.length; i++) {
      if (MODES[i].id === load('mode')) { state.modeIdx = i; }
    }
    for (i = 0; i < QUALITIES.length; i++) {
      if (QUALITIES[i].id === load('quality')) { state.qualityIdx = i; }
    }
    renderChoices();
    applyFocus();
    els.connectBtn.addEventListener('click', connect);
    document.addEventListener('keydown', onKeyDown, true);
    document.addEventListener('keyup', onKeyUp, true);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
