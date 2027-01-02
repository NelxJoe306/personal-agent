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
  allow_fake_ip?: boolean;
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
  busy?: boolean;
  live_status?: string;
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

export interface WeatherCityConfig {
  name: string;
  latitude: number;
  longitude: number;
  timezone: string;
  is_current_location: boolean;
}

export interface WeatherSnapshot {
  city: string;
  latitude: number;
  longitude: number;
  is_current_location: boolean;
  temperature_c: number | null;
  apparent_c: number | null;
  temp_min_c: number | null;
  temp_max_c: number | null;
  weather_code: number;
  condition: string;
  icon: "sun" | "cloud-sun" | "cloud" | "fog" | "rain" | "snow" | "storm" | string;
  precip_prob: number | null;
  wind_kmh: number | null;
  humidity: number | null;
  advice: string;
  fetched_at: number;
  error?: string;
}

export interface WeatherResponse {
  max_cities: number;
  cities: WeatherCityConfig[];
  snapshots: WeatherSnapshot[];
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
  weather_cities?: WeatherCityConfig[];
  weather?: WeatherSnapshot[];
}

export interface StoredMessage {
  id?: string;
  role: "user" | "assistant" | "tool_result" | string;
  text: string;
  thinking?: string;
  tool_name?: string;
  tool_call_id?: string;
  tool_calls?: Array<{ id?: string; name?: string; arguments?: Record<string, unknown> }>;
  is_error?: boolean;
  timestamp?: number;
  provider?: string;
  model?: string;
  duration_ms?: number;
  usage?: Record<string, number>;
  thinking_level?: string;
  stop_reason?: string;
  error?: string;
  telemetry?: TurnTelemetry;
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

export interface McpSecretRef {
  name: string;
  configured: boolean;
}

export interface McpServerRecord {
  name: string;
  transport: "stdio" | "http";
  command: string;
  args: string[];
  cwd: string;
  url: string;
  env: Record<string, string>;
  headers: Record<string, string>;
  prefix: string;
  names: string[] | null;
  enabled: boolean;
  init_timeout: number;
  has_inline_secret: boolean;
  secret_refs: McpSecretRef[];
  state: "connected" | "disabled" | "error" | "not_loaded";
  tool_names: string[];
  detail: string;
}

export interface McpSecretSummary {
  name: string;
  configured: boolean;
}

export interface McpPresetSecretField {
  name: string;
  label: string;
  placeholder: string;
  hint: string;
}

export interface McpPresetTemplate {
  id: string;
  label: string;
  description: string;
  name: string;
  transport: "stdio" | "http";
  command: string;
  args: string[];
  url: string;
  env: Record<string, string>;
  headers: Record<string, string>;
  prefix: string;
  required_secrets: McpPresetSecretField[];
}

export interface McpSnapshotResponse {
  config_path: string;
  secrets_path: string;
  servers: McpServerRecord[];
  secrets: McpSecretSummary[];
  diagnostics: string[];
  presets: McpPresetTemplate[];
  reloaded?: boolean;
  reload_deferred?: boolean;
}

export interface AttachedFile {
  id: string;
  filename: string;
  version: number;
  artifact_id: string;
  mime?: string;
  size_bytes: number;
  sha256: string;
  status: string;
}

export interface UserAttachmentRef {
  filename: string;
  artifact_id: string;
  mime?: string;
}

export interface PendingAttachment {
  draftId: string;
  kind: "file" | "path";
  filename: string;
  file?: File;
  relPath?: string;
  mime?: string;
  previewUrl?: string;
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

export interface TurnTelemetry {
  duration_ms: number;
  ttft_ms?: number;
  model_calls: number;
  estimated_tokens: number;
  context_window: number;
  tool_calls: number;
  input_tokens?: number;
  output_tokens?: number;
  cache_read_tokens?: number;
  cache_write_tokens?: number;
  cache_hit_rate?: number;
  provider: string;
  model: string;
  thinking_level: string;
}

export interface SteeredInterjection {
  text: string;
  quote?: string;
  attachments?: UserAttachmentRef[];
  timestamp: number;
}

export interface WorkerStepEntry {
  id: string;
  kind: "tool" | "compacted" | "verifying" | "note";
  label: string;
  status: "running" | "ok" | "error" | "compacted";
}

export interface WorkerActivityItem {
  key: string;
  index: number;
  taskId: string;
  title: string;
  attempt: number;
  status: "running" | "done" | "failed" | "cancelled" | "rework";
  currentStep: string;
  toolCount: number;
  compactionCount: number;
  steps: WorkerStepEntry[];
  summary?: string;
}

export interface BackgroundTaskSummary {
  task_id: string;
  title: string;
  goal?: string;
  scope_paths?: string[];
  status: string;
  attempts: string;
  created_at?: string;
  updated_at: string;
  latest_run?: {
    run_id: string;
    attempt: number;
    status: string;
    branch?: string;
    artifacts_hash?: string;
    error?: string;
  };
  verdict?: {
    passed: boolean;
    failed_checks: string[];
    summary: string;
    artifacts_hash?: string;
  };
  receipt?: {
    kind: string;
    ref: string;
    artifacts_hash?: string;
    delivered_at?: string;
  };
  rework_feedback?: {
    attempt: number;
    failed_checks: string[];
    summary: string;
  };
}

export interface BackgroundTasksResponse {
  tasks: BackgroundTaskSummary[];
  active_count: number;
  needs_human_count: number;
}

export interface ChatTurn {
  id: string;
  userText: string;
  userQuote?: string;
  userAttachments?: UserAttachmentRef[];
  userTimestamp: number;
  steeredMessages?: SteeredInterjection[];
  assistantText: string;
  assistantTimestamp: number;
  isPush?: boolean;
  liveStatus?: string;
  workers?: WorkerActivityItem[];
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

export type FeedKind = "rss" | "github_releases" | "json_feed";
export type BriefingScheduleKind = "daily" | "weekly";
export type BriefingDeliveryMode = "proactive_chat" | "direct";

export interface BriefingJobSummary {
  id: string;
  name: string;
  schedule_kind: BriefingScheduleKind;
  time_of_day: string;
  weekday: number;
  enabled: boolean;
  catch_up_on_wakeup: boolean;
  delivery_mode?: BriefingDeliveryMode;
  content: string;
  last_slot: string;
  last_run_at: string;
  last_status: string;
  last_error: string;
  running: boolean;
}

export interface FeedSourceSummary {
  id: string;
  name: string;
  kind: FeedKind;
  url: string;
  enabled: boolean;
  max_items: number;
  tags: string[];
  last_synced_at: string;
  last_error: string;
  item_count: number;
}

export interface FeedItemSummary {
  id: string;
  source_id: string;
  source_name: string;
  item_hash: string;
  title: string;
  link: string;
  summary: string;
  published_at: string;
  fetched_at: string;
}

export interface FeedPresetTemplate {
  preset_id: string;
  label: string;
  kind: FeedKind;
  default_id: string;
  default_name: string;
  default_url: string;
  placeholder: string;
  tags: string[];
}

export interface WakeupStatusSnapshot {
  daily_brief_enabled: boolean;
  cooldown_minutes: number;
  last_daily_date: string;
  last_check_at: string;
  last_brief_at: string;
}

export interface FeedsSnapshotResponse {
  config_path: string;
  daily_brief_enabled: boolean;
  cooldown_minutes: number;
  wakeup: WakeupStatusSnapshot;
  briefings: BriefingJobSummary[];
  sources: FeedSourceSummary[];
  recent_items: FeedItemSummary[];
  presets: FeedPresetTemplate[];
}

export interface WakeupResponse {
  status: "delivered" | "skipped_cooldown" | "quiet_no_updates";
  mode: "daily_brief" | "delta";
  reason: string;
  new_emails: number;
  new_feed_items: number;
  total_emails: number;
  total_feed_items: number;
  pending_tasks: number;
  pending_approvals: number;
  sources_checked: number;
  mail_accounts_checked: number;
  llm_called: boolean;
  notification_id: string;
  briefing_title: string;
  briefing_body: string;
  sync_errors: Record<string, string>;
  last_daily_date: string;
  last_check_at: string;
  last_brief_at: string;
  cooldown_minutes: number;
}

export interface SystemLocationResult {
  ok: boolean;
  latitude?: number;
  longitude?: number;
  error?: string;
}

export interface ModelConnectionTestResult {
  ok: boolean;
  code: string;
  latency_ms: number;
  message: string;
  hint: string;
  suggest_proxy_compat?: boolean;
  model_count?: number;
  model_matched?: boolean | null;
  sample_models?: string[];
}

export interface WorkspaceInfoResult {
  currentWorkspace: string;
  suggestedDefaultWorkspace: string;
}

export interface WorkspacePickResult {
  canceled: boolean;
  path: string;
}

export interface WorkspaceSwitchResult {
  ok: boolean;
  connection?: ConnectionInfo;
  error?: string;
}

export interface AppSystemSettings {
  openAtLogin: boolean;
  startMinimizedToTray: boolean;
  dataDir: string;
  appVersion: string;
  isPackaged: boolean;
}

export interface BootStatePayload {
  phase: "booting" | "ready" | "error";
  message?: string;
  diagnosis?: {
    title: string;
    summary: string;
    hints: string[];
    canResetConfig: boolean;
  };
  rawError?: string;
}

export interface HerdrStatus {
  connected: boolean;
  installed: boolean;
  daemon_running: boolean;
  hc_path: string;
  herdr_path: string;
  skill_path: string;
  version: string;
  install_command: string;
  install_url: string;
  detail: string;
}

export interface HerdrPaneSummary {
  id: string;
  name: string;
  address: string;
  agent: string;
  state: string;
  cwd: string;
  turn: string;
  alive: boolean;
}

export interface HerdrPanesResponse {
  connected: boolean;
  daemon_running: boolean;
  panes: HerdrPaneSummary[];
  error?: string;
}

export type VoicePostAction = "fill" | "send";
export type VoiceCapsuleAction = "chief_send" | "fill_main" | "copy";

export interface VoicePresetInfo {
  id: string;
  label: string;
  description: string;
  base_url: string;
  model: string;
  requires_key: boolean;
  env_var: string;
  key_guide_url?: string;
  match_hosts: string[];
}

export interface VoiceConfigPublic {
  enabled: boolean;
  preset: string;
  base_url: string;
  model: string;
  has_api_key: boolean;
  reuse_profile_key: boolean;
  language: string;
  polish_enabled: boolean;
  post_action: VoicePostAction;
  capsule_action: VoiceCapsuleAction;
  key_source: string;
  ready: boolean;
}

export interface VoiceSuggestion {
  preset: string;
  label: string;
  profile_name: string;
  base_url: string;
  model: string;
}

export interface VoiceConfigResponse {
  config: VoiceConfigPublic;
  presets: VoicePresetInfo[];
  ready: boolean;
  key_source: string;
  suggestion: VoiceSuggestion | null;
}

export interface VoiceTestResult {
  ok: boolean;
  code: string;
  latency_ms: number;
  message: string;
  hint: string;
}

export interface VoiceTranscribeResult {
  raw_text: string;
  text: string;
  polished: boolean;
  duration_ms: number;
  preset: string;
  model: string;
  key_source: string;
  post_action: VoicePostAction;
  capsule_action: VoiceCapsuleAction;
}

export interface DesktopBridge {
  hasCustomTitleBar?: boolean;
  getConnection: () => Promise<ConnectionInfo>;
  getBootState?: () => Promise<BootStatePayload>;
  onBootState?: (cb: (state: BootStatePayload) => void) => () => void;
  retryBackend?: () => Promise<{ ok: boolean }>;
  resetCorruptConfig?: () => Promise<{ ok: boolean }>;
  openDataDir?: () => Promise<{ ok: boolean; path: string }>;
  openHerdrAttach?: (target: string, hcPath?: string) => Promise<{ ok: boolean; error?: string }>;
  getAppSettings?: () => Promise<AppSystemSettings>;
  setAppSettings?: (patch: {
    openAtLogin?: boolean;
    startMinimizedToTray?: boolean;
  }) => Promise<AppSystemSettings>;
  getWorkspaceInfo?: () => Promise<WorkspaceInfoResult>;
  pickWorkspace?: () => Promise<WorkspacePickResult>;
  switchWorkspace?: (workspacePath: string, createIfMissing?: boolean) => Promise<WorkspaceSwitchResult>;
  getSystemLocation?: () => Promise<SystemLocationResult>;
  setTitleBarTheme?: (theme: "dark" | "light") => void;
  notify: (title: string, body: string, sessionId?: string) => void;
  onFocusSession?: (cb: (sessionId: string) => void) => () => void;
  toggleVoiceCapsule?: () => Promise<{ active: boolean }>;
  closeVoiceCapsule?: () => void;
  setCapsuleRecordingState?: (recording: boolean) => void;
  deliverVoiceCapsule?: (payload: { mode: string; text?: string }) => Promise<{ ok: boolean }>;
  onCapsuleCommand?: (cb: (cmd: { action: string }) => void) => () => void;
  onVoiceInsertText?: (cb: (text: string) => void) => () => void;
  onOpenSettingsTab?: (cb: (tabId: string) => void) => () => void;
}

declare global {
  interface Window {
    paDesktop?: DesktopBridge;
  }
}
