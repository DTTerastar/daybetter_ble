const $ = (id) => document.getElementById(id);
const hex = (b) => [...b].map((x) => x.toString(16).padStart(2, "0")).join(" ");
let device, write, waiting, queue = Promise.resolve(), latest = {};

const say = (text) => { $("status").textContent = text; };
function log(text) {
  $("log").textContent += `${new Date().toLocaleTimeString()} ${text}\n`;
  $("log").scrollTop = $("log").scrollHeight;
}
// one write at a time: browsers reject overlapping ones
function send(frame) {
  const sent = queue.then(async () => {
    log(`> ${hex(frame)}`);
    await write.writeValueWithResponse(frame);
  });
  queue = sent.catch(() => {});
  return sent;
}
function ask(frame, cmd) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => { waiting = null; resolve(null); }, 3000);
    waiting = { cmd, done: (data) => { clearTimeout(timer); waiting = null; resolve(data); } };
    send(frame).catch((err) => { clearTimeout(timer); waiting = null; reject(err); });
  });
}
function onNotify(event) {
  const v = event.target.value;
  const frame = new Uint8Array(v.buffer, v.byteOffset, v.byteLength);
  log(`< ${hex(frame)}`);
  const reply = P06C.parse(frame);
  if (reply && waiting && waiting.cmd === reply.cmd) waiting.done(reply.data);
}
async function read() {
  const data = await ask(P06C.queryState(), 0x10);
  const state = data && P06C.decodeState(data);
  if (!state) return say("Connected, but the bar did not report its settings. Try the controls.");
  say(`Connected. The bar says it is ${state.on ? "on" : "off"} at ${state.pct}%.`);
  $("bright").value = state.pct;
  $("pct").textContent = `${state.pct}%`;
  $("color").value = `#${hex(state.segments[0].rgb).replaceAll(" ", "")}`;
  $("segments").replaceChildren(...state.segments.map(({ rgb }) => {
    const i = document.createElement("i");
    i.style.background = `rgb(${rgb})`;
    return i;
  }));
}
async function connect(options) {
  try {
    device = await navigator.bluetooth.requestDevice({ ...options, optionalServices: [P06C.SERVICE] });
  } catch (err) {
    return say(err.name === "NotFoundError" ? "No bar chosen." : err.message);
  }
  const name = device.name || "This device";
  device.addEventListener("gattserverdisconnected", () => {
    $("controls").disabled = true;
    say("Disconnected.");
  }, { once: true });
  try {
    say(`Connecting to ${name}…`);
    const server = await device.gatt.connect();
    let service;
    try {
      service = await server.getPrimaryService(P06C.SERVICE);
    } catch {
      server.disconnect();
      return say(`${name} is not a P06C bar: it has no e06c service.`);
    }
    write = await service.getCharacteristic(P06C.WRITE);
    const notify = await service.getCharacteristic(P06C.NOTIFY);
    notify.addEventListener("characteristicvaluechanged", onNotify);
    await notify.startNotifications();
    const challenge = await ask(P06C.hello(), 0x00);
    if (challenge) await ask(P06C.helloAnswer(challenge), 0x01);
    $("controls").disabled = false;
    await read();
  } catch (err) {
    log(err);
    if (device.gatt.connected) device.gatt.disconnect();
    say(`Could not connect: ${err.message}`);
  }
}
const run = (work) => async () => {
  try { await work(); } catch (err) { log(err); say(`That did not work: ${err.message}`); }
};
// sliders fire faster than a bar can follow, so only the newest value of each kind is sent
function sendLatest(kind, frame) {
  const pending = kind in latest;
  latest[kind] = frame;
  if (pending) return;
  queue = queue.then(async () => {
    const next = latest[kind];
    delete latest[kind];
    log(`> ${hex(next)}`);
    await write.writeValueWithResponse(next);
  }).catch((err) => { log(err); say(`That did not work: ${err.message}`); });
}

$("connect").onclick = () => connect({ filters: [{ namePrefix: "P06C" }] });
$("all").onclick = () => connect({ acceptAllDevices: true });
$("bye").onclick = () => device.gatt.disconnect();
$("read").onclick = run(read);
$("on").onclick = run(async () => { await send(P06C.power(true)); await send(P06C.lightMode()); });
$("off").onclick = run(() => send(P06C.power(false)));
$("color").oninput = (e) => {
  const n = parseInt(e.target.value.slice(1), 16);
  sendLatest("color", P06C.color(n >> 16, (n >> 8) & 255, n & 255));
};
$("bright").oninput = (e) => {
  $("pct").textContent = `${e.target.value}%`;
  sendLatest("brightness", P06C.brightness(Number(e.target.value)));
};
if (!navigator.bluetooth) {
  $("connect").disabled = $("all").disabled = true;
  say("This browser has no Web Bluetooth. Use Chrome or Edge on a computer or Android phone.");
}
