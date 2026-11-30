import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "Personal Agent",
  description: "Lightweight Telegram-style desktop client for Personal Agent",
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
