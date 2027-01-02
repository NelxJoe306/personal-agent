export type SlashCommandAction =
  | { type: "new_chat" }
  | { type: "nav"; view: "home" | "tasks" }
  | { type: "open_settings"; tab: "models" | "voice" | "appearance" | "mcp" | "feeds" | "profile" }
  | { type: "set_mode"; mode: "default" | "turbo" | "strict" | "plan" }
  | { type: "set_theme"; theme: "dark" | "light" | "system" }
  | { type: "open_search" };

export interface SlashCommandItem {
  id: string;
  command: string;
  label: string;
  description: string;
  keywords: string[];
  action: SlashCommandAction;
}

export const SLASH_COMMANDS: SlashCommandItem[] = [
  {
    id: "new",
    command: "/new",
    label: "新对话",
    description: "开启新对话（清空当前上下文，保留长期记忆）",
    keywords: ["reset", "clear", "新会话", "清空"],
    action: { type: "new_chat" },
  },
  {
    id: "home",
    command: "/home",
    label: "主页工作台",
    description: "返回轻控制台与天气、邮箱、推送概览",
    keywords: ["dashboard", "主页", "首页"],
    action: { type: "nav", view: "home" },
  },
  {
    id: "tasks",
    command: "/tasks",
    label: "后台任务 / Worker",
    description: "查看实时 Worker 与 Git Worktree 编码任务",
    keywords: ["worker", "background", "任务", "后台"],
    action: { type: "nav", view: "tasks" },
  },
  {
    id: "model",
    command: "/model",
    label: "模型与思考强度",
    description: "打开设置中的模型 Profile 与推理强度面板",
    keywords: ["llm", "profile", "thinking", "模型"],
    action: { type: "open_settings", tab: "models" },
  },
  {
    id: "voice",
    command: "/voice",
    label: "语音输入与 API 配置",
    description: "快速打开语音识别 API、口语润色与悬浮胶囊设置",
    keywords: ["voice", "mic", "stt", "asr", "语音", "麦克风", "转写", "api"],
    action: { type: "open_settings", tab: "voice" },
  },
  {
    id: "settings",
    command: "/settings",
    label: "打开设置",
    description: "管理模型、外观、MCP 连接器、信息源与资料",
    keywords: ["config", "设置", "偏好"],
    action: { type: "open_settings", tab: "models" },
  },
  {
    id: "search",
    command: "/search",
    label: "搜索聊天记录",
    description: "在当前会话中查找消息 (Ctrl+F)",
    keywords: ["find", "查找", "搜索"],
    action: { type: "open_search" },
  },
  {
    id: "mode-default",
    command: "/mode default",
    label: "平衡模式 (default)",
    description: "看文件、查资料自动完成，发邮件或改系统前弹窗确认",
    keywords: ["permission", "mode", "权限", "默认", "平衡"],
    action: { type: "set_mode", mode: "default" },
  },
  {
    id: "mode-turbo",
    command: "/mode turbo",
    label: "省心自动 (turbo)",
    description: "工作区里的活尽量自动干完，只有发邮件和危险操作才确认",
    keywords: ["permission", "mode", "权限", "高速", "自动", "省心"],
    action: { type: "set_mode", mode: "turbo" },
  },
  {
    id: "mode-strict",
    command: "/mode strict",
    label: "谨慎确认 (strict)",
    description: "每次修改文件、运行命令或联网前，都需要你点头同意",
    keywords: ["permission", "mode", "权限", "严格", "谨慎"],
    action: { type: "set_mode", mode: "strict" },
  },
  {
    id: "mode-plan",
    command: "/mode plan",
    label: "只看不改 (plan)",
    description: "只分析问题和给建议，绝不修改电脑里的任何文件",
    keywords: ["permission", "mode", "权限", "只读", "规划", "只看"],
    action: { type: "set_mode", mode: "plan" },
  },
  {
    id: "theme-dark",
    command: "/theme dark",
    label: "主题：深色",
    description: "切换至精致深空暗色主题",
    keywords: ["dark", "appearance", "主题", "暗色", "深色"],
    action: { type: "set_theme", theme: "dark" },
  },
  {
    id: "theme-light",
    command: "/theme light",
    label: "主题：浅色",
    description: "切换至清爽明亮浅色主题",
    keywords: ["light", "appearance", "主题", "浅色", "亮色"],
    action: { type: "set_theme", theme: "light" },
  },
  {
    id: "theme-system",
    command: "/theme system",
    label: "主题：跟随系统",
    description: "自动匹配操作系统深浅色外观",
    keywords: ["system", "auto", "appearance", "主题", "系统"],
    action: { type: "set_theme", theme: "system" },
  },
];

export function matchSlashCommands(input: string): SlashCommandItem[] {
  if (!input.startsWith("/") || input.includes("\n")) {
    return [];
  }
  const needle = input.trim().toLowerCase();
  if (needle === "/") {
    return SLASH_COMMANDS;
  }
  return SLASH_COMMANDS.filter((item) => {
    const cmdLower = item.command.toLowerCase();
    if (cmdLower.startsWith(needle) || cmdLower.includes(needle)) return true;
    const rawNeedle = needle.slice(1);
    return (
      item.label.toLowerCase().includes(rawNeedle) ||
      item.description.toLowerCase().includes(rawNeedle) ||
      item.keywords.some((k) => k.toLowerCase().includes(rawNeedle))
    );
  });
}

export function resolveExactSlashCommand(input: string): SlashCommandItem | null {
  const normalized = input.trim().replace(/\s+/g, " ").toLowerCase();
  if (!normalized.startsWith("/") || normalized.includes("\n")) {
    return null;
  }
  return SLASH_COMMANDS.find((item) => item.command.toLowerCase() === normalized) || null;
}
