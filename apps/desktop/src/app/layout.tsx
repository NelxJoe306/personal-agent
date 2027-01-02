import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "Piro-bot",
  description: "Lightweight desktop client for Piro-bot",
};

const THEME_BOOTSTRAP_SCRIPT = `
(function () {
  try {
    var raw = window.localStorage.getItem("pa_desktop_prefs_v1");
    var prefs = raw ? JSON.parse(raw) : {};
    var themePref = prefs.theme === "light" || prefs.theme === "system" ? prefs.theme : "dark";
    var prefersDark = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
    var resolved = themePref === "system" ? (prefersDark ? "dark" : "light") : themePref;
    var root = document.documentElement;
    root.dataset.theme = resolved;
    if (resolved === "dark") { root.classList.add("dark"); } else { root.classList.remove("dark"); }
    var scaleMap = { compact: 0.93, default: 1, comfortable: 1.08 };
    var scale = scaleMap[prefs.fontScale] || 1;
    root.style.setProperty("--font-scale", String(scale));
  } catch (e) {}
})();
`;

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html lang="zh-CN" className="dark" data-theme="dark" suppressHydrationWarning>
      <head>
        <script dangerouslySetInnerHTML={{ __html: THEME_BOOTSTRAP_SCRIPT }} />
      </head>
      <body className="h-screen w-screen overflow-hidden bg-[var(--bg-canvas)] text-[var(--text-primary)]">
        {children}
      </body>
    </html>
  );
}
