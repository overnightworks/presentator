// What Vite puts into a module at build time.
interface ImportMeta {
  readonly env: { readonly BASE_URL: string }
}

declare module '*?url&no-inline' {
  const url: string
  export default url
}
