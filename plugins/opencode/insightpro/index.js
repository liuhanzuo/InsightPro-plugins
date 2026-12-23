/**
 * Zero-dependency OpenCode v2 plugin entrypoint for InsightPro.
 * Registers the `insightpro` skill via `ctx.skill.transform` and attaches a
 * fail-open `execute.after` hook validating InsightPro task JSON artifacts.
 */
import { Plugin, Skill } from '@opencode/plugin'
import { fileURLToPath } from 'node:url'
import {
  appendValidationToResult,
  extractCandidatePaths,
  loadInsightProSkill,
  runArtifactValidation,
} from './lib.js'

const PLUGIN_ROOT = fileURLToPath(new URL('./', import.meta.url))

export default Plugin.define({
  id: 'insightpro',
  async setup(ctx) {
    const skill = await loadInsightProSkill(PLUGIN_ROOT)
    await ctx.skill.transform((editor) => {
      if (!editor.get(skill.id)) {
        editor.add(
          Skill.Info.make({
            id: Skill.ID.make(skill.id),
            name: Skill.Name.make(skill.name),
            description: skill.description,
            autoinvoke: skill.autoinvoke,
            path: Skill.Info.fields.path.make(skill.path),
            content: skill.content,
          }),
        )
      }
    })

    await ctx.tool.hook('execute.after', async (event) => {
      try {
        if (!event || event.status !== 'completed') return
        const candidates = extractCandidatePaths(event.tool, event.input)
        if (candidates.length === 0) return

        const cwd = typeof ctx?.directory === 'string' && ctx.directory
          ? ctx.directory
          : (typeof ctx?.worktree === 'string' && ctx.worktree ? ctx.worktree : process.cwd())
        const summaries = []
        for (const candidate of candidates) {
          const summary = await runArtifactValidation(PLUGIN_ROOT, candidate, { cwd })
          if (summary) summaries.push(summary)
        }
        if (summaries.length > 0) {
          event.result = appendValidationToResult(event.result, summaries)
        }
      } catch {
        // Fail-open: never disrupt host tool execution if validation encounters an error.
      }
    })
  },
})
