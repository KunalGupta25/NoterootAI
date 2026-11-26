export type BuiltinProvider = 'openai' | 'gemini' | 'mistral' | 'groq' | 'openrouter';
export type AIProvider = BuiltinProvider | string; // string covers custom provider IDs

export interface ProviderInfo {
  label: string;
  icon: string;
  color: string;
  models: string[];
  keyPlaceholder: string;
  keyUrl: string;
}

export const BUILTIN_PROVIDERS: Record<BuiltinProvider, ProviderInfo> = {
  openai: {
    label: 'OpenAI',
    icon: '🤖',
    color: '#10a37f',
    models: ['gpt-4o', 'gpt-4o-mini'],
    keyPlaceholder: 'sk-...',
    keyUrl: 'https://platform.openai.com/api-keys',
  },
  gemini: {
    label: 'Google Gemini',
    icon: '✨',
    color: '#4285f4',
    models: ['gemini-3.5-flash', 'gemini-3.1-pro-preview', 'gemini-3-flash-preview', 'gemini-3.1-flash-lite-preview'],
    keyPlaceholder: 'AIza...',
    keyUrl: 'https://aistudio.google.com/app/apikey',
  },
  mistral: {
    label: 'Mistral AI',
    icon: '🌊',
    color: '#f7931e',
    models: ['mistral-large-latest', 'mistral-medium-latest', 'mistral-small-latest', 'codestral-latest'],
    keyPlaceholder: 'your key...',
    keyUrl: 'https://console.mistral.ai/api-keys',
  },
  groq: {
    label: 'Groq',
    icon: '⚡',
    color: '#f55036',
    models: ['llama-3.3-70b-versatile', 'llama-3.1-8b-instant', 'deepseek-r1-distill-llama-70b'],
    keyPlaceholder: 'gsk_...',
    keyUrl: 'https://console.groq.com/keys',
  },
  openrouter: {
    label: 'OpenRouter',
    icon: '🧭',
    color: '#6366f1',
    models: [
      'openrouter/auto',
      'deepseek/deepseek-r1',
      'deepseek/deepseek-chat',
      'openai/gpt-4o',
      'openai/gpt-4o-mini',
      'meta-llama/llama-3.3-70b-instruct',
      'mistralai/mistral-large',
    ],
    keyPlaceholder: 'sk-or-v1-...',
    keyUrl: 'https://openrouter.ai/keys',
  },
};

export interface CustomProviderConfig {
  id: string;           // unique UUID
  name: string;         // display name (e.g. "My Ollama")
  baseUrl: string;      // e.g. http://localhost:11434/v1
  apiKey: string;       // can be empty for local models
  models: string[];     // user-defined model list
  defaultModel: string;
}

export const BUILTIN_PROVIDER_IDS = Object.keys(BUILTIN_PROVIDERS) as BuiltinProvider[];

export function isBuiltinProvider(id: string): id is BuiltinProvider {
  return BUILTIN_PROVIDER_IDS.includes(id as BuiltinProvider);
}
