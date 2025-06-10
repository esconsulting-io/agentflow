import { computed } from 'vue';
import { useIconSystem } from './useIconSystem';
import { getStatusDisplay, type StatusContext } from '@/types/status';
import type { BackendIconSpec } from '@/types/icons';

/**
 * Combined Display Configuration
 * Everything a component needs for consistent status + icon display
 */
export interface DisplayConfig {
    // Status information
    statusText: string;
    statusBadgeClasses: string;
    isAnimated: boolean;
    
    // Icon information  
    iconComponent: any;
    iconColorClass: string;
    iconName: string;
    iconVariant: string;
    
    // Combined classes for common use cases
    iconWithStatusColor: string;
    
    // Visual treatment
    visualTreatment: string;
}

/**
 * Universal Display Composable
 * Single source of truth for all status + icon display logic
 * Replaces scattered status/icon handling throughout components
 */
export const useUniversalDisplay = () => {
    const { resolveIcon } = useIconSystem();
    
    /**
     * Get complete display configuration for any UI element
     * Handles both status and icon resolution from backend/legacy data
     */
    const getDisplayConfig = (data: {
        status?: string;
        icon?: BackendIconSpec | string | null;
        context?: StatusContext;
        itemType?: string;  // For legacy ToolDisplay compatibility
    }): DisplayConfig => {
        
        const context = data.context || 'tool';
        
        // Get status configuration
        const statusConfig = data.status ? getStatusDisplay(data.status, context) : null;
        
        // Resolve icon (backend icon takes precedence over status icon)
        let iconToResolve = data.icon;
        
        // If no explicit icon, use status icon or legacy mapping
        if (!iconToResolve && statusConfig) {
            iconToResolve = statusConfig.iconName;
        }
        
        // Map status context to icon context
        const iconContext = context === 'message' || context === 'timeline' ? 'status' : context;
        const iconConfig = resolveIcon(iconToResolve, iconContext as any);
        
        return {
            // Status information
            statusText: statusConfig?.text || 'Unknown',
            statusBadgeClasses: statusConfig?.badgeClasses || 'bg-gray-100 text-gray-800 border border-gray-200',
            isAnimated: statusConfig?.isAnimated || false,
            
            // Icon information
            iconComponent: iconConfig.component,
            iconColorClass: iconConfig.colorClass,
            iconName: iconConfig.name,
            iconVariant: iconConfig.variant,
            
            // Combined classes for common use cases
            iconWithStatusColor: statusConfig?.iconClasses || iconConfig.colorClass,
            
            // Visual treatment
            visualTreatment: statusConfig?.visualTreatment || 'neutral'
        };
    };
    
    /**
     * Convenience method for tool displays
     * Handles all the legacy ToolDisplay.vue logic in one place
     */
    const getToolDisplayConfig = (toolData: {
        name?: string;
        status?: string;
        icon?: BackendIconSpec | string | null;
        itemType?: string;
    }): DisplayConfig => {
        return getDisplayConfig({
            status: toolData.status,
            icon: toolData.icon,
            context: 'tool',
            itemType: toolData.itemType
        });
    };
    
    /**
     * Convenience method for stage displays  
     * Handles planning, thinking, reflection stages
     */
    const getStageDisplayConfig = (stageData: {
        stageType?: string;
        status?: string;
        icon?: BackendIconSpec | string | null;
        isStreaming?: boolean;
    }): DisplayConfig => {
        // Map stage types to appropriate statuses for display
        const stageStatus = stageData.isStreaming ? 'running' : (stageData.status || 'completed');
        
        return getDisplayConfig({
            status: stageStatus,
            icon: stageData.icon,
            context: 'stage'
        });
    };
    
    /**
     * Convenience method for agent displays
     * Handles sub-agent and agent status displays
     */
    const getAgentDisplayConfig = (agentData: {
        name?: string;
        status?: string;
        icon?: BackendIconSpec | string | null;
    }): DisplayConfig => {
        return getDisplayConfig({
            status: agentData.status,
            icon: agentData.icon,
            context: 'agent'
        });
    };
    
    /**
     * Legacy compatibility method
     * Replaces existing hardcoded status functions
     */
    const getLegacyStatusConfig = (status: string, itemType?: string): DisplayConfig => {
        return getDisplayConfig({
            status,
            context: 'tool',
            itemType
        });
    };
    
    /**
     * Get just the status badge for inline use
     */
    const getStatusBadge = (status: string, context: StatusContext = 'tool') => {
        const config = getDisplayConfig({ status, context });
        
        return {
            text: config.statusText,
            classes: config.statusBadgeClasses,
            isAnimated: config.isAnimated
        };
    };
    
    /**
     * Get just the icon for inline use
     */
    const getStatusIcon = (status: string, context: StatusContext = 'tool') => {
        const config = getDisplayConfig({ status, context });
        
        return {
            component: config.iconComponent,
            classes: config.iconWithStatusColor,
            name: config.iconName
        };
    };
    
    return {
        getDisplayConfig,
        getToolDisplayConfig,
        getStageDisplayConfig,
        getAgentDisplayConfig,
        getLegacyStatusConfig,
        getStatusBadge,
        getStatusIcon
    };
}; 