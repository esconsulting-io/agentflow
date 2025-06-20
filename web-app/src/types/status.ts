import { VisualTreatment } from './enums';

/**
 * Backend-Driven Status Display
 * 
 * The backend sends display_config.title for text, so we only need minimal fallbacks.
 * This embraces true backend-driven rendering where the server controls the UI.
 */

interface StatusConfig {
    text: string;
    badgeClasses: string;
    iconClasses: string;
    isAnimated: boolean;
    visualTreatment: VisualTreatment;
}

/**
 * Simple status display that prioritizes backend display_config
 */
export function getStatusDisplay(
    status: string,
    displayConfig?: any
): {
    text: string;
    badgeClasses: string;
    iconClasses: string;
    isAnimated: boolean;
    visualTreatment: VisualTreatment;
} {
    // FIRST PRIORITY: Use backend-provided display text
    if (displayConfig?.title) {
        // Backend controls the text, we just provide appropriate styling based on status
        const isRunning = status === 'running' || status === 'streaming';
        const isSuccess = status === 'completed' || status === 'success';
        const isError = status === 'failed' || status === 'error';
        
        if (isRunning) {
            return {
                text: displayConfig.title,
                badgeClasses: 'bg-blue-100 text-blue-800 border border-blue-200',
                iconClasses: 'text-blue-600',
                isAnimated: true,
                visualTreatment: VisualTreatment.INFO
            };
        } else if (isSuccess) {
            return {
                text: displayConfig.title,
                badgeClasses: 'bg-green-100 text-green-800 border border-green-200',
                iconClasses: 'text-green-600',
                isAnimated: false,
                visualTreatment: VisualTreatment.SUCCESS
            };
        } else if (isError) {
            return {
                text: displayConfig.title,
                badgeClasses: 'bg-red-100 text-red-800 border border-red-200',
                iconClasses: 'text-red-600',
                isAnimated: false,
                visualTreatment: VisualTreatment.ERROR
            };
        } else {
            // Default styling for any other status
            return {
                text: displayConfig.title,
                badgeClasses: 'bg-gray-100 text-gray-800 border border-gray-200',
                iconClasses: 'text-gray-600',
                isAnimated: false,
                visualTreatment: VisualTreatment.NEUTRAL
            };
        }
    }

    // FALLBACK: Minimal hardcoded mappings only when backend doesn't provide display_config
    const STATUS_CONFIGS: Record<string, StatusConfig> = {
        'running': {
            text: '',
            badgeClasses: 'bg-blue-100 text-blue-800 border border-blue-200',
            iconClasses: 'text-blue-600',
            isAnimated: true,
            visualTreatment: VisualTreatment.INFO
        },
        'completed': {
            text: '',
            badgeClasses: 'bg-green-100 text-green-800 border border-green-200',
            iconClasses: 'text-green-600',
            isAnimated: false,
            visualTreatment: VisualTreatment.SUCCESS
        },
        'success': {
            text: '',
            badgeClasses: 'bg-green-100 text-green-800 border border-green-200',
            iconClasses: 'text-green-600',
            isAnimated: false,
            visualTreatment: VisualTreatment.SUCCESS
        },
        'failed': {
            text: '',
            badgeClasses: 'bg-red-100 text-red-800 border border-red-200',
            iconClasses: 'text-red-600',
            isAnimated: false,
            visualTreatment: VisualTreatment.ERROR
        },
        'error': {
            text: '',
            badgeClasses: 'bg-red-100 text-red-800 border border-red-200',
            iconClasses: 'text-red-600',
            isAnimated: false,
            visualTreatment: VisualTreatment.ERROR
        }
    };

    return STATUS_CONFIGS[status] || {
        text: status || 'Unknown',
        badgeClasses: 'bg-gray-100 text-gray-800 border border-gray-200',
        iconClasses: 'text-gray-600',
        isAnimated: false,
        visualTreatment: VisualTreatment.NEUTRAL
    };
} 