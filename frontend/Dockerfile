# ==============================================================================
# YouTube Clipping Intelligence - Next.js 15 Studio Workspace
# Multi-stage production build for maximum speed and small image footprint
# ==============================================================================

# --- Stage 1: Dependencies ---
FROM node:20-alpine AS deps
RUN apk add --no-cache libc6-compat
WORKDIR /app

# Copy dependency specifications
COPY package.json pnpm-lock.yaml* package-lock.json* ./

# Install dependencies cleanly
RUN \
  if [ -f package-lock.json ]; then npm ci --legacy-peer-deps; \
  elif [ -f pnpm-lock.yaml ]; then corepack enable pnpm && pnpm i --frozen-lockfile; \
  else npm install --legacy-peer-deps; \
  fi

# --- Stage 2: Builder ---
FROM node:20-alpine AS builder
WORKDIR /app
COPY --from=deps /app/node_modules ./node_modules
COPY . .

# Environment variables for build
ENV NEXT_TELEMETRY_DISABLED=1
ENV NODE_ENV=production
# Build a Next server (not the static export) so /api/v1, /clips and /assets proxy to the studio.
ENV NEXT_SERVER=true
ENV FASTAPI_BACKEND_URL=http://studio:8000

# Build Next.js production bundle
RUN npm run build

# --- Stage 3: Runner ---
FROM node:20-alpine AS runner
WORKDIR /app

ENV NODE_ENV=production
ENV NEXT_TELEMETRY_DISABLED=1
ENV NEXT_SERVER=true
ENV PORT=3600
ENV HOSTNAME="0.0.0.0"
ENV FASTAPI_BACKEND_URL=http://studio:8000

# Non-root user for container security
RUN addgroup --system --gid 1001 nodejs && \
    adduser --system --uid 1001 nextjs

# Copy public assets and production build
COPY --from=builder /app/public ./public
COPY --from=builder --chown=nextjs:nodejs /app/.next ./.next
COPY --from=builder /app/node_modules ./node_modules
COPY --from=builder /app/package.json ./package.json
COPY --from=builder /app/next.config.mjs ./next.config.mjs

USER nextjs

EXPOSE 3600

CMD ["npx", "next", "start", "-p", "3600", "-H", "0.0.0.0"]
