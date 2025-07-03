import { 
    IconName, IconVariant, IconColor, BackendIconSpec, ResolvedIcon,
    OUTLINE_ICONS, SOLID_ICONS, DEFAULT_ICONS 
} from '@/types/icons';

export const useIconSystem = () => {
    
    /**
     * Resolve backend icon specification to Vue component and styling
     */
    const resolveIcon = (
        iconSpec: BackendIconSpec | string | null | undefined, 
        context: keyof typeof DEFAULT_ICONS = 'tool'
    ): ResolvedIcon => {
        
        // Handle different input types
        let iconName: string;
        let variant: IconVariant = 'outline';
        let color: IconColor | undefined;
        
        if (typeof iconSpec === 'string') {
            iconName = iconSpec;
        } else if (iconSpec && typeof iconSpec === 'object') {
            iconName = iconSpec.icon;
            variant = iconSpec.icon_variant || 'outline';
            color = iconSpec.icon_color;
        } else {
            // Use context-appropriate default
            iconName = DEFAULT_ICONS[context];
        }
        
        // Normalize icon name to IconName enum
        const normalizedName = normalizeIconName(iconName);
        
        // Get appropriate component based on variant
        const iconRegistry = variant === 'solid' ? SOLID_ICONS : OUTLINE_ICONS;
        const component = (iconRegistry as any)[normalizedName] || 
                         (SOLID_ICONS as any)[normalizedName] || 
                         (OUTLINE_ICONS as any)[DEFAULT_ICONS[context]];
        
        // Generate color class
        const colorClass = generateColorClass(color, context);
        
        return {
            component,
            name: normalizedName,
            variant,
            colorClass
        };
    };
    
    /**
     * Normalize backend icon name to our IconName enum
     */
    const normalizeIconName = (backendName: string): IconName => {
        const mapping: Record<string, IconName> = {
            // Backend name → Frontend enum mapping
            'sparkles': IconName.SPARKLES,
            'light_bulb': IconName.LIGHT_BULB,
            'lightbulb': IconName.LIGHT_BULB,
            'thinking': IconName.LIGHT_BULB,
            'reasoning': IconName.LIGHT_BULB,
            'magnifying_glass': IconName.MAGNIFYING_GLASS,
            'search': IconName.MAGNIFYING_GLASS,
            'reflection': IconName.MAGNIFYING_GLASS,
            'document_text': IconName.DOCUMENT_TEXT,
            'document': IconName.DOCUMENT_TEXT,
            'planning': IconName.DOCUMENT_TEXT,
            'adjustments_horizontal': IconName.ADJUSTMENTS_HORIZONTAL,
            'check_circle': IconName.CHECK_CIRCLE,
            'check': IconName.CHECK_CIRCLE,
            'success': IconName.CHECK_CIRCLE,
            'x_circle': IconName.X_CIRCLE,
            'error': IconName.X_CIRCLE,
            'failed': IconName.X_CIRCLE,
            'exclamation_triangle': IconName.EXCLAMATION_TRIANGLE,
            'warning': IconName.EXCLAMATION_TRIANGLE,
            'arrow_path': IconName.ARROW_PATH,
            'loading': IconName.ARROW_PATH,
            'processing': IconName.ARROW_PATH,
            'clock': IconName.CLOCK,
            'pause': IconName.PAUSE,
            'queue_list': IconName.QUEUE_LIST,
            'play': IconName.PLAY,
            'beaker': IconName.BEAKER,
            'tool': IconName.WRENCH_SCREWDRIVER,
            'wrench_screwdriver': IconName.WRENCH_SCREWDRIVER,
            'wrench': IconName.WRENCH_SCREWDRIVER,
            'calculator': IconName.CALCULATOR,
            'cloud': IconName.CLOUD,
            'cpu_chip': IconName.CPU_CHIP,
            'agent': IconName.CPU_CHIP,
            'command_line': IconName.COMMAND_LINE,
            'terminal': IconName.COMMAND_LINE,
            'circle_stack': IconName.CIRCLE_STACK,
            'database': IconName.CIRCLE_STACK,
            'retrieval': IconName.CIRCLE_STACK,
            'knowledge': IconName.CIRCLE_STACK,
            'cloud_arrow_up': IconName.CLOUD_ARROW_UP,
            'weather': IconName.CLOUD_ARROW_UP,
            'forecast': IconName.CLOUD_ARROW_UP,
            'rectangle_group': IconName.RECTANGLE_GROUP,
            'chevron_down': IconName.CHEVRON_DOWN,
            'chevron_right': IconName.CHEVRON_RIGHT,
            'share': IconName.SHARE,
            'ellipsis_horizontal': IconName.ELLIPSIS_HORIZONTAL,
            // File type icons
            'code_bracket': IconName.CODE_BRACKET,
            'table_cells': IconName.TABLE_CELLS,
            'folder': IconName.FOLDER,
            // Add more mappings as needed
        };
        
        const normalized = mapping[backendName.toLowerCase()];
        return normalized || IconName.WRENCH_SCREWDRIVER; // Fallback to generic tool icon
    };
    
    /**
     * Generate CSS color class based on color hint and context
     */
    const generateColorClass = (color: IconColor | undefined, context: string): string => {
        if (color) {
            const colorMap: Record<IconColor, string> = {
                blue: 'text-blue-600',
                green: 'text-emerald-600', 
                red: 'text-red-600',
                yellow: 'text-yellow-600',
                gray: 'text-gray-600',
                purple: 'text-purple-600',
                indigo: 'text-indigo-600'
            };
            return colorMap[color] || 'text-gray-600';
        }
        
        // Context-based default colors (PRESERVES EXACT CURRENT COLORS)
        const contextColors: Record<string, string> = {
            tool: 'text-gray-600',           // Existing tool icon color
            agent: 'text-blue-600',          // Existing sub-agent color
            stage: 'text-gray-400',          // Existing stage icon color (from AgentTimelineDisplay)
            status: 'text-gray-500',         // Existing status icon color
            progress: 'text-blue-600',       // Progress indicators
            error: 'text-red-600',           // Error states
            success: 'text-emerald-600',     // Success states
            warning: 'text-yellow-600'       // Warning states
        };
        
        return contextColors[context] || 'text-gray-600';
    };
    
    /**
     * Convenience method for getting just the component
     */
    const getIconComponent = (
        iconSpec: BackendIconSpec | string | null | undefined,
        context: keyof typeof DEFAULT_ICONS = 'tool'
    ) => {
        return resolveIcon(iconSpec, context).component;
    };
    
    /**
     * Status-specific icon resolution (integrates with status system)
     */
    const getStatusIcon = (status: string): ResolvedIcon => {
        const statusIconMap: Record<string, IconName> = {
            'running': IconName.ARROW_PATH,
            'processing': IconName.ARROW_PATH,
            'completed': IconName.CHECK_CIRCLE,
            'success': IconName.CHECK_CIRCLE,
            'failed': IconName.X_CIRCLE,
            'error': IconName.X_CIRCLE,
            'pending': IconName.CLOCK,
            'waiting': IconName.PAUSE,
            'queued': IconName.QUEUE_LIST,
            'timeout': IconName.CLOCK,
            'cancelled': IconName.X_CIRCLE,
            'skipped': IconName.CLOCK
        };
        
        const iconName = statusIconMap[status] || IconName.CLOCK;
        
        return {
            component: OUTLINE_ICONS[iconName],
            name: iconName,
            variant: 'outline',
            colorClass: generateColorClass(undefined, 'status')
        };
    };
    

    
    return {
        resolveIcon,
        getIconComponent,
        getStatusIcon,
        normalizeIconName
    };
}; 