interface RoutedSettingsSection {
  label: string;
  file: string;
  reviewScope: string;
}

export interface RoutedRegion {
  name: string;
  kind: string;
  files: readonly string[];
  reviewPath?: string;
  parent?: string;
  facts?: Readonly<Record<string, string>>;
  modes?: Readonly<Record<string, { name: string; facts: Readonly<Record<string, string>> }>>;
}

interface RoutedSharedDefinition {
  id: string;
  name: string;
  kind: string;
  files: readonly string[];
  consumers: readonly string[];
}

export interface RoutedTab {
  label: string;
  type: string;
  reviewPath?: string;
  reviewScope?: string;
  settings?: Readonly<Record<string, RoutedSettingsSection>>;
  regions?: Readonly<Record<string, RoutedRegion>>;
}

export interface RoutedView {
  path: string;
  aliases?: readonly string[];
  file: string;
  type: string;
  placement: 'root' | 'workspace';
  tabs?: Readonly<Record<string, RoutedTab>>;
  settings?: Readonly<Record<string, RoutedSettingsSection>>;
  reason?: string;
  variant?: 'tool-authoring' | 'evaluation-run' | 'evaluation-question-set';
  reviewPath?: string;
  regions?: Readonly<Record<string, RoutedRegion>>;
  shared?: readonly RoutedSharedDefinition[];
}

function createRegion(name: string, kind: 'form' | 'drawer' | 'dialog', files: readonly string[], saves = 'itself'): RoutedRegion {
  const surface = kind === 'drawer' ? 'src/components/CreateDrawer.vue'
    : kind === 'dialog' ? 'src/components/CreateDialog.vue' : null;
  return { name, kind, files: surface ? [...files, surface] : files, facts: { task: 'create', saves } };
}

const responsiveTableModes = {
  'full-columns': { name: 'Read the full set of columns', facts: { columns: 'all', width: 'table-container' } },
  'priority-columns': { name: 'Read the priority columns in a narrow table', facts: { columns: 'priority', width: 'table-container', remainingOverflow: 'table-scroll' } },
};

const revealableModelTableModes = {
  ...responsiveTableModes,
  'revealed-columns': { name: 'Show all columns in a narrow table', facts: { columns: 'all', width: 'table-container', remainingOverflow: 'table-scroll' } },
};

function responsiveTableRegion(name: string, files: readonly string[]): RoutedRegion {
  return { name, kind: 'table', files, facts: { task: 'read-table' }, modes: responsiveTableModes };
}

const tenantIconManagerFiles = ['src/components/agents/TenantIconManager.vue', 'src/lib/tenant-icons.ts'];

function agentIconRegions(parent: 'agent-create-dialog' | 'agent-config-editor'): Record<string, RoutedRegion> {
  const key = parent === 'agent-create-dialog' ? 'new-agent-icon' : 'agent-icon';
  return {
    [key + '-library']: {
      name: 'Manage tenant icons', kind: 'drawer', parent,
      files: [...tenantIconManagerFiles, 'src/components/CollectionDetailDrawer.vue', 'src/components/DrawerCompanionPanel.vue',
        'src/components/DrawerPaneLayout.vue'],
      facts: { task: 'manage-tenant-icons', access: 'tenant-icon-manager', entry: 'icon-picker-footer',
        dismissal: 'header-icon', returnFocus: 'icon-picker', narrowLayout: 'companion-only' },
      modes: {
        browse: { name: 'Browse the library', facts: { saves: 'none', primaryAction: 'header-upload' } },
        details: { name: 'Preview an icon and open the editor', facts: { saves: 'none', agentSelection: 'unchanged',
          actions: 'header-menu', primaryAction: 'edit-icon', opens: 'panel-editor' } },
        rename: { name: 'Edit an icon name in the panel', facts: { form: 'tenant-icon-form', task: 'rename', saves: 'itself',
          entry: 'panel-footer-or-actions-menu', submit: 'panel-footer', agentSelection: 'unchanged' } },
        upload: { name: 'Upload an icon to the library', facts: { form: 'tenant-icon-form', saves: 'itself',
          submit: 'panel-footer', accepts: 'svg-or-png', agentSelection: 'unchanged' } },
        full: { name: 'Manage icons at the library limit', facts: { upload: 'unavailable' } },
      },
    },
    [key + '-collection']: {
      name: 'Custom tenant icons', kind: 'collection', parent: key + '-library',
      files: ['src/components/agents/TenantIconCollection.vue', 'src/components/tables/TableRecordIdentity.vue'],
      facts: { task: 'browse-tenant-icons', table: 'custom-icons', search: 'local', rowAction: 'open-companion', saves: 'none' },
      modes: {
        list: { name: 'Browse tenant artwork', facts: { scope: 'tenant-only' } },
        empty: { name: 'Upload the first icon', facts: { result: 'empty' } },
        search: { name: 'Find icons by name', facts: { result: 'filtered' } },
        unmatched: { name: 'Clear an unmatched search', facts: { result: 'no-results' } },
      },
    },
    [key + '-actions']: {
      name: 'Tenant icon confirmations', kind: 'dialog', parent: key + '-library',
      files: [...tenantIconManagerFiles, 'src/components/DiscardChangesDialog.vue'],
      facts: { target: 'tenant-icon', scope: 'tenant' },
      modes: {
        delete: { name: 'Delete an unused icon', facts: { task: 'confirm-delete', saves: 'itself' } },
        discard: { name: 'Discard an upload or name change', facts: { task: 'confirm-discard', saves: 'none' } },
      },
    },
  };
}

export const routedViews = {
    signIn: {
      path: '/',
      file: 'src/components/SignInView.vue',
      type: 'other',
      placement: 'root',
      reason: 'Launches external authentication from a single action.',
      regions: {
        'sign-in-panel': {
          name: 'Workspace sign-in panel',
          kind: 'auth-panel',
          files: ['src/components/SignInView.vue'],
          facts: { task: 'sign-in', authentication: 'hosted-redirect', dismissal: 'none' },
          modes: {
            ready: { name: 'Start work-account sign-in', facts: { action: 'sign-in' } },
            redirecting: { name: 'Open hosted sign-in', facts: { action: 'busy' } },
            retry: { name: 'Retry sign-in setup', facts: { action: 'retry-configuration' } },
            loading: { name: 'Check sign-in configuration', facts: { action: 'busy' } },
            unavailable: { name: 'Show administrator guidance', facts: { action: 'none' } },
          },
        },
      },
    },
    authCallback: {
      path: '/auth/callback',
      file: 'src/components/CallbackView.vue',
      type: 'other',
      placement: 'root',
      reason: 'Uses the configured Auth0 callback URL and shows a transient handoff.',
    },
    mcpCallback: {
      path: '/mcp/oauth/callback',
      file: 'src/components/tools/McpOauthCallback.vue',
      type: 'other',
      placement: 'root',
      reason: 'Completes an external OAuth handoff before returning to the MCP catalog.',
    },
    experiments: {
      path: '/lab/experiments',
      file: 'src/components/lab/AgentLabWorkspace.vue',
      type: 'collection',
      placement: 'workspace',
      regions: {
        'experiment-table': {
          name: 'Experiments table', kind: 'table', files: ['src/components/lab/AgentLabWorkspace.vue'],
          facts: { task: 'browse', rowActivation: 'open-experiment' },
          modes: {
            ...responsiveTableModes,
            'one-link': { name: 'Open an experiment', facts: { rowFocus: 'full-row-highlight' } },
            'candidate-disclosure': { name: 'Open an experiment or inspect more candidates', facts: { rowFocus: 'individual-control' } },
          },
        },
        'experiment-create': {
          ...createRegion('Experiment setup', 'form', ['src/components/lab/ExperimentSetupWorkspace.vue',
    'src/components/lab/ExperimentAgentField.vue', 'src/components/CreateWorkspace.vue', 'src/components/CreateChoiceLabel.vue', 'src/components/CreateFormSections.vue']),
          modes: {
            'compare-agents': {
              name: 'Compare agents',
              facts: {
                choice: 'agents',
              },
            },
            'compare-configurations': {
              name: 'Compare configurations',
              facts: {
                choice: 'configurations',
              },
            },
            'test-consistency': {
              name: 'Test consistency',
              facts: {
                choice: 'consistency',
              },
            },
            'source-turn-assisted': {
              name: 'Request suggestions from a saved answer',
              facts: {
                source: 'existing-turn',
                choice: 'assisted',
                initialSelection: 'when-suggestions-available',
                requires: 'improvement-goal',
                baselineAnswer: 'excerpt-with-disclosure',
                conversationPreview: 'companion',
              },
            },
            'source-turn-manual': {
              name: 'Configure an experiment from a saved answer',
              facts: {
                source: 'existing-turn',
                choice: 'manual',
                initialSelection: 'when-suggestions-unavailable',
                baselineAnswer: 'excerpt-with-disclosure',
                conversationPreview: 'companion',
              },
            },
          },
        },
        'experiment-setup-baseline': {
          name: 'Agent configuration', kind: 'form', parent: 'experiment-create',
          files: ['src/components/lab/ExperimentSetupRuns.vue', 'src/components/lab/ExperimentAgentField.vue'],
          facts: { task: 'choose-baseline', saves: 'parent-form', control: 'agent-picker', opens: 'run-settings-dialog',
            settingsPlacement: 'beside-agent-picker-when-space-allows' },
          modes: {
            comparison: { name: 'Configure the baseline for a comparison', facts: { changes: 'baseline-settings' } },
            consistency: { name: 'Configure settings shared by every run', facts: { changes: 'shared-run-settings' } },
          },
        },
        'experiment-setup-runs': {
          name: 'Experiment comparisons', kind: 'collection', parent: 'experiment-create',
          files: ['src/components/lab/ExperimentSetupRuns.vue', 'src/components/lab/ExperimentRunItems.vue', 'src/components/lab/ExperimentRunSettings.vue', 'src/components/ModelReasoningPicker.vue'],
          facts: { task: 'manage-comparison-runs', saves: 'parent-form', modelReasoning: 'one-picker', layout: 'item-management', addPlacement: 'after-rows' },
          modes: {
            agents: { name: 'Add or edit comparison agents', facts: { changes: 'agent-model-and-reasoning' } },
            configurations: { name: 'Add or edit configurations', facts: { changes: 'model-and-reasoning-for-same-agent' } },
          },
        },
        'experiment-setup-run-settings': {
          name: 'Draft run settings', kind: 'dialog', parent: 'experiment-create',
          files: ['src/components/lab/ExperimentRunSettingsDialog.vue', 'src/components/lab/ExperimentRunSettings.vue', 'src/components/ModelReasoningPicker.vue'],
          facts: { task: 'edit-run-settings', saves: 'parent-form', dismissal: 'header-icon', fields: 'model-reasoning-and-sampling', modelReasoning: 'one-picker' },
          modes: {
            individual: { name: 'Edit one draft run', facts: { changes: 'one-run' } },
            consistency: { name: 'Edit settings for identical runs', facts: { changes: 'all-runs' } },
          },
        },
      },
    },
    experiment: {
      path: '/lab/experiments/:recordId',
      file: 'src/components/lab/ExperimentDetailWorkspace.vue',
      type: 'comparison',
      placement: 'root',
      regions: {
        'experiment-managed-runs': {
          name: 'Manage runs', kind: 'collection', parent: 'experiment-compare-settings',
          files: ['src/components/lab/ExperimentDetailWorkspace.vue', 'src/components/lab/ExperimentRunItems.vue',
            'src/components/lab/ExperimentAgentField.vue'],
          facts: { task: 'manage-comparison-runs' },
          modes: {
            edit: { name: 'Add, replace or remove a comparison run', facts: { saves: 'experiment', operation: 'inline-agent-selection' } },
            locked: { name: 'Configure existing runs after a prompt', facts: { operation: 'settings-only' } },
            'read-only': { name: 'Inspect existing runs', facts: { saves: 'none' } },
          },
        },
        'experiment-run-editor': {
          name: 'Run settings', kind: 'dialog', parent: 'experiment-managed-runs',
          files: ['src/components/lab/ExperimentRunSettingsDialog.vue', 'src/components/lab/ExperimentRunSettings.vue', 'src/components/ModelReasoningPicker.vue'],
          facts: { task: 'edit-run-settings', dismissal: 'header-icon', fields: 'model-reasoning-and-sampling', modelReasoning: 'one-picker' },
          modes: {
            configure: { name: 'Configure run settings', facts: { saves: 'experiment', operation: 'settings-edit' } },
            'follow-up': { name: 'Configure the first follow-up variant', facts: { saves: 'experiment', source: 'creation-wizard' } },
            'read-only': { name: 'Inspect run settings', facts: { saves: 'none' } },
          },
        },
        'experiment-validation-dialog': {
    name: 'Validate experiment configuration', kind: 'dialog', files: ['src/components/lab/ExperimentEvaluationControls.vue'],
    facts: { task: 'validate-configuration', saves: 'none', dismissal: 'cancel-or-close' },
},
        'experiment-run-details': {
          name: 'Run conversation',
          kind: 'drawer',
          parent: 'experiment-run-timeline',
          files: ['src/components/lab/ExperimentRunDrawer.vue', 'src/components/lab/ExperimentRunScope.vue', 'src/components/chat/ChatSurface.vue',
            'src/lib/experiment-chat.ts', 'src/lib/live-chat-workspace-view.ts'],
          facts: {
            task: 'inspect',
            saves: 'none',
            opens: 'artifact-drawer',
            launcher: 'response-card-icon',
            renderer: 'shared-chat-surface',
            provenance: 'scope-field-when-recorded',
          },
          modes: {
            live: { name: 'Inspect an active run', facts: { progress: 'shared-chat-turn-state' } },
            saved: { name: 'Inspect a saved run', facts: { transcript: 'chronological' } },
          },
        },
        'experiment-shared-prompt': {
          name: 'Shared prompt',
          kind: 'form',
          files: ['src/components/lab/ExperimentDetailWorkspace.vue'],
          facts: {
            task: 'send',
            saves: 'experiment',
            component: 'composer',
            progress: 'send-control-loading-state',
          },
          modes: {
            'active-run': {
              name: 'Send to selected runs',
              facts: {
                access: 'editable',
                clearsDraft: 'on-confirmation',
              },
            },
            'saved-run': {
              name: 'View saved comparison',
              facts: {
                access: 'read-only',
                composer: 'hidden',
                saves: 'none',
              },
            },
          },
        },
        'experiment-compare-settings': {
          name: 'Compare settings',
          kind: 'drawer',
          files: ['src/components/lab/ExperimentSettingsDrawer.vue'],
          facts: {
            task: 'compare',
            saves: 'none',
            launcher: 'surface-header-configuration',
            opens: 'resource-drawer',
          },
          modes: {
            compare: {
              name: 'Compare run settings',
              facts: {
                displays: 'settings-matrix',
              },
            },
            manage: {
              name: 'Manage runs',
              facts: {
                placement: 'disclosure',
                opens: 'run-settings-dialog',
                actions: 'configure-replace-add-remove',
              },
            },
          },
        },
        'experiment-settings-tabs': {
          name: 'Settings comparison',
          kind: 'tab',
          parent: 'experiment-compare-settings',
          files: ['src/components/lab/ExperimentSettingsDrawer.vue'],
          modes: {
            overview: {
              name: 'Run settings overview',
              facts: {
                opens: 'filtered-resource-tab',
              },
            },
            resources: {
              name: 'Resources',
              facts: {
                opens: 'resource-drawer',
              },
            },
            instructions: {
              name: 'Instructions',
              facts: {
                views: 'section-and-full-text',
              },
            },
          },
        },
        'experiment-resource-tabs': {
          name: 'Resource categories',
          kind: 'tab',
          parent: 'experiment-settings-tabs',
          files: ['src/components/lab/ExperimentSettingsDrawer.vue'],
          modes: {
            tools: {
              name: 'Tools',
              facts: {
                opens: 'resource-drawer',
              },
            },
            knowledge: {
              name: 'Knowledge bases',
              facts: {
                opens: 'resource-drawer',
              },
            },
            skills: {
              name: 'Skills',
              facts: {
                opens: 'skill-details',
              },
            },
            artifacts: {
              name: 'Artifacts',
              facts: {
                opens: 'resource-drawer',
              },
            },
            guardrails: {
              name: 'Guardrails',
              facts: {
                opens: 'resource-drawer',
              },
            },
          },
        },
        'experiment-settings-comparison': {
          name: 'Settings tables',
          kind: 'table',
          parent: 'experiment-settings-tabs',
          files: ['src/components/lab/ExperimentSettingsDrawer.vue'],
          facts: {
            presentation: 'bordered-grid',
            columnHeaders: 'agent-name-with-run-number-when-repeated',
          },
          modes: {
            ...responsiveTableModes,
            overview: {
              name: 'Run settings overview',
              facts: {
                opens: 'filtered-resource-tab',
                actions: 'inline-text',
              },
            },
            advanced: {
              name: 'Advanced run settings',
              facts: {
                placement: 'disclosure',
              },
            },
            assignments: {
              name: 'Resource assignments',
              facts: {
                search: 'text',
                filters: 'run-and-differences',
                opens: 'drawer',
                actions: 'inline-text',
                verticalScroll: 'sticky-column-headers',
              },
            },
            instructions: {
              name: 'Run instructions',
              facts: {
                filters: 'section',
                verticalScroll: 'sticky-column-headers',
              },
            },
          },
        },
        'experiment-resource-details': {
          name: 'Compared resource details',
          kind: 'drawer',
          parent: 'experiment-compare-settings',
          files: ['src/components/lab/ExperimentSettingsDrawer.vue', 'src/components/skills/SkillDetailsPanel.vue'],
          facts: {
            task: 'inspect',
            saves: 'none',
            placement: 'stacked',
          },
          modes: {
            skill: {
              name: 'Saved skill details',
              facts: {
                content: 'playbook-and-files',
                owner: 'shared-skill-details',
              },
            },
            assignment: {
              name: 'Assignment details',
              facts: {
                content: 'catalog-metadata-and-assigned-runs',
              },
            },
          },
        },
        'experiment-run-timeline': {
          name: 'Experiment run timeline',
          kind: 'collection',
          files: ['src/components/lab/ExperimentDetailWorkspace.vue', 'src/components/lab/ExperimentRunComparisonGrid.vue', 'src/components/lab/ExperimentRunResponse.vue',
            'src/components/lab/ExperimentRunScope.vue', 'src/components/lab/lab.css', 'src/components/chat/ChatSurface.vue',
            'src/components/chat/NativeChatItem.vue', 'src/lib/experiment-chat.ts', 'src/lib/live-chat-workspace-view.ts'],
          facts: {
            task: 'compare-responses',
            opens: 'run-drawer',
            prompt: 'shared',
            canvas: 'chat',
            responseRenderer: 'shared-chat-surface',
            order: 'aligned-response-activity-artifacts-scope-and-actions',
            actions: 'aligned-card-footer',
            provenance: 'visible-when-recorded-scopes-differ',
          },
          modes: {
            live: {
              name: 'Streaming run',
              facts: {
                displays: 'live-activity-and-response-progress',
              },
            },
            saved: {
              name: 'Saved run',
              facts: {
                displays: 'saved-activity',
                access: 'read-only',
              },
            },
            'mixed-scope': { name: 'Compare runs with different scopes', facts: { displays: 'recorded-scopes-and-missing-values' } },
            empty: { name: 'Compare a missing or unstarted response', facts: { displays: 'empty-result-state' } },
          },
        },
        'experiment-run-artifact': {
          name: 'Run artifact',
          kind: 'drawer',
          parent: 'experiment-run-timeline',
          files: ['src/components/lab/ExperimentArtifactDrawer.vue', 'src/components/chat/ChatArtifactPreview.vue', 'src/lib/sdk-chat-artifact-reads.ts'],
          facts: {
            task: 'inspect',
            saves: 'none',
            assets: 'authorized-read',
          },
          modes: {
            comparison: {
              name: 'Preview from a run card',
              facts: {
                placement: 'comparison',
              },
            },
            transcript: {
              name: 'Preview from the run drawer',
              facts: {
                placement: 'stacked',
              },
            },
          },
        },
        'experiment-follow-up-create': {
          ...createRegion('Follow-up from an experiment answer', 'form', ['src/components/lab/ExperimentSetupWorkspace.vue', 'src/components/CreateWorkspace.vue']),
          facts: {
            task: 'create',
            saves: 'itself',
            source: 'existing-run-answer',
            baselineAnswer: 'excerpt-with-disclosure',
            conversationPreview: 'companion',
          },
          modes: {
            assisted: {
              name: 'Ask Lab for settings',
              facts: {
                initialSelection: 'when-suggestions-available',
                requires: 'improvement-goal',
                opens: 'suggestion-review',
              },
            },
            manual: {
              name: 'Choose run settings',
              facts: {
                initialSelection: 'when-suggestions-unavailable',
                opens: 'variant-settings',
              },
            },
          },
        },
        'experiment-suggestion-request': {
          name: 'Request configuration suggestions',
          kind: 'form',
          files: ['src/components/lab/ExperimentDetailWorkspace.vue'],
          facts: {
            task: 'request-suggestions',
            source: 'existing-turn',
            requires: 'improvement-goal',
            saves: 'experiment',
          },
          modes: {
            request: {
              name: 'Request suggestions for a saved answer',
              facts: {
                saves: 'experiment',
              },
            },
            recovery: {
              name: 'Retry a suggestion request',
              facts: {
                retains: 'improvement-feedback',
                editable: 'goal-and-context',
              },
            },
          },
        },
        'experiment-promote-agent': createRegion('Create agent from this run', 'dialog', ['src/components/lab/ExperimentResponseActions.vue']),
        'experiment-execution-trace': {
          name: 'Execution trace',
          kind: 'dialog',
          files: ['src/components/lab/ExperimentTraceDialog.vue', 'src/components/lab/ExperimentRunScope.vue'],
          facts: {
            task: 'inspect-saved-response',
            access: 'read-only',
            dismissal: 'returns-focus',
            provenance: 'scope-field-with-unavailable-badge',
          },
          modes: {
            steps: {
              name: 'Inspect execution steps',
              facts: {
                selects: 'execution-step',
              },
            },
            recovery: {
              name: 'Retry trace',
              facts: {
                task: 'retry-read',
              },
            },
          },
        },
      },
    },
    analytics: {
      path: '/lab/analytics',
      file: 'src/components/lab/TopicAnalyticsPage.vue',
      type: 'tabbed',
      placement: 'workspace',
      regions: {
        'analytics-tabs': {
          name: 'Analytics tabs', kind: 'tab', files: ['src/components/lab/TopicAnalyticsPage.vue'],
          facts: { rangeScope: 'all-report-tabs', defaultTab: 'topics' },
          modes: {
            topics: { name: 'Topics', facts: { task: 'analyze-classified-conversations' } },
            feedback: { name: 'Feedback', facts: { task: 'analyze-response-ratings' } },
          },
        },
        'analytics-range': {
          name: 'Analytics date range', kind: 'form', files: ['src/components/lab/TopicAnalyticsPage.vue'],
          facts: { rangeScope: 'all-report-tabs', task: 'filter-report-period' },
        },
      },
      tabs: {
        topics: {
          label: 'Topics', type: 'report', reviewPath: '/lab/analytics',
          regions: {
            'topic-report': {
              name: 'Topic report', kind: 'report', parent: 'analytics-tabs', files: ['src/components/lab/TopicAnalyticsPage.vue'],
              facts: { emptyIconConcept: 'analytics' },
            },
            'topic-weekly-trends': {
              name: 'Weekly trends for the top 5 topics',
              kind: 'chart-report',
              parent: 'topic-report',
              files: ['src/components/lab/TopicAnalyticsPage.vue'],
              facts: {
                chartType: 'line',
                bucket: 'week',
                series: 'top-five-topics',
                pointerInspection: 'nearest-date-by-x',
              },
              modes: {
                count: { name: 'Weekly conversation counts', facts: { measure: 'count' } },
                share: { name: 'Weekly share of classified conversations', facts: { measure: 'share' } },
              },
            },
            'topic-week-filter': {
              name: 'Conversation creation week', kind: 'form', parent: 'topic-drilldown-tables',
              files: ['src/components/lab/TopicAnalyticsPage.vue'],
              facts: { task: 'filter-drilldown-by-week', scope: 'weekly-topic-table' },
            },
            'topic-drilldown-tables': {
              name: 'Topic drilldown tables', kind: 'table', files: ['src/components/lab/TopicAnalyticsPage.vue'],
              parent: 'topic-report',
              facts: { task: 'drill-down', opens: 'filtered-explorer', rowFocus: 'full-row-highlight' },
              modes: {
                ...responsiveTableModes,
                totals: { name: 'Open conversations for a topic', facts: { filter: 'topic-and-period' } },
                weekly: { name: 'Open conversations for a topic and week', facts: { filter: 'topic-and-week' } },
              },
            },
          },
        },
        feedback: {
          label: 'Feedback', type: 'report', reviewPath: '/lab/analytics?tab=feedback',
          regions: {
            'analytics-feedback-report': {
              name: 'Feedback report', kind: 'report', parent: 'analytics-tabs',
              files: ['src/components/lab/TopicAnalyticsPage.vue'],
              facts: { period: 'shared-analytics-range', emptyStateScope: 'report-when-no-ratings' },
              modes: {
                rated: { name: 'Show the feedback cards', facts: { state: 'ready' } },
                empty: { name: 'Show one result for zero ratings', facts: { state: 'empty', presentation: 'empty-state-panel', iconConcept: 'feedback' } },
                unavailable: { name: 'Show one result when rating totals are unavailable', facts: { state: 'unavailable', presentation: 'card-view-result' } },
                loading: { name: 'Load feedback for the selected period', facts: { state: 'loading' } },
                refreshing: { name: 'Identify the period of retained results', facts: { state: 'refreshing' } },
                error: { name: 'Retry a failed feedback load', facts: { state: 'error' } },
              },
            },
            'analytics-feedback-quality': {
              name: 'Feedback quality', kind: 'metric-group', parent: 'analytics-feedback-report',
              files: ['src/components/lab/FeedbackQualityReport.vue', 'src/lib/topic-analytics.ts'],
              facts: { period: 'shared-analytics-range', access: 'tenant-admin', metrics: 'positive-rate-coverage-thumbs-up-down', resultStates: 'card-owned' },
              modes: {
                rated: { name: 'Read feedback quality metrics', facts: { presentation: 'metric-tiles' } },
                unavailable: { name: 'See when quality data is unavailable', facts: { presentation: 'card-view-result', state: 'unavailable', peer: 'rated' } },
              },
            },
            'analytics-feedback-by-topic': {
              name: 'Feedback by topic', kind: 'chart-report', parent: 'analytics-feedback-report', files: ['src/components/lab/TopicAnalyticsPage.vue'],
              facts: { chartType: 'horizontal-bar', series: 'thumbs-up-down', resultStates: 'card-owned' },
              modes: {
                count: { name: 'Rating counts', facts: { measure: 'count' } },
                share: { name: 'Share of rated responses', facts: { measure: 'share' } },
                empty: { name: 'See when there are no ratings to break down', facts: { state: 'empty', presentation: 'card-empty-state', iconConcept: 'feedback', peer: 'rated' } },
              },
            },
            'analytics-feedback-table': {
              name: 'Feedback drilldown table', kind: 'table', parent: 'analytics-feedback-by-topic', files: ['src/components/lab/TopicAnalyticsPage.vue'],
              facts: { task: 'drill-down', opens: 'filtered-explorer', rowFocus: 'full-row-for-single-link' },
              modes: responsiveTableModes,
            },
          },
        },
      },
      shared: [{
        id: 'analytics-empty-result', name: 'Analytics empty results', kind: 'report-state',
        files: ['src/components/lab/AnalyticsEmptyResult.vue'],
        consumers: ['topic-report', 'analytics-feedback-report', 'analytics-feedback-quality'],
      }, {
        id: 'report-empty-state', name: 'Report empty-state icon', kind: 'report-state',
        files: ['src/components/reports/ReportEmptyState.vue'],
        consumers: [
          'topic-report', 'analytics-feedback-report', 'analytics-feedback-by-topic',
          'cost-daily-spend-chart', 'cost-breakdown-model-chart', 'cost-breakdown-agent-chart',
          'cost-caching-tab', 'cost-caching-chart-views', 'cost-caching-models',
          'cost-user-usage', 'cost-account-rollup-table', 'cost-child-scope-detail', 'usage-child-scope-detail',
          'usage-overview-requests', 'usage-latency-trend', 'usage-entities-model-chart',
          'usage-entities-sub-agent-chart', 'usage-entities-tool-chart', 'usage-entities-models',
          'usage-entities-sub-agents', 'usage-entities-tools', 'usage-people-agents-report',
          'usage-diagnostics-volume-metrics', 'usage-diagnostics-token-metrics',
        ],
      }],
    },
    evaluations: {
      path: '/lab/evals',
      file: 'src/components/lab/evaluations/EvaluationsWorkspace.vue',
      type: 'tabbed',
      placement: 'root',
      regions: {
        'evaluation-create': {
          ...createRegion('Evaluation setup', 'form', ['src/components/lab/evaluations/EvaluationsWorkspace.vue',
            'src/components/lab/evaluations/EvaluationSetup.vue', 'src/components/lab/evaluations/EvaluationResults.vue',
            'src/components/lab/evaluations/EvaluationRunActions.vue', 'src/components/CreateWizardPage.vue',
            'src/components/settings/SettingsSection.vue']),
          facts: {
            task: 'create', saves: 'itself', presentation: 'full-page', layout: 'wizard',
            cardLayout: 'stacked', formLayout: 'horizontal', fieldAlignment: 'shared-settings',
            columnWidth: 'chat-configuration', commit: 'launch-run',
            companion: 'responsive-monthly-headroom',
          },
          modes: {
            'new-run': {
              name: 'New evaluation with no agent or model selected',
              facts: {
                source: 'new',
                returnsTo: 'runs',
              },
            },
            'selected-question-sets': {
              name: 'Evaluate selected question sets with no agent or model selected',
              facts: {
                source: 'selected-question-sets',
                returnsTo: 'question-sets',
              },
            },
            'repeat-run': {
              name: 'Repeat evaluation',
              facts: {
                source: 'existing-run',
                returnsTo: 'run-results',
              },
            },
            'holdout-run': { name: 'Run held-out questions', facts: { source: 'linked-test-split', launch: 'optional' } },
            'repeat-candidate': {
              name: 'Repeat an evaluation configuration',
              facts: {
                source: 'existing-candidate',
                returnsTo: 'run-results',
              },
            },
          },
        },
        'evaluation-run-name': {
          name: 'Evaluation name', kind: 'field', parent: 'evaluation-create',
          files: ['src/components/lab/evaluations/EvaluationSetup.vue'],
          facts: { task: 'name-run', fieldLayout: 'vertical', saves: 'parent-draft', required: 'no' },
          modes: {
            new: { name: 'Name a new run', facts: { initialValue: 'blank' } },
            repeat: { name: 'Name a repeat run', facts: { initialValue: 'saved-name-if-present' } },
          },
        },
        'evaluation-candidates': {
          name: 'Evaluation candidates',
          kind: 'collection',
          parent: 'evaluation-create',
          files: ['src/components/lab/evaluations/EvaluationSetup.vue', 'src/components/ModelReasoningPicker.vue'],
          facts: {
            task: 'configure-candidates', saves: 'parent-draft', layout: 'item-management', addPlacement: 'after-list', addLabel: 'visible',
            agentScope: 'shared-across-candidates', candidateSettings: 'model-and-reasoning',
            groupLabel: 'field-legend', rowInset: 'sm',
          },
          modes: {
            display: {
              name: 'Review one or more candidate summaries',
              facts: { summaries: 'model-and-reasoning', rowLabel: 'model-and-reasoning', rowLabelWeight: 'body-text', rowActions: 'icon-only' },
            },
            editing: { name: 'Add or edit one candidate in place', facts: { editing: 'one-row', fields: 'horizontal', input: 'model-picker-with-reasoning', fieldPresentation: 'standard-acorn-form-field' } },
            'reasoning-required': { name: 'Choose reasoning before running a candidate', facts: { apply: 'requires-model-and-reasoning', launch: 'requires-explicit-reasoning', feedback: 'picker-display' } },
            empty: { name: 'Add a candidate before running', facts: { launch: 'requires-candidate' } },
          },
        },
        'evaluation-question-set-picker': {
          name: 'Evaluation question sets',
          kind: 'form',
          parent: 'evaluation-create',
          files: ['src/components/lab/evaluations/EvaluationSetup.vue', 'src/components/lab/evaluations/EvaluationQuestionSetPicker.vue'],
          facts: { task: 'configure-question-sets', trials: 'one-to-five-with-cost-limit-for-repeats', estimate: 'model-rates-and-token-assumptions', saves: 'parent-draft' },
          modes: {
            current: { name: 'Search and select existing question sets', facts: { control: 'multi-combobox', search: 'catalog', allowsCreate: 'new-agent-evaluation', fieldLayout: 'horizontal', selectionLayout: 'truncate', emptySelection: 'field-help' } },
            frozen: { name: 'Use questions recorded in a previous run', facts: { source: 'saved-run', selection: 'all-or-subset', configuration: 'saved-or-current' } },
          },
        },
        'evaluation-judge-settings': {
          name: 'Evaluation judge settings',
          kind: 'form',
          parent: 'evaluation-create',
          files: ['src/components/lab/evaluations/EvaluationSetup.vue', 'src/components/ModelReasoningPicker.vue'],
          facts: { task: 'configure-scoring', saves: 'parent-draft', layout: 'horizontal-form-field', input: 'model-picker-with-reasoning', fieldPresentation: 'standard-acorn-form-field', fieldWidth: 'standard' },
          modes: {
            configured: { name: 'Use the workspace’s configured judge', facts: { source: 'workspace-default', selection: 'visible-default' } },
            override: { name: 'Choose a judge model and reasoning', facts: { source: 'explicit-model-and-reasoning' } },
            'reasoning-required': { name: 'Choose reasoning for a custom judge before running', facts: { launch: 'requires-explicit-reasoning', feedback: 'picker-display' } },
          },
        },
        'evaluation-run-limits': {
          name: 'Evaluation run limits',
          kind: 'form',
          parent: 'evaluation-create',
          files: ['src/components/lab/evaluations/EvaluationSetup.vue'],
          facts: { task: 'configure-budget', saves: 'parent-draft', optionalAmount: 'enables-limit', dependentControl: 'inline-field', monthlyBudget: 'checked-in-preflight' },
          modes: {
            uncapped: { name: 'Run without a per-run cap', facts: { switchState: 'off', amount: 'hidden', requestCap: 'omitted' } },
            capped: { name: 'Set a per-run cap', facts: { switchState: 'on', amount: 'required', requestCap: 'explicit-amount', missingAmount: 'field-help' } },
          },
        },
        'evaluation-create-actions': {
          name: 'Evaluation setup actions',
          kind: 'actions',
          parent: 'evaluation-create',
          files: ['src/components/lab/evaluations/EvaluationSetup.vue'],
          facts: { task: 'launch-evaluation', limitsPending: 'button-loading-state', launchPending: 'button-loading-state',
            retry: 'same-setup-and-request-key' },
        },
        'evaluation-create-discard': {
          name: 'Discard evaluation setup',
          kind: 'dialog',
          parent: 'evaluation-create',
          files: ['src/components/lab/evaluations/EvaluationSetup.vue', 'src/components/lab/evaluations/EvaluationConfirmation.vue'],
          facts: { task: 'discard-draft', trigger: 'leave-dirty-setup' },
        },
        'question-set-create': {
          ...createRegion('Create question set', 'form', ['src/components/lab/evaluations/EvaluationsWorkspace.vue',
            'src/components/lab/evaluations/EvaluationSetEditor.vue', 'src/components/CreateWorkspace.vue']),
          facts: { task: 'create', saves: 'itself', presentation: 'full-page', source: 'catalog',
            launchingView: 'hidden', actions: 'panel-footer', returnsTo: 'saved-question-set' },
          modes: {
            split: { name: 'Set aside test questions', facts: { selection: 'random-once', default: 'off' } },
            upload: { name: 'Upload questions for review', facts: { source: 'file', review: 'after-import' } },
            manual: { name: 'Enter questions manually', facts: { default: 'yes', source: 'manual-entry', review: 'from-empty' } },
          },
        },
        'question-set-create-questions': {
          name: 'Review draft questions', kind: 'collection', parent: 'question-set-create',
          files: ['src/components/lab/evaluations/EvaluationSetEditor.vue', 'src/components/lab/evaluations/EvaluationQuestionCollection.vue'],
          facts: { task: 'review-questions', opens: 'dialog', saves: 'parent-draft' },
          modes: {
            upload: { name: 'Review imported questions', facts: { source: 'file' } },
            manual: { name: 'Add the first question and edit the draft', facts: { source: 'manual-entry', emptyAction: 'add-first-question' } },
          },
        },
        'question-set-create-question-dialog': {
          name: 'Add or edit a draft question', kind: 'dialog', parent: 'question-set-create-questions',
          files: ['src/components/lab/evaluations/EvaluationSetEditor.vue', 'src/components/CreateDialog.vue'],
          facts: { saves: 'parent-draft' },
          modes: {
            add: { name: 'Add a question', facts: { task: 'create' } },
            edit: { name: 'Edit a question', facts: { task: 'edit' } },
          },
        },
      },
      shared: [{
        id: 'settings-field-layout', name: 'Shared settings field alignment', kind: 'form-layout',
        files: ['src/components/settings/SettingsSection.vue', 'src/components/settings/settings-forms.css'],
        consumers: [
          'evaluation-create', 'evaluation-question-set-picker', 'evaluation-judge-settings', 'evaluation-run-limits',
          'agent-config-editor', 'chat-preferences-form', 'chat-identity-form', 'guardrail-detail', 'tagging-settings',
          'model-source-form', 'embedding-model-form', 'model-provider-credentials', 'about-you-form',
          'brand-assets-form', 'brand-profile-form',
        ],
      }, {
        id: 'settings-card-stack', name: 'Shared settings card group spacing', kind: 'form-layout',
        files: ['src/components/settings/settings-forms.css'],
        consumers: ['evaluation-create', 'chat-preferences-form', 'chat-identity-form'],
      }],
      tabs: {
        runs: {
          label: 'Runs',
          type: 'collection',
          reviewPath: '/lab/evals?tab=runs',
          regions: {
            'evaluation-runs-table': {
              name: 'Evaluation runs table', kind: 'table', files: ['src/components/lab/evaluations/EvaluationsWorkspace.vue'],
              parent: 'evaluation-runs-collection',
              facts: { task: 'browse', rowActivation: 'open-run', rowFocus: 'full-row-highlight',
                progress: 'completed-over-total-candidate-attempts', runLabel: 'saved-name-with-legacy-fallback' },
            },
            'evaluation-runs-collection': {
              name: 'Evaluation runs',
              kind: 'collection',
              files: ['src/components/lab/evaluations/EvaluationsWorkspace.vue'],
              facts: {
                search: 'text', searchState: 'url',
                filters: 'none',
                opens: 'page',
              },
            },
          },
        },
        sets: {
          label: 'Question sets',
          type: 'collection',
          reviewPath: '/lab/evals?tab=sets',
          regions: {
            'new-question-set-turns-table': {
              name: 'New question set turns', kind: 'table',
              files: ['src/components/lab/evaluations/EvaluationQuestionCollection.vue'],
              facts: { task: 'read-table', questionPreview: 'wrap' },
              modes: {
                'full-columns': { name: 'Read the full set of columns', facts: { columns: 'all', width: 'table-container' } },
                'priority-columns': { name: 'Read the priority columns in a narrow table', facts: { columns: 'priority', width: 'table-container', remainingOverflow: 'table-scroll' } },
              },
              parent: 'question-set-create-questions',
            },
            'question-sets-collection': {
              name: 'Saved question sets',
              kind: 'collection',
              modes: {
                agent: { name: 'Choose agent questions', facts: { selection: 'agent' } },
                judge: { name: 'Choose recorded answers', facts: { selection: 'one-review-split' } },
              },
              files: ['src/components/lab/evaluations/EvaluationsWorkspace.vue'],
              facts: {
                search: 'text', searchState: 'url',
                filters: 'none',
                opens: 'page',
              },
            },
          },
        },
      },
    },
    evaluationQuestionSet: {
      path: '/lab/evals?tab=sets&set=:setId',
      file: 'src/components/lab/evaluations/EvaluationSetEditor.vue',
      type: 'collection',
      placement: 'workspace',
      variant: 'evaluation-question-set',
      settings: {
        environment: {
          label: 'Question set environment',
          file: 'src/components/lab/evaluations/EvaluationSetEditor.vue',
          reviewScope: 'Review the shared environment and its tool configuration, and save independently of per-question edits.',
        },
      },
      regions: {
        'question-set-editor': {
          name: 'Question set editor',
          kind: 'record-editor',
          files: ['src/components/lab/evaluations/EvaluationsWorkspace.vue', 'src/components/lab/evaluations/EvaluationSetEditor.vue'],
          facts: { saves: 'itself', item: 'saved-question-set', run: 'prefilled-evaluation' },
          modes: {
            manage: { name: 'Manage an editable question set', facts: { canRename: 'yes' } },
            inspect: { name: 'Inspect a read-only question set', facts: { canRename: 'no' } },
          },
        },
        'question-set-actions-menu': {
          name: 'Question set actions',
          kind: 'menu',
          parent: 'question-set-editor',
          files: ['src/components/lab/evaluations/EvaluationSetEditor.vue'],
          facts: { placement: 'record-header', scope: 'selected-record' },
          modes: {
            manage: { name: 'Manage an editable question set', facts: { opens: 'rename-dialog' } },
            inspect: { name: 'Inspect or export a read-only question set', facts: { canRename: 'no' } },
          },
        },
        'question-set-rename-dialog': {
          name: 'Rename question set',
          kind: 'dialog',
          parent: 'question-set-actions-menu',
          files: ['src/components/lab/evaluations/EvaluationSetEditor.vue', 'src/components/CreateDialog.vue'],
          facts: {
            task: 'rename-saved-item',
            edits: 'question-set-name',
            saves: 'parent-draft',
            composition: 'dialog-body-and-native-footer',
            dismissalControl: 'header-close-icon',
            returnsFocus: 'question-set-actions-menu',
          },
          modes: {
            edit: {
              name: 'Edit the question set name',
              facts: { requires: 'nonblank-name', dismissal: 'keeps-parent-draft-name' },
            },
            apply: {
              name: 'Apply the name to the question set draft',
              facts: { action: 'apply-name', persistence: 'parent-save' },
            },
          },
        },
        'questions-collection': {
          name: 'Questions collection',
          kind: 'collection',
          parent: 'question-set-editor',
          files: ['src/components/lab/evaluations/EvaluationQuestionCollection.vue', 'src/components/lab/evaluations/EvaluationSetEditor.vue'],
          facts: {
            opens: 'drawer',
            search: 'text',
            filters: 'none',
            coverage: 'source-exclusions-warn-above-results',
          },
          modes: {
            browse: {
              name: 'Search and browse saved question turns',
              facts: {
                task: 'inspect',
              },
            },
            manage: {
              name: 'Add, follow up, or import questions',
              facts: {
                task: 'edit',
              },
            },
          },
        },
        'question-turns-table': {
          name: 'Question turns table',
          kind: 'table',
          parent: 'questions-collection',
          files: ['src/components/lab/evaluations/EvaluationQuestionCollection.vue', 'src/components/tables/TableRecordIdentity.vue'],
          facts: { opens: 'drawer', narrowColumns: 'question-and-expected-answer', questionPreview: 'wrap' },
          modes: {
            editable: { name: 'Open a question to edit', facts: { opens: 'drawer', task: 'edit' } },
            'read-only': { name: 'Open a question to read its full text', facts: { opens: 'drawer', task: 'inspect' } },
          },
        },
        'question-set-environment': {
          name: 'Question set environment settings',
          kind: 'section',
          parent: 'questions-collection',
          files: ['src/components/lab/evaluations/EvaluationSetEditor.vue', 'src/components/lab/evaluations/EvaluationEnvironmentPicker.vue', 'src/components/item-detail/ItemDetailInformation.vue'],
          facts: { information: 'mocked-and-live-tools-for-current-environment' },
          modes: {
            editable: { name: 'Choose a shared environment', facts: { saves: 'parent-draft' } },
            'read-only': { name: 'Inspect the saved environment', facts: { task: 'inspect' } },
          },
        },
        'question-set-environment-form': {
          ...createRegion('Edit the shared evaluation environment', 'form', ['src/components/lab/evaluations/EvaluationSetEditor.vue', 'src/components/lab/evaluations/EvaluationEnvironmentPicker.vue'], 'parent-draft'),
          parent: 'question-set-environment',
          facts: { saves: 'parent-draft', readRecovery: 'retry-environments' },
        },
        'question-editor': {
          name: 'Question editor',
          kind: 'drawer',
          parent: 'questions-collection',
          files: ['src/components/lab/evaluations/EvaluationQuestionDrawer.vue', 'src/components/CollectionDetailDrawer.vue'],
          modes: {
            'existing-question': {
              name: 'Existing question',
              facts: {
                saves: 'itself',
              },
            },
            'set-draft': {
              name: 'Question-set draft',
              facts: {
                saves: 'parent-draft',
              },
            },
            'read-only': { name: 'Inspect a saved question', facts: { task: 'inspect', saves: 'none' } },
          },
        },
        'question-editor-form': {
          name: 'Question fields',
          kind: 'form',
          parent: 'question-editor',
          files: ['src/components/lab/evaluations/EvaluationQuestionDrawer.vue', 'src/components/lab/evaluations/EvaluationEnvironmentPicker.vue', 'src/components/lab/evaluations/EvaluationToolBehavior.vue'],
          facts: { fields: 'question-answer-environment-tools' },
          modes: {
            'existing-question': { name: 'Save an individual question', facts: { saves: 'itself' } },
            'set-draft': { name: 'Edit a question in the set draft', facts: { saves: 'parent-draft' } },
          },
        },
        'question-remove-confirmation': {
          name: 'Confirm removing a saved question',
          kind: 'dialog',
          parent: 'question-editor',
          files: ['src/components/lab/evaluations/EvaluationQuestionDrawer.vue', 'src/components/lab/evaluations/EvaluationSetEditor.vue'],
          facts: { task: 'remove-saved-question', saves: 'parent-draft' },
        },
        'question-import': {
          ...createRegion('Import questions', 'drawer', ['src/components/lab/evaluations/EvaluationSetEditor.vue'], 'parent-draft'),
          parent: 'question-set-editor',
        },
        'question-set-info': {
    name: 'Question set information', kind: 'drawer', parent: 'question-set-editor',
    files: ['src/components/lab/evaluations/EvaluationSetEditor.vue'],
    facts: { task: 'read-set-info', layout: 'single-region' },
},
        'question-mock-response': {
    name: 'Question mock response', kind: 'panel', parent: 'question-editor',
    files: ['src/components/lab/evaluations/EvaluationQuestionDrawer.vue', 'src/components/lab/evaluations/EvaluationToolBehavior.vue'],
    facts: { placement: 'drawer-sibling', saves: 'parent-draft', openWidth: 'unchanged-lg' },
    modes: {
        add: { name: 'Supply a mock response for a tool', facts: { task: 'create-mock' } },
        edit: { name: 'Change a mock response', facts: { task: 'edit-mock' } },
        'read-only': { name: 'Inspect a saved mock response', facts: { task: 'inspect', saves: 'none' } },
    },
},
        'question-mock-response-form': {
          ...createRegion('Edit the tool mock response', 'form', ['src/components/lab/evaluations/EvaluationQuestionDrawer.vue', 'src/components/lab/evaluations/EvaluationToolBehavior.vue'], 'parent-draft'),
          parent: 'question-mock-response',
        },
        'question-mock-discard-confirmation': {
          name: 'Confirm discarding changes to a mock response',
          kind: 'dialog',
          parent: 'question-mock-response',
          files: ['src/components/lab/evaluations/EvaluationQuestionDrawer.vue', 'src/components/lab/evaluations/EvaluationToolBehavior.vue'],
          facts: { task: 'discard-unapplied-mock', returns: 'question-drawer' },
        },
      },
    },
    evaluationRun: {
      path: '/lab/evals?run=:runId',
      file: 'src/components/lab/evaluations/EvaluationsWorkspace.vue',
      type: 'tabbed',
      placement: 'workspace',
      variant: 'evaluation-run',
      shared: [{
        id: 'evaluation-candidate-identity', name: 'Candidate model and reasoning label', kind: 'record-identity',
        files: ['src/components/lab/evaluations/evaluation-format.ts'],
        consumers: ['evaluation-candidate-comparison', 'evaluation-attempt-matrix'],
      }],
      regions: {
        'evaluation-run-review': {
          name: 'Evaluation run review',
          kind: 'tabs',
          files: ['src/components/lab/evaluations/EvaluationsWorkspace.vue', 'src/components/lab/evaluations/EvaluationResults.vue'],
          facts: {
            opens: 'full-workspace',
            closesTo: 'runs',
            selection: 'url',
            tabHost: 'page-content',
            scroll: 'active-tab',
          },
          modes: {
            overview: {
              name: 'Review the run summary and model performance',
              facts: {
                view: 'overview',
              },
            },
            questions: {
              name: 'Review question checks and saved answers',
              facts: {
                view: 'questions',
              },
            },
            settings: {
              name: 'Inspect the run settings and metadata',
              facts: { view: 'settings', access: 'read-only' },
            },
          },
        },
        'evaluation-run-actions': {
          name: 'Run header actions',
          kind: 'menu',
          parent: 'evaluation-run-review',
          files: ['src/components/lab/evaluations/EvaluationResults.vue', 'src/components/lab/evaluations/EvaluationRunActions.vue'],
          modes: {
            active: {
              name: 'Cancel or repeat an active run',
              facts: {
                status: 'active',
              },
            },
            completed: {
              name: 'Repeat a run or rerun selected checks',
              facts: {
                status: 'completed',
              },
            },
          },
        },
        'evaluation-bulk-run-action': {
          name: 'Bulk evaluation action confirmation', kind: 'panel', parent: 'evaluation-run-actions',
          files: ['src/components/lab/evaluations/EvaluationRunActions.vue'],
          facts: { review: 'eligible-count-judge-and-projected-cost', commits: 'explicit-confirmation' },
          modes: {
            rerun: { name: 'Rerun failed attempts to generate new answers', facts: { action: 'generate-answers' } },
            score: { name: 'Score saved answers', facts: { action: 'score-saved-answers' } },
          },
        },
        'evaluation-blind-review': {
          name: 'Blind answer review', kind: 'form',
          files: ['src/components/lab/evaluations/EvaluationBlindReview.vue', 'src/components/lab/evaluations/EvaluationHumanReview.vue', 'src/components/lab/evaluations/EvaluationQuestion.vue'],
          facts: { trigger: 'run-actions', selection: 'unreviewed-answers', hides: 'judge-and-candidate' },
          modes: {
            review: { name: 'Grade the recorded conversation', facts: { action: 'save-verdict' } },
            done: { name: 'Return to judge calibration', facts: { destination: 'run-details' } },
          },
        },
        'evaluation-rejudge-setup': {
          name: 'Re-judge answers', kind: 'form', parent: 'evaluation-run-actions',
          files: ['src/components/lab/evaluations/EvaluationRunActions.vue', 'src/components/ModelReasoningPicker.vue'],
          facts: { task: 'rejudge', modelReasoning: 'one-picker' },
          modes: {
            saved: { name: 'Use the saved judge', facts: { uses: 'saved-judge' } },
            override: { name: 'Choose judge model and reasoning', facts: { uses: 'judge-override' } },
          },
        },
      },
      tabs: {
        overview: {
          label: 'Overview',
          type: 'report',
          reviewPath: '/lab/evals?run=:runId&runTab=overview',
          regions: {
            'evaluation-attempt-metrics': {
              name: 'Run progress and attempt outcomes',
              kind: 'report',
              files: ['src/components/lab/evaluations/EvaluationResults.vue', 'src/components/lab/evaluations/EvaluationRunProgress.vue', 'src/components/reports/MetricCard.vue', 'src/lib/evaluations/analysis.ts'],
              facts: { presentation: 'responsive-metric-grid', responsiveness: 'container-width', outcomeColor: 'shared-outcome-dot' },
              modes: {
                cards: { name: 'Compare attempt counts in cards', facts: { presentation: 'metric-card-grid' } },
                rows: { name: 'Read attempt counts in aligned rows', facts: { presentation: 'metric-list' } },
                counts: {
                  name: 'Read counts by attempt outcome',
                  facts: {
                    measures: 'pass-fail-error-pending-running-not-judged',
                  },
                },
                drillthrough: {
                  name: 'Open the tab filtered to an outcome',
                  facts: { opens: 'questions-tab', scope: 'selected-attempt-outcome' },
                },
              },
            },
            'evaluation-leaderboard-collection': {
              name: 'Candidate leaderboard filters',
              kind: 'collection',
              files: ['src/components/lab/evaluations/EvaluationLeaderboard.vue'],
              facts: { presentation: 'inside-leaderboard-card', paired: 'question-changes-open-filtered-questions', headingDescription: 'none', filterSet: 'frontier-and-accuracy-target', oneClickFilter: 'option-label-plus-check', menuFilter: 'trailing-chevron' },
              modes: {
                frontier: { name: 'Restrict results to frontier candidates', facts: { filter: 'frontier-only' } },
                target: { name: 'Restrict results to candidates meeting the current target', facts: { filter: 'meets-target' } },
                clear: { name: 'Clear leaderboard filters', facts: { restores: 'all-candidates' } },
              },
            },
            'evaluation-candidate-comparison': {
              name: 'Candidate leaderboard',
              kind: 'table',
              parent: 'evaluation-leaderboard-collection',
              files: ['src/components/lab/evaluations/EvaluationComparison.vue', 'src/components/lab/evaluations/EvaluationLeaderboard.vue', 'src/components/lab/evaluations/EvaluationSettingsDrawer.vue'],
              facts: {
                presentation: 'card',
                headerWrap: 'none',
                headerActions: 'native-table-sort-buttons',
                identity: 'wrap-on-narrow-screens',
                modelIdentity: 'inline-chip-with-reasoning-effort',
                statusPlacement: 'candidate-cell',
                singleCandidateRank: 'hidden',
                judgeErrors: 'matched-false-passes-and-failures',
                metricLayout: 'text-only',
                progress: 'scored-over-planned',
                scroll: 'table',
                sortableHeaders: 'native-table-actions',
              },
              modes: {
                ...responsiveTableModes,
                deltas: {
                  name: 'Read metric differences against the chosen baseline agent',
                  facts: { comparison: 'baseline-deltas', display: 'conditional-accuracy-column-and-metric-differences' },
                },
                questions: {
                  name: 'Open candidate details from a leaderboard row',
                  facts: {
                    task: 'inspect',
                    opens: 'page-split',
                  },
                },
                filter: {
                  name: 'Sort, show frontier only or meeting the target',
                  facts: {
                    task: 'filter',
                    sorting: 'columns',
                  },
                },
                'chart-metric-sort': {
                  name: 'Sort candidates by the selected Model performance metric',
                  facts: { sorting: 'chart-metric', direction: 'ascending' },
                },
              },
            },
            'evaluation-candidate-leaderboard-options': {
              name: 'Leaderboard options',
              kind: 'menu',
              parent: 'evaluation-candidate-comparison',
              files: ['src/components/lab/evaluations/EvaluationLeaderboard.vue'],
              facts: { placement: 'leaderboard-card-header-inline-end', trigger: 'icon-button', scope: 'all-run-candidates' },
              modes: {
                'choose-baseline': {
                  name: 'Display deltas by choosing a baseline agent',
                  facts: { control: 'radio-menu-submenu', affects: 'leaderboard-deltas' },
                },
                'change-baseline': {
                  name: 'Switch the baseline agent used for deltas',
                  facts: { selection: 'current-baseline-checked', affects: 'leaderboard-deltas' },
                },
                'clear-baseline': {
                  name: 'Clear the baseline and hide the deltas',
                  facts: { available: 'with-baseline', affects: 'leaderboard-deltas' },
                },
              },
            },
            'evaluation-candidate-panel': {
              name: 'Candidate chart quick view',
              kind: 'panel',
              parent: 'evaluation-candidate-charts',
              files: ['src/components/lab/evaluations/EvaluationComparison.vue', 'src/components/lab/evaluations/EvaluationCandidatePanel.vue', 'src/components/lab/evaluations/EvaluationCandidateMetrics.vue'],
              facts: { placement: 'chart-card-companion', scope: 'selected-point', presentation: 'shared-card-with-native-divider',
                dismissal: 'close-or-escape-returns-focus-to-chart' },
              modes: {
                inspect: {
                  name: 'Read the model configuration and candidate performance',
                  facts: {
                    task: 'inspect',
                    modelIdentity: 'chip-with-reasoning-effort',
                    performance: 'summary-information-list',
                  },
                },
                details: { name: 'Open full candidate details', facts: { opens: 'page-split' } },
                'best-at-target': {
                  name: 'See the selected candidate’s best-at-target trophy badge',
                  facts: { indicator: 'trophy-badge', scope: 'active-chart-axis-and-accuracy-target' },
                },
                frontier: {
                  name: 'Read the frontier explanation from the On frontier badge',
                  facts: { reveals: 'tooltip-on-hover-focus-or-activation', control: 'badge-button' },
                },
                failures: {
                  name: 'Open Questions filtered to the candidate’s failures and errors',
                  facts: {
                    opens: 'questions-tab',
                  },
                },
              },
            },
            'evaluation-attempt-matrix': {
              name: 'Attempt matrix',
              kind: 'collection',
              files: ['src/components/lab/evaluations/EvaluationAttemptMatrix.vue'],
              facts: {
                presentation: 'card',
                headingDescription: 'none',
                modelIdentity: 'inline-chip-with-reasoning-effort',
                identityOwner: 'evaluation-candidate-identity',
                navigation: 'grid-roving-focus',
                order: 'hardest-question-first',
              },
              modes: {
                browse: {
                  name: 'Scan outcomes by question and candidate',
                  facts: {
                    task: 'inspect',
                    markPresentation: 'inset-button-swatch',
                    legendAlignment: 'centered-label-and-swatch', legend: 'visible-outcomes',
                  },
                },
                'pass-rates': {
                  name: 'Compare pass rates by question and candidate',
                  facts: {
                    denominator: 'judged-attempts',
                    questionRates: 'aligned-footer-bars',
                    questionRateLabel: 'pass-rate-per-question',
                    candidateRates: 'row-end-percentages',
                  },
                },
                'answer-review': {
                  name: 'Open the selected attempt in the shared answer review',
                  facts: {
                    opens: 'split-companion',
                  },
                },
              },
            },
            'evaluation-matrix-answer-panel': {
              name: 'Answer review from Every attempt',
              kind: 'panel',
              parent: 'evaluation-attempt-matrix',
              files: ['src/components/lab/evaluations/EvaluationAnswer.vue', 'src/components/lab/evaluations/EvaluationWorkspaceLayout.vue',
                'src/components/lab/evaluations/EvaluationWorkspaceCompanion.vue', 'src/components/lab/evaluations/EvaluationAnswerWorkspace.vue',
                'src/components/lab/evaluations/EvaluationResults.vue'],
              facts: {
                layout: 'responsive-split',
                placement: 'root-workspace-companion',
                selection: 'attempt-id',
                splitPurpose: 'compare-while-browsing-matrix',
                actions: 'surface-header-rerun-menu',
                dismissal: 'returns-to-matrix-cell',
              },
              modes: {
                inspect: {
                  name: 'Read the selected attempt while browsing the matrix',
                  facts: {
                    task: 'inspect',
                    opening: 'keeps-selected-attempt-in-view',
                  },
                },
                failures: {
                  name: 'Open the selected failed attempt in Questions',
                  facts: {
                    opens: 'questions-tab',
                  },
                },
                compact: {
                  name: 'Read the selected attempt and return to the matrix on narrow screens',
                  facts: {
                    layout: 'companion-only',
                  },
                },
                transcript: {
                  name: 'Review candidate or judge conversation alongside the selected attempt',
                  facts: { layout: 'full-work-area-siblings' },
                },
                rerun: {
                  name: 'Rerun the attempt',
                  facts: {
                    task: 'retry',
                  },
                },
              },
            },
            'evaluation-candidate-details': {
              name: 'Candidate details',
              kind: 'panel',
              files: ['src/components/lab/evaluations/EvaluationResults.vue', 'src/components/lab/evaluations/EvaluationWorkspaceLayout.vue',
                'src/components/lab/evaluations/EvaluationWorkspaceCompanion.vue', 'src/components/lab/evaluations/EvaluationAnswerWorkspace.vue'],
              facts: { placement: 'root-workspace-companion', keeps: 'run-comparison', opensFrom: 'chart-quick-view-or-leaderboard' },
              modes: {
                split: { name: 'Keep the run comparison and candidate details side by side', facts: {
                  layout: 'responsive-split', entry: 'animate-companion-only', preserves: 'leaderboard-row-position',
                } },
                compact: { name: 'Review candidate details and return to the run comparison', facts: { layout: 'companion-only' } },
                answer: { name: 'Use candidate details as the main pane while reviewing an answer', facts: { layout: 'full-work-area-siblings', keeps: 'filtered-attempts' } },
              },
            },
            'evaluation-candidate-detail-tabs': {
              name: 'Candidate sections',
              kind: 'tabs',
              parent: 'evaluation-candidate-details',
              files: ['src/components/lab/evaluations/EvaluationResults.vue', 'src/components/lab/evaluations/EvaluationCandidateMetrics.vue',
                'src/components/lab/evaluations/EvaluationWorkspaceLayout.vue',
                'src/components/lab/evaluations/EvaluationWorkspaceCompanion.vue', 'src/components/lab/evaluations/EvaluationAnswerWorkspace.vue', 'src/components/DrawerCompanionPanel.vue'],
              facts: { placement: 'surface-header', variant: 'underline' },
              modes: {
                overview: { name: 'Review candidate configuration, performance and token usage',
                  facts: { task: 'inspect', section: 'performance-and-configuration', presentation: 'stacked-information-list', agentIdentity: 'catalog-display-name' } },
                questions: { name: 'Browse question results scoped to the selected candidate', facts: { scope: 'selected-candidate', opens: 'companion-panel' } },
              },
            },
            'evaluation-candidate-question-collection': {
              name: 'Candidate question results',
              kind: 'collection',
              parent: 'evaluation-candidate-detail-tabs',
              files: ['src/components/lab/evaluations/EvaluationQuestionResults.vue'],
              facts: { scope: 'selected-candidate', detailLayout: 'full-work-area-siblings', keeps: 'filtered-attempts', menuFilter: 'trailing-chevron' },
              modes: {
                browse: {
                  name: 'Browse attempt rows',
                  facts: {
                    task: 'inspect',
                    opens: 'companion-panel',
                  },
                },
                filter: {
                  name: 'Filter a candidate’s question results',
                  facts: {
                    task: 'filter',
                    filters: 'status-verdict',
                    verdict: 'multi-select',
                    search: 'text',
                  },
                },
              },
            },
            'evaluation-candidate-attempt-table': {
              name: 'Candidate attempts',
              kind: 'table',
              parent: 'evaluation-candidate-question-collection',
              files: ['src/components/lab/evaluations/EvaluationQuestionResults.vue'],
              facts: { selection: 'url-answer', narrowColumns: 'question-with-attempt-and-verdict', selectedRowStyle: 'acorn-pressed-background' },
              modes: {
                ...responsiveTableModes,
                browse: {
                  name: 'Scan question, attempt, status and verdict',
                  facts: {
                    task: 'inspect',
                  },
                },
                answer: {
                  name: 'Open the selected attempt',
                  facts: {
                    task: 'inspect',
                    opens: 'companion-panel',
                    selectionPersists: 'while-answer-panel-has-focus',
                    clearsSelection: 'close-answer',
                    returnFocus: 'question-button',
                  },
                },
              },
            },
            'evaluation-candidate-answer-panel': {
              name: 'Candidate answer review',
              kind: 'panel',
              parent: 'evaluation-candidate-question-collection',
              files: ['src/components/lab/evaluations/EvaluationResults.vue', 'src/components/lab/evaluations/EvaluationWorkspaceLayout.vue',
                'src/components/lab/evaluations/EvaluationWorkspaceCompanion.vue', 'src/components/lab/evaluations/EvaluationAnswerWorkspace.vue', 'src/components/lab/evaluations/EvaluationAnswer.vue'],
              facts: { placement: 'root-workspace-companion', scope: 'selected-candidate', keeps: 'filtered-attempts',
                grade: 'candidate-badge', actions: 'surface-header-rerun-menu' },
              modes: {
                split: { name: 'Review evidence beside the candidate’s questions in the main work area', facts: { layout: 'full-work-area-siblings', primary: 'candidate-details' } },
                compact: { name: 'Review evidence and return to the selected question', facts: { layout: 'companion-only' } },
                transcript: { name: 'Read a conversation beside the candidate answer in the expanded workspace', facts: { layout: 'full-work-area-siblings' } },
                retry: { name: 'Retry the selected attempt', facts: { saves: 'itself' } },
              },
            },
            'evaluation-candidate-charts': {
              name: 'Accuracy and cost frontier',
              kind: 'chart-report',
              files: ['src/components/lab/evaluations/EvaluationComparison.vue', 'src/components/lab/evaluations/EvaluationParetoChart.vue', 'src/components/lab/evaluations/EvaluationChartAward.vue', 'src/components/lab/evaluations/evaluation-scatter.ts', 'src/lib/evaluations/analysis.ts'],
              facts: {
                presentation: 'single-card-native-split',
                layoutOwner: 'acorn-split-layout',
                resizing: 'fixed-divider',
                task: 'compare',
                colorEncoding: 'model-family',
                shapeEncoding: 'reasoning-effort',
                markerRadius: '4px',
                selection: 'dim-unselected-points',
                inspection: 'candidate-and-measure-rows',
                frontier: 'pareto',
                targetSummary: 'trophy-or-ring-at-winning-point',
                opens: 'quick-view',
              },
              modes: {
                cost: {
                  name: 'Compare pass rate and cost',
                  facts: {
                    view: 'chart',
                    measure: 'cost',
                  },
                },
                latency: {
                  name: 'Compare pass rate and latency',
                  facts: {
                    view: 'chart',
                    measure: 'latency',
                  },
                },
                tokens: {
                  name: 'Compare pass rate and tokens',
                  facts: {
                    view: 'chart',
                    measure: 'tokens',
                  },
                },
                closed: { name: 'Use the full card width after closing the quick view', facts: { layout: 'chart-only' } },
              },
            },
            'evaluation-candidate-chart-model-legend': {
              name: 'Model performance legend',
              kind: 'collection',
              parent: 'evaluation-candidate-charts',
              files: ['src/components/lab/evaluations/EvaluationParetoChart.vue', 'src/components/lab/evaluations/evaluation-scatter.ts'],
              facts: { scope: 'all-run-candidates', grouping: 'provider', layout: 'responsive-columns', editing: 'none' },
              modes: {
                plotted: { name: 'Match models to markers in the selected chart', facts: { shows: 'candidate-name-and-marker' } },
                unavailable: { name: 'Identify models missing from the selected plot', facts: { shows: 'candidate-name-without-marker' } },
                key: { name: 'Identify reasoning shapes and the frontier line', facts: { placement: 'below-models', separator: 'horizontal', tone: 'secondary' } },
              },
            },
            'evaluation-candidate-quick-view': {
              name: 'Candidate chart quick view',
              kind: 'panel',
              files: ['src/components/lab/evaluations/EvaluationComparison.vue', 'src/components/lab/evaluations/EvaluationCandidatePanel.vue'],
              facts: { placement: 'chart-card-companion', scope: 'selected-candidate', opens: 'candidate-details', performance: 'summary-information-list',
                layoutOwner: 'acorn-split-layout', presentation: 'shared-card-with-native-divider' },
              modes: {
                side: { name: 'Review the candidate beside the plot', facts: { layout: 'side-by-side', separator: 'vertical' } },
                stack: { name: 'Review the candidate below the plot on phones', facts: { layout: 'stacked', separator: 'horizontal' } },
                hidden: { name: 'Retain the quick view while reviewing full details', facts: { layout: 'chart-only', quickView: 'retained-and-inactive' } },
              },
            },
            'evaluation-candidate-configuration-actions': {
              name: 'Candidate configuration actions',
              kind: 'menu',
              files: ['src/components/lab/evaluations/EvaluationCandidatePanel.vue', 'src/components/lab/evaluations/EvaluationResults.vue', 'src/components/lab/evaluations/EvaluationRunActions.vue'],
              facts: { placement: 'quick-view-or-candidate-details-header', scope: 'selected-candidate' },
              modes: {
                repeat: { name: 'Set up a repeat run for the candidate', facts: { opens: 'evaluation-setup' } },
                source: { name: 'Open the configuration from a scored linked experiment', facts: { opens: 'experiment' } },
                validate: { name: 'Set up validation for the candidate', facts: { opens: 'validation-form' } },
                adopt: { name: 'Create an agent from the configuration', facts: { opens: 'dialog' } },
              },
            },
            'evaluation-candidate-validation-form': {
              name: 'Candidate validation setup',
              kind: 'dialog',
              parent: 'evaluation-candidate-configuration-actions',
              files: ['src/components/lab/evaluations/EvaluationRunActions.vue', 'src/components/lab/evaluations/EvaluationQuestionSetPicker.vue', 'src/components/CreateDialog.vue'],
              facts: { task: 'validate-candidate', placement: 'dialog', saves: 'itself', fields: 'question-sets-and-cost-cap' },
            },
            'evaluation-adopt-agent': {
              name: 'Create agent from evaluation',
              kind: 'dialog',
              parent: 'evaluation-candidate-configuration-actions',
              files: ['src/components/lab/evaluations/EvaluationRunActions.vue', 'src/components/CreateDialog.vue'],
              facts: { task: 'create', saves: 'itself', fields: 'name' },
            },
            'evaluation-candidate-chart-measures': {
              name: 'Accuracy against',
              kind: 'tabs',
              parent: 'evaluation-candidate-charts',
              files: ['src/components/lab/evaluations/EvaluationParetoChart.vue'],
              facts: { placement: 'inline-chart-controls', task: 'compare', updates: 'horizontal-axis' },
              modes: {
                cost: { name: 'Compare accuracy against cost per attempt', facts: { measure: 'cost' } },
                latency: { name: 'Compare accuracy against median latency', facts: { measure: 'latency' } },
                tokens: { name: 'Compare accuracy against tokens per attempt', facts: { measure: 'tokens' } },
              },
            },
            'evaluation-candidate-chart-options': {
              name: 'Chart options',
              kind: 'menu',
              parent: 'evaluation-candidate-charts',
              files: ['src/components/lab/evaluations/EvaluationComparison.vue'],
              facts: { placement: 'report-card-actions', control: 'icon-button', options: 'independent-checkboxes' },
              modes: {
                scale: { name: 'Toggle the logarithmic scale', facts: { affects: 'horizontal-axis' } },
                labels: { name: 'Toggle candidate labels on chart points', facts: { affects: 'point-labels' } },
              },
            },
            'evaluation-candidate-chart-target': {
              name: 'Accuracy target editor',
              kind: 'dialog',
              parent: 'evaluation-candidate-charts',
              files: ['src/components/lab/evaluations/EvaluationParetoChart.vue'],
              facts: { placement: 'after-measure-tabs', trigger: 'percentage-with-edit-icon', surface: 'popover' },
              modes: {
                edit: { name: 'Edit the proposed accuracy percentage', facts: { control: 'range-slider' } },
                save: { name: 'Apply the target to the plot and leaderboard', facts: { applies: 'on-save' } },
                dismiss: { name: 'Dismiss the editor without applying the proposed target', facts: { keeps: 'saved-target' } },
              },
            },
            'evaluation-candidate-chart-info': {
              name: 'About model performance',
              kind: 'dialog',
              parent: 'evaluation-candidate-charts',
              files: ['src/components/lab/evaluations/EvaluationComparison.vue'],
              facts: { placement: 'beside-report-card-heading', trigger: 'info-icon-button', surface: 'popover' },
              modes: {
                read: { name: 'Read how chart points and comparison measures are calculated', facts: { task: 'inspect' } },
                dismiss: { name: 'Close the chart explanation and return to the info button', facts: { focus: 'info-icon-button' } },
              },
            },
            'evaluation-candidate-chart-award': {
              name: 'Best model at the accuracy target',
              kind: 'dialog',
              parent: 'evaluation-candidate-charts',
              files: ['src/components/lab/evaluations/EvaluationChartAward.vue'],
              facts: { task: 'inspect', surface: 'popover', anchor: 'winning-scatter-point' },
              modes: {
                single: { name: 'Inspect the winner from the trophy', facts: { trigger: 'trophy', collision: 'reposition-with-connector' } },
                crowded: { name: 'Inspect the winner when there is no space for a trophy', facts: { trigger: 'ring', collision: 'no-clear-position' } },
                shared: { name: 'Inspect coincident candidates and identify the winner', facts: { trigger: 'ring', overlap: 'models-listed-together' } },
                dismiss: { name: 'Dismiss the award details', facts: { control: 'escape-or-outside' } },
              },
            },
            'evaluation-candidate-chart-tables': {
              name: 'Candidate chart data',
              kind: 'table',
              parent: 'evaluation-candidate-charts',
              files: ['src/components/lab/evaluations/EvaluationParetoChart.vue'],
              facts: {
                task: 'inspect',
                presentation: 'accessible',
                editing: 'none',
              },
              modes: {
                cost: {
                  name: 'Read pass rate and cost values',
                  facts: {
                    view: 'table',
                    measure: 'cost',
                  },
                },
                latency: {
                  name: 'Read pass rate and latency values',
                  facts: {
                    view: 'table',
                    measure: 'latency',
                  },
                },
                tokens: {
                  name: 'Read pass rate and token values',
                  facts: {
                    view: 'table',
                    measure: 'tokens',
                  },
                },
              },
            },
          },
        },
        questions: {
          label: 'Questions',
          type: 'collection',
          reviewPath: '/lab/evals?run=:runId&runTab=questions',
          regions: {
            'evaluation-answer-collection': {
              name: 'Question results',
              kind: 'collection',
              files: ['src/components/lab/evaluations/EvaluationQuestionResults.vue'],
              facts: {
                search: 'text',
                filters: 'select',
                oneClickFilter: 'option-label-plus-check',
                menuFilter: 'trailing-chevron',
                viewControl: 'button-group-in-filter-row',
                selection: 'url',
                detailLayout: 'workspace-split',
                keeps: 'filtered-attempts',
              },
              modes: {
                attempts: {
                  name: 'Browse and filter individual attempts',
                  facts: {
                    row: 'attempt',
                    filters: 'candidate-status-verdict',
                    verdict: 'multi-select',
                  },
                },
                failures: {
                  name: 'Review failed and errored attempts with independently selected verdicts',
                  facts: { row: 'attempt', filters: 'verdict', verdict: 'multi-select', selection: 'url' },
                },
                questions: {
                  name: 'Browse and filter attempts grouped by question',
                  facts: {
                    row: 'question',
                    filters: 'candidate-question-outcome',
                    needsReview: 'failed-errored-or-unjudged-attempts',
                    singleOptionFilter: 'toggle',
                    expands: 'attempts',
                  },
                },
              },
            },
            'evaluation-answer-table': {
              name: 'Question results table',
              kind: 'table',
              parent: 'evaluation-answer-collection',
              files: ['src/components/lab/evaluations/EvaluationQuestionResults.vue'],
              facts: { primaryCellOverflow: 'wrap', narrowColumns: 'question-with-attempt-and-verdict', selection: 'url-answer', selectedRowStyle: 'acorn-pressed-background' },
              modes: {
                ...responsiveTableModes,
                attempts: {
                  name: 'Read attempt status and verdict',
                  facts: {
                    row: 'attempt',
                    modelIdentity: 'inline-chip-with-reasoning-effort',
                    opens: 'companion-panel',
                  },
                },
                questions: {
                  name: 'Read attempt counts and expand a question to review each verdict and reason',
                  facts: {
                    row: 'question',
                    expands: 'attempts',
                    attemptSummary: 'candidate-verdict-reason',
                    opens: 'companion-panel',
                  },
                },
                selected: {
                  name: 'Keep the open answer highlighted in the results',
                  facts: { selectionPersists: 'while-answer-panel-has-focus', clearsSelection: 'close-answer' },
                },
              },
            },
            'evaluation-answer-panel': {
              name: 'Answer review',
              kind: 'panel',
              parent: 'evaluation-answer-collection',
              files: ['src/components/lab/evaluations/EvaluationResults.vue', 'src/components/lab/evaluations/EvaluationWorkspaceLayout.vue',
                'src/components/lab/evaluations/EvaluationWorkspaceCompanion.vue', 'src/components/lab/evaluations/EvaluationAnswerWorkspace.vue', 'src/components/lab/evaluations/EvaluationAnswer.vue'],
              facts: { placement: 'root-workspace-companion', selection: 'url', keeps: 'filtered-attempts',
                grade: 'candidate-badge', actions: 'surface-header-rerun-menu' },
              modes: {
                split: { name: 'Review an answer alongside the filtered results', facts: { layout: 'responsive-split', defaultCompanionWidth: '40-percent' } },
                'review-conversations': { name: 'Read evidence and its conversation in the expanded workspace', facts: { layout: 'full-work-area-siblings' } },
                compact: { name: 'Review an answer and return to the selected attempt', facts: { layout: 'companion-only' } },
                retry: {
                  name: 'Retry a recorded attempt',
                  facts: {
                    saves: 'itself',
                  },
                },
              },
            },
            'evaluation-attempt-details': {
              name: 'Question attempt details',
              kind: 'information-list',
              parent: 'evaluation-answer-panel',
              files: ['src/components/lab/evaluations/EvaluationAnswer.vue', 'src/components/lab/evaluations/EvaluationHumanReview.vue', 'src/components/lab/evaluations/EvaluationQuestion.vue'],
              modes: {
                inspect: {
                  name: 'Inspect a saved attempt',
                  facts: {
                    access: 'read-only',
                    judgment: 'overall-reason-and-judge-conversation-links',
                    layout: 'stacked',
                  },
                },
                retry: {
                  name: 'Retry an attempt',
                  facts: {
                    saves: 'itself',
                  },
                },
              },
            },
            'evaluation-conversation-info': {
              name: 'Conversation info',
              kind: 'dialog',
              parent: 'evaluation-transcript-panel',
              files: ['src/components/lab/evaluations/EvaluationConversationInfo.vue', 'src/components/lab/evaluations/EvaluationAnswer.vue',
                'src/lib/evaluations/sdk-repository.ts'],
              facts: { access: 'tenant-admin', presentation: 'header-popover', reads: 'on-open', saves: 'none' },
              modes: {
                candidate: { name: 'Inspect candidate conversation diagnostics', facts: { source: 'candidate-transcript' } },
                judge: { name: 'Inspect judge conversation diagnostics', facts: { source: 'judge-transcript' } },
              },
            },
            'evaluation-transcript-panel': {
              name: 'Recorded conversation',
              kind: 'panel',
              files: ['src/components/lab/evaluations/EvaluationAnswer.vue', 'src/components/lab/evaluations/EvaluationWorkspaceLayout.vue',
                'src/components/lab/evaluations/EvaluationAnswerWorkspace.vue',
                'src/components/chat/ChatSurface.vue', 'src/components/chat/ChatArtifactPreview.vue', 'src/lib/sdk-chat-artifact-reads.ts',
                'src/lib/evaluations/sdk-repository.ts', 'src/components/DrawerCompanionPanel.vue'],
              facts: {
                access: 'read-only',
                renderer: 'shared-chat-surface',
                artifactPreview: 'inline',
                placement: 'full-work-area-trailing-panel',
                alongside: 'answer-review-leading-panel',
                workspace: 'retained-and-inert',
                splitPurpose: 'read-the-recorded-conversation-and-selected-answer-together',
                narrowLayout: 'transcript-only',
                keeps: 'selected-answer-and-filtered-queue',
                sharedBy: 'run-candidate-outcome-and-preview',
              },
              modes: {
                candidate: { name: 'Read the candidate transcript and preview any artifacts', facts: { trigger: 'candidate-answer' } },
                judge: { name: 'Read a judge transcript', facts: { trigger: 'judgment' } },
                saved: { name: 'Open the first recorded transcript from a saved layout link', facts: { trigger: 'url' } },
              },
            },
          },
        },
        settings: {
          label: 'Run details',
          type: 'other',
          reviewPath: '/lab/evals?run=:runId&runTab=settings',
          reviewScope: 'Run details, human agreement and judge review in chat.',
          regions: {
            'evaluation-run-details': {
              name: 'Run details',
              kind: 'information-list',
              files: ['src/components/lab/evaluations/EvaluationResults.vue', 'src/components/lab/evaluations/EvaluationCalibration.vue', 'src/components/chat/ChatEvaluationResults.vue'],
              facts: { validation: 'optional-reserved-reviews', calibration: 'standard-judge-candidates', improvement: 'focused-chat', scope: 'run-metadata', access: 'read-only', presentation: 'settings-tab' },
              modes: {
                read: {
                  name: 'Read run progress, launch, configuration and budget details',
                  facts: { task: 'inspect', measures: 'attempts-scored-cost-elapsed-time' },
                },
                provenance: {
                  name: 'Inspect the source experiment or original evaluation when available',
                  facts: { task: 'trace-run-source', links: 'source-experiment-and-original-evaluation' },
                },
              },
            },
          },
        },
      },
    },
    explorer: {
      path: '/lab/explorer',
      aliases: ['/lab/explorer/c', '/lab/explorer/:recordId', '/lab/explorer/c/:recordId'],
      file: 'src/components/lab/explorer/AdminExplorerWorkspace.vue',
      type: 'list-detail',
      placement: 'root',
      regions: {
        'explorer-conversations-collection': {
          name: 'Explorer conversation filters', kind: 'collection', files: ['src/components/lab/explorer/AdminExplorerWorkspace.vue'],
          modes: {
            'one-owner': { name: 'Filter by the only loaded owner', facts: { filters: 'toggle', oneClickFilter: 'option-label-plus-check' } },
            'multiple-owners': { name: 'Choose from multiple owners loaded through pagination', facts: { filters: 'multi-select', menuFilter: 'trailing-chevron' } },
          },
        },
        'explorer-conversations-table': {
          name: 'Explorer conversations', kind: 'table', files: ['src/components/lab/explorer/AdminExplorerWorkspace.vue'],
          parent: 'explorer-conversations-collection',
          facts: { task: 'browse', rowActivation: 'open-conversation', rowFocus: 'full-row-highlight', selectedRowFocus: 'outline' },
          modes: {
            ...responsiveTableModes,
            parent: { name: 'Browse conversation sources across child scopes', facts: { sourceScopeColumn: 'recorded-creation-scope' } },
            leaf: { name: 'Browse conversations in a single scope', facts: { sourceScopeColumn: 'hidden' } },
          },
        },
        'explorer-conversation-review': {
          name: 'Explorer conversation review', kind: 'panel',
          files: ['src/components/lab/explorer/AdminExplorerWorkspace.vue', 'src/components/lab/explorer/ExplorerReviewPanel.vue'],
          facts: { task: 'review-conversation', opens: 'collection-row', access: 'read-only' },
          modes: {
            split: { name: 'Review conversations in sequence while keeping the filtered list available', facts: { layout: 'split' } },
            compact: { name: 'Review a conversation in the full work area', facts: { layout: 'companion-only' } },
          },
        },
        'explorer-conversation-transcript': {
          name: 'Explorer conversation transcript', kind: 'collection', parent: 'explorer-conversation-review',
          files: ['src/components/lab/explorer/ExplorerReviewPanel.vue', 'src/components/chat/ChatSurface.vue',
            'src/components/chat/NativeChatItem.vue', 'src/lib/admin-explorer.ts'],
          facts: { task: 'read-conversation', renderer: 'shared-chat-surface', presentation: 'acorn-recorded-chat', access: 'read-only' },
          modes: {
            saved: { name: 'Read recorded messages and review a response', facts: { displays: 'saved-activity', offers: 'copy-feedback-inspection-and-experiment-handoff' } },
            diagnostics: { name: 'Inspect available execution trace and recorded context', facts: { opens: 'message-diagnostics' } },
          },
        },
        'explorer-conversation-details': {
          name: 'Conversation details', kind: 'panel', parent: 'explorer-conversation-review',
          files: ['src/components/lab/explorer/ExplorerReviewPanel.vue', 'src/components/lab/explorer/AdminExplorerWorkspace.vue'],
          facts: { task: 'inspect-conversation', access: 'read-only', usageAndCost: 'on-demand', railPreference: 'retained-across-selections' },
          modes: {
            rail: { name: 'Inspect conversation details beside the chat', facts: { layout: 'side-rail', scroll: 'independent' } },
            hidden: { name: 'Read the chat at full panel width', facts: { layout: 'chat-only', opens: 'show-conversation-details' } },
            compact: { name: 'Inspect details in a narrow panel', facts: { layout: 'details-only', returnsTo: 'recorded-chat' } },
          },
        },
      },
    },
    chatConfiguration: {
      path: '/configuration/agent',
      file: 'src/components/chat-configuration/ChatConfigurationWorkspace.vue',
      type: 'stacked-settings',
      placement: 'workspace',
      regions: {
        'chat-preferences-form': {
          name: 'Chat preferences',
          kind: 'form',
          files: ['src/components/chat-configuration/ChatConfigurationWorkspace.vue'],
          facts: {
            controlWidths: 'by-type',
            task: 'edit',
            saves: 'itself',
            cardLayout: 'stacked',
          },
          modes: {
            personal: {
              name: 'Edit personal preferences',
              facts: {
                scope: 'personal',
              },
            },
            tenant: {
              name: 'Edit tenant preferences',
              facts: {
                scope: 'tenant',
              },
            },
          },
        },
        'chat-identity-form': {
          name: 'Chat identity',
          kind: 'form',
          files: ['src/components/chat-configuration/ChatConfigurationWorkspace.vue'],
          facts: {
            controlWidths: 'by-type',
            task: 'edit',
            saves: 'itself',
            scope: 'tenant',
            cardLayout: 'stacked',
          },
        },
      },
      settings: {
        preferences: {
          label: 'Personal or tenant settings',
          file: 'src/components/chat-configuration/ChatConfigurationWorkspace.vue',
          reviewScope: 'Check the active preference owner, the form-level save, and how edited fields are cleared, validated and recovered.',
        },
        identity: {
          label: 'Chat identity',
          file: 'src/components/chat-configuration/ChatConfigurationWorkspace.vue',
          reviewScope: 'Check the tenant main agent’s display name, explicit save and reset to its default.',
        },
        'welcome-message': {
          label: 'Welcome message model',
          file: 'src/components/chat-configuration/ChatConfigurationWorkspace.vue',
          reviewScope: 'Choose a tenant-wide welcome message model and check this selector’s immediate write, confirmed value and recovery.',
        },
        'follow-up-questions': {
          label: 'Follow-up questions model',
          file: 'src/components/chat-configuration/ChatConfigurationWorkspace.vue',
          reviewScope: 'Choose a tenant-wide follow-up questions model and check this selector’s immediate write, confirmed value and recovery.',
        },
      },
    },
    agents: {
      path: '/configuration/agents',
      file: 'src/components/agents/AgentsTable.vue',
      type: 'record-directory',
      placement: 'workspace',
      aliases: ['/configuration/agents/new', '/configuration/agents/new/:section'],
      shared: [{
        id: 'collection-record-identity', name: 'Primary cells in collection tables', kind: 'table-cell',
        files: ['src/components/tables/TableRecordIdentity.vue'],
        consumers: ['agents-table', 'assigned-resource-table', 'experiment-table', 'explorer-conversations-table',
          'evaluation-runs-table', 'question-sets-collection', 'new-question-set-turns-table', 'question-turns-table',
          'evaluation-leaderboard-collection', 'evaluation-candidate-attempt-table', 'evaluation-answer-table', 'saved-tools-table',
          'saved-integrations-table', 'saved-mcp-servers-table', 'skill-catalog-table', 'artifacts-collection',
          'guardrails-collection', 'mention-type-table', 'workspace-files-table', 'knowledge-base-files-table',
          'knowledge-base-catalog', 'saved-memory-table', 'chat-evaluation-question-turns'],
      }, {
        id: 'agent-icon-picker', name: 'Agent icon and color', kind: 'form-field',
        files: ['src/components/agents/AgentIconField.vue', 'src/lib/agent-icons.ts', 'src/composables/tenant-icons.ts'],
        consumers: ['agent-create-dialog', 'agent-config-editor'],
      }, {
        id: 'tenant-icon-form', name: 'Upload or edit a tenant icon', kind: 'form',
        files: tenantIconManagerFiles, consumers: ['new-agent-icon-library', 'agent-icon-library'],
      }, {
        id: 'saved-record-icon', name: 'Saved record icons', kind: 'record-identity',
        files: ['src/components/RecordIcon.vue', 'src/lib/record-icons.ts', 'src/components/AppIcon.vue'],
        consumers: ['agents-table', 'agent-config-editor', 'experiment-create', 'mention-type-table', 'mention-details-drawer',
          'knowledge-base-catalog', 'knowledge-base-details-drawer', 'assigned-knowledge-base-tabs',
          'artifacts-collection', 'artifact-type-detail', 'assigned-artifact-detail', 'saved-tools-table',
          'saved-mcp-servers-table', 'tool-detail-drawer', 'assigned-tool-detail', 'assigned-resource-table'],
      }],
      regions: {
        'workspace-choice': {
          name: 'Choose workspace', kind: 'form',
          files: ['src/components/agents/StandaloneWorkspaceEntry.vue', 'src/components/agents/ScopePickerForm.vue', 'src/components/agents/LiveAgentsEntry.vue'],
          facts: { task: 'choose-workspace', options: 'server' },
          modes: {
            tenant: { name: 'Choose tenant', facts: { task: 'select-tenant' } },
            member: { name: 'Open scoped agents', facts: { authorization: 'runtime-exchange' } },
            admin: { name: 'Select assignment scope', facts: { authorization: 'resolved-path' } },
          },
        },
        'agents-table': {
          name: 'Agents table', kind: 'table', files: ['src/components/agents/AgentsTable.vue'],
          facts: { task: 'browse', rowActivation: 'open-agent', primaryCellMaxWidth: '300px', primaryCellOverflow: 'single-line-ellipsis', identityIcon: 'saved-record-with-category-fallback' },
          modes: {
            'truncated-text': { name: 'Read a clipped name or description', facts: { tooltip: 'hover-or-focus', content: 'only-the-truncated-field' } },
            'one-link': { name: 'Open an agent', facts: { rowFocus: 'full-row-highlight' } },
            'availability-control': { name: 'Open an agent or change its availability', facts: { rowFocus: 'individual-control', toggle: 'optimistic', rejection: 'restore-confirmed-value', unconfirmed: 'check-availability' } },
            'fixed-tenant-availability': { name: 'Change tenant-wide availability', facts: { writes: 'native-agent-available', scopeBindings: 'none', authority: 'verified-tenant-admin' } },
            'single-tenant': { name: 'Browse local agents without hierarchy columns', facts: { hierarchyColumns: 'absent', rowFocus: 'full-row-highlight' } },
          },
        },
        'agents-mobile-navigation': {
          name: 'Agents mobile navigation',
          kind: 'drawer',
          files: ['src/components/agents/AgentsWorkspace.vue'],
          facts: {
            task: 'navigate',
            viewport: 'compact',
          },
          modes: {
            list: {
              name: 'Navigate from the Agents list',
              facts: {
                destinations: 'workspace-pages',
              },
            },
            record: {
              name: 'Navigate from Agent Settings',
              facts: {
                destinations: 'agent-sections',
              },
            },
          },
        },
        ...agentIconRegions('agent-create-dialog'),
        'agent-create-dialog': {
          ...createRegion('New agent', 'dialog', ['src/components/agents/create/AgentCreateDialog.vue',
    'src/components/agents/create/P01CreateWorkspace.vue', 'src/components/agents/create/P07CreateRecovery.vue']),
          facts: { dialogPurpose: 'create', task: 'create', saves: 'itself', dismissal: 'header-icon', primaryAction: 'footer' },
          modes: {
            create: {
              name: 'Enter name, description, reply behavior and optional icon',
              facts: {
                continues: 'agent-settings',
                defaults: 'workspace',
                entry: 'collection-action-or-legacy-link',
              },
            },
            recovery: {
              name: 'Recover agent creation',
              facts: {
                recovers: 'unconfirmed-write-or-scope-setup',
                initialFocus: 'retry-scope-setup-when-available',
              },
            },
          },
        },
        'agent-prompt-builder-dialog': {
    name: 'Prompt builder dialog', kind: 'dialog', files: ['src/components/agents/edit/P10PromptBuilder.vue'],
    facts: { task: 'confirm-builder-action', dismissal: 'header-icon' },
},
        'agent-availability-dialog': {
    name: 'Change agent availability', kind: 'dialog', files: ['src/components/agents/AgentsWorkspace.vue'],
    facts: { task: 'confirm-availability', dismissal: 'header-icon' },
    modes: {
        enable: { name: 'Make agent available', facts: { operation: 'enable', saves: 'immediately' } },
        disable: { name: 'Make agent unavailable', facts: { operation: 'disable', saves: 'immediately' } },
    },
},
      },
    },
    agentConfig: {
      path: '/configuration/agents/:agentId/config',
      aliases: ['/configuration/agents/:agentId'],
      file: 'src/components/agents/AgentConfigSection.vue',
      type: 'record-settings',
      placement: 'workspace',
      regions: {
        'agent-delete-dialog': {
    name: 'Delete agent', kind: 'dialog', files: ['src/components/agents/edit/P17DeleteSection.vue'],
    facts: { task: 'confirm-delete', dismissal: 'header-icon' },
},
        ...agentIconRegions('agent-config-editor'),
        'agent-config-editor': {
          name: 'Agent configuration',
          kind: 'form',
          files: ['src/components/agents/EvaluateDraft.vue', 'src/components/agents/AgentConfigSection.vue', 'src/components/agents/ReadOnlyModelField.vue',
    'src/components/agents/create/P02ModelFields.vue', 'src/components/agents/create/P05StartingPrompts.vue',
    'src/components/agents/create/P05PromptFields.vue', 'src/components/agents/AgentsWorkspace.vue',
    'src/components/agents/edit/P08SavedDetail.vue', 'src/components/agents/edit/P16AccessVariants.vue',
    'src/composables/useAgentsWorkspace.ts', 'src/lib/agents/access.ts', 'src/lib/agents/catalog.ts',
    'src/lib/agents/sdk-context.ts'],
          facts: {
            task: 'edit',
            saves: 'record',
            placement: 'page-body',
          },
          modes: {
            inspect: {
              name: 'Inspect read-only agent settings',
              facts: {
                task: 'inspect',
                saves: 'none',
              },
            },
            edit: {
              name: 'Edit agent settings',
              facts: {
                replyBehavior: 'agent-reply-mode',
                controlWidths: 'by-type',
                activation: 'inline',
              },
            },
            'resource-author': {
              name: 'View the read-only Resource Author',
              facts: { access: 'tenant-admin', deletion: 'unavailable', activation: 'inline' },
            },
            'saved-custom-icon': {
              name: 'Inspect and retain saved starting-prompt icons',
              facts: { icons: 'sdk-identifiers', unsupportedGraphic: 'neutral-fallback', editing: 'retains-saved-icon' },
            },
          },
        },
        'agent-response-format-setting': {
          name: 'Require JSON responses',
          kind: 'settings-section',
          files: ['src/components/agents/create/P03ResponseFormat.vue'],
          parent: 'agent-config-editor',
          facts: { task: 'configure-response-format', saves: 'parent-draft' },
          modes: {
            off: { name: 'Edit with JSON responses off', facts: { dependentControl: 'editor-action', switchState: 'off', editorAction: 'disabled' } },
            on: { name: 'Require JSON and enable the response-format editor', facts: { dependentControl: 'editor-action', switchState: 'on', editorAction: 'enabled' } },
            inspect: { name: 'Inspect the saved response format', facts: { task: 'inspect', saves: 'none' } },
          },
        },
        'agent-model-settings': {
          name: 'Model and reasoning',
          kind: 'form',
          parent: 'agent-config-editor',
          files: ['src/components/agents/AgentModelPicker.vue', 'src/components/agents/create/P02ModelFields.vue'],
          facts: { task: 'edit-model-and-reasoning', saves: 'parent-draft' },
          modes: {
            inspect: { name: 'Inspect model and reasoning', facts: { task: 'inspect', saves: 'none' } },
            model: { name: 'Choose a model', facts: { control: 'model-picker', search: 'model-catalogue' } },
            reasoning: { name: 'Choose reasoning effort', facts: { control: 'model-picker' } },
          },
        },
        'agent-response-format-editor': {
          name: 'Response format editor',
          kind: 'dialog',
          files: ['src/components/agents/create/P03ResponseFormat.vue'],
          parent: 'agent-response-format-setting',
          facts: {
            task: 'edit',
            saves: 'parent-draft',
          },
        },
        'agent-relationships': {
          name: 'Agent relationships',
          kind: 'settings-section',
          files: ['src/components/agents/edit/P14RelationshipsSection.vue', 'src/components/agents/edit/P14ChildAgents.vue'],
          modes: {
            inspect: {
              name: 'Inspect saved relationships',
              facts: {
                saves: 'none',
                presentation: 'chips',
              },
            },
            'edit-parents': {
              name: 'Edit parent agents',
              facts: {
                activation: 'agent-edit',
                saves: 'immediately',
                selection: 'multiple',
                presentation: 'chips',
              },
            },
            'edit-children': {
              name: 'Edit child agents',
              facts: {
                activation: 'agent-edit',
                saves: 'immediately',
                selection: 'multiple',
                presentation: 'chips',
              },
            },
          },
        },
      },
      settings: {
        config: {
          label: 'Agent configuration',
          file: 'src/components/agents/AgentConfigSection.vue',
          reviewScope: 'Include the selected agent, the record-level Save changes action and any settings that remain unsaved after partial confirmation.',
        },
      },
    },
    agentInstructions: {
      path: '/configuration/agents/:agentId/instructions',
      file: 'src/components/agents/AgentInstructionsSection.vue',
      type: 'record-editor',
      placement: 'workspace',
      regions: {
        'agent-instruction-views': {
          name: 'Instruction views',
          kind: 'tab',
          files: ['src/components/agents/edit/P09Instructions.vue'],
          modes: {
            full: { name: 'Full Preview', facts: { displays: 'published-prompt', preview: 'content-preview' } },
            blocks: { name: 'Block Preview', facts: { task: 'inspect-and-edit-instructions', saves: 'record' } },
          },
        },
        'agent-instructions-form': {
          name: 'Agent instructions',
          kind: 'form',
          files: ['src/components/agents/edit/P09Instructions.vue'],
          facts: {
            task: 'edit',
            saves: 'record',
          },
        },
        'agent-prompt-builder-drawer': {
          name: 'Prompt Builder',
          kind: 'drawer',
          files: [
            'src/components/agents/edit/P10PromptBuilder.vue',
            'src/components/agents/edit/P10Builder.vue',
            'src/components/agents/edit/P10OrderRun.vue',
          ],
          facts: { saves: 'parent-draft', dismissal: 'header-icon', entry: 'block-preview' },
          modes: {
            build: { name: 'Build', facts: { task: 'select-and-order-blocks', opens: 'prompt-block-details' } },
            preview: { name: 'Preview', facts: { displays: 'draft-prompt' } },
          },
        },
        'prompt-block-details': {
          name: 'Prompt block details',
          kind: 'panel',
          parent: 'agent-prompt-builder-drawer',
          files: ['src/components/agents/edit/P10BlockPanel.vue', 'src/components/agents/edit/P11BlockText.vue'],
          modes: {
            inspect: { name: 'Inspect block', facts: { task: 'inspect-prompt-block' } },
            edit: { name: 'Edit block text', facts: { saves: 'parent-draft' } },
          },
        },
        'prompt-block-create': {
          ...createRegion('Add prompt block', 'drawer', ['src/components/agents/edit/P11NewBlockForm.vue'], 'parent-draft'),
          parent: 'agent-prompt-builder-drawer',
        },
        'prompt-block-draft-discard-dialog': {
          name: 'Discard new prompt block',
          kind: 'dialog',
          parent: 'prompt-block-create',
          files: ['src/components/agents/edit/P11NewBlockForm.vue'],
          facts: { task: 'confirm-discard-draft' },
        },
        'staged-prompt-block-discard-dialog': {
          name: 'Discard staged prompt block',
          kind: 'dialog',
          parent: 'prompt-block-details',
          files: ['src/components/agents/edit/P11Blocks.vue'],
          facts: { task: 'confirm-discard-draft' },
        },
      },
    },
    agentAssignments: {
      path: '/configuration/agents/:agentId/:assignment',
      file: 'src/components/agents/AgentsWorkspace.vue',
      type: 'assignment',
      placement: 'workspace',
      regions: {
        'assigned-resource-dialog': {
    name: 'Assigned resource confirmation', kind: 'dialog', files: ['src/components/agents/edit/P12Assignments.vue'],
    facts: { task: 'confirm-assignment-action', dismissal: 'header-icon' },
},
        'assigned-resource-table': {
          name: 'Assigned resources',
          kind: 'table',
          files: ['src/components/agents/edit/P12Assignments.vue'],
          facts: {
            displays: 'current-membership',
            allows: 'inspect-and-sort',
          },
          modes: {
            ...responsiveTableModes,
            read: {
              name: 'Read assigned resources',
              facts: {
                allows: 'inspection',
              },
            },
            edit: {
              name: 'Change assigned resources',
              facts: {
                writes: 'immediate',
              },
            },
          },
        },
        'assigned-resource-picker': {
          name: 'Add resources to an agent',
          kind: 'drawer',
          files: ['src/components/agents/edit/P12Assignments.vue'],
          facts: {
            writes: 'immediate',
            focus: 'returns-to-add',
            width: 'md',
            layout: 'single-region',
          },
          modes: {
            ready: {
              name: 'Find and change resource membership',
              facts: {
                allows: 'search-and-select',
              },
            },
            pending: {
              name: 'Wait for the assignment to save',
              facts: {
                disables: 'membership-controls',
              },
            },
            recovery: {
              name: 'Recover after an assignment error',
              facts: {
                recovers: 'assignment-or-saved-membership',
              },
            },
          },
        },
        'assigned-resource-detail': {
          name: 'Assigned resource details',
          kind: 'drawer',
          files: ['src/components/agents/edit/P13ResourceBody.vue', 'src/components/agents/edit/P13ResourceStatus.vue', 'src/lib/agents/resource-details.ts'],
          facts: { opens: 'assigned-resource', writes: 'none', dismissal: 'returns-to-opener', presentation: 'modal' },
          modes: {
            loading: { name: 'Load a resource record', facts: { displays: 'pending-status' } },
            failure: { name: 'Retry a failed detail read', facts: { recovery: 'retry' } },
            missing: { name: 'Explain a missing catalog record', facts: { recovery: 'remove-assignment' } },
            ready: { name: 'Inspect the assigned record', facts: { displays: 'shared-resource-drawer' } },
          },
        },
        'assigned-skill-detail': {
          name: 'Assigned skill details',
          kind: 'tab',
          parent: 'assigned-resource-detail',
          files: ['src/components/agents/edit/P13ResourceBody.vue'],
          facts: { task: 'inspect-skill', layout: 'tabbed-overview-and-files', writes: 'none' },
          modes: {
            overview: { name: 'Inspect the playbook and metadata', facts: { section: 'overview', playbook: 'disclosure' } },
            playbook: { name: 'Read the main skill file', facts: { section: 'overview', preview: 'content-preview' } },
            files: { name: 'Browse skill files', facts: { section: 'files', layout: 'responsive-split' } },
            retry: { name: 'Retry the selected file', facts: { section: 'files', recovery: 'retry' } },
          },
        },
        'assigned-artifact-detail': {
          name: 'Assigned artifact details',
          kind: 'panel',
          parent: 'assigned-resource-detail',
          files: ['src/components/agents/edit/P13ResourceBody.vue'],
          facts: { task: 'inspect-artifact', layout: 'split-region', preview: 'main-region', writes: 'none' },
        },
        'assigned-guardrail-detail': {
          name: 'Assigned guardrail details',
          kind: 'panel',
          parent: 'assigned-resource-detail',
          files: ['src/components/agents/edit/P13ResourceBody.vue'],
          facts: { task: 'inspect-guardrail', layout: 'stacked-settings', writes: 'none' },
        },
        'assigned-tool-detail': {
          name: 'Assigned tool details',
          kind: 'panel',
          parent: 'assigned-resource-detail',
          files: ['src/components/agents/edit/P13ResourceBody.vue'],
          facts: { task: 'inspect-tool', layout: 'responsive-side-rail', parameters: 'table-or-schema', writes: 'none' },
        },
        'assigned-knowledge-base-tabs': {
          name: 'Assigned knowledge base sections',
          kind: 'tab',
          parent: 'assigned-resource-detail',
          files: ['src/components/agents/edit/P13ResourceBody.vue', 'src/components/agents/edit/P13Facts.vue'],
          facts: { task: 'inspect-knowledge-base', selection: 'single', presentation: 'underline', writes: 'none' },
          modes: {
            overview: { name: 'Inspect description and configuration', facts: { section: 'overview' } },
            files: { name: 'Read saved source paths and counts', facts: { section: 'files', data: 'record-summary' } },
            content: { name: 'Read indexing settings and counts', facts: { section: 'content', data: 'record-summary' } },
            search: { name: 'Read search settings in the extra tab', facts: { section: 'search', data: 'record-summary', execution: 'none' } },
          },
        },
      },
      shared: [
        {
          id: 'resource-detail-surface', name: 'Resource detail drawer surface', kind: 'drawer-layout',
          files: ['src/components/ResourceDetailSurface.vue'],
          consumers: ['assigned-resource-detail', 'skill-detail', 'artifact-type-detail', 'guardrail-detail',
            'tool-detail-drawer', 'knowledge-base-details-drawer'],
        },
        {
          id: 'shared-skill-details', name: 'Skill details drawer', kind: 'drawer-layout',
          files: ['src/components/skills/SkillDetailsPanel.vue', 'src/components/skills/SkillDetailsInformation.vue',
            'src/components/skills/SkillFilesPane.vue', 'src/components/skills/SkillsFileTree.vue',
            'src/components/FileContentPreview.vue', 'src/lib/skills-preview.ts'],
          consumers: ['skill-detail', 'skill-overview', 'skill-files', 'assigned-skill-detail'],
        },
        {
          id: 'shared-artifact-details', name: 'Artifact details drawer', kind: 'drawer-layout',
          files: ['src/components/artifacts/ArtifactTypeDetails.vue', 'src/components/artifacts/ArtifactDetailsOverview.vue', 'src/components/artifacts/ArtifactDrawerPreview.vue',
            'src/components/artifacts/ArtifactTypePreview.vue'],
          consumers: ['artifact-type-detail', 'assigned-artifact-detail'],
        },
        {
          id: 'shared-guardrail-details', name: 'Guardrail details drawer', kind: 'drawer-layout',
          files: ['src/components/guardrails/GuardrailDetailsPanel.vue', 'src/components/guardrails/GuardrailDetailsOverview.vue', 'src/components/guardrails/GuardrailConfiguration.vue'],
          consumers: ['guardrail-detail', 'assigned-guardrail-detail'],
        },
        {
          id: 'shared-tool-details', name: 'Tool details drawer', kind: 'drawer-layout',
          files: ['src/components/tools/ToolDetailsDrawer.vue', 'src/components/tools/ToolDetailsOverview.vue', 'src/components/tools/ToolParameterBreakdown.vue'],
          consumers: ['tool-detail-drawer', 'assigned-tool-detail'],
        },
        {
          id: 'shared-knowledge-base-details', name: 'Knowledge base details drawer', kind: 'drawer-layout',
          files: ['src/components/knowledge-bases/KnowledgeBaseDetailsDrawer.vue', 'src/components/knowledge-bases/KnowledgeBaseDetailTabs.vue', 'src/components/knowledge-bases/KnowledgeBaseOverview.vue'],
          consumers: ['knowledge-base-details-drawer', 'knowledge-base-detail-tabs', 'assigned-knowledge-base-tabs'],
        },
      ],
    },
    tools: {
      path: '/configuration/tools',
      file: 'src/components/tools/ToolsPage.vue',
      type: 'tabbed',
      placement: 'workspace',
      tabs: {
        tools: {
          label: 'Tools',
          type: 'collection',
          reviewPath: '/configuration/tools?section=tools',
          regions: {
            'tools-scoped-resources-table': responsiveTableRegion('Scoped resource availability', ['src/components/tools/ToolsScopeAvailability.vue']),
            'saved-integration-references-table': responsiveTableRegion('Saved integration references', ['src/components/tools/IntegrationReferencePicker.vue']),
            'saved-tools-table': {
              name: 'Saved tools table', kind: 'table', files: ['src/components/tools/ToolsCatalogTable.vue'],
              facts: { task: 'browse', primaryCellMaxWidth: '300px', primaryCellOverflow: 'single-line-ellipsis' },
              modes: {
                'short-name': { name: 'Read a primary value that fits', facts: { tooltip: 'none' } },
                'long-name': { name: 'Reveal a truncated primary value', facts: { tooltip: 'full-value' } },
              },
            },
            'tool-catalog-collection': {
              name: 'Tool catalog',
              kind: 'collection',
              files: ['src/components/tools/ToolsCatalogTable.vue'],
              facts: { task: 'browse-tools', search: 'text', oneClickFilter: 'option-label-plus-check', menuFilter: 'trailing-chevron' },
              modes: {
                browse: { name: 'Browse and search the available tools', facts: { result: 'tool-table' } },
                filter: { name: 'Filter tools by type or group', facts: { filters: 'type-group' } },
                startup: { name: 'Wait for the initial catalog', facts: { reads: 'parent-bundled-catalog', retry: 'single-owner', failure: 'manual-retry' } },
              },
            },
            'tool-drawer-prototype': {
    name: 'Tool details prototype', kind: 'drawer', files: ['prototypes/tools-detail-drawer/ToolDrawerPreview.vue'],
    facts: { task: 'inspect-tool', data: 'sample', opens: 'catalog-row', dismissal: 'returns-to-opener' },
    modes: {
        overview: { name: 'Inspect the tool and its parameters', facts: { layout: 'responsive-side-rail', edits: 'read-only' } },
        editing: { name: 'Edit tool settings from the header', facts: { layout: 'stacked-settings', dismissal: 'protects-unsaved-changes' } },
        testing: { name: 'Open a tool test from the header', facts: { layout: 'split-with-tool-test-companion' } },
    },
},
            'tool-detail-drawer': {
              name: 'Tool detail drawer',
              kind: 'drawer',
              files: ['src/components/tools/ToolDetailsPanel.vue', 'src/components/agents/AgentsWorkspace.vue'],
              facts: {
                task: 'inspect-edit-and-test-tool',
                saves: 'itself',
                dismissal: 'protects-unsaved-changes',
                detailHeading: 'details',
                actions: 'edit-test-delete-in-header',
                data: 'catalog-tool',
                opens: 'catalog-row',
                width: 'lg',
              },
              modes: {
                overview: {
                  name: 'Review the tool, parameters, and settings',
                  facts: {
                    editAction: 'header',
                    parameters: 'table-or-schema',
                    layout: 'responsive-side-rail',
                    edits: 'read-only',
                  },
                },
                testing: {
                  name: 'Run a tool test beside its overview',
                  facts: {
                    layout: 'responsive-companion',
                    execution: 'workspace-agent',
                    drawerWidth: 'lg',
                  },
                },
                editing: { name: 'Edit tool settings', facts: { layout: 'stacked-settings-cards', fields: 'horizontal', saves: 'with-drawer-save-bar' } },
              },
            },
            'tool-parameter-reference': {
              name: 'Tool parameter reference',
              kind: 'panel',
              parent: 'tool-detail-drawer',
              files: ['src/components/tools/ToolDetailsPanel.vue', 'src/components/tools/ToolParameterBreakdown.vue', 'src/lib/tool-execution.ts'],
              facts: {
                task: 'inspect-input-schema',
                switch: 'icon-only-button-group',
                edits: 'read-only',
              },
              modes: {
                loading: { name: 'Retrieve the saved input schema', facts: { displays: 'pending-status' } },
                recovery: { name: 'Retry loading the saved input schema', facts: { displays: 'inline-error', recovery: 'retry-read' } },
                table: {
                  name: 'Inspect the parameter table',
                  facts: {
                    displays: 'parameter-breakdown',
                  },
                },
                schema: {
                  name: 'Read the JSON schema',
                  facts: {
                    displays: 'schema-json',
                  },
                },
              },
            },
            'tool-parameter-table': {
    name: 'Tool parameter breakdown', kind: 'table', parent: 'tool-parameter-reference',
    files: ['src/components/tools/ToolParameterBreakdown.vue', 'src/lib/tool-execution.ts'],
    facts: { task: 'inspect-input-schema', rows: 'read-only', layout: 'framed-headerless-rows' },
    modes: {
        populated: { name: 'Inspect parameters and nested fields', facts: { displays: 'name-type-required-marker-and-top-level-description' } },
        empty: { name: 'Inspect a tool without input parameters', facts: { displays: 'empty-state' } },
        unavailable: { name: 'Inspect a tool with an unavailable schema', facts: { displays: 'unavailable-state' } },
    },
},
            'tool-test-companion': {
              name: 'Tool test companion',
              kind: 'panel',
              parent: 'tool-detail-drawer',
              files: ['src/components/tools/ToolTestingPanel.vue', 'src/lib/tool-test-fields.ts'],
              facts: {
                placement: 'split-companion',
                data: 'live-workspace',
                dismissal: 'returns-to-test-button',
              },
              modes: {
                setup: { name: 'Enter tool test arguments', facts: { displays: 'schema-driven-form', target: 'assigned-agent-main-agent-preferred', schema: 'verify-for-test-when-required' } },
                running: {
                  name: 'Run the tool',
                  facts: {
                    displays: 'pending-status',
                  },
                },
                result: {
                  name: 'Inspect a tool result',
                  facts: {
                    displays: 'json-or-empty-result',
                    inputEdit: 'clears-result',
                  },
                },
                error: {
                  name: 'Recover from a failed test',
                  facts: {
                    recovery: 'edit-arguments-and-run-again',
                  },
                },
                unconfirmed: { name: 'Resolve an unconfirmed execution', facts: { retry: 'blocked-until-verified' } },
                'input-error': { name: 'Recover when tool parameters cannot load', facts: { recovery: 'close-and-reopen-test' } },
              },
            },
            'tool-settings-form': {
              name: 'Edit tool settings',
              kind: 'form',
              parent: 'tool-detail-drawer',
              files: ['src/components/tools/ToolDetailsPanel.vue'],
              facts: {
                controlWidths: 'by-type',
                task: 'edit-tool-settings',
                saves: 'itself',
                scope: 'workspace',
                savePlacement: 'drawer-footer',
                data: 'catalog-tool',
                presentation: 'stacked-cards',
                fieldLayout: 'horizontal',
              },
              modes: {
                editable: { name: 'Edit available settings', facts: { controls: 'permission-gated' } },
                recovery: { name: 'Resolve a save failure or conflict', facts: { recovery: 'reload-or-reconcile' } },
                metadata: { name: 'Edit metadata and workspace settings', facts: { edits: 'description-group-tags-availability-approval' } },
                'uploaded-export': { name: 'Rename an editable uploaded module export', facts: { edits: 'api-name-and-metadata' } },
                'source-controlled': { name: 'Read source controlled tool identity', facts: { edits: 'workspace-policy-only' } },
              },
            },
            'tool-test-arguments': {
    name: 'Enter tool test arguments', kind: 'form', parent: 'tool-test-companion',
    files: ['src/components/tools/ToolTestingPanel.vue', 'src/lib/tool-test-fields.ts'],
    facts: { task: 'provide-tool-arguments', fields: 'schema-driven', commits: 'on-run-tool', inputs: 'fields-or-json-object', validates: 'nested-schema-constraints' },
    modes: {
        fields: { name: 'Enter and validate tool arguments in fields', facts: { displays: 'generated-field-controls' } },
        json: { name: 'Edit and validate tool arguments as JSON', facts: { displays: 'editable-json-object' } },
        edit: { name: 'Supply and validate tool arguments', facts: { validates: 'required-fields' } },
        result: { name: 'Review the arguments after a run', facts: { state: 'retained-until-next-run' } },
    },
},
            'tool-test-input-format': {
              name: 'Tool test input format',
              kind: 'tab',
              parent: 'tool-test-arguments',
              files: ['src/components/tools/ToolTestingPanel.vue', 'src/lib/tool-test-fields.ts'],
              facts: {
                task: 'edit-tool-arguments',
                state: 'shared-validated-arguments',
                presentation: 'grouped',
              },
              modes: {
                fields: {
                  name: 'Enter parameters in Fields',
                  facts: {
                    displays: 'generated-field-controls',
                  },
                },
                json: {
                  name: 'Edit tool arguments as JSON',
                  facts: {
                    displays: 'editable-json-object',
                    validates: 'schema',
                  },
                },
              },
            },
            'tool-settings-drawer-prototype': {
    name: 'Tool settings drawer', kind: 'settings', parent: 'tool-drawer-prototype',
    files: ['prototypes/tools-detail-drawer/ToolDrawerPreview.vue', 'prototypes/tools-detail-drawer/ToolEditForm.vue'],
    facts: { placement: 'drawer-body', presentation: 'stacked-cards', layout: 'stacked', scope: 'workspace' },
},
            'tool-editor-prototype': {
    name: 'Edit tool settings', kind: 'form', parent: 'tool-settings-drawer-prototype',
    files: ['prototypes/tools-detail-drawer/ToolEditForm.vue', 'prototypes/tools-detail-drawer/tool-edit-settings.ts',
        'prototypes/tools-detail-drawer/ToolsDrawerDemo.vue'],
    facts: { task: 'edit-tool-settings', saves: 'itself', scope: 'workspace', data: 'sample',
        presentation: 'card', fieldLayout: 'horizontal', controlAlignment: 'inline-end' },
    modes: {
        'workspace-settings': { name: 'Change availability and workspace approval', facts: { edits: 'workspace-policy' } },
        'fixed-arguments': { name: 'Choose whether to fix supported arguments', facts: { edits: 'argument-locks', availability: 'tool-declares-lockable-arguments' } },
        'custom-definition': { name: 'Edit a custom tool’s metadata and icon', facts: { edits: 'definition-metadata' } },
        'uploaded-export': { name: 'Rename an editable uploaded export', facts: { edits: 'api-name-and-metadata' } },
        'managed-definition': { name: 'Read identity supplied by the tool source', facts: { edits: 'workspace-policy-only' } },
    },
},
            'tool-edit-discard-prototype': {
    name: 'Discard unsaved tool changes', kind: 'dialog', parent: 'tool-editor-prototype',
    files: ['prototypes/tools-detail-drawer/ToolDrawerPreview.vue'],
    facts: { task: 'confirm-discard', dismissal: 'returns-to-editor' },
    modes: {
        keep: { name: 'Keep the draft and return to editing', facts: { preserves: 'draft' } },
        discard: { name: 'Discard the draft and leave', facts: { discards: 'unsaved-settings' } },
    },
},
            'tool-test-prototype': {
    name: 'Tool test companion', kind: 'panel', parent: 'tool-drawer-prototype',
    files: ['prototypes/tools-detail-drawer/ToolDrawerPreview.vue', 'prototypes/tools-detail-drawer/ToolTestCompanion.vue',
        'prototypes/tools-detail-drawer/tool-test-examples.ts'],
    facts: { placement: 'split-companion', data: 'sample', dismissal: 'returns-to-test-button' },
    modes: {
        ready: { name: 'Review the test agent and input schema', facts: { displays: 'test-setup', target: 'assigned-agent-main-agent-preferred' } },
        running: { name: 'Run the sample tool', facts: { displays: 'pending-status' } },
        approval: { name: 'Approve or deny the pending run', facts: { displays: 'approval-request' } },
        result: { name: 'Inspect the run result', facts: { displays: 'scalar-or-json-result', inputEdit: 'clears-result' } },
        error: { name: 'Correct the input and rerun', facts: { recovery: 'run-again-with-edited-parameters' } },
        denied: { name: 'Review a denied run', facts: { displays: 'denied-status' } },
    },
},
            'tool-test-parameters-prototype': {
    name: 'Tool test parameters', kind: 'form', parent: 'tool-test-prototype',
    files: ['prototypes/tools-detail-drawer/ToolTestCompanion.vue', 'prototypes/tools-detail-drawer/tool-test-fields.ts'],
    facts: { task: 'provide-tool-arguments', fields: 'schema-driven', commits: 'on-run-tool', inputs: 'fields-or-json-object' },
    modes: {
        edit: { name: 'Supply and validate tool arguments', facts: { validates: 'nested-schema-constraints' } },
        locked: { name: 'Review the arguments for a pending run', facts: { edits: 'read-only' } },
    },
},
            'tool-test-input-format-prototype': {
    name: 'Tool test input format', kind: 'tab', parent: 'tool-test-parameters-prototype',
    files: ['prototypes/tools-detail-drawer/ToolTestCompanion.vue', 'prototypes/tools-detail-drawer/tool-test-fields.ts'],
    facts: { task: 'edit-tool-arguments', state: 'shared-valid-arguments', presentation: 'grouped' },
    modes: {
        fields: { name: 'Enter parameters in Fields', facts: { displays: 'generated-field-controls' } },
        json: { name: 'Edit tool arguments as JSON', facts: { displays: 'editable-json-object', validates: 'inline' } },
    },
},
            'tool-parameter-reference-prototype': {
    name: 'Tool parameter reference', kind: 'panel', parent: 'tool-drawer-prototype',
    files: ['prototypes/tools-detail-drawer/ToolParameterBreakdown.vue'],
    facts: { task: 'inspect-input-schema', switch: 'icon-only-button-group', edits: 'read-only' },
    modes: {
        table: { name: 'Inspect the parameter table', facts: { displays: 'parameter-breakdown' } },
        schema: { name: 'Read the JSON schema', facts: { displays: 'schema-json' } },
    },
},
            'tool-parameters-prototype': {
    name: 'Tool parameter breakdown', kind: 'table', parent: 'tool-parameter-reference-prototype',
    files: ['prototypes/tools-detail-drawer/ToolParameterBreakdown.vue'],
    facts: { task: 'inspect-input-schema', rows: 'read-only', layout: 'framed-headerless-rows' },
    modes: {
        populated: { name: 'Inspect parameters and nested fields', facts: {
                displays: 'name-type-required-marker-and-top-level-description', requirementPlacement: 'beside-name',
            } },
        empty: { name: 'Inspect a tool without input parameters', facts: { displays: 'empty-state' } },
        unavailable: { name: 'Inspect a tool with an unavailable schema', facts: { displays: 'unavailable-state' } },
    },
},
            'tools-scope-availability-dialog': {
    name: 'Change tools scope availability', kind: 'dialog', files: ['src/components/tools/ToolsScopeAvailability.vue'],
    facts: { task: 'confirm-availability', dismissal: 'header-icon' },
    modes: {
        enable: { name: 'Enable a tool or integration', facts: { operation: 'enable', saves: 'immediately' } },
        disable: { name: 'Disable a tool or integration', facts: { operation: 'disable', saves: 'immediately' } },
        inherit: { name: 'Reset to inherited availability', facts: { operation: 'reset-to-inherited', saves: 'immediately' } },
    },
},
            'tool-availability-dialog': {
    name: 'Change tool availability', kind: 'dialog', files: ['src/components/tools/ToolsCatalogTable.vue'],
    facts: { task: 'confirm-availability', dismissal: 'header-icon' },
    modes: {
        enable: { name: 'Enable a tool', facts: { operation: 'enable', saves: 'immediately' } },
        disable: { name: 'Disable a tool', facts: { operation: 'disable', saves: 'immediately' } },
    },
},
            'tool-delete-dialog': {
    name: 'Delete tool', kind: 'dialog', files: ['src/components/tools/ToolDetailsPanel.vue'],
    facts: { task: 'confirm-delete', dismissal: 'header-icon' },
},
            'tool-module-upload': {
              ...createRegion('Upload tool module', 'drawer', ['src/components/tools/ToolUploadPanel.vue']),
              modes: {
                create: {
                  name: 'Import new module',
                  facts: {
                    writes: 'new-module',
                  },
                },
                replace: {
                  name: 'Replace existing module',
                  facts: {
                    writes: 'replacement',
                  },
                },
              },
            },
            'tool-drawer-standalone-prototype': {
    name: 'Tool details standalone prototype', kind: 'drawer', reviewPath: '/',
    files: ['prototypes/tools-detail-drawer/ToolDrawerPreview.vue', 'prototypes/tools-detail-drawer/ToolTestCompanion.vue'],
    facts: { scope: 'standalone-prototype', data: 'sample', width: 'lg', editWidth: 'stable' },
    modes: {
        overview: { name: 'Read tool parameters and metadata', facts: { rail: 'stacked-information-list' } },
        edit: { name: 'Edit tool settings', facts: { layout: 'single-region' } },
        test: { name: 'Test a sample tool', facts: { placement: 'drawer-sibling' } },
    },
},
            'tool-delete-confirmation': {
    name: 'Delete tool confirmation', kind: 'dialog', parent: 'tool-detail-drawer',
    files: ['src/components/tools/ToolDetailsPanel.vue'],
    facts: { action: 'delete-tool-record', confirms: 'before-removal', clears: 'tool-settings-draft' },
    modes: {
        clean: { name: 'Confirm deletion from tool details', facts: { unsavedChanges: 'none' } },
        'dirty-edit': { name: 'Confirm deletion with unsaved settings', facts: { unsavedChanges: 'disclosed-in-confirmation' } },
    },
},
            'tool-parameters': {
    name: 'Tool parameter breakdown', kind: 'table', parent: 'tool-parameter-reference',
    files: ['src/components/tools/ToolParameterBreakdown.vue'],
    facts: { task: 'inspect-input-schema', rows: 'read-only', layout: 'framed-headerless-rows' },
    modes: {
        populated: { name: 'Inspect parameters and nested fields', facts: { displays: 'name-type-required-marker-and-top-level-description', requirementPlacement: 'beside-name' } },
        empty: { name: 'Inspect a tool without input parameters', facts: { displays: 'empty-state' } },
        unavailable: { name: 'Inspect a tool with an unavailable schema', facts: { displays: 'unavailable-state' } },
    },
},
          },
        },
        'mcp-servers': {
          label: 'MCPs',
          type: 'collection',
          reviewPath: '/configuration/tools?section=mcp-servers',
          regions: {
            'saved-mcp-servers-table': {
              name: 'Saved MCP servers table', kind: 'table', files: ['src/components/tools/ToolsRecordsCollection.vue'],
              facts: { task: 'browse', primaryCellMaxWidth: '300px', primaryCellOverflow: 'single-line-ellipsis' },
              modes: {
                ...responsiveTableModes,
                'short-name': { name: 'Read a primary value that fits', facts: { tooltip: 'none' } },
                'long-name': { name: 'Reveal a truncated primary value', facts: { tooltip: 'full-value' } },
              },
            },
            'mcp-remove-dialog': {
    name: 'Remove MCP server', kind: 'dialog', files: ['src/components/tools/ToolsPage.vue'],
    facts: { task: 'confirm-remove-server', dismissal: 'header-icon' },
},
            'mcp-create': {
              ...createRegion('Add MCP server', 'drawer', ['src/components/tools/McpServerPanel.vue', 'src/components/tools/McpHeaderRows.vue', 'src/lib/mcp-settings.ts']),
              facts: { actionSurface: 'task', task: 'create', saves: 'itself', dismissal: 'header-icon', primaryAction: 'footer', credentialOwnership: 'authentication-method' },
              modes: {
                editing: { name: 'Configure a new MCP server', facts: { validates: 'name-and-https-endpoint' } },
                saving: { name: 'Wait for server creation', facts: { dismissal: 'disabled', submission: 'disabled' } },
                reconciliation: { name: 'Check a pending create result', facts: { submission: 'disabled', recovery: 'readback' } },
              },
            },
            'mcp-discard-draft': {
              name: 'Discard MCP server draft',
              kind: 'dialog',
              files: ['src/components/tools/ToolsPage.vue'],
              facts: {
                guards: 'dirty-draft',
              },
              modes: {
                create: {
                  name: 'Discard new MCP server',
                  facts: {
                    task: 'create',
                  },
                },
                edit: {
                  name: 'Discard MCP server edits',
                  facts: {
                    task: 'edit',
                  },
                },
              },
            },
            'mcp-settings-drawer': {
    name: 'MCP server settings', kind: 'drawer', files: ['src/components/tools/McpServerPanel.vue'],
    facts: { layout: 'single-region', editWidth: 'stable' },
    modes: {
        manage: { name: 'Manage saved settings and credentials', facts: { saves: 'itself' } },
        test: { name: 'Test the saved connection', facts: { companion: 'drawer-sibling' } },
    },
},
            'mcp-server-settings-form': {
              name: 'MCP server settings form', kind: 'form', parent: 'mcp-settings-drawer',
              files: ['src/components/tools/McpServerPanel.vue', 'src/lib/mcp-settings.ts'],
              facts: { task: 'edit', saves: 'parent-draft', controlWidths: 'by-type', credentialOwnership: 'authentication-method' },
              modes: {
                unauthenticated: { name: 'Inspect a server without authentication', facts: { credentials: 'not-required' } },
                shared: { name: 'Configure shared HTTP headers', facts: { credentials: 'organization' } },
                oauth: { name: 'Connect a personal OAuth account', facts: { credentials: 'user' } },
              },
            },
            'mcp-provider-catalog': {
              name: 'MCP provider catalog', kind: 'collection',
              files: ['src/components/tools/McpCatalog.vue'],
              facts: { task: 'browse', saves: 'none' },
              modes: {
                loading: { name: 'Load the provider catalog', facts: { content: 'loading', install: 'disabled' } },
                empty: { name: 'Inspect an empty provider catalog', facts: { content: 'empty-state' } },
                error: { name: 'Retry a failed provider read', facts: { content: 'error', retry: 'catalog-read' } },
                populated: { name: 'Inspect available providers', facts: { content: 'provider-cards' } },
              },
            },
            'mcp-provider-credentials': {
              name: 'Provider credential requirements', kind: 'record-detail', parent: 'mcp-provider-catalog',
              files: ['src/components/tools/McpCatalog.vue', 'src/lib/mcp-settings.ts'],
              facts: { task: 'inspect', saves: 'none', credentialOwnership: 'authentication-method' },
              modes: {
                unauthenticated: { name: 'Install a provider without credentials', facts: { credentials: 'not-required' } },
                shared: { name: 'Install a provider with organization credentials', facts: { credentials: 'organization' } },
                oauth: { name: 'Install a provider with personal OAuth', facts: { credentials: 'user' } },
                unavailable: { name: 'Inspect an unsupported provider', facts: { install: 'disabled', credentials: 'unavailable' } },
              },
            },
            'mcp-provider-install': {
              name: 'Provider installation actions', kind: 'actions', parent: 'mcp-provider-catalog',
              files: ['src/components/tools/McpCatalog.vue'],
              facts: { task: 'install', saves: 'immediately' },
              modes: {
                available: { name: 'Install an available provider', facts: { install: 'enabled' } },
                unavailable: { name: 'Inspect an unavailable install action', facts: { install: 'disabled' } },
                installing: { name: 'Wait for a provider installation', facts: { install: 'disabled', dismissal: 'guarded' } },
                installed: { name: 'Inspect an installed provider', facts: { install: 'disabled', outcome: 'verified' } },
                recovery: { name: 'Reconcile an unconfirmed installation', facts: { retry: 'readback-first' } },
              },
            },
            'mcp-credentials-form': {
              name: 'MCP organization credentials', kind: 'form', parent: 'mcp-settings-drawer',
              files: ['src/components/tools/McpServerPanel.vue'],
              facts: { task: 'edit', saves: 'parent-draft', controlWidths: 'by-type' },
            },
            'mcp-connection-test': {
    name: 'MCP connection test', kind: 'panel', parent: 'mcp-settings-drawer',
    files: ['src/components/tools/McpToolsSection.vue'],
    facts: { placement: 'drawer-sibling', data: 'saved-server' },
},
          },
        },
        integrations: {
          label: 'Integrations',
          type: 'collection',
          reviewPath: '/configuration/tools?section=integrations',
          regions: {
            'saved-integrations-table': {
              name: 'Saved integrations table', kind: 'table', files: ['src/components/tools/ToolsRecordsCollection.vue'],
              facts: { task: 'browse', primaryCellMaxWidth: '300px', primaryCellOverflow: 'single-line-ellipsis' },
              modes: {
                'short-name': { name: 'Read a primary value that fits', facts: { tooltip: 'none' } },
                'long-name': { name: 'Reveal a truncated primary value', facts: { tooltip: 'full-value' } },
              },
            },
            'integration-key-removal-dialog': {
    name: 'Remove integration key', kind: 'dialog', files: ['src/components/tools/IntegrationPanel.vue'],
    facts: { task: 'confirm-key-removal', dismissal: 'header-icon' },
},
            'integration-create': {
              ...createRegion('Add custom integration', 'drawer', ['src/components/tools/IntegrationPanel.vue', 'src/components/tools/CustomApiIntegrationForm.vue']),
              facts: { actionSurface: 'task', task: 'create', saves: 'itself', dismissal: 'header-icon', primaryAction: 'footer' },
              modes: {
                editing: { name: 'Configure a custom integration', facts: { action: 'save-integration' } },
                saving: { name: 'Wait for integration creation', facts: { dismissal: 'disabled', submission: 'disabled' } },
                testing: { name: 'Save and test the integration', facts: { secondaryAction: 'footer', result: 'drawer-companion' } },
                reconciliation: { name: 'Check a pending create result', facts: { submission: 'disabled', recovery: 'readback' } },
              },
            },
            'integration-discard-draft': {
              name: 'Discard integration draft',
              kind: 'dialog',
              files: ['src/components/tools/ToolsPage.vue'],
              facts: {
                guards: 'dirty-draft',
              },
              modes: {
                create: {
                  name: 'Discard new integration',
                  facts: {
                    task: 'create',
                  },
                },
                edit: {
                  name: 'Discard integration edits',
                  facts: {
                    task: 'edit',
                  },
                },
              },
            },
            'integration-create-connection-test': {
    name: 'New integration connection test', kind: 'panel', parent: 'integration-create',
    files: ['src/components/tools/IntegrationPanel.vue', 'src/components/tools/IntegrationConnectionResult.vue'],
    facts: { placement: 'drawer-sibling', starts: 'after-valid-save-request' },
},
            'integration-settings-drawer': {
    name: 'Integration settings', kind: 'drawer', files: ['src/components/tools/IntegrationPanel.vue'],
    facts: { layout: 'single-region', editWidth: 'stable' },
    modes: {
        manage: { name: 'Manage saved settings and credentials', facts: { saves: 'itself' } },
        test: { name: 'Run connection test and review the result', facts: { companion: 'drawer-sibling' } },
    },
},
            'integration-credentials-form': {
              name: 'Integration credentials', kind: 'form', parent: 'integration-settings-drawer',
              files: ['src/components/tools/IntegrationPanel.vue'],
              facts: { task: 'edit', saves: 'itself', controlWidths: 'by-type' },
            },
            'integration-connection-test': {
    name: 'Integration connection test', kind: 'panel', parent: 'integration-settings-drawer',
    files: ['src/components/tools/IntegrationConnectionResult.vue'],
    facts: { placement: 'drawer-sibling' },
    modes: {
        running: { name: 'Wait for the connection test', facts: { displays: 'pending-status' } },
        result: { name: 'Review success or failure', facts: { displays: 'result' } },
        unknown: { name: 'Recover an unconfirmed test', facts: { prevents: 'duplicate-test' } },
    },
},
          },
        },
      },
    },
    skills: {
      path: '/configuration/skills',
      file: 'src/components/skills/SkillsWorkspace.vue',
      type: 'collection',
      placement: 'workspace',
      regions: {
        'skill-catalog-table': {
          name: 'Saved skills',
          kind: 'table',
          files: ['src/components/catalogs/ResourceCatalogCollection.vue'],
          facts: {
            task: 'manage',
            sorting: 'columns',
            opens: 'drawer',
          },
        },
        'skill-drawer-prototype': {
          name: 'Skill drawer prototype',
          kind: 'drawer',
          files: ['prototypes/skills-drawer-tabs/SkillDrawerPreview.vue'],
          facts: {
            task: 'inspect-and-edit-skill',
            data: 'sample',
          },
          modes: {
            overview: {
              name: 'Review the skill description and metadata',
              facts: {
                preview: 'expandable-main-file',
              },
            },
            files: {
              name: 'Browse skill files',
              facts: {
                preview: 'selected-file',
              },
            },
            edit: {
              name: 'Edit and save skill metadata and files',
              facts: {
                saves: 'itself',
                draft: 'shared-across-tabs',
              },
            },
          },
        },
        'skill-drawer-overview-prototype': {
          name: 'Overview',
          kind: 'tab',
          parent: 'skill-drawer-prototype',
          files: ['prototypes/skills-drawer-tabs/SkillDrawerPreview.vue'],
          facts: {
            shows: 'skill-description-and-stacked-metadata',
          },
          modes: {
            collapsed: {
              name: 'Scan the skill description',
              facts: {
                preview: 'collapsed',
              },
            },
            expanded: {
              name: 'Read the main skill file',
              facts: {
                preview: 'expanded',
              },
            },
            edit: {
              name: 'Edit the description and tags in the side rail',
              facts: {
                saves: 'parent-draft',
              },
            },
          },
        },
        'skill-drawer-files-prototype': {
          name: 'Files',
          kind: 'tab',
          parent: 'skill-drawer-prototype',
          files: ['prototypes/skills-drawer-tabs/SkillDrawerPreview.vue'],
          facts: {
            shows: 'file-tree-and-preview',
            layout: 'responsive-split',
            scroll: 'panes',
          },
          modes: {
            rendered: {
              name: 'Read the formatted file',
              facts: {
                preview: 'rendered-markdown',
              },
            },
            source: {
              name: 'Read the raw file',
              facts: {
                preview: 'source',
              },
            },
            edit: {
              name: 'Edit the playbook or add and edit support files',
              facts: {
                saves: 'parent-draft',
                editor: 'fills-pane',
                editorScroll: 'field',
              },
            },
          },
        },
        'skill-drawer-metadata-prototype': {
          name: 'Skill description editor',
          kind: 'form',
          parent: 'skill-drawer-overview-prototype',
          files: ['prototypes/skills-drawer-tabs/SkillDrawerPreview.vue'],
          facts: {
            edits: 'description',
            saves: 'parent-draft',
          },
        },
        'skill-drawer-tag-editor-prototype': {
          name: 'Skill tags in the side rail',
          kind: 'form',
          parent: 'skill-drawer-overview-prototype',
          files: ['prototypes/skills-drawer-tabs/SkillDrawerPreview.vue'],
          facts: {
            edits: 'tag-chips',
            saves: 'parent-draft',
            spacing: 'compact',
          },
          modes: {
            add: {
              name: 'Add a tag chip',
              facts: {
                allows: 'add-tag',
              },
            },
            remove: {
              name: 'Remove a tag chip',
              facts: {
                allows: 'remove-tag',
              },
            },
          },
        },
        'skill-drawer-add-file-prototype': {
          name: 'New blank support file',
          kind: 'form',
          parent: 'skill-drawer-files-prototype',
          files: ['prototypes/skills-drawer-tabs/SkillDrawerPreview.vue'],
          facts: {
            task: 'add-text-support-file',
            saves: 'parent-draft',
          },
        },
        'skill-drawer-upload-files-prototype': {
          name: 'Upload support files',
          kind: 'form',
          parent: 'skill-drawer-files-prototype',
          files: ['prototypes/skills-drawer-tabs/SkillDrawerPreview.vue'],
          facts: {
            task: 'stage-utf8-support-files',
            saves: 'parent-draft',
          },
          modes: {
            choose: {
              name: 'Choose local text files',
              facts: {
                selects: 'file-picker',
              },
            },
            drop: {
              name: 'Drop local text files',
              facts: {
                selects: 'drop-zone',
              },
            },
          },
        },
        'skill-drawer-file-tree-prototype': {
          name: 'Skill file tree',
          kind: 'collection',
          parent: 'skill-drawer-files-prototype',
          files: ['prototypes/skills-drawer-tabs/SkillDrawerPreview.vue', 'src/components/skills/SkillsFileTree.vue'],
          facts: {
            layout: 'file-tree',
            selects: 'file',
          },
          modes: {
            read: {
              name: 'Browse files',
              facts: {
                opens: 'file-preview',
              },
            },
            edit: {
              name: 'Open support file actions',
              facts: {
                opens: 'row-action-menu',
                saves: 'parent-draft',
              },
            },
          },
        },
        'skill-drawer-remove-file-prototype': {
          name: 'Confirm removing a support file',
          kind: 'dialog',
          parent: 'skill-drawer-file-tree-prototype',
          files: ['prototypes/skills-drawer-tabs/SkillDrawerPreview.vue'],
          facts: {
            confirms: 'remove-support-file',
            saves: 'parent-draft',
          },
        },
        'skill-drawer-discard-prototype': {
          name: 'Discard unsaved skill changes',
          kind: 'dialog',
          parent: 'skill-drawer-prototype',
          files: ['prototypes/skills-drawer-tabs/SkillDrawerPreview.vue', 'src/components/skills/SkillLeaveFlow.vue'],
          facts: {
            confirms: 'discard-draft-before-closing',
          },
        },
        'skill-import': {
          ...createRegion('Import skill', 'drawer', ['src/components/skills/SkillImportFlow.vue', 'src/components/skills/SkillEditorPanel.vue', 'src/components/CreateDrawer.vue']),
          facts: { actionSurface: 'task', task: 'import-skill' },
          modes: {
            review: { name: 'Review and save an imported skill', facts: { submit: 'drawer-footer', dismissal: 'header-close-or-escape' } },
            dirty: { name: 'Dismiss after editing imported skill fields', facts: { discard: 'confirm-edits', returnsFocus: 'create-trigger' } },
          },
        },
        'skill-availability-dialog': {
    name: 'Change skill availability', kind: 'dialog', files: ['src/components/skills/SkillAvailabilityFlow.vue'],
    facts: { task: 'confirm-availability', dismissal: 'header-icon' },
    modes: {
        enable: { name: 'Make skill available', facts: { operation: 'enable', saves: 'immediately' } },
        disable: { name: 'Make skill unavailable', facts: { operation: 'disable', saves: 'immediately' } },
    },
},
        'skill-delete-dialog': {
    name: 'Delete skill', kind: 'dialog', files: ['src/components/skills/SkillDeleteFlow.vue'],
    facts: { task: 'confirm-delete', dismissal: 'header-icon' },
},
        'skill-file-editor-remove-dialog': {
    name: 'Remove a file from a skill draft', kind: 'dialog', files: ['src/components/skills/SkillFilesEditor.vue'],
    facts: { task: 'confirm-remove-file', saves: 'parent-draft', dismissal: 'header-icon' },
},
        'skill-file-picker': createRegion('Choose skill files', 'dialog', ['src/components/FileDropDialog.vue'], 'parent-draft'),
        'skills-collection': {
          name: 'Skills collection',
          kind: 'collection',
          files: ['src/components/skills/SkillsWorkspace.vue'],
          facts: {
            opens: 'drawer',
          },
        },
        'skill-detail': {
          name: 'Skill detail',
          kind: 'drawer',
          parent: 'skills-collection',
          files: ['src/components/skills/SkillDetailsPanel.vue', 'src/components/skills/SkillsWorkspace.vue'],
          facts: {
            presentation: 'companion',
            task: 'inspect-and-edit-skill',
            tabs: 'underline',
            metadataHeading: 'skill-details',
          },
          modes: {
            display: {
              name: 'Review skill metadata and files',
              facts: {
                opens: 'overview-tab',
              },
            },
            edit: {
              name: 'Edit metadata and files together',
              facts: {
                saves: 'itself',
                draft: 'shared-across-tabs',
                exit: 'done-editing-header-action-when-clean',
              },
            },
            recovery: {
              name: 'Recover an uncertain skill save',
              facts: {
                task: 'confirm-save',
              },
            },
          },
        },
        'skill-overview': {
          name: 'Overview',
          kind: 'tab',
          parent: 'skill-detail',
          files: ['src/components/skills/SkillDetailsPanel.vue'],
          facts: {
            shows: 'skill-description-and-stacked-metadata',
            playbookFrame: 'acorn-content-preview',
            playbookTrigger: 'full-row-disclosure',
            rail: 'read-only-metadata',
          },
          modes: {
            collapsed: {
              name: 'Scan the skill description',
              facts: {
                preview: 'collapsed',
              },
            },
            expanded: {
              name: 'Read the main skill file',
              facts: {
                preview: 'expanded',
                typography: 'acorn-ui',
                source: 'available',
              },
            },
            edit: {
              name: 'Edit the skill description and tags',
              facts: {
                saves: 'parent-draft',
              },
            },
          },
        },
        'skill-description-editor': {
          name: 'Skill description',
          kind: 'form',
          parent: 'skill-overview',
          files: ['src/components/skills/SkillDetailsPanel.vue'],
          facts: {
            edits: 'description',
            saves: 'parent-draft',
          },
        },
        'skill-tags': {
          name: 'Skill tags',
          kind: 'form',
          parent: 'skill-overview',
          files: ['src/components/skills/SkillTagsField.vue'],
          facts: {
            placement: 'metadata-side-rail',
            edits: 'tag-chips',
            saves: 'parent-draft',
          },
          modes: {
            add: {
              name: 'Add a tag chip',
              facts: {
                allows: 'add-tag',
              },
            },
            remove: {
              name: 'Remove a tag chip',
              facts: {
                allows: 'remove-tag',
              },
            },
          },
        },
        'skill-files': {
          name: 'Files',
          kind: 'tab',
          parent: 'skill-detail',
          files: ['src/components/skills/SkillDetailsPanel.vue', 'src/components/skills/SkillFilesPane.vue', 'src/components/skills/SkillFilename.vue'],
          facts: {
            layout: 'responsive-split',
            composition: 'file-browser',
            narrowLayout: 'file-tree-or-preview',
            scroll: 'panes',
            previewInset: 'shared-by-header-and-body',
          },
          modes: {
            rendered: {
              name: 'Read the formatted file',
              facts: {
                preview: 'rendered-markdown',
                typography: 'acorn-ui',
              },
            },
            source: {
              name: 'Read a raw file',
              facts: {
                preview: 'source',
              },
            },
            retry: {
              name: 'Retry loading a file',
              facts: {
                task: 'load-file',
              },
            },
            edit: {
              name: 'Edit the playbook or a support file',
              facts: {
                saves: 'parent-draft',
                editor: 'fills-pane',
              },
            },
          },
        },
        'skill-file-tree': {
          name: 'Skill file tree',
          kind: 'collection',
          parent: 'skill-files',
          files: ['src/components/skills/SkillFilesPane.vue', 'src/components/skills/SkillsFileTree.vue', 'src/components/skills/SkillFilename.vue'],
          facts: {
            layout: 'file-tree',
            selects: 'file',
            interactionSurface: 'full-row',
          },
          modes: {
            read: {
              name: 'Browse files',
              facts: {
                opens: 'file-preview',
              },
            },
            edit: {
              name: 'Open support file actions',
              facts: {
                opens: 'row-action-menu',
                saves: 'parent-draft',
              },
            },
          },
        },
        'skill-support-file-create': {
          name: 'Create a blank support file',
          kind: 'form',
          parent: 'skill-files',
          files: ['src/components/skills/SkillFilesPane.vue'],
          facts: {
            task: 'add-text-support-file',
            saves: 'parent-draft',
          },
        },
        'skill-support-file-upload': {
          name: 'Upload support files',
          kind: 'form',
          parent: 'skill-files',
          files: ['src/components/skills/SkillFilesPane.vue'],
          facts: {
            task: 'stage-utf8-support-files',
            saves: 'parent-draft',
          },
          modes: {
            choose: {
              name: 'Choose local text files',
              facts: {
                selects: 'file-picker',
              },
            },
            drop: {
              name: 'Drop local text files',
              facts: {
                selects: 'drop-zone',
              },
            },
          },
        },
        'skill-support-file-remove': {
          name: 'Remove a support file',
          kind: 'dialog',
          parent: 'skill-file-tree',
          files: ['src/components/skills/SkillFilesPane.vue'],
          facts: {
            confirms: 'remove-support-file',
            saves: 'parent-draft',
          },
        },
        'skill-discard': {
          name: 'Discard unsaved skill changes',
          kind: 'dialog',
          parent: 'skill-detail',
          files: ['src/components/skills/SkillsWorkspace.vue', 'src/components/skills/SkillLeaveFlow.vue'],
          facts: {
            confirms: 'discard-draft-before-leaving',
          },
        },
      },
    },
    artifacts: {
      path: '/configuration/artifacts',
      file: 'src/components/artifacts/ArtifactsWorkspace.vue',
      type: 'collection',
      placement: 'workspace',
      regions: {
        'artifact-catalog-prototype': {
    name: 'Artifact catalog prototype', kind: 'collection',
    files: ['prototypes/artifact-catalog/CatalogSurface.vue', 'prototypes/artifact-catalog/ArtifactCatalog.vue'],
    facts: { task: 'browse-sample-artifact-types', data: 'prototype-fixtures', opens: 'artifact-detail-drawer' },
},
        'artifact-catalog-prototype-table': {
          name: 'Artifact catalog prototype table',
          kind: 'table',
          parent: 'artifact-catalog-prototype',
          files: ['prototypes/artifact-catalog/ArtifactCatalog.vue', 'lint/tests/consumer.test.mjs'],
          facts: {
            task: 'compare-sample-artifact-types',
            data: 'prototype-fixtures',
            sorting: 'local-column',
            lintFixture: 'numeric-cell-markers',
            edits: 'local-prototype-state',
          },
          modes: {
    inspect: { name: 'Open an artifact detail view', facts: { rowActivation: 'opens-drawer' } },
    availability: { name: 'Change sample availability', facts: { confirms: 'availability-change' } },
},
        },
        'artifact-catalog-prototype-tabs': {
    name: 'Artifact catalog prototype tabs', kind: 'tab', parent: 'artifact-catalog-prototype',
    files: ['prototypes/artifact-catalog/CatalogSurface.vue', 'prototypes/artifact-catalog/ArtifactDrawer.vue'],
    modes: {
        group: { name: 'Switch artifact display groups', facts: { tabset: 'inline-panel-all' } },
        detail: { name: 'Switch artifact detail sections', facts: { tabset: 'details-agent-instructions' } },
    },
},
        'artifact-catalog-prototype-create-form': {
          name: 'Create sample artifact form',
          kind: 'form',
          parent: 'artifact-catalog-prototype',
          files: ['prototypes/artifact-catalog/CatalogSurface.vue'],
          facts: { task: 'create-sample-artifact', opens: 'dialog', saves: 'prototype-memory' },
          modes: {
    inline: { name: 'Create an inline artifact', facts: { display: 'inline' } },
    panel: { name: 'Create a panel artifact', facts: { display: 'panel' } },
},
        },
        'artifact-availability-dialog': {
    name: 'Change artifact availability', kind: 'dialog', files: ['src/components/artifacts/ArtifactAvailabilityDialog.vue'],
    facts: { task: 'confirm-availability', dismissal: 'header-icon' },
    modes: {
        enable: { name: 'Make artifact available', facts: { operation: 'enable', saves: 'immediately' } },
        disable: { name: 'Make artifact unavailable', facts: { operation: 'disable', saves: 'immediately' } },
    },
},
        'object-detail-prototype-list': {
          name: 'Object details prototype list',
          kind: 'collection',
          files: ['prototypes/object-detail-drawers/DrawerPrototype.vue'],
          facts: {
            scope: 'prototype',
            opens: 'drawer',
          },
        },
        'object-detail-prototype-drawer': {
          name: 'Object details prototype drawer',
          kind: 'drawer',
          parent: 'object-detail-prototype-list',
          files: ['prototypes/object-detail-drawers/ObjectDetailDrawer.vue', 'prototypes/object-detail-drawers/ObjectInformation.vue'],
          modes: {
            read: {
              name: 'Read saved details',
              facts: {
                fields: 'natural-content-height',
              },
            },
            edit: {
              name: 'Edit details',
              facts: {
                fields: 'control-height',
                saves: 'parent-draft',
              },
            },
            preview: { name: 'Launch a file or artifact preview', facts: { placement: 'drawer-sibling' } },
          },
        },
        'object-detail-prototype-form': {
          name: 'Edit object details in the prototype',
          kind: 'form',
          parent: 'object-detail-prototype-drawer',
          files: ['prototypes/object-detail-drawers/ObjectDetailContent.vue'],
          facts: {
            task: 'edit',
            saves: 'parent-draft',
          },
        },
        'artifact-example-table': {
          name: 'Artifact example table',
          kind: 'table',
          files: ['src/components/artifacts/ArtifactTypePreview.vue', 'src/lib/artifact-type-samples.ts',
    'src/lib/mount-artifact-type-sample.ts', 'src/components/chat/LiveChatSurface.vue'],
          facts: {
            placement: 'artifact-preview',
            source: 'sample-artifact',
            edits: 'read-only',
          },
          modes: {
            records: {
              name: 'Browse sample records',
              facts: {
                displays: 'sample-records',
                allows: 'sort',
              },
            },
            dataset: {
              name: 'Browse a sample dataset',
              facts: {
                displays: 'sample-data',
              },
            },
            tasks: {
              name: 'Browse sample tasks',
              facts: {
                displays: 'sample-tasks',
              },
            },
          },
        },
        'artifact-create': createRegion('Describe new artifact', 'dialog', ['src/components/artifacts/ArtifactTypeIntake.vue'], 'authoring-handoff'),
        'artifacts-collection': {
          name: 'Artifacts collection',
          kind: 'collection',
          files: ['src/components/artifacts/ArtifactTypesCollection.vue'],
          facts: {
            opens: 'drawer',
          },
        },
        'artifact-type-detail': {
          name: 'Artifact type detail',
          kind: 'drawer',
          parent: 'artifacts-collection',
          files: ['src/components/artifacts/ArtifactTypeDetails.vue', 'src/components/artifacts/ArtifactsWorkspace.vue',
            'src/components/artifacts/ArtifactDrawerPreview.vue', 'src/components/artifacts/ArtifactTypePreview.vue',
            'src/components/item-detail/ItemDetailInformation.vue'],
          facts: { presentation: 'companion', metadataHeading: 'details' },
          modes: {
            display: {
              name: 'Inspect artifact description, preview, and details',
              facts: {
                layout: 'split-region',
                preview: 'main-region',
                rail: 'stacked-information-list',
              },
            },
            edit: {
              name: 'Edit artifact details',
              facts: {
                saves: 'itself',
                exit: 'done-editing-header-action-when-clean',
              },
            },
          },
        },
        'artifact-drawer-preview': {
          name: 'Artifact drawer preview',
          kind: 'panel',
          parent: 'artifact-type-detail',
          files: ['src/components/artifacts/ArtifactDrawerPreview.vue'],
          facts: { placement: 'main-region' },
          modes: {
            inline: { name: 'Preview an inline artifact', facts: { display: 'inline' } },
            open: { name: 'Preview a panel artifact', facts: { display: 'panel', dismissal: 'reveals-artifact-card' } },
            closed: { name: 'Reopen the panel from the artifact card', facts: { opens: 'artifact-panel' } },
          },
        },
        'artifact-discard-draft': {
          name: 'Discard artifact draft',
          kind: 'dialog',
          files: ['src/components/artifacts/ArtifactLeaveDialog.vue', 'src/components/artifacts/ArtifactsWorkspace.vue'],
          facts: {
            guards: 'dirty-draft',
          },
          modes: {
            create: {
              name: 'Discard artifact creation',
              facts: {
                task: 'create',
              },
            },
            edit: {
              name: 'Discard artifact edits',
              facts: {
                task: 'edit',
              },
            },
          },
        },
        'artifact-catalog-prototype-collection': {
    name: 'Artifact catalog prototype collection', kind: 'collection',
    files: ['prototypes/artifact-catalog/ArtifactCatalog.vue'],
    facts: { scope: 'prototype', opens: 'drawer', data: 'sample-records' },
    modes: {
        all: { name: 'Browse all artifact types', facts: { search: 'text', filters: 'display-source-availability' } },
        grouped: { name: 'Browse artifacts by display mode', facts: { filters: 'inline-or-panel' } },
    },
},
        'artifact-catalog-prototype-group-tabs': {
    name: 'Artifact display-mode tabs', kind: 'tab', parent: 'artifact-catalog-prototype-collection',
    files: ['prototypes/artifact-catalog/CatalogSurface.vue'],
    modes: {
        all: { name: 'Show all artifact types', facts: { filter: 'none' } },
        inline: { name: 'Show inline artifacts', facts: { filter: 'inline' } },
        panel: { name: 'Show panel artifacts', facts: { filter: 'panel' } },
    },
},
        'artifact-catalog-prototype-create-dialog': {
    name: 'Create sample artifact', kind: 'dialog',
    files: ['prototypes/artifact-catalog/CatalogSurface.vue'],
    facts: { task: 'create', saves: 'local-prototype-state' },
},
        'artifact-catalog-prototype-detail-drawer': {
    name: 'Artifact catalog prototype details', kind: 'drawer', parent: 'artifact-catalog-prototype-collection',
    files: ['prototypes/artifact-catalog/ArtifactDrawer.vue'],
    facts: { scope: 'prototype' },
    modes: {
        details: { name: 'Inspect artifact details and preview', facts: { content: 'metadata', preview: 'drawer-sibling' } },
        instructions: { name: 'Read agent instructions', facts: { content: 'saved-instructions' } },
        edit: { name: 'Edit artifact settings', facts: { task: 'edit', saves: 'itself', data: 'sample-records' } },
    },
},
        'artifact-catalog-prototype-detail-tabs': {
    name: 'Artifact detail tabs', kind: 'tab', parent: 'artifact-catalog-prototype-detail-drawer',
    files: ['prototypes/artifact-catalog/ArtifactDrawer.vue'],
    modes: {
        details: { name: 'Details', facts: { content: 'metadata', preview: 'drawer-sibling' } },
        instructions: { name: 'Agent instructions', facts: { content: 'saved-instructions' } },
    },
},
        'artifact-catalog-prototype-preview': {
    name: 'Artifact chat preview', kind: 'panel', parent: 'artifact-catalog-prototype-detail-drawer',
    files: ['prototypes/artifact-catalog/ArtifactDrawer.vue', 'src/components/artifacts/ArtifactDrawerPreview.vue'],
    facts: { placement: 'drawer-sibling', task: 'inspect-example', data: 'sample-records' },
    modes: {
        inline: { name: 'Preview an inline artifact', facts: { display: 'inline' } },
        panel: { name: 'Preview an open artifact panel', facts: { display: 'panel' } },
        item: { name: 'Reopen a panel from its chat item', facts: { display: 'chat-item', opens: 'panel' } },
    },
},
        'artifact-catalog-prototype-edit-form': {
    name: 'Artifact settings', kind: 'form', parent: 'artifact-catalog-prototype-detail-drawer',
    files: ['prototypes/artifact-catalog/ArtifactEditForm.vue', 'prototypes/artifact-catalog/artifact-edit-settings.ts',
        'src/components/settings/DrawerSaveViewport.vue', 'src/components/settings/UnsavedChangesFooter.vue'],
    facts: { task: 'edit', placement: 'drawer', saves: 'itself', data: 'sample-records' },
    modes: {
        availability: { name: 'Change artifact availability', facts: { fields: 'availability' } },
        tag: { name: 'Edit a tag-based artifact', facts: { fields: 'availability-definition-instructions' } },
        legacy: { name: 'Edit a legacy custom artifact', facts: { fields: 'availability-name-description' } },
        mdx: { name: 'Edit an MDX artifact', facts: { fields: 'availability-name-description-renderer-example' } },
    },
},
        'artifact-catalog-prototype-discard-edits': {
    name: 'Discard sample artifact edits', kind: 'dialog', parent: 'artifact-catalog-prototype-detail-drawer',
    files: ['prototypes/artifact-catalog/ArtifactDrawer.vue', 'src/components/artifacts/ArtifactLeaveDialog.vue'],
    facts: { task: 'discard', guards: 'dirty-draft' },
    modes: {
        details: { name: 'Return to artifact details', facts: { destination: 'details' } },
        close: { name: 'Close artifact details', facts: { destination: 'catalog' } },
    },
},
      },
    },
    guardrails: {
      path: '/configuration/guardrails',
      file: 'src/components/guardrails/GuardrailsPage.vue',
      type: 'collection',
      placement: 'workspace',
      regions: {
        'guardrails-collection': {
          name: 'Guardrails collection',
          kind: 'collection',
          files: ['src/components/guardrails/GuardrailsCatalog.vue'],
          facts: {
            opens: 'drawer',
            primaryAction: 'create-guardrail',
            toggle: 'optimistic',
            rejection: 'restore-confirmed-value',
            unconfirmed: 'check-saved-state',
          },
          modes: {
            tenant: { name: 'Change tenant guardrail enablement', facts: { writes: 'tenant-default' } },
            scoped: { name: 'Change guardrail availability in a scope', facts: { writes: 'scope-binding', reset: 'inherit-availability' } },
          },
        },
        'guardrail-create': {
          name: 'Create guardrail',
          kind: 'form',
          parent: 'guardrails-collection',
          files: ['src/components/guardrails/GuardrailCreatePanel.vue', 'src/components/guardrails/GuardrailConfiguration.vue', 'src/components/CreateDrawer.vue', 'src/components/agents/AgentsWorkspace.vue',
    'src/composables/useGuardrailsWorkspace.ts', 'src/lib/sdk-guardrails-repository.ts', 'src/lib/demo-guardrails-repository.ts'],
          facts: {
            task: 'create',
            saves: 'itself',
            launcher: 'collection-primary-action',
            opens: 'drawer',
            dismissControl: 'header-close',
            nativeForm: 'single',
            cardLayout: 'stacked',
            fieldAlignment: 'shared-settings',
            controlWidths: 'by-type',
            horizontalMinWidth: '30rem',
          },
          modes: {
            create: {
              name: 'Create a workspace LLM guardrail',
              facts: {
                source: 'custom',
                evaluator: 'llm',
              },
            },
            retry: {
              name: 'Retry a rejected guardrail creation',
              facts: {
                saveOutcome: 'error-recovery',
              },
            },
          },
        },
        'guardrail-create-details': {
          name: 'Guardrail details', kind: 'settings-section', parent: 'guardrail-create',
          files: ['src/components/guardrails/GuardrailCreatePanel.vue'],
          facts: { presentation: 'card', fields: 'name-and-description' },
        },
        'guardrail-create-timing': {
          name: 'When it runs', kind: 'settings-section', parent: 'guardrail-create',
          files: ['src/components/guardrails/GuardrailCreatePanel.vue'],
          facts: { presentation: 'card', fields: 'stage-mode-cadence-and-interval', choiceControl: 'select' },
        },
        'guardrail-create-evaluation': {
          name: 'Evaluation', kind: 'settings-section', parent: 'guardrail-create',
          files: ['src/components/guardrails/GuardrailCreatePanel.vue', 'src/components/guardrails/GuardrailConfiguration.vue'],
          facts: { presentation: 'card', multilineFields: 'stacked-full-width', rowDividers: 'settings-rows' },
          modes: {
            prompt: { name: 'Evaluate prompts', facts: { failureMessage: 'visible' } },
            'response-background': {
              name: 'Evaluate responses in the background',
              facts: { failureMessage: 'hidden', onViolation: 'user-selects', choiceControl: 'select' },
            },
            'response-blocking': {
              name: 'Evaluate responses in blocking mode',
              facts: { failureMessage: 'visible', onViolation: 'user-selects', choiceControl: 'select' },
            },
          },
        },
        'guardrail-detail': {
          name: 'Guardrail detail',
          kind: 'drawer',
          parent: 'guardrails-collection',
          files: ['src/components/guardrails/GuardrailDetailsPanel.vue', 'src/components/guardrails/GuardrailConfiguration.vue',
    'src/components/item-detail/ItemDetailLayout.vue', 'src/components/item-detail/ItemDetailInformation.vue'],
          facts: { presentation: 'companion', metadataHeading: 'details' },
          modes: {
            display: {
              name: 'Guardrail with configuration',
              facts: {

              },
            },
            edit: {
              name: 'Edit guardrail configuration',
              facts: {
                saves: 'itself',
                exit: 'done-editing-header-action',
                settingsActions: 'standalone',
                settingsActionPlacement: 'section-trailing',
              },
            },
          },
        },
        'guardrail-configuration-form': {
          name: 'Guardrail configuration', kind: 'form', parent: 'guardrail-detail',
          files: ['src/components/guardrails/GuardrailDetailsPanel.vue', 'src/components/guardrails/GuardrailConfiguration.vue', 'src/lib/guardrail-validation.ts'],
          facts: { horizontalMinWidth: '30rem', fieldAlignment: 'shared-settings', failureMessageLayout: 'stacked-full-width' },
          modes: {
            display: { name: 'Read saved settings', facts: { task: 'inspect', saves: 'none', presentation: 'plain' } },
            edit: { name: 'Edit guardrail settings', facts: { task: 'edit', saves: 'parent-draft', controlWidths: 'by-type', presentation: 'card', rowDividers: 'settings-rows' } },
          },
        },
      },
    },
    topics: {
      path: '/configuration/topics',
      file: 'src/components/topics/TopicsPage.vue',
      type: 'tabbed',
      placement: 'workspace',
      tabs: {
        catalog: {
          label: 'Catalog',
          type: 'collection',
          reviewPath: '/configuration/topics',
        },
        configuration: {
          label: 'Configuration',
          type: 'report',
          reviewPath: '/configuration/topics#configuration',
        },
      },
      regions: {
        'topics-tabs': {
          name: 'Topics sections',
          kind: 'tab',
          files: ['src/components/topics/TopicsPage.vue'],
          facts: {
            scope: 'tenant',
            defaultTab: 'catalog',
            retains: 'tagging-draft',
          },
          modes: {
            catalog: {
              name: 'Catalog',
              facts: {
                task: 'manage-topics',
              },
            },
            configuration: {
              name: 'Configuration',
              facts: {
                task: 'monitor-and-configure-tagging',
              },
            },
          },
        },
        'tagging-settings': {
          name: 'Conversation tagging',
          kind: 'form',
          parent: 'topics-tabs',
          files: ['src/components/topics/TopicsPage.vue'],
          facts: {
            controlWidths: 'by-type',
            scope: 'tenant',
            task: 'edit',
            saves: 'itself',
            presentation: 'card',
            fieldLayout: 'horizontal',
          },
        },
        'topics-tagging-model': {
          name: 'Tagging model',
          kind: 'form',
          parent: 'topics-tabs',
          files: ['src/components/topics/TaggingModelForm.vue'],
          facts: {
            controlWidths: 'by-type',
            scope: 'tenant',
            placement: 'settings-card',
            modelOptions: 'grouped-by-provider',
            fieldLayout: 'horizontal',
          },
          modes: {
            edit: {
              name: 'Edit tagging model',
              facts: {
                task: 'edit',
                saves: 'itself',
              },
            },
            recovery: {
              name: 'Check saved tagging model',
              facts: {
                task: 'confirm-save',
                saves: 'none',
              },
            },
          },
        },
        'topics-save-recovery': {
          name: 'Check saved Topics changes',
          kind: 'actions',
          parent: 'topics-tabs',
          files: ['src/components/topics/TopicsPage.vue'],
          facts: {
            task: 'confirm-save',
            saves: 'none',
            placement: 'shared-page-controls',
          },
          modes: {
            settings: {
              name: 'Check saved tagging settings',
              facts: {
                returnsTo: 'configuration',
              },
            },
            topic: {
              name: 'Check saved topic changes',
              facts: {
                returnsTo: 'catalog',
              },
            },
          },
        },
        'topic-catalog': {
          name: 'Topic catalog',
          kind: 'table',
          parent: 'topics-tabs',
          files: ['src/components/topics/TopicCatalog.vue'],
          facts: {
            scope: 'tenant',
            opens: 'dialog',
          },
          modes: {
            editable: {
              name: 'Active and archived topics',
              facts: {
                rowActivation: 'opens-editor',
              },
            },
            reserved: {
              name: 'Reserved Other topic',
              facts: {
                rowActivation: 'none',
              },
            },
          },
        },
        'topic-editor': {
          name: 'Topic editor',
          kind: 'dialog',
          parent: 'topic-catalog',
          files: ['src/components/topics/TopicEditor.vue', 'src/components/CreateDialog.vue'],
          modes: {
            create: {
              name: 'Create topic',
              facts: {
                task: 'create',
                saves: 'itself',
                dismissal: 'confirm-if-dirty',
                closeControl: 'header-icon',
                returnFocus: 'launcher',
              },
            },
            edit: {
              name: 'Edit topic',
              facts: {
                task: 'edit',
                saves: 'itself',
              },
            },
            archive: {
              name: 'Archive active topic',
              facts: {
                task: 'archive',
                saves: 'itself',
              },
            },
            restore: {
              name: 'Restore archived topic',
              facts: {
                task: 'restore',
                saves: 'itself',
              },
            },
          },
        },
        'topic-discard': {
          name: 'Discard new topic',
          kind: 'dialog',
          parent: 'topic-editor',
          files: ['src/components/topics/TopicEditor.vue'],
          facts: {
            task: 'confirm-discard',
            saves: 'none',
            source: 'dirty-create-draft',
            cancel: 'keep-draft',
          },
        },
        'topic-definition': {
          name: 'Topic details form',
          kind: 'form',
          parent: 'topic-editor',
          files: ['src/components/topics/TopicEditor.vue', 'src/components/topics/TopicColorPicker.vue'],
          modes: {
            create: {
              name: 'New topic fields',
              facts: {
                task: 'create',
                saves: 'itself',
              },
            },
            edit: {
              name: 'Existing topic fields',
              facts: {
                task: 'edit',
                saves: 'itself',
              },
            },
          },
        },
      },
    },
    mentions: {
      path: '/configuration/mentions',
      file: 'src/components/mentions/MentionsWorkspace.vue',
      type: 'collection',
      placement: 'workspace',
      regions: {
        'mention-details-drawer': {
          name: 'Mention details drawer',
          kind: 'drawer',
          files: ['src/components/mentions/MentionDetailsPanel.vue', 'src/components/mentions/MentionEditor.vue', 'src/components/mentions/MentionInlinePreview.vue', 'src/components/mentions/MentionSearchTest.vue'],
          facts: {
            task: 'inspect-mention',
            opens: 'collection-row',
            dismissal: 'returns-to-opener',
            detailsHeading: 'details',
            actions: 'edit-test-delete-in-header',
            editWidth: 'stable',
          },
          modes: {
            overview: {
              name: 'Preview a mention as an inline citation in a mock agent conversation',
              facts: {
                layout: 'native-chat-with-inline-mention-citation-and-fixed-rail',
                citationPreview: 'hover-and-focus',
                editAction: 'header',
                preview: 'centered-150px-light-gray',
                citation: 'inline-mention',
                popover: 'hover-and-keyboard-focus',
              },
            },
            edit: {
              name: 'Edit mention settings',
              facts: {
                saves: 'itself',
                exit: 'done-editing-header-action-when-clean',
                layout: 'single-region',
              },
            },
            testing: { name: 'Open mention search testing in a split panel from the drawer header', facts: { layout: 'acorn-split-layout-with-test-panel', dismissal: 'close-returns-focus' } },
            test: { name: 'Test a mention in a split companion', facts: { layout: 'split-search-companion', focusReturn: 'test-button', splitPurpose: 'search-while-viewing-definition' } },
          },
        },
        'mention-delete-dialog': {
    name: 'Delete mention type', kind: 'dialog', files: ['src/components/mentions/MentionDeleteConfirmation.vue'],
    facts: { task: 'confirm-delete', dismissal: 'header-icon' },
},
        'mention-create': {
          ...createRegion('Create mention type', 'drawer', ['src/components/mentions/MentionCreatePanel.vue', 'src/components/mentions/MentionDraftFields.vue']),
          facts: { actionSurface: 'task', task: 'create', saves: 'itself', dismissal: 'header-icon', primaryAction: 'footer' },
          modes: {
            editing: { name: 'Edit a new mention type', facts: { dismissal: 'guarded-if-dirty' } },
            saving: { name: 'Wait for mention creation', facts: { dismissal: 'disabled' } },
            reconciliation: { name: 'Verify an unconfirmed mention', facts: { dismissal: 'disabled', recovery: 'readback' } },
          },
        },
        'mention-discard-draft': {
          name: 'Discard mention draft',
          kind: 'dialog',
          files: ['src/components/mentions/MentionsWorkspace.vue'],
          facts: {
            guards: 'dirty-draft',
          },
          modes: {
            create: {
              name: 'Discard new mention',
              facts: {
                task: 'create',
              },
            },
            edit: {
              name: 'Discard mention edits',
              facts: {
                task: 'edit',
              },
            },
          },
        },
        'mention-type-list': {
    name: 'Mention types collection', kind: 'collection',
    files: ['src/components/mentions/MentionTypesCollection.vue'],
    facts: { task: 'browse-mention-definitions' },
    modes: {
        browse: { name: 'Browse all mention types', facts: { filter: 'none' } },
        search: { name: 'Filter mention types', facts: { filter: 'query', keepsQueryOnClose: 'preserved' } },
    },
},
        'mention-type-table': {
    name: 'Mention types table', kind: 'table', parent: 'mention-type-list',
    files: ['src/components/mentions/MentionTypesCollection.vue'],
    facts: { narrowOverflow: 'local-scroll' },
    modes: {
        inspect: { name: 'Open mention details', facts: { rowAction: 'opens-detail-drawer' } },
        sort: { name: 'Sort mention types', facts: { action: 'sorts-visible-rows' } },
    },
},
        'mention-test-companion': {
    name: 'Mention search test', kind: 'panel', parent: 'mention-details-drawer',
    files: ['src/components/mentions/MentionSearchTest.vue', 'src/components/DrawerCompanionPanel.vue'],
    facts: { placement: 'drawer-sibling', dismissal: 'cancels-pending-search-and-returns-to-test-button' },
},
      },
      shared: [{
        id: 'drawer-main-rail', name: 'Variable main content with fixed-width drawer details rail', kind: 'drawer-layout',
        files: ['src/components/DrawerMainRail.vue'], consumers: ['mention-details-drawer'],
    }],
    },
    cost: {
      path: '/configuration/cost',
      file: 'src/components/cost/CostOwner.vue',
      type: 'tabbed',
      placement: 'workspace',
      regions: {
        'cost-report-tabs': {
          name: 'Cost report tabs',
          kind: 'tab',
          files: ['src/components/cost/CostOwner.vue'],
          facts: {
            task: 'switch-reports',
            rangePlacement: 'tabs-row',
          },
          modes: {
            reports: {
              name: 'Overview, Breakdown and Caching with range selection',
              facts: {
                range: 'selected-period',
              },
            },
            budget: {
              name: 'Budget for the calendar month',
              facts: {
                range: 'calendar-month',
                rangeControl: 'hidden',
              },
            },
            'nested-caching': {
              name: 'Caching with scoped results in a nested Standalone scope',
              facts: {
                range: 'selected-period',
              },
            },
            'caching-requires-tenant': {
              name: 'Caching unavailable in a nested Standalone scope',
              facts: {
                rangeControl: 'hidden',
              },
            },
          },
        },
        'cost-range': {
          name: 'Cost range',
          kind: 'form',
          parent: 'cost-report-tabs',
          files: ['src/components/cost/CostRangeControl.vue'],
          facts: {
            task: 'filter',
            scope: 'overview-breakdown-caching',
            scopedCachingPeriods: '7d-30d-90d-all',
            applies: 'immediately',
            placement: 'header-control-row',
            scopeDescription: 'accessible-only',
          },
        },
      },
      tabs: {
        overview: {
          label: 'Overview',
          type: 'report',
          reviewPath: '/configuration/cost#overview',
          reviewScope: 'Recorded spending and trends for the selected range.',
          regions: {
            'cost-child-scopes': {
              name: 'Cost by child scope', kind: 'table', parent: 'cost-report-tabs',
              files: ['src/components/reports/ChildScopeReport.vue'],
              facts: { task: 'compare-child-costs', opens: 'drawer', period: 'range-and-calendar-month' },
              modes: {
                ...responsiveTableModes,
                parent: { name: 'Compare direct child scopes', facts: { visibility: 'has-reportable-children' } },
                leaf: { name: 'Cost at leaf scope', facts: { visibility: 'hidden' } },
                unavailable: { name: 'Child scopes without scoped Cost reporting', facts: { data: 'unavailable' } },
              },
            },
            'cost-child-scope-detail': {
              name: 'Child scope cost details', kind: 'drawer', parent: 'cost-child-scopes',
              files: ['src/components/reports/ChildScopeReport.vue', 'src/components/CollectionDetailDrawer.vue'],
              facts: { task: 'inspect-child-cost', access: 'read-only', opens: 'collection-row', period: 'range-and-calendar-month' },
              modes: {
                report: { name: 'Inspect scoped spending and funding', facts: { data: 'scoped' } },
                unavailable: { name: 'Show unavailable child reporting', facts: { data: 'unavailable' } },
              },
            },
            'cost-selected-range-totals': {
              name: 'Selected range totals',
              kind: 'metric-group',
              parent: 'cost-report-tabs',
              files: ['src/components/cost/CostOverview.vue', 'src/components/reports/MetricCard.vue'],
              facts: { task: 'compare-spend-and-usage', period: 'cost-range', responsiveness: 'container-width', opens: 'cost-metric-details' },
              modes: {
                cards: { name: 'Read selected range totals and sparklines', facts: { presentation: 'metric-card-grid', trend: 'sparkline-and-comparison-or-summary' } },
                rows: { name: 'Read selected range totals in rows', facts: { presentation: 'metric-list', trend: 'comparison-or-summary' } },
              },
            },
            'cost-metric-details': {
              name: 'Cost metric details', kind: 'drawer', parent: 'cost-selected-range-totals',
              files: ['src/components/cost/CostMetricDetails.vue', 'src/components/CollectionDetailDrawer.vue'],
              facts: { task: 'inspect-metric-trend', access: 'read-only', dismissal: 'returns-focus' },
              modes: {
                totals: { name: 'Inspect a selected-range total and its daily trend', facts: { data: 'cost-summary', trend: 'daily' } },
                'without-trend': { name: 'Inspect a selected-range total without a trend', facts: { data: 'cost-summary', trend: 'unavailable' } },
              },
            },
            'cost-daily-spend-chart': {
              name: 'Daily spend',
              kind: 'chart-report',
              parent: 'cost-report-tabs',
              files: ['src/components/cost/CostTrend.vue', 'src/lib/model-chart-colors.ts'],
              facts: { period: 'cost-range' },
              modes: {
                'daily-totals': { name: 'See total spend over time', facts: { colorEncoding: 'single-series', packagePointerInspection: 'nearest-date-by-x' } },
                'stacked-by-model': {
                  name: 'Compare spend by model over time',
                  facts: { chartType: 'stacked-bar', colorEncoding: 'model-shades-by-provider', groupBy: 'provider' },
                },
              },
            },
          },

        },
        budget: {
          label: 'Budget',
          type: 'report',
          reviewPath: '/configuration/cost#budget',
          reviewScope: 'Calendar-month budget use, limits, funding and sharing settings.',
          regions: {
            'cost-monthly-budget-use': {
              name: 'Monthly budget use',
              kind: 'metric-group',
              parent: 'cost-report-tabs',
              files: ['src/components/cost/CostBudget.vue', 'src/components/reports/MetricCard.vue'],
              facts: { task: 'inspect-monthly-budget-use', period: 'calendar-month' },
              modes: {
                capped: { name: 'Review spend against the monthly cap', facts: { presentation: 'metric-tile', chart: 'donut' } },
                uncapped: { name: 'Review recorded spend without a monthly cap', facts: { presentation: 'metric-tile', chart: 'none' } },
                unavailable: { name: 'Wait for or see unavailable monthly spend', facts: { presentation: 'status' } },
              },
            },
            'cost-monthly-cap-form': { name: 'Monthly budget cap', kind: 'form', files: ['src/components/cost/CostBudget.vue'], facts: { task: 'edit', saves: 'itself' } },
            'cost-account-default-form': { name: 'Default budget for each account', kind: 'form', files: ['src/components/cost/CostAccountDefault.vue'], facts: { task: 'edit', saves: 'itself' } },
            'cost-user-budgets': { name: 'Current month’s budgets by user', kind: 'table', parent: 'cost-report-tabs', files: ['src/components/cost/CostBudgetUsers.vue', 'src/components/cost/CostUserTable.vue'], facts: { range: 'calendar-month', sorting: 'columns', task: 'edit-monthly-cap' }, modes: responsiveTableModes },
            'cost-user-cap-form': { name: 'Per-user monthly cap', kind: 'form', parent: 'cost-user-budgets', files: ['src/components/cost/CostUserBudget.vue'], facts: { task: 'edit', saves: 'itself' }, modes: { inline: { name: 'Edit a cap in the user row', facts: { placement: 'inline' } }, dialog: { name: 'Edit a cap in a dialog', facts: { placement: 'dialog' } } } },
          },
          settings: {
            'monthly-cap': { label: 'Budget settings · Monthly cap', file: 'src/components/cost/CostBudget.vue', reviewScope: 'Open Monthly cap. Check the effective funding scope and current-month period, draft validation and Check saved budget.' },
            'budget-sharing': { label: 'Budget sharing', file: 'src/components/cost/CostPartition.vue', reviewScope: 'Where available, check the funding scope, save confirmation and recovery for budget sharing.' },
            'account-default': { label: 'Default budget for each account', file: 'src/components/cost/CostAccountDefault.vue', reviewScope: 'Where available, check who inherits the default and its independent validation, save and recovery.' },
            'user-monthly-cap': { label: 'Per-user monthly cap', file: 'src/components/cost/CostUserBudget.vue', reviewScope: 'Where available, open the cap editor for a specific user and include the inline or dialog placement, inherited default and recovery.' },
          },
        },
        breakdown: {
          label: 'Breakdown',
          type: 'report',
          reviewPath: '/configuration/cost#breakdown',
          reviewScope: 'Spending breakdowns and requests for the selected range.',
          regions: {
            'cost-user-model-details': {
              name: 'User usage details',
              kind: 'dialog',
              files: ['src/components/cost/CostUserDetail.vue'],
              facts: {
                task: 'inspect-selected-user',
                period: 'cost-range',
                access: 'read-only',
                dismissal: 'returns-focus',
              },
              modes: {
                models: {
                  name: 'Inspect and sort model costs',
                  facts: {
                    displays: 'models-and-costs',
                  },
                },
                recovery: {
                  name: 'Retry user details',
                  facts: {
                    task: 'retry-read',
                  },
                },
              },
            },
            'cost-breakdown-report': {
              name: 'Cost breakdown',
              kind: 'report',
              parent: 'cost-report-tabs',
              files: ['src/components/cost/CostBreakdown.vue', 'src/lib/cost.ts', 'src/lib/sdk-cost-owner-repository.ts'],
              facts: {
                rangeScope: 'page',
                tables: 'read-only-sortable',
              },
            },
            'cost-breakdown-model-chart': {
              name: 'Cost by model',
              kind: 'chart-report',
              parent: 'cost-breakdown-report',
              files: ['src/components/cost/CostBreakdown.vue', 'src/lib/cost-breakdown.ts', 'src/lib/model-chart-colors.ts'],
              facts: { chartType: 'donut', colorEncoding: 'model-shades-by-provider', groupBy: 'provider', period: 'cost-range' },
            },
            'cost-breakdown-agent-chart': {
              name: 'Cost by agent',
              kind: 'chart-report',
              parent: 'cost-breakdown-report',
              files: ['src/components/cost/CostBreakdown.vue', 'src/lib/cost-breakdown.ts'],
              facts: { chartType: 'bar', colorEncoding: 'single-series', period: 'cost-range' },
            },
            'cost-account-rollup-table': {
              name: 'Account cost rollup',
              kind: 'table',
              parent: 'cost-breakdown-report',
              files: ['src/components/cost/CostReporting.vue'],
              facts: {
                range: 'selected',
                access: 'read-only',
                sorting: 'columns',
                pagination: 'local',
              },
              modes: {
                ...responsiveTableModes,
                portfolio: {
                  name: 'Compare costs across accounts',
                  facts: {
                    component: 'data-table',
                    renderedFor: 'portfolio-or-hq-pool',
                  },
                },
                account: {
                  name: 'Show direct account reporting without an account table',
                  facts: {
                    renderedFor: 'selected-account',
                  },
                },
              },
            },
            'cost-user-usage': {
              name: 'User costs',
              kind: 'table',
              parent: 'cost-breakdown-report',
              files: ['src/components/cost/CostUserTable.vue'],
              facts: {
                range: 'page',
                access: 'read-only',
                sorting: 'columns',
              },
              modes: responsiveTableModes,
            },

          },
        },
        caching: {
          label: 'Caching',
          type: 'report',
          reviewPath: '/configuration/cost#caching',
          reviewScope: 'Prompt cache efficiency, daily token charts, model efficiency, and feedback when the selected scope has no caching report.',
          regions: {
            'cost-caching-tab': {
              name: 'Caching',
              kind: 'tab',
              files: ['src/components/cost/CostCaching.vue'],
              facts: {
                task: 'inspect',
                access: 'read-only',
                lostFocusReturnsTo: 'report-heading',
              },
              modes: {
                report: {
                  name: 'Read caching report',
                  facts: {
                    range: 'selected',
                    scope: 'supported',
                  },
                },
                'scoped-coverage': {
                  name: 'Read scoped caching with coverage dates',
                  facts: {
                    range: 'selected',
                    scope: 'selected',
                  },
                },
                'summary-fallback': {
                  name: 'Read the existing Cost summary when scoped coverage is undeclared or Core lacks the route',
                  facts: { range: 'selected', scope: 'summary' },
                },
                'tenant-level-required': {
                  name: 'Choose Tenant level for Standalone caching',
                  facts: { state: 'unavailable', range: 'hidden', scope: 'nested-standalone' },
                },
                'coverage-refreshing': {
                  name: 'Retry while caching data refreshes',
                  facts: { state: 'error', scope: 'selected' },
                },
                'not-recorded': {
                  name: 'Explain missing scope coverage',
                  facts: {
                    state: 'unavailable',
                    range: 'hidden',
                    scope: 'selected',
                  },
                },
              },
            },
            'cost-caching-chart-views': {
              name: 'Daily token reports',
              kind: 'tab',
              parent: 'cost-caching-tab',
              files: ['src/components/cost/CostCachingChart.vue'],
              modes: {
                chart: {
                  name: 'Inspect daily token chart',
                  facts: {
                    task: 'inspect',
                    view: 'chart',
                  },
                },
                table: {
                  name: 'Read exact daily token counts',
                  facts: {
                    task: 'inspect',
                    view: 'table',
                  },
                },
              },
            },
            'cost-caching-chart-values': {
              name: 'Daily token values',
              kind: 'table',
              parent: 'cost-caching-chart-views',
              files: ['src/components/cost/CostChartValues.vue'],
              facts: {
                task: 'inspect',
                access: 'read-only',
              },
              modes: responsiveTableModes,
            },
            'cost-caching-models': {
              name: 'Model efficiency',
              kind: 'table',
              parent: 'cost-caching-tab',
              files: ['src/components/cost/CostCachingModels.vue'],
              facts: {
                task: 'compare',
                access: 'read-only',
                sorting: 'columns',
                pagination: 'local',
              },
              modes: responsiveTableModes,
            },
          },
        },
      },
    },
    usage: {
      path: '/configuration/usage',
      file: 'src/components/usage/UsageWorkspace.vue',
      type: 'tabbed',
      placement: 'workspace',
      regions: {
        'usage-shell': {
          name: 'Usage heading, tabs, and range',
          kind: 'tabbed-page',
          files: ['src/components/usage/UsageWorkspace.vue', 'src/lib/usage-read.ts'],
          facts: {
            rangeScope: 'all-report-tabs',
            rangePlacement: 'tabs-row',
            tabSize: 'medium',
            readScope: 'shared',
            refresh: 'retains-results',
          },
          modes: {
            'initial-load': { name: 'Initial load or retry without results', facts: { feedback: 'view-result-spinner' } },
            'range-change': { name: 'Range change with previous results', facts: { feedback: 'labeled-spinner', displayedRange: 'previous', controlRange: 'pending' } },
            'background-refresh': { name: 'Background refresh for the displayed range', facts: { feedback: 'silent', displayedRange: 'selected' } },
          },
        },
      },
      tabs: {
        overview: {
          label: 'Overview',
          type: 'report',
          reviewPath: '/configuration/usage?tab=overview',
          regions: {
            'usage-child-scopes': {
              name: 'Usage by child scope', kind: 'table', parent: 'usage-shell',
              files: ['src/components/reports/ChildScopeReport.vue'],
              facts: { task: 'compare-child-usage', opens: 'drawer', period: 'usage-range' },
              modes: {
                ...responsiveTableModes,
                parent: { name: 'Compare direct child scopes', facts: { visibility: 'has-reportable-children' } },
                leaf: { name: 'Usage at leaf scope', facts: { visibility: 'hidden' } },
                unavailable: { name: 'Child scopes without scoped Usage reporting', facts: { data: 'unavailable' } },
              },
            },
            'usage-child-scope-detail': {
              name: 'Child scope usage details', kind: 'drawer', parent: 'usage-child-scopes',
              files: ['src/components/reports/ChildScopeReport.vue', 'src/components/CollectionDetailDrawer.vue'],
              facts: { task: 'inspect-child-usage', access: 'read-only', opens: 'collection-row', period: 'usage-range' },
              modes: {
                report: { name: 'Inspect scoped request and conversation activity', facts: { data: 'scoped' } },
                unavailable: { name: 'Show unavailable child reporting', facts: { data: 'unavailable' } },
              },
            },
            'usage-overview-report': {
              name: 'Overview report',
              kind: 'report',
              parent: 'usage-shell',
              files: ['src/components/usage/UsageOverview.vue'],
              facts: {
                headings: 'card-titles',
              },
            },
            'usage-overview-headline-metrics': {
              name: 'Usage totals',
              kind: 'metric-group',
              parent: 'usage-overview-report',
              files: ['src/components/usage/UsageOverview.vue'],
              facts: {
                period: 'usage-range',
                data: 'usage-totals',
                presentation: 'standalone-cards',
                comparison: 'loads-after-metrics',
                metricSet: 'requests-users-tokens-success',
              },
            },
            'usage-overview-requests': {
              name: 'Requests over time',
              kind: 'chart-report',
              parent: 'usage-overview-report',
              files: ['src/components/usage/UsageOverview.vue'],
              facts: {
                period: 'usage-range',
                series: 'single',
                bucket: 'day',
                dateLabels: 'short-month-day',
                legend: 'none',
                displayControls: 'card-header-menu',
                emptyScope: 'card',
              },
              modes: {
                scoped: {
                  name: 'Scoped usage',
                  facts: {
                    chartType: 'bar',
                  },
                },
                package: {
                  name: 'Package usage',
                  facts: {
                    chartType: 'line',
                    pointerInspection: 'nearest-date-by-x',
                  },
                },
              },
            },
            'usage-overview-requests-breakdown': {
              name: 'Requests over time breakdown',
              kind: 'report-table',
              parent: 'usage-overview-requests',
              files: ['src/components/usage/UsageOverview.vue'],
              facts: {
                rowType: 'daily-request-bucket',
                dateLabels: 'short-month-day',
                rowAction: 'none',
                pagination: 'configurable',
                defaultPlacement: 'tabs',
              },
              modes: {
                tabs: {
                  name: 'Chart and table tabs',
                  facts: {
                    placement: 'tabs',
                  },
                },
                disclosure: {
                  name: 'Collapsed disclosure',
                  facts: {
                    placement: 'disclosure',
                  },
                },
                expanded: {
                  name: 'Always visible',
                  facts: {
                    placement: 'expanded',
                  },
                },
              },
            },
          },
        },
        latency: {
          label: 'Latency',
          type: 'report',
          reviewPath: '/configuration/usage?tab=latency',
          regions: {
            'usage-latency-report': {
              name: 'Latency report',
              kind: 'report',
              parent: 'usage-shell',
              files: ['src/components/usage/UsageLatency.vue', 'src/lib/usage-latency.ts'],
              facts: {
                headings: 'sections-and-card-titles',
              },
            },
            'usage-latency-request-metrics': {
              name: 'Request latency',
              kind: 'metric-group',
              parent: 'usage-latency-report',
              files: ['src/components/usage/UsageLatency.vue'],
              facts: {
                period: 'usage-range',
                data: 'request-latency-totals',
                presentation: 'standalone-cards',
                comparison: 'loads-after-metrics',
              },
              modes: {
                scoped: {
                  name: 'Scoped usage',
                  facts: {
                    metricSet: 'request-avg-p50-p95',
                  },
                },
                package: {
                  name: 'Package usage',
                  facts: {
                    metricSet: 'request-avg-p50-p95-tool-p95',
                  },
                },
              },
            },
            'usage-latency-sub-agent-metrics': {
              name: 'Sub-agent latency',
              kind: 'metric-group',
              parent: 'usage-latency-report',
              files: ['src/components/usage/UsageLatency.vue'],
              facts: {
                period: 'usage-range',
                data: 'sub-agent-latency-totals',
                presentation: 'standalone-cards',
                comparison: 'loads-after-metrics',
              },
              modes: {
                scoped: {
                  name: 'Scoped usage',
                  facts: {
                    metricSet: 'sub-agent-timings-and-tools-per-call',
                  },
                },
                package: {
                  name: 'Package usage',
                  facts: {
                    metricSet: 'sub-agent-timings',
                  },
                },
              },
            },
            'usage-latency-trend': {
              name: 'Latency over time',
              kind: 'chart-report',
              parent: 'usage-latency-report',
              files: ['src/components/usage/UsageLatency.vue'],
              facts: {
                period: 'usage-range',
                series: 'multiple',
                chartType: 'line',
                unit: 'milliseconds',
                bucket: 'day',
                dateLabels: 'short-month-day',
                axisTicks: 'sampled-dates',
                seriesEncoding: 'distinct-colors-and-line-styles',
                legend: 'plain',
                legendHighlight: 'hover-and-focus',
                pointerInspection: 'nearest-date-by-x',
                emptyScope: 'card',
              },
            },
            'usage-latency-breakdown': {
              name: 'Latency over time breakdown',
              kind: 'report-table',
              parent: 'usage-latency-trend',
              files: ['src/components/usage/UsageLatency.vue'],
              facts: {
                rowType: 'daily-request-latency-bucket',
                dateLabels: 'short-month-day',
                rowAction: 'none',
                pagination: 'when-needed',
                placement: 'disclosure',
              },
            },
          },
        },
        'usage-entities': {
          label: 'Usage entities',
          type: 'report',
          reviewPath: '/configuration/usage?tab=usage-entities',
          regions: {
            'usage-entities-report': {
              name: 'Usage entities breakdowns',
              kind: 'report',
              parent: 'usage-shell',
              files: ['src/components/usage/UsageEntities.vue'],
              facts: {
                period: 'usage-range',
                tables: 'read-only-sortable',
                headings: 'card-titles',
              },
            },
            'usage-entities-model-chart': {
              name: 'Model requests over time',
              kind: 'chart-report',
              parent: 'usage-entities-report',
              files: ['src/components/usage/UsageEntities.vue', 'src/lib/model-chart-colors.ts'],
              facts: {
                period: 'usage-range',
                chartType: 'line',
                colorEncoding: 'model-shades-by-provider',
                groupBy: 'provider',
                bucket: 'day',
                dateLabels: 'utc',
                series: 'top-five-entities',
                pointerInspection: 'nearest-date-by-x',
                fallback: 'combined-total',
                unit: 'requests',
                emptyScope: 'card',
              },
            },
            'usage-entities-sub-agent-chart': {
              name: 'Sub-agent calls over time',
              kind: 'chart-report',
              parent: 'usage-entities-report',
              files: ['src/components/usage/UsageEntities.vue'],
              facts: {
                period: 'usage-range',
                chartType: 'line',
                bucket: 'day',
                dateLabels: 'utc',
                series: 'top-five-entities',
                pointerInspection: 'nearest-date-by-x',
                fallback: 'combined-total',
                unit: 'calls',
                emptyScope: 'card',
              },
            },
            'usage-entities-tool-chart': {
              name: 'Tool calls over time',
              kind: 'chart-report',
              parent: 'usage-entities-report',
              files: ['src/components/usage/UsageEntities.vue'],
              facts: {
                period: 'usage-range',
                chartType: 'line',
                bucket: 'day',
                dateLabels: 'utc',
                series: 'top-five-entities',
                pointerInspection: 'nearest-date-by-x',
                fallback: 'combined-total',
                unit: 'calls',
                emptyScope: 'card',
              },
            },
            'usage-entities-models': {
              name: 'By model',
              kind: 'report-table',
              parent: 'usage-entities-model-chart',
              files: ['src/components/usage/UsageEntities.vue'],
              facts: {
                period: 'usage-range',
                rowType: 'model-usage',
                rowAction: 'open-details',
                sorting: 'local-column',
                placement: 'disclosure',
                columnLayout: 'compact-priority',
                inlineInset: 'report-card-default',
              },
              modes: {
                scoped: {
                  name: 'Scoped usage',
                  facts: {
                    columns: 'model-provider-requests-tokens-success-p95-latency',
                    pagination: 'over-20-rows',
                  },
                },
                package: {
                  name: 'Package usage',
                  facts: {
                    columns: 'model-requests-success-p95',
                    pagination: 'none',
                  },
                },
              },
            },
            'usage-entities-sub-agents': {
              name: 'Sub-agent calls',
              kind: 'report-table',
              parent: 'usage-entities-sub-agent-chart',
              files: ['src/components/usage/UsageEntities.vue'],
              facts: {
                period: 'usage-range',
                rowType: 'sub-agent-calls',
                rowAction: 'open-details',
                sorting: 'local-column',
                placement: 'disclosure',
                columnLayout: 'compact-priority',
                inlineInset: 'report-card-default',
              },
              modes: {
                scoped: {
                  name: 'Scoped usage',
                  facts: {
                    columns: 'sub-agent-calls-with-timing-breakdown',
                    pagination: 'over-20-rows',
                  },
                },
                package: {
                  name: 'Package usage',
                  facts: {
                    columns: 'sub-agent-calls-success-p95',
                    pagination: 'none',
                  },
                },
              },
            },
            'usage-entities-tools': {
              name: 'Tool calls',
              kind: 'report-table',
              parent: 'usage-entities-tool-chart',
              files: ['src/components/usage/UsageEntities.vue'],
              facts: {
                period: 'usage-range',
                rowType: 'tool-calls',
                rowAction: 'open-details',
                sorting: 'local-column',
                placement: 'disclosure',
                columnLayout: 'compact-priority',
                inlineInset: 'report-card-default',
              },
              modes: {
                scoped: {
                  name: 'Scoped usage',
                  facts: {
                    columns: 'tool-calls-failures-success-average-p95-last-called',
                    identity: 'tool-key',
                    lastCalled: 'compact-relative-time-with-two-units',
                    pagination: 'over-20-rows',
                  },
                },
                package: {
                  name: 'Package usage',
                  facts: {
                    columns: 'tool-calls-success-average-p95',
                    identity: 'display-name-with-key-fallback',
                    pagination: 'none',
                  },
                },
              },
            },
            'usage-entities-row-details': {
              name: 'Usage entity details',
              kind: 'dialog',
              parent: 'usage-entities-report',
              files: ['src/components/usage/UsageTable.vue'],
              facts: {
                period: 'usage-range',
                data: 'selected-table-row',
                action: 'read-only',
                dismissal: 'returns-focus',
              },
              modes: {
                model: {
                  name: 'Model details',
                  facts: {
                    source: 'usage-entities-models',
                  },
                },
                'sub-agent': {
                  name: 'Sub-agent details',
                  facts: {
                    source: 'usage-entities-sub-agents',
                  },
                },
                tool: {
                  name: 'Tool details',
                  facts: {
                    source: 'usage-entities-tools',
                    lastCalled: 'compact-relative-time-with-two-units',
                  },
                },
              },
            },
          },
        },
        'people-agents': {
          label: 'People & agents',
          type: 'report',
          reviewPath: '/configuration/usage?tab=people-agents',
          regions: {
            'usage-people-agents-report': {
              name: 'People and agent breakdowns',
              kind: 'report',
              parent: 'usage-shell',
              files: ['src/components/usage/UsagePeopleAgents.vue'],
              facts: {
                tables: 'read-only-sortable',
              },
            },
          },
        },
        diagnostics: {
          label: 'Diagnostics',
          type: 'report',
          reviewPath: '/configuration/usage?tab=diagnostics',
          regions: {
            'usage-diagnostics-report': {
              name: 'Diagnostics report',
              kind: 'report',
              parent: 'usage-shell',
              files: ['src/components/usage/UsageDiagnostics.vue', 'src/components/usage/UsageHeatmap.vue', 'src/lib/usage-diagnostics.ts'],
              facts: { period: 'usage-range', chartType: 'heatmap', coordinates: 'utc-hour-by-reported-weekday', values: 'activity-intensity-level-0-to-5', activity: 'requests-plus-sub-agent-calls-plus-tool-calls', dataTable: 'accessible-with-exact-values', detailTable: 'requests-sub-agent-calls-tool-calls-active-users-intensity', emptyScope: 'card', feedbackQuality: 'moved-to-agent-lab-analytics' },
              modes: {
    activity: { name: 'Hourly activity', facts: { chart: 'heatmap', intensity: 'normalized-to-period-maximum' } },
    idle: { name: 'No hourly activity', facts: { chart: 'all-zero-heatmap', detail: 'zero-counts' } },
    unavailable: { name: 'Hourly activity unavailable', facts: { chart: 'omitted', detail: 'omitted' } },
},
            },
            'usage-diagnostics-volume-metrics': {
              name: 'Volume mix',
              kind: 'metric-group',
              parent: 'usage-diagnostics-report',
              files: ['src/components/usage/UsageDiagnostics.vue'],
              facts: { period: 'usage-range', composition: 'titled-content-section', comparison: 'loads-after-metrics' },
              modes: {
                metrics: { name: 'Volume metrics', facts: { presentation: 'standalone-cards' } },
                'scoped-empty': { name: 'No volume mix', facts: { presentation: 'card-empty-state', scope: 'scoped' } },
              },
            },
            'usage-diagnostics-token-metrics': {
              name: 'Token mix',
              kind: 'metric-group',
              parent: 'usage-diagnostics-report',
              files: ['src/components/usage/UsageDiagnostics.vue'],
              facts: { period: 'usage-range', composition: 'titled-content-section', comparison: 'loads-after-metrics' },
              modes: {
                metrics: { name: 'Token metrics', facts: { presentation: 'standalone-cards' } },
                'scoped-empty': { name: 'No token usage', facts: { presentation: 'card-empty-state', scope: 'scoped' } },
              },
            },
          },
        },
      },
      shared: [
    {
        id: 'usage-metrics', name: 'Usage metrics and range contract', kind: 'report-data',
        files: ['src/lib/usage.ts', 'src/lib/usage-normalization.ts'],
        consumers: [
            'usage-shell', 'usage-overview-report', 'usage-latency-report',
            'usage-entities-report', 'usage-people-agents-report', 'usage-diagnostics-report',
            'usage-entities-model-chart', 'usage-entities-sub-agent-chart', 'usage-entities-tool-chart',
            'usage-entities-models', 'usage-entities-sub-agents', 'usage-entities-tools', 'usage-entities-row-details',
            'usage-overview-headline-metrics', 'usage-overview-requests', 'usage-overview-requests-breakdown',
            'usage-latency-request-metrics', 'usage-latency-sub-agent-metrics', 'usage-latency-trend', 'usage-latency-breakdown',
        ],
    },
    {
        id: 'usage-latency-measurements', name: 'Usage latency totals and daily measurements', kind: 'report-data',
        files: ['src/lib/usage-latency.ts'],
        consumers: ['usage-latency-request-metrics', 'usage-latency-sub-agent-metrics', 'usage-latency-trend', 'usage-latency-breakdown'],
    },
    {
        id: 'usage-chart-report-card', name: 'Chart report card and display controls', kind: 'report-card',
        files: ['src/components/reports/ChartReportCard.vue'],
        consumers: [
            'usage-overview-requests', 'usage-overview-requests-breakdown', 'usage-latency-trend', 'usage-latency-breakdown',
            'usage-entities-model-chart', 'usage-entities-sub-agent-chart', 'usage-entities-tool-chart',
            'usage-entities-models', 'usage-entities-sub-agents', 'usage-entities-tools',
        ],
    },
    {
        id: 'usage-chart-drilldown', name: 'Chart breakdown table and pager', kind: 'report-table',
        files: ['src/components/reports/ChartDrilldown.vue'],
        consumers: ['usage-overview-requests-breakdown', 'usage-latency-breakdown'],
    },
    {
        id: 'usage-breakdown-tables', name: 'Usage breakdown table behavior and column definitions', kind: 'report-tables',
        files: ['src/components/usage/UsageTable.vue', 'src/lib/usage-tables.ts', 'src/lib/relative-time.ts'],
        consumers: ['usage-entities-models', 'usage-entities-sub-agents', 'usage-entities-tools', 'usage-people-agents-report'],
    },
],
    },
    extensionSettings: {
      path: '/configuration/extensions',
      file: 'src/components/settings/ExtensionSettings.vue',
      type: 'stacked-settings',
      placement: 'workspace',
      regions: {
        'extension-settings': {
          name: 'Extension settings', kind: 'form',
          files: ['src/components/settings/ExtensionSettings.vue', 'src/lib/extension-settings.ts'],
          facts: { task: 'configure-extension', saves: 'one-section', visibility: 'declared-sections-only' },
          modes: {
            tenant: { name: 'Edit tenant settings', facts: { target: 'tenant' } },
            scoped: { name: 'Override inherited values', facts: { target: 'selected-scope' } },
            secret: { name: 'Replace or clear a secret', facts: { visibility: 'presence-only' } },
            invalid: { name: 'Correct or remove a field', facts: { feedback: 'inline', removal: 'explicit' } },
            unavailable: { name: 'No declarations or failed discovery', facts: { failure: 'retry', empty: 'no-settings', navigation: 'hidden' } },
            conflict: { name: 'Recover from concurrent edits', facts: { action: 'reload' } },
          },
        },
      },
    },
    modelAccess: {
      path: '/configuration/model-access',
      file: 'src/components/model-access/ModelAccessWorkspace.vue',
      type: 'stacked-settings',
      placement: 'workspace',
      regions: {
        'model-access-settings': {
          name: 'Model Access settings',
          kind: 'settings',
          files: [
    'src/components/model-access/ModelAccessWorkspace.vue',
    'src/components/model-access/ModelAccessSource.vue',
    'src/components/model-access/ModelAccessEmbedding.vue',
    'src/components/model-access/ModelAccessOverview.vue',
],
          facts: {
            pdfVision: 'workspace-model-for-opt-in',
            presentation: 'stacked-cards',
            layout: 'stacked',
            scope: 'tenant',
            savePlacement: 'page-footer',
          },
        },
        'model-provider-remove-dialog': {
    name: 'Remove model provider', kind: 'dialog', files: ['src/components/model-access/ModelAccessRemoveDialog.vue'],
    facts: { task: 'confirm-provider-removal', dismissal: 'header-icon' },
},
        'model-source-form': {
          name: 'Model source',
          kind: 'form',
          parent: 'model-access-settings',
          files: ['src/components/model-access/ModelAccessSource.vue'],
          facts: {
            controlWidths: 'by-type',
            task: 'edit',
            saves: 'parent-draft',
            scope: 'tenant',
            presentation: 'card',
            fieldLayout: 'horizontal',
            keyModeControl: 'select',
          },
        },
        'embedding-model-form': {
          name: 'Knowledge base embedding',
          kind: 'form',
          parent: 'model-access-settings',
          files: ['src/components/model-access/ModelAccessEmbedding.vue'],
          facts: {
            controlWidths: 'by-type',
            task: 'edit',
            saves: 'parent-draft',
            scope: 'tenant',
            presentation: 'card',
            fieldLayout: 'horizontal',
          },
        },
        'model-access-footer': {
          name: 'Model Access changes',
          kind: 'actions',
          files: ['src/components/agents/AgentsWorkspace.vue', 'src/components/model-access/ModelAccessWorkspace.vue', 'src/components/settings/UnsavedChangesFooter.vue'],
          facts: {
            task: 'commit',
            commits: 'model-access-settings',
            saves: 'page-draft',
            placement: 'page-footer',
          },
          modes: {
            draft: {
              name: 'Unsaved settings',
              facts: {
                actions: 'clear-and-save',
              },
            },
            pending: {
              name: 'Saving settings',
              facts: {
                actions: 'locked',
              },
            },
            unconfirmed: {
              name: 'Settings write unconfirmed',
              facts: {
                actions: 'locked-until-checked',
              },
            },
          },
        },
        'model-providers-table': {
          name: 'Model providers',
          kind: 'table',
          parent: 'model-access-settings',
          files: ['src/components/model-access/ModelAccessOverview.vue'],
          facts: {
            task: 'browse',
            opens: 'drawer',
            scope: 'tenant',
            variant: 'settings-card',
          },
          modes: {
            ...responsiveTableModes,
            platform: {
              name: 'Platform keys',
              facts: {
                shows: 'provider-access',
              },
            },
            byo: {
              name: 'Bring your own keys',
              facts: {
                shows: 'tenant-key-status',
              },
            },
          },
        },
        'external-provider-keys-table': {
          name: 'External Provider Keys',
          kind: 'table',
          parent: 'model-access-settings',
          files: ['src/components/model-access/ModelAccessOverview.vue'],
          facts: {
            task: 'inspect',
            saves: 'none',
            scope: 'tenant',
            variant: 'settings-card',
          },
          modes: responsiveTableModes,
        },
        'model-provider-drawer': {
          name: 'Model provider details',
          kind: 'drawer',
          files: ['src/components/model-access/ModelAccessProviderDetail.vue', 'src/components/CollectionDetailDrawer.vue', 'src/components/DrawerPaneLayout.vue'],
          facts: {
            task: 'edit',
            scope: 'tenant',
            opensFrom: 'model-providers-table',
            placement: 'overlay',
            readRetry: 'in-drawer',
          },
          modes: {
            byo: {
              name: 'Bring your own keys',
              facts: {
                saves: 'itself',
                savePlacement: 'drawer-footer',
              },
            },
            platform: {
              name: 'Platform keys',
              facts: {
                saves: 'on-change',
              },
            },
            'page-recovery': { name: 'Inspect while a page operation needs recovery', facts: { task: 'inspect', saves: 'none', recovery: 'after-dismissal' } },
            split: { name: 'Review key test results beside provider settings', facts: { layout: 'responsive-split', entry: 'animate-companion-only' } },
          },
        },
        'model-access-leave-dialog': {
          name: 'Unsaved model access changes',
          kind: 'dialog',
          files: ['src/components/model-access/ModelAccessLeaveDialog.vue'],
          facts: { task: 'confirm-discard' },
          modes: {
            page: { name: 'Leave Model Access from the page', facts: { placement: 'page-overlay', scope: 'workspace' } },
            provider: { name: 'Leave provider', facts: { placement: 'nested-overlay', scope: 'provider', host: 'model-provider-drawer' } },
            workspace: { name: 'Leave Model Access from the drawer', facts: { placement: 'nested-overlay', scope: 'workspace', host: 'model-provider-drawer' } },
          },
        },
        'model-provider-settings': {
          name: 'Provider settings',
          kind: 'settings',
          parent: 'model-provider-drawer',
          files: ['src/components/model-access/ModelAccessProviderDetail.vue', 'src/components/model-access/ModelAccessPlatformAvailability.vue'],
          facts: {
            presentation: 'stacked-cards',
            layout: 'stacked',
            scope: 'tenant',
          },
        },
        'model-provider-credentials': {
          name: 'Provider credentials',
          kind: 'form',
          parent: 'model-provider-settings',
          files: ['src/components/model-access/ModelAccessCredentials.vue', 'src/components/model-access/ModelAccessProbeStatus.vue'],
          facts: {
            controlWidths: 'by-type',
            task: 'edit',
            saves: 'parent-draft',
            presentation: 'card',
            fieldLayout: 'horizontal',
          },
          modes: {
            'api-key': {
              name: 'API key',
              facts: {
                credentialType: 'api-key',
              },
            },
            aws: {
              name: 'AWS credentials',
              facts: {
                credentialType: 'aws-credentials',
              },
            },
          },
        },
        'model-provider-allowed-models': {
          name: 'Allowed models',
          kind: 'table',
          parent: 'model-provider-settings',
          files: ['src/components/model-access/ModelAccessModelList.vue', 'src/components/model-access/ModelAccessModelsTable.vue'],
          facts: {
            task: 'edit',
            saves: 'parent-draft',
            variant: 'settings-card',
          },
          modes: revealableModelTableModes,
        },
        'model-provider-unavailable-allowed-models': {
          name: 'Unavailable allowed models',
          kind: 'table',
          parent: 'model-provider-settings',
          files: ['src/components/model-access/ModelAccessModelList.vue', 'src/components/model-access/ModelAccessModelsTable.vue'],
          facts: {
            task: 'remove-selection',
            saves: 'parent-draft',
            variant: 'settings-card',
          },
          modes: revealableModelTableModes,
        },
        'model-provider-platform-access': {
          name: 'Provider access',
          kind: 'settings',
          parent: 'model-provider-settings',
          files: ['src/components/model-access/ModelAccessPlatformAvailability.vue', 'src/components/model-access/ModelAccessAvailabilityStatus.vue'],
          facts: {
            task: 'edit',
            saves: 'on-change',
            presentation: 'card',
            fieldLayout: 'horizontal',
          },
        },
        'model-provider-platform-models': {
          name: 'Platform chat models',
          kind: 'table',
          parent: 'model-provider-settings',
          files: ['src/components/model-access/ModelAccessPlatformAvailability.vue', 'src/components/model-access/ModelAccessModelsTable.vue'],
          facts: {
            task: 'edit',
            saves: 'on-change',
            variant: 'settings-card',
          },
          modes: revealableModelTableModes,
        },
        'model-provider-unavailable-models': {
          name: 'Unavailable saved selections',
          kind: 'table',
          parent: 'model-provider-settings',
          files: ['src/components/model-access/ModelAccessPlatformAvailability.vue', 'src/components/model-access/ModelAccessModelsTable.vue'],
          facts: {
            task: 'remove-selection',
            saves: 'on-change',
            variant: 'settings-card',
            availability: 'badge',
            reason: 'tooltip-on-hover-or-focus',
          },
          modes: revealableModelTableModes,
        },
        'model-provider-footer': {
          name: 'Provider changes',
          kind: 'actions',
          parent: 'model-provider-drawer',
          files: ['src/components/model-access/ModelAccessProviderDetail.vue'],
          facts: {
            task: 'commit',
            commits: 'model-provider-settings',
            saves: 'parent-draft',
            placement: 'drawer-footer',
          },
        },
        'tagging-model': {
          reviewPath: '/configuration/model-access?section=tagging-model',
          name: 'Conversation topics model',
          kind: 'form',
          files: ['src/components/topics/TaggingModelPage.vue', 'src/components/topics/TaggingModelForm.vue'],
          facts: {
            scope: 'tenant',
            placement: 'page-body',
            modelOptions: 'grouped-by-provider',
          },
          modes: {
            edit: {
              name: 'Edit tagging model',
              facts: {
                controlWidths: 'by-type',
                task: 'edit',
                saves: 'itself',
              },
            },
            recovery: {
              name: 'Check saved tagging model',
              facts: {
                task: 'confirm-save',
                saves: 'none',
              },
            },
          },
        },
        'model-provider-check': {
    name: 'Provider check', kind: 'panel', parent: 'model-provider-drawer',
    files: ['src/components/model-access/ModelAccessProviderDetail.vue', 'src/components/model-access/ModelAccessProbeStatus.vue'],
    facts: { placement: 'drawer-sibling', saves: 'none' },
    modes: {
        test: { name: 'View key test results', facts: { task: 'test-key' } },
        discovery: { name: 'View Bedrock model discovery results', facts: { task: 'discover-models' } },
    },
},
      },
      settings: {
        source: {
          label: 'Model source',
          file: 'src/components/model-access/ModelAccessSource.vue',
          reviewScope: 'Check the tenant credential source, page-level save and saved-state recovery.',
        },
        embedding: {
          label: 'Knowledge base embedding',
          file: 'src/components/model-access/ModelAccessEmbedding.vue',
          reviewScope: 'Check the knowledge base model selection, page-level save and saved-state recovery.',
        },
        'tagging-model': {
          label: 'Conversation topics model',
          file: 'src/components/topics/TaggingModelPage.vue',
          reviewScope: 'Open the existing Model Access tagging model URL. Check model eligibility, explicit save and clearing the model.',
        },
      },
    },
    scopes: {
      path: '/configuration/scopes',
      file: 'src/components/scopes/ScopeManagementPage.vue',
      type: 'hierarchy-admin',
      placement: 'root',
      regions: {
        'scope-create': {
          ...createRegion('Create workspace scope', 'dialog', ['src/components/scopes/ScopeManagementPage.vue']),
          modes: {
            root: { name: 'Add root scope', facts: { parent: 'tenant' } },
            child: { name: 'Add child scope', facts: { parent: 'selected' } },
            rename: { name: 'Rename a scope', facts: { concurrency: 'revision' } },
            verify: { name: 'Check a scope after an uncertain write', facts: { retries: 'manual-after-read' } },
          },
        },
        'scope-directory': {
          name: 'Scope directory', kind: 'form', files: ['src/components/scopes/ScopeManagementPage.vue'],
          facts: { options: 'server' },
          modes: {
            read: { name: 'Browse scopes', facts: { task: 'browse' } },
            access: { name: 'Manage scope access', facts: { task: 'change-access', permissions: 'by-level' } },
            lookup: { name: 'Check direct and inherited access', facts: { source: 'server', input: 'sign-in-id' } },
          },
        },
      },
    },
    files: {
      path: '/context/files',
      file: 'src/components/context/FilesWorkspace.vue',
      type: 'collection',
      placement: 'root',
      regions: {
        'workspace-file-catalog': {
          name: 'Workspace file catalog', kind: 'collection', files: ['src/components/context/FilesWorkspace.vue'],
          facts: { task: 'browse', processing: 'name-badge' },
          modes: {
            browse: { name: 'Browse files', facts: { task: 'browse', refresh: 'explicit-read' } },
            preview: { name: 'Preview a file', facts: { task: 'preview', surface: 'drawer' } },
          },
        },
        'workspace-files-table': {
          name: 'Workspace files table', kind: 'table', files: ['src/components/context/FilesWorkspace.vue'],
          parent: 'workspace-file-catalog',
          facts: { task: 'browse', rowActivation: 'preview-file', rowFocus: 'full-row-highlight' },
          modes: responsiveTableModes,
        },
        'workspace-file-upload': {
          name: 'Upload workspace files',
          kind: 'drawer',
          files: ['src/components/context/FilesWorkspace.vue', 'src/components/context/FileUploadPanel.vue', 'src/components/CreateDrawer.vue', 'src/lib/workspace-file-mutations.ts'],
          facts: { saves: 'itself', task: 'upload-workspace-files', dismissal: 'header-icon', completion: 'dismiss-after-queue-confirmed' },
          modes: {
            select: { name: 'Choose or drop local files', facts: { acquisition: 'native-picker-or-drop-area' } },
            inspect: { name: 'Check and remove queued files', facts: { preview: 'local-thumbnail-or-format', row: 'acorn-item', metadata: 'file-size' } },
            upload: { name: 'Upload the selected files', facts: { progress: 'per-file' } },
            recover: { name: 'Retry or confirm a file upload', facts: { recovery: 'per-file' } },
          },
        },
        'workspace-file-preview': {
          name: 'Workspace file preview',
          kind: 'drawer',
          files: ['src/components/context/FilesWorkspace.vue', 'src/components/context/WorkspaceFilePreview.vue', 'src/lib/workspace-files.ts', 'src/lib/sdk-workspace-files.ts'],
          facts: {
            task: 'inspect-and-export-file',
            layout: 'file-preview-and-details-rail',
            export: 'surface-header',
            delete: 'surface-header',
            metadata: 'excludes-dominant-processing-state',
            width: 'md',
          },
          modes: {
            extracted: { name: 'Read Markdown, code or extracted text', facts: { preview: 'content-preview', source: 'extracted-text', rail: 'stacked-information-list' } },
            original: { name: 'Open an image, PDF or Office file', facts: { preview: 'file-preview', source: 'original-file', rail: 'stacked-information-list' } },
            unsupported: { name: 'Export a file without a preview', facts: { preview: 'unsupported', export: 'original-file' } },
            unavailable: {
              name: 'Review file processing status',
              facts: {
                preview: 'unavailable-or-processing',
                export: 'original-file',
                recovery: 'main-region',
              },
            },
            error: { name: 'Recover from a file preview read failure', facts: { recovery: 'retry-preview', placement: 'main-region' } },
            loading: { name: 'Load file preview', facts: { layout: 'single-region' } },
          },
        },
      },
      shared: [{
        id: 'drawer-region', name: 'Drawer content and metadata rail', kind: 'drawer-layout',
        files: ['src/components/DrawerRegion.vue'],
        consumers: ['workspace-file-preview', 'tool-detail-drawer', 'mention-details-drawer', 'skill-overview',
            'skill-files', 'memory-detail-drawer', 'knowledge-base-details-drawer', 'artifact-type-detail',
            'wiki-page-details', 'mcp-settings-drawer', 'integration-settings-drawer'],
    }, {
        id: 'local-file-thumbnails', name: 'Local file thumbnails', kind: 'file-preview',
        files: ['src/lib/local-file-thumbnails.ts', 'src/lib/chat-file-preview-kind.ts', 'src/theme.css'],
        consumers: ['workspace-file-upload', 'chat-draft-attachments'],
    }, {
        id: 'file-content-preview', name: 'Formatted file and source viewer', kind: 'content-preview',
        files: ['src/components/FileContentPreview.vue'],
        consumers: ['workspace-file-preview', 'skill-overview', 'skill-files', 'assigned-skill-detail'],
    }, {
        id: 'native-file-preview', name: 'Original file reader', kind: 'file-preview',
        files: ['src/lib/chat-office-attachment-preview.ts'],
        consumers: ['workspace-file-preview', 'chat-file-preview'],
    }, {
        id: 'collection-detail-drawer-shell', name: 'Collection detail drawer shell', kind: 'drawer-layout',
        files: ['src/components/CollectionDetailDrawer.vue'],
        consumers: ['tool-detail-drawer', 'experiment-run-details', 'experiment-compare-settings', 'knowledge-base-details-drawer',
            'knowledge-base-creation-activity', 'model-provider-drawer', 'assigned-artifact-detail'],
    }, {
        id: 'settings-trailing-actions', name: 'Settings section trailing actions', kind: 'section-layout',
        files: ['src/components/settings/SettingsSection.vue'],
        consumers: ['guardrail-detail'],
    }, {
        id: 'settings-field-layout', name: 'Shared settings field alignment', kind: 'form-layout',
        files: ['src/components/settings/settings-forms.css'],
        consumers: ['guardrail-create', 'guardrail-configuration-form'],
    }, {
        id: 'settings-control-widths', name: 'Settings control widths by input type', kind: 'field-layout',
        files: ['src/components/ConfigurationForm.vue'],
        consumers: ['agent-config-editor', 'guardrail-create', 'guardrail-configuration-form', 'chat-preferences-form', 'chat-identity-form',
            'model-source-form', 'embedding-model-form', 'model-provider-credentials', 'tagging-settings', 'topics-tagging-model',
            'tagging-model', 'about-you-form', 'brand-profile-form', 'tool-settings-form', 'integration-credentials-form',
            'knowledge-base-configuration-form', 'mcp-server-settings-form', 'mcp-credentials-form'],
    }, {
        id: 'drawer-sibling-layout', name: 'Drawer and sibling panel', kind: 'drawer-layout',
        files: ['src/components/DrawerPaneLayout.vue', 'src/components/DrawerCompanionPanel.vue'],
        consumers: ['tool-test-companion', 'mention-test-companion', 'question-mock-response',
            'model-provider-check', 'knowledge-base-search-preview', 'knowledge-base-document-preview',
            'mcp-connection-test', 'integration-connection-test', 'authoring-integration-test'],
    }, {
        id: 'workspace-surface-motion', name: 'Workspace drawer and split panel motion', kind: 'surface-motion',
        files: ['src/surface-motion.css', 'src/composables/useSplitPanelTransition.ts'],
        consumers: ['workspace-file-preview', 'assigned-artifact-detail', 'tool-detail-drawer', 'mention-details-drawer',
            'mention-test-companion', 'model-provider-drawer', 'model-provider-check', 'knowledge-base-details-drawer',
            'evaluation-matrix-answer-panel', 'evaluation-candidate-answer-panel', 'evaluation-answer-panel', 'explorer-conversation-review',
            'evaluation-transcript-panel', 'experiment-run-details', 'experiment-run-artifact', 'chat-artifact-companion'],
    }],
    },
    knowledgeBases: {
      path: '/context/knowledge-bases',
      file: 'src/components/knowledge-bases/KnowledgeBasesWorkspace.vue',
      type: 'collection',
      placement: 'workspace',
      regions: {
        'knowledge-base-files-table': {
          name: 'Knowledge base files table', kind: 'table', files: ['src/components/knowledge-bases/KnowledgeBaseFiles.vue'],
          facts: { task: 'browse', primaryCellMaxWidth: '300px', primaryCellOverflow: 'single-line-ellipsis' },
          modes: {
            'short-name': { name: 'Read a primary value that fits', facts: { tooltip: 'none' } },
            'long-name': { name: 'Reveal a truncated primary value', facts: { tooltip: 'full-value' } },
          },
        },
        'knowledge-base-catalog': {
          name: 'Knowledge base catalog', kind: 'table', files: ['src/components/knowledge-bases/KnowledgeBaseList.vue'],
          facts: { task: 'browse', rowActions: 'refresh-delete', rowActivation: 'open-detail',
            primaryCellMaxWidth: '300px', primaryCellOverflow: 'single-line-ellipsis' },
          modes: {
            browse: { name: 'Browse and manage knowledge bases', facts: { task: 'browse', rowActions: 'refresh-delete', rowActivation: 'open-detail' } },
            delete: { name: 'Confirm knowledge base deletion', facts: { task: 'delete', consequence: 'named-resource', confirmation: 'required' } },
          },
        },
        'knowledge-base-delete-dialog': {
    name: 'Delete knowledge base', kind: 'dialog', files: ['src/components/knowledge-bases/KnowledgeBaseList.vue'],
    facts: { task: 'confirm-delete', dismissal: 'header-icon' },
},
        'knowledge-base-file-delete-dialog': {
    name: 'Delete a knowledge base file', kind: 'dialog', files: ['src/components/knowledge-bases/KnowledgeBaseFiles.vue'],
    facts: { task: 'confirm-delete', dismissal: 'header-icon' },
},
        'knowledge-base-create': {
          ...createRegion('Create knowledge base', 'drawer', ['src/components/knowledge-bases/KnowledgeBaseCreate.vue', 'src/components/knowledge-bases/KnowledgeBaseWebsiteSource.vue', 'src/components/knowledge-bases/KnowledgeBaseFileSource.vue', 'src/components/knowledge-bases/KnowledgeBaseAdvanced.vue']),
          facts: { actionSurface: 'task', task: 'create-knowledge-base', submit: 'drawer-footer', metadataLayout: 'stacked', modelLabels: 'provider-once', aiSettings: 'opt-in-text-preview' },
          modes: {
            files: {
              name: 'Create from files',
              facts: {
                source: 'file-upload',
                pdfVision: 'off-by-default-with-workspace-model',
                pdfVisionRecovery: 'retry-in-place-preserving-draft',
                knowledgeBaseVisibility: 'private-or-public',
              },
            },
            website: {
              name: 'Create from website',
              facts: {
                source: 'website',
              },
            },
          },
        },
        'knowledge-base-create-discard': {
          name: 'Discard knowledge base draft',
          kind: 'dialog',
          parent: 'knowledge-base-create',
          files: ['src/components/knowledge-bases/KnowledgeBaseCreate.vue', 'src/components/DiscardChangesDialog.vue'],
          facts: { task: 'discard-draft', trigger: 'leave-dirty-setup' },
        },
        'knowledge-base-file-picker': createRegion('Add files to knowledge base', 'dialog', ['src/components/knowledge-bases/KnowledgeBaseFiles.vue', 'src/components/FileDropDialog.vue']),
        'knowledge-base-details-drawer': {
    name: 'Knowledge Base details', kind: 'drawer',
    files: ['src/components/knowledge-bases/KnowledgeBaseDetail.vue', 'src/components/knowledge-bases/KnowledgeBaseReplacement.vue'],
    facts: { task: 'inspect-knowledge-base', tabs: 'underline', layout: 'single-region-per-tab' },
    modes: {
        overview: { name: 'Inspect description and configuration', facts: { panel: 'overview' } },
        files: { name: 'Inspect source files and replace a retained original', facts: { panel: 'files', replacement: 'confirmed-single-source-upload' } },
        content: { name: 'Read indexed content', facts: { panel: 'content' } },
    },
},
        'knowledge-base-configuration-form': {
          name: 'Knowledge Base configuration', kind: 'form', parent: 'knowledge-base-details-drawer',
          files: ['src/components/knowledge-bases/KnowledgeBaseConfiguration.vue'],
          facts: { task: 'edit', saves: 'itself', controlWidths: 'by-type' },
        },
        'knowledge-base-detail-tabs': {
          name: 'Knowledge base detail sections',
          kind: 'tab',
          parent: 'knowledge-base-details-drawer',
          files: ['src/components/knowledge-bases/KnowledgeBaseDetailTabs.vue'],
          facts: { task: 'inspect-knowledge-base', selection: 'single', presentation: 'underline', writes: 'none' },
          modes: {
            overview: { name: 'Inspect knowledge base settings', facts: { section: 'overview' } },
            files: { name: 'Browse source files', facts: { section: 'files' } },
            content: { name: 'Read indexed content', facts: { section: 'content' } },
          },
        },
        'knowledge-base-search-preview': {
    name: 'Knowledge Base search preview', kind: 'panel', parent: 'knowledge-base-details-drawer',
    files: ['src/components/knowledge-bases/KnowledgeBaseSearch.vue', 'src/components/DrawerCompanionPanel.vue'],
    facts: { placement: 'drawer-sibling', task: 'try-retrieval' },
    modes: {
        preview: { name: 'Run retrieval from Search preview', facts: { dismissal: 'returns-to-preview-launcher' } },
        rerun: { name: 'Run the current query from Index readiness', facts: { dismissal: 'returns-to-query-launcher' } },
    },
},
        'knowledge-base-document-preview': {
    name: 'Source document preview', kind: 'panel', parent: 'knowledge-base-details-drawer',
    files: ['src/components/knowledge-bases/KnowledgeBaseDocumentPreview.vue'],
    facts: { placement: 'drawer-sibling', opens: 'file-row-action', dismissal: 'returns-to-file-action' },
    modes: {
        loading: { name: 'Load a source document', facts: { displays: 'pending-status' } },
        ready: { name: 'Read the loaded document', facts: { displays: 'source-content' } },
    },
},
        'knowledge-base-creation-activity': {
    name: 'Knowledge Base creation activity', kind: 'drawer',
    files: ['src/components/knowledge-bases/KnowledgeBaseRecoveryPanel.vue'],
    facts: { task: 'inspect-creation-jobs', layout: 'single-region' },
    modes: {
      files: { name: 'File creations', facts: { source: 'file-upload' } },
      websites: { name: 'Website creations', facts: { source: 'website-crawl' } },
    },
},
      },
    },
    wiki: {
      path: '/context/wiki',
      file: 'src/components/context/WikiWorkspace.vue',
      type: 'list-detail',
      placement: 'root',
      regions: {
        'wiki-page-catalog': {
          name: 'Wiki pages', kind: 'table',
          files: ['src/components/context/WikiWorkspace.vue'],
          facts: { task: 'browse', rowActivation: 'link', rowFocus: 'full-row-highlight' },
          modes: {
            ...responsiveTableModes,
            browse: { name: 'Find and open a Wiki page', facts: { task: 'browse', rowActivation: 'link', rowFocus: 'full-row-highlight' } },
            search: { name: 'Open a page from Wiki search results', facts: { task: 'search', rowActivation: 'link', rowFocus: 'full-row-highlight' } },
          },
        },
        'wiki-page-create': createRegion('Create Wiki page', 'form', ['src/components/context/WikiWorkspace.vue']),
        'wiki-page-details': {
    name: 'Wiki page details', kind: 'drawer', files: ['src/components/context/WikiWorkspace.vue'],
    facts: { layout: 'single-region', editWidth: 'stable', task: 'inspect-and-edit-wiki-page', saves: 'itself', dismissal: 'returns-to-collection' },
    modes: {
        read: { name: 'Read the saved page', facts: { actions: 'edit-and-delete-in-header', task: 'read-page' } },
        edit: { name: 'Edit the page in place', facts: { exit: 'done-editing-header-action-when-clean', saves: 'itself' } },
    },
},
      },
    },
    memory: {
      path: '/context/memory',
      file: 'src/components/context/MemoryWorkspace.vue',
      type: 'other',
      placement: 'workspace',
      reason: 'Combines memory preferences and a saved-memory catalog in one view.',
      regions: {
        'saved-memory-table': {
          name: 'Saved memories table', kind: 'table', files: ['src/components/context/MemoryWorkspace.vue'],
          facts: { task: 'browse', primaryCellMaxWidth: '300px', primaryCellOverflow: 'single-line-ellipsis' },
          modes: {
            'short-name': { name: 'Read a primary value that fits', facts: { tooltip: 'none' } },
            'long-name': { name: 'Reveal a truncated primary value', facts: { tooltip: 'full-value' } },
          },
        },
        'memory-create': {
          ...createRegion('Add saved memory', 'form', ['src/components/context/MemoryCreationPanel.vue']),
          modes: {
            core: {
              name: 'Add core memory',
              facts: {
                confirmation: 'none',
              },
            },
            archival: {
              name: 'Add archival memory',
              facts: {
                confirmation: 'embedding-usage',
              },
            },
          },
        },
        'memory-detail-drawer': {
    name: 'Saved memory details', kind: 'drawer', files: ['src/components/context/MemoryDetailsPanel.vue'],
    facts: { task: 'read-saved-memory' },
    modes: {
        record: { name: 'Read memory content and its facts', facts: { rail: 'stacked-information-list' } },
        recovery: { name: 'Retry a read or check deletion', facts: { recovery: 'main-region' } },
    },
},
        'memory-settings-drawer': {
    name: 'Memory settings drawer', kind: 'drawer',
    files: ['src/components/context/MemoryWorkspace.vue', 'src/components/context/MemoryCapabilityPage.vue'],
    facts: { task: 'edit', setting: 'personal-memory', placement: 'drawer', scope: 'workspace' },
    modes: {
        review: { name: 'Review Memory setting', facts: { task: 'review', saves: 'none' } },
        change: { name: 'Change Memory setting', facts: { task: 'edit', saves: 'on-change' } },
    },
},
      },
      settings: {
        'use-saved-memory': {
          label: 'Use saved memory',
          file: 'src/components/context/MemoryCapabilityPage.vue',
          reviewScope: 'Check the personal setting across scopes in the tenant, its immediate write and recovery beside Saved memories.',
        },
      },
    },
    aboutYou: {
      path: '/context/about-you',
      file: 'src/components/context/PersonalContextPage.vue',
      type: 'configuration-form',
      placement: 'workspace',
      regions: {
        'about-you-form': {
          name: 'About You form',
          kind: 'form',
          files: ['src/components/context/PersonalContextPage.vue', 'src/components/ConfigurationForm.vue'],
          facts: {
            controlWidths: 'by-type',
            task: 'edit',
            saves: 'itself',
            save: 'explicit',
            placement: 'page-body',
          },
        },
      },
    },
    brand: {
      path: '/context/brand',
      file: 'src/components/context/BrandWorkspace.vue',
      type: 'other',
      placement: 'workspace',
      reason: 'Combines a brand assets catalog and a separate profile editor.',
      regions: {
        'brand-assets-form': {
          name: 'Website and logos',
          kind: 'form',
          files: ['src/components/context/BrandAssetsPage.vue'],
          facts: {
            task: 'edit',
            saves: 'itself',
            scope: 'tenant',
          },
        },
        'brand-library-form': {
          name: 'Brand library',
          kind: 'form',
          files: ['src/components/context/BrandMedia.vue'],
          facts: { task: 'edit', saves: 'itself', scope: 'tenant' },
          modes: {
            upload: { name: 'Upload brand imagery', facts: { entry: 'file-picker' } },
            remove: { name: 'Remove a brand image', facts: { entry: 'inline-confirmation' } },
          },
        },
        'brand-profile-form': {
          name: 'Brand profile',
          kind: 'form',
          files: ['src/components/context/BrandProfileEditor.vue', 'src/components/context/BrandProfileField.vue', 'src/lib/brand-profile-schema.ts'],
          facts: {
            task: 'edit',
            saves: 'itself',
            scope: 'tenant',
          },
          modes: {
            edit: {
              name: 'Edit the saved profile',
              facts: {
                controlWidths: 'by-type',
                reload: 'direct-action',
              },
            },
            regenerate: {
              name: 'Regenerate from the saved website',
              facts: {
                replaces: 'from-website',
                entry: 'replace-profile-menu',
              },
            },
            reset: {
              name: 'Reset the profile to defaults',
              facts: {
                replaces: 'with-defaults',
                entry: 'replace-profile-menu',
              },
            },
          },
        },
        'brand-profile-replacement-confirmation': {
          name: 'Confirm brand profile replacement',
          kind: 'dialog',
          files: ['src/components/context/BrandWorkspace.vue'],
          facts: {
            task: 'replace-brand-profile',
            returnFocus: 'replace-profile-menu',
          },
          modes: {
            regenerate: {
              name: 'Confirm regeneration from the website',
              facts: {
                replaces: 'from-website',
              },
            },
            reset: {
              name: 'Confirm reset to defaults',
              facts: {
                replaces: 'with-defaults',
              },
            },
          },
        },
      },
      settings: {
        assets: {
          label: 'Website and logos',
          file: 'src/components/context/BrandAssetsPage.vue',
          reviewScope: 'Check tenant-wide asset edits, URL validation and recovery beside the separately saved Brand profile.',
        },
      },
    },
    toolAuthoring: {
      path: '/chat',
      reviewPath: '/chat?prefill=tool-create-via-chat',
      file: 'src/components/tools/ToolAuthoringWorkspace.vue',
      type: 'authoring-workspace',
      placement: 'root',
      variant: 'tool-authoring',
      regions: {
        'authoring-integration-create': createRegion('Add integration during tool authoring', 'drawer', ['src/components/tools/ToolAuthoringWorkspace.vue', 'src/components/tools/CustomApiIntegrationForm.vue']),
        'authoring-integration-test': {
    name: 'Connection test during tool authoring', kind: 'panel', parent: 'authoring-integration-create',
    files: ['src/components/tools/ToolAuthoringWorkspace.vue', 'src/components/tools/IntegrationConnectionResult.vue'],
    facts: { placement: 'drawer-sibling' },
},
      },
    },
    conversations: {
      path: '/chat/conversations',
      aliases: ['/chat'],
      file: 'src/components/chat/ChatWorkspace.vue',
      type: 'conversation-workspace',
      placement: 'root',
      regions: {
        'hosted-fixed-tenant-shell': {
          name: 'Hosted single-tenant website', kind: 'application-shell', reviewPath: '/chat',
          files: ['src/App.vue', 'src/components/agents/LiveAgentsEntry.vue', 'src/components/agents/AgentsWorkspace.vue',
            'src/components/chat/MemberWorkspace.vue', 'src/components/DeploymentNotice.vue', 'src/lib/hosted-tenant.ts', 'src/lib/auth.ts', 'src/lib/runtime-config.ts', 'src/worker.ts'],
          facts: { task: 'use-one-hosted-tenant', authentication: 'auth0', hierarchy: 'none', tenantSwitching: 'absent', scopeSelection: 'absent' },
          modes: {
            authorized: { name: 'Open the configured tenant', facts: { entry: 'chat', authorization: 'backend-verified-tenant-admin' } },
            member: { name: 'Chat as a tenant member', facts: { entry: 'chat', authorization: 'backend-verified-tenant-member' } },
            'chat-only': { name: 'Offer only Chat to everyone', facts: { entry: 'chat', authorization: 'signed-in-user', setting: 'workspace-chat' } },
            denied: { name: 'Refuse unavailable tenant access', facts: { displays: 'access-denied', grants: 'unchanged' } },
          },
        },
        'chat-goal-details': {
          name: 'Goal details', kind: 'dialog',
          files: ['integration/src/components/chat/ChatGoalDialog.vue'],
          facts: { edits: 'read-only', task: 'inspect-conversation-goal' },
          modes: {
            read: { name: 'Read the objective and criteria', facts: { displays: 'goal-details' } },
            failure: { name: 'Handle unavailable goal details', facts: { displays: 'read-error' } },
          },
        },
        'chat-invitation-draft': {
          name: 'Invitation draft', kind: 'form',
          files: ['src/artifacts/InvitationDraft.vue'],
          facts: { placement: 'inline', edits: 'invitation', saves: 'itself' },
          modes: {
            edit: { name: 'Edit an invitation draft', facts: { submit: 'save-draft' } },
            failure: { name: 'Recover after a save failure', facts: { draft: 'preserved' } },
          },
        },
        'chat-work-item-draft': {
          name: 'Work item draft', kind: 'form',
          files: ['src/artifacts/WorkItemDraft.vue'],
          facts: { placement: 'inline', edits: 'work-item', saves: 'itself' },
          modes: {
            edit: { name: 'Edit a work item draft', facts: { submit: 'save-draft' } },
            failure: { name: 'Recover after a save failure', facts: { draft: 'preserved' } },
          },
        },
        'chat-recommendations': {
          name: 'Recommendations', kind: 'collection',
          files: ['src/artifacts/Recommendations.vue', 'src/artifacts/renderers.ts'],
          facts: { placement: 'inline', edits: 'read-only', task: 'read-recommended-actions-and-reasons' },
          modes: {
            single: { name: 'Read one recommendation', facts: { numbering: 'none' } },
            multiple: { name: 'Reference recommendations by number', facts: { numbering: 'one-based' } },
            empty: { name: 'No recommendations', facts: { displays: 'empty-state' } },
          },
        },
        'chat-app-project-brief': {
          name: 'App-owned project brief', kind: 'collection', reviewPath: '/chat?artifactDemo=1',
          files: ['src/artifacts/project-brief/ProjectBriefArtifact.vue', 'src/artifacts/renderers.ts',
            'src/artifacts/project-brief/definition.ts', 'src/components/chat/LiveChatSurface.vue'],
          facts: { placement: 'artifact-companion', renderer: 'app-owned-vue', edits: 'read-only', task: 'inspect-generated-milestones' },
          modes: {
            generating: { name: 'Wait for the project brief', facts: { displays: 'loading-state' } },
            collapsed: { name: 'Read the summary', facts: { milestones: 'hidden' } },
            expanded: { name: 'Read the milestones', facts: { milestones: 'visible' } },
            invalid: { name: 'Contain an invalid artifact', facts: { displays: 'panel-error' } },
          },
        },
        'chat-app-artifact-setup': {
          name: 'Opt-in example artifact setup', kind: 'form', reviewPath: '/chat?artifactDemo=1',
          files: ['src/artifacts/project-brief/ArtifactDemoSetup.vue', 'src/App.vue'],
          facts: { task: 'enable-example-type', saves: 'itself', scope: 'configured-hosted-tenant' },
          modes: {
            install: { name: 'Enable the artifact', facts: { mutation: 'explicit-button' } },
            ready: { name: 'Use the example prompt', facts: { displays: 'ready-and-prompt' } },
            error: { name: 'Recover a failed setup', facts: { displays: 'error-and-retry' } },
          },
        },
        'local-workspace-shell': {
          name: 'Local single-tenant workspace', kind: 'application-shell', reviewPath: '/',
          files: ['src/App.vue', 'src/components/agents/LiveAgentsEntry.vue', 'src/components/agents/AgentsWorkspace.vue',
            'src/lib/local-workspace.ts', 'src/lib/local-session.ts', 'src/lib/runtime-config.ts'],
          facts: { task: 'open-local-chat', identity: 'core-development-principal', hierarchy: 'none' },
          modes: {
            'first-start': { name: 'Open a fresh local installation',
              facts: { entry: 'direct-chat', authentication: 'none', tenantSwitching: 'absent', scopeSelection: 'absent' } },
            restored: { name: 'Reopen saved local conversations',
              facts: { entry: 'saved-chat-list', authentication: 'none', storage: 'persistent-core-database' } },
          },
        },
        'chat-entity-brief': {
          name: 'Account or opportunity brief',
          kind: 'table',
          files: ['src/artifacts/shared-renderers.ts', 'src/artifacts/renderers.ts'],
          facts: { task: 'review-evidence', searchFrom: '9' },
          modes: {
            saved: { name: 'Read indicators and evidence', facts: { displays: 'indicator-value-source' } },
            citation: { name: 'Open linked evidence', facts: { destination: 'new-tab' } },
            search: { name: 'Search evidence', facts: { filters: 'indicator-value-source' } },
          },
        },
        'chat-data-dictionary': {
          name: 'Data dictionary',
          kind: 'table',
          files: ['src/artifacts/shared-renderers.ts', 'src/artifacts/renderers.ts'],
          facts: { task: 'read-field-definitions', searchFrom: '9', compact: 'type-below-field' },
          modes: {
            saved: { name: 'Read fields and definitions', facts: { displays: 'field-type-and-definition' } },
            search: { name: 'Search fields', facts: { filters: 'name-type-definition' } },
            sort: { name: 'Sort fields', facts: { ordering: 'field-or-type' } },
            empty: { name: 'See an empty dictionary', facts: { displays: 'empty-state' } },
          },
        },
        'chat-conversation-timeline': {
          name: 'Conversation messages',
          kind: 'collection',
          files: ['src/components/chat/ChatSurface.vue', 'src/components/chat/LiveChatSurface.vue', 'src/lib/live-chat-workspace-view.ts'],
          facts: { task: 'read-conversation', renderer: 'shared-chat-surface', opens: 'artifact-companion' },
          modes: {
            streaming: { name: 'Follow a response as it arrives', facts: { displays: 'live-activity' } },
            saved: { name: 'Read conversation history', facts: { displays: 'saved-activity' } },
            'read-recovery': { name: 'Retry loading the open conversation', facts: { displays: 'retry-state', recovery: 'retry-conversation' } },
            artifact: { name: 'Open an artifact from its card', facts: { opens: 'artifact-companion', interactionSurface: 'full-card' } },
            'selected-artifact': { name: 'See which artifact is open', facts: { selection: 'full-card' } },
          },
        },
        'chat-inbox': {
          name: 'Conversation inbox',
          kind: 'collection',
          reviewPath: '/chat/conversations?layout=inbox',
          files: ['src/components/agents/AgentsWorkspace.vue', 'src/components/chat/ChatWorkspace.vue', 'src/components/chat/LiveAcornChatWorkspace.vue', 'src/components/chat/LiveChatSurface.vue'],
          facts: { task: 'triage-conversations', renderer: 'shared-chat-surface', layout: 'inbox', history: 'list-first' },
          modes: {
            collection: { name: 'Find a conversation', facts: { filters: 'attention', search: 'saved-conversations' } },
            selected: { name: 'Read beside the list', facts: { layout: 'split' } },
            phone: { name: 'Return to the selected row', facts: { layout: 'companion-only', focus: 'restore-selection' } },
          },
        },
        'chat-focused-conversation': {
          name: 'Focused conversation',
          kind: 'collection',
          reviewPath: '/chat/conversations?layout=focused',
          files: ['src/components/chat/ChatWorkspace.vue', 'src/components/chat/LiveAcornChatWorkspace.vue', 'src/components/chat/LiveChatSurface.vue'],
          facts: { task: 'use-one-conversation', renderer: 'shared-chat-surface', layout: 'full-page', history: 'absent' },
          modes: {
            draft: { name: 'Start a conversation', facts: { displays: 'new-conversation' } },
            saved: { name: 'Open a conversation directly', facts: { displays: 'saved-activity' } },
          },
        },
        'chat-record-list': {
          name: 'Record List and Record Review', kind: 'table', parent: 'chat-conversation-timeline',
          files: ['src/components/tables/responsive-columns.ts', 'src/components/tables/responsive-columns.css'],
          facts: { task: 'review-records', columns: 'all', scroll: 'table' },
          modes: {
            narrow: { name: 'Scroll across records', facts: { overflow: 'horizontal', fades: 'scrollable-edges' } },
            wide: { name: 'Read all fields together', facts: { overflow: 'none', fades: 'none' } },
          },
        },
        'chat-artifact-companion': {
          name: 'Chat artifact companion', kind: 'panel',
          parent: 'chat-conversation-timeline',
          files: ['src/components/chat/ChatWorkspace.vue', 'src/components/chat/ChatSurface.vue', 'src/components/chat/LiveChatSurface.vue',
            'src/lib/live-chat-workspace-view.ts', 'src/artifacts/ResourceDraft.vue', 'src/artifacts/PresentationDeck.vue'],
          facts: { task: 'review-artifact', opens: 'artifact-result' },
          modes: {
            'agent-draft': { name: 'Review and edit an agent definition', facts: { displays: 'agent-settings-and-resources', saves: 'reviewed-revision' } },
            'create-agent': { name: 'Create the reviewed agent', facts: { creates: 'agent-from-draft' } },
            'discard-agent-draft': { name: 'Confirm discarding an agent draft', facts: { resolves: 'discarded' } },
            split: { name: 'Read an artifact beside the conversation', facts: { layout: 'split' } },
            expanded: { name: 'Widen an artifact beside the conversation', facts: { layout: 'wide-split' } },
            compact: { name: 'Read an artifact in the full work area', facts: { layout: 'companion-only' } },
          },
        },
        'chat-presentation': {
          name: 'Presentation viewer', kind: 'panel',
          parent: 'chat-artifact-companion',
          files: ['src/artifacts/PresentationDeck.vue'],
          facts: { task: 'review-presentation' },
          modes: {
            deck: { name: 'Review a presentation', facts: { displays: 'slides-and-optional-speaker-notes', exports: 'pptx' } },
            'deck-slides': { name: 'Navigate slides', facts: { navigation: 'thumbnails-arrows-slide-number-and-zoom' } },
            'deck-all': { name: 'Scroll all slides', facts: { layout: 'continuous-with-page-breaks' } },
            present: { name: 'Present slides full screen', facts: { hides: 'speaker-notes' } },
          },
        },
        'chat-mention-picker': {
          name: 'Chat mention picker',
          kind: 'collection',
          parent: 'chat-composer',
          files: ['src/components/chat/LiveChatSurface.vue', 'src/lib/sdk-chat-repository.ts'],
          facts: {
            placement: 'chat-composer',
            sources: 'agent-mention-types',
            saves: 'parent-draft',
          },
          modes: {
            search: {
              name: 'Search for agent resources',
              facts: {
                opensWith: 'slash',
                groups: 'mention-type',
                focus: 'composer',
              },
            },
            'searching-more': {
              name: 'Use available results while other sources load',
              facts: {
                results: 'selectable',
                focus: 'composer',
              },
            },
            select: {
              name: 'Reference a resource in the draft',
              facts: {
                selection: 'inserts-inline-reference',
                sends: 'on-explicit-submit',
              },
            },
            dismiss: {
              name: 'Dismiss the picker',
              facts: {
                dismissal: 'keeps-draft-text',
                search: 'cancelled',
              },
            },
          },
        },
        'chat-records-snapshot': {
          name: 'Records table artifact',
          kind: 'table',
          files: ['src/components/chat/LiveChatSurface.vue'],
          facts: {
            placement: 'artifact-companion',
            edits: 'read-only',
            displays: 'artifact-records',
            allows: 'sort',
          },
        },
        'chat-evaluation-comparison': {
          name: 'Evaluation results',
          kind: 'table',
          files: ['src/components/chat/ChatEvaluationResults.vue'],
          facts: { source: 'saved-run-report', placement: 'inline-chat' },
          modes: {
            pair: { name: 'Compare two setups', facts: { columns: 'metric-baseline-candidate-change' } },
            configurations: { name: 'Review configurations', facts: { rows: 'one-per-configuration' } },
            narrow: { name: 'Read results on mobile', facts: { layout: 'information-list' } },
          },
        },
        'chat-spreadsheet-artifact': {
          name: 'Spreadsheet artifact',
          kind: 'table',
          files: ['src/components/chat/LiveChatSurface.vue', 'src/components/chat/chat.css'],
          facts: {
            task: 'inspect-a-saved-workbook',
            placement: 'artifact-companion',
            edits: 'read-only',
          },
          modes: {
            browse: {
              name: 'Browse a workbook',
              facts: {
                displays: 'worksheet-tabs-and-grid',
                allows: 'select-worksheet',
              },
            },
            inspect: {
              name: 'Inspect a workbook formula',
              facts: {
                displays: 'formula-and-saved-result',
                allows: 'select-cell',
              },
            },
            refresh: {
              name: 'Refresh an open workbook',
              facts: {
                preserves: 'worksheet-and-cell-selection',
              },
            },
            download: {
              name: 'Download a saved workbook',
              facts: {
                exports: 'xlsx-workbook',
                recovery: 'retry-export',
              },
            },
          },
        },
        'chat-saved-csv-preview': {
          name: 'Chat CSV preview',
          kind: 'table',
          parent: 'chat-file-preview',
          files: ['src/components/chat/LiveChatSurface.vue', 'src/components/chat/chat-csv-artifact-preview.css'],
          facts: {
            task: 'inspect-a-csv',
            placement: 'artifact-companion',
            edits: 'read-only',
          },
          modes: {
            browse: {
              name: 'Browse a CSV attachment or saved file',
              facts: {
                displays: 'file-rows-and-headers',
                allows: 'search-sort-and-pagination',
              },
            },
            download: {
              name: 'Download the original CSV',
              facts: {
                exports: 'original-file',
              },
            },
          },
        },
        'chat-saved-csv-files': {
          name: 'Saved CSV files',
          kind: 'collection',
          files: ['src/components/chat/LiveChatSurface.vue', 'src/lib/live-chat-workspace-view.ts'],
          facts: {
            placement: 'conversation-timeline',
            scope: 'current-conversation',
            edits: 'read-only',
          },
          modes: {
            available: {
              name: 'Open a saved CSV',
              facts: {
                displays: 'saved-file-buttons',
                opens: 'companion-file-preview',
              },
            },
            unavailable: {
              name: 'Recover the saved file list',
              facts: {
                allows: 'retry-read',
                recovery: 'inline-notice',
              },
            },
          },
        },
        'chat-composer': {
          name: 'Chat composer',
          kind: 'form',
          files: ['src/components/chat/LiveChatSurface.vue', 'src/lib/live-chat-workspace-view.ts', 'src/lib/live-chat.ts'],
          facts: {
            task: 'send-chat-message',
            agentAndModelControls: 'spaced-button-group',
            agentWithMentionsOrAttachments: 'visible',
            agentSwitchingWithMentionsOrAttachments: 'disabled',
          },
          modes: {
            idle: {
              name: 'Send a message',
              facts: {
                submits: 'immediately',
                clearsDraft: 'on-submit',
              },
            },
            'saving-chat': {
              name: 'Wait for the new chat to save',
              facts: {
                queue: 'unavailable',
              },
            },
            'background-only': {
              name: 'Send during background work',
              facts: {
                submits: 'immediately',
                clearsDraft: 'on-submit',
                stop: 'hidden',
              },
            },
            processing: {
              name: 'Follow up during a response',
              facts: {
                submits: 'queue',
                clearsDraft: 'on-submit-or-queue',
                allows: 'stop-or-interrupt',
                interrupts: 'sends-draft-before-queue',
              },
            },
            'sending-attachments': {
              name: 'Wait for attached files to send',
              facts: {
                pauses: 'follow-up-submission',
              },
            },
            stopping: {
              name: 'Stop a response',
              facts: {
                pauses: 'queued-messages',
              },
            },
          },
        },
        'chat-message-queue': {
          name: 'Queued chat messages',
          kind: 'collection',
          files: ['src/lib/live-chat-workspace-view.ts', 'src/lib/chat-message-queue.ts', 'src/lib/live-chat.ts'],
          facts: {
            placement: 'conversation-timeline',
          },
          modes: {
            'unconfirmed-send': {
              name: 'Replay a message whose send could not be confirmed',
              facts: {
                dispatches: 'on-explicit-replay',
                displays: 'clock-badge-and-inline-agent-error',
                composer: 'available',
              },
            },
            queued: {
              name: 'Waiting to send',
              facts: {
                dispatches: 'when-conversation-is-ready',
              },
            },
            paused: {
              name: 'Waiting for Replay',
              facts: {
                dispatches: 'on-explicit-replay',
              },
            },
          },
        },
        'chat-leave-drafts': {
          name: 'Discard chat drafts before leaving',
          kind: 'dialog',
          files: ['src/components/chat/LiveChatSurface.vue', 'src/lib/live-chat.ts'],
          facts: {
            confirms: 'discard-unsent-content',
            preserves: 'server-response',
          },
          modes: {
            draft: {
              name: 'Leave with unsent message text',
              facts: {
                discards: 'draft-text',
              },
            },
            attachments: {
              name: 'Leave with unsent attachments',
              facts: {
                discards: 'staged-attachments',
              },
            },
          },
        },
        'saved-chat-collection': {
          name: 'Saved chats',
          kind: 'collection',
          files: ['src/components/chat/ChatWorkspace.vue', 'src/components/chat/LiveChatSurface.vue'],
          facts: {
            task: 'find-or-start-a-conversation',
            composition: 'conversation-inbox',
            olderChats: 'load-on-scroll',
          },
          modes: {
            list: {
              name: 'Browse chats',
              facts: {
                displays: 'conversation-list',
                search: 'inline',
              },
            },
            split: {
              name: 'Browse while reading',
              facts: {
                displays: 'list-and-selected-conversation',
                search: 'inline',
              },
            },
            'retry-list': {
              name: 'Retry loading saved chats',
              facts: { displays: 'retry-state', recovery: 'retry-conversation-list' },
            },
            'retry-search': {
              name: 'Retry searching saved chats',
              facts: { displays: 'retry-state', recovery: 'retry-same-search-query' },
            },
            'retry-older-chats': {
              name: 'Retry loading older chats',
              facts: { displays: 'retry-state', recovery: 'retry-next-page', retains: 'open-conversation-and-loaded-chats' },
            },
            compact: {
              name: 'Read on a narrow screen',
              facts: {
                returns: 'conversation-list',
              },
            },
          },
        },
        'chat-saved-conversation-detail': {
          name: 'Saved conversation detail',
          kind: 'record-detail',
          parent: 'saved-chat-collection',
          files: ['src/components/chat/LiveChatSurface.vue', 'src/lib/sdk-chat-repository.ts'],
          facts: { item: 'saved-conversation' },
          modes: {
            manage: { name: 'Manage a saved conversation', facts: { canRename: 'yes' } },
            inspect: { name: 'Read a conversation without rename access', facts: { canRename: 'no' } },
          },
        },
        'chat-conversation-actions': {
          name: 'Conversation actions',
          kind: 'menu',
          parent: 'chat-saved-conversation-detail',
          files: ['src/components/chat/LiveChatSurface.vue', 'src/lib/sdk-chat-repository.ts'],
          facts: { placement: 'conversation-header', actions: 'rename-archive-delete', scope: 'selected-conversation' },
          modes: {
            rename: { name: 'Rename a conversation', facts: { opens: 'rename-dialog', saves: 'conversation-title' } },
            archive: { name: 'Archive a conversation', facts: { archives: 'selected-conversation', returns: 'chat-list' } },
            delete: { name: 'Delete a conversation', facts: { confirms: 'permanent-deletion', returns: 'chat-list' } },
          },
        },
        'chat-rename-dialog': {
    name: 'Rename conversation', kind: 'dialog',
    files: ['integration/src/components/chat/LiveChatSurface.vue', 'integration/src/components/CreateDialog.vue'],
    facts: { dialogPurpose: 'edit', edits: 'conversation-title', saves: 'sdk-conversation-title' },
    modes: {
        edit: { name: 'Edit the conversation name', facts: { requires: 'nonblank-title', dismissal: 'header-close-or-escape', discard: 'confirm-edits' } },
        save: { name: 'Save a conversation name', facts: { submit: 'dialog-footer', pending: 'rename-request', failure: 'keeps-dialog-open' } },
    },
},
        'chat-rename-discard-dialog': {
          name: 'Discard a conversation name change', kind: 'dialog', parent: 'chat-rename-dialog',
          files: ['src/components/chat/LiveChatSurface.vue', 'src/components/DiscardChangesDialog.vue'],
          facts: { dialogPurpose: 'confirm', task: 'confirm-discard-rename' },
          modes: {
            keep: { name: 'Keep editing the conversation name', facts: { returnsFocus: 'rename-input' } },
            discard: { name: 'Discard the new name', facts: { returnsFocus: 'conversation-actions-menu' } },
          },
        },
        'chat-delete-dialog': {
    name: 'Delete conversation confirmation', kind: 'dialog',
    files: ['src/components/chat/LiveChatSurface.vue'],
    facts: { confirms: 'permanent-deletion', returnsFocus: 'conversation-actions-menu' },
    modes: {
        confirm: { name: 'Confirm conversation deletion', facts: { deletes: 'conversation-and-messages' } },
        cancel: { name: 'Cancel conversation deletion', facts: { preserves: 'conversation' } },
    },
},
        'chat-agent-picker': {
          name: 'Chat agent picker',
          kind: 'collection',
          parent: 'chat-composer',
          files: ['src/components/chat/LiveChatSurface.vue', 'src/components/agents/LiveAgentsEntry.vue',
            'src/components/chat/chat.css', 'src/lib/resource-author.ts'],
          facts: {
            placement: 'chat-composer-button-group',
            selection: 'next-message',
            search: 'agent-name',
          },
          modes: {
            'new-conversation': {
              name: 'Start a chat with the configured default or Main',
              facts: { defaultAgent: 'main-agent', agentSwitching: 'per-conversation' },
            },
            labeled: {
              name: 'Show the agent name when the controls fit',
              facts: {
                trigger: 'agent-name',
                layout: 'single-row',
              },
            },
            compact: {
              name: 'Collapse the agent picker when the controls would wrap',
              facts: {
                trigger: 'agent-icon',
                accessibleName: 'current-agent',
                modelLabel: 'truncates-to-available-width',
              },
            },
          },
        },
        'resource-authoring-composer': {
          name: 'Review drafts generated with Resource Author',
          kind: 'form',
          files: ['src/components/chat/ArtifactAuthoringChat.vue', 'src/lib/resource-author.ts',
            'src/lib/sdk-skills-authoring.ts', 'src/lib/sdk-skills-repository.ts', 'src/lib/sdk-artifacts-repository.ts'],
          facts: { task: 'author-resource', agent: 'resource-author', saves: 'review-then-create' },
          modes: {
            skill: {
              name: 'Draft a skill in Chat',
              facts: { launchesFrom: 'skills', draft: 'skill' },
            },
            artifact: {
              name: 'Draft an artifact type in Chat',
              facts: { launchesFrom: 'artifacts', draft: 'artifact-type' },
            },
          },
        },
        'chat-model-picker': {
          name: 'Chat model picker',
          kind: 'collection',
          parent: 'chat-composer',
          files: ['src/components/chat/LiveChatSurface.vue'],
          facts: {
            placement: 'chat-composer-button-group',
            selection: 'next-message',
            groups: 'provider',
            availability: 'selectable-only',
            search: 'model-name',
          },
        },
        'chat-response-actions': {
          name: 'More response actions',
          kind: 'menu',
          files: ['src/lib/live-chat-workspace-view.ts', 'src/components/chat/chat.css'],
          facts: {
            placement: 'after-inline-response-actions',
            trigger: 'more-response-actions',
            keepsInline: 'copy-feedback-retry',
          },
          modes: {
            'compare-response': {
              name: 'Compare a saved response',
              facts: {
                opens: 'comparison-form',
                returnsFocus: 'menu-trigger',
              },
            },
            'test-in-lab': {
              name: 'Test a saved response in Agent Lab',
              facts: {
                opens: 'seeded-experiment',
                requires: 'agent-lab-access',
              },
            },
          },
        },
        'chat-response-comparison': {
          name: 'Compare response variants',
          kind: 'form',
          files: ['src/lib/live-chat-workspace-view.ts'],
          facts: {
            task: 'compare-model-responses',
            placement: 'conversation-timeline',
            opensFrom: 'response-actions-menu',
            opensFocus: 'first-model-picker',
            modelOptions: 'grouped-by-provider',
            submits: 'on-create-comparison',
            cancelReturnsFocus: 'menu-trigger',
          },
        },
        'chat-question-form': {
          name: 'Chat questions',
          kind: 'form',
          files: ['src/lib/live-chat-workspace-view.ts', 'integration/src/lib/live-chat.ts'],
          facts: {
            task: 'answer-agent-questions',
          },
          modes: {
            single: {
              name: 'Single question',
              facts: {
                navigation: 'none',
              },
            },
            multiple: {
              name: 'Multiple questions',
              facts: {
                navigation: 'steps',
              },
            },
            'answered-elsewhere': {
              name: 'Follow a reply after answering in another client',
              facts: { updates: 'live', displays: 'response-history', follows: 'resumed-reply' },
            },
            resolved: {
              name: 'Review submitted, answered or skipped questions',
              facts: {
                displays: 'response-history',
                default: 'collapsed',
                expands: 'read-only-details',
              },
            },
          },
        },
        'chat-attachment-picker': createRegion('Choose chat attachments', 'dialog', ['src/components/FileDropDialog.vue'], 'parent-draft'),
        'chat-code-execution': {
          name: 'Code execution result',
          kind: 'panel',
          files: ['src/artifacts/CodeExecutionResult.vue', 'src/artifacts/shared-renderers.ts'],
          facts: { placement: 'artifact-companion', opensFrom: 'assistant-artifact-result', edits: 'read-only' },
          modes: {
            output: { name: 'Inspect output and runtime', facts: { shows: 'console-and-result' } },
            failure: { name: 'Inspect a failed run', facts: { shows: 'diagnostic-and-console' } },
            source: { name: 'Read or copy source', facts: { languages: 'python-and-javascript' } },
          },
        },
        'chat-evaluation-question-set': {
          name: 'Evaluation question set artifact',
          kind: 'panel',
          files: ['src/components/chat/LiveChatSurface.vue', 'src/components/chat/ChatQuestionSetArtifact.vue', 'src/lib/chat-question-set.ts'],
          facts: { placement: 'artifact-companion', opensFrom: 'assistant-artifact-result', task: 'review-evaluation-questions' },
          modes: {
            draft: { name: 'Review assistant-generated questions', facts: { source: 'assistant-draft', saves: 'evaluation-question-set', title: 'create-new-question-set', nameField: 'header-content', actions: 'panel-footer' } },
            saved: { name: 'Inspect a saved question set', facts: { source: 'evaluations-repository', edits: 'read-only', title: 'saved-question-set-name', actions: 'panel-footer' } },
          },
        },
        'chat-evaluation-question-set-form': {
          name: 'Review and save a generated evaluation question set',
          kind: 'form',
          parent: 'chat-evaluation-question-set',
          files: ['src/components/chat/ChatQuestionSetArtifact.vue', 'src/components/lab/evaluations/EvaluationSetEditor.vue'],
          facts: { placement: 'artifact-companion', saves: 'itself', reads: 'assistant-draft' },
          modes: {
            create: { name: 'Edit and create a question set', facts: { action: 'save-question-set', nameField: 'header-content', submit: 'panel-footer' } },
            recover: { name: 'Check a save that could not be confirmed', facts: { action: 'check-saved-state' } },
          },
        },
        'chat-evaluation-questions-collection': {
          name: 'Question collection in Chat',
          kind: 'collection',
          parent: 'chat-evaluation-question-set',
          files: ['src/components/lab/evaluations/EvaluationQuestionCollection.vue', 'src/components/lab/evaluations/EvaluationSetEditor.vue'],
          facts: { search: 'text', content: 'questions-and-expected-answers' },
          modes: {
            draft: { name: 'Search and edit draft questions', facts: { opens: 'question-dialog', acceptsNewItems: 'yes', adds: 'collection-header-action' } },
            saved: { name: 'Search and review saved questions', facts: { opens: 'question-details', edits: 'read-only' } },
          },
        },
        'chat-evaluation-question-turns': {
          name: 'Question set turns in Chat',
          kind: 'table',
          parent: 'chat-evaluation-questions-collection',
          files: ['src/components/lab/evaluations/EvaluationSetEditor.vue', 'src/components/lab/evaluations/EvaluationQuestionCollection.vue', 'src/components/tables/TableRecordIdentity.vue'],
          facts: { placement: 'artifact-companion', content: 'questions-and-expected-answers',
            questionPreview: 'single-line-ellipsis', primaryCellMaxWidth: '300px' },
          modes: {
            draft: { name: 'Open a generated question to edit', facts: { opens: 'question-dialog', action: 'edit-icon', saves: 'parent-draft', headers: 'sticky', expectedAnswerPreview: 'two-lines' } },
            saved: { name: 'Open saved turns for review', facts: { opens: 'question-details', edits: 'read-only' } },
          },
        },
        'chat-evaluation-question-dialog': {
          ...createRegion('Add or edit a draft question', 'dialog', ['src/components/lab/evaluations/EvaluationSetEditor.vue', 'src/components/CreateDialog.vue'], 'parent-draft'),
          parent: 'chat-evaluation-question-turns',
          facts: { dialogPurpose: 'edit', task: 'edit-question', returnsFocus: 'opener', saves: 'parent-draft', dismissal: 'header-close-or-escape' },
          modes: {
            add: { name: 'Add a question and its follow-ups', facts: { opensFrom: 'collection-header-action', submits: 'add-question', discard: 'confirm-edits' } },
            edit: { name: 'Edit a question and its follow-ups', facts: { opensFrom: 'row-action', submits: 'apply-changes', discard: 'confirm-edits' } },
            view: { name: 'Inspect a locked or read-only draft question', facts: { opensFrom: 'row', edits: 'read-only' } },
          },
        },
        'chat-evaluation-question-dialog-discard': {
          name: 'Discard unapplied question edits',
          kind: 'dialog',
          parent: 'chat-evaluation-question-dialog',
          files: ['src/components/lab/evaluations/EvaluationSetEditor.vue', 'src/components/DiscardChangesDialog.vue'],
          facts: { dialogPurpose: 'confirm', task: 'confirm-discarding-question-edits' },
          modes: {
            keep: { name: 'Keep editing the question', facts: { returnsFocus: 'question-dialog' } },
            discard: { name: 'Discard the edits and close the question', facts: { returnsFocus: 'opener' } },
          },
        },
        'chat-evaluation-question-dialog-form': {
          ...createRegion('Edit the question and expected answer', 'form', ['src/components/lab/evaluations/EvaluationSetEditor.vue'], 'parent-draft'),
          parent: 'chat-evaluation-question-dialog',
          facts: { content: 'question-and-follow-ups', validates: 'question-and-expected-answer', saves: 'parent-draft' },
        },
        'chat-evaluation-question-detail': {
          name: 'Saved evaluation question details in Chat',
          kind: 'drawer',
          parent: 'chat-evaluation-question-turns',
          files: ['src/components/lab/evaluations/EvaluationQuestionDrawer.vue'],
          facts: { task: 'inspect-saved-question', edits: 'read-only' },
        },
        'chat-evaluation-question-set-discard': {
          name: 'Discard question set draft changes in Chat',
          kind: 'dialog',
          parent: 'chat-evaluation-question-set-form',
          files: ['src/components/lab/evaluations/EvaluationSetEditor.vue', 'src/components/lab/evaluations/EvaluationConfirmation.vue'],
          facts: { task: 'confirm-discarding-draft-edits', returnsFocus: 'draft' },
        },
        'chat-chart-report': {
          name: 'Saved chart report',
          kind: 'report',
          files: ['src/components/chat/LiveChatSurface.vue'],
          facts: {
            task: 'inspect-and-export-saved-chart',
            placement: 'artifact-companion',
          },
          modes: {
            inspect: {
              name: 'Inspect a saved chart',
              facts: {
                displays: 'plot-and-data',
                expands: 'chart-dialog',
              },
            },
            export: {
              name: 'Download a chart or data',
              facts: {
                exports: 'plot-and-saved-dataset',
              },
            },
          },
        },
        'chat-file-preview': {
          name: 'Chat file preview',
          kind: 'panel',
          files: ['src/components/chat/LiveChatSurface.vue', 'src/lib/chat-file-preview-kind.ts'],
          facts: {
            task: 'inspect-a-file',
            placement: 'artifact-companion',
            edits: 'read-only',
            exports: 'original-file',
          },
          modes: {
            loading: {
              name: 'Open a file preview',
              facts: {
                displays: 'loading-status',
              },
            },
            preview: {
              name: 'Inspect the selected file',
              facts: {
                displays: 'file-content',
                dismisses: 'returns-to-opener',
              },
            },
            retry: {
              name: 'Retry a file preview',
              facts: {
                recovery: 'retry-read-or-preview',
                placement: 'inline',
              },
            },
            unsupported: {
              name: 'Download a file without a preview',
              facts: {
                exports: 'original-file',
              },
            },
            unavailable: {
              name: 'Show an unavailable attachment',
              facts: {
                displays: 'file-unavailable',
              },
            },
          },
        },
        'chat-word-attachment-preview': {
          name: 'Chat Word attachment preview',
          kind: 'document',
          parent: 'chat-file-preview',
          files: ['src/lib/chat-office-attachment-preview.ts', 'src/components/chat/LiveChatSurface.vue'],
          facts: {
            task: 'inspect-a-word-document',
            placement: 'artifact-companion',
            edits: 'read-only',
          },
          modes: {
            read: {
              name: 'Read a formatted document',
              facts: {
                displays: 'headings-lists-tables-and-still-images',
              },
            },
            download: {
              name: 'Download the original Word document',
              facts: {
                exports: 'original-file',
              },
            },
          },
        },
        'chat-excel-attachment-preview': {
          name: 'Chat Excel attachment preview',
          kind: 'table',
          parent: 'chat-file-preview',
          files: ['src/lib/chat-office-attachment-preview.ts', 'src/components/chat/LiveChatSurface.vue', 'src/components/chat/chat.css'],
          facts: {
            task: 'inspect-an-excel-attachment',
            placement: 'artifact-companion',
            edits: 'read-only',
          },
          modes: {
            browse: {
              name: 'Browse a workbook attachment',
              facts: {
                displays: 'worksheet-grid',
                allows: 'select-worksheet',
                preserves: 'merged-cell-ranges',
              },
            },
            inspect: {
              name: 'Inspect a workbook cell',
              facts: {
                displays: 'formatted-value-and-saved-formula-result',
                allows: 'select-cell',
              },
            },
            download: {
              name: 'Download the original workbook',
              facts: {
                exports: 'original-file',
              },
            },
          },
        },
        'chat-excel-attachment-worksheets': {
          name: 'Excel attachment worksheets',
          kind: 'tab',
          parent: 'chat-excel-attachment-preview',
          files: ['src/lib/chat-office-attachment-preview.ts'],
          facts: {
            task: 'choose-worksheet',
            placement: 'artifact-companion',
            edits: 'read-only',
          },
          modes: {
            navigate: {
              name: 'Navigate worksheet tabs with the keyboard',
              facts: {
                allows: 'arrow-keys',
              },
            },
            select: {
              name: 'Activate a worksheet tab',
              facts: {
                displays: 'selected-worksheet-grid',
              },
            },
          },
        },
        'chat-document-report': {
          name: 'Saved document report',
          kind: 'report',
          files: ['src/lib/live-chat-workspace-view.ts'],
          facts: {
            task: 'read-and-export-report',
            placement: 'artifact-companion',
            exports: 'pdf-and-docx',
          },
          modes: {
            preview: {
              name: 'Read a report while it generates',
              facts: {
                exports: 'unavailable',
              },
            },
            ready: {
              name: 'Choose a report format',
              facts: {
                exports: 'menu',
              },
            },
            preparing: {
              name: 'Wait for chart images to finish saving',
              facts: {
                exports: 'waits-for-saved-chart-images',
              },
            },
            exporting: {
              name: 'Wait for the download',
              facts: {
                disables: 'additional-export-requests',
              },
            },
            recovery: {
              name: 'Retry a report export',
              facts: {
                recovers: 'same-report',
              },
            },
          },
        },
        'chat-draft-attachments': {
          name: 'Message attachments',
          kind: 'collection',
          parent: 'chat-composer',
          files: ['src/components/chat/LiveChatSurface.vue', 'src/components/chat/chat.css'],
          facts: {
            displays: 'image-pdf-and-text-thumbnail-tiles',
            identifies: 'file-type-icon-and-name',
            placement: 'inside-composer-above-editor',
            overflow: 'previews-scroll-independently',
            shortLayout: 'editor-and-send-remain-reachable-with-notice',
          },
          modes: {
            draft: {
              name: 'Draft message',
              facts: {
                opens: 'companion-file-preview',
                allows: 'remove-attachments',
                actionPlacement: 'tile-top-end',
                removeVisibility: 'tile-hover-or-button-focus-on-hover-capable-pointers',
                removeLastFocus: 'message-editor',
                reveals: 'truncated-filename-on-hover-and-focus',
              },
            },
            uploading: {
              name: 'Uploading attachment',
              facts: {
                shows: 'spinner-in-remove-slot',
                actionPlacement: 'tile-top-end',
              },
            },
            processing: {
              name: 'File processing on the server',
              facts: {
                allows: 'check-again-or-remove',
                blocks: 'sending-message',
              },
            },
            sending: {
              name: 'Sending message',
              facts: {
                hides: 'submitted-attachments',
                retains: 'attachments-until-accepted',
              },
            },
          },
        },
        'chat-sent-attachments': {
          name: 'Sent message attachments',
          kind: 'collection',
          files: ['src/components/chat/LiveChatSurface.vue', 'src/lib/live-chat-workspace-view.ts'],
          facts: {
            reveals: 'truncated-filenames',
          },
          modes: {
            submitting: {
              name: 'Submitting message',
              facts: {
                displays: 'local-file-pills-and-image-thumbnails',
              },
            },
            saved: {
              name: 'Saved message',
              facts: {
                displays: 'saved-file-pills-and-image-thumbnails',
                opens: 'companion-file-preview',
              },
            },
          },
        },
        'chat-tool-activity': {
          name: 'Tool and agent activity',
          kind: 'collection',
          files: ['src/components/chat/LiveChatSurface.vue', 'src/lib/live-chat-workspace-view.ts'],
          facts: {
            placement: 'conversation-timeline',
            expands: 'inline',
            displays: 'connected-step-icons',
          },
          modes: {
            running: {
              name: 'Follow running steps',
              facts: {
                follows: 'live-run-updates',
              },
            },
            completed: {
              name: 'Inspect completed steps',
              facts: {
                expands: 'on-demand',
              },
            },
          },
        },
        'chat-background-activity': {
          name: 'Background subagent activity',
          kind: 'collection',
          files: ['src/lib/live-chat-workspace-view.ts', 'src/lib/live-chat.ts', 'src/components/chat/LiveChatSurface.vue'],
          facts: {
            placement: 'conversation-timeline',
            expands: 'inline',
            groups: 'adjacent-agent-messages',
          },
          modes: {
            running: {
              name: 'Running subagents',
              facts: {
                allows: 'stop-one-subagent',
                follows: 'background-updates',
              },
            },
            stopping: {
              name: 'Stopping a subagent',
              facts: {
                confirms: 'server-job-outcome',
              },
            },
            settled: {
              name: 'Finished subagent activity',
              facts: {
                displays: 'messages-and-result',
              },
            },
            unavailable: {
              name: 'Subagent updates unavailable',
              facts: {
                allows: 'refresh-subagent-activity',
                displays: 'saved-messages',
                recovery: 'inline-notice',
              },
            },
          },
        },
      },
    },
  } as const satisfies Record<string, RoutedView>;
