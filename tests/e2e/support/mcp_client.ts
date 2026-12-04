import { spawn, type ChildProcessWithoutNullStreams } from "node:child_process";
import path from "node:path";

import { GATEWAY_URL, KIRO_APP_NAME, KIRO_APP_SECRET, ROOT, RUN_DIR } from "./env";

interface JsonRpcMessage {
  jsonrpc: "2.0";
  id?: number;
  method?: string;
  result?: unknown;
  error?: { code: number; message: string };
}

export interface ToolResult {
  isError?: boolean;
  content: { type: string; text?: string }[];
  structuredContent?: unknown;
}

/**
 * A minimal MCP client over stdio: newline-delimited JSON-RPC 2.0 against the real
 * `python -m mcp_server.server` process, which shares the e2e database and scripted gateway.
 */
export class McpClient {
  private readonly child: ChildProcessWithoutNullStreams;
  private readonly pending = new Map<
    number,
    { resolve: (value: unknown) => void; reject: (reason: Error) => void }
  >();
  private buffer = "";
  private nextId = 1;
  private stderr = "";

  constructor() {
    const python = process.env.E2E_PYTHON ?? "python";
    this.child = spawn(python, ["-m", "mcp_server.server"], {
      cwd: ROOT,
      stdio: ["pipe", "pipe", "pipe"],
      env: {
        PATH: process.env.PATH ?? "",
        HOME: process.env.HOME ?? "",
        PYTHONPATH: ROOT,
        AGENTFORGE_DATABASE_URL: `sqlite+aiosqlite:///${path.join(RUN_DIR, "agentforge.db")}`,
        AGENTFORGE_KIRO_GATEWAY_URL: GATEWAY_URL,
        KIROCREW_APP_NAME: KIRO_APP_NAME,
        KIROCREW_PROXY_SECRET: KIRO_APP_SECRET,
        AGENTFORGE_REPO_ROOT: path.join(RUN_DIR, "repo"),
      },
    });
    this.child.stdout.setEncoding("utf-8");
    this.child.stdout.on("data", (chunk: string) => this.onData(chunk));
    this.child.stderr.setEncoding("utf-8");
    this.child.stderr.on("data", (chunk: string) => {
      this.stderr += chunk;
    });
    this.child.on("exit", (code) => {
      for (const { reject } of this.pending.values()) {
        reject(new Error(`mcp server exited with code ${String(code)}: ${this.stderr.slice(-500)}`));
      }
      this.pending.clear();
    });
  }

  private onData(chunk: string): void {
    this.buffer += chunk;
    let newline = this.buffer.indexOf("\n");
    while (newline >= 0) {
      const line = this.buffer.slice(0, newline).trim();
      this.buffer = this.buffer.slice(newline + 1);
      if (line !== "") {
        this.onMessage(JSON.parse(line) as JsonRpcMessage);
      }
      newline = this.buffer.indexOf("\n");
    }
  }

  private onMessage(message: JsonRpcMessage): void {
    if (message.id === undefined || message.method !== undefined) {
      return; // a server-initiated request or notification; the smoke test needs none
    }
    const waiter = this.pending.get(message.id);
    if (!waiter) {
      return;
    }
    this.pending.delete(message.id);
    if (message.error) {
      waiter.reject(new Error(`${String(message.error.code)} ${message.error.message}`));
    } else {
      waiter.resolve(message.result);
    }
  }

  request(method: string, params: Record<string, unknown> = {}, timeoutMs = 30_000): Promise<unknown> {
    const id = this.nextId++;
    const promise = new Promise<unknown>((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error(`mcp request ${method} timed out. stderr: ${this.stderr.slice(-500)}`));
      }, timeoutMs);
      this.pending.set(id, {
        resolve: (value) => {
          clearTimeout(timer);
          resolve(value);
        },
        reject: (reason) => {
          clearTimeout(timer);
          reject(reason);
        },
      });
    });
    this.child.stdin.write(`${JSON.stringify({ jsonrpc: "2.0", id, method, params })}\n`);
    return promise;
  }

  notify(method: string, params: Record<string, unknown> = {}): void {
    this.child.stdin.write(`${JSON.stringify({ jsonrpc: "2.0", method, params })}\n`);
  }

  async initialize(): Promise<{ serverInfo: { name: string }; capabilities: Record<string, unknown> }> {
    const result = (await this.request("initialize", {
      protocolVersion: "2024-11-05",
      capabilities: {},
      clientInfo: { name: "agentforge-e2e", version: "0.1.0" },
    })) as { serverInfo: { name: string }; capabilities: Record<string, unknown> };
    this.notify("notifications/initialized");
    return result;
  }

  async listTools(): Promise<{ name: string; description?: string }[]> {
    const result = (await this.request("tools/list")) as {
      tools: { name: string; description?: string }[];
    };
    return result.tools;
  }

  async callTool(name: string, args: Record<string, unknown>): Promise<ToolResult> {
    return (await this.request("tools/call", { name, arguments: args })) as ToolResult;
  }

  close(): void {
    this.child.stdin.end();
    this.child.kill();
  }
}

/** Decode a tool result into plain JSON whether the server used structured or text content. */
export function toolJson(result: ToolResult): unknown {
  const structured = result.structuredContent;
  if (structured !== undefined && structured !== null) {
    const keys = Object.keys(structured as Record<string, unknown>);
    if (keys.length === 1 && keys[0] === "result") {
      return (structured as { result: unknown }).result;
    }
    return structured;
  }
  const texts = result.content.filter((c) => c.type === "text").map((c) => c.text ?? "");
  if (texts.length === 1) {
    return JSON.parse(texts[0] ?? "null") as unknown;
  }
  return texts.map((t) => JSON.parse(t) as unknown);
}
