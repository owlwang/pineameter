// Standalone Node harness for scripts/ble_maintenance.html client-side logic.
// Invoked by tests/test_ble_web_flow.py with a JSON fixture path produced by Python's chunk_result_envelopes.
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');

const htmlPath = process.argv[2];
const fixturePath = process.argv[3];
assert(htmlPath && fixturePath, 'usage: node ble_maintenance_web_flow_test.js <html> <fixtures.json>');

const html = fs.readFileSync(htmlPath, 'utf8');
const m = html.match(/<script>([\s\S]*?)<\/script>/);
assert(m, 'script tag found');
const scriptSrc = m[1];
const fixtures = JSON.parse(fs.readFileSync(fixturePath, 'utf8'));

const elements = {};
function makeEl(id) {
  return {
    id,
    listeners: {},
    children: [],
    textContent: '',
    innerHTML: '',
    className: '',
    value: '',
    type: 'text',
    checked: false,
    disabled: false,
    hidden: false,
    style: {},
    scrollTop: 0,
    scrollHeight: 100,
    addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); },
    async trigger(ev) { for (const fn of (this.listeners[ev] || [])) await fn({}); },
    appendChild(c) { this.children.push(c); },
    focus() {},
  };
}
const ids = [
  'connPill', 'btnConnect', 'btnDisconnect', 'envNotice', 'stDevice', 'stSsid', 'stIp', 'stBat', 'stTemp',
  'stMem', 'stApp', 'stUp', 'btnRefresh', 'statusMsg', 'btnScan', 'apList', 'ssidInput', 'passInput',
  'showPass', 'wifiTimeout', 'btnProvision', 'wifiMsg', 'btnDiag', 'btnLogs', 'btnReboot', 'diagWrap', 'logBox'
];
for (const id of ids) elements[id] = makeEl(id);
elements.wifiTimeout.value = '25';

let cmdHandler = null;
const evtListeners = [];
const infoChar = {};
const cmdChar = {
  writeValueWithResponse: async (bytes) => {
    const txt = new TextDecoder('utf-8').decode(bytes);
    assert(txt.length > 0);
    if (cmdHandler) await cmdHandler(JSON.parse(txt));
  },
};
const evtChar = {
  async startNotifications() {},
  addEventListener(ev, fn) { if (ev === 'characteristicvaluechanged') evtListeners.push(fn); },
};
const service = {
  getCharacteristic: async (uuid) => uuid.startsWith('6d50fff1') ? infoChar : uuid.startsWith('6d50fff2') ? cmdChar : evtChar,
};
let gattConnected = false;
const gattServer = {
  connected: true,
  connect: async () => gattServer,
  getPrimaryService: async () => service,
};
const deviceListeners = {};
const bleDevice = {
  name: 'PM-Maint-test',
  gatt: {
    get connected() { return gattConnected; },
    connect: async () => { gattConnected = true; return gattServer; },
    disconnect: () => { gattConnected = false; (deviceListeners['gattserverdisconnected'] || []).forEach(f => f()); },
  },
  addEventListener(ev, fn) { (deviceListeners[ev] = deviceListeners[ev] || []).push(fn); },
};

const context = {
  console,
  TextEncoder,
  TextDecoder,
  Uint8Array,
  DataView,
  JSON,
  Date,
  Math,
  Promise,
  setTimeout,
  clearTimeout,
  setInterval,
  clearInterval,
  window: { isSecureContext: true, confirm: () => true },
  navigator: { bluetooth: { requestDevice: async () => bleDevice } },
  document: {
    getElementById: (id) => elements[id] || makeEl(id),
    createElement: () => makeEl('dyn_' + Math.random()),
  },
};
vm.createContext(context);
vm.runInContext(scriptSrc, context);

function deliverEnvelopeString(envStr, byteOffsetPad = 0) {
  const b = new TextEncoder().encode(envStr);
  const pad = byteOffsetPad ? new Uint8Array(byteOffsetPad) : new Uint8Array(0);
  const full = new Uint8Array(pad.length + b.length + 7);
  full.set(pad, 0);
  full.set(b, pad.length);
  const dv = new DataView(full.buffer, pad.length, b.length);
  for (const fn of evtListeners) fn({ target: { value: dv } });
}

function deliverChunks(jobId, envTemplates, opts = {}) {
  if (opts.withAck) deliverEnvelopeString(fixtures.ack_sample.replace('"JOBID"', JSON.stringify(jobId)), 3);
  const list = envTemplates.map(t => t.replace('"JOBID"', JSON.stringify(jobId)));
  if (opts.shuffle) list.reverse();
  for (const s of list) deliverEnvelopeString(s, opts.offsetPad ? 5 : 0);
}

function withJobInterceptor(handlerFn) {
  cmdHandler = async (req) => { setTimeout(() => handlerFn(req), 10); };
}

(async () => {
  const results = [];
  function ok(name, cond, extra = '') {
    results.push({ name, ok: !!cond });
    console.log((cond ? '[PASS] ' : '[FAIL] ') + name + (extra ? ' :: ' + extra : ''));
  }

  ok('initial secure context notice hidden', elements.envNotice.hidden === true);

  withJobInterceptor((req) => {
    if (req.cmd === 'get_status') deliverChunks(req.id, fixtures.get_status, { withAck: true, offsetPad: true });
  });
  await elements.btnConnect.trigger('click');
  await new Promise(r => setTimeout(r, 100));
  ok('connected badge updated', elements.connPill.textContent.includes('已连接'));
  ok('status populated from Chinese chunked JSON (byteOffset respected)',
     elements.stDevice.textContent.includes('松果板-test') && elements.stSsid.textContent.includes('Office-WiFi') && elements.stBat.textContent.includes('87%'));
  ok('measurement running info rendered', elements.stApp.textContent.includes('运行中'));

  withJobInterceptor((req) => {
    if (req.cmd === 'scan_wifi') deliverChunks(req.id, fixtures.scan_wifi, { shuffle: true });
  });
  await elements.btnScan.trigger('click');
  await new Promise(r => setTimeout(r, 100));
  ok('scan list rendered with 2 items', elements.apList.children.length === 2);
  if (elements.apList.children[0]) await elements.apList.children[0].trigger('click');
  ok('clicking AP fills SSID input', elements.ssidInput.value === '五楼会议室-5G');

  const secretPw = 'SuperSecretTestPw999';
  elements.ssidInput.value = '五楼会议室-5G';
  elements.passInput.value = secretPw;
  withJobInterceptor((req) => {
    if (req.cmd === 'set_wifi') deliverChunks(req.id, fixtures.set_wifi_ok, { withAck: true });
  });
  await elements.btnProvision.trigger('click');
  await new Promise(r => setTimeout(r, 120));
  ok('wifi success message displayed', elements.wifiMsg.textContent.includes('配网成功') && elements.wifiMsg.textContent.includes('192.0.2.88'));
  ok('password input cleared after provisioning', elements.passInput.value === '');
  ok('password never written to log box or status messages', !elements.logBox.textContent.includes(secretPw) && !elements.wifiMsg.textContent.includes(secretPw));

  elements.ssidInput.value = 'WrongNet';
  elements.passInput.value = 'wrongpass123';
  withJobInterceptor((req) => {
    if (req.cmd === 'set_wifi') deliverChunks(req.id, fixtures.set_wifi_fail);
  });
  await elements.btnProvision.trigger('click');
  await new Promise(r => setTimeout(r, 120));
  ok('wifi failure styled as failure with error detail', elements.wifiMsg.className.includes('lv-fail') && elements.wifiMsg.textContent.includes('回滚'));
  ok('failed password also cleared', elements.passInput.value === '');

  withJobInterceptor((req) => {
    if (req.cmd === 'get_diagnostics') deliverChunks(req.id, fixtures.get_diagnostics);
  });
  await elements.btnDiag.trigger('click');
  await new Promise(r => setTimeout(r, 120));
  ok('diagnostics table rendered with checks and warning level', elements.diagWrap.innerHTML.includes('Wi-Fi 连接') && elements.diagWrap.innerHTML.includes('lv-warn'));

  bleDevice.gatt.disconnect();
  await new Promise(r => setTimeout(r, 50));
  ok('disconnect resets connection pill and disables controls', elements.connPill.textContent === '未连接蓝牙' && elements.btnProvision.disabled === true);

  const failed = results.filter(r => !r.ok);
  console.log('JS_WEB_TEST_SUMMARY ' + JSON.stringify({ total: results.length, failed: failed.length }));
  process.exit(failed.length ? 1 : 0);
})().catch(e => { console.error('FATAL', e); process.exit(2); });
