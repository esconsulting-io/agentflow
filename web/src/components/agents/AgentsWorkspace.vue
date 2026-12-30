<script setup lang="ts">
import { drawerWidth } from "../../lib/drawer-widths";
import LoadingStatus from "../LoadingStatus.vue";
import { holdStartupWhile } from "../../composables/startup-readiness";
import { useLazyComponents } from "../../composables/lazy-component";
import { panelFocusGuard } from "../../composables/late-panel-focus";
import type {KbIndexRepository} from '../../lib/kb-index-recovery';
import {createKbIndexActivity,kbIndexNeedsDepartureGuard} from '../../lib/kb-index-activity';
import type {KbConfigurationRepository} from '../../lib/kb-configuration';
import {createKbConfigurationActivity,kbConfigurationNeedsReview} from '../../lib/kb-configuration-activity';
import { AcornHeading, AcornText } from "../AcornTypography";
import { computed, inject, nextTick, onBeforeUnmount, onMounted, onScopeDispose, ref, shallowRef, toRaw, Transition, watch, watchEffect, watchPostEffect } from "vue";
import { workspaceHost } from "../../elements/host";
import { localUrl } from "../../elements/runtime";
const host = inject(workspaceHost, null);
const groups = (host?.runtime.groups ?? []).map(group => ({
  label: group.label, pages: group.pages.filter(page => !page.hidden),
})).filter(group => group.pages.length);
const visibleAreas = workspaceAreas.filter(item => host?.runtime.allowed(item.pages[0].path) !== false);
import { AcornBadge, AcornBreadcrumb, AcornInformationList, AcornAppLayout, AcornBox, AcornButton, AcornDialog, AcornDrawer, AcornEmptyState, AcornMainWorkArea, AcornNavigation, AcornSplitLayout, AcornStack, AcornSurfaceHeader, AcornTooltip } from "@es-agentflow/acorn-ui-vue";
import type { DialogOpenChangeDetail, DrawerOpenChangeDetail, SplitDismissDetail, SplitLayoutElement, SplitResizeDetail } from "@es-agentflow/acorn-ui-vue";
import type { Component } from "vue";
import AppIcon from "../AppIcon.vue";
import RecordIcon from "../RecordIcon.vue";
import WorkspaceSectionLayout from "../WorkspaceSectionLayout.vue";
import WorkspaceSectionLinks from "../WorkspaceSectionLinks.vue";
import acornAiMarkUrl from "../../assets/acorn-ai-mark.svg";
import acornAiDarkMarkUrl from "../../assets/acorn-ai-mark-dark.svg";
import WorkspaceScopeSwitcher from "./WorkspaceScopeSwitcher.vue";
import type { ScopeDirectory, WorkspaceContext } from "../../lib/workspace-scope";
import AgentsTable from "./AgentsTable.vue";
import AgentConfigSection from "./AgentConfigSection.vue";
import SettingsFormPage from "../settings/SettingsFormPage.vue";
import UnsavedChangesFooter from "../settings/UnsavedChangesFooter.vue";
import AgentInstructionsSection from "./AgentInstructionsSection.vue";
import AgentResourcesSection from "./AgentResourcesSection.vue";
import AgentResourcesCollection from "./AgentResourcesCollection.vue";
import { resourceDetailsOwner } from "./edit/P13Open";
import { builderHeadingId, promptBlockOwner, promptBuilderState } from "./edit/P10BuilderState";
import { instructionsViewState } from "./edit/P09InstructionsState";
import type ToolsPageType from "../tools/ToolsPage.vue";
import type ToolDetailsPanelType from "../tools/ToolDetailsPanel.vue";
import type McpServerPanelType from '../tools/McpServerPanel.vue';
import type McpCatalogType from '../tools/McpCatalog.vue';
import type IntegrationPanelType from '../tools/IntegrationPanel.vue';
import type ToolAuthoringWorkspaceType from '../tools/ToolAuthoringWorkspace.vue';
import type ChatWorkspaceType from '../chat/ChatWorkspace.vue';
import type {ChatRepository} from '../../lib/live-chat';
import type ArtifactsWorkspaceType from '../artifacts/ArtifactsWorkspace.vue';
import type ArtifactTypeDetailsType from '../artifacts/ArtifactTypeDetails.vue';
import type MentionsWorkspaceType from '../mentions/MentionsWorkspace.vue';
import type MentionDetailsPanelType from '../mentions/MentionDetailsPanel.vue';
import type SkillsWorkspaceType from '../skills/SkillsWorkspace.vue';
import type BrandWorkspaceType from '../context/BrandWorkspace.vue';
import type {BrandProfileRepository} from '../../lib/brand-profile';
import type {BrandAssetsRepository} from '../../lib/brand-assets';
import type FilesWorkspaceType from '../context/FilesWorkspace.vue';
import type {WorkspaceFilesRepository} from '../../lib/workspace-files';
import type WikiWorkspaceType from '../context/WikiWorkspace.vue';
import type MemoryWorkspaceType from '../context/MemoryWorkspace.vue';
import type MemoryDetailsPanelType from '../context/MemoryDetailsPanel.vue';
import type {MemoryCatalogRepository} from '../../lib/memory-catalog';
import type {MemoryCapabilityRepository} from '../../lib/memory-capability';
import type {WikiRepository} from '../../lib/wiki';
import type PersonalContextPageType from '../context/PersonalContextPage.vue';
import type {PersonalRepository} from '../../lib/personal-context';
import type SkillDetailsPanelType from '../skills/SkillDetailsPanel.vue';
import { createChatSkillsAuthoring } from '../../lib/chat-skills-authoring';
import { createSdkSkillsAuthoringHost } from '../../lib/sdk-skills-authoring';
import type { SdkSkillsRepository } from '../../lib/sdk-skills-repository';
import { SKILLS_AUTHORING_PREFILL, SKILLS_AUTHORING_PROMPT, type SkillsAuthoringCreated, type SkillsAuthoringHost, type SkillsAuthoringIntent } from '../../lib/skills-authoring';
import { skillsContextKey } from '../../lib/skills';
import type GuardrailsPageType from '../guardrails/GuardrailsPage.vue';
import type GuardrailDetailsPanelType from '../guardrails/GuardrailDetailsPanel.vue';
import { guardrailsContextKey, type GuardrailsRepository } from '../../lib/guardrails';
import { mentionsContextKey } from '../../lib/mentions-repository';
import type { SdkMentionsRepository } from '../../lib/sdk-mentions-repository';
import type { ArtifactsRepository } from '../../lib/artifacts-repository';
import { artifactsContextKey, artifactsPath } from '../../lib/artifacts';
import { createArtifactAuthoringHost } from '../../lib/artifact-authoring-host';
import { createChatArtifactAuthoring } from '../../lib/chat-artifact-authoring';
import { chatPath } from '../../lib/chat-replay';
import type ToolDraftArtifactType from '../tools/ToolDraftArtifact.vue';
import {isToolAuthoringRoute,toolAuthoringPath} from '../../lib/tool-authoring';
import type ToolUploadPanelType from '../tools/ToolUploadPanel.vue';
import type { ToolModuleDraft, ToolModuleImportResult } from '../../lib/tool-module-import';
import type AgentLabWorkspaceType from "../lab/AgentLabWorkspace.vue";
import { topicsPath, isTaggingModelRoute, type TopicsRepository } from "../../lib/conversation-topics";
import { useTopicsWorkspace } from "../../composables/useTopicsWorkspace";
import { topicAnalyticsPath, type TopicAnalyticsRepository } from "../../lib/topic-analytics";
import type AdminExplorerWorkspaceType from "../lab/explorer/AdminExplorerWorkspace.vue";
import { parseExplorerRoute } from "../../lib/admin-explorer-route";
import type { ExplorerRepository } from "../../lib/admin-explorer";
import type EvaluationsWorkspaceType from "../lab/evaluations/EvaluationsWorkspace.vue";
import EvaluationWorkspaceLayout from "../lab/evaluations/EvaluationWorkspaceLayout.vue";
import { evaluationsPath } from "../../lib/evaluations/contracts";
import type { EvaluationsRepository } from "../../lib/evaluations/contracts";
import ModelAccessLeaveDialog from "../model-access/ModelAccessLeaveDialog.vue";
import type { ChatConfigurationRepository } from "../../lib/chat-configuration";
import ExtensionSettings from "../settings/ExtensionSettings.vue";
import { settingsRequest, type Settings } from "../../lib/extension-settings";
import type { WorkspaceSession } from "../../lib/core-session";
import ModelAccessWorkspace from "../model-access/ModelAccessWorkspace.vue";
import { usagePath, type UsageRepository } from '../../lib/usage';
import type {CostRepository} from '../../lib/cost';
import {costSessionKey} from '../../lib/cost-operations';
import {costContextKey,costPath} from "../../lib/cost";
import {modelAccessPath} from "../../lib/model-access";
import type {ModelAccessRepository} from "../../lib/model-access-repository";
import type KnowledgeBasesWorkspaceType from "../knowledge-bases/KnowledgeBasesWorkspace.vue";
import type KnowledgeBaseDetailType from "../knowledge-bases/KnowledgeBaseDetail.vue";
import { createKnowledgeBaseFileOperations,knowledgeBaseFileOperationBusy } from "../../lib/knowledge-base-files";
import { createKnowledgeBaseRowOperations,rowOperationBusy } from "../../lib/knowledge-base-row-operations";
import { createKnowledgeBaseCreationStore } from "../../lib/knowledge-base-creation";
import { knowledgeBasesPath, knowledgeBasesContextKey, knowledgeBaseContextLabel } from "../../lib/knowledge-bases";
import type { KnowledgeBasesHost, KnowledgeBasesRepository } from "../../lib/knowledge-bases";
import { parseLabRoute } from "../../lib/agent-lab";
import type { ExperimentsRepository } from "../../lib/experiments";
import type { AgentLabSeedRequest } from '@es-agentflow/sdk';
import { toolsPath, toolsSection } from "../../lib/tools-catalog";
import type { CatalogRow } from "../../lib/tools-catalog";
import { toolsContextKey,toolsResourceKey } from '../../lib/tools-workspace';
import type { ChildScopeReportRead } from '../../lib/child-scope-reports';
import {contextLabel,contextUrl,sameRef,validateContext} from '../../lib/workspace-scope';
import { isAdminSurfacePath } from "../../lib/admin-surface-routes";
import {prepareToolsCloseFocus,settleToolsFocus,toolsActiveElement,toolsLeaveReturnTarget} from '../../lib/tools-focus';
import type { PrepareToolsCloseFocus } from '../../lib/tools-focus';
import {AcornConfirmationDialog} from '@es-agentflow/acorn-ui-vue';
import type { ToolsHost } from '../../lib/tools-workspace';
import { agentSections, agentSettingsLabel, agentsPath } from "../../lib/agents";
import { isReadOnlySystemAgent } from "../../lib/agents/access";
import type { AgentSection, AgentSummary, AgentsRepository, ResourceSection } from "../../lib/agents";
import { chatConfigurationPath, workspaceAreas, workspaceSectionShell } from "../../lib/workspace-navigation";
import { routedViews } from "../../lib/routed-views";
import { useAgentsWorkspace } from "../../composables/useAgentsWorkspace";
import { useAgentNavigationTransition } from "../../composables/useAgentNavigationTransition";
import { useSplitPanelTransition } from "../../composables/useSplitPanelTransition";
import EvaluateDraft from "./EvaluateDraft.vue";
import { createSessionBridge, provideAgentScenes } from "./scene-context";
import SceneCompanionPanel from "./SceneCompanionPanel.vue";
import SceneProbe from "./SceneProbe.vue";
import { agentScenes } from "../../lib/agents/scenes/index";
import { reloadInstructionsTarget } from "../../lib/agents/instructions";
import { claimed } from "../../lib/agents/scenes/registry";
import P01CreateWorkspace from "./create/P01CreateWorkspace.vue";
import P03ResponseFormat from "./create/P03ResponseFormat.vue";
import P05StartingPrompts from "./create/P05StartingPrompts.vue";
import P08SavedDetail from "./edit/P08SavedDetail.vue";
import P09Instructions from "./edit/P09Instructions.vue";
import P10PromptBuilder from "./edit/P10PromptBuilder.vue";
import P11PromptBlock from "./edit/P11PromptBlock.vue";
import P12ResourceAssignments from "./edit/P12ResourceAssignments.vue";
import P13ResourceDetails from "./edit/P13ResourceDetails.vue";
import P14Relationships from "./edit/P14Relationships.vue";
import P15AggregateSave from "./edit/P15AggregateSave.vue";
import P16AccessVariants from "./edit/P16AccessVariants.vue";
import P17DeleteAgent from "./edit/P17DeleteAgent.vue";
import "./agents.css";
import type KnowledgeBaseRecoveryPanelType from '../knowledge-bases/KnowledgeBaseRecoveryPanel.vue';
import { chatEvaluationsRepository } from '../../lib/chat-evaluations';
import type {KbRecoveryRepository} from '../../lib/kb-recovery';
import type {KbAvailabilityRepository} from '../../lib/kb-availability';
import type {KbReplacementRepository} from '../../lib/kb-replacement';
import {createKbReplacementActivity,kbReplacementNeedsDepartureGuard} from '../../lib/kb-replacement-activity';
import {createKbAvailabilityActivity} from '../../lib/kb-availability-activity';
import { AcornInlineAlert, AcornMainContent, AcornPageContent } from "@es-agentflow/acorn-ui-vue";

const { lazy } = useLazyComponents();
const KnowledgeBaseIndexRecovery = lazy(() => import('../knowledge-bases/KnowledgeBaseIndexRecovery.vue'));
const KnowledgeBaseIndexActivity = lazy(() => import('../knowledge-bases/KnowledgeBaseIndexActivity.vue'));
const KnowledgeBaseConfiguration = lazy(() => import('../knowledge-bases/KnowledgeBaseConfiguration.vue'));
const KnowledgeBaseConfigurationActivity = lazy(() => import('../knowledge-bases/KnowledgeBaseConfigurationActivity.vue'));
const KnowledgeBaseRecoveryPanel = lazy(() => import('../knowledge-bases/KnowledgeBaseRecoveryPanel.vue'));
const KnowledgeBaseReplacement = lazy(() => import('../knowledge-bases/KnowledgeBaseReplacement.vue'));
const KnowledgeBaseReplacementActivity = lazy(() => import('../knowledge-bases/KnowledgeBaseReplacementActivity.vue'));
const KnowledgeBaseAvailability = lazy(() => import('../knowledge-bases/KnowledgeBaseAvailability.vue'));
const KnowledgeBaseAvailabilityActivity = lazy(() => import('../knowledge-bases/KnowledgeBaseAvailabilityActivity.vue'));
const KnowledgeBasesWorkspace = lazy(() => import('../knowledge-bases/KnowledgeBasesWorkspace.vue'));
const KnowledgeBaseDetail = lazy(() => import('../knowledge-bases/KnowledgeBaseDetail.vue'));
const KnowledgeBaseFileOperationStatus = lazy(() => import('../knowledge-bases/KnowledgeBaseFileOperationStatus.vue'));
const KnowledgeBaseOperationStatus = lazy(() => import('../knowledge-bases/KnowledgeBaseOperationStatus.vue'));
const KnowledgeBaseCreationProgress = lazy(() => import('../knowledge-bases/KnowledgeBaseCreationProgress.vue'));
const ToolsPage = lazy(() => import('../tools/ToolsPage.vue'));
const ToolDetailsPanel = lazy(() => import('../tools/ToolDetailsPanel.vue'));
const McpServerPanel = lazy(() => import('../tools/McpServerPanel.vue'));
const McpCatalog = lazy(() => import('../tools/McpCatalog.vue'));
const IntegrationPanel = lazy(() => import('../tools/IntegrationPanel.vue'));
const ToolAuthoringWorkspace = lazy(() => import('../tools/ToolAuthoringWorkspace.vue'));
const ToolDraftArtifact = lazy(() => import('../tools/ToolDraftArtifact.vue'));
const ToolUploadPanel = lazy(() => import('../tools/ToolUploadPanel.vue'));
const ChatWorkspace = lazy(() => import('../chat/ChatWorkspace.vue'));
const ChatModelNotice = lazy(() => import('../chat/ChatModelNotice.vue'));
const ArtifactsWorkspace = lazy(() => import('../artifacts/ArtifactsWorkspace.vue'));
const ArtifactTypeDetails = lazy(() => import('../artifacts/ArtifactTypeDetails.vue'));
const ArtifactTypeIntake = lazy(() => import('../artifacts/ArtifactTypeIntake.vue'));
const MentionsWorkspace = lazy(() => import('../mentions/MentionsWorkspace.vue'));
const MentionDetailsPanel = lazy(() => import('../mentions/MentionDetailsPanel.vue'));
const MentionCreatePanel = lazy(() => import('../mentions/MentionCreatePanel.vue'));
const SkillsWorkspace = lazy(() => import('../skills/SkillsWorkspace.vue'));
const SkillDetailsPanel = lazy(() => import('../skills/SkillDetailsPanel.vue'));
const SkillImportFlow = lazy(() => import('../skills/SkillImportFlow.vue'));
const BrandWorkspace = lazy(() => import('../context/BrandWorkspace.vue'));
const FilesWorkspace = lazy(() => import('../context/FilesWorkspace.vue'));
const WikiWorkspace = lazy(() => import('../context/WikiWorkspace.vue'));
const MemoryWorkspace = lazy(() => import('../context/MemoryWorkspace.vue'));
const MemoryDetailsPanel = lazy(() => import('../context/MemoryDetailsPanel.vue'));
const MemoryCreationPanel = lazy(() => import('../context/MemoryCreationPanel.vue'));
const PersonalContextPage = lazy(() => import('../context/PersonalContextPage.vue'));
const GuardrailsPage = lazy(() => import('../guardrails/GuardrailsPage.vue'));
const GuardrailDetailsPanel = lazy(() => import('../guardrails/GuardrailDetailsPanel.vue'));
const GuardrailCreatePanel = lazy(() => import('../guardrails/GuardrailCreatePanel.vue'));
const AgentLabWorkspace = lazy(() => import('../lab/AgentLabWorkspace.vue'));
const AgentLabLayout = lazy(() => import('../lab/AgentLabLayout.vue'));
const TopicAnalyticsPage = lazy(() => import('../lab/TopicAnalyticsPage.vue'));
const TopicsPage = lazy(() => import('../topics/TopicsPage.vue'));
const TaggingModelPage = lazy(() => import('../topics/TaggingModelPage.vue'));
const AdminExplorerWorkspace = lazy(() => import('../lab/explorer/AdminExplorerWorkspace.vue'));
const EvaluationsWorkspace = lazy(() => import('../lab/evaluations/EvaluationsWorkspace.vue'));
const ChatConfigurationWorkspace = lazy(() => import('../chat-configuration/ChatConfigurationWorkspace.vue'));
const ChildScopeReport = lazy(() => import('../reports/ChildScopeReport.vue'));
const CostWorkspace = lazy(() => import('../cost/CostWorkspace.vue'));
const UsageWorkspace = lazy(() => import('../usage/UsageWorkspace.vue'));

type DemoWorkspaceRepositories = typeof import('./demo-workspace-repositories');

const props = defineProps<{ settingsSession?: WorkspaceSession; repository: AgentsRepository; demoRepositories?: DemoWorkspaceRepositories; evaluationsRepository?: EvaluationsRepository; experimentsRepository?: ExperimentsRepository; analyticsRepository?: TopicAnalyticsRepository; topicsRepository?: TopicsRepository; tenantLabel?:string; canChangeTenant?:boolean; canManageScopes?:boolean; activeContext: WorkspaceContext; scopeDirectory: ScopeDirectory; knowledgeBasesRepository?: KnowledgeBasesRepository; kbRecoveryRepository?:KbRecoveryRepository;kbAvailabilityRepository?:KbAvailabilityRepository;kbReplacementRepository?:KbReplacementRepository;kbConfigurationRepository?:KbConfigurationRepository;kbIndexRepository?:KbIndexRepository; modelAccessRepository?:ModelAccessRepository; tenantId?:string;costRepository?:CostRepository;usageRepository?:UsageRepository;childScopeReportRead?:ChildScopeReportRead;artifactsRepository?:ArtifactsRepository;mentionsRepository?:SdkMentionsRepository;skillsRepository?:SdkSkillsRepository;personalRepository?:PersonalRepository;memoryCapabilityRepository?:MemoryCapabilityRepository;memoryCatalogRepository?:MemoryCatalogRepository;wikiRepository?:WikiRepository;brandAssetsRepository?:BrandAssetsRepository;brandProfileRepository?:BrandProfileRepository;filesRepository?:WorkspaceFilesRepository;guardrailsRepository?:GuardrailsRepository;chatRepository?:ChatRepository;explorerRepository?:ExplorerRepository;chatConfigurationRepository?:ChatConfigurationRepository;toolsRepository?:import('../../lib/tools-repository').ToolsRepository }>();
const emit = defineEmits<{ 'change-workspace': []; 'open-scopes':[]; 'sign-out': []; 'apply-context': [context: WorkspaceContext]; 'change-tenant':[tenant:string|null] }>();
const isDemo = computed(() => props.repository.mode === 'demo');
const singleTenant = computed(() => props.activeContext.singleTenant === true);
const canSignOut = computed(() => !isDemo.value && (!singleTenant.value || props.activeContext.localDevelopment !== true));
const loadedDemoFactories = shallowRef<DemoWorkspaceRepositories | null>(null);
const demoFactories = computed(() => props.demoRepositories ?? loadedDemoFactories.value);
const demoFactoriesLoading = ref(false);
watch([isDemo, demoFactories], async ([demo, factories]) => {
  if (!demo || factories) return;
  demoFactoriesLoading.value = true;
  try {
    loadedDemoFactories.value = await import('./demo-workspace-repositories');
  } catch {
    loadedDemoFactories.value = null;
  } finally {
    void nextTick(() => {
      demoFactoriesLoading.value = false;
    });
  }
}, { immediate: true });
holdStartupWhile(() => demoFactoriesLoading.value);
let demoChatConfiguration: ChatConfigurationRepository | undefined;
const activeChatConfiguration = computed(() => isDemo.value ? (demoFactories.value ? (demoChatConfiguration ??= demoFactories.value.createDemoChatConfigurationRepository()) : undefined) : props.chatConfigurationRepository);
const isToolAuthoring = computed(() => Boolean(isDemo.value || props.toolsRepository)
  && isToolAuthoringRoute(route.value.pathname, route.value.search));
const isChat = computed(() => !isToolAuthoring.value && (route.value.pathname === routedViews.toolAuthoring.path || route.value.pathname === chatPath));
const chatQuery = computed(() => new URLSearchParams(route.value.search));
const chatLayout = computed(() => {
  const layout = chatQuery.value.get('layout');
  return layout === 'focused' || layout === 'inbox' ? layout : 'workspace';
});
const chatConversationId = computed(() => chatLayout.value === 'workspace' ? undefined : chatQuery.value.get('conversation')?.trim() || undefined);
const chatWorkspace = ref<InstanceType<typeof ChatWorkspaceType> | null>(null);
const demoChatRepository = shallowRef<ChatRepository | null>(null);
const demoMemoryCapabilityRepository = shallowRef<MemoryCapabilityRepository | null>(null);
const demoMemoryCatalogRepository = shallowRef<MemoryCatalogRepository | null>(null);
const demoBrandAssetsRepository = shallowRef<BrandAssetsRepository | null>(null);
const demoBrandProfileRepository = shallowRef<BrandProfileRepository | null>(null);
const demoWikiRepository = shallowRef<WikiRepository | null>(null);
const demoFilesRepository = shallowRef<WorkspaceFilesRepository | null>(null);
watch([isDemo, demoFactories, () => toolsContextKey(props.activeContext)], ([demo, factories, key], _previous, onCleanup) => {
  if (!demo || !factories) {
    demoChatRepository.value = null;
    demoMemoryCapabilityRepository.value = null;
    demoMemoryCatalogRepository.value = null;
    demoBrandAssetsRepository.value = null;
    demoBrandProfileRepository.value = null;
    demoWikiRepository.value = null;
    demoFilesRepository.value = null;
    return;
  }
  const chat = factories.createDemoChatRepository(key);
  const memoryCapability = factories.createDemoMemoryCapabilityRepository(key);
  const memoryCatalog = factories.createDemoMemoryCatalogRepository(key);
  const brand = factories.createDemoBrandRepositories(key);
  const wiki = factories.createDemoWikiRepository(key);
  const files = factories.createDemoWorkspaceFilesRepository(key);
  demoChatRepository.value = chat;
  demoMemoryCapabilityRepository.value = memoryCapability;
  demoMemoryCatalogRepository.value = memoryCatalog;
  demoBrandAssetsRepository.value = brand.assets;
  demoBrandProfileRepository.value = brand.profile;
  demoWikiRepository.value = wiki;
  demoFilesRepository.value = files;
  onCleanup(() => {
    chat.retire();
    memoryCapability.retire();
    memoryCatalog.retire();
    brand.assets.retire();
    brand.profile.retire();
    wiki.retire();
    files.retire();
  });
}, { immediate: true });
const activeChatRepository = computed<ChatRepository | undefined>(() => host?.runtime.repository ?? (isDemo.value ? demoChatRepository.value ?? undefined : props.chatRepository));
let demoArtifactsRepository: ArtifactsRepository | undefined;
const artifactsRepository=computed(()=>isDemo.value?(demoFactories.value?(demoArtifactsRepository??=demoFactories.value.createDemoArtifactsRepository()):null):props.artifactsRepository??null);
const artifactsWorkspace=ref<InstanceType<typeof ArtifactsWorkspaceType>|null>(null);
const artifactTypePanel=ref<InstanceType<typeof ArtifactTypeDetailsType>|null>(null);
const isArtifacts=computed(()=>Boolean(artifactsRepository.value)&&route.value.pathname===artifactsPath);
const mentionsWorkspace=ref<InstanceType<typeof MentionsWorkspaceType>|null>(null),mentionDetailsPanel=ref<InstanceType<typeof MentionDetailsPanelType>|null>(null);
const isMentions=computed(()=>Boolean(isDemo.value||props.mentionsRepository)&&route.value.pathname===routedViews.mentions.path);
const mentionsPanelOpen=computed(()=>isMentions.value&&Boolean(mentionsWorkspace.value?.panelOpen));
const mentionsCompanion=computed(()=>isMentions.value?mentionsWorkspace.value?.companion??null:null);
const mentionsContextBlocked=computed(()=>isMentions.value&&Boolean(mentionsWorkspace.value?.contextBlocked));
let demoGuardrailsRepository: GuardrailsRepository | undefined;
const guardrailsRepository=computed(()=>isDemo.value?(demoFactories.value?(demoGuardrailsRepository??=demoFactories.value.createDemoGuardrailsRepository()):null):props.guardrailsRepository??null);
const guardrailsWorkspace=ref<InstanceType<typeof GuardrailsPageType>|null>(null),guardrailDetailsPanel=ref<InstanceType<typeof GuardrailDetailsPanelType>|null>(null);
const isGuardrails=computed(()=>Boolean(guardrailsRepository.value)&&route.value.pathname===routedViews.guardrails.path);
const guardrailsSelected=computed(()=>isGuardrails.value?guardrailsWorkspace.value?.controller.selected??null:null);
const guardrailsCreating=computed(()=>isGuardrails.value&&Boolean(guardrailsWorkspace.value?.controller.creating));
const guardrailsPanelOpen=computed(()=>Boolean(guardrailsSelected.value)||guardrailsCreating.value);
const guardrailsContextBlocked=computed(()=>isGuardrails.value&&Boolean(guardrailsWorkspace.value?.controller.contextBlocked));
const personalPage=ref<InstanceType<typeof PersonalContextPageType>|null>(null);
let demoPersonal: PersonalRepository | undefined;
const isPersonal=computed(()=>route.value.pathname===routedViews.aboutYou.path);
const isMemory=computed(()=>route.value.pathname===routedViews.memory.path),memoryPage=ref<InstanceType<typeof MemoryWorkspaceType>|null>(null);
const memoryPanelOpen=computed(()=>isMemory.value&&Boolean(memoryPage.value?.panelOpen));
const memoryPanel=ref<InstanceType<typeof MemoryDetailsPanelType>|null>(null),memoryCompanion=computed(()=>isMemory.value?memoryPage.value?.companion??null:null),memoryNarrow=ref(false);
const activeMemoryCapabilityRepository = computed<MemoryCapabilityRepository | undefined>(() => isDemo.value ? demoMemoryCapabilityRepository.value ?? undefined : props.memoryCapabilityRepository);
const activeMemoryCatalogRepository = computed<MemoryCatalogRepository | undefined>(() => isDemo.value ? demoMemoryCatalogRepository.value ?? undefined : props.memoryCatalogRepository);
const isBrand=computed(()=>route.value.pathname===routedViews.brand.path),brandAssetsPage=ref<InstanceType<typeof BrandWorkspaceType>|null>(null);
const activeBrandAssetsRepository = computed<BrandAssetsRepository | undefined>(() => isDemo.value ? demoBrandAssetsRepository.value ?? undefined : props.brandAssetsRepository);
const activeBrandProfileRepository = computed<BrandProfileRepository | undefined>(() => isDemo.value ? demoBrandProfileRepository.value ?? undefined : props.brandProfileRepository);
const personalRepository=computed(()=>isDemo.value?(demoFactories.value?(demoPersonal??=demoFactories.value.createDemoPersonalRepository()):undefined):props.personalRepository);
const wikiWorkspace=ref<InstanceType<typeof WikiWorkspaceType>|null>(null);
const wikiRepository=computed<WikiRepository | undefined>(() => isDemo.value ? demoWikiRepository.value ?? undefined : props.wikiRepository);
const isWiki=computed(()=>route.value.pathname===routedViews.wiki.path&&Boolean(wikiRepository.value));
const filesWorkspace=ref<InstanceType<typeof FilesWorkspaceType>|null>(null);
const activeFilesRepository=computed<WorkspaceFilesRepository | undefined>(() => isDemo.value ? demoFilesRepository.value ?? undefined : props.filesRepository);
const isFiles=computed(()=>route.value.pathname===routedViews.files.path&&Boolean(activeFilesRepository.value));
const skillsWorkspace=ref<InstanceType<typeof SkillsWorkspaceType>|null>(null),skillDetailsPanel=ref<InstanceType<typeof SkillDetailsPanelType>|null>(null);
const isSkills=computed(()=>Boolean(isDemo.value||props.skillsRepository)&&route.value.pathname===routedViews.skills.path);
const skillsCompanion=computed(()=>isSkills.value?skillsWorkspace.value?.companion??null:null);
const skillsPanelOpen=computed(()=>isSkills.value&&Boolean(skillsWorkspace.value?.panelOpen));
const skillsContextBlocked=computed(()=>isSkills.value&&Boolean(skillsWorkspace.value?.contextBlocked));
const chatAuthoringRevision=ref(0);
const chatAuthoring=createChatArtifactAuthoring({
  currentContextKey:()=>artifactsContextKey(props.activeContext),
  acceptLaunch:id=>{const accepted=artifactsWorkspace.value?.acceptAuthoringLaunch(id)??false;if(accepted)skillsChatAuthoring.retireContext();return accepted;},
  navigateToChat:()=>navigateTo(chatPath,false),
});
const unsubscribeChatAuthoring=chatAuthoring.subscribe(()=>chatAuthoringRevision.value++);
const skillsChatAuthoring=createChatSkillsAuthoring({currentContextKey:()=>skillsContextKey(props.activeContext),navigateToChat:intent=>navigateTo(contextUrl(new URL(`${chatPath}?prefill=${intent.prefill}`,window.location.origin),intent.context),false)});
const unsubscribeSkillsChat=skillsChatAuthoring.subscribe(()=>chatAuthoringRevision.value++);
const activeChatAuthoring=computed(()=>{void chatAuthoringRevision.value;return skillsChatAuthoring.state.intent?skillsChatAuthoring:chatAuthoring;});
function chatNeedsLeaveGuard() {
  return activeChatAuthoring.value.requiresLeaveGuard || Boolean(chatWorkspace.value?.requiresLeaveGuard);
}
const chatRequiresLeave = computed(() => {
  void chatAuthoringRevision.value;
  return chatNeedsLeaveGuard();
});
const chatContextBlocked=computed(()=>{void chatAuthoringRevision.value;return activeChatAuthoring.value.contextBlocked||Boolean(chatWorkspace.value?.contextBlocked);});
onBeforeUnmount(()=>{unsubscribeChatAuthoring();unsubscribeSkillsChat();chatAuthoring.dispose();skillsChatAuthoring.dispose();});
watch([()=>props.repository,()=>props.artifactsRepository,()=>props.skillsRepository,()=>props.tenantId,()=>artifactsContextKey(props.activeContext)],()=>{chatAuthoring.retireContext();skillsChatAuthoring.retireContext();});
const artifactAuthoringHost=computed(()=>{
  const repository=artifactsRepository.value;if(!repository?.authoring)return undefined;
  return createArtifactAuthoringHost(repository,async(intent,request)=>{
    const valid=()=>!request.cancelled&&artifactsRepository.value===repository&&artifactsContextKey(props.activeContext)===intent.contextKey&&(props.tenantId===undefined||props.tenantId===intent.tenantId);
    if(!valid())throw new Error('The original artifact workspace is no longer current.');
    const signal=request.signal??new AbortController().signal;
    const providers=await props.scopeDirectory.providers(signal);
    if(!valid())throw new Error('The original artifact workspace changed.');
    const provider=providers.find(item=>item.provider_id===intent.context.provider.provider_id);
    if(!provider)throw new Error('The original artifact workspace is unavailable.');
    const context=await props.scopeDirectory.resolve(provider,intent.context.path?.scope??null,signal);
    if(!valid()||artifactsContextKey(context)!==intent.contextKey)throw new Error('The original artifact workspace could not be verified.');
    const origin=new URL(intent.origin,window.location.origin);
    if(origin.origin!==window.location.origin||origin.pathname!==artifactsPath)throw new Error('The artifact return route is unavailable.');
    if(props.tenantId!==undefined)origin.searchParams.set('tenant',props.tenantId);
    navigateTo(contextUrl(origin,context),false);
  });
});
// Optional chrome is rendered only once a scene claims it (src/lib/agents/scenes/pNN.ts).
const listHeaderActionsClaimed = claimed(agentScenes, "list-header-actions");
const sessionBridge = createSessionBridge();
const workspace = useAgentsWorkspace(() => props.repository, {
  session: sessionBridge,
  navigationHeading: currentPageHeading,
  // Main's pages own their unsaved work; browser history asks them before leaving.
  browserLeaveGuard: ()=>hostPage.value && host?.runtime.beforeLeave
    ? { required: !host.runtime.beforeLeave(), request: () => {} }
    : isEvaluations.value?{required:Boolean(evaluationsWorkspace.value?.requiresLeaveGuard),request:requestEvaluationsLeave}:isMemory.value?{required:Boolean(memoryPage.value?.requiresLeaveGuard),request:proceed=>{void requestMemoryLeave(proceed);}}:isBrand.value?{required:Boolean(brandAssetsPage.value?.requiresLeaveGuard),request:proceed=>{void requestBrandLeave(proceed);}}:isFiles.value?{required:Boolean(filesWorkspace.value?.requiresLeaveGuard),request:proceed=>{void requestFilesLeave(proceed);}}:isWiki.value?{required:Boolean(wikiWorkspace.value?.requiresLeaveGuard),request:proceed=>{void requestWikiLeave(proceed);}}:isPersonal.value?{required:Boolean(personalPage.value?.requiresLeaveGuard),request:proceed=>{void requestPersonalLeave(proceed);}}:isChat.value?{required:chatNeedsLeaveGuard(),request:proceed=>{void requestChatLeave(proceed);}}:isArtifacts.value?{required:Boolean(artifactsWorkspace.value?.requiresLeaveGuard),request:proceed=>{void requestArtifactsLeave(proceed);}}:isMentions.value?{required:Boolean(mentionsWorkspace.value?.requiresLeaveGuard),request:proceed=>{void requestMentionsLeave(proceed);}}:isSkills.value?{required:Boolean(skillsWorkspace.value?.requiresLeaveGuard),request:proceed=>{void requestSkillsLeave(proceed);}}:isGuardrails.value?{required:Boolean(guardrailsWorkspace.value?.controller.requiresLeaveGuard),request:proceed=>{void requestGuardrailsLeave(proceed);}}:isTools.value||isToolAuthoring.value?{required:toolsRequiresLeave.value,request:proceed=>{void requestToolsLeave(proceed);}}:isModelAccess.value?{required:Boolean(modelAccessWorkspace.value?.requiresLeaveGuard),request:proceed=>{void requestModelLeave(proceed);}}:null,
});
const { route, catalog, selected, rows, pageRows, page: collectionPage, pageCount, detail, resources, catalogState, detailState, resourceState, editing, draftConfig, draftInstructions, busy, saveError, configError, configDirty, instructionsDirty, dirty, canEdit, announcement, leaveOpen, menuOpen, pageHeading,
  navigationPath, navigate, navigateTo, requestLeave, replaceQuery, sort, setPage, listPath, sectionPath, loadCatalog, loadDetail, loadResources, startEditing, save, keepEditing, discardAndLeave, saveAndLeave, setAvailability, leaveGuardLabels, saveErrorHere, saveErrorTone, saveErrorTarget, savedNotice, saveStuck, leaveNotice, leaveState, leaveAlert } = workspace;
const isDetail = computed(() => route.value.kind === "detail");
const hostPage = computed(() => host?.runtime.match(route.value.pathname));
const outlet = shallowRef<HTMLElement | null>(null);
const isResource = computed(() => route.value.section !== "config" && route.value.section !== "instructions");
// Create/edit scene mount contract: see ./scene-context.ts. Scene sessions never edit this file.
const scenes = provideAgentScenes({ repository: () => props.repository, activeContext: () => props.activeContext, workspace, bridge: sessionBridge });
const sceneCompanion = computed(() => {
  const current = scenes.companion.current.value;
  return current?.owner === resourceDetailsOwner || current?.owner === promptBlockOwner ? null : current;
});
const leaveCloseButton = ref<HTMLButtonElement | null>(null);
onScopeDispose(workspace.registerControl("leaveClose", () => leaveCloseButton.value));
// A failed save is shown where the user is: the alert is brought into view from wherever Save was pressed (P02 review).
const saveAlert = ref<{ element: HTMLElement | null } | null>(null);
// A failed save is shown from wherever Save was pressed. The page goes back to its section heading, which
// sits just above the alert, so the heading stays in view and the alert is not flush under the header.
// A repeated Save that says the same thing is a new alert (keyed by the attempt), and is brought into view again.
watch(() => saveErrorHere.value && saveError.value ? `${workspace.saveAttempt.value}:${saveError.value}` : null, async message => {
  if (!message) return;
  await nextTick();
  const alert = saveAlert.value?.element;
  if (!alert) return;
  // The scroller may be inside a component's shadow tree, so the walk follows slots.
  const up = (node: HTMLElement): HTMLElement | null => node.assignedSlot ?? node.parentElement ?? ((node.getRootNode() as ShadowRoot).host as HTMLElement | undefined) ?? null;
  let scroller = up(alert);
  while (scroller && !(scroller.scrollHeight > scroller.clientHeight && /auto|scroll/.test(getComputedStyle(scroller).overflowY))) scroller = up(scroller);
  // The alert is the first thing under the section heading. When it fits from the top of the page, go
  // there: the heading stays in view and the page's own inset is above it.
  if (scroller && alert.getBoundingClientRect().bottom - scroller.getBoundingClientRect().top + scroller.scrollTop <= scroller.clientHeight) scroller.scrollTo({ top: 0 });
  else alert.scrollIntoView({ block: "nearest" });
});
/** The standing reason is shown here when Save changes is blocked and nothing on this section says why yet. */
const conflictReasonHere = computed(() => workspace.saveBlockedReason.value !== null && route.value.section !== "instructions" && !(saveErrorHere.value && workspace.saveErrorIsConflict.value));
const goToReloadInstructions = () => goToSaveTarget({ ...reloadInstructionsTarget, section: "instructions" });
/** The save alert's action: take the user to the control the save refused. */
async function goToSaveTarget(to?: { selector: string; section: "config" | "instructions" | null } | Event) {
  const target = to && "selector" in to ? to : saveErrorTarget.value;
  if (!target) return;
  // The alert is also shown on the section where Save was pressed: open the control's own section first.
  if (target.section && route.value.section !== target.section) { navigateTo(sectionPath(target.section), false);await nextTick(); }
  const named = document.querySelector<HTMLElement>(target.selector);
  if (target.selector === `#${builderHeadingId}` && !promptBuilderState(scenes).value.open) {
    instructionsViewState(scenes).value.view = "blocks";
    promptBuilderState(scenes).value.open = true;
    return;
  }
  // An Acorn Select keeps its native select out of view; its trigger is the control to focus.
  const control = named?.getClientRects().length ? named : named?.closest("acorn-select")?.querySelector<HTMLElement>("button, [role='combobox']") ?? named;
  if (!control) return;
  // A pointer press on the alert's button would otherwise leave the focus ring off.
  control.focus({ preventScroll: true, focusVisible: true } as FocusOptions);
  // Centred, so a message under the control (the models retry alert) is in view with it.
  control.scrollIntoView({ block: "center" });
}
// "Changes saved." belongs to the section it was said on.
watch(() => route.value.section, () => { savedNotice.value = null; });
watch(scenes.companion.current, opened => { if (opened) toolSelection.value = null; }, { flush: "sync" });
let demoToolsRepository: import('../../lib/tools-repository').ToolsRepository | undefined;
const toolsRepository = computed(()=>{if(!isDemo.value){return props.toolsRepository;}return demoFactories.value?(demoToolsRepository??=demoFactories.value.createDemoToolsRepository(()=>{void toolsWorkspace.value?.refreshAccess();void toolAuthoringWorkspace.value?.refreshAccess();})):undefined;});
let demoModelAccessRepository:ModelAccessRepository|null=null;
const modelAccessRepository = computed(()=>isDemo.value?(demoFactories.value?(demoModelAccessRepository??=demoFactories.value.createDemoModelAccessRepository()):null):props.modelAccessRepository??null);
const modelAccessWorkspace=ref<InstanceType<typeof ModelAccessWorkspace>|null>(null);
const modelMenuReturn=shallowRef<HTMLElement|null>(null),modelLeaveFromMenu=ref(false);
const isModelAccess = computed(() => Boolean(modelAccessRepository.value) && route.value.pathname === modelAccessPath);
watch(() => new URLSearchParams(route.value.search).get('tenant'), tenant => {
  if (!isDemo.value && props.tenantId !== undefined && tenant !== props.tenantId) emit('change-tenant', tenant);
}, { flush: 'sync' });
const isCost = computed(() => Boolean(costRepository.value) && route.value.pathname === costPath);
const costKey = computed(() => isDemo.value?JSON.stringify([costContextKey(props.activeContext),costSessionKey(props.repository)]):props.costRepository?.key??'unavailable-cost');
let previousCostKey='',previousCostRepository:CostRepository|null=null;
const costRepository=computed(()=>{if(!isDemo.value)return props.costRepository??null;if(!demoFactories.value)return null;const key=costKey.value;if(key!==previousCostKey||!previousCostRepository){previousCostKey=key;previousCostRepository=demoFactories.value.createDemoCostRepository(props.activeContext,fetch,costSessionKey(props.repository));}return previousCostRepository;});
const usageKey=computed(()=>isDemo.value?JSON.stringify([costContextKey(props.activeContext),costSessionKey(props.repository)]):props.usageRepository?.key??'unavailable-usage');
let previousUsageKey='',previousUsageRepository:UsageRepository|null=null;
const usageRepository=computed(()=>{if(!isDemo.value)return props.usageRepository??null;if(!demoFactories.value)return null;const key=usageKey.value;if(key!==previousUsageKey||!previousUsageRepository){previousUsageKey=key;previousUsageRepository=demoFactories.value.createDemoUsageRepository(props.activeContext);}return previousUsageRepository;});
const isUsage = computed(() => route.value.pathname === usagePath && Boolean(usageRepository.value));
watch(usageKey,async()=>{const accepted=usageKey.value;if(!isUsage.value)return;await nextTick();requestAnimationFrame(()=>{if(isUsage.value&&usageKey.value===accepted)currentPageHeading()?.focus({preventScroll:true});});});
watch(costKey,async()=>{const accepted=costKey.value;if(!isCost.value)return;await nextTick();requestAnimationFrame(()=>{if(isCost.value&&costKey.value===accepted)currentPageHeading()?.focus({preventScroll:true});});});
let demoLabInstance: ReturnType<DemoWorkspaceRepositories['createDemoLabRepository']> | undefined;
function getDemoLab() {
  return demoFactories.value ? (demoLabInstance ??= demoFactories.value.createDemoLabRepository()) : undefined;
}
const labRepository = computed<ExperimentsRepository | undefined>(() => isDemo.value ? getDemoLab() : props.experimentsRepository);
const labSkillsRepository = computed(() => isDemo.value
  ? demoFactories.value?.createDemoSkillsRepository(props.activeContext)
  : props.skillsRepository);
let demoTopicAnalyticsInstance: TopicAnalyticsRepository | undefined;
const activeAnalyticsRepository = computed<TopicAnalyticsRepository | undefined>(() => {
  if (!isDemo.value) return props.analyticsRepository;
  const demoLab = getDemoLab();
  return demoFactories.value && demoLab ? (demoTopicAnalyticsInstance ??= demoFactories.value.createDemoTopicAnalytics(demoLab)) : undefined;
});
const isAnalytics = computed(() => route.value.pathname === topicAnalyticsPath);
const isTopics = computed(() => route.value.pathname === topicsPath);
const isTaggingModel = computed(() => isTaggingModelRoute(route.value.pathname, route.value.search));
let demoTopicsRepository: TopicsRepository | undefined;
const topicsRepository = computed(() => isDemo.value ? (demoFactories.value ? (demoTopicsRepository ??= demoFactories.value.createDemoTopicsRepository()) : undefined) : props.topicsRepository);
const topicsController = useTopicsWorkspace(() => topicsRepository.value, () => isTopics.value);
const topicsExplorerSearch = computed(() => !isDemo.value && props.activeContext.path
  ? "?" + new URLSearchParams({ provider: props.activeContext.provider.provider_id, scopeType: "tenant" })
  : "");
const hasBodyPageHeading = computed(() => isTopics.value || isTaggingModel.value || isPersonal.value || isAnalytics.value || isCost.value || route.value.pathname === routedViews.usage.path && Boolean(usageRepository.value));
let demoExplorerInstance: ExplorerRepository | undefined;
const activeExplorerRepository = computed<ExplorerRepository | null>(() => {
  if (!isDemo.value) return props.explorerRepository ?? null;
  const demoLab = getDemoLab();
  return demoFactories.value && demoLab ? (demoExplorerInstance ??= demoFactories.value.createDemoAdminExplorer(demoLab)) : null;
});
const explorerRoute = computed(() => parseExplorerRoute(route.value.pathname, route.value.search));
const explorerWorkspace = ref<InstanceType<typeof AdminExplorerWorkspaceType> | null>(null);
const labRoute = computed(() => parseLabRoute(route.value.pathname, route.value.search));
function openAdoptedAgent(id: string) {
  void loadCatalog();
  navigateTo(`${chatPath}?layout=focused&agent=${encodeURIComponent(id)}`, false);
}
const evaluationsWorkspace = ref<InstanceType<typeof EvaluationsWorkspaceType> | null>(null);
const evaluationSetActions = ref<HTMLElement | null>(null);
const evaluationCreationTarget = ref<HTMLElement | null>(null);
let demoEvaluations: EvaluationsRepository | undefined;
const isEvaluations = computed(() => route.value.pathname === evaluationsPath);
const evaluationsRepository = computed(() => isDemo.value && (isEvaluations.value || isChat.value)
  ? (demoFactories.value ? (demoEvaluations ??= demoFactories.value.createDemoEvaluationsRepository()) : undefined) : props.evaluationsRepository);
const chatQuestionSets = computed(() => evaluationsRepository.value && {
  repository: chatEvaluationsRepository(evaluationsRepository.value), href: navigationPath, navigate: navigationLink,
});
const evaluationHash = computed(() => { void route.value; return window.location.hash; });
const isLab = computed(() => Boolean(labRepository.value && labRoute.value?.page === "experiments"));
const labWorkspace = ref<InstanceType<typeof AgentLabWorkspaceType> | null>(null);
const isTools = computed(() => Boolean(isDemo.value||props.toolsRepository) && route.value.pathname === toolsPath);
const isToolsCatalog = computed(() => isTools.value && toolsSection(route.value.search) === 'tools');
const toolAuthoringWorkspace=ref<InstanceType<typeof ToolAuthoringWorkspaceType>|null>(null),toolDraftPanel=ref<InstanceType<typeof ToolDraftArtifactType>|null>(null);
const toolDraftFocus=panelFocusGuard(()=>toolAuthoringWorkspace.value?.draftView?.identity,()=>agentWorkArea.value);
watch([()=>toolAuthoringWorkspace.value?.draftView?.identity,toolDraftPanel],async([id,panel])=>{if(!id||!panel)return;await nextTick();if(toolDraftFocus()&&toolAuthoringWorkspace.value?.draftView?.identity===id)toolDraftPanel.value?.focusHeading();});
const restoreToolsHeading = ref(false);
watch([isToolAuthoring, toolAuthoringWorkspace], async ([active, workspace], [previous]) => {
  if (active !== previous) restoreToolsHeading.value = !active && Boolean(previous) && isTools.value;
  if (active && workspace) {
    await nextTick();
    toolAuthoringWorkspace.value?.focusHeading();
  }
});
const knowledgeBasesRepository = computed(() => isDemo.value ? (demoFactories.value ? demoFactories.value.createDemoKnowledgeBasesRepository(props.activeContext) : null) : props.knowledgeBasesRepository ?? null);
const isKnowledgeBases = computed(() => Boolean(knowledgeBasesRepository.value) && route.value.pathname === knowledgeBasesPath);
const knowledgeBaseCreations=createKnowledgeBaseCreationStore();
const knowledgeBaseRowOperations=createKnowledgeBaseRowOperations();
const kbRecoveryPanel=ref<InstanceType<typeof KnowledgeBaseRecoveryPanelType>|null>(null);
const kbAvailabilityActivity=createKbAvailabilityActivity();
const kbReplacementActivity=createKbReplacementActivity();
const kbConfigurationActivity=createKbConfigurationActivity();
const kbIndexActivity=createKbIndexActivity();
const kbIndexInlineId=computed(()=>isKnowledgeBases.value&&knowledgeBasesWorkspace.value?.record&&knowledgeBasesWorkspace.value.detailTab==='overview'&&!['loading','retrieve-error','content-error'].includes(knowledgeBasesWorkspace.value.detailState)?knowledgeBasesWorkspace.value.detailId??undefined:undefined);
const kbIndexInlineContext=computed(()=>kbIndexInlineId.value?knowledgeBaseContextKey.value:undefined);
const kbIndexHeaderVisible=computed(()=>kbIndexActivity.retired.value||kbIndexActivity.entries.value.some(entry=>entry.contextKey!==kbIndexInlineContext.value||entry.before.detail.id!==kbIndexInlineId.value));
const kbConfigurationInlineId=computed(()=>isKnowledgeBases.value&&knowledgeBasesWorkspace.value?.record&&knowledgeBasesWorkspace.value.detailTab==='overview'&&!['loading','retrieve-error','content-error'].includes(knowledgeBasesWorkspace.value.detailState)?knowledgeBasesWorkspace.value.detailId??undefined:undefined);
const kbConfigurationInlineContext=computed(()=>kbConfigurationInlineId.value?knowledgeBaseContextKey.value:undefined);
const kbConfigurationHeaderVisible=computed(()=>kbConfigurationActivity.retired.value||kbConfigurationActivity.entries.value.some(entry=>entry.contextKey!==kbConfigurationInlineContext.value||entry.before.detail.id!==kbConfigurationInlineId.value));
const kbReplacementInlineId=computed(()=>isKnowledgeBases.value&&knowledgeBasesWorkspace.value?.record&&knowledgeBasesWorkspace.value.detailTab==='files'&&!['loading','retrieve-error','content-error','pending'].includes(knowledgeBasesWorkspace.value.detailState)?knowledgeBasesWorkspace.value.detailId??undefined:undefined);
const kbReplacementInlineContext=computed(()=>kbReplacementInlineId.value?knowledgeBaseContextKey.value:undefined);
const kbReplacementHeaderVisible=computed(()=>kbReplacementActivity.retired.value||kbReplacementActivity.entries.value.some(entry=>entry.contextKey!==kbReplacementInlineContext.value||entry.kbId!==kbReplacementInlineId.value));
const kbReplacementBlockedIds=computed(()=>new Set([...kbReplacementActivity.entries.value.filter(entry=>entry.contextKey===knowledgeBaseContextKey.value&&kbReplacementActivity.blocked(entry.contextKey,entry.kbId)).map(entry=>entry.kbId),...kbConfigurationActivity.entries.value.filter(entry=>entry.contextKey===knowledgeBaseContextKey.value&&kbConfigurationNeedsReview(entry)).map(entry=>entry.before.detail.id),...kbAvailabilityActivity.entries.value.filter(entry=>entry.contextKey===knowledgeBaseContextKey.value&&kbAvailabilityActivity.blocked(entry.contextKey,entry.id)).map(entry=>entry.id),...kbIndexActivity.entries.value.filter(entry=>entry.contextKey===knowledgeBaseContextKey.value&&kbIndexActivity.blocked(entry.contextKey,entry.before.detail.id)).map(entry=>entry.before.detail.id)]));
const kbReplacementExternalBusy=computed(()=>Boolean(knowledgeBasesWorkspace.value?.detailId&&(knowledgeBaseFileOperations.entries.value.some(entry=>entry.contextKey===knowledgeBaseContextKey.value&&entry.kbId===knowledgeBasesWorkspace.value?.detailId&&knowledgeBaseFileOperationBusy(entry))||knowledgeBaseRowOperations.entries.value.some(entry=>entry.contextKey===knowledgeBaseContextKey.value&&entry.id===knowledgeBasesWorkspace.value?.detailId&&rowOperationBusy(entry)))));
const creationSessionEnded=ref(false);
const kbPrivateRetired=computed(()=>creationSessionEnded.value||kbAvailabilityActivity.retired.value||kbReplacementActivity.retired.value||kbConfigurationActivity.retired.value||kbIndexActivity.retired.value);
const kbAvailabilityInlineId=computed(()=>isKnowledgeBases.value&&knowledgeBasesWorkspace.value?.record&&knowledgeBasesWorkspace.value.detailTab==='overview'&&!['loading','retrieve-error','content-error'].includes(knowledgeBasesWorkspace.value.detailState)?knowledgeBasesWorkspace.value.detailId??undefined:undefined);
const kbAvailabilityInlineContext=computed(()=>kbAvailabilityInlineId.value?knowledgeBaseContextKey.value:undefined);
const kbAvailabilityHeaderVisible=computed(()=>kbAvailabilityActivity.retired.value||kbAvailabilityActivity.entries.value.some(entry=>entry.contextKey!==kbAvailabilityInlineContext.value||entry.id!==kbAvailabilityInlineId.value));
const kbDepartureNeeded=computed(()=>kbAvailabilityActivity.entries.value.some(entry=>entry.phase==='pending'||entry.phase==='uncertain')||kbReplacementActivity.entries.value.some(kbReplacementNeedsDepartureGuard)||kbConfigurationActivity.entries.value.some(kbConfigurationNeedsReview)||kbIndexActivity.entries.value.some(kbIndexNeedsDepartureGuard));
const kbDepartureKind=ref<'change-workspace'|'sign-out'|null>(null),kbDepartureReturn=shallowRef<HTMLElement|null>(null);let kbDepartureAction:(()=>void)|null=null;
function decideKbDeparture(confirm:boolean){const action=kbDepartureAction;kbDepartureAction=null;kbDepartureKind.value=null;if(confirm)action?.();}
function kbRecoveryBeforeUnload(event:BeforeUnloadEvent){if(kbDepartureNeeded.value){event.preventDefault();event.returnValue='';}}
onMounted(()=>window.addEventListener('beforeunload',kbRecoveryBeforeUnload));
onBeforeUnmount(()=>{window.removeEventListener('beforeunload',kbRecoveryBeforeUnload);kbDepartureAction=null;kbAvailabilityActivity.retire();kbReplacementActivity.retire();kbConfigurationActivity.retire();kbIndexActivity.retire();});
watch([creationSessionEnded,kbAvailabilityActivity.retired,kbReplacementActivity.retired,kbConfigurationActivity.retired,kbIndexActivity.retired],ended=>{if(ended.some(Boolean)){kbAvailabilityActivity.retire();kbReplacementActivity.retire();kbConfigurationActivity.retire();kbIndexActivity.retire();kbDepartureAction=null;kbDepartureKind.value=null;kbDepartureReturn.value=null;}},{flush:'sync'});

const knowledgeBaseFileOperations=createKnowledgeBaseFileOperations();
const knowledgeBaseContextKey=computed(()=>knowledgeBasesContextKey(props.activeContext));
const knowledgeBaseTargetLabel=computed(()=>knowledgeBaseContextLabel(props.activeContext));
const knowledgeBasesHost = shallowRef<KnowledgeBasesHost | null>(null);
const knowledgeBasesWorkspace=ref<InstanceType<typeof KnowledgeBasesWorkspaceType>|null>(null);
const knowledgeBasePanel=ref<InstanceType<typeof KnowledgeBaseDetailType>|null>(null);

async function refreshKnowledgeBaseAfterReplacement(){
 const workspace=knowledgeBasesWorkspace.value,id=workspace?.detailId;if(!workspace||!id)return;
 await workspace.loadDetail(undefined,true);await nextTick();
 if(knowledgeBasesWorkspace.value===workspace&&workspace.detailId===id&&document.activeElement===document.body)knowledgeBasePanel.value?.focusHeading();
}
watch(kbIndexActivity.entries,(entries,previousEntries)=>{
 const workspace=knowledgeBasesWorkspace.value;
 if(!workspace?.detailId)return;
 const entry=entries.find(item=>item.contextKey===knowledgeBaseContextKey.value&&item.before.detail.id===workspace.detailId);
 const phase=entry?.verification?.phase;
 if(phase!=='completed'&&phase!=='empty')return;
 if(previousEntries.find(item=>item.key===entry?.key)?.verification?.phase===phase)return;
 workspace.searchState.markIndexUpdated();
 void refreshKnowledgeBaseAfterReplacement();
});
const kbRecoveryFocus=panelFocusGuard(()=>knowledgeBasesWorkspace.value?.recoveryOpen,()=>agentWorkArea.value);
watch([()=>knowledgeBasesWorkspace.value?.recoveryOpen,kbRecoveryPanel],async([open,panel])=>{if(open&&panel){await nextTick();if(kbRecoveryFocus())kbRecoveryPanel.value?.focusHeading();}});
let lastFocusedKbPanel: InstanceType<typeof KnowledgeBaseDetailType> | null = null;
const kbDetailFocus=panelFocusGuard(()=>knowledgeBasesWorkspace.value?.detailId,()=>agentWorkArea.value);
watch([()=>knowledgeBasesWorkspace.value?.detailId,knowledgeBasePanel],async([id,panel])=>{
  if(!id||!panel){if(!id)lastFocusedKbPanel=null;return;}
  if(panel===lastFocusedKbPanel)return;
  lastFocusedKbPanel=panel;
  await nextTick();
  if(kbDetailFocus()&&knowledgeBasesWorkspace.value?.detailId===id&&knowledgeBasePanel.value===panel)panel.focusHeading();
});
let knowledgeBasesHostRequest: AbortController | null = null;
async function loadKnowledgeBasesHost() {
  knowledgeBasesHostRequest?.abort();knowledgeBasesHost.value = null;
  const repository = knowledgeBasesRepository.value;
  if (!repository) return;
  const current = knowledgeBasesHostRequest = new AbortController();
  try {
    const result = await repository.host(current.signal);
    if (current === knowledgeBasesHostRequest && !current.signal.aborted) knowledgeBasesHost.value = result;
  } catch {
    if (current === knowledgeBasesHostRequest && !current.signal.aborted) knowledgeBasesHost.value = { enabled: true, state: 'verification-error' };
  }
}
watch([isDemo, knowledgeBasesRepository], loadKnowledgeBasesHost, { immediate: true });
onBeforeUnmount(() => { knowledgeBasesHostRequest?.abort();knowledgeBasesHostRequest = null; });
const toolSelection = shallowRef<{ tool: CatalogRow; source: HTMLButtonElement; fallback: HTMLInputElement | null } | null>(null);
const toolPanel = ref<InstanceType<typeof ToolDetailsPanelType> | null>(null);
const toolsWorkspace = ref<InstanceType<typeof ToolsPageType> | null>(null), toolsHost = shallowRef<ToolsHost | null>(null);
const sectionLayout = ref<InstanceType<typeof WorkspaceSectionLayout> | InstanceType<typeof AcornMainWorkArea> | null>(null);
function currentPageHeading() {
  if (outlet.value) return outlet.value.querySelector<HTMLElement>("h1[tabindex]") ?? outlet.value;
  if (hasBodyPageHeading.value) return document.getElementById("agents-page-heading");
  if (isTools.value) return toolsWorkspace.value?.headingElement() ?? pageHeading.value;
  const layout = sectionLayout.value;
  return layout && "headingElement" in layout ? layout.headingElement() : pageHeading.value;
}
watchPostEffect(onCleanup => {
  if (!restoreToolsHeading.value) return;
  if (!isTools.value) {
    restoreToolsHeading.value = false;
    return;
  }
  const workspace = toolsWorkspace.value;
  if (!workspace) return;
  const frame = requestAnimationFrame(() => {
    const heading = workspace.headingElement();
    if (!heading?.isConnected) return;
    restoreToolsHeading.value = false;
    void settleToolsFocus(heading, true, () => isTools.value && toolsWorkspace.value === workspace);
  });
  onCleanup(() => cancelAnimationFrame(frame));
});
const mcpServerPanel=ref<InstanceType<typeof McpServerPanelType>|null>(null),mcpCatalogPanel=ref<InstanceType<typeof McpCatalogType>|null>(null);
const mcpCatalogFocus=panelFocusGuard(()=>toolsWorkspace.value?.mcpCatalogView?.identity,()=>agentWorkArea.value);
watch([()=>toolsWorkspace.value?.mcpCatalogView?.identity,mcpCatalogPanel],async([identity,panel])=>{if(!identity||!panel)return;await nextTick();if(mcpCatalogFocus()&&toolsWorkspace.value?.mcpCatalogView?.identity===identity)mcpCatalogPanel.value?.focusHeading();});
const integrationPanel=ref<InstanceType<typeof IntegrationPanelType>|null>(null);
const integrationFocus=panelFocusGuard(()=>toolsWorkspace.value?.integrationView?`${toolsWorkspace.value.integrationView.identity}:${toolsWorkspace.value.integrationView.mode}`:null,()=>agentWorkArea.value);
watch([
  () => toolsWorkspace.value?.integrationView?.identity,
  () => toolsWorkspace.value?.integrationView?.mode === 'create',
  integrationPanel,
], async ([identity, creating, panel]) => {
  if (!identity || !panel) return;
  await nextTick();
  const current = toolsWorkspace.value?.integrationView;
  if (integrationFocus() && current?.identity === identity && (current.mode === 'create') === creating) {
    integrationPanel.value?.focusHeading();
  }
});
const mcpServerFocus=panelFocusGuard(()=>toolsWorkspace.value?.mcpView?.identity,()=>agentWorkArea.value);
watch([()=>toolsWorkspace.value?.mcpView?.identity,mcpServerPanel],async([identity,panel])=>{if(!identity||!panel)return;await nextTick();if(mcpServerFocus()&&toolsWorkspace.value?.mcpView?.identity===identity)mcpServerPanel.value?.focusHeading();});
const toolModule = shallowRef<{ initial: ToolModuleDraft | null; source: HTMLButtonElement; epoch: number } | null>(null), toolUploadPanel = ref<InstanceType<typeof ToolUploadPanelType> | null>(null);
const toolUploadFocus = panelFocusGuard(() => toolModule.value?.epoch, () => agentWorkArea.value);
watch([() => toolModule.value?.epoch, toolUploadPanel], async ([epoch, panel]) => {
  if (!epoch || !panel) return;
  await nextTick();
  if (toolUploadFocus() && toolModule.value?.epoch === epoch) toolUploadPanel.value?.focusHeading();
});
const toolFocus = panelFocusGuard(() => toolSelection.value?.tool.id, () => agentWorkArea.value);
watch([() => toolSelection.value?.tool.id, toolPanel], async ([id, panel]) => {
  if (!id || !panel) return;
  await nextTick();
  if (toolFocus() && toolSelection.value?.tool.id === id) toolPanel.value?.focusHeading();
});
const toolsRouteContextPending=ref(false),toolsRouteContextError=ref('');let toolsRouteContextRequest:AbortController|null=null;
async function resolveToolsRouteContext(){
 toolsRouteContextRequest?.abort();toolsRouteContextRequest=null;toolsRouteContextPending.value=false;toolsRouteContextError.value='';if(!isTools.value&&!isToolAuthoring.value)return;
 const params=new URLSearchParams(route.value.search),providerId=params.get('provider'),scopeType=params.get('scopeType'),scopeId=params.get('scopeId');if(!providerId&&!scopeType&&!scopeId)return;
 if(!providerId||!scopeType||scopeType!=='tenant'&&!scopeId){toolsRouteContextError.value='The Tools workspace link is incomplete. Choose an authorized workspace.';return;}
 const target=scopeType==='tenant'?null:{provider:providerId,scope_type:scopeType,scope_id:scopeId!},current=props.activeContext;
 if(current.provider.provider_id===providerId&&(target?Boolean(current.path&&sameRef(current.path.scope,target)):current.path===null))return;
 const request=toolsRouteContextRequest=new AbortController(),location=route.value.pathname+route.value.search;toolsRouteContextPending.value=true;toolsHost.value=null;toolSelection.value=null;toolModule.value=null;decideToolsLeave(false);
 try{const provider=(await props.scopeDirectory.providers(request.signal)).find(item=>item.provider_id===providerId);if(!provider)throw new Error('Unavailable provider.');const context=await props.scopeDirectory.resolve(provider,target,request.signal);if(context.provider.provider_id!==providerId||target&&(!context.path||!sameRef(context.path.scope,target))||!target&&context.path)throw new Error('The Tools workspace did not match this link.');if(context.path)validateContext(context.provider,context.path);if(request!==toolsRouteContextRequest||request.signal.aborted||location!==route.value.pathname+route.value.search)return;emit('apply-context',context);
 }catch{if(request===toolsRouteContextRequest&&!request.signal.aborted){toolsRouteContextPending.value=false;toolsRouteContextError.value='This Tools workspace could not be authorized. Retry or choose a workspace.';}}
}
watch([()=>route.value.pathname,()=>route.value.search,()=>props.activeContext],()=>{void resolveToolsRouteContext();});
onBeforeUnmount(()=>toolsRouteContextRequest?.abort());
const moduleNotice = ref(''), moduleNoticeError = ref(false);let moduleEpoch = 0;
const toolsLeaveOpen=ref(false),toolsLeaveReturn=shallowRef<HTMLElement|null>(null);let toolsLeaveResolve:((accepted:boolean)=>void)|null=null;
const toolsBusy=computed(()=>Boolean(toolPanel.value?.busy||toolUploadPanel.value?.busy||toolsWorkspace.value?.pending));
const toolsRequiresLeave=computed(()=>isToolAuthoring.value?Boolean(toolAuthoringWorkspace.value?.requiresLeaveGuard):toolsBusy.value||Boolean(toolPanel.value?.dirty||toolUploadPanel.value?.dirty||toolsWorkspace.value?.requiresLeaveGuard));
function decideToolsLeave(accepted:boolean){const target=toolsLeaveReturn.value;toolsLeaveOpen.value=false;toolsLeaveResolve?.(accepted);toolsLeaveResolve=null;if(!accepted)void nextTick().then(()=>settleToolsFocus(target,true,()=>!toolsLeaveOpen.value&&Boolean(toolSelection.value||toolModule.value)));}
async function allowToolTaskLeave(){
 if(toolsBusy.value){moduleNotice.value='The current Tools task is still pending. Wait for its result before leaving.';return false;}
 if(!toolPanel.value?.dirty&&!toolUploadPanel.value?.dirty)return true;if(toolsLeaveResolve)return false;
 const captured=JSON.stringify([toolsContextKey(props.activeContext),toolsHost.value?.identity,toolSelection.value?.tool.id,toolModule.value?.epoch]);toolsLeaveReturn.value=toolsLeaveReturnTarget();toolsLeaveOpen.value=true;
 const accepted=await new Promise<boolean>(resolve=>toolsLeaveResolve=resolve);return accepted&&captured===JSON.stringify([toolsContextKey(props.activeContext),toolsHost.value?.identity,toolSelection.value?.tool.id,toolModule.value?.epoch]);
}
async function leaveToolTask(){if(!await allowToolTaskLeave())return false;toolSelection.value=null;toolModule.value=null;return true;}
async function requestToolsLeave(action:()=>void,origin?:HTMLElement){const owner=JSON.stringify([toolsContextKey(props.activeContext),toolsHost.value?.identity]);const accept=()=>{if(owner===JSON.stringify([toolsContextKey(props.activeContext),toolsHost.value?.identity]))action();};if(isToolAuthoring.value&&toolAuthoringWorkspace.value){await toolAuthoringWorkspace.value.requestWorkspaceLeave(action,origin);return;}if(isTools.value&&toolsWorkspace.value){await toolsWorkspace.value.requestWorkspaceLeave(accept,origin);return;}action();}
async function openToolModule(source: HTMLButtonElement, initial: ToolModuleDraft | null = null) {
  if (!isTools.value || toolsHost.value?.state !== 'ready' || !toolsHost.value.permissions.manage || toolsHost.value.configurationScope==='override'||toolUploadPanel.value?.busy) return;
  const returnSource=initial&&toolSelection.value?toolSelection.value.source:source;
  await requestToolsLeave(()=>{toolSelection.value = null;toolModule.value = { initial, source:returnSource, epoch: ++moduleEpoch };moduleNotice.value = '';moduleNoticeError.value = false;},source);
}
function launchToolAuthoring(source:HTMLButtonElement){if(!isTools.value||toolsHost.value?.state!=='ready'||!toolsHost.value.permissions.manage||toolsHost.value.configurationScope==='override'||toolsHost.value.authoring?.send===false)return;void requestToolsLeave(()=>navigateTo(toolAuthoringPath(route.value.search),false),source);}
function launchSkillsAuthoring(_source:HTMLButtonElement) {
  if (!isSkills.value || !skillsWorkspace.value?.canAuthoring) return;
  const context=structuredClone({provider:toRaw(props.activeContext.provider),path:props.activeContext.path?toRaw(props.activeContext.path):null}),contextKey=skillsContextKey(context),origin=window.location.pathname+window.location.search+window.location.hash;
  const intent:SkillsAuthoringIntent={id:crypto.randomUUID(),contextKey,context,origin,prompt:SKILLS_AUTHORING_PROMPT,prefill:SKILLS_AUTHORING_PREFILL,autoSend:true};
  const repository=props.repository,skillsOwner=props.skillsRepository,tenant=props.tenantId,directory=props.scopeDirectory,demo=isDemo.value;
  if(!demo&&!skillsOwner)return;
  let host:SkillsAuthoringHost;
  const onCreated=async(_receipt:SkillsAuthoringCreated,signal:AbortSignal)=>{
    const current=()=>!signal.aborted&&isDemo.value===demo&&isChat.value&&props.repository===repository&&props.skillsRepository===skillsOwner&&props.tenantId===tenant&&props.scopeDirectory===directory&&skillsContextKey(props.activeContext)===contextKey&&skillsChatAuthoring.state.intent===intent&&skillsChatAuthoring.host===host;
    const assertCurrent=()=>{if(!current())throw new Error('The original Skills workspace is no longer current.');};
    assertCurrent();
    const providers=await directory.providers(signal);assertCurrent();
    const provider=providers.find(item=>item.provider_id===context.provider.provider_id);
    if(!provider)throw new Error('The original Skills provider is unavailable.');
    const verified=await directory.resolve(provider,context.path?.scope??null,signal);assertCurrent();
    if(skillsContextKey(verified)!==contextKey)throw new Error('The original Skills workspace could not be verified.');
    const target=new URL(intent.origin,window.location.origin);
    if(target.origin!==window.location.origin||target.pathname!=='/configuration/skills')throw new Error('The Skills return route is unavailable.');
    const path=target.pathname+target.search+target.hash;
    const allowed=await skillsChatAuthoring.requestWorkspaceLeave(async()=>{
      await host.verifyOwner?.(signal);assertCurrent();navigateTo(path,false);
      if(window.location.pathname+window.location.search+window.location.hash!==path)throw new Error('Return to Skills did not complete.');
    });
    if(!allowed)throw new Error('Return to Skills was not accepted.');
    await nextTick();
    if(isDemo.value===demo&&isSkills.value&&props.repository===repository&&props.skillsRepository===skillsOwner&&props.tenantId===tenant&&skillsContextKey(props.activeContext)===contextKey&&window.location.pathname+window.location.search+window.location.hash===path)skillsWorkspace.value?.focusCreate();
  };
  if(demo&&!demoFactories.value)return;
  host=demo?demoFactories.value!.createDemoSkillsAuthoringHost(context,onCreated):createSdkSkillsAuthoringHost({repository:skillsOwner!,intent,onCreated});
  chatAuthoring.retireContext();
  void skillsChatAuthoring.bridge.launch(intent,host);
}
async function closeToolModule(force=false) {
  if(!force&&!await allowToolTaskLeave())return;
  const source = toolModule.value?.source;
  const target = () => {
    if (source?.isConnected) return source;
    const current = source?.id ? document.getElementById(source.id) : null;
    return current ?? document.getElementById('catalog-search-tools');
  };
  const recover = !force || document.activeElement === document.body || Boolean(document.getElementById('tool-upload-panel')?.contains(document.activeElement));
  const restoreFocus = recover ? prepareToolsDrawerCloseFocus(target, () => isToolsCatalog.value) : undefined;
  toolModule.value = null;
  await nextTick();
  await restoreFocus?.();
}
async function retryModuleRefresh() {
  const key = toolsContextKey(props.activeContext), message = moduleNotice.value.split(' The catalog')[0];
  try { await refreshTools();if (key !== toolsContextKey(props.activeContext)) return;moduleNoticeError.value = false;moduleNotice.value = message; }
  catch { if (key === toolsContextKey(props.activeContext)) { moduleNoticeError.value = true;moduleNotice.value = message + ' The catalog could not be refreshed.'; } }
}
async function moduleUploaded(result: ToolModuleImportResult,origin:import('../../lib/tools-repository').ToolsOperationContext) {
  if(!toolsHost.value||origin.key!==toolsContextKey(props.activeContext)||toolsResourceKey(origin)!==toolsResourceKey({key:toolsContextKey(props.activeContext),host:toolsHost.value}))return;
  const target = toolModule.value?.source, key = toolsContextKey(props.activeContext),active=toolsActiveElement(),external=active&&active!==document.body&&!document.getElementById('tool-upload-panel')?.contains(active)?active:null;
  const created = result.tools.filter(tool => tool.status === 'created').length, updated = result.tools.filter(tool => tool.status === 'updated').length;
  moduleNotice.value = result.tools.length ? 'Imported ' + result.module_name + ': ' + created + ' created, ' + updated + ' updated.' : 'Imported ' + result.module_name + '. No tools were returned.';
  await closeToolModule(true);await retryModuleRefresh();await nextTick();
  if(external)await settleToolsFocus(external,true,()=>key===toolsContextKey(props.activeContext)&&!toolModule.value,[target]);
  if (!external&&key === toolsContextKey(props.activeContext) && !toolModule.value && target?.isConnected && document.activeElement === document.body) target.focus({ preventScroll: true });
}
function updateToolSummary(tool: CatalogRow) { if (toolSelection.value?.tool.id === tool.id) toolSelection.value = { ...toolSelection.value, tool }; }
function changeToolsHost(host: ToolsHost | null) { const changed=JSON.stringify(host?.identity)!==JSON.stringify(toolsHost.value?.identity);if(!host||changed){toolSelection.value=null;toolModule.value=null;moduleNotice.value='';moduleNoticeError.value=false;decideToolsLeave(false);}toolsHost.value=host; }
async function refreshTools() {
  const key = toolsContextKey(props.activeContext), workspace = toolsWorkspace.value;
  if (!workspace) throw new Error('Tools catalog unavailable.');
  const rows = await workspace.refreshTools();
  if (key !== toolsContextKey(props.activeContext) || workspace !== toolsWorkspace.value) throw new Error('Tools workspace changed.');
  const tool = rows.find(row => row.id === toolSelection.value?.tool.id);if (tool) updateToolSummary(tool);
}
async function maintainedTool(replacementId:string|null){
  const key=toolsContextKey(props.activeContext),workspace=toolsWorkspace.value,selection=toolSelection.value;if(!workspace||!selection)throw new Error('Tools catalog unavailable.');
  const rows=await workspace.refreshTools();if(key!==toolsContextKey(props.activeContext)||workspace!==toolsWorkspace.value||toolSelection.value!==selection)throw new Error('Tools workspace changed.');
  if(replacementId){const tool=rows.find(row=>row.id===replacementId);if(!tool)throw new Error('The replacement tool could not be found in the catalog.');toolSelection.value={...selection,tool};}
  else{if(rows.some(row=>row.id===selection.tool.id))throw new Error('Deletion was accepted but this tool is still in the catalog. Reconcile before retrying.');await toolPanel.value?.prepareDeletionClose();await closeToolDetails(true);}
}
watch(() => toolsContextKey(props.activeContext), () => { toolSelection.value = null;toolModule.value = null;moduleNotice.value = '';moduleNoticeError.value = false; });
const workspacePrimarySize = ref<number | null>(null);
// The least width the page keeps beside a details Panel, per route (Fix A). An assigned-resource section holds a
// ResourceAssignment table that cannot go under 28rem, plus the section navigation and the page inset: 736px, so a
// Panel never clips a row's View and Remove. No other page has such a table, so there the page may narrow to 640px (the most that still leaves the Panel its 320px at 1024)
// and the Panel opens beside it at 1024px instead of under it. Where the page's minimum and the companion's do not
// both fit, Acorn SplitLayout stacks the Panel under the page (it has no other narrow arrangement; recorded as a gap).
// Pages that are not agent pages (Tools, Knowledge Bases, Model Access, Cost) keep main's 560px.
const resourcePrimaryMin = 736, pagePrimaryMin = 640, otherPrimaryMin = 560;
const workspaceSplitBounds = computed(() => ({ primaryMin: route.value.kind === "other" ? otherPrimaryMin : isDetail.value && isResource.value ? resourcePrimaryMin : pagePrimaryMin, companionMin: 320 }));
const workspaceSplit=ref<InstanceType<typeof AcornSplitLayout>|null>(null),toolsNarrow=ref(false);
const artifactsNarrow=ref(false);
const mentionsNarrow=ref(false);
const guardrailsNarrow=ref(false);
const skillsNarrow=ref(false);
const toolsPanelOpen = computed(() => isTools.value && Boolean(toolModule.value || toolSelection.value || toolsWorkspace.value?.mcpView || toolsWorkspace.value?.mcpCatalogView || toolsWorkspace.value?.integrationView));
const mcpCreating = computed(() => toolsWorkspace.value?.mcpView?.mode === 'create');
const integrationCreating = computed(() => toolsWorkspace.value?.integrationView?.mode === 'create');
const toolsDetailOpen = computed(() => toolsPanelOpen.value && !toolModule.value && !mcpCreating.value && !integrationCreating.value);
const resourceDrawerPage = computed(() => isArtifacts.value || isGuardrails.value || isMentions.value || isSkills.value || isTools.value);
const workspaceWidth = ref(0);
const workspaceDrawerWidths = ref({ md: 768, lg: 1024 });
watch(() => workspaceSplit.value?.element, (element, _previous, onCleanup) => {
  if (!element) return;
  const measure = () => {
    workspaceWidth.value = element.clientWidth;
    workspaceDrawerWidths.value = { md: drawerWidth(element, 'md'), lg: drawerWidth(element, 'lg') };
  };
  measure();
  const observer = new ResizeObserver(measure);
  observer.observe(element);
  onCleanup(() => observer.disconnect());
}, { flush: 'post' });
const artifactDetailOpen = computed(() => Boolean(artifactsWorkspace.value?.companion && artifactsWorkspace.value.companion.mode !== 'create'));
const skillImport = computed(() => skillsCompanion.value?.editor?.mode === 'create' ? skillsCompanion.value.editor : null);
const mentionCreate = computed(() => mentionsCompanion.value?.creation);
const skillDetailOpen = computed(() => skillsPanelOpen.value && Boolean(skillsCompanion.value && !skillsCompanion.value.importDraft));
const workspaceDetailWidth = computed(() => {
  if (skillDetailOpen.value || artifactDetailOpen.value || memoryCompanion.value ||
    (toolsDetailOpen.value && (mcpServerPanel.value?.testOpen || integrationPanel.value?.testOpen))) return workspaceDrawerWidths.value.lg;
  if (guardrailsPanelOpen.value || toolsDetailOpen.value) return workspaceDrawerWidths.value.md;
  return null;
});
const workspaceDetailBounds = computed(() => workspaceDetailWidth.value === null || memoryCompanion.value
  ? workspaceSplitBounds.value : { ...workspaceSplitBounds.value, primaryMin: 120 });
const itemDrawerPrimarySize = computed(() => workspaceDetailWidth.value === null ? null
  : Math.max(workspaceDetailBounds.value.primaryMin, workspaceWidth.value - workspaceDetailWidth.value - 1));
const workspaceDrawerNarrow = computed(() => workspaceDetailWidth.value !== null &&
  workspaceWidth.value < workspaceSplitBounds.value.primaryMin + workspaceSplitBounds.value.companionMin + 12);
watchEffect(() => {
  skillsNarrow.value = isSkills.value && workspaceDrawerNarrow.value;
  artifactsNarrow.value = isArtifacts.value && workspaceDrawerNarrow.value;
});
const requestedWorkspaceView = computed(() => memoryCompanion.value&&memoryNarrow.value || skillDetailOpen.value&&skillsNarrow.value || guardrailsPanelOpen.value&&guardrailsNarrow.value || artifactDetailOpen.value && artifactsNarrow.value || toolsDetailOpen.value && toolsNarrow.value ? 'companion' : memoryCompanion.value || skillDetailOpen.value || guardrailsPanelOpen.value || artifactDetailOpen.value || toolAuthoringWorkspace.value?.draftView || toolsDetailOpen.value || sceneCompanion.value ? 'split' : 'primary');
watch([()=>workspaceSplit.value?.element,isMemory],([element,active],_previous,onCleanup)=>{if(!element||!active)return;const measure=()=>memoryNarrow.value=element.getBoundingClientRect().width<workspaceSplitBounds.value.primaryMin+workspaceSplitBounds.value.companionMin+12;measure();const observer=new ResizeObserver(measure);observer.observe(element);onCleanup(()=>observer.disconnect());},{flush:'post'});
const memoryFocus=panelFocusGuard(()=>memoryCompanion.value?.id,()=>agentWorkArea.value);
watch([()=>memoryCompanion.value?.id,memoryPanel],async([id,panel])=>{if(!id||!panel)return;await nextTick();if(memoryFocus()&&memoryCompanion.value?.id===id)memoryPanel.value?.focusHeading();});
const splitPanelTransition = useSplitPanelTransition(() => workspaceSplit.value?.element, () => requestedWorkspaceView.value, currentPageHeading);
const { view: workspaceView, open: workspacePanelOpen } = splitPanelTransition;
let restoreToolFocusAfterLeave: (() => Promise<void>) | undefined;
watch(workspacePanelOpen, open => { if (open) restoreToolFocusAfterLeave = undefined; }, { flush: 'sync' });

const prepareToolsDrawerCloseFocus: PrepareToolsCloseFocus = (launcher, current, preserve) => {
  const stillClosed = () => isTools.value && !toolsPanelOpen.value && current();
  if (workspaceView.value === 'companion') {
    restoreToolFocusAfterLeave = () => {
      const target = launcher();
      return settleToolsFocus(preserve ?? target, true, stillClosed, [currentPageHeading(), preserve ? target : null]);
    };
    return;
  }
  return prepareToolsCloseFocus(launcher, stillClosed, preserve);
};

watch([()=>memoryPage.value?.returnRequested,workspaceView],async([requested,view])=>{if(!requested||view!=='primary'||!isMemory.value)return;const page=memoryPage.value;await nextTick();requestAnimationFrame(()=>{if(page===memoryPage.value&&isMemory.value&&workspaceView.value==='primary')page?.restoreFocus(currentPageHeading());});},{flush:'post'});
watch([()=>workspaceSplit.value?.element,isTools],([element,active],_previous,onCleanup)=>{if(!element||!active)return;const measure=(width:number)=>toolsNarrow.value=width<workspaceSplitBounds.value.primaryMin+workspaceSplitBounds.value.companionMin+12;measure(element.getBoundingClientRect().width);const observer=new ResizeObserver(entries=>{if(entries[0])measure(entries[0].contentRect.width);});observer.observe(element);onCleanup(()=>observer.disconnect());},{flush:'post'});
const artifactFocus=panelFocusGuard(()=>artifactsWorkspace.value?.panelOpen?artifactsWorkspace.value.panelLabel:null,()=>agentWorkArea.value);
watch([()=>artifactsWorkspace.value?.panelOpen,()=>artifactsWorkspace.value?.panelLabel,artifactTypePanel],async([open,_label,panel])=>{if(open&&panel){await nextTick();if(artifactFocus()&&artifactsWorkspace.value?.panelOpen)artifactTypePanel.value?.focusHeading();}});
watch([()=>workspaceSplit.value?.element,isGuardrails],([element,active],_previous,onCleanup)=>{
  if(!element||!active)return;
  const measure=()=>guardrailsNarrow.value=element.getBoundingClientRect().width<workspaceSplitBounds.value.primaryMin+workspaceSplitBounds.value.companionMin+12;
  measure();const observer=new ResizeObserver(measure);observer.observe(element);onCleanup(()=>observer.disconnect());
},{flush:'post'});
const guardrailFocus=panelFocusGuard(()=>guardrailsSelected.value?.id,()=>agentWorkArea.value);
watch([()=>guardrailsSelected.value?.id,guardrailDetailsPanel],async([id,panel])=>{
  if(!id||!panel)return;
  await nextTick();if(guardrailFocus()&&guardrailsSelected.value?.id===id)guardrailDetailsPanel.value?.focusHeading();
});
watch([()=>workspaceSplit.value?.element,isMentions],([element,active],_previous,onCleanup)=>{
  if(!element||!active)return;
  const measure=()=>mentionsNarrow.value=element.getBoundingClientRect().width<workspaceSplitBounds.value.primaryMin+workspaceSplitBounds.value.companionMin+12;
  measure();const observer=new ResizeObserver(measure);
  observer.observe(element);onCleanup(()=>observer.disconnect());
},{flush:'post'});
const mentionFocus=panelFocusGuard(()=>mentionsPanelOpen.value?mentionsCompanion.value?.id:null,()=>agentWorkArea.value);
watch([mentionsPanelOpen,()=>mentionsCompanion.value?.id,mentionDetailsPanel],async([open,id,panel])=>{
  if(!open||!panel)return;
  await nextTick();
  if(mentionFocus()&&mentionsPanelOpen.value&&mentionsCompanion.value?.id===id)mentionDetailsPanel.value?.focusHeading();
});
const skillFocus=panelFocusGuard(()=>skillsPanelOpen.value&&skillsCompanion.value?`${skillsCompanion.value.contextKey}:${skillsCompanion.value.id}`:null,()=>agentWorkArea.value);
watch([skillsPanelOpen,()=>skillsCompanion.value?.id,()=>skillsCompanion.value?.contextKey,skillDetailsPanel],async([open,id,key,panel])=>{
  if(!open||!panel)return;
  await nextTick();
  if(skillFocus()&&skillsPanelOpen.value&&skillsCompanion.value?.id===id&&skillsCompanion.value?.contextKey===key)skillDetailsPanel.value?.focusHeading();
});
const prefetchChunk = (load: () => Promise<unknown>) => { void load().catch(() => {}); };
let prefetchTimer: ReturnType<typeof setTimeout> | null = null;
let prefetchPath: string | null = null;
function cancelPrefetch(path?: string) {
  if (path !== undefined && prefetchPath !== path) return;
  if (prefetchTimer !== null) {
    clearTimeout(prefetchTimer);
    prefetchTimer = null;
  }
  prefetchPath = null;
}
function warmWorkspaceRoute(path: string) {
  switch (path) {
    case chatPath:
      prefetchChunk(() => import('../chat/ChatWorkspace.vue'));
      return;
    case routedViews.skills.path:
      prefetchChunk(() => import('../skills/SkillsWorkspace.vue'));
      if (!isDemo.value) props.skillsRepository?.warmUp?.();
      return;
    case toolsPath:
      prefetchChunk(() => import('../tools/ToolsPage.vue'));
      if (!isDemo.value) props.toolsRepository?.warmUp?.('tools');
      return;
    case artifactsPath:
      prefetchChunk(() => import('../artifacts/ArtifactsWorkspace.vue'));
      if (!isDemo.value) props.artifactsRepository?.warmUp?.();
      return;
    case routedViews.mentions.path:
      prefetchChunk(() => import('../mentions/MentionsWorkspace.vue'));
      if (!isDemo.value) props.mentionsRepository?.warmUp?.();
      return;
    case routedViews.guardrails.path:
      prefetchChunk(() => import('../guardrails/GuardrailsPage.vue'));
      if (!isDemo.value) props.guardrailsRepository?.warmUp?.();
      return;
    case modelAccessPath:
      if (!isDemo.value) props.modelAccessRepository?.warmUp?.();
      return;
    case usagePath:
      prefetchChunk(() => import('../usage/UsageWorkspace.vue'));
      if (!isDemo.value) props.usageRepository?.warmUp?.();
      return;
    case costPath:
      prefetchChunk(() => import('../cost/CostWorkspace.vue'));
      if (!isDemo.value) props.costRepository?.warmUp?.();
      return;
    case knowledgeBasesPath:
      prefetchChunk(() => import('../knowledge-bases/KnowledgeBasesWorkspace.vue'));
      return;
    case routedViews.files.path:
      prefetchChunk(() => import('../context/FilesWorkspace.vue'));
      return;
    case routedViews.wiki.path:
      prefetchChunk(() => import('../context/WikiWorkspace.vue'));
      return;
    case routedViews.brand.path:
      prefetchChunk(() => import('../context/BrandWorkspace.vue'));
      return;
    case routedViews.memory.path:
      prefetchChunk(() => import('../context/MemoryWorkspace.vue'));
      return;
    case routedViews.aboutYou.path:
      prefetchChunk(() => import('../context/PersonalContextPage.vue'));
      return;
    case chatConfigurationPath:
      prefetchChunk(() => import('../chat-configuration/ChatConfigurationWorkspace.vue'));
      return;
    case topicsPath:
      prefetchChunk(() => import('../topics/TopicsPage.vue'));
      return;
    case topicAnalyticsPath:
      prefetchChunk(() => import('../lab/TopicAnalyticsPage.vue'));
      return;
    case evaluationsPath:
      prefetchChunk(() => import('../lab/evaluations/EvaluationsWorkspace.vue'));
      return;
    case routedViews.experiments.path:
      prefetchChunk(() => import('../lab/AgentLabWorkspace.vue'));
      return;
    case routedViews.explorer.path:
      prefetchChunk(() => import('../lab/explorer/AdminExplorerWorkspace.vue'));
      return;
    default:
      return;
  }
}
function schedulePrefetch(path: string) {
  if (workspacePath.value === path) return;
  cancelPrefetch();
  prefetchPath = path;
  prefetchTimer = setTimeout(() => {
    const target = prefetchPath;
    prefetchTimer = null;
    prefetchPath = null;
    if (target && workspacePath.value !== target) warmWorkspaceRoute(target);
  }, 75);
}
onBeforeUnmount(() => cancelPrefetch());
watch([() => props.repository, () => toolsContextKey(props.activeContext)], () => cancelPrefetch());
watch(isTools, active => {
  if (!active) return;
  prefetchChunk(() => import('../tools/ToolDetailsPanel.vue'));
  prefetchChunk(() => import('../tools/McpServerPanel.vue'));
  prefetchChunk(() => import('../tools/McpCatalog.vue'));
  prefetchChunk(() => import('../tools/IntegrationPanel.vue'));
  prefetchChunk(() => import('../tools/ToolUploadPanel.vue'));
}, { immediate: true });
watch(isToolAuthoring, active => { if (active) prefetchChunk(() => import('../tools/ToolDraftArtifact.vue')); }, { immediate: true });
watch(isKnowledgeBases, active => {
  if (!active) return;
  prefetchChunk(() => import('../knowledge-bases/KnowledgeBaseDetail.vue'));
  prefetchChunk(() => import('../knowledge-bases/KnowledgeBaseRecoveryPanel.vue'));
}, { immediate: true });
watch(isSkills, active => {
  if (!active) return;
  prefetchChunk(() => import('../skills/SkillDetailsPanel.vue'));
  prefetchChunk(() => import('../skills/SkillImportFlow.vue'));
}, { immediate: true });
watch(isArtifacts, active => {
  if (!active) return;
  prefetchChunk(() => import('../artifacts/ArtifactTypeDetails.vue'));
  prefetchChunk(() => import('../artifacts/ArtifactTypeIntake.vue'));
}, { immediate: true });
watch(isMentions, active => {
  if (!active) return;
  prefetchChunk(() => import('../mentions/MentionDetailsPanel.vue'));
  prefetchChunk(() => import('../mentions/MentionCreatePanel.vue'));
}, { immediate: true });
watch(isGuardrails, active => { if (active) prefetchChunk(() => import('../guardrails/GuardrailDetailsPanel.vue')); }, { immediate: true });
watch(isMemory, active => {
  if (!active) return;
  prefetchChunk(() => import('../context/MemoryDetailsPanel.vue'));
  prefetchChunk(() => import('../context/MemoryCreationPanel.vue'));
}, { immediate: true });
// Preserve newer focus in the catalog if an asynchronous operation closes its drawer.
let catalogReturnFocus:HTMLElement|null=null;
watch([mentionsPanelOpen,skillsPanelOpen],([mentionsOpen,skillsOpen],[hadMentions,hadSkills])=>{
  if(hadMentions&&!mentionsOpen&&workspaceView.value==='primary')void nextTick(()=>mentionsWorkspace.value?.afterDetailClose(currentPageHeading()));
  if(hadSkills&&!skillsOpen&&workspaceView.value==='primary')void nextTick(()=>skillsWorkspace.value?.afterDetailClose(currentPageHeading()));
  if((hadMentions&&!mentionsOpen)||(hadSkills&&!skillsOpen)){
    const active=document.activeElement;
    catalogReturnFocus=active instanceof HTMLElement&&active!==document.body&&!active.closest('.agents-workspace-companion')?active:null;
  }
},{flush:'sync'});
async function afterWorkspacePanelLeave(node:Element){
  const retained=catalogReturnFocus;
  catalogReturnFocus=null;
  const restoreToolsFocus = restoreToolFocusAfterLeave;
  restoreToolFocusAfterLeave = undefined;
  await splitPanelTransition.afterLeave(node);
  await restoreToolsFocus?.();
  await mentionsWorkspace.value?.afterDetailClose(currentPageHeading());
  await skillsWorkspace.value?.afterDetailClose(currentPageHeading());
  const active=document.activeElement;
  if(retained?.isConnected&&retained.getClientRects().length&&(active===document.body||active===workspaceSplit.value?.element))retained.focus({preventScroll:true});
}
const workspaceCompanionLabel = computed(() => memoryPanelOpen.value ? (memoryPage.value?.creationView?'New memory':'Saved memory') : skillsCompanion.value ? skillsWorkspace.value?.panelLabel??'Skill details' : guardrailsSelected.value ? `${guardrailsSelected.value.label} details` : mentionsPanelOpen.value ? mentionsWorkspace.value?.panelLabel??'Mention type details' : artifactsWorkspace.value?.panelOpen ? artifactsWorkspace.value.panelLabel : sceneCompanion.value ? sceneCompanion.value.label : toolAuthoringWorkspace.value?.draftView ? 'Tool draft' : toolsWorkspace.value?.integrationView ? 'Integration settings' : toolsWorkspace.value?.mcpView ? 'MCP settings' : toolsWorkspace.value?.mcpCatalogView ? 'MCP catalog' : toolModule.value ? 'Tool module' : "Selected tool");

async function selectTool(tool: CatalogRow, source: HTMLButtonElement, fallback: HTMLInputElement | null) {
  // One owner for the companion pane: opening a tool closes whatever a scene had open.
  await requestToolsLeave(()=>{scenes.companion.close({ returnFocus: false });toolModule.value = null;toolSelection.value = { tool, source, fallback };},source);
}

async function closeToolDetails(force=false) {
  if(!force&&!await allowToolTaskLeave())return;
  const selection = toolSelection.value;
  const target = () => {
    if (!selection) return null;
    if (selection.source.isConnected && selection.source.getClientRects().length) return selection.source;
    const current = document.getElementById('tool-manage-' + selection.tool.id);
    return current?.getClientRects().length ? current : selection.fallback;
  };
  const recover = !force || document.activeElement === document.body || Boolean(document.getElementById('tool-details-panel')?.contains(document.activeElement)) || Boolean(document.activeElement?.closest('acorn-dialog'));
  const restoreFocus = recover ? prepareToolsDrawerCloseFocus(target, () => isToolsCatalog.value) : undefined;
  toolSelection.value = null;
  await nextTick();
  await restoreFocus?.();
}


function resizeWorkspaceSplit(event: CustomEvent<SplitResizeDetail>) {
  if (event.detail.phase !== "update") return;
  (event.currentTarget as SplitLayoutElement).primarySize = event.detail.primarySize;
  workspacePrimarySize.value = event.detail.primarySize;
}

function dismissResourceDrawer() {
  if (isMentions.value && mentionsWorkspace.value?.panelOpen) {
    void mentionsWorkspace.value.closePanel(true);
    return;
  }
  if (requestedWorkspaceView.value !== 'split') return;
  if (isArtifacts.value) {
    const workspace = artifactsWorkspace.value;
    if (workspace?.panelOpen) void requestArtifactsLeave(() => workspace.closePanel(true));
  } else if (isGuardrails.value) {
    void guardrailsWorkspace.value?.controller.requestDetailClose();
  } else if (isSkills.value) {
    skillsWorkspace.value?.closePanel();
  } else if (isTools.value) dismissToolsPanel();
}

function dismissToolsPanel() {
  if (toolsLeaveOpen.value) return;
  if (toolModule.value) toolUploadPanel.value?.requestClose();
  else if (toolSelection.value) toolPanel.value?.requestClose();
  else if (toolsWorkspace.value?.integrationView) void toolsWorkspace.value.closeIntegration();
  else if (toolsWorkspace.value?.mcpView) void toolsWorkspace.value.closeMcp();
  else if (toolsWorkspace.value?.mcpCatalogView) void toolsWorkspace.value.closeMcpCatalog();
}

function dismissWorkspaceSplit(event: CustomEvent<SplitDismissDetail>) {
  if(toolsLeaveOpen.value)return;
  if (event.target !== event.currentTarget || event.detail.pane !== "companion") return;
  if (toolsPanelOpen.value) dismissToolsPanel();
  else if (memoryPanelOpen.value) void memoryPage.value?.closePanel();
  else if (toolAuthoringWorkspace.value?.draftView) void toolAuthoringWorkspace.value.closeDraft();
  else if (artifactsWorkspace.value?.panelOpen) artifactsWorkspace.value.closePanel();
  else if (mentionsPanelOpen.value) mentionsWorkspace.value?.closePanel();
  else if (skillsPanelOpen.value) skillsWorkspace.value?.closePanel();
  else if (guardrailsPanelOpen.value) void guardrailsWorkspace.value?.controller.close();
  else if (sceneCompanion.value) scenes.companion.close();
}

watch(isToolsCatalog, async visible => {
  if (visible) return;toolModule.value = null;
  if (!toolSelection.value) return;
  const active = document.activeElement as HTMLElement | null;
  toolSelection.value = null;
  await nextTick();
  if (active?.isConnected && active.matches('[role="tab"][aria-selected="true"]')) active.focus({ preventScroll: true });
});
const collapsed = ref(!hostPage.value), menuButton = ref<HTMLButtonElement | null>(null);
const brandPath = groups.flatMap(group => group.pages).find(item => !item.hidden)?.path ??
  (host?.runtime.allowed(agentsPath) === false ? visibleAreas[0]?.pages[0].path ?? "/" : agentsPath);
const workspacePath = computed(() => isChat.value ? chatPath : route.value.pathname);
const activeSectionShell = computed(() => workspaceSectionShell(workspacePath.value));
const area = computed(() => workspaceAreas.find(area => workspacePath.value.startsWith(`/${area.id}/`)) ?? workspaceAreas[1]);
const extensionSettings = shallowRef<Settings>();
const settingsEpoch = ref(0);
const settingsRetry = ref(0);
const settingsFailed = ref(false);
watch([() => props.settingsSession, () => props.activeContext, () => props.tenantId, settingsRetry], ([session, context], _, cleanup) => {
  extensionSettings.value = undefined;
  settingsFailed.value = false;
  settingsEpoch.value++;
  if (!session) return;
  const controller = new AbortController();
  cleanup(() => controller.abort());
  void settingsRequest(session, context, controller.signal).then(data => {
    if (!controller.signal.aborted) extensionSettings.value = data;
  }).catch(() => {
    if (!controller.signal.aborted) settingsFailed.value = true;
  });
}, {immediate:true});
const areaPages = computed(() => area.value.pages.filter(item =>
  (item.id !== "extensions" || Boolean(extensionSettings.value?.sections.length)) &&
  (item.path !== knowledgeBasesPath || knowledgeBasesHost.value?.enabled === true) &&
  (item.path !== topicsPath || Boolean(topicsRepository.value))));
const page = computed(() => area.value.pages.find(page => page.path === workspacePath.value) ?? (explorerRoute.value ? area.value.pages.find(page => page.id === "explorer") : isLab.value ? area.value.pages.find(page => page.id === labRoute.value?.page) : route.value.kind !== "other" ? area.value.pages.find(page => page.id === "agents") : undefined));
const section = computed(() => agentSections.find(section => section.id === route.value.section)!);
const isList = computed(() => route.value.kind === "list");
holdStartupWhile(() => (isList.value || isDetail.value) && (catalogState.value === "loading" || (isDetail.value && detailState.value === "loading")));
const agentWorkArea = ref<HTMLElement | null>(null);
useAgentNavigationTransition(agentWorkArea, () => route.value.kind);
const detailSections = computed(() => agentSections
  .filter(item => !scenes.layout.detail.hiddenSections.includes(item.id))
  .map(item => item.id === "config" ? { ...item, label: agentSettingsLabel } : item));
const scope = computed(() => props.activeContext.path?.segments.at(-1)?.display_name || "Tenant");
const agentTitle = computed(() => detail.value?.config.name ?? selected.value?.name ?? "Agent");
const heading = computed(() => hostPage.value?.label ?? (isToolAuthoring.value ? 'Tool authoring' : isDetail.value ? agentTitle.value : page.value?.label ?? "Page not found"));
const sectionNavigationMedia = window.matchMedia("(max-width: 900px)");
const sectionNavigationCompact = ref(sectionNavigationMedia.matches);
const updateSectionNavigation = (event: MediaQueryListEvent) => { sectionNavigationCompact.value = event.matches; };
onMounted(() => sectionNavigationMedia.addEventListener("change", updateSectionNavigation));
onBeforeUnmount(() => sectionNavigationMedia.removeEventListener("change", updateSectionNavigation));

const sectionLayoutProps = computed(() => {
  const shell = activeSectionShell.value;
  if (!shell) return {
    variant: isDetail.value ? "resource-detail-with-navigation" : "shell-navigation",
    landmark: "embedded",
    width: "full",
    inset: "none",
    mainContentScroll: isDetail.value && route.value.section === "config" ? "none" : "auto",
  } satisfies Partial<InstanceType<typeof AcornMainWorkArea>["$props"]>;

  return {
    shell,
    activePage: page.value?.id ?? "",
    link: navigationPath,
    navigationPages: areaPages.value,
    onNavigate: navigationLink,
    onPrefetch: schedulePrefetch,
    "onPrefetch-cancel": cancelPrefetch,
    view: { label: heading.value, icon: page.value?.icon ?? "action.search" },
    headingId: hasBodyPageHeading.value || isTools.value ? undefined : "agents-page-heading",
    menuOpen: menuOpen.value,
    compact: sectionNavigationCompact.value,
    mainContentScroll: isModelAccess.value || (isPersonal.value && personalRepository.value) ? "none" : "auto",
    "onOpen-navigation": openWorkspaceMenu,
  } satisfies InstanceType<typeof WorkspaceSectionLayout>["$props"];
});

const readOnlyReason = computed(() => !selected.value ? "" : isReadOnlySystemAgent(selected.value) ? "This system agent is managed centrally. Its settings are read only." : selected.value.createdAt !== scope.value ? `Created in ${selected.value.createdAt}. Its settings can be edited at that scope. Availability is set separately for ${scope.value}.` : "You have view access to this agent. A manager can change its settings.");
const sectionDirty = computed(() => route.value.section === "config" ? configDirty.value || sessionBridge.dirty("config") : route.value.section === "instructions" ? instructionsDirty.value || sessionBridge.dirty("instructions") : false);
const canSaveInstructions = computed(() => sectionDirty.value && !saveStuck.value && detail.value?.instructionsEditable !== false);
const isConfig = computed(() => isDetail.value && route.value.section === 'config');
const pageContent = computed<Component>(() => isConfig.value || isModelAccess.value ? SettingsFormPage : AcornMainContent);
const configSaving = computed(() => busy.value && workspace.savingFrom.value === 'section');
const showConfigFooter = computed(() => isConfig.value && canEdit.value && (sectionDirty.value || configSaving.value));
const resourceSection = computed(() => route.value.section as ResourceSection);
function count(id: AgentSection): string | number | null {
  if (id === "config") return null;
  // Instructions are not a count: a "1" or "0" there told the user nothing they could name (Fix A). While they load
  // or cannot be read the item says so, like the others (row config.agents.detail.counts-loading); once loaded it has no badge.
  if (id === "instructions") return detailState.value === "ready" ? null : detailState.value === "error" ? "!" : "…";
  return resourceState.value === "ready" ? resources.value![id].filter(r => r.assigned).length : resourceState.value === "error" ? "!" : "…";
}
watch(heading, value => document.title = `${value} · ${host?.runtime.name ?? "AgentFlow"}` , { immediate: true });
const actionBusy = ref(false), actionError = ref<string | null>(null);
const availability = ref<{ agent: AgentSummary; available: boolean } | null>(null);
const dialogReturn = ref<HTMLElement | null>(null);
function requestAvailability(agent: AgentSummary, available: boolean) {
  dialogReturn.value = document.activeElement as HTMLElement;actionError.value = null;availability.value = { agent, available };
}
async function commitAvailability() {
  if (!availability.value || actionBusy.value) return;
  actionBusy.value = true;actionError.value = null;
  try { await setAvailability(availability.value.agent, availability.value.available);availability.value = null; }
  catch { actionError.value = "Couldn’t confirm availability. Reload agents to check the current setting before retrying."; }
  finally { actionBusy.value = false; }
}
function dialogChange(event: CustomEvent<DialogOpenChangeDetail>, kind: "leave" | "availability") {
  if (event.detail.open || busy.value || actionBusy.value) return;
  if (kind === "leave") keepEditing();else availability.value = null;
}
async function requestModelLeave(action:()=>void,returnTarget:HTMLElement|null=document.activeElement instanceof HTMLElement?document.activeElement:null){
 const workspace=modelAccessWorkspace.value;if(!workspace)return;const popup=returnTarget?.closest<HTMLElement>('[data-acorn-popover-content]'),origin=popup?.id?document.querySelector<HTMLElement>(`[data-acorn-popover-trigger][aria-controls="${CSS.escape(popup.id)}"]`)??returnTarget:returnTarget;
 const fromMenu=menuOpen.value;modelLeaveFromMenu.value=fromMenu;modelMenuReturn.value=fromMenu?origin:null;if(fromMenu)menuOpen.value=false;await nextTick();
 if(workspace!==modelAccessWorkspace.value||!isModelAccess.value)return;const active=document.activeElement instanceof HTMLElement&&document.activeElement!==document.body?document.activeElement:null;
 const usable=(element:HTMLElement|null)=>Boolean(element?.isConnected&&element.getClientRects().length&&!element.matches(':disabled')&&!element.closest('[inert]'));
 const fallback=fromMenu?menuButton.value:usable(origin)?origin:usable(active)?active:currentPageHeading();
 workspace.requestWorkspaceLeave(action,fallback);if(!workspace.providerLeaveOpen){modelLeaveFromMenu.value=false;modelMenuReturn.value=null;}
}
async function keepModelEditing(){const reopen=modelLeaveFromMenu.value,target=modelMenuReturn.value;modelLeaveFromMenu.value=false;modelAccessWorkspace.value?.keepProvider();if(reopen){await nextTick();if(isModelAccess.value){modelMenuReturn.value=target?.isConnected?target:null;menuOpen.value=true;}}}
async function requestArtifactsLeave(action:()=>void,origin:HTMLElement|undefined=document.activeElement instanceof HTMLElement?document.activeElement:undefined){
  const current=artifactsWorkspace.value;if(!current||!isArtifacts.value){action();return;}
  const key=artifactsContextKey(props.activeContext),fromMenu=menuOpen.value;
  if(fromMenu){menuOpen.value=false;await nextTick();}
  if(current!==artifactsWorkspace.value||!isArtifacts.value||key!==artifactsContextKey(props.activeContext))return;
  const target=fromMenu?menuButton.value:origin?.isConnected&&origin.getClientRects().length&&!origin.closest('[inert]')?origin:currentPageHeading();
  current.requestWorkspaceLeave(()=>{if(current===artifactsWorkspace.value&&isArtifacts.value&&key===artifactsContextKey(props.activeContext))action();},target??undefined);
}
async function requestSkillsLeave(action: () => void, source: HTMLElement | undefined = toolsActiveElement() ?? undefined) {
  const workspace=skillsWorkspace.value;
  if(!workspace||!isSkills.value){action();return;}
  const popup=source?.closest<HTMLElement>('[data-acorn-popover-content]');
  const origin=popup?.id?document.querySelector<HTMLElement>(`[data-acorn-popover-trigger][aria-controls="${CSS.escape(popup.id)}"]`)??source:source;
  const repository=props.repository,tenant=props.tenantId,contextKey=skillsContextKey(props.activeContext),fromMenu=menuOpen.value;
  if(fromMenu){menuOpen.value=false;await nextTick();}
  const current=()=>workspace===skillsWorkspace.value&&isSkills.value&&props.repository===repository&&props.tenantId===tenant&&skillsContextKey(props.activeContext)===contextKey;
  if(!current())return;
  const target=fromMenu?menuButton.value:origin?.isConnected&&origin.getClientRects().length&&!origin.closest('[inert],[hidden]')?origin:currentPageHeading();
  await workspace.requestWorkspaceLeave(()=>{if(current()&&!workspace.contextBlocked)action();},target??undefined);
}
async function requestChatLeave(action:()=>void){
  if(!isChat.value){action();return;}
  const repository=props.repository,tenant=props.tenantId,key=artifactsContextKey(props.activeContext);
  if(menuOpen.value){menuOpen.value=false;await nextTick();}
  const current=()=>isChat.value&&props.repository===repository&&props.tenantId===tenant&&artifactsContextKey(props.activeContext)===key;
  if(!current())return;
  const controller=activeChatAuthoring.value;
  if(!controller.state.intent){if(chatWorkspace.value)chatWorkspace.value.requestWorkspaceLeave(()=>{if(current())action();});else action();return;}
  await controller.requestWorkspaceLeave(()=>{if(current()&&activeChatAuthoring.value===controller&&!controller.contextBlocked)action();});
}
function openChatExperiment(seed: AgentLabSeedRequest) {
  const query = new URLSearchParams(route.value.search);
  for (const [key, value] of Object.entries(seed)) query.set(key, value);
  void requestChatLeave(() => navigateTo(routedViews.experiments.path + "?" + query, true));
}
function updateChatConversation(id: string | null) {
  if (!isChat.value || chatLayout.value === 'workspace' || (id ?? undefined) === chatConversationId.value) return;
  const query = new URLSearchParams(chatQuery.value);
  if (id) query.set('conversation', id);
  else query.delete('conversation');
  navigateTo(`${route.value.pathname}?${query}`, false, true);
}
async function requestMentionsLeave(action:()=>void,intent:'navigate'|'sign-out'='navigate'){
  const current=mentionsWorkspace.value;if(!current||!isMentions.value){action();return;}
  const key=mentionsContextKey(props.activeContext);
  if(menuOpen.value){menuOpen.value=false;await nextTick();}
  if(current!==mentionsWorkspace.value||!isMentions.value||key!==mentionsContextKey(props.activeContext))return;
  const allowed=await current.requestLeave(intent);
  if(allowed&&!current.contextBlocked&&current===mentionsWorkspace.value&&isMentions.value&&key===mentionsContextKey(props.activeContext))action();
}
async function requestGuardrailsLeave(action:()=>void){
  const current=guardrailsWorkspace.value;if(!current||!isGuardrails.value){action();return;}
  const key=guardrailsContextKey(props.activeContext);
  if(menuOpen.value){menuOpen.value=false;await nextTick();}
  if(current!==guardrailsWorkspace.value||!isGuardrails.value||key!==guardrailsContextKey(props.activeContext))return;
  const allowed=await current.controller.requestLeave();
  if(allowed&&!current.controller.contextBlocked&&current===guardrailsWorkspace.value&&isGuardrails.value&&key===guardrailsContextKey(props.activeContext))action();
}
async function requestBrandLeave(action:()=>void|Promise<void>,signOut=false){const page=brandAssetsPage.value,assets=activeBrandAssetsRepository.value,profile=activeBrandProfileRepository.value;if(!page||!isBrand.value){await action();return;}if(menuOpen.value){menuOpen.value=false;await nextTick();}if(page!==brandAssetsPage.value||assets!==activeBrandAssetsRepository.value||profile!==activeBrandProfileRepository.value||!isBrand.value)return;await page.requestWorkspaceLeave(()=>{if(page===brandAssetsPage.value&&assets===activeBrandAssetsRepository.value&&profile===activeBrandProfileRepository.value&&isBrand.value)return action();},signOut);}
async function requestFilesLeave(action:()=>void|Promise<void>,signOut=false){const page=filesWorkspace.value,repository=activeFilesRepository.value;if(!page||!isFiles.value){await action();return;}if(menuOpen.value){menuOpen.value=false;await nextTick();}if(page!==filesWorkspace.value||repository!==activeFilesRepository.value||!isFiles.value)return;await page.requestWorkspaceLeave(()=>{if(page===filesWorkspace.value&&repository===activeFilesRepository.value&&isFiles.value)return action();},signOut);}
async function requestWikiLeave(action:()=>void|Promise<void>,signOut=false){const page=wikiWorkspace.value,repository=wikiRepository.value;if(!page||!isWiki.value){await action();return;}if(menuOpen.value){menuOpen.value=false;await nextTick();}if(page!==wikiWorkspace.value||repository!==wikiRepository.value||!isWiki.value)return;await page.requestWorkspaceLeave(()=>{if(page===wikiWorkspace.value&&repository===wikiRepository.value&&isWiki.value)return action();},signOut);}
async function requestMemoryLeave(action:()=>void|Promise<void>,signOut=false){const page=memoryPage.value,capability=activeMemoryCapabilityRepository.value,catalog=activeMemoryCatalogRepository.value;if(!page||!isMemory.value){await action();return;}if(menuOpen.value){menuOpen.value=false;await nextTick();}if(page!==memoryPage.value||capability!==activeMemoryCapabilityRepository.value||catalog!==activeMemoryCatalogRepository.value||!isMemory.value)return;await page.requestWorkspaceLeave(()=>{if(page===memoryPage.value&&capability===activeMemoryCapabilityRepository.value&&catalog===activeMemoryCatalogRepository.value&&isMemory.value)return action();},signOut);}
async function requestPersonalLeave(action:()=>void,signOut=false){const page=personalPage.value,repository=personalRepository.value;if(!page||!isPersonal.value){action();return;}await page.requestWorkspaceLeave(()=>{if(page===personalPage.value&&repository===personalRepository.value&&isPersonal.value)action();},signOut);}
function discardModelChanges(){modelLeaveFromMenu.value=false;modelMenuReturn.value=null;modelAccessWorkspace.value?.discardProvider();}
function requestEvaluationsLeave(proceed: () => void) {
  const current = evaluationsWorkspace.value;
  if (!current || !current.requiresLeaveGuard) { proceed(); return; }
  if (menuOpen.value) {
    menuOpen.value = false;
    void nextTick(() => { if (evaluationsWorkspace.value === current) current.requestLeave(proceed); });
  } else current.requestLeave(proceed);
}
function chatWikiHref(path: string) {
  const route = navigationPath('/context/wiki?' + new URLSearchParams({ wikiPage: path }));
  return new URL(route, window.location.origin).href;
}

function navigationLink(event: MouseEvent, path: string) {
  cancelPrefetch();
  if (availability.value) return;
  if (isEvaluations.value && evaluationsWorkspace.value?.requiresLeaveGuard && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey && event.button === 0) {
    event.preventDefault();
    requestEvaluationsLeave(() => navigateTo(path, false));
    return;
  }
  if(isBrand.value&&brandAssetsPage.value?.requiresLeaveGuard&&!event.metaKey&&!event.ctrlKey&&!event.shiftKey&&!event.altKey&&event.button===0){event.preventDefault();void requestBrandLeave(()=>navigateTo(path,false));return;}
  if(isFiles.value&&filesWorkspace.value?.requiresLeaveGuard&&!event.metaKey&&!event.ctrlKey&&!event.shiftKey&&!event.altKey&&event.button===0){event.preventDefault();void requestFilesLeave(()=>navigateTo(path,false));return;}
  if(isWiki.value&&wikiWorkspace.value?.requiresLeaveGuard&&!event.metaKey&&!event.ctrlKey&&!event.shiftKey&&!event.altKey&&event.button===0){event.preventDefault();void requestWikiLeave(()=>navigateTo(path,false));return;}
  if(isMemory.value&&memoryPage.value?.requiresLeaveGuard&&!event.metaKey&&!event.ctrlKey&&!event.shiftKey&&!event.altKey&&event.button===0){event.preventDefault();void requestMemoryLeave(()=>navigateTo(path,false));return;}
  if(isPersonal.value&&personalPage.value?.requiresLeaveGuard&&!event.metaKey&&!event.ctrlKey&&!event.shiftKey&&!event.altKey&&event.button===0){event.preventDefault();void requestPersonalLeave(()=>navigateTo(path,false));return;}
  if(isSkills.value&&skillsWorkspace.value?.requiresLeaveGuard&&!event.metaKey&&!event.ctrlKey&&!event.shiftKey&&!event.altKey&&event.button===0){event.preventDefault();void requestSkillsLeave(()=>navigateTo(path,false),event.currentTarget instanceof HTMLElement?event.currentTarget:undefined);return;}
  if(isGuardrails.value&&guardrailsWorkspace.value?.controller.requiresLeaveGuard&&!event.metaKey&&!event.ctrlKey&&!event.shiftKey&&!event.altKey&&event.button===0){event.preventDefault();void requestGuardrailsLeave(()=>navigateTo(path,false));return;}
  if(isMentions.value&&mentionsWorkspace.value?.requiresLeaveGuard&&!event.metaKey&&!event.ctrlKey&&!event.shiftKey&&!event.altKey&&event.button===0){event.preventDefault();void requestMentionsLeave(()=>navigateTo(path,false));return;}
  if(isChat.value&&chatRequiresLeave.value&&!event.metaKey&&!event.ctrlKey&&!event.shiftKey&&!event.altKey&&event.button===0){event.preventDefault();void requestChatLeave(()=>navigateTo(path,false));return;}
  if(isArtifacts.value&&artifactsWorkspace.value?.requiresLeaveGuard&&!event.metaKey&&!event.ctrlKey&&!event.shiftKey&&!event.altKey&&event.button===0){event.preventDefault();void requestArtifactsLeave(()=>navigateTo(path,false),event.currentTarget instanceof HTMLElement?event.currentTarget:undefined);return;}
  if(isTools.value&&!event.metaKey&&!event.ctrlKey&&!event.shiftKey&&!event.altKey&&event.button===0){event.preventDefault();void requestToolsLeave(()=>navigateTo(path,false),event.currentTarget instanceof HTMLElement?event.currentTarget:undefined);return;}
  if(isToolAuthoring.value&&toolAuthoringWorkspace.value?.requiresLeaveGuard&&!event.metaKey&&!event.ctrlKey&&!event.shiftKey&&!event.altKey&&event.button===0){event.preventDefault();void toolAuthoringWorkspace.value.requestWorkspaceLeave(()=>navigateTo(path,false),event.currentTarget instanceof HTMLElement?event.currentTarget:undefined);return;}
  if(isModelAccess.value&&modelAccessWorkspace.value?.requiresLeaveGuard&&!event.metaKey&&!event.ctrlKey&&!event.shiftKey&&!event.altKey&&event.button===0){event.preventDefault();void requestModelLeave(()=>navigateTo(path,false),event.currentTarget instanceof HTMLElement?event.currentTarget:null);return;}
  navigate(event, path);
}
async function leaveWorkspace(action: "change-workspace" | "sign-out") {
  if (hostPage.value && host?.runtime.beforeLeave?.() === false) return;
  if(kbDepartureNeeded.value){if(kbDepartureKind.value)return;const active=document.activeElement;menuOpen.value=false;await nextTick();const usable=(element:Element|null|undefined):element is HTMLElement=>element instanceof HTMLElement&&element.isConnected&&Boolean(element.getClientRects().length)&&!element.closest('[inert],[hidden]');kbDepartureReturn.value=usable(active)?active:usable(menuButton.value)?menuButton.value:currentPageHeading();kbDepartureKind.value=action;kbDepartureAction=()=>void finishWorkspaceLeave(action);return;}
  await finishWorkspaceLeave(action);
}
async function finishWorkspaceLeave(action: "change-workspace" | "sign-out") {
  menuOpen.value = false;await nextTick();
  const leave=() => requestLeave(() => { kbAvailabilityActivity.retire();kbReplacementActivity.retire();kbConfigurationActivity.retire();kbIndexActivity.retire();if (action === "change-workspace") emit("change-workspace");else emit("sign-out"); });if(isEvaluations.value)requestEvaluationsLeave(leave);else if(isBrand.value)void requestBrandLeave(leave,action==='sign-out');else if(isFiles.value)void requestFilesLeave(leave,action==='sign-out');else if(isWiki.value)void requestWikiLeave(leave,action==='sign-out');else if(isMemory.value)void requestMemoryLeave(leave,action==='sign-out');else if(isPersonal.value)void requestPersonalLeave(leave,action==='sign-out');else if(isChat.value)void requestChatLeave(leave);else if(isArtifacts.value)void requestArtifactsLeave(leave,menuButton.value??undefined);else if(isMentions.value)void requestMentionsLeave(leave,action==='sign-out'?'sign-out':'navigate');else if(isSkills.value)void requestSkillsLeave(leave,menuButton.value??undefined);else if(isGuardrails.value)void requestGuardrailsLeave(leave);else if(isModelAccess.value&&modelAccessWorkspace.value)void requestModelLeave(leave);else if(isTools.value||isToolAuthoring.value)void requestToolsLeave(leave,menuButton.value??undefined);else leave();
}
function applyContext(context: WorkspaceContext) {
  if (hostPage.value && host?.runtime.beforeLeave?.() === false) return;
  if (availability.value || actionBusy.value) return;
  const apply = () => requestLeave(() => {
    const url = new URL(window.location.href);
    if (isTools.value || isToolAuthoring.value || (isDemo.value && isAdminSurfacePath(url.pathname))) {
      navigateTo(contextUrl(url, context), false, true);
    }
    emit("apply-context", context);
  });
  if(isEvaluations.value)requestEvaluationsLeave(apply);else if(isBrand.value)void requestBrandLeave(apply);else if(isFiles.value)void requestFilesLeave(apply);else if(isWiki.value)void requestWikiLeave(apply);else if(isMemory.value)void requestMemoryLeave(apply);else if(isPersonal.value)void requestPersonalLeave(apply);else if(isChat.value)void requestChatLeave(apply);else if(isArtifacts.value)void requestArtifactsLeave(apply);else if(isMentions.value)void requestMentionsLeave(apply);else if(isSkills.value)void requestSkillsLeave(apply);else if(isGuardrails.value)void requestGuardrailsLeave(apply);else if(isModelAccess.value&&modelAccessWorkspace.value)void requestModelLeave(apply);else if(isTools.value||isToolAuthoring.value)void requestToolsLeave(apply,document.activeElement instanceof HTMLElement?document.activeElement:undefined);else apply();
}
watch(() => props.repository, () => { toolSelection.value = null;availability.value = null; });
function openMenu() { modelMenuReturn.value=null;menuOpen.value = true; }
function openWorkspaceMenu(button: HTMLButtonElement) { menuButton.value = button; openMenu(); }

let activeOutlet: HTMLElement | null = null;
watch([outlet, route, activeChatRepository], ([target, current, repository]) => {
  const page = hostPage.value;
  if (!host || !page || !target) {
    if (activeOutlet) host?.content(null);
    activeOutlet = null;
    return;
  }
  activeOutlet = target;
  const isCurrent = () => activeOutlet === target && route.value === current && activeChatRepository.value === repository;
  host.content({
    target, page, repository, url: new URL(window.location.href),
    openMenu(button) { if (isCurrent()) openWorkspaceMenu(button); },
    navigate(path, replace = false) {
      if (!isCurrent()) return;
      const url = localUrl(path, window.location.origin);
      if (!host.runtime.match(url.pathname) && !/^\/(configuration|context|lab|chat)(?:\/|$)/.test(url.pathname)) {
        throw new Error("Unregistered workspace path.");
      }
      navigateTo(path, true, replace);
    },
  });
}, { flush: "post" });
onBeforeUnmount(() => {
  if (activeOutlet) host?.content(null);
  activeOutlet = null;
});
function menuChange(event: CustomEvent<DrawerOpenChangeDetail>) { menuOpen.value = event.detail.open; }
watch([() => route.value.agentId, () => route.value.section], () => { configError.value = null; });
watch(() => route.value.agentId, () => { availability.value = null; });
holdStartupWhile(() => ((isList.value || isDetail.value) && (catalogState.value === "idle" || catalogState.value === "loading"))
  || (isDetail.value && Boolean(selected.value) && (detailState.value === "idle" || detailState.value === "loading" || resourceState.value === "loading"))
  || (isKnowledgeBases.value && !knowledgeBasesHost.value)
  || toolsRouteContextPending.value);
</script>

<template>
  <div class="agents-app">
    <AcornButton class="agents-skip" variant="secondary" size="sm"><a :href="isChat ? '#chat-heading' : isFiles ? `#${filesWorkspace?.headingId??'files-heading'}` : isWiki ? `#${wikiWorkspace?.headingId??'wiki-heading'}` : isToolAuthoring ? '#tool-authoring-heading' : isEvaluations ? `#${evaluationsWorkspace?.headingId ?? 'evaluations-heading'}` : explorerRoute ? `#${explorerWorkspace?.headingId ?? 'explorer-title'}` : isLab ? `#${labWorkspace?.headingId ?? 'lab-page-title'}` : '#agents-page-heading'" @click.prevent="isChat ? chatWorkspace?.focusHeading() : isFiles ? filesWorkspace?.focusHeading() : isWiki ? wikiWorkspace?.focusHeading() : isToolAuthoring ? toolAuthoringWorkspace?.focusHeading() : isEvaluations ? evaluationsWorkspace?.focusHeading() : explorerRoute ? explorerWorkspace?.focusHeading() : isLab ? labWorkspace?.focusHeading() : currentPageHeading()?.focus()">Skip to content</a></AcornButton>
    <AcornAppLayout class="agents-layout">
      <template #application-navigation>
      <AcornNavigation class="agents-primary" :collapsed="collapsed">
        <nav id="product-area-navigation" aria-label="Product areas">
          <div data-acorn-navigation-header>
            <a :href="navigationPath(brandPath)" class="agents-brand" :aria-label="host?.runtime.name ?? 'AgentFlow agents'" @click="navigationLink($event, brandPath)">
              <img class="agents-brand-mark-light" data-acorn-navigation-logo :src="acornAiMarkUrl" width="28" height="28" alt="" />
              <img class="agents-brand-mark-dark" data-acorn-navigation-logo :src="acornAiDarkMarkUrl" width="28" height="28" alt="" />
              <span data-acorn-navigation-label>{{ host?.runtime.name ?? "AgentFlow" }}<AcornText v-if="!host?.runtime.name" size="sm" tone="secondary"><span>Admin</span></AcornText></span>
            </a>
          </div>
          <div data-acorn-navigation-primary>
            <ul v-for="group in groups" :key="group.label" :aria-label="group.label">
              <li v-for="page in group.pages" :key="page.id">
                <a :href="navigationPath(page.path)" :aria-current="page.id === hostPage?.id ? 'page' : undefined"
                  :aria-label="collapsed ? page.label : undefined" @click="navigationLink($event, page.path)">
                  <span data-acorn-navigation-icon><AppIcon :name="page.icon ?? 'page.agent'" /></span>
                  <span data-acorn-navigation-label>{{ page.label }}</span>
                </a>
              </li>
            </ul>
            <ul><li v-for="item in visibleAreas" :key="item.id"><a :href="navigationPath(item.id === 'configuration' ? agentsPath : item.pages[0].path)" :aria-current="!hostPage && area.id === item.id ? 'page' : undefined" @pointerenter="area.id !== item.id && schedulePrefetch(item.id === 'configuration' ? agentsPath : item.pages[0].path)" @focusin="area.id !== item.id && schedulePrefetch(item.id === 'configuration' ? agentsPath : item.pages[0].path)" @pointerleave="cancelPrefetch(item.id === 'configuration' ? agentsPath : item.pages[0].path)" @focusout="cancelPrefetch(item.id === 'configuration' ? agentsPath : item.pages[0].path)" @click="navigationLink($event, item.id === 'configuration' ? agentsPath : item.pages[0].path)"><span data-acorn-navigation-icon><AppIcon :name="item.icon" /></span><span data-acorn-navigation-label>{{ item.label }}</span></a></li></ul>
          </div>
          <div v-if="!singleTenant || (!collapsed && (tenantLabel || tenantId || canSignOut))" data-acorn-navigation-custom class="agents-context">
            <AcornText v-if="!collapsed && tenantLabel" size="sm"><span><strong>{{ tenantLabel }}</strong></span></AcornText>
            <WorkspaceScopeSwitcher v-if="!singleTenant" :directory="scopeDirectory" :active="activeContext" :compact="collapsed" :can-manage-scopes="isList && canManageScopes" :disabled="busy || actionBusy || !!availability || isBrand&&brandAssetsPage?.contextBlocked || isFiles&&filesWorkspace?.contextBlocked || isWiki&&wikiWorkspace?.contextBlocked || isMemory&&memoryPage?.contextBlocked || isPersonal&&personalPage?.contextBlocked || skillsContextBlocked || guardrailsContextBlocked || mentionsContextBlocked || isChat&&chatContextBlocked || isModelAccess&&modelAccessWorkspace?.contextBlocked || isToolAuthoring&&toolAuthoringWorkspace?.contextBlocked || isTools&&toolsBusy" @apply="applyContext" @open-scopes="emit('open-scopes')" />
            <AcornText v-if="!collapsed&&tenantId" size="sm"><span>Tenant: {{tenantId}}</span></AcornText>
            <div v-if="!collapsed && canSignOut" class="agents-live-actions"><AcornButton v-if="!singleTenant" variant="ghost" size="sm"><button type="button" :disabled="busy || actionBusy" @click="leaveWorkspace('change-workspace')">{{ canChangeTenant ? 'Change tenant' : 'Change workspace' }}</button></AcornButton><AcornButton variant="ghost" size="sm"><button type="button" :disabled="busy || actionBusy" @click="leaveWorkspace('sign-out')">Sign out</button></AcornButton></div>
          </div>
          <div data-acorn-navigation-footer>
            <div data-acorn-navigation-utilities>
              <AcornTooltip>
                <button type="button" data-acorn-navigation-utility data-acorn-tooltip-toggle aria-label="Workspace information"><span data-acorn-navigation-icon><AppIcon name="status.info" /></span></button>
                <template #content><span>{{ tenantLabel ?? tenantId ?? (activeContext.localDevelopment ? 'Local workspace' : catalog?.context.workspace ?? 'AgentFlow workspace') }} · {{ scope }}</span></template>
              </AcornTooltip>
            </div>
            <AcornTooltip>
              <button type="button" data-acorn-navigation-toggle aria-controls="product-area-navigation" :aria-label="collapsed ? 'Expand navigation' : 'Collapse navigation'" :aria-expanded="!collapsed" @click="collapsed = !collapsed"></button>
              <template #content><span>{{ collapsed ? 'Expand navigation' : 'Collapse navigation' }}</span></template>
            </AcornTooltip>
          </div>
        </nav>
      </AcornNavigation>
      </template>
      <div v-if="hostPage" ref="outlet" id="agents-page-heading" class="agentflow-content" tabindex="-1"></div>
      <AcornMainWorkArea v-else width="full" inset="none" class="agents-outer-work" variant="resource-detail" landmark="embedded">
        <template #surface-header><ChatModelNotice v-if="isChat && !isDemo && modelAccessRepository" :key="'chat-notice:' + toolsContextKey(activeContext)" :repository="modelAccessRepository" :href="navigationPath(modelAccessPath)" @navigate="navigationLink($event, modelAccessPath)" /><div v-if="knowledgeBaseCreations.entries.value.length||knowledgeBaseRowOperations.entries.value.length||knowledgeBaseFileOperations.entries.value.length||kbAvailabilityHeaderVisible||kbReplacementHeaderVisible||kbConfigurationHeaderVisible||kbIndexHeaderVisible" class="kb-workspace-activity" role="region" aria-label="Knowledge base activity" tabindex="0"><AcornText v-if="kbPrivateRetired" role="alert"><p>The original knowledge base session ended. Reopen this workspace. Any change already sent may still finish.</p></AcornText><template v-else><KnowledgeBaseCreationProgress :store="knowledgeBaseCreations" /><KnowledgeBaseOperationStatus :store="knowledgeBaseRowOperations" /><KnowledgeBaseFileOperationStatus :store="knowledgeBaseFileOperations" /><KnowledgeBaseAvailabilityActivity :activity="kbAvailabilityActivity" :hide-context-key="kbAvailabilityInlineContext" :hide-id="kbAvailabilityInlineId" /><KnowledgeBaseIndexActivity :activity="kbIndexActivity" :hide-context-key="kbIndexInlineContext" :hide-id="kbIndexInlineId" /><KnowledgeBaseConfigurationActivity :activity="kbConfigurationActivity" :hide-context-key="kbConfigurationInlineContext" :hide-id="kbConfigurationInlineId" /><KnowledgeBaseReplacementActivity :activity="kbReplacementActivity" :hide-context-key="kbReplacementInlineContext" :hide-id="kbReplacementInlineId" /></template></div></template>
        <template #main-content>
        <ChatWorkspace v-if="isChat" :key="toolsContextKey(activeContext)" ref="chatWorkspace" :live-repository="activeChatRepository" :wiki-href="wikiRepository ? chatWikiHref : undefined" :artifact-authoring="chatAuthoring" :skills-authoring="skillsChatAuthoring" :menu-open="menuOpen" :open-agent-lab="labRepository?.getSeed ? openChatExperiment : undefined" :question-sets="chatQuestionSets" :layout="chatLayout" :conversation-id="chatConversationId" @open-navigation="openWorkspaceMenu" @conversation-change="updateChatConversation" />
        <FilesWorkspace v-else-if="isFiles && activeFilesRepository" :key="activeFilesRepository.key" ref="filesWorkspace" :repository="activeFilesRepository" :search="route.search" :menu-open="menuOpen" :pages="areaPages" :link="navigationPath" :can-sign-out="canSignOut" @navigate="(path,replace)=>navigateTo(path,false,replace)" @open-navigation="openWorkspaceMenu" @sign-out="leaveWorkspace('sign-out')" />
        <WikiWorkspace v-else-if="isWiki && wikiRepository" :key="wikiRepository.key" ref="wikiWorkspace" :repository="wikiRepository" :search="route.search" :menu-open="menuOpen" :pages="areaPages" :link="navigationPath" @navigate="(path,replace)=>navigateTo(path,false,replace)" @open-navigation="openWorkspaceMenu" />
        <EvaluationWorkspaceLayout v-else-if="isEvaluations && evaluationsRepository">
          <AgentLabLayout v-show="!evaluationsWorkspace?.creationOpen" active-page="evaluations" :link="navigationPath"
            :menu-open="menuOpen" :record-header="evaluationsWorkspace?.recordHeader" @record-parent="evaluationsWorkspace?.backToCollection($event)"
            @navigate="navigationLink" @open-navigation="openWorkspaceMenu">
            <template #record-actions><div ref="evaluationSetActions"></div></template>
            <EvaluationsWorkspace :key="evaluationsRepository.key" ref="evaluationsWorkspace" :repository="evaluationsRepository"
              :search="route.search" :hash="evaluationHash" :demo="isDemo" :link="navigationPath" :set-actions-target="evaluationSetActions"
              :creation-target="evaluationCreationTarget" @adopted="openAdoptedAgent" @navigate="(path, replace) => navigateTo(path, false, replace)" />
          </AgentLabLayout>
          <div ref="evaluationCreationTarget" class="evaluation-creation-target"></div>
        </EvaluationWorkspaceLayout>
        <AdminExplorerWorkspace v-else-if="explorerRoute" ref="explorerWorkspace" :route="explorerRoute"
          :repository="activeExplorerRepository" :context="activeContext" :scope-directory="scopeDirectory"
          :scope-label="!isDemo && activeContext.path ? contextLabel(activeContext) : undefined"
          :menu-open="menuOpen" @navigate="(path, replace) => navigateTo(path, false, replace)" @open-navigation="openWorkspaceMenu" />
        <AgentLabWorkspace v-else-if="isLab && labRoute && labRepository" ref="labWorkspace" :route="labRoute" :repository="labRepository" :skills-repository="labSkillsRepository" :menu-open="menuOpen" @navigate="(path, replace) => navigateTo(path, false, replace)" @promoted="loadCatalog()" @open-navigation="openWorkspaceMenu" />
        <TopicAnalyticsPage v-else-if="isAnalytics" :repository="activeAnalyticsRepository"
          :context-key="toolsContextKey(activeContext)" :context-search="route.search" :link="navigationPath"
          :menu-open="menuOpen" @navigate="navigateTo($event, false)" @open-navigation="openWorkspaceMenu" />
        <AcornSplitLayout
          v-else
          ref="workspaceSplit"
          class="agents-workspace-split"
          data-managed-panel-entry
          :data-overlay-panel="resourceDrawerPage ? '' : undefined"
          :class="{ 'agents-resource-drawer-layout': resourceDrawerPage }"
          :view="workspaceView"
          :bounds="workspaceDetailBounds"
          :primary-size="itemDrawerPrimarySize ?? (resourceDrawerPage ? null : workspacePrimarySize)"
          :resizable="!resourceDrawerPage && workspaceDetailWidth === null"
          primary-label="Workspace"
          :companion-label="workspaceCompanionLabel"
          @split-resize="resizeWorkspaceSplit"
          @split-dismiss-request="dismissWorkspaceSplit"
        >
        <template #primary>
        <AcornMainContent v-if="isToolAuthoring&&(toolsRouteContextPending||toolsRouteContextError)" variant="constrained" role="main" aria-label="Tool authoring"><AcornStack><AcornText v-if="toolsRouteContextPending" size="sm" role="status"><p>Resolving the selected Tools workspace…</p></AcornText><AcornText v-if="toolsRouteContextError" size="sm" role="alert"><p>{{toolsRouteContextError}}</p></AcornText><AcornButton v-if="toolsRouteContextError" variant="secondary" size="sm"><button type="button" @click="resolveToolsRouteContext">Retry Tools context</button></AcornButton></AcornStack></AcornMainContent>
        <ToolAuthoringWorkspace v-else-if="isToolAuthoring && toolsRepository" ref="toolAuthoringWorkspace" :search="route.search" :context="activeContext" :repository="toolsRepository" :menu-open="menuOpen" @navigate="(path,replace)=>navigateTo(path,false,replace)" @open-navigation="openWorkspaceMenu" @focus-draft-field="toolDraftPanel?.focusField($event)"/>
        <main v-else ref="agentWorkArea" class="agents-main" aria-labelledby="agents-page-heading">
          <component :is="(activeSectionShell ? WorkspaceSectionLayout : AcornMainWorkArea) as Component" ref="sectionLayout" class="agents-inner-work" v-bind="sectionLayoutProps">
          <template v-if="!activeSectionShell" #surface-header>
          <AcornSurfaceHeader v-if="isDetail" class="agents-detail-header agents-page-header" :breadcrumbs="true" action-layout="responsive">
            <template #breadcrumbs>
              <div class="agents-header-identity"><div class="agents-mobile-menu"><AcornButton variant="ghost" size="sm"><button ref="menuButton" type="button" aria-label="Open navigation" :aria-expanded="menuOpen" aria-controls="agents-mobile-navigation" @click="openMenu"><AppIcon name="navigation.menu" data-acorn-button-icon="start" /></button></AcornButton></div><AcornBreadcrumb variant="path"><nav aria-label="Breadcrumb"><ol role="list"><li><a aria-label="Back to agents" :href="listPath" @click="navigationLink($event, listPath)"><AcornText size="md"><span>Agents</span></AcornText></a></li><li aria-current="page"><AcornHeading size="sm"><h1 id="agents-page-heading" ref="pageHeading" class="agents-agent-identity" tabindex="-1"><RecordIcon :record="selected" data-acorn-heading-icon /><span>{{ heading }}</span></h1></AcornHeading></li></ol></nav></AcornBreadcrumb><AcornBadge v-if="selected" size="sm">{{ selected.kind === 'main' ? 'Main agent' : selected.kind === 'system' ? 'System agent' : 'Specialist' }}</AcornBadge><P16AccessVariants region="detail-identity" /></div>
            </template>
            <template #actions>
              <div class="agents-actions"><P08SavedDetail region="detail-header"><template #actions><EvaluateDraft v-if="editing && evaluationsRepository && chatQuestionSets" :repository="evaluationsRepository" :context="chatQuestionSets" /><P15AggregateSave region="detail-header"><AcornTooltip v-if="editing && route.section === 'instructions'"><AcornButton variant="ghost" size="sm" :loading="busy && workspace.savingFrom.value === 'section'"><button type="button" :disabled="(busy && workspace.savingFrom.value !== 'section') || (!busy && !canSaveInstructions)" @click="save('instructions')">Save instructions</button></AcornButton><template #content><span>Saves Instructions only and keeps editing</span></template></AcornTooltip></P15AggregateSave></template></P08SavedDetail><P17DeleteAgent region="detail-header" /><P16AccessVariants region="detail-header" /><SceneProbe region="detail-header" /></div>
            </template>
          </AcornSurfaceHeader>
              <AcornSurfaceHeader v-else class="agents-page-header">
                <div slot="heading" class="agents-header-identity">
                  <div class="agents-mobile-menu"><AcornButton variant="ghost" size="sm"><button ref="menuButton" type="button" aria-label="Open navigation" :aria-expanded="menuOpen" aria-controls="agents-mobile-navigation" @click="openMenu"><AppIcon name="navigation.menu" data-acorn-button-icon="start" /></button></AcornButton></div>
                  <AcornHeading size="sm">
                    <h2 v-if="hasBodyPageHeading || isTools"><AppIcon :name="page?.icon ?? 'action.search'" data-acorn-heading-icon /><span>{{ heading }}</span></h2>
                    <h1 v-else id="agents-page-heading" ref="pageHeading" tabindex="-1"><AppIcon :name="page?.icon ?? 'action.search'" data-acorn-heading-icon /><span>{{ heading }}</span></h1>
                  </AcornHeading>
                </div>
                <div v-if="!isList && tenantLabel" slot="actions" class="agents-actions"><AcornBadge size="sm">{{ tenantLabel }}</AcornBadge></div>
              </AcornSurfaceHeader>
          </template>
          <template v-if="activeSectionShell && (isList ? listHeaderActionsClaimed : tenantLabel)" #view-actions>
            <div class="agents-actions">
              <template v-if="isList">
                <SceneProbe region="list-header" />
              </template>
              <AcornBadge v-else size="sm">{{ tenantLabel }}</AcornBadge>
            </div>
          </template>
          <template v-if="!activeSectionShell && !isDetail" #navigation-header><AcornSurfaceHeader class="agents-section-header"><AcornHeading size="sm" slot="heading"><h2>{{ area.label }}</h2></AcornHeading></AcornSurfaceHeader></template>
          <template v-if="!activeSectionShell" #section-navigation>
            <aside class="agents-section-navigation">
              <div class="agents-section-navigation-content">
              <AcornNavigation v-if="isDetail" class="agents-section-links"><nav aria-label="Agent sections"><div data-acorn-navigation-primary><ul>
                <li v-for="item in detailSections" :key="item.id"><a :href="sectionPath(item.id)" :aria-current="route.section === item.id ? 'page' : undefined" @click="navigationLink($event, sectionPath(item.id))"><span data-acorn-navigation-icon><AppIcon :name="item.icon" /></span><span data-acorn-navigation-label>{{ item.label }}</span><AcornBadge v-if="count(item.id) !== null" class="agent-count" :aria-label="count(item.id) === '…' ? 'Loading assignment count' : count(item.id) === '!' ? 'Assignment count unavailable' : undefined" size="sm">{{ count(item.id) }}</AcornBadge></a></li>
              </ul></div></nav></AcornNavigation>
              <WorkspaceSectionLinks v-else class="agents-section-links" label="Area pages" :pages="areaPages"
                :active-page="page?.id" :link="navigationPath" @navigate="navigationLink" @prefetch="schedulePrefetch" @prefetch-cancel="cancelPrefetch" />
              <template v-if="isDetail && selected"><P14Relationships region="detail-sidebar"><AcornBox><AcornInformationList density="comfortable" separators="none"><dl aria-label="Agent metadata"><div><dt><AcornText size="md" tone="secondary"><span>Created in</span></AcornText></dt><dd><AcornText size="md"><span>{{ selected.createdAt }}</span></AcornText></dd></div><div><dt><AcornText size="md" tone="secondary"><span>Availability</span></AcornText></dt><dd><AcornText size="md"><span>{{ selected.kind === 'main' ? 'Always on' : selected.available ? 'Available' : 'Unavailable' }}</span></AcornText><AcornText v-if="selected.kind !== 'main'" size="sm" tone="secondary"><span>{{ selected.availabilitySetAt === scope ? 'Set here' : `Inherited from ${selected.availabilitySetAt}` }}</span></AcornText></dd></div></dl></AcornInformationList></AcornBox></P14Relationships><P16AccessVariants region="detail-sidebar" /></template>
            </div>
            </aside>
          </template>
          <template #main-content>
            <AcornMainContent v-if="isTools && (toolsRouteContextPending || toolsRouteContextError)" variant="constrained">
              <AcornStack><AcornHeading size="xl"><h1 id="agents-page-heading" ref="pageHeading" tabindex="-1">Tools</h1></AcornHeading><AcornText v-if="toolsRouteContextPending" size="sm" role="status"><p>Resolving the selected Tools workspace…</p></AcornText><AcornText v-if="toolsRouteContextError" size="sm" role="alert"><p>{{toolsRouteContextError}}</p></AcornText><AcornButton v-if="toolsRouteContextError" variant="secondary" size="sm"><button type="button" @click="resolveToolsRouteContext">Retry Tools context</button></AcornButton></AcornStack>
            </AcornMainContent>
            <div v-else-if="isTools" class="agents-page">
                <ToolsPage v-if="toolsRepository" ref="toolsWorkspace" :search="route.search" :repository="toolsRepository" :context="activeContext" :selected-tool-id="toolSelection?.tool.id ?? null" :leave-tool-task="leaveToolTask" :prepare-close-focus="prepareToolsDrawerCloseFocus" :module-notice="moduleNotice" :module-notice-error="moduleNoticeError" @navigate="navigateTo($event, false)" @select-tool="selectTool" @host-change="changeToolsHost" @tool-changed="updateToolSummary" @open-module="openToolModule" @retry-module-refresh="retryModuleRefresh" @focus-integration-field="integrationPanel?.focusField($event)" @create-chat="launchToolAuthoring" />
            </div>
              <CostWorkspace v-else-if="isCost && costRepository" :key="costKey" :repository="costRepository">
                <template #child-report="{ range, since, periodUnavailable, showChildRows }">
                  <ChildScopeReport v-if="childScopeReportRead" :context="activeContext" :directory="scopeDirectory" :read="childScopeReportRead"
                    :period="{ kind: 'cost', range }" :since="since" :period-unavailable="periodUnavailable" @children-change="showChildRows" />
                </template>
              </CostWorkspace>
              <UsageWorkspace v-else-if="isUsage && usageRepository" :key="usageKey" :repository="usageRepository">
                <template #child-report="{ range, since, periodUnavailable }">
                  <ChildScopeReport v-if="childScopeReportRead" :context="activeContext" :directory="scopeDirectory" :read="childScopeReportRead"
                    :period="{ kind: 'usage', range }" :since="since" :period-unavailable="periodUnavailable" />
                </template>
              </UsageWorkspace>
              <PersonalContextPage v-else-if="isPersonal && personalRepository" :key="personalRepository.key"
                ref="personalPage" :repository="personalRepository" :title="heading" heading-id="agents-page-heading" />
              <AcornPageContent v-else-if="isPersonal" :value="{ title: heading, headingId: 'agents-page-heading' }">
                <AcornText role="alert"><p>Personal context is unavailable in this workspace.</p></AcornText>
              </AcornPageContent>
              <component v-else :is="pageContent" :variant="scenes.layout.fullWidth && isDetail ? 'full-width' : 'constrained'">
                <template v-if="isConfig || isModelAccess" #footer="{ restoreFocus }">
                  <UnsavedChangesFooter
                    v-if="isConfig"
                    placement="page"
                    :visible="showConfigFooter"
                    :busy="configSaving"
                    :disabled="busy || saveStuck"
                    :clear-disabled="busy || leaveState === 'unconfirmed'"
                    :clear-reason="leaveState === 'unconfirmed' && !busy ? 'Check what was saved before clearing changes.' : undefined"
                    :return-focus="() => restoreFocus(workspace.control('nameField'), pageHeading)"
                    :status-text="editing && !workspace.inlineConfigSession.value ? 'Saving here applies only to Agent Settings.' : undefined"
                    save-label="Save config"
                    @save="save('config')"
                    @clear="workspace.clearConfigDraft()"
                  />
                  <UnsavedChangesFooter
                    v-else-if="modelAccessWorkspace"
                    placement="page"
                    role="region"
                    aria-label="Model Access changes"
                    v-bind="modelAccessWorkspace.settingsFooter"
                    :return-focus="modelAccessWorkspace.restoreSettingsFocus"
                    save-label="Save settings"
                    clear-label="Discard edits"
                    @save="modelAccessWorkspace.saveSettings"
                    @clear="modelAccessWorkspace.clearSettings"
                  />
                </template>
                <AcornStack class="agents-content-stack" :class="{ 'agent-config-content': isConfig }">
                  <template v-if="isList"><P01CreateWorkspace region="list"><P14Relationships region="list"><AgentsTable :single-tenant="singleTenant" :agents="pageRows" :total="rows.length" :page="collectionPage" :page-count="pageCount" :route="route" :loading="catalogState === 'loading' || catalogState === 'idle'" :error="catalogState === 'error'" :scope="scope" :can-set-availability="catalogState === 'ready' && Boolean(catalog?.permissions.availability) && !actionBusy" @query="replaceQuery($event, 'q')" @sort="sort" @page="setPage" @navigate="navigationLink" @retry="loadCatalog" @availability="requestAvailability" /></P14Relationships></P01CreateWorkspace><P17DeleteAgent region="list" /><P16AccessVariants region="list" /></template>
                  <template v-else-if="isKnowledgeBases">
                    <KnowledgeBasesWorkspace :model-access="modelAccessRepository" :key="knowledgeBaseContextKey" v-if="!kbPrivateRetired && knowledgeBasesRepository && knowledgeBasesHost?.enabled && knowledgeBasesHost.state === 'ready' && (activeContext.path === null || activeContext.path.resolved)" ref="knowledgeBasesWorkspace" :repository="knowledgeBasesRepository" :creation-store="knowledgeBaseCreations" :row-operations="knowledgeBaseRowOperations" :file-operations="knowledgeBaseFileOperations" :context-key="knowledgeBaseContextKey" :target-label="knowledgeBaseTargetLabel" :recovery-available="Boolean(kbRecoveryRepository)" :blocked-kb-ids="kbReplacementBlockedIds" />
                    <template v-else>
                      <AcornHeading size="xl"><h2>Knowledge bases</h2></AcornHeading>
                      <AcornText v-if="kbPrivateRetired"><p>Reopen the workspace to load Knowledge Bases.</p></AcornText>
                      <AcornText v-else-if="knowledgeBasesHost && !knowledgeBasesHost.enabled" size="sm"><p>Knowledge Bases is unavailable in this workspace.</p></AcornText>
                      <template v-else-if="knowledgeBasesHost?.state === 'verification-error'">
                        <AcornText size="sm" role="alert"><p>Couldn’t verify workspace.</p></AcornText>
                        <AcornButton variant="secondary" size="sm"><button type="button" @click="loadKnowledgeBasesHost">Retry workspace verification</button></AcornButton>
                      </template>
                      <AcornText v-else-if="knowledgeBasesHost?.state === 'target-selection' || knowledgeBasesHost?.state === 'ready'" size="sm" role="status"><p>Choose a workspace</p></AcornText>
                      <LoadingStatus v-else :message="knowledgeBasesHost?.state === 'provisioning' ? 'Preparing workspace…' : 'Checking workspace…'" />
                    </template>
                  </template>
                  <BrandWorkspace v-else-if="isBrand && activeBrandAssetsRepository && activeBrandProfileRepository" :key="activeBrandAssetsRepository.key" ref="brandAssetsPage" :assets-repository="activeBrandAssetsRepository" :profile-repository="activeBrandProfileRepository" />
                  <AcornText v-else-if="isBrand" role="alert"><p>Brand assets are unavailable in this workspace.</p></AcornText>
                  <template v-else-if="isMemory && activeMemoryCapabilityRepository && activeMemoryCatalogRepository">
                    <div v-show="!memoryPage?.creationView">
                  <MemoryWorkspace :key="activeMemoryCatalogRepository.key" ref="memoryPage" :repository="activeMemoryCatalogRepository" :capability-repository="activeMemoryCapabilityRepository" :search="route.search" @navigate="(path,replace)=>navigateTo(path,false,replace)" />
                    </div>
                    <MemoryCreationPanel v-if="memoryPage?.creationView" :view="memoryPage.creationView" :external-busy="memoryPage.creationExternalBusy"
                      @close="memoryPage.closePanel()" @edit="(field,value)=>memoryPage?.editCreation(field,value)"
                      @save="memoryPage.saveCreation()" @confirm="memoryPage.confirmCreation($event)" @check="memoryPage.checkCreation()" @review="memoryPage.closePanel()" />
                  </template>
                  <AcornText v-else-if="isMemory" role="alert"><p>Your memory setting is unavailable in this workspace.</p></AcornText>
                  <ChatConfigurationWorkspace v-else-if="route.pathname === chatConfigurationPath && activeChatConfiguration" :key="activeChatConfiguration.key" :repository="activeChatConfiguration" />
                  <AcornText v-else-if="route.pathname === chatConfigurationPath" role="alert"><p>Chat configuration is unavailable in this workspace.</p></AcornText>
                  <TopicsPage v-else-if="isTopics" :controller="topicsController" :repository="topicsRepository" :link="navigationPath" :explorer-search="topicsExplorerSearch" :demo="isDemo" @navigate="navigationLink" />
                  <TaggingModelPage v-else-if="isTaggingModel" :repository="topicsRepository" :link="navigationPath" @navigate="navigationLink" />
                  <ExtensionSettings v-else-if="page?.id === 'extensions' && settingsSession && extensionSettings?.sections.length" :key="settingsEpoch" :session="settingsSession" :context="activeContext" :settings="extensionSettings" @loaded="extensionSettings = $event" />
                  <AcornStack v-else-if="page?.id === 'extensions'">
                    <template v-if="settingsFailed">
                      <AcornText role="alert"><p>Could not load extension settings.</p></AcornText>
                      <AcornButton variant="secondary"><button type="button" @click="settingsRetry++">Retry</button></AcornButton>
                    </template>
                    <AcornText v-else-if="extensionSettings || !settingsSession" role="status"><p>No extension settings are available.</p></AcornText>
                    <LoadingStatus v-else message="Loading extension settings…" />
                  </AcornStack>
                  <ModelAccessWorkspace v-else-if="isModelAccess && modelAccessRepository" ref="modelAccessWorkspace" :repository="modelAccessRepository" :show-tenant="!isDemo">
                    <template #leave-dialog>
                      <ModelAccessLeaveDialog
                        :open="modelAccessWorkspace?.providerLeaveOpen ?? false"
                        :title="modelAccessWorkspace?.leaveTitle ?? 'Unsaved provider changes'"
                        :description="modelAccessWorkspace?.leaveDescription ?? ''"
                        :return-focus="modelAccessWorkspace?.decisionReturn ?? null"
                        @keep="keepModelEditing" @discard="discardModelChanges" />
                    </template>
                  </ModelAccessWorkspace>
                  <ArtifactsWorkspace v-else-if="isArtifacts && artifactsRepository" ref="artifactsWorkspace" :repository="artifactsRepository" :context="activeContext" :authoring-bridge="chatAuthoring.bridge" :authoring-host="artifactAuthoringHost" />
                  <MentionsWorkspace v-else-if="isMentions" ref="mentionsWorkspace" :context="activeContext" :repository="isDemo?undefined:mentionsRepository" />
                  <GuardrailsPage v-else-if="isGuardrails && guardrailsRepository" ref="guardrailsWorkspace" :repository="guardrailsRepository" :context="activeContext" />
                  <SkillsWorkspace v-else-if="isSkills" ref="skillsWorkspace" :context="activeContext" :repository="isDemo?undefined:skillsRepository" @create-chat="launchSkillsAuthoring" />
                  <AcornStack v-else-if="route.pathname===routedViews.skills.path"><AcornHeading size="xl"><h2>Skills</h2></AcornHeading><AcornEmptyState :value="{ heading: 'Skills unavailable', headingLevel: 3, description: 'Skills are unavailable in this workspace.' }" /></AcornStack>
                  <template v-else-if="isDetail">
                    <template v-if="!(catalogState === 'ready' && selected && detailState === 'ready' && detail && draftConfig && (isResource || route.section === 'instructions'))">
                      <AcornHeading size="xl" :class="{ 'agent-config-title': route.section === 'config' }"><h2>{{ route.section === 'config' ? agentSettingsLabel : section.label }}</h2></AcornHeading>
                      <AcornText v-if="route.section !== 'config' && 'description' in section" size="sm" tone="secondary"><p class="agent-page-description">{{ section.description }}</p></AcornText>
                    </template>
                    <div v-if="catalogState === 'error'" class="agent-feedback-state"><AcornText size="sm" role="alert"><p>Couldn’t load agents.</p></AcornText><AcornButton variant="secondary" size="sm"><button type="button" @click="loadCatalog">Retry</button></AcornButton></div>
                    <div v-else-if="catalogState === 'ready' && !selected" class="agent-feedback-state"><AcornEmptyState :value="{
                      heading: 'Agent unavailable',
                      headingLevel: 3,
                      description: 'This agent is not available in the selected scope.',
                    }" /></div>
                    <div v-else-if="detailState === 'error'" class="agent-feedback-state"><AcornText size="sm" role="alert"><p>Couldn’t load agent details.</p></AcornText><AcornButton variant="secondary" size="sm"><button type="button" @click="loadDetail">Retry loading agent details</button></AcornButton></div>
                    <LoadingStatus view v-else-if="catalogState !== 'ready' || detailState !== 'ready'" message="Loading agent details…" />
                    <template v-else-if="detail && draftConfig">
                      <P08SavedDetail region="detail-notices"><AcornText size="sm" v-if="!canEdit"><p class="agent-read-only">{{ readOnlyReason }}</p></AcornText>
                      <AcornInlineAlert v-if="saveErrorHere" :key="workspace.saveAttempt.value" ref="saveAlert" :tone="saveErrorTone" announcement="assertive"><div data-acorn-inline-alert-message><p>{{ saveError }}</p></div><div v-if="saveErrorTarget" data-acorn-inline-alert-actions><AcornButton variant="secondary" size="sm"><button type="button" @click="goToSaveTarget">Go to {{ saveErrorTarget.label }}</button></AcornButton></div></AcornInlineAlert>
                      <!-- Why Save changes is unavailable, on every section but Instructions (which states the conflict beside Reload
                           instructions), unless the save alert above is that statement already. It stands for as long as Save changes is blocked. -->
                      <AcornInlineAlert v-if="conflictReasonHere" tone="warning"><div data-acorn-inline-alert-message><p>{{ workspace.saveBlockedReason.value }}</p></div><div data-acorn-inline-alert-actions><AcornButton variant="secondary" size="sm"><button type="button" @click="goToReloadInstructions">Go to Instructions</button></AcornButton></div></AcornInlineAlert></P08SavedDetail><P16AccessVariants region="detail-notices" />
                      <P10PromptBuilder region="detail-builder" /><P11PromptBlock region="detail-builder" />
                      <template v-if="route.section === 'config'">
                        <AgentConfigSection v-model="draftConfig" :detail="detail" :editing="editing" :error="configError" :busy="busy"><template #scene-units><P03ResponseFormat region="detail-config" /></template><template #scene-units-end><P05StartingPrompts region="detail-config" /></template></AgentConfigSection>
                        <P14Relationships region="detail-config" />
                      </template>
                      <P09Instructions v-else-if="route.section === 'instructions'" region="detail-instructions"><AgentInstructionsSection :model-value="editing ? draftInstructions : detail.instructions" :editing="editing && detail.instructionsEditable !== false" :busy="busy" :name="agentTitle" :editable="detail.instructionsEditable" @update:model-value="draftInstructions = $event" /></P09Instructions>
                      <P12ResourceAssignments v-else-if="isResource" region="detail-resources">
                        <AgentResourcesCollection
                        v-if="route.section === 'skills' || route.section === 'artifacts'"
                        :key="route.section"
                        :section="route.section as 'skills' | 'artifacts'"
                        :label="section.label"
                        :agent-name="agentTitle"
                        :items="resources?.[resourceSection] ?? []"
                        :loading="resourceState === 'loading'"
                        :error="resourceState === 'error'"
                        :can-edit="canEdit"
                        :editing="editing && canEdit"
                        @retry="loadResources"
                      />
                        <AgentResourcesSection v-else :key="route.section" :label="section.label" :name="agentTitle" :items="resources?.[resourceSection] ?? []" :loading="resourceState === 'loading'" :error="resourceState === 'error'" :editing="editing && canEdit" @retry="loadResources" />
                      </P12ResourceAssignments>
                    </template>
                  </template>
                  <template v-else><AcornHeading size="xl"><h2>{{ page?.label ?? 'Page not found' }}</h2></AcornHeading><div class="agent-feedback-state"><AcornEmptyState :value="{
                    heading: page ? `${page.label} is coming next` : 'Page unavailable',
                    headingLevel: 3,
                    description: page ? 'Use the navigation to return to Agents.' : 'Choose a page from the navigation to continue.',
                  }" /><AcornButton variant="secondary" size="sm"><a :href="navigationPath(agentsPath)" @click="navigationLink($event, agentsPath)">Go to agents</a></AcornButton></div></template>
              </AcornStack></component>
          </template>
          </component>
        </main>
        </template>
        <template #companion>
          <Transition :css="false" @before-enter="splitPanelTransition.beforeEnter" @enter="splitPanelTransition.enter" @before-leave="splitPanelTransition.beforeLeave" @leave="splitPanelTransition.leave" @after-leave="afterWorkspacePanelLeave" @enter-cancelled="splitPanelTransition.cancel" @leave-cancelled="splitPanelTransition.cancel">
          <div v-if="workspacePanelOpen" slot="companion" class="agents-workspace-companion">
          <MemoryDetailsPanel v-if="memoryCompanion" ref="memoryPanel" :view="memoryCompanion" :deletion="memoryPage?.deletion" @remove="memoryPage?.requestDeletion($event)" @check="memoryPage?.checkDeletion()" @close="memoryPage?.closePanel()" @retry="memoryPage?.retryDetail()" />
          <SkillDetailsPanel v-if="skillDetailOpen && skillsCompanion" ref="skillDetailsPanel" :view="skillsCompanion" :scoped="activeContext.path !== null" @close="skillsWorkspace?.closePanel()" @retry="skillsWorkspace?.retryDetail()" />
          <ArtifactTypeDetails v-if="artifactDetailOpen && artifactsWorkspace?.companion" ref="artifactTypePanel" :view="artifactsWorkspace.companion" :can-edit="artifactsWorkspace.canEditDetails" :edit="artifactsWorkspace.detailsEdit" @edit="artifactsWorkspace.editDetails()" @close="artifactsWorkspace?.closePanel()" @retry="artifactsWorkspace?.retryDetail()" />
          <GuardrailCreatePanel v-if="guardrailsCreating && guardrailsWorkspace" :controller="guardrailsWorkspace.controller" />
          <GuardrailDetailsPanel v-else-if="guardrailsPanelOpen && guardrailsWorkspace" ref="guardrailDetailsPanel" :controller="guardrailsWorkspace.controller" />
          <ToolDraftArtifact v-if="toolAuthoringWorkspace?.draftView" ref="toolDraftPanel" :view="toolAuthoringWorkspace.draftView" :editable="toolAuthoringWorkspace.draftEditable" :can-validate="toolAuthoringWorkspace.draftCanValidate" :can-save="toolAuthoringWorkspace.draftCanSave" :available-message="toolAuthoringWorkspace.draftAvailableMessage" :references="toolAuthoringWorkspace.referencesView" @change="(field,value)=>toolAuthoringWorkspace?.draftChange(field,value)" @validate="toolAuthoringWorkspace?.draftValidate()" @save="toolAuthoringWorkspace?.draftSave()" @retry="toolAuthoringWorkspace?.draftRetry()" @retry-content="toolAuthoringWorkspace?.draftRetryContent()" @refresh-content="toolAuthoringWorkspace?.draftRefreshContent()" @refresh-registration="toolAuthoringWorkspace?.draftRefreshRegistration()" @finish-registration="toolAuthoringWorkspace?.draftFinishRegistration()" @close="toolAuthoringWorkspace?.closeDraft($event)" @select-integration="toolAuthoringWorkspace?.selectIntegration($event)" @create-integration="toolAuthoringWorkspace?.createIntegration($event)" @retry-integrations="toolAuthoringWorkspace?.retryIntegrations()"/>
          <IntegrationPanel v-if="toolsWorkspace?.integrationView && !integrationCreating" ref="integrationPanel" :view="toolsWorkspace.integrationView" :editable="toolsWorkspace.integrationEditable" :can-test="toolsWorkspace.integrationCanTest" :can-remove-credential="toolsWorkspace.integrationCanRemoveCredential" @remove-credential="toolsWorkspace?.integrationRemoveCredential()" :test-available="toolsWorkspace.integrationTestAvailable" @test="toolsWorkspace?.integrationTest()" @save-and-test="toolsWorkspace?.integrationSaveAndTest()" @change="(field,value)=>toolsWorkspace?.integrationChange(field,value)" @save="toolsWorkspace?.integrationSave()" @clear="toolsWorkspace?.integrationClear()" @refresh="toolsWorkspace?.integrationRefresh()" @review-test="toolsWorkspace?.integrationReviewTest($event)" @resolve-test="toolsWorkspace?.integrationResolveTest()" @close="toolsWorkspace?.closeIntegration($event)"/>
          <McpCatalog v-if="toolsWorkspace?.mcpCatalogView" ref="mcpCatalogPanel" :repository="toolsWorkspace.mcpCatalogView.repository" :context="toolsWorkspace.mcpCatalogView.context" :active="true" :servers="toolsWorkspace.mcpCatalogView.servers" :servers-ready="toolsWorkspace.mcpCatalogView.serversReady" :refresh-servers="toolsWorkspace.mcpCatalogView.refreshServers" :invalidate-tools="toolsWorkspace.mcpCatalogView.invalidateTools" @busy="toolsWorkspace?.mcpCatalogBusy($event)" @close="toolsWorkspace?.closeMcpCatalog()"/>
          <McpServerPanel v-if="toolsWorkspace?.mcpView && !mcpCreating" ref="mcpServerPanel" :view="toolsWorkspace.mcpView" :editable="toolsWorkspace.mcpEditable" :oauth="toolsWorkspace.mcpOauth" :discovery="toolsWorkspace.mcpDiscovery" :can-test="toolsWorkspace.mcpCanTest" :can-remove="toolsWorkspace.mcpCanRemove" @test-connection="toolsWorkspace?.mcpTest()" @retry-tools="toolsWorkspace?.mcpRetryTools()" @reconcile="toolsWorkspace?.mcpReconcile()" @self="toolsWorkspace?.mcpSelf($event)" @remove="toolsWorkspace?.mcpRemove($event)" @oauth-busy="toolsWorkspace?.mcpOauthBusy($event)" @change="toolsWorkspace?.mcpChange($event)" @header="(index,field,value)=>toolsWorkspace?.mcpHeader(index,field,value)" @add-header="toolsWorkspace?.mcpAddHeader()" @remove-header="toolsWorkspace?.mcpRemoveHeader($event)" @create="toolsWorkspace?.mcpCreate()" @save="toolsWorkspace?.mcpSave()" @clear="toolsWorkspace?.mcpClear()" @credentials="toolsWorkspace?.mcpCredentials()" @refresh="toolsWorkspace?.mcpRefresh()" @close="toolsWorkspace?.closeMcp($event)"/>
          <ToolDetailsPanel v-if="toolSelection && toolsRepository" ref="toolPanel" :tool="toolSelection.tool" :repository="toolsRepository" :host="toolsHost" :context-key="toolsContextKey(activeContext)" :return-focus="toolSelection.source" :refresh="refreshTools" :maintained="maintainedTool" @close="closeToolDetails" @open-module="openToolModule" />
          <SceneCompanionPanel v-else-if="!toolSelection && sceneCompanion" :companion="sceneCompanion" />
          </div>
          </Transition>
        </template>
        </AcornSplitLayout>
        </template>
      </AcornMainWorkArea>
      <div
        v-if="resourceDrawerPage && (workspaceView === 'split' || mentionsPanelOpen)"
        class="agents-resource-drawer-backdrop"
        aria-hidden="true"
        @pointerdown.prevent
        @click.self="dismissResourceDrawer"
      />
    </AcornAppLayout>
    <MentionDetailsPanel v-if="mentionsCompanion && !mentionCreate?.view" ref="mentionDetailsPanel" :view="mentionsCompanion" @close="mentionsWorkspace?.closePanel($event)" @retry="mentionsWorkspace?.retryDetail()" />
    <ArtifactTypeIntake v-if="artifactsWorkspace?.companion?.intake" :model="artifactsWorkspace.companion.intake" @close="artifactsWorkspace.closeIntake()" />
    <Teleport to="body">
      <McpServerPanel v-if="isTools && mcpCreating && toolsWorkspace?.mcpView" ref="mcpServerPanel" :view="toolsWorkspace.mcpView" :editable="toolsWorkspace.mcpEditable" :oauth="toolsWorkspace.mcpOauth" :discovery="toolsWorkspace.mcpDiscovery" :can-test="toolsWorkspace.mcpCanTest" :can-remove="toolsWorkspace.mcpCanRemove" @test-connection="toolsWorkspace?.mcpTest()" @retry-tools="toolsWorkspace?.mcpRetryTools()" @reconcile="toolsWorkspace?.mcpReconcile()" @self="toolsWorkspace?.mcpSelf($event)" @remove="toolsWorkspace?.mcpRemove($event)" @oauth-busy="toolsWorkspace?.mcpOauthBusy($event)" @change="toolsWorkspace?.mcpChange($event)" @header="(index,field,value)=>toolsWorkspace?.mcpHeader(index,field,value)" @add-header="toolsWorkspace?.mcpAddHeader()" @remove-header="toolsWorkspace?.mcpRemoveHeader($event)" @create="toolsWorkspace?.mcpCreate()" @save="toolsWorkspace?.mcpSave()" @clear="toolsWorkspace?.mcpClear()" @credentials="toolsWorkspace?.mcpCredentials()" @refresh="toolsWorkspace?.mcpRefresh()" @close="toolsWorkspace?.closeMcp($event)"/>
      <IntegrationPanel v-if="isTools && integrationCreating && toolsWorkspace?.integrationView" ref="integrationPanel" :view="toolsWorkspace.integrationView" :editable="toolsWorkspace.integrationEditable" :can-test="toolsWorkspace.integrationCanTest" :can-remove-credential="toolsWorkspace.integrationCanRemoveCredential" @remove-credential="toolsWorkspace?.integrationRemoveCredential()" :test-available="toolsWorkspace.integrationTestAvailable" @test="toolsWorkspace?.integrationTest()" @save-and-test="toolsWorkspace?.integrationSaveAndTest()" @change="(field,value)=>toolsWorkspace?.integrationChange(field,value)" @save="toolsWorkspace?.integrationSave()" @clear="toolsWorkspace?.integrationClear()" @refresh="toolsWorkspace?.integrationRefresh()" @review-test="toolsWorkspace?.integrationReviewTest($event)" @resolve-test="toolsWorkspace?.integrationResolveTest()" @close="toolsWorkspace?.closeIntegration($event)"/>
    </Teleport>
    <ToolUploadPanel v-if="isTools && toolModule && toolsHost && toolsRepository" :key="toolModule.epoch" ref="toolUploadPanel" :repository="toolsRepository"
      :context="{ key: toolsContextKey(activeContext), host: toolsHost }" :initial="toolModule.initial" :return-focus="toolModule.source"
      @close="closeToolModule" @uploaded="moduleUploaded" />
    <SkillImportFlow v-if="skillsPanelOpen && skillImport" :key="skillImport.token" :editor="skillImport" :return-focus="skillsWorkspace?.createReturnFocus() ?? null" />
    <MentionCreatePanel v-if="mentionsPanelOpen && mentionCreate?.view" :key="mentionCreate.view.nonce"
      :state="mentionCreate.view" :controller="mentionCreate" :return-focus="mentionsWorkspace?.createReturnFocus() ?? null" @close="mentionsWorkspace?.closeCreation()" />
    <KnowledgeBaseRecoveryPanel v-if="knowledgeBasesWorkspace?.recoveryOpen&&kbRecoveryRepository" :key="kbRecoveryRepository.key" ref="kbRecoveryPanel" :return-target="knowledgeBasesWorkspace.recoverySource ?? pageHeading" :repository="kbRecoveryRepository" :records="knowledgeBasesWorkspace.visibleRecords" @session-ended="creationSessionEnded=true" :target-label="knowledgeBaseTargetLabel" @close="knowledgeBasesWorkspace?.closeRecovery()" />
    <KnowledgeBaseDetail v-if="knowledgeBasesWorkspace?.detailId" :key="knowledgeBasesWorkspace.detailId" ref="knowledgeBasePanel" :return-target="knowledgeBasesWorkspace.detailSource ?? pageHeading" :configuration-managed="Boolean(kbConfigurationRepository)" :title="knowledgeBasesWorkspace.detailTitle" :record="knowledgeBasesWorkspace.record" :state="knowledgeBasesWorkspace.detailState" :tab="knowledgeBasesWorkspace.detailTab" :files="knowledgeBasesWorkspace.files" :content="knowledgeBasesWorkspace.content" :search-state="knowledgeBasesWorkspace.searchState" :search-preview-open="knowledgeBasesWorkspace.searchPreviewOpen" :search-preview-source="knowledgeBasesWorkspace.searchPreviewSource" @open-search-preview="knowledgeBasesWorkspace?.openSearchPreview($event)" @close-search-preview="knowledgeBasesWorkspace?.closeSearchPreview()" :can-search="Boolean(knowledgeBasesRepository?.search)" @search="knowledgeBasesWorkspace?.runSearch($event)" @retry-search="knowledgeBasesWorkspace?.retrySearch()" :file-operations="knowledgeBasesWorkspace.fileStates" :file-mutation-blocked="kbReplacementBlockedIds.has(knowledgeBasesWorkspace.detailId??'')" :preview="knowledgeBasesWorkspace.documentPreview" :error="knowledgeBasesWorkspace.detailError" :can-preview="Boolean(knowledgeBasesRepository?.document)" @preview="(file,source)=>knowledgeBasesWorkspace?.openDocument(file,source)" @close-preview="knowledgeBasesWorkspace?.closeDocumentPreview()" :can-upload="Boolean(knowledgeBasesRepository?.upload)" :can-delete-document="Boolean(knowledgeBasesRepository?.removeDocument)" @upload="knowledgeBasesWorkspace?.uploadFiles($event)" @remove="knowledgeBasesWorkspace?.removeFile($event)" @close="knowledgeBasesWorkspace?.closeDetail()" @retry="knowledgeBasesWorkspace?.loadDetail()" @tab="knowledgeBasesWorkspace?.setDetailTab($event)">
      <template #availability><KnowledgeBaseAvailability v-if="knowledgeBasesWorkspace?.record&&kbAvailabilityRepository" :key="kbAvailabilityRepository.key+':'+knowledgeBasesWorkspace.record.id" :id="knowledgeBasesWorkspace.record.id" :repository="kbAvailabilityRepository" :activity="kbAvailabilityActivity" :busy="kbReplacementExternalBusy||kbIndexActivity.blocked(knowledgeBaseContextKey,knowledgeBasesWorkspace.record.id)||kbReplacementActivity.blocked(knowledgeBaseContextKey,knowledgeBasesWorkspace.record.id)||kbConfigurationActivity.blocked(knowledgeBaseContextKey,knowledgeBasesWorkspace.record.id)" :context-key="knowledgeBaseContextKey" :target-label="knowledgeBaseTargetLabel" /></template>
      <template v-if="kbIndexRepository" #indexRecovery><KnowledgeBaseIndexRecovery v-if="knowledgeBasesWorkspace?.record&&kbIndexRepository" :key="kbIndexRepository.key+':'+knowledgeBasesWorkspace.record.id" :id="knowledgeBasesWorkspace.record.id" :repository="kbIndexRepository" :activity="kbIndexActivity" :context-key="knowledgeBaseContextKey" :target-label="knowledgeBaseTargetLabel" :search="knowledgeBasesWorkspace.searchState" :busy="knowledgeBasesWorkspace.detailState==='content-loading'||kbReplacementExternalBusy||kbReplacementActivity.blocked(knowledgeBaseContextKey,knowledgeBasesWorkspace.record.id)||kbAvailabilityActivity.blocked(knowledgeBaseContextKey,knowledgeBasesWorkspace.record.id)||kbConfigurationActivity.blocked(knowledgeBaseContextKey,knowledgeBasesWorkspace.record.id)" @rerun="(options,source)=>knowledgeBasesWorkspace?.rerunSearch(options,source)" /></template>
      <template #configuration><KnowledgeBaseConfiguration v-if="knowledgeBasesWorkspace?.record&&kbConfigurationRepository" :key="kbConfigurationRepository.key+':'+knowledgeBasesWorkspace.record.id" :id="knowledgeBasesWorkspace.record.id" :repository="kbConfigurationRepository" :activity="kbConfigurationActivity" :context-key="knowledgeBaseContextKey" :target-label="knowledgeBaseTargetLabel" :busy="kbReplacementExternalBusy||kbIndexActivity.blocked(knowledgeBaseContextKey,knowledgeBasesWorkspace.record.id)||kbReplacementActivity.blocked(knowledgeBaseContextKey,knowledgeBasesWorkspace.record.id)||kbAvailabilityActivity.blocked(knowledgeBaseContextKey,knowledgeBasesWorkspace.record.id)" @refresh="refreshKnowledgeBaseAfterReplacement" /></template>
      <template #replacement><KnowledgeBaseReplacement v-if="knowledgeBasesWorkspace?.record&&kbReplacementRepository" :key="kbReplacementRepository.key+':'+knowledgeBasesWorkspace.record.id" :id="knowledgeBasesWorkspace.record.id" :repository="kbReplacementRepository" :activity="kbReplacementActivity" :context-key="knowledgeBaseContextKey" :target-label="knowledgeBaseTargetLabel" :busy="kbReplacementExternalBusy||kbIndexActivity.blocked(knowledgeBaseContextKey,knowledgeBasesWorkspace.record.id)||kbConfigurationActivity.blocked(knowledgeBaseContextKey,knowledgeBasesWorkspace.record.id)||kbAvailabilityActivity.blocked(knowledgeBaseContextKey,knowledgeBasesWorkspace.record.id)" @refresh="refreshKnowledgeBaseAfterReplacement" /></template>
      <template #fileOperations><KnowledgeBaseFileOperationStatus :store="knowledgeBaseFileOperations" :record="{ contextKey: knowledgeBaseContextKey, id: knowledgeBasesWorkspace.detailId }" /></template>
    </KnowledgeBaseDetail>
    <AcornText size="sm" role="status"><p class="sr-only">{{ explorerRoute || isEvaluations || isLab || isFiles || isWiki || isKnowledgeBases ? '' : announcement }}</p></AcornText>

    <P08SavedDetail region="leave-dialog">
      <AcornDialog
        :open="leaveOpen"
        controlled
        :initial-focus-element="leaveCloseButton"
        :final-focus-element="pageHeading"
        @dialog-open-change="dialogChange($event, 'leave')"
      >
        <section data-acorn-dialog-content class="agents-dialog">
          <header>
            <AcornSurfaceHeader>
              <AcornHeading size="sm" slot="heading"><h2 data-acorn-dialog-title>{{ workspace.leaveChoice.value.title }}</h2></AcornHeading>
              <AcornButton v-if="workspace.leaveChoice.value.kind !== 'leave'" slot="dismiss" variant="ghost" size="icon-sm">
                <button ref="leaveCloseButton" type="button" data-acorn-dialog-close aria-label="Close dialog" :disabled="busy">
                  <AppIcon name="action.close" data-acorn-button-icon="start" />
                </button>
              </AcornButton>
            </AcornSurfaceHeader>
          </header>
          <div data-acorn-dialog-body>
            <AcornBox>
              <AcornText size="sm" v-if="workspace.leaveChoice.value.kind === 'leave'"><p>{{ workspace.leaveChoice.value.advice }}</p></AcornText>
              <AcornText size="sm" v-else-if="leaveState === 'unconfirmed'"><p>{{ workspace.leaveChoice.value.unconfirmed }}</p></AcornText>
              <AcornText size="sm" v-else><p>{{ leaveNotice ? `${leaveNotice} ` : '' }}You have unsaved changes in {{ [configDirty || sessionBridge.dirty('config') ? 'Config' : '', instructionsDirty || sessionBridge.dirty('instructions') ? 'Instructions' : '', ...leaveGuardLabels].filter(Boolean).join(' and ') }}. {{ workspace.leaveChoice.value.advice }}</p></AcornText>
              <AcornText size="sm" v-if="leaveAlert" role="alert"><p class="agent-error">{{ leaveAlert }}</p></AcornText>
            </AcornBox>
          </div>
          <footer v-if="workspace.leaveChoice.value.kind === 'leave'" class="agents-dialog-actions">
            <AcornButton variant="secondary" size="sm"><button type="button" data-acorn-dialog-close :disabled="busy" @click="keepEditing">Keep editing</button></AcornButton>
            <AcornButton variant="primary" size="sm"><button type="button" :disabled="busy" @click="workspace.leaveKeepingWork">Leave</button></AcornButton>
          </footer>
          <footer v-else class="agents-dialog-actions">
            <AcornButton :variant="workspace.leaveChoice.value.canSave ? 'secondary' : 'primary'" size="sm"><button type="button" :disabled="busy" @click="discardAndLeave">Discard changes</button></AcornButton>
            <AcornButton :variant="workspace.leaveChoice.value.canSave ? 'primary' : 'secondary'" size="sm" :loading="busy && workspace.savingFrom.value === 'dialog'"><button type="button" :disabled="(busy && workspace.savingFrom.value !== 'dialog') || (!busy && !workspace.leaveChoice.value.canSave)" @click="saveAndLeave">Save changes</button></AcornButton>
          </footer>
        </section>
      </AcornDialog>
    </P08SavedDetail>
    <P14Relationships region="availability-dialog"><AcornDialog :open="availability !== null" controlled :final-focus-element="dialogReturn" @dialog-open-change="dialogChange($event, 'availability')"><section data-acorn-dialog-content class="agents-dialog"><header><AcornSurfaceHeader><AcornHeading size="sm" slot="heading"><h2 data-acorn-dialog-title>Change availability?</h2></AcornHeading></AcornSurfaceHeader></header><div data-acorn-dialog-body><AcornBox><AcornText size="sm"><p>{{ availability?.agent.name }} will be {{ availability?.available ? 'available' : 'unavailable' }} for {{ scope }}. This overrides inherited availability for this scope.</p></AcornText><AcornText size="sm" v-if="actionError" role="alert"><p class="agent-error">{{ actionError }}</p></AcornText></AcornBox></div><footer class="agents-dialog-actions"><AcornButton variant="primary" size="sm" :loading="actionBusy"><button type="button" :disabled="actionBusy" @click="commitAvailability">{{ availability?.available ? 'Make available' : 'Make unavailable' }}</button></AcornButton></footer></section></AcornDialog></P14Relationships>
    <P01CreateWorkspace region="overlays" :focus-fallback="currentPageHeading" /><P03ResponseFormat region="overlays" /><P05StartingPrompts region="overlays" /><P08SavedDetail region="overlays" /><P09Instructions region="overlays" />
    <P10PromptBuilder region="overlays" :can-save-instructions="canSaveInstructions" @go-to-save-target="goToSaveTarget" />
    <P11PromptBlock region="overlays" /><P12ResourceAssignments region="overlays" /><P13ResourceDetails /><P14Relationships region="overlays" /><P15AggregateSave region="overlays" /><P16AccessVariants region="overlays" /><P17DeleteAgent region="overlays" />
    <AcornDrawer class="app-navigation-drawer" :open="menuOpen" controlled :initial-focus-element="modelMenuReturn" size="sm" :final-focus-element="menuButton" @drawer-open-change="menuChange"><section id="agents-mobile-navigation" data-acorn-drawer-content><header><AcornSurfaceHeader><AcornHeading size="sm" slot="heading"><h2 data-acorn-drawer-title>{{ isDetail ? agentTitle : 'AgentFlow' }}</h2></AcornHeading><div slot="dismiss"><AcornButton variant="ghost" size="sm"><button type="button" data-acorn-drawer-close aria-label="Close navigation" @click="menuOpen = false"><AppIcon name="action.close" data-acorn-button-icon="start" /></button></AcornButton></div></AcornSurfaceHeader></header><div data-acorn-drawer-body><AcornBox>
        <div class="agents-context" role="group" aria-label="Workspace scope">
          <AcornText v-if="tenantLabel || tenantId" size="sm"><span><strong>{{ tenantLabel || tenantId }}</strong></span></AcornText>
          <WorkspaceScopeSwitcher v-if="!singleTenant" :directory="scopeDirectory" :active="activeContext" :can-manage-scopes="isList && canManageScopes" :disabled="busy || actionBusy || !!availability || isBrand&&brandAssetsPage?.contextBlocked || isFiles&&filesWorkspace?.contextBlocked || isWiki&&wikiWorkspace?.contextBlocked || isMemory&&memoryPage?.contextBlocked || isPersonal&&personalPage?.contextBlocked || skillsContextBlocked || guardrailsContextBlocked || mentionsContextBlocked || isChat&&chatContextBlocked || isModelAccess&&modelAccessWorkspace?.contextBlocked || isToolAuthoring&&toolAuthoringWorkspace?.contextBlocked || isTools&&toolsBusy" @apply="applyContext" @open-scopes="emit('open-scopes')" />
        </div>
        <AcornNavigation v-if="!isDetail"><nav aria-label="Mobile product areas"><div data-acorn-navigation-primary>
          <ul v-for="group in groups" :key="group.label" :aria-label="group.label">
            <li v-for="page in group.pages" :key="page.id">
              <a :href="navigationPath(page.path)" :aria-current="page.id === hostPage?.id ? 'page' : undefined"
                @click="navigationLink($event, page.path)">
                <span data-acorn-navigation-icon><AppIcon :name="page.icon ?? 'page.agent'" /></span>
                <span data-acorn-navigation-label>{{ page.label }}</span>
              </a>
            </li>
          </ul>
          <ul><li v-for="item in visibleAreas" :key="item.id"><a :href="navigationPath(item.id === 'configuration' ? agentsPath : item.pages[0].path)" :aria-current="!hostPage && area.id === item.id ? 'page' : undefined" @click="navigationLink($event, item.id === 'configuration' ? agentsPath : item.pages[0].path)">{{ item.label }}</a></li></ul></div></nav></AcornNavigation><AcornNavigation v-if="isDetail"><nav aria-label="Mobile workspace navigation"><div data-acorn-navigation-primary><ul><li><a :href="listPath" @click="navigationLink($event, listPath)">Back to agents</a></li><li v-for="item in detailSections" :key="item.id"><a :href="sectionPath(item.id)" :aria-current="route.section === item.id ? 'page' : undefined" @click="navigationLink($event, sectionPath(item.id))">{{ item.label }}</a></li></ul></div></nav></AcornNavigation>
        <WorkspaceSectionLinks v-else-if="!hostPage" label="Mobile workspace navigation" :pages="areaPages"
          :active-page="page?.id" :link="navigationPath" @navigate="navigationLink" @prefetch="schedulePrefetch" @prefetch-cancel="cancelPrefetch" />
        <AcornInformationList v-if="isDetail && selected && !singleTenant" density="comfortable" separators="none"><dl aria-label="Agent scope"><div><dt><AcornText size="md" tone="secondary"><span>Created in</span></AcornText></dt><dd><AcornText size="md"><span>{{ selected.createdAt }}</span></AcornText></dd></div><div><dt><AcornText size="md" tone="secondary"><span>Availability scope</span></AcornText></dt><dd><AcornText size="md"><span>{{ selected.kind === 'main' ? '—' : selected.availabilitySetAt }}</span></AcornText></dd></div></dl></AcornInformationList><div v-if="canSignOut" class="agents-live-actions"><AcornButton variant="ghost" size="sm"><button v-if="!singleTenant" type="button" :disabled="busy" @click="leaveWorkspace('change-workspace')">{{ canChangeTenant ? 'Change tenant' : 'Change workspace' }}</button></AcornButton><AcornButton variant="ghost" size="sm"><button type="button" :disabled="busy" @click="leaveWorkspace('sign-out')">Sign out</button></AcornButton></div></AcornBox></div></section></AcornDrawer>
  </div>
  <Teleport to="body"><AcornConfirmationDialog v-if="toolsLeaveOpen" :open="toolsLeaveOpen" :final-focus-element="toolsLeaveReturn" @confirmation-action="decideToolsLeave($event.detail.action==='confirm')"><section data-acorn-confirmation-dialog-content><header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>Unsaved changes</h2></AcornHeading></header><div data-acorn-confirmation-dialog-body><AcornBox><AcornText size="sm"><p data-acorn-confirmation-dialog-message>Discard the unsaved local tool changes?</p></AcornText></AcornBox></div><footer class="tool-settings-actions"><AcornButton variant="secondary" size="sm"><button type="button" data-acorn-confirmation-dialog-cancel>Keep editing</button></AcornButton><AcornButton variant="destructive" size="sm"><button type="button" data-acorn-confirmation-dialog-confirm>Discard changes</button></AcornButton></footer></section></AcornConfirmationDialog></Teleport>
 <Teleport to="body"><AcornConfirmationDialog :open="kbDepartureKind!==null" :final-focus-element="kbDepartureReturn" @confirmation-action="decideKbDeparture($event.detail.action==='confirm')"><section data-acorn-confirmation-dialog-content><header><AcornHeading size="sm"><h2 data-acorn-confirmation-dialog-title>{{kbDepartureKind==='sign-out'?'Sign out':canChangeTenant?'Change tenant':'Change workspace'}}</h2></AcornHeading></header><div data-acorn-confirmation-dialog-body><AcornBox><AcornText><p data-acorn-confirmation-dialog-message>Knowledge base drafts and local tracking will be cleared. A change already sent may still finish in its original workspace. Leaving will not repeat it.</p></AcornText></AcornBox></div><footer class="kb-recovery-departure-actions"><AcornButton variant="secondary"><button type="button" data-acorn-confirmation-dialog-cancel>Stay in workspace</button></AcornButton><AcornButton variant="destructive"><button type="button" data-acorn-confirmation-dialog-confirm>{{kbDepartureKind==='sign-out'?'Sign out':canChangeTenant?'Change tenant':'Change workspace'}}</button></AcornButton></footer></section></AcornConfirmationDialog></Teleport>
</template>
<style scoped>.kb-workspace-activity{max-block-size:35dvh;min-inline-size:0;overflow:auto}</style>

<style scoped>.kb-recovery-departure-actions { display:flex; flex-wrap:wrap; gap:var(--acorn-space-sm); }</style>

<style scoped>
.agents-brand-mark-dark,
:global(.acorn-neutral-theme[data-theme="dark"] .agents-brand-mark-light) { display: none; }

:global(.acorn-neutral-theme[data-theme="dark"] .agents-brand-mark-dark) { display: block; }
</style>
