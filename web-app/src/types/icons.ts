import { 
    // Core interface icons
    SparklesIcon, LightBulbIcon, MagnifyingGlassIcon, DocumentTextIcon,
    CheckCircleIcon, XCircleIcon, ExclamationTriangleIcon, ArrowPathIcon,
    AdjustmentsHorizontalIcon,
    
    // Tool icons
    WrenchScrewdriverIcon, BeakerIcon, CalculatorIcon, CloudIcon, 
    CommandLineIcon, CpuChipIcon, RectangleGroupIcon, CircleStackIcon,
    CloudArrowUpIcon, // Weather icon
    
    // File type icons
    CodeBracketIcon, TableCellsIcon, FolderIcon,
    
    // Navigation icons
    ChevronDownIcon, ChevronRightIcon, ShareIcon, EllipsisHorizontalIcon,
    
    // Status icons
    ClockIcon, PauseIcon, QueueListIcon, PlayIcon
} from '@heroicons/vue/24/outline';

import {
    SparklesIcon as SparklesIconSolid,
    LightBulbIcon as LightBulbIconSolid,
    CloudIcon as CloudIconSolid,
    CpuChipIcon as CpuChipIconSolid,
    CheckCircleIcon as CheckCircleIconSolid,
    XCircleIcon as XCircleIconSolid,
    CircleStackIcon as CircleStackIconSolid
} from '@heroicons/vue/24/solid';

/**
 * Universal Icon Registry - Single source of truth for all icons
 * Icons are identified by standard names that backend can reference
 */
export enum IconName {
    // === CORE INTERFACE ICONS ===
    SPARKLES = "sparkles",
    LIGHT_BULB = "light_bulb", 
    MAGNIFYING_GLASS = "magnifying_glass",
    DOCUMENT_TEXT = "document_text",
    ADJUSTMENTS_HORIZONTAL = "adjustments_horizontal",
    
    // === STATUS & FEEDBACK ICONS ===
    CHECK_CIRCLE = "check_circle",
    X_CIRCLE = "x_circle", 
    EXCLAMATION_TRIANGLE = "exclamation_triangle",
    ARROW_PATH = "arrow_path",
    CLOCK = "clock",
    PAUSE = "pause",
    QUEUE_LIST = "queue_list",
    PLAY = "play",
    
    // === TOOL & FUNCTION ICONS ===
    WRENCH_SCREWDRIVER = "wrench_screwdriver",
    BEAKER = "beaker",
    CALCULATOR = "calculator", 
    COMMAND_LINE = "command_line",
    CIRCLE_STACK = "circle_stack",
    CLOUD_ARROW_UP = "cloud_arrow_up", // Weather icon
    
    // === FILE TYPE ICONS ===
    CODE_BRACKET = "code_bracket",
    TABLE_CELLS = "table_cells",
    FOLDER = "folder",
    
    // === AGENT & SYSTEM ICONS ===
    CPU_CHIP = "cpu_chip",
    CLOUD = "cloud",
    RECTANGLE_GROUP = "rectangle_group",
    
    // === NAVIGATION ICONS ===
    CHEVRON_DOWN = "chevron_down",
    CHEVRON_RIGHT = "chevron_right",
    SHARE = "share",
    ELLIPSIS_HORIZONTAL = "ellipsis_horizontal"
}

/**
 * Icon variant types
 */
export type IconVariant = 'outline' | 'solid';

/**
 * Icon color hints from backend
 */
export type IconColor = 'blue' | 'green' | 'red' | 'yellow' | 'gray' | 'purple' | 'indigo';

/**
 * Outline icon component mapping
 */
export const OUTLINE_ICONS = {
    [IconName.SPARKLES]: SparklesIcon,
    [IconName.LIGHT_BULB]: LightBulbIcon,
    [IconName.MAGNIFYING_GLASS]: MagnifyingGlassIcon,
    [IconName.DOCUMENT_TEXT]: DocumentTextIcon,
    [IconName.ADJUSTMENTS_HORIZONTAL]: AdjustmentsHorizontalIcon,
    [IconName.CHECK_CIRCLE]: CheckCircleIcon,
    [IconName.X_CIRCLE]: XCircleIcon,
    [IconName.EXCLAMATION_TRIANGLE]: ExclamationTriangleIcon,
    [IconName.ARROW_PATH]: ArrowPathIcon,
    [IconName.CLOCK]: ClockIcon,
    [IconName.PAUSE]: PauseIcon,
    [IconName.QUEUE_LIST]: QueueListIcon,
    [IconName.PLAY]: PlayIcon,
    [IconName.WRENCH_SCREWDRIVER]: WrenchScrewdriverIcon,
    [IconName.BEAKER]: BeakerIcon,
    [IconName.CALCULATOR]: CalculatorIcon,
    [IconName.COMMAND_LINE]: CommandLineIcon,
    [IconName.CIRCLE_STACK]: CircleStackIcon,
    [IconName.CLOUD_ARROW_UP]: CloudArrowUpIcon,
    [IconName.CODE_BRACKET]: CodeBracketIcon,
    [IconName.TABLE_CELLS]: TableCellsIcon,
    [IconName.FOLDER]: FolderIcon,
    [IconName.CPU_CHIP]: CpuChipIcon,
    [IconName.CLOUD]: CloudIcon,
    [IconName.RECTANGLE_GROUP]: RectangleGroupIcon,
    [IconName.CHEVRON_DOWN]: ChevronDownIcon,
    [IconName.CHEVRON_RIGHT]: ChevronRightIcon,
    [IconName.SHARE]: ShareIcon,
    [IconName.ELLIPSIS_HORIZONTAL]: EllipsisHorizontalIcon
} as const;

/**
 * Solid icon component mapping
 */
export const SOLID_ICONS = {
    [IconName.SPARKLES]: SparklesIconSolid,
    [IconName.LIGHT_BULB]: LightBulbIconSolid,
    [IconName.CIRCLE_STACK]: CircleStackIconSolid,
    [IconName.CLOUD]: CloudIconSolid,
    [IconName.CPU_CHIP]: CpuChipIconSolid,
    [IconName.CHECK_CIRCLE]: CheckCircleIconSolid,
    [IconName.X_CIRCLE]: XCircleIconSolid,
    // Add other solid variants as needed - use outline as fallback
} as const;

/**
 * Default icons for different contexts
 */
export const DEFAULT_ICONS = {
    tool: IconName.BEAKER,
    agent: IconName.CPU_CHIP,
    stage: IconName.SPARKLES,
    status: IconName.CLOCK,
    progress: IconName.ARROW_PATH,
    error: IconName.X_CIRCLE,
    success: IconName.CHECK_CIRCLE,
    warning: IconName.EXCLAMATION_TRIANGLE
} as const;

/**
 * Backend icon specification interface
 */
export interface BackendIconSpec {
    icon: string;                    // Icon name from backend
    icon_variant?: IconVariant;      // Optional variant
    icon_color?: IconColor;          // Optional color hint
}

/**
 * Resolved icon information
 */
export interface ResolvedIcon {
    component: any;                  // Vue component
    name: IconName;                  // Standardized icon name
    variant: IconVariant;            // Resolved variant
    colorClass: string;              // CSS color class
} 