export type ThemePreference = "dark" | "light" | "system";
export type ResolvedTheme = "dark" | "light";
export type FontScale = "compact" | "default" | "comfortable";

export interface DesktopPreferences {
  theme: ThemePreference;
  fontScale: FontScale;
  sidebarCollapsed: boolean;
}

export const PREFERENCES_STORAGE_KEY = "pa_desktop_prefs_v1";

export const DEFAULT_PREFERENCES: DesktopPreferences = {
  theme: "dark",
  fontScale: "default",
  sidebarCollapsed: false,
};

export const FONT_SCALE_VALUES: Record<FontScale, number> = {
  compact: 0.93,
  default: 1,
  comfortable: 1.08,
};

const VALID_THEMES = new Set<ThemePreference>(["dark", "light", "system"]);
const VALID_FONT_SCALES = new Set<FontScale>(["compact", "default", "comfortable"]);

export function parsePreferences(raw: string | null): DesktopPreferences {
  if (!raw) return { ...DEFAULT_PREFERENCES };
  try {
    const parsed = JSON.parse(raw) as Partial<DesktopPreferences> | null;
    if (!parsed || typeof parsed !== "object") {
      return { ...DEFAULT_PREFERENCES };
    }
    const theme = VALID_THEMES.has(parsed.theme as ThemePreference)
      ? (parsed.theme as ThemePreference)
      : DEFAULT_PREFERENCES.theme;
    const fontScale = VALID_FONT_SCALES.has(parsed.fontScale as FontScale)
      ? (parsed.fontScale as FontScale)
      : DEFAULT_PREFERENCES.fontScale;
    const sidebarCollapsed =
      typeof parsed.sidebarCollapsed === "boolean"
        ? parsed.sidebarCollapsed
        : DEFAULT_PREFERENCES.sidebarCollapsed;
    return { theme, fontScale, sidebarCollapsed };
  } catch {
    return { ...DEFAULT_PREFERENCES };
  }
}

export function resolveTheme(
  pref: ThemePreference,
  systemPrefersDark: boolean
): ResolvedTheme {
  if (pref === "system") {
    return systemPrefersDark ? "dark" : "light";
  }
  return pref;
}

export function nextThemePreference(pref: ThemePreference): ThemePreference {
  if (pref === "dark") return "light";
  if (pref === "light") return "system";
  return "dark";
}

export function applyPreferencesToDocument(
  prefs: DesktopPreferences,
  systemPrefersDark: boolean
): ResolvedTheme {
  const resolved = resolveTheme(prefs.theme, systemPrefersDark);
  if (typeof document !== "undefined") {
    const root = document.documentElement;
    root.dataset.theme = resolved;
    if (resolved === "dark") {
      root.classList.add("dark");
    } else {
      root.classList.remove("dark");
    }
    const scale = FONT_SCALE_VALUES[prefs.fontScale] ?? 1;
    root.style.setProperty("--font-scale", String(scale));
  }
  if (typeof window !== "undefined") {
    window.paDesktop?.setTitleBarTheme?.(resolved);
  }
  return resolved;
}

export function loadPreferences(): DesktopPreferences {
  if (typeof window === "undefined") return { ...DEFAULT_PREFERENCES };
  try {
    return parsePreferences(window.localStorage.getItem(PREFERENCES_STORAGE_KEY));
  } catch {
    return { ...DEFAULT_PREFERENCES };
  }
}

export function savePreferences(prefs: DesktopPreferences): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(PREFERENCES_STORAGE_KEY, JSON.stringify(prefs));
  } catch {
    // ignore private-mode / quota errors
  }
}
