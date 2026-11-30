export interface ConnectionInfo {
  url: string;
  token: string;
  workspace?: string;
}

export interface BrowserStatus {
  adapter: string;
  display_name: string;
  installed: boolean;
  connected: boolean;
  skill_name: string;
  skill_path: string;
  binary_path: string;
  install_url: string;
  hint: string;
}

export interface ServerStatus {
  workspace: string;
  home: string;
  provider: string;
  model: string;
  resolved_model: string;
  thinking_level: string;
  permission_mode: "default" | "strict" | "plan" | "turbo";
  sandbox_mode: string;
  is_ready: boolean;
  session: {
    id: string;
    title: string;
    message_count: number;
    estimated_tokens: number;
    model_calls: number;
    total_duration_ms: number;
  };
  browser: BrowserStatus;
  unread_notifications: number;
  pending_approvals: number;
}

export type BotAvatarShape =
  | "cloud"
  | "heart"
  | "blob"
  | "pumpkin"
  | "hex"
  | "stone"
  | "clover";

export interface UserProfile {
  name: string;
  avatar_artifact_id: string;
  avatar_color: string;
}

export interface BotProfile {
  id: string;
  name: string;
  tagline: string;
  avatar_shape: BotAvatarShape;
  avatar_color: string;
  avatar_artifact_id: string;
  persona: string;
  session_id: string;
  pinned: boolean;
  receives_push: boolean;
  preferred_profile: string;
  preferred_model: string;
  created_at: string;
  last_preview?: string;
  last_at?: string;
  message_count?: number;
}

export interface HomeEmailSummary {
  id: string;
  thread_id: string;
  account_id: string;
  from: string;
  subject: string;
  snippet: string;
  received_at: string;
  is_outbound: boolean;
}

export interface HomeDashboardData {
  workspace: string;
  user_profile: UserProfile;
  mail_configured: boolean;
  recent_emails: HomeEmailSummary[];
  notifications: InboxNotification[];
  unread_notifications: number;
  pending_approvals: number;
  browser: BrowserStatus;
}

export interface SessionSummary {
  id: string;
  title: string;
  cwd: string;
  provider: string;
  model: string;
  resolved_model: string;
  created_at: string;
  updated_at: string;
}

export interface StoredMessage {
  role: "user" | "assistant" | "tool_result" | string;
  text: string;
  thinking?: string;
  tool_name?: string;
  tool_call_id?: string;
  is_error?: boolean;
  timestamp?: number;
}

export interface ModelProfileSummary {
  provider: string;
  model: string;
  base_url?: string;
  has_api_key?: boolean;
  resolved_model: string;
  thinking_level: string;
  context_window: number;
}

export interface ProviderMeta {
  label: string;
  default_model: string;
  default_base_url: string;
  requires_key: boolean;
}

export interface ModelsResponse {
  active_profile: string | null;
  active_model: string;
  resolved_model: string;
  thinking_level: string;
  thinking_levels: string[];
  profiles: Record<string, ModelProfileSummary>;
  providers?: Record<string, ProviderMeta>;
}

export interface AttachedFile {
  id: string;
  filename: string;
  version: number;
  artifact_id: string;
  size_bytes: number;
  sha256: string;
  status: string;
}

export interface ApprovalPayload {
  approval_id: string;
  tool_name: string;
  tier: string;
  summary: string;
  allow_session: boolean;
  detail_title: string;
  detail_body: string;
  decision?: "allow_once" | "allow_session" | "deny";
  submitting?: boolean;
}

export interface ToolStep {
  call_id: string;
  tool_name: string;
  short_arg: string;
  done: boolean;
  is_error: boolean;
  preview: string;
}

export interface SubagentState {
  index: number;
  task_id: string;
  title: string;
  attempt: number;
  status: string;
  thinking: string;
  steps: string[];
  is_error: boolean;
}

export interface TurnTelemetry {
  duration_ms: number;
  model_calls: number;
  estimated_tokens: number;
  context_window: number;
  tool_calls: number;
  provider: string;
  model: string;
  thinking_level: string;
}

export interface ChatTurn {
  id: string;
  userText: string;
  userQuote?: string;
  userTimestamp: number;
  assistantText: string;
  assistantTimestamp: number;
  isPush?: boolean;
  liveStatus?: string;
  thinking: string;
  tools: ToolStep[];
  subagents: SubagentState[];
  approvals: ApprovalPayload[];
  artifactIds: string[];
  telemetry?: TurnTelemetry;
  status: "streaming" | "completed" | "error" | "aborted";
  errorMessage?: string;
}

export interface InboxNotification {
  id: string;
  event_id?: string;
  approval_id?: string;
  session_id?: string;
  bot_id?: string;
  level: string;
  title: string;
  body: string;
  artifact_ids: string[];
  read_at: string;
  created_at: string;
}

export interface DesktopBridge {
  getConnection: () => Promise<ConnectionInfo>;
  notify: (title: string, body: string, sessionId?: string) => void;
  onFocusSession?: (cb: (sessionId: string) => void) => () => void;
}

declare global {
  interface Window {
    paDesktop?: DesktopBridge;
  }
}
