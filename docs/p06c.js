// DayBetter P06C protocol; same frames as protocol.py. Loads in browsers and Node.
const P06C = (() => {
  const uuid = (id) => `0000${id}-0000-1000-8000-00805f9b34fb`;
  const SEGMENTS = Array.from({ length: 20 }, (_, i) => i + 1);

  function crc16(bytes) {
    let crc = 0xffff;
    for (const b of bytes) {
      crc ^= b;
      for (let i = 0; i < 8; i++) crc = crc & 1 ? (crc >> 1) ^ 0xa001 : crc >> 1;
    }
    return crc;
  }
  function pack(cmd, ...data) {
    const frame = [0xa0, cmd, data.length + 3, ...data];
    const crc = crc16(frame);
    return new Uint8Array([...frame, crc & 0xff, crc >> 8]);
  }
  // reply -> {cmd, data}, or null if it is not a complete, valid frame
  function parse(f) {
    if (f.length < 5 || f[0] !== 0xa1 || f[2] !== f.length - 2) return null;
    if (crc16(f.slice(0, -2)) !== (f[f.length - 2] | (f[f.length - 1] << 8))) return null;
    return { cmd: f[1], data: f.slice(3, -2) };
  }
  function decodeState(d) {
    if (d.length < 88) return null;
    const segments = SEGMENTS.map((_, i) => ({
      rgb: [...d.slice(8 + i * 4, 11 + i * 4)], pct: d[11 + i * 4],
    }));
    return { on: d[0] !== 0, lightMode: d[1] === 0xc8, pct: d[3], segments };
  }
  const CCHIP = [0x43, 0x43, 0x48, 0x49, 0x50];
  return {
    SERVICE: uuid("e06c"), WRITE: uuid("a06c"), NOTIFY: uuid("f06c"),
    parse, decodeState,
    power: (on) => pack(0x11, on ? 1 : 0),
    lightMode: () => pack(0x12, 0xc8),
    color: (r, g, b) => pack(0x04, r, g, b, ...SEGMENTS),
    brightness: (pct) => pack(0x03, pct, ...SEGMENTS),
    hello: () => pack(0x00, ...CCHIP),
    helloAnswer: (d) => pack(0x01, ...CCHIP, d[5] ^ 0x24, d[6] ^ 0x4c),
    queryState: () => pack(0x10, 1),
  };
})();
if (typeof module !== "undefined") module.exports = P06C;
