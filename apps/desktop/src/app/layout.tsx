import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "Piro-bot",
  description: "Lightweight desktop client for Piro-bot",
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html lang="zh-CN" className="dark">
      <body className="h-screen w-screen overflow-hidden bg-[#0e1621] text-[#f1f5f9]">
        {children}
      </body>
    </html>
  );
}
