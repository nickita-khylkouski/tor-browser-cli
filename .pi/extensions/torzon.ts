import { Type } from "typebox";
import { defineTool, type ExtensionAPI } from "@mariozechner/pi-coding-agent";
import { fileURLToPath } from "node:url";

const repo = fileURLToPath(new URL("../..", import.meta.url));
const script = `${repo}/demos/torzon_tool.py`;
const uv = process.env.UV_BIN || "uv";

function challengeTool(pi: ExtensionAPI, name: string, label: string, description: string, command: string) {
  return defineTool({
    name,
    label,
    description,
    parameters: Type.Object({}),
    async execute(_toolCallId, _params, signal, onUpdate) {
      onUpdate({ content: [{ type: "text", text: `${label} is running in the visible Tor Browser...` }] });
      const result = await pi.exec(uv, ["run", "--with", "pillow", "--no-project", "python", script, command],
        { cwd: repo, signal, timeout: 600_000 });
      const output = [result.stdout.trim(), result.stderr.trim()].filter(Boolean).join("\n");
      return {
        content: [{ type: "text", text: `${output}\nExit code: ${result.code}` }],
        details: { command, exitCode: result.code },
        isError: result.code !== 0,
      };
    },
  });
}

export default function (pi: ExtensionAPI) {
  pi.registerCommand("torzon-tools", {
    description: "Show the available TorZon challenge tools",
    handler: async (_args, ctx) => {
      ctx.ui.notify("Available tools: solve_entry, solve_login_captcha", "info");
    },
  });
  pi.registerTool(challengeTool(
    pi,
    "solve_entry", "Solve entry",
    "Solve the six-box entry challenge in the current visible Tor Browser tab and verify that the login page appears.",
    "solve-entry",
  ));
  pi.registerTool(challengeTool(
    pi,
    "solve_login_captcha", "Solve login captcha",
    "Read the captcha image on the login page and fill its Captcha field. Never submit the login form.",
    "solve-login-captcha",
  ));
}
