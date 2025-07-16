# Frontend Integration Guide: Cancellation Endpoints

## 🎯 **Overview**

This guide provides everything your frontend team needs to integrate the new **AgentFlow Cancellation System** into your application. The cancellation system allows users to safely cancel any running agent execution without corrupting system state.

---

## 📋 **Quick Reference**

### **Endpoints Summary**
- `GET /cancel/active-calls` - List active executions  
- `POST /cancel/{call_id}` - Cancel specific execution
- `POST /cancel/all` - Cancel all active executions

### **Key Features**
✅ **Real-time tracking** of active agent executions  
✅ **Granular control** - cancel specific operations by ID  
✅ **Bulk operations** - cancel all active operations at once  
✅ **Safe cancellation** - cooperative, non-breaking cancellation  
✅ **Event integration** - cancellation events stream to frontend  

---

## 🔧 **TypeScript Definitions**

```typescript
// ===== Core Types =====

export interface ActiveCallsResponse {
  success: boolean;
  active_calls: string[];
  count: number;
}

export interface CancellationResponse {
  success: boolean;
  message: string;
  call_id?: string;           // Present for individual cancellation
  cancelled_calls?: string[]; // Present for bulk cancellation  
  count?: number;            // Present for bulk cancellation
}

export interface CancellationError {
  detail: string;
  status_code: number;
}

// ===== API Client Types =====

export interface CancellationAPI {
  getActiveCalls(): Promise<ActiveCallsResponse>;
  cancelCall(callId: string): Promise<CancellationResponse>;
  cancelAll(): Promise<CancellationResponse>;
}

// ===== Frontend State Types =====

export interface CancellationState {
  activeCalls: string[];
  isLoading: boolean;
  error: string | null;
  lastUpdated: Date | null;
}

// ===== Event Types (for timeline integration) =====

export interface CancellationEvent {
  type: 'error';
  call_id: string;
  content: {
    error_message: 'Operation cancelled by user request';
    error_type: 'OperationCancelled';
  };
  timestamp: string;
  metadata: {
    icon: string;
    display_name: string;
    description: string;
  };
}
```

---

## 🌐 **API Client Implementation**

### **Basic Fetch Implementation**

```typescript
class CancellationAPIClient implements CancellationAPI {
  constructor(private baseURL: string) {}

  async getActiveCalls(): Promise<ActiveCallsResponse> {
    const response = await fetch(`${this.baseURL}/cancel/active-calls`);
    
    if (!response.ok) {
      throw new Error(`Failed to get active calls: ${response.statusText}`);
    }
    
    return response.json();
  }

  async cancelCall(callId: string): Promise<CancellationResponse> {
    const response = await fetch(`${this.baseURL}/cancel/${callId}`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
      },
    });

    if (!response.ok) {
      const error: CancellationError = await response.json();
      throw new Error(error.detail || `Failed to cancel call: ${response.statusText}`);
    }

    return response.json();
  }

  async cancelAll(): Promise<CancellationResponse> {
    const response = await fetch(`${this.baseURL}/cancel/all`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
      },
    });

    if (!response.ok) {
      const error: CancellationError = await response.json();
      throw new Error(error.detail || `Failed to cancel all: ${response.statusText}`);
    }

    return response.json();
  }
}

// Usage
const cancellationAPI = new CancellationAPIClient('http://localhost:8000');
```

### **Axios Implementation** (Alternative)

```typescript
import axios, { AxiosInstance } from 'axios';

class CancellationAPIClient implements CancellationAPI {
  private client: AxiosInstance;

  constructor(baseURL: string) {
    this.client = axios.create({
      baseURL,
      timeout: 10000,
      headers: {
        'Content-Type': 'application/json',
      },
    });

    // Error interceptor
    this.client.interceptors.response.use(
      (response) => response,
      (error) => {
        if (error.response?.data?.detail) {
          throw new Error(error.response.data.detail);
        }
        throw error;
      }
    );
  }

  async getActiveCalls(): Promise<ActiveCallsResponse> {
    const response = await this.client.get('/cancel/active-calls');
    return response.data;
  }

  async cancelCall(callId: string): Promise<CancellationResponse> {
    const response = await this.client.post(`/cancel/${callId}`);
    return response.data;
  }

  async cancelAll(): Promise<CancellationResponse> {
    const response = await this.client.post('/cancel/all');
    return response.data;
  }
}
```

---

## ⚛️ **React Integration Examples**

### **Custom Hook for Cancellation Management**

```tsx
import { useState, useCallback, useEffect } from 'react';

export function useCancellation(apiClient: CancellationAPI) {
  const [state, setState] = useState<CancellationState>({
    activeCalls: [],
    isLoading: false,
    error: null,
    lastUpdated: null,
  });

  // Fetch active calls
  const refreshActiveCalls = useCallback(async () => {
    setState(prev => ({ ...prev, isLoading: true, error: null }));
    
    try {
      const response = await apiClient.getActiveCalls();
      setState(prev => ({
        ...prev,
        activeCalls: response.active_calls,
        isLoading: false,
        lastUpdated: new Date(),
      }));
    } catch (error) {
      setState(prev => ({
        ...prev,
        isLoading: false,
        error: error instanceof Error ? error.message : 'Unknown error',
      }));
    }
  }, [apiClient]);

  // Cancel specific call
  const cancelCall = useCallback(async (callId: string) => {
    setState(prev => ({ ...prev, isLoading: true, error: null }));
    
    try {
      await apiClient.cancelCall(callId);
      
      // Remove from active calls immediately (optimistic update)
      setState(prev => ({
        ...prev,
        activeCalls: prev.activeCalls.filter(id => id !== callId),
        isLoading: false,
      }));
      
      // Refresh to ensure consistency
      setTimeout(refreshActiveCalls, 1000);
      
    } catch (error) {
      setState(prev => ({
        ...prev,
        isLoading: false,
        error: error instanceof Error ? error.message : 'Failed to cancel call',
      }));
    }
  }, [apiClient, refreshActiveCalls]);

  // Cancel all calls
  const cancelAll = useCallback(async () => {
    setState(prev => ({ ...prev, isLoading: true, error: null }));
    
    try {
      const response = await apiClient.cancelAll();
      
      setState(prev => ({
        ...prev,
        activeCalls: [], // Clear all (optimistic update)
        isLoading: false,
      }));
      
      // Refresh to ensure consistency
      setTimeout(refreshActiveCalls, 1000);
      
    } catch (error) {
      setState(prev => ({
        ...prev,
        isLoading: false,
        error: error instanceof Error ? error.message : 'Failed to cancel all calls',
      }));
    }
  }, [apiClient, refreshActiveCalls]);

  // Auto-refresh every 5 seconds
  useEffect(() => {
    const interval = setInterval(refreshActiveCalls, 5000);
    refreshActiveCalls(); // Initial load
    
    return () => clearInterval(interval);
  }, [refreshActiveCalls]);

  return {
    ...state,
    cancelCall,
    cancelAll,
    refreshActiveCalls,
  };
}
```

### **Cancellation Controls Component**

```tsx
import React from 'react';

interface CancellationControlsProps {
  activeCalls: string[];
  isLoading: boolean;
  error: string | null;
  onCancelCall: (callId: string) => void;
  onCancelAll: () => void;
  onRefresh: () => void;
}

export function CancellationControls({
  activeCalls,
  isLoading,
  error,
  onCancelCall,
  onCancelAll,
  onRefresh,
}: CancellationControlsProps) {
  const hasActiveCalls = activeCalls.length > 0;

  return (
    <div className="cancellation-controls">
      <div className="header">
        <h3>Active Operations ({activeCalls.length})</h3>
        <button 
          onClick={onRefresh} 
          disabled={isLoading}
          className="refresh-btn"
        >
          {isLoading ? '⟳' : '↻'} Refresh
        </button>
      </div>

      {error && (
        <div className="error-message">
          ⚠️ {error}
        </div>
      )}

      {hasActiveCalls ? (
        <div className="active-calls">
          <div className="controls">
            <button 
              onClick={onCancelAll}
              disabled={isLoading}
              className="cancel-all-btn"
            >
              Cancel All ({activeCalls.length})
            </button>
          </div>

          <div className="calls-list">
            {activeCalls.map((callId) => (
              <div key={callId} className="call-item">
                <span className="call-id">{callId.substring(0, 8)}...</span>
                <button 
                  onClick={() => onCancelCall(callId)}
                  disabled={isLoading}
                  className="cancel-btn"
                >
                  Cancel
                </button>
              </div>
            ))}
          </div>
        </div>
      ) : (
        <div className="no-active-calls">
          ✅ No active operations
        </div>
      )}
    </div>
  );
}
```

### **Full Integration Example**

```tsx
import React from 'react';
import { CancellationAPIClient } from './cancellation-api';
import { useCancellation } from './use-cancellation';
import { CancellationControls } from './CancellationControls';

const cancellationAPI = new CancellationAPIClient('http://localhost:8000');

export function CancellationPage() {
  const {
    activeCalls,
    isLoading,
    error,
    cancelCall,
    cancelAll,
    refreshActiveCalls,
  } = useCancellation(cancellationAPI);

  return (
    <div className="page">
      <h1>Agent Execution Management</h1>
      
      <CancellationControls
        activeCalls={activeCalls}
        isLoading={isLoading}
        error={error}
        onCancelCall={cancelCall}
        onCancelAll={cancelAll}
        onRefresh={refreshActiveCalls}
      />
    </div>
  );
}
```

---

## 🔄 **Event System Integration**

### **Detecting Cancellation Events in Timeline**

```typescript
export function isCancellationEvent(event: any): event is CancellationEvent {
  return (
    event.type === 'error' &&
    event.content?.error_type === 'OperationCancelled' &&
    event.content?.error_message === 'Operation cancelled by user request'
  );
}

export function processCancellationEvent(event: CancellationEvent) {
  // Handle UI updates for cancelled operations
  console.log(`Operation ${event.call_id} was cancelled`);
  
  // You might want to:
  // 1. Remove the operation from active operations list
  // 2. Show a cancellation notification
  // 3. Update progress indicators
  // 4. Clean up any related UI state
}

// In your event processing code:
function handleStreamEvent(event: any) {
  if (isCancellationEvent(event)) {
    processCancellationEvent(event);
    return;
  }
  
  // Handle other event types...
}
```

---

## 🚨 **Error Handling**

### **Error Types and Responses**

```typescript
export enum CancellationErrorType {
  CALL_NOT_FOUND = 'Call not found',
  SERVER_ERROR = 'Server error',
  NETWORK_ERROR = 'Network error',
  TIMEOUT = 'Request timeout',
}

export function handleCancellationError(error: any): string {
  // Handle API errors
  if (error.response?.status === 404) {
    return 'Call not found - it may have already completed';
  }
  
  if (error.response?.status === 500) {
    return 'Server error occurred during cancellation';
  }
  
  // Handle network errors
  if (error.code === 'NETWORK_ERROR') {
    return 'Network error - please check your connection';
  }
  
  // Handle timeout
  if (error.code === 'TIMEOUT') {
    return 'Request timed out - please try again';
  }
  
  // Default error message
  return error.message || 'Unknown error occurred';
}
```

### **Retry Logic**

```typescript
export async function withRetry<T>(
  operation: () => Promise<T>,
  maxRetries: number = 3,
  delay: number = 1000
): Promise<T> {
  for (let attempt = 1; attempt <= maxRetries; attempt++) {
    try {
      return await operation();
    } catch (error) {
      if (attempt === maxRetries) {
        throw error;
      }
      
      // Don't retry on 404 (call not found)
      if (error.response?.status === 404) {
        throw error;
      }
      
      await new Promise(resolve => setTimeout(resolve, delay * attempt));
    }
  }
  
  throw new Error('Max retries exceeded');
}

// Usage
async function cancelCallWithRetry(callId: string) {
  return withRetry(() => cancellationAPI.cancelCall(callId));
}
```

---

## 📱 **UI/UX Guidelines**

### **Recommended UI Patterns**

1. **Active Operations Indicator**
   ```tsx
   function ActiveOperationsIndicator({ count }: { count: number }) {
     if (count === 0) return null;
     
     return (
       <div className="active-operations-badge">
         🔄 {count} active
       </div>
     );
   }
   ```

2. **Cancellation Confirmation**
   ```tsx
   function CancelConfirmDialog({ onConfirm, onCancel }: {
     onConfirm: () => void;
     onCancel: () => void;
   }) {
     return (
       <div className="confirm-dialog">
         <p>Are you sure you want to cancel this operation?</p>
         <button onClick={onConfirm}>Yes, Cancel</button>
         <button onClick={onCancel}>No, Keep Running</button>
       </div>
     );
   }
   ```

3. **Loading States**
   ```tsx
   function CancelButton({ isLoading, onClick }: {
     isLoading: boolean;
     onClick: () => void;
   }) {
     return (
       <button 
         onClick={onClick} 
         disabled={isLoading}
         className="cancel-button"
       >
         {isLoading ? '⏳ Cancelling...' : '❌ Cancel'}
       </button>
     );
   }
   ```

### **Accessibility Considerations**

- Use proper ARIA labels for screen readers
- Provide keyboard navigation support
- Use clear, descriptive button text
- Provide visual feedback for loading states
- Use semantic HTML elements

---

## 🧪 **Testing Examples**

### **Unit Tests**

```typescript
import { CancellationAPIClient } from './cancellation-api';

// Mock fetch
global.fetch = jest.fn();

describe('CancellationAPIClient', () => {
  let client: CancellationAPIClient;
  
  beforeEach(() => {
    client = new CancellationAPIClient('http://test');
    (fetch as jest.Mock).mockClear();
  });

  test('getActiveCalls returns active calls', async () => {
    const mockResponse = {
      success: true,
      active_calls: ['call-123', 'call-456'],
      count: 2,
    };
    
    (fetch as jest.Mock).mockResolvedValueOnce({
      ok: true,
      json: () => Promise.resolve(mockResponse),
    });

    const result = await client.getActiveCalls();
    
    expect(fetch).toHaveBeenCalledWith('http://test/cancel/active-calls');
    expect(result).toEqual(mockResponse);
  });

  test('cancelCall handles errors', async () => {
    (fetch as jest.Mock).mockResolvedValueOnce({
      ok: false,
      statusText: 'Not Found',
      json: () => Promise.resolve({ detail: 'Call not found' }),
    });

    await expect(client.cancelCall('invalid-call')).rejects.toThrow('Call not found');
  });
});
```

### **Integration Tests**

```typescript
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { CancellationControls } from './CancellationControls';

describe('CancellationControls', () => {
  test('shows active calls and allows cancellation', async () => {
    const mockCancelCall = jest.fn();
    const mockCancelAll = jest.fn();
    
    render(
      <CancellationControls
        activeCalls={['call-123', 'call-456']}
        isLoading={false}
        error={null}
        onCancelCall={mockCancelCall}
        onCancelAll={mockCancelAll}
        onRefresh={jest.fn()}
      />
    );

    // Should show active operations count
    expect(screen.getByText('Active Operations (2)')).toBeInTheDocument();
    
    // Should show cancel all button
    const cancelAllBtn = screen.getByText('Cancel All (2)');
    fireEvent.click(cancelAllBtn);
    expect(mockCancelAll).toHaveBeenCalled();
    
    // Should show individual cancel buttons
    const cancelBtns = screen.getAllByText('Cancel');
    expect(cancelBtns).toHaveLength(2);
    
    fireEvent.click(cancelBtns[0]);
    expect(mockCancelCall).toHaveBeenCalledWith('call-123');
  });
});
```

---

## 🚀 **Deployment Checklist**

### **Before Going Live**

- [ ] **API Client**: Implement and test cancellation API client
- [ ] **Error Handling**: Add comprehensive error handling and user feedback
- [ ] **UI Components**: Create cancellation controls and indicators
- [ ] **Event Integration**: Integrate with existing event/timeline system
- [ ] **Testing**: Add unit and integration tests
- [ ] **Accessibility**: Ensure proper ARIA labels and keyboard navigation
- [ ] **Documentation**: Update user documentation with cancellation features

### **Configuration**

```typescript
// Environment-specific configuration
export const cancellationConfig = {
  development: {
    apiBaseURL: 'http://localhost:8000',
    autoRefreshInterval: 2000, // 2 seconds
    retryAttempts: 3,
  },
  production: {
    apiBaseURL: 'https://api.agentflow.dev',
    autoRefreshInterval: 5000, // 5 seconds
    retryAttempts: 2,
  },
};
```

---

## 📞 **Support & Questions**

### **Interactive Documentation**
- **Swagger UI**: http://localhost:8000/docs/swagger
- **ReDoc**: http://localhost:8000/docs/redoc

### **Testing Endpoints**
Use the provided Postman collection or test with curl:

```bash
# Get active calls
curl -X GET http://localhost:8000/cancel/active-calls

# Cancel specific call
curl -X POST http://localhost:8000/cancel/your-call-id

# Cancel all calls
curl -X POST http://localhost:8000/cancel/all
```

### **OpenAPI Specification**
The complete OpenAPI spec is available at: http://localhost:8000/openapi.json

---

## 🎉 **Quick Start Checklist**

1. ✅ **Copy TypeScript types** from this document
2. ✅ **Implement API client** (fetch or axios)
3. ✅ **Create cancellation hook** for state management  
4. ✅ **Add UI components** for cancellation controls
5. ✅ **Integrate with timeline** for cancellation events
6. ✅ **Test thoroughly** with active agent operations
7. ✅ **Deploy and monitor** usage patterns

**Need help?** Check the interactive documentation or contact the backend team! 