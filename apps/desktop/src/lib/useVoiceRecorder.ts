"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, transcribeVoiceAudio } from "./api";
import type { ConnectionInfo, VoiceTranscribeResult } from "./types";
import { downsampleBuffer, encodeWav16kMono, uint8ArrayToBase64 } from "./voiceRecorder";

export type VoiceRecorderState = "idle" | "recording" | "transcribing";

export const MAX_RECORD_SECONDS = 60;
const METER_BARS = 10;

interface UseVoiceRecorderOptions {
  conn: ConnectionInfo | null;
  onResult: (result: VoiceTranscribeResult) => void;
  onNotConfigured?: () => void;
  onError?: (msg: string) => void;
}

export function useVoiceRecorder({
  conn,
  onResult,
  onNotConfigured,
  onError,
}: UseVoiceRecorderOptions) {
  const [state, setState] = useState<VoiceRecorderState>("idle");
  const [elapsedSec, setElapsedSec] = useState(0);
  const [levels, setLevels] = useState<number[]>(() => Array(METER_BARS).fill(0.15));

  const streamRef = useRef<MediaStream | null>(null);
  const ctxRef = useRef<AudioContext | null>(null);
  const sourceRef = useRef<MediaStreamAudioSourceNode | null>(null);
  const processorRef = useRef<ScriptProcessorNode | null>(null);
  const analyserRef = useRef<AnalyserNode | null>(null);
  const chunksRef = useRef<Float32Array[]>([]);
  const sampleRateRef = useRef(48000);
  const recordingRef = useRef(false);
  const startingRef = useRef(false);
  const mountedRef = useRef(true);
  const sessionSeqRef = useRef(0);
  const startTsRef = useRef(0);
  const timerRef = useRef<number | null>(null);
  const rafRef = useRef<number | null>(null);
  const stopRef = useRef<() => Promise<void>>(async () => {});

  const releaseAudio = useCallback(() => {
    if (timerRef.current !== null) {
      window.clearInterval(timerRef.current);
      timerRef.current = null;
    }
    if (rafRef.current !== null) {
      window.cancelAnimationFrame(rafRef.current);
      rafRef.current = null;
    }
    if (processorRef.current) {
      try {
        processorRef.current.disconnect();
      } catch {
        // ignore
      }
      processorRef.current.onaudioprocess = null;
      processorRef.current = null;
    }
    if (sourceRef.current) {
      try {
        sourceRef.current.disconnect();
      } catch {
        // ignore
      }
      sourceRef.current = null;
    }
    analyserRef.current = null;
    if (streamRef.current) {
      try {
        streamRef.current.getTracks().forEach((t) => t.stop());
      } catch {
        // ignore
      }
      streamRef.current = null;
    }
    if (ctxRef.current) {
      try {
        void ctxRef.current.close();
      } catch {
        // ignore
      }
      ctxRef.current = null;
    }
  }, []);

  const cancel = useCallback(() => {
    sessionSeqRef.current += 1;
    startingRef.current = false;
    recordingRef.current = false;
    chunksRef.current = [];
    releaseAudio();
    if (mountedRef.current) {
      setElapsedSec(0);
      setLevels(Array(METER_BARS).fill(0.15));
      setState("idle");
    }
  }, [releaseAudio]);

  const stop = useCallback(async () => {
    if (!recordingRef.current) return;
    recordingRef.current = false;
    const captured = chunksRef.current.slice();
    chunksRef.current = [];
    const srcRate = sampleRateRef.current;
    releaseAudio();
    if (mountedRef.current) {
      setElapsedSec(0);
      setLevels(Array(METER_BARS).fill(0.15));
    }

    if (!conn || captured.length === 0) {
      if (mountedRef.current) setState("idle");
      return;
    }

    if (mountedRef.current) setState("transcribing");
    try {
      let total = 0;
      for (const c of captured) total += c.length;
      const merged = new Float32Array(total);
      let offset = 0;
      for (const c of captured) {
        merged.set(c, offset);
        offset += c.length;
      }
      const pcm = downsampleBuffer(merged, srcRate, 16000);
      const wavBytes = encodeWav16kMono(pcm, 16000);
      const b64 = uint8ArrayToBase64(wavBytes);
      const result = await transcribeVoiceAudio(conn, {
        audio_base64: b64,
        filename: "recording.wav",
      });
      if (mountedRef.current) onResult(result);
    } catch (err) {
      if (!mountedRef.current) return;
      if (err instanceof ApiError && err.code === "voice_not_configured") {
        onNotConfigured?.();
      } else {
        onError?.(err instanceof Error ? err.message : "语音转写失败");
      }
    } finally {
      if (mountedRef.current) setState("idle");
    }
  }, [conn, onError, onNotConfigured, onResult, releaseAudio]);

  stopRef.current = stop;

  const start = useCallback(async () => {
    if (recordingRef.current || startingRef.current || state !== "idle") return;
    if (!conn) {
      onError?.("尚未连接到本地引擎。");
      return;
    }
    if (typeof navigator === "undefined" || !navigator.mediaDevices?.getUserMedia) {
      onError?.("当前环境不支持麦克风录音。");
      return;
    }
    startingRef.current = true;
    const seq = ++sessionSeqRef.current;
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      if (!mountedRef.current || sessionSeqRef.current !== seq) {
        try {
          stream.getTracks().forEach((t) => t.stop());
        } catch {
          // ignore
        }
        return;
      }
      const AudioCtx =
        window.AudioContext ||
        (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext;
      const ctx = new AudioCtx();
      streamRef.current = stream;
      ctxRef.current = ctx;
      if (ctx.state === "suspended") {
        await ctx.resume();
        if (!mountedRef.current || sessionSeqRef.current !== seq) {
          releaseAudio();
          return;
        }
      }
      const source = ctx.createMediaStreamSource(stream);
      const analyser = ctx.createAnalyser();
      analyser.fftSize = 64;
      const processor = ctx.createScriptProcessor(4096, 1, 1);

      chunksRef.current = [];
      sampleRateRef.current = ctx.sampleRate || 48000;
      sourceRef.current = source;
      analyserRef.current = analyser;
      processorRef.current = processor;

      processor.onaudioprocess = (ev) => {
        if (!recordingRef.current) return;
        const ch = ev.inputBuffer.getChannelData(0);
        chunksRef.current.push(new Float32Array(ch));
      };

      source.connect(analyser);
      source.connect(processor);
      processor.connect(ctx.destination);

      recordingRef.current = true;
      startTsRef.current = Date.now();
      setElapsedSec(0);
      setState("recording");

      timerRef.current = window.setInterval(() => {
        const elapsed = (Date.now() - startTsRef.current) / 1000;
        setElapsedSec(elapsed);
        if (elapsed >= MAX_RECORD_SECONDS) {
          void stopRef.current();
        }
      }, 200);

      const updateBars = () => {
        if (!recordingRef.current || !analyserRef.current) return;
        const data = new Uint8Array(analyserRef.current.frequencyBinCount);
        analyserRef.current.getByteFrequencyData(data);
        const step = Math.max(1, Math.floor(data.length / METER_BARS));
        const next: number[] = [];
        for (let i = 0; i < METER_BARS; i += 1) {
          let sum = 0;
          for (let j = 0; j < step; j += 1) sum += data[i * step + j] || 0;
          next.push(Math.min(1, Math.max(0.12, sum / step / 255)));
        }
        setLevels(next);
        rafRef.current = window.requestAnimationFrame(updateBars);
      };
      rafRef.current = window.requestAnimationFrame(updateBars);
    } catch (err) {
      releaseAudio();
      recordingRef.current = false;
      if (mountedRef.current && sessionSeqRef.current === seq) {
        setState("idle");
        onError?.(err instanceof Error ? `无法访问麦克风：${err.message}` : "无法访问麦克风，请检查系统权限。");
      }
    } finally {
      if (sessionSeqRef.current === seq) {
        startingRef.current = false;
      }
    }
  }, [conn, onError, releaseAudio, state]);

  const toggle = useCallback(() => {
    if (state === "recording") {
      void stop();
    } else if (state === "idle") {
      void start();
    }
  }, [start, state, stop]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      sessionSeqRef.current += 1;
      startingRef.current = false;
      recordingRef.current = false;
      releaseAudio();
    };
  }, [releaseAudio]);

  return {
    state,
    elapsedSec,
    levels,
    start,
    stop,
    cancel,
    toggle,
  };
}
