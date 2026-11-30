"use client";

import { useEffect, useState } from "react";
import { request } from "@/lib/api";

type Setting = { enabled: boolean; read_folders: string[]; outbound_network: boolean; local_workstation: boolean; native: boolean };

function entries(input: string) {
  return input.split(/\r?\n/).map(line => line.trim()).filter(Boolean);
}

export function EmployeeProjectTerminal({ employee, folderSaved, busy, onChanged }: {
  employee: number; folderSaved: boolean; busy: boolean; onChanged?: () => Promise<void>;
}) {
  const endpoint = `/staff/${employee}/project-terminal`;
  const [enabled, setEnabled] = useState<boolean | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [refresh, setRefresh] = useState(0);
  const [folders, setFolders] = useState("");
  const [workstation, setWorkstation] = useState(false);
  const [network, setNetwork] = useState(false);

  const [native, setNative] = useState(false);
  const [receipt, setReceipt] = useState("");

  function load(result: Setting) {
    setWorkstation(result.local_workstation);
    setNative(result.native);
    setEnabled(result.enabled);
    setFolders(result.read_folders.join("\n"));
    setNetwork(result.outbound_network);
  }

  useEffect(() => {
    let active = true;
    request<Setting>(endpoint).then(
      result => { if (active) { load(result); setError(""); } },
      reason => { if (active) { setEnabled(null); setError(reason instanceof Error ? reason.message : "无法读取终端设置。"); } },
    );
    return () => { active = false; };
  }, [endpoint, refresh]);

  async function change(next: boolean, patch: {outbound_network?: boolean; read_folders?: string[]} = {}) {
    setSaving(true);
    setReceipt("");
    setError("");
    try {
      await request<Setting>(endpoint, {method: "PUT", body: JSON.stringify({enabled: next, ...patch})});
      const result = await request<Setting>(endpoint, {cache: "no-store"});
      load(result);
      if (patch.outbound_network !== undefined) setFolders(folders);
      if (patch.outbound_network !== undefined && result.outbound_network !== patch.outbound_network)
        throw new Error("联网设置没有保存，请重试。");
      setReceipt("已保存");
      if (patch.outbound_network === undefined) void onChanged?.();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "终端设置未能保存。");
      try { load(await request<Setting>(endpoint)); } catch { setEnabled(null); }
    } finally { setSaving(false); }
  }

  async function changeTier(next: boolean) {
    if (next && !window.confirm("原生运行会让这名员工以你本人的身份、在你自己的用户目录里执行命令（跳过隔离沙箱，可读写 AppData 等个人文件）。只在这台机器由你本人使用、且需要运行本机专业软件时开启。"))
      return;
    setSaving(true);
    setReceipt("");
    setError("");
    try {
      await request<Setting>(endpoint, {method: "PUT", body: JSON.stringify({enabled: true, native: next})});
      load(await request<Setting>(endpoint, {cache: "no-store"}));
      setReceipt(next ? "已切换为原生运行" : "已切换为隔离运行");
      void onChanged?.();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "执行环境未能保存。");
      try { load(await request<Setting>(endpoint)); } catch { setEnabled(null); }
    } finally { setSaving(false); }
  }

  return <div className="dp-field">
    <label className="dp-field">
      <span>在项目目录使用终端</span>
      <select className="dp-input" value={enabled === null ? "" : String(enabled)}
        disabled={busy || saving || enabled === null} aria-busy={saving || (enabled === null && !error)}
        onChange={event => void change(event.target.value === "true")}>
        {enabled === null && <option value="">{error ? "状态未知" : "正在读取…"}</option>}
        <option value="false">已关闭</option>
        <option value="true" disabled={!folderSaved && !enabled}>已开启</option>
      </select>
    </label>
    <small>{saving ? "正在保存…" : !folderSaved ? "请先保存这名员工自己的工作目录。"
      : "切换后立即生效。开启后，管家派来的工单可以在此目录运行命令，读写范围沿用档案权限。模型登录在“基本资料”中管理。"}</small>
    {enabled && workstation && <label className="dp-field">
      <span>执行环境</span>
      <select className="dp-input" value={native ? "native" : "isolated"} disabled={busy || saving}
        onChange={event => void changeTier(event.target.value === "native")}>
        <option value="isolated">隔离运行（沙箱内，只有项目目录可写）</option>
        <option value="native">原生运行（等同你本人打开的终端）</option>
      </select>
      <small>{native
        ? "原生运行：员工以你本人身份执行命令，能读写用户目录与 AppData，不经过容器沙箱。适合启动本机专业软件。"
        : "隔离运行：命令在沙箱内执行，只有项目目录可写。需要启动本机专业软件时可切到原生。"}</small>
    </label>}
    {enabled && <details>
      <summary>{workstation ? "终端联网" : "外部资料与联网范围"}</summary>
      {!workstation && <label className="dp-field"><span>可额外读取的资料或软件目录（每行一个绝对路径）</span>
        <textarea className="dp-input" value={folders} disabled={busy || saving}
          onChange={event => setFolders(event.target.value)} /></label>}
      <label><input type="checkbox" checked={native || network} disabled={native || busy || saving}
        onChange={event => void change(true, {outbound_network: event.target.checked})} /> 允许项目终端直接联网</label>
      <small>{native ? "完全编辑权限允许终端联网。切换回其他权限后，恢复原来的联网设置。" : "勾选后自动保存。允许联网的终端可以下载依赖，也可以向外部地址发送数据。"}</small>
      {!workstation && <button type="button" className="dp-link" disabled={busy || saving}
        onClick={() => void change(true, {read_folders: entries(folders)})}>保存目录范围</button>}
      {receipt && <small role="status">{receipt}</small>}
    </details>}
    {error && <p className="dp-error" role="alert">{error} <button type="button" className="dp-link"
      disabled={busy || saving} onClick={() => setRefresh(value => value + 1)}>重新读取</button></p>}
  </div>;
}
