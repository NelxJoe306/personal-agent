"use client";

import React, { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import {
  Check,
  ChevronLeft,
  ChevronRight,
  Copy,
  Download,
  FileText,
  Maximize2,
  Minimize2,
  Quote,
  ShieldOff,
  X,
  ZoomIn,
} from "lucide-react";
import { ApiError, fetchArtifactBlob } from "@/lib/api";
import type { ConnectionInfo } from "@/lib/types";

interface LoadedArtifact {
  artifactId: string;
  objectUrl: string | null;
  blob: Blob | null;
  contentType: string;
  filename: string;
  status: "loading" | "ready" | "revoked" | "missing";
}

function defaultExtForMime(contentType: string): string {
  if (contentType.includes("png")) return ".png";
  if (contentType.includes("jpeg") || contentType.includes("jpg")) return ".jpg";
  if (contentType.includes("webp")) return ".webp";
  if (contentType.includes("gif")) return ".gif";
  return "";
}

function triggerDownload(objectUrl: string, filename: string, contentType: string) {
  const ext = defaultExtForMime(contentType);
  const finalName = filename.includes(".") || !ext ? filename : `${filename}${ext}`;
  const a = document.createElement("a");
  a.href = objectUrl;
  a.download = finalName;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
}

async function blobToPngBlob(blob: Blob, objectUrl: string): Promise<Blob> {
  if (blob.type === "image/png") return blob;
  const img = new Image();
  img.src = objectUrl;
  await new Promise<void>((resolve, reject) => {
    img.onload = () => resolve();
    img.onerror = () => reject(new Error("无法解码图片"));
  });
  const canvas = document.createElement("canvas");
  canvas.width = img.naturalWidth || img.width;
  canvas.height = img.naturalHeight || img.height;
  const ctx = canvas.getContext("2d");
  if (!ctx) throw new Error("无法创建画布上下文");
  ctx.drawImage(img, 0, 0);
  const pngBlob = await new Promise<Blob | null>((resolve) =>
    canvas.toBlob(resolve, "image/png")
  );
  if (!pngBlob) throw new Error("图片转 PNG 失败");
  return pngBlob;
}

async function copyImageBlobToClipboard(blob: Blob, objectUrl: string): Promise<void> {
  if (typeof navigator === "undefined" || !navigator.clipboard?.write || typeof ClipboardItem === "undefined") {
    throw new Error("当前环境不支持图片剪贴板写入");
  }
  const pngBlob = await blobToPngBlob(blob, objectUrl);
  await navigator.clipboard.write([new ClipboardItem({ "image/png": pngBlob })]);
}

interface ArtifactGalleryProps {
  conn: ConnectionInfo;
  artifactIds: string[];
  onQuoteImage?: (artifactId: string, filename: string) => void;
}

export function ArtifactGallery({ conn, artifactIds, onQuoteImage }: ArtifactGalleryProps) {
  const [items, setItems] = useState<Record<string, LoadedArtifact>>({});
  const [lightboxId, setLightboxId] = useState<string | null>(null);
  const [actualSize, setActualSize] = useState(false);
  const [copiedId, setCopiedId] = useState<string | null>(null);

  const fetchedRef = useRef<Set<string>>(new Set());
  const urlsRef = useRef<Map<string, string>>(new Map());
  const mountedRef = useRef<boolean>(true);
  const connKey = `${conn.url}|${conn.token}`;
  const prevConnKeyRef = useRef<string>(connKey);

  // Revoke all blob URLs strictly on unmount
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      for (const u of urlsRef.current.values()) {
        URL.revokeObjectURL(u);
      }
      urlsRef.current.clear();
      fetchedRef.current.clear();
    };
  }, []);

  // Reset cache only if connection identity changes
  useEffect(() => {
    if (prevConnKeyRef.current !== connKey) {
      prevConnKeyRef.current = connKey;
      for (const u of urlsRef.current.values()) {
        URL.revokeObjectURL(u);
      }
      urlsRef.current.clear();
      fetchedRef.current.clear();
      setItems({});
    }
  }, [connKey]);

  const idsKey = artifactIds.join(",");

  useEffect(() => {
    for (const artId of artifactIds) {
      if (fetchedRef.current.has(artId)) {
        continue;
      }
      fetchedRef.current.add(artId);

      setItems((prev) =>
        prev[artId]
          ? prev
          : {
              ...prev,
              [artId]: {
                artifactId: artId,
                objectUrl: null,
                blob: null,
                contentType: "",
                filename: artId,
                status: "loading",
              },
            }
      );

      fetchArtifactBlob(conn, artId)
        .then(({ blob, contentType, filename }) => {
          if (!mountedRef.current) return;
          const url = URL.createObjectURL(blob);
          const oldUrl = urlsRef.current.get(artId);
          if (oldUrl) URL.revokeObjectURL(oldUrl);
          urlsRef.current.set(artId, url);
          setItems((prev) => ({
            ...prev,
            [artId]: {
              artifactId: artId,
              objectUrl: url,
              blob,
              contentType,
              filename,
              status: "ready",
            },
          }));
        })
        .catch((err) => {
          if (!mountedRef.current) return;
          const oldUrl = urlsRef.current.get(artId);
          if (oldUrl) {
            URL.revokeObjectURL(oldUrl);
            urlsRef.current.delete(artId);
          }
          const status = err instanceof ApiError && err.status === 410 ? "revoked" : "missing";
          setItems((prev) => ({
            ...prev,
            [artId]: {
              artifactId: artId,
              objectUrl: null,
              blob: null,
              contentType: "",
              filename: artId,
              status,
            },
          }));
        });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [connKey, idsKey]);

  const ordered = artifactIds.map((id) => items[id]).filter(Boolean);
  const readyImages = ordered.filter(
    (it) => it.status === "ready" && it.objectUrl && it.contentType.startsWith("image/")
  );
  const otherItems = ordered.filter(
    (it) => it.status !== "ready" || !it.contentType.startsWith("image/")
  );

  const lightboxIndex = lightboxId ? readyImages.findIndex((i) => i.artifactId === lightboxId) : -1;
  const activeLightbox = lightboxIndex >= 0 ? readyImages[lightboxIndex] : null;

  const closeLightbox = () => {
    setLightboxId(null);
    setActualSize(false);
  };

  const handleCopyImage = async (img: LoadedArtifact) => {
    if (!img.blob || !img.objectUrl) return;
    try {
      await copyImageBlobToClipboard(img.blob, img.objectUrl);
      if (!mountedRef.current) return;
      setCopiedId(img.artifactId);
      setTimeout(() => {
        if (mountedRef.current) {
          setCopiedId((cur) => (cur === img.artifactId ? null : cur));
        }
      }, 1600);
    } catch {
      // Fallback: copy artifact reference text if clipboard image write is blocked
      try {
        await navigator.clipboard?.writeText(`${img.filename} (${img.artifactId})`);
        if (!mountedRef.current) return;
        setCopiedId(img.artifactId);
        setTimeout(() => {
          if (mountedRef.current) {
            setCopiedId((cur) => (cur === img.artifactId ? null : cur));
          }
        }, 1600);
      } catch {
        // Ignore clipboard errors
      }
    }
  };

  useEffect(() => {
    if (!activeLightbox) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setLightboxId(null);
        setActualSize(false);
      } else if (e.key === "ArrowLeft" && readyImages.length > 1) {
        const nextIdx = (lightboxIndex - 1 + readyImages.length) % readyImages.length;
        setLightboxId(readyImages[nextIdx].artifactId);
        setActualSize(false);
      } else if (e.key === "ArrowRight" && readyImages.length > 1) {
        const nextIdx = (lightboxIndex + 1) % readyImages.length;
        setLightboxId(readyImages[nextIdx].artifactId);
        setActualSize(false);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [activeLightbox, lightboxIndex, readyImages]);

  if (artifactIds.length === 0) return null;

  const lightboxPortal =
    activeLightbox && activeLightbox.objectUrl && typeof document !== "undefined"
      ? createPortal(
          <div className="fixed inset-0 z-50 flex flex-col bg-black/92 backdrop-blur-sm">
            {/* Top HUD */}
            <div className="flex shrink-0 items-center justify-between gap-3 border-b border-white/10 bg-[#0e1621]/95 px-5 py-3">
              <div className="min-w-0">
                <div className="truncate text-sm font-medium text-white">
                  {activeLightbox.filename}
                </div>
                <div className="text-[11px] text-[#8ea1b5]">
                  {activeLightbox.artifactId}
                  {readyImages.length > 1 ? ` · ${lightboxIndex + 1} / ${readyImages.length}` : ""}
                </div>
              </div>

              <div className="flex shrink-0 flex-wrap items-center gap-2">
                {onQuoteImage && (
                  <button
                    type="button"
                    onClick={() => {
                      onQuoteImage(activeLightbox.artifactId, activeLightbox.filename);
                      closeLightbox();
                    }}
                    className="inline-flex items-center gap-1.5 rounded-lg border border-[#22303c] bg-[#17212b] px-2.5 py-1.5 text-xs text-slate-200 hover:bg-[#22303c]"
                  >
                    <Quote className="h-3.5 w-3.5" />
                    引用
                  </button>
                )}
                <button
                  type="button"
                  onClick={() => void handleCopyImage(activeLightbox)}
                  className="inline-flex items-center gap-1.5 rounded-lg border border-[#22303c] bg-[#17212b] px-2.5 py-1.5 text-xs text-slate-200 hover:bg-[#22303c]"
                >
                  {copiedId === activeLightbox.artifactId ? (
                    <>
                      <Check className="h-3.5 w-3.5 text-emerald-400" />
                      <span className="text-emerald-300">已复制</span>
                    </>
                  ) : (
                    <>
                      <Copy className="h-3.5 w-3.5" />
                      复制图片
                    </>
                  )}
                </button>
                <button
                  type="button"
                  onClick={() => setActualSize((v) => !v)}
                  className="inline-flex items-center gap-1.5 rounded-lg border border-[#22303c] bg-[#17212b] px-2.5 py-1.5 text-xs text-slate-200 hover:bg-[#22303c]"
                >
                  {actualSize ? (
                    <>
                      <Minimize2 className="h-3.5 w-3.5" />
                      适应窗口
                    </>
                  ) : (
                    <>
                      <Maximize2 className="h-3.5 w-3.5" />
                      100% 原图
                    </>
                  )}
                </button>
                <button
                  type="button"
                  onClick={() =>
                    triggerDownload(
                      activeLightbox.objectUrl!,
                      activeLightbox.filename,
                      activeLightbox.contentType
                    )
                  }
                  className="inline-flex items-center gap-1.5 rounded-lg bg-[#2b5278] px-3 py-1.5 text-xs font-medium text-white hover:bg-[#386996]"
                >
                  <Download className="h-3.5 w-3.5" />
                  保存原图
                </button>
                <button
                  type="button"
                  onClick={closeLightbox}
                  className="rounded-lg bg-[#17212b] p-1.5 text-slate-300 hover:bg-[#22303c] hover:text-white"
                  aria-label="关闭预览"
                >
                  <X className="h-4 w-4" />
                </button>
              </div>
            </div>

            {/* Scrollable Stage: NO onClick on the overflow container so dragging scrollbars never closes modal;
                NO items-center/justify-center on overflow container so 100% tall/wide images never clip top/left! */}
            <div className="relative min-h-0 flex-1 overflow-auto">
              {readyImages.length > 1 && (
                <button
                  type="button"
                  onClick={() => {
                    const prevIdx = (lightboxIndex - 1 + readyImages.length) % readyImages.length;
                    setLightboxId(readyImages[prevIdx].artifactId);
                    setActualSize(false);
                  }}
                  className="fixed left-4 top-1/2 z-10 -translate-y-1/2 rounded-full bg-[#17212b]/90 p-2.5 text-slate-200 ring-1 ring-white/10 hover:bg-[#2b5278]"
                  title="上一张 (←)"
                >
                  <ChevronLeft className="h-5 w-5" />
                </button>
              )}

              <div
                className="flex min-h-full min-w-full p-6"
                onClick={(e) => {
                  if (e.target === e.currentTarget) closeLightbox();
                }}
              >
                {/* eslint-disable-next-line @next/next/no-img-element */}
                <img
                  src={activeLightbox.objectUrl}
                  alt={activeLightbox.filename}
                  draggable={false}
                  onDragStart={(e) => e.preventDefault()}
                  onDoubleClick={() => setActualSize((v) => !v)}
                  className={
                    actualSize
                      ? "m-auto block max-w-none shrink-0 cursor-zoom-out rounded-lg border border-[#22303c] shadow-2xl"
                      : "m-auto block max-h-[calc(100vh-112px)] max-w-[calc(100vw-80px)] cursor-zoom-in rounded-xl border border-[#22303c] object-contain shadow-2xl"
                  }
                />
              </div>

              {readyImages.length > 1 && (
                <button
                  type="button"
                  onClick={() => {
                    const nextIdx = (lightboxIndex + 1) % readyImages.length;
                    setLightboxId(readyImages[nextIdx].artifactId);
                    setActualSize(false);
                  }}
                  className="fixed right-4 top-1/2 z-10 -translate-y-1/2 rounded-full bg-[#17212b]/90 p-2.5 text-slate-200 ring-1 ring-white/10 hover:bg-[#2b5278]"
                  title="下一张 (→)"
                >
                  <ChevronRight className="h-5 w-5" />
                </button>
              )}
            </div>
          </div>,
          document.body
        )
      : null;

  return (
    <div className="mt-2 space-y-2">
      {/* Image Grid: always object-contain so complete thumbnails are shown with zero cropping;
          draggable=false so bot-sent images are never dragged back as file attachments */}
      {readyImages.length > 0 && (
        <div
          className={
            readyImages.length === 1
              ? "grid grid-cols-1 gap-2"
              : "grid grid-cols-1 gap-2 sm:grid-cols-2"
          }
        >
          {readyImages.map((img) => (
            <div
              key={img.artifactId}
              className="group relative overflow-hidden rounded-2xl border border-[var(--border-subtle)] bg-[var(--bg-code-body)] shadow-[var(--shadow-card)] transition hover:border-[var(--accent-primary)]/60"
            >
              <button
                type="button"
                onClick={() => {
                  setLightboxId(img.artifactId);
                  setActualSize(false);
                }}
                className="flex w-full cursor-zoom-in items-center justify-center bg-[var(--bg-code-body)] p-1 text-left"
              >
                {/* eslint-disable-next-line @next/next/no-img-element */}
                <img
                  src={img.objectUrl || ""}
                  alt={img.filename}
                  draggable={false}
                  onDragStart={(e) => e.preventDefault()}
                  className={
                    readyImages.length === 1
                      ? "max-h-[420px] w-full rounded-xl object-contain"
                      : "h-56 w-full rounded-xl object-contain"
                  }
                />
              </button>

              {/* Hover Action Bar: Quote, Copy, Zoom, Save */}
              <div className="pointer-events-none absolute inset-x-0 bottom-0 flex items-center justify-between gap-2 bg-gradient-to-t from-black/85 via-black/45 to-transparent px-3 pb-2 pt-7 opacity-0 transition group-hover:opacity-100">
                <span className="truncate text-[11px] font-medium text-slate-200">
                  {img.filename}
                </span>
                <div className="pointer-events-auto flex shrink-0 items-center gap-1.5">
                  {onQuoteImage && (
                    <button
                      type="button"
                      onClick={() => onQuoteImage(img.artifactId, img.filename)}
                      className="inline-flex items-center gap-1 rounded-lg bg-[#17212b]/90 px-2 py-1 text-[11px] text-slate-100 ring-1 ring-white/10 hover:bg-[#2b5278]"
                      title="引用这张图片继续提问"
                    >
                      <Quote className="h-3 w-3" />
                      引用
                    </button>
                  )}
                  <button
                    type="button"
                    onClick={() => void handleCopyImage(img)}
                    className="inline-flex items-center gap-1 rounded-lg bg-[#17212b]/90 px-2 py-1 text-[11px] text-slate-100 ring-1 ring-white/10 hover:bg-[#2b5278]"
                    title="复制图片到剪贴板"
                  >
                    {copiedId === img.artifactId ? (
                      <>
                        <Check className="h-3 w-3 text-emerald-400" />
                        <span className="text-emerald-300">已复制</span>
                      </>
                    ) : (
                      <>
                        <Copy className="h-3 w-3" />
                        复制
                      </>
                    )}
                  </button>
                  <button
                    type="button"
                    onClick={() => {
                      setLightboxId(img.artifactId);
                      setActualSize(false);
                    }}
                    className="inline-flex items-center gap-1 rounded-lg bg-[#17212b]/90 px-2 py-1 text-[11px] text-slate-100 ring-1 ring-white/10 hover:bg-[#2b5278]"
                    title="放大预览"
                  >
                    <ZoomIn className="h-3 w-3" />
                    放大
                  </button>
                  <button
                    type="button"
                    onClick={() =>
                      img.objectUrl &&
                      triggerDownload(img.objectUrl, img.filename, img.contentType)
                    }
                    className="inline-flex items-center gap-1 rounded-lg bg-[#17212b]/90 px-2 py-1 text-[11px] text-slate-100 ring-1 ring-white/10 hover:bg-[#2b5278]"
                    title="保存原图"
                  >
                    <Download className="h-3 w-3" />
                    保存
                  </button>
                </div>
              </div>
            </div>
          ))}
        </div>
      )}

      {/* Loading skeletons, revoked badges, and non-image downloadable artifacts */}
      {otherItems.map((it) => {
        if (it.status === "loading") {
          return (
            <div
              key={it.artifactId}
              className="flex h-28 w-full max-w-md animate-pulse items-center justify-center rounded-2xl border border-[var(--border-subtle)] bg-[var(--bg-input)] text-xs text-[var(--text-muted)]"
            >
              正在加载产物 {it.artifactId}...
            </div>
          );
        }
        if (it.status === "revoked") {
          return (
            <div
              key={it.artifactId}
              className="inline-flex items-center gap-1.5 rounded-lg border border-amber-500/30 bg-amber-500/10 px-2.5 py-1 text-xs text-amber-600 dark:text-amber-300"
            >
              <ShieldOff className="h-3.5 w-3.5" />
              <span>产物 {it.artifactId} 已主动撤销</span>
            </div>
          );
        }
        if (it.status === "ready" && it.objectUrl) {
          return (
            <button
              key={it.artifactId}
              type="button"
              onClick={() => triggerDownload(it.objectUrl!, it.filename, it.contentType)}
              className="inline-flex items-center gap-1.5 rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-input)] px-2.5 py-1.5 text-xs text-[var(--accent-text)] transition hover:border-[var(--accent-primary)]/50 hover:bg-[var(--bg-surface-hover)]"
            >
              <FileText className="h-3.5 w-3.5" />
              <span>{it.filename}</span>
              <Download className="ml-1 h-3 w-3 opacity-70" />
            </button>
          );
        }
        return null;
      })}

      {lightboxPortal}
    </div>
  );
}
