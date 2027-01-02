export type PermissionModeId = "default" | "turbo" | "strict" | "plan";

export interface PermissionModeInfo {
  id: PermissionModeId;
  label: string;
  badge?: string;
  shortDesc: string;
  detail: string;
}

export const PERMISSION_MODES_INFO: PermissionModeInfo[] = [
  {
    id: "default",
    label: "平衡模式",
    badge: "推荐",
    shortDesc: "看文件、查资料自动完成，发邮件或改系统前问你一声",
    detail: "日常最省心且安全：读取文档、整理工作区内容自动完成，执行外部命令或敏感操作会弹窗确认。",
  },
  {
    id: "turbo",
    label: "省心自动",
    shortDesc: "工作区里的活尽量自动干完，只有发邮件和危险操作才确认",
    detail: "适合高效连续处理任务，系统仍会死守隐私文件、高危命令和外发邮件的安全红线。",
  },
  {
    id: "strict",
    label: "谨慎确认",
    shortDesc: "每次修改文件、运行命令或联网前，都需要你点头同意",
    detail: "最高可控性，适合处理重要资料或初次熟悉助手行为时使用。",
  },
  {
    id: "plan",
    label: "只看不改",
    shortDesc: "只分析问题和给建议，绝不修改电脑里的任何文件",
    detail: "纯只读模式，适合先让助手阅读项目、理清方案，确认后再切回平衡模式执行。",
  },
];

export function getPermissionModeInfo(mode: string | undefined | null): PermissionModeInfo {
  const clean = (mode || "default").toLowerCase();
  return (
    PERMISSION_MODES_INFO.find((item) => item.id === clean) || PERMISSION_MODES_INFO[0]
  );
}
