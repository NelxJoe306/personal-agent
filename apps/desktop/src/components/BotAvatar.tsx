"use client";

import React, { useEffect, useState } from "react";
import { Star } from "lucide-react";
import { fetchArtifactBlob } from "@/lib/api";
import type { BotAvatarShape, ConnectionInfo } from "@/lib/types";

const avatarCache = new Map<string, string>();
const avatarInFlight = new Map<string, Promise<string | null>>();

function loadAvatarUrl(conn: ConnectionInfo, artifactId: string, cacheKey: string): Promise<string | null> {
  const existing = avatarCache.get(cacheKey);
  if (existing) {
    return Promise.resolve(existing);
  }
  const pending = avatarInFlight.get(cacheKey);
  if (pending) {
    return pending;
  }
  const req = fetchArtifactBlob(conn, artifactId)
    .then(({ blob }) => {
      const already = avatarCache.get(cacheKey);
      if (already) return already;
      const created = URL.createObjectURL(blob);
      avatarCache.set(cacheKey, created);
      return created;
    })
    .catch(() => null)
    .finally(() => {
      avatarInFlight.delete(cacheKey);
    });
  avatarInFlight.set(cacheKey, req);
  return req;
}

function useAvatarUrl(conn: ConnectionInfo | null, artifactId?: string): string | null {
  const cacheKey = conn && artifactId ? `${conn.url}|${artifactId}` : "";
  const [url, setUrl] = useState<string | null>(() => (cacheKey ? avatarCache.get(cacheKey) || null : null));

  useEffect(() => {
    if (!conn || !artifactId) {
      setUrl(null);
      return;
    }
    const existing = avatarCache.get(cacheKey);
    if (existing) {
      setUrl(existing);
      return;
    }
    let active = true;
    void loadAvatarUrl(conn, artifactId, cacheKey).then((resolved) => {
      if (active) setUrl(resolved);
    });
    return () => {
      active = false;
    };
  }, [conn, artifactId, cacheKey]);

  return url;
}

export const BOT_AVATAR_SHAPES: { id: BotAvatarShape; label: string }[] = [
  { id: "cloud", label: "云朵" },
  { id: "clover", label: "四叶" },
  { id: "heart", label: "爱心" },
  { id: "pumpkin", label: "南瓜" },
  { id: "hex", label: "六边" },
  { id: "blob", label: "水滴" },
  { id: "stone", label: "方石" },
];

export const BOT_AVATAR_COLORS = [
  "#111827",
  "#10b981",
  "#ef4444",
  "#f97316",
  "#8b5cf6",
  "#14b8a6",
  "#3b82f6",
  "#64748b",
];

function renderShapePath(shape: BotAvatarShape): React.ReactNode {
  switch (shape) {
    case "cloud":
      return (
        <path d="M18 39c-6 0-10-4.2-10-9.6 0-4.4 2.8-8.1 6.8-9.2C16.3 13.5 22 9.5 28.5 10.5c5.8.9 10.1 5.6 10.5 11.4 2.9 1.6 4.8 4.7 4.8 8.3 0 5.3-4.2 8.8-9.5 8.8H18Z" />
      );
    case "heart":
      return (
        <path d="M26 42.5C15.5 35.8 8.5 29.2 8.5 20.5c0-5.8 4.4-10.2 10-10.2 3.4 0 6.3 1.7 7.5 4.1 1.2-2.4 4.1-4.1 7.5-4.1 5.6 0 10 4.4 10 10.2 0 8.7-7 15.3-17.5 22Z" />
      );
    case "pumpkin":
      return (
        <>
          <path d="M25.5 11.5c.8-2.8 2.6-4.2 4.6-4.2 1 0 1.8.8 1.5 1.8-.4 1.2-1.4 2-2.2 3" stroke="currentColor" strokeWidth="3.2" strokeLinecap="round" fill="none" />
          <ellipse cx="26" cy="27.5" rx="17" ry="14" />
        </>
      );
    case "hex":
      return (
        <path d="M22.5 8.8c2.2-1.2 4.8-1.2 7 0l11 6.4c2.2 1.3 3.5 3.6 3.5 6.1v11.4c0 2.5-1.3 4.8-3.5 6.1l-11 6.4c-2.2 1.2-4.8 1.2-7 0l-11-6.4C9.3 37.5 8 35.2 8 32.7V21.3c0-2.5 1.3-4.8 3.5-6.1l11-6.4Z" />
      );
    case "clover":
      return (
        <path d="M26 7.5c4.6 0 8.2 3.3 8.2 7.4 0 1.4-.4 2.7-1.1 3.8 1.1-.7 2.4-1.1 3.8-1.1 4.1 0 7.6 3.6 7.6 8.4s-3.5 8.4-7.6 8.4c-1.4 0-2.7-.4-3.8-1.1.7 1.1 1.1 2.4 1.1 3.8 0 4.1-3.6 7.4-8.2 7.4s-8.2-3.3-8.2-7.4c0-1.4.4-2.7 1.1-3.8-1.1.7-2.4 1.1-3.8 1.1-4.1 0-7.6-3.6-7.6-8.4s3.5-8.4 7.6-8.4c1.4 0 2.7.4 3.8 1.1-.7-1.1-1.1-2.4-1.1-3.8 0-4.1 3.6-7.4 8.2-7.4Z" />
      );
    case "stone":
      return (
        <path d="M16 11.5c3.5-2.6 15.5-2.8 19.6.2 4.2 3 7.6 13.8 6.4 20.6-1.2 6.8-6.4 11.2-15.6 11.2-9.2 0-16.4-4-17.6-11.2-1.2-7.2 3.7-18.2 7.2-20.8Z" />
      );
    case "blob":
    default:
      return (
        <path d="M13.5 17.5C17 10.5 28 8 35.5 12.2c7.5 4.2 9.5 14 6.2 21.8-3.3 7.8-14.5 10.8-23.2 8-8.7-2.8-8.5-17.5-5-24.5Z" />
      );
  }
}

interface BotAvatarProps {
  conn: ConnectionInfo | null;
  shape: BotAvatarShape;
  color: string;
  artifactId?: string;
  size?: number;
  pinned?: boolean;
  name?: string;
}

export function BotAvatar({
  conn,
  shape,
  color,
  artifactId,
  size = 38,
  pinned = false,
  name = "Bot",
}: BotAvatarProps) {
  const customUrl = useAvatarUrl(conn, artifactId);
  const needsRing = color.toLowerCase() === "#111827" || color.toLowerCase() === "#0f172a";

  return (
    <div
      className="relative inline-flex shrink-0 items-center justify-center select-none"
      style={{ width: size, height: size }}
    >
      {customUrl ? (
        // eslint-disable-next-line @next/next/no-img-element
        <img
          src={customUrl}
          alt={name}
          className="h-full w-full rounded-2xl object-cover ring-1 ring-white/15"
        />
      ) : (
        <svg
          viewBox="0 0 52 52"
          width={size}
          height={size}
          style={{ color }}
          className={needsRing ? "drop-shadow-[0_0_2px_rgba(255,255,255,0.22)]" : "drop-shadow-sm"}
        >
          <g fill="currentColor">{renderShapePath(shape)}</g>
          {/* Expressive twin pill eyes matching reference Bot characters */}
          <g fill="#f8fafc" transform="rotate(-10 26 26)">
            <rect x="23" y="21.5" width="3.3" height="8.2" rx="1.65" />
            <rect x="29.5" y="21.5" width="3.3" height="8.2" rx="1.65" />
          </g>
        </svg>
      )}

      {pinned && (
        <span className="absolute -bottom-0.5 -right-0.5 flex h-4 w-4 items-center justify-center rounded-full bg-amber-500 text-white shadow ring-2 ring-[var(--bg-sidebar)]">
          <Star className="h-2.5 w-2.5 fill-current" />
        </span>
      )}
    </div>
  );
}

interface UserAvatarProps {
  conn: ConnectionInfo | null;
  name: string;
  color?: string;
  artifactId?: string;
  size?: number;
}

export function UserAvatar({
  conn,
  name,
  color = "#2b5278",
  artifactId,
  size = 34,
}: UserAvatarProps) {
  const customUrl = useAvatarUrl(conn, artifactId);
  const initial = (name.trim() || "你").slice(0, 1).toUpperCase();

  return (
    <div
      className="relative inline-flex shrink-0 items-center justify-center overflow-hidden rounded-full font-semibold text-white ring-1 ring-white/15 select-none"
      style={{
        width: size,
        height: size,
        backgroundColor: customUrl ? "#0f1923" : color,
        fontSize: Math.max(12, Math.round(size * 0.42)),
      }}
    >
      {customUrl ? (
        // eslint-disable-next-line @next/next/no-img-element
        <img src={customUrl} alt={name} className="h-full w-full object-cover" />
      ) : (
        <span>{initial}</span>
      )}
    </div>
  );
}
