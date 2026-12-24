// Microphone -> 16 kHz mono 16-bit PCM in 40 ms blocks, plus a level (0..1)
// for the meter. Runs on the audio thread; the page sends the blocks on.
const OUT_RATE = 16000;
const BLOCK = 640; // 40 ms at 16 kHz

class MicPcm extends AudioWorkletProcessor {
  constructor() {
    super();
    this.step = sampleRate / OUT_RATE; // input samples per output sample
    this.pos = 0;                      // where the next output sample falls in the input
    this.prev = 0;                     // last input sample of the previous call
    this.block = new Int16Array(BLOCK);
    this.fill = 0;
    this.peak = 0;
  }

  process(inputs) {
    const input = inputs[0] && inputs[0][0];
    if (!input) return true;
    // linear interpolation between neighbouring input samples
    while (this.pos < input.length) {
      const i = Math.floor(this.pos);
      const frac = this.pos - i;
      const a = i === 0 ? this.prev : input[i - 1];
      const b = input[i];
      let v = a + (b - a) * frac;
      v = Math.max(-1, Math.min(1, v));
      const abs = Math.abs(v);
      if (abs > this.peak) this.peak = abs;
      this.block[this.fill++] = v < 0 ? v * 0x8000 : v * 0x7fff;
      if (this.fill === BLOCK) {
        const out = this.block;
        this.port.postMessage({ pcm: out.buffer, level: this.peak }, [out.buffer]);
        this.block = new Int16Array(BLOCK);
        this.fill = 0;
        this.peak = 0;
      }
      this.pos += this.step;
    }
    this.pos -= input.length;
    this.prev = input[input.length - 1];
    return true;
  }
}

registerProcessor("mic-pcm", MicPcm);
