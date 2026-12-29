// What the overlay uses of `@slidev/client`. The package ships TypeScript
// sources, which TypeScript checks with this package's flags and which fail
// them. Only `tsc` reads this file: Vite builds against the real client, and
// the browser tests prove these declarations against it.
import type { ComputedRef, Ref } from 'vue'

export function useNav(): {
  currentSlideNo: ComputedRef<number>
  total: ComputedRef<number>
  go: (slide: number) => Promise<void>
  isPlaying: ComputedRef<boolean>
  isPresenter: ComputedRef<boolean>
  isPrintMode: ComputedRef<boolean>
}

export function createSyncState<State extends object>(serverState: State, defaultState: State): {
  state: State
  init: (channelKey: string) => void
  patch: <Key extends keyof State>(key: Key, value: State[Key]) => void
}

export function useDarkMode(): { isDark: Ref<boolean> }
