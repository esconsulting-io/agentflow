<script setup lang="ts">
import { ref } from 'vue'
import { ShareIcon, EllipsisHorizontalIcon, ChevronDownIcon } from '@heroicons/vue/24/outline'

const showModelDropdown = ref(false)
const selectedModel = ref('GPT-4o')

const modelOptions = [
  { 
    id: 'gpt-4o', 
    name: 'GPT-4o', 
    description: 'Our most capable model',
    company: 'openai',
    icon: 'openai'
  },
  { 
    id: 'gpt-4o-mini', 
    name: 'GPT-4o mini', 
    description: 'Faster and more affordable',
    company: 'openai',
    icon: 'openai'
  },
  { 
    id: 'claude-3.5-sonnet', 
    name: 'Claude 3.5 Sonnet', 
    description: 'Anthropic\'s latest model',
    company: 'anthropic',
    icon: 'anthropic'
  }
]

const selectModel = (model: typeof modelOptions[0]) => {
  selectedModel.value = model.name
  showModelDropdown.value = false
}

// Get current model data
const getCurrentModelData = () => {
  return modelOptions.find(model => model.name === selectedModel.value)
}
</script>

<template>
  <!-- Sophisticated, minimal header with refined hierarchy -->
  <header class="flex items-center justify-between px-6 py-2.5 bg-white border-b border-gray-100 shadow-sm">
    <!-- Left section - Elegant model selector -->
    <div class="flex items-center">
      <div class="relative">
        <button 
          @click="showModelDropdown = !showModelDropdown"
          class="flex items-center space-x-2.5 px-3 py-1.5 bg-gray-50 hover:bg-gray-100 border border-gray-200 rounded-lg transition-all duration-200 group shadow-sm"
        >
          <!-- Current model brand icon -->
          <div class="w-5 h-5 rounded flex items-center justify-center"
               :class="getCurrentModelData()?.company === 'openai' 
                 ? 'bg-gray-900 text-white' 
                 : 'bg-gradient-to-br from-orange-400 to-red-500 text-white'"
          >
            <!-- OpenAI Icon -->
            <svg v-if="getCurrentModelData()?.company === 'openai'" viewBox="0 0 24 24" class="w-2.5 h-2.5">
              <path fill="currentColor" d="M22.2819 9.8211a5.9847 5.9847 0 0 0-.5157-4.9108 6.0462 6.0462 0 0 0-6.5098-2.9A6.0651 6.0651 0 0 0 4.9807 4.1818a5.9847 5.9847 0 0 0-3.9977 2.9 6.0462 6.0462 0 0 0 .7427 7.0966 5.98 5.98 0 0 0 .511 4.9107 6.051 6.051 0 0 0 6.5146 2.9001A5.9847 5.9847 0 0 0 13.2599 24a6.0557 6.0557 0 0 0 5.7718-4.2058 5.9894 5.9894 0 0 0 3.9977-2.9001 6.0557 6.0557 0 0 0-.7475-7.0729zm-9.022 12.6081a4.4755 4.4755 0 0 1-2.8764-1.0408l.1419-.0804 4.7783-2.7582a.7948.7948 0 0 0 .3927-.6813v-6.7369l2.02 1.1686a.071.071 0 0 1 .038.052v5.5826a4.504 4.504 0 0 1-4.4945 4.4944zm-9.6607-4.1254a4.4708 4.4708 0 0 1-.5346-3.0137l.142.0852 4.783 2.7582a.7712.7712 0 0 0 .7806 0l5.8428-3.3685v2.3324a.0804.0804 0 0 1-.0332.0615L9.74 19.9502a4.4992 4.4992 0 0 1-6.1408-1.6464zM2.3408 7.8956a4.485 4.485 0 0 1 2.3655-1.9728V11.6a.7664.7664 0 0 0 .3879.6765l5.8144 3.3543-2.0201 1.1685a.0757.0757 0 0 1-.071 0l-4.8303-2.7865A4.504 4.504 0 0 1 2.3408 7.872zm16.5963 3.8558L13.1038 8.364 15.1192 7.2a.0757.0757 0 0 1 .071 0l4.8303 2.7913a4.4944 4.4944 0 0 1-.6765 8.1042v-5.6772a.79.79 0 0 0-.407-.667zm2.0107-3.0231l-.142-.0852-4.7735-2.7818a.7759.7759 0 0 0-.7854 0L9.409 9.2297V6.8974a.0662.0662 0 0 1 .0284-.0615l4.8303-2.7866a4.4992 4.4992 0 0 1 6.6802 4.66zM8.3065 12.863l-2.02-1.1638a.0804.0804 0 0 1-.038-.0567V6.0742a4.4992 4.4992 0 0 1 7.3757-3.4537l-.142.0805L8.704 5.459a.7948.7948 0 0 0-.3927.6813zm1.0976-2.3654l2.602-1.4998 2.6069 1.4998v2.9994l-2.5974 1.4997-2.6067-1.4997Z"/>
            </svg>
            
            <!-- Anthropic Icon -->
            <svg v-else-if="getCurrentModelData()?.company === 'anthropic'" viewBox="0 0 24 24" class="w-2.5 h-2.5">
              <path fill="currentColor" d="M12 2L2 22h4l2-5h8l2 5h4L12 2zm-2 13l2-5 2 5H10z"/>
            </svg>
          </div>
          
          <div class="flex items-center">
            <span class="text-sm font-semibold text-gray-900">{{ selectedModel }}</span>
          </div>
          <ChevronDownIcon class="h-3.5 w-3.5 text-gray-400 group-hover:text-gray-600 transition-all duration-200" :class="{ 'rotate-180': showModelDropdown }" />
        </button>
        
        <!-- Enhanced dropdown menu -->
        <Transition
          enter-active-class="transition ease-out duration-200"
          enter-from-class="opacity-0 scale-95"
          enter-to-class="opacity-100 scale-100"
          leave-active-class="transition ease-in duration-150"
          leave-from-class="opacity-100 scale-100"
          leave-to-class="opacity-0 scale-95"
        >
          <div 
            v-if="showModelDropdown"
            class="absolute top-full mt-1 left-0 w-72 bg-white border border-gray-200 rounded-xl shadow-xl z-50 overflow-hidden"
          >
            <div class="p-2.5 bg-gray-50 border-b border-gray-100">
              <h3 class="text-sm font-semibold text-gray-900">Choose Model</h3>
              <p class="text-xs text-gray-500 mt-0.5">Select the AI model for your conversation</p>
            </div>
            <div class="p-1.5">
              <button
                v-for="model in modelOptions"
                :key="model.id"
                @click="selectModel(model)"
                class="w-full flex items-center justify-between px-2.5 py-2.5 text-left hover:bg-gray-50 rounded-lg transition-all duration-200 group"
                :class="{ 'bg-blue-50 ring-1 ring-blue-200': selectedModel === model.name }"
              >
                <div class="flex items-center space-x-2.5">
                  <!-- Brand icon container -->
                  <div class="w-8 h-8 rounded-lg flex items-center justify-center"
                       :class="model.company === 'openai' 
                         ? 'bg-gray-900 text-white' 
                         : 'bg-gradient-to-br from-orange-400 to-red-500 text-white'"
                  >
                    <!-- OpenAI Icon -->
                    <svg v-if="model.company === 'openai'" viewBox="0 0 24 24" class="w-4 h-4">
                      <path fill="currentColor" d="M22.2819 9.8211a5.9847 5.9847 0 0 0-.5157-4.9108 6.0462 6.0462 0 0 0-6.5098-2.9A6.0651 6.0651 0 0 0 4.9807 4.1818a5.9847 5.9847 0 0 0-3.9977 2.9 6.0462 6.0462 0 0 0 .7427 7.0966 5.98 5.98 0 0 0 .511 4.9107 6.051 6.051 0 0 0 6.5146 2.9001A5.9847 5.9847 0 0 0 13.2599 24a6.0557 6.0557 0 0 0 5.7718-4.2058 5.9894 5.9894 0 0 0 3.9977-2.9001 6.0557 6.0557 0 0 0-.7475-7.0729zm-9.022 12.6081a4.4755 4.4755 0 0 1-2.8764-1.0408l.1419-.0804 4.7783-2.7582a.7948.7948 0 0 0 .3927-.6813v-6.7369l2.02 1.1686a.071.071 0 0 1 .038.052v5.5826a4.504 4.504 0 0 1-4.4945 4.4944zm-9.6607-4.1254a4.4708 4.4708 0 0 1-.5346-3.0137l.142.0852 4.783 2.7582a.7712.7712 0 0 0 .7806 0l5.8428-3.3685v2.3324a.0804.0804 0 0 1-.0332.0615L9.74 19.9502a4.4992 4.4992 0 0 1-6.1408-1.6464zM2.3408 7.8956a4.485 4.485 0 0 1 2.3655-1.9728V11.6a.7664.7664 0 0 0 .3879.6765l5.8144 3.3543-2.0201 1.685a.0757.0757 0 0 1-.071 0l-4.8303-2.7865A4.504 4.504 0 0 1 2.3408 7.872zm16.5963 3.8558L13.1038 8.364 15.1192 7.2a.0757.0757 0 0 1 .071 0l4.8303 2.7913a4.4944 4.4944 0 0 1-.6765 8.1042v-5.6772a.79.79 0 0 0-.407-.667zm2.0107-3.0231l-.142-.0852-4.7735-2.7818a.7759.7759 0 0 0-.7854 0L9.409 9.2297V6.8974a.0662.0662 0 0 1 .0284-.0615l4.8303-2.7866a4.4992 4.4992 0 0 1 6.6802 4.66zM8.3065 12.863l-2.02-1.1638a.0804.0804 0 0 1-.038-.0567V6.0742a4.4992 4.4992 0 0 1 7.3757-3.4537l-.142.0805L8.704 5.459a.7948.7948 0 0 0-.3927.6813zm1.0976-2.3654l2.602-1.4998 2.6069 1.4998v2.9994l-2.5974 1.4997-2.6067-1.4997Z"/>
                    </svg>
                    
                    <!-- Anthropic Icon -->
                    <svg v-else-if="model.company === 'anthropic'" viewBox="0 0 24 24" class="w-4 h-4">
                      <path fill="currentColor" d="M12 2L2 22h4l2-5h8l2 5h4L12 2zm-2 13l2-5 2 5H10z"/>
                    </svg>
                  </div>
                  
                  <div class="flex-1">
                    <div class="text-sm font-medium text-gray-900">{{ model.name }}</div>
                    <div class="text-xs text-gray-500 mt-0.5">{{ model.description }}</div>
                  </div>
                </div>
                <div v-if="selectedModel === model.name" class="w-1.5 h-1.5 bg-blue-600 rounded-full"></div>
              </button>
            </div>
          </div>
        </Transition>
      </div>
    </div>
    
    <!-- Center - Refined app title -->
    <div class="flex-1 flex justify-center">
      <div class="text-center">
        <h1 class="text-base font-semibold text-gray-900 tracking-tight">Customer Success Agent</h1>
        <p class="text-xs text-gray-500">AI-Powered Customer Success Platform</p>
      </div>
    </div>

    <!-- Right section - Elegant action buttons -->
    <div class="flex items-center space-x-1">
      <button class="p-2 text-gray-400 hover:text-gray-600 hover:bg-gray-50 rounded-lg transition-all duration-200 group" title="Share conversation">
        <ShareIcon class="h-4 w-4" />
      </button>
      <button class="p-2 text-gray-400 hover:text-gray-600 hover:bg-gray-50 rounded-lg transition-all duration-200 group" title="More options">
        <EllipsisHorizontalIcon class="h-4 w-4" />
      </button>
    </div>
  </header>
</template> 