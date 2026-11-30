import type { SessionInfo } from "./session";

export function canManageProjectTerminal(session: SessionInfo | null): boolean {
  return session?.kind === "browser" && (session.session_id ?? 0) > 0
    && session.role === "owner" && (session.person_id ?? 0) > 0 && session.scopes.includes("admin");
}

export const directoryModes = {
  plan: {label: "只读", help: "可以查看自己的工作目录和拟定计划。"},
  ask: {label: "编辑前确认", help: "查看自己的项目目录、读取文本可直接进行。修改文件需要审批，部分终端命令也会请求确认。"},
  accept_edits: {label: "允许编辑", help: "可以在自己的工作目录内读取、新建和修改文件。"},
} as const;

export type DirectoryMode = keyof typeof directoryModes;
export const nativeDirectoryMode = {label: "完全编辑权限", help: "使用本机 Windows 账户执行，可读写工作目录外的文件并直接联网。"} as const;
export function staffDirectoryMode(mode?: string | null, native = false): DirectoryMode | "native" {
  return native ? "native" : directoryMode(mode);
}
export function directoryMode(mode?: string | null): DirectoryMode {
  if (mode === "plan") return "plan";
  if (mode === "accept_edits" || mode === "full_access") return "accept_edits";
  return "ask";
}
