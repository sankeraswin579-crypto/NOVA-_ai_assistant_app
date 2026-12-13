/// <reference types="vite/client" />

declare global {
  interface LanguageMetric {
    language: string
    fileCount: number
    percentage: number
  }

  interface FrameworkInfo {
    name: string
    version?: string
    category: string
  }

  interface WorkspaceIntelligence {
    languages: LanguageMetric[]
    primaryLanguage: string
    frameworks: FrameworkInfo[]
    entryPoints: string[]
    topDirectories: string[]
    totalFiles: number
    testCommands?: { id: string; label: string }[]
    summary?: string
  }

  interface SourceFileAnalysis {
    path: string
    language: string
    metrics: {
      totalLines: number
      codeLines: number
      commentLines: number
      blankLines: number
      characterCount: number
      estimatedTokens: number
    }
    symbols: {
      imports: { module: string; line: number }[]
      classes: { name: string; line: number }[]
      functions: { name: string; line: number }[]
      types: { name: string; kind: string; line: number }[]
      exports: { name: string; line: number }[]
    }
    containsSensitiveData?: boolean
  }

  interface WorkspaceSearchMatch {
    path: string
    line: number
    column: number
    lineContent: string
    snippet: string
    matchLength: number
  }

  interface WorkspaceSearchResult {
    query: string
    totalMatches: number
    results: WorkspaceSearchMatch[]
  }

  interface GitStatusFile {
    path: string
    indexStatus: string
    worktreeStatus: string
    status: string
  }

  interface GitStatusResult {
    isRepo: boolean
    branch: string
    files: GitStatusFile[]
    raw: string
  }

  type ProjectFile = { path: string; content: string; containsSensitiveData?: boolean; truncated?: boolean }

  interface Window {
    novaDesktop?: {
      platform: string
      desktop: boolean
      localApiBaseUrl: string
      getApiUrl: () => Promise<string>
      setApiUrl: (url: string) => Promise<string>
      discoverOllamaModels: () => Promise<{
        provider: 'ollama'
        available: boolean
        base_url?: string
        configured_model: string
        embedding_model?: string
        embedding_ready?: boolean
        models: {
          name: string
          size?: number | null
          modified_at?: string | null
          family?: string | null
          parameter_size?: string | null
          quantization_level?: string | null
          running?: boolean
          size_vram?: number | null
          is_embedding?: boolean
          coding_capable?: boolean
        }[]
        running_models?: { name: string; size?: number | null; size_vram?: number | null }[]
        recommended_models?: { name: string; label: string; note: string }[]
        config?: {
          base_url: string
          model: string
          embedding_model: string
          num_ctx: number
          num_predict: number
          keep_alive: string
          coding_temperature: number
        }
        message: string
      }>
      startOllama?: () => Promise<{ started: boolean; ready: boolean; message: string }>
      ensureLocalApi: () => Promise<{ ready: boolean; url: string; message: string }>
      testProviderGeneration: (provider: 'ollama' | 'gemini' | 'automatic', model: string | undefined, apiBase: string, mode: 'local-only' | 'cloud-only' | 'automatic') => Promise<{ provider: 'ollama' | 'gemini'; model: string; text: string }>
      chooseProject: () => Promise<{ id: string; name: string; rootPath?: string; files: string[]; intelligence?: WorkspaceIntelligence } | null>
      refreshProject: (projectId: string) => Promise<{ id: string; name: string; rootPath?: string; files: string[]; intelligence?: WorkspaceIntelligence }>
      readProjectFiles: (projectId: string, paths: string[]) => Promise<ProjectFile[]>
      searchProjectFiles: (projectId: string, files: string[], query: string) => Promise<{ path: string; score: number; snippet: string }[]>
      retrieveProjectContext: (projectId: string, files: string[], query: string, selectedPaths: string[]) => Promise<ProjectFile[]>
      applyProjectChange: (projectId: string, change: { path: string; originalContent: string; proposedContent: string }, approved: boolean) => Promise<{ applied: boolean; path?: string; backupPath?: string }>
      readEditorFile: (projectId: string, path: string) => Promise<ProjectFile>
      saveEditorFile: (projectId: string, change: { path: string; originalContent: string; proposedContent: string }) => Promise<{ saved: boolean; path?: string; backupPath?: string }>
      createProjectFile: (projectId: string, path: string, content: string) => Promise<{ created: boolean; path: string }>
      deleteProjectFile: (projectId: string, path: string) => Promise<{ deleted: boolean; path?: string; backupPath?: string }>
      renameProjectFile: (projectId: string, path: string, newName: string) => Promise<{ renamed: boolean; path?: string; previousPath?: string; backupPath?: string }>
      listProjectTests: (projectId: string) => Promise<{ id: string; label: string }[]>
      runProjectTest: (projectId: string, commandId: string, approved: boolean) => Promise<{ approved: boolean; command?: string; exitCode?: number | null; output: string }>
      gitStatus: (projectId: string) => Promise<GitStatusResult>
      gitDiff: (projectId: string, path?: string, staged?: boolean) => Promise<{ exitCode: number | null; diff: string }>
      gitLog: (projectId: string, limit?: number) => Promise<{ exitCode: number | null; commits: string[]; raw: string }>
      runTerminalCommand: (projectId: string, command: string) => Promise<{ approved: boolean; command?: string; exitCode: number | null; output: string }>
      runAgentCommand: (projectId: string, command: string, timeoutSeconds: number, commandId: string) => Promise<{ approved: boolean; command?: string; exitCode: number | null; output: string }>
      cancelAgentCommand: (projectId: string, commandId: string) => Promise<boolean>
      sanitizeProjectText: (projectId: string, text: string) => Promise<string>
      indexProject: (projectId: string) => Promise<{ name: string; fileCount: number; files: ProjectFile[] }>
      getWorkspaceIntelligence: (projectId: string) => Promise<WorkspaceIntelligence>
      analyzeSourceFile: (projectId: string, path: string) => Promise<SourceFileAnalysis>
      searchWorkspace: (projectId: string, options: { query: string; isRegex?: boolean; matchCase?: boolean; filePattern?: string; maxResults?: number }) => Promise<WorkspaceSearchResult>
      generateArchitectureSummary: (projectId: string) => Promise<string>
    }
  }
}

export {}
