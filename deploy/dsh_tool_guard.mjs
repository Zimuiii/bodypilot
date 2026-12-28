import fs from "node:fs";
import os from "node:os";
import path from "node:path";

export const name = "bodypilot-tool-guard";
export const inject = ["tools"];

const CASE_INSENSITIVE_FS = process.platform === "darwin" || process.platform === "win32";

const SHELL_OR_EXEC_TOOLS = new Set([
  "bash",
  "pwsh",
  "shell",
  "run_command",
  "run_code",
  "apply_patch",
  "jobs",
  "subagent",
  "subagent_fork",
  "send_message",
  "workflow",
  "working_directory",
  "cd",
  "chdir",
]);

const PROPOSAL_ONLY_BLOCKED_EXACT = new Set([
  "mcp__zeppbridge__publish_training_plan",
  "mcp__caldav-mcp__create_event",
  "mcp__caldav-mcp__update_event",
  "mcp__caldav-mcp__delete_event",
  "mcp__caldav_mcp__create_event",
  "mcp__caldav_mcp__update_event",
  "mcp__caldav_mcp__delete_event",
]);

const PROPOSAL_ONLY_BLOCKED_PATTERNS = [
  /publish_training_plan/i,
  /^mcp__.*caldav.*__(create|update|delete|put|post|remove|modify)/i,
];

const USER_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._-]*$/;
const SPILL_DIR_RE = /^dsh-spill-[A-Za-z0-9]{6}$/i;
const SENSITIVE_PATTERN_RE =
  /(^|[\\/])(\.env(\.[^\\/]*)?|\.credentials\.yaml|credentials\.json|profile\.yaml|dsh_mcp\.patch[^\\/]*|mcp_config\.json|bodypilot\.db[^\\/]*)$/i;
const ALLOWED_USER_SEARCH_SUBDIRS = new Set(["memory", "reports", "uploads"]);
const FORBIDDEN_WRITE_SUBDIRS = new Set(["profile.yaml", "zepp-data", "traces", "uploads"]);
const MAX_SYMLINK_HOPS = 16;

function normCmp(p) {
  return CASE_INSENSITIVE_FS ? p.toLowerCase() : p;
}

function isWithin(target, root) {
  const rel = path.relative(normCmp(root), normCmp(target));
  return rel === "" || (!rel.startsWith("..") && !path.isAbsolute(rel));
}

function relativeSegments(root, target) {
  const rel = path.relative(normCmp(root), normCmp(target));
  if (rel.startsWith("..") || path.isAbsolute(rel)) {
    return null;
  }
  return rel === "" ? [] : rel.split(path.sep);
}

function isRealpathUnresolvableError(err) {
  const code = err?.code;
  return code === "ENOENT" || code === "ENOTDIR";
}

/**
 * Synchronously resolve a target path to its canonical physical location,
 * following both existing and dangling symlinks while handling non-existent
 * leaf segments. Returns null if the input is invalid or loops.
 */
export function resolveCanonicalPath(rawPath, workspaceRoot, hops = 0) {
  if (typeof rawPath !== "string" || rawPath.trim() === "" || rawPath.includes("\0")) {
    return null;
  }
  if (hops > MAX_SYMLINK_HOPS) {
    return null;
  }
  const abs = path.resolve(workspaceRoot, rawPath);
  const tail = [];
  let current = abs;

  while (true) {
    try {
      const real = fs.realpathSync(current);
      return tail.length === 0 ? real : path.join(real, ...tail.reverse());
    } catch (err) {
      if (!isRealpathUnresolvableError(err)) {
        return null;
      }
      // Detect dangling symlinks at `current` so they cannot bypass confinement.
      try {
        const st = fs.lstatSync(current);
        if (st.isSymbolicLink()) {
          const linkTarget = fs.readlinkSync(current);
          const resolvedLink = path.resolve(path.dirname(current), linkTarget);
          const nextRaw =
            tail.length === 0 ? resolvedLink : path.join(resolvedLink, ...tail.reverse());
          return resolveCanonicalPath(nextRaw, workspaceRoot, hops + 1);
        }
      } catch {
        // `current` does not exist yet; step up to its parent directory.
      }
      const parent = path.dirname(current);
      if (parent === current) {
        return tail.length === 0 ? current : path.join(current, ...tail.reverse());
      }
      tail.push(path.basename(current));
      current = parent;
    }
  }
}

function isSpillTempPath(target, realTmpDir) {
  if (!realTmpDir || !isWithin(target, realTmpDir)) {
    return false;
  }
  const parts = relativeSegments(realTmpDir, target);
  if (!parts || parts.length === 0) {
    return false;
  }
  return SPILL_DIR_RE.test(parts[0]);
}

function isSensitivePath(target, realWorkspace, userId, realDshHome) {
  const base = path.basename(target).toLowerCase();

  // Protect .env files (keep .env.example / .env.sample readable)
  if (
    base === ".env" ||
    (base.startsWith(".env.") && base !== ".env.example" && base !== ".env.sample")
  ) {
    return true;
  }
  if (base === ".credentials.yaml" || base === "credentials.json" || base === "mcp_config.json") {
    return true;
  }
  // Protect live MCP patch configs containing CalDAV passwords (allow *.example.yml)
  if (base.startsWith("dsh_mcp.patch") && !base.endsWith(".example.yml")) {
    return true;
  }

  // Protect workspace state/ (SQLite bodypilot.db + isolated dsh-home) and active DSH_HOME
  const stateDir = path.join(realWorkspace, "state");
  if (isWithin(target, stateDir)) {
    return true;
  }
  if (realDshHome && isWithin(target, realDshHome)) {
    return true;
  }

  // Protect user profile secrets, Zepp credentials, and cross-user isolation
  const usersDir = path.join(realWorkspace, "users");
  const userParts = relativeSegments(usersDir, target);
  if (userParts && userParts.length > 0) {
    const targetUser = userParts[0];
    const subFirst = (userParts[1] || "").toLowerCase();
    if (subFirst === "profile.yaml" || subFirst === "zepp-data") {
      return true;
    }
    if (userId && targetUser && normCmp(targetUser) !== normCmp(userId)) {
      return true;
    }
  }

  return false;
}

function isForbiddenWriteSubpath(target, realWorkspace) {
  const usersDir = path.join(realWorkspace, "users");
  const parts = relativeSegments(usersDir, target);
  if (!parts || parts.length < 2) {
    return true;
  }
  const sub = parts[1].toLowerCase();
  return FORBIDDEN_WRITE_SUBDIRS.has(sub);
}

function isAllowedSearchTarget(target, realWorkspace, userId, toolName, realDshHome) {
  if (!isWithin(target, realWorkspace)) {
    return false;
  }
  if (isSensitivePath(target, realWorkspace, userId, realDshHome)) {
    return false;
  }

  // Allow recursive search inside .agents/skills
  const skillsDir = path.join(realWorkspace, ".agents", "skills");
  if (isWithin(target, skillsDir)) {
    return true;
  }

  // Allow recursive search strictly inside users/<user_id>/{memory,reports,uploads}
  const usersDir = path.join(realWorkspace, "users");
  const userParts = relativeSegments(usersDir, target);
  if (userParts && userParts.length >= 2) {
    const targetUser = userParts[0];
    const sub = userParts[1].toLowerCase();
    if (
      ALLOWED_USER_SEARCH_SUBDIRS.has(sub) &&
      (!userId || normCmp(targetUser) === normCmp(userId))
    ) {
      return true;
    }
    return false;
  }

  // For grep only, allow searching a single non-sensitive regular file (e.g. AGENTS.md)
  if (toolName === "grep") {
    try {
      return fs.lstatSync(target).isFile();
    } catch {
      return false;
    }
  }

  return false;
}

function isBlockedShellTool(toolName) {
  const lower = toolName.toLowerCase();
  return (
    SHELL_OR_EXEC_TOOLS.has(lower) ||
    lower.startsWith("job_") ||
    lower.startsWith("bash_") ||
    lower.startsWith("pwsh_")
  );
}

function isBlockedProposalTool(toolName) {
  if (PROPOSAL_ONLY_BLOCKED_EXACT.has(toolName)) {
    return true;
  }
  return PROPOSAL_ONLY_BLOCKED_PATTERNS.some((re) => re.test(toolName));
}

export function createToolGuard(env = process.env) {
  const rawWorkspace = env.BODYPILOT_DSH_WORKSPACE_ROOT || process.cwd();
  const realWorkspace =
    resolveCanonicalPath(rawWorkspace, rawWorkspace) || path.resolve(rawWorkspace);
  const mode = (env.BODYPILOT_DSH_MODE || "interactive").trim().toLowerCase();
  const rawUserId = (env.BODYPILOT_DSH_USER_ID || "").trim();
  const invalidUserId = rawUserId !== "" && !USER_ID_RE.test(rawUserId);
  const userId = !invalidUserId ? rawUserId : "";
  const allowedWriteRoot = userId
    ? path.join(realWorkspace, "users", userId)
    : path.join(realWorkspace, "users");
  const realTmpDir = resolveCanonicalPath(os.tmpdir(), os.tmpdir());
  const rawDshHome = (env.DSH_HOME || "").trim();
  const realDshHome = rawDshHome ? resolveCanonicalPath(rawDshHome, realWorkspace) : null;

  return function bodypilotToolGuard(exec) {
    const toolName = typeof exec?.name === "string" ? exec.name : "";
    const args = exec?.arguments && typeof exec.arguments === "object" ? exec.arguments : {};

    if (!toolName) {
      return "BodyPilot guard denied unnamed tool invocation";
    }

    // 1. Always deny shell / arbitrary command / patch / subagent / cwd-mutation tools
    if (isBlockedShellTool(toolName)) {
      return `BodyPilot guard: tool "${toolName}" is prohibited`;
    }

    // 2. Hard-block watch publish & calendar write MCP tools in proposal_only mode
    if (mode === "proposal_only" && isBlockedProposalTool(toolName)) {
      return `BodyPilot guard: tool "${toolName}" is blocked in proposal_only mode; draft a proposal block instead`;
    }

    // Fail closed if a malformed BODYPILOT_DSH_USER_ID was supplied
    if (invalidUserId && ["write", "edit", "read", "read_image", "glob", "grep"].includes(toolName)) {
      return "BodyPilot guard: invalid BODYPILOT_DSH_USER_ID; filesystem access denied";
    }

    // 3. Enforce strict user-scoped write confinement (also blocks /tmp and symlink escape)
    if (toolName === "write" || toolName === "edit") {
      if (args.sandbox_permissions === "danger-full-access") {
        return `BodyPilot guard: ${toolName} with danger-full-access sandbox escalation is prohibited`;
      }
      const rawPath = args.file_path ?? args.path;
      const target = resolveCanonicalPath(rawPath, realWorkspace);
      if (target === null) {
        return `BodyPilot guard: invalid file path for ${toolName}`;
      }
      if (!isWithin(target, allowedWriteRoot)) {
        return `BodyPilot guard: ${toolName} is restricted to ${allowedWriteRoot}`;
      }
      if (
        isForbiddenWriteSubpath(target, realWorkspace) ||
        isSensitivePath(target, realWorkspace, userId, realDshHome)
      ) {
        return `BodyPilot guard: ${toolName} cannot modify protected path "${rawPath}"`;
      }
      return undefined;
    }

    // 4. Protect secrets and cross-user data on file reads
    if (toolName === "read" || toolName === "read_image") {
      const rawPath = args.file_path ?? args.path;
      const target = resolveCanonicalPath(rawPath, realWorkspace);
      if (target === null) {
        return `BodyPilot guard: invalid file path for ${toolName}`;
      }
      const inWorkspace = isWithin(target, realWorkspace);
      const inSpill = toolName === "read" && isSpillTempPath(target, realTmpDir);
      if (!inWorkspace && !inSpill) {
        return `BodyPilot guard: ${toolName} outside workspace is prohibited`;
      }
      if (inWorkspace && isSensitivePath(target, realWorkspace, userId, realDshHome)) {
        return `BodyPilot guard: ${toolName} on protected path "${rawPath}" is prohibited`;
      }
      return undefined;
    }

    // 5. Require explicitly scoped non-secret search paths for glob/grep
    if (toolName === "glob" || toolName === "grep") {
      const rawPath = typeof args.path === "string" ? args.path.trim() : "";
      if (!rawPath) {
        const hint = userId ? `users/${userId}/memory` : "users/<user_id>/memory";
        return `BodyPilot guard: ${toolName} requires an explicit scoped path (for example "${hint}", "users/${userId || "<user_id>"}/reports", or ".agents/skills")`;
      }
      const target = resolveCanonicalPath(rawPath, realWorkspace);
      if (
        target === null ||
        !isAllowedSearchTarget(target, realWorkspace, userId, toolName, realDshHome)
      ) {
        return `BodyPilot guard: ${toolName} path "${args.path}" is outside allowed non-secret directories`;
      }
      if (typeof args.pattern === "string" && SENSITIVE_PATTERN_RE.test(args.pattern.trim())) {
        return `BodyPilot guard: ${toolName} pattern targeting sensitive files is prohibited`;
      }
      if (typeof args.include === "string" && SENSITIVE_PATTERN_RE.test(args.include.trim())) {
        return `BodyPilot guard: ${toolName} include filter targeting sensitive files is prohibited`;
      }
      return undefined;
    }

    return undefined;
  };
}

export function apply(ctx) {
  ctx.tools.guard(createToolGuard(process.env));
}
