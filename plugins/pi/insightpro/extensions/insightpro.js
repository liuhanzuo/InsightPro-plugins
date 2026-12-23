/**
 * Zero-dependency Pi extension entrypoint for InsightPro.
 * Hooks `tool_result` to validate written/edited InsightPro task JSON artifacts
 * (fail-open) and appends concise validation summaries without dropping `structuredContent`.
 */
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import {
  appendValidationToToolResult,
  extractCandidatePaths,
  runArtifactValidation,
} from './lib.js'

const PLUGIN_ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '..')

export default function (pi) {
  pi.on('tool_result', async (event, ctx) => {
    try {
      if (!event || event.isError) return undefined
      const candidates = extractCandidatePaths(event.toolName, event.input)
      if (candidates.length === 0) return undefined

      const cwd = (typeof ctx?.cwd === 'string' && ctx.cwd) ? ctx.cwd : process.cwd()
      const signal = ctx?.signal
      const summaries = []
      for (const candidate of candidates) {
        const summary = await runArtifactValidation(PLUGIN_ROOT, candidate, { cwd, signal })
        if (summary) summaries.push(summary)
      }
      return appendValidationToToolResult(event, summaries)
    } catch {
      // Fail-open: never disrupt Pi tool execution if validation encounters an error.
      return undefined
    }
  })
}
