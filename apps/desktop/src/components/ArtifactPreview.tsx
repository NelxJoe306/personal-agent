"use client";

import React, { useEffect, useRef, useState } from "react";
import {
  ChevronLeft,
  ChevronRight,
  Download,
  FileText,
  Maximize2,
  Minimize2,
  ShieldOff,
  X,
  ZoomIn,
} from "lucide-react";
import { ApiError, fetchArtifactBlob } from "@/lib/api";
import type { ConnectionInfo } from "@/lib/types";

interface LoadedArtifact {
  artifactId: string;
  objectUrl: string | null;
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

interface ArtifactGalleryProps {
  conn: ConnectionInfo;
  artifactIds: string[];
}

export function ArtifactGallery({ conn, artifactIds }: ArtifactGalleryProps) {
  const [items, setItems] = useState<Record<string, LoadedArtifact>>({});
  const [lightboxId, setLightboxId] = useState<string | null>(null);
  const [actualSize, setActualSize] = useState(false);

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
              contentType,
              filename,
              status: "ready",
            },
          }));
        })
        .catch((err) => {
          if (!mountedRef.current) return;
          const status = err instanceof ApiError && err.status === 410 ? "revoked" : "missing";
          setItems((prev) => ({
            ...prev,
            [artId]: {
              artifactId: artId,
              objectUrl: null,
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

  return (
    <div className="mt-2 space-y-2">
      {/* Image Grid (1 = full-width Telegram screenshot card; 2+ = crisp 2-col gallery) */}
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
              className="group relative overflow-hidden rounded-2xl border border-[#22303c] bg-[#0f1923] shadow-md transition hover:border-[#5288c1]/70"
            >
              <button
                type="button"
                onClick={() => {
                  setLightboxId(img.artifactId);
                  setActualSize(false);
                }}
                className="block w-full cursor-zoom-in text-left"
              >
                {/* eslint-disable-next-line @next/next/no-img-element */}
                <img
                  src={img.objectUrl || ""}
                  alt={img.filename}
                  className={
                    readyImages.length === 1
                      ? "max-h-[420px] w-full bg-[#0b121b] object-contain"
                      : "h-52 w-full bg-[#0b121b] object-cover"
                  }
                />
              </button>

              {/* Subtle Hover Action Overlay */}
              <div className="pointer-events-none absolute inset-x-0 bottom-0 flex items-center justify-between bg-gradient-to-t from-black/75 via-black/35 to-transparent px-3 pb-2 pt-6 opacity-0 transition group-hover:opacity-100">
                <span className="truncate text-[11px] font-medium text-slate-200">
                  {img.filename}
                </span>
                <div className="pointer-events-auto flex items-center gap-1.5">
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
              className="flex h-28 w-full max-w-md animate-pulse items-center justify-center rounded-2xl border border-[#22303c] bg-[#131e2a]/80 text-xs text-[#6c7f92]"
            >
              正在加载产物 {it.artifactId}...
            </div>
          );
        }
        if (it.status === "revoked") {
          return (
            <div
              key={it.artifactId}
              className="inline-flex items-center gap-1.5 rounded-lg border border-amber-500/30 bg-amber-500/10 px-2.5 py-1 text-xs text-amber-300"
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
              className="inline-flex items-center gap-1.5 rounded-lg border border-[#22303c] bg-[#131e2a] px-2.5 py-1.5 text-xs text-[#6ab2f2] transition hover:border-[#5288c1]/60 hover:bg-[#182533]"
            >
              <FileText className="h-3.5 w-3.5" />
              <span>{it.filename}</span>
              <Download className="ml-1 h-3 w-3 opacity-70" />
            </button>
          );
        }
        return null;
      })}

      {/* Upgraded Lightbox Modal with 100% Zoom, Download, and Multi-Image Navigation */}
      {activeLightbox && activeLightbox.objectUrl && (
        <div
          className="fixed inset-0 z-50 flex flex-col bg-black/90 backdrop-blur-sm"
          onClick={() => {
            setLightboxId(null);
            setActualSize(false);
          }}
        >
          {/* Top HUD */}
          <div
            className="flex items-center justify-between border-b border-white/10 bg-[#0e1621]/90 px-5 py-3"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="min-w-0">
              <div className="truncate text-sm font-medium text-white">
                {activeLightbox.filename}
              </div>
              <div className="text-[11px] text-[#8ea1b5]">
                {activeLightbox.artifactId}
                {readyImages.length > 1 ? ` · ${lightboxIndex + 1} / ${readyImages.length}` : ""}
              </div>
            </div>

            <div className="flex items-center gap-2">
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
                onClick={() => {
                  setLightboxId(null);
                  setActualSize(false);
                }}
                className="rounded-lg bg-[#17212b] p-1.5 text-slate-300 hover:bg-[#22303c] hover:text-white"
                aria-label="关闭预览"
              >
                <X className="h-4 w-4" />
              </button>
            </div>
          </div>

          {/* Image Stage */}
          <div className="relative flex flex-1 items-center justify-center overflow-auto p-6">
            {readyImages.length > 1 && (
              <button
                type="button"
                onClick={(e) => {
                  e.stopPropagation();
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

            {/* eslint-disable-next-line @next/next/no-img-element */}
            <img
              src={activeLightbox.objectUrl}
              alt={activeLightbox.filename}
              onClick={(e) => e.stopPropagation()}
              className={
                actualSize
                  ? "max-w-none rounded-lg border border-[#22303c] shadow-2xl"
                  : "max-h-[82vh] max-w-[90vw] rounded-xl border border-[#22303c] object-contain shadow-2xl"
              }
            />

            {readyImages.length > 1 && (
              <button
                type="button"
                onClick={(e) => {
                  e.stopPropagation();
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
        </div>
      )}
    </div>
  );
}

export function ArtifactPreview({
  conn,
  artifactId,
}: {
  conn: ConnectionInfo;
  artifactId: string;
}) {
  return <ArtifactGallery conn={conn} artifactIds={[artifactId]} />;
}
