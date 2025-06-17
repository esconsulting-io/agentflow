import { computed, ref, onMounted } from 'vue'

// Design token interfaces for type safety
interface ColorTokens {
  // Primary grays
  gray50: string
  gray100: string
  gray200: string
  gray300: string
  gray400: string
  gray500: string
  gray600: string
  gray700: string
  gray800: string
  gray900: string

  // Status colors
  blue50: string
  blue100: string
  blue200: string
  blue500: string
  blue600: string
  blue700: string

  emerald50: string
  emerald100: string
  emerald200: string
  emerald600: string

  red50: string
  red100: string
  red200: string
  red500: string

  yellow50: string
  yellow100: string
  yellow200: string
  yellow600: string
}

interface SemanticColors {
  // Text colors
  textPrimary: string
  textSecondary: string
  textTertiary: string
  textMuted: string
  textInverse: string

  // Background colors
  bgPrimary: string
  bgSecondary: string
  bgTertiary: string
  bgStage: string

  // Border colors
  borderPrimary: string
  borderSecondary: string
  borderStage: string

  // Interactive colors
  interactiveHover: string
  interactiveActive: string
  interactiveFocus: string

  // Status colors
  statusSuccessBg: string
  statusSuccessBorder: string
  statusSuccessText: string
  statusSuccessIcon: string

  statusErrorBg: string
  statusErrorBorder: string
  statusErrorText: string
  statusErrorIcon: string

  statusWarningBg: string
  statusWarningBorder: string
  statusWarningText: string
  statusWarningIcon: string

  statusProcessingBg: string
  statusProcessingBorder: string
  statusProcessingText: string
  statusProcessingIcon: string
}

interface SpacingTokens {
  space0: string
  space1: string
  space2: string
  space3: string
  space4: string
  space5: string
  space6: string
  space8: string
  space12: string

  // Semantic spacing
  paddingButton: string
  paddingBadge: string
  paddingCard: string
  paddingSection: string
  paddingStage: string

  gapTight: string
  gapNormal: string
  gapRelaxed: string
  gapLoose: string

  marginStageBottom: string
  marginHeaderBottom: string
}

interface TypographyTokens {
  // Font sizes
  textXs: string
  textSm: string
  textBase: string
  textLg: string
  textXl: string
  text2xl: string

  // Font weights
  fontNormal: string
  fontMedium: string
  fontSemibold: string
  fontBold: string

  // Line heights
  leadingTight: string
  leadingNormal: string
  leadingRelaxed: string

  // Letter spacing
  trackingNormal: string
  trackingWide: string

  // Semantic typography
  typographyStageHeader: string
  typographyStageTitle: string
  typographyToolName: string
  typographyBodyText: string
  typographySmallText: string
  typographyBadgeText: string
}

interface AnimationTokens {
  // Durations
  durationFast: string
  durationNormal: string
  durationSlow: string
  durationEllipsis: string

  // Easing functions
  easingSmooth: string
  easingBounce: string
  easingEase: string

  // Semantic transitions
  transitionColors: string
  transitionTransform: string
  transitionAll: string
  transitionChevron: string
}

interface ComponentTokens {
  // Stage block
  stageBackground: string
  stageBorder: string
  stageBorderRadius: string
  stagePadding: string
  stageMarginBottom: string

  // Stage header
  stageHeaderTextColor: string
  stageHeaderTextColorHover: string
  stageHeaderFont: string
  stageHeaderMarginBottom: string
  stageHeaderTransition: string

  // Stage title
  stageTitleFont: string
  stageTitleColor: string
  stageTitleTextTransform: string
  stageTitleLetterSpacing: string

  // Tool container
  toolBackground: string
  toolBorder: string
  toolBorderRadius: string
  toolPadding: string
  toolMarginBottom: string

  // Status badge
  badgePadding: string
  badgeBorderRadius: string
  badgeFont: string
  badgeMarginLeft: string

  // Chevron icon
  chevronSize: string
  chevronMarginRight: string
  chevronTransition: string
  chevronColor: string

  // Nested timeline
  nestedMarginLeft: string
  nestedBorderLeft: string
  nestedPaddingLeft: string
}

// Get CSS custom property value
const getCSSVariable = (property: string): string => {
  if (typeof window === 'undefined') return ''
  return getComputedStyle(document.documentElement).getPropertyValue(property).trim()
}

export function useDesignTokens() {
  const isReady = ref(false)

  // Color tokens
  const colors = computed((): ColorTokens => ({
    gray50: getCSSVariable('--gray-50'),
    gray100: getCSSVariable('--gray-100'),
    gray200: getCSSVariable('--gray-200'),
    gray300: getCSSVariable('--gray-300'),
    gray400: getCSSVariable('--gray-400'),
    gray500: getCSSVariable('--gray-500'),
    gray600: getCSSVariable('--gray-600'),
    gray700: getCSSVariable('--gray-700'),
    gray800: getCSSVariable('--gray-800'),
    gray900: getCSSVariable('--gray-900'),

    blue50: getCSSVariable('--blue-50'),
    blue100: getCSSVariable('--blue-100'),
    blue200: getCSSVariable('--blue-200'),
    blue500: getCSSVariable('--blue-500'),
    blue600: getCSSVariable('--blue-600'),
    blue700: getCSSVariable('--blue-700'),

    emerald50: getCSSVariable('--emerald-50'),
    emerald100: getCSSVariable('--emerald-100'),
    emerald200: getCSSVariable('--emerald-200'),
    emerald600: getCSSVariable('--emerald-600'),

    red50: getCSSVariable('--red-50'),
    red100: getCSSVariable('--red-100'),
    red200: getCSSVariable('--red-200'),
    red500: getCSSVariable('--red-500'),

    yellow50: getCSSVariable('--yellow-50'),
    yellow100: getCSSVariable('--yellow-100'),
    yellow200: getCSSVariable('--yellow-200'),
    yellow600: getCSSVariable('--yellow-600')
  }))

  // Semantic colors
  const semanticColors = computed((): SemanticColors => ({
    textPrimary: getCSSVariable('--text-primary'),
    textSecondary: getCSSVariable('--text-secondary'),
    textTertiary: getCSSVariable('--text-tertiary'),
    textMuted: getCSSVariable('--text-muted'),
    textInverse: getCSSVariable('--text-inverse'),

    bgPrimary: getCSSVariable('--bg-primary'),
    bgSecondary: getCSSVariable('--bg-secondary'),
    bgTertiary: getCSSVariable('--bg-tertiary'),
    bgStage: getCSSVariable('--bg-stage'),

    borderPrimary: getCSSVariable('--border-primary'),
    borderSecondary: getCSSVariable('--border-secondary'),
    borderStage: getCSSVariable('--border-stage'),

    interactiveHover: getCSSVariable('--interactive-hover'),
    interactiveActive: getCSSVariable('--interactive-active'),
    interactiveFocus: getCSSVariable('--interactive-focus'),

    statusSuccessBg: getCSSVariable('--status-success-bg'),
    statusSuccessBorder: getCSSVariable('--status-success-border'),
    statusSuccessText: getCSSVariable('--status-success-text'),
    statusSuccessIcon: getCSSVariable('--status-success-icon'),

    statusErrorBg: getCSSVariable('--status-error-bg'),
    statusErrorBorder: getCSSVariable('--status-error-border'),
    statusErrorText: getCSSVariable('--status-error-text'),
    statusErrorIcon: getCSSVariable('--status-error-icon'),

    statusWarningBg: getCSSVariable('--status-warning-bg'),
    statusWarningBorder: getCSSVariable('--status-warning-border'),
    statusWarningText: getCSSVariable('--status-warning-text'),
    statusWarningIcon: getCSSVariable('--status-warning-icon'),

    statusProcessingBg: getCSSVariable('--status-processing-bg'),
    statusProcessingBorder: getCSSVariable('--status-processing-border'),
    statusProcessingText: getCSSVariable('--status-processing-text'),
    statusProcessingIcon: getCSSVariable('--status-processing-icon')
  }))

  // Spacing tokens
  const spacing = computed((): SpacingTokens => ({
    space0: getCSSVariable('--space-0'),
    space1: getCSSVariable('--space-1'),
    space2: getCSSVariable('--space-2'),
    space3: getCSSVariable('--space-3'),
    space4: getCSSVariable('--space-4'),
    space5: getCSSVariable('--space-5'),
    space6: getCSSVariable('--space-6'),
    space8: getCSSVariable('--space-8'),
    space12: getCSSVariable('--space-12'),

    paddingButton: getCSSVariable('--padding-button'),
    paddingBadge: getCSSVariable('--padding-badge'),
    paddingCard: getCSSVariable('--padding-card'),
    paddingSection: getCSSVariable('--padding-section'),
    paddingStage: getCSSVariable('--padding-stage'),

    gapTight: getCSSVariable('--gap-tight'),
    gapNormal: getCSSVariable('--gap-normal'),
    gapRelaxed: getCSSVariable('--gap-relaxed'),
    gapLoose: getCSSVariable('--gap-loose'),

    marginStageBottom: getCSSVariable('--margin-stage-bottom'),
    marginHeaderBottom: getCSSVariable('--margin-header-bottom')
  }))

  // Typography tokens
  const typography = computed((): TypographyTokens => ({
    textXs: getCSSVariable('--text-xs'),
    textSm: getCSSVariable('--text-sm'),
    textBase: getCSSVariable('--text-base'),
    textLg: getCSSVariable('--text-lg'),
    textXl: getCSSVariable('--text-xl'),
    text2xl: getCSSVariable('--text-2xl'),

    fontNormal: getCSSVariable('--font-normal'),
    fontMedium: getCSSVariable('--font-medium'),
    fontSemibold: getCSSVariable('--font-semibold'),
    fontBold: getCSSVariable('--font-bold'),

    leadingTight: getCSSVariable('--leading-tight'),
    leadingNormal: getCSSVariable('--leading-normal'),
    leadingRelaxed: getCSSVariable('--leading-relaxed'),

    trackingNormal: getCSSVariable('--tracking-normal'),
    trackingWide: getCSSVariable('--tracking-wide'),

    typographyStageHeader: getCSSVariable('--typography-stage-header'),
    typographyStageTitle: getCSSVariable('--typography-stage-title'),
    typographyToolName: getCSSVariable('--typography-tool-name'),
    typographyBodyText: getCSSVariable('--typography-body-text'),
    typographySmallText: getCSSVariable('--typography-small-text'),
    typographyBadgeText: getCSSVariable('--typography-badge-text')
  }))

  // Animation tokens
  const animations = computed((): AnimationTokens => ({
    durationFast: getCSSVariable('--duration-fast'),
    durationNormal: getCSSVariable('--duration-normal'),
    durationSlow: getCSSVariable('--duration-slow'),
    durationEllipsis: getCSSVariable('--duration-ellipsis'),

    easingSmooth: getCSSVariable('--easing-smooth'),
    easingBounce: getCSSVariable('--easing-bounce'),
    easingEase: getCSSVariable('--easing-ease'),

    transitionColors: getCSSVariable('--transition-colors'),
    transitionTransform: getCSSVariable('--transition-transform'),
    transitionAll: getCSSVariable('--transition-all'),
    transitionChevron: getCSSVariable('--transition-chevron')
  }))

  // Component tokens
  const components = computed((): ComponentTokens => ({
    stageBackground: getCSSVariable('--stage-background'),
    stageBorder: getCSSVariable('--stage-border'),
    stageBorderRadius: getCSSVariable('--stage-border-radius'),
    stagePadding: getCSSVariable('--stage-padding'),
    stageMarginBottom: getCSSVariable('--stage-margin-bottom'),

    stageHeaderTextColor: getCSSVariable('--stage-header-text-color'),
    stageHeaderTextColorHover: getCSSVariable('--stage-header-text-color-hover'),
    stageHeaderFont: getCSSVariable('--stage-header-font'),
    stageHeaderMarginBottom: getCSSVariable('--stage-header-margin-bottom'),
    stageHeaderTransition: getCSSVariable('--stage-header-transition'),

    stageTitleFont: getCSSVariable('--stage-title-font'),
    stageTitleColor: getCSSVariable('--stage-title-color'),
    stageTitleTextTransform: getCSSVariable('--stage-title-text-transform'),
    stageTitleLetterSpacing: getCSSVariable('--stage-title-letter-spacing'),

    toolBackground: getCSSVariable('--tool-background'),
    toolBorder: getCSSVariable('--tool-border'),
    toolBorderRadius: getCSSVariable('--tool-border-radius'),
    toolPadding: getCSSVariable('--tool-padding'),
    toolMarginBottom: getCSSVariable('--tool-margin-bottom'),

    badgePadding: getCSSVariable('--badge-padding'),
    badgeBorderRadius: getCSSVariable('--badge-border-radius'),
    badgeFont: getCSSVariable('--badge-font'),
    badgeMarginLeft: getCSSVariable('--badge-margin-left'),

    chevronSize: getCSSVariable('--chevron-size'),
    chevronMarginRight: getCSSVariable('--chevron-margin-right'),
    chevronTransition: getCSSVariable('--chevron-transition'),
    chevronColor: getCSSVariable('--chevron-color'),

    nestedMarginLeft: getCSSVariable('--nested-margin-left'),
    nestedBorderLeft: getCSSVariable('--nested-border-left'),
    nestedPaddingLeft: getCSSVariable('--nested-padding-left')
  }))

  // Utility functions
  const getStatusColors = (status: 'success' | 'error' | 'warning' | 'processing') => {
    const semanticColorsValue = semanticColors.value
    switch (status) {
      case 'success':
        return {
          bg: semanticColorsValue.statusSuccessBg,
          border: semanticColorsValue.statusSuccessBorder,
          text: semanticColorsValue.statusSuccessText,
          icon: semanticColorsValue.statusSuccessIcon
        }
      case 'error':
        return {
          bg: semanticColorsValue.statusErrorBg,
          border: semanticColorsValue.statusErrorBorder,
          text: semanticColorsValue.statusErrorText,
          icon: semanticColorsValue.statusErrorIcon
        }
      case 'warning':
        return {
          bg: semanticColorsValue.statusWarningBg,
          border: semanticColorsValue.statusWarningBorder,
          text: semanticColorsValue.statusWarningText,
          icon: semanticColorsValue.statusWarningIcon
        }
      case 'processing':
        return {
          bg: semanticColorsValue.statusProcessingBg,
          border: semanticColorsValue.statusProcessingBorder,
          text: semanticColorsValue.statusProcessingText,
          icon: semanticColorsValue.statusProcessingIcon
        }
    }
  }

  const createInlineStyles = (tokenMap: Record<string, string>) => {
    return Object.entries(tokenMap).reduce((acc, [key, value]) => {
      acc[key] = value
      return acc
    }, {} as Record<string, string>)
  }

  // Watch for theme changes
  const watchThemeChanges = () => {
    if (typeof window === 'undefined') return

    const mediaQuery = window.matchMedia('(prefers-color-scheme: dark)')
    mediaQuery.addEventListener('change', () => {
      // Trigger reactivity when theme changes
      isReady.value = !isReady.value
      isReady.value = !isReady.value
    })
  }

  onMounted(() => {
    isReady.value = true
    watchThemeChanges()
  })

  return {
    // State
    isReady,

    // Token groups
    colors,
    semanticColors,
    spacing,
    typography,
    animations,
    components,

    // Utilities
    getStatusColors,
    createInlineStyles,
    getCSSVariable
  }
} 