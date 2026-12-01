export type ChatContextMessage = { role: 'user' | 'assistant'; content: string }

const explicitCodingIntent = /\b(?:be my coding agent|act as (?:a )?coding agent|switch to coding agent|coding agent mode|fix (?:this|the|my) (?:project|app|application|codebase)|debug (?:my|this|the) (?:app|application|project)|inspect (?:my|this|the) (?:codebase|project|repository|repo)|improve (?:this|my|the) project|run tests? and fix (?:errors|failures|bugs))\b/i
const implementationIntent = /\b(?:build|implement|create|add|write|refactor|debug|fix)\b.{0,100}\b(?:react|component|api|endpoint|frontend|backend|application|app|codebase|repository|repo|source code|function|test|bug|error|website|web page)\b/i

export function isCodingIntent(text: string): boolean {
  return explicitCodingIntent.test(text) || implementationIntent.test(text)
}

export function buildCodingAgentTask(
  messages: ChatContextMessage[],
  currentRequest: string,
): string {
  const recentContext = messages
    .filter(message => message.content.trim())
    .slice(-6)
    .map(message => `${message.role === 'user' ? 'User' : 'Nova'}: ${message.content.trim()}`)
    .join('\n')
    .slice(-2500)

  return [
    recentContext ? `Recent conversation context:\n${recentContext}` : '',
    `Current coding task:\n${currentRequest.trim()}`,
  ].filter(Boolean).join('\n\n').slice(0, 9500)
}
