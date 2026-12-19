# syntax=docker/dockerfile:1.19
# Portable production image of the web app: the built client and server/node.ts, which runs the Cloudflare Worker's own
# request handler on Node. Build from the repository root, see web/docs/container.md:
#   docker build --secret id=GH_PACKAGES_TOKEN,env=GH_PACKAGES_TOKEN -t agentflow-web web

# The output is the same for every architecture, so it is always built on the build machine's own.
FROM --platform=$BUILDPLATFORM node:24.22.3-slim@sha256:873f586f3794f52281bd039bf02c048a0be08fde619338f9941bad1eb6b34530 AS build

WORKDIR /app
RUN corepack enable pnpm
COPY package.json pnpm-lock.yaml .npmrc ./
# The token exists only as an environment variable of this one command. Never pass it as ARG or ENV. Package scripts
# never run here, so none can read it; run one that is needed in a later step without the token.
RUN --mount=type=secret,id=GH_PACKAGES_TOKEN,env=GH_PACKAGES_TOKEN,required=true \
    pnpm install --frozen-lockfile --ignore-scripts
COPY . .
RUN node scripts/ci/acorn-release.mjs --lockfile && pnpm build:node

FROM node:24.22.3-alpine@sha256:116b800c3754b440ee0aa3ed2f20f5bf3d99a554bfd9adeea09ea8017f6e85f5

ENV NODE_ENV=production PORT=8080
WORKDIR /app
# Owned by root, so the server cannot change what it serves.
COPY --from=build /app/dist/node ./
USER 1000:1000
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --start-interval=1s \
    CMD ["node", "-e", "fetch(`http://127.0.0.1:${process.env.PORT}/healthz`).then(r => process.exit(r.ok ? 0 : 1), () => process.exit(1))"]
CMD ["node", "server/node.mjs"]
