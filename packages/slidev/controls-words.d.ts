import type { ShallowRef } from 'vue'

import type { Words } from './words/de'

export const controlWords: ShallowRef<Words | null>
export const controlLanguage: ShallowRef<string>
export function useAccountLanguage(language: string): Promise<void>
export function currentWords(): Words
