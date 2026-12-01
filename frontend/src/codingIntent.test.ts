import { describe, expect, it } from 'vitest'
import { buildCodingAgentTask, isCodingIntent } from './codingIntent'

describe('coding intent transition', () => {
  it.each([
    'Be my coding agent',
    'Fix this project',
    'Build a React component',
    'Debug my application',
    'Inspect my codebase',
    'Improve this project',
    'Run tests and fix errors',
    'Implement a Django REST API',
  ])('recognizes software-development request: %s', request => {
    expect(isCodingIntent(request)).toBe(true)
  })

  it('keeps ordinary project planning in normal chat', () => {
    expect(isCodingIntent('Help me plan a project with milestones and risks.')).toBe(false)
    expect(isCodingIntent('Explain how coding agents work.')).toBe(false)
  })

  it('carries recent chat context and the exact current request into the task', () => {
    const task = buildCodingAgentTask([
      { role: 'user', content: 'I am using React and Django.' },
      { role: 'assistant', content: 'The API is already running locally.' },
    ], 'Build the project management interface.')

    expect(task).toContain('I am using React and Django.')
    expect(task).toContain('The API is already running locally.')
    expect(task).toContain('Current coding task:\nBuild the project management interface.')
    expect(task.length).toBeLessThanOrEqual(9500)
  })
})
