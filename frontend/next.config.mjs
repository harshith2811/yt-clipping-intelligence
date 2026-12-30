import path from 'path';
import { fileURLToPath } from 'url';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

/** @type {import('next').NextConfig} */
const FASTAPI_URL = process.env.FASTAPI_BACKEND_URL || 'http://127.0.0.1:8000';
const OMNIPOST_URL = process.env.OMNIPOST_BACKEND_URL || 'http://127.0.0.1:3000';
// `next build` exports a static site (for the Render static site) unless NEXT_SERVER=true,
// which builds a normal Next server that proxies the API (used by frontend/Dockerfile).
const isServer = process.env.NEXT_SERVER === 'true';
const isProd = !isServer && (process.env.NODE_ENV === 'production' || process.env.NEXT_EXPORT === 'true');

const nextConfig = {
  // Support static export for Render while retaining local dev proxy rewrites
  output: isProd ? 'export' : undefined,
  reactStrictMode: true,
  poweredByHeader: false,
  outputFileTracingRoot: __dirname,
  images: {
    unoptimized: true,
    remotePatterns: [
      {
        protocol: 'https',
        hostname: '**.ytimg.com',
      },
    ],
  },
  ...(isProd
    ? {}
    : {
        async rewrites() {
          return [
            {
              source: '/api/v1/:path*',
              destination: `${FASTAPI_URL}/api/v1/:path*`,
            },
            {
              source: '/clips/:path*',
              destination: `${FASTAPI_URL}/clips/:path*`,
            },
            {
              source: '/assets/:path*',
              destination: `${FASTAPI_URL}/assets/:path*`,
            },
            {
              source: '/api/omnipost/:path*',
              destination: `${OMNIPOST_URL}/api/:path*`,
            },
          ];
        },
      }),
};

export default nextConfig;
