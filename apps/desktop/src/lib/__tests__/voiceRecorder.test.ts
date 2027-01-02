import assert from "node:assert/strict";
import test from "node:test";
import {
  downsampleBuffer,
  encodeWav16kMono,
  formatRecordDuration,
  uint8ArrayToBase64,
} from "../voiceRecorder";

test("downsampleBuffer converts 48kHz float samples to 16kHz Int16 PCM", () => {
  const input = new Float32Array(480);
  for (let i = 0; i < input.length; i += 1) {
    input[i] = 0.5;
  }
  const pcm = downsampleBuffer(input, 48000, 16000);
  assert.equal(pcm.length, 160);
  assert.ok(pcm[0] > 16000 && pcm[0] < 17000);
  assert.equal(downsampleBuffer(new Float32Array(0), 48000, 16000).length, 0);
});

test("encodeWav16kMono writes valid RIFF/WAVE PCM header and payload", () => {
  const pcm = new Int16Array([0, 1000, -1000, 32767]);
  const wav = encodeWav16kMono(pcm, 16000);
  assert.equal(wav.length, 44 + pcm.length * 2);

  const view = new DataView(wav.buffer);
  const ascii = (start: number, len: number) =>
    String.fromCharCode(...wav.subarray(start, start + len));
  assert.equal(ascii(0, 4), "RIFF");
  assert.equal(ascii(8, 4), "WAVE");
  assert.equal(ascii(12, 4), "fmt ");
  assert.equal(view.getUint16(20, true), 1); // PCM
  assert.equal(view.getUint16(22, true), 1); // Mono
  assert.equal(view.getUint32(24, true), 16000);
  assert.equal(view.getUint16(34, true), 16);
  assert.equal(ascii(36, 4), "data");
  assert.equal(view.getUint32(40, true), pcm.length * 2);
  assert.equal(view.getInt16(46, true), 1000);
  assert.equal(view.getInt16(48, true), -1000);

  const b64 = uint8ArrayToBase64(wav);
  assert.equal(Buffer.from(b64, "base64").length, wav.length);
});

test("downsampleBuffer upsamples 8kHz Bluetooth HFP audio without zero-insertion", () => {
  const input = new Float32Array(80);
  input.fill(0.5);
  const pcm = downsampleBuffer(input, 8000, 16000);
  assert.equal(pcm.length, 160);
  for (let i = 0; i < pcm.length; i += 1) {
    assert.ok(pcm[i] > 16000 && pcm[i] < 17000, `sample ${i} was ${pcm[i]}`);
  }
});

test("formatRecordDuration formats mm:ss cleanly", () => {
  assert.equal(formatRecordDuration(0), "00:00");
  assert.equal(formatRecordDuration(12.9), "00:12");
  assert.equal(formatRecordDuration(60), "01:00");
});
