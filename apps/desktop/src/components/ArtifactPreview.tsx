"use client";

import React, { useEffect, useState } from "react";
import { FileText, ShieldOff, X, ZoomIn } from "lucide-react";
import { ApiError, fetchArtifactBlob } from "@/lib/api";
import type { ConnectionInfo } from "@/lib/types";

interface ArtifactPreviewProps {
  conn: ConnectionInfo;
  artifactId: string;
}

export function ArtifactPreview({ conn, artifactId }: ArtifactPreviewProps) {
  const [objectUrl, setObjectUrl] = useState<string | null>(null);
  const [contentType, setContentType] = useState<string>("");
  const [errorState, setErrorState] = useState<"revoked" | "missing" | null>(null);
  const [lightboxOpen, setLightboxOpen] = useState(false);

  useEffect(() => {
    let active = true;
    let createdUrl: string | null = null;

    fetchArtifactBlob(conn, artifactId)
      .then(({ blob, contentType: ct }) => {
        if (!active) return;
        createdUrl = URL.createObjectURL(blob);
        setContentType(ct);
        setObjectUrl(createdUrl);
        setErrorState(null);
      })
      .catch((err) => {
        if (!active) return;
        if (err instanceof ApiError && err.status === 410) {
          setErrorState("revoked");
        } else {
          setErrorState("missing");
        }
      });

    return () => {
      active = false;
      if (createdUrl) {
        URL.revokeObjectURL(createdUrl);
      }
    };
  }, [conn, artifactId]);

  useEffect(() => {
    if (!lightboxOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setLightboxOpen(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [lightboxOpen]);

  if (errorState === "revoked") {
    return (
      <div className="mt-2 inline-flex items-center gap-1.5 rounded-lg border border-amber-500/30 bg-amber-500/10 px-2.5 py-1 text-xs text-amber-300">
        <ShieldOff className="h-3.5 w-3.5" />
        <span>产物 {artifactId} 已主动撤销</span>
      </div>
    );
  }

  if (errorState === "missing" || !objectUrl) {
    return null;
  }

  if (contentType.startsWith("image/")) {
    return (
      <>
        <button
          type="button"
          onClick={() => setLightboxOpen(true)}
          className="group relative mt-1.5 block max-w-full overflow-hidden rounded-xl border border-[#22303c] bg-[#0f1923] text-left transition hover:border-[#5288c1]/60"
        >
          {/* eslint-disable-next-line @next/next/no-img-element */}
          <img
            src={objectUrl}
            alt={artifactId}
            className="max-h-[340px] w-full object-contain"
          />
          <span className="pointer-events-none absolute right-2 top-2 inline-flex items-center gap-1 rounded-md bg-black/60 px-2 py-0.5 text-[11px] text-slate-200 opacity-0 backdrop-blur-sm transition group-hover:opacity-100">
            <ZoomIn className="h-3 w-3" />
            放大预览
          </span>
        </button>

        {lightboxOpen && (
          <div
            className="fixed inset-0 z-50 flex items-center justify-center bg-black/85 p-6 backdrop-blur-sm"
            onClick={() => setLightboxOpen(false)}
          >
            <button
              type="button"
              onClick={() => setLightboxOpen(false)}
              className="absolute right-5 top-5 rounded-full bg-[#17212b] p-2 text-slate-300 hover:bg-[#22303c] hover:text-white"
              aria-label="Close preview"
            >
              <X className="h-5 w-5" />
            </button>
            {/* eslint-disable-next-line @next/next/no-img-element */}
            <img
              src={objectUrl}
              alt={artifactId}
              onClick={(e) => e.stopPropagation()}
              className="max-h-[90vh] max-w-[92vw] rounded-xl border border-[#22303c] object-contain shadow-2xl"
            />
          </div>
        )}
      </>
    );
  }

  return (
    <a
      href={objectUrl}
      download={artifactId}
      className="mt-1.5 inline-flex items-center gap-1.5 rounded-lg border border-[#22303c] bg-[#131e2a] px-2.5 py-1 text-xs text-[#6ab2f2] hover:border-[#5288c1]/60"
    >
      <FileText className="h-3.5 w-3.5" />
      <span>{artifactId}</span>
    </a>
  );
}
