export type PresetProviderKind = "deepseek" | "openai" | "anthropic" | "openai-compatible" | "magpie";

export interface ModelProviderPreset {
  id: string;
  label: string;
  shortDesc: string;
  badge?: string;
  provider: PresetProviderKind;
  baseUrl: string;
  defaultModel: string;
  modelOptions: string[];
  thinkingLevel: "off" | "minimal" | "low" | "medium" | "high";
  contextWindow: number;
  requiresKey: boolean;
  keyGuideUrl?: string;
  keyPlaceholder?: string;
  profileName: string;
  showAdvancedByDefault?: boolean;
}

export const MODEL_PRESETS: ModelProviderPreset[] = [
  {
    id: "deepseek",
    label: "DeepSeek（深度求索）",
    shortDesc: "中文强、价格低，新用户首选",
    badge: "性价比推荐",
    provider: "deepseek",
    baseUrl: "https://api.deepseek.com",
    defaultModel: "deepseek-chat",
    modelOptions: ["deepseek-chat", "deepseek-reasoner"],
    thinkingLevel: "medium",
    contextWindow: 128_000,
    requiresKey: true,
    keyGuideUrl: "https://platform.deepseek.com/api_keys",
    keyPlaceholder: "sk-...",
    profileName: "deepseek",
  },
  {
    id: "qwen",
    label: "通义千问（阿里云百炼）",
    shortDesc: "国内直连稳定，综合能力均衡",
    provider: "openai-compatible",
    baseUrl: "https://dashscope.aliyuncs.com/compatible-mode/v1",
    defaultModel: "qwen-plus",
    modelOptions: ["qwen-plus", "qwen-max", "qwen-turbo", "qwq-plus"],
    thinkingLevel: "off",
    contextWindow: 128_000,
    requiresKey: true,
    keyGuideUrl: "https://bailian.console.aliyun.com/?apiKey=1",
    keyPlaceholder: "sk-...",
    profileName: "qwen",
  },
  {
    id: "kimi",
    label: "Kimi（月之暗面）",
    shortDesc: "擅长长文档阅读与中文对话",
    provider: "openai-compatible",
    baseUrl: "https://api.moonshot.cn/v1",
    defaultModel: "moonshot-v1-auto",
    modelOptions: ["moonshot-v1-auto", "moonshot-v1-32k", "moonshot-v1-128k"],
    thinkingLevel: "off",
    contextWindow: 128_000,
    requiresKey: true,
    keyGuideUrl: "https://platform.moonshot.cn/console/api-keys",
    keyPlaceholder: "sk-...",
    profileName: "kimi",
  },
  {
    id: "zhipu",
    label: "智谱 GLM",
    shortDesc: "国内直连，提供免费轻量模型",
    provider: "openai-compatible",
    baseUrl: "https://open.bigmodel.cn/api/paas/v4",
    defaultModel: "glm-4-plus",
    modelOptions: ["glm-4-plus", "glm-4-air", "glm-4-flash"],
    thinkingLevel: "off",
    contextWindow: 128_000,
    requiresKey: true,
    keyGuideUrl: "https://bigmodel.cn/usercenter/proj-mgmt/apikeys",
    keyPlaceholder: "粘贴智谱 API Key",
    profileName: "zhipu",
  },
  {
    id: "siliconflow",
    label: "硅基流动（SiliconFlow）",
    shortDesc: "一个 Key 调用多家开源大模型",
    badge: "多模型聚合",
    provider: "openai-compatible",
    baseUrl: "https://api.siliconflow.cn/v1",
    defaultModel: "deepseek-ai/DeepSeek-V3",
    modelOptions: [
      "deepseek-ai/DeepSeek-V3",
      "deepseek-ai/DeepSeek-R1",
      "Qwen/Qwen2.5-72B-Instruct",
    ],
    thinkingLevel: "off",
    contextWindow: 128_000,
    requiresKey: true,
    keyGuideUrl: "https://cloud.siliconflow.cn/account/ak",
    keyPlaceholder: "sk-...",
    profileName: "siliconflow",
  },
  {
    id: "doubao",
    label: "豆包（火山方舟）",
    shortDesc: "字节旗下，支持模型名或接入点 ID",
    provider: "openai-compatible",
    baseUrl: "https://ark.cn-beijing.volces.com/api/v3",
    defaultModel: "doubao-1-5-pro-32k-250115",
    modelOptions: ["doubao-1-5-pro-32k-250115", "doubao-1-5-thinking-pro-250415"],
    thinkingLevel: "off",
    contextWindow: 128_000,
    requiresKey: true,
    keyGuideUrl: "https://console.volcengine.com/ark/region:ark+cn-beijing/apiKey",
    keyPlaceholder: "粘贴火山方舟 API Key",
    profileName: "doubao",
    showAdvancedByDefault: true,
  },
  {
    id: "openai",
    label: "OpenAI",
    shortDesc: "GPT-4o 系列（通常需代理访问）",
    provider: "openai",
    baseUrl: "https://api.openai.com/v1",
    defaultModel: "gpt-4o",
    modelOptions: ["gpt-4o", "gpt-4o-mini", "o3-mini"],
    thinkingLevel: "off",
    contextWindow: 128_000,
    requiresKey: true,
    keyGuideUrl: "https://platform.openai.com/api-keys",
    keyPlaceholder: "sk-...",
    profileName: "openai",
  },
  {
    id: "anthropic",
    label: "Claude（Anthropic）",
    shortDesc: "写作与编程能力强（需代理访问）",
    provider: "anthropic",
    baseUrl: "https://api.anthropic.com",
    defaultModel: "claude-sonnet-4-5",
    modelOptions: ["claude-sonnet-4-5", "claude-3-7-sonnet-latest"],
    thinkingLevel: "medium",
    contextWindow: 200_000,
    requiresKey: true,
    keyGuideUrl: "https://console.anthropic.com/settings/keys",
    keyPlaceholder: "sk-ant-...",
    profileName: "claude",
  },
  {
    id: "ollama",
    label: "本地模型（Ollama）",
    shortDesc: "本机离线运行，无需 API Key",
    badge: "本地离线",
    provider: "openai-compatible",
    baseUrl: "http://127.0.0.1:11434/v1",
    defaultModel: "qwen2.5:7b",
    modelOptions: ["qwen2.5:7b", "deepseek-r1:8b", "llama3.1:8b"],
    thinkingLevel: "off",
    contextWindow: 32_768,
    requiresKey: false,
    profileName: "ollama",
    showAdvancedByDefault: true,
  },
  {
    id: "custom",
    label: "自定义接口 / 中转站",
    shortDesc: "任意兼容 OpenAI 格式的服务地址",
    provider: "openai-compatible",
    baseUrl: "https://api.openai.com/v1",
    defaultModel: "gpt-4o-mini",
    modelOptions: [],
    thinkingLevel: "off",
    contextWindow: 128_000,
    requiresKey: true,
    keyPlaceholder: "sk-...",
    profileName: "custom",
    showAdvancedByDefault: true,
  },
];

export function getModelPresetById(id: string): ModelProviderPreset | undefined {
  return MODEL_PRESETS.find((p) => p.id === id);
}

export function suggestProfileName(baseName: string, existingNames: string[]): string {
  const cleanBase = baseName.trim() || "custom";
  const taken = new Set(existingNames.map((n) => n.trim().toLowerCase()));
  if (!taken.has(cleanBase.toLowerCase())) {
    return cleanBase;
  }
  for (let i = 2; i < 100; i += 1) {
    const candidate = `${cleanBase}-${i}`;
    if (!taken.has(candidate.toLowerCase())) {
      return candidate;
    }
  }
  return `${cleanBase}-${Date.now().toString().slice(-4)}`;
}
