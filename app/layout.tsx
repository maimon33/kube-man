import type { Metadata, Viewport } from "next";
import { Geist, Geist_Mono } from "next/font/google";
import { headers } from "next/headers";
import "./globals.css";

const geistSans = Geist({ variable: "--font-geist-sans", subsets: ["latin"] });
const geistMono = Geist_Mono({ variable: "--font-geist-mono", subsets: ["latin"] });

// vinext renders only width/scale and theme color from this; ConsoleApp adds
// viewport-fit and interactive-widget to the meta tag at runtime.
export const viewport: Viewport = { width: "device-width", initialScale: 1, themeColor: "#fbfcfa" };

export async function generateMetadata(): Promise<Metadata> {
  const requestHeaders = await headers();
  const host = requestHeaders.get("x-forwarded-host") ?? requestHeaders.get("host") ?? "localhost:3000";
  const protocol = requestHeaders.get("x-forwarded-proto") ?? (host.startsWith("localhost") ? "http" : "https");
  const origin = `${protocol}://${host}`;
  return {
    title: "KubeMan Console",
    description: "Operate Kubernetes with one clear view of resources, commands, traffic and events.",
    icons: { icon: "/favicon.svg", shortcut: "/favicon.svg" },
    openGraph: {
      title: "KubeMan",
      description: "One console. Every cluster signal.",
      images: [{ url: `${origin}/og.png`, width: 1536, height: 1024, alt: "KubeMan Kubernetes operations console" }],
    },
    twitter: { card: "summary_large_image", title: "KubeMan", description: "One console. Every cluster signal.", images: [`${origin}/og.png`] },
  };
}

export default function RootLayout({ children }: Readonly<{ children: React.ReactNode }>) {
  return (
    <html lang="en">
      <body className={`${geistSans.variable} ${geistMono.variable}`}>{children}</body>
    </html>
  );
}
