# Dockerfile - Tevet-7 Frontend (Next.js 16, standalone output)
#
# Build:
#   docker build -t tevet7-frontend .
#
# Run:
#   docker run -p 3000:3000 \
#     --env BACKEND_URL=http://tevet7-backend:8001 \
#     --env NEXTAUTH_SECRET=... --env NEXTAUTH_URL=http://localhost:3000 \
#     tevet7-frontend
#
# The project is managed with bun (bun.lock, `bun` in the start script), so
# the image uses bun too. The previous image ran `npm install` against a
# bun.lock and started `bun` without installing it, so it never booted.

FROM oven/bun:1 AS build
WORKDIR /app
COPY package.json bun.lock ./
RUN bun install --frozen-lockfile
COPY . .
# `build` also copies .next/static and public/ into .next/standalone.
RUN bun run build

FROM oven/bun:1-slim AS run
WORKDIR /app
ENV NODE_ENV=production \
    HOSTNAME=0.0.0.0 \
    PORT=3000
COPY --from=build /app/.next/standalone ./
EXPOSE 3000
CMD ["bun", "server.js"]
