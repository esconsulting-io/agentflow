#!/usr/bin/env node
process.env.HOST ||= "127.0.0.1";
await import("./server/node.mjs");
